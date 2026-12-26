"""Workspace Phase 0 mixin for analyst lanes and baseline checks."""

import concurrent.futures
import copy
import hashlib
import json
import os
import threading
import uuid

from sd_engine.adapters import codex as _m_adapters_codex
from sd_engine.adapters import common as _m_adapters_common
from sd_engine.adapters import identity as _m_adapters_identity
from sd_engine.adapters import kimi as _m_adapters_kimi
from sd_engine.adapters import pi as _m_adapters_pi
from sd_engine import errors as _m_errors
from sd_engine import files as _m_files
from sd_engine import gitrepo as _m_gitrepo
from sd_engine.phase0 import lanes as _m_phase0_lanes
from sd_engine import process as _m_process
from sd_engine import read_only as _m_read_only
from sd_engine import runtime as _m_runtime
from sd_engine import scope as _m_scope
from sd_engine import secret_guard as _m_secret_guard
from sd_engine import usage as _m_usage
from sd_engine import verdicts as _m_verdicts



class Phase0WsLanesMixin:
    def spec_block_text(self):
        if not self.state.get("spec_sources"):
            return "No external spec source files configured."
        parts = []
        for source in self.state["spec_sources"]:
            parts.append(f"--- VERBATIM SPEC {source['path']} sha256={source['sha256']} ---\n"
                         f"{source['content']}\n--- END SPEC {source['path']} ---")
        return "\n\n".join(parts)

    def rule_block_text(self, repo_rel=None, all_rules=False):
        rules = self.state.get("rule_sources") or []
        if all_rules:
            selected = rules
        else:
            repo_paths = [e["path"] for e in self.state.get("inventory") or []]
            root_rules = [r for r in rules if not any(r["path"] == rp or r["path"].startswith(rp + "/")
                                                      for rp in repo_paths)]
            own_rules = [r for r in rules if repo_rel and r["path"].startswith(repo_rel + "/")]
            seen = set()
            selected = []
            for item in root_rules + own_rules:
                if item["path"] not in seen:
                    seen.add(item["path"])
                    selected.append(item)
        if not selected:
            return "No rule files configured in workspace_config.rule_files."
        return "\n\n".join(f"--- RULE {r['path']} sha256={r['sha256']} ---\n{r['content']}\n--- END RULE {r['path']} ---"
                           for r in selected)

    def discovery_turn(self, correction):
        number = self.state.get("discovery_turns", 0) + 1
        directory = os.path.join(self.state_dir, "discovery", f"turn-{number:04d}")
        os.makedirs(directory, mode=0o700, exist_ok=True)
        checks_brief = [{k: c[k] for k in ("id", "command", "repo", "cwd") if k in c}
                        for c in self.effective_checks()]
        inventory_brief = [{k: e[k] for k in ("path", "branch", "head_sha", "excluded")} for e in self.state["inventory"]]
        ws_cfg = self.contract["workspace_config"]
        ws_brief = {k: v for k, v in ws_cfg.items() if k != "branch_required_template"}
        prompt = _m_verdicts.render(self.workspace_template("discovery.md"), {
            "task": self.contract["task"], "workspace_root": self.workspace_root, "state_dir": self.state_dir,
            "inventory_json": _m_runtime.prompt_json_text(inventory_brief),
            "workspace_config_json": _m_runtime.prompt_json_text(ws_brief),
            "checks_json": _m_runtime.prompt_json_text(checks_brief),
            "rules_block": self.rule_block_text(all_rules=True),
            "spec_block": self.spec_block_text(), "correction": correction or "None."})
        prompt = _m_secret_guard.redact_text(prompt)
        prompt_path = os.path.join(directory, "prompt.txt")
        _m_files.secure_write(prompt_path, prompt)
        spec = self.contract["discovery"]
        cli = _m_adapters_common.role_cli(spec, "discovery")
        binding = {"kind": "discovery", "turn": number,
                   "prompt_sha256": hashlib.sha256(prompt.encode("utf-8")).hexdigest()}
        stdin_text = None
        output_path = None
        pi_session_dir = None
        if cli == "kimi":
            _m_adapters_kimi.ensure_kimi_thinking_effort(spec["home"], spec["effort"])
            profile_path = os.path.join(self.state_dir, "discovery-agent.md")
            _m_files.secure_write(profile_path, "---\nname: supervised-delivery-discovery\n"
                         "description: Read-only discovery agent\ntools:\n  - Read\n  - Grep\n  - Glob\n"
                         "disallowedTools:\n  - Shell\n  - Bash\n  - Write\n  - Edit\n  - MultiEdit\n  - Agent\n"
                         "  - MCP\n  - WebSearch\n  - FetchURL\n---\nRead only and return the requested JSON.\n")
            command = list(spec["command"]) + [
                "--agent-file", profile_path, "-p", _m_runtime.prompt_argument(prompt, prompt_path, "discovery"),
                "--output-format", "stream-json", "--add-dir", self.state_dir,
                "--model", spec.get("model_alias", spec["model"])]
        elif cli == "pi":
            pi_session_dir = os.path.join(self.state_dir, "pi-sessions", f"discovery-{number}")
            os.makedirs(pi_session_dir, mode=0o700, exist_ok=True)
            pi_session_id = str(uuid.uuid4())
            command = list(spec["command"]) + _m_adapters_pi._pi_common_flags(spec) + [
                "--tools", "read,grep,find,ls", "--no-mcp", "--session-dir", pi_session_dir,
                "--session-id", pi_session_id, "--", _m_runtime.prompt_argument(prompt, prompt_path, "discovery")]
        else:
            output_path = os.path.join(directory, "last-message.fifo")
            command = list(spec["command"]) + [
                "--model", spec["model"], "-c", f'model_reasoning_effort="{spec["effort"]}"',
                "-c", f'model_provider="{spec["provider"]}"',
                "-c", 'cli_auth_credentials_store="auto"',
                "-c", 'sandbox_workspace_write.network_access=false', "--ignore-user-config", "--ignore-rules",
                "--strict-config", "--sandbox", "read-only", "-C", self.workspace_root, "--color", "never"]
            if not os.path.isdir(os.path.join(self.workspace_root, ".git")):
                command.append("--skip-git-repo-check")
            command += ["--json", "--output-last-message", output_path, "-"]
            stdin_text = prompt

        intent = self.admit_call("discovery", "", directory, command, binding)
        self.state["status"] = "running"
        self.save()
        before = self._workspace_guard_snapshot(strict_all=True)
        self.begin_read_only("discovery", before)

        def mark_started():
            intent["status"] = "started"
            self.save()

        result = _m_process.run_process(command, self.workspace_root, os.path.join(directory, "stdout.json"),
                             os.path.join(directory, "stderr.log"),
                             min(spec.get("timeout_seconds", 3600), self.remaining_seconds()),
                             stdin_text=stdin_text, lock_fd=self.repository_lock.stream.fileno(),
                             aux_path=output_path, on_start=mark_started,
                             start_marker=os.path.join(directory, "started"),
                             home=None if cli == "pi" else spec["home"])
        if cli == "codex":
            aux_bytes = result.pop("aux_output", b"")
            message = _m_secret_guard.redact_malformed_text(aux_bytes.decode("utf-8", errors="replace"))
            last_path = os.path.join(directory, "last-message.txt")
            _m_files.secure_write(last_path, message)
            result["last_message"] = _m_files.relative_path(last_path, self.state_dir)
            result["last_message_sha256"] = hashlib.sha256(message.encode("utf-8")).hexdigest()
        result.update({"argv": command, "cwd": self.workspace_root,
                       "stdout": _m_files.relative_path(directory, self.state_dir) + "/stdout.json",
                       "stderr": _m_files.relative_path(directory, self.state_dir) + "/stderr.log"})
        result["stdout_sha256"] = _m_files.sha256_file(os.path.join(directory, "stdout.json"))
        result["stderr_sha256"] = _m_files.sha256_file(os.path.join(directory, "stderr.log"))
        _m_files.atomic_json(os.path.join(directory, "process.json"), result)
        self.guard_unchanged(before, "discovery")
        self.end_read_only()

        raw_text = ""
        failure = None
        with open(os.path.join(directory, "stdout.json"), "rb") as stream:
            stdout_bytes = stream.read()
        if cli == "codex":
            with open(os.path.join(directory, "last-message.txt"), "rb") as stream:
                message_bytes = stream.read()
            session_id, response = _m_adapters_codex.parse_codex_bytes(stdout_bytes, message_bytes)
            raw_text = response["result"]
            identity = _m_adapters_identity.verify_role_identity(spec, session_id, self.workspace_root)
            result["usage"] = response.get("usage")
            result["delegation_metrics"] = _m_adapters_codex.codex_delegation_metrics(
                identity.get("path"), os.path.join(directory, "stdout.json"), result.get("usage"), result["duration_seconds"])
            if not response["completed"] or response["is_error"]:
                failure = "Codex discovery stream did not complete cleanly"
        elif cli == "kimi":
            session_id, raw_text = _m_adapters_kimi.parse_kimi_stream(stdout_bytes, expect_json=False)
            identity, usage = _m_adapters_kimi.verify_kimi_session(session_id, spec)
            result["usage"] = usage
            result["delegation_metrics"] = {"model_calls": None, "tool_calls": None,
                                             "duration_seconds": result.get("duration_seconds"),
                                             "reconciliation": "unavailable"}
        else:
            session_id, raw_text, usage, meta = _m_adapters_pi.parse_pi_bytes(stdout_bytes)
            identity = _m_adapters_pi.verify_pi_session(session_id, spec, pi_session_dir, self.workspace_root)
            result["usage"] = usage
            result["delegation_metrics"] = {"model_calls": None, "tool_calls": None,
                                             "duration_seconds": result.get("duration_seconds"),
                                             "reconciliation": "unavailable"}
            if not meta["completed"] or meta["is_error"]:
                failure = "Pi discovery stream did not settle cleanly"
        if identity.get("status") != "verified" or result["exit_code"] != 0 or result.get("timed_out") or failure:
            _m_files.atomic_json(os.path.join(directory, "process.json"), result)
            self.complete_intent(intent, result, save=False)
            self.save()
            raise _m_errors.DeliveryError(f"discovery turn failed or identity not verified: {failure or identity.get('status')} "
                                f"(exit={result['exit_code']}, dir={directory})")
        result["discovery_session_id"] = session_id
        result["discovery_text"] = _m_secret_guard.redact_text(raw_text)
        _m_files.atomic_json(os.path.join(directory, "process.json"), result)
        self.complete_intent(intent, result, save=False)
        self.save()
        try:
            candidate = _m_runtime.parse_json_document(raw_text, "discovery impact map")
        except _m_errors.DeliveryError as exc:
            return None, f"discovery response is not valid JSON: {exc}"
        if not isinstance(candidate, dict):
            return None, "discovery response must be a JSON object"
        return candidate, None

    def _workspace_rules_and_context(self):
        return self.rule_block_text(all_rules=True)

    def suggested_scope_from_impact(self, impact_map):
        repos = []
        change_rels = {r["repo"] for r in impact_map["repos"] if r["disposition"] == "change"}
        for row in impact_map["repos"]:
            if row["disposition"] != "change":
                continue
            entry = {"repo": row["repo"], "expected_branch": row.get("expected_branch"),
                     "base_branch": row.get("base_branch")
                     or self.contract["workspace_config"].get("default_base_branch") or "main",
                     "allowed_writes": row["allowed_writes"], "checks": row["checks"],
                     "depends_on": sorted(d for d in (row.get("depends_on") or []) if d in change_rels),
                     "notes": row["reason"]}
            for k in ("commit_title", "instruction", "publish_after", "baseline_may_fail", "document_paths",
                      "allow_public_repo"):
                if k in row:
                    entry[k] = copy.deepcopy(row[k])
            repos.append(entry)
        return {"repos": sorted(repos, key=lambda r: r["repo"]), "assumptions": []}

    def _analyst_lane_prompt(self, lane_id, share, lane_ids, spec_blocks, feedback):
        inventory_brief = [{k: e[k] for k in ("path", "branch", "head_sha", "excluded") if k in e}
                           for e in self.state["inventory"]]
        checks_brief = [{k: c[k] for k in ("id", "command", "repo", "cwd") if k in c}
                        for c in self.effective_checks()]
        ws_cfg = self.contract["workspace_config"]
        ws_brief = {k: v for k, v in ws_cfg.items() if k != "branch_required_template"}
        task_size = self.contract.get("task_size", "M")
        lo, hi = (1, 3) if task_size == "S" else (3, 7)
        blocks_single = json.dumps([{"id": b["id"], "source": b["source"], "lines": b["lines"], "text": b["text"]}
                                    for b in spec_blocks], ensure_ascii=False, separators=(",", ":"))
        prompt = (
            f"ANALYST LANE ID: {lane_id}\n"
            f"ANALYST LANE SHARE:\n{json.dumps(list(share), ensure_ascii=False)}\n"
            f"LANE COUNT: {len(lane_ids)}\n"
            f"TASK SIZE: {task_size}\n"
            f"INVENTORY REPOS JSON:\n{json.dumps([e['path'] for e in self.state['inventory']], ensure_ascii=False)}\n"
            "ROLE: Read-only discovery analyst for your lane share of repositories. You may read any repository "
            "in the workspace to trace consumers, but you own rows ONLY for repositories in ANALYST LANE SHARE.\n"
            "Return ONE JSON object with keys: summary, repos, spec_gaps, spec_item_coverage, contract_matrix, "
            "spec_block_dispositions, examples, cross_lane_notes.\n"
            "Rules for your JSON:\n"
            f"- repos: impact rows for repositories in your share only (never list a repo outside your share in repos). "
            "Each change row has disposition, reason, evidence [{path, line, symbol}] in real files, allowed_writes, "
            "expected_branch, base_branch, checks, depends_on. For checks: list declared IDs that belong to THIS "
            "repository only (never a check targeting another repo). If no declared check fits, omit checks and "
            "optionally set check_template (built-in template name) and check_params (typed values such as "
            '{"module": "app"}); never supply command/argv. The launcher builds missing checks from build files; '
            "a repository with no matching template becomes a single owner question in the same Phase 0 stop.\n"
            "- contract_matrix: rows owned by your lane; every row needs the 7 matrix keys (id, spec_ref, field_case, "
            "input_units_null, formula_guard, expected, test_spec), non-empty repos array containing ONLY repos from "
            "your share, and at least one source: blocks (or source_blocks) listing block IDs from SPEC BLOCKS JSON, "
            "or a non-empty owner_decision. Rows without a source are rejected as invented requirements. test_spec "
            "names the smallest test that proves the row and, where possible, the existing test class to extend; "
            "related rows share one parameterized test and rows with the same proof name the same test.\n"
            "- spec_block_dispositions: give a disposition for EVERY block in SPEC BLOCKS JSON with respect to "
            "your own share (every lane disposes every block): {block_id, disposition: 'matrix', row_ids: [local row "
            "ids of your lane]} or {block_id, disposition: 'question', gap_id: one of your spec_gaps ids} or "
            "{block_id, disposition: 'not_applicable', reason: non-empty reason}.\n"
            "- spec_gaps: open questions you could not settle from spec and code: {id, question, spec_ref (required: "
            "one exact block ID from SPEC BLOCKS JSON, never a section title or source path), optional options (list "
            "of strings), optional why_it_matters, optional affects_rows (row ids)}. Never put run IDs, lane IDs, gap "
            "IDs or other internal process IDs into question text, options or reasons.\n"
            f"- examples: concrete worked examples for your rows ordered by importance (most important first; "
            f"launcher selects up to {hi} total across all lanes alternating between lanes and records the "
            f"unselected rest without spending model calls on excess; target {lo}-{hi} examples overall, expected "
            "values come from the spec, never from current code). Each example: {inputs, expected, reasoning, "
            "spec_block (block ID), matrix_row (one of your local matrix row IDs)}.\n"
            "- cross_lane_notes: suspected consumers, dependencies or shared rules belonging to other lane shares.\n"
            "- Read-only: never create, edit or delete files, never run Git write commands.\n\n"
            f"TASK (verbatim):\n{self.contract['task']}\n\n"
            f"WORKSPACE ROOT: {self.workspace_root}\n\n"
            f"INVENTORY:\n{_m_runtime.prompt_json_text(inventory_brief)}\n\n"
            f"DECLARED CHECKS:\n{_m_runtime.prompt_json_text(checks_brief)}\n\n"
            f"DECLARED CHECKS JSON:\n{json.dumps(checks_brief, ensure_ascii=False, separators=(',', ':'))}\n\n"
            f"WORKSPACE CONFIG:\n{_m_runtime.prompt_json_text(ws_brief)}\n\n"
            f"RULE FILES SNAPSHOT:\n{self.rule_block_text(all_rules=True)}\n\n"
            f"VERBATIM SPEC SOURCES (authoritative):\n{self.spec_block_text()}\n\n"
            f"SPEC BLOCKS JSON:\n{blocks_single}\n\n"
            "CORRECTION / FINDINGS FOR THIS LANE:\n" + (feedback or "None.") + "\n"
        )
        return _m_secret_guard.redact_text(prompt)

    def _analyst_lane_input_digest(self, lane_id, share, generation, spec_blocks):
        return _m_files.canonical_digest({"lane_id": lane_id, "share": sorted(share), "generation": generation,
                                 "spec_version": self.state.get("spec_version", 1),
                                 "spec_blocks_sha256": _m_files.canonical_digest(spec_blocks)})

    def _prepare_analyst_lane_call(self, lane_id, share, lane_ids, spec_blocks, force_fresh_session=False,
                                  rel_dir_override=None):
        gen_map = self.state.setdefault("analyst_lane_generations", {})
        gen = gen_map.get(lane_id, 1)
        feedback = (self.state.get("analyst_lane_feedback") or {}).get(lane_id)
        feedback_text = feedback if isinstance(feedback, str) else (
            _m_runtime.prompt_json_text(feedback) if feedback is not None else None)
        prompt = self._analyst_lane_prompt(lane_id, share, lane_ids, spec_blocks, feedback_text)
        number = self.state.get("discovery_turns", 0) + 1
        rel_dir = rel_dir_override or os.path.join("discovery", f"turn-{number:04d}-{lane_id}")
        directory = os.path.join(self.state_dir, rel_dir)
        spec = self.contract["discovery"]
        cli = _m_adapters_common.role_cli(spec, "discovery")
        prev_session = None if force_fresh_session else (self.state.get("analyst_sessions") or {}).get(lane_id)
        plan = _m_read_only.prepare_read_only_call(
            spec, cli, directory, rel_dir, self.state_dir, self.workspace_root, prompt, "discovery",
            prev_session, ("analyst-agent.md", "supervised-delivery-analyst", "Read-only discovery analyst"),
            os.path.join(self.state_dir, "pi-sessions", f"analyst-{lane_id}"), 3600, self.remaining_seconds,
            compute_timeout_now=True)
        plan["lane_id"] = lane_id
        plan["input_digest"] = self._analyst_lane_input_digest(lane_id, share, gen, spec_blocks)
        return plan

    def _run_one_analyst_lane(self, plan, abort_event=None, active_processes=None):
        spec = self.contract["discovery"]
        cli = plan["cli"]
        directory = plan["directory"]

        def mark_started_no_save():
            plan["_intent"]["status"] = "started"

        progress = {}
        result_box = []
        try:
            lock_fd = self.repository_lock.stream.fileno() if self.repository_lock is not None else None
            result = _m_read_only.run_read_only_role(
                plan, spec, self.workspace_root, self.state_dir, lock_fd, mark_started_no_save,
                "stdout.json", False, "file_only", result_box, active_processes=active_processes,
                owner=self, intent=plan.get("_intent"), abort_event=abort_event)
            if abort_event is not None and abort_event.is_set():
                raise _m_errors.Interrupted("lane wave interrupted")
            session_id, raw_text, identity, failure = _m_read_only.parse_read_only_stream(
                "lane", cli, spec, self.workspace_root, directory, result, plan["pi_session_dir"],
                "stdout.json", progress)
            verified_sid = session_id if (isinstance(identity, dict)
                                          and identity.get("status") == "verified") else None
            if result.get("exit_code") != 0 or result.get("timed_out") or failure:
                return plan, result, verified_sid, raw_text, failure or f"{cli} analyst lane exit={result.get('exit_code')}"
            return plan, result, verified_sid, raw_text, None
        except Exception as exc:
            if _m_read_only._is_runner_exit(exc) or (abort_event is not None and abort_event.is_set()):
                raise
            result = locals().get("result") or (result_box[0] if result_box
                                                else {"exit_code": 1, "duration_seconds": 0})
            return plan, result, None, progress.get("raw_text"), f"{type(exc).__name__}: {exc}"

    def _reconcile_lane_intent_not_billed(self, intent, reason):
        idir = os.path.join(self.state_dir, intent["directory"])
        obs = {"observed_outcome": "not_started", "reason": reason}
        obs_text = json.dumps(obs, ensure_ascii=True, sort_keys=True)
        obs_sha = hashlib.sha256(obs_text.encode("utf-8")).hexdigest()
        os.makedirs(idir, mode=0o700, exist_ok=True)
        _m_files.atomic_write(os.path.join(idir, "reconciliation-observation.json"), obs_text)
        _m_files.atomic_json(os.path.join(idir, "reconciliation.json"),
                    {"intent_id": intent["intent_id"], "decision": "allow_retry",
                     "observation_sha256": obs_sha})
        intent["actual"] = {"availability": "not_applicable", "input_tokens": None, "output_tokens": None,
                            "total_tokens": None, "cost_usd": None}
        intent["reserved"] = {"estimated_tokens": 0, "estimated_cost_usd": None}
        intent["status"] = "reconciled"
        intent["reconciliation"] = {"decision": "allow_retry", "observed_outcome": "not_started",
                                    "observation_sha256": obs_sha, "observation": obs,
                                    "recorded_at": _m_runtime.utcnow()}
        self.update_intent_index(intent)

    def _reconcile_lane_intent_unknown(self, intent, reason, observed_outcome="ambiguous"):
        idir = os.path.join(self.state_dir, intent["directory"])
        obs = {"observed_outcome": observed_outcome, "usage_availability": "unknown", "reason": reason}
        obs_text = json.dumps(obs, ensure_ascii=True, sort_keys=True)
        obs_sha = hashlib.sha256(obs_text.encode("utf-8")).hexdigest()
        os.makedirs(idir, mode=0o700, exist_ok=True)
        _m_files.atomic_write(os.path.join(idir, "reconciliation-observation.json"), obs_text)
        _m_files.atomic_json(os.path.join(idir, "reconciliation.json"),
                    {"intent_id": intent["intent_id"], "decision": "allow_retry",
                     "observation_sha256": obs_sha})
        intent["actual"] = {"availability": "unknown", "input_tokens": None, "output_tokens": None,
                            "total_tokens": None, "cost_usd": None}
        intent["status"] = "reconciled"
        intent["reconciliation"] = {"decision": "allow_retry", "observed_outcome": observed_outcome,
                                    "usage_availability": "unknown", "observation_sha256": obs_sha,
                                    "observation": obs, "recorded_at": _m_runtime.utcnow()}
        self.update_intent_index(intent)

    def _recover_saved_analyst_lane(self, intent, lane_ids, shares, spec_blocks):
        binding = intent.get("binding") or {}
        lid = binding.get("lane")
        if lid not in shares or lid not in lane_ids or intent.get("protocol_rejected"):
            return False
        feedback = (self.state.get("analyst_lane_feedback") or {}).get(lid)
        feedback_text = feedback if isinstance(feedback, str) else (
            _m_runtime.prompt_json_text(feedback) if feedback is not None else None)
        current_prompt = self._analyst_lane_prompt(lid, shares[lid], lane_ids, spec_blocks, feedback_text)
        if binding.get("prompt_sha256") != hashlib.sha256(current_prompt.encode("utf-8")).hexdigest():
            return False
        idir = os.path.join(self.state_dir, intent["directory"])
        process_path = os.path.join(idir, "process.json")
        had_process = os.path.isfile(process_path)
        gen = (self.state.get("analyst_lane_generations") or {}).get(lid, 1)
        expected_digest = self._analyst_lane_input_digest(lid, shares[lid], gen, spec_blocks)
        if binding.get("input_digest") != expected_digest:
            return False
        stdout_sha = _m_files.optional_sha256_file(os.path.join(idir, "stdout.json"))
        stderr_sha = _m_files.optional_sha256_file(os.path.join(idir, "stderr.log"))
        if stdout_sha is None or stderr_sha is None or os.path.getsize(os.path.join(idir, "stdout.json")) == 0:
            return False
        spec = self.contract["discovery"]
        cli = _m_adapters_common.role_cli(spec, "discovery")
        rel_dir = intent["directory"]
        if had_process:
            saved = _m_files.load_json(process_path)
            if saved.get("exit_code") != 0 or saved.get("timed_out") \
                    or saved.get("stdout_sha256") != stdout_sha or saved.get("stderr_sha256") != stderr_sha:
                return False
            result = dict(saved, lane_id=lid)
        else:
            result = {"exit_code": 0, "timed_out": False, "duration_seconds": 0, "argv": intent["argv"],
                      "cwd": self.workspace_root, "stdout": rel_dir + "/stdout.json",
                      "stderr": rel_dir + "/stderr.log", "stdout_sha256": stdout_sha,
                      "stderr_sha256": stderr_sha, "lane_id": lid}
        pi_dir = os.path.join(self.state_dir, "pi-sessions", f"analyst-{lid}")
        try:
            session_id, raw_text, identity, failure = _m_read_only.parse_read_only_stream(
                "lane", cli, spec, self.workspace_root, idir, result, pi_dir, "stdout.json", {})
            if failure is not None or not session_id or not isinstance(identity, dict) \
                    or identity.get("status") != "verified":
                return False
            cand = _m_runtime.parse_json_document(raw_text, f"{lid} analyst response")
            norm = _m_phase0_lanes.validate_analyst_lane_output(
                cand, lid, shares[lid], self.workspace_root, self.state["inventory"],
                self.contract["workspace_config"], self.check_ids_list(), spec_blocks,
                internal_ids=[self.state.get("run_id")] + list(lane_ids),
                declared_checks=self.effective_checks())
        except Exception:
            return False
        _m_files.atomic_json(process_path, result)
        if intent.get("status") != "completed":
            self.complete_intent(intent, result, save=False)
        self.state.setdefault("analyst_sessions", {})[lid] = session_id
        self.state.setdefault("analyst_lanes", {})[lid] = {
            "status": "completed", "candidate": norm, "input_digest": expected_digest,
            "share": list(shares[lid]), "session_id": session_id, "turn_dir": rel_dir,
            "completed_at": _m_runtime.utcnow()}
        self.state.setdefault("analyst_lane_protocol_failures", {})[lid] = 0
        self.event("analyst_lane_saved_response_recovered", lane=lid, intent_id=intent["intent_id"])
        return True

    def _recover_crashed_lane_wave_intents(self, lane_ids, shares, spec_blocks):
        recovered = False
        fresh_lane_ids = set()
        retry_of_by_lane = {}
        provider_wait_by_lane = {}
        for intent in list(self.state.get("intents", [])):
            if intent.get("kind") != "discovery" or intent.get("status") not in (
                    "intended", "started", "reconciliation_required"):
                continue
            if intent.get("provider_waiting") and (intent.get("binding") or {}).get("lane"):
                provider_wait_by_lane[(intent.get("binding") or {}).get("lane")] = intent
                continue
            binding = intent.get("binding") or {}
            if not binding.get("lane") or binding.get("wave") is None:
                continue
            lid = binding["lane"]
            if self.policy("read_only_auto_repeat"):
                if self._recover_saved_analyst_lane(intent, lane_ids, shares, spec_blocks):
                    recovered = True
                    continue
                if intent.get("automatic_repeat"):
                    self.stop_for_interrupted_read_only()
                fresh_lane_ids.add(lid)
                retry_of_by_lane[lid] = intent["intent_id"]
            started_marker = os.path.join(self.state_dir, intent["directory"], "started")
            if intent.get("status") == "started" or os.path.isfile(started_marker):
                self._reconcile_lane_intent_unknown(
                    intent, "launcher exited during analyst lane wave after lane call started; outcome and usage unknown")
            else:
                self._reconcile_lane_intent_not_billed(
                    intent, "launcher exited during analyst lane wave before lane call started")
            recovered = True
        if self.policy("read_only_auto_repeat"):
            cached_now = self.state.get("analyst_lanes") or {}
            for intent in list(self.state.get("intents", [])):
                if intent.get("kind") != "discovery" or intent.get("status") != "completed":
                    continue
                lid = (intent.get("binding") or {}).get("lane")
                if not lid or lid in fresh_lane_ids or lid not in lane_ids:
                    continue
                gen = (self.state.get("analyst_lane_generations") or {}).get(lid, 1)
                expected_digest = self._analyst_lane_input_digest(lid, shares[lid], gen, spec_blocks)
                entry = cached_now.get(lid)
                if entry and entry.get("status") == "completed" and entry.get("input_digest") == expected_digest:
                    continue
                if self._recover_saved_analyst_lane(intent, lane_ids, shares, spec_blocks):
                    recovered = True
            intents = self.state.get("intents", [])
            gen_map = self.state.get("analyst_lane_generations") or {}
            for lid in lane_ids:
                if lid in fresh_lane_ids:
                    continue
                expected_digest = self._analyst_lane_input_digest(
                    lid, shares[lid], gen_map.get(lid, 1), spec_blocks)
                children = {i.get("automatic_repeat", {}).get("of_intent_id")
                            for i in intents if isinstance(i.get("automatic_repeat"), dict)}
                gap_candidates = []
                for item in intents:
                    rec = item.get("reconciliation") or {}
                    auto_closed = item.get("status") == "superseded" or (
                        item.get("status") == "reconciled" and rec.get("decision") == "allow_retry"
                        and rec.get("usage_availability") == "unknown"
                        and rec.get("observed_outcome") != "not_started")
                    if not auto_closed or item.get("automatic_repeat") or item["intent_id"] in children:
                        continue
                    b = item.get("binding") or {}
                    if item.get("kind") == "discovery" and b.get("lane") == lid and b.get("input_digest") == expected_digest:
                        gap_candidates.append(item)
                gap = max(gap_candidates, key=lambda i: i["intent_id"]) if gap_candidates else None
                if gap is not None:
                    fresh_lane_ids.add(lid)
                    retry_of_by_lane[lid] = gap["intent_id"]
        if recovered:
            self.save()
        return fresh_lane_ids, retry_of_by_lane, provider_wait_by_lane

    def run_analyst_lanes_wave(self, lane_ids, shares, spec_blocks):
        fresh_lane_ids, retry_of_by_lane, provider_wait_by_lane = self._recover_crashed_lane_wave_intents(
            lane_ids, shares, spec_blocks)
        cached = self.state.setdefault("analyst_lanes", {})
        to_run = []
        skipped = []
        for lid in lane_ids:
            entry = cached.get(lid)
            gen = (self.state.get("analyst_lane_generations") or {}).get(lid, 1)
            expected_digest = self._analyst_lane_input_digest(lid, shares[lid], gen, spec_blocks)
            if entry and entry.get("status") == "completed" and entry.get("input_digest") == expected_digest:
                skipped.append(lid)
            else:
                to_run.append(lid)
        self.state["analyst_lanes_last_skipped"] = skipped
        lane_errors = {}
        if not to_run:
            return lane_errors

        before = self._workspace_guard_snapshot(strict_all=True)
        self.begin_read_only("analyst", before)
        plans = []
        wave_id = self.state.get("discovery_turns", 0) + 1
        pool = None
        aborted = False
        abort_event = threading.Event()
        active_processes = []
        try:
            for lid in to_run:
                resume_lane_intent = provider_wait_by_lane.get(lid)
                plan = self._prepare_analyst_lane_call(lid, shares[lid], lane_ids, spec_blocks,
                                                      force_fresh_session=lid in fresh_lane_ids)
                if resume_lane_intent is not None:
                    plan = self._prepare_analyst_lane_call(
                        lid, shares[lid], lane_ids, spec_blocks,
                        rel_dir_override=resume_lane_intent["directory"])
                    plan["_intent"] = resume_lane_intent
                else:
                    intent = self.admit_call("discovery", "", plan["directory"], plan["argv"],
                                             {"lane": lid, "wave": wave_id,
                                              "prompt_sha256": plan["prompt_sha256"],
                                              "input_digest": plan["input_digest"]},
                                             automatic_repeat_of=retry_of_by_lane.get(lid))
                    plan["_intent"] = intent
                plans.append(plan)
            self.state["status"] = "running"
            self.save()
            pool = concurrent.futures.ThreadPoolExecutor(max_workers=len(plans))
            futures = [pool.submit(self._run_one_analyst_lane, p, abort_event, active_processes) for p in plans]
            for future in concurrent.futures.as_completed(futures):
                if abort_event.is_set():
                    break
                plan, result, session_id, raw_text, run_error = future.result()
                if abort_event.is_set():
                    break
                lid = plan["lane_id"]
                directory = plan["directory"]
                result["stdout_sha256"] = _m_files.optional_sha256_file(os.path.join(directory, "stdout.json"))
                result["stderr_sha256"] = _m_files.optional_sha256_file(os.path.join(directory, "stderr.log"))
                result["lane_id"] = lid
                result["argv"] = plan["argv"]
                result["cwd"] = self.workspace_root
                result.setdefault("stdout", plan["rel_dir"] + "/stdout.json")
                result.setdefault("stderr", plan["rel_dir"] + "/stderr.log")
                intent = plan["_intent"]
                _m_files.atomic_json(os.path.join(directory, "process.json"), result)
                error = run_error
                if (error is not None or result.get("exit_code") != 0) \
                        and self.usage_reconciled(intent, result).get("availability") == "unknown":
                    self._reconcile_lane_intent_unknown(
                        intent, f"lane CLI failed without settled usage data: {str(error)[:200]}",
                        observed_outcome="failed")
                else:
                    self.complete_intent(intent, result, save=False)
                cand = None
                norm = None
                if error is None:
                    try:
                        cand = _m_runtime.parse_json_document(raw_text or "", f"{lid} analyst response")
                    except _m_errors.DeliveryError as exc:
                        error = f"{lid} response is not valid JSON: {exc}"
                    if error is None:
                        try:
                            norm = _m_phase0_lanes.validate_analyst_lane_output(
                                cand, lid, shares[lid], self.workspace_root, self.state["inventory"],
                                self.contract["workspace_config"], self.check_ids_list(), spec_blocks,
                                internal_ids=[self.state.get("run_id")] + list(lane_ids),
                                declared_checks=self.effective_checks())
                        except _m_errors.ContractError as exc:
                            error = str(exc)
                if error is not None:
                    lane_errors[lid] = error
                    intent["protocol_rejected"] = True
                    failures = self.state.setdefault("analyst_lane_protocol_failures", {})
                    failures[lid] = int(failures.get(lid) or 0) + 1
                    prev_raw = (raw_text or "")[:40000]
                    if prev_raw:
                        self.state.setdefault("analyst_lane_last_output", {})[lid] = prev_raw
                    else:
                        prev_raw = (self.state.get("analyst_lane_last_output") or {}).get(lid, "")
                    same_session = bool(session_id) and (
                        not plan.get("prev_session") or plan.get("cli") == "codex"
                        or session_id == plan.get("prev_session"))
                    sessions_map = self.state.setdefault("analyst_sessions", {})
                    if same_session:
                        sessions_map[lid] = session_id
                        feedback_text = (
                            f"Previous output from your lane {lid} failed launcher validation. "
                            f"All validation errors are listed below:\n{error}\n"
                            "Fix ALL listed errors in one pass and return the complete corrected lane JSON "
                            "object obeying your lane share and schema. Your verified session is resumed.")
                    else:
                        sessions_map.pop(lid, None)
                        feedback_text = (
                            f"Previous session for lane {lid} could not be resumed; a fresh session is started. "
                            f"Previous lane output is included below because your new session cannot see it:\n"
                            f"{prev_raw}\nAll launcher validation errors:\n{error}\n"
                            "Return a complete corrected lane JSON object fixing all listed errors.")
                    self.state.setdefault("analyst_lane_feedback", {})[lid] = feedback_text
                    self.save()
                    self.event("analyst_lane_rejected", lane=lid, reason=error[:1000])
                else:
                    self.state.setdefault("analyst_sessions", {})[lid] = session_id
                    self.state.get("analyst_lane_feedback", {}).pop(lid, None)
                    self.state["analyst_lanes"][lid] = {
                        "status": "completed", "candidate": norm, "input_digest": plan["input_digest"],
                        "share": list(shares[lid]), "session_id": session_id, "turn_dir": plan["rel_dir"],
                        "completed_at": _m_runtime.utcnow()}
                    self.state.setdefault("analyst_lane_protocol_failures", {})[lid] = 0
                    self.save()
            if not abort_event.is_set():
                self.guard_unchanged(before, "analyst")
        except BaseException as exc:
            if _m_read_only._is_runner_exit(exc):
                aborted = True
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
            if not aborted:
                self.end_read_only()
        return lane_errors

    def _baseline_check_reusable(self, prev, check, cwd, head_shas, cur_hashes, force_rerun_red=False):
        if not self.policy("preapproval_baseline") or not isinstance(prev, dict):
            return False
        if prev.get("exit_code") != 0:
            return False
        if prev.get("argv") != check["command"] or prev.get("cwd") != cwd \
                or prev.get("env") != check.get("env") or prev.get("head_shas") != head_shas:
            return False
        if (prev.get("repo_tree_hashes") or {}) != cur_hashes:
            return False
        for key, name in (("stdout_sha256", prev.get("stdout")), ("stderr_sha256", prev.get("stderr"))):
            if isinstance(prev.get(key), str) and isinstance(name, str):
                if _m_files.optional_sha256_file(os.path.join(self.state_dir, name)) != prev.get(key):
                    return False
        return True

    def _baseline_red_items(self, red_results):
        return [{"id": r["id"], "command": r["argv"], "exit_code": r["exit_code"],
                 "stdout_tail": r.get("stdout_tail", ""), "stderr_tail": r.get("stderr_tail", "")}
                for r in red_results if isinstance(r, dict)]

    def run_baseline_checks(self, scope_rows=None, preapproval=False, force_rerun_red=False):
        scope_rows = scope_rows if scope_rows is not None else (self.state.get("scope") or {}).get("repos") or []
        self._prospective_scope_rows = scope_rows
        selected = {c["id"]: c for c in self.effective_checks()}
        check_ids = []
        may_fail = set()
        for row in scope_rows:
            for cid in row.get("checks") or []:
                if cid not in check_ids:
                    check_ids.append(cid)
            for cid in row.get("baseline_may_fail") or []:
                may_fail.add(cid)
        head_shas = {row["repo"]: _m_gitrepo.repo_head_commit(
            os.path.realpath(os.path.join(self.workspace_root, row["repo"]))) for row in scope_rows}
        results = dict(self.state.get("baseline_checks") or {})
        check_home = os.path.join(self.state_dir, "check-home")
        os.makedirs(check_home, mode=0o700, exist_ok=True)
        for cid in check_ids:
            if cid not in selected:
                raise _m_errors.ContractError(f"approved scope references unknown check id: {cid}")
            check = selected[cid]
            cwd = self.check_workdir(check)
            before_hashes = self.repo_tree_hashes_map()
            if self._baseline_check_reusable(results.get(cid), check, cwd, head_shas, before_hashes,
                                             force_rerun_red=force_rerun_red):
                results[cid] = dict(results[cid], baseline_may_fail=cid in may_fail, reused=True)
                self.state["baseline_checks"] = results
                self.save()
                continue
            invocation = int(self.state.get("check_invocations") or 0) + 1
            directory = os.path.join(self.state_dir, "baseline-checks", f"{cid}-turn-{invocation:04d}")
            os.makedirs(directory, mode=0o700, exist_ok=True)
            binding = {"baseline": True, "check": cid, "cwd": cwd, "before_repo_tree_hashes": before_hashes,
                       "scope_version": self.state.get("scope_version")}
            intent = self.admit_call("check", cid, directory, check["command"], binding,
                                     external=check.get("external_call", True))

            def mark_started_no_save():
                intent["status"] = "started"

            result = _m_process.run_process(check["command"], cwd, os.path.join(directory, "stdout.log"),
                                 os.path.join(directory, "stderr.log"),
                                 min(check.get("timeout_seconds", 300), self.remaining_seconds()),
                                 lock_fd=self.repository_lock.stream.fileno()
                                 if self.repository_lock is not None else None,
                                 on_start=mark_started_no_save,
                                 start_marker=os.path.join(directory, "started"), home=check_home,
                                 extra_env=check.get("env"))
            self.guard_git()
            self.guard_secret_files(f"baseline check {cid}")
            after_hashes = self.repo_tree_hashes_map()
            rel_dir = _m_files.relative_path(directory, self.state_dir)
            result.update({"id": cid, "argv": check["command"], "cwd": cwd,
                           "stdout": rel_dir + "/stdout.log", "stderr": rel_dir + "/stderr.log",
                           "before_repo_tree_hashes": before_hashes, "repo_tree_hashes": after_hashes,
                           "tree_sha256": hashlib.sha256(_m_runtime.json_text(after_hashes).encode("utf-8")).hexdigest(),
                           "baseline_may_fail": cid in may_fail, "head_shas": head_shas,
                           "env": copy.deepcopy(check.get("env")), "reused": False, "at": _m_runtime.utcnow()})
            result["stdout_sha256"] = _m_files.optional_sha256_file(os.path.join(directory, "stdout.log"))
            result["stderr_sha256"] = _m_files.optional_sha256_file(os.path.join(directory, "stderr.log"))
            with open(os.path.join(directory, "stdout.log"), "rb") as stream:
                out_tail = stream.read()[-4000:].decode("utf-8", errors="replace")[-2000:]
            with open(os.path.join(directory, "stderr.log"), "rb") as stream:
                err_tail = stream.read()[-4000:].decode("utf-8", errors="replace")[-2000:]
            result["stdout_tail"] = _m_secret_guard.redact_text(out_tail)
            result["stderr_tail"] = _m_secret_guard.redact_text(err_tail)
            if intent.get("paid"):
                result["usage"] = _m_usage.external_check_usage(os.path.join(directory, "stdout.log"))
            result["delegation_metrics"] = {"model_calls": 0, "tool_calls": 0,
                                             "duration_seconds": result.get("duration_seconds"),
                                             "reconciliation": "not_applicable"}
            _m_files.atomic_json(os.path.join(directory, "process.json"), result)
            self.complete_intent(intent, result, save=False)
            results[cid] = result
            self.state["baseline_checks"] = results
            self.save()
        red = [results[cid] for cid in check_ids if results.get(cid, {}).get("exit_code") != 0 and cid not in may_fail]
        if preapproval:
            summary = {"check_ids": list(check_ids), "green_count": sum(
                1 for cid in check_ids if results.get(cid, {}).get("exit_code") == 0),
                "red": self._baseline_red_items(red)}
            self.state["baseline_checks_done"] = True
            self.save()
            self.event("baseline_checks_preapproval_done", checks=len(check_ids), red=len(summary["red"]))
            return summary
        if red:
            action = {"kind": "baseline_checks_red",
                      "checks": self._baseline_red_items(red),
                      "baseline_results": {cid: {"exit_code": results[cid]["exit_code"]} for cid in check_ids},
                      "message": "Baseline checks failed on the unchanged tree before any executor call. "
                                 "Fix the environment and run again, or re-approve scope with baseline_may_fail "
                                 "on the repo row for expected failures."}
            self.state["baseline_red_action"] = action
            self.save()
            return self._handle_baseline_red_action(action)
        self.state["baseline_checks_done"] = True
        if self.policy("independent_blockers") and self.state.get("open_blockers"):
            self.state["open_blockers"] = [b for b in self.state["open_blockers"]
                                           if b.get("kind") != "baseline_checks_red"]
        self.save()
        self.event("baseline_checks_green", checks=check_ids)
        return None

    def _handle_baseline_red_action(self, action):
        if self.policy("independent_blockers"):
            scope_rows = (self.state.get("scope") or {}).get("repos") or []
            selected = {c["id"]: c for c in self.effective_checks()}
            seeds = []
            for item in action.get("checks") or []:
                cid = item["id"]
                check = selected.get(cid) or {}
                repo_ref = check.get("repo")
                rel = _m_runtime.resolve_repo_name(repo_ref, self.state.get("inventory") or []) \
                    if repo_ref and repo_ref not in ("<workspace>", ".") else None
                cand = [rel] if rel else [r["repo"] for r in scope_rows if cid in (r.get("checks") or [])]
                for r in (cand or [r["repo"] for r in scope_rows]):
                    if r not in seeds:
                        seeds.append(r)
            blocked_repos = _m_scope.blocker_dependent_repos(scope_rows, seeds)
            item = {"key": "baseline_checks_red", "kind": "baseline_checks_red",
                    "checks": action.get("checks") or [], "baseline_results": action.get("baseline_results") or {},
                    "affected_repos": sorted(seeds), "blocked_repos": blocked_repos,
                    "command": _m_runtime.launcher_command(["run", self.contract_path, "--state-dir", self.state_dir]),
                    "detail": action.get("message")}
            self._upsert_open_blocker(item)
            self.state["status"] = "running"
            self.save()
            self.event("baseline_checks_red_blocker", checks=[c["id"] for c in action.get("checks") or []])
            if self._unblocked_pending_repos():
                return None
            return self._present_open_blockers_stop()
        self.state.update({"status": "awaiting_owner", "phase": "awaiting_owner", "pending_owner_action": action})
        self.save()
        self.event("baseline_checks_red", checks=[c["id"] for c in action.get("checks") or []])
        return 5
