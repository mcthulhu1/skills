"""Delivery mixin for review bundles, context sources and evidence payloads."""

import copy
import hashlib
import json
import os

from sd_engine.adapters import identity as _m_adapters_identity
from sd_engine import errors as _m_errors
from sd_engine import evidence as _m_evidence
from sd_engine import files as _m_files
from sd_engine import gitrepo as _m_gitrepo
from sd_engine import runtime as _m_runtime
from sd_engine import snapshots as _m_snapshots
from sd_engine import verdicts as _m_verdicts
from sd_engine import delta_lock as sd_delta_lock



class SingleEvidenceMixin:
    def review_text(self, path, include_contents=True):
        if not include_contents:
            return {"content": None, "content_status": "omitted_for_bundle_limit"}
        if os.path.islink(path) or not os.path.isfile(path):
            return {"content": None, "content_status": "not_regular_file"}
        size = os.path.getsize(path)
        if size > _m_runtime.MAX_REVIEW_FILE_BYTES:
            return {"content": None, "content_status": "oversized", "size": size}
        with open(path, "rb") as stream:
            data = stream.read()
        try:
            text = data.decode("utf-8")
        except UnicodeDecodeError:
            return {"content": None, "content_status": "binary_or_non_utf8", "size": size}
        return {"content": text, "content_status": "included", "size": size}

    def review_context_sources(self, include_contents=True):
        sources = []
        for path in self.contract["review_context"]["paths"]:
            absolute = path if os.path.isabs(path) else os.path.join(self.repository, path)
            record = {"path": path, "sha256": _m_files.sha256_file(absolute)}
            record.update(self.review_text(absolute, include_contents))
            sources.append(record)
        return sources

    def _last_evidence_attempt(self, checkpoint):
        for item in reversed(checkpoint.get("attempts") or []):
            if item.get("evidence") and item.get("evidence_sha256"):
                return item
        return None

    def repair_review_context(self, checkpoint, evidence):
        previous_attempt = self._last_evidence_attempt(checkpoint)
        if previous_attempt is None:
            return None
        previous_path = os.path.join(self.state_dir, previous_attempt["evidence"])
        if _m_files.optional_sha256_file(previous_path) != previous_attempt["evidence_sha256"]:
            raise _m_errors.DeliveryError("previous attempt evidence changed before repair review")
        previous = _m_files.load_json(previous_path)
        reviews = previous.get("reviews", []) if isinstance(previous.get("reviews"), list) else []
        verdicts = [item for item in reviews if isinstance(item.get("verdict"), dict)
                    and not item.get("verdict_error")
                    and item["verdict"].get("verdict") in ("pass", "reject")]
        verdict = verdicts[-1]["verdict"] if verdicts else None
        previous_bundle = previous.get("review_bundle")
        dismissed_aliases = _m_verdicts._dismissed_finding_aliases(self.state)
        prev_findings = []
        for item in (verdict.get("findings") or []) if verdict else []:
            if isinstance(item, dict) and ({item.get("id"), item.get("origin_id")} & dismissed_aliases):
                continue
            prev_findings.append(copy.deepcopy(item))
        previous_verdict = {"summary": verdict.get("summary"), "findings": prev_findings} if verdict else None

        open_findings = []
        prev_attempt_number = previous_attempt.get("number", len(checkpoint["attempts"]))
        seen_tracking = set()
        for entry in reviews:
            entry_verdict = entry.get("verdict") if isinstance(entry, dict) else None
            if not isinstance(entry_verdict, dict) or entry.get("verdict_error") \
                    or entry_verdict.get("verdict") != "reject":
                continue
            raw_findings = entry_verdict.get("findings")
            if not isinstance(raw_findings, list):
                continue
            id_counts = {}
            for finding in raw_findings:
                if isinstance(finding, dict) and isinstance(finding.get("id"), str) and finding["id"]:
                    id_counts[finding["id"]] = id_counts.get(finding["id"], 0) + 1
            used_locals = set()
            for index, finding in enumerate(raw_findings):
                explicit_id = ""
                if isinstance(finding, dict):
                    base = copy.deepcopy(finding)
                    explicit_id = finding.get("id") if isinstance(finding.get("id"), str) else ""
                    local = explicit_id if explicit_id and id_counts.get(explicit_id, 0) == 1 else str(index + 1)
                    base_local = local
                    suffix = 2
                    while local in used_locals:
                        local = f"{base_local}-{suffix}"
                        suffix += 1
                    used_locals.add(local)
                    if explicit_id and _m_verdicts.TRACKING_FINDING_ID_RE.match(explicit_id):
                        tracking_id = explicit_id
                        origin_id = finding.get("origin_id") or explicit_id
                    else:
                        tracking_id = f"{entry.get('id', 'reviewer')}:a{prev_attempt_number}:{local}"
                        origin_id = finding.get("origin_id") or explicit_id or None
                else:
                    text = str(finding)
                    base = {"severity": "P1", "spec_ref": "prior review", "file": "",
                            "scenario": "prior reviewer finding", "expected": "satisfy reviewer requirement",
                            "actual": text, "minimal_fix": text, "text": text}
                    origin_id = None
                    base_local = str(index + 1)
                    local = base_local
                    suffix = 2
                    while local in used_locals:
                        local = f"{base_local}-{suffix}"
                        suffix += 1
                    used_locals.add(local)
                    tracking_id = f"{entry.get('id', 'reviewer')}:a{prev_attempt_number}:{local}"
                if tracking_id in seen_tracking or tracking_id in dismissed_aliases \
                        or (origin_id and origin_id in dismissed_aliases) \
                        or (explicit_id and explicit_id in dismissed_aliases):
                    continue
                seen_tracking.add(tracking_id)
                base["origin_id"] = origin_id
                base["from_reviewer"] = entry.get("id")
                base["tracking_id"] = tracking_id
                base["id"] = tracking_id
                base["kind"] = "prior_open"
                open_findings.append(base)

        result = {"source_evidence": previous_attempt["evidence"],
                  "source_evidence_sha256": previous_attempt["evidence_sha256"],
                  "previous_verdict": previous_verdict,
                  "previous_correction": previous_attempt.get("correction"),
                  "previous_failures": copy.deepcopy(previous.get("failures", [])),
                  "full_review_required": not verdicts or not isinstance(previous_bundle, dict)
                  or previous_bundle.get("version") != 2,
                  "open_findings": open_findings, "artifacts": {}, "delta": {}, "delta_files": {}}

        def load_bundle_payload(meta):
            if not isinstance(meta, dict) or not meta.get("path"):
                return None
            cached = (self.state.get("review_bundle_payloads") or {}).get(meta["path"])
            if cached is not None:
                return cached
            path = meta["path"] if os.path.isabs(meta["path"]) else os.path.join(self.state_dir, meta["path"])
            return _m_files.load_json(path) if os.path.isfile(path) else None

        current_bundle = evidence.get("review_bundle")
        bundle = load_bundle_payload(previous_bundle)
        current = load_bundle_payload(current_bundle)
        if result["full_review_required"] or not isinstance(current_bundle, dict) \
                or current_bundle.get("version") != 2 or bundle is None or current is None \
                or bundle.get("review_requirements") != current.get("review_requirements"):
            result["full_review_required"] = True
            return result
        old_artifacts = {item["path"]: item for item in bundle.get("required_artifacts", [])}
        for item in current.get("required_artifacts", []):
            path = item["path"]
            old = old_artifacts.get(path)
            if old is not None:
                result["artifacts"][path] = {"sha256": old.get("sha256"), "content": old.get("content")}
        computed = sd_delta_lock.compute_repair_delta(bundle, current)
        result["delta"] = computed["delta"]
        result["delta_files"] = computed["delta_files"]
        for path, item in result["delta"].items():
            if not isinstance(item, dict) or item.get("status") != "reverted":
                continue
            roots = [getattr(self, "workspace_root", None), getattr(self, "repository", None)]
            for root in [r for i, r in enumerate(roots) if r and r not in roots[:i]]:
                candidate = os.path.join(root, path)
                if not os.path.isfile(candidate) or os.path.islink(candidate):
                    continue
                try:
                    with open(candidate, "rb") as stream:
                        raw = stream.read()
                    try:
                        item["content"] = raw.decode("utf-8")
                    except UnicodeDecodeError:
                        item["content"] = raw.decode("utf-8", errors="replace")
                    break
                except OSError:
                    continue
        prev_tree = previous.get("tree_sha256")
        cur_tree = evidence.get("tree_sha256") or (current.get("tree_sha256"))
        if not result["delta"] and prev_tree and cur_tree and prev_tree != cur_tree:
            raise _m_errors.DeliveryError("empty repair delta for changed tree")
        return result

    def artifact_refs(self, evidence, revision):
        bundle_path = evidence.get("review_bundle", {}).get("path")
        bundle = self.state.get("review_bundle_payloads", {}).get(bundle_path) \
            or (_m_files.load_json(os.path.join(self.state_dir, bundle_path)) if bundle_path else {})
        contents = {item["path"]: item for item in bundle.get("required_artifacts", [])}
        refs = []
        for item in evidence["artifacts"]:
            path = item["path"]
            content = contents.get(path, {})
            refs.append({"path": path, "sha256": item.get("sha256"),
                         "bytes": content.get("size"), "required": True,
                         "evidence_revision": revision, "exists": item["exists"]})
        return refs

    def evidence_gaps(self, evidence):
        gaps = list(self.contract["declared_evidence_gaps"])
        gaps.extend(evidence["failures"])
        bundle_path = evidence.get("review_bundle", {}).get("path")
        bundle = self.state.get("review_bundle_payloads", {}).get(bundle_path) \
            or (_m_files.load_json(os.path.join(self.state_dir, bundle_path)) if bundle_path else {})
        for group in ("changed_files", "required_artifacts", "context_sources"):
            for item in bundle.get(group, []):
                status = item.get("content_status")
                if status != "included":
                    gaps.append(f"{group}:{item['path']}:{status}")
        return sorted(set(gaps))

    def review_bundle_payload(self, evidence, include_contents=True):
        changed = []
        for item in evidence["changed_paths"]:
            record = {"path": item["path"], "before": item.get("before"), "after": item.get("after")}
            if (item.get("after") or {}).get("type") == "file":
                record.update(self.review_text(os.path.join(self.repository, item["path"]), include_contents))
            else:
                record.update({"content": None, "content_status": "not_present"})
            changed.append(record)
        checks = []
        for item in evidence["checks"]:
            record = {key: copy.deepcopy(item.get(key)) for key in
                      ("id", "argv", "cwd", "exit_code", "timed_out", "output_truncated",
                       "stdout_sha256", "stderr_sha256", "tree_sha256")}
            for stream_name in ("stdout", "stderr"):
                path = os.path.join(self.state_dir, item[stream_name])
                record[stream_name] = self.review_text(path, include_contents)
            checks.append(record)
        required_artifacts = []
        for path in self.contract["definition_of_done"]["artifacts"]:
            absolute = os.path.join(self.repository, path)
            record = {"path": path, "sha256": _m_files.optional_sha256_file(absolute)}
            record.update(self.review_text(absolute, include_contents))
            required_artifacts.append(record)
        return {
            "version": 2, "checkpoint": evidence["checkpoint"], "attempt": evidence["attempt"],
            "task": self.contract["task"],
            "review_requirements": [{"id": reviewer["id"], "requirements": reviewer["requirements"]}
                                    for reviewer in self.contract["reviewers"]],
            "tree_sha256": evidence["tree_sha256"],
            "contract_matrix": copy.deepcopy((getattr(self, "state", None) or {}).get("contract_matrix") or []),
            "changed_files": changed,
            "required_artifacts": required_artifacts,
            "context_sources": self.review_context_sources(include_contents),
            "tracked_diff": _m_gitrepo.git_output(self.repository, ["diff", "--no-ext-diff", "--no-textconv", "HEAD"]),
            "checks": checks,
            "required_changes": evidence["required_changes"],
            "artifacts": evidence["artifacts"],
            "git_status": evidence["git_status"],
            "launcher_verified": {
                "git_state": evidence["git_state"],
                "executor_failure": evidence["executor_failure"],
                "rollout_identity": evidence.get("rollout_identity"),
            },
            "review_boundary": "Launcher-verified facts are trusted; inspect omitted content and actual workspace when needed. "
                               "Do not re-audit launcher internals without a concrete anomaly.",
        }

    def write_review_bundle(self, evidence, attempt_directory, revision):
        payload = self.review_bundle_payload(evidence)
        text = _m_runtime.prompt_json_text(payload)
        if len(text.encode("utf-8")) > _m_runtime.MAX_REVIEW_BUNDLE_BYTES:
            payload = self.review_bundle_payload(evidence, include_contents=False)
            text = _m_runtime.prompt_json_text(payload)
        if len(text.encode("utf-8")) > _m_runtime.MAX_REVIEW_BUNDLE_BYTES:
            raise _m_errors.DeliveryError("review bundle exceeds its size limit even with contents omitted")
        path = os.path.join(self.state_dir, attempt_directory, f"review-bundle-{revision:02d}.json")
        if os.path.isfile(path):
            with open(path, encoding="utf-8") as stream:
                if stream.read() != text:
                    raise _m_errors.DeliveryError("review bundle changed for an unchanged evidence tree")
        else:
            _m_files.atomic_write_noreplace(path, text)
        self.state.setdefault("review_bundle_payloads", {})[_m_files.relative_path(path, self.state_dir)] = payload
        return {"path": _m_files.relative_path(path, self.state_dir), "sha256": _m_files.sha256_file(path),
                "bytes": os.path.getsize(path), "version": 2}

    def evidence_process(self, result):
        item = copy.deepcopy(result)
        for stream_name in ("stdout", "stderr"):
            if item.get(stream_name):
                digest_key = stream_name + "_sha256"
                actual = _m_files.sha256_file(os.path.join(self.state_dir, item[stream_name]))
                if item.get(digest_key) is not None and item[digest_key] != actual:
                    raise _m_errors.DeliveryError("a process log changed after its result was recorded")
                item[digest_key] = actual
        return item

    def verify_review_bundle(self, evidence):
        bundle = evidence.get("review_bundle")
        if bundle is None:
            return
        path = os.path.join(self.state_dir, bundle["path"])
        _m_files.ensure_inside(path, self.state_dir, "review bundle")
        if _m_files.optional_sha256_file(path) != bundle.get("sha256"):
            raise _m_errors.DeliveryError("review bundle content changed after evidence publication")

    def verify_evidence_logs(self, evidence):
        references = [
            (os.path.join(self.state_dir, evidence["executor_log"], "stdout.json"), evidence["executor_stdout_sha256"]),
            (os.path.join(self.state_dir, evidence["executor_log"], "stderr.log"), evidence["executor_stderr_sha256"]),
            (os.path.join(self.state_dir, evidence["executor_log"], "process.json"), evidence["executor_process_sha256"]),
        ]
        for lane in evidence.get("lanes") or []:
            if lane.get("executor_log"):
                if lane.get("executor_stdout_sha256"):
                    references.append((os.path.join(self.state_dir, lane["executor_log"], "stdout.json"),
                                       lane["executor_stdout_sha256"]))
                if lane.get("executor_stderr_sha256"):
                    references.append((os.path.join(self.state_dir, lane["executor_log"], "stderr.log"),
                                       lane["executor_stderr_sha256"]))
                if lane.get("executor_process_sha256"):
                    references.append((os.path.join(self.state_dir, lane["executor_log"], "process.json"),
                                       lane["executor_process_sha256"]))
        for item in evidence["checks"] + evidence["reviews"]:
            for stream_name in ("stdout", "stderr"):
                expected_key = stream_name + "_sha256"
                if expected_key not in item:
                    raise _m_errors.DeliveryError("published evidence lacks a process log hash")
                references.append((os.path.join(self.state_dir, item[stream_name]), item[expected_key]))
        for path, expected in references:
            if _m_files.optional_sha256_file(path) != expected:
                raise _m_errors.DeliveryError(f"process log content changed after evidence publication: {_m_files.relative_path(path, self.state_dir)}")
        self.verify_review_bundle(evidence)

    def verify_acceptance_identities(self, evidence):
        executor = self.contract["executor"]

        def session_dir_for(identity, fallback):
            path = identity.get("path") if isinstance(identity, dict) else None
            if isinstance(path, str) and path:
                return os.path.dirname(path)
            return fallback

        def verify_one(identity_record, fallback_session_dir):
            record = identity_record or {}
            sid = record.get("thread_id") or record.get("session_id")
            current = _m_adapters_identity.verify_role_identity(executor, sid, self.repository,
                                           session_dir=session_dir_for(record, fallback_session_dir))
            if current.get("status") != "verified" or current.get("identity_sha256") != record.get("identity_sha256"):
                raise _m_errors.DeliveryError("accepted executor rollout identity is missing or changed")

        verify_one(evidence.get("rollout_identity"), os.path.join(self.state_dir, "pi-sessions", "executor"))
        for lane in evidence.get("lanes") or []:
            lane_identity = lane.get("rollout_identity") or {}
            if lane_identity.get("status") != "verified":
                continue
            lane_dir = lane.get("session_dir")
            fallback = os.path.join(self.state_dir, lane_dir) if isinstance(lane_dir, str) and lane_dir \
                and not os.path.isabs(lane_dir) else lane_dir
            if not fallback:
                fallback = os.path.join(self.state_dir, "pi-sessions", f"executor-lane-{lane.get('index')}")
            verify_one(lane_identity, fallback)
        reviewers = {reviewer["id"]: reviewer for reviewer in self.contract["reviewers"]}
        for review in evidence.get("reviews", []):
            if review["id"] in reviewers:
                self.verify_saved_reviewer_identity(review, reviewers[review["id"]])

    def write_evidence(self, checkpoint):
        active = self.state["active_attempt"]
        current = self.snapshot_for(self.repository)
        current_hash = hashlib.sha256(_m_runtime.json_text(current).encode("utf-8")).hexdigest()
        if current_hash != active["evidence_tree_sha256"]:
            self.invalidate_active_evidence()
            self.state["phase"] = "checks"
            self.event("evidence_tree_changed_during_review", checkpoint=checkpoint["number"])
            self.save()
            return None
        status, _ = _m_gitrepo.git_status(self.repository)
        changes = [path for path in _m_snapshots.changed_paths(self.baseline, current)
                   if (current.get(path) or {}).get("type") != "dir"]
        revision = active["evidence_revision"] + 1
        path = os.path.join(self.state_dir, active["directory"], f"evidence-{revision:02d}.json")
        executor_process_path = os.path.join(self.state_dir, active["executor_log"], "process.json")
        executor_stdout_hash = active["executor_stdout_sha256"]
        executor_stderr_hash = active["executor_stderr_sha256"]
        saved_executor_process = active["executor_process"]
        if (saved_executor_process is not None) != os.path.isfile(executor_process_path):
            raise _m_errors.DeliveryError("executor process record is missing or appeared after interruption recovery")
        executor_process_hash = None
        if saved_executor_process is not None:
            with open(executor_process_path, "rb") as stream:
                executor_process_bytes = stream.read()
            executor_process_hash = hashlib.sha256(executor_process_bytes).hexdigest()
            try:
                executor_process = json.loads(executor_process_bytes.decode("utf-8"))
            except (UnicodeDecodeError, json.JSONDecodeError) as exc:
                raise _m_errors.DeliveryError("executor process record is not valid UTF-8 JSON") from exc
            if executor_process != saved_executor_process:
                raise _m_errors.DeliveryError("executor process record changed after its completion")
        if _m_files.optional_sha256_file(os.path.join(self.state_dir, active["executor_log"], "stdout.json")) \
                != executor_stdout_hash \
                or _m_files.optional_sha256_file(os.path.join(self.state_dir, active["executor_log"], "stderr.log")) \
                != executor_stderr_hash:
            raise _m_errors.DeliveryError("executor logs changed after interruption recovery")
        required_results = _m_verdicts.evaluate_required_changes(
            active.get("required_changes", checkpoint.get("required_changes", [])), self.baseline, self.repository)
        active["required_change_results"] = required_results
        active["required_change_failures"] = [
            item["path"] + ": " + item["reason"] for item in required_results if not item["pass"]]
        evidence = {
            "checkpoint": checkpoint["number"], "attempt": active["number"],
            "executor_failure": active["executor_failure"], "executor_log": active["executor_log"],
            "executor_stdout_sha256": executor_stdout_hash,
            "executor_stderr_sha256": executor_stderr_hash,
            "executor_process_sha256": executor_process_hash,
            "required_changes": required_results,
            "rollout_identity": (active.get("executor_process") or {}).get("rollout_identity"),
            "checks": [self.evidence_process(item) for item in active["checks"]],
            "artifacts": active["artifacts"], "reviews": [self.evidence_process(item) for item in active["reviews"]],
            "git_status": status, "git_state": _m_gitrepo.git_state(self.repository),
            "tree_sha256": active["evidence_tree_sha256"],
            "changed_paths": [{"path": path, "before": self.baseline.get(path), "after": current.get(path)} for path in changes],
            "diff_stat": _m_gitrepo.git_output(self.repository, ["diff", "--stat", "HEAD"]),
            "diff_numstat": _m_gitrepo.git_output(self.repository, ["diff", "--numstat", "HEAD"]),
        }
        self.state["test_line_counts"] = self.compute_test_line_counts()
        evidence["test_line_counts"] = copy.deepcopy(self.state["test_line_counts"])
        if active.get("parallel"):
            lane_evidence = []
            for lane in active.get("lanes", []):
                lane_session_dir = lane.get("session_dir")
                lane_evidence.append({
                    "index": lane.get("lane_index"), "executor_log": lane.get("executor_log"),
                    "executor_stdout_sha256": lane.get("executor_stdout_sha256"),
                    "executor_stderr_sha256": lane.get("executor_stderr_sha256"),
                    "executor_process_sha256": lane.get("executor_process_sha256"),
                    "rollout_identity": copy.deepcopy(lane.get("rollout_identity")),
                    "session_dir": _m_files.relative_path(lane_session_dir, self.state_dir) if lane_session_dir else None,
                    "executor_failure": lane.get("executor_failure"),
                    "required_change_failures": list(lane.get("required_change_failures") or []),
                })
            evidence["lanes"] = lane_evidence
            evidence["lane_evidence"] = copy.deepcopy(lane_evidence)
        evidence["failures"] = ([active["executor_failure"]] if active["executor_failure"] else []) \
            + list(active.get("required_change_failures", [])) \
            + [f"check {x['id']} exited {x['exit_code']}" for x in active["checks"] if x["exit_code"] != 0] \
            + [f"artifact missing: {x['path']}" for x in active["artifacts"] if not x["exists"]]
        for review in active["reviews"]:
            if review["exit_code"] != 0:
                evidence["failures"].append(f"reviewer {review['id']} exited {review['exit_code']}")
            if review["verdict_error"]:
                evidence["failures"].append(f"reviewer {review['id']} verdict invalid: {review['verdict_error']}")
            elif review["verdict"]["verdict"] == "reject":
                evidence["failures"].append(f"reviewer {review['id']} rejected: {review['verdict']['summary']}")
        evidence["deterministic_ok"] = self.base_ok(active) \
            and len(active["reviews"]) == len(self.contract["reviewers"]) \
            and self._reviewers_acceptance_ok(active) \
            and all(x["exit_code"] == 0 and not x["verdict_error"] and x["verdict"]["verdict"] == "pass"
                    for x in active["reviews"])
        legacy_reviews = False
        previous = None
        if active.get("evidence"):
            previous = _m_files.load_json(os.path.join(self.state_dir, active["evidence"]))
            self.verify_review_bundle(previous)
        if active["reviews"] and previous is not None:
            legacy_reviews = previous.get("review_bundle", {}).get("version") != 2
        if not legacy_reviews:
            evidence["review_bundle"] = self.write_review_bundle(evidence, active["directory"], revision)
        evidence["repair_review"] = self.repair_review_context(checkpoint, evidence)
        evidence["artifact_refs"] = self.artifact_refs(evidence, revision)
        violations = list(_m_evidence.evaluate_deterministic_review(self.repository, self.contract["deterministic_review"])) \
            + self._process_trace_violations()
        active["deterministic_review_violations"] = violations
        evidence["deterministic_review"] = {"violations": violations}
        evidence["failures"].extend(violations)
        evidence["evidence_gaps"] = self.evidence_gaps(evidence)
        evidence["deterministic_ok"] = self.base_ok(active) \
            and not active.get("deterministic_review_violations") \
            and len(active["reviews"]) == len(self.contract["reviewers"]) \
            and self._reviewers_acceptance_ok(active) \
            and all(x["exit_code"] == 0 and not x["verdict_error"] and x["verdict"]["verdict"] == "pass"
                    for x in active["reviews"])
        base_hash = hashlib.sha256(_m_runtime.json_text(self.reviewer_evidence(evidence)).encode("utf-8")).hexdigest()
        for review in active["reviews"]:
            if not review.get("carried") and review["verdict"] is not None \
                    and review["verdict"].get("evidence_sha256") != base_hash:
                raise _m_errors.DeliveryError("evidence content or log hashes changed after an independent review")
        if (evidence.get("rollout_identity") or {}).get("status") == "verified":
            self.verify_acceptance_identities(evidence)
        evidence_text = _m_runtime.json_text(evidence)
        if len(evidence_text.encode("utf-8")) > _m_runtime.MAX_EVIDENCE_BYTES:
            raise _m_errors.DeliveryError("persisted evidence exceeds its size limit")
        _m_files.atomic_write_noreplace(path, evidence_text)
        active["evidence"] = _m_files.relative_path(path, self.state_dir)
        active["evidence_revision"] = revision
        active["evidence_sha256"] = hashlib.sha256(evidence_text.encode("utf-8")).hexdigest()
        self.state["current_evidence"] = active["evidence"]
        self.state["current_evidence_document"] = evidence
        return evidence

    def reviewer_evidence(self, evidence):
        base = copy.deepcopy(evidence)
        base["reviews"] = []
        base["failures"] = ([base["executor_failure"]] if base["executor_failure"] else []) \
            + [item["path"] + ": " + item["reason"] for item in base.get("required_changes", []) if not item["pass"]] \
            + [f"check {item['id']} exited {item['exit_code']}" for item in base["checks"] if item["exit_code"] != 0] \
            + [f"artifact missing: {item['path']}" for item in base["artifacts"] if not item["exists"]]
        base["deterministic_ok"] = False
        if base.get("review_bundle"):
            base["review_bundle"] = {"sha256": base["review_bundle"]["sha256"],
                                     "bytes": base["review_bundle"]["bytes"]}
        if base.get("artifact_refs"):
            base["artifact_refs"] = [{key: value for key, value in ref.items() if key != "evidence_revision"}
                                     for ref in base["artifact_refs"]]
        base["evidence_gaps"] = self.evidence_gaps({**base, "failures": base["failures"]})
        return base
