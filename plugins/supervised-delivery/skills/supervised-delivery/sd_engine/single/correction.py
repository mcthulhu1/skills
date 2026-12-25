"""Delivery mixin for correction rounds and repair attempts."""

import copy
import hashlib
import json
import os
import shlex

from sd_engine import errors as _m_errors
from sd_engine import files as _m_files
from sd_engine import history as _m_history
from sd_engine import runtime as _m_runtime
from sd_engine import secret_guard as _m_secret_guard
from sd_engine import verdicts as _m_verdicts
from sd_engine import disputes as sd_disputes



class SingleCorrectionMixin:
    def _bump_correction_round(self, checkpoint):
        rounds = int(checkpoint.get("correction_rounds") or 0) + 1
        checkpoint["correction_rounds"] = rounds
        return rounds

    def _correction_cap_reached(self, rounds):
        return bool(self.policy("correction_cap") and rounds >= self.max_attempts_per_checkpoint())

    def _convergence_tree_hash(self, root_dir):
        return hashlib.sha256(_m_runtime.json_text(self.snapshot_for(root_dir)).encode("utf-8")).hexdigest()

    def _dispute_and_unchanged_check(self, root_dir, response_text, executor_failed, active):
        if not self.policy("review_convergence"):
            return False
        dismissed_aliases = _m_verdicts._dismissed_finding_aliases(self.state)
        last_rej = [f for f in (self.state.get("last_rejected_findings") or [])
                    if isinstance(f, dict) and isinstance(f.get("id"), str) and f["id"]
                    and f["id"] not in dismissed_aliases
                    and not (f.get("origin_id") and f["origin_id"] in dismissed_aliases)]
        known = {f["id"]: f for f in last_rej}
        origin_index = {}
        for f in last_rej:
            oid = f.get("origin_id")
            if isinstance(oid, str) and oid:
                origin_index.setdefault(oid, set()).add(f["id"])
        if response_text and known:
            parsed = sd_disputes.parse_finding_disputes(response_text)
            malformed = list(parsed["malformed"])
            upheld = set(self.state.get("upheld_disputed_ids") or []) | set(self.state.get("upheld_disputed_aliases") or [])
            valid = []
            seen_ids = set()
            for d in parsed["disputes"]:
                rid = d["id"]
                if rid in upheld:
                    continue
                if rid in known:
                    canon_id = rid
                elif rid in origin_index:
                    if len(origin_index[rid]) != 1:
                        malformed.append({"raw": rid,
                                          "reason": "ambiguous raw finding id; use the exact finding tracking ID"})
                        continue
                    canon_id = next(iter(origin_index[rid]))
                else:
                    malformed.append({"raw": rid, "reason": "unknown disputed finding id (use tracking ID)"})
                    continue
                if canon_id in upheld:
                    continue
                if canon_id in seen_ids:
                    malformed.append({"raw": rid, "reason": "duplicate disputed finding id"})
                    continue
                ok, err, verified = sd_disputes.verify_dispute_evidence(d["evidence"], root_dir)
                if not ok:
                    malformed.append({"raw": rid, "reason": err or "evidence verification failed"})
                    continue
                seen_ids.add(canon_id)
                d_verified = dict(d, id=canon_id, evidence=verified)
                valid.append(d_verified)
            if malformed:
                bucket = self.state.setdefault("malformed_dispute_markers", [])
                for item in malformed:
                    entry = dict(item)
                    entry["at"] = _m_runtime.utcnow()
                    bucket.append(entry)
            if valid:
                disputed_ids = {d["id"] for d in valid}
                undisputed_ids = sorted(set(known) - disputed_ids)
                dispute_items = [{"id": d["id"], "origin_id": known[d["id"]].get("origin_id"),
                                  "finding": copy.deepcopy(known[d["id"]]),
                                  "dispute": d} for d in valid]
                self.state["pending_dispute_context"] = {"undisputed_ids": undisputed_ids}
                self.state.setdefault("dispute_history", []).append(
                    {"ids": sorted(disputed_ids), "count": len(disputed_ids), "at": _m_runtime.utcnow()})
                self.state["pending_owner_action"] = {
                    "kind": "finding_dispute", "disputes": dispute_items,
                    "undisputed_ids": undisputed_ids,
                    "malformed_disputes": copy.deepcopy(self.state.get("malformed_dispute_markers") or []),
                    "command": f"resolve-findings --state-dir {self.state_dir} --file <resolutions.json>"}
                self.state["status"] = "awaiting_owner"
                self.state["phase"] = "awaiting_owner"
                self.event("finding_dispute_stop", ids=sorted(disputed_ids))
                self.save()
                return True
        last_tree = self.state.get("last_rejected_tree_sha256")
        if not executor_failed and last_tree:
            current_tree = self._convergence_tree_hash(root_dir)
            if current_tree == last_tree:
                self.state["pending_owner_action"] = {
                    "kind": "unchanged_tree_after_reject", "tree_sha256": current_tree,
                    "message": ("Executor returned an unchanged tree after a rejection and no valid dispute; "
                                "owner review requested instead of paying for an identical review."),
                    "command": f"run --state-dir {self.state_dir}"}
                self.state["status"] = "awaiting_owner"
                self.state["phase"] = "awaiting_owner"
                if self.state.get("workspace_root"):
                    clean_map = self.state.get("repo_clean_executor_tree") or {}
                    for rel in (self.state.get("correction_repos")
                                or [r["repo"] for r in (self.state.get("scope") or {}).get("repos") or []]):
                        clean_map.pop(rel, None)
                self.event("unchanged_tree_after_reject_stop")
                self.save()
                return True
        return False

    def _accepted_phase0_findings_prompt_block(self):
        items = (self.state or {}).get("accepted_phase0_findings") or []
        if not items:
            return ""
        return ("\n\nOWNER ACCEPTED PHASE 0 FINDINGS (explicit owner decisions accepting these unresolved Phase 0 "
                "findings with their reasons; authoritative for scope and review):\n" + _m_runtime.prompt_json_text(items))

    def _mixed_document_target_paths(self):
        if self.contract.get("deliverable_kind") != "mixed":
            return []
        out = []
        for row in ((self.state or {}).get("scope") or {}).get("repos") or []:
            repo = row.get("repo") or ""
            for p in row.get("document_paths") or []:
                full = p if (repo and p.startswith(repo + "/")) else (f"{repo}/{p}" if repo else p)
                if full not in out:
                    out.append(full)
        return out

    def _document_executor_section_text(self):
        if self.contract.get("deliverable_kind", "code") not in ("document", "mixed"):
            return ""
        text = (
            "\n\nDOCUMENT DELIVERABLE RULES:\n"
            "- Know the reader and the decision or action the document supports. Put the conclusion first.\n"
            "- Take every fact, number, name, command and version from a source that was opened. "
            "Mark unknowns as unknown.\n"
            "- Separate fact, inference and proposal. Keep one term per concept.\n"
            "- Follow the project's own template, language and neighbouring documents.\n"
            "- Remove repetition, filler and history of how the text was written.\n"
            "- Reread the whole document once as its reader, and check it against the code and other documents "
            "it describes.\n")
        targets = self._mixed_document_target_paths()
        if targets:
            text += "- Workspace mixed document_paths (apply the document rules to these files): " + ", ".join(targets) + "\n"
        return text

    def _document_reviewer_section_text(self):
        if self.contract.get("deliverable_kind", "code") not in ("document", "mixed"):
            return ""
        text = (
            "\n\nDOCUMENT REVIEW CRITERIA:\n"
            "- Blocking: a false or unsupported statement, a contradiction with spec, code or itself, "
            "a missing required row, an instruction that cannot be followed.\n"
            "- Not blocking: wording, tone, order, length and formatting preferences (put in notes; "
            "never reject for them).\n")
        targets = self._mixed_document_target_paths()
        if targets:
            text += "- Apply these criteria to workspace document_paths: " + ", ".join(targets) + "\n"
        return text

    def max_attempts_per_checkpoint(self):
        return self.contract["budgets"].get("max_attempts_per_checkpoint", 3)

    def build_deterministic_correction(self, active, evidence):
        lines = ["Deterministic verification rejected this attempt without reviewer or controller calls. "
                 "Fix ALL causes below in the same stage and rerun the checks before finishing:"]

        def log_excerpt(relative):
            if not relative:
                return ""
            path = os.path.join(self.state_dir, relative)
            _m_files.ensure_inside(path, self.state_dir, "check log")
            try:
                size = os.path.getsize(path)
                with open(path, "rb") as stream:
                    if size > 65536:
                        stream.seek(size - 65536)
                    data = stream.read(65536)
            except OSError:
                return ""
            text = _m_secret_guard.redact_text(data.decode("utf-8", "replace"))
            nonempty = [line for line in text.splitlines() if line.strip()][-40:]
            return "\n".join(nonempty)[-4000:]

        if active.get("executor_failure"):
            lines.append(f"- executor failure: {active['executor_failure']}")
        rollout_status = (evidence.get("rollout_identity") or {}).get("status")
        if rollout_status != "verified":
            lines.append(f"- rollout identity status is {rollout_status!r}, expected 'verified'")
        for lane in active.get("lanes") or []:
            lane_status = (lane.get("rollout_identity") or {}).get("status")
            if lane_status != "verified" or lane.get("executor_failure"):
                lines.append(f"- parallel lane {lane.get('lane_index', lane.get('index'))} failure: "
                             f"{lane.get('executor_failure') or 'rollout status ' + str(lane_status)}")
        excerpts = []
        for item in active.get("checks") or []:
            if item.get("exit_code") != 0:
                lines.append(f"- check {item.get('id')} exited {item.get('exit_code')} (expected 0)")
                for stream_name in ("stdout", "stderr"):
                    excerpt = log_excerpt(item.get(stream_name))
                    if excerpt:
                        excerpts.append(f"  {stream_name} tail ({item.get('id')}):\n{excerpt}")
        for item in active.get("artifacts") or []:
            if not item.get("exists"):
                lines.append(f"- missing required artifact: {item.get('path')}")
        for failure in active.get("required_change_failures") or []:
            lines.append(_m_runtime.utf8_byte_prefix(f"- required_change failure: {failure}", 2000))
        if not active.get("required_change_failures"):
            for item in evidence.get("required_changes") or []:
                if not item.get("pass"):
                    lines.append(_m_runtime.utf8_byte_prefix(f"- required_change failure: {item.get('path')}: {item.get('reason')}", 2000))
        violations = active.get("deterministic_review_violations")
        if violations is None:
            violations = (evidence.get("deterministic_review") or {}).get("violations") or []
        for violation in violations:
            lines.append(_m_runtime.utf8_byte_prefix(f"- deterministic_review violation: {violation}", 2000))
        if len(lines) == 1 and not excerpts:
            for failure in evidence.get("failures") or []:
                lines.append(_m_runtime.utf8_byte_prefix(f"- {failure}", 2000))
        if len(lines) == 1 and not excerpts:
            lines.append("- base_ok is false; inspect published evidence and logs.")
        budget = 32000
        selected = [_m_runtime.utf8_byte_prefix("\n".join(lines), budget)]
        used = len(selected[0].encode("utf-8"))
        for excerpt in excerpts:
            remaining = budget - used - 1
            if remaining <= 0:
                break
            piece = _m_runtime.utf8_byte_prefix(excerpt, min(remaining, 6000))
            if not piece or used + len(piece.encode("utf-8")) + 1 > budget:
                continue
            selected.append(piece)
            used += len(piece.encode("utf-8")) + 1
        return "\n".join(selected)

    def record_product_rejection(self, checkpoint, evidence_sha256, correction, decision_source):
        if self._late_batch_abort_to_stop(checkpoint, "Checks failed during the late findings batch round."):
            return None
        unresolved = next((item for item in self.state.get("intents", [])
                           if item.get("external")
                           and item.get("status") in ("intended", "started", "reconciliation_required")
                           and not self.retry_allowed(item["directory"])), None)
        if unresolved is not None:
            raise _m_errors.DeliveryError(f"owner reconciliation is required for unresolved external intent "
                                f"{unresolved['intent_id']}; no new external call will be made")
        active = self.state["active_attempt"]
        evidence = self.state.get("current_evidence_document")
        if evidence is None or self.state.get("current_evidence") != active.get("evidence"):
            evidence = _m_files.load_json(os.path.join(self.state_dir, self.state["current_evidence"]))
        correction = correction if isinstance(correction, str) and correction.strip() \
            else self.correction_for(evidence, {})
        repeat_note = self._repeat_gap_notes_text()
        if repeat_note:
            correction = correction + "\n\n" + repeat_note
        structured = _m_verdicts.structured_rejected_findings(
            {"reviews": evidence.get("reviews") or [], "checks": evidence.get("checks") or [],
             "deterministic_review_violations": (evidence.get("deterministic_review") or {}).get("violations") or []},
            self.state_dir)
        attempt = {"number": active["number"], "decision": "rejected",
                   "evidence": self.state["current_evidence"], "evidence_sha256": evidence_sha256,
                   "tree_sha256": evidence.get("tree_sha256") or active.get("evidence_tree_sha256"),
                   "review_summary": _m_history.attempt_review_summary(evidence),
                   "correction": correction, "decision_source": decision_source,
                   "structured_findings": copy.deepcopy(structured)}
        next_state = copy.deepcopy(self.state)
        next_cp = next_state["checkpoints"][-1]
        next_cp["attempts"].append(attempt)
        rounds = int(next_cp.get("correction_rounds") or 0) + 1
        next_cp["correction_rounds"] = rounds
        next_state.update({"active_attempt": None, "pending_correction": correction,
                           "pending_findings_structured": structured,
                           "pending_controller_decision": None,
                           "last_rejected_findings": copy.deepcopy(structured),
                           "last_rejected_tree_sha256": attempt.get("tree_sha256")
                           or self._convergence_tree_hash(self.repository)})
        if self._correction_cap_reached(rounds) or (not self.policy("correction_cap")
                                                  and attempt["number"] >= self.max_attempts_per_checkpoint()):
            used_val = rounds if self.policy("correction_cap") else attempt["number"]
            next_state.update({"phase": "executor", "status": "blocked_budget",
                               "pending_owner_action": {
                                   "kind": "budget_amendment", "budget": "max_attempts_per_checkpoint",
                                   "used": str(used_val), "required": str(used_val + 1)}})
        else:
            next_state.update({"phase": "executor", "status": "awaiting_correction"})
        self.state = next_state
        self.event("checkpoint_rejected", checkpoint=checkpoint["number"], attempt=attempt["number"],
                   decision_source=decision_source, correction=correction)
        self.save()

    def correction_for(self, evidence, response):
        if response.get("action") == "fail":
            active = self.state["active_attempt"]
            unmet = [item for item in evidence.get("required_changes", []) if not item["pass"]]
            detail = response["reason"]
            if unmet:
                detail += "; unmet required_changes: " + "; ".join(item["path"] + ": " + item["reason"] for item in unmet)
            attempt = {"number": active["number"], "decision": "failed", "evidence": self.state["current_evidence"],
                       "evidence_sha256": active["evidence_sha256"], "tree_sha256": evidence["tree_sha256"],
                       "review_summary": _m_history.attempt_review_summary(evidence),
                       "correction": detail, "unmet_items": unmet}
            self.state["checkpoints"][-1]["attempts"].append(attempt)
            self.state.update({"pending_controller_decision": None, "pending_correction": None,
                               "phase": "failed", "status": "failed"})
            self.event("checkpoint_failed", checkpoint=self.state["current_checkpoint"], reason=detail)
            self.save()
            raise _m_errors.DeliveryError(detail)
        if response.get("action") == "reject":
            return response["correction"]
        failures = "; ".join(evidence["failures"]) or "controller accepted without a verified executor attempt"
        evidence_path = os.path.join(self.state_dir, self.state["current_evidence"])
        return f"The checkpoint was rejected by deterministic verification. Inspect {evidence_path} and its logs. " \
               "Correct exactly these failures in the same stage, then rerun the relevant checks: " + failures

    def _open_late_p1(self):
        resolved_keys = self.state.get("late_findings_resolved_keys") or {}
        out = []
        seen = set()
        for item in self.state.get("late_findings") or []:
            if not isinstance(item, dict) or item.get("severity") not in (None, "P1"):
                continue
            if item.get("late_status") in ("fixed", "accepted", "returned"):
                continue
            key = _m_verdicts.late_finding_key(item)
            if key in resolved_keys or key in seen:
                continue
            seen.add(key)
            out.append(item)
        return out

    def _late_findings_before_completion(self, checkpoint, resume_phase):
        open_items = self._open_late_p1()
        if self.state.get("late_findings_round_done") or not open_items:
            return "proceed"
        batch = [copy.deepcopy(x) for x in open_items]
        lines = ["LATE P1 FINDINGS BATCH (single extra round before completion). Fix each finding below, "
                 "or dispute it with a verified dispute marker and concrete evidence. Afterwards checks and "
                 "one delta review run once; no further late batch round will start."]
        for it in batch:
            lines.append(f"- id={it.get('id')} file={it.get('file') or it.get('location') or ''} "
                         f"expected={it.get('expected')} actual={it.get('actual')} fix={it.get('minimal_fix')}")
        self.state["late_findings_round_done"] = True
        self.state["late_findings_batch_items"] = batch
        self.state["late_batch_active"] = True
        self.state["late_batch_resume_phase"] = resume_phase
        self.state["pending_correction"] = "\n".join(lines)
        self.state["pending_findings_structured"] = []
        self.state.pop("last_rejected_tree_sha256", None)
        self.state.pop("pending_dispute_context", None)
        self.state["pending_owner_action"] = None
        prev_active = self.state.get("active_attempt") or {}
        prev_num = prev_active.get("number")
        attempts = checkpoint.setdefault("attempts", [])
        if prev_num and (not attempts or attempts[-1].get("number") != prev_num):
            attempts.append({"number": prev_num, "decision": "accepted",
                             "evidence": prev_active.get("evidence") or self.state.get("current_evidence"),
                             "evidence_sha256": prev_active.get("evidence_sha256"),
                             "tree_sha256": prev_active.get("evidence_tree_sha256"),
                             "decision_source": "late_findings_batch_pre_completion", "review_summary": []})
        self.state["active_attempt"] = None
        self.state["pending_instruction"] = checkpoint.get("instruction") or self.contract.get("task")
        self.state["status"] = "running"
        if isinstance(self, _m_runtime.late.WorkspaceDelivery):
            self.state["pending_completion"] = False
            self.state["correction_repos"] = list(checkpoint.get("repos") or
                [r["repo"] for r in (self.state.get("scope") or {}).get("repos") or []])
            checkpoint["run_mode"] = "targeted"
            clean_map = self.state.get("repo_clean_executor_tree") or {}
            for rel in self.state["correction_repos"]:
                clean_map.pop(rel, None)
        else:
            self.state["pending_completion"] = False
        self.state["phase"] = "executor"
        self.event("late_findings_batch_round_started", count=len(batch))
        self.save()
        return "started"

    def _late_batch_executor_texts(self, active):
        texts = []
        for d in ([os.path.join(self.state_dir, active.get("executor_log") or "")]
                  + [os.path.join(self.state_dir, lane.get("directory") or "")
                     for lane in (active.get("lanes") or []) if isinstance(lane, dict)]):
            for name in ("last-message.txt", "process.json"):
                p = os.path.join(d, name)
                if os.path.isfile(p):
                    try:
                        with open(p, encoding="utf-8") as fh:
                            raw = fh.read()[-200000:]
                    except OSError:
                        continue
                    if name.endswith(".json"):
                        try:
                            doc = json.loads(raw)
                            raw = str((doc.get("executor_response") or {}).get("result") or "") + "\n" + raw
                        except ValueError:
                            pass
                    texts.append(raw)
        return "\n".join(texts)

    def _late_findings_stop(self, unresolved, resume_phase, extra_note=""):
        entries = []
        used_ids = set()
        for item in unresolved:
            uid = _m_verdicts.late_finding_key(item)
            base_uid = uid or "late-1"
            suffix = 2
            while uid in used_ids:
                uid = f"{base_uid}-{suffix}"
                suffix += 1
            used_ids.add(uid)
            entries.append({"id": uid, "origin_id": item.get("origin_id"),
                            "finding": copy.deepcopy(item),
                            "dispute": {"id": uid, "reason": "Unresolved late P1 after single batch round"}})
        self.state["pending_owner_action"] = {
            "kind": "late_findings_decision",
            "disputes": entries,
            "late_findings": copy.deepcopy(unresolved),
            "resume_phase": resume_phase,
            "detail": ("Unresolved late P1 findings remain after the single late-findings batch round and delta "
                       "review. Decide each via resolve-findings: decision 'accept' (or 'dismiss') with a reason "
                       "accepts and completes; 'return' (or 'uphold') returns it to the executor. "
                       + (extra_note or "")),
            "command": f"resolve-findings --state-dir {shlex.quote(self.state_dir)} --file <resolutions.json>",
        }
        self.state.pop("late_batch_active", None)
        self.state["status"] = "awaiting_owner"
        self.state["phase"] = "awaiting_owner"
        self.state["pending_correction"] = None
        self.state["correction_repos"] = None
        self.event("late_findings_decision_stop", count=len(entries))
        self.save()

    def _late_batch_abort_to_stop(self, checkpoint, note):
        if not self.state.get("late_batch_active"):
            return False
        unresolved = self._open_late_p1() or copy.deepcopy(self.state.get("late_findings_batch_items") or [])
        self._late_findings_stop(unresolved, self.state.get("late_batch_resume_phase") or "evaluate", extra_note=note)
        return True

    def _finish_late_findings_batch_round(self, checkpoint):
        active = self.state.get("active_attempt") or {}
        reported_keys = set()
        any_not_pass = False
        for r in active.get("reviews") or []:
            v = r.get("verdict") or {}
            if r.get("exit_code") != 0 or r.get("verdict_error") or v.get("verdict") != "pass":
                any_not_pass = True
            for lf in r.get("late_findings") or []:
                if isinstance(lf, dict) and lf.get("severity") in (None, "P1"):
                    reported_keys.add(_m_verdicts.late_finding_key(lf))
        batch_items = self.state.get("late_findings_batch_items") or []
        batch_by_key = {_m_verdicts.late_finding_key(it): it for it in batch_items}
        disputed_keys = set()
        parsed_disp = sd_disputes.parse_finding_disputes(self._late_batch_executor_texts(active))
        raw_by_id = {str(it.get("id")): k for k, it in batch_by_key.items() if it.get("id") is not None}
        for d in parsed_disp.get("disputes") or []:
            did = d.get("id")
            if did in batch_by_key:
                disputed_keys.add(did)
            elif did in raw_by_id:
                disputed_keys.add(raw_by_id[did])
        unresolved = []
        unresolved_keys = set()
        for key, item in batch_by_key.items():
            if key in reported_keys or key in disputed_keys or any_not_pass:
                unresolved.append(item)
                unresolved_keys.add(key)
        for item in self._open_late_p1():
            k = _m_verdicts.late_finding_key(item)
            if k in reported_keys and k not in unresolved_keys:
                unresolved.append(item)
                unresolved_keys.add(k)
        resolved_map = self.state.setdefault("late_findings_resolved_keys", {})
        for item in batch_items:
            k = _m_verdicts.late_finding_key(item)
            if k not in unresolved_keys:
                resolved_map[k] = {"resolution": "fixed", "at": _m_runtime.utcnow()}
        for entry in self.state.get("late_findings") or []:
            if isinstance(entry, dict) and resolved_map.get(_m_verdicts.late_finding_key(entry), {}).get("resolution") == "fixed":
                entry["late_status"] = "fixed"
        self.state.pop("late_batch_active", None)
        self.state["pending_correction"] = None
        self.state["pending_findings_structured"] = []
        self.state["correction_repos"] = None
        if unresolved:
            attempts = checkpoint.setdefault("attempts", [])
            if active.get("number") and (not attempts or attempts[-1].get("number") != active["number"]):
                attempts.append({"number": active["number"], "decision": "rejected",
                                 "evidence": active.get("evidence") or self.state.get("current_evidence"),
                                 "evidence_sha256": active.get("evidence_sha256"),
                                 "tree_sha256": active.get("evidence_tree_sha256"),
                                 "correction": "Unresolved late P1 findings after batch review.",
                                 "decision_source": "late_findings_decision", "review_summary": []})
            self._late_findings_stop(unresolved, "evaluate")
            return 5
        self.event("late_findings_batch_round_cleared")
        self.state["phase"] = "evaluate"
        self.save()
        return None
