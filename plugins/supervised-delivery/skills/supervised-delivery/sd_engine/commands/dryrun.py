"""Dry-run validation, budget analysis and owner confirmation summaries."""

import copy
import hashlib
import json
import os
import sys
import time

from sd_engine.adapters import common as _m_adapters_common
from sd_engine.adapters import identity as _m_adapters_identity
_m_commands_dryrun = sys.modules[__name__]
from sd_engine.commands import migrate as _m_commands_migrate
from sd_engine import contract as _m_contract
from sd_engine import errors as _m_errors
from sd_engine import files as _m_files
from sd_engine import gitrepo as _m_gitrepo
from sd_engine import process as _m_process
from sd_engine import runtime as _m_runtime
from sd_engine import scope as _m_scope
from sd_engine import secret_guard as _m_secret_guard
from sd_engine import single as _m_single
from sd_engine import sources as _m_sources
from sd_engine import usage as _m_usage
from sd_engine import operator_profile as sd_operator_profile
from sd_engine import publication_boundary as sd_publication_boundary



def budget_analysis(contract):
    chain = ([("controller", "", contract["controller"], 2)] if contract.get("controller") is not None else []) \
        + ([("discovery", "", contract["discovery"], 1)] if contract.get("discovery") is not None else []) + [
             ("executor", "", contract["executor"], 1)]
    chain += [("reviewer", reviewer["id"], reviewer, 1) for reviewer in contract["reviewers"]]
    roles = []
    minimum_estimated_total = 0
    historical_forecast_total = 0
    complete_history = True
    for kind, name, spec, required_calls in chain:
        action = _m_adapters_common.role_action(kind, name, spec)
        statistics = _m_usage.usage_statistics(action)
        estimated = spec["estimated_tokens"]
        minimum_estimated_total += required_calls * estimated
        if statistics is None:
            complete_history = False
            historical = None
            projected_per_call = estimated
        else:
            projected_per_call = max(estimated, statistics["p95_total_tokens"])
            historical_forecast_total += required_calls * projected_per_call
            historical = dict(statistics)
            historical["estimate_below_p95"] = estimated < statistics["p95_total_tokens"]
        roles.append({"kind": kind, "name": name, "action": action,
                      "required_calls": required_calls, "estimated_tokens_per_call": estimated,
                      "historical": historical, "projected_tokens": required_calls * projected_per_call})
    if not complete_history:
        historical_forecast_total = None
    projected_total = sum(role["projected_tokens"] for role in roles)
    cap = contract["budgets"].get("max_total_tokens")
    estimate_cap_exceeded = cap is not None and minimum_estimated_total > cap
    historical_cap_exceeded = cap is not None and historical_forecast_total is not None \
        and historical_forecast_total > cap
    warnings = []
    if any(role["historical"] is None for role in roles):
        warnings.append("one or more roles have no saved live usage profile; estimates are not maxima")
    if any((role["historical"] or {}).get("estimate_below_p95") for role in roles):
        warnings.append("one or more role estimates are below their historical p95 raw token usage")
    if cap is not None and projected_total > cap and not estimate_cap_exceeded and not historical_cap_exceeded:
        warnings.append("partial historical projection exceeds max_total_tokens; complete a profile or raise the cap")
    if estimate_cap_exceeded:
        warnings.append("max_total_tokens is below the minimum estimated required chain; "
                        "validation does not reject, admission uses actual usage when deciding")
    if historical_cap_exceeded:
        warnings.append("max_total_tokens is below the complete historical p95 forecast; "
                        "validation does not reject, admission uses actual usage when deciding")
    return {"enforcement": "admission_only", "single_call_may_exceed_cap": True,
            "usage_semantics": "raw provider tokens; cached input counts in input and total",
            "minimum_required_chain": " + ".join(
                f"{req} {kind}" + (f" {name}" if kind == "reviewer" else "") for kind, name, _s, req in chain),
            "minimum_estimated_total_tokens": minimum_estimated_total,
            "historical_forecast_total_tokens": historical_forecast_total,
            "projected_total_tokens": projected_total,
            "headroom_tokens": cap - projected_total if cap is not None else None,
            "estimate_cap_exceeded": estimate_cap_exceeded,
            "historical_cap_exceeded": historical_cap_exceeded,
            "roles": roles, "warnings": warnings}


def _stopping_limit_entries(contract):
    budgets = contract["budgets"]
    analysis = _m_commands_dryrun.budget_analysis(contract)
    req_by_kind = {}
    for role in analysis["roles"]:
        req_by_kind[role["kind"]] = req_by_kind.get(role["kind"], 0) + role["required_calls"]
    entries = []

    def add(key, value, unit, ratio, text, **extra):
        item = {"key": key, "value": value, "unit": unit, "headroom_ratio": ratio, "line": text}
        item.update(extra)
        entries.append(item)

    for key, kind in (("controller_turns", "controller"), ("executor_turns", "executor"),
                      ("discovery_turns", "discovery"), ("architect_turns", "architect")):
        if key not in budgets and not (kind == "architect" and contract.get("architect")):
            continue
        value = budgets.get(key, 20)
        req = max(1, req_by_kind.get(kind, 1))
        add(key, value, "calls", value / req,
            f"{key}={value} {kind} calls before budget stop (minimum chain needs {req}; ratio {value / req:.2f})")
    if "reviewer_calls" in budgets:
        value = budgets["reviewer_calls"]
        req = max(1, req_by_kind.get("reviewer", len(contract.get("reviewers") or []) or 1))
        add("reviewer_calls", value, "calls", value / req,
            f"reviewer_calls={value} total reviewer calls before budget stop (per-reviewer max_calls also apply; ratio {value / req:.2f})")
    if "check_invocations" in budgets:
        value = budgets["check_invocations"]
        req = max(1, len(contract["definition_of_done"]["checks"]))
        add("check_invocations", value, "invocations", value / req,
            f"check_invocations={value} check runs before budget stop (per-check max_calls also apply; ratio {value / req:.2f})")
    rounds = budgets.get("max_attempts_per_checkpoint", 3)
    add("max_attempts_per_checkpoint", rounds, "correction_rounds", float(rounds),
        f"max_attempts_per_checkpoint={rounds} rejected correction rounds per checkpoint before blocked_budget")
    if "max_total_tokens" in budgets:
        cap = budgets["max_total_tokens"]
        min_est = analysis["minimum_estimated_total_tokens"]
        add("max_total_tokens", cap, "tokens", cap / max(1, min_est),
            f"max_total_tokens={cap} tokens admission-only ceiling (minimum estimated chain {min_est}; "
            f"headroom ratio {cap / max(1, min_est):.2f})", admission_only=True)

    wall = budgets.get("wall_seconds", 14400)
    add("wall_seconds", wall, "active_seconds", None,
        f"wall_seconds={wall} seconds of active run time ({wall / 3600.0:g} hours; owner stops and provider waits pause the active clock)")
    for key, unit, text in (("max_input_tokens", "tokens", "admission-only input token ceiling"),
                            ("max_output_tokens", "tokens", "admission-only output token ceiling"),
                            ("max_cost_usd", "usd", "admission-only cost ceiling in USD")):
        if key in budgets:
            add(key, budgets[key], unit, None, f"{key}={budgets[key]} ({text}; single call may exceed)",
                admission_only=True)
    entries.sort(key=lambda e: (0, e["headroom_ratio"], e["key"]) if e["headroom_ratio"] is not None else (1, 0.0, e["key"]))
    return entries


def _stopping_fields(contract):
    entries = _m_commands_dryrun._stopping_limit_entries(contract)
    return {"stopping_limits": entries, "lines": [item["line"] for item in entries]}


def workspace_owner_confirmation_summary(contract):
    roles = []
    role_limits = []
    if contract.get("controller") is not None:
        role_limits.append(("controller", "", contract["controller"], contract["budgets"]["controller_turns"]))
    role_limits.append(("executor", "", contract["executor"], contract["budgets"]["executor_turns"]))
    role_limits.append(("discovery", "", contract["discovery"], contract["budgets"]["discovery_turns"]))
    if contract.get("architect") is not None:
        role_limits.append(("architect", "", contract["architect"],
                            contract["budgets"].get("architect_turns", 20)))
    role_limits += [("reviewer", reviewer["id"], reviewer,
                     min(reviewer["max_calls"], contract["budgets"]["reviewer_calls"]))
                    for reviewer in contract["reviewers"]]
    for kind, name, spec, maximum in role_limits:
        role = {"kind": kind, "name": name, "command": copy.deepcopy(spec["command"]),
                "cli": spec.get("cli") or _m_adapters_common.role_cli(spec, kind), "model": spec["model"],
                "provider": spec["provider"], "effort": spec.get("effort"), "home": spec["home"],
                "estimated_tokens": spec["estimated_tokens"], "external_call": True, "max_calls": maximum,
                "action": _m_adapters_common.role_action(kind, name, spec)}
        roles.append(role)
    checks = []
    for check in contract["definition_of_done"]["checks"]:
        item = {key: copy.deepcopy(check[key]) for key in
                ("id", "command", "cwd", "repo", "timeout_seconds", "external_call", "max_calls",
                 "estimated_tokens", "estimated_cost_usd") if key in check}
        if check.get("env"):
            item["env"] = copy.deepcopy(check["env"])
        item["action"] = _m_contract.canonical_check_action(check)
        checks.append(item)
    source_items = []
    for entry in contract.get("sources") or []:
        info = {key: copy.deepcopy(entry[key]) for key in entry if key != "command"}
        if entry["kind"] == "command":
            info["command"] = copy.deepcopy(entry["command"])
            info["action"] = _m_sources.canonical_source_action(entry)
        source_items.append(info)
    summary_budgets = copy.deepcopy(contract["budgets"])
    summary_budgets.setdefault("max_attempts_per_checkpoint", 3)
    task_size = contract.get("task_size", "M")
    ws_cfg = contract.get("workspace_config") or {}
    lanes = 1 if task_size == "S" else min(2, ws_cfg.get("max_parallel_discovery", 2))
    phase0_calls = {"analyst_calls": lanes, "architect_turns": 2, "chief_calls": 1,
                    "expected_without_corrections": lanes + 3, "max_without_corrections": 5}
    return {"confirmation_question": "Run this workspace delivery contract?",
            "workspace_root": contract["workspace_root"],
            "task": contract["task"], "sources": source_items,
            "spec_paths": copy.deepcopy(contract.get("spec_paths") or []),
            "workspace_config": copy.deepcopy(contract["workspace_config"]),
            "allowed_writes": copy.deepcopy(contract["allowed_writes"]),
            "allowed_actions": copy.deepcopy(contract["allowed_actions"]),
            "forbidden_actions": copy.deepcopy(contract["forbidden_actions"]),
            "checks": checks, "roles": roles, "budgets": summary_budgets,
            **_m_commands_dryrun._stopping_fields(contract),
            "max_parallel_executors": contract.get("max_parallel_executors", 2),
            "max_parallel_discovery": 1 if task_size == "S" else min(2, ws_cfg.get("max_parallel_discovery", 2)),
            "task_size": task_size, "phase0_model_calls": phase0_calls,
            "budget_analysis": _m_commands_dryrun.budget_analysis(contract),
            "operator_profile": sd_operator_profile.profile_summary_info(),
            "reviewer_model_warnings": sd_operator_profile.reviewer_model_warnings(
                contract["reviewers"], contract.get("executor")),
            "authorized_external_actions": copy.deepcopy(contract["authorized_external_actions"])}


def owner_confirmation_summary(contract):
    if contract.get("workspace_root"):
        return _m_commands_dryrun.workspace_owner_confirmation_summary(contract)
    roles = []
    role_limits = [("controller", "", contract["controller"], contract["budgets"]["controller_turns"]),
                   ("executor", "", contract["executor"], contract["budgets"]["executor_turns"])]
    role_limits += [("reviewer", reviewer["id"], reviewer,
                     min(reviewer["max_calls"], contract["budgets"]["reviewer_calls"]))
                    for reviewer in contract["reviewers"]]
    for kind, name, spec, maximum in role_limits:
        try:
            cli_value = _m_adapters_common.role_cli(spec, kind)
        except _m_errors.DeliveryError:
            cli_value = spec.get("cli")
        role = {"kind": kind, "name": name, "command": copy.deepcopy(spec["command"]), "cli": cli_value,
                "model": spec["model"], "provider": spec["provider"], "effort": spec.get("effort"),
                "home": spec["home"], "estimated_tokens": spec["estimated_tokens"],
                "external_call": spec.get("external_call", True), "max_calls": maximum,
                "action": _m_adapters_common.role_action(kind, name, spec)}
        for key in ("service_type", "service_vendor", "service_endpoint", "model_alias", "access_mode",
                    "estimated_cost_usd", "provider_spend_limit", "requirements", "timeout_seconds"):
            if key in spec:
                role[key] = copy.deepcopy(spec[key])
        if kind == "reviewer":
            role["review_mode"] = spec.get("review_mode", "interactive")
        if kind == "controller":
            role["controller_acceptance_mode"] = spec.get("controller_acceptance_mode", "resume")
        roles.append(role)
    checks = []
    for check in contract["definition_of_done"]["checks"]:
        item = {key: copy.deepcopy(check[key]) for key in
                ("id", "command", "cwd", "timeout_seconds", "external_call", "max_calls",
                 "estimated_tokens", "estimated_cost_usd") if key in check}
        if check.get("env"):
            item["env"] = copy.deepcopy(check["env"])
        checks.append(item)
    summary_budgets = copy.deepcopy(contract["budgets"])
    summary_budgets.setdefault("max_attempts_per_checkpoint", 3)
    return {"confirmation_question": "Run this exact contract?",
            "repository": contract["repository"], "task": contract["task"],
            "allowed_writes": copy.deepcopy(contract["allowed_writes"]),
            "allowed_actions": copy.deepcopy(contract["allowed_actions"]),
            "forbidden_actions": copy.deepcopy(contract["forbidden_actions"]),
            "artifacts": copy.deepcopy(contract["definition_of_done"]["artifacts"]),
            "checks": checks, "roles": roles, "budgets": summary_budgets,
            **_m_commands_dryrun._stopping_fields(contract),
            "max_parallel_executors": contract.get("max_parallel_executors", 2),
            "task_size": contract.get("task_size", "M"),
            "workspace_copy_ignored": copy.deepcopy(contract.get("workspace_copy_ignored") or []),
            "executor_check_policy": contract.get("executor_check_policy", "launcher_only"),
            "executor_context": copy.deepcopy(contract["executor_context"]),
            "review_context": copy.deepcopy(contract["review_context"]),
            "deterministic_review": copy.deepcopy(contract["deterministic_review"]),
            "declared_evidence_gaps": copy.deepcopy(contract["declared_evidence_gaps"]),
            "budget_analysis": _m_commands_dryrun.budget_analysis(contract),
            "operator_profile": sd_operator_profile.profile_summary_info(),
            "reviewer_model_warnings": sd_operator_profile.reviewer_model_warnings(
                contract["reviewers"], contract.get("executor")),
            "authorized_external_actions": copy.deepcopy(contract["authorized_external_actions"])}


def validate_dry_run(contract_path, state_dir):
    
    _m_runtime.check_runtime()
    path = os.path.realpath(os.path.abspath(contract_path))
    with open(path, "rb") as stream:
        contract_bytes = stream.read()
    try:
        source = json.loads(contract_bytes.decode("utf-8"))
    except (UnicodeDecodeError, json.JSONDecodeError) as exc:
        raise _m_errors.ContractError("contract must be valid UTF-8 JSON") from exc
    requested_wall = source.get("budgets", {}).get("wall_seconds", 14400) if isinstance(source, dict) else 14400
    _m_runtime.WALL_DEADLINE = time.monotonic() + (requested_wall if type(requested_wall) is int and requested_wall > 0 else 14400)
    if isinstance(source, dict) and source.get("schema_version") == 1:
        result = _m_commands_migrate.schema2_migration_candidate(source)
        result["contract_sha256"] = hashlib.sha256(contract_bytes).hexdigest()
        result.update({"spawned_roles": 0, "spawned_checks": 0, "product_writes": 0, "state_writes": 0})
        return result
    canonical_state = os.path.realpath(os.path.abspath(os.path.expanduser(state_dir)))
    raw_root = source.get("workspace_root") or source.get("repository") if isinstance(source, dict) else None
    if isinstance(raw_root, str) and raw_root.strip():
        root_abs = os.path.realpath(os.path.abspath(os.path.expanduser(raw_root)))
        pre_home_probs = _m_adapters_common.collect_home_problems(
            source, root_abs, canonical_state, check_filesystem=not _m_runtime.offline_fake_enabled())
        if pre_home_probs:
            raise _m_errors.ContractError("\n".join(pre_home_probs))
    profile_info = _m_contract._load_operator_profile_checked()
    contract = _m_contract.validate_contract(source, os.path.dirname(path))
    if contract.get("workspace_root"):
        return _m_commands_dryrun.validate_workspace_dry_run(contract, contract_bytes, canonical_state, path)
    _m_sources.load_spec_sources(contract.get("spec_paths") or [], os.path.dirname(path))
    if _m_files.same_or_inside(canonical_state, contract["repository"]):
        raise _m_errors.ContractError("state directory must be outside the target repository")
    try:
        sd_publication_boundary.ensure_outside_git_worktree(canonical_state)
    except ValueError as exc:
        raise _m_errors.ContractError(str(exc)) from exc
    if os.path.lexists(canonical_state):
        if os.path.islink(canonical_state) or not os.path.isdir(canonical_state):
            raise _m_errors.ContractError("state directory must be a real directory")
        existing = set(os.listdir(canonical_state)) - _m_sources.allowed_initial_state_names(contract)
        if existing:
            raise _m_errors.ContractError("validate for a new run needs an empty dedicated state directory")
    parent = canonical_state
    while not os.path.exists(parent):
        next_parent = os.path.dirname(parent)
        if next_parent == parent:
            raise _m_errors.ContractError("state directory has no existing parent")
        parent = next_parent
    if os.stat(parent).st_dev != os.stat(contract["repository"]).st_dev:
        raise _m_errors.ContractError("state directory and repository must be on the same filesystem")
    specs = [contract["controller"], contract["executor"]] + contract["reviewers"] \
        + ([contract["architect"]] if contract.get("architect") else [])
    _m_adapters_common.validate_home_boundaries([spec["home"] for spec in specs], contract["repository"], canonical_state)
    _, inspection = _m_gitrepo.inspect_repository(contract)
    status = inspection["status"]
    binaries = {"controller": _m_adapters_identity.validate_cli(contract["controller"], "controller"),
                "executor": _m_adapters_identity.validate_cli(contract["executor"], "executor")}
    if contract.get("architect"):
        binaries["architect"] = _m_adapters_identity.validate_cli(contract["architect"], "architect")
    for reviewer in contract["reviewers"]:
        binaries["reviewer:" + reviewer["id"]] = _m_adapters_identity.validate_cli(reviewer, "reviewer")
    for check in contract["definition_of_done"]["checks"]:
        if _m_process.executable_path(check["command"]) is None:
            raise _m_errors.ContractError(f"required check executable is unavailable: {check['id']}")
    planned = []
    for kind, name, spec, maximum in [
        ("controller", "", contract["controller"], contract["budgets"]["controller_turns"]),
        ("executor", "", contract["executor"], contract["budgets"]["executor_turns"]),
    ] + ([("architect", "", contract["architect"], contract["budgets"].get("architect_turns", 20))]
         if contract.get("architect") else []):
        planned.append({"kind": kind, "name": name, "max_calls": maximum, "action": _m_adapters_common.role_action(kind, name, spec)})
    for reviewer in contract["reviewers"]:
        planned.append({"kind": "reviewer", "name": reviewer["id"],
                        "max_calls": min(reviewer["max_calls"], contract["budgets"]["reviewer_calls"]),
                        "action": _m_adapters_common.role_action("reviewer", reviewer["id"], reviewer)})
    for check in contract["definition_of_done"]["checks"]:
        planned.append({"kind": "check", "name": check["id"],
                        "max_calls": min(check.get("max_calls", 1000), contract["budgets"]["check_invocations"]),
                        "external_call": check.get("external_call", True),
                        "action": _m_contract.canonical_check_action(check)})
    validator = object.__new__(_m_single.Delivery)
    validator.source_repository = contract["repository"]
    validator.state_dir = canonical_state
    for kind, name, spec in [("controller", "", contract["controller"]),
                             ("executor", "", contract["executor"])] + [
                                 ("reviewer", reviewer["id"], reviewer) for reviewer in contract["reviewers"]]:
        if spec.get("external_call", True):
            validator.guard_cross_run_intent(kind, name, spec["command"], spec)
    for check in contract["definition_of_done"]["checks"]:
        if check.get("external_call", True) or check.get("env"):
            validator.guard_cross_run_intent("check", check["id"], check["command"], check)
    summary = _m_commands_dryrun.owner_confirmation_summary(contract)
    summary["build"] = _m_gitrepo.build_identity()
    summary.update({"state_dir": canonical_state, "git_status": copy.deepcopy(status)})
    return {"valid": True, "schema_version": _m_runtime.SCHEMA_VERSION, "plugin_version": _m_runtime.VERSION,
            "operator_profile": _m_contract.profile_summary_or_info(profile_info),
            "reviewer_model_warnings": summary.get("reviewer_model_warnings") or [],
            "contract_sha256": hashlib.sha256(contract_bytes).hexdigest(), "repository": contract["repository"],
            "state_dir": canonical_state, "git_status": status, "binaries": binaries, "planned_calls": planned,
            "build": _m_gitrepo.build_identity(),
            "owner_summary": summary,
            "maximum_counts": {key: contract["budgets"][key]
                               for key in ("controller_turns", "executor_turns", "reviewer_calls", "check_invocations")},
            "spawned_roles": 0, "spawned_checks": 0, "product_writes": 0, "state_writes": 0}


def validate_workspace_dry_run(contract, contract_bytes, canonical_state, contract_path):
    ws_root = contract["workspace_root"]
    ws_cfg = contract["workspace_config"]
    if _m_files.same_or_inside(canonical_state, ws_root):
        raise _m_errors.ContractError("state directory must be outside workspace_root")
    try:
        sd_publication_boundary.ensure_outside_git_worktree(canonical_state)
    except ValueError as exc:
        raise _m_errors.ContractError(str(exc)) from exc
    if os.path.lexists(canonical_state):
        if os.path.islink(canonical_state) or not os.path.isdir(canonical_state):
            raise _m_errors.ContractError("state directory must be a real directory")
        existing = set(os.listdir(canonical_state)) - _m_sources.allowed_initial_state_names(contract)
        if existing:
            raise _m_errors.ContractError("validate for a new run needs an empty dedicated state directory")
    parent = canonical_state
    while not os.path.exists(parent):
        parent = os.path.dirname(parent)
    labeled_specs = []
    if contract.get("controller") is not None:
        labeled_specs.append(("controller", contract["controller"]))
    labeled_specs += [("executor", contract["executor"]), ("discovery", contract["discovery"])]
    labeled_specs += [(f"reviewer {r['id']}", r) for r in contract["reviewers"]]
    if contract.get("architect"):
        labeled_specs.append(("architect", contract["architect"]))
    _m_adapters_common.validate_home_boundaries([s["home"] for _l, s in labeled_specs], ws_root, canonical_state)
    _m_sources.ingest_rule_sources(ws_cfg["rule_files"], ws_root)
    base_dir = os.path.dirname(contract_path)
    for entry in contract.get("sources") or []:
        if entry["kind"] == "local_files":
            entry_total = 0
            for declared in entry["paths"]:
                candidate = _m_sources._resolve_adapter_path(declared, base_dir)
                if os.path.islink(candidate) or not os.path.isfile(candidate):
                    raise _m_errors.ContractError(f"local_files source is not a regular non-symlink file: {declared}")
                size = os.path.getsize(candidate)
                entry_total += size
                if size > entry["max_file_bytes"] or entry_total > entry["max_total_bytes"]:
                    raise _m_errors.ContractError(f"local_files source exceeds configured byte limits: {declared}")
        elif entry["kind"] == "mcp_bridge":
            expanded_in = os.path.expanduser(entry["input_file"])
            candidate = expanded_in if os.path.isabs(expanded_in) else os.path.join(canonical_state, expanded_in)
            if os.path.islink(candidate):
                raise _m_errors.ContractError(f"mcp_bridge source input must not be a symlink: {entry['input_file']}")
            absolute_in = os.path.realpath(os.path.abspath(candidate))
            if not os.path.isabs(expanded_in):
                _m_files.ensure_inside(absolute_in, canonical_state, "mcp_bridge input_file")
            if _m_secret_guard.secret_file_path(absolute_in) or _m_secret_guard.secret_file_path(entry["input_file"]):
                raise _m_errors.ContractError(f"mcp_bridge source input is a secret path: {entry['input_file']}")
            if not os.path.isfile(absolute_in) or os.path.getsize(absolute_in) > entry["max_output_bytes"]:
                raise _m_errors.ContractError(f"mcp_bridge source input is missing or oversized: {entry['input_file']}")
            with open(absolute_in, "rb") as stream:
                raw_bridge = stream.read(entry["max_output_bytes"] + 1)
            if entry.get("expected_sha256") and hashlib.sha256(raw_bridge).hexdigest() != entry["expected_sha256"]:
                raise _m_errors.ContractError(f"mcp_bridge expected_sha256 mismatch for source {entry['id']}")
            _m_sources._decode_source_bytes(raw_bridge, f"mcp_bridge source {entry['id']}", entry["max_output_bytes"],
                                 require_nonempty=True)
        elif entry["kind"] == "command" and _m_process.executable_path(entry["command"]) is None:
            raise _m_errors.ContractError(f"source fetch executable is unavailable: {entry['id']}")
    inventory = _m_scope.scan_workspace_inventory(ws_root, ws_cfg["repo_scan_depth"], ws_cfg)
    for required in ws_cfg["required_coverage_repos"]:
        if _m_runtime.resolve_repo_name(required, inventory) is None:
            raise _m_errors.ContractError(f"required_coverage_repos entry not found in workspace inventory: {required}")
    binaries = {}
    for label, spec in labeled_specs:
        binaries[label] = _m_adapters_identity.validate_cli(spec, label)
    for check in contract["definition_of_done"]["checks"]:
        if _m_process.executable_path(check["command"]) is None:
            raise _m_errors.ContractError(f"required check executable is unavailable: {check['id']}")
    planned = []
    for kind, name, spec in [("discovery", "", contract["discovery"]), ("executor", "", contract["executor"])] \
            + ([("controller", "", contract["controller"])] if contract.get("controller") is not None else []) \
            + ([("architect", "", contract["architect"])] if contract.get("architect") is not None else []):
        budget_key = "discovery_turns" if kind == "discovery" else kind + "_turns"
        planned.append({"kind": kind, "name": name, "max_calls": contract["budgets"].get(budget_key, 20),
                        "action": _m_adapters_common.role_action(kind, name, spec)})
    for reviewer in contract["reviewers"]:
        planned.append({"kind": "reviewer", "name": reviewer["id"],
                        "max_calls": min(reviewer["max_calls"], contract["budgets"]["reviewer_calls"]),
                        "action": _m_adapters_common.role_action("reviewer", reviewer["id"], reviewer)})
    for check in contract["definition_of_done"]["checks"]:
        planned.append({"kind": "check", "name": check["id"],
                        "max_calls": min(check.get("max_calls", 1000), contract["budgets"]["check_invocations"]),
                        "external_call": check.get("external_call", True),
                        "action": _m_contract.canonical_check_action(check)})
    for entry in contract.get("sources") or []:
        if entry["kind"] == "command":
            planned.append({"kind": "source", "name": entry["id"], "max_calls": 1,
                            "external_call": True, "action": _m_sources.canonical_source_action(entry)})
    validator = object.__new__(_m_single.Delivery)
    validator.source_repository = ws_root
    validator.state_dir = canonical_state
    for label, spec in labeled_specs:
        kind = label.split()[0]
        name = label.split()[1] if " " in label else ""
        if spec.get("external_call", True):
            validator.guard_cross_run_intent(kind, name, spec["command"], spec)
    for check in contract["definition_of_done"]["checks"]:
        if check.get("external_call", True):
            validator.guard_cross_run_intent("check", check["id"], check["command"], check)
    summary = _m_commands_dryrun.owner_confirmation_summary(contract)
    summary.update({"state_dir": canonical_state,
                    "inventory": [{"path": e["path"], "branch": e["branch"], "excluded": e["excluded"]}
                                  for e in inventory]})
    return {"valid": True, "schema_version": _m_runtime.SCHEMA_VERSION, "plugin_version": _m_runtime.VERSION,
            "contract_sha256": hashlib.sha256(contract_bytes).hexdigest(), "workspace_root": ws_root,
            "repository": ws_root, "state_dir": canonical_state,
            "inventory": [{"path": e["path"], "branch": e["branch"], "excluded": e["excluded"]} for e in inventory],
            "binaries": binaries, "planned_calls": planned, "build": _m_gitrepo.build_identity(),
            "owner_summary": summary,
            "operator_profile": summary.get("operator_profile"),
            "reviewer_model_warnings": summary.get("reviewer_model_warnings") or [],
            "maximum_counts": {key: contract["budgets"][key]
                               for key in ("controller_turns", "executor_turns", "reviewer_calls",
                                           "check_invocations", "discovery_turns")},
            "spawned_roles": 0, "spawned_checks": 0, "product_writes": 0, "state_writes": 0}
