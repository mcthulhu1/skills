"""Codex CLI stream parsing, rollout identity verification and delegation metrics."""

import hashlib
import json
import os
import sys
import uuid

_m_adapters_codex = sys.modules[__name__]
from sd_engine.adapters import common as _m_adapters_common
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
    last_completed_idx = max((i for i, e in enumerate(events)
                              if isinstance(e, dict) and e.get("type") == "turn.completed"), default=-1)
    failures = [event for i, event in enumerate(events) if isinstance(event, dict)
                and (event.get("type") == "turn.failed"
                     or (event.get("type") == "error" and i > last_completed_idx))]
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



def _codex_event_error_info(event):
    err = event.get("error") if isinstance(event.get("error"), dict) else {}
    merged = dict(err)
    for key in ("codex_error_info", "code", "status", "http_status", "status_code", "name",
                "resets_at", "reset_at", "retry_after_ms", "retryAfterMs", "retry_after", "retry_after_seconds"):
        if key not in merged and key in event:
            merged[key] = event[key]
    ci = merged.get("codex_error_info")
    ci_dict = ci if isinstance(ci, dict) else {}
    code = (ci if isinstance(ci, str) else None) or ci_dict.get("type") or ci_dict.get("code") or merged.get("code")
    status = merged.get("status") or merged.get("http_status") or merged.get("status_code") or ci_dict.get("status")
    kind_hint = merged.get("type") if merged.get("type") in ("quota", "rate_limit", "outage", "auth") else None
    kind = _m_adapters_common.classify_provider_error_fields(
        code=code, status=status, kind_hint=kind_hint, name=merged.get("name"))
    if kind is None:
        return None
    wait = _m_adapters_common.provider_wait_fields(merged)
    ci_wait = _m_adapters_common.provider_wait_fields(ci_dict)
    for wkey in ("retry_after_ms", "reset_at"):
        if wait.get(wkey) is None and ci_wait.get(wkey) is not None:
            wait[wkey] = ci_wait[wkey]
    msg = merged.get("message") if isinstance(merged.get("message"), str) else event.get("message")
    return _m_adapters_common.make_provider_error(kind, code=code, status=status, message=msg, wait_fields=wait)


def _codex_rollout_error_info(home, thread_id, since):
    if not home or not thread_id:
        return None
    sessions_root = os.path.join(home, "sessions")
    if not os.path.isdir(sessions_root):
        return None
    paths = []
    for directory, dirs, files in os.walk(sessions_root, followlinks=False):
        for name in files:
            if name.startswith("rollout-") and name.endswith(".jsonl") and thread_id in name:
                paths.append(os.path.join(directory, name))
    last_info = None
    for path in sorted(paths):
        try:
            if os.path.getsize(path) > _m_runtime.MAX_SESSION_BYTES:
                continue
            with open(path, encoding="utf-8", errors="replace") as stream:
                lines = stream.read().splitlines()
        except OSError:
            continue
        for line in lines:
            if '"error"' not in line and "codex_error_info" not in line and "turn.failed" not in line:
                continue
            try:
                rec = json.loads(line)
            except ValueError:
                continue
            if not isinstance(rec, dict):
                continue
            raw_ts = rec.get("timestamp")
            ts = _m_adapters_common.provider_epoch_seconds(raw_ts) if raw_ts is not None else None
            if ts is not None and since is not None and ts < float(since) - 2.0:
                continue
            payloads = []
            if rec.get("type") == "event_msg" and isinstance(rec.get("payload"), dict):
                p = rec["payload"]
                if p.get("type") in ("error", "turn_failed") or "codex_error_info" in p \
                        or isinstance(p.get("error"), dict):
                    payloads.append(p)
            elif rec.get("type") in ("turn.failed", "error"):
                payloads.append(rec)
            for p in payloads:
                info = _codex_event_error_info(p)
                if info is None and isinstance(p.get("error"), dict):
                    info = _codex_event_error_info(p["error"])
                if info is None:
                    msg = p.get("message") if isinstance(p.get("message"), str) else None
                    kind = _m_adapters_common.provider_error_text_kind(msg)
                    if kind:
                        info = _m_adapters_common.make_provider_error(
                            kind, message=msg, wait_fields=_m_adapters_common.provider_wait_fields(p))
                if info is not None:
                    last_info = info
    return last_info


def _codex_thread_id_from_argv(argv):
    if isinstance(argv, list) and "resume" in argv:
        idx = argv.index("resume")
        if idx + 1 < len(argv):
            try:
                return str(uuid.UUID(argv[idx + 1]))
            except (ValueError, AttributeError):
                return None
    return None


def provider_error_from_logs(stdout_path, stderr_path=None, home=None, since=None, argv=None, result=None):
    try:
        with open(stdout_path, "rb") as stream:
            stream.seek(0, os.SEEK_END)
            size = stream.tell()
            stream.seek(max(0, size - 4 * 1024 * 1024))
            raw = stream.read().decode("utf-8", errors="replace")
    except OSError:
        return None
    events = []
    for line in raw.splitlines():
        if line.strip() and line.lstrip().startswith("{"):
            try:
                ev = json.loads(line)
            except ValueError:
                continue
            if isinstance(ev, dict):
                events.append(ev)
    last_comp = max((i for i, e in enumerate(events) if e.get("type") == "turn.completed"), default=-1)
    if result is not None and result.get("exit_code") == 0 and not result.get("timed_out") and last_comp >= 0:
        return None
    candidates = [e for i, e in enumerate(events)
                  if i > last_comp and e.get("type") in ("turn.failed", "error", "thread.error")]
    thread_id = next((e.get("thread_id") for e in reversed(events)
                      if e.get("type") == "thread.started" and isinstance(e.get("thread_id"), str)), None) \
        or _codex_thread_id_from_argv(argv)
    rollout_info = _codex_rollout_error_info(home, thread_id, since)
    if not candidates:
        if result is not None and result.get("exit_code") != 0:
            return rollout_info
        return None
    ev = candidates[-1]
    info = _codex_event_error_info(ev)
    if info is None and rollout_info is not None:
        info = dict(rollout_info)
    if info is None:
        msg = ev.get("message") if isinstance(ev.get("message"), str) else None
        if msg is None and isinstance(ev.get("error"), dict):
            msg = ev["error"].get("message") if isinstance(ev["error"].get("message"), str) else None
        kind = _m_adapters_common.provider_error_text_kind(msg)
        if kind:
            holder = ev.get("error") if isinstance(ev.get("error"), dict) else ev
            info = _m_adapters_common.make_provider_error(
                kind, message=msg, wait_fields=_m_adapters_common.provider_wait_fields(holder))
    if info is not None and rollout_info is not None:
        for key in ("retry_after_ms", "reset_at"):
            if info.get(key) is None and rollout_info.get(key) is not None:
                info[key] = rollout_info[key]
    return info
