"""Pi CLI argument construction, output parsing and session verification."""

import hashlib
import json
import os
import sys

from sd_engine.adapters import common as _m_adapters_common
_m_adapters_pi = sys.modules[__name__]
from sd_engine import errors as _m_errors
from sd_engine import runtime as _m_runtime
from sd_engine import snapshots as _m_snapshots



def _pi_model_args(spec):
    model = spec["model"]
    provider = spec.get("provider")
    if provider:
        bare = model[len(provider) + 1:] if model.startswith(provider + "/") else model
        return ["--provider", provider, "--model", bare]
    return ["--model", model]


def _pi_bare_model(spec):
    model = spec.get("model", "")
    provider = spec.get("provider")
    if provider and isinstance(model, str) and model.startswith(provider + "/"):
        return model[len(provider) + 1:]
    return model


def _pi_common_flags(spec):
    flags = ["--mode", "json", "--print"]
    if not _m_adapters_common.is_pi_muse(spec):
        flags += ["--agent-dir", spec["home"]]
    flags += _m_adapters_pi._pi_model_args(spec)
    flags += ["--thinking", spec["effort"]]
    return flags


def parse_pi_bytes(data):
    events = []
    try:
        text = data if isinstance(data, str) else data.decode("utf-8")
        for line in text.split("\n"):
            if line.strip():
                events.append(json.loads(line))
    except (UnicodeDecodeError, json.JSONDecodeError, AttributeError) as exc:
        raise _m_errors.DeliveryError("Pi returned malformed JSONL; see the saved stdout log") from exc
    dict_events = [event for event in events if isinstance(event, dict)]
    headers = [event for event in dict_events if event.get("type") == "session"]
    if not headers or not _m_adapters_common.valid_id(headers[0].get("id"), "codex") or not isinstance(headers[0].get("cwd"), str):
        raise _m_errors.DeliveryError("Pi response needs a valid session header")
    session_id = headers[0]["id"]
    assistants = [event for event in dict_events if event.get("type") == "message_end"
                  and isinstance(event.get("message"), dict) and event["message"].get("role") == "assistant"]
    if not assistants:
        raise _m_errors.DeliveryError("Pi stream-json has no final assistant message")
    last_message = assistants[-1]["message"]
    content = last_message.get("content")
    if isinstance(content, str):
        final_text = content
    elif isinstance(content, list):
        final_text = "".join(item.get("text", "") for item in content
                             if isinstance(item, dict) and item.get("type") == "text"
                             and isinstance(item.get("text"), str))
    else:
        final_text = ""
    total_tokens = 0
    output_tokens = 0
    cached_tokens = 0
    cost_total = 0.0
    has_cost = False
    has_usage = False
    for event in assistants:
        usage = event["message"].get("usage")
        if not isinstance(usage, dict):
            continue
        has_usage = True
        output = usage.get("output") if type(usage.get("output")) is int else 0
        cache_read = usage.get("cacheRead") if type(usage.get("cacheRead")) is int else 0
        cache_write = usage.get("cacheWrite") if type(usage.get("cacheWrite")) is int else 0
        inputs = usage.get("input") if type(usage.get("input")) is int else 0
        total = usage.get("totalTokens") if type(usage.get("totalTokens")) is int else inputs + output + cache_read + cache_write
        total_tokens += total
        output_tokens += output
        cached_tokens += cache_read + cache_write
        cost = usage.get("cost")
        if isinstance(cost, dict) and isinstance(cost.get("total"), (int, float)) and not isinstance(cost.get("total"), bool):
            has_cost = True
            cost_total += float(cost["total"])
    usage = None
    if has_usage:
        usage = {"input_tokens": max(0, total_tokens - output_tokens), "output_tokens": output_tokens,
                 "total_tokens": total_tokens, "cached_input_tokens": cached_tokens,
                 "cost_usd": str(cost_total) if has_cost else None}
    completed = any(event.get("type") == "agent_settled" and not event.get("aborted") for event in dict_events)
    is_error = last_message.get("stopReason") in ("error", "aborted") or any(
        event.get("type") == "agent_settled" and event.get("aborted") for event in dict_events)
    return session_id, final_text, usage, {"completed": completed, "is_error": is_error}


def verify_pi_session(session_id, spec, session_dir, cwd):
    matches = []
    if isinstance(session_dir, str) and os.path.isdir(session_dir):
        suffix = "_" + str(session_id) + ".jsonl"
        exact = str(session_id) + ".jsonl"
        direct = [os.path.join(session_dir, name) for name in sorted(os.listdir(session_dir))
                  if name.endswith(suffix) or name == exact]
        if direct:
            matches = direct
        else:
            for directory, _, files in os.walk(session_dir, followlinks=False, onerror=_m_snapshots.raise_walk_error):
                for name in sorted(files):
                    if name.endswith(suffix) or name == exact:
                        matches.append(os.path.join(directory, name))
    if len(matches) != 1:
        raise _m_errors.DeliveryError("Pi saved session identity is missing or ambiguous")
    path = matches[0]
    if os.path.getsize(path) > _m_runtime.MAX_SESSION_BYTES:
        raise _m_errors.DeliveryError(f"saved JSONL identity record exceeds {_m_runtime.MAX_SESSION_BYTES} bytes: {path}")
    header = None
    model_changes = []
    thinking_changes = []
    assistant_messages = []
    with open(path, encoding="utf-8") as stream:
        for line in stream:
            _m_runtime.check_deadline()
            if not line.strip():
                continue
            try:
                event = json.loads(line)
            except json.JSONDecodeError as exc:
                raise _m_errors.DeliveryError(f"saved JSONL identity record is malformed: {path}") from exc
            if not isinstance(event, dict):
                continue
            if event.get("type") == "session" and header is None:
                header = event
            elif event.get("type") == "model_change":
                model_changes.append(event)
            elif event.get("type") == "thinking_level_change":
                thinking_changes.append(event)
            elif event.get("type") == "message" and isinstance(event.get("message"), dict) \
                    and event["message"].get("role") == "assistant":
                assistant_messages.append(event)
    if header is None or header.get("id") != session_id:
        raise _m_errors.DeliveryError("Pi saved session header differs from the assigned session")
    if os.path.realpath(header.get("cwd", "")) != os.path.realpath(cwd):
        raise _m_errors.DeliveryError("Pi saved session cwd differs from the isolated workspace")
    model = None
    provider = None
    effort = None
    if assistant_messages:
        message = assistant_messages[-1].get("message", {})
        model = message.get("model")
        provider = message.get("provider")
        effort = message.get("thinkingLevel")
    if model is None and model_changes:
        model = model_changes[-1].get("modelId", model_changes[-1].get("model"))
    if provider is None and model_changes:
        provider = model_changes[-1].get("providerId", model_changes[-1].get("provider"))
    if effort is None and thinking_changes:
        effort = thinking_changes[-1].get("thinkingLevel", thinking_changes[-1].get("level", thinking_changes[-1].get("value")))
    bare_model = _m_adapters_pi._pi_bare_model(spec)
    expected_models = {spec.get("model"), bare_model}
    expected_provider = spec.get("provider")
    if model not in expected_models or (expected_provider is not None and provider != expected_provider) or \
            (spec.get("effort") is not None and effort != spec.get("effort")):
        raise _m_errors.DeliveryError("Pi saved session model, provider or thinking effort differs from the contract")
    identity_records = [record for record in (header,
                        model_changes[-1] if model_changes else None,
                        thinking_changes[-1] if thinking_changes else None,
                        assistant_messages[-1] if assistant_messages else None) if record is not None]
    digest = hashlib.sha256(_m_runtime.json_text(identity_records).encode("utf-8")).hexdigest()
    return {"status": "verified", "adapter": "pi", "path": path, "session_id": session_id,
            "thread_id": session_id, "model": model, "provider": provider, "effort": effort,
            "identity_sha256": digest}
