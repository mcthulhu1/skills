"""Kimi CLI stream parsing, usage, session identity and home config handling."""

import hashlib
import json
import os
import re
import sys
import tempfile

from sd_engine.adapters import codex as _m_adapters_codex
from sd_engine.adapters import common as _m_adapters_common
_m_adapters_kimi = sys.modules[__name__]
from sd_engine import errors as _m_errors
from sd_engine import runtime as _m_runtime
from sd_engine import snapshots as _m_snapshots



def parse_kimi_stream(data, expect_json=True):
    events = []
    try:
        text = data if isinstance(data, str) else data.decode("utf-8")
        for line in text.split("\n"):
            if line.strip():
                events.append(json.loads(line))
    except (UnicodeDecodeError, json.JSONDecodeError, AttributeError) as exc:
        raise _m_errors.DeliveryError("Kimi returned malformed stream-json; see the saved stdout log") from exc
    hints = [event for event in events if isinstance(event, dict) and event.get("type") == "session.resume_hint"]
    if len(hints) != 1 or not _m_adapters_common.valid_id(hints[0].get("session_id"), "kimi"):
        raise _m_errors.DeliveryError("Kimi response needs exactly one valid session.resume_hint")
    assistants = [event for event in events if isinstance(event, dict) and event.get("role") == "assistant"]
    if not assistants or not isinstance(assistants[-1].get("content"), str) or assistants[-1].get("tool_calls"):
        raise _m_errors.DeliveryError("Kimi stream-json has no final assistant message")
    if expect_json:
        return hints[0]["session_id"], _m_runtime.parse_json_document(assistants[-1]["content"], "Kimi controller")
    return hints[0]["session_id"], assistants[-1]["content"]


def parse_kimi_bytes(data):
    return _m_adapters_kimi.parse_kimi_stream(data, expect_json=True)


def parse_kimi(path):
    try:
        with open(path, "rb") as stream:
            data = stream.read()
    except OSError as exc:
        raise _m_errors.DeliveryError("Kimi stdout log is unreadable") from exc
    return _m_adapters_kimi.parse_kimi_bytes(data)


def normalized_kimi_usage(candidate):
    if not isinstance(candidate, dict):
        return None
    modern_inputs = ("inputCacheCreation", "inputCacheRead", "inputOther")
    if any(key in candidate for key in modern_inputs) or "output" in candidate:
        values = [candidate.get(key, 0) for key in modern_inputs]
        output = candidate.get("output")
        if any(type(value) is not int or value < 0 for value in values + [output]):
            return None
        input_tokens = sum(values)
        return {"input_tokens": input_tokens, "output_tokens": output,
                "total_tokens": input_tokens + output, "cost_usd": candidate.get("cost_usd")}
    return candidate


def kimi_session_evidence(session_id, spec):
    root = os.path.join(spec["home"], "sessions")
    if not os.path.isdir(root):
        raise _m_errors.DeliveryError("Kimi saved session identity is unavailable")
    matches = []
    session_roots = {}
    for directory, _, files in os.walk(root, followlinks=False, onerror=_m_snapshots.raise_walk_error):
        if session_id in directory:
            session_root = directory
            while session_id not in os.path.basename(session_root):
                session_root = os.path.dirname(session_root)
            for name in files:
                if name == "wire.jsonl":
                    path = os.path.join(directory, name)
                    matches.append(path)
                    session_roots[path] = session_root
    if len(matches) != 1:
        raise _m_errors.DeliveryError("Kimi saved session identity is missing or ambiguous")
    events = _m_adapters_codex.read_jsonl_bounded(matches[0])
    identities = []
    usage = None
    for event in events:
        if not isinstance(event, dict):
            continue
        if event.get("session_id") not in (None, session_id):
            continue
        if all(key in event for key in ("model", "provider")):
            identities.append(event)
        candidate = _m_adapters_kimi.normalized_kimi_usage(event.get("usage"))
        if candidate is not None:
            usage = candidate
    session_log = os.path.join(session_roots[matches[0]], "logs", "kimi-code.log")
    if os.path.isfile(session_log):
        if os.path.getsize(session_log) > _m_runtime.MAX_SESSION_BYTES:
            raise _m_errors.DeliveryError(f"Kimi session log exceeds {_m_runtime.MAX_SESSION_BYTES} bytes")
        with open(session_log, encoding="utf-8") as stream:
            for line in stream:
                if " llm config " not in line:
                    continue
                fields = dict(re.findall(r"([A-Za-z][A-Za-z0-9]*)=([^\s]+)", line))
                identity = {"type": "llm.config", "session_id": session_id}
                for key in ("model", "provider", "modelAlias", "thinkingEffort", "effort"):
                    if key in fields:
                        identity[key] = fields[key].strip('"')
                if all(key in identity for key in ("model", "provider")):
                    identities.append(identity)
    return matches[0], identities, usage


def toml_section(text, name):
    match = re.search(r"(?ms)^\s*\[" + re.escape(name) + r"\]\s*\n(.*?)(?=^\s*\[|\Z)", text)
    if not match:
        raise _m_errors.DeliveryError(f"Kimi isolated config has no section [{name}]")
    return match.group(1)


def toml_string(section, key):
    match = re.search(r"(?m)^\s*" + re.escape(key) + r"\s*=\s*\"([^\"]*)\"", section)
    if not match:
        raise _m_errors.DeliveryError(f"Kimi isolated config has no string value for {key}")
    return match.group(1)


def toml_positive_int(section, key):
    match = re.search(r"(?m)^\s*" + re.escape(key) + r"\s*=\s*([0-9]+)\s*$", section)
    if not match or int(match.group(1)) <= 0:
        raise _m_errors.DeliveryError(f"Kimi isolated config needs a positive {key}")
    return int(match.group(1))


KIMI_HOOKS_HEADER = re.compile(r"\[{1,2}\s*hooks\s*\]{1,2}\s*(?:#.*)?$")


def strip_kimi_hooks(text):
    kept = []
    in_hooks = False
    for line in text.splitlines(keepends=True):
        stripped = line.strip()
        if _m_adapters_kimi.KIMI_HOOKS_HEADER.match(stripped):
            in_hooks = True
            continue
        if in_hooks and stripped.startswith("["):
            in_hooks = False
        if not in_hooks:
            kept.append(line)
    result = "".join(kept)
    if any(_m_adapters_kimi.KIMI_HOOKS_HEADER.match(line.strip()) for line in result.splitlines()):
        raise _m_errors.DeliveryError("internal Kimi hooks sanitizer left a hooks table header")
    return result


def write_kimi_config_atomic(config, new_text):
    directory = os.path.dirname(config)
    descriptor, temporary = tempfile.mkstemp(prefix=".config-", dir=directory)
    try:
        with os.fdopen(descriptor, "w", encoding="utf-8") as stream:
            stream.write(new_text)
            stream.flush()
            os.fsync(stream.fileno())
        os.chmod(temporary, os.stat(config).st_mode & 0o777)
        os.replace(temporary, config)
    finally:
        if os.path.exists(temporary):
            os.unlink(temporary)


def ensure_kimi_thinking_effort(home, effort):
    home_real = os.path.realpath(os.path.abspath(os.path.expanduser(str(home))))
    kimi_default = os.path.realpath(os.path.expanduser("~/.kimi-code"))
    if home_real == kimi_default:
        rec = _m_adapters_common.recommended_role_home("architect")
        raise _m_errors.ContractError(
            f"refusing to modify everyday default Kimi home {home}; use a separate isolated home such as {rec}")
    if not isinstance(effort, str) or not effort:
        return
    config = os.path.join(os.path.expanduser(str(home)), "config.toml")
    if os.path.islink(config) or not os.path.isfile(config):
        return
    with open(config, encoding="utf-8") as stream:
        text = stream.read()
    new_text = _m_adapters_kimi.strip_kimi_hooks(text)
    if _m_runtime.offline_fake_enabled():
        if new_text != text:
            _m_adapters_kimi.write_kimi_config_atomic(config, new_text)
        return
    section_match = re.search(r"(?ms)^\s*\[thinking\]\s*\n(.*?)(?=^\s*\[|\Z)", new_text)
    if section_match:
        section = section_match.group(1)
        effort_match = re.search(r"(?m)^[ \t]*effort[ \t]*=[^\n]*$", section)
        current = None
        if effort_match:
            value_match = re.search(r"\"([^\"]*)\"", effort_match.group(0))
            current = value_match.group(1) if value_match else None
        if current == effort and new_text == text:
            return
        if current == effort:
            updated = new_text
        elif effort_match:
            start = section_match.start(1) + effort_match.start()
            end = section_match.start(1) + effort_match.end()
            updated = new_text[:start] + f'effort = "{effort}"' + new_text[end:]
        else:
            insert_at = section_match.start(1)
            updated = new_text[:insert_at] + f'effort = "{effort}"\n' + new_text[insert_at:]
        new_text = updated
    else:
        separator = "" if not new_text or new_text.endswith("\n") else "\n"
        new_text = new_text + separator + f"[thinking]\neffort = \"{effort}\"\n"
    if new_text != text:
        _m_adapters_kimi.write_kimi_config_atomic(config, new_text)


def verify_kimi_service(spec):
    if "service_type" not in spec:
        return None
    config = os.path.join(spec["home"], "config.toml")
    if os.path.islink(config) or not os.path.isfile(config):
        raise _m_errors.DeliveryError("Kimi isolated config.toml is missing or is a symlink")
    if os.path.getsize(config) > _m_runtime.MAX_CAPTURE_BYTES:
        raise _m_errors.DeliveryError("Kimi isolated config.toml exceeds the capture limit")
    with open(config, "r", encoding="utf-8") as stream:
        text = stream.read(_m_runtime.MAX_CAPTURE_BYTES + 1)
    alias = _m_adapters_kimi.toml_section(text, f'models."{spec["model_alias"]}"')
    _m_adapters_kimi.toml_positive_int(alias, "max_context_size")
    if _m_adapters_kimi.toml_string(alias, "model") != spec["model"]:
        raise _m_errors.DeliveryError("Kimi model alias resolves to a different upstream model")
    provider_name = _m_adapters_kimi.toml_string(alias, "provider")
    provider = _m_adapters_kimi.toml_section(text, f'providers."{provider_name}"')
    service_type = _m_adapters_kimi.toml_string(provider, "type")
    endpoint = _m_adapters_kimi.toml_string(provider, "base_url").rstrip("/")
    if service_type != spec["service_type"]:
        raise _m_errors.DeliveryError("Kimi service type differs from the contract")
    if endpoint != spec["service_endpoint"].rstrip("/"):
        raise _m_errors.DeliveryError("Kimi service endpoint differs from the contract")
    return {"type": service_type, "vendor": spec["service_vendor"], "endpoint": endpoint,
            "model_alias": spec["model_alias"]}


def verify_kimi_session(session_id, spec):
    path, identities, usage = _m_adapters_kimi.kimi_session_evidence(session_id, spec)
    if not identities:
        raise _m_errors.DeliveryError("Kimi saved session has no runtime model/provider identity")
    identity = identities[-1]
    actual_effort = identity.get("thinkingEffort", identity.get("effort"))
    if identity.get("model") != spec["model"] or identity.get("provider") != spec["provider"] \
            or spec.get("effort") is not None and actual_effort != spec["effort"]:
        raise _m_errors.DeliveryError("Kimi saved session model, provider or effort differs from the contract")
    if spec.get("model_alias") is not None and identity.get("modelAlias") != spec["model_alias"]:
        raise _m_errors.DeliveryError("Kimi saved session model alias differs from the contract")
    service = _m_adapters_kimi.verify_kimi_service(spec)
    return {"status": "verified", "path": path, "session_id": session_id,
            "model": identity["model"], "provider": identity["provider"], "effort": actual_effort,
            "model_alias": identity.get("modelAlias"), "service": service,
            "identity_sha256": hashlib.sha256(_m_runtime.json_text(identities).encode("utf-8")).hexdigest()}, usage
