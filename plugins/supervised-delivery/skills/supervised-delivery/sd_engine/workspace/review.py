"""WorkspaceDelivery mixin for workspace review turns and diff bases."""

import copy
import difflib
import hashlib
import os
import re
import shlex

from sd_engine.adapters import identity as _m_adapters_identity
from sd_engine import errors as _m_errors
from sd_engine import evidence as _m_evidence
from sd_engine import files as _m_files
from sd_engine import gitrepo as _m_gitrepo
from sd_engine import history as _m_history
from sd_engine import process as _m_process
from sd_engine import runtime as _m_runtime
from sd_engine import scope as _m_scope
from sd_engine import secret_guard as _m_secret_guard
from sd_engine import snapshots as _m_snapshots
from sd_engine import verdicts as _m_verdicts



class WorkspaceReviewMixin:
    def review_turn(self, reviewer, checkpoint, attempt, evidence_path, *args, **kwargs):
        if self.check_scope_drift_or_stop():
            raise _m_errors.ScopeOwnerStop("Branch or HEAD drift before reviewer turn; stopping with exit 5")
        return super().review_turn(reviewer, checkpoint, attempt, evidence_path, *args, **kwargs)

    def base_ok(self, active):
        cur_hashes = self.repo_tree_hashes_map()
        lanes_ok = all(not lane.get("executor_failure")
                       and (lane.get("rollout_identity") or {}).get("status") == "verified"
                       for lane in (active.get("lanes") or []))
        if not active.get("final_stage") and not active.get("lanes"):
            lanes_ok = False
        checks_ok = bool(active.get("checks")) and all(
            r.get("exit_code") == 0 and (r.get("repo_tree_hashes") or {}) == cur_hashes
            for r in active["checks"])
        return (lanes_ok and checks_ok and not active.get("executor_failure")
                and not active.get("required_change_failures")
                and not active.get("deterministic_review_violations")
                and not active.get("scope_violations_this_attempt")
                and all(x.get("exists") for x in active.get("artifacts") or []))

    def verify_evidence_logs(self, evidence):
        references = []
        if evidence.get("executor_log"):
            references.extend([
                (os.path.join(self.state_dir, evidence["executor_log"], "stdout.json"), evidence["executor_stdout_sha256"]),
                (os.path.join(self.state_dir, evidence["executor_log"], "stderr.log"), evidence["executor_stderr_sha256"]),
                (os.path.join(self.state_dir, evidence["executor_log"], "process.json"), evidence["executor_process_sha256"]),
            ])
        for lane in evidence.get("lanes") or []:
            if lane.get("executor_log"):
                references.extend([
                    (os.path.join(self.state_dir, lane["executor_log"], "stdout.json"), lane.get("executor_stdout_sha256")),
                    (os.path.join(self.state_dir, lane["executor_log"], "stderr.log"), lane.get("executor_stderr_sha256")),
                    (os.path.join(self.state_dir, lane["executor_log"], "process.json"), lane.get("executor_process_sha256")),
                ])
        for item in (evidence.get("checks") or []) + (evidence.get("reviews") or []):
            for stream_name in ("stdout", "stderr"):
                expected_key = stream_name + "_sha256"
                if expected_key not in item or not item.get(stream_name):
                    raise _m_errors.DeliveryError("published evidence lacks a process log hash")
                references.append((os.path.join(self.state_dir, item[stream_name]), item[expected_key]))
        seen = set()
        for path, expected in references:
            if path in seen:
                continue
            seen.add(path)
            if expected is None or _m_files.optional_sha256_file(path) != expected:
                raise _m_errors.DeliveryError(f"process log content changed after evidence publication: {path}")
        self.verify_review_bundle(evidence)

    def verify_acceptance_identities(self, evidence):
        executor = self.contract["executor"]

        def session_dir_for(identity, fallback):
            path = identity.get("path") if isinstance(identity, dict) else None
            if isinstance(path, str) and path:
                return os.path.dirname(path)
            return fallback

        seen_lanes = set()
        for lane in evidence.get("lanes") or []:
            lane_key = lane.get("repo")
            if lane_key in seen_lanes or not lane.get("rollout_identity"):
                continue
            seen_lanes.add(lane_key)
            record = lane["rollout_identity"]
            sid = record.get("thread_id") or record.get("session_id")
            fallback = lane.get("session_dir") or os.path.join(
                self.state_dir, "pi-sessions", f"executor-{self._repo_slug(lane_key or '')}")
            current = _m_adapters_identity.verify_role_identity(executor, sid, lane["cwd"], session_dir=session_dir_for(record, fallback))
            if current.get("status") != "verified" or current.get("identity_sha256") != record.get("identity_sha256"):
                raise _m_errors.DeliveryError(f"executor rollout identity changed for {lane_key}; nothing is accepted")
        reviewers = {reviewer["id"]: reviewer for reviewer in self.contract["reviewers"]}
        for review in evidence.get("reviews", []):
            if review["id"] in reviewers:
                self.verify_saved_reviewer_identity(review, reviewers[review["id"]])

    def review_bundle_payload(self, evidence, include_contents=True):
        changed = []
        for item in evidence["changed_paths"]:
            record = {"path": item["path"], "before": item.get("before"), "after": item.get("after")}
            abs_path = os.path.join(self.workspace_root, item["path"])
            current_view = self.review_text(abs_path, include_contents)
            record.update(current_view)
            scope_paths = sorted((r["repo"] for r in ((self.state.get("scope") or {}).get("repos") or [])),
                                 key=len, reverse=True)
            matched_repo = next((rp for rp in scope_paths if item["path"].startswith(rp + "/")), None)
            if matched_repo:
                repo_rel, inner_rel = matched_repo, item["path"][len(matched_repo) + 1:]
            else:
                repo_rel, inner_rel = item["path"].split("/", 1) if "/" in item["path"] else ("", item["path"])
            base_bytes = self._review_base_bytes_for(repo_rel, inner_rel) if include_contents else None
            base_text = base_bytes.decode("utf-8", errors="replace") if base_bytes is not None else ""
            if include_contents and isinstance(current_view.get("content"), str):
                after_lines = current_view["content"].splitlines()
                before_lines = base_text.splitlines() if base_text else []
                record["baseline_diff"] = "\n".join(
                    difflib.unified_diff(before_lines, after_lines, fromfile="baseline/" + item["path"],
                                         tofile=item["path"], lineterm=""))
            else:
                record["baseline_diff"] = None
            changed.append(record)
        checks = []
        for item in evidence["checks"]:
            record = {key: copy.deepcopy(item.get(key)) for key in
                      ("id", "argv", "cwd", "env", "exit_code", "timed_out", "output_truncated",
                       "stdout_sha256", "stderr_sha256", "tree_sha256")}
            for stream_name in ("stdout", "stderr"):
                record[stream_name] = self.review_text(os.path.join(self.state_dir, item[stream_name]), include_contents)
            checks.append(record)
        required_artifacts = []
        for item in evidence["artifacts"]:
            absolute = os.path.join(self.workspace_root, item["path"])
            record = {"path": item["path"], "sha256": _m_files.optional_sha256_file(absolute)}
            record.update(self.review_text(absolute, include_contents))
            required_artifacts.append(record)
        scope = (self.state.get("scope") or {}).get("repos") or []
        prior_passes = []
        for rel, pp in sorted((self.state.get("publish_passes") or {}).items()):
            prior_passes.append({k: copy.deepcopy(pp.get(k)) for k in
                                 ("repo", "artifact_version", "evidence_sha256", "review_bundle_sha256",
                                  "tree_sha256", "published", "published_head") if k in pp})
            prior_passes[-1]["repo"] = rel
        return {
            "version": 2, "checkpoint": evidence["checkpoint"], "attempt": evidence["attempt"],
            "task": self.contract["task"],
            "review_requirements": [{"id": reviewer["id"], "requirements": reviewer["requirements"]}
                                    for reviewer in self.contract["reviewers"]],
            "contract_matrix": copy.deepcopy(self.state.get("contract_matrix") or []),
            "confirmed_examples": copy.deepcopy(self.state.get("confirmed_examples") or []),
            "baseline_checks": {k: {"exit_code": v.get("exit_code"), "argv": v.get("argv"), "cwd": v.get("cwd")}
                                for k, v in (self.state.get("baseline_checks") or {}).items()},
            "tree_sha256": evidence["tree_sha256"],
            "changed_files": changed,
            "tracked_diff": "\n\n".join(c.get("baseline_diff") or "" for c in changed),
            "external_commits": self._external_commits_for_bundle(),
            "prior_publish_passes": prior_passes,
            "publish_review": bool(((self.state.get("active_attempt") or {}).get("publish_gate"))
                                   or ((self.state["checkpoints"][-1]).get("publish_gate")
                                       if self.state.get("checkpoints") else False)),
            "required_artifacts": required_artifacts,
            "context_sources": self.review_context_sources(include_contents),
            "checks": checks, "required_changes": evidence["required_changes"], "artifacts": evidence["artifacts"],
            "git_status": evidence["git_status"],
            "assumptions": copy.deepcopy(self.state.get("assumptions") or []),
            "spec_gaps": copy.deepcopy(self.state.get("spec_gaps") or []),
            "owner_accepted_phase0_findings": copy.deepcopy(self.state.get("accepted_phase0_findings") or []),
            "rule_sources": [{"path": r["path"], "content": r["content"]} if include_contents
                             else {"path": r["path"], "sha256": r["sha256"]}
                             for r in (self.state.get("rule_sources") or [])],
            "workspace_scope": [{"repo": r["repo"], "allowed_writes": r["allowed_writes"],
                                 "document_paths": list(r.get("document_paths") or [])} for r in scope],
            "coverage": evidence.get("coverage"),
            "executor_lane_identities": [
                {"repo": lane.get("repo"), "rollout_identity": lane.get("rollout_identity")}
                for lane in evidence.get("lanes") or []],
            "launcher_verified": {
                "git_states": evidence["git_state"],
                "executor_failure": evidence["executor_failure"],
            },
            "review_boundary": ("Launcher-verified facts (tests, hashes, scope diffs vs run baseline, coverage) are trusted. "
                                "Review cross-service correctness, spec compliance, and check for UNLISTED consumers/callers "
                                "of changed interfaces or response/error contracts across workspace repositories using Read/Grep. "
                                "Owner pre-existing dirty changes outside the baseline diff are out of scope."),
        }

    def write_review_bundle(self, evidence, attempt_directory, revision):
        payload = self.review_bundle_payload(evidence)
        text = _m_runtime.prompt_json_text(payload)
        if len(text.encode("utf-8")) > _m_runtime.MAX_REVIEW_BUNDLE_BYTES:
            payload = self.review_bundle_payload(evidence, include_contents=False)
            text = _m_runtime.prompt_json_text(payload)
        if len(text.encode("utf-8")) > _m_runtime.MAX_REVIEW_BUNDLE_BYTES:
            raise _m_errors.DeliveryError("workspace review bundle exceeds its size limit even with contents omitted")
        path = os.path.join(self.state_dir, attempt_directory, f"review-bundle-{revision:02d}.json")
        if os.path.isfile(path):
            with open(path, encoding="utf-8") as stream:
                if stream.read() != text:
                    raise _m_errors.DeliveryError("review bundle changed for an unchanged evidence tree")
        else:
            _m_files.atomic_write_noreplace(path, text)
        return {"path": _m_files.relative_path(path, self.state_dir), "sha256": _m_files.sha256_file(path),
                "bytes": os.path.getsize(path), "version": 2}

    def write_evidence(self, checkpoint):
        active = self.state["active_attempt"]
        current = self.snapshot_for()
        current_hash = hashlib.sha256(_m_runtime.json_text(current).encode("utf-8")).hexdigest()
        if current_hash != active.get("evidence_tree_sha256"):
            self.invalidate_active_evidence()
            self.state["phase"] = "checks"
            self.event("workspace_evidence_invalidated_tree_changed", checkpoint=checkpoint["number"])
            self.save()
            return None
        rb_baseline = self._review_base_combined_snapshot()
        changes = _m_snapshots.changed_paths(rb_baseline, current)
        changed_entries = [{"path": p, "before": rb_baseline.get(p), "after": current.get(p)}
                           for p in changes
                           if (current.get(p) or rb_baseline.get(p) or {}).get("type") != "dir"]
        lanes_for_evidence = active.get("lanes") or self.state.get("last_executor_lanes") or []
        lane_summaries = []
        for lane in lanes_for_evidence:
            lane_summaries.append({
                "repo": lane.get("repo"), "cwd": lane.get("cwd"), "executor_log": lane.get("executor_log"),
                "executor_stdout_sha256": lane.get("executor_stdout_sha256"),
                "executor_stderr_sha256": lane.get("executor_stderr_sha256"),
                "executor_process_sha256": lane.get("executor_process_sha256"),
                "rollout_identity": copy.deepcopy(lane.get("rollout_identity")),
                "executor_failure": lane.get("executor_failure"), "session_dir": lane.get("session_dir"),
            })
        first_lane = lane_summaries[0] if lane_summaries else None
        required_results = _m_verdicts.evaluate_required_changes(active.get("required_changes") or [],
                                                      rb_baseline, self.workspace_root)
        active["required_change_results"] = required_results
        active["required_change_failures"] = [item["path"] + ": " + item["reason"] for item in required_results
                                              if not item["pass"]]
        violations = list(_m_evidence.evaluate_deterministic_review(self.workspace_root, self.contract["deterministic_review"])) \
            + self._process_trace_violations()
        active["deterministic_review_violations"] = violations
        repo_hashes = self.repo_tree_hashes_map()
        coverage = _m_scope.compute_workspace_coverage(
            self.state, self.workspace_root, self.state["inventory"], rb_baseline, current,
            repo_hashes, self.state.get("check_results_latest") or {},
            self.contract["workspace_config"]["required_coverage_repos"],
            self.contract["workspace_config"]["required_coverage_spec_items"],
            required_dod_checks=self.effective_checks())
        evidence = {
            "checkpoint": checkpoint["number"], "attempt": active["number"],
            "executor_failure": active.get("executor_failure"),
            "executor_log": first_lane["executor_log"] if first_lane else None,
            "executor_stdout_sha256": first_lane.get("executor_stdout_sha256") if first_lane else None,
            "executor_stderr_sha256": first_lane.get("executor_stderr_sha256") if first_lane else None,
            "executor_process_sha256": first_lane.get("executor_process_sha256") if first_lane else None,
            "required_changes": required_results,
            "rollout_identity": first_lane.get("rollout_identity") if first_lane else None,
            "lanes": lane_summaries,
            "checks": [self.evidence_process(item) for item in active["checks"]],
            "artifacts": active["artifacts"],
            "reviews": [self.evidence_process(item) for item in active["reviews"]],
            "git_status": {e["repo"]: _m_gitrepo.repo_status_porcelain(e["cwd"]) if e.get("cwd") and os.path.isdir(e["cwd"])
                           else "" for e in
                           [{"repo": r["repo"], "cwd": os.path.realpath(os.path.join(self.workspace_root, r["repo"]))}
                            for r in self.state["scope"]["repos"]]},
            "git_state": {r["repo"]: _m_gitrepo.light_git_state(os.path.realpath(os.path.join(self.workspace_root, r["repo"])))
                          for r in self.state["scope"]["repos"]},
            "tree_sha256": current_hash,
            "changed_paths": changed_entries,
            "diff_stat": "\n".join(c["path"] for c in changed_entries),
            "diff_numstat": "",
            "deterministic_review": {"violations": violations},
            "coverage": coverage,
            "baseline_checks": copy.deepcopy(self.state.get("baseline_checks") or {}),
            "confirmed_examples": copy.deepcopy(self.state.get("confirmed_examples") or []),
        }
        self.state["test_line_counts"] = self.compute_test_line_counts()
        evidence["test_line_counts"] = copy.deepcopy(self.state["test_line_counts"])
        failures = ([evidence["executor_failure"]] if evidence["executor_failure"] else []) \
            + list(active["required_change_failures"]) \
            + [f"check {x['id']} exited {x['exit_code']}" for x in evidence["checks"] if x["exit_code"] != 0] \
            + [f"artifact missing: {x['path']}" for x in evidence["artifacts"] if not x["exists"]] \
            + list(coverage["errors"])
        for review in active["reviews"]:
            if review["exit_code"] != 0:
                failures.append(f"reviewer {review['id']} exited {review['exit_code']}")
            if review.get("verdict_error"):
                failures.append(f"reviewer {review['id']} verdict invalid: {review['verdict_error']}")
            elif review.get("verdict") and review["verdict"]["verdict"] == "reject":
                failures.append(f"reviewer {review['id']} rejected: {review['verdict']['summary']}")
        evidence["failures"] = sorted(set(failures))
        evidence["deterministic_ok"] = self.base_ok(active) and coverage["ok"] and not violations
        revision = active["evidence_revision"] + 1
        if not (active.get("reviews") and active.get("evidence")):
            evidence["review_bundle"] = self.write_review_bundle(evidence, active["directory"], revision)
        elif active.get("evidence"):
            previous_evidence = _m_files.load_json(os.path.join(self.state_dir, active["evidence"]))
            evidence["review_bundle"] = previous_evidence.get("review_bundle")
        else:
            evidence["review_bundle"] = self.write_review_bundle(evidence, active["directory"], revision)
        self.verify_review_bundle(evidence)
        if self._last_evidence_attempt(checkpoint) is not None:
            evidence["repair_review"] = self.repair_review_context(checkpoint, evidence)
        else:
            evidence["repair_review"] = None
        evidence["artifact_refs"] = self.artifact_refs(evidence, revision)
        evidence["evidence_gaps"] = self.evidence_gaps(evidence)
        base_hash = hashlib.sha256(_m_runtime.json_text(self.reviewer_evidence(evidence)).encode("utf-8")).hexdigest()
        for review in active["reviews"]:
            if not review.get("carried") and review["verdict"] is not None \
                    and review["verdict"].get("evidence_sha256") != base_hash:
                raise _m_errors.DeliveryError("evidence content or log hashes changed after an independent review")
        self.verify_acceptance_identities(evidence)
        evidence_text = _m_runtime.json_text(evidence)
        if len(evidence_text.encode("utf-8")) > _m_runtime.MAX_EVIDENCE_BYTES:
            raise _m_errors.DeliveryError("persisted workspace evidence exceeds its size limit")
        path = os.path.join(self.state_dir, active["directory"], f"evidence-{revision:02d}.json")
        _m_files.atomic_write_noreplace(path, evidence_text)
        active["evidence"] = _m_files.relative_path(path, self.state_dir)
        active["evidence_revision"] = revision
        active["evidence_sha256"] = hashlib.sha256(evidence_text.encode("utf-8")).hexdigest()
        self.state["current_evidence"] = active["evidence"]
        self.save()
        return evidence

    def phase_evaluate(self, checkpoint):
        active = self.state["active_attempt"]
        if self.state.get("late_batch_active") and active.get("reviews"):
            rc_late = self._finish_late_findings_batch_round(checkpoint)
            if rc_late is not None:
                return rc_late
            active = self.state["active_attempt"]
            if active is None or not active.get("evidence"):
                self.state["phase"] = "checks"
                self.state["status"] = "running"
                self.save()
                return None
        current_hash = hashlib.sha256(_m_runtime.json_text(self.snapshot_for()).encode("utf-8")).hexdigest()
        if current_hash != active.get("evidence_tree_sha256"):
            self.invalidate_active_evidence()
            self.state["phase"] = "checks"
            self.state["status"] = "running"
            self.save()
            return None
        evidence_path = os.path.join(self.state_dir, active["evidence"])
        if not active.get("evidence_sha256") or _m_files.optional_sha256_file(evidence_path) != active["evidence_sha256"]:
            raise _m_errors.DeliveryError("published workspace evidence changed before evaluation")
        evidence = _m_files.load_json(evidence_path)
        self.verify_evidence_logs(evidence)
        coverage = _m_scope.compute_workspace_coverage(
            self.state, self.workspace_root, self.state["inventory"],
            self._review_base_combined_snapshot(), self.snapshot_for(),
            self.repo_tree_hashes_map(), self.state.get("check_results_latest") or {},
            self.contract["workspace_config"]["required_coverage_repos"],
            self.contract["workspace_config"]["required_coverage_spec_items"],
            required_dod_checks=self.effective_checks())
        cur_hashes = self.repo_tree_hashes_map()
        done_check_ids = {r.get("id") for r in (active.get("checks") or [])}
        checks_ok = bool(active.get("checks")) and not (set(active.get("check_ids") or []) - done_check_ids) and all(
            r.get("exit_code") == 0 and (r.get("repo_tree_hashes") or {}) == cur_hashes for r in active["checks"])
        bmf_ids = sorted({c for row in (self.state.get("scope") or {}).get("repos") or []
                          for c in (row.get("baseline_may_fail") or [])}) \
            if not checkpoint.get("publish_gate") and checkpoint.get("final", True) else []
        latest_checks = self.state.get("check_results_latest") or {}
        bmf_red = [cid for cid in bmf_ids if not (
            latest_checks.get(cid) and latest_checks[cid].get("exit_code") == 0
            and (latest_checks[cid].get("repo_tree_hashes") or {}) == cur_hashes)]
        reviewers_ok = self._reviewers_acceptance_ok(active) and len(active.get("reviews") or []) == len(self.contract["reviewers"]) and all(
            r.get("exit_code") == 0 and not r.get("verdict_error") and (r.get("verdict") or {}).get("verdict") == "pass"
            for r in (active.get("reviews") or []))
        required_failures = active.get("required_change_failures") or []
        deterministic_violations = list(_m_evidence.evaluate_deterministic_review(
            self.workspace_root, self.contract["deterministic_review"])) + self._process_trace_violations()
        missing_artifacts = [a["path"] for a in (active.get("artifacts") or []) if not a.get("exists")]
        if checks_ok and reviewers_ok and not bmf_red and not active.get("executor_failure") \
                and not required_failures and not deterministic_violations and not missing_artifacts:
            if checkpoint.get("publish_gate"):
                return self.complete_publish_review_pass(checkpoint, evidence)
            if not coverage["ok"]:
                self.state.update({"status": "awaiting_owner", "phase": "awaiting_owner",
                                   "pending_owner_action": {
                                       "kind": "coverage_notes_required", "errors": coverage["errors"],
                                       "coverage_rows": coverage["rows"]}})
                self.event("coverage_notes_required", errors=coverage["errors"])
                self.save()
                return 5
            if self._maybe_start_test_ratio_prompt(checkpoint) == "started":
                return None
            gate = self._late_findings_before_completion(checkpoint, "evaluate")
            if gate == "started":
                return None
            return self.finish_workspace_completed(evidence, coverage)

        lines = []
        for review in active.get("reviews") or []:
            verdict = review.get("verdict")
            if not isinstance(verdict, dict) or verdict.get("verdict") != "reject":
                continue
            lines.append(f"Reviewer {review.get('id')}: {verdict.get('summary', '')}".rstrip())
            for finding in verdict.get("findings") or []:
                if isinstance(finding, dict):
                    lines.append(f"[{finding.get('id')}] ({finding.get('severity')}, {finding.get('spec_ref')}, "
                                 f"{finding.get('file')}): {finding.get('expected')} -> {finding.get('actual')}; "
                                 f"fix: {finding.get('minimal_fix')}")
                else:
                    lines.append(str(finding))
        for err in coverage["errors"]:
            lines.append("Coverage: " + err)
        for item in required_failures:
            lines.append("Required change failed: " + str(item))
        for item in deterministic_violations:
            lines.append("Deterministic review violation: " + str(item))
        for item in missing_artifacts:
            lines.append("Missing required artifact: " + str(item))
        for cid in bmf_red:
            lines.append(f"Check {cid} is listed in baseline_may_fail and must be green at completion")
        if not lines:
            lines = self._check_failure_text(active).splitlines()
        correction = _m_runtime.utf8_byte_prefix("\n".join(lines), 32000)
        targets = self.target_repos_for_review_findings(active)
        self.reject_workspace_attempt(checkpoint, correction, "review_or_coverage_reject", targets,
                                      active.get("evidence"), active.get("evidence_sha256"))
        return None

    def target_repos_for_review_findings(self, active):
        scope_paths = [r["repo"] for r in self.state["scope"]["repos"]]
        matched = []
        for review in active.get("reviews") or []:
            verdict = review.get("verdict") or {}
            if verdict.get("verdict") != "reject":
                continue
            for finding in verdict.get("findings") or []:
                if not isinstance(finding, dict):
                    continue
                fpath = str(finding.get("file") or "").split(":", 1)[0].strip()
                for cand in (fpath, os.path.relpath(os.path.realpath(os.path.join(self.workspace_root, fpath)),
                                                   os.path.realpath(self.workspace_root))
                             if fpath else ""):
                    hits = [rp for rp in scope_paths if cand == rp or cand.startswith(rp + "/")]
                    if hits:
                        best = max(hits, key=len)
                        if best not in matched:
                            matched.append(best)
        return sorted(matched) if matched else sorted(set(active.get("target_repos") or scope_paths))

    def _external_commits_for_bundle(self):
        external = []
        scope = (self.state.get("scope") or {}).get("repos") or []
        for entry in scope:
            repo_rel = entry["repo"]
            base_meta = self._review_base_meta(repo_rel)
            base_head = base_meta.get("head_sha")
            repo_abs = os.path.realpath(os.path.join(self.workspace_root, repo_rel))
            cur_head = _m_gitrepo.repo_head_commit(repo_abs)
            if not base_head or not cur_head or base_head == cur_head:
                continue
            proc = _m_process.local_process(["git", "-C", repo_abs, "diff", "--name-only", "-z", base_head, cur_head],
                                 check=False)
            if proc.returncode != 0:
                continue
            for p in sorted({x for x in proc.stdout.decode("utf-8", "replace").split("\0") if x}):
                if not _m_snapshots.allowed(p, entry.get("allowed_writes") or []) and not _m_secret_guard.secret_file_path(p):
                    external.append({"repo": repo_rel, "path": p, "from_sha": base_head, "to_sha": cur_head,
                                     "authored_by_delivery": False})
        return sorted(external, key=lambda item: (item["repo"], item["path"]))

    def _verify_completion_review_invariant(self, evidence):
        current = self.snapshot_for()
        current_hash = hashlib.sha256(_m_runtime.json_text(current).encode("utf-8")).hexdigest()
        if current_hash != evidence.get("tree_sha256"):
            raise _m_errors.DeliveryError("refusing completion: current workspace differs from reviewed evidence tree")
        rb_snap = self._review_base_combined_snapshot()
        expected_paths = {p for p in _m_snapshots.changed_paths(rb_snap, current)
                          if (current.get(p) or rb_snap.get(p) or {}).get("type") != "dir"}
        bundle_meta = evidence.get("review_bundle") or {}
        bundle_path = bundle_meta.get("path")
        full_path = bundle_path if bundle_path and os.path.isabs(bundle_path) \
            else os.path.join(self.state_dir, bundle_path or "")
        bundle = _m_files.load_json(full_path) if bundle_path and os.path.isfile(full_path) else {}
        listed = {c["path"] for c in (bundle.get("changed_files") or []) if isinstance(c, dict) and c.get("path")}
        if listed != expected_paths or bundle.get("tree_sha256") != evidence.get("tree_sha256"):
            missing = sorted(expected_paths - listed)
            extra = sorted(listed - expected_paths)
            raise _m_errors.DeliveryError(f"refusing completion: reviewed bundle does not list exact review_base changes "
                                f"(missing={missing[:20]}, extra={extra[:20]})")

    def complete_publish_review_pass(self, checkpoint, evidence):
        active = self.state["active_attempt"]
        repo_hashes = self.repo_tree_hashes_map()
        passes = self.state.setdefault("publish_passes", {})
        queue = self.state.setdefault("publish_queue", [])
        ready_repos = []
        for repo_rel in checkpoint["repos"]:
            inner_changed = self._changed_inner_for_review_base(repo_rel)
            if not inner_changed:
                self.state["repo_progress"][repo_rel] = {"status": "completed"}
                continue
            repo_snap = self._repo_snapshot(repo_rel)
            passes[repo_rel] = {
                "repo": repo_rel, "files": inner_changed,
                "repo_snapshot": repo_snap,
                "repo_tree_sha256": repo_hashes.get(repo_rel),
                "evidence": active.get("evidence"), "evidence_sha256": active.get("evidence_sha256"),
                "review_bundle": copy.deepcopy(evidence.get("review_bundle")),
                "review_bundle_sha256": (evidence.get("review_bundle") or {}).get("sha256"),
                "tree_sha256": evidence.get("tree_sha256"),
                "base_head_sha": self._review_base_meta(repo_rel).get("head_sha"),
                "reviewed_at": _m_runtime.utcnow(), "published": False,
            }
            if repo_rel not in queue:
                queue.append(repo_rel)
            ready_repos.append(repo_rel)
        self.state["repo_progress"].update(
            {rel: {"status": "awaiting_publish"} for rel in queue if rel in passes})
        if not queue:
            self.state["active_attempt"] = None
            self.state["correction_repos"] = None
            self.state["pending_correction"] = None
            self.state["phase"] = "plan"
            self.state["status"] = "running"
            self.save()
            return None
        next_repo = sorted(queue)[0]
        scope_entry = next(r for r in self.state["scope"]["repos"] if r["repo"] == next_repo)
        title = scope_entry.get("commit_title") or (
            f"feat: publish {next_repo}" if next_repo.isascii() else "Publish library change")
        if self.policy("independent_blockers"):
            for rel in sorted(set(queue)):
                rentry = next(r for r in self.state["scope"]["repos"] if r["repo"] == rel)
                rtitle = rentry.get("commit_title") or (
                    f"feat: publish {rel}" if rel.isascii() else "Publish library change")
                rec_cmd = _m_runtime.launcher_command(
                    ["record-publish", "--state-dir", self.state_dir, "--repo", rel,
                     "--artifact-version", "VERSION", "--apply"])
                self._upsert_open_blocker({
                    "key": f"publish_required:{rel}", "kind": "publish_required", "repo": rel,
                    "files": passes[rel]["files"], "commit_title": rtitle,
                    "reviewed_evidence_sha256": passes[rel]["evidence_sha256"],
                    "reviewed_tree_sha256": passes[rel]["repo_tree_sha256"],
                    "affected_repos": [rel],
                    "blocked_repos": _m_scope.blocker_dependent_repos(self.state["scope"]["repos"], [rel]),
                    "command": rec_cmd,
                    "detail": f"Commit and publish the reviewed {rel} change, then run this command with the real "
                              "artifact version instead of VERSION (record-publish --dry-run or omitting the confirm "
                              "digest prints the digest to confirm)."})
            self.state.update({"active_attempt": None, "pending_correction": None, "correction_repos": None})
            if self._unblocked_pending_repos():
                self.state.update({"phase": "plan", "status": "running"})
                self.save()
                return None
            self.state["phase"] = "plan"
            return self._present_open_blockers_stop()
        self.state.update({"phase": "awaiting_owner", "status": "awaiting_owner",
                           "pending_owner_action": {
                               "kind": "publish_required", "repo": next_repo,
                               "files": passes[next_repo]["files"], "commit_title": title,
                               "reviewed_evidence_sha256": passes[next_repo]["evidence_sha256"],
                               "reviewed_tree_sha256": passes[next_repo]["repo_tree_sha256"],
                           }})
        self.event("publish_required", repo=next_repo)
        self.save()
        return 5

    def _publish_content_matches_review(self, repo_rel, pass_record):
        repo_abs = os.path.realpath(os.path.join(self.workspace_root, repo_rel))
        repo_snap = pass_record.get("repo_snapshot") or {}
        mismatches = []
        for inner in pass_record.get("files") or []:
            reviewed_rec = repo_snap.get(inner)
            full = os.path.join(repo_abs, inner)
            work_bytes = None
            if os.path.isfile(full) and not os.path.islink(full):
                with open(full, "rb") as stream:
                    work_bytes = stream.read()
            head_bytes = self._read_commit_file_bytes(repo_abs, "HEAD", inner)
            if reviewed_rec is None:
                if work_bytes is not None or head_bytes is not None:
                    mismatches.append({"path": inner, "reason": "file exists but was absent at review"})
                continue
            if reviewed_rec.get("type") == "file":
                if work_bytes is None or hashlib.sha256(work_bytes).hexdigest() != reviewed_rec.get("sha256"):
                    mismatches.append({"path": inner, "reason": "worktree content differs from reviewed content"})
                if head_bytes is None or hashlib.sha256(head_bytes).hexdigest() != reviewed_rec.get("sha256"):
                    mismatches.append({"path": inner, "reason": "committed HEAD content differs from reviewed content"})
            elif work_bytes != head_bytes:
                mismatches.append({"path": inner, "reason": "worktree differs from HEAD for non-regular entry"})
        return (not mismatches), mismatches

    def write_owner_handover(self):
        plan_repos = []
        script_lines = ["#!/usr/bin/env bash", "set -euo pipefail", ""]
        scope_map = {r["repo"]: r for r in self.state["scope"]["repos"]}
        handover_rows = []
        any_add = False
        for repo_rel in sorted(scope_map):
            entry = scope_map[repo_rel]
            base_meta = self._review_base_meta(repo_rel)
            baseline_snap = self._review_base_snapshot(repo_rel)
            current_snap = self._repo_snapshot(repo_rel)
            inner_changed = sorted(
                inner for inner in set(baseline_snap) | set(current_snap)
                if baseline_snap.get(inner) != current_snap.get(inner)
                and (current_snap.get(inner) or baseline_snap.get(inner) or {}).get("type") != "dir"
                and not _m_secret_guard.secret_file_path(inner) and not _m_snapshots.contains_git_segment(inner))
            if not inner_changed:
                continue
            repo_abs = os.path.realpath(os.path.join(self.workspace_root, repo_rel))
            staged_files = []
            for inner in inner_changed:
                full = os.path.join(repo_abs, inner)
                work_bytes = None
                if os.path.isfile(full) and not os.path.islink(full):
                    with open(full, "rb") as stream:
                        work_bytes = stream.read()
                head_bytes = self._read_commit_file_bytes(repo_abs, "HEAD", inner)
                if work_bytes != head_bytes:
                    staged_files.append(inner)
            task_first = self.contract["task"].splitlines()[0].strip()
            default_title = task_first[:72] if (task_first.isascii() and re.search(r"[A-Za-z]", task_first)) \
                else "Update repository files"
            title = entry.get("commit_title") or default_title
            if "\n" in title or "\r" in title or not title.isascii():
                title = default_title
            shown_branch = entry.get("expected_branch") or _m_gitrepo.repo_branch_name(repo_abs) or "current"
            pre_dirty_included = sorted(set(base_meta.get("pre_dirty_paths") or []) & set(inner_changed))
            plan_repos.append({"repo": repo_rel, "service": repo_rel, "branch": shown_branch,
                               "from_branch": entry["base_branch"], "commit_title": title,
                               "files": inner_changed, "staged_files": staged_files,
                               "pre_dirty_included": pre_dirty_included})
            handover_rows.append({"service": repo_rel, "branch": shown_branch,
                                  "from_branch": entry["base_branch"], "commit_title": title})
            if staged_files:
                any_add = True
                script_lines.append(f"# {repo_rel}: branch {shown_branch}")
                script_lines.append(f"git -C {shlex.quote(repo_abs)} add -- " + " ".join(shlex.quote(p) for p in staged_files))
                script_lines.append(f"git -C {shlex.quote(repo_abs)} commit -m {shlex.quote(title)}")
                script_lines.append("")
        if not any_add:
            script_lines.append('echo "No changed files to commit." >&2')
        return plan_repos, script_lines, handover_rows

    def record_non_scope_status_deltas(self):
        baseline_status = self.state.get("non_scope_status_baseline") or {}
        for rel, prior in baseline_status.items():
            current = _m_gitrepo.repo_status_porcelain(os.path.realpath(os.path.join(self.workspace_root, rel)))
            if current != prior:
                self.state.setdefault("external_status_deltas", {})[rel] = {
                    "observed_by": "phase_boundary_check", "observed_at": _m_runtime.utcnow(),
                    "before": prior, "after": current,
                }

    def finish_workspace_completed(self, evidence, coverage):
        self.state["test_line_counts"] = self.compute_test_line_counts()
        self._verify_completion_review_invariant(evidence)
        self.record_non_scope_status_deltas()
        plan_repos, script_lines, handover_rows = self.write_owner_handover()
        script_path = os.path.join(self.state_dir, "owner-commit.sh")
        script_text = "\n".join(script_lines) + "\n"
        _m_files.atomic_write(script_path, script_text)
        os.chmod(script_path, 0o700)
        _m_process.local_process(["bash", "-n", script_path], check=True)
        plan_doc = {"workspace_root": self.workspace_root, "generated_at": _m_runtime.utcnow(), "repos": plan_repos,
                    "script": script_path, "note": "Launcher never executes this script; owner reviews and runs it.",
                    "test_line_counts": copy.deepcopy(self.state.get("test_line_counts") or {})}
        _m_files.atomic_json(os.path.join(self.state_dir, "owner-commit-plan.json"), plan_doc)
        self.state["coverage_table"] = coverage["rows"]
        self.state["coverage_ok"] = True
        self.state["handover_table"] = handover_rows
        self.state["status"] = "completed"
        self.state["phase"] = "completed"
        self.state["completed_at"] = _m_runtime.utcnow()
        self.state["pending_findings_structured"] = []
        self.state["pending_owner_action"] = None
        summary_doc = _m_history.session_summary(self.state, self.contract.get("task"), contract=self.contract)
        summary_doc.update({"coverage_table": coverage["rows"], "coverage_ok": True,
                            "workspace_repos": [r["repo"] for r in self.state["scope"]["repos"]],
                            "handover_table": handover_rows, "assumptions": self.state.get("assumptions") or [],
                            "spec_gaps": self.state.get("spec_gaps") or [],
                            "external_status_deltas": self.state.get("external_status_deltas") or {},
                            "test_line_counts": copy.deepcopy(self.state.get("test_line_counts") or {}),
                            "architect_dispute_decisions": copy.deepcopy(
                                self.state.get("architect_dispute_decisions") or [])})
        _m_files.atomic_json(os.path.join(self.state_dir, "session-summary.json"), summary_doc)
        self.save()
        self.event("completed", workspace_repos=len(self.state["scope"]["repos"]))
        try:
            _m_history.record_run_history(summary_doc, self.source_repository)
        except (_m_errors.DeliveryError, OSError) as exc:
            self.event("run_history_record_failed", error=str(exc))
        return 0
