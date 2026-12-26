"""Contract validation, reviewer requirements and role-check row resolution."""

import copy
import os
import re
import subprocess
import sys

from sd_engine.adapters import common as _m_adapters_common
from sd_engine import check_templates as _m_check_templates
_m_contract = sys.modules[__name__]
from sd_engine import errors as _m_errors
from sd_engine import files as _m_files
from sd_engine import gitrepo as _m_gitrepo
from sd_engine import process as _m_process
from sd_engine import runtime as _m_runtime
from sd_engine import secret_guard as _m_secret_guard
from sd_engine import snapshots as _m_snapshots
from sd_engine import sources as _m_sources
from sd_engine import check_templates as sd_check_templates
from sd_engine import operator_profile as sd_operator_profile
from sd_engine import publication_boundary as sd_publication_boundary



REVIEWER_COUNT_FLOOR = {"S": 1, "M": 2, "L": 3}


def required_reviewer_gaps(reviewers, task_size, profile=None, executor_spec=None):
    size = task_size if task_size in _m_contract.REVIEWER_COUNT_FLOOR else "M"
    min_count = _m_contract.REVIEWER_COUNT_FLOOR[size]
    valid = [spec for spec in (reviewers or []) if isinstance(spec, dict)]
    gaps = []
    if len(valid) < min_count:
        gaps.append(f"task_size {size} requires at least {min_count} reviewers")
    if isinstance(profile, dict):
        gaps.extend(sd_operator_profile.reviewer_profile_gaps(valid, size, profile))
    return gaps


def _load_operator_profile_checked():
    try:
        return sd_operator_profile.load_operator_profile()
    except sd_operator_profile.ProfileError as exc:
        raise _m_errors.ContractError(str(exc)) from exc


def profile_summary_or_info(info):
    return {"path": info["path"], "digest": info["digest"],
            "display": info.get("display") or ("no profile" if info.get("digest") == "no profile"
                                              else f"{info['path']} sha256={info['digest']}")}


def canonical_check_action(check):
    env = check.get("env") or {}
    if env:
        payload = {"command": list(check["command"]),
                   "env": {key: env[key] for key in sorted(env)}}
    else:
        payload = list(check["command"])
    return _m_runtime.canonical_action("check", check["id"], payload)


def validate_check_env(env, label):
    if not isinstance(env, dict):
        raise _m_errors.ContractError(f"{label} must be an object of string environment values")
    normalized = {}
    for key, value in env.items():
        if not isinstance(key, str) or not re.fullmatch(r"[A-Z_][A-Z0-9_]*", key):
            raise _m_errors.ContractError(f"{label} keys must match [A-Z_][A-Z0-9_]*: {key!r}")
        if _m_secret_guard.SECRET_KEY.search(key) or key == "KEY" or key.endswith("_KEY"):
            raise _m_errors.ContractError(f"{label} key looks like a secret name: {key}")
        if not isinstance(value, str) or "\x00" in value:
            raise _m_errors.ContractError(f"{label}.{key} must be a string without NUL bytes")
        if _m_secret_guard.contains_environment_secret(value):
            raise _m_errors.ContractError(f"{label}.{key} value contains an environment secret")
        normalized[key] = value
    return normalized


def _validate_contract_repo_and_writes(contract, base_dir):
    has_repo = "repository" in contract and contract.get("repository") is not None
    has_ws = "workspace_root" in contract and contract.get("workspace_root") is not None
    if has_repo and has_ws:
        raise _m_errors.ContractError("repository and workspace_root are mutually exclusive; provide exactly one")
    if not has_repo and not has_ws:
        raise _m_errors.ContractError("exactly one of repository or workspace_root must be a non-empty string")
    if not isinstance(contract.get("task"), str) or not contract["task"].strip():
        raise _m_errors.ContractError("task must be a non-empty string")
    is_workspace = has_ws
    if is_workspace:
        if not isinstance(contract["workspace_root"], str) or not contract["workspace_root"].strip():
            raise _m_errors.ContractError("workspace_root must be a non-empty string")
        ws_input = os.path.expanduser(contract["workspace_root"])
        if not os.path.isabs(ws_input) and base_dir is not None:
            ws_input = os.path.join(base_dir, ws_input)
        if os.path.islink(ws_input):
            raise _m_errors.ContractError(f"workspace_root must not be a symlink: {ws_input}")
        repository = os.path.realpath(os.path.abspath(ws_input))
        if not os.path.isdir(repository):
            raise _m_errors.ContractError(f"workspace_root is not a directory: {repository}")
        contract["workspace_root"] = repository
        contract["repository"] = repository
    else:
        if not isinstance(contract.get("repository"), str) or not contract["repository"].strip():
            raise _m_errors.ContractError("repository must be a non-empty string")
        repository_input = os.path.expanduser(contract["repository"])
        if not os.path.isabs(repository_input) and base_dir is not None:
            repository_input = os.path.join(base_dir, repository_input)
        repository = os.path.realpath(os.path.abspath(repository_input))
        if not os.path.isdir(repository):
            raise _m_errors.ContractError(f"repository is not a directory: {repository}")
        try:
            root = _m_gitrepo.git_output(repository, ["rev-parse", "--show-toplevel"]).strip()
            _m_gitrepo.git_output(repository, ["rev-parse", "--verify", "HEAD"])
            configured_worktree = _m_process.local_process(["git", "-C", repository, "config", "--local", "--get", "core.worktree"],
                                               check=False)
        except (OSError, subprocess.CalledProcessError) as exc:
            raise _m_errors.ContractError(f"repository must be a Git worktree with a commit: {repository}") from exc
        if os.path.realpath(root) != repository:
            raise _m_errors.ContractError("repository must be the Git worktree root")
        if not os.path.isdir(os.path.join(repository, ".git")) or os.path.islink(os.path.join(repository, ".git")):
            raise _m_errors.ContractError("repository must use a local .git directory so its isolated copy cannot share Git state")
        if configured_worktree.returncode == 0:
            raise _m_errors.ContractError("repository-local core.worktree is not accepted in an isolated copy")
        if configured_worktree.returncode != 1:
            raise _m_errors.ContractError("cannot inspect repository-local core.worktree")
        contract["repository"] = repository

    if is_workspace and "allowed_writes" not in contract:
        contract["allowed_writes"] = ["*"]
    else:
        _m_runtime.require_list(contract, "allowed_writes")
        for pattern in contract["allowed_writes"]:
            _m_snapshots.validate_repository_path(pattern, "allowed_writes entries", glob=True)
            first_segment = pattern.split("/", 1)[0]
            if any(character in first_segment for character in "*?["):
                raise _m_errors.ContractError("allowed_writes must use a literal first path segment so glob matching cannot reach .git")
            if _m_secret_guard.secret_file_path(pattern):
                raise _m_errors.ContractError("allowed_writes must not include common secret files")
    for key in ("allowed_actions", "forbidden_actions"):
        _m_runtime.require_list(contract, key)
        if not all(isinstance(x, str) and x.strip() for x in contract[key]):
            raise _m_errors.ContractError(f"{key} entries must be non-empty strings")
    return is_workspace, repository


def _validate_contract_dod_and_policies(contract, is_workspace, base_dir):
    done = contract.get("definition_of_done")
    if not isinstance(done, dict):
        raise _m_errors.ContractError("definition_of_done must be an object")
    checks = done.get("checks")
    if not isinstance(checks, list) or not checks:
        raise _m_errors.ContractError("definition_of_done.checks must contain at least one command")
    ids = set()
    for check in checks:
        if not isinstance(check, dict) or not isinstance(check.get("id"), str) or not _m_adapters_common.IDENTIFIER.fullmatch(check["id"]):
            raise _m_errors.ContractError("each definition_of_done check needs an id matching [A-Za-z0-9._-]")
        if check["id"] in ids:
            raise _m_errors.ContractError(f"duplicate check id: {check['id']}")
        ids.add(check["id"])
        check.setdefault("max_calls", 1000)
        _m_adapters_common.validate_command(check.get("command"), f"check {check['id']}", agent=False)
        if not isinstance(check.get("cwd", "."), str):
            raise _m_errors.ContractError(f"check {check['id']}.cwd must be a string")
        if check.get("cwd", ".") != ".":
            _m_snapshots.validate_repository_path(check.get("cwd", "."), f"check {check['id']}.cwd")
        if type(check.get("timeout_seconds", 300)) is not int or check.get("timeout_seconds", 300) <= 0:
            raise _m_errors.ContractError(f"check {check['id']}.timeout_seconds must be positive")
        if type(check.get("max_calls", 1000)) is not int or not 0 < check.get("max_calls", 1000) <= 1000:
            raise _m_errors.ContractError(f"check {check['id']}.max_calls must be an integer in 1..1000")
        if not isinstance(check.get("external_call", True), bool):
            raise _m_errors.ContractError(f"check {check['id']}.external_call must be boolean")
        if "estimated_tokens" in check \
                and (type(check["estimated_tokens"]) is not int or check["estimated_tokens"] <= 0):
            raise _m_errors.ContractError(f"check {check['id']}.estimated_tokens must be a positive integer")
        if "estimated_cost_usd" in check:
            _m_adapters_common.positive_decimal(check["estimated_cost_usd"], f"check {check['id']}.estimated_cost_usd")
        if "env" in check:
            check["env"] = _m_contract.validate_check_env(check["env"], f"check {check['id']}.env")
        if "repo" in check and (not isinstance(check["repo"], str) or not check["repo"].strip()):
            raise _m_errors.ContractError(f"check {check['id']}.repo must be a non-empty string when present")
    artifacts = done.get("artifacts", [])
    if not isinstance(artifacts, list) or not all(isinstance(x, str) and x for x in artifacts):
        raise _m_errors.ContractError("definition_of_done.artifacts must be an array of relative paths")
    for path in artifacts:
        _m_snapshots.validate_repository_path(path, "artifact paths")
        if _m_secret_guard.secret_file_path(path):
            raise _m_errors.ContractError("artifact paths must not include common secret files")
        if not _m_snapshots.allowed(path, contract["allowed_writes"]):
            raise _m_errors.ContractError(f"artifact is not in allowed_writes: {path}")

    if "executor_check_policy" in contract \
            and contract["executor_check_policy"] not in ("executor_must_test", "run_before_launcher", "launcher_only"):
        raise _m_errors.ContractError("executor_check_policy must be executor_must_test, run_before_launcher or launcher_only")
    for policy_key, policy_values in (("review_policy", ("final_only", "every_stage", "milestones")),
                                     ("controller_review_policy", ("aggregate", "llm_evaluate"))):
        if policy_key in contract and contract[policy_key] not in policy_values:
            raise _m_errors.ContractError(f"{policy_key} must be one of {', '.join(policy_values)}")
    if "verdict_format" in contract \
            and (type(contract["verdict_format"]) is not int or contract["verdict_format"] not in (1, 2)):
        raise _m_errors.ContractError("verdict_format must be integer 1 or 2")
    if "spec_paths" in contract and (not isinstance(contract["spec_paths"], list)
                                     or any(not isinstance(path, str) or not path.strip()
                                            for path in contract["spec_paths"])):
        raise _m_errors.ContractError("spec_paths must be an array of non-empty strings")
    if is_workspace:
        contract["workspace_config"] = _m_sources.validate_workspace_config(contract.get("workspace_config", {}), ids)
    elif "workspace_config" in contract:
        raise _m_errors.ContractError("workspace_config is supported only with workspace_root")
    if "sources" in contract:
        contract["sources"] = _m_sources.validate_sources(
            contract["sources"], base_dir,
            default_source_max_bytes=(contract.get("workspace_config") or {}).get("source_max_bytes"))
    if "tags" in contract and (not isinstance(contract["tags"], list) or len(contract["tags"]) > 8
                               or any(not isinstance(tag, str) or not tag.strip() or len(tag) > 40
                                      for tag in contract["tags"])):
        raise _m_errors.ContractError("tags must be up to 8 non-empty strings of at most 40 characters")
    return checks, ids


def _validate_contract_executor_context(contract, repository):
    task_size = contract.get("task_size", "M")
    if not isinstance(task_size, str) or task_size not in ("S", "M", "L"):
        raise _m_errors.ContractError("task_size must be S, M or L")
    contract["task_size"] = task_size
    deliverable_kind = contract.get("deliverable_kind", "code")
    if deliverable_kind not in ("code", "document", "mixed"):
        raise _m_errors.ContractError("deliverable_kind must be code, document or mixed")
    contract["deliverable_kind"] = deliverable_kind
    copy_ignored = contract.get("workspace_copy_ignored", [])
    if not isinstance(copy_ignored, list) or len(copy_ignored) > 32 \
            or any(not isinstance(item, str) or not item.strip() or len(item) > 512 for item in copy_ignored):
        raise _m_errors.ContractError("workspace_copy_ignored must be an array of up to 32 non-empty relative paths")
    normalized_copy = []
    for entry in copy_ignored:
        cleaned = entry.strip().rstrip("/")
        _m_snapshots.validate_repository_path(cleaned, "workspace_copy_ignored entries")
        if cleaned in ("", ".") or _m_secret_guard.secret_file_path(cleaned):
            raise _m_errors.ContractError(f"workspace_copy_ignored entry is forbidden: {entry}")
        if cleaned not in normalized_copy:
            normalized_copy.append(cleaned)
    contract["workspace_copy_ignored"] = normalized_copy
    max_parallel = contract.get("max_parallel_executors", 2)
    if type(max_parallel) is not int or max_parallel not in (1, 2, 3):
        raise _m_errors.ContractError("max_parallel_executors must be 1, 2 or 3")
    contract["max_parallel_executors"] = max_parallel
    executor_context = contract.get("executor_context", {})
    if not isinstance(executor_context, dict) \
            or set(executor_context) - {"paths", "max_file_bytes", "max_total_bytes"}:
        raise _m_errors.ContractError("executor_context accepts only paths, max_file_bytes and max_total_bytes")
    context_paths = executor_context.get("paths", [])
    if not isinstance(context_paths, list) or not all(isinstance(path, str) and path for path in context_paths) \
            or len(set(context_paths)) != len(context_paths):
        raise _m_errors.ContractError("executor_context.paths must be a unique array of repository-relative file paths")
    max_file_bytes = executor_context.get("max_file_bytes", 64 * 1024)
    max_total_bytes = executor_context.get("max_total_bytes", 256 * 1024)
    if type(max_file_bytes) is not int or not 0 < max_file_bytes <= _m_runtime.MAX_CAPTURE_BYTES \
            or type(max_total_bytes) is not int or not 0 < max_total_bytes <= _m_runtime.MAX_EVIDENCE_BYTES:
        raise _m_errors.ContractError("executor_context byte limits exceed their supported bounds")
    context_total = 0
    for path in context_paths:
        _m_snapshots.validate_repository_path(path, "executor_context.paths entries")
        if _m_secret_guard.secret_file_path(path):
            raise _m_errors.ContractError("executor_context.paths must not include common secret files")
        absolute = os.path.realpath(os.path.join(repository, path))
        _m_files.ensure_inside(absolute, repository, "executor context path")
        if os.path.islink(absolute) or not os.path.isfile(absolute):
            raise _m_errors.ContractError(f"executor context is not a regular file: {path}")
        size = os.path.getsize(absolute)
        if size > max_file_bytes:
            raise _m_errors.ContractError(f"executor context file exceeds max_file_bytes: {path}")
        context_total += size
    if context_total > max_total_bytes:
        raise _m_errors.ContractError("executor_context contents exceed max_total_bytes")
    contract["executor_context"] = {"paths": list(context_paths), "max_file_bytes": max_file_bytes,
                                      "max_total_bytes": max_total_bytes}


def _validate_contract_review_context(contract, repository):
    review_context = contract.get("review_context", {})
    if not isinstance(review_context, dict) \
            or set(review_context) - {"paths", "max_file_bytes", "max_total_bytes"}:
        raise _m_errors.ContractError("review_context accepts only paths, max_file_bytes and max_total_bytes")
    review_paths = review_context.get("paths", [])
    if not isinstance(review_paths, list) or not all(isinstance(path, str) and path for path in review_paths):
        raise _m_errors.ContractError("review_context.paths must be an array of file paths")
    review_file_limit = review_context.get("max_file_bytes", 64 * 1024)
    review_total_limit = review_context.get("max_total_bytes", 256 * 1024)
    if type(review_file_limit) is not int or not 0 < review_file_limit <= _m_runtime.MAX_CAPTURE_BYTES \
            or type(review_total_limit) is not int or not 0 < review_total_limit <= _m_runtime.MAX_EVIDENCE_BYTES:
        raise _m_errors.ContractError("review_context byte limits exceed their supported bounds")
    normalized_review_paths = []
    review_total = 0
    for path in review_paths:
        if _m_secret_guard.secret_file_path(path):
            raise _m_errors.ContractError("review_context.paths must not include common secret files")
        if os.path.isabs(os.path.expanduser(path)):
            absolute = os.path.realpath(os.path.abspath(os.path.expanduser(path)))
            normalized = absolute
        else:
            _m_snapshots.validate_repository_path(path, "review_context.paths entries")
            absolute = os.path.realpath(os.path.join(repository, path))
            _m_files.ensure_inside(absolute, repository, "review context path")
            normalized = path
        if os.path.islink(absolute) or not os.path.isfile(absolute):
            raise _m_errors.ContractError(f"review context is not a regular file: {path}")
        if normalized in normalized_review_paths:
            raise _m_errors.ContractError(f"duplicate review context path: {normalized}")
        size = os.path.getsize(absolute)
        if size > review_file_limit:
            raise _m_errors.ContractError(f"review context file exceeds max_file_bytes: {path}")
        review_total += size
        normalized_review_paths.append(normalized)
    if review_total > review_total_limit:
        raise _m_errors.ContractError("review_context contents exceed max_total_bytes")
    contract["review_context"] = {"paths": normalized_review_paths, "max_file_bytes": review_file_limit,
                                    "max_total_bytes": review_total_limit}

    declared_gaps = contract.get("declared_evidence_gaps", [])
    if not isinstance(declared_gaps, list) or not all(isinstance(item, str) and item.strip() for item in declared_gaps):
        raise _m_errors.ContractError("declared_evidence_gaps must be an array of non-empty strings")
    contract["declared_evidence_gaps"] = list(declared_gaps)


def _validate_contract_deterministic_review(contract):
    deterministic = contract.get("deterministic_review", {})
    if not isinstance(deterministic, dict) \
            or set(deterministic) - {"required_strings", "forbidden_strings", "tsv", "links", "documents"}:
        raise _m_errors.ContractError("deterministic_review accepts required_strings, forbidden_strings, tsv, links and documents")
    for kind in ("required_strings", "forbidden_strings"):
        rules = deterministic.get(kind, [])
        if not isinstance(rules, list):
            raise _m_errors.ContractError(f"deterministic_review.{kind} must be an array")
        for rule in rules:
            if not isinstance(rule, dict) or set(rule) - {"path", "values"}:
                raise _m_errors.ContractError(f"deterministic_review.{kind} entries accept only path and values")
            _m_snapshots.validate_repository_path(rule.get("path"), f"deterministic_review.{kind} path")
            if _m_secret_guard.secret_file_path(rule["path"]) or not _m_snapshots.allowed(rule["path"], contract["allowed_writes"]):
                raise _m_errors.ContractError(f"deterministic_review path is secret or outside allowed_writes: {rule['path']}")
            if not isinstance(rule.get("values"), list) or not rule["values"] \
                    or not all(isinstance(value, str) and value for value in rule["values"]):
                raise _m_errors.ContractError(f"deterministic_review.{kind} values must be non-empty strings")
    tsv_rules = deterministic.get("tsv", [])
    if not isinstance(tsv_rules, list):
        raise _m_errors.ContractError("deterministic_review.tsv must be an array")
    for rule in tsv_rules:
        if not isinstance(rule, dict) or set(rule) - {"path", "columns", "unique_key", "required_columns"}:
            raise _m_errors.ContractError("deterministic_review.tsv entries accept path, columns, unique_key and required_columns")
        _m_snapshots.validate_repository_path(rule.get("path"), "deterministic_review.tsv path")
        if _m_secret_guard.secret_file_path(rule["path"]) or not _m_snapshots.allowed(rule["path"], contract["allowed_writes"]):
            raise _m_errors.ContractError(f"deterministic_review.tsv path is secret or outside allowed_writes: {rule['path']}")
        if type(rule.get("columns")) is not int or rule["columns"] <= 0:
            raise _m_errors.ContractError("deterministic_review.tsv.columns must be positive")
        if not isinstance(rule.get("unique_key"), str) or not rule["unique_key"]:
            raise _m_errors.ContractError("deterministic_review.tsv.unique_key must be non-empty")
        if not isinstance(rule.get("required_columns", []), list) \
                or not all(isinstance(value, str) and value for value in rule.get("required_columns", [])):
            raise _m_errors.ContractError("deterministic_review.tsv.required_columns must be strings")
    link_rules = deterministic.get("links", [])
    if not isinstance(link_rules, list):
        raise _m_errors.ContractError("deterministic_review.links must be an array")
    for rule in link_rules:
        if not isinstance(rule, dict) or set(rule) - {"from", "to"}:
            raise _m_errors.ContractError("deterministic_review.links entries accept only from and to")
        for endpoint in (rule.get("from"), rule.get("to")):
            if not isinstance(endpoint, str) or ":" not in endpoint:
                raise _m_errors.ContractError("deterministic_review.links endpoints must be path:key")
            path, key = endpoint.rsplit(":", 1)
            _m_snapshots.validate_repository_path(path, "deterministic_review.links path")
            if _m_secret_guard.secret_file_path(path) or not _m_snapshots.allowed(path, contract["allowed_writes"]) or not key:
                raise _m_errors.ContractError("deterministic_review.links endpoint is secret, outside writes or lacks a key")

    doc_rules = deterministic.get("documents", [])
    if not isinstance(doc_rules, list):
        raise _m_errors.ContractError("deterministic_review.documents must be an array")
    doc_rule_keys = {"path", "paths", "required_headings", "check_placeholders", "check_links",
                     "check_anchors", "check_fences", "check_refs"}
    for rule in doc_rules:
        if not isinstance(rule, dict) or set(rule) - doc_rule_keys:
            raise _m_errors.ContractError(f"deterministic_review.documents entries accept keys: {sorted(doc_rule_keys)}")
        doc_paths = []
        if rule.get("path") is not None:
            doc_paths.append(rule["path"])
        if rule.get("paths") is not None:
            if not isinstance(rule["paths"], list) or not rule["paths"]:
                raise _m_errors.ContractError("deterministic_review.documents paths must be a non-empty array")
            doc_paths.extend(rule["paths"])
        if not doc_paths:
            raise _m_errors.ContractError("deterministic_review.documents entries require path or paths")
        for doc_path in doc_paths:
            _m_snapshots.validate_repository_path(doc_path, "deterministic_review.documents path")
            if _m_secret_guard.secret_file_path(doc_path):
                raise _m_errors.ContractError(f"deterministic_review.documents path is secret: {doc_path}")
        if rule.get("required_headings") is not None and (
                not isinstance(rule["required_headings"], list)
                or any(not isinstance(h, str) or not h.strip() for h in rule["required_headings"])):
            raise _m_errors.ContractError("deterministic_review.documents required_headings must be non-empty strings")
        for flag_key in ("check_placeholders", "check_links", "check_anchors", "check_fences", "check_refs"):
            if flag_key in rule and type(rule[flag_key]) is not bool:
                raise _m_errors.ContractError(f"deterministic_review.documents {flag_key} must be a boolean")

    contract["deterministic_review"] = deterministic


def _validate_contract_roles(contract, is_workspace, enforce_reviewer_floor):
    labeled_roles = []
    ws_chief_optional = is_workspace and enforce_reviewer_floor is False
    role_names = (("executor", False), ("controller", ws_chief_optional)) if is_workspace \
        else (("controller", False), ("executor", False))
    for role, optional in role_names:
        spec = contract.get(role)
        if spec is None and optional and is_workspace:
            contract.pop("controller", None)
            continue
        if not isinstance(spec, dict):
            raise _m_errors.ContractError(f"{role} must be an object")
        _m_adapters_common.validate_role(spec, role)
        labeled_roles.append((role, spec))
    if is_workspace:
        discovery_spec = contract.get("discovery")
        if not isinstance(discovery_spec, dict):
            raise _m_errors.ContractError("discovery must be an object in workspace_root contracts")
        _m_adapters_common.validate_role(discovery_spec, "discovery")
        labeled_roles.append(("discovery", discovery_spec))
        if enforce_reviewer_floor is not False and not isinstance(contract.get("architect"), dict):
            raise _m_errors.ContractError("architect must be an object in new workspace_root contracts")
    elif enforce_reviewer_floor is not False and contract.get("task_size", "M") in ("M", "L") \
            and not isinstance(contract.get("architect"), dict):
        raise _m_errors.ContractError("architect must be an object in new M and L contracts")
    architect_spec = contract.get("architect")
    if architect_spec is not None:
        if not isinstance(architect_spec, dict):
            raise _m_errors.ContractError("architect must be an object")
        _m_adapters_common.validate_role(architect_spec, "architect")
        if not _m_runtime.offline_fake_enabled() and _m_adapters_common.role_cli(architect_spec, "architect") != "kimi":
            raise _m_errors.ContractError("architect role must use the kimi adapter")
        labeled_roles.append(("architect", architect_spec))
    reviewers = contract.get("reviewers")
    if not isinstance(reviewers, list) or not reviewers:
        raise _m_errors.ContractError("at least one independent reviewer is required")
    reviewer_ids = set()
    homes = [spec["home"] for _label, spec in labeled_roles]
    for reviewer in reviewers:
        if not isinstance(reviewer, dict) or not isinstance(reviewer.get("id"), str) or not _m_adapters_common.IDENTIFIER.fullmatch(reviewer["id"]):
            raise _m_errors.ContractError("each reviewer needs an id matching [A-Za-z0-9._-]")
        folded_id = reviewer["id"].casefold()
        if folded_id in reviewer_ids:
            raise _m_errors.ContractError(f"duplicate reviewer id ignoring case: {reviewer['id']}")
        reviewer_ids.add(folded_id)
        reviewer.setdefault("max_calls", 10)
        _m_adapters_common.validate_role(reviewer, f"reviewer {reviewer['id']}", reviewer=True)
        homes.append(reviewer["home"])
        if not isinstance(reviewer.get("requirements"), str) or not reviewer["requirements"].strip():
            raise _m_errors.ContractError(f"reviewer {reviewer['id']} needs explicit requirements")
        if reviewer.get("required", True) is not True:
            raise _m_errors.ContractError("schema 2 requires every configured reviewer to pass")
        if type(reviewer.get("timeout_seconds", 600)) is not int or reviewer.get("timeout_seconds", 600) <= 0:
            raise _m_errors.ContractError(f"reviewer {reviewer['id']}.timeout_seconds must be positive")
        if type(reviewer.get("max_calls", 10)) is not int or reviewer.get("max_calls", 10) <= 0:
            raise _m_errors.ContractError(f"reviewer {reviewer['id']}.max_calls must be positive")
        labeled_roles.append((f"reviewer {reviewer['id']}", reviewer))
    default_home_probs = _m_adapters_common.default_cli_home_problems(contract)
    if default_home_probs and enforce_reviewer_floor is not False:
        raise _m_errors.ContractError("\n".join(default_home_probs))
    non_pi_homes = [spec["home"] for label, spec in labeled_roles if _m_adapters_common.role_cli(spec, label) != "pi"]
    _m_adapters_common.validate_distinct_homes(non_pi_homes)
    return labeled_roles, reviewers


def _validate_contract_budgets(contract, is_workspace):
    budgets = contract.get("budgets")
    if not isinstance(budgets, dict):
        raise _m_errors.ContractError("budgets must be an object")
    budget_defaults = [("controller_turns", 80, 1000), ("executor_turns", 80, 1000),
                       ("reviewer_calls", 40, 1000), ("check_invocations", 400, 100000),
                       ("wall_seconds", 14400, 259200)]
    if is_workspace:
        budget_defaults.append(("discovery_turns", 20, 1000))
    for key, default, maximum in budget_defaults:
        budgets.setdefault(key, default)
        if type(budgets.get(key)) is not int or not 0 < budgets[key] <= maximum:
            raise _m_errors.ContractError(f"budgets.{key} must be an integer in 1..{maximum}")
    if "architect_turns" in budgets and (
            type(budgets["architect_turns"]) is not int or not 0 < budgets["architect_turns"] <= 1000):
        raise _m_errors.ContractError("budgets.architect_turns must be an integer in 1..1000")
    if "max_attempts_per_checkpoint" in budgets \
            and (type(budgets["max_attempts_per_checkpoint"]) is not int
                 or not 1 <= budgets["max_attempts_per_checkpoint"] <= 100):
        raise _m_errors.ContractError("budgets.max_attempts_per_checkpoint must be an integer in 1..100")
    for key in ("max_total_tokens", "max_input_tokens", "max_output_tokens"):
        if key in budgets and (type(budgets[key]) is not int or budgets[key] <= 0):
            raise _m_errors.ContractError(f"budgets.{key} must be a positive integer")
    if "max_cost_usd" in budgets:
        _m_adapters_common.positive_decimal(budgets["max_cost_usd"], "budgets.max_cost_usd")
        if not _m_runtime.offline_fake_enabled():
            raise _m_errors.ContractError("cost ceilings are unsupported by the real CLI usage records; use provider-side limits")


def _validate_contract_authorizations_and_floor(contract, checks, labeled_roles, reviewers, task_size,
                                               enforce_reviewer_floor):
    authorizations = contract.get("authorized_external_actions", [])
    if not isinstance(authorizations, list) or not all(isinstance(x, str) for x in authorizations):
        raise _m_errors.ContractError("authorized_external_actions must be an array of exact action strings")
    calls = [(label.split()[0], label.split()[1] if " " in label else "", spec)
             for label, spec in labeled_roles]
    calls += [("check", check["id"], check) for check in checks]
    for kind, name, spec in calls:
        action = _m_adapters_common.role_action(kind, name, spec) if kind != "check" else _m_contract.canonical_check_action(spec)
        required = kind != "check" or spec.get("external_call", True) or bool(spec.get("env"))
        if required and action not in authorizations:
            raise _m_errors.ContractError(f"external call is not explicitly authorized; add exact action: {action}")
        if kind != "check" and not _m_runtime.offline_fake_enabled():
            _m_adapters_common.validate_provider_access(spec, f"{kind} {name}".strip())
    for source_entry in contract.get("sources") or []:
        if source_entry["kind"] == "command":
            action = _m_sources.canonical_source_action(source_entry)
            if action not in authorizations:
                raise _m_errors.ContractError(f"source fetch command is not explicitly authorized; add exact action: {action}")
    if enforce_reviewer_floor is None:
        enforce_reviewer_floor = not _m_runtime.offline_fake_enabled()
    profile_for_floor = None
    if enforce_reviewer_floor is not False:
        profile_for_floor = _m_contract._load_operator_profile_checked().get("profile")
    if enforce_reviewer_floor:
        gaps = _m_contract.required_reviewer_gaps(reviewers, task_size, profile=profile_for_floor,
                                      executor_spec=contract.get("executor"))
        if profile_for_floor:
            gaps.extend(sd_operator_profile.role_floor_gaps(contract, profile_for_floor))
        if gaps:
            raise _m_errors.ContractError("missing mandatory reviewers or profile floor: " + "; ".join(gaps))


def validate_contract(source, base_dir=None, enforce_reviewer_floor=None):
    if not isinstance(source, dict) or source.get("schema_version") != _m_runtime.SCHEMA_VERSION:
        raise _m_errors.ContractError(f"schema_version must be {_m_runtime.SCHEMA_VERSION}")
    _m_secret_guard.check_no_secrets(source)
    contract = copy.deepcopy(source)
    is_workspace, repository = _m_contract._validate_contract_repo_and_writes(contract, base_dir)
    checks, ids = _m_contract._validate_contract_dod_and_policies(contract, is_workspace, base_dir)
    _m_contract._validate_contract_executor_context(contract, repository)
    _m_contract._validate_contract_review_context(contract, repository)
    _m_contract._validate_contract_deterministic_review(contract)
    labeled_roles, reviewers = _m_contract._validate_contract_roles(contract, is_workspace, enforce_reviewer_floor)
    _m_contract._validate_contract_budgets(contract, is_workspace)
    _m_contract._validate_contract_authorizations_and_floor(
        contract, checks, labeled_roles, reviewers, contract["task_size"], enforce_reviewer_floor)
    return contract


def commit_title_trace_violations(title, repo_rel, run_id=None, state_dir=None):
    if not isinstance(title, str) or not title.strip():
        return []
    values = [sd_publication_boundary.SKILL_NAME_MARKER]
    if isinstance(state_dir, str) and state_dir:
        values.extend([state_dir, os.path.realpath(state_dir)])
    if isinstance(run_id, str) and run_id:
        values.append(run_id)
    return sd_publication_boundary.find_process_traces(values, [], [(repo_rel, title)])


def _check_targets_other_repo(check, rel, inventory):
    target = (check or {}).get("repo")
    if target in _m_check_templates.WORKSPACE_CHECK_REPO_VALUES:
        return False
    resolved = _m_runtime.resolve_repo_name(target, inventory) or target
    return resolved != rel


def _validate_check_params(params, rel):
    if params is None:
        return {}
    if not isinstance(params, dict) or any(not isinstance(k, str) for k in params):
        raise _m_errors.ContractError(f"check_params must be an object of typed parameter values for {rel}")
    bad = sorted(set(params) & _m_check_templates.CHECK_PARAM_FORBIDDEN_KEYS)
    if bad:
        raise _m_errors.ContractError(f"check_params must not supply free command fields {bad} for {rel}")
    for key, val in params.items():
        if not isinstance(val, (str, int, bool)) or isinstance(val, float):
            raise _m_errors.ContractError(f"check_params.{key} must be a string, integer or boolean for {rel}")
    return dict(params)


def _default_check_templates():
    info = _m_contract._load_operator_profile_checked()
    return sd_check_templates.merged_check_templates(info.get("profile") or {})


def resolve_repo_row_checks(rel, row_checks, top_checks, check_ids, declared_checks, workspace_root,
                            inventory, templates=None, check_template=None, check_params=None):
    params = _m_contract._validate_check_params(check_params, rel)
    if check_template is not None and (not isinstance(check_template, str) or not check_template.strip()):
        raise _m_errors.ContractError(f"check_template must be a non-empty template name for {rel}")
    all_map = {c["id"]: c for c in (declared_checks or []) if isinstance(c, dict) and c.get("id")}
    for cid in check_ids or ():
        if cid not in all_map:
            all_map[cid] = {"id": cid}

    def known_good(cid):
        return cid in all_map and not _m_contract._check_targets_other_repo(all_map[cid], rel, inventory)

    if declared_checks is None:
        chosen = list(row_checks) if isinstance(row_checks, list) and row_checks else (
            list(top_checks) if isinstance(top_checks, list) and top_checks else sorted(check_ids)[:1])
        return chosen, [], False

    if isinstance(row_checks, list):
        explicit = sorted({c for c in row_checks if isinstance(c, str) and known_good(c)})
        if explicit:
            return explicit, [], False
    if isinstance(top_checks, list):
        from_top = sorted({c for c in top_checks if isinstance(c, str) and known_good(c)})
        if from_top:
            return from_top, [], False
    repo_declared = sorted(c["id"] for c in all_map.values()
                           if not c.get("generated") and c.get("repo") not in _m_check_templates.WORKSPACE_CHECK_REPO_VALUES
                           and (_m_runtime.resolve_repo_name(c.get("repo"), inventory) or c.get("repo")) == rel)
    if repo_declared:
        return sorted(set(repo_declared)), [], False

    tpls = templates if templates is not None else _m_contract._default_check_templates()
    repo_abs = os.path.join(workspace_root, rel)
    chosen_tpl = sd_check_templates.choose_template_for_repo(
        repo_abs, tpls, check_template.strip() if isinstance(check_template, str) else None, params)
    if chosen_tpl:
        check = sd_check_templates.render_template_check(rel, chosen_tpl, tpls[chosen_tpl], params, repo_abs)
        if check:
            return [check["id"]], [check], False
    return [], [], True


def _validate_row_check_choice(c, rel, all_map, check_ids, inventory):
    if not isinstance(c, str) or c not in all_map:
        raise _m_errors.ContractError(f"unknown check id {c!r} for {rel}; declare checks in the contract or omit checks "
                            "so the launcher can build one from a check template")
    check = all_map[c]
    if _m_contract._check_targets_other_repo(check, rel, inventory):
        target = _m_runtime.resolve_repo_name(check.get("repo"), inventory) or check.get("repo")
        raise _m_errors.ContractError(f"check {c} targets repo {target}, which is outside row repository {rel} scope; "
                            f"never assign a check of another repository to {rel}")
