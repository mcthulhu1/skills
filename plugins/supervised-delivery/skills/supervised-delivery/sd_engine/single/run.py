"""Delivery mixin for the main run state machine and completion handover."""

import copy
import hashlib
import json
import os
import pwd
import stat
import subprocess
import uuid

from sd_engine.adapters import common as _m_adapters_common
from sd_engine import errors as _m_errors
from sd_engine import files as _m_files
from sd_engine import gitrepo as _m_gitrepo
from sd_engine import history as _m_history
from sd_engine import matrix as _m_matrix
from sd_engine.phase0 import brief as _m_phase0_brief
from sd_engine import runtime as _m_runtime
from sd_engine import snapshots as _m_snapshots
from sd_engine import verdicts as _m_verdicts



class SingleRunMixin:
    def finish_accepted(self):
        if self.state["pending_completion"]:
            self.state["test_line_counts"] = self.compute_test_line_counts()
            self.state["status"] = "completed"
            self.state["phase"] = "completed"
            self.state["completed_at"] = _m_runtime.utcnow()
            summary_doc = _m_history.session_summary(self.state, self.contract.get("task"), contract=self.contract)
            _m_files.atomic_json(os.path.join(self.state_dir, "session-summary.json"), summary_doc)
            try:
                _m_history.record_run_history(summary_doc, self.source_repository)
            except (_m_errors.DeliveryError, OSError) as exc:
                self.event("run_history_record_failed", error=str(exc))
        else:
            self.state["phase"] = "plan"
            self.state["status"] = "ready"
        self.state["pending_instruction"] = None
        self.state["pending_correction"] = None
        self.state["active_attempt"] = None
        self.save()

    def cleanup_stale_fifos(self):
        for intent in self.state.get("intents", []):
            for name in ("last-message.fifo", "verdict.fifo"):
                path = os.path.join(self.state_dir, intent["directory"], name)
                _m_files.ensure_inside(path, self.state_dir, "stale verdict FIFO")
                if not os.path.lexists(path):
                    continue
                if not stat.S_ISFIFO(os.lstat(path).st_mode):
                    raise _m_errors.DeliveryError(f"transient verdict path is not a FIFO: {path}")
                os.unlink(path)

    def run_state_machine(self):
        rc = self._run_preflight_recovery()
        if rc is not None:
            return rc
        force_next_plan = False
        while True:
            if self.state.get("status") in ("blocked_budget", "awaiting_owner", "needs_input") \
                    or self.state.get("phase") in ("awaiting_owner",):
                return 5
            phase = self.state["phase"]
            if phase == "plan":
                plan_out = self._run_plan_phase(force_next_plan)
                force_next_plan = False
                if plan_out == "force_plan":
                    force_next_plan = True
                    continue
                if plan_out is not None:
                    return plan_out
                continue
            checkpoint = self.state["checkpoints"][-1]
            if phase == "applying":
                rc = self._run_applying_phase(checkpoint)
                if rc is not None:
                    return rc
                continue
            if phase == "executor":
                if checkpoint.get("parallel"):
                    self.parallel_executor_turn(checkpoint)
                else:
                    self.executor_turn(checkpoint, self.state["pending_instruction"], self.state["pending_correction"])
                continue
            if phase == "checks":
                self.checks_turn(checkpoint)
                continue
            if phase == "review":
                self.review_phase(checkpoint)
                continue
            if phase == "evaluate":
                rc = self._run_evaluate_phase(checkpoint)
                if rc is not None:
                    return rc
                continue
            raise _m_errors.DeliveryError(f"unknown saved phase: {phase}")

    def _run_preflight_recovery(self):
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
        pend_owner = self.state.get("pending_owner_action")
        if self.state["status"] == "awaiting_owner" and isinstance(pend_owner, dict) \
                and pend_owner.get("kind") == "matrix_gate_blocked" \
                and pend_owner.get("source") in ("controller_empty_matrix", "architect_protocol"):
            self.state["pending_owner_action"] = None
            self.state["status"] = "ready"
            self.state["phase"] = "plan"
            self.state["matrix_controller_empty_attempts"] = 0
            self.state["matrix_architect_protocol_attempts"] = 0
            self.state["pending_controller_decision"] = None
            self.save()
        if self.state["status"] == "awaiting_owner" \
                and isinstance(pend_owner, dict) and pend_owner.get("kind") == "unchanged_tree_after_reject":
            self.state["pending_owner_action"] = None
            self.state["status"] = "ready"
            self.state["phase"] = "executor"
            self.state["active_attempt"] = None
            self.save()
        if self.state["status"] == "awaiting_owner" and isinstance(pend_owner, dict) \
                and pend_owner.get("kind") in ("provider_login_required", "provider_wait_exhausted"):
            self.state["pending_owner_action"] = None
            self.state["status"] = "ready"
            self.state["provider_waits"] = {}
            self.save()
        if self.state["phase"] == "awaiting_owner" or self.state["status"] == "awaiting_owner":
            return 5
        self._resume_saved_provider_waits()
        self.verify_interrupted_read_only()
        self._recover_interrupted_executor()
        if self.policy("read_only_auto_repeat"):
            open_exec = [i for i in self.state.get("intents", []) if i.get("kind") == "executor"
                         and i.get("status") in ("intended", "started", "reconciliation_required")
                         and not i.get("provider_waiting")
                         and not self.retry_allowed(i["directory"])]
            if open_exec:
                self.stop_for_interrupted_executor(open_exec[0]["directory"])
        if self.state.get("status") != "awaiting_owner" and self.state.get("phase") != "awaiting_owner":
            self.state["status"] = "running"
        self.save()
        return None

    def _recover_interrupted_executor(self):
        if self.state["phase"] == "executor" and self.state["active_attempt"] is not None \
                and not self.state["active_attempt"].get("parallel") \
                and self.retry_allowed(self.state["active_attempt"]["executor_log"]):
            self.state["active_attempt"] = None
        if self.state["phase"] == "executor" and self.state["active_attempt"] is not None \
                and not self.state["active_attempt"].get("parallel"):
            active_intent = self.intent_for(self.state["active_attempt"]["executor_log"])
            if active_intent is not None and active_intent.get("provider_waiting"):
                return
            _m_snapshots.enforce_allowed(self.repository, self.baseline, self.contract["allowed_writes"], snapshot=self.snapshot_for)
            self.guard_git()
            marker = os.path.join(self.state_dir, self.state["active_attempt"]["executor_log"], "started")
            if os.path.isfile(marker):
                with open(marker, encoding="utf-8") as stream:
                    launch_state = stream.read()
                if launch_state == "started\n":
                    self.state["executor_started"] = True
                elif not self.state["executor_started"]:
                    if self.policy("read_only_auto_repeat"):
                        self.stop_for_interrupted_executor(self.state["active_attempt"]["executor_log"])
                    raise _m_errors.DeliveryError("first executor spawn was interrupted before acknowledgement; "
                                        "owner reconciliation is required before choosing a new or resumed session")
            active = self.state["active_attempt"]
            directory = os.path.join(self.state_dir, active["executor_log"])
            process_path = os.path.join(directory, "process.json")
            intent = self.intent_for(directory)
            owner_recorded_failure = intent is not None \
                and (intent.get("reconciliation") or {}).get("decision") == "record_failure" \
                and self.policy("read_only_auto_repeat")
            if owner_recorded_failure:
                self.state["active_attempt"] = None
                if not self.state["executor_session_id"]:
                    self.state["executor_started"] = False
                self.event("executor_recorded_failure_fresh_attempt_authorized", intent_id=intent["intent_id"])
                self.save()
                return
            if os.path.isfile(process_path):
                self.complete_executor_turn(checkpoint=self.state["checkpoints"][-1], directory=directory,
                                            result=_m_files.load_json(process_path))
                self.event("executor_completion_recovered_without_repeating_stage")
            else:
                if intent is not None and intent.get("status") in ("intended", "started", "reconciliation_required"):
                    if self.policy("read_only_auto_repeat"):
                        self.stop_for_interrupted_executor(directory)
                    raise _m_errors.DeliveryError(f"executor intent {intent['intent_id']} has an unknown outcome; "
                                        "owner reconciliation is required before any further call")
                for name in ("last-message.fifo", "last-message.txt"):
                    try:
                        os.unlink(os.path.join(directory, name))
                    except FileNotFoundError:
                        pass
                stdout_path = os.path.join(directory, "stdout.json")
                if os.path.isfile(stdout_path) and not self.state["executor_session_id"]:
                    try:
                        with open(stdout_path, "rb") as stream:
                            partial_events = [json.loads(line) for line in stream.read().decode("utf-8").splitlines() if line.strip()]
                        started = [event for event in partial_events if isinstance(event, dict) and event.get("type") == "thread.started"]
                        if len(started) == 1:
                            thread_id = started[0].get("thread_id")
                            if str(uuid.UUID(thread_id)) == thread_id.lower():
                                self.state["executor_session_id"] = thread_id
                    except (UnicodeDecodeError, json.JSONDecodeError, ValueError, AttributeError):
                        pass
                if not self.state["executor_session_id"] and self.policy("read_only_auto_repeat"):
                    self.state["executor_started"] = False
                active["executor_failure"] = \
                    "previous executor turn was interrupted; evidence covers the actual partial workspace"
                active["required_change_results"] = _m_verdicts.evaluate_required_changes(
                    active.get("required_changes", self.state["checkpoints"][-1].get("required_changes", [])), self.baseline, self.repository)
                active["required_change_failures"] = [item["path"] + ": " + item["reason"]
                    for item in active["required_change_results"] if not item["pass"]]
                active["executor_stdout_sha256"] = _m_files.optional_sha256_file(os.path.join(directory, "stdout.json"))
                active["executor_stderr_sha256"] = _m_files.optional_sha256_file(os.path.join(directory, "stderr.log"))
                self.state["phase"] = "checks"
                self.event("executor_interruption_recovered_without_repeating_stage")
            self.save()

    def _run_plan_phase(self, force_next_plan):
        decision = self.controller_decision("plan", force_new=True) if force_next_plan \
            else self.controller_decision("plan")
        self.state["pending_controller_decision"] = None
        if decision["action"] == "needs_authorization":
            self.state["pending_owner_action"] = decision["required_action"]
            self.state["phase"] = "awaiting_owner"
            self.state["status"] = "awaiting_owner"
            self.event("owner_authorization_required", action=decision["required_action"])
            self.save()
            return 5
        number = self.state["current_checkpoint"] + 1
        decision_stages = decision.get("stages") or []
        matrix_rows = list(decision.get("matrix_rows") or [])
        for stage in decision_stages:
            for row_id in stage.get("matrix_rows") or []:
                if row_id not in matrix_rows:
                    matrix_rows.append(row_id)
        checkpoint = {"number": number, "name": decision["checkpoint"], "instruction": decision["instruction"],
                      "final": decision["final"], "checks": decision["checks"], "artifacts": decision["artifacts"],
                      "attempts": [], "matrix_rows": matrix_rows}
        if len(decision_stages) > 1:
            checkpoint["stages"] = copy.deepcopy(decision_stages)
            checkpoint["parallel"] = True
            checkpoint["required_changes"] = copy.deepcopy(decision.get("required_changes", []))
        merged_matrix = _m_matrix.merge_contract_matrix(
            self.state.get("contract_matrix"), decision.get("contract_matrix"))
        matrix_gate_applies = self.policy("matrix_gate") \
            and self.contract.get("task_size", "M") in ("M", "L") \
            and not self.state.get("matrix_gate_done")
        if matrix_gate_applies:
            return self._run_plan_matrix_gate(checkpoint, decision, merged_matrix)
        next_state = copy.deepcopy(self.state)
        next_state["contract_matrix"] = _m_matrix.merge_contract_matrix(
            self.state.get("contract_matrix"), decision.get("contract_matrix"))
        next_state["checkpoints"].append(checkpoint)
        next_state.update({"current_checkpoint": number, "pending_instruction": decision["instruction"],
                           "pending_correction": None, "phase": "executor"})
        self.state = next_state
        self.save()
        return None

    def _run_plan_matrix_gate(self, checkpoint, decision, merged_matrix):
        if not merged_matrix:
            attempts = int(self.state.get("matrix_controller_empty_attempts") or 0) + 1
            self.state["matrix_controller_empty_attempts"] = attempts
            if attempts >= 3:
                self._single_matrix_gate_stop(
                    "controller_empty_matrix",
                    "Controller returned an empty Contract Matrix after protocol retries; "
                    "an M/L run requires a non-empty matrix and owner matrix approval before execution.")
                return 5
            self.state["matrix_gate_feedback"] = [
                "MATRIX GATE PROTOCOL: your plan had an empty contract_matrix for an M/L task. "
                "Return an execute plan with a non-empty top-level contract_matrix array of full row objects "
                "and matrix_rows referencing those IDs; re-emit contract_matrix on this corrective plan."]
            self.state["pending_controller_decision"] = None
            self.save()
            return "force_plan"
        self.state["matrix_controller_empty_attempts"] = 0
        self.state["contract_matrix"] = merged_matrix
        matrix_path = os.path.join(self.state_dir, "contract-matrix.json")
        _m_files.atomic_json(matrix_path, merged_matrix)
        if not isinstance(self.contract.get("architect"), dict):
            self.state["matrix_gate_feedback"] = None
            self._single_matrix_gate_stop(
                "missing_architect",
                "Matrix gate requires contract.architect, but this contract has no architect role. "
                "Amend the contract to add an architect role before approving the matrix.")
            return 5
        self.state["matrix_gate_feedback"] = None
        arch_cand = None
        arch_err = None
        feedback_lines = None
        for arch_attempt in range(1, 4):
            self.state["matrix_architect_protocol_attempts"] = arch_attempt
            if feedback_lines is not None:
                self.state["matrix_gate_feedback"] = feedback_lines
            self.save()
            arch_cand, arch_err = self.architect_turn(
                self._single_repo_matrix_review_prompt(merged_matrix))
            if arch_err is None:
                shape_err = _m_phase0_brief.validate_architect_review(arch_cand)
                if shape_err:
                    arch_err, arch_cand = shape_err, None
            if arch_err is None:
                break
            feedback_lines = [
                f"ARCHITECT PROTOCOL RETRY: previous response failed protocol validation: {arch_err}. "
                "Return ONE JSON object with decision 'approve' (empty findings; remarks in notes) or "
                "'reject' (non-empty blocking findings), and notes as an array of strings."]
            self.state["matrix_architect_last"] = {"decision": "invalid", "error": arch_err}
            self.mark_last_read_only_protocol_rejected()
        if arch_err is not None:
            self._single_matrix_gate_stop("architect_protocol", arch_err)
            return 5
        self.mark_last_read_only_intent_consumed()
        self.state["matrix_architect_protocol_attempts"] = 0
        self.state["matrix_architect_last"] = arch_cand
        if arch_cand.get("decision") == "reject":
            rounds = int(self.state.get("matrix_gate_rounds") or 0) + 1
            self.state["matrix_gate_rounds"] = rounds
            if rounds < 2:
                self.state["matrix_gate_feedback"] = copy.deepcopy(arch_cand.get("findings") or [])
                self.save()
                return "force_plan"
        self.state["matrix_gate_feedback"] = None
        self.state["matrix_gate_checkpoint"] = checkpoint
        self.state["matrix_gate_done"] = True
        self.state.update({
            "status": "awaiting_owner", "phase": "awaiting_owner",
            "pending_owner_action": {
                "kind": "matrix_approval", "matrix_path": matrix_path,
                "matrix_sha256": _m_files.canonical_digest(merged_matrix),
                "gate_id": _m_files.canonical_digest({"rows": merged_matrix,
                                             "run_id": self.state["run_id"]})[:16],
                "architect_review": self.state["matrix_architect_last"],
            }})
        self.event("matrix_approval_required")
        self.save()
        return 5

    def _run_applying_phase(self, checkpoint):
        if self.state.get("pending_completion") \
                and self._maybe_start_test_ratio_prompt(checkpoint) == "started":
            return None
        if self.state.get("pending_completion") \
                and self._late_findings_before_completion(checkpoint, "applying") == "started":
            return None
        applied = _m_files.load_json(os.path.join(self.state_dir, "applied.json"))
        self.recover_apply_journal(applied)
        accepted_attempt = checkpoint["attempts"][-1]
        if accepted_attempt.get("decision") != "accepted" \
                or accepted_attempt.get("number") != self.state["active_attempt"]["number"] \
                or accepted_attempt.get("evidence") != self.state["current_evidence"] \
                or not isinstance(accepted_attempt.get("evidence_sha256"), str) \
                or not isinstance(accepted_attempt.get("tree_sha256"), str):
            raise _m_errors.DeliveryError("applying state has no matching accepted attempt")
        evidence_path = os.path.join(self.state_dir, self.state["current_evidence"])
        with open(evidence_path, "rb") as stream:
            evidence_bytes = stream.read()
        if hashlib.sha256(evidence_bytes).hexdigest() != accepted_attempt["evidence_sha256"]:
            raise _m_errors.DeliveryError("accepted evidence changed after the controller decision; nothing was applied")
        try:
            evidence = json.loads(evidence_bytes.decode("utf-8"))
        except (UnicodeDecodeError, json.JSONDecodeError) as exc:
            raise _m_errors.DeliveryError("accepted evidence is not valid UTF-8 JSON") from exc
        self.verify_evidence_logs(evidence)
        if (evidence.get("rollout_identity") or {}).get("status") != "verified":
            raise _m_errors.DeliveryError("accepted evidence lacks verified Codex rollout identity; nothing was applied")
        self.verify_acceptance_identities(evidence)
        if evidence["tree_sha256"] != accepted_attempt["tree_sha256"]:
            raise _m_errors.DeliveryError("accepted evidence names a different workspace tree; nothing was applied")
        self.apply_accepted(accepted_attempt["tree_sha256"])
        self.finish_accepted()
        if self.state["status"] == "completed":
            return 0
        return None

    def _run_evaluate_phase(self, checkpoint):
        active = self.state["active_attempt"]
        if self.state.get("late_batch_active") and active.get("reviews"):
            rc_late = self._finish_late_findings_batch_round(checkpoint)
            if rc_late is not None:
                return rc_late
            return None
        evidence_path = os.path.join(self.state_dir, self.state["current_evidence"])
        with open(evidence_path, "rb") as stream:
            evidence_bytes = stream.read()
        evidence_sha256 = hashlib.sha256(evidence_bytes).hexdigest()
        if evidence_sha256 != active["evidence_sha256"]:
            raise _m_errors.DeliveryError("published evidence changed before controller evaluation")
        try:
            evidence = json.loads(evidence_bytes.decode("utf-8"))
        except (UnicodeDecodeError, json.JSONDecodeError) as exc:
            raise _m_errors.DeliveryError("published evidence is not valid UTF-8 JSON") from exc
        self.verify_evidence_logs(evidence)
        current = self.snapshot_for(self.repository)
        current_hash = hashlib.sha256(_m_runtime.json_text(current).encode("utf-8")).hexdigest()
        if current_hash != evidence["tree_sha256"]:
            self.invalidate_active_evidence()
            self.state["phase"] = "checks"
            self.event("stale_evidence_invalidated", checkpoint=checkpoint["number"])
            self.save()
            return None
        if self.policy("controller_review_policy") == "aggregate":
            self._evaluate_aggregate_gate(checkpoint, active, evidence, evidence_sha256, current)
            return None
        return self._evaluate_controller_decision(checkpoint, active, evidence, evidence_sha256, evidence_path, current)

    def _evaluate_aggregate_gate(self, checkpoint, active, evidence, evidence_sha256, current):
        accepted = bool(evidence.get("deterministic_ok")) \
            and (evidence.get("rollout_identity") or {}).get("status") == "verified"
        if accepted:
            attempt = {"number": active["number"], "decision": "accepted",
                       "evidence": self.state["current_evidence"],
                       "evidence_sha256": evidence_sha256, "tree_sha256": evidence["tree_sha256"],
                       "review_summary": _m_history.attempt_review_summary(evidence),
                       "decision_source": "gate_aggregate"}
            next_state = copy.deepcopy(self.state)
            next_state["active_attempt"]["accepted_records"] = copy.deepcopy(current)
            next_state["checkpoints"][-1]["attempts"].append(attempt)
            next_state.update({"pending_controller_decision": None,
                               "pending_completion": bool(checkpoint["final"]), "phase": "applying"})
            self.state = next_state
            self.event("checkpoint_accepted", checkpoint=checkpoint["number"], attempt=attempt["number"])
            self.save()
            return
        lines = []
        for review in active.get("reviews", []):
            verdict = review.get("verdict")
            if not isinstance(verdict, dict) or verdict.get("verdict") != "reject":
                continue
            reviewer_lines = []
            for finding in verdict.get("findings") or []:
                if isinstance(finding, dict):
                    reviewer_lines.append(
                        f"[{finding.get('id')}] ({finding.get('severity')}, {finding.get('spec_ref')}, "
                        f"{finding.get('file')}): {finding.get('expected')} -> {finding.get('actual')}; "
                        f"fix: {finding.get('minimal_fix')}")
                else:
                    reviewer_lines.append(str(finding))
            if reviewer_lines:
                lines.append(f"Reviewer {review.get('id')}: {verdict.get('summary', '')}".rstrip())
                lines.extend("- " + item for item in reviewer_lines)
        if not lines:
            lines = list(evidence.get("failures") or [])
            lines.extend((evidence.get("deterministic_review") or {}).get("violations") or [])
        if not lines:
            lines.append(self.correction_for(evidence, {}))
        bounded_lines = [_m_runtime.utf8_byte_prefix(str(line), 1200) for line in lines]
        correction = _m_runtime.utf8_byte_prefix("\n".join(bounded_lines), 32000)
        self.record_product_rejection(checkpoint, evidence_sha256, correction,
                                      "reviewer_reject_aggregate")

    def _evaluate_controller_decision(self, checkpoint, active, evidence, evidence_sha256, evidence_path, current):
        decision = self.controller_decision("evaluate", evidence, evidence_sha256)
        if _m_files.sha256_file(evidence_path) != evidence_sha256:
            raise _m_errors.DeliveryError("evidence changed during controller evaluation; its decision was not applied")
        self.verify_evidence_logs(evidence)
        if decision["action"] == "needs_authorization":
            required_action = decision["required_action"]
            next_state = copy.deepcopy(self.state)
            next_state["checkpoints"][-1]["attempts"].append(
                {"number": active["number"], "decision": "awaiting_owner",
                 "evidence": self.state["current_evidence"], "required_action": required_action})
            next_state.update({"pending_owner_action": required_action, "pending_controller_decision": None,
                               "phase": "awaiting_owner", "status": "awaiting_owner"})
            self.state = next_state
            self.event("owner_authorization_required", checkpoint=checkpoint["number"], action=required_action)
            self.save()
            return 5
        accepted = decision["action"] == "accept" and evidence["deterministic_ok"] \
            and (evidence.get("rollout_identity") or {}).get("status") == "verified"
        if accepted and decision["done"] and not checkpoint["final"]:
            diagnostic = self.write_diagnostic("invalid_controller_decision", {
                "reason": "controller declared completion for a non-final stage",
                "checkpoint": checkpoint["number"], "attempt": active["number"],
                "evidence": self.state["current_evidence"],
                "intent_id": self.state["next_intent_id"] - 1})
            raise _m_errors.ControllerDecisionError("controller declared completion for a non-final stage",
                                          self.state["next_intent_id"] - 1, diagnostic)
        self.state["pending_controller_decision"] = None
        attempt = {"number": active["number"], "decision": "accepted" if accepted else "rejected",
                   "evidence": self.state["current_evidence"], "evidence_sha256": evidence_sha256,
                   "tree_sha256": evidence["tree_sha256"],
                   "review_summary": _m_history.attempt_review_summary(evidence)}
        if accepted:
            next_state = copy.deepcopy(self.state)
            next_state["active_attempt"]["accepted_records"] = copy.deepcopy(current)
            next_state["checkpoints"][-1]["attempts"].append(attempt)
            next_state.update({"pending_completion": decision["done"], "phase": "applying"})
            self.state = next_state
            self.event("checkpoint_accepted", checkpoint=checkpoint["number"], attempt=attempt["number"])
        else:
            if decision["action"] == "fail":
                self.correction_for(evidence, decision)
            correction = self.correction_for(evidence, decision)
            self.record_product_rejection(checkpoint, evidence_sha256, correction, "controller_reject")
            return None
        self.save()
        return None

    def verify_budget_amendment_safety(self, state):
        self.state = state
        self.baseline = _m_files.load_json(os.path.join(self.state_dir, "baseline.json"))
        self.guard_secret_files("budget amendment")
        applied_path = os.path.join(self.state_dir, "applied.json")
        applied = _m_files.load_json(applied_path) if os.path.isfile(applied_path) else self.baseline
        preflight = _m_files.load_json(os.path.join(self.state_dir, "preflight.json"))
        expected_git = {key: preflight[key] for key in _m_gitrepo.GIT_STATE_KEYS}
        if self.snapshot_for(self.source_repository) != applied or _m_gitrepo.git_state(self.source_repository) != expected_git:
            raise _m_errors.DeliveryError("original repository differs from the applied baseline; budget amendment is unsafe")
        _m_snapshots.enforce_allowed(self.repository, self.baseline, self.contract["allowed_writes"], snapshot=self.snapshot_for)
        if _m_gitrepo.git_state(self.repository) != expected_git:
            raise _m_errors.DeliveryError("workspace Git state differs from the saved baseline; budget amendment is unsafe")
        active = state.get("active_attempt")
        if active and active.get("evidence_tree_sha256"):
            current_hash = hashlib.sha256(_m_runtime.json_text(self.snapshot_for(self.repository)).encode("utf-8")).hexdigest()
            if current_hash != active["evidence_tree_sha256"]:
                raise _m_errors.DeliveryError("workspace differs from the active evidence; budget amendment is unsafe")

    def shared_lock_path(self, create=True):
        home = pwd.getpwuid(os.getuid()).pw_dir
        directory = os.path.join(home, ".local", "state", "supervised-delivery", "locks")
        if create:
            os.makedirs(directory, mode=0o700, exist_ok=True)
        identity = hashlib.sha256(self.source_repository.encode("utf-8", "surrogateescape")).hexdigest()
        return os.path.join(directory, identity + ".lock")

    def run(self):
        lock_paths = [self.shared_lock_path(), os.path.join(self.state_dir, "run.lock")]
        with _m_files.BoundedFileLocks(lock_paths, wait_seconds=_m_runtime.CRASH_LOCK_WAIT_SECONDS) as locks:
            self.repository_lock, self.run_lock = locks[0], locks[1]
            try:
                saved_state_file = os.path.join(self.state_dir, "state.json")
                if os.path.isfile(saved_state_file):
                    dh = _m_adapters_common.default_cli_home_problems(self.contract)
                    if dh:
                        self.state = _m_files.load_json(saved_state_file)
                        self.baseline = _m_files.load_json(self.baseline_path) if os.path.isfile(self.baseline_path) else {}
                        if self.state.get("status") not in ("completed", "failed"):
                            self.state.update({
                                "status": "awaiting_owner", "phase": "awaiting_owner",
                                "pending_owner_action": {
                                    "kind": "default_cli_home_refused", "problems": dh,
                                    "detail": ("Saved run points at the CLI's everyday default home. Refused before "
                                               "any home write; home was not modified. Start a new run with separate "
                                               "isolated homes or restore contract with non-default homes.")},
                            })
                            self.save()
                        raise _m_errors.ScopeOwnerStop("saved run refused default CLI home; home left unmodified")
                self.initialize()
                self._start_active_clock()
                try:
                    return self.run_state_machine()
                finally:
                    self._pause_active_clock()
                    if self.state is not None and self.policy("active_wall_clock"):
                        self.save()
            except KeyboardInterrupt:
                error = _m_errors.Interrupted("interrupted while the launcher was active")
                if self.state is not None:
                    if self.state.get("phase") == "completed" or self.state.get("status") == "completed":
                        self.state.update({"phase": "completed", "status": "completed"})
                    elif self.state.get("phase") == "awaiting_owner" or self.state.get("status") == "awaiting_owner":
                        self.state.update({"phase": "awaiting_owner", "status": "awaiting_owner"})
                    else:
                        self.state["status"] = "interrupted"
                    self.event("interrupted", reason=str(error))
                    self.save()
                raise error
            except (_m_errors.Interrupted, _m_errors.DeliveryError) as exc:
                if isinstance(exc, _m_errors.Interrupted) and self.state is not None:
                    try:
                        self.verify_interrupted_read_only(end_turn=False)
                    except _m_errors.DeliveryError as violation:
                        self.state["status"] = "failed"
                        self.event("failed", reason=str(violation))
                        self.save()
                        raise violation
                if self.state is not None and self.state["status"] != "completed":
                    if isinstance(exc, _m_errors.ControllerDecisionError):
                        self.state["status"] = "needs_input"
                        self.state["pending_owner_action"] = {
                            "kind": "invalid_controller_decision", "intent_id": exc.intent_id,
                            "diagnostic": exc.reason}
                        self.event("invalid_controller_decision", intent_id=exc.intent_id,
                                   diagnostic=exc.reason)
                    elif isinstance(exc, _m_errors.BudgetExhausted):
                        self.state["status"] = "blocked_budget"
                        self.state["pending_owner_action"] = {
                            "kind": "budget_amendment", "budget": exc.budget_key,
                            "used": exc.used, "required": exc.required}
                    elif isinstance(exc, _m_errors.ScopeOwnerStop):
                        self.save()
                        raise
                    else:
                        self.state["status"] = "interrupted" if isinstance(exc, _m_errors.Interrupted) else "failed"
                    self.event("interrupted" if isinstance(exc, _m_errors.Interrupted) else "failed", reason=str(exc))
                    self.save()
                raise
            except (OSError, subprocess.CalledProcessError) as exc:
                if self.state is not None:
                    self.state["status"] = "failed"
                    try:
                        self.event("failed", reason=str(exc))
                        self.save()
                    except OSError:
                        pass
                raise _m_errors.DeliveryError(f"local file or process operation failed: {exc}") from exc
