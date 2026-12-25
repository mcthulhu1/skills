"""Workspace Phase 0 mixin for architect, chief and discovery phases."""

import copy
import hashlib
import json
import os
import uuid

from sd_engine.adapters import codex as _m_adapters_codex
from sd_engine.adapters import common as _m_adapters_common
from sd_engine.adapters import identity as _m_adapters_identity
from sd_engine.adapters import kimi as _m_adapters_kimi
from sd_engine.adapters import pi as _m_adapters_pi
from sd_engine import errors as _m_errors
from sd_engine import files as _m_files
from sd_engine import matrix as _m_matrix
from sd_engine.phase0 import brief as _m_phase0_brief
from sd_engine.phase0 import lanes as _m_phase0_lanes
from sd_engine import process as _m_process
from sd_engine import runtime as _m_runtime
from sd_engine import scope as _m_scope
from sd_engine import secret_guard as _m_secret_guard



class Phase0WsChiefMixin:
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
        if self.state.get("architect_session_id"):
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
        before = self._workspace_guard_snapshot(strict_all=True)
        self.begin_read_only("discovery-architect", before)
        result = None
        failure = None
        identity = None
        session_id = None
        raw_text = ""
        try:
            result = _m_process.run_process(command, self.workspace_root, os.path.join(directory, "stdout.json"),
                                 os.path.join(directory, "stderr.log"),
                                 min(spec.get("timeout_seconds", 1800), self.remaining_seconds()),
                                 lock_fd=self.repository_lock.stream.fileno()
                                 if self.repository_lock is not None else None,
                                 start_marker=os.path.join(directory, "started"), home=spec["home"])
            result.update({"argv": command, "cwd": self.workspace_root,
                           "stdout": _m_files.relative_path(directory, self.state_dir) + "/stdout.json",
                           "stderr": _m_files.relative_path(directory, self.state_dir) + "/stderr.log"})
            result["stdout_sha256"] = _m_files.sha256_file(os.path.join(directory, "stdout.json"))
            result["stderr_sha256"] = _m_files.sha256_file(os.path.join(directory, "stderr.log"))
            with open(os.path.join(directory, "stdout.json"), "rb") as stream:
                stdout_bytes = stream.read()
            session_id, raw_text = _m_adapters_kimi.parse_kimi_stream(stdout_bytes, expect_json=False)
            identity, usage = _m_adapters_kimi.verify_kimi_session(session_id, spec)
            if identity.get("status") != "verified":
                raise _m_errors.DeliveryError("architect session identity not verified")
            result["usage"] = usage
            result["architect_session_id"] = session_id
            result["delegation_metrics"] = {"model_calls": 1, "tool_calls": 0,
                                             "duration_seconds": result.get("duration_seconds"),
                                             "reconciliation": "unavailable"}
            if result["exit_code"] != 0 or result.get("timed_out"):
                failure = f"architect CLI failed with exit {result['exit_code']}"
        except (_m_errors.DeliveryError, OSError) as exc:
            failure = str(exc)
        guard_error = None
        try:
            self.guard_unchanged(before, "discovery-architect")
        except (_m_errors.DeliveryError, _m_errors.ScopeOwnerStop) as exc:
            guard_error = exc
        finally:
            self.end_read_only()
        if result is None:
            result = {"exit_code": 1, "duration_seconds": 0}
        _m_files.atomic_json(os.path.join(directory, "process.json"), result)
        self.complete_intent(intent, result, save=False)
        self.save()
        if guard_error is not None:
            raise guard_error
        if failure is not None or identity is None or session_id is None:
            return None, f"architect turn failed: {failure or 'identity not verified'}"
        self.state["architect_session_id"] = session_id
        self.save()
        try:
            candidate = _m_runtime.parse_json_document(raw_text, "architect response")
        except _m_errors.DeliveryError as exc:
            return None, f"architect response is not valid JSON: {exc}"
        if not isinstance(candidate, dict):
            return None, "architect response must be a JSON object"
        return candidate, None

    def chief_phase0_turn(self, prompt):
        spec = self.contract.get("controller")
        if not isinstance(spec, dict):
            raise _m_errors.ContractError("controller (chief) role spec is required for Phase 0")
        number = self.state.get("controller_turns", 0) + 1
        directory = os.path.join(self.state_dir, "chief", f"turn-{number:04d}")
        os.makedirs(directory, mode=0o700, exist_ok=True)
        prompt_path = os.path.join(directory, "prompt.txt")
        _m_files.secure_write(prompt_path, prompt)
        cli = _m_adapters_common.role_cli(spec, "controller")
        stdin_text = None
        aux_path = None
        pi_session_dir = None
        prev_session = self.state.get("chief_session_id")
        if cli == "kimi":
            _m_adapters_kimi.ensure_kimi_thinking_effort(spec["home"], spec["effort"])
            command = list(spec["command"])
            if prev_session:
                command += ["-S", prev_session]
            else:
                profile_path = os.path.join(self.state_dir, "chief-agent.md")
                _m_files.secure_write(profile_path, "---\nname: supervised-delivery-chief\n"
                             "description: Read-only Phase 0 chief\ntools:\n  - Read\n  - Grep\n  - Glob\n"
                             "disallowedTools:\n  - Shell\n  - Bash\n  - Write\n  - Edit\n  - MultiEdit\n  - Agent\n"
                             "  - MCP\n  - WebSearch\n  - FetchURL\n---\nRead only and return the requested JSON.\n")
                command += ["--agent-file", profile_path]
            command += ["-p", _m_runtime.prompt_argument(prompt, prompt_path, "chief"),
                        "--output-format", "stream-json", "--add-dir", self.state_dir,
                        "--model", spec.get("model_alias") or spec["model"]]
        elif cli == "pi":
            pi_session_dir = os.path.join(self.state_dir, "pi-sessions", "chief")
            os.makedirs(pi_session_dir, mode=0o700, exist_ok=True)
            pi_sid = prev_session or str(uuid.uuid4())
            command = list(spec["command"]) + _m_adapters_pi._pi_common_flags(spec) + [
                "--tools", "read,grep,find,ls", "--no-mcp", "--session-dir", pi_session_dir,
                "--session-id", pi_sid, "--", _m_runtime.prompt_argument(prompt, prompt_path, "chief")]
        else:
            aux_path = os.path.join(directory, "last-message.fifo")
            stdin_text = prompt
            command = list(spec["command"])
            if prev_session:
                command += ["resume", prev_session]
            command += ["--model", spec["model"], "-c", f'model_reasoning_effort="{spec["effort"]}"',
                        "-c", f'model_provider="{spec["provider"]}"',
                        "-c", 'cli_auth_credentials_store="auto"',
                        "-c", 'sandbox_workspace_write.network_access=false', "--ignore-user-config", "--ignore-rules",
                        "--strict-config"]
            if prev_session:
                command += ["-c", 'sandbox_mode="read-only"']
            else:
                command += ["--sandbox", "read-only", "-C", self.workspace_root, "--color", "never"]
            command += ["--json", "--output-last-message", aux_path, "-"]
        binding = {"kind": "phase0_chief", "prompt_sha256": hashlib.sha256(prompt.encode("utf-8")).hexdigest()}
        intent = self.admit_call("controller", "", directory, command, binding)
        self.state["status"] = "running"
        self.save()
        before = self._workspace_guard_snapshot(strict_all=True)
        self.begin_read_only("discovery-chief", before)
        failure = None
        session_id = None
        raw_text = ""
        try:
            result = _m_process.run_process(command, self.workspace_root, os.path.join(directory, "stdout.jsonl"),
                                 os.path.join(directory, "stderr.log"),
                                 min(spec.get("timeout_seconds", 1800), self.remaining_seconds()),
                                 stdin_text=stdin_text,
                                 lock_fd=self.repository_lock.stream.fileno()
                                 if self.repository_lock is not None else None,
                                 aux_path=aux_path, start_marker=os.path.join(directory, "started"),
                                 home=None if cli == "pi" else spec["home"])
            result.update({"argv": command, "cwd": self.workspace_root,
                           "stdout": _m_files.relative_path(directory, self.state_dir) + "/stdout.jsonl",
                           "stderr": _m_files.relative_path(directory, self.state_dir) + "/stderr.log"})
            if cli == "codex":
                message = _m_secret_guard.redact_malformed_text(result.pop("aux_output", b"").decode("utf-8", errors="replace"))
                last_path = os.path.join(directory, "last-message.txt")
                _m_files.secure_write(last_path, message)
                result["last_message"] = _m_files.relative_path(last_path, self.state_dir)
                result["last_message_sha256"] = hashlib.sha256(message.encode("utf-8")).hexdigest()
            result["stdout_sha256"] = _m_files.sha256_file(os.path.join(directory, "stdout.jsonl"))
            result["stderr_sha256"] = _m_files.sha256_file(os.path.join(directory, "stderr.log"))
            with open(os.path.join(directory, "stdout.jsonl"), "rb") as stream:
                stdout_bytes = stream.read()
            if cli == "kimi":
                session_id, raw_text = _m_adapters_kimi.parse_kimi_stream(stdout_bytes, expect_json=False)
                identity, usage = _m_adapters_kimi.verify_kimi_session(session_id, spec)
                if identity.get("status") != "verified":
                    failure = "chief session identity not verified"
            elif cli == "pi":
                session_id, raw_text, usage, meta = _m_adapters_pi.parse_pi_bytes(stdout_bytes)
                identity = _m_adapters_pi.verify_pi_session(session_id, spec, pi_session_dir, self.workspace_root)
                if not meta["completed"] or meta["is_error"]:
                    failure = "Pi chief stream did not settle cleanly"
            else:
                with open(os.path.join(directory, "last-message.txt"), "rb") as stream:
                    msg_bytes = stream.read()
                session_id, response = _m_adapters_codex.parse_codex_bytes(stdout_bytes, msg_bytes)
                raw_text = response["result"]
                identity = _m_adapters_identity.verify_role_identity(spec, session_id, self.workspace_root)
                usage = response.get("usage")
                if not response["completed"] or response["is_error"]:
                    failure = "Codex chief stream did not complete cleanly"
            result["usage"] = usage
            result["chief_session_id"] = session_id
            result["delegation_metrics"] = {"model_calls": None, "tool_calls": None,
                                             "duration_seconds": result.get("duration_seconds"),
                                             "reconciliation": "unavailable"}
            if result["exit_code"] != 0 or result.get("timed_out"):
                failure = failure or f"chief CLI failed with exit {result['exit_code']}"
        except (_m_errors.DeliveryError, OSError) as exc:
            failure = str(exc)
            result = locals().get("result") or {"exit_code": 1, "duration_seconds": 0}
        guard_error = None
        try:
            self.guard_unchanged(before, "discovery-chief")
        except (_m_errors.DeliveryError, _m_errors.ScopeOwnerStop) as exc:
            guard_error = exc
        finally:
            self.end_read_only()
        _m_files.atomic_json(os.path.join(directory, "process.json"), result)
        self.complete_intent(intent, result, save=False)
        self.save()
        if guard_error is not None:
            raise guard_error
        if failure is not None:
            self.save()
            return None, failure
        self.state["chief_session_id"] = session_id
        self.save()
        try:
            candidate = _m_runtime.parse_json_document(raw_text, "chief phase0 response")
        except _m_errors.DeliveryError as exc:
            return None, f"chief response is not valid JSON: {exc}"
        if not isinstance(candidate, dict):
            return None, "chief response must be a JSON object"
        return candidate, None

    def _architect_phase0_turn1_prompt(self, feedback=None):
        inv_brief = [{k: e[k] for k in ("path", "branch", "head_sha", "excluded") if k in e}
                     for e in self.state["inventory"]]
        prompt = (
            "ARCHITECT PHASE0 TURN: independent\n"
            "You are the architect. Read-only: inspect the real code in the workspace; never edit files and never run "
            "Git write commands.\n"
            "From the specification, rules and repository inventory below and the real code, work independently and "
            "return ONE JSON object with keys:\n"
            "- expected_change_repos: array of repository paths relative to workspace root that you expect to change\n"
            "- consumers: array of strings or objects describing downstream consumers or affected callers\n"
            "- dependency_order: array of repository strings in build/change dependency order\n"
            "- key_rules: array of strings with the key rules and edge cases from the spec\n"
            "Do not look for other agents' drafts; form your own list first.\n\n"
            f"TASK (verbatim):\n{self.contract['task']}\n\n"
            f"WORKSPACE ROOT: {self.workspace_root}\n\n"
            f"INVENTORY:\n{_m_runtime.prompt_json_text(inv_brief)}\n\n"
            f"RULE FILES:\n{self.rule_block_text(all_rules=True)}\n\n"
            f"VERBATIM SPEC SOURCES:\n{self.spec_block_text()}\n"
        )
        if feedback:
            prompt += f"\nPROTOCOL FORMAT FEEDBACK (retry same independent format):\n{feedback}\n"
        return _m_secret_guard.redact_text(prompt)

    def _architect_phase0_turn2_prompt(self, repo_differences, feedback=None):
        st = self.state
        t1 = (st.get("architect_turn1") or {}).get("candidate") or {}
        prompt = (
            "ARCHITECT PHASE0 TURN: review\n"
            "You are the architect in the second turn of the SAME session. Read-only: read the real code, never edit "
            "files, never run Git writes. Re-review covers only prior findings (if any) and what changed; later turns "
            "of this session never restart turn 1.\n"
            "Check: missed repos and consumers, dependency order and publication points, matrix rows against the "
            "verbatim spec, missing null/unit/flag/error cases, whether declared checks can prove the rows, guesses "
            "that should be spec gaps, spec blocks not implemented by this delivery, and worked examples.\n"
            "Only a wrong or missing repo, dependency, row or check, or a hidden gap, may block. Taste and alternative "
            "designs go to notes.\n"
            "Return ONE JSON object: {decision: 'approve'|'reject', findings: [{id, severity, repo, spec_ref, problem, "
            "evidence, required_change}], notes: [strings], repo_resolutions: [{repo, kind: 'evidence'|'finding', "
            "evidence: non-empty explanation, optional finding_id}]}. decision 'approve' requires findings: [] "
            "(put non-blocking remarks in notes; never approve while reporting a blocking defect). If decision is "
            "approve, every repo in REPO DIFFERENCES TO RESOLVE must have a matching repo_resolutions entry with "
            "evidence/reason (or a finding reference).\n\n"
            f"TASK (verbatim):\n{self.contract['task']}\n\n"
            f"DEFINITION OF DONE CHECKS:\n{_m_runtime.prompt_json_text(self.contract['definition_of_done']['checks'])}\n\n"
            f"MERGED IMPACT MAP JSON:\n{_m_runtime.prompt_json_text(st.get('impact_map'))}\n\n"
            f"CONTRACT MATRIX JSON:\n{_m_runtime.prompt_json_text(st.get('contract_matrix'))}\n\n"
            f"SPEC ITEM COVERAGE JSON:\n{_m_runtime.prompt_json_text(st.get('spec_item_coverage'))}\n\n"
            f"WORKED EXAMPLES JSON:\n{_m_runtime.prompt_json_text(st.get('phase0_examples'))}\n\n"
            f"SPEC BLOCKS NOT IMPLEMENTED BY THIS DELIVERY JSON:\n"
            f"{_m_runtime.prompt_json_text(st.get('not_implemented_blocks'))}\n\n"
            f"CROSS-LANE NOTES JSON:\n{_m_runtime.prompt_json_text(st.get('cross_lane_notes'))}\n\n"
            f"YOUR SAVED TURN 1 ANSWER JSON:\n{_m_runtime.prompt_json_text(t1)}\n\n"
            "REPO DIFFERENCES TO RESOLVE:\n"
            f"{json.dumps(list(repo_differences), ensure_ascii=False, separators=(',', ':'))}\n"
        )
        if st.get("phase0_rereview_note"):
            prompt += f"\nREREVIEW SCOPE (prior findings and what changed):\n{st['phase0_rereview_note']}\n"
        if feedback:
            prompt += f"\nPROTOCOL / FORMAT FEEDBACK (retry turn-2 format, do not restart turn 1):\n{feedback}\n"
        prompt += f"\nRULE FILES:\n{self.rule_block_text(all_rules=True)}\n\n"
        prompt += f"\nVERBATIM SPEC SOURCES:\n{self.spec_block_text()}\n"
        return _m_secret_guard.redact_text(prompt)

    def _architect_repo_differences(self):
        inv = self.state["inventory"]
        t1_cand = (self.state.get("architect_turn1") or {}).get("candidate") or {}
        expected = {_m_runtime.resolve_repo_name(r, inv) or r.strip() for r in _m_phase0_brief.architect_repo_list(t1_cand) if isinstance(r, str)}
        changes = {r["repo"] for r in (self.state.get("impact_map") or {}).get("repos") or []
                   if r.get("disposition") == "change"}
        return sorted(expected ^ changes)

    def _route_phase0_findings(self, findings, lane_ids, shares, matrix_rows):
        grouped = {}
        inv = self.state["inventory"]
        for finding in findings or []:
            target = None
            if isinstance(finding.get("lane"), str) and finding["lane"] in lane_ids:
                target = finding["lane"]
            if target is None:
                repo_val = finding.get("repo")
                rel = _m_runtime.resolve_repo_name(repo_val, inv) if isinstance(repo_val, str) else None
                for lid in lane_ids:
                    if rel and rel in shares[lid] or isinstance(repo_val, str) and repo_val in shares[lid]:
                        target = lid
                        break
            if target is None:
                blob = json.dumps(finding, ensure_ascii=False)
                for row in matrix_rows or []:
                    if row["id"] in blob and row.get("repos"):
                        owner_rel = row["repos"][0]
                        target = next((lid for lid in lane_ids if owner_rel in shares[lid]), None)
                        if target:
                            break
            if target is None:
                target = lane_ids[0]
            grouped.setdefault(target, []).append(copy.deepcopy(finding))
        return grouped

    def _schedule_phase0_lane_feedback(self, feedback_by_lane, lane_ids):
        gen_map = self.state.setdefault("analyst_lane_generations", {})
        lane_fb = self.state.setdefault("analyst_lane_feedback", {})
        touched = []
        for lid, payload in feedback_by_lane.items():
            if lid not in lane_ids or not payload:
                continue
            gen_map[lid] = int(gen_map.get(lid) or 1) + 1
            lane_fb[lid] = payload if isinstance(payload, str) else _m_runtime.prompt_json_text(payload)
            touched.append(lid)
        self.state["phase0_last_corrected_lanes"] = sorted(touched)
        if touched:
            self.state["phase0_step"] = "analysts"
        self.save()

    def _phase0_blocked_stop(self, findings=None, last_error=None, extra=None):
        open_findings = copy.deepcopy(findings or [])
        st = self.state
        st["chief_acceptance"] = None
        files = self._write_phase0_stop_files(unresolved_findings=open_findings,
                                              extra_suggested={"accepted_findings": []})
        has_valid_map = isinstance(st.get("impact_map"), dict) and bool(st["impact_map"].get("repos")) \
            and bool(st.get("contract_matrix"))
        action = {"kind": "phase0_blocked", "findings": open_findings,
                  "rounds": int(st.get("phase0_correction_rounds") or 0),
                  "valid_map": has_valid_map,
                  "impact_map_path": os.path.join(self.state_dir, "impact-map.json"),
                  "suggested_scope_path": files["suggested_path"],
                  "matrix_path": os.path.join(self.state_dir, "contract-matrix.json"),
                  "brief_path": files["brief_path"], "phase0_brief_path": files["brief_path"],
                  "analyst_questions_path": files["questions_path"]}
        if last_error:
            action["last_error"] = str(last_error)[:2000]
        if extra:
            action.update(extra)
        st.update({"phase": "awaiting_owner", "status": "awaiting_owner", "pending_owner_action": action})
        self.save()
        self.event("phase0_blocked", rounds=action["rounds"])
        return 5

    def _phase0_discovery_blocked_stop(self, last_error, lanes=None):
        self.state.update({"phase": "awaiting_owner", "status": "awaiting_owner",
                           "pending_owner_action": {
                               "kind": "discovery_blocked",
                               "failures": max((self.state.get("analyst_lane_protocol_failures") or {}).values()
                                              or [0]),
                               "lanes": list(lanes or []), "last_error": str(last_error)[:2000]}})
        self.save()
        return 5

    def _validate_chief_phase0_candidate(self, cand, digest, allow_no_change=False, allow_accept=True):
        if not isinstance(cand, dict):
            return None, "chief response must be a JSON object"
        dec = cand.get("decision")
        if dec in ("correct", "change"):
            dec = "reject"
        allowed = ["reject"]
        if allow_accept:
            allowed.insert(0, "accept")
        if allow_no_change:
            allowed.append("no_change")
        if dec not in allowed:
            return None, f"chief decision must be one of {allowed}"
        reasons = cand.get("reasons") or cand.get("reason") or cand.get("conclusion") or ""
        if not isinstance(reasons, str):
            reasons = str(reasons)
        correction = cand.get("correction")
        correction = correction if isinstance(correction, str) else ""
        if dec == "accept" and cand.get("digest") != digest:
            return None, f"chief accept must bind to exact PHASE0 DIGEST {digest} (got {cand.get('digest')!r})"
        if dec == "no_change":
            if not reasons.strip():
                reasons = "Owner notes reviewed; map and matrix already cover them."
        if dec == "reject" and not (correction.strip() or reasons.strip()):
            return None, "chief reject requires a non-empty correction or reasons"
        lanes = cand.get("lanes")
        if lanes is not None and (not isinstance(lanes, list) or any(not isinstance(l, str) for l in lanes)):
            return None, "chief lanes must be an array of lane IDs when present"
        risks = cand.get("risks") if isinstance(cand.get("risks"), list) else []
        return {"decision": dec, "digest": cand.get("digest"), "reasons": reasons.strip(),
                "correction": correction.strip(), "lanes": list(lanes) if lanes is not None else None,
                "conclusion": cand.get("conclusion") if isinstance(cand.get("conclusion"), str) else reasons.strip(),
                "risks": [str(r) for r in risks], "at": _m_runtime.utcnow()}, None

    def _chief_phase0_prompt(self, digest, kind, include_owner_returns=False, allow_accept=True, allow_no_change=True):
        st = self.state
        is_return = kind == "owner_return"
        opts = []
        if allow_accept:
            opts.append("accept (with digest copied verbatim)")
        opts.append("reject (with one batched correction)")
        if is_return and allow_no_change:
            opts.append("no_change (with reasons why nothing in map or matrix needs to change)")
        allowed = ", ".join(opts[:-1]) + (", or " if len(opts) > 1 else "") + opts[-1]
        prompt = (
            f"PHASE0 CHIEF TURN: {kind}\n"
            + ("PHASE0 OWNER RETURN\n" if is_return else "")
            + "You are the chief of Phase 0. Runs after architect approval (or on owner return). Read-only: never "
            "edit files, never run Git writes. You cannot override an architect reject. Check that the result covers "
            "the task and definition of done, that lanes do not contradict each other, and that open gaps are visible "
            "to the owner. You do NOT review code diffs (controller_review_policy stays aggregate).\n"
            f"Return ONE JSON object with decision in ({allowed}), digest (copy PHASE0 DIGEST for accept), "
            "reasons (non-empty conclusion), correction (batched correction text for reject), optional lanes "
            "(subset of lane IDs to run correction), optional risks (array of strings).\n"
            + ("Owner return contains example_corrections: owner corrections must be applied to those examples "
               "(no_change is forbidden for ignoring them).\n" if is_return else "")
            + ("Architect must approve again after this return before you may accept; accept is not allowed now.\n"
               if is_return and not allow_accept else "")
            + f"PHASE0 DIGEST: {digest}\n\n"
            f"TASK (verbatim):\n{self.contract['task']}\n\n"
            f"DEFINITION OF DONE CHECKS:\n{_m_runtime.prompt_json_text(self.contract['definition_of_done']['checks'])}\n\n"
            f"IMPACT MAP JSON:\n{_m_runtime.prompt_json_text(st.get('impact_map'))}\n\n"
            f"CONTRACT MATRIX JSON:\n{_m_runtime.prompt_json_text(st.get('contract_matrix'))}\n\n"
            f"WORKED EXAMPLES JSON:\n{_m_runtime.prompt_json_text(st.get('phase0_examples'))}\n\n"
            f"OPEN QUESTIONS DETAIL JSON:\n{_m_runtime.prompt_json_text(st.get('phase0_gaps_detail'))}\n\n"
            f"SPEC BLOCKS NOT IMPLEMENTED BY THIS DELIVERY JSON:\n"
            f"{_m_runtime.prompt_json_text(st.get('not_implemented_blocks'))}\n\n"
            f"CROSS-LANE NOTES JSON:\n{_m_runtime.prompt_json_text(st.get('cross_lane_notes'))}\n"
        )
        if include_owner_returns:
            prompt += "\nVERBATIM OWNER COMMENTS AND ANALYST ANSWERS (all returns, oldest first):\n"
            for ret in st.get("phase0_owner_returns") or []:
                notes = ret.get("notes") or {}
                prompt += f"\n--- Return {ret.get('return_seq')} ---\n"
                for key in ("comments", "notes"):
                    val = notes.get(key)
                    if isinstance(val, str):
                        prompt += f"{key}:\n{val}\n"
                    elif isinstance(val, list):
                        prompt += f"{key}:\n" + "\n".join(str(v) for v in val) + "\n"
                for item in notes.get("answers") or []:
                    if isinstance(item, dict):
                        prompt += f"question:\n{item.get('question', '')}\nanswer:\n{item.get('answer', '')}\n"
                    else:
                        prompt += f"answer:\n{item}\n"
                if notes.get("example_corrections"):
                    prompt += "example_corrections:\n" + _m_runtime.prompt_json_text(notes["example_corrections"]) + "\n"
        prompt += f"\nRULE FILES:\n{self.rule_block_text(all_rules=True)}\n\n"
        prompt += f"\nVERBATIM SPEC SOURCES:\n{self.spec_block_text()}\n"
        return _m_secret_guard.redact_text(prompt)

    def _write_phase0_stop_files(self, unresolved_findings=None, extra_suggested=None):
        st = self.state
        merged_map = st.get("impact_map") if isinstance(st.get("impact_map"), dict) else {"repos": []}
        if not isinstance(merged_map.get("repos"), list):
            merged_map = {"repos": []}
        matrix_rows = st.get("contract_matrix") or []
        acc = st.get("chief_acceptance") or {}
        change_rels = [r["repo"] for r in merged_map["repos"] if r.get("disposition") == "change"]
        suggested = self.suggested_scope_from_impact(merged_map)
        suggested["contract_matrix"] = copy.deepcopy(matrix_rows)
        if extra_suggested:
            suggested.update(copy.deepcopy(extra_suggested))
        suggested_path = os.path.join(self.state_dir, "suggested-scope.json")
        _m_files.atomic_json(suggested_path, suggested)
        _m_files.atomic_json(os.path.join(self.state_dir, "impact-map.json"), merged_map)
        _m_files.atomic_json(os.path.join(self.state_dir, "contract-matrix.json"), matrix_rows)
        notes = st.get("coverage_notes") or {}
        for row in merged_map["repos"]:
            if row.get("disposition") == "not_required":
                notes[row["repo"]] = {"reason": row["reason"], "evidence": row["evidence"]}
        st["coverage_notes"] = notes
        gaps_detail = st.get("phase0_gaps_detail") or []
        questions_md, qmap = _m_phase0_brief.analyst_questions_markdown(gaps_detail, st.get("spec_blocks") or [])
        unmatched_repos = sorted(set(merged_map.get("unmatched_check_repos") or [])
                                 & set(change_rels))
        if unmatched_repos:
            extra_q = ["## Repositories without a declared check or matching check template", ""]
            for urel in unmatched_repos:
                extra_q.append(
                    f"- `{urel}` has no declared check in the contract and no matching built-in check template. "
                    f"Provide the local verification command (add an explicit contract check for `{urel}`) or "
                    f"exclude `{urel}` from scope. Until then approval of `{urel}` with no check is refused.")
            questions_md = questions_md.rstrip() + "\n\n" + "\n".join(extra_q) + "\n"
        questions_path = os.path.join(self.state_dir, "analyst-questions.md")
        _m_files.secure_write(questions_path, questions_md)
        st["analyst_questions_map"] = qmap
        try:
            waves = _m_scope.topological_waves([r for r in merged_map["repos"] if r["disposition"] == "change"])
        except _m_errors.DeliveryError:
            waves = [change_rels]
        publish_after = [r["repo"] for r in merged_map["repos"] if r.get("publish_after")]
        corrections_review = []
        dis = st.get("example_corrections_disagreement")
        if dis:
            corrections_review.append("Owner example_corrections (applied; examples stay UNCONFIRMED): "
                                      + _m_phase0_brief._plain_brief_value(dis.get("corrections")))
            corrections_review.append("Chief position/reason on disagreement: "
                                      + str(dis.get("chief_reason") or ""))
        elif st.get("phase0_example_corrections_detail"):
            corrections_review.append("Owner example_corrections applied; updated examples stay UNCONFIRMED until "
                                      "confirmed via confirmed_examples: "
                                      + _m_phase0_brief._plain_brief_value(st["phase0_example_corrections_detail"]))
        brief_text = _m_phase0_brief.render_phase0_brief({
            "task": self.contract["task"], "impact_map": merged_map, "matrix": matrix_rows,
            "examples": st.get("phase0_examples") or [], "assumptions": st.get("assumptions") or [],
            "not_implemented_blocks": st.get("not_implemented_blocks") or [],
            "gaps_detail": gaps_detail, "waves": waves, "publish_after": publish_after,
            "chief_conclusion": acc.get("conclusion") or acc.get("reasons") or "",
            "chief_reasons": acc.get("reasons") or "", "chief_risks": acc.get("risks") or [],
            "chief_digest": acc.get("digest"), "architect_history": st.get("phase0_architect_history") or [],
            "cross_lane_notes": st.get("cross_lane_notes") or [],
            "owner_returns": st.get("phase0_owner_returns") or [],
            "unresolved_findings": unresolved_findings or [],
            "example_corrections_review": corrections_review,
            "checks_map": {c["id"]: c for c in self.effective_checks()},
            "unmatched_check_repos": unmatched_repos,
            "questions_filename": "analyst-questions.md"})
        brief_path = os.path.join(self.state_dir, "phase0-brief.md")
        _m_files.secure_write(brief_path, brief_text)
        return {"suggested_path": suggested_path, "questions_path": questions_path,
                "brief_path": brief_path, "change_rels": change_rels,
                "publish_after": publish_after, "matrix_rows": matrix_rows,
                "unmatched_repos": unmatched_repos}

    def _apply_owner_example_corrections(self, st, corrections):
        examples = st.get("phase0_examples") or []
        by_id = {e.get("id"): e for e in examples if isinstance(e, dict)}
        for item in corrections or []:
            ex = by_id.get(item.get("id"))
            if ex is None:
                continue
            for key in ("inputs", "expected", "reasoning"):
                if key in item:
                    ex[key] = copy.deepcopy(item[key])
            if isinstance(item.get("correction"), str) and item["correction"].strip() and "reasoning" not in item:
                ex["reasoning"] = (str(ex.get("reasoning") or "") + "\nOwner example correction: "
                                   + item["correction"].strip()).strip()
            ex["confirmed"] = False
        st["phase0_examples"] = examples
        st["phase0_example_corrections_detail"] = copy.deepcopy(list(corrections or []))

    def write_phase0_owner_stop(self):
        st = self.state
        files = self._write_phase0_stop_files()
        change_rels = files["change_rels"]
        matrix_rows = files["matrix_rows"]
        acc = st.get("chief_acceptance") or {}
        action = {"kind": "scope_approval",
                  "impact_map_path": os.path.join(self.state_dir, "impact-map.json"),
                  "suggested_scope_path": files["suggested_path"],
                  "matrix_path": os.path.join(self.state_dir, "contract-matrix.json"),
                  "contract_matrix_sha256": _m_files.canonical_digest(matrix_rows),
                  "change_repos": change_rels, "spec_gaps": copy.deepcopy(st.get("spec_gaps") or []),
                  "phase0_brief_path": files["brief_path"], "brief_path": files["brief_path"],
                  "analyst_questions_path": files["questions_path"],
                  "examples": copy.deepcopy(st.get("phase0_examples") or []),
                  "publish_after": files["publish_after"],
                  "not_implemented_blocks": copy.deepcopy(st.get("not_implemented_blocks") or []),
                  "chief_digest": acc.get("digest"),
                  "unmatched_check_repos": files.get("unmatched_repos") or []}
        st.update({"phase": "awaiting_scope", "status": "awaiting_owner", "pending_owner_action": action,
                   "phase0_step": "await_owner", "phase0_resume_mode": None})
        self.save()
        self.event("phase0_scope_approval_ready", change_repos=change_rels, chief_digest=acc.get("digest"))
        return 5

    def phase_discover_phase0(self):
        st = self.state
        ws_cfg = self.contract["workspace_config"]
        max_retries = ws_cfg["max_discovery_protocol_retries"]
        spec_blocks = st.get("spec_blocks")
        if not spec_blocks:
            spec_blocks = _m_phase0_lanes.split_spec_blocks(st.get("spec_sources"))
            st["spec_blocks"] = spec_blocks
            self.save()
        if st.get("analyst_lane_shares") is None:
            lane_ids, shares = _m_phase0_lanes.compute_analyst_lane_split(
                st["inventory"], ws_cfg, self.contract.get("task_size", "M"))
            st["analyst_lane_shares"] = shares
            st["analyst_lane_generations"] = {lid: 1 for lid in lane_ids}
            st["analyst_lanes"] = {}
            self.save()
        shares = st["analyst_lane_shares"]
        lane_ids = sorted(shares.keys())
        gen_map = st.setdefault("analyst_lane_generations", {})
        for lid in lane_ids:
            gen_map.setdefault(lid, 1)
        st.setdefault("analyst_lane_feedback", {})
        st.setdefault("phase0_correction_rounds", 0)
        outer_guard = 0
        while True:
            outer_guard += 1
            if outer_guard > 500:
                raise _m_errors.DeliveryError("Phase 0 exceeded safe iteration bound without owner decision")
            step = st.get("phase0_step") or "analysts"
            if step == "analysts":
                lane_errors = self.run_analyst_lanes_wave(lane_ids, shares, spec_blocks)
                if lane_errors:
                    failures = st.setdefault("analyst_lane_protocol_failures", {})
                    exhausted = [lid for lid in lane_errors if int(failures.get(lid) or 0) > max_retries]
                    if exhausted:
                        return self._phase0_discovery_blocked_stop(
                            "; ".join(f"{lid}: {lane_errors[lid]}" for lid in sorted(lane_errors)), exhausted)
                    self.save()
                    continue
                lane_results = {lid: st["analyst_lanes"][lid]["candidate"] for lid in lane_ids}
                merged, merge_fb = _m_phase0_lanes.merge_analyst_lane_results(
                    lane_results, lane_ids, shares, spec_blocks, st["inventory"], ws_cfg,
                    task_size=self.contract.get("task_size", "M"))
                if merge_fb is not None:
                    merge_failures = st.setdefault("analyst_merge_protocol_failures", {})
                    exhausted = [lid for lid in merge_fb
                                 if int(merge_failures.get(lid) or 0) + 1 > max_retries]
                    if exhausted:
                        all_err = "; ".join(msg for msgs in merge_fb.values() for msg in msgs)
                        return self._phase0_discovery_blocked_stop(all_err, exhausted)
                    bumped_fb = {}
                    for lid, msgs in merge_fb.items():
                        merge_failures[lid] = int(merge_failures.get(lid) or 0) + 1
                        bumped_fb[lid] = "Merged Phase 0 validation feedback for your lane: " + "; ".join(msgs) \
                            + ". Correct your lane output and return complete lane JSON."
                    self._schedule_phase0_lane_feedback(bumped_fb, lane_ids)
                    continue
                st["analyst_merge_protocol_failures"] = {}
                prev_confirmed = {(_m_files.canonical_digest(e["inputs"]), _m_files.canonical_digest(e["expected"])): bool(e.get("confirmed"))
                                  for e in (st.get("phase0_examples") or [])}
                examples = []
                for ex in merged["examples"]:
                    item = copy.deepcopy(ex)
                    item["confirmed"] = prev_confirmed.get(
                        (_m_files.canonical_digest(item["inputs"]), _m_files.canonical_digest(item["expected"])), False)
                    examples.append(item)
                st["impact_map"] = merged["impact_map"]
                st["contract_matrix"] = merged["matrix"]
                st["spec_gaps"] = merged["impact_map"]["spec_gaps"]
                st["phase0_gaps_detail"] = merged["gaps_detail"]
                st["phase0_examples"] = examples
                if st.get("example_corrections_disagreement"):
                    self._apply_owner_example_corrections(
                        st, st["example_corrections_disagreement"].get("corrections") or [])
                st["unselected_examples"] = merged.get("unselected_examples") or []
                st["not_implemented_blocks"] = merged["not_implemented_blocks"]
                st["cross_lane_notes"] = merged["cross_lane_notes"]
                st["spec_item_coverage"] = merged["impact_map"]["spec_item_coverage"]
                _m_files.atomic_json(os.path.join(self.state_dir, "impact-map.json"), merged["impact_map"])
                _m_files.atomic_json(os.path.join(self.state_dir, "contract-matrix.json"), merged["matrix"])
                st["phase0_step"] = "architect_t2" if st.get("architect_turn1") else "architect_t1"
                self.save()
                continue

            if step == "architect_t1":
                if st.get("architect_turn1"):
                    st["phase0_step"] = "architect_t2"
                    self.save()
                    continue
                t1_attempts = st.setdefault("architect_t1_protocol_failures", 0)
                fb = None
                while True:
                    cand, err = self.architect_turn(self._architect_phase0_turn1_prompt(feedback=fb))
                    if err is None:
                        err = _m_phase0_brief.validate_architect_turn1(cand)
                    if err is None:
                        t1_cand = copy.deepcopy(cand)
                        t1_cand["expected_change_repos"] = _m_phase0_brief.architect_repo_list(cand)
                        st["architect_turn1"] = {"candidate": t1_cand,
                                                 "sha256": _m_files.canonical_digest(t1_cand), "at": _m_runtime.utcnow()}
                        st["architect_t1_protocol_failures"] = 0
                        st["phase0_step"] = "architect_t2"
                        self.save()
                        break
                    t1_attempts += 1
                    st["architect_t1_protocol_failures"] = t1_attempts
                    self.save()
                    if t1_attempts > max_retries:
                        return self._phase0_blocked_stop(last_error=f"architect turn 1 invalid: {err}",
                                                         extra={"source": "architect_t1"})
                    fb = err
                continue

            if step == "architect_t2":
                repo_diffs = self._architect_repo_differences()
                base_prompt = self._architect_phase0_turn2_prompt(repo_diffs)
                input_digest = _m_files.canonical_digest({"prompt_sha256": hashlib.sha256(base_prompt.encode("utf-8")).hexdigest(),
                                                 "round": st.get("phase0_correction_rounds", 0)})
                attempts_map = st.setdefault("architect_t2_protocol_attempts", {})
                used = int(attempts_map.get(input_digest) or 0)
                fb = st.get("architect_t2_last_feedback")
                t2_outcome = None
                t2_last_err = None
                while True:
                    prompt = self._architect_phase0_turn2_prompt(repo_diffs, feedback=fb)
                    cand, err = self.architect_turn(prompt)
                    if err is None and isinstance(cand, dict):
                        for res in cand.get("repo_resolutions") or []:
                            if isinstance(res, dict) and isinstance(res.get("repo"), str):
                                res["repo"] = _m_runtime.resolve_repo_name(res["repo"], st["inventory"]) or res["repo"]
                        err = _m_phase0_brief.validate_architect_turn2(cand, repo_diffs)
                    if err is None:
                        st.setdefault("phase0_architect_history", []).append(
                            {"round": len(st.get("phase0_architect_history") or []) + 1, "kind": "architect_review",
                             "decision": cand["decision"], "findings": copy.deepcopy(cand.get("findings") or []),
                             "notes": copy.deepcopy(cand.get("notes") or []),
                             "repo_resolutions": copy.deepcopy(cand.get("repo_resolutions") or []),
                             "input_digest": input_digest, "at": _m_runtime.utcnow()})
                        st["phase0_rereview_note"] = None
                        self.save()
                        if cand["decision"] == "approve":
                            st["phase0_step"] = "chief"
                            st["architect_t2_last_feedback"] = None
                            self.save()
                            t2_outcome = "approved"
                            break
                        rounds = int(st.get("phase0_correction_rounds") or 0)
                        if rounds >= 2:
                            t2_outcome = "round_limit"
                            break
                        st["phase0_correction_rounds"] = rounds + 1
                        st["architect_t2_last_feedback"] = None
                        routed = self._route_phase0_findings(cand.get("findings") or [], lane_ids, shares,
                                                            st.get("contract_matrix") or [])
                        prior_findings = [f.get("id") for f in cand.get("findings") or []]
                        st["phase0_rereview_note"] = (
                            f"Re-check only prior findings {prior_findings} and rows changed by lanes "
                            f"{sorted(routed.keys())}.")
                        self._schedule_phase0_lane_feedback(routed, lane_ids)
                        t2_outcome = "rerun"
                        break
                    used += 1
                    attempts_map[input_digest] = used
                    st["architect_t2_last_feedback"] = err
                    t2_last_err = err
                    self.save()
                    if used > max_retries:
                        t2_outcome = "protocol_exhausted"
                        break
                    fb = err
                if t2_outcome in ("approved", "rerun"):
                    continue
                if t2_outcome == "protocol_exhausted":
                    return self._phase0_blocked_stop(last_error=f"architect review invalid: {t2_last_err}",
                                                     extra={"source": "architect_protocol",
                                                            "repo_differences": repo_diffs})
                cand_last = (st.get("phase0_architect_history") or [{}])[-1]
                return self._phase0_blocked_stop(
                    cand_last.get("findings") or [{"id": "architect-limit", "severity": "P1",
                                                   "repo": "", "spec_ref": "", "problem": "Architect still rejects after 2 correction rounds",
                                                   "evidence": "phase0_architect_history", "required_change": "Owner decision"}],
                    extra={"source": "architect"})

            if step == "chief":
                digest = _m_files.canonical_digest({"impact_map": st.get("impact_map"), "contract_matrix": st.get("contract_matrix")})
                base_prompt = self._chief_phase0_prompt(digest, "review")
                input_digest = _m_files.canonical_digest({"prompt_sha256": hashlib.sha256(base_prompt.encode("utf-8")).hexdigest(),
                                                 "round": st.get("phase0_correction_rounds", 0)})
                attempts_map = st.setdefault("chief_protocol_attempts", {})
                used = int(attempts_map.get(input_digest) or 0)
                fb = None
                outcome = None
                while True:
                    prompt = self._chief_phase0_prompt(digest, "review")
                    if fb:
                        prompt += f"\nCHIEF PROTOCOL FORMAT FEEDBACK:\n{fb}\n"
                    cand, err = self.chief_phase0_turn(prompt)
                    if err is None:
                        norm, err = self._validate_chief_phase0_candidate(cand, digest)
                    if err is None:
                        st.setdefault("phase0_chief_decisions", []).append(norm)
                        self.save()
                        if norm["decision"] == "accept":
                            st["chief_acceptance"] = {
                                "digest": digest, "map_sha256": _m_files.canonical_digest(st.get("impact_map")),
                                "matrix_sha256": _m_files.canonical_digest(st.get("contract_matrix")),
                                "reasons": norm["reasons"], "conclusion": norm["conclusion"],
                                "risks": norm["risks"], "accepted_matrix": copy.deepcopy(st.get("contract_matrix") or []),
                                "accepted_map": copy.deepcopy(st.get("impact_map")), "at": _m_runtime.utcnow()}
                            st["chief_protocol_attempts"] = {}
                            self.save()
                            outcome = "accepted"
                            break
                        rounds = int(st.get("phase0_correction_rounds") or 0)
                        if rounds >= 2:
                            st["chief_acceptance"] = None
                            self.save()
                            return self._phase0_blocked_stop(
                                [{"id": f"chief-r{rounds + 1}", "severity": "P1", "repo": "", "spec_ref": "task",
                                  "problem": norm["correction"] or norm["reasons"],
                                  "evidence": "chief decision after 2 correction rounds",
                                  "required_change": norm["correction"] or norm["reasons"]}],
                                extra={"source": "chief"})
                        st["phase0_correction_rounds"] = rounds + 1
                        chosen_lanes = [l for l in (norm.get("lanes") or []) if l in lane_ids] or list(lane_ids)
                        corr_payload = {"kind": "chief_correction", "round": rounds + 1,
                                        "correction": norm["correction"] or norm["reasons"],
                                        "reasons": norm["reasons"]}
                        self._schedule_phase0_lane_feedback({lid: corr_payload for lid in chosen_lanes}, lane_ids)
                        st["phase0_rereview_note"] = f"Re-check changes from chief correction round {rounds + 1} in lanes {chosen_lanes}."
                        st["phase0_step"] = "analysts"
                        self.save()
                        outcome = "rerun"
                        break
                    used += 1
                    attempts_map[input_digest] = used
                    self.save()
                    if used > max_retries:
                        outcome = "protocol_exhausted"
                        break
                    fb = err
                if outcome == "accepted":
                    return self.write_phase0_owner_stop()
                if outcome == "protocol_exhausted":
                    return self._phase0_blocked_stop(last_error="chief output invalid after protocol retries",
                                                     extra={"source": "chief_protocol"})
                continue

            if step == "owner_return_chief":
                last_ret = (st.get("phase0_owner_returns") or [{}])[-1]
                last_notes = last_ret.get("notes") or {}
                has_ex_corr = bool(last_notes.get("example_corrections"))
                from_blocked = bool(st.get("phase0_return_from_blocked"))
                allow_chief_accept = not from_blocked
                allow_chief_no_change = not has_ex_corr
                if has_ex_corr and st.get("example_corrections_applied_seq") != last_ret.get("return_seq"):
                    self._apply_owner_example_corrections(st, last_notes["example_corrections"])
                    st["example_corrections_applied_seq"] = last_ret.get("return_seq")
                    self.save()
                digest = _m_files.canonical_digest({"impact_map": st.get("impact_map"), "contract_matrix": st.get("contract_matrix")})
                base_prompt = self._chief_phase0_prompt(digest, "owner_return", include_owner_returns=True,
                                                       allow_accept=allow_chief_accept,
                                                       allow_no_change=allow_chief_no_change)
                input_digest = _m_files.canonical_digest({"prompt_sha256": hashlib.sha256(base_prompt.encode("utf-8")).hexdigest(),
                                                 "kind": "owner_return_chief"})
                attempts_map = st.setdefault("chief_protocol_attempts", {})
                used = int(attempts_map.get(input_digest) or 0)
                fb = None
                decision_norm = None
                while True:
                    prompt = self._chief_phase0_prompt(digest, "owner_return", include_owner_returns=True,
                                                      allow_accept=allow_chief_accept,
                                                      allow_no_change=allow_chief_no_change)
                    if fb:
                        prompt += f"\nCHIEF PROTOCOL FORMAT FEEDBACK:\n{fb}\n"
                    cand, err = self.chief_phase0_turn(prompt)
                    if err is None:
                        norm, err = self._validate_chief_phase0_candidate(cand, digest, allow_no_change=allow_chief_no_change,
                                                                         allow_accept=allow_chief_accept)
                        if err is None and norm["decision"] == "accept" and norm.get("digest") != digest:
                            err = "accept on owner return must bind current digest"
                    if err is None:
                        decision_norm = norm
                        break
                    used += 1
                    attempts_map[input_digest] = used
                    self.save()
                    if used > max_retries:
                        break
                    fb = err
                if decision_norm is None:
                    return self._phase0_blocked_stop(last_error="chief owner-return decision invalid",
                                                     extra={"source": "chief_owner_return"})
                st.setdefault("phase0_chief_decisions", []).append(decision_norm)
                if st.get("phase0_owner_returns"):
                    st["phase0_owner_returns"][-1]["chief_decision"] = copy.deepcopy(decision_norm)
                if has_ex_corr and decision_norm["decision"] == "reject":
                    st["example_corrections_disagreement"] = {
                        "corrections": copy.deepcopy(last_notes["example_corrections"]),
                        "chief_reason": decision_norm["reasons"] or decision_norm["correction"]}
                if decision_norm["decision"] in ("no_change", "accept"):
                    st["phase0_return_from_blocked"] = False
                    st["phase0_return_notes"] = None
                    st["phase0_resume_mode"] = None
                    if from_blocked:
                        st["architect_t2_protocol_attempts"] = {}
                        st["architect_t2_last_feedback"] = None
                        st["phase0_rereview_note"] = (
                            "Owner return from phase0_blocked; architect must approve again before chief may accept. "
                            f"Chief owner-return position: {decision_norm.get('reasons') or ''}. "
                            f"Owner return notes JSON: {_m_runtime.prompt_json_text(last_notes)[:4000]}")
                        st["phase0_step"] = "architect_t2"
                        self.save()
                        continue
                    if not st.get("chief_acceptance"):
                        st["chief_acceptance"] = {
                            "digest": digest, "map_sha256": _m_files.canonical_digest(st.get("impact_map")),
                            "matrix_sha256": _m_files.canonical_digest(st.get("contract_matrix")),
                            "reasons": decision_norm["reasons"], "conclusion": decision_norm["reasons"],
                            "risks": [], "accepted_matrix": copy.deepcopy(st.get("contract_matrix") or []),
                            "accepted_map": copy.deepcopy(st.get("impact_map")), "at": _m_runtime.utcnow()}
                    st["phase0_step"] = "await_owner"
                    self.save()
                    return self.write_phase0_owner_stop()
                chosen_lanes = [l for l in (decision_norm.get("lanes") or []) if l in lane_ids] or list(lane_ids)
                corr_payload = {"kind": "owner_return_correction",
                                "correction": decision_norm["correction"] or decision_norm["reasons"],
                                "reasons": decision_norm["reasons"], "owner_notes_verbatim": copy.deepcopy(last_notes)}
                self._schedule_phase0_lane_feedback({lid: corr_payload for lid in chosen_lanes}, lane_ids)
                st["phase0_return_from_blocked"] = False
                st["phase0_return_notes"] = None
                st["phase0_resume_mode"] = None
                st["phase0_step"] = "analysts"
                st["phase0_rereview_note"] = f"Owner return correction applied to lanes {chosen_lanes}; re-check changed rows only."
                self.save()
                continue

            if step == "await_owner":
                st["phase0_step"] = "analysts"
                self.save()
                continue
            raise _m_errors.DeliveryError(f"unknown Phase 0 step: {step}")

    def phase_discover(self):
        if self.policy("phase0_flow") == "pipeline":
            return self.phase_discover_phase0()
        ws_cfg = self.contract["workspace_config"]
        max_retries = ws_cfg["max_discovery_protocol_retries"]
        correction = self.state.get("discovery_correction")
        failures = self.state.get("discovery_protocol_failures", 0)
        while True:
            if failures > max_retries:
                self.state.update({"phase": "awaiting_owner", "status": "awaiting_owner",
                                   "pending_owner_action": {
                                       "kind": "discovery_blocked", "failures": failures,
                                       "last_error": (correction or "discovery output invalid")[:2000]}})
                self.save()
                return 5
            try:
                candidate, parse_error = self.discovery_turn(correction)
            except _m_errors.BudgetExhausted as exc:
                if exc.budget_key != "discovery_turns":
                    raise
                self.state.update({"phase": "awaiting_owner", "status": "awaiting_owner",
                                   "pending_owner_action": {
                                       "kind": "discovery_blocked", "failures": failures + 1,
                                       "last_error": (correction or str(exc))[:2000],
                                       "budget": "discovery_turns"}})
                self.save()
                return 5
            error = parse_error
            impact_map = None
            if error is None:
                try:
                    impact_map = _m_matrix.validate_impact_map(candidate, self.workspace_root, self.state["inventory"],
                                                     self.contract["workspace_config"], self.check_ids_list(),
                                                     enforce_matrix=bool(self.policy("matrix_binding")),
                                                     declared_checks=self.effective_checks())
                except _m_errors.ContractError as exc:
                    error = str(exc)
            if impact_map is not None:
                _m_files.atomic_json(os.path.join(self.state_dir, "impact-map.json"), impact_map)
                notes = self.state.get("coverage_notes") or {}
                for row in impact_map["repos"]:
                    if row["disposition"] == "not_required":
                        notes[row["repo"]] = {"reason": row["reason"], "evidence": row["evidence"]}
                self.state["coverage_notes"] = notes
                self.state["spec_gaps"] = impact_map["spec_gaps"]
                self.state["spec_item_coverage"] = impact_map["spec_item_coverage"]
                if impact_map.get("contract_matrix"):
                    self.state["contract_matrix"] = _m_matrix.merge_contract_matrix(
                        self.state.get("contract_matrix"), impact_map["contract_matrix"])
                self.state["impact_map"] = impact_map
                self.state["discovery_correction"] = None
                suggested = self.suggested_scope_from_impact(impact_map)
                suggested_path = os.path.join(self.state_dir, "suggested-scope.json")
                _m_files.atomic_json(suggested_path, suggested)
                matrix_path = os.path.join(self.state_dir, "contract-matrix.json")
                matrix_rows_now = self.state.get("contract_matrix") or []
                _m_files.atomic_json(matrix_path, matrix_rows_now)
                self.state.update({"phase": "awaiting_scope", "status": "awaiting_owner",
                                   "pending_owner_action": {
                                       "kind": "scope_approval",
                                       "impact_map_path": os.path.join(self.state_dir, "impact-map.json"),
                                       "suggested_scope_path": suggested_path,
                                       "matrix_path": matrix_path,
                                       "contract_matrix_sha256": _m_files.canonical_digest(matrix_rows_now),
                                       "change_repos": [r["repo"] for r in impact_map["repos"]
                                                        if r["disposition"] == "change"],
                                       "spec_gaps": impact_map["spec_gaps"]}})
                self.save()
                self.event("discovery_complete_awaiting_scope",
                           change_repos=self.state["pending_owner_action"]["change_repos"])
                return 5
            failures += 1
            correction = f"Previous discovery output failed launcher validation: {error}"
            self.state["discovery_protocol_failures"] = failures
            self.state["discovery_correction"] = correction
            self.event("discovery_protocol_rejected", failures=failures, reason=error[:2000])
            self.save()
