"""Codex CLI stream parsing, rollout identity verification and delegation metrics."""

import hashlib
import json
import os
import sys
import uuid

_m_adapters_codex = sys.modules[__name__]
from sd_engine import errors as _m_errors
from sd_engine import runtime as _m_runtime
from sd_engine import snapshots as _m_snapshots



def parse_codex_bytes(data, last_message_bytes):
    events = []
    try:
        for line in data.decode("utf-8").splitlines():
            if line.strip():
                events.append(json.loads(line))
    except (UnicodeDecodeError, json.JSONDecodeError) as exc:
        raise _m_errors.DeliveryError("Codex returned malformed JSONL; see the saved stdout log") from exc
    started = [event for event in events if isinstance(event, dict) and event.get("type") == "thread.started"]
    if len(started) != 1:
        raise _m_errors.DeliveryError("Codex JSONL needs exactly one thread.started event")
    thread_id = started[0].get("thread_id")
    try:
        valid_thread = str(uuid.UUID(thread_id)) == thread_id.lower()
    except (ValueError, AttributeError):
        valid_thread = False
    if not valid_thread:
        raise _m_errors.DeliveryError("Codex thread.started needs a valid UUID thread_id")
    failures = [event for event in events if isinstance(event, dict)
                and event.get("type") in ("turn.failed", "error")]
    completions = sum(isinstance(event, dict) and event.get("type") == "turn.completed" for event in events)
    try:
        message = last_message_bytes.decode("utf-8")
    except UnicodeDecodeError as exc:
        raise _m_errors.DeliveryError("Codex last-message file is not valid UTF-8") from exc
    completed_events = [event for event in events if isinstance(event, dict) and event.get("type") == "turn.completed"]
    usage = completed_events[-1].get("usage") if completed_events else None
    return thread_id, {"result": message, "is_error": bool(failures), "failure_events": failures,
                       "completed": completions == 1, "usage": usage}


def read_jsonl_bounded(path, limit=_m_runtime.MAX_SESSION_BYTES):
    _m_runtime.check_deadline()
    if not os.path.isfile(path) or os.path.getsize(path) > limit:
        raise _m_errors.DeliveryError(f"JSONL evidence is missing or exceeds {limit} bytes: {path}")
    events = []
    with open(path, encoding="utf-8") as stream:
        for line in stream:
            _m_runtime.check_deadline()
            try:
                events.append(json.loads(line))
            except json.JSONDecodeError as exc:
                raise _m_errors.DeliveryError(f"saved JSONL identity record is malformed: {path}") from exc
    return events


def _stream_rollout_identity_records(path):
    _m_runtime.check_deadline()
    if not os.path.isfile(path) or os.path.getsize(path) > _m_runtime.MAX_SESSION_BYTES:
        raise _m_errors.DeliveryError(f"saved JSONL identity record exceeds {_m_runtime.MAX_SESSION_BYTES} bytes: {path}")
    metadata = []
    identity_records = []
    with open(path, encoding="utf-8") as stream:
        for line in stream:
            _m_runtime.check_deadline()
            if '"session_meta"' not in line and '"turn_context"' not in line:
                continue
            try:
                event = json.loads(line)
            except json.JSONDecodeError as exc:
                raise _m_errors.DeliveryError(f"saved JSONL identity record is malformed: {path}") from exc
            if not isinstance(event, dict) or event.get("type") not in ("session_meta", "turn_context"):
                continue
            if event.get("type") == "session_meta":
                metadata.append(event.get("payload"))
            identity_records.append(event)
    return metadata, identity_records


def verify_codex_rollout(thread_id, spec, cwd):
    sessions = os.path.join(spec["home"], "sessions")
    if not os.path.isdir(sessions):
        return {"status": "unavailable"}
    rollout_paths = []
    for directory, dirs, files in os.walk(sessions, followlinks=False, onerror=_m_snapshots.raise_walk_error):
        dirs[:] = sorted(dirs)
        for name in sorted(files):
            _m_runtime.check_deadline()
            if name.startswith("rollout-") and name.endswith(".jsonl"):
                rollout_paths.append(os.path.join(directory, name))
    if isinstance(thread_id, str):
        by_name = [path for path in rollout_paths if thread_id in os.path.basename(path)]
    else:
        by_name = []
    by_name_set = set(by_name)
    candidates = []
    for path in (by_name if by_name else rollout_paths):
        metadata, identity_records = _m_adapters_codex._stream_rollout_identity_records(path)
        if path in by_name_set or any(isinstance(payload, dict) and payload.get("id") == thread_id
                                       for payload in metadata):
            candidates.append((path, identity_records, metadata))
    if not candidates:
        return {"status": "unavailable"}
    if len(candidates) != 1:
        raise _m_errors.DeliveryError("Codex rollout identity is ambiguous for the assigned thread")
    path, identity_events, metadata = candidates[0]
    if len(metadata) != 1 or not isinstance(metadata[0], dict) or metadata[0].get("id") != thread_id:
        raise _m_errors.DeliveryError("Codex saved rollout session_meta.id is missing or differs from the assigned thread")
    session_meta = metadata[0]
    if os.path.realpath(session_meta.get("cwd", "")) != os.path.realpath(cwd):
        raise _m_errors.DeliveryError("Codex saved rollout cwd differs from the isolated workspace")
    origin = (session_meta.get("source"), session_meta.get("originator"))
    if origin not in (("cli", "codex_cli_rs"), ("exec", "codex_exec")):
        raise _m_errors.DeliveryError("Codex saved rollout is not a fresh top-level CLI session")
    model = None
    effort = None
    provider = None
    identity_records = []
    for event in identity_events:
        if not isinstance(event, dict) or event.get("type") not in ("session_meta", "turn_context"):
            continue
        payload = event.get("payload", {})
        if "model" in payload:
            model = payload["model"]
        if "model_reasoning_effort" in payload or "effort" in payload:
            effort = payload.get("model_reasoning_effort", payload.get("effort"))
        if "model_provider" in payload or "provider" in payload:
            provider = payload.get("model_provider", payload.get("provider"))
        identity_records.append(event)
    if model != spec["model"] or effort != spec["effort"] or provider != spec["provider"]:
        raise _m_errors.DeliveryError("Codex saved rollout model, effort or provider differs from the contract")
    digest = hashlib.sha256(_m_runtime.json_text(identity_records).encode("utf-8")).hexdigest()
    return {"status": "verified", "path": path, "model": model, "effort": effort, "provider": provider,
            "thread_id": thread_id, "cwd": os.path.realpath(cwd), "identity_sha256": digest}


def codex_delegation_metrics(identity_path, stdout_path, final_usage, duration_seconds):
    if not isinstance(identity_path, str) or not os.path.isfile(identity_path):
        return {"model_calls": 0, "tool_calls": 0, "reconciliation": "unavailable",
                "duration_seconds": duration_seconds}
    if os.path.getsize(identity_path) > _m_runtime.MAX_SESSION_BYTES:
        raise _m_errors.DeliveryError(f"saved JSONL identity record exceeds {_m_runtime.MAX_SESSION_BYTES} bytes: {identity_path}")
    token_events = []
    with open(identity_path, encoding="utf-8") as stream:
        for line in stream:
            _m_runtime.check_deadline()
            if '"token_count"' not in line:
                continue
            try:
                event = json.loads(line)
            except json.JSONDecodeError as exc:
                raise _m_errors.DeliveryError(f"saved JSONL identity record is malformed: {identity_path}") from exc
            if isinstance(event, dict) and event.get("type") == "event_msg" \
                    and isinstance(event.get("payload"), dict) and event["payload"].get("type") == "token_count":
                token_events.append(event.get("payload", {}).get("info", {}))
    usages = [info.get("last_token_usage", {}) for info in token_events]
    sums = {}
    for key in ("input_tokens", "cached_input_tokens", "output_tokens", "reasoning_output_tokens", "total_tokens"):
        values = [usage.get(key) for usage in usages]
        sums[key] = sum(value for value in values if type(value) is int) if any(type(value) is int for value in values) else None
    stdout = _m_adapters_codex.read_jsonl_bounded(stdout_path)
    tool_calls = sum(1 for event in stdout if isinstance(event, dict) and event.get("type") == "item.completed"
                     and event.get("item", {}).get("type") == "command_execution")
    final_total = final_usage.get("total_tokens") if isinstance(final_usage, dict) else None
    if type(final_total) is not int and isinstance(final_usage, dict) \
            and type(final_usage.get("input_tokens")) is int and type(final_usage.get("output_tokens")) is int:
        final_total = final_usage["input_tokens"] + final_usage["output_tokens"]
    last_info = token_events[-1] if token_events else {}
    return {
        "model_calls": len(usages),
        "tool_calls": tool_calls,
        "first_model_call": usages[0] if usages else None,
        "last_model_call": usages[-1] if usages else None,
        "per_call_sums": sums,
        "turn_completed_total_tokens": final_total,
        "reconciliation": "matches" if final_total == sums.get("total_tokens") else "differs",
        "context_window_occupancy_tokens": last_info.get("total_token_usage", {}).get("total_tokens"),
        "model_context_window": last_info.get("model_context_window"),
        "duration_seconds": duration_seconds,
    }
