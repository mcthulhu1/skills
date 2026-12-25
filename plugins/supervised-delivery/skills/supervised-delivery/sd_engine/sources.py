"""Specification, rule and source intake, validation and loading."""

import hashlib
import os
import re
import sys

from sd_engine.adapters import common as _m_adapters_common
from sd_engine import errors as _m_errors
from sd_engine import files as _m_files
from sd_engine import process as _m_process
from sd_engine import runtime as _m_runtime
from sd_engine import secret_guard as _m_secret_guard
from sd_engine import snapshots as _m_snapshots
_m_sources = sys.modules[__name__]



SPEC_SOURCE_MAX_FILE_BYTES = 512 * 1024


SPEC_SOURCE_MAX_TOTAL_BYTES = 256 * 1024


def load_spec_sources(spec_paths, base_dir=None):
    if not isinstance(spec_paths, list) \
            or any(not isinstance(path, str) or not path.strip() for path in spec_paths):
        raise _m_errors.ContractError("spec_paths must be an array of non-empty strings")
    sources = []
    total = 0
    for declared in spec_paths:
        expanded = os.path.expanduser(declared)
        candidate = expanded if os.path.isabs(expanded) else os.path.join(base_dir or os.getcwd(), expanded)
        if os.path.islink(candidate):
            raise _m_errors.ContractError(f"spec_paths entry must not be a symlink: {declared}")
        absolute = os.path.realpath(os.path.abspath(candidate))
        if _m_secret_guard.secret_file_path(absolute):
            raise _m_errors.ContractError(f"spec_paths entry must not be a common secret file: {declared}")
        if not os.path.isfile(absolute):
            raise _m_errors.ContractError(f"spec_paths entry is not a regular file: {declared}")
        size = os.path.getsize(absolute)
        if size > _m_sources.SPEC_SOURCE_MAX_FILE_BYTES:
            raise _m_errors.ContractError(f"spec_paths file exceeds {_m_sources.SPEC_SOURCE_MAX_FILE_BYTES} bytes: {declared}")
        total += size
        if total > _m_sources.SPEC_SOURCE_MAX_TOTAL_BYTES:
            raise _m_errors.ContractError(f"spec_paths total size exceeds {_m_sources.SPEC_SOURCE_MAX_TOTAL_BYTES} bytes")
        with open(absolute, "rb") as stream:
            raw = stream.read(_m_sources.SPEC_SOURCE_MAX_FILE_BYTES + 1)
        if len(raw) > _m_sources.SPEC_SOURCE_MAX_FILE_BYTES:
            raise _m_errors.ContractError(f"spec_paths file exceeds {_m_sources.SPEC_SOURCE_MAX_FILE_BYTES} bytes: {declared}")
        try:
            text = raw.decode("utf-8")
        except UnicodeDecodeError as exc:
            raise _m_errors.ContractError(f"spec_paths file is not valid UTF-8: {declared}") from exc
        sources.append({"path": declared, "sha256": hashlib.sha256(raw).hexdigest(), "content": text})
    return sources


SOURCE_ADAPTER_MAX_BYTES = 16 * 1024 * 1024


SOURCE_COMMAND_DEFAULT_MAX_BYTES = 1024 * 1024


SOURCE_COMMAND_MAX_BYTES = 4 * 1024 * 1024


RULE_SOURCE_MAX_FILE_BYTES = 256 * 1024


RULE_SOURCE_MAX_TOTAL_BYTES = 1024 * 1024


def canonical_source_action(entry):
    payload = {"command": list(entry["command"]),
               "timeout_seconds": entry["timeout_seconds"]}
    if entry.get("cwd"):
        payload["cwd"] = entry["cwd"]
    return _m_runtime.canonical_action("source", entry["id"], payload)


def validate_sources(sources, base_dir=None, default_source_max_bytes=None):
    default_cap = default_source_max_bytes if default_source_max_bytes is not None else _m_sources.SOURCE_COMMAND_DEFAULT_MAX_BYTES
    if not isinstance(sources, list):
        raise _m_errors.ContractError("sources must be an array of source adapter objects")
    normalized = []
    seen_ids = set()
    for index, entry in enumerate(sources):
        if not isinstance(entry, dict):
            raise _m_errors.ContractError(f"sources[{index}] must be an object")
        kind = entry.get("kind")
        label = f"sources[{index}]"
        if kind == "local_files":
            allowed_keys = {"kind", "paths", "max_file_bytes", "max_total_bytes", "id", "source_ref"}
            if set(entry) - allowed_keys:
                raise _m_errors.ContractError(f"{label} local_files has unsupported keys: {sorted(set(entry) - allowed_keys)}")
            sid = entry.get("id", f"local-files-{index}")
            if not isinstance(sid, str) or not _m_adapters_common.IDENTIFIER.fullmatch(sid):
                raise _m_errors.ContractError(f"{label} id must match [A-Za-z0-9][A-Za-z0-9._-]{{0,63}}")
            paths = entry.get("paths")
            if not isinstance(paths, list) or not paths \
                    or any(not isinstance(p, str) or not p.strip() for p in paths):
                raise _m_errors.ContractError(f"{label}.paths must be a non-empty array of non-empty strings")
            max_file = _m_runtime._positive_bounded_int(entry.get("max_file_bytes", _m_sources.SPEC_SOURCE_MAX_FILE_BYTES),
                                             f"{label}.max_file_bytes", 1, _m_sources.SPEC_SOURCE_MAX_FILE_BYTES)
            max_total = _m_runtime._positive_bounded_int(entry.get("max_total_bytes", _m_sources.SPEC_SOURCE_MAX_TOTAL_BYTES),
                                              f"{label}.max_total_bytes", 1, _m_sources.SPEC_SOURCE_MAX_TOTAL_BYTES)
            item = {"kind": kind, "id": sid, "paths": list(paths),
                    "max_file_bytes": max_file, "max_total_bytes": max_total}
        elif kind == "command":
            allowed_keys = {"kind", "id", "source_ref", "command", "timeout_seconds", "max_output_bytes",
                            "source_max_bytes", "cwd"}
            if set(entry) - allowed_keys:
                raise _m_errors.ContractError(f"{label} command has unsupported keys: {sorted(set(entry) - allowed_keys)}")
            sid = entry.get("id")
            if not isinstance(sid, str) or not _m_adapters_common.IDENTIFIER.fullmatch(sid):
                raise _m_errors.ContractError(f"{label} command id must be a non-empty identifier")
            command = list(entry.get("command")) if isinstance(entry.get("command"), list) else entry.get("command")
            _m_adapters_common.validate_command(command, f"{label} command {sid}", agent=False)
            if "max_output_bytes" in entry and "source_max_bytes" in entry \
                    and entry["max_output_bytes"] != entry["source_max_bytes"]:
                raise _m_errors.ContractError(f"{label} max_output_bytes and source_max_bytes must match when both set")
            raw_cap = entry.get("source_max_bytes", entry.get("max_output_bytes", default_cap))
            item = {"kind": kind, "id": sid, "command": list(command),
                    "timeout_seconds": _m_runtime._positive_bounded_int(entry.get("timeout_seconds", 300),
                                                           f"{label}.timeout_seconds", 1, 3600),
                    "max_output_bytes": _m_runtime._positive_bounded_int(raw_cap, f"{label}.source_max_bytes",
                                                             1, _m_sources.SOURCE_COMMAND_MAX_BYTES)}
            if "cwd" in entry:
                if not isinstance(entry["cwd"], str) or not entry["cwd"].strip():
                    raise _m_errors.ContractError(f"{label}.cwd must be a non-empty relative path string")
                cwd_expanded = os.path.expanduser(entry["cwd"].strip()).replace("\\", "/")
                cwd_norm = os.path.normpath(cwd_expanded).replace("\\", "/")
                if cwd_expanded.startswith("/") or cwd_norm == ".." or cwd_norm.startswith("../") \
                        or cwd_norm.startswith("~"):
                    raise _m_errors.ContractError(f"{label}.cwd must be relative inside the contract directory")
                item["cwd"] = cwd_norm
        elif kind == "mcp_bridge":
            allowed_keys = {"kind", "id", "source_ref", "input_file", "expected_sha256", "max_output_bytes"}
            if set(entry) - allowed_keys:
                raise _m_errors.ContractError(f"{label} mcp_bridge has unsupported keys: {sorted(set(entry) - allowed_keys)}")
            sid = entry.get("id")
            if not isinstance(sid, str) or not _m_adapters_common.IDENTIFIER.fullmatch(sid):
                raise _m_errors.ContractError(f"{label} mcp_bridge id must be a non-empty identifier")
            if not isinstance(entry.get("input_file"), str) or not entry["input_file"].strip():
                raise _m_errors.ContractError(f"{label}.input_file must be a non-empty path string")
            expected = entry.get("expected_sha256")
            if expected is not None and (not isinstance(expected, str) or not re.fullmatch(r"[0-9a-f]{64}", expected)):
                raise _m_errors.ContractError(f"{label}.expected_sha256 must be 64 lowercase hex characters")
            item = {"kind": kind, "id": sid, "input_file": entry["input_file"],
                    "max_output_bytes": _m_runtime._positive_bounded_int(entry.get("max_output_bytes", _m_sources.SOURCE_ADAPTER_MAX_BYTES),
                                                            f"{label}.max_output_bytes", 1, _m_runtime.MAX_CAPTURE_BYTES)}
            if expected is not None:
                item["expected_sha256"] = expected
        else:
            raise _m_errors.ContractError(f"{label}.kind must be one of local_files, command, mcp_bridge")
        if "source_ref" in entry:
            if not isinstance(entry["source_ref"], str) or not entry["source_ref"].strip():
                raise _m_errors.ContractError(f"{label}.source_ref must be a non-empty string when present")
            item["source_ref"] = entry["source_ref"]
        if sid in seen_ids:
            raise _m_errors.ContractError(f"duplicate source adapter id: {sid}")
        seen_ids.add(sid)
        normalized.append(item)
    return normalized


def _resolve_adapter_path(path, base_dir):
    expanded = os.path.expanduser(path)
    candidate = expanded if os.path.isabs(expanded) else os.path.join(base_dir or os.getcwd(), expanded)
    return candidate


def _decode_source_bytes(raw, label, max_bytes, require_nonempty=False):
    if len(raw) > max_bytes:
        raise _m_errors.ContractError(f"{label} exceeds {max_bytes} bytes")
    if require_nonempty and not raw:
        raise _m_errors.ContractError(f"{label} produced empty content")
    try:
        text = raw.decode("utf-8")
    except UnicodeDecodeError as exc:
        raise _m_errors.ContractError(f"{label} is not valid UTF-8") from exc
    if _m_secret_guard.contains_environment_secret(text):
        raise _m_errors.ContractError(f"{label} contains environment secret values; refusing to persist source")
    return text


def original_contract_base_dir(state, fallback_dir):
    path = (state or {}).get("contract_path")
    if isinstance(path, str) and path and os.path.isabs(path):
        return os.path.dirname(os.path.realpath(path))
    return fallback_dir


def legacy_spec_records(legacy_specs):
    return [{"source_id": f"spec-path-{index}", "adapter_kind": "legacy_spec_paths",
             "source_ref": item["path"], "verbatim_path": item["path"],
             "content_sha256": item["sha256"],
             "byte_size": len(item["content"].encode("utf-8")), "retrieved_at": _m_runtime.utcnow()}
            for index, item in enumerate(legacy_specs or [])]


def allowed_initial_state_names(contract):
    names = {"run.lock", "executor.lock"}
    for entry in (contract or {}).get("sources") or []:
        if entry.get("kind") == "mcp_bridge":
            raw_in = os.path.expanduser(entry.get("input_file") or "")
            norm = os.path.normpath(raw_in)
            if raw_in and not os.path.isabs(raw_in) and norm != ".." and not norm.startswith(".." + os.sep):
                names.add(norm.split(os.sep)[0])
    return names


def ingest_sources(sources, base_dir, state_dir, authorized_actions, timeout_fn=None):
    spec_sources = []
    records = []
    sources = sources or []
    if not sources:
        return spec_sources, records
    adapter_dir = os.path.join(state_dir, "spec-sources")
    os.makedirs(adapter_dir, mode=0o700, exist_ok=True)
    os.chmod(adapter_dir, 0o700)
    source_home = os.path.join(state_dir, "source-home")
    for entry in sources:
        sid = entry["id"]
        kind = entry["kind"]
        now = _m_runtime.utcnow()
        if kind == "local_files":
            entry_total = 0
            for declared in entry["paths"]:
                candidate = _m_sources._resolve_adapter_path(declared, base_dir)
                if os.path.islink(candidate):
                    raise _m_errors.ContractError(f"local_files source must not be a symlink: {declared}")
                absolute = os.path.realpath(os.path.abspath(candidate))
                if _m_secret_guard.secret_file_path(absolute):
                    raise _m_errors.ContractError(f"local_files source is a secret path: {declared}")
                if not os.path.isfile(absolute):
                    raise _m_errors.ContractError(f"local_files source is not a regular file: {declared}")
                size = os.path.getsize(absolute)
                if size > entry["max_file_bytes"]:
                    raise _m_errors.ContractError(f"local_files source exceeds max_file_bytes: {declared}")
                entry_total += size
                if entry_total > entry["max_total_bytes"]:
                    raise _m_errors.ContractError(f"local_files entry exceeds max_total_bytes for source {sid}")
                with open(absolute, "rb") as stream:
                    raw = stream.read(entry["max_file_bytes"] + 1)
                text = _m_sources._decode_source_bytes(raw, f"local_files {declared}", entry["max_file_bytes"])
                digest = hashlib.sha256(raw).hexdigest()
                spec_sources.append({"path": declared, "sha256": digest, "content": text})
                records.append({"source_id": sid, "adapter_kind": kind,
                                "source_ref": entry.get("source_ref") or declared,
                                "verbatim_path": absolute, "content_sha256": digest,
                                "byte_size": len(raw), "retrieved_at": now})
        elif kind == "command":
            action = _m_sources.canonical_source_action(entry)
            if action not in (authorized_actions or []):
                raise _m_errors.ContractError(f"source fetch command is not explicitly authorized: {action}")
            work_dir = os.path.join(adapter_dir, sid + "-fetch")
            os.makedirs(work_dir, mode=0o700, exist_ok=True)
            stdout_path = os.path.join(work_dir, "stdout.bin")
            stderr_path = os.path.join(work_dir, "stderr.log")
            timeout = entry["timeout_seconds"]
            if timeout_fn is not None:
                timeout = min(timeout, timeout_fn())
            base_real = os.path.realpath(base_dir or os.getcwd())
            work_cwd = os.path.realpath(os.path.join(base_real, entry.get("cwd") or ""))
            if not os.path.isdir(work_cwd):
                raise _m_errors.ContractError(f"command source {sid} cwd is not a directory: {entry.get('cwd')}")
            if entry.get("cwd"):
                _m_files.ensure_inside(work_cwd, base_real, "command source cwd")
            result = _m_process.run_process(entry["command"], work_cwd, stdout_path, stderr_path,
                                 timeout, lock_fd=None, home=None, raw_output=True)
            if result.get("exit_code") != 0 or result.get("timed_out") or result.get("output_truncated"):
                raise _m_errors.ContractError(f"command source {sid} failed: exit={result.get('exit_code')} "
                                    f"timed_out={result.get('timed_out')}")
            with open(stdout_path, "rb") as stream:
                raw = stream.read(entry["max_output_bytes"] + 1)
            text = _m_sources._decode_source_bytes(raw, f"command source {sid}", entry["max_output_bytes"], require_nonempty=True)
            snapshot_path = os.path.join(adapter_dir, f"{sid}.txt")
            _m_files.atomic_write(snapshot_path, text)
            os.chmod(snapshot_path, 0o600)
            digest = hashlib.sha256(raw).hexdigest()
            spec_sources.append({"path": snapshot_path, "sha256": digest, "content": text})
            records.append({"source_id": sid, "adapter_kind": kind,
                            "source_ref": entry.get("source_ref") or f"command:{sid}",
                            "verbatim_path": snapshot_path, "content_sha256": digest,
                            "byte_size": len(raw), "retrieved_at": now})
        elif kind == "mcp_bridge":
            expanded_in = os.path.expanduser(entry["input_file"])
            candidate = expanded_in if os.path.isabs(expanded_in) else os.path.join(state_dir, expanded_in)
            if os.path.islink(candidate):
                raise _m_errors.ContractError(f"mcp_bridge input_file must not be a symlink: {entry['input_file']}")
            absolute_in = os.path.realpath(os.path.abspath(candidate))
            if not os.path.isabs(expanded_in):
                _m_files.ensure_inside(absolute_in, os.path.realpath(os.path.abspath(state_dir)), "mcp_bridge input_file")
            if _m_secret_guard.secret_file_path(absolute_in) or _m_secret_guard.secret_file_path(entry["input_file"]):
                raise _m_errors.ContractError(f"mcp_bridge input_file is a secret path: {entry['input_file']}")
            if not os.path.isfile(absolute_in):
                raise _m_errors.ContractError(f"mcp_bridge input_file is missing: {entry['input_file']}")
            size = os.path.getsize(absolute_in)
            if size > entry["max_output_bytes"]:
                raise _m_errors.ContractError(f"mcp_bridge input exceeds max_output_bytes for {sid}")
            with open(absolute_in, "rb") as stream:
                raw = stream.read(entry["max_output_bytes"] + 1)
            if entry.get("expected_sha256") and hashlib.sha256(raw).hexdigest() != entry["expected_sha256"]:
                raise _m_errors.ContractError(f"mcp_bridge expected_sha256 mismatch for source {sid}")
            text = _m_sources._decode_source_bytes(raw, f"mcp_bridge source {sid}", entry["max_output_bytes"],
                                        require_nonempty=True)
            snapshot_path = os.path.join(adapter_dir, f"{sid}.txt")
            _m_files.atomic_write(snapshot_path, text)
            os.chmod(snapshot_path, 0o600)
            digest = hashlib.sha256(raw).hexdigest()
            spec_sources.append({"path": snapshot_path, "sha256": digest, "content": text})
            records.append({"source_id": sid, "adapter_kind": kind,
                            "source_ref": entry.get("source_ref") or entry["input_file"],
                            "verbatim_path": snapshot_path, "content_sha256": digest,
                            "byte_size": len(raw), "retrieved_at": now})
    return spec_sources, records


def validate_workspace_config(raw, check_ids=None):
    if raw is None:
        raw = {}
    if not isinstance(raw, dict):
        raise _m_errors.ContractError("workspace_config must be an object")
    allowed_keys = {"dead_repo_names", "excluded_repo_paths", "required_coverage_repos",
                    "required_coverage_spec_items", "rule_files", "branch_required_template",
                    "default_base_branch", "max_discovery_protocol_retries", "spec_gap_policy",
                    "repo_scan_depth", "max_scan_depth", "exclude_dirs", "excluded_repos",
                    "source_max_bytes", "wave_gate_checks", "max_parallel_discovery", "discovery_lane_split"}
    unknown = set(raw) - allowed_keys
    if unknown:
        raise _m_errors.ContractError(f"workspace_config has unsupported keys: {sorted(unknown)}")
    if "max_scan_depth" in raw and "repo_scan_depth" in raw \
            and raw["max_scan_depth"] != raw["repo_scan_depth"]:
        raise _m_errors.ContractError("workspace_config.max_scan_depth and repo_scan_depth must match when both set")
    normalized = {}
    for key in ("dead_repo_names", "excluded_repo_paths", "excluded_repos", "exclude_dirs", "required_coverage_repos"):
        items = raw.get(key, [])
        if not isinstance(items, list):
            raise _m_errors.ContractError(f"workspace_config.{key} must be an array")
        cleaned_list = []
        for item in items:
            cleaned = _m_snapshots._relative_workspace_entry(item, f"workspace_config.{key}", allow_secret=True)
            if cleaned not in cleaned_list:
                cleaned_list.append(cleaned)
        normalized[key] = cleaned_list
    if "source_max_bytes" in raw:
        normalized["source_max_bytes"] = _m_runtime._positive_bounded_int(
            raw["source_max_bytes"], "workspace_config.source_max_bytes", 1, _m_sources.SOURCE_COMMAND_MAX_BYTES)
    for key in ("required_coverage_spec_items",):
        items = raw.get(key, [])
        if not isinstance(items, list) or any(not isinstance(i, str) or not i.strip() for i in items):
            raise _m_errors.ContractError(f"workspace_config.{key} must be an array of non-empty strings")
        normalized[key] = list(dict.fromkeys(i.strip() for i in items))
    rule_files = raw.get("rule_files", [])
    if not isinstance(rule_files, list):
        raise _m_errors.ContractError("workspace_config.rule_files must be an array of relative paths")
    normalized["rule_files"] = []
    for item in rule_files:
        cleaned = _m_snapshots._relative_workspace_entry(item, "workspace_config.rule_files")
        if cleaned not in normalized["rule_files"]:
            normalized["rule_files"].append(cleaned)
    template = raw.get("branch_required_template",
                       "In repository {{service}} create or switch to branch {{expected_branch}} (base {{base_branch}})")
    if not isinstance(template, str) or not template.strip():
        raise _m_errors.ContractError("workspace_config.branch_required_template must be a non-empty string")
    normalized["branch_required_template"] = template
    if "default_base_branch" in raw:
        if not isinstance(raw["default_base_branch"], str) or not raw["default_base_branch"].strip():
            raise _m_errors.ContractError("workspace_config.default_base_branch must be a non-empty string")
        normalized["default_base_branch"] = raw["default_base_branch"].strip()
    normalized["max_discovery_protocol_retries"] = _m_runtime._positive_bounded_int(
        raw.get("max_discovery_protocol_retries", 3), "workspace_config.max_discovery_protocol_retries", 0, 20)
    policy = raw.get("spec_gap_policy", "proceed")
    if policy not in ("proceed", "require_assumptions"):
        raise _m_errors.ContractError("workspace_config.spec_gap_policy must be proceed or require_assumptions")
    normalized["spec_gap_policy"] = policy
    depth = _m_runtime._positive_bounded_int(raw.get("max_scan_depth", raw.get("repo_scan_depth", 3)),
                                  "workspace_config.max_scan_depth", 1, 8)
    normalized["repo_scan_depth"] = depth
    normalized["max_scan_depth"] = depth
    wave_checks = raw.get("wave_gate_checks", [])
    if not isinstance(wave_checks, list) or any(not isinstance(c, str) or not c for c in wave_checks):
        raise _m_errors.ContractError("workspace_config.wave_gate_checks must be an array of check ids")
    if check_ids is not None:
        unknown_checks = sorted(set(wave_checks) - set(check_ids))
        if unknown_checks:
            raise _m_errors.ContractError(f"workspace_config.wave_gate_checks reference unknown check ids: {unknown_checks}")
    normalized["wave_gate_checks"] = list(dict.fromkeys(wave_checks))
    mpd = raw.get("max_parallel_discovery", 2)
    if type(mpd) is not int or mpd not in (1, 2):
        raise _m_errors.ContractError("workspace_config.max_parallel_discovery must be 1 or 2")
    normalized["max_parallel_discovery"] = mpd
    if "discovery_lane_split" in raw:
        split = raw["discovery_lane_split"]
        if not isinstance(split, list) or not 1 <= len(split) <= 2 \
                or any(not isinstance(g, list) or not g or any(not isinstance(r, str) or not r.strip() for r in g)
                       for g in split):
            raise _m_errors.ContractError("workspace_config.discovery_lane_split must be 1 or 2 non-empty arrays of repo names")
        normalized["discovery_lane_split"] = [[r.strip() for r in g] for g in split]
    return normalized


def ingest_rule_sources(rule_files, workspace_root):
    sources = []
    total = 0
    for rel in rule_files or []:
        candidate = os.path.join(workspace_root, rel)
        if os.path.islink(candidate):
            raise _m_errors.ContractError(f"rule_files entry must not be a symlink: {rel}")
        absolute = os.path.realpath(candidate)
        _m_files.ensure_inside(absolute, workspace_root, "rule file")
        if _m_secret_guard.secret_file_path(rel):
            raise _m_errors.ContractError(f"rule_files entry is a secret file: {rel}")
        if not os.path.isfile(absolute):
            raise _m_errors.ContractError(f"rule_files entry is not a regular file: {rel}")
        size = os.path.getsize(absolute)
        if size > _m_sources.RULE_SOURCE_MAX_FILE_BYTES:
            raise _m_errors.ContractError(f"rule_files entry exceeds {_m_sources.RULE_SOURCE_MAX_FILE_BYTES} bytes: {rel}")
        total += size
        if total > _m_sources.RULE_SOURCE_MAX_TOTAL_BYTES:
            raise _m_errors.ContractError(f"rule_files total exceeds {_m_sources.RULE_SOURCE_MAX_TOTAL_BYTES} bytes")
        with open(absolute, "rb") as stream:
            raw = stream.read(_m_sources.RULE_SOURCE_MAX_FILE_BYTES + 1)
        try:
            text = raw.decode("utf-8")
        except UnicodeDecodeError as exc:
            raise _m_errors.ContractError(f"rule_files entry is not valid UTF-8: {rel}") from exc
        sources.append({"path": rel, "sha256": hashlib.sha256(raw).hexdigest(), "content": text})
    return sources
