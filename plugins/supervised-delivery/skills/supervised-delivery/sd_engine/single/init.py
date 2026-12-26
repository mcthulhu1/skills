"""Delivery mixin for initialization, role homes and contract setup."""

import copy
import datetime
import hashlib
import json
import os
import shutil
import threading
import time
import uuid

from sd_engine.adapters import common as _m_adapters_common
from sd_engine.adapters import kimi as _m_adapters_kimi
from sd_engine import contract as _m_contract
from sd_engine import errors as _m_errors
from sd_engine import files as _m_files
from sd_engine import gitrepo as _m_gitrepo
from sd_engine import history as _m_history
from sd_engine import runtime as _m_runtime
from sd_engine import secret_guard as _m_secret_guard
from sd_engine import snapshots as _m_snapshots
from sd_engine import sources as _m_sources
from sd_engine import usage as _m_usage
from sd_engine import operator_profile as sd_operator_profile
from sd_engine import publication_boundary as sd_publication_boundary



_STATE_LOCK_CREATE_GUARD = threading.Lock()


def _state_lock_for(owner):
    lock = getattr(owner, "_state_lock", None)
    if lock is None:
        with _STATE_LOCK_CREATE_GUARD:
            lock = getattr(owner, "_state_lock", None)
            if lock is None:
                lock = threading.RLock()
                owner._state_lock = lock
    return lock


class SingleInitMixin:
    def __init__(self, contract_path, state_dir, confirmed_sha256=None):
        self._state_lock = threading.RLock()
        self.contract_path = os.path.realpath(os.path.abspath(contract_path))
        self.confirmed_sha256 = confirmed_sha256
        short_secrets = sorted(key for key, value in os.environ.items()
                               if _m_secret_guard.SECRET_KEY.search(key) and 0 < len(value) < 4)
        if short_secrets:
            raise _m_errors.ContractError("unset short secret-looking environment values before running; affected variable names: "
                                + ", ".join(short_secrets))
        try:
            with open(self.contract_path, "rb") as stream:
                self.contract_bytes = stream.read()
            source = json.loads(self.contract_bytes.decode("utf-8"))
        except (OSError, UnicodeDecodeError, json.JSONDecodeError) as exc:
            raise _m_errors.ContractError(f"cannot read a valid JSON contract: {self.contract_path}") from exc
        self.contract_sha256 = hashlib.sha256(self.contract_bytes).hexdigest()
        requested_wall = source.get("budgets", {}).get("wall_seconds", 14400) if isinstance(source, dict) else 14400
        if type(requested_wall) is not int or requested_wall <= 0:
            requested_wall = 14400
        _m_runtime.WALL_DEADLINE = time.monotonic() + requested_wall
        resolved_state_dir = os.path.realpath(os.path.abspath(os.path.expanduser(state_dir)))
        floor = None if not os.path.exists(os.path.join(resolved_state_dir, "state.json")) else False
        contract_base_dir = os.path.dirname(self.contract_path)
        saved_state_file = os.path.join(resolved_state_dir, "state.json")
        if os.path.isfile(saved_state_file):
            saved_orig = _m_files.load_json(saved_state_file).get("contract_path")
            if isinstance(saved_orig, str) and os.path.isabs(saved_orig):
                contract_base_dir = os.path.dirname(os.path.realpath(saved_orig))
        _m_contract._load_operator_profile_checked()
        self.contract = _m_contract.validate_contract(source, contract_base_dir, enforce_reviewer_floor=floor)
        self.source_repository = self.contract["repository"]
        self.state_dir = resolved_state_dir
        if _m_files.same_or_inside(self.state_dir, self.source_repository):
            raise _m_errors.ContractError("state directory must be outside the target repository")
        try:
            sd_publication_boundary.ensure_outside_git_worktree(self.state_dir)
        except ValueError as exc:
            raise _m_errors.ContractError(str(exc)) from exc
        if os.path.isdir(self.state_dir) and not os.path.exists(os.path.join(self.state_dir, "state.json")):
            existing = set(os.listdir(self.state_dir)) - _m_sources.allowed_initial_state_names(self.contract)
            if existing:
                raise _m_errors.ContractError("a new run needs an empty dedicated state directory")
        os.makedirs(self.state_dir, mode=0o700, exist_ok=True)
        os.chmod(self.state_dir, 0o700)
        if os.stat(self.state_dir).st_dev != os.stat(self.source_repository).st_dev:
            raise _m_errors.ContractError("state directory and source repository must be on the same filesystem for safe apply recovery")
        self.repository = os.path.join(self.state_dir, "workspace")
        if os.path.islink(self.repository):
            raise _m_errors.ContractError("workspace must not be a symlink")
        self.state_path = os.path.join(self.state_dir, "state.json")
        self.events_path = os.path.join(self.state_dir, "events.jsonl")
        self.baseline_path = os.path.join(self.state_dir, "baseline.json")
        self.state = None
        self.baseline = None
        self.run_lock = None
        self.repository_lock = None
        specs = [self.contract["controller"], self.contract["executor"]] + self.contract["reviewers"] \
            + ([self.contract["architect"]] if self.contract.get("architect") else [])
        _m_adapters_common.validate_home_boundaries([spec["home"] for spec in specs], self.source_repository, self.state_dir)

    def prepare_homes(self):
        dh = _m_adapters_common.default_cli_home_problems(self.contract)
        if dh:
            raise _m_errors.ContractError("\n".join(dh))
        specs = [self.contract["controller"], self.contract["executor"]] + self.contract["reviewers"] \
            + ([self.contract["architect"]] if self.contract.get("architect") else [])
        labels = ["controller", "executor"] + [f"reviewer {reviewer['id']}" for reviewer in self.contract["reviewers"]] \
            + (["architect"] if self.contract.get("architect") else [])
        if _m_runtime.offline_fake_enabled():
            for spec in specs:
                os.makedirs(spec["home"], mode=0o700, exist_ok=True)
        _m_adapters_common.validate_distinct_homes([spec["home"] for spec, label in zip(specs, labels)
                                 if _m_adapters_common.role_cli(spec, label) != "pi"])
        for spec, label in zip(specs, labels):
            home = spec["home"]
            if not os.path.isdir(home) or os.path.islink(home):
                raise _m_errors.ContractError(f"isolated CLI home is missing or is a symlink: {home}")
            mode = os.stat(home, follow_symlinks=False).st_mode & 0o777
            if mode != 0o700:
                raise _m_errors.ContractError(f"isolated CLI home must have mode 0700: {home}")
            if not _m_runtime.offline_fake_enabled() and not os.listdir(home):
                raise _m_errors.ContractError(f"real CLI home must contain owner-prepared native authentication/configuration: {home}")
        for spec, label in zip(specs, labels):
            if _m_adapters_common.role_cli(spec, label) == "kimi":
                config = os.path.join(spec["home"], "config.toml")
                if os.path.isfile(config) and not os.path.islink(config):
                    with open(config, encoding="utf-8") as stream:
                        text = stream.read()
                    cleaned = _m_adapters_kimi.strip_kimi_hooks(text)
                    if cleaned != text:
                        _m_adapters_kimi.write_kimi_config_atomic(config, cleaned)
        if not _m_runtime.offline_fake_enabled():
            for spec, label in zip(specs, labels):
                if _m_adapters_common.role_cli(spec, label) == "kimi" and spec.get("service_type") is not None:
                    _m_adapters_kimi.verify_kimi_service(spec)

    def policy(self, name):
        state = getattr(self, "state", None)
        policies = state.get("policies") if isinstance(state, dict) else None
        if isinstance(policies, dict) and name in policies:
            return policies[name]
        contract = getattr(self, "contract", None) or {}
        legacy = {"verdict_format": 1, "review_policy": "every_stage",
                  "executor_check_policy": contract.get("executor_check_policy", "launcher_only"),
                  "controller_review_policy": "llm_evaluate"}
        return legacy.get(name, False)

    def role_contract(self, kind):
        keys = ("schema_version", "task", "definition_of_done", "allowed_writes",
                "allowed_actions", "forbidden_actions", "deterministic_review", "declared_evidence_gaps")
        contract = {key: copy.deepcopy(self.contract[key]) for key in keys}
        contract["repository"] = self.repository
        contract["note"] = "This is the isolated worktree copy. Never access or modify the original repository path."
        if kind == "controller":
            contract["budgets"] = copy.deepcopy(self.contract["budgets"])
            contract["max_parallel_executors"] = self.contract.get("max_parallel_executors", 2)
            contract["task_size"] = self.contract.get("task_size", "M")
            contract["executor_check_policy"] = self.policy("executor_check_policy")
            contract["reviewers"] = [{"id": item["id"], "requirements": item["requirements"],
                                      "required": item.get("required", True)}
                                     for item in self.contract["reviewers"]]
            contract["authorized_external_actions"] = copy.deepcopy(self.contract["authorized_external_actions"])
        elif kind == "executor":
            contract["executor_check_policy"] = self.policy("executor_check_policy")
            contract["executor_context"] = copy.deepcopy(self.contract["executor_context"])
            contract["workspace_copy_ignored"] = copy.deepcopy(self.contract.get("workspace_copy_ignored") or [])
            contract["authorized_external_actions"] = [_m_adapters_common.role_action("executor", "", self.contract["executor"])]
        elif kind == "reviewer":
            contract["review_context"] = copy.deepcopy(self.contract["review_context"])
            contract["authorized_external_actions"] = []
        else:
            raise _m_errors.DeliveryError(f"unsupported role contract projection: {kind}")
        if int(self.policy("verdict_format")) == 2:
            state = getattr(self, "state", None) or {}
            contract["review_policy"] = self.policy("review_policy")
            contract["contract_matrix"] = copy.deepcopy(state.get("contract_matrix") or [])
            contract["spec_sources"] = copy.deepcopy(state.get("spec_sources") or [])
        return contract

    def lessons_snapshot(self):
        tags = list(self.contract.get("tags") or [])
        stack = _m_history.detect_stack_tag(self.source_repository)
        if stack != "generic" and stack not in tags:
            tags.append(stack)
        repo_name = os.path.basename(os.path.normpath(self.source_repository))
        return _m_history.lessons_for_prompt(tags=tags, repo=repo_name)

    def executor_context_text(self, checkpoint=None):
        context = self.contract["executor_context"]
        state = getattr(self, "state", None) or {}
        sections = []
        if context["paths"]:
            sections.extend(["The owner declared the following bounded local sources. Use them before exploratory reads.",
                             "For plan-only work, do not inspect implementation files outside this list and the allowed writes "
                             "unless the task explicitly requires it. This is prompt guidance, not an OS read boundary."])
        total = 0
        for path in context["paths"]:
            absolute = os.path.realpath(os.path.join(self.repository, path))
            _m_files.ensure_inside(absolute, self.repository, "executor context path")
            if os.path.islink(absolute) or not os.path.isfile(absolute):
                raise _m_errors.DeliveryError(f"executor context is no longer a regular file: {path}")
            size = os.path.getsize(absolute)
            if size > context["max_file_bytes"] or total + size > context["max_total_bytes"]:
                raise _m_errors.DeliveryError(f"executor context exceeds its confirmed byte limit: {path}")
            with open(absolute, "rb") as stream:
                data = stream.read()
            try:
                text = data.decode("utf-8")
            except UnicodeDecodeError as exc:
                raise _m_errors.DeliveryError(f"executor context is not UTF-8 text: {path}") from exc
            total += size
            sections.append(f"--- BEGIN {path} ({size} bytes) ---\n{text}\n--- END {path} ---")
        active_checkpoint = checkpoint
        if active_checkpoint is None and state.get("checkpoints"):
            active_checkpoint = state["checkpoints"][-1]
        selected_ids = []
        for item in ((active_checkpoint or {}).get("matrix_rows") or []):
            if item not in selected_ids:
                selected_ids.append(item)
        matrix = state.get("contract_matrix") or []
        rows_by_id = {row["id"]: row for row in matrix if isinstance(row, dict) and "id" in row}
        selected_rows = [copy.deepcopy(rows_by_id[row_id]) for row_id in selected_ids if row_id in rows_by_id]
        spec_sources = state.get("spec_sources") or []
        if spec_sources:
            sections.append("Verbatim owner specification sources (hash-verified at run start):")
            for source in spec_sources:
                sections.append(f"--- BEGIN SPEC {source['path']} sha256={source['sha256']} ---\n"
                                f"{source['content']}\n--- END SPEC {source['path']} ---")
        if selected_rows:
            sections.append("Contract matrix rows assigned to this checkpoint (JSON):\n" + _m_runtime.prompt_json_text(selected_rows))
        if not sections:
            return "No preloaded executor context is declared."
        return "\n\n".join(sections)

    def write_diagnostic(self, kind, details):
        directory = os.path.join(self.state_dir, "diagnostics")
        os.makedirs(directory, mode=0o700, exist_ok=True)
        execution_id = f"{self.state['run_id']}-{self.state['next_intent_id']}"
        record = {"execution_id": execution_id, "kind": kind, "details": _m_secret_guard.redact_value(details),
                  "at": _m_runtime.utcnow(), "revision": None}
        path = os.path.join(directory, execution_id + ".json")
        _m_files.atomic_write_noreplace(path, _m_runtime.json_text(record))
        return _m_files.relative_path(path, self.state_dir)

    def event(self, kind, **details):
        _m_files.append_json(self.events_path, {"time": _m_runtime.utcnow(), "run_id": self.state["run_id"], "kind": kind, **details})

    def report(self):
        state = self.state
        lines = ["# Supervised delivery", "", f"- Status: **{state['status']}**",
                 f"- Task: {self.contract['task']}", f"- Repository: `{self.source_repository}`",
                 f"- Isolated workspace: `{self.repository}`",
                 f"- Run ID: `{state['run_id']}`", f"- Controller session: `{state['controller_session_id'] or '-'}`",
                 f"- Controller sessions: {', '.join(state.get('controller_session_ids', [])) or '-'}",
                 f"- Executor session: `{state['executor_session_id'] or '-'}`",
                 f"- Controller turns: {state['controller_turns']}/{self.contract['budgets']['controller_turns']}",
                 f"- Executor turns: {state['executor_turns']}/{self.contract['budgets']['executor_turns']}",
                 f"- Reviewer calls: {state['reviewer_calls']}/{self.contract['budgets']['reviewer_calls']}",
                 f"- Check invocations: {state['check_invocations']}/{self.contract['budgets']['check_invocations']}",
                 f"- Durable intents: {len(state.get('intents', []))}",
                 f"- Unresolved intents: {sum(item['status'] in ('intended', 'started', 'reconciliation_required') for item in state.get('intents', []))}", ""]
        summary = _m_usage.usage_summary(state)
        totals = summary["actual_totals"]
        lines.extend(["## Usage", "", "Raw provider tokens; cached input is included in input and total tokens.", "",
                      f"- Actual total: {totals['total_tokens']}",
                      f"- Input: {totals['input_tokens']}; cached: {totals['cached_input_tokens']}; "
                      f"uncached: {totals['uncached_input_tokens']}; output: {totals['output_tokens']}",
                      f"- Paid intents with unknown actual total: {summary['unknown_actual_intents']}",
                      f"- Model calls: {totals['model_calls']}; tool calls: {totals['tool_calls']}"])
        if summary["reconciliation_mismatches"]:
            lines.append(f"- Usage reconciliation mismatches: {summary['reconciliation_mismatches']}")
        for item in summary["intents"]:
            actual = item["actual"].get("total_tokens")
            estimated = (item["estimated"] or {}).get("estimated_tokens")
            metrics = item.get("delegation_metrics") or {}
            calls = f"; model_calls={metrics['model_calls']}; tool_calls={metrics['tool_calls']}" if metrics else ""
            lines.append(f"- Intent {item['intent_id']} {item['kind']} {item['name']}: "
                         f"estimated={estimated}; actual={actual}; status={item['status']}{calls}")
        summary_doc = _m_history.session_summary(state, self.contract.get("task"), contract=self.contract)
        by_role = summary_doc["tokens"]["by_role"]
        if by_role:
            lines.extend(["", "## Session summary (tokens by role and executor)", "",
                          "Launcher-paid role intents only; outer operator session tokens are measured separately.", "",
                          "| Role | Total tokens | Input | Cached input | Output | Paid intents | Unknown actual |",
                          "|---|---:|---:|---:|---:|---:|---:|"])
            for role_key, bucket in sorted(by_role.items()):
                lines.append(f"| `{role_key}` | {bucket['total_tokens']} | {bucket['input_tokens']} | "
                             f"{bucket['cached_input_tokens']} | {bucket['output_tokens']} | "
                             f"{bucket['intents']} | {bucket['unknown_actual']} |")
            by_executor = summary_doc["tokens"]["by_executor"]
            if by_executor:
                lines.extend(["", "| Executor group | Total tokens | Input | Output | Paid intents | Unknown actual |",
                              "|---|---:|---:|---:|---:|---:|"])
                for exec_key, bucket in sorted(by_executor.items()):
                    lines.append(f"| `{exec_key}` | {bucket['total_tokens']} | {bucket['input_tokens']} | "
                                 f"{bucket['output_tokens']} | {bucket['intents']} | {bucket['unknown_actual']} |")
        quality = summary_doc["quality"]
        if by_role or summary_doc.get("reviewers"):
            lines.extend(["", f"- Attempts: accepted={quality['accepted_attempts']}, "
                          f"rejected={quality['rejected_attempts']}, "
                          f"attempt_rejection_rate={quality['attempt_rejection_rate']}, "
                          f"first_pass_accept_rate={quality.get('first_pass_accept_rate')}"])
        if summary_doc.get("reviewers"):
            lines.extend(["", "### Reviewer findings", "",
                          "`found` counts every finding in valid verdicts; `new` excludes re-reported `prior_open` items. "
                          "P2 findings are auto-demoted to notes (counted in notes, not blocking findings). "
                          "Findings come from hash-verified evidence of decided attempts only.", "",
                          "| Reviewer | Model | Command | Effort | Pass | Reject | needs_evidence | Invalid | P0 found | P1 found | P0 new | P1 new | Prior-open repeats | Notes | Total tokens |",
                          "|---|---|---|---|---:|---:|---:|---:|---:|---:|---:|---:|---:|---:|---:|"])
            for reviewer_id in sorted(summary_doc["reviewers"]):
                entry = summary_doc["reviewers"][reviewer_id]
                verdicts = entry["verdicts"]
                fbs = entry["findings_by_severity"]
                nbs = entry["new_findings_by_severity"]
                command_text = " ".join(entry.get("command") or []) or "-"
                tokens_text = str(entry["total_tokens"]) if entry["total_tokens"] is not None else "-"
                lines.append(f"| `{reviewer_id}` | `{entry.get('model') or '-'}` | `{command_text}` | {entry.get('effort') or '-'} | "
                             f"{verdicts['pass']} | {verdicts['reject']} | {verdicts['needs_evidence']} | {verdicts['invalid']} | "
                             f"{fbs.get('P0', 0)} | {fbs.get('P1', 0)} | {nbs.get('P0', 0)} | {nbs.get('P1', 0)} | "
                             f"{entry['prior_open_repeats']} | {entry['notes_total']} | {tokens_text} |")
        if by_role or summary_doc.get("reviewers"):
            lines.extend(["", "### Corrections and rework notes", ""])
            if quality["corrections"]:
                for entry in quality["corrections"]:
                    lines.append(f"- Checkpoint {entry['checkpoint']} attempt {entry['attempt']} "
                                 f"({entry['decision']}): {entry['correction']}")
            else:
                lines.append("- No corrections recorded.")
            if summary_doc["lessons_injected"]:
                lines.append(f"- Prior-run lessons injected: {', '.join(summary_doc['lessons_injected'])}")
            lines.append("")
        if state.get("pending_owner_action") is not None:
            lines.append(f"- Pending owner action: `{json.dumps(state['pending_owner_action'], sort_keys=True)}`")
        lines.append("")
        evidence_path = os.path.join(self.state_dir, state["current_evidence"]) if state.get("current_evidence") else None
        if evidence_path and os.path.isfile(evidence_path):
            evidence = state.get("current_evidence_document") or _m_files.load_json(evidence_path)
            lines.extend(["## Artifact refs", ""])
            for ref in evidence.get("artifact_refs", []):
                lines.append(f"- `{ref['path']}` sha256={ref.get('sha256')} bytes={ref.get('bytes')} "
                             f"revision={ref.get('evidence_revision')} required={ref.get('required')}")
            lines.extend(["", "## Evidence gaps", ""])
            gaps = evidence.get("evidence_gaps", [])
            lines.extend(["- None declared."] if not gaps else [f"- {gap}" for gap in gaps])
            lines.append("")
        tcounts = state.get("test_line_counts") or {}
        lines.extend(["## Added product and test lines", ""])
        if tcounts:
            for rel in sorted(tcounts):
                c = tcounts[rel]
                lines.append(f"- `{rel}`: added product lines={c.get('product_lines', 0)}, "
                             f"added test lines={c.get('test_lines', 0)}")
        else:
            lines.append("- Not measured yet.")
        lines.append("")
        late_findings = state.get("late_findings") or []
        lines.extend(["## Late findings (non-blocking after delta lock; owner decision needed)", ""])
        if not late_findings:
            lines.append("- None.")
        else:
            for item in late_findings:
                if isinstance(item, dict):
                    lines.append(f"- `{item.get('id')}` [{item.get('severity')}] "
                                 f"({item.get('reviewer')}, checkpoint {item.get('checkpoint')}, "
                                 f"attempt {item.get('attempt')}) `{item.get('file')}`: "
                                 f"expected {item.get('expected')} / actual {item.get('actual')}; "
                                 f"fix: {item.get('minimal_fix')}")
                else:
                    lines.append(f"- {item}")
        lines.append("")
        for checkpoint in state["checkpoints"]:
            lines.append(f"## Checkpoint {checkpoint['number']}: {checkpoint['name']}")
            lines.append("")
            for attempt in checkpoint["attempts"]:
                lines.append(f"- Attempt {attempt['number']}: **{attempt['decision']}**; evidence: `{attempt['evidence']}`")
                if attempt.get("correction"):
                    lines.append(f"  Correction: {attempt['correction']}")
                carried_ids = [r["id"] for r in (attempt.get("review_summary") or [])
                               if isinstance(r, dict) and r.get("carried")]
                if carried_ids:
                    lines.append(f"  Carried passes (from earlier round, not fresh reviews): {', '.join(carried_ids)}")
            lines.append("")
        _m_files.secure_write(os.path.join(self.state_dir, "report.md"), "\n".join(lines))

    def save(self):
        with _state_lock_for(self):
            self.state["updated_at"] = _m_runtime.utcnow()
            if self.policy("active_wall_clock") and self.state.get("active_clock_resumed_at") is not None:
                self.state["active_clock_last_seen"] = time.time()
            _m_files.atomic_json(self.state_path, self.state)
            self.report()

    def finish_initialization(self):
        saved_contract = os.path.join(self.state_dir, "contract.json")
        if not self.state.get("legacy_sources_ingested"):
            base_dir = _m_sources.original_contract_base_dir(self.state, os.path.dirname(self.contract_path))
            adapter_specs, adapter_records = _m_sources.ingest_sources(
                self.contract.get("sources") or [], base_dir, self.state_dir,
                self.contract["authorized_external_actions"], timeout_fn=self.remaining_seconds)
            legacy_specs = self.state.get("spec_sources") or []
            self.state["spec_sources"] = legacy_specs + adapter_specs
            self.state["spec_source_records"] = _m_sources.legacy_spec_records(legacy_specs) + adapter_records
            self.state["legacy_sources_ingested"] = True
            self.save()
        contract_matches = False
        if os.path.exists(saved_contract):
            with open(saved_contract, "rb") as stream:
                contract_matches = stream.read() == self.contract_bytes
        if not contract_matches and _m_files.load_json(self.state_path)["contract_sha256"] != self.contract_sha256:
            raise _m_errors.ContractError("saved contract.json differs from the contract being resumed")
        if not contract_matches:
            _m_files.atomic_write(saved_contract, self.contract_bytes.decode("utf-8"))
        original_secret_ledger = os.path.join(self.state_dir, "original-secrets.json")
        trusted_ledgers = self.state.setdefault("secret_ledger_sha256", {})
        if os.path.exists(self.baseline_path):
            self.baseline = _m_files.load_json(self.baseline_path)
            if not os.path.isfile(original_secret_ledger) or not isinstance(trusted_ledgers.get("original"), str):
                raise _m_errors.DeliveryError("trusted original secret metadata is missing after interrupted initialization; "
                                    "refusing to establish it from the current repository")
        else:
            if os.path.lexists(original_secret_ledger):
                raise _m_errors.DeliveryError("original secret metadata exists without its initialization baseline")
            self.baseline = _m_gitrepo.preflight(self.contract, self.state_dir)
            self._exclusions_cache = None
            self._tracked_paths_cache = None
            self._baseline_paths_cache = None
            self._ignore_decisions_cache = None
            trusted_ledgers["original"] = _m_files.sha256_file(original_secret_ledger)
            self.save()
        self.guard_secret_file("original", "initialization")
        saved = _m_files.load_json(os.path.join(self.state_dir, "preflight.json"))
        expected_git = {key: saved[key] for key in _m_gitrepo.GIT_STATE_KEYS}
        if self.snapshot_for(self.source_repository) != self.baseline or _m_gitrepo.git_state(self.source_repository) != expected_git:
            raise _m_errors.DeliveryError("source repository changed during interrupted initialization")
        if os.path.isdir(self.repository):
            shutil.rmtree(self.repository)
        exclusions = self._snapshot_exclusions()
        self.state["snapshot_exclusions"] = exclusions
        _m_snapshots.copy_repository_tree(self.source_repository, self.repository, self.baseline,
                             exclusions["skip_dirs"], exclusions["skip_files"],
                             self.contract.get("workspace_copy_ignored") or ())
        _m_snapshots.reject_git_symlinks(self.repository)
        copied = self.snapshot_for(self.repository)
        copied_root = _m_gitrepo.git_output(self.repository, ["rev-parse", "--show-toplevel"]).strip()
        if os.path.realpath(copied_root) != self.repository:
            raise _m_errors.DeliveryError("isolated Git commands resolve outside the copied repository")
        copied_status, copied_dirty = _m_gitrepo.git_status(self.repository)
        conflicts = sorted(path for path in copied_dirty if _m_snapshots.allowed(path, self.contract["allowed_writes"]))
        if conflicts:
            raise _m_errors.ContractError("allowed_writes acquired pre-existing changes during preflight; clean or preserve them first: "
                                + ", ".join(conflicts))
        if copied != self.baseline or copied_status != saved["status"] or _m_gitrepo.git_state(self.repository) != expected_git:
            raise _m_errors.DeliveryError("source repository changed while the isolated workspace was being copied")
        workspace_secret_ledger = os.path.join(self.state_dir, "workspace-secrets.json")
        _m_files.atomic_json(workspace_secret_ledger, _m_snapshots.secret_metadata(self.repository, skip_dirs=exclusions["skip_dirs"]))
        trusted_ledgers["workspace"] = _m_files.sha256_file(workspace_secret_ledger)
        self.save()
        self.guard_secret_files("initialization")
        _m_files.atomic_json(os.path.join(self.state_dir, "applied.json"), self.baseline)
        self.state["phase"] = "plan"
        self.state["status"] = "ready"
        self.save()
        self.event("preflight", head=saved["head"])

    def recover_reconciliation_journals(self):
        for saved_intent in list(self.state.get("intents", [])):
            if saved_intent.get("status") not in ("intended", "started", "reconciliation_required"):
                continue
            directory = os.path.join(self.state_dir, saved_intent["directory"])
            journal_path = os.path.join(directory, "reconciliation.json")
            if not os.path.isfile(journal_path):
                continue
            journal = _m_files.load_json(journal_path)
            _m_runtime.late.reconcile_intent_unlocked(self.state_dir, saved_intent["intent_id"],
                                      os.path.join(directory, "reconciliation-observation.json"), journal["decision"])
            self.state = _m_files.load_json(self.state_path)

    def initialize(self):

        if os.path.exists(self.state_path):
            saved = _m_files.load_json(self.state_path)
            if saved.get("schema_version") != _m_runtime.SCHEMA_VERSION:
                raise _m_errors.DeliveryError("migration_required: unfinished schema 1 runs are read-only until an explicit schema 2 migration")
            if saved["contract_sha256"] != self.contract_sha256 or saved["repository"] != self.source_repository:
                raise _m_errors.ContractError("contract or repository differs from the saved run")
            self.state = saved
            transition = _m_gitrepo.build_transition(saved.get("build_identity"), _m_gitrepo.build_identity())
            self.state["build_identity"] = _m_gitrepo.build_identity()
            if transition["changed"]:
                self.event("build_transition", **transition)
            self.state.setdefault("controller_session_ids", [self.state["controller_session_id"]]
                                  if self.state["controller_session_id"] else [])
            legacy_policies = {"verdict_format": 1, "review_policy": "every_stage",
                               "executor_check_policy": self.contract.get("executor_check_policy", "launcher_only"),
                               "controller_review_policy": "llm_evaluate",
                               "external_guard_v2": False, "active_wall_clock": False,
                               "matrix_binding": False, "phase0_flow": "single_discovery",
                               "matrix_gate": False, "spec_gap_stop": False,
                               "delta_lock": False, "review_convergence": False,
                               "correction_cap": False, "reviewers_by_size": False,
                               "read_only_auto_repeat": False, "provider_wait": False,
                               "preapproval_baseline": False, "independent_blockers": False,
                               "architect_dispute_decision": False}
            if not isinstance(self.state.get("policies"), dict):
                self.state["policies"] = {}
            backfilled = False
            for policy_name, legacy_value in legacy_policies.items():
                if policy_name not in self.state["policies"]:
                    self.state["policies"][policy_name] = legacy_value
                    backfilled = True
            for state_key, default_value in (("spec_sources", []), ("spec_source_records", []), ("lessons_snapshot", []),
                                             ("contract_matrix", []),
                                             ("stack_tag", _m_history.detect_stack_tag(self.source_repository)),
                                             ("reviewer_specs", _m_history.reviewer_identity_specs(self.contract["reviewers"])),
                                             ("operator_profile", {
                                                 "path": sd_operator_profile.profile_summary_info()["path"],
                                                 "digest": "legacy-not-frozen"})):
                if state_key not in self.state:
                    self.state[state_key] = copy.deepcopy(default_value)
                    backfilled = True
            if backfilled:
                self.save()
            for intent in self.state.get("intents", []):
                _m_usage.record_usage_profile(self.state["run_id"], intent)
            if self.policy("active_wall_clock"):
                self.state.setdefault("active_elapsed_seconds", 0.0)
                opened = self.state.get("active_clock_resumed_at")
                if opened is not None:
                    last_seen = float(self.state.get("active_clock_last_seen") or opened)
                    delta = max(0.0, last_seen - float(opened)) + min(30.0, max(0.0, time.time() - last_seen))
                    self.state["active_elapsed_seconds"] = float(self.state.get("active_elapsed_seconds") or 0.0) + delta
                    self.state["active_clock_resumed_at"] = None
                    backfilled = True
                if backfilled:
                    self.save()
                _m_runtime.WALL_DEADLINE = time.monotonic() + max(0.0, self._active_wall_remaining_raw())
            else:
                deadline = datetime.datetime.fromisoformat(saved["wall_deadline_at"]).timestamp()
                _m_runtime.WALL_DEADLINE = time.monotonic() + max(0, deadline - time.time())
            self.prepare_homes()
            if self.state["phase"] == "initializing":
                self.finish_initialization()
                return
            if not os.path.exists(self.baseline_path) or not os.path.isdir(self.repository):
                raise _m_errors.DeliveryError("saved run has no baseline.json or isolated workspace")
            self.baseline = _m_files.load_json(self.baseline_path)
            self.guard_secret_files("recovery")
            self.recover_reconciliation_journals()
            if self.state["status"] == "running":
                self.state["status"] = "interrupted"
                self.event("recovered_after_launcher_exit")
                self.save()
            return
        if self.confirmed_sha256 != self.contract_sha256:
            raise _m_errors.ContractError("a new run requires --confirm-contract-sha256 from a successful validate result")
        self.prepare_homes()
        spec_sources = _m_sources.load_spec_sources(self.contract.get("spec_paths") or [],
                                         os.path.dirname(self.contract_path))
        is_ws = bool(self.contract.get("workspace_root"))
        policies = {"verdict_format": self.contract.get("verdict_format", 2),
                    "review_policy": self.contract.get("review_policy", "final_only"),
                    "executor_check_policy": self.contract.get("executor_check_policy", "executor_must_test"),
                    "controller_review_policy": self.contract.get("controller_review_policy", "aggregate"),
                    "external_guard_v2": True, "active_wall_clock": True,
                    "matrix_binding": True,
                    "phase0_flow": "pipeline" if is_ws else "single_discovery",
                    "matrix_gate": (not is_ws) and self.contract.get("task_size", "M") in ("M", "L"),
                    "spec_gap_stop": True, "delta_lock": True,
                    "review_convergence": True, "correction_cap": True,
                    "reviewers_by_size": True, "read_only_auto_repeat": True,
                    "provider_wait": True, "preapproval_baseline": True,
                    "independent_blockers": True, "architect_dispute_decision": True}
        profile_info = _m_contract._load_operator_profile_checked()
        created = datetime.datetime.now(datetime.timezone.utc)
        self.state = {
            "schema_version": _m_runtime.SCHEMA_VERSION, "plugin_version": _m_runtime.VERSION,
            "operator_profile": {"path": profile_info["path"], "digest": profile_info["digest"]},
            "executor_model": self.contract["executor"]["model"],
            "build_identity": _m_gitrepo.build_identity(),
            "run_id": created.strftime("%Y%m%dT%H%M%S") + "-" + uuid.uuid4().hex[:12],
            "created_at": created.isoformat(),
            "wall_deadline_at": datetime.datetime.fromtimestamp(time.time() + self.contract["budgets"]["wall_seconds"],
                                                               datetime.timezone.utc).isoformat(),
            "updated_at": _m_runtime.utcnow(), "repository": self.source_repository,
            "contract_path": self.contract_path, "contract_sha256": self.contract_sha256,
            "status": "running", "phase": "initializing", "controller_session_id": None,
            "controller_session_ids": [],
            "executor_session_id": None, "executor_started": False,
            "controller_turns": 0, "executor_turns": 0, "reviewer_calls": 0, "check_invocations": 0,
            "check_history": [], "external_check_intents": [], "controller_intents": [], "reviewer_intents": [],
            "intents": [], "next_intent_id": 1, "check_usage": {}, "reviewer_thread_ids": [],
            "reviewer_usage": {reviewer["id"]: 0 for reviewer in self.contract["reviewers"]},
            "checkpoints": [], "current_checkpoint": 0, "pending_instruction": None, "pending_correction": None,
            "active_attempt": None, "pending_completion": False, "pending_controller_decision": None,
            "pending_owner_action": None, "read_only_turn": None, "backup_history": [],
            "secret_ledger_sha256": {}, "policies": policies, "spec_sources": spec_sources,
            "contract_matrix": [], "lessons_snapshot": self.lessons_snapshot(),
            "stack_tag": (self.contract.get("tags") or [_m_history.detect_stack_tag(self.source_repository)])[0],
            "task_size": self.contract.get("task_size", "M"),
            "reviewer_specs": _m_history.reviewer_identity_specs(self.contract["reviewers"]),
            "active_elapsed_seconds": 0.0,
            "active_clock_resumed_at": time.time() if policies["active_wall_clock"] else None,
        }
        self.save()
        _m_files.atomic_write(os.path.join(self.state_dir, "contract.json"), self.contract_bytes.decode("utf-8"))
        self.finish_initialization()
