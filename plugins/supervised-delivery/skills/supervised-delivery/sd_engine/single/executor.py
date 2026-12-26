"""Delivery mixin for executor turns and correction prompts."""

import concurrent.futures
import copy
import hashlib
import os
import threading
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
from sd_engine import spec_gaps as sd_spec_gaps



class SingleExecutorMixin:
    def _executor_adapter_outcome(self, directory, result, expected_session=None, session_dir=None,
                                      update_state_session=True, cwd=None):
        if cwd is None:
            cwd = self.repository
        executor = self.contract["executor"]
        cli = _m_adapters_common.role_cli(executor, "executor")
        label = {"kimi": "Kimi", "codex": "Codex", "pi": "Pi"}[cli]
        if result.get("timed_out"):
            return f"{label} executor timed out; evidence covers the actual partial workspace"
        with open(os.path.join(directory, "stdout.json"), "rb") as stream:
            stdout_bytes = stream.read()
        if hashlib.sha256(stdout_bytes).hexdigest() != result["stdout_sha256"]:
            raise _m_errors.DeliveryError("executor stdout changed before its result was interpreted")
        if cli == "codex":
            try:
                with open(os.path.join(directory, "last-message.txt"), "rb") as stream:
                    message_bytes = stream.read()
            except OSError as exc:
                raise _m_errors.DeliveryError("Codex last-message file is unreadable") from exc
            if hashlib.sha256(message_bytes).hexdigest() != result.get("last_message_sha256"):
                raise _m_errors.DeliveryError("Codex last-message changed after its process record; refusing to recover it")
            session_id, response = _m_adapters_codex.parse_codex_bytes(stdout_bytes, message_bytes)
            if expected_session and session_id != expected_session:
                raise _m_errors.DeliveryError("Codex resumed a different executor thread")
            if update_state_session:
                self.state["executor_session_id"] = session_id
            result["executor_response"] = _m_secret_guard.redact_value(response)
            result["usage"] = response.get("usage")
            result["rollout_identity"] = _m_adapters_codex.verify_codex_rollout(session_id, executor, cwd)
            result["executor_session_id"] = session_id
            result["delegation_metrics"] = _m_adapters_codex.codex_delegation_metrics(
                result["rollout_identity"].get("path"), os.path.join(directory, "stdout.json"),
                response.get("usage"), result["duration_seconds"])
            failure = None
            if result["exit_code"] != 0:
                failure = f"Codex CLI exited {result['exit_code']}"
            if response["is_error"]:
                failure = (failure + "; " if failure else "") + "Codex stream contains turn.failed/error"
            if failure is None and not response["completed"]:
                failure = "Codex stream needs exactly one turn.completed event"
            if failure is None and result["rollout_identity"]["status"] != "verified":
                failure = "Codex rollout identity could not be verified"
            return failure
        if cli == "kimi":
            session_id, text = _m_adapters_kimi.parse_kimi_stream(stdout_bytes, expect_json=False)
            if expected_session and session_id != expected_session:
                raise _m_errors.DeliveryError("Kimi resumed a different executor session")
            if update_state_session:
                self.state["executor_session_id"] = session_id
            last_message_path = os.path.join(directory, "last-message.txt")
            _m_files.secure_write(last_message_path, _m_secret_guard.redact_text(text))
            result["last_message"] = _m_files.relative_path(last_message_path, self.state_dir)
            result["last_message_sha256"] = _m_files.sha256_file(last_message_path)
            result["executor_response"] = {"result": _m_secret_guard.redact_text(text), "completed": True, "is_error": False}
            identity, usage = _m_adapters_kimi.verify_kimi_session(session_id, executor)
            identity = dict(identity)
            identity["thread_id"] = session_id
            identity["adapter"] = "kimi"
            result["rollout_identity"] = identity
            result["usage"] = usage
            result["executor_session_id"] = session_id
            result["delegation_metrics"] = {"model_calls": None, "tool_calls": None,
                                             "duration_seconds": result.get("duration_seconds"),
                                             "reconciliation": "unavailable"}
            if result["exit_code"] != 0:
                return f"Kimi CLI exited {result['exit_code']}"
            if identity.get("status") != "verified":
                return "Kimi session identity could not be verified"
            return None
        session_id, final_text, usage, meta = _m_adapters_pi.parse_pi_bytes(stdout_bytes)
        if expected_session and session_id != expected_session:
            raise _m_errors.DeliveryError("Pi resumed a different executor session")
        if update_state_session:
            self.state["executor_session_id"] = session_id
        last_message_path = os.path.join(directory, "last-message.txt")
        _m_files.secure_write(last_message_path, _m_secret_guard.redact_text(final_text))
        result["last_message"] = _m_files.relative_path(last_message_path, self.state_dir)
        result["last_message_sha256"] = _m_files.sha256_file(last_message_path)
        result["executor_response"] = {"result": _m_secret_guard.redact_text(final_text), "is_error": meta["is_error"],
                                        "completed": meta["completed"], "usage": usage}
        identity = _m_adapters_pi.verify_pi_session(session_id, executor,
                                     session_dir or os.path.join(self.state_dir, "pi-sessions", "executor"),
                                     cwd)
        result["rollout_identity"] = identity
        result["usage"] = usage
        result["executor_session_id"] = session_id
        result["delegation_metrics"] = {"model_calls": None, "tool_calls": None,
                                         "duration_seconds": result.get("duration_seconds"),
                                         "reconciliation": "unavailable"}
        failure = None
        if result["exit_code"] != 0:
            failure = f"Pi CLI exited {result['exit_code']}"
        if meta["is_error"]:
            failure = (failure + "; " if failure else "") + "Pi stream ended with an error"
        if failure is None and not meta["completed"]:
            failure = "Pi stream needs one agent_settled event"
        if failure is None and identity.get("status") != "verified":
            failure = "Pi session identity could not be verified"
        return failure

    def _executor_turn_prompt(self, checkpoint, manifest, instruction, correction):
        prompt = _m_verdicts.render(self.template("executor.md"), {
            "contract": _m_runtime.prompt_json_text(self.role_contract("executor")), "checkpoint": checkpoint["name"],
            "instruction": instruction, "correction": correction or "None.",
            "executor_context": self.executor_context_text(checkpoint=checkpoint),
            "required_changes": _m_runtime.prompt_json_text(manifest or []), "stage_name": checkpoint["name"],
            "role_label": "isolated workspace executor"})
        if self.state.get("pending_findings_structured"):
            prompt += ("\n\nSTRUCTURED REJECTED FINDINGS (JSON; fix each ID, scenario, expected vs actual at its "
                       "location, and check sibling paths):\n"
                       + _m_runtime.prompt_json_text(self.state["pending_findings_structured"]))
        prompt += self._executor_spec_gap_prompt_block()
        prompt += self._document_executor_section_text()
        return _m_secret_guard.redact_text(prompt)

    def _cutoff_new_session_warning(self, checkpoint_number, repo_rel=None):
        for item in reversed(self.state.get("intents", [])):
            if item.get("kind") != "executor":
                continue
            b = item.get("binding") or {}
            if checkpoint_number is not None and b.get("checkpoint") not in (None, checkpoint_number):
                continue
            if repo_rel is not None and b.get("repo") not in (None, repo_rel):
                continue
            rec = item.get("reconciliation") or {}
            started_marker = os.path.isfile(os.path.join(self.state_dir, item["directory"], "started"))
            cut_off = (item.get("status") == "superseded"
                       and "interrupt" in str((item.get("superseded") or {}).get("reason", ""))) \
                or (rec.get("decision") == "record_failure" and started_marker)
            if cut_off:
                return ("PARTIAL CHANGES WARNING: the previous attempt of this call was cut off and may have left "
                        "partial changes in the working tree. Inspect the current files first and complete or "
                        "clean up those partial edits before making further changes.")
        return ""

    def _executor_will_resume_session(self, cli):
        if cli == "pi":
            return bool(self.state.get("executor_session_id"))
        return bool(self.state.get("executor_started"))

    def executor_turn(self, checkpoint, instruction, correction):
        prev_active = self.state.get("active_attempt")
        resume_intent = None
        if prev_active is not None and not prev_active.get("parallel"):
            resume_intent = next((i for i in self.state.get("intents", [])
                                  if i.get("kind") == "executor" and i.get("directory") == prev_active.get("executor_log")
                                  and i.get("status") in ("intended", "started", "reconciliation_required")
                                  and i.get("provider_waiting")), None)
        if resume_intent is not None:
            attempt_number = prev_active["number"]
            attempt_dir = prev_active["directory"]
            directory = os.path.join(self.state_dir, prev_active["executor_log"])
            manifest = prev_active.get("required_changes")
        else:
            attempt_number = len(checkpoint["attempts"]) + 1
            attempt_dir = os.path.join("checkpoints", f"{checkpoint['number']:04d}", f"attempt-{attempt_number:02d}")
            directory = os.path.join(self.state_dir, attempt_dir, f"executor-turn-{self.state['executor_turns'] + 1:04d}")
            os.makedirs(directory, mode=0o700, exist_ok=True)
            manifest = checkpoint.get("required_changes")
            if manifest is None:
                manifest = self.state.pop("planned_required_changes", [])
                checkpoint["required_changes"] = manifest
            _m_files.atomic_json(os.path.join(self.state_dir, attempt_dir, "required-changes.json"), manifest)
            self.state["active_attempt"] = {
                "number": attempt_number, "directory": attempt_dir, "required_changes": manifest,
                "required_change_results": None, "required_change_failures": [],
                "executor_log": _m_files.relative_path(directory, self.state_dir),
                "executor_stdout_sha256": None, "executor_stderr_sha256": None, "executor_process": None,
                "executor_failure": "executor turn did not return", "checks": [], "artifacts": [], "reviews": [],
                "evidence_revision": 0, "evidence": None, "evidence_sha256": None, "evidence_tree_sha256": None,
                "apply_backups": {}, "retained_backups": {}, "directory_intents": {}, "check_rounds": 1,
                "accepted_records": None,
            }
        prompt_path = os.path.join(directory, "prompt.txt")
        if resume_intent is not None and os.path.isfile(prompt_path):
            with open(prompt_path, encoding="utf-8") as stream:
                prompt = stream.read()
        else:
            prompt = self._executor_turn_prompt(checkpoint, manifest, instruction, correction)
        executor = self.contract["executor"]
        cli = _m_adapters_common.role_cli(executor, "executor")
        if not self._executor_will_resume_session(cli) and resume_intent is None:
            warning = self._cutoff_new_session_warning(checkpoint["number"])
            if warning:
                prompt += "\n\n" + warning
        if resume_intent is None or not os.path.isfile(prompt_path):
            _m_files.secure_write(prompt_path, prompt)
        stdin_text = None
        output_path = None
        if resume_intent is not None:
            intent = resume_intent
            command = list(resume_intent.get("argv") or [])
            if cli == "codex":
                output_path = os.path.join(directory, "last-message.fifo")
                stdin_text = prompt
        elif cli == "codex":
            command = list(executor["command"])
            resumed = self.state["executor_started"]
            if resumed:
                if not self.state["executor_session_id"]:
                    raise _m_errors.DeliveryError("cannot resume Codex before its assigned thread ID was persisted")
                command += ["resume", self.state["executor_session_id"]]
            command += ["--model", executor["model"], "-c", f'model_reasoning_effort="{executor["effort"]}"',
                        "-c", f'model_provider="{executor["provider"]}"',
                        "-c", 'cli_auth_credentials_store="auto"',
                        "-c", 'sandbox_workspace_write.network_access=false', "--ignore-user-config", "--ignore-rules",
                        "--strict-config"]
            if resumed:
                command += ["-c", 'sandbox_mode="workspace-write"']
            else:
                command += ["--sandbox", "workspace-write", "-C", self.repository, "--color", "never"]
            output_path = os.path.join(directory, "last-message.fifo")
            command += ["--json", "--output-last-message", output_path, "-"]
            stdin_text = prompt
        elif cli == "kimi":
            _m_adapters_kimi.ensure_kimi_thinking_effort(executor["home"], executor["effort"])
            command = list(executor["command"])
            if self.state["executor_started"]:
                if not self.state["executor_session_id"]:
                    raise _m_errors.DeliveryError("cannot resume Kimi before its assigned session ID was persisted")
                command += ["-S", self.state["executor_session_id"]]
            else:
                profile_path = os.path.join(self.state_dir, "executor-0-agent.md")
                _m_files.secure_write(profile_path, "---\nname: supervised-delivery-executor\n"
                             "description: Isolated workspace executor\ntools:\n  - Read\n  - Grep\n  - Glob\n"
                             "  - Edit\n  - Write\n  - Bash\n---\nWork only in the isolated workspace.\n")
                command += ["--agent-file", profile_path]
            command += ["-p", _m_runtime.prompt_argument(prompt, prompt_path, "executor"),
                        "--output-format", "stream-json",
                        "--model", executor.get("model_alias", executor["model"]), "--yolo"]
        else:
            pi_session_dir = os.path.join(self.state_dir, "pi-sessions", "executor")
            os.makedirs(pi_session_dir, mode=0o700, exist_ok=True)
            pi_session_id = self.state["executor_session_id"] or str(uuid.uuid4())
            self.state["executor_session_id"] = pi_session_id
            command = list(executor["command"]) + _m_adapters_pi._pi_common_flags(executor) + [
                "--tools", "read,bash,edit,write,grep,find,ls", "--no-mcp", "--session-dir", pi_session_dir,
                "--session-id", pi_session_id, "--", _m_runtime.prompt_argument(prompt, prompt_path, "executor")]
        if resume_intent is None:
            binding = {"checkpoint": checkpoint["number"], "attempt": attempt_number,
                       "prompt_sha256": hashlib.sha256(prompt.encode("utf-8")).hexdigest()}
            intent = self.admit_call("executor", "", directory, command, binding)
        self.state["status"] = "running"
        self.save()

        def mark_started():
            self.state["executor_started"] = True
            intent["status"] = "started"
            self.save()

        executor_timeout = min(executor.get("timeout_seconds", 3600), self.remaining_seconds())
        with _m_files.FileLock(os.path.join(self.state_dir, "executor.lock")):
            result = self._run_model_process(
                cli, executor, os.path.join(directory, "stdout.json"), os.path.join(directory, "stderr.log"),
                lambda: _m_process.run_process(
                    command, self.repository, os.path.join(directory, "stdout.json"),
                    os.path.join(directory, "stderr.log"), executor_timeout, stdin_text=stdin_text,
                    lock_fd=self.repository_lock.stream.fileno(), aux_path=output_path, on_start=mark_started,
                    start_marker=os.path.join(directory, "started"),
                    home=None if cli == "pi" else executor["home"]), intent=intent)
        if cli == "codex":
            message = _m_secret_guard.redact_malformed_text(result.pop("aux_output").decode("utf-8", errors="replace"))
            last_message = os.path.join(directory, "last-message.txt")
            _m_files.secure_write(last_message, message)
            result.update({"argv": command, "cwd": self.repository, "stdout": _m_files.relative_path(directory, self.state_dir) + "/stdout.json",
                           "stderr": _m_files.relative_path(directory, self.state_dir) + "/stderr.log",
                           "last_message": _m_files.relative_path(last_message, self.state_dir)})
            result["stdout_sha256"] = _m_files.sha256_file(os.path.join(directory, "stdout.json"))
            result["stderr_sha256"] = _m_files.sha256_file(os.path.join(directory, "stderr.log"))
            result["last_message_sha256"] = hashlib.sha256(message.encode("utf-8")).hexdigest()
        else:
            result.update({"argv": command, "cwd": self.repository, "stdout": _m_files.relative_path(directory, self.state_dir) + "/stdout.json",
                           "stderr": _m_files.relative_path(directory, self.state_dir) + "/stderr.log"})
            result["stdout_sha256"] = _m_files.sha256_file(os.path.join(directory, "stdout.json"))
            result["stderr_sha256"] = _m_files.sha256_file(os.path.join(directory, "stderr.log"))
        _m_files.atomic_json(os.path.join(directory, "process.json"), result)
        self.complete_executor_turn(checkpoint, directory, result)

    def _record_malformed_spec_gaps(self, malformed):
        if not malformed:
            return
        bucket = self.state.setdefault("malformed_spec_gap_markers", [])
        for item in malformed:
            entry = dict(item)
            entry["at"] = _m_runtime.utcnow()
            bucket.append(entry)
        self.event("spec_gap_marker_malformed", count=len(malformed))

    def _note_repeat_spec_gaps(self, already):
        if not already:
            return
        notes = self.state.setdefault("spec_gap_repeat_notes", [])
        for item in already:
            if not any(n.get("question") == item["question"] for n in notes):
                notes.append({"question": item["question"], "answer": item["answer"]})
        lines = ["SPEC_GAP already answered by the owner (do not ask again; apply this answer):"]
        lines.extend(f"- {item['question']} -> {item['answer']}" for item in already)
        block = "\n".join(lines)
        prior = self.state.get("pending_correction")
        self.state["pending_correction"] = block + (f"\n\n{prior}" if prior else "")

    def _repeat_gap_notes_text(self):
        notes = self.state.get("spec_gap_repeat_notes") or []
        if not notes or not self.policy("spec_gap_stop"):
            return ""
        lines = ["SPEC_GAP already answered by the owner:"]
        lines.extend(f"- {n['question']} -> {n['answer']}" for n in notes)
        return "\n".join(lines)

    def _executor_spec_gap_prompt_block(self):
        if not self.policy("spec_gap_stop"):
            return ""
        answers = self.state.get("spec_gap_answers") or []
        if not answers:
            return ""
        compact = [{"question": a.get("question"), "answer": a.get("answer")} for a in answers[-20:]]
        return ("\n\nOWNER ANSWERS TO SPEC GAPS (binding assumptions; do not stop on these questions again):\n"
                + _m_runtime.prompt_json_text(compact))

    def complete_executor_turn(self, checkpoint, directory, result):
        expected_stdout = _m_files.relative_path(directory, self.state_dir) + "/stdout.json"
        expected_stderr = _m_files.relative_path(directory, self.state_dir) + "/stderr.log"
        if result.get("cwd") != self.repository or result.get("stdout") != expected_stdout \
                or result.get("stderr") != expected_stderr or not isinstance(result.get("argv"), list):
            raise _m_errors.DeliveryError("saved executor process does not match the active attempt")
        self.guard_secret_files("executor")
        if not isinstance(result.get("stdout_sha256"), str) or not isinstance(result.get("stderr_sha256"), str) \
                or _m_files.sha256_file(os.path.join(directory, "stdout.json")) != result["stdout_sha256"] \
                or _m_files.sha256_file(os.path.join(directory, "stderr.log")) != result["stderr_sha256"]:
            raise _m_errors.DeliveryError("executor output changed after its process record; refusing to recover it")
        _, changes = _m_snapshots.enforce_allowed(self.repository, self.baseline, self.contract["allowed_writes"], snapshot=self.snapshot_for)
        self.guard_git()
        active = self.state["active_attempt"]
        required_results = _m_verdicts.evaluate_required_changes(active["required_changes"], self.baseline, self.repository)
        active["required_change_results"] = required_results
        active["required_change_failures"] = [item["path"] + ": " + item["reason"] for item in required_results if not item["pass"]]
        result["required_changes"] = required_results
        result["required_changes_ok"] = not active["required_change_failures"]
        cli = _m_adapters_common.role_cli(self.contract["executor"], "executor")
        adapter_label = {"kimi": "Kimi", "codex": "Codex", "pi": "Pi"}[cli]
        if result["exit_code"] == 127:
            raise _m_errors.DeliveryError(f"{adapter_label} executor CLI could not start; see {directory}")
        failure = self._executor_adapter_outcome(
            directory, result, expected_session=self.state.get("executor_session_id"),
            session_dir=os.path.join(self.state_dir, "pi-sessions", "executor") if cli == "pi" else None,
            update_state_session=True)
        active["executor_stdout_sha256"] = result["stdout_sha256"]
        active["executor_stderr_sha256"] = result["stderr_sha256"]
        active["executor_process"] = copy.deepcopy(result)
        active["executor_failure"] = failure
        _m_files.atomic_json(os.path.join(directory, "process.json"), result)
        intent = self.intent_for(directory)
        if intent is not None:
            self.complete_intent(intent, result, save=False)
        response_text = (result.get("executor_response") or {}).get("result") or ""
        if self.policy("spec_gap_stop") and response_text:
            parsed_gap = sd_spec_gaps.parse_spec_gap_markers(response_text)
            if parsed_gap["malformed"]:
                self._record_malformed_spec_gaps(parsed_gap["malformed"])
            if parsed_gap["gaps"]:
                unanswered, already = sd_spec_gaps.split_answered_gaps(
                    parsed_gap["gaps"], self.state.get("spec_gap_answers"))
                if already:
                    self._note_repeat_spec_gaps(already)
                if unanswered:
                    self.state["pending_spec_gaps"] = copy.deepcopy(unanswered)
                    self.state["pending_gap_resume"] = {
                        "prior_phase": "executor",
                        "instruction": self.state.get("pending_instruction")}
                    self.state["active_attempt"] = None
                    self.state["pending_owner_action"] = {
                        "kind": "spec_gap", "gaps": unanswered,
                        "malformed_spec_gaps": copy.deepcopy(self.state.get("malformed_spec_gap_markers") or []),
                        "command": f"answer-spec-gap --state-dir {self.state_dir} --file <answers.json>"}
                    self.state["phase"] = "awaiting_owner"
                    self.state["status"] = "awaiting_owner"
                    self.event("spec_gap_stop", count=len(unanswered))
                    self.save()
                    return
        if self._dispute_and_unchanged_check(self.repository, response_text, bool(failure), active):
            return
        self.state["phase"] = "checks"
        self.save()
        self.event("executor_turn", checkpoint=checkpoint["number"], attempt=active["number"],
                   exit_code=result["exit_code"], resumed="resume" in result["argv"], changed_paths=changes,
                   required_changes_ok=result["required_changes_ok"])

    def _parallel_scope_failures(self, checkpoint, pre_wave_path):
        if not os.path.isfile(pre_wave_path):
            return ["parallel pre-wave snapshot is missing"]
        before = _m_files.load_json(pre_wave_path)
        after = self.snapshot_for(self.repository)
        stages = checkpoint.get("stages", [])

        def in_scope(path):
            for stage in stages:
                writes = stage.get("writes") or []
                if _m_snapshots.allowed(path, writes):
                    return True
                probe = path + "/__parallel_scope_probe__"
                if _m_snapshots.allowed(probe, writes):
                    return True
                for pattern in writes:
                    literal_parts = []
                    for part in pattern.split("/"):
                        if any(character in part for character in "*?["):
                            break
                        literal_parts.append(part)
                    prefix = "/".join(literal_parts)
                    if prefix == path or prefix.startswith(path + "/"):
                        return True
            return False

        return [f"parallel stage writes scope violation: {path}" for path in _m_snapshots.changed_paths(before, after)
                if path != "." and not in_scope(path)]

    def _finish_parallel_lane(self, lane, intent, result):
        executor = self.contract["executor"]
        cli = _m_adapters_common.role_cli(executor, "executor")
        label = {"kimi": "Kimi", "codex": "Codex", "pi": "Pi"}[cli]
        directory = os.path.join(self.state_dir, lane["executor_log"])
        already_outcome = isinstance(result.get("executor_response"), dict) and "rollout_identity" in result
        if cli == "codex" and not already_outcome:
            aux_bytes = result.pop("aux_output", None)
            if aux_bytes is not None:
                message = _m_secret_guard.redact_malformed_text(aux_bytes.decode("utf-8", errors="replace"))
                _m_files.secure_write(os.path.join(directory, "last-message.txt"), message)
                result["last_message"] = _m_files.relative_path(os.path.join(directory, "last-message.txt"), self.state_dir)
                result["last_message_sha256"] = hashlib.sha256(message.encode("utf-8")).hexdigest()
            elif "last_message_sha256" not in result and os.path.isfile(os.path.join(directory, "last-message.txt")):
                result["last_message"] = _m_files.relative_path(os.path.join(directory, "last-message.txt"), self.state_dir)
                result["last_message_sha256"] = _m_files.sha256_file(os.path.join(directory, "last-message.txt"))
        result.update({"argv": lane.get("argv") or result.get("argv"), "cwd": self.repository,
                       "stdout": lane["executor_log"] + "/stdout.json", "stderr": lane["executor_log"] + "/stderr.log"})
        if cli == "codex" and "last_message" not in result:
            result["last_message"] = lane["executor_log"] + "/last-message.txt"
        result["stdout_sha256"] = _m_files.sha256_file(os.path.join(directory, "stdout.json"))
        result["stderr_sha256"] = _m_files.sha256_file(os.path.join(directory, "stderr.log"))
        if not already_outcome:
            _m_files.atomic_json(os.path.join(directory, "process.json"), result)
        if result.get("exit_code") == 127:
            raise _m_errors.DeliveryError(f"{label} executor CLI could not start; see {directory}")
        required_results = _m_verdicts.evaluate_required_changes(lane.get("required_changes", []), self.baseline, self.repository)
        lane["required_change_results"] = required_results
        lane["required_change_failures"] = [item["path"] + ": " + item["reason"] for item in required_results if not item["pass"]]
        result["required_changes"] = required_results
        result["required_changes_ok"] = not lane["required_change_failures"]
        if already_outcome:
            failure = result.get("executor_failure")
            if failure is None and result.get("exit_code") not in (0, None):
                failure = f"{label} CLI exited {result['exit_code']}"
        else:
            try:
                failure = self._executor_adapter_outcome(
                    directory, result, expected_session=lane.get("session_id"),
                    session_dir=lane.get("session_dir"), update_state_session=False)
            except _m_errors.DeliveryError as exc:
                failure = str(exc)
            result["executor_failure"] = failure
        lane["executor_failure"] = failure
        identity = result.get("rollout_identity") or {}
        lane["rollout_identity"] = copy.deepcopy(identity)
        lane["session_id"] = identity.get("thread_id") or identity.get("session_id") or result.get("executor_session_id") or lane.get("session_id")
        lane["executor_stdout_sha256"] = result["stdout_sha256"]
        lane["executor_stderr_sha256"] = result["stderr_sha256"]
        _m_files.atomic_json(os.path.join(directory, "process.json"), result)
        lane["executor_process_sha256"] = _m_files.sha256_file(os.path.join(directory, "process.json"))
        lane["executor_process"] = copy.deepcopy(result)
        lane["status"] = "processed"
        intent_obj = intent if intent is not None else self.intent_for(directory)
        if intent_obj is not None:
            self.complete_intent(intent_obj, result, save=False)
        return lane

    def _aggregate_parallel_attempt(self, checkpoint, lane_records, changes):
        active = self.state["active_attempt"]
        attempt_dir = os.path.join(self.state_dir, active["directory"])
        scope_failures = self._parallel_scope_failures(checkpoint, os.path.join(attempt_dir, "pre-wave-tree.json"))
        combined_results = []
        combined_failures = []
        outcome_failures = []
        for lane in lane_records:
            combined_results.extend(lane.get("required_change_results") or [])
            combined_failures.extend(lane.get("required_change_failures") or [])
            if lane.get("executor_failure"):
                outcome_failures.append(lane["executor_failure"])
        outcome_failures.extend(scope_failures)
        first_lane = lane_records[0] if lane_records else {}
        first_process = first_lane.get("executor_process") or {}
        active["lanes"] = lane_records
        active["executor_log"] = first_lane.get("executor_log")
        active["executor_process"] = copy.deepcopy(first_process) if first_process else None
        active["executor_stdout_sha256"] = first_lane.get("executor_stdout_sha256")
        active["executor_stderr_sha256"] = first_lane.get("executor_stderr_sha256")
        active["required_change_results"] = combined_results
        active["required_change_failures"] = combined_failures
        active["executor_failure"] = "; ".join(outcome_failures) if outcome_failures else None
        lane_sessions = {str(lane.get("lane_index")): lane.get("session_id") for lane in lane_records if lane.get("session_id")}
        if lane_sessions:
            self.state["executor_lane_sessions"] = lane_sessions
            self.state["executor_session_id"] = lane_sessions.get("0") or self.state.get("executor_session_id")
        if any(lane.get("started") or lane.get("executor_process") for lane in lane_records):
            self.state["executor_started"] = True
        self.state["phase"] = "checks"
        self.save()
        self.event("executor_turn", checkpoint=checkpoint["number"], attempt=active["number"],
                   exit_code=first_process.get("exit_code"), parallel=True, lanes=len(lane_records),
                   resumed=any("resume" in (lane.get("argv") or []) for lane in lane_records),
                   changed_paths=changes, required_changes_ok=not combined_failures)

    def _recover_parallel_executor_turn(self, checkpoint):
        active = self.state["active_attempt"]
        lanes = active.get("lanes") or []
        if not lanes:
            raise _m_errors.DeliveryError("parallel executor active attempt has no lane records; owner reconciliation is required")
        self.guard_secret_files("executor")
        _, changes = _m_snapshots.enforce_allowed(self.repository, self.baseline, self.contract["allowed_writes"], snapshot=self.snapshot_for)
        self.guard_git()
        lane_records = []
        for lane in lanes:
            directory = os.path.join(self.state_dir, lane["executor_log"])
            process_path = os.path.join(directory, "process.json")
            if os.path.isfile(process_path):
                lane_records.append(self._finish_parallel_lane(lane, self.intent_for(directory), _m_files.load_json(process_path)))
                continue
            intent = self.intent_for(directory)
            if intent is not None and intent.get("status") in ("intended", "started", "reconciliation_required") \
                    and not self.retry_allowed(directory):
                raise _m_errors.DeliveryError(f"executor intent {intent['intent_id']} has an unknown outcome; "
                                    "owner reconciliation is required before any further call")
            required_results = _m_verdicts.evaluate_required_changes(lane.get("required_changes", []), self.baseline, self.repository)
            lane["required_change_results"] = required_results
            lane["required_change_failures"] = [item["path"] + ": " + item["reason"] for item in required_results if not item["pass"]]
            lane["executor_failure"] = "previous parallel executor lane was interrupted; evidence covers the actual partial workspace"
            lane["rollout_identity"] = lane.get("rollout_identity") or {}
            lane["executor_stdout_sha256"] = _m_files.optional_sha256_file(os.path.join(directory, "stdout.json"))
            lane["executor_stderr_sha256"] = _m_files.optional_sha256_file(os.path.join(directory, "stderr.log"))
            lane["executor_process_sha256"] = None
            lane["executor_process"] = None
            lane["status"] = "interrupted"
            lane_records.append(lane)
        self._aggregate_parallel_attempt(checkpoint, lane_records, changes)

    def parallel_executor_turn(self, checkpoint):
        existing_active = self.state.get("active_attempt")
        if existing_active and existing_active.get("parallel"):
            self._recover_parallel_executor_turn(checkpoint)
            return
        stages = checkpoint.get("stages") or []
        max_parallel = self.contract.get("max_parallel_executors", 2)
        if type(max_parallel) is not int or max_parallel not in (2, 3) or not 2 <= len(stages) <= max_parallel:
            raise _m_errors.DeliveryError("parallel executor turn requires 2..max_parallel_executors stages (2 or 3)")
        executor = self.contract["executor"]
        cli = _m_adapters_common.role_cli(executor, "executor")
        if cli == "kimi":
            _m_adapters_kimi.ensure_kimi_thinking_effort(executor["home"], executor["effort"])
        attempt_number = len(checkpoint["attempts"]) + 1
        attempt_dir = os.path.join("checkpoints", f"{checkpoint['number']:04d}", f"attempt-{attempt_number:02d}")
        attempt_abs = os.path.join(self.state_dir, attempt_dir)
        os.makedirs(attempt_abs, mode=0o700, exist_ok=True)
        correction = self.state.get("pending_correction") or "None."
        existing_sessions = self.state.get("executor_lane_sessions") or {}
        lanes = []
        prompts = []
        combined_manifest = []
        for index, stage in enumerate(stages):
            global_turn = self.state["executor_turns"] + index + 1
            lane_dir_rel = os.path.join(attempt_dir, f"lane-{index}-executor-turn-{global_turn:04d}")
            lane_abs = os.path.join(self.state_dir, lane_dir_rel)
            os.makedirs(lane_abs, mode=0o700, exist_ok=True)
            lane_manifest = copy.deepcopy(stage.get("required_changes") or [])
            combined_manifest.extend(copy.deepcopy(lane_manifest))
            prompt = _m_verdicts.render(self.template("executor.md"), {
                "contract": _m_runtime.prompt_json_text(self.role_contract("executor")), "checkpoint": stage["checkpoint"],
                "instruction": stage["instruction"], "correction": correction,
                "executor_context": self.executor_context_text(checkpoint=checkpoint),
                "required_changes": _m_runtime.prompt_json_text(lane_manifest), "stage_name": stage["checkpoint"],
                "role_label": f"parallel executor lane {index}"})
            prompt = _m_secret_guard.redact_text(prompt)
            _m_files.secure_write(os.path.join(lane_abs, "prompt.txt"), prompt)
            prompts.append(prompt)
            lane_session = existing_sessions.get(str(index))
            if index == 0 and lane_session is None and self.state.get("executor_started") and self.state.get("executor_session_id"):
                lane_session = self.state["executor_session_id"]
            lane_session_dir = None
            if cli == "pi":
                lane_session = lane_session or str(uuid.uuid4())
                lane_session_dir = os.path.join(self.state_dir, "pi-sessions", f"executor-lane-{index}")
                os.makedirs(lane_session_dir, mode=0o700, exist_ok=True)
            lanes.append({
                "lane_index": index, "stage": copy.deepcopy(stage), "directory": lane_dir_rel,
                "executor_log": lane_dir_rel, "session_id": lane_session, "session_dir": lane_session_dir,
                "required_changes": lane_manifest, "prompt_sha256": hashlib.sha256(prompt.encode("utf-8")).hexdigest(),
                "intent_id": None, "status": "prepared", "started": False,
            })
        _m_files.atomic_json(os.path.join(attempt_abs, "required-changes.json"), combined_manifest)
        checkpoint["required_changes"] = copy.deepcopy(combined_manifest)
        _m_files.atomic_json(os.path.join(attempt_abs, "pre-wave-tree.json"), self.snapshot_for(self.repository))
        self.state["active_attempt"] = {
            "number": attempt_number, "directory": attempt_dir, "required_changes": combined_manifest,
            "required_change_results": None, "required_change_failures": [],
            "executor_log": lanes[0]["executor_log"],
            "executor_stdout_sha256": None, "executor_stderr_sha256": None, "executor_process": None,
            "executor_failure": "executor turn did not return", "checks": [], "artifacts": [], "reviews": [],
            "evidence_revision": 0, "evidence": None, "evidence_sha256": None, "evidence_tree_sha256": None,
            "apply_backups": {}, "retained_backups": {}, "directory_intents": {}, "check_rounds": 1,
            "accepted_records": None, "parallel": True, "lanes": lanes,
        }
        if cli == "pi":
            self.state["executor_lane_sessions"] = {str(lane["lane_index"]): lane["session_id"] for lane in lanes}
            self.state["executor_session_id"] = lanes[0]["session_id"]
        self.save()
        lane_stdin = []
        lane_aux = []
        intents = []
        for index, lane in enumerate(lanes):
            lane_abs = os.path.join(self.state_dir, lane["executor_log"])
            prompt = prompts[index]
            prompt_path = os.path.join(lane_abs, "prompt.txt")
            lane_session = lane.get("session_id")
            stdin_text = None
            aux_path = None
            if cli == "codex":
                command = list(executor["command"])
                if lane_session:
                    command += ["resume", lane_session]
                command += ["--model", executor["model"], "-c", f'model_reasoning_effort="{executor["effort"]}"',
                            "-c", f'model_provider="{executor["provider"]}"',
                            "-c", 'cli_auth_credentials_store="auto"',
                            "-c", 'sandbox_workspace_write.network_access=false', "--ignore-user-config", "--ignore-rules",
                            "--strict-config"]
                if lane_session:
                    command += ["-c", 'sandbox_mode="workspace-write"']
                else:
                    command += ["--sandbox", "workspace-write", "-C", self.repository, "--color", "never"]
                aux_path = os.path.join(lane_abs, "last-message.fifo")
                command += ["--json", "--output-last-message", aux_path, "-"]
                stdin_text = prompt
            elif cli == "kimi":
                command = list(executor["command"])
                if lane_session:
                    command += ["-S", lane_session]
                else:
                    profile_path = os.path.join(self.state_dir, f"executor-{index}-agent.md")
                    _m_files.secure_write(profile_path, "---\nname: supervised-delivery-executor\n"
                                 "description: Isolated workspace executor\ntools:\n  - Read\n  - Grep\n  - Glob\n"
                                 "  - Edit\n  - Write\n  - Bash\n---\nWork only in the isolated workspace.\n")
                    command += ["--agent-file", profile_path]
                command += ["-p", _m_runtime.prompt_argument(prompt, prompt_path, "executor"),
                            "--output-format", "stream-json",
                            "--model", executor.get("model_alias", executor["model"]), "--yolo"]
            else:
                command = list(executor["command"]) + _m_adapters_pi._pi_common_flags(executor) + [
                    "--tools", "read,bash,edit,write,grep,find,ls", "--no-mcp", "--session-dir", lane["session_dir"],
                    "--session-id", lane_session, "--", _m_runtime.prompt_argument(prompt, prompt_path, "executor")]
            lane["argv"] = command
            lane_stdin.append(stdin_text)
            lane_aux.append(aux_path)
            binding = {"checkpoint": checkpoint["number"], "attempt": attempt_number, "lane": index,
                       "prompt_sha256": lane["prompt_sha256"]}
            intents.append(self.admit_call("executor", "", lane_abs, command, binding))
            lane["intent_id"] = intents[-1]["intent_id"]
        self.state["status"] = "running"
        self.save()
        timeouts = [min(executor.get("timeout_seconds", 3600), self.remaining_seconds()) for _lane in lanes]

        active_processes = []
        abort_event = threading.Event()

        def run_lane(index):
            lane = lanes[index]
            lane_abs = os.path.join(self.state_dir, lane["executor_log"])
            intent = intents[index]

            def mark_started_no_save():
                intent["status"] = "started"
                lane["started"] = True

            result = self._run_model_process(
                cli, executor, os.path.join(lane_abs, "stdout.json"), os.path.join(lane_abs, "stderr.log"),
                lambda: _m_process.run_process(
                    lane["argv"], self.repository, os.path.join(lane_abs, "stdout.json"),
                    os.path.join(lane_abs, "stderr.log"), timeouts[index], stdin_text=lane_stdin[index],
                    lock_fd=self.repository_lock.stream.fileno(), aux_path=lane_aux[index],
                    on_start=mark_started_no_save, start_marker=os.path.join(lane_abs, "started"),
                    home=None if cli == "pi" else executor["home"], active_processes=active_processes),
                intent=intent, abort_event=abort_event)
            if abort_event.is_set():
                raise _m_errors.Interrupted("parallel executor wave interrupted")
            return result

        results = [None] * len(lanes)
        pool = None
        with _m_files.FileLock(os.path.join(self.state_dir, "executor.lock")):
            try:
                pool = concurrent.futures.ThreadPoolExecutor(max_workers=len(lanes))
                futures = {pool.submit(run_lane, index): index for index in range(len(lanes))}
                for future in concurrent.futures.as_completed(futures):
                    results[futures[future]] = future.result()
            except BaseException:
                abort_event.set()
                for proc in list(active_processes):
                    try:
                        _m_process.terminate_process(proc)
                    except Exception:
                        pass
                raise
            finally:
                if pool is not None:
                    pool.shutdown(wait=True)
        self.guard_secret_files("executor")
        _, changes = _m_snapshots.enforce_allowed(self.repository, self.baseline, self.contract["allowed_writes"], snapshot=self.snapshot_for)
        self.guard_git()
        lane_records = []
        for index, lane in enumerate(lanes):
            lane_records.append(self._finish_parallel_lane(lane, intents[index], results[index]))
        self._aggregate_parallel_attempt(checkpoint, lane_records, changes)
