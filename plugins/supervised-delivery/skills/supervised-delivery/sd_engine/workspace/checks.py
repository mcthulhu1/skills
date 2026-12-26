"""WorkspaceDelivery mixin for workspace check execution and workdirs."""

import copy
import hashlib
import os

from sd_engine import errors as _m_errors
from sd_engine import files as _m_files
from sd_engine import process as _m_process
from sd_engine import runtime as _m_runtime
from sd_engine import usage as _m_usage
from sd_engine import verdicts as _m_verdicts
from sd_engine import document_checks as sd_document_checks



class WorkspaceChecksMixin:
    def _scope_repo_entries(self):
        scope = (self.state or {}).get("scope")
        if isinstance(scope, dict) and scope.get("repos") is not None:
            return scope["repos"]
        return getattr(self, "_prospective_scope_rows", None) or []

    def check_workdir(self, check):
        scope_paths = {r["repo"] for r in self._scope_repo_entries()}
        cwd_rel = check.get("cwd", ".")
        if check.get("repo") and check["repo"] not in ("<workspace>", "."):
            rel = _m_runtime.resolve_repo_name(check["repo"], self.state["inventory"]) or check["repo"]
            if rel not in scope_paths:
                raise _m_errors.ContractError(f"check {check['id']} targets repo outside approved scope: {rel}")
            base = os.path.realpath(os.path.join(self.workspace_root, rel))
        else:
            base = os.path.realpath(self.workspace_root)
        cwd = os.path.realpath(os.path.join(base, cwd_rel))
        _m_files.ensure_inside(cwd, base, f"check {check['id']} cwd")
        _m_files.ensure_inside(cwd, self.workspace_root, f"check {check['id']} cwd workspace")
        if not os.path.isdir(cwd):
            raise _m_errors.ContractError(f"check {check['id']} cwd is not a directory: {cwd}")
        return cwd

    def repo_tree_hashes_map(self):
        result = {}
        for entry in self._scope_repo_entries():
            repo_rel = entry["repo"]
            snap = self._repo_snapshot(repo_rel)
            result[repo_rel] = hashlib.sha256(_m_runtime.json_text(snap).encode("utf-8")).hexdigest()
        return result

    def run_dod_checks(self, check_ids, active):
        selected = {c["id"]: c for c in self.effective_checks()}
        unknown = sorted(set(check_ids) - set(selected))
        if unknown:
            raise _m_errors.ContractError(f"unknown DoD check ids referenced: {unknown}")
        if self.check_scope_drift_or_stop():
            return False
        latest = self.state.setdefault("check_results_latest", {})
        history = self.state.setdefault("check_history", [])
        ids = list(dict.fromkeys(check_ids))
        out = []
        check_home = os.path.join(self.state_dir, "check-home")
        os.makedirs(check_home, mode=0o700, exist_ok=True)
        for check_id in ids:
            if self.check_scope_drift_or_stop():
                return False
            check = selected[check_id]
            cwd = self.check_workdir(check)
            cur_hashes = self.repo_tree_hashes_map()
            prev = latest.get(check_id)
            if prev and prev.get("exit_code") == 0 and prev.get("argv") == check["command"] \
                    and prev.get("env") == check.get("env") and prev.get("cwd") == cwd \
                    and (prev.get("repo_tree_hashes") or {}) == cur_hashes \
                    and _m_files.optional_sha256_file(os.path.join(self.state_dir, prev["stdout"])) == prev.get("stdout_sha256") \
                    and _m_files.optional_sha256_file(os.path.join(self.state_dir, prev["stderr"])) == prev.get("stderr_sha256"):
                out.append(prev)
                continue
            invocation = self.state["check_invocations"] + 1
            directory = os.path.join(self.state_dir, active["directory"], "checks",
                                     f"{check_id}-turn-{invocation:04d}")
            os.makedirs(directory, mode=0o700, exist_ok=True)
            binding = {"round": 1, "before_tree_sha256": cur_hashes.get("__combined__", ""),
                       "cwd": cwd, "repo_hashes": cur_hashes}
            intent = self.admit_call("check", check_id, directory, check["command"], binding,
                                     external=check.get("external_call", True))

            def mark_started():
                intent["status"] = "started"
                self.save()

            result = _m_process.run_process(check["command"], cwd, os.path.join(directory, "stdout.log"),
                                 os.path.join(directory, "stderr.log"),
                                 min(check.get("timeout_seconds", 300), self.remaining_seconds()),
                                 lock_fd=self.repository_lock.stream.fileno(), on_start=mark_started,
                                 start_marker=os.path.join(directory, "started"), home=check_home,
                                 extra_env=check.get("env"))
            self.guard_git()
            self.guard_secret_files(f"check {check_id}")
            violations = self.enforce_scope_and_quarantine(f"check {check_id}")
            after_hashes = self.repo_tree_hashes_map()
            result.update({"id": check_id, "argv": check["command"], "cwd": cwd,
                           "stdout": _m_files.relative_path(directory, self.state_dir) + "/stdout.log",
                           "stderr": _m_files.relative_path(directory, self.state_dir) + "/stderr.log",
                           "before_repo_tree_hashes": cur_hashes, "repo_tree_hashes": after_hashes,
                           "tree_sha256": hashlib.sha256(_m_runtime.json_text(after_hashes).encode("utf-8")).hexdigest(),
                           "scope_violations": violations})
            if check.get("env"):
                result["env"] = copy.deepcopy(check["env"])
            result["stdout_sha256"] = _m_files.sha256_file(os.path.join(directory, "stdout.log"))
            result["stderr_sha256"] = _m_files.sha256_file(os.path.join(directory, "stderr.log"))
            if intent["paid"]:
                result["usage"] = _m_usage.external_check_usage(os.path.join(directory, "stdout.log"))
            _m_files.atomic_json(os.path.join(directory, "process.json"), result)
            self.complete_intent(intent, result, save=False)
            latest[check_id] = result
            if check.get("external_call", True):
                history.append(copy.deepcopy(result))
            out.append(result)
            self.save()
        active["checks"] = out
        current_hashes = self.repo_tree_hashes_map()
        self.guard_git()
        checks_green = all(r["exit_code"] == 0 and (r.get("repo_tree_hashes") or {}) == current_hashes for r in out) \
            and not (set(ids) - {r["id"] for r in out})
        active["checks_current_green"] = checks_green
        active["artifacts"] = []
        for rel_artifact in self.contract["definition_of_done"].get("artifacts") or []:
            absolute = os.path.realpath(os.path.join(self.workspace_root, rel_artifact))
            try:
                _m_files.ensure_inside(absolute, self.workspace_root, "artifact")
            except _m_errors.DeliveryError:
                active["artifacts"].append({"path": rel_artifact, "exists": False})
                continue
            item = {"path": rel_artifact, "exists": os.path.isfile(absolute)}
            if item["exists"]:
                item["sha256"] = _m_files.sha256_file(absolute)
            active["artifacts"].append(item)
        self.save()
        return checks_green

    def _repo_scope_checks_green(self, repo_rel):
        scope_entry = next(r for r in self.state["scope"]["repos"] if r["repo"] == repo_rel)
        cur_hashes = self.repo_tree_hashes_map()
        latest = self.state.get("check_results_latest") or {}
        for cid in scope_entry["checks"]:
            result = latest.get(cid)
            if not result or result.get("exit_code") != 0 \
                    or (result.get("repo_tree_hashes") or {}).get(repo_rel) != cur_hashes.get(repo_rel):
                return False
        return True

    def phase_checks_run(self):
        checkpoint = self.state["checkpoints"][-1]
        active = self.state.get("active_attempt")
        if active is None:
            if self.state.get("correction_by_repo") or self.state.get("correction_repos"):
                self.state["phase"] = "executor"
                self.save()
                return None
            if checkpoint.get("base_run_mode") == "final":
                active = self.new_active_attempt(checkpoint, list(checkpoint["repos"]), checkpoint["checks"],
                                                 final_stage=True)
            else:
                self.state["phase"] = "executor"
                self.save()
                return None
        ok = self.run_dod_checks(active.get("check_ids") or checkpoint["checks"], active)
        if self.state.get("status") == "awaiting_owner":
            return 5
        if self.state.get("active_attempt") is not active:
            active = self.state["active_attempt"]
        doc_rules = self._effective_workspace_document_rules()
        if ok and not active.get("executor_failure"):
            doc_violations = (sd_document_checks.evaluate_documents(self.workspace_root, doc_rules)
                              if doc_rules else [])
            trace_violations = self._process_trace_violations()
            if doc_violations or trace_violations:
                all_violations = list(doc_violations) + list(trace_violations)
                active["deterministic_review_violations"] = all_violations
                lines = ["Deterministic pre-review checks failed before reviewer calls (fix all items):"]
                lines.extend(f"- {v}" for v in all_violations)
                source = "documents_deterministic" if doc_violations and not trace_violations else "publication_boundary"
                self.reject_workspace_attempt(
                    checkpoint, _m_runtime.utf8_byte_prefix("\n".join(lines), 32000), source,
                    active.get("target_repos") or checkpoint["repos"],
                    active.get("evidence"), active.get("evidence_sha256"))
                return None

        if checkpoint.get("publish_gate"):
            if not ok or active.get("executor_failure") or active.get("scope_violations_this_attempt"):
                correction = self._check_failure_text(active)
                self.reject_workspace_attempt(checkpoint, correction, "publish_checks",
                                              active.get("target_repos") or checkpoint["repos"],
                                              active.get("evidence"), active.get("evidence_sha256"),
                                              keep_mode_for_wave=True)
                checkpoint["run_mode"] = "targeted"
                self.save()
                return None
            active["evidence_tree_sha256"] = hashlib.sha256(_m_runtime.json_text(self.snapshot_for()).encode("utf-8")).hexdigest()
            evidence = self.write_evidence(checkpoint)
            if evidence is None:
                return None
            self.state["phase"] = "review"
            self.state["status"] = "running"
            self.save()
            return None

        if active.get("final_stage"):
            if not ok or active.get("executor_failure"):
                correction = self._check_failure_text(active)
                self.reject_workspace_attempt(checkpoint, correction, "final_dod_checks",
                                              self._repos_for_failed_checks(active) or list(checkpoint["repos"]),
                                              active.get("evidence"), active.get("evidence_sha256"))
                return None
            if self.state.get("correction_by_repo") or (
                    self.state.get("open_blockers") and self.policy("independent_blockers")):
                self.state["active_attempt"] = None
                self.state["phase"] = "plan"
                self.state["status"] = "running"
                self.save()
                return None
            active["evidence_tree_sha256"] = hashlib.sha256(_m_runtime.json_text(self.snapshot_for()).encode("utf-8")).hexdigest()
            evidence = self.write_evidence(checkpoint)
            if evidence is None:
                return None
            self.state["phase"] = "review"
            self.state["status"] = "running"
            self.save()
            return None

        failed_targets = []
        completed_now = []
        violations = active.get("scope_violations_this_attempt") or []
        violation_repos = {v["repo"] for v in violations}
        lane_failures_by_repo = {lane["repo"]: lane.get("executor_failure") for lane in (active.get("lanes") or [])}
        verify_repos = active.get("verify_repos") or active.get("target_repos") or []
        for repo_rel in verify_repos:
            clean_repo = self._repo_scope_checks_green(repo_rel) and not lane_failures_by_repo.get(repo_rel) \
                and repo_rel not in violation_repos
            if clean_repo:
                self.state["repo_progress"][repo_rel] = {"status": "completed"}
                completed_now.append(repo_rel)
            else:
                failed_targets.append(repo_rel)
        if not failed_targets and (active["check_ids"] and all(
                (self.state.get("check_results_latest", {}).get(cid) or {}).get("exit_code") == 0 for cid in active["check_ids"])) \
                and not violations and not active.get("executor_failure"):
            active["evidence_tree_sha256"] = hashlib.sha256(_m_runtime.json_text(self.snapshot_for()).encode("utf-8")).hexdigest()
            if checkpoint.get("base_run_mode") == "final":
                corr_keys = set((self.state.get("correction_by_repo") or {}).keys())
                remaining_corr = sorted((set(self.state.get("correction_repos") or []) | corr_keys) - set(completed_now))
                self.state["active_attempt"] = None
                if remaining_corr or corr_keys or self.state.get("open_blockers"):
                    self.state["correction_repos"] = remaining_corr or sorted(corr_keys) or None
                    checkpoint["run_mode"] = "targeted"
                    self.state["phase"] = "plan" if not self.state["correction_repos"] else "executor"
                else:
                    self.state["correction_repos"] = None
                    self.state["pending_correction"] = None
                    checkpoint["run_mode"] = "final"
                    self.new_active_attempt(checkpoint, list(checkpoint["repos"]), checkpoint["checks"],
                                             final_stage=True)
                    self.state["phase"] = "checks"
            else:
                attempt_record = {"number": active["number"], "decision": "accepted",
                                  "evidence": None, "evidence_sha256": None,
                                  "tree_sha256": active["evidence_tree_sha256"],
                                  "review_summary": [], "decision_source": "wave_checks"}
                checkpoint["attempts"].append(attempt_record)
                self.state["active_attempt"] = None
                corr_keys = sorted((self.state.get("correction_by_repo") or {}).keys())
                self.state["correction_repos"] = corr_keys or None
                if not corr_keys:
                    self.state["pending_correction"] = None
                self.state["phase"] = "plan"
            self.state["status"] = "running"
            self.save()
            return None

        targets = failed_targets or verify_repos or list(checkpoint["repos"])
        correction = self._check_failure_text(active)
        if self.state.get("late_batch_active"):
            self._late_batch_abort_to_stop(checkpoint, "Checks failed during the late findings batch round: "
                                                     + (correction or "")[:1500])
            return 5
        if checkpoint.get("base_run_mode") == "final" and (
                checkpoint.get("run_mode") == "targeted" or self.state.get("correction_repos")):
            prior_corr = self.state.get("correction_repos") or list(active.get("target_repos") or targets)
            remaining = set(prior_corr) - set(completed_now)
            remaining.update(failed_targets or targets)
            self.state["active_attempt"] = None
            self.state["pending_correction"] = correction
            self.state["correction_repos"] = sorted(remaining)
            clean_map = self.state.get("repo_clean_executor_tree") or {}
            for rel in (active.get("target_repos") or targets):
                clean_map.pop(rel, None)
            checkpoint["run_mode"] = "targeted"
            self.state["phase"] = "executor"
            self.state["status"] = "running"
            rounds = self._bump_correction_round(checkpoint)
            self.state["last_rejected_findings"] = copy.deepcopy(_m_verdicts.structured_rejected_findings(active, self.state_dir))
            self.state["last_rejected_tree_sha256"] = self._convergence_tree_hash(self.workspace_root)
            if self._correction_cap_reached(rounds):
                self.state["status"] = "blocked_budget"
                self.state["pending_owner_action"] = {
                    "kind": "budget_amendment", "budget": "max_attempts_per_checkpoint",
                    "used": str(rounds), "required": str(rounds + 1)}
                self.event("workspace_subwave_checks_failed", checkpoint=checkpoint["number"],
                           failed_targets=targets, remaining_corr=self.state["correction_repos"])
                self.save()
                return 5
            self.event("workspace_subwave_checks_failed", checkpoint=checkpoint["number"],
                       failed_targets=targets, remaining_corr=self.state["correction_repos"])
            self.save()
            return None
        self.reject_workspace_attempt(checkpoint, correction, "wave_checks", targets,
                                      active.get("evidence"), active.get("evidence_sha256"),
                                      keep_mode_for_wave=(checkpoint.get("base_run_mode") != "final"))
        return None

    def _repos_for_failed_checks(self, active):
        repos = []
        for result in active.get("checks") or []:
            if result.get("exit_code") == 0:
                continue
            check = next((c for c in self.effective_checks() if c["id"] == result["id"]), None)
            if check and check.get("repo"):
                rel = _m_runtime.resolve_repo_name(check["repo"], self.state["inventory"])
                if rel and rel not in repos:
                    repos.append(rel)
            else:
                for entry in self.state["scope"]["repos"]:
                    if entry["repo"] not in repos:
                        repos.append(entry["repo"])
        return repos

    def _check_failure_text(self, active):
        lines = []
        if active.get("executor_failure"):
            lines.append("Executor failure: " + str(active["executor_failure"]))
        for v in active.get("scope_violations_this_attempt") or []:
            lines.append(f"Out-of-scope write was quarantined/restored (stay inside allowed_writes): {v['path']}")
        for result in active.get("checks") or []:
            if result.get("exit_code") != 0:
                stderr_path = os.path.join(self.state_dir, result.get("stderr", ""))
                stdout_path = os.path.join(self.state_dir, result.get("stdout", ""))
                err_tail = open(stderr_path, encoding="utf-8", errors="replace").read()[-1500:] \
                    if os.path.isfile(stderr_path) else ""
                out_tail = open(stdout_path, encoding="utf-8", errors="replace").read()[-1000:] \
                    if os.path.isfile(stdout_path) else ""
                lines.append(f"Check {result['id']} exited {result['exit_code']}: {err_tail} {out_tail}".strip())
        for f in active.get("required_change_failures") or []:
            lines.append("Required change failed: " + str(f))
        return _m_runtime.utf8_byte_prefix("\n".join(lines) or "Required checks or scope constraints did not pass.", 32000)

    def reject_workspace_attempt(self, checkpoint, correction, source, target_repos,
                                     evidence=None, evidence_sha256=None, keep_mode_for_wave=False):
        if self._late_batch_abort_to_stop(checkpoint, "Late findings batch attempt rejected: " + (correction or "")[:1500]):
            return None
        active = self.state.get("active_attempt") or {}
        number = active.get("number") or (len(checkpoint["attempts"]) + 1)
        repeat_note = self._repeat_gap_notes_text()
        if repeat_note:
            correction = (correction or "") + "\n\n" + repeat_note
        structured = _m_verdicts.structured_rejected_findings(active, self.state_dir)
        attempt = {"number": number, "decision": "rejected", "evidence": evidence,
                   "evidence_sha256": evidence_sha256, "tree_sha256": active.get("evidence_tree_sha256"),
                   "correction": correction, "decision_source": source, "review_summary": [],
                   "structured_findings": copy.deepcopy(structured)}
        checkpoint["attempts"].append(attempt)
        rounds = self._bump_correction_round(checkpoint)
        self.state["active_attempt"] = None
        self.state["pending_correction"] = correction
        self.state["pending_findings_structured"] = structured
        self.state["last_rejected_findings"] = copy.deepcopy(structured)
        self.state["last_rejected_tree_sha256"] = active.get("evidence_tree_sha256") \
            or self._convergence_tree_hash(self.workspace_root)
        self.state["correction_repos"] = list(dict.fromkeys(target_repos or checkpoint["repos"]))
        clean_map = self.state.get("repo_clean_executor_tree") or {}
        for rel in self.state["correction_repos"]:
            clean_map.pop(rel, None)
        if not keep_mode_for_wave:
            checkpoint["run_mode"] = "targeted"
        else:
            checkpoint["run_mode"] = "wave"
        self.state["phase"] = "executor"
        self.state["status"] = "awaiting_correction"
        self.state["pending_controller_decision"] = None
        if self._correction_cap_reached(rounds) or (not self.policy("correction_cap")
                                                   and number >= self.max_attempts_per_checkpoint()):
            used_val = rounds if self.policy("correction_cap") else number
            self.state.update({"phase": "executor", "status": "blocked_budget",
                               "pending_owner_action": {
                                   "kind": "budget_amendment", "budget": "max_attempts_per_checkpoint",
                                   "used": str(used_val), "required": str(used_val + 1)}})
        self.event("workspace_attempt_rejected", checkpoint=checkpoint["number"], attempt=number,
                   source=source, targets=self.state["correction_repos"])
        self.save()
