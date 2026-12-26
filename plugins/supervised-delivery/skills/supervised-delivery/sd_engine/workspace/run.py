"""WorkspaceDelivery mixin for the workspace run state machine and report."""

import copy
import hashlib
import os
import shlex

from sd_engine import contract as _m_contract
from sd_engine import errors as _m_errors
from sd_engine import files as _m_files
from sd_engine import runtime as _m_runtime
from sd_engine import scope as _m_scope



class WorkspaceRunMixin:
    def _blocked_repo_set(self):
        if not self.policy("independent_blockers"):
            return set()
        return {r for b in (self.state.get("open_blockers") or []) for r in (b.get("blocked_repos") or [])}

    def _unblocked_pending_repos(self):
        blocked = self._blocked_repo_set()
        progress = self.state.get("repo_progress") or {}
        return sorted(row["repo"] for row in (self.state.get("scope") or {}).get("repos") or []
                      if row["repo"] not in blocked
                      and (progress.get(row["repo"]) or {}).get("status") != "completed")

    def _upsert_open_blocker(self, item):
        items = list(self.state.get("open_blockers") or [])
        existing_idx = next((idx for idx, b in enumerate(items) if b.get("key") == item.get("key")), None)
        if existing_idx is not None:
            prev = items[existing_idx]
            merged = dict(prev)
            merged.update({k: copy.deepcopy(v) for k, v in item.items() if k not in ("gaps", "disputes")})
            if item["kind"] == "spec_gap":
                gaps = []
                for g in (prev.get("gaps") or []) + (item.get("gaps") or []):
                    if not any(" ".join(x["question"].lower().split()) == " ".join(g["question"].lower().split())
                               for x in gaps):
                        gaps.append(copy.deepcopy(g))
                merged["gaps"] = gaps
            if item["kind"] == "finding_dispute":
                ds = []
                for d in (prev.get("disputes") or []) + (item.get("disputes") or []):
                    if not any(x["id"] == d["id"] for x in ds):
                        ds.append(copy.deepcopy(d))
                merged["disputes"] = ds
            merged["blocked_repos"] = sorted(set(prev.get("blocked_repos") or []) | set(item.get("blocked_repos") or []))
            merged["resume_repos"] = sorted(set(prev.get("resume_repos") or []) | set(item.get("resume_repos") or []))
            merged["affected_repos"] = sorted(set(prev.get("affected_repos") or []) | set(item.get("affected_repos") or []))
            items[existing_idx] = merged
            item = merged
        else:
            items.append(copy.deepcopy(item))
        self.state["open_blockers"] = items
        spec_gaps = []
        disputes = []
        for b in items:
            if b["kind"] == "spec_gap":
                for g in b.get("gaps") or []:
                    if not any(x["question"] == g["question"] for x in spec_gaps):
                        spec_gaps.append(g)
            elif b["kind"] == "finding_dispute":
                for d in b.get("disputes") or []:
                    if not any(x["id"] == d["id"] for x in disputes):
                        disputes.append(d)
        if spec_gaps:
            path = os.path.join(self.state_dir, "spec-gap-blocker-answers.json")
            _m_files.atomic_json(path, {"answers": [
                {"question": g["question"], "answer": "REPLACE_WITH_ANSWER"} for g in spec_gaps]})
        if disputes:
            path = os.path.join(self.state_dir, "finding-dispute-resolutions.json")
            _m_files.atomic_json(path, {"resolutions": [
                {"id": d["id"], "decision": "uphold", "reason": "REPLACE_WITH_REASON"} for d in disputes]})
        for b in items:
            if b["kind"] == "spec_gap":
                path = os.path.join(self.state_dir, "spec-gap-blocker-answers.json")
                b["command"] = _m_runtime.launcher_command(
                    ["answer-spec-gap", "--state-dir", self.state_dir, "--file", path, "--apply"])
            elif b["kind"] == "finding_dispute":
                path = os.path.join(self.state_dir, "finding-dispute-resolutions.json")
                b["command"] = _m_runtime.launcher_command(
                    ["resolve-findings", "--state-dir", self.state_dir, "--file", path, "--apply"])

    def _present_open_blockers_stop(self):
        blockers = self.state.get("open_blockers") or []
        if not blockers:
            self.state["pending_owner_action"] = None
            self.state["status"] = "ready"
            self.save()
            return None
        resume_phase = self.state.get("phase")
        if resume_phase in ("awaiting_owner", "awaiting_scope"):
            resume_phase = (self.state.get("pending_owner_action") or {}).get("resume_phase") or "plan"
        action = _m_scope.open_blockers_owner_action(blockers)
        action["resume_phase"] = resume_phase
        self.state.update({"status": "awaiting_owner", "phase": "awaiting_owner", "pending_owner_action": action})
        self.event("open_blockers_stop", kinds=[b["kind"] for b in blockers], count=len(blockers))
        self.save()
        return 5

    def run_state_machine(self):
        if self.state["phase"] == "completed" or self.state["status"] == "completed":
            return 0
        if self.state["status"] == "failed":
            raise _m_errors.DeliveryError("saved run is failed; inspect report.md and logs before starting a new run")
        if self.state["status"] == "blocked_budget":
            raise _m_errors.BudgetExhausted("saved run needs an owner-confirmed budget amendment; use amend-budgets")
        if self.state["status"] == "awaiting_reconciliation":
            raise _m_errors.DeliveryError("run remains stopped by the owner's reconciliation decision")
        if self.state["status"] == "needs_input":
            return 5
        self.sync_intents()
        self.cleanup_stale_fifos()
        if self.state["status"] == "awaiting_owner":
            action_kind = (self.state.get("pending_owner_action") or {}).get("kind")
            if action_kind == "open_blockers":
                return 5
            if action_kind in ("spec_gap", "finding_dispute", "publish_required") \
                    and self.state.get("open_blockers") and self.policy("independent_blockers"):
                return 5
            if action_kind == "baseline_checks_red" and self.state.get("phase0_pipeline_version") == 2:
                self.state["status"] = "ready"
                self.state["pending_owner_action"] = None
                self.state["phase"] = "preflight_scope"
            elif action_kind == "discovery_blocked" and self.state.get("phase0_pipeline_version") == 2:
                pend = self.state.get("pending_owner_action") or {}
                retry_lanes = list(pend.get("lanes") or [])
                self.state["status"] = "ready"
                self.state["pending_owner_action"] = None
                self.state["phase"] = "discover"
                self.state["analyst_lane_protocol_failures"] = {}
                self.state["analyst_merge_protocol_failures"] = {}
                cached_lanes = self.state.setdefault("analyst_lanes", {})
                for lid in (retry_lanes or list(cached_lanes.keys())):
                    cached_lanes.pop(lid, None)
                    gen_map = self.state.setdefault("analyst_lane_generations", {})
                    gen_map[lid] = int(gen_map.get(lid) or 1) + 1
                    self.state.setdefault("analyst_lane_feedback", {}).pop(lid, None)
            elif action_kind in ("provider_login_required", "provider_wait_exhausted"):
                self.state["status"] = "ready"
                self.state["pending_owner_action"] = None
                self.state["provider_waits"] = {}
            elif action_kind in ("branch_required", "head_drift"):
                self.state["status"] = "ready"
                self.state["pending_owner_action"] = None
            elif action_kind == "unchanged_tree_after_reject":
                self.state["status"] = "ready"
                self.state["pending_owner_action"] = None
                self.state["phase"] = "executor"
                self.state["active_attempt"] = None
                clean_map = self.state.get("repo_clean_executor_tree") or {}
                for rel in (self.state.get("correction_repos") or []):
                    clean_map.pop(rel, None)
            elif action_kind == "scope_tree_changed_in_review":
                self.state["status"] = "ready"
                self.state["pending_owner_action"] = None
                self.state["phase"] = "checks"
                self.state["read_only_turn"] = None
                self.state["check_results_latest"] = {}
                active = self.state.get("active_attempt")
                if active is not None:
                    active["reviews"] = []
                    active["evidence"] = None
                    active["evidence_sha256"] = None
                    active["protocol_retries"] = {}
                    active["reviewer_modes"] = {}
                ro_path = os.path.join(self.state_dir, "read-only-before.json")
                if os.path.isfile(ro_path):
                    os.unlink(ro_path)
            elif action_kind in ("review_base_evidence_missing", "scope_snapshot_unreadable"):
                pend = self.state.get("pending_owner_action") or {}
                self.state["phase"] = pend.get("resume_phase") or "checks"
                self.state["status"] = "ready"
                self.state["pending_owner_action"] = None
                self.save()
            elif action_kind == "phase0_blocked" and self.state.get("phase0_pipeline_version") == 2:
                pend = self.state.get("pending_owner_action") or {}
                source = pend.get("source")
                retry_step = {"architect_t1": "architect_t1", "architect_protocol": "architect_t2",
                              "chief_protocol": "chief", "chief_owner_return": "owner_return_chief"}.get(source)
                if retry_step is None:
                    return 5
                self.state["status"] = "ready"
                self.state["pending_owner_action"] = None
                self.state["phase"] = "discover"
                self.state["phase0_step"] = retry_step
                self.state["architect_t1_protocol_failures"] = 0
                self.state["architect_t2_protocol_attempts"] = {}
                self.state["architect_t2_last_feedback"] = None
                self.state["chief_protocol_attempts"] = {}
                self.save()
            else:
                return 5
        if self.state["phase"] == "awaiting_owner" or self.state["phase"] == "awaiting_scope":
            return 5
        if self.state.get("scope") and self.state.get("phase") not in ("discover", "completed"):
            if self._check_scope_commit_titles_or_stop():
                return 5
        self._resume_saved_provider_waits()
        self.verify_interrupted_read_only()
        if self.policy("read_only_auto_repeat"):
            open_exec = [i for i in self.state.get("intents", []) if i.get("kind") == "executor"
                         and i.get("status") in ("intended", "started", "reconciliation_required")
                         and not i.get("provider_waiting")
                         and not self.retry_allowed(i["directory"])]
            if open_exec:
                self.stop_for_interrupted_executor(open_exec[0]["directory"])
        if os.path.isfile(self.baseline_path):
            self.baseline = _m_files.load_json(self.baseline_path)
        if self.state.get("scope") and self.state.get("phase") not in ("discover", "completed", "awaiting_scope"):
            if not self._ensure_review_bases_from_saved_baseline():
                return 5
        self.state["status"] = "running"
        self.save()
        while True:
            if self.state.get("status") in ("blocked_budget", "awaiting_owner", "needs_input") \
                    or self.state.get("phase") in ("awaiting_owner",):
                return 5
            phase = self.state["phase"]
            if phase == "discover":
                code = self.phase_discover()
                if code is not None:
                    return code
                continue
            if phase == "awaiting_scope":
                return 5
            code = self.phase_workspace_execution(phase)
            if code is not None:
                return code

    def report(self):
        super().report()
        rows = self.state.get("coverage_table") or []
        lines = ["", "## Coverage table", "",
                 "| Service | Branch | From branch | Disposition | Files | Green checks | Reason |",
                 "|---|---|---|---|---|---|---|"]
        for row in rows:
            files = ", ".join(f"`{f}`" for f in (row.get("files") or [])[:12]) or "-"
            checks = ", ".join(row.get("green_checks") or []) or "-"
            lines.append(f"| `{row.get('service')}` | `{row.get('branch') or '-'}` | `{row.get('from_branch') or '-'}` "
                         f"| {row.get('disposition')} | {files} | {checks} | {row.get('reason') or '-'} |")
        lines.append("")
        arch_decisions = self.state.get("architect_dispute_decisions") or []
        if arch_decisions:
            lines.extend(["", "## Architect dispute decisions (architect binding decisions; not owner decisions)", ""])
            for d in arch_decisions:
                lines.append(f"- `{d.get('id')}`: **{d.get('decision')}** (by {d.get('decided_by')}) — {d.get('reason')}")
            lines.append("")
        report_path = os.path.join(self.state_dir, "report.md")
        with open(report_path, encoding="utf-8") as stream:
            base_text = stream.read()
        _m_files.secure_write(report_path, base_text + "\n".join(lines) + "\n")

    def verify_budget_amendment_safety(self, state):
        self.state = state
        self.baseline = _m_files.load_json(self.baseline_path) if os.path.isfile(self.baseline_path) else {}
        self.guard_git()
        self.guard_secret_files("budget amendment")
        active = state.get("active_attempt")
        if active and active.get("evidence_tree_sha256"):
            current_hash = hashlib.sha256(_m_runtime.json_text(self.snapshot_for()).encode("utf-8")).hexdigest()
            if current_hash != active["evidence_tree_sha256"]:
                raise _m_errors.DeliveryError("workspace differs from the active evidence; budget amendment is unsafe")

    def _check_scope_commit_titles_or_stop(self):
        violations = []
        for row in ((self.state.get("scope") or {}).get("repos") or []):
            title = row.get("commit_title")
            if title:
                violations.extend(_m_contract.commit_title_trace_violations(
                    title, row["repo"], run_id=self.state.get("run_id"), state_dir=self.state_dir))
        if not violations:
            return False
        self.state.update({
            "status": "awaiting_owner", "phase": "awaiting_owner",
            "pending_owner_action": {
                "kind": "scope_commit_title_invalid", "violations": violations[:50],
                "detail": ("Approved commit_title contains forbidden process trace values. Commit titles belong "
                           "to scope: fix commit_title in the scope file and re-approve via approve-scope. "
                           "No executor correction is created for a title."),
                "command": f"approve-scope --state-dir {shlex.quote(self.state_dir)} "
                           "--scope-file <corrected-scope.json>"}})
        self.save()
        return True

    def phase_workspace_execution(self, phase):
        if phase == "preflight_scope":
            return self.phase_preflight_scope()
        if phase == "plan":
            return self.phase_plan_next()
        if phase == "executor":
            return self.phase_executor_run()
        if phase == "checks":
            return self.phase_checks_run()
        if phase == "review":
            active = self.state.get("active_attempt") or {}
            checkpoint = self.state["checkpoints"][-1]
            if (checkpoint.get("final") or active.get("final_stage")) and self.state.get("correction_by_repo"):
                checkpoint["run_mode"] = "targeted"
                self.state["correction_repos"] = sorted(self.state["correction_by_repo"].keys())
                self.state["active_attempt"] = None
                self.state.update({"phase": "executor", "status": "running"})
                self.save()
                return None
            if (checkpoint.get("final") or active.get("final_stage")) and self.state.get("open_blockers") \
                    and self.policy("independent_blockers"):
                return self._present_open_blockers_stop()
            self.review_phase(self.state["checkpoints"][-1])
            return 5 if self.state.get("status") == "awaiting_owner" else None
        if phase == "evaluate":
            return self.phase_evaluate(self.state["checkpoints"][-1])
        raise _m_errors.DeliveryError(f"unknown workspace phase: {phase}")
