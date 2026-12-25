"""Delivery mixin for controller turns, architect reviews and matrix validation."""

import copy
import hashlib
import os
import uuid

from sd_engine.adapters import codex as _m_adapters_codex
from sd_engine.adapters import common as _m_adapters_common
from sd_engine.adapters import kimi as _m_adapters_kimi
from sd_engine.adapters import pi as _m_adapters_pi
from sd_engine import errors as _m_errors
from sd_engine import files as _m_files
from sd_engine import matrix as _m_matrix
from sd_engine import process as _m_process
from sd_engine import runtime as _m_runtime
from sd_engine import secret_guard as _m_secret_guard
from sd_engine import snapshots as _m_snapshots
from sd_engine import verdicts as _m_verdicts



class SingleControllerMixin:
    def architect_turn(self, prompt):
        spec = self.contract.get("architect")
        if not isinstance(spec, dict):
            raise _m_errors.ContractError("architect role spec is required in contract.architect")
        if _m_adapters_common.role_cli(spec, "architect") != "kimi":
            raise _m_errors.ContractError("architect role must use the kimi adapter")
        number = self.state.get("architect_turns", 0) + 1
        directory = os.path.join(self.state_dir, "architect", f"turn-{number:04d}")
        os.makedirs(directory, mode=0o700, exist_ok=True)
        prompt_path = os.path.join(directory, "prompt.txt")
        _m_files.secure_write(prompt_path, prompt)
        _m_adapters_kimi.ensure_kimi_thinking_effort(spec["home"], spec["effort"])
        command = list(spec["command"])
        resumed = bool(self.state.get("architect_session_id"))
        if resumed:
            command += ["-S", self.state["architect_session_id"]]
        else:
            profile_path = os.path.join(self.state_dir, "architect-agent.md")
            _m_files.secure_write(profile_path, "---\nname: supervised-delivery-architect\n"
                         "description: Read-only architect reviewer\ntools:\n  - Read\n  - Grep\n  - Glob\n"
                         "disallowedTools:\n  - Shell\n  - Bash\n  - Write\n  - Edit\n  - MultiEdit\n  - Agent\n"
                         "  - MCP\n  - WebSearch\n  - FetchURL\n---\nRead only and return the requested JSON.\n")
            command += ["--agent-file", profile_path]
        command += ["-p", _m_runtime.prompt_argument(prompt, prompt_path, "architect"),
                    "--output-format", "stream-json", "--add-dir", self.state_dir,
                    "--model", spec.get("model_alias") or spec["model"]]
        binding = {"architect_turn": number, "prompt_sha256": hashlib.sha256(prompt.encode("utf-8")).hexdigest()}
        intent = self.admit_call("architect", "", directory, command, binding)
        self.state["status"] = "running"
        self.save()
        before = self.snapshot_for(self.repository)

        def mark_started():
            intent["status"] = "started"
            self.save()

        result = _m_process.run_process(command, self.repository, os.path.join(directory, "stdout.json"),
                             os.path.join(directory, "stderr.log"),
                             min(spec.get("timeout_seconds", 1800), self.remaining_seconds()),
                             lock_fd=self.repository_lock.stream.fileno(), on_start=mark_started,
                             start_marker=os.path.join(directory, "started"), home=spec["home"])
        result.update({"argv": command, "cwd": self.repository,
                       "stdout": _m_files.relative_path(directory, self.state_dir) + "/stdout.json",
                       "stderr": _m_files.relative_path(directory, self.state_dir) + "/stderr.log"})
        result["stdout_sha256"] = _m_files.sha256_file(os.path.join(directory, "stdout.json"))
        result["stderr_sha256"] = _m_files.sha256_file(os.path.join(directory, "stderr.log"))
        self.begin_read_only("architect", before)
        try:
            if result["exit_code"] != 0 or result.get("timed_out"):
                _m_files.atomic_json(os.path.join(directory, "process.json"), result)
                self.complete_intent(intent, result, save=False)
                self.save()
                raise _m_errors.DeliveryError(f"architect CLI failed with exit {result['exit_code']} (dir={directory})")
            with open(os.path.join(directory, "stdout.json"), "rb") as stream:
                stdout_bytes = stream.read()
            session_id, raw_text = _m_adapters_kimi.parse_kimi_stream(stdout_bytes, expect_json=False)
            identity, usage = _m_adapters_kimi.verify_kimi_session(session_id, spec)
            if identity.get("status") != "verified":
                raise _m_errors.DeliveryError("architect session identity not verified")
            result["usage"] = usage
            result["architect_session_id"] = session_id
            result["architect_identity"] = identity
            result["delegation_metrics"] = {"model_calls": 1, "tool_calls": 0,
                                             "duration_seconds": result.get("duration_seconds"),
                                             "reconciliation": "unavailable"}
            _m_files.atomic_json(os.path.join(directory, "process.json"), result)
            self.complete_intent(intent, result, save=False)
            self.state["architect_session_id"] = session_id
            self.save()
            self.guard_unchanged(before, "architect")
        finally:
            self.end_read_only()
        try:
            candidate = _m_runtime.parse_json_document(raw_text, "architect response")
        except _m_errors.DeliveryError as exc:
            return None, f"architect response is not valid JSON: {exc}"
        if not isinstance(candidate, dict):
            return None, "architect response must be a JSON object"
        return candidate, None

    def _single_repo_matrix_review_prompt(self, matrix_rows):
        spec_sources = self.state.get("spec_sources") or []
        spec_block = "\n\n".join(f"--- VERBATIM SPEC {s['path']} sha256={s['sha256']} ---\n{s['content']}\n--- END ---"
                                 for s in spec_sources) or "No external spec sources configured; task is the spec."
        checks = [{"id": c["id"], "command": c["command"]}
                  for c in self.effective_checks()]
        feedback = self.state.get("matrix_gate_feedback")
        return (
            "ARCHITECT MATRIX REVIEW (single-repository delivery; review controller's matrix before code).\n"
            "Return ONE JSON object with decision ('approve' or 'reject'), findings (array of objects with "
            "id, severity, repo, spec_ref, problem, evidence, required_change — all non-empty strings) and "
            "notes (array of strings). Only wrong or missing rows or checks, or hidden spec gaps may block; "
            "taste and alternative designs go to notes. Read the real repository read-only to verify.\n\n"
            f"TASK (verbatim):\n{self.contract['task']}\n\n"
            f"WORKING DIRECTORY:\n{self.repository}\n\n"
            f"{spec_block}\n\n"
            f"DECLARED CHECKS:\n{_m_runtime.prompt_json_text(checks)}\n\n"
            f"CONTRACT MATRIX UNDER REVIEW:\n{_m_runtime.prompt_json_text(matrix_rows)}\n\n"
            f"PREVIOUS ARCHITECT FINDINGS (if re-review):\n{_m_runtime.prompt_json_text(feedback or [])}"
        )

    def template(self, name):
        base = os.path.join(_m_runtime.SKILL_DIR, "templates")
        v2_path = os.path.join(base, "v2", name)
        path = v2_path if int(self.policy("verdict_format")) == 2 and os.path.isfile(v2_path) \
            else os.path.join(base, name)
        with open(path, encoding="utf-8") as stream:
            return stream.read()

    def validate_controller_response(self, response, phase):
        action = response.get("action")
        expected = {"execute", "needs_authorization"} if phase == "plan" else {"accept", "reject", "fail", "needs_authorization"}
        if not isinstance(action, str) or action not in expected:
            raise _m_errors.DeliveryError(f"controller action {action!r} is invalid for phase {phase}")
        if action == "execute":
            check_ids = {check["id"] for check in self.effective_checks()}
            artifacts = set(self.contract["definition_of_done"].get("artifacts", []))

            def validate_manifest(supplied):
                manifest = []
                if supplied is not None:
                    if not isinstance(supplied, list) or not supplied:
                        raise _m_errors.DeliveryError("required_changes, when supplied, must be a non-empty list")
                    paths = set()
                    for item in supplied:
                        if not isinstance(item, dict) or not isinstance(item.get("path"), str):
                            raise _m_errors.DeliveryError("each required_changes item needs a path")
                        path = item["path"]
                        try:
                            _m_snapshots.validate_repository_path(path, "required_changes path")
                        except _m_errors.ContractError as exc:
                            raise _m_errors.DeliveryError(f"required_changes path is invalid: {path}") from exc
                        if _m_secret_guard.secret_file_path(path) or not _m_snapshots.allowed(path, self.contract["allowed_writes"]):
                            raise _m_errors.DeliveryError(f"required_changes path is secret or outside allowed_writes: {path}")
                        if path in paths or self.baseline.get(path, {}).get("type") in ("dir", "dirlink", "link"):
                            raise _m_errors.DeliveryError(f"required_changes path is duplicated or not a regular-file path: {path}")
                        paths.add(path)
                        must_change = item.get("must_change", True)
                        required_strings = item.get("required_strings", [])
                        forbidden_strings = item.get("forbidden_strings", [])
                        if type(must_change) is not bool or not isinstance(required_strings, list) \
                                or not isinstance(forbidden_strings, list) \
                                or any(not isinstance(value, str) or not value for value in required_strings + forbidden_strings) \
                                or ("required_strings" in item and not required_strings) \
                                or set(required_strings) & set(forbidden_strings) \
                                or (not must_change and not required_strings and not forbidden_strings):
                            raise _m_errors.DeliveryError(f"required_changes item is empty or contradictory: {path}")
                        manifest.append({"path": path, "must_change": must_change,
                                         "required_strings": required_strings, "forbidden_strings": forbidden_strings})
                return manifest

            def literal_prefix_parts(pattern):
                parts = []
                for part in pattern.split("/"):
                    if any(character in part for character in "*?["):
                        break
                    parts.append(part)
                return parts

            def writes_overlap(first, second):
                first_parts = literal_prefix_parts(first)
                second_parts = literal_prefix_parts(second)
                shared = min(len(first_parts), len(second_parts))
                return first_parts[:shared] == second_parts[:shared]

            def writes_inside_allowed(pattern):
                for allowed_pattern in self.contract["allowed_writes"]:
                    if pattern == allowed_pattern or _m_snapshots.allowed(pattern, [allowed_pattern]):
                        return True
                    if allowed_pattern.endswith("/**") and pattern == allowed_pattern[:-3]:
                        return True
                return False

            def validate_writes(raw_writes, require_nonempty):
                if raw_writes is None:
                    if require_nonempty:
                        raise _m_errors.DeliveryError("parallel stages require a non-empty writes list")
                    return None
                if not isinstance(raw_writes, list) or not raw_writes \
                        or not all(isinstance(item, str) and item for item in raw_writes):
                    raise _m_errors.DeliveryError("parallel stage writes must be a non-empty list of globs")
                for pattern in raw_writes:
                    try:
                        _m_snapshots.validate_repository_path(pattern, "parallel stage writes", glob=True)
                    except _m_errors.ContractError as exc:
                        raise _m_errors.DeliveryError(f"parallel stage writes are invalid: {pattern}") from exc
                    first_segment = pattern.split("/", 1)[0]
                    if any(character in first_segment for character in "*?["):
                        raise _m_errors.DeliveryError("parallel stage writes must use a literal first path segment")
                    if _m_secret_guard.secret_file_path(pattern) or not writes_inside_allowed(pattern):
                        raise _m_errors.DeliveryError(f"parallel stage writes are secret or outside allowed_writes: {pattern}")
                if len(set(raw_writes)) != len(raw_writes):
                    raise _m_errors.DeliveryError("parallel stage writes must be unique")
                return list(raw_writes)

            state_matrix = (getattr(self, "state", None) or {}).get("contract_matrix") or []
            state_matrix_ids = {row["id"] for row in state_matrix if isinstance(row, dict) and "id" in row}
            matrix_ids = state_matrix_ids
            if "contract_matrix" in response:
                matrix = response["contract_matrix"]
                if not isinstance(matrix, list) or not matrix or len(matrix) > _m_matrix.CONTRACT_MATRIX_MAX_ROWS:
                    raise _m_errors.DeliveryError(f"contract_matrix must be a 1..{_m_matrix.CONTRACT_MATRIX_MAX_ROWS} row array")
                normalized_matrix = []
                seen_matrix_ids = set()
                for row in matrix:
                    if not isinstance(row, dict) or not set(_m_matrix.CONTRACT_MATRIX_ROW_KEYS) <= set(row) \
                            or any(not isinstance(row[key], str) or not row[key].strip()
                                   for key in _m_matrix.CONTRACT_MATRIX_ROW_KEYS):
                        raise _m_errors.DeliveryError("each contract_matrix row requires 7 non-empty string fields")
                    if row["id"] in seen_matrix_ids:
                        raise _m_errors.DeliveryError(f"duplicate contract_matrix row id: {row['id']}")
                    seen_matrix_ids.add(row["id"])
                    normalized_matrix.append({key: row[key] for key in _m_matrix.CONTRACT_MATRIX_ROW_KEYS})
                if len(_m_runtime.prompt_json_text(normalized_matrix).encode("utf-8")) > _m_matrix.CONTRACT_MATRIX_MAX_BYTES:
                    raise _m_errors.DeliveryError("contract_matrix exceeds its byte size cap")
                response["contract_matrix"] = normalized_matrix
                matrix_ids = seen_matrix_ids | state_matrix_ids

            def validate_matrix_rows(raw, label):
                if raw is None:
                    return []
                if not isinstance(raw, list) or any(not isinstance(item, str) or not item for item in raw):
                    raise _m_errors.DeliveryError(f"{label} must be an array of non-empty row ID strings")
                if not set(raw) <= matrix_ids:
                    raise _m_errors.DeliveryError(f"{label} references unknown contract_matrix IDs")
                return list(dict.fromkeys(raw))

            top_matrix_rows = validate_matrix_rows(response.get("matrix_rows"), "matrix_rows")
            if "matrix_rows" in response:
                response["matrix_rows"] = top_matrix_rows

            def validate_stage_item(item):
                if not isinstance(item, dict):
                    raise _m_errors.DeliveryError("each parallel stage must be an object")
                if not isinstance(item.get("checkpoint"), str) or not item["checkpoint"].strip() \
                        or not isinstance(item.get("instruction"), str) or not item["instruction"].strip():
                    raise _m_errors.DeliveryError("each parallel stage needs non-empty checkpoint and instruction")
                if not isinstance(item.get("checks"), list) or not item["checks"] \
                        or not isinstance(item.get("artifacts"), list) \
                        or not all(isinstance(value, str) for value in item["checks"] + item["artifacts"]):
                    raise _m_errors.DeliveryError("each parallel stage needs a non-empty checks list and an artifacts list")
                if len(set(item["checks"])) != len(item["checks"]) or not set(item["checks"]) <= check_ids \
                        or not set(item["artifacts"]) <= artifacts:
                    raise _m_errors.DeliveryError("stage checks/artifacts must be unique declared definition-of-done IDs")
                return {"checkpoint": item["checkpoint"], "instruction": item["instruction"],
                        "checks": list(item["checks"]), "artifacts": list(item["artifacts"]),
                        "required_changes": validate_manifest(item.get("required_changes")),
                        "writes": item.get("writes"),
                        "matrix_rows": validate_matrix_rows(item.get("matrix_rows"), "stage matrix_rows")}

            if "stages" in response:
                raw_stages = response["stages"]
                if not isinstance(raw_stages, list) or not raw_stages:
                    raise _m_errors.DeliveryError("execute response needs a non-empty stages list")
                max_parallel = self.contract.get("max_parallel_executors", 1)
                if type(max_parallel) is not int or max_parallel not in (1, 2, 3):
                    max_parallel = 1
                if len(raw_stages) > max_parallel:
                    raise _m_errors.DeliveryError(f"parallel stages exceed max_parallel_executors: {len(raw_stages)} > {max_parallel}")
                stages = [validate_stage_item(item) for item in raw_stages]
                multi_stage = len(stages) > 1
                for stage in stages:
                    stage["writes"] = validate_writes(stage["writes"], require_nonempty=multi_stage)
                if len({stage["checkpoint"] for stage in stages}) != len(stages):
                    raise _m_errors.DeliveryError("parallel stage checkpoint names must be unique")
                if not isinstance(response.get("final"), bool):
                    raise _m_errors.DeliveryError("execute response needs final, a non-empty checks list and an artifacts list")
                wave_checks = []
                wave_artifacts = []
                for stage in stages:
                    for value in stage["checks"]:
                        if value not in wave_checks:
                            wave_checks.append(value)
                    for value in stage["artifacts"]:
                        if value not in wave_artifacts:
                            wave_artifacts.append(value)
                if response["final"] and (set(wave_checks) != check_ids or set(wave_artifacts) != artifacts):
                    raise _m_errors.DeliveryError("a final stage must select every definition-of-done check and artifact")
                if multi_stage:
                    for first_index, first_stage in enumerate(stages):
                        for second_stage in stages[first_index + 1:]:
                            for first_write in first_stage["writes"]:
                                for second_write in second_stage["writes"]:
                                    if writes_overlap(first_write, second_write):
                                        raise _m_errors.DeliveryError(
                                            f"parallel stage writes overlap: {first_write} and {second_write}")
                            for item in first_stage["required_changes"]:
                                if _m_snapshots.allowed(item["path"], second_stage["writes"]):
                                    raise _m_errors.DeliveryError(
                                        f"parallel stage writes overlap: required_changes path {item['path']} "
                                                f"is inside the other stage writes")
                            for item in second_stage["required_changes"]:
                                if _m_snapshots.allowed(item["path"], first_stage["writes"]):
                                    raise _m_errors.DeliveryError(
                                        f"parallel stage writes overlap: required_changes path {item['path']} "
                                                f"is inside the other stage writes")
                    for stage in stages:
                        for item in stage["required_changes"]:
                            if not _m_snapshots.allowed(item["path"], stage["writes"]):
                                raise _m_errors.DeliveryError(
                                    f"required_changes path is outside its parallel stage writes: {item['path']}")
                combined_manifest = [item for stage in stages for item in stage["required_changes"]]
                response["stages"] = stages
                response["checkpoint"] = stages[0]["checkpoint"]
                response["instruction"] = stages[0]["instruction"] if len(stages) == 1 else \
                    "\n\n".join(stage["instruction"] for stage in stages)
                response["final"] = response["final"]
                response["checks"] = wave_checks
                response["artifacts"] = wave_artifacts
                response["required_changes"] = combined_manifest
                self.state["planned_required_changes"] = combined_manifest
            else:
                if not isinstance(response.get("checkpoint"), str) or not response["checkpoint"].strip() \
                        or not isinstance(response.get("instruction"), str) or not response["instruction"].strip():
                    raise _m_errors.DeliveryError("execute response needs non-empty checkpoint and instruction")
                if not isinstance(response.get("final"), bool) \
                        or not isinstance(response.get("checks"), list) or not response["checks"] \
                        or not isinstance(response.get("artifacts"), list):
                    raise _m_errors.DeliveryError("execute response needs final, a non-empty checks list and an artifacts list")
                if not all(isinstance(item, str) for item in response["checks"] + response["artifacts"]):
                    raise _m_errors.DeliveryError("stage checks/artifacts must contain strings")
                if len(set(response["checks"])) != len(response["checks"]) or not set(response["checks"]) <= check_ids \
                        or not set(response["artifacts"]) <= artifacts:
                    raise _m_errors.DeliveryError("stage checks/artifacts must be unique declared definition-of-done IDs")
                if response["final"] and (set(response["checks"]) != check_ids or set(response["artifacts"]) != artifacts):
                    raise _m_errors.DeliveryError("a final stage must select every definition-of-done check and artifact")
                supplied = response.get("required_changes")
                manifest = validate_manifest(supplied)
                if supplied is not None:
                    response["required_changes"] = manifest
                self.state["planned_required_changes"] = manifest
                writes = validate_writes(response.get("writes"), require_nonempty=False) if "writes" in response else None
                response["stages"] = [{"checkpoint": response["checkpoint"], "instruction": response["instruction"],
                                        "checks": list(response["checks"]), "artifacts": list(response["artifacts"]),
                                        "required_changes": manifest, "writes": writes,
                                        "matrix_rows": list(top_matrix_rows)}]
        if action == "reject" and (not isinstance(response.get("correction"), str) or not response["correction"].strip()):
            raise _m_errors.DeliveryError("reject response needs a precise non-empty correction")
        if action == "fail" and (not isinstance(response.get("reason"), str) or not response["reason"].strip()):
            raise _m_errors.DeliveryError("fail response needs a non-empty reason")
        if action == "accept" and not isinstance(response.get("done"), bool):
            raise _m_errors.DeliveryError("accept response needs boolean done")
        if action == "needs_authorization" \
                and (not isinstance(response.get("required_action"), str) or not response["required_action"].strip()):
            raise _m_errors.DeliveryError("needs_authorization response needs the exact required_action")

    def guard_controller_interruptions(self):
        for intent in self.state.setdefault("controller_intents", []):
            if self.retry_allowed(intent["directory"]):
                continue
            if not os.path.isfile(os.path.join(self.state_dir, intent["directory"], "process.json")):
                raise _m_errors.DeliveryError("a previous controller exit status is unknown after interruption; "
                                    "owner reconciliation is required and no new external call will be made")
        turns = os.path.join(self.state_dir, "turns")
        if not os.path.exists(turns):
            return
        with os.scandir(turns) as entries:
            for entry in entries:
                if entry.name.startswith("controller-") and entry.is_dir(follow_symlinks=False) \
                        and os.path.lexists(os.path.join(entry.path, "started")) \
                        and not self.retry_allowed(entry.path) \
                        and not os.path.isfile(os.path.join(entry.path, "process.json")):
                    raise _m_errors.DeliveryError("a previous controller exit status is unknown after interruption; "
                                        "owner reconciliation is required and no new external call will be made")

    def _controller_adapter_parse(self, directory, stdout_bytes):
        controller = self.contract["controller"]
        cli = _m_adapters_common.role_cli(controller, "controller")
        if cli == "kimi":
            session_id, response = _m_adapters_kimi.parse_kimi_bytes(stdout_bytes)
            identity, usage = _m_adapters_kimi.verify_kimi_session(session_id, controller)
            identity = dict(identity)
            identity["thread_id"] = session_id
            identity["adapter"] = "kimi"
            return session_id, response, identity, usage
        if cli == "pi":
            session_id, final_text, usage, meta = _m_adapters_pi.parse_pi_bytes(stdout_bytes)
            if meta["is_error"] or not meta["completed"]:
                raise _m_errors.DeliveryError("Pi controller stream needs one successful terminal turn")
            response = _m_runtime.parse_json_document(final_text, "controller")
            identity = _m_adapters_pi.verify_pi_session(session_id, controller,
                                         os.path.join(self.state_dir, "pi-sessions", "controller"), self.repository)
            return session_id, response, identity, usage
        message_path = os.path.join(directory, "last-message.txt")
        message_bytes = b""
        if os.path.isfile(message_path):
            with open(message_path, "rb") as stream:
                message_bytes = stream.read()
        session_id, codex_response = _m_adapters_codex.parse_codex_bytes(stdout_bytes, message_bytes)
        if codex_response["is_error"] or not codex_response["completed"]:
            raise _m_errors.DeliveryError("Codex controller stream needs one successful terminal turn")
        response = _m_runtime.parse_json_document(codex_response["result"], "controller")
        identity = dict(_m_adapters_codex.verify_codex_rollout(session_id, controller, self.repository))
        identity["adapter"] = "codex"
        return session_id, response, identity, codex_response.get("usage")

    def controller_turn(self, phase, evidence=None, evidence_sha256=None):
        self.guard_controller_interruptions()
        number = self.state["controller_turns"] + 1
        directory = os.path.join(self.state_dir, "turns", f"controller-{number:04d}")
        os.makedirs(directory, mode=0o700, exist_ok=True)
        binding = self.controller_binding(phase, evidence_sha256)
        _m_files.atomic_json(os.path.join(directory, "request.json"), binding)
        controller = self.contract["controller"]
        fresh_acceptance = phase == "evaluate" and controller.get("controller_acceptance_mode", "resume") == "fresh"
        if fresh_acceptance:
            self.state["controller_session_id"] = None
        resumed = bool(self.state["controller_session_id"]) and not fresh_acceptance
        details = {"phase": phase, "checkpoint": self.state["current_checkpoint"],
                   "checkpoints": [{key: copy.deepcopy(item.get(key)) for key in
                                    ("number", "name", "final", "checks", "artifacts", "attempts")}
                                   for item in self.state["checkpoints"]]}
        if int(self.policy("verdict_format")) == 2:
            details["review_policy"] = self.policy("review_policy")
            details["contract_matrix"] = copy.deepcopy(self.state.get("contract_matrix") or [])
        lessons = list(self.state.get("lessons_snapshot") or []) if phase == "plan" else []
        if lessons:
            details["lessons"] = lessons
            merged_ids = list(dict.fromkeys(
                list(self.state.get("lessons_injected", [])) + [item["id"] for item in lessons]))
            self.state["lessons_injected"] = merged_ids
        if self.state.get("matrix_gate_feedback"):
            details["matrix_gate_feedback"] = copy.deepcopy(self.state["matrix_gate_feedback"])
        if evidence is not None:
            details["evidence"] = {"path": self.state["current_evidence"], "sha256": evidence_sha256}
        if fresh_acceptance:
            prompt = _m_verdicts.render(self.template("controller-acceptance.md"), {
                "contract": _m_runtime.prompt_json_text(self.role_contract("controller")), "state_dir": self.state_dir,
                "phase": phase, "context": _m_runtime.prompt_json_text(details)})
        elif resumed and phase != "plan":
            prompt = _m_verdicts.render(self.template("controller-resume.md"), {
                "contract_sha256": self.contract_sha256, "state_dir": self.state_dir,
                "phase": phase, "context": _m_runtime.prompt_json_text(details)})
        else:
            prompt = _m_verdicts.render(self.template("controller.md"), {
                "contract": _m_runtime.prompt_json_text(self.role_contract("controller")), "state_dir": self.state_dir,
                "phase": phase, "context": _m_runtime.prompt_json_text(details)})
        prompt = _m_secret_guard.redact_text(prompt)
        prompt_path = os.path.join(directory, "prompt.txt")
        _m_files.secure_write(prompt_path, prompt)
        cli = _m_adapters_common.role_cli(controller, "controller")
        adapter_label = {"kimi": "Kimi", "codex": "Codex", "pi": "Pi"}[cli]
        stdin_text = None
        aux_path = None
        pi_session_id = None
        if cli == "kimi":
            _m_adapters_kimi.ensure_kimi_thinking_effort(controller["home"], controller["effort"])
            command = list(controller["command"])
            if self.state["controller_session_id"]:
                command += ["-S", self.state["controller_session_id"]]
            else:
                profile_path = os.path.join(self.state_dir, "controller-agent.md")
                _m_files.secure_write(profile_path, "---\nname: supervised-delivery-read-only\n"
                             "description: Read-only evidence controller\ntools:\n  - Read\n  - Grep\n  - Glob\n"
                             "disallowedTools:\n  - Shell\n  - Write\n  - Edit\n  - MultiEdit\n  - Agent\n"
                             "  - MCP\n  - WebSearch\n  - FetchURL\n---\nRead only the supplied evidence and repository.\n")
                command += ["--agent-file", profile_path]
            command += ["-p", _m_runtime.prompt_argument(prompt, prompt_path, "Kimi controller"),
                        "--output-format", "stream-json", "--add-dir", self.state_dir,
                        "--model", controller.get("model_alias", controller["model"])]
        elif cli == "pi":
            pi_session_dir = os.path.join(self.state_dir, "pi-sessions", "controller")
            os.makedirs(pi_session_dir, mode=0o700, exist_ok=True)
            pi_session_id = str(uuid.uuid4()) if fresh_acceptance else (self.state["controller_session_id"] or str(uuid.uuid4()))
            self.state["controller_session_id"] = pi_session_id
            command = list(controller["command"]) + _m_adapters_pi._pi_common_flags(controller) + [
                "--tools", "read,grep,find,ls", "--no-mcp", "--session-dir", pi_session_dir,
                "--session-id", pi_session_id, "--", _m_runtime.prompt_argument(prompt, prompt_path, "controller")]
        else:
            aux_path = os.path.join(directory, "last-message.fifo")
            stdin_text = prompt
            command = list(controller["command"])
            if resumed:
                command += ["resume", self.state["controller_session_id"]]
            command += ["--model", controller["model"], "-c", f'model_reasoning_effort="{controller["effort"]}"',
                        "-c", f'model_provider="{controller["provider"]}"',
                        "-c", 'cli_auth_credentials_store="auto"',
                        "-c", 'sandbox_workspace_write.network_access=false', "--ignore-user-config", "--ignore-rules",
                        "--strict-config"]
            if resumed:
                command += ["-c", 'sandbox_mode="read-only"']
            else:
                command += ["--sandbox", "read-only", "-C", self.repository, "--color", "never"]
            command += ["--json", "--output-last-message", aux_path, "-"]
        intent = self.admit_call("controller", "", directory, command, binding)
        self.state.setdefault("controller_intents", []).append(
            {"number": number, "intent_id": intent["intent_id"],
             "directory": _m_files.relative_path(directory, self.state_dir), "binding": binding})
        self.state["status"] = "running"
        self.save()
        before = self.snapshot_for(self.repository)
        self.begin_read_only("controller", before)

        def mark_started():
            intent["status"] = "started"
            self.save()

        controller_timeout = min(controller.get("timeout_seconds", 3600), self.remaining_seconds())
        result = _m_process.run_process(command, self.repository, os.path.join(directory, "stdout.jsonl"),
                             os.path.join(directory, "stderr.log"), controller_timeout, stdin_text=stdin_text,
                             lock_fd=self.repository_lock.stream.fileno(), aux_path=aux_path, on_start=mark_started,
                             start_marker=os.path.join(directory, "started"),
                             home=None if cli == "pi" else controller["home"])
        result.update({"argv": command, "cwd": self.repository, "stdout": _m_files.relative_path(directory, self.state_dir) + "/stdout.jsonl",
                       "stderr": _m_files.relative_path(directory, self.state_dir) + "/stderr.log"})
        if cli == "codex":
            message = _m_secret_guard.redact_malformed_text(result.pop("aux_output", b"").decode("utf-8", errors="replace"))
            last_message_path = os.path.join(directory, "last-message.txt")
            _m_files.secure_write(last_message_path, message)
            result["last_message"] = _m_files.relative_path(last_message_path, self.state_dir)
            result["last_message_sha256"] = hashlib.sha256(message.encode("utf-8")).hexdigest()
        result["stdout_sha256"] = _m_files.sha256_file(os.path.join(directory, "stdout.jsonl"))
        result["stderr_sha256"] = _m_files.sha256_file(os.path.join(directory, "stderr.log"))
        _m_files.atomic_json(os.path.join(directory, "process.json"), result)
        self.guard_unchanged(before, "controller")
        self.end_read_only()
        if result["exit_code"] == 127:
            raise _m_errors.DeliveryError(f"{adapter_label} controller CLI could not start; see {directory}")
        if result["exit_code"] != 0:
            with open(os.path.join(directory, "stderr.log"), "rb") as stream:
                diagnostic = stream.read(4096).decode("utf-8", "replace").strip().splitlines()
            detail = _m_secret_guard.redact_text(diagnostic[0]) if diagnostic else f"see {directory}/stderr.log"
            raise _m_errors.DeliveryError(f"{adapter_label} controller CLI failed with exit {result['exit_code']}: {detail}")
        try:
            with open(os.path.join(directory, "stdout.jsonl"), "rb") as stream:
                stdout_bytes = stream.read()
            if hashlib.sha256(stdout_bytes).hexdigest() != result["stdout_sha256"]:
                raise _m_errors.DeliveryError(f"{adapter_label} stdout changed after its process record; the decision is discarded")
            if cli == "codex" and _m_files.sha256_file(os.path.join(directory, "last-message.txt")) != result.get("last_message_sha256"):
                raise _m_errors.DeliveryError("Codex controller last-message changed after its process record; the decision is discarded")
            session_id, response, identity, usage = self._controller_adapter_parse(directory, stdout_bytes)
            result["controller_identity"] = identity
            result["usage"] = usage
            if cli == "kimi":
                result["delegation_metrics"] = {"model_calls": 1, "tool_calls": 0,
                                                 "duration_seconds": result["duration_seconds"], "reconciliation": "matches"}
            elif cli == "codex":
                result["delegation_metrics"] = _m_adapters_codex.codex_delegation_metrics(
                    identity.get("path"), os.path.join(directory, "stdout.jsonl"), usage, result["duration_seconds"])
            else:
                result["delegation_metrics"] = {"model_calls": None, "tool_calls": None,
                                                 "duration_seconds": result["duration_seconds"], "reconciliation": "unavailable"}
            _m_files.atomic_json(os.path.join(directory, "process.json"), result)
            self.complete_intent(intent, result)
        except _m_errors.DeliveryError as exc:
            if result["timed_out"]:
                raise _m_errors.DeliveryError(f"{adapter_label} controller timed out without a resumable response; see {directory}") from exc
            raise
        response = _m_secret_guard.redact_value(response)
        if self.state["controller_session_id"] and session_id != self.state["controller_session_id"]:
            raise _m_errors.DeliveryError(f"{adapter_label} resumed a different controller session")
        self.record_controller_session(session_id)
        if result["exit_code"] != 0:
            raise _m_errors.DeliveryError(f"{adapter_label} controller CLI failed with exit {result['exit_code']}; see {directory}")
        self.validate_controller_response(response, phase)
        if self.controller_binding(phase) != binding:
            raise _m_errors.DeliveryError("controller input evidence changed during the turn; its decision was not saved")
        _m_files.atomic_json(os.path.join(directory, "decision.json"), {"session_id": session_id, "response": response})
        self.state["pending_controller_decision"] = {"binding": binding, "response": response}
        self.event("controller_decision", phase=phase, action=response["action"], log=_m_files.relative_path(directory, self.state_dir))
        self.save()
        return response

    def record_controller_session(self, session_id):
        self.state["controller_session_id"] = session_id
        sessions = self.state.setdefault("controller_session_ids", [])
        if session_id not in sessions:
            sessions.append(session_id)

    def controller_binding(self, phase, evidence_sha256=None):
        active = self.state["active_attempt"]
        evidence_path = os.path.join(self.state_dir, self.state["current_evidence"]) \
            if phase == "evaluate" else None
        return {"phase": phase, "checkpoint": self.state["current_checkpoint"],
                "attempt": active["number"] if active else None,
                "evidence": self.state.get("current_evidence") if phase == "evaluate" else None,
                "evidence_sha256": (evidence_sha256 or _m_files.sha256_file(evidence_path)) if evidence_path else None}

    def verified_saved_controller_decision(self, directory, phase):
        saved_decision = _m_files.load_json(os.path.join(directory, "decision.json"))
        session_id = saved_decision.get("session_id") if isinstance(saved_decision, dict) else None
        response = saved_decision.get("response") if isinstance(saved_decision, dict) else None
        controller_cli = _m_adapters_common.role_cli(self.contract["controller"], "controller")
        valid_session = _m_adapters_common.valid_id(session_id, "kimi") if controller_cli == "kimi" else _m_adapters_common.valid_id(session_id, "codex")
        if not valid_session or not isinstance(response, dict):
            raise _m_errors.DeliveryError("saved controller decision needs a session ID and JSON object response")
        process = _m_files.load_json(os.path.join(directory, "process.json"))
        stdout_path = os.path.join(directory, "stdout.jsonl")
        with open(stdout_path, "rb") as stream:
            stdout_bytes = stream.read()
        if process.get("exit_code") != 0 or not isinstance(process.get("stdout_sha256"), str) \
                or not isinstance(process.get("stderr_sha256"), str) \
                or hashlib.sha256(stdout_bytes).hexdigest() != process["stdout_sha256"] \
                or _m_files.sha256_file(os.path.join(directory, "stderr.log")) != process["stderr_sha256"]:
            raise _m_errors.DeliveryError("saved controller process or logs are invalid for its decision")
        recorded_session, recorded_response, identity, usage = self._controller_adapter_parse(directory, stdout_bytes)
        recorded_response = _m_secret_guard.redact_value(recorded_response)
        self.validate_controller_response(recorded_response, phase)
        if recorded_session != session_id or recorded_response != response:
            raise _m_errors.DeliveryError("saved controller decision does not match its hashed process output")
        if process.get("controller_identity", {}).get("identity_sha256") != identity["identity_sha256"] \
                or process.get("usage") != usage:
            raise _m_errors.DeliveryError("saved controller identity or usage changed after its decision")
        return session_id, response

    def _single_matrix_gate_stop(self, source, message):
        self.state["status"] = "awaiting_owner"
        self.state["phase"] = "awaiting_owner"
        self.state["pending_owner_action"] = {
            "kind": "matrix_gate_blocked", "source": source, "message": str(message),
            "command": f"run --state-dir {self.state_dir}"}
        self.event("matrix_gate_blocked", source=source)
        self.save()

    def controller_decision(self, phase, evidence=None, evidence_sha256=None, force_new=False):
        binding = self.controller_binding(phase, evidence_sha256)
        pending = None if force_new else self.state.get("pending_controller_decision")
        if pending is None:
            intent = None if force_new else next(
                (item for item in reversed(self.state.setdefault("controller_intents", []))
                 if item.get("binding") == binding and not self.retry_allowed(item["directory"])), None)
            if intent is not None:
                directory = os.path.join(self.state_dir, intent["directory"])
                request_path = os.path.join(directory, "request.json")
                if os.path.isfile(request_path) and _m_files.load_json(request_path) != binding:
                    raise _m_errors.DeliveryError("saved controller request does not match its pre-start intent")
                decision_path = os.path.join(directory, "decision.json")
                if os.path.isfile(decision_path):
                    session_id, response = self.verified_saved_controller_decision(directory, phase)
                else:
                    process_path = os.path.join(directory, "process.json")
                    stdout_path = os.path.join(directory, "stdout.jsonl")
                    if os.path.isfile(process_path):
                        process = _m_files.load_json(process_path)
                        with open(stdout_path, "rb") as stream:
                            stdout_bytes = stream.read()
                        if process.get("exit_code") != 0:
                            raise _m_errors.DeliveryError("saved controller process failed without a decision; inspect its logs")
                        if not isinstance(process.get("stdout_sha256"), str) \
                                or not isinstance(process.get("stderr_sha256"), str) \
                                or hashlib.sha256(stdout_bytes).hexdigest() != process["stdout_sha256"] \
                                or _m_files.sha256_file(os.path.join(directory, "stderr.log")) != process["stderr_sha256"]:
                            raise _m_errors.DeliveryError("saved controller output changed after interruption; its decision is not recovered")
                    else:
                        raise _m_errors.DeliveryError("controller exit status is unknown after interruption; "
                                            "owner reconciliation is required and the external call will not be repeated")
                    session_id, response, identity, usage = self._controller_adapter_parse(directory, stdout_bytes)
                    if "controller_identity" not in process and "usage" not in process:
                        process["controller_identity"] = identity
                        process["usage"] = usage
                        _m_files.atomic_json(process_path, process)
                        durable_intent = self.intent_for(directory)
                        if durable_intent is None:
                            raise _m_errors.DeliveryError("saved controller process has no durable intent")
                        self.complete_intent(durable_intent, process, save=False)
                    elif process.get("controller_identity", {}).get("identity_sha256") != identity["identity_sha256"] \
                            or process.get("usage") != usage:
                        raise _m_errors.DeliveryError("saved controller identity or usage changed during recovery")
                    response = _m_secret_guard.redact_value(response)
                    self.validate_controller_response(response, phase)
                    _m_files.atomic_json(decision_path, {"session_id": session_id, "response": response})
                if self.state["controller_session_id"] and session_id != self.state["controller_session_id"]:
                    raise _m_errors.DeliveryError("saved controller decision belongs to a different session")
                self.record_controller_session(session_id)
                self.state["pending_controller_decision"] = {"binding": binding, "response": response}
                self.save()
                return response
            return self.controller_turn(phase, evidence, evidence_sha256)
        if pending.get("binding") != binding or not isinstance(pending.get("response"), dict):
            raise _m_errors.DeliveryError("saved controller decision does not match the current checkpoint and evidence")
        directory = os.path.join(self.state_dir, "turns", f"controller-{self.state['controller_turns']:04d}")
        request_path = os.path.join(directory, "request.json")
        if os.path.isfile(request_path) and _m_files.load_json(request_path) != binding:
            raise _m_errors.DeliveryError("pending controller decision does not match its saved request")
        session_id, response = self.verified_saved_controller_decision(directory, phase)
        if response != pending["response"] or session_id != self.state["controller_session_id"]:
            raise _m_errors.DeliveryError("pending controller decision does not match its hashed process output")
        return response
