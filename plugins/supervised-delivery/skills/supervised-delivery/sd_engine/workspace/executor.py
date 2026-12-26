"""WorkspaceDelivery mixin for executor phases and attempt management."""

import concurrent.futures
import copy
import hashlib
import json
import os
import re
import threading
import uuid

from sd_engine.adapters import common as _m_adapters_common
from sd_engine.adapters import kimi as _m_adapters_kimi
from sd_engine.adapters import pi as _m_adapters_pi
from sd_engine import check_templates as _m_check_templates
from sd_engine import errors as _m_errors
from sd_engine import evidence as _m_evidence
from sd_engine import files as _m_files
from sd_engine import process as _m_process
from sd_engine import runtime as _m_runtime
from sd_engine import scope as _m_scope
from sd_engine import secret_guard as _m_secret_guard
from sd_engine.single.init import _state_lock_for
from sd_engine import verdicts as _m_verdicts
from sd_engine import spec_gaps as sd_spec_gaps



class WorkspaceExecutorMixin:
    def new_active_attempt(self, checkpoint, target_repos, check_ids, final_stage):
        number = len(checkpoint["attempts"]) + 1
        attempt_dir = os.path.join("checkpoints", f"{checkpoint['number']:04d}", f"attempt-{number:02d}")
        os.makedirs(os.path.join(self.state_dir, attempt_dir), mode=0o700, exist_ok=True)
        active = {
            "number": number, "directory": attempt_dir, "target_repos": list(target_repos),
            "final_stage": bool(final_stage), "check_ids": list(check_ids), "lanes": [],
            "executor_log": None, "executor_stdout_sha256": None, "executor_stderr_sha256": None,
            "executor_process_sha256": None, "executor_process": None, "executor_failure": None,
            "required_changes": [], "required_change_failures": [], "checks": [], "artifacts": [],
            "reviews": [], "evidence_revision": 0, "evidence": None, "evidence_sha256": None,
            "evidence_tree_sha256": None, "scope_violations_this_attempt": [], "protocol_retries": {},
            "reviewer_modes": {}, "protocol_errors": [],
        }
        self.state["active_attempt"] = active
        self.save()
        return active

    def phase_plan_next(self):
        scope_repos = self.state["scope"]["repos"]
        scope_map = {r["repo"]: r for r in scope_repos}
        base_waves = _m_scope.topological_waves(scope_repos)
        blocked = self._blocked_repo_set() if self.policy("independent_blockers") else set()
        corr_union = set(self.state.get("correction_repos") or []) | set((self.state.get("correction_by_repo") or {}).keys())
        correction = sorted(corr_union - blocked) or None
        if correction:
            wave_sets = [w for w in base_waves]
            targets_all = set(correction)
            ready = []
            for wave in wave_sets:
                for repo in wave:
                    if repo not in targets_all:
                        continue
                    deps = scope_map[repo].get("depends_on") or []
                    if all(dep not in targets_all for dep in deps):
                        ready.append(repo)
            wave_repos = sorted(ready)
            if not wave_repos:
                wave_repos = sorted(targets_all)
            remaining_corr = sorted(targets_all - set(wave_repos))
            self.state["correction_repos"] = remaining_corr or None
            checkpoint = {"number": len(self.state["checkpoints"]) + 1,
                          "name": f"scope-fix-{len(self.state['checkpoints']) + 1}",
                          "instruction": self.state.get("pending_correction") or self.contract["task"],
                          "repos": wave_repos, "checks": sorted({c for r in wave_repos for c in scope_map[r]["checks"]}),
                          "artifacts": [], "final": False, "base_run_mode": "targeted", "run_mode": "targeted",
                          "attempts": []}
            self.state["checkpoints"].append(checkpoint)
            self.state["current_checkpoint"] = checkpoint["number"]
            self.state["pending_instruction"] = checkpoint["instruction"]
            self.state["phase"] = "executor"
            self.state["status"] = "running"
            self.state["active_attempt"] = None
            self.save()
            return None

        next_wave = None
        for wave in base_waves:
            pending_in_wave = [r for r in wave
                               if (self.state.get("repo_progress") or {}).get(r, {}).get("status") != "completed"
                               and r not in blocked]
            if pending_in_wave:
                next_wave = pending_in_wave
                break
        if next_wave is not None:
            def has_unfinished_dependent(lib_repo):
                for other in scope_map:
                    if other == lib_repo or (self.state.get("repo_progress") or {}).get(other, {}).get("status") == "completed":
                        continue
                    deps_seen = set()
                    stack = list(scope_map[other].get("depends_on") or [])
                    while stack:
                        dep = stack.pop()
                        if dep in deps_seen or dep not in scope_map:
                            continue
                        if dep == lib_repo:
                            return True
                        deps_seen.add(dep)
                        stack.extend(scope_map[dep].get("depends_on") or [])
                return False

            pub_in_wave = [r for r in next_wave
                           if scope_map[r].get("publish_after") and has_unfinished_dependent(r)]
            is_publish_gate = bool(pub_in_wave)
            if pub_in_wave:
                next_wave = sorted(pub_in_wave)
            check_ids = sorted({c for r in next_wave for c in scope_map[r]["checks"]}
                               | set(self.contract["workspace_config"]["wave_gate_checks"]))
            instruction = "; ".join(f"{r}: {scope_map[r].get('instruction') or scope_map[r].get('notes') or ''}"
                                   for r in next_wave)
            checkpoint = {"number": len(self.state["checkpoints"]) + 1, "name": f"wave-{len(self.state['checkpoints']) + 1}",
                          "instruction": instruction or self.contract["task"], "repos": next_wave, "checks": check_ids,
                          "artifacts": [], "final": False, "base_run_mode": "wave", "run_mode": "wave", "attempts": []}
            if is_publish_gate:
                checkpoint["publish_gate"] = True
            self.state["checkpoints"].append(checkpoint)
            self.state["current_checkpoint"] = checkpoint["number"]
            self.state["pending_instruction"] = checkpoint["instruction"]
            self.state["active_attempt"] = None
            self.state["phase"] = "executor"
            self.state["status"] = "running"
            self.save()
            return None

        if self.state.get("open_blockers") and self.policy("independent_blockers"):
            return self._present_open_blockers_stop()

        scope_check_union = {c for r in scope_repos for c in r["checks"]}
        scope_repo_set = set(scope_map)
        applicable_dod = {c["id"] for c in self.effective_checks()
                          if not c.get("repo")
                          or _m_runtime.resolve_repo_name(c["repo"], self.state["inventory"]) in scope_repo_set}
        all_scope_ids = sorted(scope_check_union | applicable_dod)
        checkpoint = {"number": len(self.state["checkpoints"]) + 1, "name": "final-review",
                      "instruction": self.contract["task"], "repos": sorted(scope_map), "checks": all_scope_ids,
                      "artifacts": [], "final": True, "base_run_mode": "final", "run_mode": "final", "attempts": []}
        self.state["checkpoints"].append(checkpoint)
        self.state["current_checkpoint"] = checkpoint["number"]
        self.new_active_attempt(checkpoint, sorted(scope_map), all_scope_ids, final_stage=True)
        self.state["phase"] = "checks"
        self.state["status"] = "running"
        self.save()
        return None

    def build_executor_lane(self, repo_rel, checkpoint, active, index, correction):
        executor = self.contract["executor"]
        cli = _m_adapters_common.role_cli(executor, "executor")
        if cli == "kimi":
            _m_adapters_kimi.ensure_kimi_thinking_effort(executor["home"], executor["effort"])
        repo_abs = os.path.realpath(os.path.join(self.workspace_root, repo_rel))
        scope_entry = next(r for r in self.state["scope"]["repos"] if r["repo"] == repo_rel)
        impact_row = next((r for r in (self.state.get("impact_map") or {}).get("repos") or []
                           if r["repo"] == repo_rel), {})
        instruction = scope_entry.get("instruction") or scope_entry.get("notes") or impact_row.get("reason") or ""
        upstream = []
        for rel, prog in sorted((self.state.get("repo_progress") or {}).items()):
            if prog.get("status") == "completed" and rel != repo_rel:
                item = {"repo": rel, "status": "completed",
                        "summary": (prog.get("summary") or "")[:1000]}
                if prog.get("artifact_version"):
                    item["artifact_version"] = prog["artifact_version"]
                upstream.append(item)
        confirmed_ex = self.state.get("confirmed_examples") or []
        confirmed_block = ("Implement each confirmed worked example below as an executed test with EXACTLY these "
                           "values; never alter a confirmed value:\n" + _m_runtime.prompt_json_text(confirmed_ex)) \
            if confirmed_ex else "None confirmed."
        deferred_rows = [r for r in (self.state.get("contract_matrix") or [])
                         if r.get("id") in set(self.state.get("deferred_row_ids") or [])]
        deferred_block = ("Do NOT implement these owner-deferred rows by guesswork until their deferred question is "
                          "answered:\n" + _m_runtime.prompt_json_text(deferred_rows)) if deferred_rows else "None deferred."
        baseline_res = self.state.get("baseline_checks") or {}
        baseline_block = _m_runtime.prompt_json_text(
            {k: {"exit_code": v.get("exit_code"), "baseline_may_fail": v.get("baseline_may_fail"),
                 "command": v.get("argv")} for k, v in baseline_res.items()}) \
            if baseline_res else "Baseline check results not present."
        sf = self.state.get("pending_findings_structured") or []
        sf_block = _m_runtime.prompt_json_text(sf) if sf else "None (no rejected findings pending)."
        prompt = _m_verdicts.render(self.workspace_template("executor.md"), {
            "task": self.contract["task"],
            "contract": _m_runtime.prompt_json_text(self.role_contract("executor", repo_rel)),
            "repository": repo_abs, "repo": repo_rel,
            "allowed_writes": _m_runtime.prompt_json_text(scope_entry["allowed_writes"]),
            "checkpoint": checkpoint["name"], "stage_name": checkpoint["name"],
            "instruction": instruction or self.contract["task"],
            "impact_json": _m_runtime.prompt_json_text(impact_row or {}),
            "matrix_block": _m_runtime.prompt_json_text(self.role_contract("executor", repo_rel)["contract_matrix"]),
            "upstream_json": _m_runtime.prompt_json_text(upstream),
            "assumptions_block": _m_runtime.prompt_json_text(self.state.get("assumptions") or []),
            "spec_gaps_block": _m_runtime.prompt_json_text(self.state.get("spec_gaps") or []),
            "rules_block": self.rule_block_text(repo_rel=repo_rel),
            "spec_block": self.spec_block_text(),
            "correction": correction or "None.",
            "executor_check_policy": self.policy("executor_check_policy"),
            "confirmed_examples_block": confirmed_block,
            "deferred_rows_block": deferred_block,
            "baseline_checks_block": baseline_block,
            "structured_findings_block": sf_block,
            "document_section": getattr(self, "_document_executor_section_text", lambda: "")()})
        prompt += self._executor_spec_gap_prompt_block()
        prompt += self._accepted_phase0_findings_prompt_block()
        prompt = _m_secret_guard.redact_text(prompt)
        global_turn = self.state.get("executor_turns", 0) + index + 1
        lane_dir_rel = os.path.join(active["directory"], f"repo-{index}-executor-turn-{global_turn:04d}")
        lane_abs = os.path.join(self.state_dir, lane_dir_rel)
        os.makedirs(lane_abs, mode=0o700, exist_ok=True)
        prompt_path = os.path.join(lane_abs, "prompt.txt")
        _m_files.secure_write(prompt_path, prompt)
        repo_session_id = (self.state.get("repo_executor_sessions") or {}).get(repo_rel)
        resumed = bool(self.state.get("repo_executor_started", {}).get(repo_rel) and repo_session_id)
        pi_session_dir = None
        if cli == "pi":
            session_id = repo_session_id or str(uuid.uuid4())
            self.state.setdefault("repo_executor_sessions", {})[repo_rel] = session_id
            pi_session_dir = os.path.join(self.state_dir, "pi-sessions", f"executor-{self._repo_slug(repo_rel)}")
            os.makedirs(pi_session_dir, mode=0o700, exist_ok=True)
        else:
            session_id = repo_session_id
        stdin_text = None
        aux_path = None
        command = None
        if cli == "codex":
            command = list(executor["command"])
            if resumed:
                command += ["resume", session_id]
            command += ["--model", executor["model"], "-c", f'model_reasoning_effort="{executor["effort"]}"',
                        "-c", f'model_provider="{executor["provider"]}"',
                        "-c", 'cli_auth_credentials_store="auto"',
                        "-c", 'sandbox_workspace_write.network_access=false', "--ignore-user-config", "--ignore-rules",
                        "--strict-config"]
            if resumed:
                command += ["-c", 'sandbox_mode="workspace-write"']
            else:
                command += ["--sandbox", "workspace-write", "-C", repo_abs, "--color", "never"]
            aux_path = os.path.join(lane_abs, "last-message.fifo")
            command += ["--json", "--output-last-message", aux_path, "-"]
            stdin_text = prompt
        elif cli == "kimi":
            command = list(executor["command"])
            if resumed:
                command += ["-S", session_id]
            else:
                profile_path = os.path.join(self.state_dir, f"executor-{self._repo_slug(repo_rel)}-agent.md")
                _m_files.secure_write(profile_path, "---\nname: supervised-delivery-workspace-executor\n"
                             "description: Workspace service repo executor\ntools:\n  - Read\n  - Grep\n  - Glob\n"
                             "  - Edit\n  - Write\n  - Bash\n---\nEdit only approved scope in your repository.\n")
                command += ["--agent-file", profile_path]
            command += ["-p", _m_runtime.prompt_argument(prompt, prompt_path, "executor"),
                        "--output-format", "stream-json",
                        "--model", executor.get("model_alias", executor["model"]), "--yolo"]
        else:
            command = list(executor["command"]) + _m_adapters_pi._pi_common_flags(executor) + [
                "--tools", "read,bash,edit,write,grep,find,ls", "--no-mcp", "--session-dir", pi_session_dir,
                "--session-id", session_id, "--", _m_runtime.prompt_argument(prompt, prompt_path, "executor")]
        return {"index": index, "repo": repo_rel, "cwd": repo_abs, "directory": lane_dir_rel,
                "executor_log": lane_dir_rel, "session_id": session_id, "session_dir": pi_session_dir,
                "argv": command, "stdin_text": stdin_text, "aux_path": aux_path,
                "prompt_sha256": hashlib.sha256(prompt.encode("utf-8")).hexdigest(),
                "status": "prepared", "started": False}

    def complete_workspace_lane(self, lane, intent, result):
        directory = os.path.join(self.state_dir, lane["directory"])
        cli = _m_adapters_common.role_cli(self.contract["executor"], "executor")
        lane["status"] = "completed_process"
        lane["started"] = True
        if cli == "codex":
            message = _m_secret_guard.redact_malformed_text(result.pop("aux_output", b"").decode("utf-8", errors="replace"))
            last_path = os.path.join(directory, "last-message.txt")
            _m_files.secure_write(last_path, message)
            result["last_message"] = _m_files.relative_path(last_path, self.state_dir)
            result["last_message_sha256"] = hashlib.sha256(message.encode("utf-8")).hexdigest()
        result.update({"argv": lane["argv"], "cwd": lane["cwd"],
                       "stdout": _m_files.relative_path(directory, self.state_dir) + "/stdout.json",
                       "stderr": _m_files.relative_path(directory, self.state_dir) + "/stderr.log"})
        result["stdout_sha256"] = _m_files.sha256_file(os.path.join(directory, "stdout.json"))
        result["stderr_sha256"] = _m_files.sha256_file(os.path.join(directory, "stderr.log"))
        if result["exit_code"] == 127:
            raise _m_errors.DeliveryError(f"executor CLI could not start for {lane['repo']}; see {directory}")
        failure = self._executor_adapter_outcome(
            directory, result, expected_session=lane.get("session_id") or None,
            session_dir=lane.get("session_dir"), update_state_session=False, cwd=lane["cwd"])
        lane["executor_stdout_sha256"] = result["stdout_sha256"]
        lane["executor_stderr_sha256"] = result["stderr_sha256"]
        lane["rollout_identity"] = result.get("rollout_identity")
        lane["executor_failure"] = failure
        lane["executor_session_id"] = result.get("executor_session_id") or lane.get("session_id")
        lane["session_id"] = lane["executor_session_id"]
        lane["last_message"] = result.get("last_message")
        if lane["executor_session_id"]:
            self.state.setdefault("repo_executor_sessions", {})[lane["repo"]] = lane["executor_session_id"]
            self.state.setdefault("repo_executor_started", {})[lane["repo"]] = True
        result["executor_failure"] = failure
        result["executor_session_id"] = lane["executor_session_id"]
        result["executor_log"] = lane.get("executor_log")
        _m_files.atomic_json(os.path.join(directory, "process.json"), result)
        lane["executor_process_sha256"] = _m_files.sha256_file(os.path.join(directory, "process.json"))
        self.complete_intent(intent, result, save=False)
        response_text = (result.get("executor_response") or {}).get("result") or ""
        requests = self.parse_scope_expansion_requests(response_text)
        lane["scope_expansions"] = copy.deepcopy(requests)
        lane["spec_gap_report"] = sd_spec_gaps.parse_spec_gap_markers(response_text) \
            if self.policy("spec_gap_stop") and response_text else {"gaps": [], "malformed": []}
        return lane, requests

    def lane_public_from_saved_process(self, lane, result):
        lane_obj = {k: v for k, v in lane.items() if k not in ("stdin_text", "aux_path")}
        lane_obj.update({"status": "completed_process", "started": True})
        for key in ("executor_stdout_sha256", "executor_stderr_sha256", "rollout_identity",
                    "executor_failure", "executor_session_id", "last_message", "executor_log"):
            if result.get(key) is not None or key in lane_obj:
                lane_obj[key] = result.get(key)
        if self.policy("spec_gap_stop"):
            resp = (result.get("executor_response") or {}).get("result") or ""
            lane_obj["spec_gap_report"] = sd_spec_gaps.parse_spec_gap_markers(resp)
        lane_obj["executor_stdout_sha256"] = result.get("stdout_sha256") or result.get("executor_stdout_sha256")
        lane_obj["executor_stderr_sha256"] = result.get("stderr_sha256") or result.get("executor_stderr_sha256")
        if lane_obj.get("executor_session_id"):
            lane_obj["session_id"] = lane_obj["executor_session_id"]
            self.state.setdefault("repo_executor_sessions", {})[lane_obj["repo"]] = lane_obj["executor_session_id"]
            self.state.setdefault("repo_executor_started", {})[lane_obj["repo"]] = True
        process_path = os.path.join(self.state_dir, lane["directory"], "process.json")
        lane_obj["executor_process_sha256"] = _m_files.optional_sha256_file(process_path)
        return lane_obj

    def parse_scope_expansion_requests(self, text):
        candidates = []
        ignored = []
        for match in re.finditer(r"^SCOPE_EXPANSION_REQUEST:\s*(\[.*\])\s*$", text or "", re.M):
            try:
                items = json.loads(match.group(1))
            except ValueError:
                ignored.append({"raw": match.group(1)[:200], "reason": "invalid JSON"})
                continue
            if not isinstance(items, list):
                ignored.append({"raw": match.group(1)[:200], "reason": "not a JSON array"})
                continue
            for item in items:
                if not isinstance(item, dict) or not isinstance(item.get("reason"), str) \
                        or not item["reason"].strip() or not isinstance(item.get("evidence_file"), str) \
                        or not item["evidence_file"].strip():
                    ignored.append({"item": str(item)[:200], "reason": "missing reason or evidence_file"})
                    continue
                if item.get("line") is None and item.get("symbol") is None:
                    ignored.append({"item": str(item)[:200], "reason": "missing line or symbol"})
                    continue
                hint = item.get("repo") or item.get("repo_path_hint")
                rel = _m_runtime.resolve_repo_name(hint, self.state["inventory"]) if hint else None
                if rel is None:
                    ev_path = item["evidence_file"].replace("\\", "/")
                    matches = [e["path"] for e in self.state["inventory"]
                               if ev_path == e["path"] or ev_path.startswith(e["path"] + "/")]
                    rel = max(matches, key=len) if matches else None
                if rel is None or _m_runtime.excluded_repo_rel(rel, self.contract["workspace_config"]) \
                        or next((e for e in self.state["inventory"] if e["path"] == rel), {}).get("excluded"):
                    ignored.append({"item": str(item)[:200], "reason": "repo not inventoried or excluded"})
                    continue
                scope_map = {r["repo"]: r for r in self.state["scope"]["repos"]}
                if rel in scope_map:
                    ignored.append({"item": str(item)[:200], "reason": "repo already in approved scope"})
                    continue
                ev_ref = {"path": item["evidence_file"], "repo": rel}
                if item.get("line") is not None:
                    ev_ref["line"] = item["line"]
                if item.get("symbol") is not None:
                    ev_ref["symbol"] = item["symbol"]
                try:
                    verified = _m_evidence.verify_evidence_item(
                        ev_ref, self.workspace_root,
                        self.state["inventory"], rel, label="scope_expansion.evidence_file",
                        workspace_config=self.contract["workspace_config"])
                except _m_errors.ContractError as exc:
                    ignored.append({"item": str(item)[:200], "reason": str(exc)[:300]})
                    continue
                candidate = {"repo": rel, "reason": item["reason"].strip(), "evidence": [verified]}
                for k in ("expected_branch", "base_branch"):
                    if isinstance(item.get(k), str) and item[k].strip():
                        candidate[k] = item[k].strip()
                candidates.append(candidate)
        if ignored:
            self.state.setdefault("ignored_scope_requests", []).extend(ignored)
        return candidates

    def _executor_run_after_lanes(self, checkpoint, active, lane_out, targets, expansions=None, pop_arch_pending=True):
        if pop_arch_pending:
            self.state.pop("architect_upheld_pending", None)
        by_repo = self.state.get("correction_by_repo") or {}
        run_targets = set(active.get("target_repos") or targets)
        for ln in lane_out:
            if ln.get("repo") in run_targets and not ln.get("executor_failure") \
                    and not ((ln.get("spec_gap_report") or {}).get("gaps") or []):
                by_repo.pop(ln["repo"], None)
        self.state["correction_by_repo"] = by_repo
        self.save()
        if self._executor_run_spec_gap_stop(lane_out, targets):
            return 5
        disp_out = self._executor_run_dispute_stop(active, lane_out)
        if disp_out == "stop" or disp_out is True:
            return 5
        if disp_out == "executor":
            self.state.update({"phase": "executor", "status": "running"})
            self.save()
            return None
        if expansions:
            return self._executor_run_scope_expansion_stop(expansions)

        self.state["phase"] = "checks"
        self.state["status"] = "running"
        self.save()
        return None

    def phase_executor_run(self):
        checkpoint = self.state["checkpoints"][-1]
        if self.check_scope_drift_or_stop():
            return 5
        scope_map = {r["repo"]: r for r in self.state["scope"]["repos"]}
        mode = checkpoint.get("run_mode") or checkpoint.get("base_run_mode") or "wave"
        blocked = self._blocked_repo_set()
        targets = [r for r in self._executor_run_select_targets(checkpoint, scope_map, mode) if r not in blocked]
        if not targets:
            self.state["phase"] = "plan"
            self.state["status"] = "running"
            self.save()
            return None

        existing = self.state.get("active_attempt")
        if existing is not None and existing.get("lanes_finished") and existing.get("lanes"):
            lane_out = existing["lanes"]
            failures = [ln["executor_failure"] for ln in lane_out if ln.get("executor_failure")]
            existing["executor_failure"] = existing.get("executor_failure") or ("; ".join(failures) if failures else None)
            return self._executor_run_after_lanes(
                checkpoint, existing, lane_out, existing.get("target_repos") or targets,
                pop_arch_pending=False)

        verify_repos = sorted(set(targets) | {
            r for r in checkpoint["repos"]
            if (self.state.get("repo_progress") or {}).get(r, {}).get("status") != "completed"})
        clean_tree_map = self.state.get("repo_clean_executor_tree") or {}
        current_repo_hashes = self.repo_tree_hashes_map()
        exec_targets = [r for r in targets if clean_tree_map.get(r) != current_repo_hashes.get(r)]
        if not exec_targets:
            self.state["active_attempt"] = None
            active = self.new_active_attempt(checkpoint, verify_repos, sorted({
                c for r in verify_repos for c in scope_map[r]["checks"]} | set(self.contract["workspace_config"]["wave_gate_checks"])),
                final_stage=False)
            active["verify_repos"] = verify_repos
            active["lanes"] = []
            self.state["phase"] = "checks"
            self.state["status"] = "running"
            self.save()
            return None
        targets = exec_targets

        active, lanes, prepared = self._executor_run_prepare_lanes(checkpoint, targets, verify_repos, mode, scope_map)
        lane_out, expansions, failures, turn_guard = self._executor_run_execute_lanes(
            checkpoint, active, lanes, prepared, targets)
        self.state.pop("architect_upheld_pending", None)
        active["lanes"] = lane_out
        active["lanes_finished"] = True
        self.state["last_executor_lanes"] = copy.deepcopy(lane_out)
        active["executor_failure"] = "; ".join(failures) if failures else None
        active["executor_log"] = lane_out[0]["executor_log"] if lane_out else None
        if lane_out:
            active["executor_stdout_sha256"] = lane_out[0].get("executor_stdout_sha256")
            active["executor_stderr_sha256"] = lane_out[0].get("executor_stderr_sha256")
            active["executor_process_sha256"] = lane_out[0].get("executor_process_sha256")
        violations = self.enforce_scope_and_quarantine("executor", turn_guard=turn_guard)
        active["scope_violations_this_attempt"] = violations
        clean_map = self.state.setdefault("repo_clean_executor_tree", {})
        for lane in lane_out:
            if not lane.get("executor_failure"):
                clean_map[lane["repo"]] = self.repo_tree_hashes_map().get(lane["repo"])
        self.guard_git()
        self.guard_secret_files("executor")
        self.save()
        return self._executor_run_after_lanes(checkpoint, active, lane_out, targets, expansions=expansions)

    def _executor_run_select_targets(self, checkpoint, scope_map, mode):
        if mode == "targeted":
            remaining_corr = self.state.get("correction_repos")
            if remaining_corr:
                targets_all = set(remaining_corr)
                targets = []
                for wave in _m_scope.topological_waves(list(scope_map.values())):
                    ready_wave = sorted(r for r in wave if r in targets_all and all(
                        dep not in targets_all for dep in (scope_map[r].get("depends_on") or [])))
                    if ready_wave:
                        targets = ready_wave
                        break
                if not targets:
                    targets = sorted(targets_all)
            else:
                targets = [r for r in checkpoint["repos"]
                           if (self.state.get("repo_progress") or {}).get(r, {}).get("status") != "completed"]
        else:
            targets = [r for r in checkpoint["repos"]
                       if (self.state.get("repo_progress") or {}).get(r, {}).get("status") != "completed"]
        return sorted(set(targets))

    def _executor_run_prepare_lanes(self, checkpoint, targets, verify_repos, mode, scope_map):
        active = self.state.get("active_attempt")
        prepared = active is not None and active.get("lanes_prepared") and not active.get("lanes_finished")
        if active is None or not prepared:
            check_ids = sorted({c for r in verify_repos for c in scope_map[r]["checks"]}
                               | set(self.contract["workspace_config"]["wave_gate_checks"]))
            active = self.new_active_attempt(checkpoint, targets, check_ids, final_stage=False)
            active["verify_repos"] = verify_repos
            correction = self._executor_correction_with_architect()
            if mode == "targeted" and checkpoint.get("base_run_mode") == "final":
                prior_review = self._last_evidence_attempt(checkpoint)
                base_corr = (prior_review or {}).get("correction")
                if base_corr and correction and correction != base_corr:
                    correction = _m_runtime.utf8_byte_prefix(
                        base_corr + "\n\nSub-wave check failure in current targets:\n" + correction, 32000)
                elif base_corr and not correction:
                    correction = base_corr
            lanes = []
            for index, repo_rel in enumerate(targets):
                lane = self.build_executor_lane(
                    repo_rel, checkpoint, active, index, self._lane_correction_text(repo_rel, base=correction))
                lane_abs = os.path.join(self.state_dir, lane["directory"])
                prompt = open(os.path.join(lane_abs, "prompt.txt"), encoding="utf-8").read()
                binding = {"checkpoint": checkpoint["number"], "attempt": active["number"], "lane": index,
                           "repo": repo_rel, "prompt_sha256": lane["prompt_sha256"]}
                intent = self.admit_call("executor", "", lane_abs, lane["argv"], binding)
                lane["intent_id"] = intent["intent_id"]
                lanes.append(lane)
            active["lanes"] = [{k: v for k, v in lane.items() if k not in ("stdin_text", "aux_path")}
                               for lane in lanes]
            active["lanes_prepared"] = True
            active["lanes_finished"] = False
            _m_files.atomic_json(os.path.join(self.state_dir, active["directory"], "lanes-private.json"),
                        [{k: lane[k] for k in ("stdin_text", "aux_path")} for lane in lanes])
            self.save()
        else:
            lanes_meta = active["lanes"]
            lanes = []
            priv = _m_files.load_json(os.path.join(self.state_dir, active["directory"], "lanes-private.json"))
            rebuilt = False
            for index, meta in enumerate(lanes_meta):
                meta_intent = next((i for i in self.state.get("intents", [])
                                    if i.get("intent_id") == meta.get("intent_id")), None)
                if meta_intent is not None and self.policy("read_only_auto_repeat") \
                        and (meta_intent.get("reconciliation") or {}).get("decision") == "record_failure":
                    lane = self.build_executor_lane(
                        meta["repo"], checkpoint, active, index,
                        self._executor_correction_with_architect(meta["repo"]))
                    priv[index] = {"stdin_text": lane.get("stdin_text"), "aux_path": lane.get("aux_path")}
                    rebuilt = True
                else:
                    lane = dict(meta)
                    lane["stdin_text"] = priv[index]["stdin_text"]
                    lane["aux_path"] = priv[index]["aux_path"]
                    lane["argv"] = [x for x in lane.get("argv") or []] or self._reload_lane_argv(meta)
                lanes.append(lane)
            if rebuilt:
                active["lanes"] = [{k: v for k, v in lane.items() if k not in ("stdin_text", "aux_path")}
                                   for lane in lanes]
                _m_files.atomic_json(os.path.join(self.state_dir, active["directory"], "lanes-private.json"), priv)
                self.save()
        return active, lanes, prepared

    def _executor_run_execute_lanes(self, checkpoint, active, lanes, prepared, targets):
        executor = self.contract["executor"]
        cli = _m_adapters_common.role_cli(executor, "executor")
        max_workers = min(self.contract.get("max_parallel_executors", 2), len(lanes))
        timeouts = [min(executor.get("timeout_seconds", 3600), self.remaining_seconds()) for _ in lanes]
        intents = []
        fresh_indices = set()
        for index, lane in enumerate(lanes):
            if lane.get("intent_id"):
                intents.append(next(i for i in self.state["intents"] if i["intent_id"] == lane["intent_id"]))
            else:
                lane_abs = os.path.join(self.state_dir, lane["directory"])
                intents.append(self.admit_call("executor", "", lane_abs, lane["argv"],
                                               {"checkpoint": checkpoint["number"], "attempt": active["number"],
                                                "lane": lane["index"], "repo": lane["repo"]}))
                lane["intent_id"] = intents[-1]["intent_id"]
                fresh_indices.add(index)
        active["lanes"] = [{k: v for k, v in lane.items() if k not in ("stdin_text", "aux_path")}
                           for lane in lanes]

        def run_lane(index, active_processes=None, abort_event=None):
            lane = lanes[index]
            lane_abs = os.path.join(self.state_dir, lane["directory"])
            intent = intents[index]

            def mark_started_no_save():
                intent["status"] = "started"

            result = self._run_model_process(
                cli, executor, os.path.join(lane_abs, "stdout.json"), os.path.join(lane_abs, "stderr.log"),
                lambda: _m_process.run_process(
                    lane["argv"], lane["cwd"], os.path.join(lane_abs, "stdout.json"),
                    os.path.join(lane_abs, "stderr.log"), timeouts[index],
                    stdin_text=lane.get("stdin_text"), lock_fd=self.repository_lock.stream.fileno(),
                    aux_path=lane.get("aux_path"), on_start=mark_started_no_save,
                    start_marker=os.path.join(lane_abs, "started"),
                    home=None if cli == "pi" else executor["home"],
                    active_processes=active_processes), intent=intent, abort_event=abort_event)
            if abort_event is not None and abort_event.is_set():
                raise _m_errors.Interrupted("executor wave interrupted")
            return result

        turn_guard = self.state.get("active_attempt", {}).get("turn_isolation_guard") if prepared else None
        if turn_guard is None:
            turn_guard = self._prepare_turn_isolation_guard(targets)
        active["turn_isolation_guard"] = turn_guard
        self.save()
        lane_public_by_index, expansions_by_index = self._executor_run_collect_and_run(
            checkpoint, active, lanes, intents, prepared, max_workers, run_lane, fresh_indices=fresh_indices)

        lane_out = [lane_public_by_index[i] for i in sorted(lane_public_by_index)]
        expansions = []
        failures = []
        for index in sorted(lane_public_by_index):
            lane_public = lane_public_by_index[index]
            expansions.extend(expansions_by_index.get(index) or [])
            if lane_public.get("executor_failure"):
                failures.append(f"{lane_public['repo']}: {lane_public['executor_failure']}")
        return lane_out, expansions, failures, turn_guard

    def _executor_run_collect_and_run(self, checkpoint, active, lanes, intents, prepared, max_workers, run_lane,
                                      fresh_indices=frozenset()):
        lane_public_by_index = {}
        expansions_by_index = {}
        for index, lane in enumerate(lanes):
            lane_abs = os.path.join(self.state_dir, lane["directory"])
            process_path = os.path.join(lane_abs, "process.json")
            if lane.get("executor_process_sha256") and os.path.isfile(process_path) \
                    and _m_files.sha256_file(process_path) == lane["executor_process_sha256"]:
                lane_pub = {k: v for k, v in lane.items() if k not in ("stdin_text", "aux_path")}
                lane_public_by_index[index] = lane_pub
                if "scope_expansions" in lane_pub:
                    expansions_by_index[index] = copy.deepcopy(lane_pub.get("scope_expansions") or [])
                else:
                    saved_res = _m_files.load_json(process_path)
                    resp = (saved_res.get("executor_response") or {}).get("result") or ""
                    expansions_by_index[index] = self.parse_scope_expansion_requests(resp)
                    lane_pub["scope_expansions"] = copy.deepcopy(expansions_by_index[index])
            elif prepared and os.path.isfile(process_path) \
                    and intents[index].get("status") in ("completed", "failed"):
                result_saved = _m_files.load_json(process_path)
                lane_pub = self.lane_public_from_saved_process(lane, result_saved)
                lane_public_by_index[index] = lane_pub
                resp = (result_saved.get("executor_response") or {}).get("result") or ""
                expansions_by_index[index] = self.parse_scope_expansion_requests(resp)
                lane_pub["scope_expansions"] = copy.deepcopy(expansions_by_index[index])
                active["lanes"][index] = lane_pub
                self.event("workspace_lane_completion_recovered", repo=lane["repo"], index=index)
        if lane_public_by_index:
            self.save()

        to_run = []
        for index, lane in enumerate(lanes):
            if index in lane_public_by_index:
                continue
            if prepared and index not in fresh_indices:
                intent = intents[index]
                retryable = intent.get("status") == "reconciled" \
                    and (intent.get("reconciliation") or {}).get("decision") == "allow_retry"
                if not retryable and not intent.get("provider_waiting"):
                    raise _m_errors.DeliveryError(
                        f"workspace lane executor intent {intent['intent_id']} for {lane['repo']} has unknown or closed "
                        "outcome without a verified saved lane result; owner reconciliation is required before repeating")
            to_run.append(index)

        if to_run:
            with _m_files.FileLock(os.path.join(self.state_dir, "executor.lock")):
                pool = concurrent.futures.ThreadPoolExecutor(max_workers=min(max_workers, len(to_run)))
                active_processes = []
                abort_event = threading.Event()
                try:
                    futures = {pool.submit(run_lane, i, active_processes, abort_event): i for i in to_run}
                    for future in concurrent.futures.as_completed(futures):
                        index = futures[future]
                        result = future.result()
                        lane_obj, req = self.complete_workspace_lane(lanes[index], intents[index], result)
                        lane_public = {k: v for k, v in lane_obj.items() if k not in ("stdin_text", "aux_path")}
                        with _state_lock_for(self):
                            lane_public_by_index[index] = lane_public
                            expansions_by_index[index] = req
                            active["lanes"][index] = lane_public
                            self.save()
                except BaseException:
                    abort_event.set()
                    for proc in list(active_processes):
                        try:
                            _m_process.terminate_process(proc)
                        except Exception:
                            pass
                    raise
                finally:
                    pool.shutdown(wait=True)
        return lane_public_by_index, expansions_by_index

    def _narrow_active_for_blocked(self, active, targets):
        blocked = self._blocked_repo_set()
        verify = [r for r in (active.get("verify_repos") or targets) if r not in blocked]
        if not verify:
            return False
        scope_map = {r["repo"]: r for r in self.state["scope"]["repos"]}
        active["target_repos"] = [r for r in (active.get("target_repos") or targets) if r not in blocked]
        active["verify_repos"] = sorted(set(verify))
        active["lanes"] = [ln for ln in (active.get("lanes") or []) if ln.get("repo") not in blocked]
        check_ids = {c for r in active["verify_repos"] for c in scope_map[r]["checks"]}
        gate_ids = self.contract["workspace_config"].get("wave_gate_checks") or []
        eff = {c["id"]: c for c in self.effective_checks()}
        for gid in gate_ids:
            gc = eff.get(gid) or {}
            grepo = gc.get("repo")
            grel = _m_runtime.resolve_repo_name(grepo, self.state.get("inventory") or []) if grepo else None
            if not grepo or grepo in ("<workspace>", ".") or grel in active["verify_repos"]:
                check_ids.add(gid)
        active["check_ids"] = sorted(check_ids)
        active["executor_failure"] = "; ".join(
            f"{ln['repo']}: {ln['executor_failure']}" for ln in active["lanes"] if ln.get("executor_failure")) or None
        self.save()
        return True

    def _executor_run_spec_gap_stop(self, lane_out, targets):
        if self.policy("spec_gap_stop"):
            all_gaps = []
            gap_malformed = []
            for lane_public in lane_out:
                report = lane_public.get("spec_gap_report") or {}
                for item in report.get("malformed") or []:
                    gap_malformed.append(dict(item, repo=lane_public["repo"]))
                for gap_item in report.get("gaps") or []:
                    all_gaps.append(dict(gap_item, repo=lane_public["repo"]))
            if gap_malformed:
                self._record_malformed_spec_gaps(gap_malformed)
            if all_gaps:
                unanswered, already = sd_spec_gaps.split_answered_gaps(
                    all_gaps, self.state.get("spec_gap_answers"))
                if already:
                    self._note_repeat_spec_gaps(already)
                if unanswered and self.policy("independent_blockers"):
                    scope_rows = self.state["scope"]["repos"]
                    matrix_rows = self.state.get("contract_matrix") or []
                    seeds = {g["repo"] for g in unanswered if g.get("repo")}
                    for g in unanswered:
                        for ref in g.get("blocked_rows") or []:
                            rid = sd_spec_gaps.resolve_row_id(ref, matrix_rows)
                            mrow = next((r for r in matrix_rows if r.get("id") == rid), None)
                            seeds.update(mrow.get("repos") or [] if mrow else [])
                    blocked_repos = _m_scope.blocker_dependent_repos(scope_rows, sorted(seeds))
                    lane_repos = sorted({g["repo"] for g in unanswered if g.get("repo")})
                    item = {"key": "spec_gap", "kind": "spec_gap", "gaps": unanswered,
                            "resume_repos": lane_repos or sorted(targets),
                            "affected_repos": sorted(seeds), "blocked_repos": blocked_repos,
                            "detail": "Spec gap blocks only the affected repositories; answer via answer-spec-gap."}
                    self._upsert_open_blocker(item)
                    open_gap_item = next(b for b in self.state["open_blockers"] if b.get("key") == "spec_gap")
                    self.state["pending_spec_gaps"] = copy.deepcopy(open_gap_item["gaps"])
                    self.state["gap_resume_repos"] = sorted(
                        set(self.state.get("gap_resume_repos") or []) | set(item["resume_repos"]))
                    if self._narrow_active_for_blocked(self.state["active_attempt"], targets):
                        return False
                    self.state["active_attempt"] = None
                    self._present_open_blockers_stop()
                    return True
                if unanswered:
                    self.state["pending_spec_gaps"] = copy.deepcopy(unanswered)
                    self.state["active_attempt"] = None
                    self.state["gap_resume_repos"] = sorted(targets)
                    self.state["pending_owner_action"] = {
                        "kind": "spec_gap", "gaps": unanswered,
                        "resume_repos": sorted(targets),
                        "malformed_spec_gaps": copy.deepcopy(self.state.get("malformed_spec_gap_markers") or []),
                        "command": f"answer-spec-gap --state-dir {self.state_dir} --file <answers.json>"}
                    self.state["phase"] = "awaiting_owner"
                    self.state["status"] = "awaiting_owner"
                    self.event("spec_gap_stop", count=len(unanswered), repos=sorted(targets))
                    self.save()
                    return True
        return False

    def _executor_run_dispute_stop(self, active, lane_out):
        self._correction_flow_signal = None
        if self.policy("review_convergence"):
            texts = []
            for lane_public in lane_out:
                proc_path = os.path.join(self.state_dir, lane_public["directory"], "process.json")
                if os.path.isfile(proc_path):
                    proc_doc = _m_files.load_json(proc_path)
                    texts.append((proc_doc.get("executor_response") or {}).get("result") or "")
            if self._dispute_and_unchanged_check(
                    self.workspace_root, "\n".join(texts),
                    bool(active.get("executor_failure")), active):
                return "stop"
            if self._correction_flow_signal == "continue_executor":
                return "executor"
        return None

    def _executor_run_scope_expansion_stop(self, expansions):
        suggested_repos = []
        first_branch = next((r["expected_branch"] for r in self.state["scope"]["repos"]), "feature/change")
        default_base = self.contract["workspace_config"].get("default_base_branch") or "main"
        for cand in expansions:
            existing = next((r for r in self.state["scope"]["repos"] if r["repo"] == cand["repo"]), None)
            entry = {"repo": cand["repo"],
                     "expected_branch": cand.get("expected_branch") or (existing or {}).get("expected_branch") or first_branch,
                     "base_branch": cand.get("base_branch") or (existing or {}).get("base_branch") or default_base,
                     "allowed_writes": (existing or {}).get("allowed_writes") or [],
                     "checks": (existing or {}).get("checks") or sorted(
                         c["id"] for c in self.effective_checks()
                         if c.get("repo") not in _m_check_templates.WORKSPACE_CHECK_REPO_VALUES
                         and (_m_runtime.resolve_repo_name(c.get("repo"), self.state["inventory"]) or c.get("repo")) == cand["repo"]),
                     "depends_on": (existing or {}).get("depends_on") or [], "notes": cand["reason"]}
            ev_inner = os.path.relpath(os.path.join(self.workspace_root, cand["evidence"][0]["path"]),
                                      os.path.join(self.workspace_root, cand["repo"]))
            if not entry["allowed_writes"]:
                entry["allowed_writes"] = [ev_inner]
            suggested_repos.append(entry)
        sug_path = os.path.join(self.state_dir, "suggested-expansion.json")
        _m_files.atomic_json(sug_path, {"repos": suggested_repos, "assumptions": []})
        exp_action = {"kind": "scope_expansion", "candidates": expansions,
                      "suggested_scope_path": sug_path,
                      "scope_version": self.state.get("scope_version", 1)}
        exp_action["request_id"] = _m_scope._expansion_request_id(exp_action)
        self.state.update({"status": "awaiting_owner", "pending_owner_action": exp_action})
        self.event("scope_expansion_requested", repos=[c["repo"] for c in expansions])
        self.save()
        return 5

    def _reload_lane_argv(self, meta):
        lane_abs = os.path.join(self.state_dir, meta["directory"])
        proc = _m_files.load_json(os.path.join(lane_abs, "process.json")) if os.path.isfile(os.path.join(lane_abs, "process.json")) else None
        if proc and isinstance(proc.get("argv"), list):
            return proc["argv"]
        raise _m_errors.DeliveryError(f"cannot recover executor argv for interrupted lane {meta['repo']}; owner reconciliation needed")
