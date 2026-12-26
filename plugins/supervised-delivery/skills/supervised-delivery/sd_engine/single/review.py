"""Delivery mixin for reviewer turns, verdict handling and review guards."""

import copy
import hashlib
import json
import os
import re
import uuid

from sd_engine.adapters import codex as _m_adapters_codex
from sd_engine.adapters import common as _m_adapters_common
from sd_engine.adapters import kimi as _m_adapters_kimi
from sd_engine.adapters import pi as _m_adapters_pi
from sd_engine import errors as _m_errors
from sd_engine import files as _m_files
from sd_engine import process as _m_process
from sd_engine import runtime as _m_runtime
from sd_engine import secret_guard as _m_secret_guard
from sd_engine import snapshots as _m_snapshots
from sd_engine import verdicts as _m_verdicts
from sd_engine import delta_lock as sd_delta_lock



class SingleReviewMixin:
    def guard_reviewer_interruptions(self, reviewer_id):
        def superseded(rel_dir):
            intent = self.intent_for(rel_dir)
            return intent is not None and intent.get("status") == "superseded"

        provider_wait_abs = {os.path.join(self.state_dir, i["directory"])
                             for i in self.state.get("intents", []) if i.get("provider_waiting")}
        for intent in self.state.setdefault("reviewer_intents", []):
            if intent.get("id") == reviewer_id and not self.retry_allowed(intent["directory"]) \
                    and os.path.join(self.state_dir, intent["directory"]) not in provider_wait_abs \
                    and not superseded(intent["directory"]) \
                    and not os.path.isfile(os.path.join(self.state_dir, intent["directory"], "process.json")):
                raise _m_errors.DeliveryError(f"reviewer {reviewer_id} exit status is unknown after interruption; "
                                    "owner reconciliation is required and the external call will not be repeated: "
                                    + intent["directory"])
        checkpoints_directory = os.path.join(self.state_dir, "checkpoints")
        if not os.path.isdir(checkpoints_directory):
            return
        for saved_directory, _, files in os.walk(checkpoints_directory, followlinks=False, onerror=_m_snapshots.raise_walk_error):
            if os.path.basename(os.path.dirname(saved_directory)) == "reviews" \
                    and os.path.basename(saved_directory).startswith(reviewer_id + "-turn-") \
                    and saved_directory not in provider_wait_abs \
                    and not self.retry_allowed(saved_directory) \
                    and not superseded(saved_directory) \
                    and "started" in files and "process.json" not in files:
                raise _m_errors.DeliveryError(f"reviewer {reviewer_id} exit status is unknown after interruption; "
                                    "owner reconciliation is required and the external call will not be repeated: "
                                    + _m_files.relative_path(saved_directory, self.state_dir))

    def observation_reference_set(self, evidence, mode):
        refs = {f"check:{item['id']}" for item in evidence.get("checks", [])} \
            | {f"artifact:{item['path']}" for item in evidence.get("artifacts", [])}
        if mode == "interactive":
            for path, entry in self.snapshot_for(self.repository).items():
                if isinstance(entry, dict) and entry.get("type") == "file":
                    refs.add(f"file:{path}")
        else:
            refs.update(f"file:{item['path']}" for item in evidence.get("changed_paths", [])
                        if isinstance(item, dict) and item.get("path"))
            bundle = None
            bundle_meta = evidence.get("review_bundle") or {}
            bundle_path = bundle_meta.get("path")
            if bundle_path:
                bundle = (getattr(self, "state", None) or {}).get("review_bundle_payloads", {}).get(bundle_path)
                if bundle is None:
                    candidate_path = bundle_path if os.path.isabs(bundle_path) else os.path.join(self.state_dir, bundle_path)
                    if os.path.isfile(candidate_path):
                        bundle = _m_files.load_json(candidate_path)
            for group in ("changed_files", "required_artifacts", "context_sources"):
                for item in (bundle or {}).get(group, []):
                    if item.get("content_status") == "included" and item.get("path"):
                        refs.add(f"file:{item['path']}")
        return sorted(refs)

    def validate_reviewer_verdict(self, candidate, current_evidence, checkpoint, attempt, evidence_digest,
                                      mode="interactive", allowed_refs=None, reviewer_id=None):
        if int(self.policy("verdict_format")) == 2:
            self._last_raw_verdict = copy.deepcopy(candidate) if isinstance(candidate, dict) else candidate
            self._last_late_findings = []
            self._last_dismissed_repeats = []
            if allowed_refs is None:
                allowed_refs = self.observation_reference_set(current_evidence, mode)
            normalized = _m_verdicts.normalize_v2_verdict(candidate, checkpoint["number"], attempt, evidence_digest, allowed_refs)
            repair = current_evidence.get("repair_review") if isinstance(current_evidence, dict) else None
            open_items = [item for item in ((repair or {}).get("open_findings") or [])
                          if isinstance(item, dict) and isinstance(item.get("id"), str)]
            open_by_id = {item["id"]: item for item in open_items}
            open_by_origin = {}
            for item in open_items:
                oid = item.get("origin_id")
                if isinstance(oid, str) and oid:
                    open_by_origin.setdefault(oid, []).append(item["id"])
            dismissed_aliases = _m_verdicts._dismissed_finding_aliases(self.state)
            repeats = []
            kept_findings = []
            for finding in normalized["findings"]:
                raw_id = finding["id"]
                orig = finding.get("origin_id")
                match_open = open_by_id.get(raw_id)
                if match_open is None and raw_id in open_by_origin and len(open_by_origin[raw_id]) == 1:
                    match_open = open_by_id[open_by_origin[raw_id][0]]
                if match_open is None and orig and orig in open_by_origin and len(open_by_origin[orig]) == 1:
                    match_open = open_by_id[open_by_origin[orig][0]]
                candidate_aliases = {raw_id}
                if orig:
                    candidate_aliases.add(orig)
                if match_open is not None:
                    candidate_aliases.add(match_open["id"])
                    if match_open.get("origin_id"):
                        candidate_aliases.add(match_open["origin_id"])
                hit = sorted(candidate_aliases & dismissed_aliases)
                if hit:
                    repeats.append({"id": match_open["id"] if match_open else raw_id,
                                    "origin_id": orig or (match_open.get("origin_id") if match_open else None),
                                    "dismissed_ids": hit})
                    continue
                if match_open is not None and finding.get("kind") != "fix_regression":
                    finding["kind"] = "prior_open"
                    finding["id"] = match_open["id"]
                    finding["origin_id"] = orig or match_open.get("origin_id") or raw_id
                kept_findings.append(finding)
            normalized["findings"] = kept_findings
            self._last_dismissed_repeats = repeats
            if repeats:
                for rep in repeats:
                    normalized["notes"].append(
                        f"Non-blocking repeat of owner-dismissed finding {rep['id']} "
                        "(owner decision stands; ignored by launcher).")
                if normalized["verdict"] == "reject" and not normalized["findings"] \
                        and not normalized["missing_evidence"]:
                    normalized["verdict"] = "pass"
                    if not normalized.get("observations") and allowed_refs:
                        normalized["observations"] = [{
                            "reference": allowed_refs[0],
                            "detail": "Only owner-dismissed findings were repeated; they do not block."}]
            if self.policy("delta_lock") and isinstance(current_evidence.get("repair_review"), dict):
                try:
                    normalized, late = sd_delta_lock.apply_delta_lock(
                        normalized, current_evidence.get("repair_review"), allowed_refs=allowed_refs)
                except sd_delta_lock.DeltaLockError as exc:
                    raise _m_errors.DeliveryError(str(exc)) from exc
                self._last_late_findings = late
            used_ids = set()
            prefix = f"{reviewer_id or 'reviewer'}:a{attempt}:"
            for finding in normalized["findings"]:
                fid = finding["id"]
                if fid in open_by_id and finding.get("kind") == "prior_open":
                    finding["origin_id"] = finding.get("origin_id") or open_by_id[fid].get("origin_id") or fid
                    used_ids.add(fid)
                    continue
                if finding.get("origin_id") and _m_verdicts.TRACKING_FINDING_ID_RE.match(fid) and fid.startswith(prefix):
                    used_ids.add(fid)
                    continue
                origin = finding.get("origin_id") or fid
                candidate_id = f"{prefix}{fid}"
                suffix = 2
                while candidate_id in used_ids:
                    candidate_id = f"{prefix}{fid}-{suffix}"
                    suffix += 1
                used_ids.add(candidate_id)
                finding["origin_id"] = origin
                finding["id"] = candidate_id
            return normalized
        if type(candidate.get("checkpoint")) is not int or type(candidate.get("attempt")) is not int \
                or candidate.get("checkpoint") != checkpoint["number"] or candidate.get("attempt") != attempt \
                or candidate.get("evidence_sha256") != evidence_digest:
            raise _m_errors.DeliveryError("reviewer verdict is tied to a different checkpoint, attempt or evidence hash")
        if candidate.get("verdict") not in ("pass", "reject") \
                or not isinstance(candidate.get("summary"), str) or not candidate["summary"].strip() \
                or not isinstance(candidate.get("findings"), list) \
                or not isinstance(candidate.get("observations"), list):
            raise _m_errors.DeliveryError("reviewer verdict needs verdict, summary, findings and observations")
        if candidate["verdict"] == "pass" and candidate["findings"]:
            raise _m_errors.DeliveryError("a passing reviewer verdict cannot contain findings")
        if candidate["verdict"] == "reject" and not candidate["findings"]:
            raise _m_errors.DeliveryError("a rejecting reviewer verdict must contain findings")
        if candidate["verdict"] == "pass" and not candidate["observations"]:
            raise _m_errors.DeliveryError("a passing reviewer verdict needs concrete observations")
        valid_references = {f"check:{item['id']}" for item in current_evidence["checks"]} \
            | {f"artifact:{item['path']}" for item in current_evidence["artifacts"]} \
            | {f"file:{item['path']}" for item in current_evidence["changed_paths"]}
        for observation in candidate["observations"]:
            if not isinstance(observation, dict) or not isinstance(observation.get("reference"), str) \
                    or observation["reference"] not in valid_references \
                    or not isinstance(observation.get("detail"), str) or not observation["detail"].strip():
                raise _m_errors.DeliveryError("reviewer observation must reference a current check, artifact or changed file")
        return candidate

    def parse_reviewer_candidate_text(self, text, label, checkpoint, attempt, evidence_digest):
        stripped = text.strip() if isinstance(text, str) else ""
        plain = stripped
        if stripped.startswith('"') and stripped.endswith('"'):
            try:
                decoded = json.loads(stripped)
            except ValueError:
                decoded = None
            if isinstance(decoded, str):
                plain = decoded.strip()
        if int(self.policy("verdict_format")) == 2 and plain.startswith("insufficient_evidence:"):
            return _m_secret_guard.redact_value({"checkpoint": checkpoint["number"], "attempt": attempt,
                                "evidence_sha256": evidence_digest,
                                "verdict": "needs_evidence", "summary": plain, "findings": [],
                                "missing_evidence": [{"path": "unspecified-in-message (see summary)", "reason": plain}],
                                "notes": [], "observations": []})
        return _m_secret_guard.redact_value(_m_runtime.parse_json_document(text, label))

    def verify_saved_reviewer_identity(self, result, reviewer):
        thread_id = result.get("thread_id")
        cli = _m_adapters_common.role_cli(reviewer, f"reviewer {reviewer['id']}")
        if cli == "kimi":
            valid_thread = _m_adapters_common.valid_id(thread_id, "kimi")
        elif cli == "pi":
            valid_thread = _m_adapters_common.valid_id(thread_id, "pi")
        else:
            valid_thread = _m_adapters_common.valid_id(thread_id, "codex")
        if not valid_thread:
            raise _m_errors.DeliveryError(f"saved reviewer {reviewer['id']} has no valid thread identity")
        recorded = result.get("reviewer_identity", {}) or {}
        if cli == "kimi":
            identity, _usage = _m_adapters_kimi.verify_kimi_session(thread_id, reviewer)
            identity = dict(identity)
            identity["thread_id"] = thread_id
            identity["adapter"] = "kimi"
        elif cli == "pi":
            recorded_path = recorded.get("path")
            session_dir = os.path.dirname(recorded_path) if isinstance(recorded_path, str) and recorded_path else os.path.join(
                self.state_dir, "pi-sessions", f"reviewer-{reviewer['id']}")
            identity = _m_adapters_pi.verify_pi_session(thread_id, reviewer, session_dir, self.repository)
        else:
            identity = _m_adapters_codex.verify_codex_rollout(thread_id, reviewer, self.repository)
        if identity.get("status") != "verified" or recorded.get("identity_sha256") != identity.get("identity_sha256") \
                or recorded.get("thread_id") != thread_id:
            raise _m_errors.DeliveryError(f"saved reviewer {reviewer['id']} identity is missing, ambiguous or changed")
        verdict = result.get("verdict")
        if isinstance(verdict, dict) and (verdict.get("thread_id") != thread_id
                                         or verdict.get("identity_sha256") != identity["identity_sha256"]):
            raise _m_errors.DeliveryError(f"saved reviewer {reviewer['id']} verdict is not bound to its verified identity")
        thread_ids = self.state.setdefault("reviewer_thread_ids", [])
        if thread_id not in thread_ids:
            thread_ids.append(thread_id)
        return identity

    def _reviewer_kimi_verdict(self, reviewer, reviewer_id, directory, result, current_evidence, checkpoint, attempt, evidence_digest,
                                   mode="interactive", allowed_refs=None):
        session_id = None
        stage = "verdict"
        try:
            with open(os.path.join(directory, "stdout.log"), "rb") as stream:
                stdout_bytes = stream.read()
            if result.get("output_truncated"):
                raise _m_errors.DeliveryError(f"reviewer {reviewer_id} output exceeded its bounded capture")
            session_id, candidate_text = _m_adapters_kimi.parse_kimi_stream(stdout_bytes, expect_json=False)
            stage = "identity"
            identity, usage = _m_adapters_kimi.verify_kimi_session(session_id, reviewer)
            result["usage"] = usage
            result["thread_id"] = session_id
            executor_sessions = {self.state.get("executor_session_id"), self.state.get("controller_session_id")} \
                | set((self.state.get("executor_lane_sessions") or {}).values())
            executor_sessions.discard(None)
            if session_id in self.state["reviewer_thread_ids"] or session_id in executor_sessions:
                raise _m_errors.DeliveryError(f"reviewer {reviewer_id} reused a previous or executor thread")
            if identity.get("status") != "verified":
                raise _m_errors.DeliveryError(f"reviewer {reviewer_id} rollout identity is unavailable")
            stage = "verdict"
            candidate = self.parse_reviewer_candidate_text(candidate_text, f"reviewer {reviewer_id}",
                                                          checkpoint, attempt, evidence_digest)
            candidate = self.validate_reviewer_verdict(candidate, current_evidence, checkpoint, attempt, evidence_digest,
                                                      mode, allowed_refs=allowed_refs, reviewer_id=reviewer_id)
            result["raw_verdict"] = copy.deepcopy(getattr(self, "_last_raw_verdict", None))
            result["late_findings"] = copy.deepcopy(getattr(self, "_last_late_findings", []))
            result["dismissed_repeats"] = copy.deepcopy(getattr(self, "_last_dismissed_repeats", []))
            stage = "identity"
            try:
                accepted_identity, _accepted_usage = _m_adapters_kimi.verify_kimi_session(session_id, reviewer)
            except _m_errors.DeliveryError as exc:
                raise _m_errors.DeliveryError(f"reviewer {reviewer_id} identity changed between review and acceptance") from exc
            if accepted_identity.get("identity_sha256") != identity["identity_sha256"]:
                raise _m_errors.DeliveryError(f"reviewer {reviewer_id} identity changed between review and acceptance")
            candidate["thread_id"] = session_id
            candidate["identity_sha256"] = identity["identity_sha256"]
            identity = dict(identity)
            identity["thread_id"] = session_id
            identity["adapter"] = "kimi"
            self.state["reviewer_thread_ids"].append(session_id)
            result["thread_id"] = session_id
            result["reviewer_identity"] = identity
            result["usage"] = usage
            result["delegation_metrics"] = {"model_calls": None, "tool_calls": None,
                                             "duration_seconds": result.get("duration_seconds"),
                                             "reconciliation": "unavailable"}
            return candidate, None
        except (_m_errors.DeliveryError, UnicodeDecodeError) as exc:
            result["identity_error"] = stage == "identity"
            if isinstance(session_id, str):
                result["thread_id"] = session_id
                try:
                    recovered_identity, _recovered_usage = _m_adapters_kimi.verify_kimi_session(session_id, reviewer)
                    recovered_identity = dict(recovered_identity)
                    recovered_identity["thread_id"] = session_id
                    recovered_identity["adapter"] = "kimi"
                    result["reviewer_identity"] = recovered_identity
                except _m_errors.DeliveryError:
                    pass
            return None, str(exc)

    def _reviewer_pi_verdict(self, reviewer, reviewer_id, directory, result, current_evidence, checkpoint, attempt, evidence_digest, session_dir, expected_session_id,
                                 mode="interactive", allowed_refs=None):
        session_id = None
        stage = "verdict"
        try:
            with open(os.path.join(directory, "stdout.log"), "rb") as stream:
                stdout_bytes = stream.read()
            if result.get("output_truncated"):
                raise _m_errors.DeliveryError(f"reviewer {reviewer_id} output exceeded its bounded capture")
            session_id, final_text, usage, meta = _m_adapters_pi.parse_pi_bytes(stdout_bytes)
            stage = "identity"
            result["usage"] = usage
            result["thread_id"] = session_id
            if expected_session_id and session_id != expected_session_id:
                raise _m_errors.DeliveryError(f"reviewer {reviewer_id} resumed a different session")
            executor_sessions = {self.state.get("executor_session_id"), self.state.get("controller_session_id")} \
                | set((self.state.get("executor_lane_sessions") or {}).values())
            executor_sessions.discard(None)
            if session_id in self.state["reviewer_thread_ids"] or session_id in executor_sessions:
                raise _m_errors.DeliveryError(f"reviewer {reviewer_id} reused a previous or executor thread")
            identity = _m_adapters_pi.verify_pi_session(session_id, reviewer, session_dir, self.repository)
            if identity.get("status") != "verified":
                raise _m_errors.DeliveryError(f"reviewer {reviewer_id} rollout identity is unavailable")
            if result["exit_code"] == 0 and (meta["is_error"] or not meta["completed"]):
                raise _m_errors.DeliveryError(f"reviewer {reviewer_id} needs one successful terminal Pi turn")
            if re.search(r"-----BEGIN [^-]*PRIVATE KEY-----", final_text):
                raise _m_errors.DeliveryError("reviewer verdict contains private key material and was discarded")
            stage = "verdict"
            candidate = self.parse_reviewer_candidate_text(final_text, f"reviewer {reviewer_id}",
                                                          checkpoint, attempt, evidence_digest)
            candidate = self.validate_reviewer_verdict(candidate, current_evidence, checkpoint, attempt, evidence_digest,
                                                      mode, allowed_refs=allowed_refs, reviewer_id=reviewer_id)
            result["raw_verdict"] = copy.deepcopy(getattr(self, "_last_raw_verdict", None))
            result["late_findings"] = copy.deepcopy(getattr(self, "_last_late_findings", []))
            result["dismissed_repeats"] = copy.deepcopy(getattr(self, "_last_dismissed_repeats", []))
            stage = "identity"
            try:
                accepted_identity = _m_adapters_pi.verify_pi_session(session_id, reviewer, session_dir, self.repository)
            except _m_errors.DeliveryError as exc:
                raise _m_errors.DeliveryError(f"reviewer {reviewer_id} identity changed between review and acceptance") from exc
            if accepted_identity.get("identity_sha256") != identity["identity_sha256"]:
                raise _m_errors.DeliveryError(f"reviewer {reviewer_id} identity changed between review and acceptance")
            candidate["thread_id"] = session_id
            candidate["identity_sha256"] = identity["identity_sha256"]
            self.state["reviewer_thread_ids"].append(session_id)
            result["thread_id"] = session_id
            result["reviewer_identity"] = identity
            result["usage"] = usage
            result["delegation_metrics"] = {"model_calls": None, "tool_calls": None,
                                             "duration_seconds": result.get("duration_seconds"),
                                             "reconciliation": "unavailable"}
            return candidate, None
        except (_m_errors.DeliveryError, UnicodeDecodeError) as exc:
            result["identity_error"] = stage == "identity"
            if isinstance(session_id, str):
                result["thread_id"] = session_id
                try:
                    result["reviewer_identity"] = _m_adapters_pi.verify_pi_session(session_id, reviewer, session_dir, self.repository)
                except _m_errors.DeliveryError:
                    pass
            return None, str(exc)

    def _try_recover_saved_reviewer_result(self, reviewer, checkpoint, attempt, ctx, old_intent):
        reviewer_id = reviewer["id"]
        directory = os.path.join(self.state_dir, old_intent["directory"])
        input_path = os.path.join(directory, "evidence-input.json")
        if not os.path.isfile(input_path) or _m_files.optional_sha256_file(input_path) != ctx["base_hash"]:
            return None
        stdout_sha = _m_files.optional_sha256_file(os.path.join(directory, "stdout.log"))
        stderr_sha = _m_files.optional_sha256_file(os.path.join(directory, "stderr.log"))
        if stdout_sha is None or stderr_sha is None or os.path.getsize(os.path.join(directory, "stdout.log")) == 0:
            return None
        evidence_digest = ctx["base_hash"]
        trial_evidence = json.loads(ctx["base_text"])
        trial_ctx = dict(ctx, directory=directory, current_evidence=trial_evidence, evidence_digest=evidence_digest)
        result = {"exit_code": 0, "timed_out": False, "duration_seconds": 0, "argv": old_intent["argv"],
                  "cwd": self.repository, "stdout": old_intent["directory"] + "/stdout.log",
                  "stderr": old_intent["directory"] + "/stderr.log",
                  "stdout_sha256": stdout_sha, "stderr_sha256": stderr_sha}
        threads_before = list(self.state.get("reviewer_thread_ids", []))
        accepted_threads = [r["thread_id"] for r in (self.state.get("active_attempt") or {}).get("reviews", [])
                            if isinstance(r, dict) and r.get("thread_id")]
        self.state["reviewer_thread_ids"] = list(dict.fromkeys(accepted_threads))
        cli = _m_adapters_common.role_cli(reviewer, f"reviewer {reviewer_id}")
        try:
            if cli == "codex":
                result["aux_output"] = b""
                verdict, verdict_error = self._reviewer_codex_verdict(trial_ctx, result)
            elif cli == "kimi":
                verdict, verdict_error = self._reviewer_kimi_verdict(
                    reviewer, reviewer_id, directory, result, trial_evidence, checkpoint, attempt,
                    evidence_digest, mode=ctx["mode"], allowed_refs=ctx["allowed_refs"])
            else:
                argv = old_intent.get("argv") or []
                expected = argv[argv.index("--session-id") + 1] if "--session-id" in argv \
                    and argv.index("--session-id") + 1 < len(argv) else None
                session_dir = os.path.join(self.state_dir, "pi-sessions", f"reviewer-{reviewer_id}")
                verdict, verdict_error = self._reviewer_pi_verdict(
                    reviewer, reviewer_id, directory, result, trial_evidence, checkpoint, attempt,
                    evidence_digest, session_dir, expected, mode=ctx["mode"], allowed_refs=ctx["allowed_refs"])
        except Exception:
            self.state["reviewer_thread_ids"] = threads_before
            return None
        if verdict is None or verdict_error is not None:
            self.state["reviewer_thread_ids"] = threads_before
            return None
        self.state["reviewer_thread_ids"] = list(dict.fromkeys(threads_before + [result["thread_id"]]))
        result.update({"id": reviewer_id, "verdict": verdict, "verdict_error": verdict_error})
        return result

    def _reviewer_interruption_recovery(self, reviewer, checkpoint, attempt, ctx):
        if not self.policy("read_only_auto_repeat"):
            return None, None
        self.sync_intents()
        reviewer_id = reviewer["id"]
        open_rev = [i for i in self.state.get("intents", [])
                    if i.get("kind") == "reviewer" and i.get("name") == reviewer_id
                    and i.get("status") in ("intended", "started", "reconciliation_required")
                    and not self.retry_allowed(i["directory"])
                    and not os.path.isfile(os.path.join(self.state_dir, i["directory"], "process.json"))]
        if not open_rev:
            def same_call(item):
                b = item.get("binding") or {}
                return item.get("kind") == "reviewer" and item.get("name") == reviewer_id \
                    and b.get("checkpoint") == checkpoint["number"] and b.get("attempt") == attempt \
                    and b.get("evidence_sha256") == ctx["base_hash"]
            children = {i.get("automatic_repeat", {}).get("of_intent_id")
                        for i in self.state.get("intents", []) if isinstance(i.get("automatic_repeat"), dict)}
            gap_candidates = [i for i in self.state.get("intents", [])
                              if i.get("status") == "superseded" and not i.get("automatic_repeat")
                              and i["intent_id"] not in children and same_call(i)]
            if not gap_candidates:
                return None, None
            self.verify_interrupted_read_only()
            self.guard_git()
            return None, max(gap_candidates, key=lambda i: i["intent_id"])["intent_id"]
        old = open_rev[0]
        binding = old.get("binding") or {}
        if binding.get("checkpoint") != checkpoint["number"] or binding.get("attempt") != attempt \
                or binding.get("evidence_sha256") != ctx["base_hash"]:
            raise _m_errors.DeliveryError(
                f"reviewer {reviewer_id} unresolved intent {old['intent_id']} belongs to different evidence; "
                "owner reconciliation is required")
        self.verify_interrupted_read_only()
        self.guard_git()
        if old.get("automatic_repeat"):
            self.stop_for_interrupted_read_only()
        recovered = self._try_recover_saved_reviewer_result(reviewer, checkpoint, attempt, ctx, old)
        directory = os.path.join(self.state_dir, old["directory"])
        if recovered is not None:
            _m_files.atomic_json(os.path.join(directory, "process.json"), recovered)
            self.complete_intent(old, recovered, save=False)
            self.event("reviewer_saved_response_recovered", reviewer=reviewer_id, intent_id=old["intent_id"])
            self.end_read_only()
            return recovered, None
        self.supersede_interrupted_intent(old, "interrupted_reviewer")
        if self.state.get("read_only_turn") is not None:
            self.end_read_only()
        return None, old["intent_id"]

    def review_turn(self, reviewer, checkpoint, attempt, evidence_path,
                        force_new=False, retry_feedback=None, mode_override=None):
        reviewer_id = reviewer["id"]
        mode = mode_override or reviewer.get("review_mode", "interactive")
        evidence, base_text, base_hash, allowed_refs = self._review_turn_prepare_input(
            reviewer_id, mode, evidence_path)
        ctx = {"reviewer": reviewer, "reviewer_id": reviewer_id, "checkpoint": checkpoint, "attempt": attempt,
               "mode": mode, "evidence": evidence, "allowed_refs": allowed_refs, "base_text": base_text,
               "base_hash": base_hash, "retry_feedback": retry_feedback}
        resume_intent = next((i for i in self.state.get("intents", [])
                              if i.get("kind") == "reviewer" and i.get("name") == reviewer_id
                              and i.get("status") in ("intended", "started", "reconciliation_required")
                              and i.get("provider_waiting")
                              and (i.get("binding") or {}).get("checkpoint") == checkpoint["number"]
                              and (i.get("binding") or {}).get("attempt") == attempt), None)
        if resume_intent is not None:
            recovered, repeat_of = None, None
        else:
            recovered, repeat_of = self._reviewer_interruption_recovery(reviewer, checkpoint, attempt, ctx)
        if recovered is not None:
            return recovered
        usage = self.state["reviewer_usage"][reviewer_id]
        if resume_intent is None and usage and not force_new:
            saved_result = self._review_turn_saved_result(ctx, evidence_path, usage)
            if saved_result is not None:
                return saved_result
        self.guard_reviewer_interruptions(reviewer_id)
        invocation = usage + 1
        directory = os.path.join(self.state_dir, resume_intent["directory"]) if resume_intent is not None else \
            os.path.join(os.path.dirname(evidence_path), "reviews", f"{reviewer_id}-turn-{invocation:02d}")
        os.makedirs(directory, mode=0o700, exist_ok=True)
        input_path = os.path.join(directory, "evidence-input.json")
        input_text = base_text
        _m_files.secure_write(input_path, input_text)
        evidence_digest = hashlib.sha256(input_text.encode("utf-8")).hexdigest()
        current_evidence = _m_files.load_json(input_path)
        ctx.update({"directory": directory, "input_path": input_path, "evidence_digest": evidence_digest,
                    "current_evidence": current_evidence})
        prompt, schema_path = self._review_turn_build_prompt(ctx)
        ctx["schema_path"] = schema_path
        prompt_path = os.path.join(directory, "prompt.txt")
        _m_files.secure_write(prompt_path, prompt)
        reviewer_cli, command, stdin_text, output_path, reviewer_pi_session_dir, reviewer_pi_session_id = \
            self._review_turn_cli_command(ctx, prompt, prompt_path)
        binding = {"checkpoint": checkpoint["number"], "attempt": attempt, "evidence_sha256": evidence_digest}
        if resume_intent is not None:
            intent = resume_intent
            command = list(intent.get("argv") or command)
            self.save()
        else:
            intent = self.admit_call("reviewer", reviewer_id, directory, command, binding,
                                     protocol_retry=bool(force_new), automatic_repeat_of=repeat_of)
            self.state.setdefault("reviewer_intents", []).append(
                {"id": reviewer_id, "intent_id": intent["intent_id"],
                 "directory": _m_files.relative_path(directory, self.state_dir), "evidence_sha256": evidence_digest, "argv": command})
            self.save()
        before = self.snapshot_for(self.repository)
        self.begin_read_only(f"reviewer {reviewer_id}", before)

        def mark_started():
            intent["status"] = "started"
            self.save()

        def do_reviewer_run():
            return _m_process.run_process(command, self.repository, os.path.join(directory, "stdout.log"),
                                 os.path.join(directory, "stderr.log"),
                                 min(reviewer.get("timeout_seconds", 600), self.remaining_seconds()), stdin_text=stdin_text,
                                 lock_fd=self.repository_lock.stream.fileno(), aux_path=output_path, on_start=mark_started,
                                 start_marker=os.path.join(directory, "started"),
                                 home=None if reviewer_cli == "pi" else reviewer["home"])

        result = self._run_model_process(reviewer_cli, reviewer, os.path.join(directory, "stdout.log"),
                                         os.path.join(directory, "stderr.log"), do_reviewer_run, intent=intent)
        if not os.path.isfile(input_path) or _m_files.sha256_file(input_path) != evidence_digest:
            raise _m_errors.DeliveryError(f"reviewer {reviewer_id} evidence input changed during the call; its verdict is discarded")
        guard_at_end = bool(self.contract.get("workspace_root")) and bool(self.policy("external_guard_v2"))
        if not guard_at_end:
            self.guard_unchanged(before, f"reviewer {reviewer_id}")
        if reviewer_cli == "codex":
            verdict, verdict_error = self._reviewer_codex_verdict(ctx, result)
        elif reviewer_cli == "kimi":
            verdict, verdict_error = self._reviewer_kimi_verdict(
                reviewer, reviewer_id, directory, result, current_evidence, checkpoint, attempt, evidence_digest, mode,
                allowed_refs=allowed_refs)
        else:
            verdict, verdict_error = self._reviewer_pi_verdict(
                reviewer, reviewer_id, directory, result, current_evidence, checkpoint, attempt, evidence_digest,
                reviewer_pi_session_dir, reviewer_pi_session_id, mode, allowed_refs=allowed_refs)
        result.update({"id": reviewer_id, "argv": command, "cwd": self.repository,
                       "stdout": _m_files.relative_path(directory, self.state_dir) + "/stdout.log",
                       "stderr": _m_files.relative_path(directory, self.state_dir) + "/stderr.log",
                       "verdict": verdict, "verdict_error": verdict_error})
        result["stdout_sha256"] = _m_files.sha256_file(os.path.join(directory, "stdout.log"))
        result["stderr_sha256"] = _m_files.sha256_file(os.path.join(directory, "stderr.log"))
        _m_files.atomic_json(os.path.join(directory, "process.json"), result)
        self.complete_intent(intent, result, save=False)
        self.event("reviewer_turn", reviewer=reviewer_id, exit_code=result["exit_code"],
                   verdict=verdict["verdict"] if verdict else "invalid", log=_m_files.relative_path(directory, self.state_dir))
        self.save()
        if not guard_at_end:
            self.end_read_only()
        if guard_at_end:
            try:
                self.guard_unchanged(before, f"reviewer {reviewer_id}")
            except _m_errors.ScopeOwnerStop:
                result["discarded"] = True
                result["verdict"] = None
                result["verdict_error"] = None
                _m_files.atomic_json(os.path.join(directory, "process.json"), result)
                self.save()
                raise
            finally:
                self.end_read_only()
        return result

    def _review_turn_prepare_input(self, reviewer_id, mode, evidence_path):
        with open(evidence_path, "rb") as stream:
            evidence_bytes = stream.read()
        if hashlib.sha256(evidence_bytes).hexdigest() != self.state["active_attempt"]["evidence_sha256"]:
            raise _m_errors.DeliveryError("published evidence changed before reviewer input was prepared")
        evidence = json.loads(evidence_bytes.decode("utf-8"))
        self.verify_evidence_logs(evidence)
        allowed_refs = self.observation_reference_set(evidence, mode) \
            if int(self.policy("verdict_format")) == 2 else None
        base_text = _m_runtime.json_text(self.reviewer_evidence(evidence))
        base_hash = hashlib.sha256(base_text.encode("utf-8")).hexdigest()
        for previous in self.state["active_attempt"]["reviews"]:
            if not previous.get("carried") and previous["verdict"] is not None \
                    and previous["verdict"].get("evidence_sha256") != base_hash:
                raise _m_errors.DeliveryError("evidence content or log hashes changed between independent reviewers")
        return evidence, base_text, base_hash, allowed_refs

    def _review_turn_saved_result(self, ctx, evidence_path, usage):
        reviewer = ctx["reviewer"]
        reviewer_id = ctx["reviewer_id"]
        checkpoint = ctx["checkpoint"]
        attempt = ctx["attempt"]
        mode = ctx["mode"]
        allowed_refs = ctx["allowed_refs"]
        base_text = ctx["base_text"]
        base_hash = ctx["base_hash"]
        directory = os.path.join(os.path.dirname(evidence_path), "reviews", f"{reviewer_id}-turn-{usage:02d}")
        saved_intent = self.intent_for(directory)
        if saved_intent is not None and (saved_intent.get("reconciliation") or {}).get("decision") == "record_failure":
            return None
        process_path = os.path.join(directory, "process.json")
        if os.path.isfile(process_path):
            result = _m_files.load_json(process_path)
        if os.path.isfile(process_path) and not result.get("discarded"):
            verdict = result.get("verdict")
            expected_hash = base_hash
            input_path = os.path.join(directory, "evidence-input.json")
            input_matches = os.path.isfile(input_path) and _m_files.sha256_file(input_path) == expected_hash
            if not isinstance(result.get("stdout_sha256"), str) \
                    or not isinstance(result.get("stderr_sha256"), str) \
                    or _m_files.sha256_file(os.path.join(directory, "stdout.log")) != result["stdout_sha256"] \
                    or _m_files.sha256_file(os.path.join(directory, "stderr.log")) != result["stderr_sha256"]:
                raise _m_errors.DeliveryError(f"saved reviewer {reviewer_id} log hashes are missing or changed")
            self.verify_saved_reviewer_identity(result, reviewer)
            if result.get("id") == reviewer_id and input_matches:
                if verdict is None and isinstance(result.get("verdict_error"), str):
                    return result
                if isinstance(verdict, dict):
                    try:
                        validation_copy = {key: value for key, value in verdict.items()
                                           if key not in ("thread_id", "identity_sha256")}
                        saved_raw = result.get("raw_verdict")
                        saved_late = result.get("late_findings")
                        saved_repeats = result.get("dismissed_repeats")
                        normalized = self.validate_reviewer_verdict(
                            validation_copy, json.loads(base_text), checkpoint, attempt, expected_hash, mode,
                            allowed_refs=allowed_refs, reviewer_id=reviewer_id)
                        result["raw_verdict"] = saved_raw
                        result["late_findings"] = saved_late
                        result["dismissed_repeats"] = saved_repeats
                        if "thread_id" in verdict:
                            normalized["thread_id"] = verdict["thread_id"]
                        if "identity_sha256" in verdict:
                            normalized["identity_sha256"] = verdict["identity_sha256"]
                        result["verdict"] = normalized
                    except _m_errors.DeliveryError as exc:
                        result["verdict"] = None
                        result["verdict_error"] = str(exc)
                    return result
            bound_hash = verdict.get("evidence_sha256") if isinstance(verdict, dict) else None
            if input_matches or not os.path.isfile(input_path) or not isinstance(bound_hash, str) \
                    or bound_hash == base_hash:
                raise _m_errors.DeliveryError(f"saved reviewer {reviewer_id} process is invalid; refusing to repeat it")
        return None

    def _review_turn_build_prompt(self, ctx):
        reviewer = ctx["reviewer"]
        checkpoint = ctx["checkpoint"]
        attempt = ctx["attempt"]
        mode = ctx["mode"]
        evidence = ctx["evidence"]
        allowed_refs = ctx["allowed_refs"]
        retry_feedback = ctx["retry_feedback"]
        directory = ctx["directory"]
        input_path = ctx["input_path"]
        evidence_digest = ctx["evidence_digest"]
        current_evidence = ctx["current_evidence"]
        schema_path = None
        if mode == "one_shot":
            if not evidence.get("review_bundle"):
                raise _m_errors.DeliveryError("one-shot reviewer requires a current review bundle")
            bundle_path = os.path.join(self.state_dir, evidence["review_bundle"]["path"])
            packet = {
                "contract": self.role_contract("reviewer"),
                "requirements": reviewer["requirements"],
                "checkpoint": checkpoint["name"], "instruction": checkpoint["instruction"],
                "evidence": current_evidence,
                "review_bundle": self.state.get("review_bundle_payloads", {}).get(bundle_path) or _m_files.load_json(bundle_path),
            }
            if int(self.policy("verdict_format")) == 2:
                packet["repair_review"] = current_evidence.get("repair_review")
            prompt = _m_verdicts.render(self.template("reviewer-one-shot.md"), {
                "packet": _m_runtime.prompt_json_text(packet),
                "requirements": reviewer["requirements"],
                "evidence_path": input_path, "state_dir": self.state_dir,
                "checkpoint": checkpoint["name"], "instruction": checkpoint["instruction"],
                "checkpoint_number": str(checkpoint["number"]),
                "attempt": str(attempt), "evidence_hash": evidence_digest,
                "review_bundle": bundle_path})
            schema_path = os.path.join(directory, "verdict-schema.json")
            _m_files.secure_write(schema_path, _m_runtime.prompt_json_text(_m_verdicts.reviewer_verdict_schema(self.policy("verdict_format"))))
        else:
            prompt = _m_verdicts.render(self.template("reviewer.md"), {
                "contract": _m_runtime.prompt_json_text(self.role_contract("reviewer")), "requirements": reviewer["requirements"],
                "evidence_path": input_path, "state_dir": self.state_dir,
                "checkpoint": checkpoint["name"], "instruction": checkpoint["instruction"],
                "checkpoint_number": str(checkpoint["number"]),
                "attempt": str(attempt), "evidence_hash": evidence_digest,
                "repair_review": _m_runtime.prompt_json_text(evidence.get("repair_review")),
                "review_bundle": os.path.join(self.state_dir, evidence["review_bundle"]["path"])
                if evidence.get("review_bundle") else "not present (legacy evidence)"})
        prompt = self._reviewer_prompt_extras(prompt, allowed_refs, retry_feedback)
        prompt = _m_secret_guard.redact_text(prompt)
        return prompt, schema_path

    def _reviewer_prompt_extras(self, prompt, allowed_refs, retry_feedback):
        spec_sources = self.state.get("spec_sources") or []
        if int(self.policy("verdict_format")) == 2 and spec_sources:
            spec_block = "\n\n".join(
                f"--- VERBATIM SPEC {source['path']} sha256={source['sha256']} ---\n"
                f"{source['content']}\n--- END SPEC {source['path']} ---"
                for source in spec_sources)
            prompt += ("\n\nVERBATIM SPEC SOURCES (exact frozen specification text; authoritative over paraphrase):\n"
                       + spec_block)
        if self.state.get("confirmed_examples"):
            prompt += ("\n\nCONFIRMED WORKED EXAMPLES (verify executor tests exist with exactly these values; "
                       "a missing or altered test is a P1 finding):\n"
                       + _m_runtime.prompt_json_text(self.state["confirmed_examples"]))
        if self.state.get("deferred_row_ids"):
            prompt += ("\n\nDEFERRED MATRIX ROWS (explicitly deferred by owner; absence is not a finding):\n"
                       + _m_runtime.prompt_json_text(self.state["deferred_row_ids"]))
        if self.state.get("dismissed_findings"):
            dismissed_compact = [{"id": d.get("id"), "origin_id": d.get("origin_id"), "aliases": d.get("aliases"),
                                  "reason": d.get("reason"),
                                  "finding": (d.get("finding") or {}).get("location") or (d.get("finding") or {}).get("scenario")}
                                 for d in self.state["dismissed_findings"] if isinstance(d, dict)]
            prompt += ("\n\nOWNER DISMISSED FINDINGS (explicit owner decisions: these findings no longer block; "
                       "do NOT re-report them or duplicates; any repeat is non-blocking):\n"
                       + _m_runtime.prompt_json_text(dismissed_compact))
        prompt += self._accepted_phase0_findings_prompt_block()
        prompt += self._document_reviewer_section_text()
        if allowed_refs is not None:
            prompt += ("\n\nALLOWED OBSERVATION REFERENCES (copy observation.reference verbatim from this JSON array):\n"
                       + json.dumps(allowed_refs, ensure_ascii=False))
            if retry_feedback:
                prompt += ("\n\nPROTOCOL RETRY FEEDBACK (fix ONLY your verdict format/references or requestable "
                           "evidence, output ONE valid JSON object):\n" + str(retry_feedback))
        return prompt

    def _review_turn_cli_command(self, ctx, prompt, prompt_path):
        reviewer = ctx["reviewer"]
        reviewer_id = ctx["reviewer_id"]
        mode = ctx["mode"]
        directory = ctx["directory"]
        schema_path = ctx["schema_path"]
        reviewer_cli = _m_adapters_common.role_cli(reviewer, f"reviewer {reviewer_id}")
        output_path = None
        stdin_text = None
        reviewer_pi_session_dir = None
        reviewer_pi_session_id = None
        if reviewer_cli == "codex":
            output_path = os.path.join(directory, "verdict.fifo")
            command = list(reviewer["command"]) + [
                "--model", reviewer["model"], "-c", f'model_reasoning_effort="{reviewer["effort"]}"',
                "-c", f'model_provider="{reviewer["provider"]}"',
                "-c", 'cli_auth_credentials_store="auto"', "-c", 'sandbox_workspace_write.network_access=false',
                "--ignore-user-config", "--ignore-rules", "--strict-config", "--color", "never",
                "--sandbox", "read-only", "-C", self.repository,
            ]
            if not os.path.exists(os.path.join(self.repository, ".git")):
                command.append("--skip-git-repo-check")
            if mode == "one_shot":
                command += ["--disable", "shell_tool", "--output-schema", schema_path]
            command += ["--json", "--output-last-message", output_path, "-"]
            stdin_text = prompt
        elif reviewer_cli == "kimi":
            _m_adapters_kimi.ensure_kimi_thinking_effort(reviewer["home"], reviewer["effort"])
            profile_path = os.path.join(self.state_dir, f"reviewer-{reviewer_id}-agent.md")
            _m_files.secure_write(profile_path, "---\nname: supervised-delivery-reviewer\n"
                         "description: Read-only evidence reviewer\ntools:\n  - Read\n  - Grep\n  - Glob\n"
                         "disallowedTools:\n  - Shell\n  - Write\n  - Edit\n  - MultiEdit\n  - Agent\n"
                         "  - MCP\n  - WebSearch\n  - FetchURL\n---\nRead only the supplied evidence and repository.\n")
            command = list(reviewer["command"]) + [
                "--agent-file", profile_path, "-p", _m_runtime.prompt_argument(prompt, prompt_path, f"reviewer {reviewer_id}"),
                "--output-format", "stream-json", "--add-dir", self.state_dir,
                "--model", reviewer.get("model_alias", reviewer["model"])]
        else:
            reviewer_pi_session_dir = os.path.join(self.state_dir, "pi-sessions", f"reviewer-{reviewer_id}")
            os.makedirs(reviewer_pi_session_dir, mode=0o700, exist_ok=True)
            reviewer_pi_session_id = str(uuid.uuid4())
            command = list(reviewer["command"]) + _m_adapters_pi._pi_common_flags(reviewer)
            if mode == "one_shot":
                command += ["--no-tools", "--no-mcp"]
            else:
                command += ["--tools", "read,grep,find,ls", "--no-mcp"]
            command += ["--session-dir", reviewer_pi_session_dir, "--session-id", reviewer_pi_session_id]
            stdin_text = prompt
        return reviewer_cli, command, stdin_text, output_path, reviewer_pi_session_dir, reviewer_pi_session_id

    def _reviewer_codex_verdict(self, ctx, result):
        reviewer = ctx["reviewer"]
        reviewer_id = ctx["reviewer_id"]
        checkpoint = ctx["checkpoint"]
        attempt = ctx["attempt"]
        current_evidence = ctx["current_evidence"]
        evidence_digest = ctx["evidence_digest"]
        mode = ctx["mode"]
        allowed_refs = ctx["allowed_refs"]
        directory = ctx["directory"]
        verdict = None
        verdict_error = None
        aux_output = result.pop("aux_output", b"")
        stage = "verdict"
        try:
            with open(os.path.join(directory, "stdout.log"), "rb") as stream:
                stdout_bytes = stream.read()
            if result.get("output_truncated"):
                thread_id, response = _m_adapters_codex.parse_codex_bytes(stdout_bytes, b"")
                result["usage"] = response.get("usage")
                raise _m_errors.DeliveryError(f"reviewer {reviewer_id} output exceeded its bounded capture")
            try:
                thread_id, response = _m_adapters_codex.parse_codex_bytes(stdout_bytes, aux_output)
            except _m_errors.DeliveryError:
                thread_id, response = _m_adapters_codex.parse_codex_bytes(stdout_bytes, b"")
                result["usage"] = response.get("usage")
                raise
            result["usage"] = response.get("usage")
            stage = "identity"
            if thread_id in self.state["reviewer_thread_ids"] or thread_id == self.state.get("executor_session_id"):
                raise _m_errors.DeliveryError(f"reviewer {reviewer_id} reused a previous or executor thread")
            identity = _m_adapters_codex.verify_codex_rollout(thread_id, reviewer, self.repository)
            if identity.get("status") != "verified":
                raise _m_errors.DeliveryError(f"reviewer {reviewer_id} rollout identity is unavailable")
            stage = "verdict"
            if result["exit_code"] == 0 and (response["is_error"] or not response["completed"]):
                raise _m_errors.DeliveryError(f"reviewer {reviewer_id} needs one successful terminal Codex turn")
            aux_text = aux_output.decode("utf-8")
            if re.search(r"-----BEGIN [^-]*PRIVATE KEY-----", aux_text):
                raise _m_errors.DeliveryError("reviewer verdict contains private key material and was discarded")
            stage = "verdict"
            candidate = self.parse_reviewer_candidate_text(aux_text, f"reviewer {reviewer_id}",
                                                          checkpoint, attempt, evidence_digest)
            candidate = self.validate_reviewer_verdict(candidate, current_evidence, checkpoint, attempt,
                                                      evidence_digest, mode, allowed_refs=allowed_refs,
                                                      reviewer_id=reviewer_id)
            result["raw_verdict"] = copy.deepcopy(getattr(self, "_last_raw_verdict", None))
            result["late_findings"] = copy.deepcopy(getattr(self, "_last_late_findings", []))
            result["dismissed_repeats"] = copy.deepcopy(getattr(self, "_last_dismissed_repeats", []))
            stage = "identity"
            try:
                accepted_identity = _m_adapters_codex.verify_codex_rollout(thread_id, reviewer, self.repository)
            except _m_errors.DeliveryError as exc:
                raise _m_errors.DeliveryError(f"reviewer {reviewer_id} identity changed between review and acceptance") from exc
            if accepted_identity.get("identity_sha256") != identity["identity_sha256"]:
                raise _m_errors.DeliveryError(f"reviewer {reviewer_id} identity changed between review and acceptance")
            candidate["thread_id"] = thread_id
            candidate["identity_sha256"] = identity["identity_sha256"]
            self.state["reviewer_thread_ids"].append(thread_id)
            verdict = candidate
            result["thread_id"] = thread_id
            result["reviewer_identity"] = identity
            result["delegation_metrics"] = _m_adapters_codex.codex_delegation_metrics(
                identity["path"], os.path.join(directory, "stdout.log"), response.get("usage"), result["duration_seconds"])
            result["usage"] = response.get("usage")
        except (_m_errors.DeliveryError, UnicodeDecodeError) as exc:
            verdict = None
            verdict_error = str(exc)
            result["identity_error"] = stage == "identity"
            if "thread_id" in locals() and isinstance(thread_id, str):
                result["thread_id"] = thread_id
                try:
                    result["reviewer_identity"] = _m_adapters_codex.verify_codex_rollout(thread_id, reviewer, self.repository)
                except _m_errors.DeliveryError:
                    pass
        return verdict, verdict_error

    def review_phase(self, checkpoint):
        active = self.state["active_attempt"]
        evidence_path = os.path.join(self.state_dir, active["evidence"])
        if _m_files.sha256_file(evidence_path) != active["evidence_sha256"]:
            raise _m_errors.DeliveryError("published evidence changed before independent review")
        current_hash = hashlib.sha256(_m_runtime.json_text(self.snapshot_for(self.repository)).encode("utf-8")).hexdigest()
        if current_hash != active["evidence_tree_sha256"]:
            self.invalidate_active_evidence()
            self.state["phase"] = "checks"
            self.event("review_evidence_invalidated", checkpoint=checkpoint["number"])
            self.save()
            return
        completed = {review["id"] for review in active["reviews"]}
        if not completed:
            current = _m_files.load_json(evidence_path)
            if "review_bundle" not in current:
                if self.write_evidence(checkpoint) is None:
                    return
                evidence_path = os.path.join(self.state_dir, active["evidence"])
        if int(self.policy("verdict_format")) != 2:
            for reviewer in self.contract["reviewers"]:
                if reviewer["id"] in completed:
                    continue
                evidence_path = os.path.join(self.state_dir, active["evidence"])
                review = self.review_turn(reviewer, checkpoint, active["number"], evidence_path)
                active["reviews"].append(review)
                if self.write_evidence(checkpoint) is None:
                    return
                self.save()
            if self.write_evidence(checkpoint) is None:
                return
            self._note_external_review_round(checkpoint, active)
            self.state["phase"] = "evaluate"
            self.save()
            return

        self._select_reviewers_for_round(checkpoint, active)
        completed = {review["id"] for review in active["reviews"]}
        retries_map = active.setdefault("protocol_retries", {})
        modes_map = active.setdefault("reviewer_modes", {})
        errors_log = active.setdefault("protocol_errors", [])
        for reviewer in self.contract["reviewers"]:
            reviewer_id = reviewer["id"]
            if reviewer_id in completed:
                continue
            default_mode = reviewer.get("review_mode", "interactive")
            review = None
            retry_feedback = None
            force_new = False
            while True:
                mode = modes_map.get(reviewer_id, default_mode)
                evidence_path = os.path.join(self.state_dir, active["evidence"])
                if not force_new and mode == default_mode:
                    review = self.review_turn(reviewer, checkpoint, active["number"], evidence_path)
                else:
                    review = self.review_turn(reviewer, checkpoint, active["number"], evidence_path,
                                              force_new=force_new, retry_feedback=retry_feedback, mode_override=mode)
                verdict = review.get("verdict") if isinstance(review.get("verdict"), dict) else None
                verdict_error = review.get("verdict_error")
                if review.get("identity_error") and verdict is None:
                    active["reviews"].append(review)
                    self.write_evidence(checkpoint)
                    self.save()
                    raise _m_errors.DeliveryError(verdict_error or "reviewer identity verification failed")
                if verdict is not None and not verdict_error and verdict.get("verdict") in ("pass", "reject"):
                    active["reviews"].append(review)
                    self._record_review_late_findings(checkpoint, active, review)
                    if self.write_evidence(checkpoint) is None:
                        return
                    self.save()
                    break
                if verdict is not None and not verdict_error and verdict.get("verdict") == "needs_evidence":
                    outcome_kind = "needs_evidence"
                    detail = verdict.get("summary") or "reviewer requested missing evidence"
                    missing_items = copy.deepcopy(verdict.get("missing_evidence") or [])
                    diagnostic = {"reviewer_id": reviewer_id, "kind": "needs_evidence",
                                  "detail": detail[:2000], "missing_evidence": missing_items[:20]}
                    if mode == "one_shot":
                        modes_map[reviewer_id] = "interactive"
                        note = "Switched to interactive mode with Read/Grep/Glob tools: read the needed files directly and return valid JSON."
                    else:
                        note = "Use available tools to inspect requestable files and return pass/reject, or needs_evidence only if truly unreadable."
                    retry_feedback = json.dumps({"missing_evidence": missing_items, "summary": detail},
                                                ensure_ascii=False) + "\n" + note
                else:
                    outcome_kind = "format"
                    detail = verdict_error or "reviewer returned an invalid or unsupported verdict"
                    diagnostic = {"reviewer_id": reviewer_id, "kind": "format", "detail": detail[:2000]}
                    retry_feedback = detail + ("\nOutput ONE JSON object with exact required keys and observation.reference "
                                               "copied verbatim from ALLOWED OBSERVATION REFERENCES.")
                errors_log.append(diagnostic)
                if len(errors_log) > 20:
                    del errors_log[:-20]
                count = retries_map.get(reviewer_id, 0)
                if count >= 2:
                    owner_kind = "reviewer_evidence_blocked" if outcome_kind == "needs_evidence" \
                        else "reviewer_protocol_failed"
                    missing = (verdict or {}).get("missing_evidence") if outcome_kind == "needs_evidence" else []
                    self.state["phase"] = "awaiting_owner"
                    self.state["status"] = "awaiting_owner"
                    self.state["pending_owner_action"] = {
                        "kind": owner_kind, "reviewer_id": reviewer_id, "detail": detail,
                        "missing_evidence": copy.deepcopy(missing or [])}
                    self.event("reviewer_protocol_owner_stop", reviewer=reviewer_id,
                               reason=owner_kind, detail=detail[:2000])
                    self.save()
                    return
                retries_map[reviewer_id] = count + 1
                self.save()
                force_new = True
        if self.write_evidence(checkpoint) is None:
            return
        self._note_external_review_round(checkpoint, active)
        ev_doc = _m_files.load_json(os.path.join(self.state_dir, active["evidence"]))
        base_hash = hashlib.sha256(_m_runtime.json_text(self.reviewer_evidence(ev_doc)).encode("utf-8")).hexdigest()
        checkpoint["last_review_round"] = {
            "attempt": active["number"], "evidence_sha256": active.get("evidence_sha256"),
            "base_hash": base_hash, "tree_sha256": active.get("evidence_tree_sha256"),
            "verdicts": {r["id"]: (r.get("verdict") or {}).get("verdict")
                         for r in active["reviews"] if isinstance(r, dict) and r.get("verdict")},
            "pass_reviews": {r["id"]: copy.deepcopy(r) for r in active["reviews"]
                             if isinstance(r, dict) and (r.get("verdict") or {}).get("verdict") == "pass"},
        }
        self.state["phase"] = "evaluate"
        self.save()

    def _select_reviewers_for_round(self, checkpoint, active):
        if not self.policy("reviewers_by_size") or active.get("reviewer_round_selected"):
            return
        active["reviewer_round_selected"] = True
        last = checkpoint.get("last_review_round")
        if not isinstance(last, dict) or last.get("evidence_sha256") == active.get("evidence_sha256"):
            return
        verdicts = last.get("verdicts") or {}
        pass_reviews = last.get("pass_reviews") or {}
        reviewers = self.contract["reviewers"]
        rejectors = [r["id"] for r in reviewers if verdicts.get(r["id"]) == "reject"]
        passers = [r["id"] for r in reviewers if verdicts.get(r["id"]) == "pass"]
        if not rejectors or not passers:
            return
        exec_model = (self.contract.get("executor") or {}).get("model")
        model_by_id = {r["id"]: r.get("model") for r in reviewers}
        non_exec_passers = [rid for rid in passers if model_by_id.get(rid) != exec_model]
        chosen_passer = (non_exec_passers or passers)[0]
        to_run = set(rejectors) | {chosen_passer}
        already = {r.get("id") for r in active.get("reviews") or []}
        carried_ids = []
        for rid in passers:
            if rid in to_run or rid in already or rid not in pass_reviews:
                continue
            carried = copy.deepcopy(pass_reviews[rid])
            carried["carried"] = True
            carried["carried_from_evidence_sha256"] = (carried.get("verdict") or {}).get("evidence_sha256")
            carried["carried_from_tree_sha256"] = last.get("tree_sha256")
            active.setdefault("reviews", []).append(carried)
            carried_ids.append(rid)
        self.event("reviewers_repair_round_selected", to_run=sorted(to_run), carried=sorted(carried_ids))
        self.save()

    def _reviewers_acceptance_ok(self, active):
        reviews = active.get("reviews") or []
        by_id = {r.get("id"): r for r in reviews if isinstance(r, dict)}
        for reviewer in self.contract["reviewers"]:
            if reviewer.get("required", True) is False:
                continue
            rec = by_id.get(reviewer["id"])
            if not isinstance(rec, dict) or rec.get("exit_code") != 0 or rec.get("verdict_error") \
                    or (rec.get("verdict") or {}).get("verdict") != "pass":
                return False
        return not any(r.get("exit_code") != 0 or r.get("verdict_error")
                       or (r.get("verdict") or {}).get("verdict") != "pass" for r in reviews)

    def _note_external_review_round(self, checkpoint, active):
        checkpoint["external_review"] = True
        evidence_key = active.get("evidence_sha256")
        if checkpoint.get("last_review_round_evidence_sha256") != evidence_key:
            checkpoint["review_rounds"] = int(checkpoint.get("review_rounds") or 0) + 1
            checkpoint["last_review_round_evidence_sha256"] = evidence_key
            if checkpoint.get("first_review_pass") is None:
                checkpoint["first_review_pass"] = all(
                    r.get("exit_code") == 0 and not r.get("verdict_error")
                    and (r.get("verdict") or {}).get("verdict") == "pass"
                    for r in (active.get("reviews") or []))

    def _record_review_late_findings(self, checkpoint, active, review):
        late = review.get("late_findings") or []
        if not late:
            return
        bucket_map = self.state.setdefault("late_findings_map", {})
        attempt_num = active.get("number")
        for finding in late:
            entry = dict(finding) if isinstance(finding, dict) else {"actual": str(finding)}
            key = _m_verdicts.late_finding_key(entry)
            prev = bucket_map.get(key) or {}
            if prev.get("late_status"):
                entry["late_status"] = prev["late_status"]
            entry["checkpoint"] = checkpoint["number"]
            entry["attempt"] = attempt_num
            entry["reviewer"] = review.get("id")
            bucket_map[key] = entry
        self.state["late_findings"] = [bucket_map[k] for k in sorted(bucket_map)]
