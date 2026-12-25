"""Secret pattern detection, redaction and secret file guards."""

import copy
import json
import os
import re
import sys

from sd_engine import errors as _m_errors
_m_secret_guard = sys.modules[__name__]



SECRET_KEY = re.compile(r"(?:password|passwd|secret|token|api[_-]?key|credential|private[_-]?key)", re.I)


SECRET_VALUE = re.compile(
    r"(?:sk-[A-Za-z0-9_-]{12,}|bearer\s+\S+|"
    r"[A-Za-z0-9_.-]{0,64}(?:password|passwd|secret|token|api[_-]?key|credential|private[_-]?key)[A-Za-z0-9_.-]{0,64}"
    r"\s*=\s*(?:(?P<quote>[\"'])(?:\\.|(?!(?P=quote))[\s\S])*(?P=quote)|[^\s,;\r\n]+))", re.I)


INCOMPLETE_SECRET = re.compile(
    r'("(?:[^"\\]|\\.)*(?:password|passwd|secret|token|api[_-]?key|credential|private[_-]?key)'
    r'(?:[^"\\]|\\.)*"\s*:\s*")((?:\\.|[^"\\])*)', re.I)


INCOMPLETE_UNQUOTED_SECRET = re.compile(
    r'("(?:[^"\\]|\\.)*(?:password|passwd|secret|token|api[_-]?key|credential|private[_-]?key)'
    r'(?:[^"\\]|\\.)*"\s*:\s*)(?!")([^\s,\r\n}\]]+)', re.I)


INCOMPLETE_JSON_SECRET = re.compile(
    r'"(?:[^"\\]|\\.)*(?:password|passwd|secret|token|api[_-]?key|credential|private[_-]?key)'
    r'(?:[^"\\]|\\.)*"\s*:\s*"(?:\\.|[^"\\])*$', re.I)


INCOMPLETE_QUOTED_SECRET = re.compile(
    r"[A-Za-z0-9_.-]{0,64}(?:password|passwd|secret|token|api[_-]?key|credential|private[_-]?key)"
    r"[A-Za-z0-9_.-]{0,64}\s*=\s*(?P<quote>[\"'])(?:\\.|(?!(?P=quote))[\s\S])*$", re.I)


SECRET_FILE_NAMES = {
    ".netrc", ".pgpass", ".npmrc", ".pypirc", "auth.json", "credentials.json", "credentials", "id_rsa", "id_dsa",
    "id_ecdsa", "id_ed25519", "server.token",
}


SECRET_FILE_SUFFIXES = (".pem", ".key", ".p12", ".pfx", ".kdbx", ".ovpn")


SAFE_USAGE_FIELDS = {"max_total_tokens", "max_input_tokens", "max_output_tokens", "estimated_tokens",
                     "input_tokens", "output_tokens", "total_tokens", "cached_input_tokens",
                     "uncached_input_tokens"}


SECRET_KW_MARKERS = ("password", "passwd", "secret", "token", "key", "credential")


SECRET_ALL_MARKERS = _m_secret_guard.SECRET_KW_MARKERS + ("sk-", "bearer")


def check_no_secrets(value, path="contract"):
    if isinstance(value, dict):
        for key, item in value.items():
            safe_usage_field = key in _m_secret_guard.SAFE_USAGE_FIELDS
            if _m_secret_guard.SECRET_KEY.search(key) and not safe_usage_field:
                raise _m_errors.ContractError(f"possible secret field is not accepted: {path}.{key}")
            _m_secret_guard.check_no_secrets(item, f"{path}.{key}")
    elif isinstance(value, list):
        for index, item in enumerate(value):
            _m_secret_guard.check_no_secrets(item, f"{path}[{index}]")
    elif isinstance(value, str):
        if re.fullmatch(r"cli_auth_credentials_store\s*=\s*[\"']?(?:auto|file|keyring|keychain)[\"']?", value):
            return
        if _m_secret_guard.SECRET_VALUE.search(value) or re.search(r"-----BEGIN [^-]*PRIVATE KEY-----", value):
            raise _m_errors.ContractError(f"possible secret value is not accepted at {path}")
        decoder = json.JSONDecoder()
        for match in re.finditer(r"[\{\[]", value):
            try:
                embedded, _ = decoder.raw_decode(value[match.start():])
            except json.JSONDecodeError:
                continue
            if isinstance(embedded, (dict, list)):
                _m_secret_guard.check_no_secrets(embedded, path)


def secret_file_path(path):
    name = os.path.basename(path).casefold()
    return name in _m_secret_guard.SECRET_FILE_NAMES or name.startswith(".env") or name.endswith(_m_secret_guard.SECRET_FILE_SUFFIXES) \
        or "credential" in name or "private_key" in name


def redact_environment_text(text):
    for key, value in os.environ.items():
        if _m_secret_guard.SECRET_KEY.search(key) and len(value) >= 4:
            text = text.replace(value, "[REDACTED]")
    return text


def secret_json_key_matches(text):
    matches = []
    for match in re.finditer(r'"(?:\\.|[^"\\])*"', text):
        try:
            key = json.loads(match.group())
        except json.JSONDecodeError:
            continue
        cursor = match.end()
        while cursor < len(text) and text[cursor].isspace():
            cursor += 1
        if isinstance(key, str) and key not in _m_secret_guard.SAFE_USAGE_FIELDS and _m_secret_guard.SECRET_KEY.search(key) \
                and cursor < len(text) and text[cursor] == ":":
            matches.append((match, cursor))
    return matches


def secret_value_starts(text):
    starts = []
    for match, colon in _m_secret_guard.secret_json_key_matches(text):
        cursor = colon + 1
        while cursor < len(text) and text[cursor].isspace():
            cursor += 1
        if cursor < len(text):
            starts.append((match.start(), cursor))
    return starts


def secret_structure_starts(text):
    return [(prefix, start) for prefix, start in _m_secret_guard.secret_value_starts(text) if text[start] in "[{"]


def contains_environment_secret(text):
    return any(_m_secret_guard.SECRET_KEY.search(key) and len(value) >= 4 and value in text
               for key, value in os.environ.items())


def pattern_spans_sub(pattern, text, repl, markers=_m_secret_guard.SECRET_ALL_MARKERS):
    if len(text) <= 65536:
        return pattern.sub(repl, text)
    spans = []
    position = 0
    size = len(text)
    while position < size:
        end = min(size, position + 32768)
        window = text[position:end]
        window_lower = window.lower()
        if not any(marker in window_lower for marker in markers):
            if end == size:
                break
            position += 32768 - 1024
            continue
        for match in pattern.finditer(window):
            start, stop = position + match.start(), position + match.end()
            if start < stop:
                spans.append((start, stop))
        if end == size:
            break
        position += 32768 - 1024
    merged = []
    for start, stop in sorted(spans):
        if merged and start < merged[-1][1]:
            merged[-1][1] = max(merged[-1][1], stop)
        else:
            merged.append([start, stop])
    parts, cursor = [], 0
    for start, stop in merged:
        parts.extend((text[cursor:start], repl))
        cursor = stop
    parts.append(text[cursor:])
    return "".join(parts)


def redact_text(text):
    text = re.sub(r"-----BEGIN [^-]*PRIVATE KEY-----.*?-----END [^-]*PRIVATE KEY-----",
                  "[REDACTED PRIVATE KEY]", text, flags=re.S)
    text = re.sub(r"-----BEGIN [^-]*PRIVATE KEY-----[\s\S]*", "[REDACTED PRIVATE KEY]", text)
    text = _m_secret_guard.redact_environment_text(text)
    decoder = json.JSONDecoder()
    matches = list(re.finditer(r"[\{\[]", text))
    for match in reversed(matches):
        try:
            value, end = decoder.raw_decode(text, match.start())
        except json.JSONDecodeError:
            continue
        if isinstance(value, (dict, list)):
            redacted = _m_secret_guard.redact_value(value)
            if redacted != value:
                replacement = json.dumps(redacted, ensure_ascii=True)
                text = text[:match.start()] + replacement + text[end:]
    for _, start in reversed(_m_secret_guard.secret_value_starts(text)):
        try:
            value, end = json.JSONDecoder().raw_decode(text, start)
        except json.JSONDecodeError:
            text = text[:start] + "[REDACTED]"
            continue
        replacement = json.dumps("[REDACTED]") if isinstance(value, str) else "[REDACTED]"
        text = text[:start] + replacement + text[end:]
    text = _m_secret_guard.INCOMPLETE_SECRET.sub(lambda match: match.group(1) + "[REDACTED]", text)
    text = _m_secret_guard.INCOMPLETE_UNQUOTED_SECRET.sub(lambda match: match.group(1) + "[REDACTED]", text)
    low = text.lower()
    if "=" in text and any(marker in low for marker in _m_secret_guard.SECRET_KW_MARKERS):
        text = _m_secret_guard.pattern_spans_sub(_m_secret_guard.INCOMPLETE_QUOTED_SECRET, text, "[REDACTED]", _m_secret_guard.SECRET_KW_MARKERS)
    if any(marker in low for marker in _m_secret_guard.SECRET_ALL_MARKERS):
        text = _m_secret_guard.pattern_spans_sub(_m_secret_guard.SECRET_VALUE, text, "[REDACTED]")
    return text


def incomplete_secret_structure(text):
    for prefix_start, value_start in _m_secret_guard.secret_structure_starts(text):
        try:
            json.JSONDecoder().raw_decode(text, value_start)
        except json.JSONDecodeError:
            return prefix_start, value_start
    return None


def contains_unclosed_secret(value):
    if isinstance(value, str):
        pem_started = re.search(r"-----BEGIN [^-]*PRIVATE KEY-----", value) \
            and not re.search(r"-----END [^-]*PRIVATE KEY-----", value)
        return bool(_m_secret_guard.INCOMPLETE_QUOTED_SECRET.search(value) or _m_secret_guard.INCOMPLETE_JSON_SECRET.search(value)
                    or _m_secret_guard.incomplete_secret_structure(value) or re.search(r"\bbearer\s*$", value, re.I) or pem_started)
    if isinstance(value, dict):
        return any(_m_secret_guard.contains_unclosed_secret(key) or _m_secret_guard.contains_unclosed_secret(item) for key, item in value.items())
    if isinstance(value, list):
        return any(_m_secret_guard.contains_unclosed_secret(item) for item in value)
    return False


def redact_value(value):
    if isinstance(value, (int, float)) and not isinstance(value, bool):
        for key, secret in os.environ.items():
            if _m_secret_guard.SECRET_KEY.search(key) and secret and str(value) == secret \
                    and re.fullmatch(r"[+-]?(?:\d+(?:\.\d*)?|\.\d+)", secret):
                return "[REDACTED]"
        return value
    if isinstance(value, str):
        return _m_secret_guard.redact_malformed_text(value)
    if isinstance(value, list):
        channel_redactions = _m_secret_guard.dangerous_jsonl_redactions(value)
        value = [_m_secret_guard.redact_secret_channels(item, channel_redactions.get(index, set()))
                 for index, item in enumerate(value)]
        result = []
        private_key = False
        for item in value:
            if private_key:
                result.append("[REDACTED PRIVATE KEY]")
                if isinstance(item, str) and re.search(r"-----END [^-]*PRIVATE KEY-----", item):
                    private_key = False
                continue
            result.append(_m_secret_guard.redact_value(item))
            if isinstance(item, str):
                begin = re.search(r"-----BEGIN [^-]*PRIVATE KEY-----", item)
                if begin and not re.search(r"-----END [^-]*PRIVATE KEY-----", item[begin.start():]):
                    private_key = True
        return result
    if isinstance(value, dict):
        return {_m_secret_guard.redact_malformed_text(key): "[REDACTED]" if _m_secret_guard.SECRET_KEY.search(key) and key not in _m_secret_guard.SAFE_USAGE_FIELDS
                else _m_secret_guard.redact_value(item) for key, item in value.items()}
    return value


def redact_malformed_text(text):
    incomplete = _m_secret_guard.incomplete_secret_structure(text)
    if incomplete:
        prefix_start, value_start = incomplete
        text = text[:value_start] + "[REDACTED]"
    return _m_secret_guard.redact_text(text)


def secret_channels(value, path=()):
    if isinstance(value, str):
        return {path: [value]}
    channels = {}
    items = []
    if isinstance(value, dict):
        items = [(path + (key,), item) for key, item in value.items()]
    elif isinstance(value, list):
        items = [(path + ("[]",), item) for item in value]
    for item_path, item in items:
        for key, texts in _m_secret_guard.secret_channels(item, item_path).items():
            channels.setdefault(key, []).extend(texts)
    return channels


def secret_keys(value):
    if isinstance(value, dict):
        return [key for key, item in value.items() for key in [key] + _m_secret_guard.secret_keys(item)]
    if isinstance(value, list):
        return [key for item in value for key in _m_secret_guard.secret_keys(item)]
    return []


def secret_key_channels(value, path=()):
    channels = {}
    if isinstance(value, dict):
        channels[path] = list(value)
        items = value.items()
    elif isinstance(value, list):
        items = enumerate(value)
    else:
        return channels
    for key, item in items:
        for child_path, keys in _m_secret_guard.secret_key_channels(item, path + (key,)).items():
            channels.setdefault(child_path, []).extend(keys)
    return channels


def environment_secret_key_events(values):
    matched_events = set()
    for environment_key, secret in os.environ.items():
        if not _m_secret_guard.SECRET_KEY.search(environment_key) or len(secret) < 4:
            continue
        states = {0: ()}
        for _, key in values:
            updated = dict(states)
            for offset, path in states.items():
                if key and secret.startswith(key, offset):
                    end = offset + len(key)
                    if end not in updated:
                        updated[end] = path + (key,)
            states = updated
        if len(secret) in states:
            matched_events.update(index for index, key in values if key and key in secret)
    return matched_events


def secret_spans(text):
    spans = [match.span() for match in _m_secret_guard.SECRET_VALUE.finditer(text)]
    spans.extend(match.span() for match in _m_secret_guard.INCOMPLETE_QUOTED_SECRET.finditer(text))
    spans.extend(match.span() for match in _m_secret_guard.INCOMPLETE_JSON_SECRET.finditer(text))
    spans.extend(match.span() for match in re.finditer(
        r"-----BEGIN [^-]*PRIVATE KEY-----.*?(?:-----END [^-]*PRIVATE KEY-----|$)", text, re.S))
    for key, value in os.environ.items():
        if _m_secret_guard.SECRET_KEY.search(key) and len(value) >= 4:
            spans.extend(match.span() for match in re.finditer(re.escape(value), text))
    for match, colon in _m_secret_guard.secret_json_key_matches(text):
        cursor = colon + 1
        while cursor < len(text) and text[cursor].isspace():
            cursor += 1
        if cursor >= len(text):
            spans.append((match.start(), len(text)))
            continue
        try:
            _, length = json.JSONDecoder().raw_decode(text[cursor:])
        except json.JSONDecodeError:
            spans.append((match.start(), len(text)))
        else:
            spans.append((match.start(), cursor + length))
    bearer = re.search(r"\bbearer\s*$", text, re.I)
    if bearer:
        spans.append(bearer.span())
    return spans


def dangerous_jsonl_redactions(events):
    channels = {}
    key_channels = {}
    redactions = {}
    unclosed_channels = set()
    dangerous_key_events = set()
    key_secret_events = set()
    assistant_contexts = set()
    for index, event in enumerate(events):
        raw_context = event.get("type") or event.get("role") if isinstance(event, dict) else None
        if isinstance(event, dict) and event.get("type") != "delta" and raw_context == "assistant":
            raw_context = [raw_context, index]
        context = json.dumps(raw_context, ensure_ascii=True, sort_keys=True)
        if isinstance(raw_context, list) and raw_context and raw_context[0] == "assistant":
            assistant_contexts.add(context)
        keys = [key for key in _m_secret_guard.secret_keys(event)
                if key not in ("role", "content", "type", "session_id", "tool_calls", "seq")]
        for key_path, channel_keys in _m_secret_guard.secret_key_channels(event).items():
            keys_at_path = [key for key in channel_keys
                            if key not in ("role", "content", "type", "session_id", "tool_calls", "seq")]
            channel_values = key_channels.setdefault((context, key_path), [])
            channel_values.extend((index, key) for key in keys_at_path)
            if not keys_at_path:
                channel_values.append((index, ""))
        event_channels = _m_secret_guard.secret_channels(event)
        if any(_m_secret_guard.contains_unclosed_secret(key) for key in keys):
            dangerous_key_events.add(index)
            redactions.setdefault(index, set()).add(("__redact_nonprotocol_keys__",))
        for path, texts in event_channels.items():
            channel = (context, path)
            channels.setdefault(channel, []).extend((index, path, text) for text in texts)
            if any(_m_secret_guard.contains_unclosed_secret(text) for text in texts):
                redactions.setdefault(index, set()).add(path)
                unclosed_channels.add(channel)
    for (context, _), values in key_channels.items():
        joined = "".join(key for _, key in values)
        spans = _m_secret_guard.secret_spans(joined)
        unclosed = _m_secret_guard.contains_unclosed_secret(joined)
        offset = 0
        for index, key in values:
            end = offset + len(key)
            if any(start < end and offset < span_end for start, span_end in spans) \
                    or not key and unclosed and any(start < offset <= span_end for start, span_end in spans):
                key_secret_events.add(index)
            offset = end
        matched_events = _m_secret_guard.environment_secret_key_events(values)
        if matched_events or len(values) > 1 and (_m_secret_guard.SECRET_VALUE.search(joined) or _m_secret_guard.contains_environment_secret(joined)
                                                  or _m_secret_guard.secret_json_key_matches(joined)
                                                  or re.search(r"-----BEGIN [^-]*PRIVATE KEY-----", joined)):
            for index, key in values:
                if key and (not matched_events and index in key_secret_events or index in matched_events):
                    dangerous_key_events.add(index)
                    redactions.setdefault(index, set()).add(("__redact_nonprotocol_keys__",))
    for channel, values in channels.items():
        context, _ = channel
        joined = "".join(text for _, _, text in values)
        spans = _m_secret_guard.secret_spans(joined)
        ranges = []
        offset = 0
        for index, path, text in values:
            end = offset + len(text)
            if re.match(r"(?:FAIL|PASS|ERROR|WARN|INFO|DEBUG|OK):\s", text):
                spans = [(start, min(span_end, offset))
                         if start < offset and re.match(r"bearer\s", joined[start:], re.I) else (start, span_end)
                         for start, span_end in spans]
            ranges.append((offset, end))
            offset = end
        cross_spans = [(start, end) for start, end in spans
                       if sum(start < value_end and value_start < end for value_start, value_end in ranges) > 1]
        for (index, path, text), (offset, end) in zip(values, ranges):
            intersects_secret = any(start < end and offset < span_end for start, span_end in cross_spans)
            if not intersects_secret and index not in dangerous_key_events and index not in key_secret_events:
                continue
            if path in (("role",), ("type",), ("session_id",)) \
                    or path == ("content",) and context in assistant_contexts:
                continue
            redactions.setdefault(index, set()).add(path)
            if index in dangerous_key_events:
                redactions.setdefault(index, set()).add(("__redact_nonprotocol_keys__",))
    return redactions


def redact_nonprotocol_keys(value):
    if isinstance(value, dict):
        return {key if key in ("role", "content", "type", "session_id", "tool_calls") else "[REDACTED]":
                _m_secret_guard.redact_nonprotocol_keys(item) for key, item in value.items()}
    if isinstance(value, list):
        return [_m_secret_guard.redact_nonprotocol_keys(item) for item in value]
    return value


def redact_secret_channels(value, paths):
    result = copy.deepcopy(value)

    def redact(current, path):
        if not path:
            return "[REDACTED]"
        key = path[0]
        if isinstance(current, dict) and key in current:
            current[key] = redact(current[key], path[1:])
        elif isinstance(current, list) and key == "[]":
            for index, item in enumerate(current):
                current[index] = redact(item, path[1:])
        return current

    for path in paths:
        result = redact(result, path)
    if ("__redact_nonprotocol_keys__",) in paths:
        result = _m_secret_guard.redact_nonprotocol_keys(result)
    return result
