"""Version, size and budget limits, runtime checks, wall-clock deadline and late bindings."""

import datetime
import json
import os
import re
import shlex
import sys
import time

from sd_engine import errors as _m_errors
_m_runtime = sys.modules[__name__]



SKILL_DIR = os.path.dirname(os.path.dirname(os.path.realpath(__file__)))
LAUNCHER_PATH = os.path.realpath(os.path.join(SKILL_DIR, "supervised_delivery.py"))


class _LateBindings:
    pass


late = _LateBindings()


VERSION = "0.11.1"


SCHEMA_VERSION = 2


MAX_CAPTURE_BYTES = 32 * 1024 * 1024


MAX_SESSION_BYTES = 64 * 1024 * 1024


MAX_VERDICT_BYTES = 256 * 1024


MAX_EVIDENCE_BYTES = 4 * 1024 * 1024


MAX_REVIEW_FILE_BYTES = 256 * 1024


MAX_REVIEW_BUNDLE_BYTES = 2 * 1024 * 1024


USAGE_PROFILE_SAMPLES = 20


LESSONS_LIMIT = 100


LESSONS_PROMPT_MAX = 3


LESSONS_PROMPT_MAX_CHARS = 1200


LESSON_TEXT_MAX_CHARS = 600


RUN_HISTORY_LIMIT = 100


GIT_TIMEOUT_SECONDS = 30


CRASH_LOCK_WAIT_SECONDS = 5.0


def utcnow():
    return datetime.datetime.now(datetime.timezone.utc).isoformat()


def json_text(value):
    return json.dumps(value, ensure_ascii=True, indent=2, sort_keys=True) + "\n"


def prompt_json_text(value):
    """UTF-8 JSON for prompts/bundles only; persisted evidence keeps its legacy byte format."""
    return json.dumps(value, ensure_ascii=False, indent=1, sort_keys=True) + "\n"


def canonical_action(kind, name, command):
    target = f":{name}" if name else ""
    return f"{kind}{target}:" + json.dumps(command, ensure_ascii=False, separators=(",", ":"))


def require_list(contract, key, min_length=1):
    value = contract.get(key)
    if not isinstance(value, list) or len(value) < min_length:
        raise _m_errors.ContractError(f"{key} must be a list with at least {min_length} item(s)")
    return value


def offline_fake_enabled():
    return os.environ.get("SUPERVISED_DELIVERY_OFFLINE_FAKE") == "1"


def check_runtime():
    if sys.platform not in ("darwin", "linux") or not (3, 9) <= sys.version_info[:2] < (3, 15):
        raise _m_errors.ContractError(
            f"supported runtime is macOS/Linux with Python 3.9 through 3.14 "
            f"(running {sys.version_info[0]}.{sys.version_info[1]}; invoke a supported interpreter such as "
            "python3.14 or python3.13)")


def _positive_bounded_int(value, label, minimum, maximum):
    if type(value) is not int or not minimum <= value <= maximum:
        raise _m_errors.ContractError(f"{label} must be an integer in {minimum}..{maximum}")
    return value


WALL_DEADLINE = None


def check_deadline():
    if _m_runtime.WALL_DEADLINE is not None and time.monotonic() >= _m_runtime.WALL_DEADLINE:
        raise _m_errors.BudgetExhausted("wall-clock budget exhausted", "wall_seconds")


def parse_json_document(text, label):
    stripped = text.strip()
    if stripped.startswith("```json") and stripped.endswith("```"):
        stripped = stripped[7:-3].strip()
    elif stripped.startswith("```") and stripped.endswith("```"):
        stripped = stripped[3:-3].strip()
    try:
        value = json.loads(stripped)
    except json.JSONDecodeError as exc:
        raise _m_errors.DeliveryError(f"{label} did not return exactly one JSON object") from exc
    if not isinstance(value, dict):
        raise _m_errors.DeliveryError(f"{label} JSON response must be an object")
    return value


def utf8_byte_prefix(text, max_bytes):
    raw = text.encode("utf-8")
    if len(raw) <= max_bytes:
        return text
    return raw[:max_bytes].decode("utf-8", "ignore")


def prompt_argument(prompt, path, role):
    if len(prompt.encode("utf-8")) <= 32768:
        return prompt
    return (f"Read the complete {role} prompt from the saved file {path} before acting. "
            "Follow that file exactly and return the required structured response.")


def excluded_repo_rel(rel, workspace_config):
    first = rel.split("/", 1)[0]
    dead = set(workspace_config.get("dead_repo_names") or [])
    if rel in dead or first in dead:
        return True
    for item in list(workspace_config.get("excluded_repo_paths") or []) \
            + list(workspace_config.get("excluded_repos") or []):
        if rel == item or rel.startswith(item + "/") or first == item:
            return True
    return False


def excluded_dir_rel(rel, name, workspace_config):
    for item in workspace_config.get("exclude_dirs") or []:
        if name == item or rel == item or rel.startswith(item + "/"):
            return True
    return False


def resolve_repo_name(value, inventory):
    if not isinstance(value, str) or not value.strip():
        return None
    cleaned = value.strip().replace("\\", "/").rstrip("/")
    rels = {e["path"] for e in inventory}
    if cleaned in rels:
        return cleaned
    for entry in inventory:
        if entry.get("repo_id") == cleaned:
            return entry["path"]
    matches = [e["path"] for e in inventory if e["path"].rsplit("/", 1)[-1] == cleaned]
    return matches[0] if len(matches) == 1 else None


def _contains_any_token(text, tokens):
    if not isinstance(text, str) or not text:
        return None
    for tok in tokens:
        if not isinstance(tok, str) or not tok.strip():
            continue
        tok = tok.strip()
        if len(tok) >= 12:
            if tok in text:
                return tok
        elif re.search(r"(?<![A-Za-z0-9_])" + re.escape(tok) + r"(?![A-Za-z0-9_])", text):
            return tok
    return None



def launcher_command(argv_tail):
    parts = [shlex.quote(sys.executable), shlex.quote(LAUNCHER_PATH)]
    parts.extend(shlex.quote(str(a)) for a in argv_tail)
    return " ".join(parts)
