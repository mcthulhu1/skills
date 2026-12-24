#!/usr/bin/env python3
"""Evidence-based supervised delivery across Kimi, Codex and Pi controller, executor and reviewer adapters."""

import argparse
import concurrent.futures
import copy
import csv
import ctypes
import datetime
import decimal
import difflib
import fcntl
import fnmatch
import functools
import hashlib
import json
import os
import pwd
import re
import select
import selectors
import shlex
import shutil
import signal
import stat
import subprocess
import sys
import tempfile
import threading
import time
import uuid

VERSION = "0.10.1"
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
KIMI_ID = re.compile(r"^[A-Za-z0-9][A-Za-z0-9._:-]{0,127}$")
IDENTIFIER = re.compile(r"^[A-Za-z0-9][A-Za-z0-9._-]{0,63}$")
CONTROL_FLAGS = {"-p", "--prompt", "-S", "--session", "--session-id", "--resume", "-r", "--fork-session", "--fork",
                 "--output-format", "--permission-mode", "--sandbox", "--ask-for-approval", "--json",
                 "--output-last-message", "-C", "--cd", "--search"}
DANGEROUS_FLAGS = {
    "--dangerously-bypass-approvals-and-sandbox", "--dangerously-bypass-hook-trust", "--danger-full-access",
    "--trust", "--cloud", "--remote", "--remote-auth-token-env", "--worktree", "--worktree-base", "--add-dir",
    "--approve-for-me", "--skip-git-repo-check", "--environment", "--environment-cwd", "--auto", "--yolo",
    "--yes", "--auto-approve", "--ephemeral", "--no-session-persistence", "--profile", "--oss", "--local-provider",
}
DANGEROUS_CONFIG_KEYS = {
    "sandbox_mode", "approval_policy", "approvals_reviewer", "sandbox_workspace_write.writable_roots",
    "sandbox_workspace_write.network_access", "features.network_proxy", "web_search", "mcp_servers",
}
SECRET_FILE_NAMES = {
    ".netrc", ".pgpass", ".npmrc", ".pypirc", "auth.json", "credentials.json", "credentials", "id_rsa", "id_dsa",
    "id_ecdsa", "id_ed25519", "server.token",
}
SECRET_FILE_SUFFIXES = (".pem", ".key", ".p12", ".pfx", ".kdbx", ".ovpn")
GIT_STATE_KEYS = ("head", "branch", "index_sha256", "config_sha256", "metadata_sha256")
SAFE_USAGE_FIELDS = {"max_total_tokens", "max_input_tokens", "max_output_tokens", "estimated_tokens",
                     "input_tokens", "output_tokens", "total_tokens", "cached_input_tokens",
                     "uncached_input_tokens"}
SECRET_KW_MARKERS = ("password", "passwd", "secret", "token", "key", "credential")
SECRET_ALL_MARKERS = SECRET_KW_MARKERS + ("sk-", "bearer")


class DeliveryError(Exception):
    exit_code = 3


class ContractError(DeliveryError):
    exit_code = 2


class BudgetExhausted(DeliveryError):
    exit_code = 5

    def __init__(self, message, budget_key=None, used=None, required=None):
        super().__init__(message)
        self.budget_key = budget_key
        self.used = used
        self.required = required


class ScopeOwnerStop(DeliveryError):
    exit_code = 5


class ControllerDecisionError(DeliveryError):
    exit_code = 5

    def __init__(self, message, intent_id, reason):
        super().__init__(message)
        self.intent_id = intent_id
        self.reason = reason


class LockBusy(DeliveryError):
    exit_code = 4


class Interrupted(DeliveryError):
    exit_code = 130


def utcnow():
    return datetime.datetime.now(datetime.timezone.utc).isoformat()


def json_text(value):
    return json.dumps(value, ensure_ascii=True, indent=2, sort_keys=True) + "\n"


def prompt_json_text(value):
    """UTF-8 JSON for prompts/bundles only; persisted evidence keeps its legacy byte format."""
    return json.dumps(value, ensure_ascii=False, indent=1, sort_keys=True) + "\n"


def secure_write(path, text):
    fd = os.open(path, os.O_WRONLY | os.O_CREAT | os.O_TRUNC | getattr(os, "O_NOFOLLOW", 0), 0o600)
    with os.fdopen(fd, "w", encoding="utf-8") as stream:
        stream.write(text)
        stream.flush()
        os.fsync(stream.fileno())


def secure_copy_stream(src, dst):
    fd = os.open(dst, os.O_WRONLY | os.O_CREAT | os.O_TRUNC | getattr(os, "O_NOFOLLOW", 0), 0o600)
    with os.fdopen(fd, "wb") as out:
        with open(src, "rb") as inp:
            shutil.copyfileobj(inp, out, length=1024 * 1024)
        out.flush()
        os.fsync(out.fileno())


def secure_write_bytes(path, data):
    fd = os.open(path, os.O_WRONLY | os.O_CREAT | os.O_TRUNC | getattr(os, "O_NOFOLLOW", 0), 0o600)
    with os.fdopen(fd, "wb") as stream:
        stream.write(data)
        stream.flush()
        os.fsync(stream.fileno())


def atomic_write(path, text):
    directory = os.path.dirname(path)
    fd, temporary = tempfile.mkstemp(prefix=".state-", dir=directory)
    try:
        with os.fdopen(fd, "w", encoding="utf-8") as stream:
            stream.write(text)
            stream.flush()
            os.fsync(stream.fileno())
        os.replace(temporary, path)
    finally:
        if os.path.exists(temporary):
            os.unlink(temporary)


def atomic_write_noreplace(path, text):
    directory = os.path.dirname(path)
    fd, temporary = tempfile.mkstemp(prefix=".state-", dir=directory)
    data = text.encode("utf-8")
    try:
        with os.fdopen(fd, "w", encoding="utf-8") as stream:
            stream.write(text)
            stream.flush()
            os.fsync(stream.fileno())
        try:
            rename_noreplace(temporary, path)
        except FileExistsError:
            with open(path, "rb") as stream:
                existing = stream.read()
            if existing != data:
                raise DeliveryError(f"refusing to overwrite a different published evidence revision: {path}")
    finally:
        if os.path.exists(temporary):
            os.unlink(temporary)


def atomic_json(path, value):
    atomic_write(path, json_text(value))


def append_json(path, value):
    fd = os.open(path, os.O_WRONLY | os.O_CREAT | os.O_APPEND | getattr(os, "O_NOFOLLOW", 0), 0o600)
    with os.fdopen(fd, "w", encoding="utf-8") as stream:
        stream.write(json.dumps(value, ensure_ascii=True, sort_keys=True) + "\n")
        stream.flush()
        os.fsync(stream.fileno())


def load_json(path):
    try:
        with open(path, encoding="utf-8") as stream:
            return json.load(stream)
    except (json.JSONDecodeError, UnicodeDecodeError) as exc:
        raise DeliveryError(f"invalid JSON document: {path}") from exc


def relative_path(path, root):
    return os.path.relpath(path, root)


def ensure_inside(path, root, label):
    if os.path.commonpath([os.path.realpath(path), os.path.realpath(root)]) != os.path.realpath(root):
        raise ContractError(f"{label} must be inside {root}: {path}")


def same_or_inside(path, root):
    if os.path.commonpath([path, root]) == root:
        return True
    probe = path
    while True:
        try:
            if os.path.samefile(probe, root):
                return True
        except (FileNotFoundError, NotADirectoryError):
            pass
        parent = os.path.dirname(probe)
        if parent == probe:
            return False
        probe = parent


def valid_id(value, kind):
    if not isinstance(value, str):
        return False
    if kind in ("codex", "pi"):
        try:
            return str(uuid.UUID(value)) == value.lower()
        except (ValueError, AttributeError):
            return False
    return bool(KIMI_ID.fullmatch(value))


def canonical_action(kind, name, command):
    target = f":{name}" if name else ""
    return f"{kind}{target}:" + json.dumps(command, ensure_ascii=False, separators=(",", ":"))


def require_list(contract, key, min_length=1):
    value = contract.get(key)
    if not isinstance(value, list) or len(value) < min_length:
        raise ContractError(f"{key} must be a list with at least {min_length} item(s)")
    return value


def check_no_secrets(value, path="contract"):
    if isinstance(value, dict):
        for key, item in value.items():
            safe_usage_field = key in SAFE_USAGE_FIELDS
            if SECRET_KEY.search(key) and not safe_usage_field:
                raise ContractError(f"possible secret field is not accepted: {path}.{key}")
            check_no_secrets(item, f"{path}.{key}")
    elif isinstance(value, list):
        for index, item in enumerate(value):
            check_no_secrets(item, f"{path}[{index}]")
    elif isinstance(value, str):
        if re.fullmatch(r"cli_auth_credentials_store\s*=\s*[\"']?(?:auto|file|keyring|keychain)[\"']?", value):
            return
        if SECRET_VALUE.search(value) or re.search(r"-----BEGIN [^-]*PRIVATE KEY-----", value):
            raise ContractError(f"possible secret value is not accepted at {path}")
        decoder = json.JSONDecoder()
        for match in re.finditer(r"[\{\[]", value):
            try:
                embedded, _ = decoder.raw_decode(value[match.start():])
            except json.JSONDecodeError:
                continue
            if isinstance(embedded, (dict, list)):
                check_no_secrets(embedded, path)


def offline_fake_enabled():
    return os.environ.get("SUPERVISED_DELIVERY_OFFLINE_FAKE") == "1"


def contains_git_segment(path):
    return any(segment.casefold() == ".git" for segment in path.replace("\\", "/").split("/"))


def validate_repository_path(path, label, glob=False):
    if not isinstance(path, str) or not path or path.startswith("/") or path.startswith("\\") \
            or os.path.normpath(path) != path or any(segment in (".", "..") for segment in path.split("/")):
        raise ContractError(f"{label} must be a normalized relative path")
    if contains_git_segment(path):
        raise ContractError(f"{label} must never include Git metadata at any depth")
    if not glob and any(character in path for character in "*?["):
        raise ContractError(f"{label} must not be a glob")
    return path


def secret_file_path(path):
    name = os.path.basename(path).casefold()
    return name in SECRET_FILE_NAMES or name.startswith(".env") or name.endswith(SECRET_FILE_SUFFIXES) \
        or "credential" in name or "private_key" in name


ADAPTER_EFFORTS = {
    "kimi": ("low", "high", "max"),
    "codex": ("low", "medium", "high", "xhigh", "max", "ultra"),
    "pi": ("off", "minimal", "low", "medium", "high", "xhigh", "max"),
}
SUPPORTED_ADAPTERS = ("kimi", "codex", "pi")


def _role_base_word(role):
    if not role:
        return ""
    words = [word for word in re.split(r"[^A-Za-z0-9]+", str(role)) if word]
    return words[0].casefold() if words else ""


def _cli_from_executable(executable):
    if executable == "kimi":
        return "kimi"
    if executable == "codex":
        return "codex"
    if executable in ("pi", "pi-muse"):
        return "pi"
    return None


def role_cli(spec, role=None):
    if not isinstance(spec, dict):
        raise ContractError("unsupported CLI adapter: role spec must be an object; supported adapters are kimi, codex and pi")
    explicit = spec.get("cli")
    if explicit is not None:
        if explicit not in SUPPORTED_ADAPTERS:
            raise ContractError(f"unsupported CLI adapter {explicit!r}: supported adapters are kimi, codex and pi")
        return explicit
    command = spec.get("command")
    if isinstance(command, list) and command and isinstance(command[0], str):
        inferred = _cli_from_executable(os.path.basename(command[0]).lower())
        if inferred is not None:
            return inferred
    if offline_fake_enabled():
        return "kimi" if _role_base_word(role) == "controller" else "codex"
    raise ContractError(
        f"unsupported CLI for role {role!r}: supported adapters are kimi, codex and pi (pi-muse uses the pi adapter); "
        "set cli or use a kimi/codex/pi/pi-muse base command")


def is_pi_muse(spec):
    if not isinstance(spec, dict):
        return False
    command = spec.get("command")
    if not isinstance(command, list) or not command or not isinstance(command[0], str):
        return False
    return os.path.basename(command[0]).lower() == "pi-muse"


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


def required_reviewer_gaps(reviewers, task_size):
    gaps = []
    found_kimi = found_pi_muse = found_pi_deepseek = False
    for spec in reviewers or []:
        if not isinstance(spec, dict):
            continue
        try:
            cli = role_cli(spec, "reviewer")
        except DeliveryError:
            continue
        model = _pi_bare_model(spec) if cli == "pi" else spec.get("model")
        if cli == "kimi" and model == "k3.2-flash" and spec.get("effort") == "max":
            found_kimi = True
        elif cli == "pi" and is_pi_muse(spec) and model == "muse-ember-1.1" and spec.get("effort") == "max":
            found_pi_muse = True
        elif cli == "pi" and not is_pi_muse(spec) and model == "deepseek-v4.1-flash" and spec.get("effort") == "max":
            found_pi_deepseek = True
    if not found_kimi:
        gaps.append("kimi k3.2-flash effort max")
    if not found_pi_muse:
        gaps.append("pi-muse muse-ember-1.1 effort max")
    if task_size == "L" and not found_pi_deepseek:
        gaps.append("plain pi deepseek-v4.1-flash effort max (required for task_size L)")
    return gaps


def _pi_common_flags(spec):
    flags = ["--mode", "json", "--print"]
    if not is_pi_muse(spec):
        flags += ["--agent-dir", spec["home"]]
    flags += _pi_model_args(spec)
    flags += ["--thinking", spec["effort"]]
    return flags


def validate_command(command, label, reviewer=False, agent=True, cli=None):
    if not isinstance(command, list) or not command or not all(isinstance(x, str) and x for x in command):
        raise ContractError(f"{label}.command must be a non-empty array of non-empty strings")
    if any(x.startswith("-") for x in command[:1]):
        raise ContractError(f"{label}.command[0] must be an executable, not an option")
    if not agent:
        return
    forbidden = CONTROL_FLAGS | DANGEROUS_FLAGS | {
        "--continue", "-c", "--config", "resume", "fork", "--agent", "--agent-file", "--mcp-config",
    }
    overlap = {argument for argument in command if argument in forbidden or argument.split("=", 1)[0] in forbidden}
    if any(argument in ("workspace-write", "danger-full-access") for argument in command):
        overlap.add("writable-or-full-access-sandbox")
    if overlap:
        raise ContractError(f"{label}.command must not fix launcher/session flags or unsafe flags: {sorted(overlap)}")
    executable = os.path.basename(command[0]).lower()
    if cli is not None:
        if cli not in SUPPORTED_ADAPTERS:
            raise ContractError(f"unsupported CLI adapter {cli!r}: supported adapters are kimi, codex and pi")
        adapter = cli
    else:
        adapter = _cli_from_executable(executable)
        if adapter is None:
            if offline_fake_enabled():
                adapter = "kimi" if _role_base_word(label) == "controller" else "codex"
            else:
                raise ContractError(
                    f"{label} is unsupported: supported adapters are kimi, codex and pi "
                    "(pi-muse uses the pi adapter); use a kimi, codex or pi/pi-muse base command")
    known_executable = _cli_from_executable(executable) is not None
    if not offline_fake_enabled() or known_executable:
        if adapter == "kimi":
            if executable != "kimi" or len(command) != 1:
                raise ContractError(f"{label}.command must contain only the base kimi command")
        elif adapter == "codex":
            if executable != "codex" or command[1:] != ["exec"]:
                raise ContractError(f"{label}.command must contain only the base codex exec command")
        elif adapter == "pi":
            if executable not in ("pi", "pi-muse") or len(command) != 1:
                raise ContractError(
                    f"{label} is unsupported: use a pi or pi-muse base command for the pi adapter "
                    "(supported adapters are kimi, codex and pi)")


def role_action(kind, name, spec):
    identity = {"command": spec["command"], "model": spec.get("model"), "provider": spec.get("provider"),
                "effort": spec.get("effort")}
    if kind == "controller" and spec.get("controller_acceptance_mode") == "fresh":
        identity["acceptance_mode"] = "fresh"
    if kind == "reviewer" and spec.get("review_mode") == "one_shot":
        identity["review_mode"] = "one_shot"
    for key in ("service_type", "service_vendor", "service_endpoint", "model_alias"):
        if key in spec:
            identity[key] = spec[key]
    return canonical_action(kind, name, identity)


def role_home(spec, label):
    home = spec.get("home")
    if not isinstance(home, str) or not os.path.isabs(os.path.expanduser(home)):
        raise ContractError(f"{label}.home must be an absolute isolated CLI home path")
    home = os.path.realpath(os.path.abspath(os.path.expanduser(home)))
    spec["home"] = home
    return home


def positive_decimal(value, label):
    if not isinstance(value, str):
        raise ContractError(f"{label} must be a positive finite decimal string")
    try:
        parsed = decimal.Decimal(value)
        if not parsed.is_finite() or parsed <= 0:
            raise ValueError
    except (decimal.InvalidOperation, TypeError, ValueError) as exc:
        raise ContractError(f"{label} must be a positive finite decimal string") from exc
    return parsed


def validate_distinct_homes(homes):
    if len(set(homes)) != len(homes):
        raise ContractError("controller, executor and reviewer CLI homes must be distinct")
    for index, first in enumerate(homes):
        for second in homes[index + 1:]:
            if not os.path.exists(first) or not os.path.exists(second):
                continue
            try:
                identical = os.path.samefile(first, second)
            except OSError as exc:
                raise ContractError("cannot compare isolated CLI home identities") from exc
            if identical:
                raise ContractError("controller, executor and reviewer CLI homes must resolve to distinct directories")


def validate_home_boundaries(homes, repository, state_dir):
    for home in homes:
        if same_or_inside(home, repository) or same_or_inside(home, state_dir) \
                or same_or_inside(repository, home) or same_or_inside(state_dir, home):
            raise ContractError("CLI homes must be disjoint from the repository and evidence state")


def validate_role(spec, label, reviewer=False):
    validate_command(spec.get("command"), label, reviewer=reviewer, cli=spec.get("cli") if isinstance(spec, dict) else None)
    cli = role_cli(spec, label)
    spec["cli"] = cli
    if not reviewer and "review_mode" in spec:
        raise ContractError(f"{label}.review_mode is supported only for reviewers")
    if label != "controller" and "controller_acceptance_mode" in spec:
        raise ContractError(f"{label}.controller_acceptance_mode is supported only for the controller")
    if label == "controller":
        acceptance_mode = spec.get("controller_acceptance_mode", "resume")
        if acceptance_mode not in ("resume", "fresh"):
            raise ContractError("controller.controller_acceptance_mode must be resume or fresh")
        spec["controller_acceptance_mode"] = acceptance_mode
    if reviewer:
        mode = spec.get("review_mode", "interactive")
        if mode not in ("interactive", "one_shot"):
            raise ContractError(f"{label}.review_mode must be interactive or one_shot")
        if mode == "one_shot" and cli == "kimi":
            raise ContractError(f"{label}.review_mode one_shot is supported for codex and pi adapters only, not kimi")
        spec["review_mode"] = mode
    for key in ("model", "provider"):
        if not isinstance(spec.get(key), str) or not spec[key].strip():
            raise ContractError(f"{label}.{key} must be a non-empty string")
    allowed_efforts = ADAPTER_EFFORTS[cli]
    if spec.get("effort") not in allowed_efforts:
        raise ContractError(f"{label}.effort must be {', '.join(allowed_efforts)} for the {cli} adapter")
    service_group = [key for key in ("service_type", "service_vendor", "service_endpoint") if key in spec]
    service_fields = service_group + (["model_alias"] if "model_alias" in spec else [])
    if service_fields and cli != "kimi":
        raise ContractError(f"{label}: Kimi service identity fields are supported only for the kimi adapter")
    if service_group and (len(service_group) != 3 or "model_alias" not in spec):
        raise ContractError("controller.service_type, service_vendor, service_endpoint and model_alias must be provided together")
    if label == "controller" and cli == "kimi" and not offline_fake_enabled() and len(service_fields) != 4:
        raise ContractError("real Kimi controller needs service_type, service_vendor, service_endpoint and model_alias; wire provider alone is not vendor evidence")
    for key in service_fields:
        if not isinstance(spec.get(key), str) or not spec[key].strip():
            raise ContractError(f"{label}.{key} must be a non-empty string")
    if "service_endpoint" in spec and not spec["service_endpoint"].startswith("https://"):
        raise ContractError("controller.service_endpoint must use HTTPS")
    if "timeout_seconds" in spec and (type(spec["timeout_seconds"]) is not int or spec["timeout_seconds"] <= 0):
        raise ContractError(f"{label}.timeout_seconds must be positive")
    role_home(spec, label)
    if type(spec.get("estimated_tokens")) is not int or spec["estimated_tokens"] <= 0:
        raise ContractError(f"{label}.estimated_tokens must be a positive integer")
    if "estimated_cost_usd" in spec:
        positive_decimal(spec["estimated_cost_usd"], f"{label}.estimated_cost_usd")
    if spec.get("external_call", True) is not True:
        raise ContractError(f"{label}.external_call must be true; use exact authorization even for a local CLI double")


def validate_provider_access(spec, label):
    access_mode = spec.get("access_mode")
    attestation = spec.get("provider_spend_limit")
    if access_mode is None:
        if attestation is None:
            raise ContractError(
                f"{label}.access_mode must explicitly be subscription or metered_api; "
                "legacy metered_api contracts require provider_spend_limit")
        access_mode = "metered_api"
    if access_mode not in ("subscription", "metered_api"):
        raise ContractError(f"{label}.access_mode must be subscription or metered_api")
    spec["access_mode"] = access_mode
    if access_mode == "subscription":
        if attestation is not None:
            raise ContractError(f"{label}.provider_spend_limit is not applicable to subscription access")
        return
    if attestation is None:
        return
    service_vendor = spec.get("service_vendor", spec["provider"])
    if not isinstance(attestation, dict) or attestation.get("provider") != service_vendor \
            or not isinstance(attestation.get("confirmed_at"), str) \
            or not isinstance(attestation.get("currency"), str):
        raise ContractError(f"{label} has an invalid non-secret provider_spend_limit attestation")
    positive_decimal(attestation.get("cap"), f"{label} provider_spend_limit.cap")


SPEC_SOURCE_MAX_FILE_BYTES = 512 * 1024
SPEC_SOURCE_MAX_TOTAL_BYTES = 256 * 1024
CONTRACT_MATRIX_MAX_ROWS = 60
CONTRACT_MATRIX_MAX_BYTES = 200 * 1024
CONTRACT_MATRIX_ROW_KEYS = ("id", "spec_ref", "field_case", "input_units_null", "formula_guard",
                            "expected", "test_spec")


def load_spec_sources(spec_paths, base_dir=None):
    if not isinstance(spec_paths, list) \
            or any(not isinstance(path, str) or not path.strip() for path in spec_paths):
        raise ContractError("spec_paths must be an array of non-empty strings")
    sources = []
    total = 0
    for declared in spec_paths:
        expanded = os.path.expanduser(declared)
        candidate = expanded if os.path.isabs(expanded) else os.path.join(base_dir or os.getcwd(), expanded)
        if os.path.islink(candidate):
            raise ContractError(f"spec_paths entry must not be a symlink: {declared}")
        absolute = os.path.realpath(os.path.abspath(candidate))
        if secret_file_path(absolute):
            raise ContractError(f"spec_paths entry must not be a common secret file: {declared}")
        if not os.path.isfile(absolute):
            raise ContractError(f"spec_paths entry is not a regular file: {declared}")
        size = os.path.getsize(absolute)
        if size > SPEC_SOURCE_MAX_FILE_BYTES:
            raise ContractError(f"spec_paths file exceeds {SPEC_SOURCE_MAX_FILE_BYTES} bytes: {declared}")
        total += size
        if total > SPEC_SOURCE_MAX_TOTAL_BYTES:
            raise ContractError(f"spec_paths total size exceeds {SPEC_SOURCE_MAX_TOTAL_BYTES} bytes")
        with open(absolute, "rb") as stream:
            raw = stream.read(SPEC_SOURCE_MAX_FILE_BYTES + 1)
        if len(raw) > SPEC_SOURCE_MAX_FILE_BYTES:
            raise ContractError(f"spec_paths file exceeds {SPEC_SOURCE_MAX_FILE_BYTES} bytes: {declared}")
        try:
            text = raw.decode("utf-8")
        except UnicodeDecodeError as exc:
            raise ContractError(f"spec_paths file is not valid UTF-8: {declared}") from exc
        sources.append({"path": declared, "sha256": hashlib.sha256(raw).hexdigest(), "content": text})
    return sources


SOURCE_ADAPTER_MAX_BYTES = 16 * 1024 * 1024
SOURCE_COMMAND_DEFAULT_MAX_BYTES = 1024 * 1024
SOURCE_COMMAND_MAX_BYTES = 4 * 1024 * 1024
RULE_SOURCE_MAX_FILE_BYTES = 256 * 1024
RULE_SOURCE_MAX_TOTAL_BYTES = 1024 * 1024


def canonical_check_action(check):
    env = check.get("env") or {}
    if env:
        payload = {"command": list(check["command"]),
                   "env": {key: env[key] for key in sorted(env)}}
    else:
        payload = list(check["command"])
    return canonical_action("check", check["id"], payload)


def canonical_source_action(entry):
    payload = {"command": list(entry["command"]),
               "timeout_seconds": entry["timeout_seconds"]}
    if entry.get("cwd"):
        payload["cwd"] = entry["cwd"]
    return canonical_action("source", entry["id"], payload)


def validate_check_env(env, label):
    if not isinstance(env, dict):
        raise ContractError(f"{label} must be an object of string environment values")
    normalized = {}
    for key, value in env.items():
        if not isinstance(key, str) or not re.fullmatch(r"[A-Z_][A-Z0-9_]*", key):
            raise ContractError(f"{label} keys must match [A-Z_][A-Z0-9_]*: {key!r}")
        if SECRET_KEY.search(key) or key == "KEY" or key.endswith("_KEY"):
            raise ContractError(f"{label} key looks like a secret name: {key}")
        if not isinstance(value, str) or "\x00" in value:
            raise ContractError(f"{label}.{key} must be a string without NUL bytes")
        if contains_environment_secret(value):
            raise ContractError(f"{label}.{key} value contains an environment secret")
        normalized[key] = value
    return normalized


def _positive_bounded_int(value, label, minimum, maximum):
    if type(value) is not int or not minimum <= value <= maximum:
        raise ContractError(f"{label} must be an integer in {minimum}..{maximum}")
    return value


def validate_sources(sources, base_dir=None, default_source_max_bytes=None):
    default_cap = default_source_max_bytes if default_source_max_bytes is not None else SOURCE_COMMAND_DEFAULT_MAX_BYTES
    if not isinstance(sources, list):
        raise ContractError("sources must be an array of source adapter objects")
    normalized = []
    seen_ids = set()
    for index, entry in enumerate(sources):
        if not isinstance(entry, dict):
            raise ContractError(f"sources[{index}] must be an object")
        kind = entry.get("kind")
        label = f"sources[{index}]"
        if kind == "local_files":
            allowed_keys = {"kind", "paths", "max_file_bytes", "max_total_bytes", "id", "source_ref"}
            if set(entry) - allowed_keys:
                raise ContractError(f"{label} local_files has unsupported keys: {sorted(set(entry) - allowed_keys)}")
            sid = entry.get("id", f"local-files-{index}")
            if not isinstance(sid, str) or not IDENTIFIER.fullmatch(sid):
                raise ContractError(f"{label} id must match [A-Za-z0-9][A-Za-z0-9._-]{{0,63}}")
            paths = entry.get("paths")
            if not isinstance(paths, list) or not paths \
                    or any(not isinstance(p, str) or not p.strip() for p in paths):
                raise ContractError(f"{label}.paths must be a non-empty array of non-empty strings")
            max_file = _positive_bounded_int(entry.get("max_file_bytes", SPEC_SOURCE_MAX_FILE_BYTES),
                                             f"{label}.max_file_bytes", 1, SPEC_SOURCE_MAX_FILE_BYTES)
            max_total = _positive_bounded_int(entry.get("max_total_bytes", SPEC_SOURCE_MAX_TOTAL_BYTES),
                                              f"{label}.max_total_bytes", 1, SPEC_SOURCE_MAX_TOTAL_BYTES)
            item = {"kind": kind, "id": sid, "paths": list(paths),
                    "max_file_bytes": max_file, "max_total_bytes": max_total}
        elif kind == "command":
            allowed_keys = {"kind", "id", "source_ref", "command", "timeout_seconds", "max_output_bytes",
                            "source_max_bytes", "cwd"}
            if set(entry) - allowed_keys:
                raise ContractError(f"{label} command has unsupported keys: {sorted(set(entry) - allowed_keys)}")
            sid = entry.get("id")
            if not isinstance(sid, str) or not IDENTIFIER.fullmatch(sid):
                raise ContractError(f"{label} command id must be a non-empty identifier")
            command = list(entry.get("command")) if isinstance(entry.get("command"), list) else entry.get("command")
            validate_command(command, f"{label} command {sid}", agent=False)
            if "max_output_bytes" in entry and "source_max_bytes" in entry \
                    and entry["max_output_bytes"] != entry["source_max_bytes"]:
                raise ContractError(f"{label} max_output_bytes and source_max_bytes must match when both set")
            raw_cap = entry.get("source_max_bytes", entry.get("max_output_bytes", default_cap))
            item = {"kind": kind, "id": sid, "command": list(command),
                    "timeout_seconds": _positive_bounded_int(entry.get("timeout_seconds", 300),
                                                           f"{label}.timeout_seconds", 1, 3600),
                    "max_output_bytes": _positive_bounded_int(raw_cap, f"{label}.source_max_bytes",
                                                             1, SOURCE_COMMAND_MAX_BYTES)}
            if "cwd" in entry:
                if not isinstance(entry["cwd"], str) or not entry["cwd"].strip():
                    raise ContractError(f"{label}.cwd must be a non-empty relative path string")
                cwd_expanded = os.path.expanduser(entry["cwd"].strip()).replace("\\", "/")
                cwd_norm = os.path.normpath(cwd_expanded).replace("\\", "/")
                if cwd_expanded.startswith("/") or cwd_norm == ".." or cwd_norm.startswith("../") \
                        or cwd_norm.startswith("~"):
                    raise ContractError(f"{label}.cwd must be relative inside the contract directory")
                item["cwd"] = cwd_norm
        elif kind == "mcp_bridge":
            allowed_keys = {"kind", "id", "source_ref", "input_file", "expected_sha256", "max_output_bytes"}
            if set(entry) - allowed_keys:
                raise ContractError(f"{label} mcp_bridge has unsupported keys: {sorted(set(entry) - allowed_keys)}")
            sid = entry.get("id")
            if not isinstance(sid, str) or not IDENTIFIER.fullmatch(sid):
                raise ContractError(f"{label} mcp_bridge id must be a non-empty identifier")
            if not isinstance(entry.get("input_file"), str) or not entry["input_file"].strip():
                raise ContractError(f"{label}.input_file must be a non-empty path string")
            expected = entry.get("expected_sha256")
            if expected is not None and (not isinstance(expected, str) or not re.fullmatch(r"[0-9a-f]{64}", expected)):
                raise ContractError(f"{label}.expected_sha256 must be 64 lowercase hex characters")
            item = {"kind": kind, "id": sid, "input_file": entry["input_file"],
                    "max_output_bytes": _positive_bounded_int(entry.get("max_output_bytes", SOURCE_ADAPTER_MAX_BYTES),
                                                            f"{label}.max_output_bytes", 1, MAX_CAPTURE_BYTES)}
            if expected is not None:
                item["expected_sha256"] = expected
        else:
            raise ContractError(f"{label}.kind must be one of local_files, command, mcp_bridge")
        if "source_ref" in entry:
            if not isinstance(entry["source_ref"], str) or not entry["source_ref"].strip():
                raise ContractError(f"{label}.source_ref must be a non-empty string when present")
            item["source_ref"] = entry["source_ref"]
        if sid in seen_ids:
            raise ContractError(f"duplicate source adapter id: {sid}")
        seen_ids.add(sid)
        normalized.append(item)
    return normalized


def _resolve_adapter_path(path, base_dir):
    expanded = os.path.expanduser(path)
    candidate = expanded if os.path.isabs(expanded) else os.path.join(base_dir or os.getcwd(), expanded)
    return candidate


def _decode_source_bytes(raw, label, max_bytes, require_nonempty=False):
    if len(raw) > max_bytes:
        raise ContractError(f"{label} exceeds {max_bytes} bytes")
    if require_nonempty and not raw:
        raise ContractError(f"{label} produced empty content")
    try:
        text = raw.decode("utf-8")
    except UnicodeDecodeError as exc:
        raise ContractError(f"{label} is not valid UTF-8") from exc
    if contains_environment_secret(text):
        raise ContractError(f"{label} contains environment secret values; refusing to persist source")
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
             "byte_size": len(item["content"].encode("utf-8")), "retrieved_at": utcnow()}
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
        now = utcnow()
        if kind == "local_files":
            entry_total = 0
            for declared in entry["paths"]:
                candidate = _resolve_adapter_path(declared, base_dir)
                if os.path.islink(candidate):
                    raise ContractError(f"local_files source must not be a symlink: {declared}")
                absolute = os.path.realpath(os.path.abspath(candidate))
                if secret_file_path(absolute):
                    raise ContractError(f"local_files source is a secret path: {declared}")
                if not os.path.isfile(absolute):
                    raise ContractError(f"local_files source is not a regular file: {declared}")
                size = os.path.getsize(absolute)
                if size > entry["max_file_bytes"]:
                    raise ContractError(f"local_files source exceeds max_file_bytes: {declared}")
                entry_total += size
                if entry_total > entry["max_total_bytes"]:
                    raise ContractError(f"local_files entry exceeds max_total_bytes for source {sid}")
                with open(absolute, "rb") as stream:
                    raw = stream.read(entry["max_file_bytes"] + 1)
                text = _decode_source_bytes(raw, f"local_files {declared}", entry["max_file_bytes"])
                digest = hashlib.sha256(raw).hexdigest()
                spec_sources.append({"path": declared, "sha256": digest, "content": text})
                records.append({"source_id": sid, "adapter_kind": kind,
                                "source_ref": entry.get("source_ref") or declared,
                                "verbatim_path": absolute, "content_sha256": digest,
                                "byte_size": len(raw), "retrieved_at": now})
        elif kind == "command":
            action = canonical_source_action(entry)
            if action not in (authorized_actions or []):
                raise ContractError(f"source fetch command is not explicitly authorized: {action}")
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
                raise ContractError(f"command source {sid} cwd is not a directory: {entry.get('cwd')}")
            if entry.get("cwd"):
                ensure_inside(work_cwd, base_real, "command source cwd")
            result = run_process(entry["command"], work_cwd, stdout_path, stderr_path,
                                 timeout, lock_fd=None, home=None, raw_output=True)
            if result.get("exit_code") != 0 or result.get("timed_out") or result.get("output_truncated"):
                raise ContractError(f"command source {sid} failed: exit={result.get('exit_code')} "
                                    f"timed_out={result.get('timed_out')}")
            with open(stdout_path, "rb") as stream:
                raw = stream.read(entry["max_output_bytes"] + 1)
            text = _decode_source_bytes(raw, f"command source {sid}", entry["max_output_bytes"], require_nonempty=True)
            snapshot_path = os.path.join(adapter_dir, f"{sid}.txt")
            atomic_write(snapshot_path, text)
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
                raise ContractError(f"mcp_bridge input_file must not be a symlink: {entry['input_file']}")
            absolute_in = os.path.realpath(os.path.abspath(candidate))
            if not os.path.isabs(expanded_in):
                ensure_inside(absolute_in, os.path.realpath(os.path.abspath(state_dir)), "mcp_bridge input_file")
            if secret_file_path(absolute_in) or secret_file_path(entry["input_file"]):
                raise ContractError(f"mcp_bridge input_file is a secret path: {entry['input_file']}")
            if not os.path.isfile(absolute_in):
                raise ContractError(f"mcp_bridge input_file is missing: {entry['input_file']}")
            size = os.path.getsize(absolute_in)
            if size > entry["max_output_bytes"]:
                raise ContractError(f"mcp_bridge input exceeds max_output_bytes for {sid}")
            with open(absolute_in, "rb") as stream:
                raw = stream.read(entry["max_output_bytes"] + 1)
            if entry.get("expected_sha256") and hashlib.sha256(raw).hexdigest() != entry["expected_sha256"]:
                raise ContractError(f"mcp_bridge expected_sha256 mismatch for source {sid}")
            text = _decode_source_bytes(raw, f"mcp_bridge source {sid}", entry["max_output_bytes"],
                                        require_nonempty=True)
            snapshot_path = os.path.join(adapter_dir, f"{sid}.txt")
            atomic_write(snapshot_path, text)
            os.chmod(snapshot_path, 0o600)
            digest = hashlib.sha256(raw).hexdigest()
            spec_sources.append({"path": snapshot_path, "sha256": digest, "content": text})
            records.append({"source_id": sid, "adapter_kind": kind,
                            "source_ref": entry.get("source_ref") or entry["input_file"],
                            "verbatim_path": snapshot_path, "content_sha256": digest,
                            "byte_size": len(raw), "retrieved_at": now})
    return spec_sources, records


def _relative_workspace_entry(value, label, allow_secret=False):
    if not isinstance(value, str) or not value.strip():
        raise ContractError(f"{label} entries must be non-empty strings")
    cleaned = value.strip().replace("\\", "/").rstrip("/")
    validate_repository_path(cleaned, label, glob=False)
    if cleaned in ("", ".") or cleaned.startswith("/") or contains_git_segment(cleaned):
        raise ContractError(f"{label} entry is not a valid relative path: {value}")
    if not allow_secret and secret_file_path(cleaned):
        raise ContractError(f"{label} entry must not be a secret file: {value}")
    return cleaned


def validate_workspace_config(raw, check_ids=None):
    if raw is None:
        raw = {}
    if not isinstance(raw, dict):
        raise ContractError("workspace_config must be an object")
    allowed_keys = {"dead_repo_names", "excluded_repo_paths", "required_coverage_repos",
                    "required_coverage_spec_items", "rule_files", "branch_required_template",
                    "default_base_branch", "max_discovery_protocol_retries", "spec_gap_policy",
                    "repo_scan_depth", "max_scan_depth", "exclude_dirs", "excluded_repos",
                    "source_max_bytes", "wave_gate_checks"}
    unknown = set(raw) - allowed_keys
    if unknown:
        raise ContractError(f"workspace_config has unsupported keys: {sorted(unknown)}")
    if "max_scan_depth" in raw and "repo_scan_depth" in raw \
            and raw["max_scan_depth"] != raw["repo_scan_depth"]:
        raise ContractError("workspace_config.max_scan_depth and repo_scan_depth must match when both set")
    normalized = {}
    for key in ("dead_repo_names", "excluded_repo_paths", "excluded_repos", "exclude_dirs", "required_coverage_repos"):
        items = raw.get(key, [])
        if not isinstance(items, list):
            raise ContractError(f"workspace_config.{key} must be an array")
        cleaned_list = []
        for item in items:
            cleaned = _relative_workspace_entry(item, f"workspace_config.{key}", allow_secret=True)
            if cleaned not in cleaned_list:
                cleaned_list.append(cleaned)
        normalized[key] = cleaned_list
    if "source_max_bytes" in raw:
        normalized["source_max_bytes"] = _positive_bounded_int(
            raw["source_max_bytes"], "workspace_config.source_max_bytes", 1, SOURCE_COMMAND_MAX_BYTES)
    for key in ("required_coverage_spec_items",):
        items = raw.get(key, [])
        if not isinstance(items, list) or any(not isinstance(i, str) or not i.strip() for i in items):
            raise ContractError(f"workspace_config.{key} must be an array of non-empty strings")
        normalized[key] = list(dict.fromkeys(i.strip() for i in items))
    rule_files = raw.get("rule_files", [])
    if not isinstance(rule_files, list):
        raise ContractError("workspace_config.rule_files must be an array of relative paths")
    normalized["rule_files"] = []
    for item in rule_files:
        cleaned = _relative_workspace_entry(item, "workspace_config.rule_files")
        if cleaned not in normalized["rule_files"]:
            normalized["rule_files"].append(cleaned)
    template = raw.get("branch_required_template",
                       "In repository {{service}} create or switch to branch {{expected_branch}} (base {{base_branch}})")
    if not isinstance(template, str) or not template.strip():
        raise ContractError("workspace_config.branch_required_template must be a non-empty string")
    normalized["branch_required_template"] = template
    if "default_base_branch" in raw:
        if not isinstance(raw["default_base_branch"], str) or not raw["default_base_branch"].strip():
            raise ContractError("workspace_config.default_base_branch must be a non-empty string")
        normalized["default_base_branch"] = raw["default_base_branch"].strip()
    normalized["max_discovery_protocol_retries"] = _positive_bounded_int(
        raw.get("max_discovery_protocol_retries", 3), "workspace_config.max_discovery_protocol_retries", 0, 20)
    policy = raw.get("spec_gap_policy", "proceed")
    if policy not in ("proceed", "require_assumptions"):
        raise ContractError("workspace_config.spec_gap_policy must be proceed or require_assumptions")
    normalized["spec_gap_policy"] = policy
    depth = _positive_bounded_int(raw.get("max_scan_depth", raw.get("repo_scan_depth", 3)),
                                  "workspace_config.max_scan_depth", 1, 8)
    normalized["repo_scan_depth"] = depth
    normalized["max_scan_depth"] = depth
    wave_checks = raw.get("wave_gate_checks", [])
    if not isinstance(wave_checks, list) or any(not isinstance(c, str) or not c for c in wave_checks):
        raise ContractError("workspace_config.wave_gate_checks must be an array of check ids")
    if check_ids is not None:
        unknown_checks = sorted(set(wave_checks) - set(check_ids))
        if unknown_checks:
            raise ContractError(f"workspace_config.wave_gate_checks reference unknown check ids: {unknown_checks}")
    normalized["wave_gate_checks"] = list(dict.fromkeys(wave_checks))
    return normalized


def ingest_rule_sources(rule_files, workspace_root):
    sources = []
    total = 0
    for rel in rule_files or []:
        candidate = os.path.join(workspace_root, rel)
        if os.path.islink(candidate):
            raise ContractError(f"rule_files entry must not be a symlink: {rel}")
        absolute = os.path.realpath(candidate)
        ensure_inside(absolute, workspace_root, "rule file")
        if secret_file_path(rel):
            raise ContractError(f"rule_files entry is a secret file: {rel}")
        if not os.path.isfile(absolute):
            raise ContractError(f"rule_files entry is not a regular file: {rel}")
        size = os.path.getsize(absolute)
        if size > RULE_SOURCE_MAX_FILE_BYTES:
            raise ContractError(f"rule_files entry exceeds {RULE_SOURCE_MAX_FILE_BYTES} bytes: {rel}")
        total += size
        if total > RULE_SOURCE_MAX_TOTAL_BYTES:
            raise ContractError(f"rule_files total exceeds {RULE_SOURCE_MAX_TOTAL_BYTES} bytes")
        with open(absolute, "rb") as stream:
            raw = stream.read(RULE_SOURCE_MAX_FILE_BYTES + 1)
        try:
            text = raw.decode("utf-8")
        except UnicodeDecodeError as exc:
            raise ContractError(f"rule_files entry is not valid UTF-8: {rel}") from exc
        sources.append({"path": rel, "sha256": hashlib.sha256(raw).hexdigest(), "content": text})
    return sources


def validate_contract(source, base_dir=None, enforce_reviewer_floor=None):
    if not isinstance(source, dict) or source.get("schema_version") != SCHEMA_VERSION:
        raise ContractError(f"schema_version must be {SCHEMA_VERSION}")
    check_no_secrets(source)
    contract = copy.deepcopy(source)
    has_repo = "repository" in contract and contract.get("repository") is not None
    has_ws = "workspace_root" in contract and contract.get("workspace_root") is not None
    if has_repo and has_ws:
        raise ContractError("repository and workspace_root are mutually exclusive; provide exactly one")
    if not has_repo and not has_ws:
        raise ContractError("exactly one of repository or workspace_root must be a non-empty string")
    if not isinstance(contract.get("task"), str) or not contract["task"].strip():
        raise ContractError("task must be a non-empty string")
    is_workspace = has_ws
    if is_workspace:
        if not isinstance(contract["workspace_root"], str) or not contract["workspace_root"].strip():
            raise ContractError("workspace_root must be a non-empty string")
        ws_input = os.path.expanduser(contract["workspace_root"])
        if not os.path.isabs(ws_input) and base_dir is not None:
            ws_input = os.path.join(base_dir, ws_input)
        if os.path.islink(ws_input):
            raise ContractError(f"workspace_root must not be a symlink: {ws_input}")
        repository = os.path.realpath(os.path.abspath(ws_input))
        if not os.path.isdir(repository):
            raise ContractError(f"workspace_root is not a directory: {repository}")
        contract["workspace_root"] = repository
        contract["repository"] = repository
    else:
        if not isinstance(contract.get("repository"), str) or not contract["repository"].strip():
            raise ContractError("repository must be a non-empty string")
        repository_input = os.path.expanduser(contract["repository"])
        if not os.path.isabs(repository_input) and base_dir is not None:
            repository_input = os.path.join(base_dir, repository_input)
        repository = os.path.realpath(os.path.abspath(repository_input))
        if not os.path.isdir(repository):
            raise ContractError(f"repository is not a directory: {repository}")
        try:
            root = git_output(repository, ["rev-parse", "--show-toplevel"]).strip()
            git_output(repository, ["rev-parse", "--verify", "HEAD"])
            configured_worktree = local_process(["git", "-C", repository, "config", "--local", "--get", "core.worktree"],
                                               check=False)
        except (OSError, subprocess.CalledProcessError) as exc:
            raise ContractError(f"repository must be a Git worktree with a commit: {repository}") from exc
        if os.path.realpath(root) != repository:
            raise ContractError("repository must be the Git worktree root")
        if not os.path.isdir(os.path.join(repository, ".git")) or os.path.islink(os.path.join(repository, ".git")):
            raise ContractError("repository must use a local .git directory so its isolated copy cannot share Git state")
        if configured_worktree.returncode == 0:
            raise ContractError("repository-local core.worktree is not accepted in an isolated copy")
        if configured_worktree.returncode != 1:
            raise ContractError("cannot inspect repository-local core.worktree")
        contract["repository"] = repository

    if is_workspace and "allowed_writes" not in contract:
        contract["allowed_writes"] = ["*"]
    else:
        require_list(contract, "allowed_writes")
        for pattern in contract["allowed_writes"]:
            validate_repository_path(pattern, "allowed_writes entries", glob=True)
            first_segment = pattern.split("/", 1)[0]
            if any(character in first_segment for character in "*?["):
                raise ContractError("allowed_writes must use a literal first path segment so glob matching cannot reach .git")
            if secret_file_path(pattern):
                raise ContractError("allowed_writes must not include common secret files")
    for key in ("allowed_actions", "forbidden_actions"):
        require_list(contract, key)
        if not all(isinstance(x, str) and x.strip() for x in contract[key]):
            raise ContractError(f"{key} entries must be non-empty strings")

    done = contract.get("definition_of_done")
    if not isinstance(done, dict):
        raise ContractError("definition_of_done must be an object")
    checks = done.get("checks")
    if not isinstance(checks, list) or not checks:
        raise ContractError("definition_of_done.checks must contain at least one command")
    ids = set()
    for check in checks:
        if not isinstance(check, dict) or not isinstance(check.get("id"), str) or not IDENTIFIER.fullmatch(check["id"]):
            raise ContractError("each definition_of_done check needs an id matching [A-Za-z0-9._-]")
        if check["id"] in ids:
            raise ContractError(f"duplicate check id: {check['id']}")
        ids.add(check["id"])
        check.setdefault("max_calls", 1000)
        validate_command(check.get("command"), f"check {check['id']}", agent=False)
        if not isinstance(check.get("cwd", "."), str):
            raise ContractError(f"check {check['id']}.cwd must be a string")
        if check.get("cwd", ".") != ".":
            validate_repository_path(check.get("cwd", "."), f"check {check['id']}.cwd")
        if type(check.get("timeout_seconds", 300)) is not int or check.get("timeout_seconds", 300) <= 0:
            raise ContractError(f"check {check['id']}.timeout_seconds must be positive")
        if type(check.get("max_calls", 1000)) is not int or not 0 < check.get("max_calls", 1000) <= 1000:
            raise ContractError(f"check {check['id']}.max_calls must be an integer in 1..1000")
        if not isinstance(check.get("external_call", True), bool):
            raise ContractError(f"check {check['id']}.external_call must be boolean")
        if "estimated_tokens" in check \
                and (type(check["estimated_tokens"]) is not int or check["estimated_tokens"] <= 0):
            raise ContractError(f"check {check['id']}.estimated_tokens must be a positive integer")
        if "estimated_cost_usd" in check:
            positive_decimal(check["estimated_cost_usd"], f"check {check['id']}.estimated_cost_usd")
        if "env" in check:
            check["env"] = validate_check_env(check["env"], f"check {check['id']}.env")
        if "repo" in check and (not isinstance(check["repo"], str) or not check["repo"].strip()):
            raise ContractError(f"check {check['id']}.repo must be a non-empty string when present")
    artifacts = done.get("artifacts", [])
    if not isinstance(artifacts, list) or not all(isinstance(x, str) and x for x in artifacts):
        raise ContractError("definition_of_done.artifacts must be an array of relative paths")
    for path in artifacts:
        validate_repository_path(path, "artifact paths")
        if secret_file_path(path):
            raise ContractError("artifact paths must not include common secret files")
        if not allowed(path, contract["allowed_writes"]):
            raise ContractError(f"artifact is not in allowed_writes: {path}")

    if "executor_check_policy" in contract \
            and contract["executor_check_policy"] not in ("executor_must_test", "run_before_launcher", "launcher_only"):
        raise ContractError("executor_check_policy must be executor_must_test, run_before_launcher or launcher_only")
    for policy_key, policy_values in (("review_policy", ("final_only", "every_stage", "milestones")),
                                     ("controller_review_policy", ("aggregate", "llm_evaluate"))):
        if policy_key in contract and contract[policy_key] not in policy_values:
            raise ContractError(f"{policy_key} must be one of {', '.join(policy_values)}")
    if "verdict_format" in contract \
            and (type(contract["verdict_format"]) is not int or contract["verdict_format"] not in (1, 2)):
        raise ContractError("verdict_format must be integer 1 or 2")
    if "spec_paths" in contract and (not isinstance(contract["spec_paths"], list)
                                     or any(not isinstance(path, str) or not path.strip()
                                            for path in contract["spec_paths"])):
        raise ContractError("spec_paths must be an array of non-empty strings")
    if is_workspace:
        contract["workspace_config"] = validate_workspace_config(contract.get("workspace_config", {}), ids)
    elif "workspace_config" in contract:
        raise ContractError("workspace_config is supported only with workspace_root")
    if "sources" in contract:
        contract["sources"] = validate_sources(
            contract["sources"], base_dir,
            default_source_max_bytes=(contract.get("workspace_config") or {}).get("source_max_bytes"))
    if "tags" in contract and (not isinstance(contract["tags"], list) or len(contract["tags"]) > 8
                               or any(not isinstance(tag, str) or not tag.strip() or len(tag) > 40
                                      for tag in contract["tags"])):
        raise ContractError("tags must be up to 8 non-empty strings of at most 40 characters")
    task_size = contract.get("task_size", "M")
    if not isinstance(task_size, str) or task_size not in ("S", "M", "L"):
        raise ContractError("task_size must be S, M or L")
    contract["task_size"] = task_size
    copy_ignored = contract.get("workspace_copy_ignored", [])
    if not isinstance(copy_ignored, list) or len(copy_ignored) > 32 \
            or any(not isinstance(item, str) or not item.strip() or len(item) > 512 for item in copy_ignored):
        raise ContractError("workspace_copy_ignored must be an array of up to 32 non-empty relative paths")
    normalized_copy = []
    for entry in copy_ignored:
        cleaned = entry.strip().rstrip("/")
        validate_repository_path(cleaned, "workspace_copy_ignored entries")
        if cleaned in ("", ".") or secret_file_path(cleaned):
            raise ContractError(f"workspace_copy_ignored entry is forbidden: {entry}")
        if cleaned not in normalized_copy:
            normalized_copy.append(cleaned)
    contract["workspace_copy_ignored"] = normalized_copy
    max_parallel = contract.get("max_parallel_executors", 2)
    if type(max_parallel) is not int or max_parallel not in (1, 2, 3):
        raise ContractError("max_parallel_executors must be 1, 2 or 3")
    contract["max_parallel_executors"] = max_parallel
    executor_context = contract.get("executor_context", {})
    if not isinstance(executor_context, dict) \
            or set(executor_context) - {"paths", "max_file_bytes", "max_total_bytes"}:
        raise ContractError("executor_context accepts only paths, max_file_bytes and max_total_bytes")
    context_paths = executor_context.get("paths", [])
    if not isinstance(context_paths, list) or not all(isinstance(path, str) and path for path in context_paths) \
            or len(set(context_paths)) != len(context_paths):
        raise ContractError("executor_context.paths must be a unique array of repository-relative file paths")
    max_file_bytes = executor_context.get("max_file_bytes", 64 * 1024)
    max_total_bytes = executor_context.get("max_total_bytes", 256 * 1024)
    if type(max_file_bytes) is not int or not 0 < max_file_bytes <= MAX_CAPTURE_BYTES \
            or type(max_total_bytes) is not int or not 0 < max_total_bytes <= MAX_EVIDENCE_BYTES:
        raise ContractError("executor_context byte limits exceed their supported bounds")
    context_total = 0
    for path in context_paths:
        validate_repository_path(path, "executor_context.paths entries")
        if secret_file_path(path):
            raise ContractError("executor_context.paths must not include common secret files")
        absolute = os.path.realpath(os.path.join(repository, path))
        ensure_inside(absolute, repository, "executor context path")
        if os.path.islink(absolute) or not os.path.isfile(absolute):
            raise ContractError(f"executor context is not a regular file: {path}")
        size = os.path.getsize(absolute)
        if size > max_file_bytes:
            raise ContractError(f"executor context file exceeds max_file_bytes: {path}")
        context_total += size
    if context_total > max_total_bytes:
        raise ContractError("executor_context contents exceed max_total_bytes")
    contract["executor_context"] = {"paths": list(context_paths), "max_file_bytes": max_file_bytes,
                                      "max_total_bytes": max_total_bytes}

    review_context = contract.get("review_context", {})
    if not isinstance(review_context, dict) \
            or set(review_context) - {"paths", "max_file_bytes", "max_total_bytes"}:
        raise ContractError("review_context accepts only paths, max_file_bytes and max_total_bytes")
    review_paths = review_context.get("paths", [])
    if not isinstance(review_paths, list) or not all(isinstance(path, str) and path for path in review_paths):
        raise ContractError("review_context.paths must be an array of file paths")
    review_file_limit = review_context.get("max_file_bytes", 64 * 1024)
    review_total_limit = review_context.get("max_total_bytes", 256 * 1024)
    if type(review_file_limit) is not int or not 0 < review_file_limit <= MAX_CAPTURE_BYTES \
            or type(review_total_limit) is not int or not 0 < review_total_limit <= MAX_EVIDENCE_BYTES:
        raise ContractError("review_context byte limits exceed their supported bounds")
    normalized_review_paths = []
    review_total = 0
    for path in review_paths:
        if secret_file_path(path):
            raise ContractError("review_context.paths must not include common secret files")
        if os.path.isabs(os.path.expanduser(path)):
            absolute = os.path.realpath(os.path.abspath(os.path.expanduser(path)))
            normalized = absolute
        else:
            validate_repository_path(path, "review_context.paths entries")
            absolute = os.path.realpath(os.path.join(repository, path))
            ensure_inside(absolute, repository, "review context path")
            normalized = path
        if os.path.islink(absolute) or not os.path.isfile(absolute):
            raise ContractError(f"review context is not a regular file: {path}")
        if normalized in normalized_review_paths:
            raise ContractError(f"duplicate review context path: {normalized}")
        size = os.path.getsize(absolute)
        if size > review_file_limit:
            raise ContractError(f"review context file exceeds max_file_bytes: {path}")
        review_total += size
        normalized_review_paths.append(normalized)
    if review_total > review_total_limit:
        raise ContractError("review_context contents exceed max_total_bytes")
    contract["review_context"] = {"paths": normalized_review_paths, "max_file_bytes": review_file_limit,
                                    "max_total_bytes": review_total_limit}

    declared_gaps = contract.get("declared_evidence_gaps", [])
    if not isinstance(declared_gaps, list) or not all(isinstance(item, str) and item.strip() for item in declared_gaps):
        raise ContractError("declared_evidence_gaps must be an array of non-empty strings")
    contract["declared_evidence_gaps"] = list(declared_gaps)

    deterministic = contract.get("deterministic_review", {})
    if not isinstance(deterministic, dict) \
            or set(deterministic) - {"required_strings", "forbidden_strings", "tsv", "links"}:
        raise ContractError("deterministic_review accepts required_strings, forbidden_strings, tsv and links")
    for kind in ("required_strings", "forbidden_strings"):
        rules = deterministic.get(kind, [])
        if not isinstance(rules, list):
            raise ContractError(f"deterministic_review.{kind} must be an array")
        for rule in rules:
            if not isinstance(rule, dict) or set(rule) - {"path", "values"}:
                raise ContractError(f"deterministic_review.{kind} entries accept only path and values")
            validate_repository_path(rule.get("path"), f"deterministic_review.{kind} path")
            if secret_file_path(rule["path"]) or not allowed(rule["path"], contract["allowed_writes"]):
                raise ContractError(f"deterministic_review path is secret or outside allowed_writes: {rule['path']}")
            if not isinstance(rule.get("values"), list) or not rule["values"] \
                    or not all(isinstance(value, str) and value for value in rule["values"]):
                raise ContractError(f"deterministic_review.{kind} values must be non-empty strings")
    tsv_rules = deterministic.get("tsv", [])
    if not isinstance(tsv_rules, list):
        raise ContractError("deterministic_review.tsv must be an array")
    for rule in tsv_rules:
        if not isinstance(rule, dict) or set(rule) - {"path", "columns", "unique_key", "required_columns"}:
            raise ContractError("deterministic_review.tsv entries accept path, columns, unique_key and required_columns")
        validate_repository_path(rule.get("path"), "deterministic_review.tsv path")
        if secret_file_path(rule["path"]) or not allowed(rule["path"], contract["allowed_writes"]):
            raise ContractError(f"deterministic_review.tsv path is secret or outside allowed_writes: {rule['path']}")
        if type(rule.get("columns")) is not int or rule["columns"] <= 0:
            raise ContractError("deterministic_review.tsv.columns must be positive")
        if not isinstance(rule.get("unique_key"), str) or not rule["unique_key"]:
            raise ContractError("deterministic_review.tsv.unique_key must be non-empty")
        if not isinstance(rule.get("required_columns", []), list) \
                or not all(isinstance(value, str) and value for value in rule.get("required_columns", [])):
            raise ContractError("deterministic_review.tsv.required_columns must be strings")
    link_rules = deterministic.get("links", [])
    if not isinstance(link_rules, list):
        raise ContractError("deterministic_review.links must be an array")
    for rule in link_rules:
        if not isinstance(rule, dict) or set(rule) - {"from", "to"}:
            raise ContractError("deterministic_review.links entries accept only from and to")
        for endpoint in (rule.get("from"), rule.get("to")):
            if not isinstance(endpoint, str) or ":" not in endpoint:
                raise ContractError("deterministic_review.links endpoints must be path:key")
            path, key = endpoint.rsplit(":", 1)
            validate_repository_path(path, "deterministic_review.links path")
            if secret_file_path(path) or not allowed(path, contract["allowed_writes"]) or not key:
                raise ContractError("deterministic_review.links endpoint is secret, outside writes or lacks a key")

    contract["deterministic_review"] = deterministic

    labeled_roles = []
    role_names = (("executor", False), ("controller", True)) if is_workspace else (("controller", False), ("executor", False))
    for role, optional in role_names:
        spec = contract.get(role)
        if spec is None and optional and is_workspace:
            contract.pop("controller", None)
            continue
        if not isinstance(spec, dict):
            raise ContractError(f"{role} must be an object")
        validate_role(spec, role)
        labeled_roles.append((role, spec))
    if is_workspace:
        discovery_spec = contract.get("discovery")
        if not isinstance(discovery_spec, dict):
            raise ContractError("discovery must be an object in workspace_root contracts")
        validate_role(discovery_spec, "discovery")
        labeled_roles.append(("discovery", discovery_spec))
    reviewers = contract.get("reviewers")
    if not isinstance(reviewers, list) or not reviewers:
        raise ContractError("at least one independent reviewer is required")
    reviewer_ids = set()
    homes = [spec["home"] for _label, spec in labeled_roles]
    for reviewer in reviewers:
        if not isinstance(reviewer, dict) or not isinstance(reviewer.get("id"), str) or not IDENTIFIER.fullmatch(reviewer["id"]):
            raise ContractError("each reviewer needs an id matching [A-Za-z0-9._-]")
        folded_id = reviewer["id"].casefold()
        if folded_id in reviewer_ids:
            raise ContractError(f"duplicate reviewer id ignoring case: {reviewer['id']}")
        reviewer_ids.add(folded_id)
        reviewer.setdefault("max_calls", 10)
        validate_role(reviewer, f"reviewer {reviewer['id']}", reviewer=True)
        homes.append(reviewer["home"])
        if not isinstance(reviewer.get("requirements"), str) or not reviewer["requirements"].strip():
            raise ContractError(f"reviewer {reviewer['id']} needs explicit requirements")
        if reviewer.get("required", True) is not True:
            raise ContractError("schema 2 requires every configured reviewer to pass")
        if type(reviewer.get("timeout_seconds", 600)) is not int or reviewer.get("timeout_seconds", 600) <= 0:
            raise ContractError(f"reviewer {reviewer['id']}.timeout_seconds must be positive")
        if type(reviewer.get("max_calls", 10)) is not int or reviewer.get("max_calls", 10) <= 0:
            raise ContractError(f"reviewer {reviewer['id']}.max_calls must be positive")
        labeled_roles.append((f"reviewer {reviewer['id']}", reviewer))
    non_pi_homes = [spec["home"] for label, spec in labeled_roles if role_cli(spec, label) != "pi"]
    validate_distinct_homes(non_pi_homes)

    budgets = contract.get("budgets")
    if not isinstance(budgets, dict):
        raise ContractError("budgets must be an object")
    budget_defaults = [("controller_turns", 80, 1000), ("executor_turns", 80, 1000),
                       ("reviewer_calls", 40, 1000), ("check_invocations", 400, 100000),
                       ("wall_seconds", 14400, 86400)]
    if is_workspace:
        budget_defaults.append(("discovery_turns", 20, 1000))
    for key, default, maximum in budget_defaults:
        budgets.setdefault(key, default)
        if type(budgets.get(key)) is not int or not 0 < budgets[key] <= maximum:
            raise ContractError(f"budgets.{key} must be an integer in 1..{maximum}")
    if "max_attempts_per_checkpoint" in budgets \
            and (type(budgets["max_attempts_per_checkpoint"]) is not int
                 or not 1 <= budgets["max_attempts_per_checkpoint"] <= 100):
        raise ContractError("budgets.max_attempts_per_checkpoint must be an integer in 1..100")
    for key in ("max_total_tokens", "max_input_tokens", "max_output_tokens"):
        if key in budgets and (type(budgets[key]) is not int or budgets[key] <= 0):
            raise ContractError(f"budgets.{key} must be a positive integer")
    if "max_cost_usd" in budgets:
        positive_decimal(budgets["max_cost_usd"], "budgets.max_cost_usd")
        if not offline_fake_enabled():
            raise ContractError("cost ceilings are unsupported by the real CLI usage records; use provider-side limits")

    authorizations = contract.get("authorized_external_actions", [])
    if not isinstance(authorizations, list) or not all(isinstance(x, str) for x in authorizations):
        raise ContractError("authorized_external_actions must be an array of exact action strings")
    calls = [(label.split()[0], label.split()[1] if " " in label else "", spec)
             for label, spec in labeled_roles]
    calls += [("check", check["id"], check) for check in checks]
    for kind, name, spec in calls:
        action = role_action(kind, name, spec) if kind != "check" else canonical_check_action(spec)
        required = kind != "check" or spec.get("external_call", True) or bool(spec.get("env"))
        if required and action not in authorizations:
            raise ContractError(f"external call is not explicitly authorized; add exact action: {action}")
        if kind != "check" and not offline_fake_enabled():
            validate_provider_access(spec, f"{kind} {name}".strip())
    for source_entry in contract.get("sources") or []:
        if source_entry["kind"] == "command":
            action = canonical_source_action(source_entry)
            if action not in authorizations:
                raise ContractError(f"source fetch command is not explicitly authorized; add exact action: {action}")
    if enforce_reviewer_floor is None:
        enforce_reviewer_floor = not offline_fake_enabled()
    if enforce_reviewer_floor:
        gaps = required_reviewer_gaps(reviewers, task_size)
        if gaps:
            raise ContractError("missing mandatory reviewers for real contracts: " + "; ".join(gaps))
    return contract


class FileLock:
    def __init__(self, path):
        self.path = path
        self.stream = None

    def __enter__(self):
        fd = os.open(self.path, os.O_RDWR | os.O_CREAT | getattr(os, "O_NOFOLLOW", 0), 0o600)
        self.stream = os.fdopen(fd, "r+", encoding="utf-8")
        try:
            fcntl.flock(self.stream.fileno(), fcntl.LOCK_EX | fcntl.LOCK_NB)
        except BlockingIOError as exc:
            self.stream.close()
            self.stream = None
            raise LockBusy(f"another launcher holds {self.path}") from exc
        self.stream.seek(0)
        self.stream.truncate()
        self.stream.write(json.dumps({"pid": os.getpid(), "hostname": os.uname().nodename, "acquired_at": utcnow()}))
        self.stream.flush()
        return self

    def __exit__(self, exc_type, exc, traceback):
        if self.stream is not None:
            fcntl.flock(self.stream.fileno(), fcntl.LOCK_UN)
            self.stream.close()
            self.stream = None


def user_state_root(create=False):
    override = os.environ.get("XDG_STATE_HOME")
    if override:
        root = os.path.realpath(os.path.abspath(os.path.expanduser(override)))
    else:
        root = os.path.join(pwd.getpwuid(os.getuid()).pw_dir, ".local", "state")
    root = os.path.join(root, "supervised-delivery")
    if create:
        os.makedirs(root, mode=0o700, exist_ok=True)
    return root


def usage_profile_path(create=False):
    return os.path.join(user_state_root(create), "usage-profiles.json")


def load_usage_profiles():
    if offline_fake_enabled() and not os.environ.get("XDG_STATE_HOME"):
        return {"version": 1, "roles": {}}
    path = usage_profile_path()
    if not os.path.isfile(path):
        return {"version": 1, "roles": {}}
    if os.path.getsize(path) > MAX_EVIDENCE_BYTES:
        raise DeliveryError("usage profile exceeds its size limit")
    value = load_json(path)
    if not isinstance(value, dict) or value.get("version") != 1 or not isinstance(value.get("roles"), dict):
        raise DeliveryError("usage profile has an invalid structure")
    return value


def record_usage_profile(run_id, intent):
    if offline_fake_enabled() and not os.environ.get("XDG_STATE_HOME"):
        return
    if not intent.get("paid") or intent.get("status") not in ("completed", "failed"):
        return
    actual = intent.get("actual", {})
    if type(actual.get("total_tokens")) is not int:
        return
    action = intent.get("action")
    if not isinstance(action, str) or not action:
        return
    path = usage_profile_path(create=True)
    with FileLock(path + ".lock"):
        profile = load_usage_profiles()
        role = profile["roles"].setdefault(action, {
            "kind": intent.get("kind"), "name": intent.get("name", ""), "samples": []})
        marker = f"{run_id}:{intent.get('intent_id')}"
        sample = {"id": marker, "recorded_at": utcnow()}
        for key in ("input_tokens", "cached_input_tokens", "uncached_input_tokens",
                    "output_tokens", "total_tokens"):
            value = actual.get(key)
            sample[key] = value if type(value) is int and value >= 0 else None
        role["samples"] = [item for item in role.get("samples", [])
                           if isinstance(item, dict) and item.get("id") != marker]
        role["samples"].append(sample)
        role["samples"] = role["samples"][-USAGE_PROFILE_SAMPLES:]
        atomic_json(path, profile)


def usage_statistics(action):
    role = load_usage_profiles()["roles"].get(action)
    if not isinstance(role, dict):
        return None
    samples = [item for item in role.get("samples", [])
               if isinstance(item, dict) and type(item.get("total_tokens")) is int]
    if not samples:
        return None
    totals = sorted(item["total_tokens"] for item in samples)
    index = max(0, min(len(totals) - 1, (95 * len(totals) + 99) // 100 - 1))
    return {"samples": len(totals), "p95_total_tokens": totals[index],
            "max_total_tokens": totals[-1], "last_total_tokens": samples[-1]["total_tokens"]}


USAGE_BUCKET_TOKEN_KEYS = ("input_tokens", "cached_input_tokens", "uncached_input_tokens",
                           "output_tokens", "total_tokens")


def usage_bucket():
    bucket = {key: 0 for key in USAGE_BUCKET_TOKEN_KEYS}
    bucket.update({"model_calls": 0, "tool_calls": 0, "intents": 0, "unknown_actual": 0})
    return bucket


def accumulate_usage_bucket(bucket, intent):
    if intent.get("status") not in ("completed", "failed"):
        return
    actual = intent.get("actual") or {}
    metrics = intent.get("delegation_metrics") or {}
    bucket["intents"] += 1
    if type(actual.get("total_tokens")) is not int:
        bucket["unknown_actual"] += 1
    for key in USAGE_BUCKET_TOKEN_KEYS:
        value = actual.get(key)
        if type(value) is int and value >= 0:
            bucket[key] += value
    for key in ("model_calls", "tool_calls"):
        value = metrics.get(key)
        if type(value) is int and value >= 0:
            bucket[key] += value


def usage_summary(state):
    intents = []
    totals = {key: 0 for key in ("input_tokens", "cached_input_tokens", "uncached_input_tokens",
                                 "output_tokens", "total_tokens", "model_calls", "tool_calls")}
    by_role = {}
    by_executor = {}
    unknown = 0
    reconciliation_mismatches = []
    for intent in state.get("intents", []):
        if not intent.get("paid"):
            continue
        actual = intent.get("actual") or {}
        kind = intent.get("kind")
        name = intent.get("name", "")
        item = {"intent_id": intent.get("intent_id"), "kind": kind,
                "name": name, "status": intent.get("status"),
                "estimated": copy.deepcopy(intent.get("estimated")), "actual": copy.deepcopy(intent.get("actual")),
                "delegation_metrics": copy.deepcopy(intent.get("delegation_metrics"))}
        intents.append(item)
        metrics = intent.get("delegation_metrics") or {}
        for key in ("model_calls", "tool_calls"):
            if type(metrics.get(key)) is int:
                totals[key] += metrics[key]
        if metrics.get("reconciliation") == "differs":
            reconciliation_mismatches.append(intent.get("intent_id"))
        role_key = kind if kind in ("controller", "executor") else f"{kind}:{name}"
        role_bucket = by_role.setdefault(role_key, usage_bucket())
        accumulate_usage_bucket(role_bucket, intent)
        if kind == "executor":
            lane = (intent.get("binding") or {}).get("lane")
            exec_key = f"lane-{lane}" if lane is not None else "executor"
            exec_bucket = by_executor.setdefault(exec_key, usage_bucket())
            exec_bucket["lane"] = lane
            accumulate_usage_bucket(exec_bucket, intent)
        if intent.get("status") not in ("completed", "failed"):
            continue
        if type(actual.get("total_tokens")) is not int:
            unknown += 1
        for key in totals:
            value = actual.get(key)
            if type(value) is int and value >= 0:
                totals[key] += value
    return {"intents": intents, "actual_totals": totals, "by_role": by_role, "by_executor": by_executor,
            "unknown_actual_intents": unknown,
            "reconciliation_mismatches": reconciliation_mismatches,
            "semantics": "raw provider usage; cached input is included in input and total tokens"}


def reviewer_identity_specs(reviewers):
    specs = {}
    for item in reviewers or []:
        if isinstance(item, dict) and isinstance(item.get("id"), str) and item["id"]:
            command = copy.deepcopy(item.get("command")) if isinstance(item.get("command"), list) else None
            cli = item.get("cli")
            if cli is None and command and isinstance(command[0], str):
                cli = _cli_from_executable(os.path.basename(command[0]).lower())
            specs[item["id"]] = {"model": item.get("model"), "provider": item.get("provider"),
                                 "effort": item.get("effort"), "cli": cli, "command": command}
    return specs


def attempt_review_summary(evidence):
    summary = []
    reviews = (evidence or {}).get("reviews") if isinstance(evidence, dict) else None
    for review in reviews or []:
        if not isinstance(review, dict) or not isinstance(review.get("id"), str) or not review["id"]:
            continue
        verdict = review.get("verdict") if isinstance(review.get("verdict"), dict) else None
        name = verdict.get("verdict") if verdict is not None and not review.get("verdict_error") else None
        if name not in ("pass", "reject", "needs_evidence"):
            summary.append({"id": review["id"], "verdict": "invalid", "findings": [], "notes": 0})
            continue
        findings = []
        if name in ("pass", "reject"):
            for finding in verdict.get("findings") or []:
                severity = finding.get("severity") if isinstance(finding, dict) else None
                if not isinstance(severity, str) or not severity:
                    severity = "unspecified"
                prior = isinstance(finding, dict) and finding.get("kind") == "prior_open"
                findings.append({"severity": severity, "prior_open": prior})
        notes = verdict.get("notes")
        summary.append({"id": review["id"], "verdict": name, "findings": findings,
                        "notes": len(notes) if isinstance(notes, list) else 0})
    return summary


def reviewer_stats_summary(state, contract=None, by_role=None):
    specs = state.get("reviewer_specs") if isinstance(state.get("reviewer_specs"), dict) else {}
    if not specs and contract:
        specs = reviewer_identity_specs(contract.get("reviewers"))
    ordered_ids = list(specs)
    for rid in (state.get("reviewer_usage") or {}):
        if rid not in ordered_ids:
            ordered_ids.append(rid)
    by_role = by_role or {}
    entries = {}

    def ensure_entry(rid):
        if rid not in entries:
            spec = specs.get(rid) or {}
            bucket = by_role.get(f"reviewer:{rid}") or {}
            entries[rid] = {
                "model": spec.get("model"), "provider": spec.get("provider"),
                "effort": spec.get("effort"), "cli": spec.get("cli"),
                "command": copy.deepcopy(spec.get("command")) if isinstance(spec.get("command"), list) else None,
                "verdicts": {"pass": 0, "reject": 0, "needs_evidence": 0, "invalid": 0},
                "findings_total": 0, "findings_by_severity": {"P0": 0, "P1": 0},
                "new_findings_total": 0, "new_findings_by_severity": {"P0": 0, "P1": 0},
                "prior_open_repeats": 0, "notes_total": 0,
                "total_tokens": bucket.get("total_tokens") if bucket else None,
            }
        return entries[rid]

    for rid in ordered_ids:
        ensure_entry(rid)
    for checkpoint in state.get("checkpoints") or []:
        for attempt in checkpoint.get("attempts") or []:
            for review in attempt.get("review_summary") or []:
                if not isinstance(review, dict) or not isinstance(review.get("id"), str) or not review["id"]:
                    continue
                entry = ensure_entry(review["id"])
                name = review.get("verdict")
                if name not in ("pass", "reject", "needs_evidence"):
                    entry["verdicts"]["invalid"] += 1
                    continue
                entry["verdicts"][name] += 1
                notes = review.get("notes")
                if type(notes) is int and notes > 0:
                    entry["notes_total"] += notes
                for finding in review.get("findings") or []:
                    if not isinstance(finding, dict):
                        continue
                    severity = finding.get("severity") if isinstance(finding.get("severity"), str) else "unspecified"
                    entry["findings_total"] += 1
                    entry["findings_by_severity"][severity] = entry["findings_by_severity"].get(severity, 0) + 1
                    if finding.get("prior_open"):
                        entry["prior_open_repeats"] += 1
                    else:
                        entry["new_findings_total"] += 1
                        new_by_sev = entry["new_findings_by_severity"]
                        new_by_sev[severity] = new_by_sev.get(severity, 0) + 1
    return entries


def session_summary(state, task=None, contract=None):
    usage = usage_summary(state)
    reviewers_stats = reviewer_stats_summary(state, contract=contract, by_role=usage["by_role"])
    task_size = (state.get("task_size") or (contract or {}).get("task_size") or "M")
    totals = usage["actual_totals"]
    accepted = rejected = 0
    corrections = []
    checkpoints = state.get("checkpoints", [])
    for checkpoint in checkpoints:
        for attempt in checkpoint.get("attempts", []):
            decision = attempt.get("decision")
            if decision == "accepted":
                accepted += 1
            elif decision == "rejected":
                rejected += 1
            note = attempt.get("correction")
            if isinstance(note, str) and note.strip():
                compact_note = " ".join(redact_text(note).split())
                corrections.append({"checkpoint": checkpoint.get("number"),
                                    "attempt": attempt.get("number"), "decision": decision,
                                    "correction": compact_note[:4000]})
    wall_seconds = None
    try:
        created = datetime.datetime.fromisoformat(state["created_at"])
        updated = datetime.datetime.fromisoformat(state.get("completed_at") or state["updated_at"])
        wall_seconds = round(max(0.0, (updated - created).total_seconds()), 3)
    except (KeyError, TypeError, ValueError):
        pass
    decided = accepted + rejected
    decided_checkpoints = first_pass_accepted = 0
    for checkpoint in checkpoints:
        product_decisions = [item.get("decision") for item in checkpoint.get("attempts", [])
                             if item.get("decision") in ("accepted", "rejected")]
        if product_decisions:
            decided_checkpoints += 1
            if product_decisions[0] == "accepted":
                first_pass_accepted += 1
    summary = {
        "schema_version": 1,
        "run_id": state.get("run_id"),
        "status": state.get("status"),
        "phase": state.get("phase"),
        "wall_seconds": wall_seconds,
        "wall_time_note": "wall_seconds is elapsed wall time including owner waits",
        "stack_tag": state.get("stack_tag", "generic"),
        "task_size": task_size,
        "tokens": {
            "total": totals["total_tokens"], "input": totals["input_tokens"],
            "cached_input": totals["cached_input_tokens"], "uncached_input": totals["uncached_input_tokens"],
            "output": totals["output_tokens"], "model_calls": totals["model_calls"],
            "tool_calls": totals["tool_calls"],
            "unknown_actual_intents": usage["unknown_actual_intents"],
            "by_role": usage["by_role"], "by_executor": usage["by_executor"],
            "semantics": usage["semantics"],
        },
        "quality": {
            "checkpoints_total": len(checkpoints),
            "accepted_attempts": accepted,
            "rejected_attempts": rejected,
            "attempt_rejection_rate": (round(rejected / decided, 4) if decided else None),
            "first_pass_accept_rate": (round(first_pass_accepted / decided_checkpoints, 4)
                                       if decided_checkpoints else None),
            "reviewer_calls_total": state.get("reviewer_calls", 0),
            "corrections": corrections,
        },
        "reviewers": reviewers_stats,
        "lessons_injected": list(state.get("lessons_injected", [])),
        "scope_note": "tokens cover launcher-paid role intents only; outer operator session tokens are measured "
                      "separately (e.g. kimi-tokens) and never summed here",
    }
    if task is not None:
        summary["task"] = task
    return summary


def persistent_memory_enabled():
    return not (offline_fake_enabled() and not os.environ.get("XDG_STATE_HOME"))


def lessons_path():
    return os.path.join(user_state_root(create=True), "lessons.json")


def run_history_path():
    return os.path.join(user_state_root(create=True), "runs-history.json")


def load_lessons():
    path = os.path.join(user_state_root(), "lessons.json")
    if not os.path.isfile(path):
        return {"version": 1, "lessons": []}
    if os.path.getsize(path) > MAX_EVIDENCE_BYTES:
        raise DeliveryError("lessons store exceeds its size limit")
    value = load_json(path)
    if not isinstance(value, dict) or value.get("version") != 1 or not isinstance(value.get("lessons"), list) \
            or any(not isinstance(item, dict) or not isinstance(item.get("id"), str)
                   or not isinstance(item.get("text"), str) for item in value["lessons"]):
        raise DeliveryError("lessons store has an invalid structure")
    return value


def normalize_lesson_input(item):
    if isinstance(item, str):
        raw_text, tags = item, []
    elif isinstance(item, dict):
        raw_text, tags = item.get("text"), item.get("tags", [])
    else:
        raise ContractError("each lesson must be a string or an object with text and optional tags")
    if not isinstance(raw_text, str):
        raise ContractError("lesson text must be a string")
    text = " ".join(redact_text(raw_text).split())
    if not 1 <= len(text) <= LESSON_TEXT_MAX_CHARS:
        raise ContractError(f"lesson text must be 1..{LESSON_TEXT_MAX_CHARS} characters after redaction")
    if not isinstance(tags, list) or len(tags) > 5 \
            or any(not isinstance(tag, str) or not tag.strip() or len(tag) > 40 for tag in tags):
        raise ContractError("lesson tags must be up to 5 non-empty strings of at most 40 characters")
    return text, list(dict.fromkeys(tag.strip() for tag in tags))


def add_lessons(items, source_run_id=None):
    if not isinstance(items, list) or not 1 <= len(items) <= 8:
        raise ContractError("add 1..8 lessons per call")
    normalized = [normalize_lesson_input(item) for item in items]
    if source_run_id is not None and (not isinstance(source_run_id, str) or not source_run_id.strip()):
        raise ContractError("source_run_id must be a non-empty string")
    path = lessons_path()
    with FileLock(path + ".lock"):
        data = load_lessons()
        lessons = list(data["lessons"])
        changed = []
        for text, tags in normalized:
            existing = next((item for item in lessons if item["text"].casefold() == text.casefold()), None)
            if existing is not None:
                merged_tags = list(dict.fromkeys(list(existing.get("tags", [])) + tags))[:5]
                existing["tags"] = merged_tags
                provenance = []
                for value in list(existing.get("source_run_ids") or []) + [existing.get("source_run_id"), source_run_id]:
                    if isinstance(value, str) and value and value not in provenance:
                        provenance.append(value)
                existing["source_run_ids"] = provenance
                existing["source_run_id"] = provenance[0] if provenance else None
                existing["confirmations"] = existing.get("confirmations", 1) + 1
                changed.append(existing)
            else:
                entry = {"id": hashlib.sha256(text.encode("utf-8")).hexdigest()[:12],
                         "text": text, "tags": tags, "source_run_id": source_run_id,
                         "source_run_ids": [source_run_id] if source_run_id else [],
                         "confirmations": 1, "created_at": utcnow()}
                lessons.append(entry)
                changed.append(entry)
        if len(lessons) > LESSONS_LIMIT:
            ranked = sorted(enumerate(lessons), key=lambda pair: (-pair[1].get("confirmations", 1), pair[0]))
            kept = sorted(ranked[:LESSONS_LIMIT], key=lambda pair: pair[0])
            lessons = [item for _, item in kept]
        atomic_json(path, {"version": 1, "lessons": lessons})
        return changed


def lessons_for_prompt(limit=LESSONS_PROMPT_MAX, max_chars=LESSONS_PROMPT_MAX_CHARS, tags=None, repo=None):
    if not persistent_memory_enabled():
        return []
    try:
        lessons = load_lessons()["lessons"]
    except (DeliveryError, OSError):
        return []
    task_tags = {tag.casefold().strip() for tag in (tags or []) if isinstance(tag, str) and tag.strip()}
    repo_folded = repo.casefold() if isinstance(repo, str) and repo else None
    scored = []
    for index, item in enumerate(lessons):
        lesson_tags = [tag for tag in (item.get("tags") or []) if isinstance(tag, str)]
        lesson_folded = {tag.casefold().strip() for tag in lesson_tags}
        overlap = len(lesson_folded & task_tags)
        repo_bonus = 1 if repo_folded and repo_folded in {tag.casefold() for tag in lesson_tags} else 0
        if task_tags:
            if overlap == 0 and repo_bonus == 0:
                continue
        elif "general" not in lesson_folded:
            continue
        score = 2 * overlap + repo_bonus
        confirmations = item.get("confirmations", 1)
        confirmations = confirmations if type(confirmations) is int else 1
        scored.append((-score, -confirmations, -index, index, item))
    scored.sort(key=lambda row: row[:4])
    selected = []
    total_chars = 0
    for _ns, _nc, _ni, _index, item in scored:
        if len(selected) >= limit:
            break
        if total_chars + len(item["text"]) > max_chars:
            continue
        selected.append({"id": item["id"], "text": item["text"]})
        total_chars += len(item["text"])
    return selected


def detect_stack_tag(repository):
    for name, tag in (("pom.xml", "java"), ("build.gradle", "java"), ("build.gradle.kts", "java"),
                      ("package.json", "node"), ("pyproject.toml", "python"),
                      ("setup.py", "python"), ("requirements.txt", "python")):
        if os.path.isfile(os.path.join(repository, name)):
            return tag
    return "generic"


def record_run_history(summary, source_repository):
    if not persistent_memory_enabled():
        return False
    path = run_history_path()
    with FileLock(path + ".lock"):
        runs = []
        if os.path.isfile(path):
            if os.path.getsize(path) > MAX_EVIDENCE_BYTES:
                raise DeliveryError("run history exceeds its size limit")
            value = load_json(path)
            if not isinstance(value, dict) or value.get("version") != 1 or not isinstance(value.get("runs"), list):
                raise DeliveryError("run history has an invalid structure")
            runs = list(value["runs"])
        run_id = summary.get("run_id")
        if any(item.get("run_id") == run_id for item in runs if isinstance(item, dict)):
            return False
        tokens = summary["tokens"]
        quality = summary["quality"]
        runs.append({
            "run_id": run_id, "recorded_at": utcnow(), "repository": source_repository,
            "status": summary.get("status"), "wall_seconds": summary.get("wall_seconds"),
            "total_tokens": tokens["total"], "unknown_actual_intents": tokens["unknown_actual_intents"],
            "by_role_tokens": {key: bucket["total_tokens"] for key, bucket in tokens["by_role"].items()},
            "by_executor_tokens": {key: bucket["total_tokens"] for key, bucket in tokens["by_executor"].items()},
            "accepted_attempts": quality["accepted_attempts"], "rejected_attempts": quality["rejected_attempts"],
            "attempt_rejection_rate": quality["attempt_rejection_rate"],
            "first_pass_accept_rate": quality.get("first_pass_accept_rate"),
            "checkpoints_total": quality["checkpoints_total"], "stack_tag": summary.get("stack_tag"),
            "task_size": summary.get("task_size"),
            "reviewers": copy.deepcopy(summary.get("reviewers") or {}),
            "lessons_injected": list(summary.get("lessons_injected", [])),
        })
        atomic_json(path, {"version": 1, "runs": runs[-RUN_HISTORY_LIMIT:]})
        return True


def sha256_file(path, dir_fd=None):
    if secret_file_path(path):
        raise DeliveryError(f"refusing to read a common secret file: {path}")
    digest = hashlib.sha256()
    descriptor = os.open(path, os.O_RDONLY | getattr(os, "O_NOFOLLOW", 0), dir_fd=dir_fd)
    with os.fdopen(descriptor, "rb") as stream:
        while True:
            check_deadline()
            block = stream.read(1024 * 1024)
            if not block:
                break
            digest.update(block)
    return digest.hexdigest()


def optional_sha256_file(path):
    return sha256_file(path) if os.path.isfile(path) else None


def path_lexists(path, dir_fd=None):
    try:
        os.stat(path, dir_fd=dir_fd, follow_symlinks=False)
        return True
    except (FileNotFoundError, NotADirectoryError):
        return False


def path_record(path, dir_fd=None):
    try:
        metadata = os.stat(path, dir_fd=dir_fd, follow_symlinks=False)
    except (FileNotFoundError, NotADirectoryError):
        return None
    if stat.S_ISLNK(metadata.st_mode):
        return {"type": "link", "target": os.readlink(path, dir_fd=dir_fd)}
    if stat.S_ISREG(metadata.st_mode):
        if secret_file_path(path):
            return {"type": "secret", "mode": metadata.st_mode & 0o7777}
        return {"type": "file", "mode": metadata.st_mode & 0o7777, "sha256": sha256_file(path, dir_fd)}
    if stat.S_ISDIR(metadata.st_mode):
        return {"type": "dir", "mode": metadata.st_mode & 0o7777}
    return {"type": "other", "mode": metadata.st_mode & 0o7777}


def path_identity(path, dir_fd=None):
    try:
        metadata = os.stat(path, dir_fd=dir_fd, follow_symlinks=False)
    except (FileNotFoundError, NotADirectoryError):
        return None
    return [metadata.st_dev, metadata.st_ino]


def path_fingerprint(path, dir_fd=None):
    try:
        metadata = os.stat(path, dir_fd=dir_fd, follow_symlinks=False)
    except (FileNotFoundError, NotADirectoryError):
        return None
    return [metadata.st_dev, metadata.st_ino, metadata.st_ctime_ns]


def open_parent(root, path):
    absolute_root = os.path.realpath(root)
    absolute_path = os.path.abspath(path)
    if os.path.commonpath([absolute_root, absolute_path]) != absolute_root or absolute_path == absolute_root:
        raise DeliveryError(f"apply path is outside the repository: {path}")
    relative = os.path.relpath(absolute_path, absolute_root)
    if contains_git_segment(relative):
        raise DeliveryError(f"apply path must never include Git metadata: {relative}")
    parts = relative.split(os.sep)
    descriptor = os.open(absolute_root, os.O_RDONLY | os.O_DIRECTORY | getattr(os, "O_NOFOLLOW", 0))
    try:
        for part in parts[:-1]:
            following = os.open(part, os.O_RDONLY | os.O_DIRECTORY | getattr(os, "O_NOFOLLOW", 0), dir_fd=descriptor)
            os.close(descriptor)
            descriptor = following
        return descriptor, parts[-1]
    except BaseException:
        os.close(descriptor)
        raise


def reject_git_symlinks(repository):
    git_directory = os.path.join(repository, ".git")
    if not os.path.lexists(git_directory):
        return
    if stat.S_ISLNK(os.lstat(git_directory).st_mode):
        raise ContractError("repositories with symlinks are not accepted because their targets cannot be isolated safely: .git")
    if not os.path.isdir(git_directory):
        return
    links = []
    for directory, dirs, files in os.walk(git_directory, followlinks=False, onerror=raise_walk_error):
        for name in dirs + files:
            absolute = os.path.join(directory, name)
            if stat.S_ISLNK(os.lstat(absolute).st_mode):
                links.append(os.path.relpath(absolute, repository))
    if links:
        raise ContractError("repositories with symlinks are not accepted because their targets cannot be isolated safely: "
                            + ", ".join(sorted(links)))


def parent_is_current(root, path, descriptor):
    parent = os.path.dirname(os.path.abspath(path))
    try:
        current = os.stat(parent, follow_symlinks=False)
        opened = os.stat(".", dir_fd=descriptor)
    except (FileNotFoundError, NotADirectoryError):
        return False
    return stat.S_ISDIR(current.st_mode) and (current.st_dev, current.st_ino) == (opened.st_dev, opened.st_ino)


def rename_noreplace(source, destination, source_dir_fd=None, destination_dir_fd=None):
    libc = ctypes.CDLL(None, use_errno=True)
    source_fd = -100 if source_dir_fd is None else source_dir_fd
    destination_fd = -100 if destination_dir_fd is None else destination_dir_fd
    if sys.platform == "darwin":
        function = libc.renameatx_np
        arguments = (source_fd, os.fsencode(source), destination_fd, os.fsencode(destination), 0x00000004)
    else:
        try:
            function = libc.renameat2
        except AttributeError as exc:
            raise DeliveryError("safe no-overwrite rename is unavailable on this system") from exc
        arguments = (source_fd, os.fsencode(source), destination_fd, os.fsencode(destination), 1)
    if function(*arguments) != 0:
        error = ctypes.get_errno()
        raise OSError(error, os.strerror(error), destination)


def rename_exchange(first, second, first_dir_fd=None, second_dir_fd=None):
    libc = ctypes.CDLL(None, use_errno=True)
    first_fd = -100 if first_dir_fd is None else first_dir_fd
    second_fd = -100 if second_dir_fd is None else second_dir_fd
    if sys.platform == "darwin":
        function = libc.renameatx_np
        arguments = (first_fd, os.fsencode(first), second_fd, os.fsencode(second), 0x00000002)
    else:
        try:
            function = libc.renameat2
        except AttributeError as exc:
            raise DeliveryError("safe atomic exchange is unavailable on this system") from exc
        arguments = (first_fd, os.fsencode(first), second_fd, os.fsencode(second), 2)
    if function(*arguments) != 0:
        error = ctypes.get_errno()
        raise OSError(error, os.strerror(error), second)


def raise_walk_error(error):
    raise error


def snapshot_tree(root, skip_dirs=None, skip_files=None):
    skip_dir_set = set(skip_dirs or ())
    skip_file_set = set(skip_files or ())
    result = {}
    for directory, dirs, files in os.walk(root, topdown=True, followlinks=False, onerror=raise_walk_error):
        relative_dir = os.path.relpath(directory, root)
        if relative_dir == ".":
            result["."] = {"type": "dir", "mode": os.lstat(directory).st_mode & 0o7777}
            relative_dir = ""
        elif relative_dir:
            relative_dir = relative_dir.replace(os.sep, "/")
            result[relative_dir] = {"type": "dir", "mode": os.lstat(directory).st_mode & 0o7777}
        dirs[:] = sorted(d for d in dirs if not (not relative_dir and d == ".git")
                         and ((f"{relative_dir}/{d}" if relative_dir else d)) not in skip_dir_set)
        for name in list(dirs):
            absolute = os.path.join(directory, name)
            if os.path.islink(absolute):
                relative = os.path.join(relative_dir, name) if relative_dir else name
                result[relative] = {"type": "dirlink", "target": os.readlink(absolute)}
                dirs.remove(name)
        for name in sorted(files):
            if not relative_dir and name == ".git":
                continue
            check_deadline()
            relative = f"{relative_dir}/{name}" if relative_dir else name
            if relative in skip_file_set and not secret_file_path(relative):
                continue
            absolute = os.path.join(directory, name)
            metadata = os.lstat(absolute)
            if os.path.islink(absolute):
                result[relative] = {"type": "link", "target": os.readlink(absolute)}
            elif os.path.isfile(absolute) and secret_file_path(relative):
                result[relative] = {"type": "secret", "mode": metadata.st_mode & 0o7777}
            elif os.path.isfile(absolute):
                result[relative] = {"type": "file", "mode": metadata.st_mode & 0o7777, "sha256": sha256_file(absolute)}
            else:
                result[relative] = {"type": "other", "mode": metadata.st_mode & 0o7777}
    return result


def secret_metadata(root, skip_dirs=None):
    skip_dir_set = set(skip_dirs or ())
    result = {}
    for directory, dirs, files in os.walk(root, topdown=True, followlinks=False, onerror=raise_walk_error):
        relative_dir = os.path.relpath(directory, root)
        if relative_dir == ".":
            relative_dir = ""
            candidates = [d for d in dirs if d != ".git"]
        else:
            relative_dir = relative_dir.replace(os.sep, "/")
            candidates = list(dirs)
        dirs[:] = sorted(d for d in candidates
                         if ((f"{relative_dir}/{d}" if relative_dir else d)) not in skip_dir_set)
        for name in sorted(files):
            check_deadline()
            relative = os.path.join(relative_dir, name) if relative_dir else name
            if not secret_file_path(relative):
                continue
            absolute = os.path.join(directory, name)
            metadata = os.lstat(absolute)
            if stat.S_ISREG(metadata.st_mode):
                result[relative] = {"size": metadata.st_size, "mtime_ns": metadata.st_mtime_ns,
                                    "ctime_ns": metadata.st_ctime_ns, "device": metadata.st_dev,
                                    "inode": metadata.st_ino}
    return result


def changed_paths(before, after):
    return sorted(path for path in set(before) | set(after) if before.get(path) != after.get(path))


WALL_DEADLINE = None


def check_deadline():
    if WALL_DEADLINE is not None and time.monotonic() >= WALL_DEADLINE:
        raise DeliveryError("wall-clock budget exhausted")


def bounded_communicate(process, stdin_text, timeout, captured=None):
    started = time.monotonic()
    output = captured if captured is not None else {process.stdout: bytearray(), process.stderr: bytearray()}
    overflow = set()
    timed_out = False
    selector = selectors.DefaultSelector()
    for stream in output:
        os.set_blocking(stream.fileno(), False)
        selector.register(stream, selectors.EVENT_READ)

    stdin_stream = process.stdin

    def supply_input(stream=stdin_stream, text=stdin_text):
        try:
            if text is not None:
                stream.write(text.encode("utf-8"))
                stream.flush()
        except (BrokenPipeError, OSError):
            pass
        try:
            stream.close()
        except (AttributeError, OSError):
            pass

    if stdin_stream is not None and stdin_text is not None:
        writer = threading.Thread(target=supply_input, daemon=True)
        writer.start()
    else:
        if stdin_stream is not None:
            try:
                stdin_stream.close()
            except OSError:
                pass
        writer = None
    while selector.get_map() or process.poll() is None:
        remaining = timeout - (time.monotonic() - started)
        if remaining <= 0:
            timed_out = True
            terminate_process(process)
        if overflow and process.poll() is None:
            terminate_process(process)
        readable = selector.select(min(0.1, max(0.01, remaining))) if selector.get_map() else []
        for key, _ in readable:
            stream = key.fileobj
            try:
                chunk = os.read(stream.fileno(), 65536)
            except BlockingIOError:
                continue
            except OSError:
                chunk = b""
            if not chunk:
                selector.unregister(stream)
                continue
            target = output[stream]
            if len(target) < MAX_CAPTURE_BYTES:
                target.extend(chunk[:MAX_CAPTURE_BYTES - len(target)])
            if len(target) + len(chunk) > MAX_CAPTURE_BYTES:
                overflow.add(stream)
        if not selector.get_map() and process.poll() is not None:
            break
    process.wait()
    if writer is not None:
        writer.join(timeout=1)
    for stream in (stdin_stream, process.stdout, process.stderr):
        if stream is not None:
            try:
                stream.close()
            except OSError:
                pass
    selector.close()
    return bytes(output[process.stdout]), bytes(output[process.stderr]), timed_out, bool(overflow)


def local_process(command, cwd=None, timeout=GIT_TIMEOUT_SECONDS, check=True):
    check_deadline()
    if WALL_DEADLINE is not None:
        timeout = min(timeout, max(0.001, WALL_DEADLINE - time.monotonic()))
    process = subprocess.Popen(command, cwd=cwd, stdin=subprocess.PIPE, stdout=subprocess.PIPE, stderr=subprocess.PIPE,
                               env=clean_environment(), start_new_session=True)
    try:
        stdout, stderr, timed_out, overflow = bounded_communicate(process, None, timeout)
    except BaseException:
        terminate_process(process)
        raise
    result = subprocess.CompletedProcess(command, 124 if timed_out else process.returncode, stdout, stderr)
    result.truncated = overflow
    if timed_out:
        raise subprocess.TimeoutExpired(command, timeout, output=stdout, stderr=stderr)
    if overflow:
        raise DeliveryError(f"local helper output exceeded {MAX_CAPTURE_BYTES} bytes: {command[0]}")
    if check and result.returncode:
        raise subprocess.CalledProcessError(result.returncode, command, output=stdout, stderr=stderr)
    return result


def clean_environment(home=None, extra_env=None):
    allowed = {"PATH", "LANG", "LC_ALL", "LC_CTYPE", "TMPDIR", "PYTHONDONTWRITEBYTECODE", "NO_COLOR"}
    environment = {key: value for key, value in os.environ.items()
                   if key in allowed or key.startswith("LC_") and not SECRET_KEY.search(key)}
    if offline_fake_enabled():
        for key, value in os.environ.items():
            if (key.startswith("FAKE_") or key.startswith("FIXTURE_")) and not SECRET_KEY.search(key):
                environment[key] = value
        environment["SUPERVISED_DELIVERY_OFFLINE_FAKE"] = "1"
    if home is not None:
        environment["HOME"] = home
        environment["CODEX_HOME"] = home
        environment["KIMI_CODE_HOME"] = home
        environment["XDG_CONFIG_HOME"] = os.path.join(home, ".config")
        environment["XDG_STATE_HOME"] = os.path.join(home, ".state")
    else:
        environment["HOME"] = pwd.getpwuid(os.getuid()).pw_dir
    environment["GIT_CONFIG_NOSYSTEM"] = "1"
    environment["GIT_CONFIG_GLOBAL"] = os.devnull
    environment["GIT_CONFIG_SYSTEM"] = os.devnull
    environment["GIT_OPTIONAL_LOCKS"] = "0"
    if extra_env:
        for key, value in extra_env.items():
            environment[key] = value
    return environment


def git_output(repository, args):
    completed = local_process(["git", "-C", repository, "-c", "diff.autoRefreshIndex=false",
                               "-c", f"core.worktree={repository}"] + args)
    return completed.stdout.decode("utf-8", "surrogateescape")


@functools.lru_cache(maxsize=2048)
def git_path(repository, name):
    path = git_output(repository, ["rev-parse", "--git-path", name]).strip()
    return path if os.path.isabs(path) else os.path.join(repository, path)


def _git_head_fields(repository):
    try:
        head_path = git_path(repository, "HEAD")
        with open(head_path, encoding="utf-8", errors="surrogateescape") as stream:
            head_text = stream.read().strip()
    except (OSError, DeliveryError):
        return None
    if head_text.startswith("ref:"):
        refname = head_text[4:].strip()
        if not refname.startswith("refs/heads/") or ".." in refname.split("/"):
            return None
        branch = refname[len("refs/heads/"):]
        loose_path = os.path.join(os.path.dirname(head_path), *refname.split("/"))
        sha = None
        try:
            if os.path.isfile(loose_path):
                with open(loose_path, encoding="ascii", errors="ignore") as stream:
                    parts = stream.read().strip().split()
                sha = parts[0] if parts else None
            else:
                packed_path = git_path(repository, "packed-refs")
                if os.path.isfile(packed_path):
                    with open(packed_path, encoding="ascii", errors="ignore") as stream:
                        for line in stream:
                            if line.startswith(("#", "^")):
                                continue
                            fields = line.strip().split(None, 1)
                            if len(fields) == 2 and fields[1] == refname:
                                sha = fields[0]
                                break
        except OSError:
            return None
        if sha and re.fullmatch(r"[0-9a-fA-F]{40}(?:[0-9a-fA-F]{24})?", sha):
            return sha.lower(), branch
        return None
    if re.fullmatch(r"[0-9a-fA-F]{40}(?:[0-9a-fA-F]{24})?", head_text):
        return head_text.lower(), "DETACHED"
    return None


def git_state(repository):
    resolved = _git_head_fields(repository)
    if resolved is not None:
        head, branch = resolved
    else:
        branch = local_process(["git", "-C", repository, "-c", f"core.worktree={repository}",
                                "symbolic-ref", "--short", "-q", "HEAD"], check=False).stdout.decode(
                                    "utf-8", "surrogateescape").strip() or "DETACHED"
        head = git_output(repository, ["rev-parse", "HEAD"]).strip()
    state = {"head": head, "branch": branch}
    for name in ("index", "config"):
        path = git_path(repository, name)
        state[name + "_sha256"] = sha256_file(path) if os.path.isfile(path) else None
    git_directory = os.path.join(repository, ".git")
    if os.path.isfile(git_directory) and not os.path.islink(git_directory):
        wt_git_dir = os.path.realpath(os.path.dirname(git_path(repository, "HEAD")))
        common_raw = git_output(repository, ["rev-parse", "--git-common-dir"]).strip()
        common_dir = common_raw if os.path.isabs(common_raw) else os.path.join(repository, common_raw)
        common_dir = os.path.realpath(common_dir)
        metadata = {".": path_record(wt_git_dir), **snapshot_tree(wt_git_dir),
                    "gitfile": path_record(git_directory)}
        for inner, rec in snapshot_tree(common_dir).items():
            if inner == "objects" or inner.startswith("objects/") \
                    or inner == "worktrees" or inner.startswith("worktrees/"):
                continue
            metadata["common/" + inner if inner != "." else "common"] = rec
    else:
        metadata = {".": path_record(git_directory), **snapshot_tree(git_directory)}
    state["metadata_sha256"] = hashlib.sha256(json_text(metadata).encode("utf-8")).hexdigest()
    return state


def git_status(repository):
    raw = git_output(repository, ["status", "--porcelain=v1", "-z", "--untracked-files=all"])
    fields = raw.split("\0")
    entries = []
    paths = set()
    index = 0
    while index < len(fields):
        entry = fields[index]
        index += 1
        if not entry:
            continue
        path = entry[3:]
        entries.append({"status": entry[:2], "path": path})
        paths.add(path)
        if entry[0] in "RC" or entry[1] in "RC":
            if index < len(fields):
                paths.add(fields[index])
                entries[-1]["old_path"] = fields[index]
                index += 1
    return entries, paths


def allowed(path, patterns):
    normalized = path.replace(os.sep, "/")
    return any(fnmatch.fnmatchcase(normalized, pattern) for pattern in patterns)


def git_ignored_paths(repository, paths):
    if not paths:
        return set()
    payload = "\0".join(paths).encode("utf-8") + b"\0"
    proc = subprocess.run(["git", "-C", repository, "check-ignore", "-z", "--stdin"],
                          input=payload, capture_output=True, timeout=GIT_TIMEOUT_SECONDS)
    if proc.returncode not in (0, 1):
        raise DeliveryError(f"git check-ignore failed: {proc.stderr.decode('utf-8', 'replace')[:300]}")
    return {item for item in proc.stdout.decode("utf-8", "replace").split("\0") if item}


def git_snapshot_exclusions(contract):
    repository = contract["repository"]
    patterns = contract["allowed_writes"]
    first_segments = {pattern.split("/", 1)[0] for pattern in patterns}
    raw = [item for item in git_output(
        repository, ["ls-files", "-z", "--others", "--ignored", "--exclude-standard", "--directory"]).split("\0") if item]
    skip_dirs = set()
    skip_files = set()

    def add_file(rel):
        if secret_file_path(rel) or allowed(rel, patterns):
            return
        skip_files.add(rel)

    for item in raw:
        rel = item.rstrip("/")
        if not rel or rel == ".git" or contains_git_segment(rel):
            continue
        if item.endswith("/"):
            rel_first = rel.split("/", 1)[0]
            tracked_inside = [x for x in git_output(repository, ["ls-files", "-z", "--", rel]).split("\0") if x]
            if not tracked_inside and rel_first not in first_segments:
                skip_dirs.add(rel)
            else:
                for sub in git_output(repository, [
                        "ls-files", "-z", "--others", "--ignored", "--exclude-standard", "--", rel]).split("\0"):
                    if sub:
                        add_file(sub)
        else:
            add_file(rel)
    exclusions = {"skip_dirs": sorted(skip_dirs), "skip_files": sorted(skip_files)}

    for entry in contract.get("workspace_copy_ignored") or []:
        covered_dir = any(entry == d or entry.startswith(d + "/") for d in skip_dirs)
        if not (covered_dir or entry in skip_files):
            raise ContractError(f"workspace_copy_ignored entry is not a skipped git-ignored path: {entry}")
        full = os.path.join(repository, entry)
        if not os.path.lexists(full):
            raise ContractError(f"workspace_copy_ignored path does not exist: {entry}")
        if os.path.islink(full):
            raise ContractError(f"workspace_copy_ignored entry must not be a symlink: {entry}")
    return exclusions


def enforce_allowed(repository, baseline, patterns, snapshot=None):
    current = (snapshot or snapshot_tree)(repository)
    changes = changed_paths(baseline, current)

    def scope_violation(path):
        if contains_git_segment(path):
            return True
        entry = current.get(path) or {}
        if entry.get("type") == "dir" and baseline.get(path) is None:
            if allowed(path, patterns):
                return False
            prefix = path + "/"
            return not any(child.startswith(prefix) and (current.get(child) or {}).get("type") != "dir"
                           for child in changes)
        return not allowed(path, patterns)

    violations = [path for path in changes if scope_violation(path)]
    if violations:
        raise DeliveryError("writes outside allowed_writes or into Git metadata: " + ", ".join(violations))
    secret_changes = [path for path in changes if secret_file_path(path)]
    if secret_changes:
        raise DeliveryError("common secret files cannot be changed or accepted as evidence: " + ", ".join(secret_changes))
    linked = [path for path in changes if current.get(path, {}).get("type") in ("link", "dirlink")]
    if linked:
        raise DeliveryError("allowed writes cannot create or change symlinks: " + ", ".join(linked))
    return current, changes


def copy_file_checked(source, destination):
    with open(source, "rb") as input_stream, open(destination, "wb") as output_stream:
        while True:
            check_deadline()
            block = input_stream.read(1024 * 1024)
            if not block:
                break
            output_stream.write(block)
    shutil.copystat(source, destination)
    return destination


def copy_repository_tree(source, destination, baseline, skip_dirs=None, skip_files=None, copy_ignored=()):
    skip_dir_set = set(skip_dirs or ())
    skip_file_set = set(skip_files or ())

    def ignore(directory, names):
        rel_dir = os.path.relpath(directory, source)
        rel_dir = "" if rel_dir == "." else rel_dir.replace(os.sep, "/")
        ignored = []
        for name in names:
            rel = f"{rel_dir}/{name}" if rel_dir else name
            if secret_file_path(name) or rel in skip_dir_set or rel in skip_file_set:
                ignored.append(name)
        return ignored

    shutil.copytree(source, destination, symlinks=True, ignore=ignore, copy_function=copy_file_checked)
    for path, record in baseline.items():
        if record.get("type") != "secret":
            continue
        check_deadline()
        target = os.path.join(destination, path)
        os.makedirs(os.path.dirname(target), mode=0o700, exist_ok=True)
        with open(target, "wb"):
            pass
        os.chmod(target, record["mode"])
    for entry in copy_ignored or ():
        check_deadline()
        src = os.path.join(source, entry)
        dst = os.path.join(destination, entry)
        ensure_inside(src, source, "workspace_copy_ignored source")
        ensure_inside(dst, destination, "workspace_copy_ignored destination")
        if os.path.isdir(src) and not os.path.islink(src):
            shutil.copytree(src, dst, symlinks=True, dirs_exist_ok=True,
                            ignore=lambda _directory, names: [n for n in names if secret_file_path(n)],
                            copy_function=copy_file_checked)
        else:
            os.makedirs(os.path.dirname(dst), mode=0o700, exist_ok=True)
            copy_file_checked(src, dst)


def inspect_repository(contract):
    repository = contract["repository"]
    reject_git_symlinks(repository)
    exclusions = git_snapshot_exclusions(contract)
    status, dirty_paths = git_status(repository)
    conflicts = sorted(path for path in dirty_paths if allowed(path, contract["allowed_writes"]))
    if conflicts:
        raise ContractError("allowed_writes overlap pre-existing changes; clean or preserve them first: " + ", ".join(conflicts))
    baseline = snapshot_tree(repository, exclusions["skip_dirs"], exclusions["skip_files"])
    links = sorted(path for path, record in baseline.items() if record["type"] in ("link", "dirlink"))
    if links:
        raise ContractError("repositories with symlinks are not accepted because their targets cannot be isolated safely: " + ", ".join(links))
    flagged = set()
    for mode_args in (["ls-files", "-v", "-z"], ["ls-files", "-t", "-z"]):
        for entry in git_output(repository, mode_args).split("\0"):
            if entry and (entry[0].islower() or entry[0] == "S"):
                flagged.add(entry[2:])
    hidden = sorted(path for path in flagged if allowed(path, contract["allowed_writes"]))
    if hidden:
        raise ContractError("allowed_writes cannot include assume-unchanged or skip-worktree paths: " + ", ".join(hidden))
    tracked = set(git_output(repository, ["ls-files", "-z"]).split("\0"))
    untracked = sorted(path for path, record in baseline.items()
                       if record["type"] != "dir" and allowed(path, contract["allowed_writes"]) and path not in tracked)
    if untracked:
        raise ContractError("allowed_writes include an existing untracked or ignored file: " + ", ".join(untracked))
    linked = sorted(path for path in baseline if allowed(path, contract["allowed_writes"]) and
                    any(baseline.get("/".join(path.split("/")[:index]), {}).get("type") == "link"
                        for index in range(1, len(path.split("/")) + 1)))
    if linked:
        raise ContractError("allowed_writes cannot traverse or replace a pre-existing symlink: " + ", ".join(linked))
    record = {
        "captured_at": utcnow(),
        **git_state(repository),
        "status": status,
        "preexisting_paths": sorted(dirty_paths),
        "snapshot_exclusions": exclusions,
        "baseline_sha256": hashlib.sha256(json_text(baseline).encode("utf-8")).hexdigest(),
    }
    return baseline, record


def preflight(contract, state_dir):
    baseline, record = inspect_repository(contract)
    exclusions = record["snapshot_exclusions"]
    atomic_json(os.path.join(state_dir, "preflight.json"), record)
    atomic_json(os.path.join(state_dir, "baseline.json"), baseline)
    atomic_json(os.path.join(state_dir, "original-secrets.json"),
                secret_metadata(contract["repository"], skip_dirs=exclusions["skip_dirs"]))
    return baseline


def redact_environment_text(text):
    for key, value in os.environ.items():
        if SECRET_KEY.search(key) and len(value) >= 4:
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
        if isinstance(key, str) and key not in SAFE_USAGE_FIELDS and SECRET_KEY.search(key) \
                and cursor < len(text) and text[cursor] == ":":
            matches.append((match, cursor))
    return matches


def secret_value_starts(text):
    starts = []
    for match, colon in secret_json_key_matches(text):
        cursor = colon + 1
        while cursor < len(text) and text[cursor].isspace():
            cursor += 1
        if cursor < len(text):
            starts.append((match.start(), cursor))
    return starts


def secret_structure_starts(text):
    return [(prefix, start) for prefix, start in secret_value_starts(text) if text[start] in "[{"]


def contains_environment_secret(text):
    return any(SECRET_KEY.search(key) and len(value) >= 4 and value in text
               for key, value in os.environ.items())


def pattern_spans_sub(pattern, text, repl, markers=SECRET_ALL_MARKERS):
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
    text = redact_environment_text(text)
    decoder = json.JSONDecoder()
    matches = list(re.finditer(r"[\{\[]", text))
    for match in reversed(matches):
        try:
            value, end = decoder.raw_decode(text, match.start())
        except json.JSONDecodeError:
            continue
        if isinstance(value, (dict, list)):
            redacted = redact_value(value)
            if redacted != value:
                replacement = json.dumps(redacted, ensure_ascii=True)
                text = text[:match.start()] + replacement + text[end:]
    for _, start in reversed(secret_value_starts(text)):
        try:
            value, end = json.JSONDecoder().raw_decode(text, start)
        except json.JSONDecodeError:
            text = text[:start] + "[REDACTED]"
            continue
        replacement = json.dumps("[REDACTED]") if isinstance(value, str) else "[REDACTED]"
        text = text[:start] + replacement + text[end:]
    text = INCOMPLETE_SECRET.sub(lambda match: match.group(1) + "[REDACTED]", text)
    text = INCOMPLETE_UNQUOTED_SECRET.sub(lambda match: match.group(1) + "[REDACTED]", text)
    low = text.lower()
    if "=" in text and any(marker in low for marker in SECRET_KW_MARKERS):
        text = pattern_spans_sub(INCOMPLETE_QUOTED_SECRET, text, "[REDACTED]", SECRET_KW_MARKERS)
    if any(marker in low for marker in SECRET_ALL_MARKERS):
        text = pattern_spans_sub(SECRET_VALUE, text, "[REDACTED]")
    return text


def incomplete_secret_structure(text):
    for prefix_start, value_start in secret_structure_starts(text):
        try:
            json.JSONDecoder().raw_decode(text, value_start)
        except json.JSONDecodeError:
            return prefix_start, value_start
    return None


def contains_unclosed_secret(value):
    if isinstance(value, str):
        pem_started = re.search(r"-----BEGIN [^-]*PRIVATE KEY-----", value) \
            and not re.search(r"-----END [^-]*PRIVATE KEY-----", value)
        return bool(INCOMPLETE_QUOTED_SECRET.search(value) or INCOMPLETE_JSON_SECRET.search(value)
                    or incomplete_secret_structure(value) or re.search(r"\bbearer\s*$", value, re.I) or pem_started)
    if isinstance(value, dict):
        return any(contains_unclosed_secret(key) or contains_unclosed_secret(item) for key, item in value.items())
    if isinstance(value, list):
        return any(contains_unclosed_secret(item) for item in value)
    return False


def redact_value(value):
    if isinstance(value, (int, float)) and not isinstance(value, bool):
        for key, secret in os.environ.items():
            if SECRET_KEY.search(key) and secret and str(value) == secret \
                    and re.fullmatch(r"[+-]?(?:\d+(?:\.\d*)?|\.\d+)", secret):
                return "[REDACTED]"
        return value
    if isinstance(value, str):
        return redact_malformed_text(value)
    if isinstance(value, list):
        channel_redactions = dangerous_jsonl_redactions(value)
        value = [redact_secret_channels(item, channel_redactions.get(index, set()))
                 for index, item in enumerate(value)]
        result = []
        private_key = False
        for item in value:
            if private_key:
                result.append("[REDACTED PRIVATE KEY]")
                if isinstance(item, str) and re.search(r"-----END [^-]*PRIVATE KEY-----", item):
                    private_key = False
                continue
            result.append(redact_value(item))
            if isinstance(item, str):
                begin = re.search(r"-----BEGIN [^-]*PRIVATE KEY-----", item)
                if begin and not re.search(r"-----END [^-]*PRIVATE KEY-----", item[begin.start():]):
                    private_key = True
        return result
    if isinstance(value, dict):
        return {redact_malformed_text(key): "[REDACTED]" if SECRET_KEY.search(key) and key not in SAFE_USAGE_FIELDS
                else redact_value(item) for key, item in value.items()}
    return value


SUPERVISOR = r"""
import json, os, subprocess, sys, threading
control = os.fdopen(int(sys.argv[1]), 'rb')
started = os.fdopen(int(sys.argv[2]), 'wb', buffering=0)
lock_fd = int(sys.argv[3])
start_marker = sys.argv[4]
if control.read(1) != b'G':
    raise SystemExit(125)
size = int.from_bytes(control.read(4), 'big')
command = json.loads(control.read(size).decode('utf-8'))
if start_marker != '-':
    marker = os.open(start_marker, os.O_WRONLY | os.O_CREAT | os.O_TRUNC, 0o600)
    os.write(marker, b'intent\n')
    os.fsync(marker)
    os.close(marker)
try:
    child = subprocess.Popen(command, stdin=subprocess.PIPE,
                             pass_fds=(lock_fd,) if lock_fd >= 0 else ())
except OSError as exc:
    print('launcher could not start {}: {}'.format(command[0], exc), file=sys.stderr)
    raise SystemExit(127)
if start_marker != '-':
    marker = os.open(start_marker, os.O_WRONLY | os.O_CREAT | os.O_TRUNC, 0o600)
    os.write(marker, b'started\n')
    os.fsync(marker)
    os.close(marker)
started.write(b'S')
started.close()
def forward_stdin():
    # Unbuffered os.read(0) never holds <stdin>'s BufferedReader lock at interpreter shutdown.
    try:
        while True:
            data = os.read(0, 1024 * 1024)
            if not data:
                break
            child.stdin.write(data)
            child.stdin.flush()
    except OSError:
        pass
    try:
        child.stdin.close()
    except OSError:
        pass
forwarder = threading.Thread(target=forward_stdin, daemon=True)
forwarder.start()
code = child.wait()
forwarder.join(timeout=1.0)
raise SystemExit(code)
"""


WATCHDOG = r"""
import os, select, signal, sys, time
pgid = int(sys.argv[1])
deadline = time.monotonic() + float(sys.argv[2])
watch_stdin = True
while True:
    remaining = deadline - time.monotonic()
    if remaining <= 0:
        try:
            os.killpg(pgid, signal.SIGKILL)
        except ProcessLookupError:
            pass
        break
    try:
        os.killpg(pgid, 0)
    except ProcessLookupError:
        break
    readable, _, _ = select.select([sys.stdin] if watch_stdin else [], [], [], min(0.2, remaining))
    if readable:
        data = os.read(0, 1)
        if data == b'D':
            break
        if data == b'':
            watch_stdin = False
"""


def terminate_process(process):
    try:
        os.killpg(process.pid, signal.SIGTERM)
    except ProcessLookupError:
        pass
    except PermissionError:
        try:
            process.wait(timeout=5)
            return
        except subprocess.TimeoutExpired as exc:
            raise DeliveryError(f"cannot terminate process group {process.pid}: permission denied") from exc
    try:
        process.wait(timeout=5)
    except subprocess.TimeoutExpired:
        pass
    try:
        os.killpg(process.pid, signal.SIGKILL)
    except ProcessLookupError:
        pass
    except PermissionError:
        try:
            process.wait(timeout=5)
        except subprocess.TimeoutExpired as exc:
            raise DeliveryError(f"cannot kill process group {process.pid}: permission denied") from exc
    if process.poll() is None:
        process.wait()


def finish_watchdog(watchdog):
    if watchdog is None:
        return
    try:
        watchdog.stdin.write(b"D")
        watchdog.stdin.close()
    except (BrokenPipeError, OSError):
        pass
    try:
        watchdog.wait(timeout=2)
    except subprocess.TimeoutExpired:
        watchdog.kill()
        watchdog.wait()


def redact_malformed_text(text):
    incomplete = incomplete_secret_structure(text)
    if incomplete:
        prefix_start, value_start = incomplete
        text = text[:value_start] + "[REDACTED]"
    return redact_text(text)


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
        for key, texts in secret_channels(item, item_path).items():
            channels.setdefault(key, []).extend(texts)
    return channels


def secret_keys(value):
    if isinstance(value, dict):
        return [key for key, item in value.items() for key in [key] + secret_keys(item)]
    if isinstance(value, list):
        return [key for item in value for key in secret_keys(item)]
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
        for child_path, keys in secret_key_channels(item, path + (key,)).items():
            channels.setdefault(child_path, []).extend(keys)
    return channels


def environment_secret_key_events(values):
    matched_events = set()
    for environment_key, secret in os.environ.items():
        if not SECRET_KEY.search(environment_key) or len(secret) < 4:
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
    spans = [match.span() for match in SECRET_VALUE.finditer(text)]
    spans.extend(match.span() for match in INCOMPLETE_QUOTED_SECRET.finditer(text))
    spans.extend(match.span() for match in INCOMPLETE_JSON_SECRET.finditer(text))
    spans.extend(match.span() for match in re.finditer(
        r"-----BEGIN [^-]*PRIVATE KEY-----.*?(?:-----END [^-]*PRIVATE KEY-----|$)", text, re.S))
    for key, value in os.environ.items():
        if SECRET_KEY.search(key) and len(value) >= 4:
            spans.extend(match.span() for match in re.finditer(re.escape(value), text))
    for match, colon in secret_json_key_matches(text):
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
        keys = [key for key in secret_keys(event)
                if key not in ("role", "content", "type", "session_id", "tool_calls", "seq")]
        for key_path, channel_keys in secret_key_channels(event).items():
            keys_at_path = [key for key in channel_keys
                            if key not in ("role", "content", "type", "session_id", "tool_calls", "seq")]
            channel_values = key_channels.setdefault((context, key_path), [])
            channel_values.extend((index, key) for key in keys_at_path)
            if not keys_at_path:
                channel_values.append((index, ""))
        event_channels = secret_channels(event)
        if any(contains_unclosed_secret(key) for key in keys):
            dangerous_key_events.add(index)
            redactions.setdefault(index, set()).add(("__redact_nonprotocol_keys__",))
        for path, texts in event_channels.items():
            channel = (context, path)
            channels.setdefault(channel, []).extend((index, path, text) for text in texts)
            if any(contains_unclosed_secret(text) for text in texts):
                redactions.setdefault(index, set()).add(path)
                unclosed_channels.add(channel)
    for (context, _), values in key_channels.items():
        joined = "".join(key for _, key in values)
        spans = secret_spans(joined)
        unclosed = contains_unclosed_secret(joined)
        offset = 0
        for index, key in values:
            end = offset + len(key)
            if any(start < end and offset < span_end for start, span_end in spans) \
                    or not key and unclosed and any(start < offset <= span_end for start, span_end in spans):
                key_secret_events.add(index)
            offset = end
        matched_events = environment_secret_key_events(values)
        if matched_events or len(values) > 1 and (SECRET_VALUE.search(joined) or contains_environment_secret(joined)
                                                  or secret_json_key_matches(joined)
                                                  or re.search(r"-----BEGIN [^-]*PRIVATE KEY-----", joined)):
            for index, key in values:
                if key and (not matched_events and index in key_secret_events or index in matched_events):
                    dangerous_key_events.add(index)
                    redactions.setdefault(index, set()).add(("__redact_nonprotocol_keys__",))
    for channel, values in channels.items():
        context, _ = channel
        joined = "".join(text for _, _, text in values)
        spans = secret_spans(joined)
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
                redact_nonprotocol_keys(item) for key, item in value.items()}
    if isinstance(value, list):
        return [redact_nonprotocol_keys(item) for item in value]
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
        result = redact_nonprotocol_keys(result)
    return result


def save_process_output(path, data):
    try:
        text = data.decode("utf-8")
    except UnicodeDecodeError:
        secure_write(path, "[REDACTED INVALID UTF-8]\n")
        return
    try:
        value = json.loads(text)
    except json.JSONDecodeError:
        lines = text.split("\n")
        if lines and lines[-1] == "":
            lines.pop()
        original_events = []
        parsed_lines = []
        for line in lines:
            if not line.strip():
                parsed_lines.append((line, None, False))
                continue
            try:
                event = json.loads(line)
            except json.JSONDecodeError:
                parsed_lines.append((line, None, True))
            else:
                original_events.append(event)
                parsed_lines.append((line, event, False))
        redactions = dangerous_jsonl_redactions(original_events)
        if any(malformed for _, _, malformed in parsed_lines) \
                and (secret_value_starts(text) and not redactions
                     or re.search(r"-----BEGIN [^-]*PRIVATE KEY-----", text)):
            secure_write(path, "[REDACTED]\n" if redactions else redact_malformed_text(text))
            return
        if original_events:
            output = []
            open_channels = {}
            channel_values = {}
            resume_channels = set()
            malformed_redactions = set()
            raw_resume = False
            raw_history = ""
            event_index = 0

            def continuation_spans(prefix, candidate):
                spans = secret_spans(prefix + candidate)
                if re.match(r"(?:FAIL|PASS|ERROR|WARN|INFO|DEBUG|OK):\s", candidate):
                    spans = [(start, min(end, len(prefix)))
                             if start < len(prefix) and re.match(r"bearer\s", (prefix + candidate)[start:], re.I)
                             else (start, end) for start, end in spans]
                return spans

            def redact_previous_values(channel, spans):
                offset = 0
                for redaction_index, value_path, value in channel_values[channel]:
                    end = offset + len(value)
                    if redaction_index is not None \
                            and any(start < end and offset < span_end for start, span_end in spans):
                        redactions.setdefault(redaction_index, set()).add(value_path)
                    offset = end

            for line_index, (line, event, malformed) in enumerate(parsed_lines):
                if not line.strip():
                    continue
                if not malformed:
                    if raw_resume:
                        event_keys = [key for key in secret_keys(event)
                                      if key not in ("role", "content", "type", "session_id", "tool_calls", "seq")]
                        if event_keys:
                            redactions.setdefault(event_index, set()).add(("__redact_nonprotocol_keys__",))
                        for key in event_keys:
                            raw_history += key
                            if not contains_unclosed_secret(raw_history):
                                raw_resume = False
                                break
                    for channel, texts in secret_channels(event).items():
                        for value in texts:
                            if raw_resume and channel not in (("role",), ("type",), ("session_id",)):
                                redactions.setdefault(event_index, set()).add(channel)
                                raw_history += value
                                if not contains_unclosed_secret(raw_history):
                                    raw_resume = False
                            prefix = "".join(open_channels.get(channel, []))
                            if channel in resume_channels and prefix:
                                spans = continuation_spans(prefix, value)
                                if any(start < len(prefix) + len(value) and len(prefix) < end
                                       for start, end in spans):
                                    redactions.setdefault(event_index, set()).add(channel)
                                    redact_previous_values(channel, spans)
                            open_channels.setdefault(channel, []).append(value)
                            channel_values.setdefault(channel, []).append((event_index, channel, value))
                    event_index += 1
                    continue
                continued_channels = {}
                for channel, texts in open_channels.items():
                    prefix = "".join(texts)
                    candidates = []
                    partial_string = re.search(r':\s*"((?:\\.|[^"\\])*)$', line)
                    if partial_string:
                        candidates.append(partial_string.group(1))
                    candidates.append(line)
                    for candidate in candidates:
                        spans = continuation_spans(prefix, candidate)
                        if not any(start < len(prefix) + len(candidate) and len(prefix) < end
                                   for start, end in spans):
                            continue
                        malformed_redactions.add(line_index)
                        resume_channels.add(channel)
                        continued_channels[channel] = candidate
                        redact_previous_values(channel, spans)
                        break
                raw_candidates = []
                partial_string = re.search(r':\s*"((?:\\.|[^"\\])*)$', line)
                if raw_resume and line.lstrip().startswith(("{", "[", '"')):
                    raw_candidates.append(partial_string.group(1) if partial_string else "")
                else:
                    if partial_string:
                        raw_candidates.append(partial_string.group(1))
                    raw_candidates.append(line)
                for candidate in raw_candidates:
                    prefix = raw_history if raw_resume else ""
                    if not raw_resume and not continuation_spans("", candidate):
                        continue
                    malformed_redactions.add(line_index)
                    raw_history = prefix + candidate
                    raw_resume = contains_unclosed_secret(raw_history) \
                        or bool(re.search(r"\b(?:b|be|bea|bear|beare|bearer)(?:\s+\S*)?$", raw_history, re.I))
                    break
                for channel, candidate in continued_channels.items():
                    open_channels[channel].append(candidate)
                    channel_values[channel].append((None, channel, candidate))
            event_index = 0
            for line_index, (line, event, malformed) in enumerate(parsed_lines):
                if not line.strip():
                    output.append(line)
                elif malformed:
                    output.append("[REDACTED]" if line_index in malformed_redactions else redact_malformed_text(line))
                else:
                    paths = redactions.get(event_index, set())
                    output.append(json.dumps(redact_secret_channels(redact_value(event), paths), ensure_ascii=True))
                    event_index += 1
            secure_write(path, "\n".join(output) + ("\n" if text.endswith(("\n", "\r")) else ""))
        else:
            secure_write(path, redact_malformed_text(text))
        return
    redacted = redact_value(value)
    if "\n" not in text.rstrip("\n"):
        secure_write(path, json.dumps(redacted, ensure_ascii=True) + "\n")
    else:
        secure_write(path, json_text(redacted))


def start_aux_output(path):
    os.mkfifo(path, 0o600)
    descriptor = os.open(path, os.O_RDWR | os.O_NONBLOCK)
    data = bytearray()
    stop = threading.Event()
    overflow = threading.Event()

    def reader():
        while not stop.is_set():
            readable, _, _ = select.select([descriptor], [], [], 0.1)
            if readable:
                try:
                    chunk = os.read(descriptor, 65536)
                except BlockingIOError:
                    continue
                if len(data) < MAX_VERDICT_BYTES:
                    data.extend(chunk[:MAX_VERDICT_BYTES - len(data)])
                if len(data) + len(chunk) > MAX_VERDICT_BYTES:
                    overflow.set()
        while select.select([descriptor], [], [], 0)[0]:
            try:
                chunk = os.read(descriptor, 65536)
            except BlockingIOError:
                break
            if len(data) < MAX_VERDICT_BYTES:
                data.extend(chunk[:MAX_VERDICT_BYTES - len(data)])

    thread = threading.Thread(target=reader, daemon=True)
    thread.start()
    return descriptor, data, stop, thread, path, overflow


def finish_aux_output(aux):
    if aux is None:
        return
    descriptor, _, stop, thread, _ = aux[:5]
    stop.set()
    thread.join(timeout=2)
    os.close(descriptor)
    os.unlink(aux[4])


def run_process(command, cwd, stdout_path, stderr_path, timeout, stdin_text=None, lock_fd=None, aux_path=None, on_start=None,
                start_marker=None, home=None, extra_env=None, raw_output=False):
    started = time.monotonic()
    watchdog = None
    aux = start_aux_output(aux_path) if aux_path else None
    environment = clean_environment(home, extra_env=extra_env)
    control_read, control_write = os.pipe()
    started_read, started_write = os.pipe()
    try:
        inherited = (lock_fd, control_read, started_write) if lock_fd is not None else (control_read, started_write)
        process = subprocess.Popen(
            [sys.executable, "-c", SUPERVISOR, str(control_read), str(started_write),
             str(lock_fd if lock_fd is not None else -1), start_marker or "-"],
            cwd=cwd, stdin=subprocess.PIPE, env=environment, stdout=subprocess.PIPE, stderr=subprocess.PIPE,
            start_new_session=True, pass_fds=inherited)
    except OSError as exc:
        for descriptor in (control_read, control_write, started_read, started_write):
            os.close(descriptor)
        finish_aux_output(aux)
        secure_write(stdout_path, "")
        secure_write(stderr_path, f"launcher could not start the local process supervisor: {exc}\n")
        result = {"exit_code": 127, "timed_out": False, "duration_seconds": time.monotonic() - started}
        if aux is not None:
            result["aux_output"] = bytes(aux[1])
        return result
    os.close(control_read)
    os.close(started_write)
    try:
        try:
            watchdog = subprocess.Popen([sys.executable, "-c", WATCHDOG, str(process.pid), str(timeout)],
                                        stdin=subprocess.PIPE, stdout=subprocess.DEVNULL, stderr=subprocess.DEVNULL,
                                        start_new_session=True,
                                        pass_fds=(lock_fd,) if lock_fd is not None else ())
        except OSError:
            secure_write(stdout_path, "")
            secure_write(stderr_path, "launcher could not start the process watchdog\n")
            result = {"exit_code": 127, "timed_out": False, "duration_seconds": time.monotonic() - started}
            if aux is not None:
                result["aux_output"] = bytes(aux[1])
            return result
        payload = json.dumps(command).encode("utf-8")
        control = os.fdopen(control_write, "wb")
        control_write = None
        with control:
            control.write(b"G" + len(payload).to_bytes(4, "big") + payload)
            control.flush()
        started_ack = os.read(started_read, 1)
        os.close(started_read)
        started_read = None
        if started_ack == b"S" and on_start is not None:
            on_start()
        timed_out = False
        interrupted = False
        output_overflow = False
        captured = {process.stdout: bytearray(), process.stderr: bytearray()}
        try:
            _, _, timed_out, output_overflow = bounded_communicate(process, stdin_text, timeout, captured)
            if aux is not None and aux[5].is_set():
                output_overflow = True
                terminate_process(process)
        except KeyboardInterrupt:
            interrupted = True
            terminate_process(process)
            bounded_communicate(process, None, 5, captured)
        stdout_data = bytes(captured[process.stdout])
        stderr_data = bytes(captured[process.stderr])
    finally:
        if control_write is not None:
            os.close(control_write)
        if started_read is not None:
            os.close(started_read)
        terminate_process(process)
        for stream in (process.stdin, process.stdout, process.stderr):
            if stream is not None:
                try:
                    stream.close()
                except OSError:
                    pass
        finish_watchdog(watchdog)
        finish_aux_output(aux)
    if raw_output:
        secure_write_bytes(stdout_path, stdout_data)
    else:
        save_process_output(stdout_path, stdout_data)
    save_process_output(stderr_path, stderr_data)
    output_overflow = output_overflow or aux is not None and aux[5].is_set()
    if interrupted:
        raise Interrupted("interrupted; the entire child process group was terminated and reaped")
    if process.returncode == -signal.SIGKILL and time.monotonic() - started >= timeout:
        timed_out = True
    code = 124 if timed_out else 125 if output_overflow else process.returncode
    result = {"exit_code": code, "timed_out": timed_out, "output_truncated": output_overflow,
              "capture_limit_bytes": MAX_CAPTURE_BYTES, "duration_seconds": time.monotonic() - started}
    if aux is not None:
        result["aux_output"] = bytes(aux[1])
    return result


def parse_json_document(text, label):
    stripped = text.strip()
    if stripped.startswith("```json") and stripped.endswith("```"):
        stripped = stripped[7:-3].strip()
    elif stripped.startswith("```") and stripped.endswith("```"):
        stripped = stripped[3:-3].strip()
    try:
        value = json.loads(stripped)
    except json.JSONDecodeError as exc:
        raise DeliveryError(f"{label} did not return exactly one JSON object") from exc
    if not isinstance(value, dict):
        raise DeliveryError(f"{label} JSON response must be an object")
    return value


def external_check_usage(path):
    try:
        with open(path, encoding="utf-8") as stream:
            document = json.loads(stream.read())
    except (OSError, UnicodeDecodeError, json.JSONDecodeError):
        return None
    return document.get("usage") if isinstance(document, dict) and isinstance(document.get("usage"), dict) else None


def parse_kimi_stream(data, expect_json=True):
    events = []
    try:
        text = data if isinstance(data, str) else data.decode("utf-8")
        for line in text.split("\n"):
            if line.strip():
                events.append(json.loads(line))
    except (UnicodeDecodeError, json.JSONDecodeError, AttributeError) as exc:
        raise DeliveryError("Kimi returned malformed stream-json; see the saved stdout log") from exc
    hints = [event for event in events if isinstance(event, dict) and event.get("type") == "session.resume_hint"]
    if len(hints) != 1 or not valid_id(hints[0].get("session_id"), "kimi"):
        raise DeliveryError("Kimi response needs exactly one valid session.resume_hint")
    assistants = [event for event in events if isinstance(event, dict) and event.get("role") == "assistant"]
    if not assistants or not isinstance(assistants[-1].get("content"), str) or assistants[-1].get("tool_calls"):
        raise DeliveryError("Kimi stream-json has no final assistant message")
    if expect_json:
        return hints[0]["session_id"], parse_json_document(assistants[-1]["content"], "Kimi controller")
    return hints[0]["session_id"], assistants[-1]["content"]


def parse_kimi_bytes(data):
    return parse_kimi_stream(data, expect_json=True)


def parse_pi_bytes(data):
    events = []
    try:
        text = data if isinstance(data, str) else data.decode("utf-8")
        for line in text.split("\n"):
            if line.strip():
                events.append(json.loads(line))
    except (UnicodeDecodeError, json.JSONDecodeError, AttributeError) as exc:
        raise DeliveryError("Pi returned malformed JSONL; see the saved stdout log") from exc
    dict_events = [event for event in events if isinstance(event, dict)]
    headers = [event for event in dict_events if event.get("type") == "session"]
    if not headers or not valid_id(headers[0].get("id"), "codex") or not isinstance(headers[0].get("cwd"), str):
        raise DeliveryError("Pi response needs a valid session header")
    session_id = headers[0]["id"]
    assistants = [event for event in dict_events if event.get("type") == "message_end"
                  and isinstance(event.get("message"), dict) and event["message"].get("role") == "assistant"]
    if not assistants:
        raise DeliveryError("Pi stream-json has no final assistant message")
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
            for directory, _, files in os.walk(session_dir, followlinks=False, onerror=raise_walk_error):
                for name in sorted(files):
                    if name.endswith(suffix) or name == exact:
                        matches.append(os.path.join(directory, name))
    if len(matches) != 1:
        raise DeliveryError("Pi saved session identity is missing or ambiguous")
    path = matches[0]
    if os.path.getsize(path) > MAX_SESSION_BYTES:
        raise DeliveryError(f"saved JSONL identity record exceeds {MAX_SESSION_BYTES} bytes: {path}")
    header = None
    model_changes = []
    thinking_changes = []
    assistant_messages = []
    with open(path, encoding="utf-8") as stream:
        for line in stream:
            check_deadline()
            if not line.strip():
                continue
            try:
                event = json.loads(line)
            except json.JSONDecodeError as exc:
                raise DeliveryError(f"saved JSONL identity record is malformed: {path}") from exc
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
        raise DeliveryError("Pi saved session header differs from the assigned session")
    if os.path.realpath(header.get("cwd", "")) != os.path.realpath(cwd):
        raise DeliveryError("Pi saved session cwd differs from the isolated workspace")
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
    bare_model = _pi_bare_model(spec)
    expected_models = {spec.get("model"), bare_model}
    expected_provider = spec.get("provider")
    if model not in expected_models or (expected_provider is not None and provider != expected_provider) or \
            (spec.get("effort") is not None and effort != spec.get("effort")):
        raise DeliveryError("Pi saved session model, provider or thinking effort differs from the contract")
    identity_records = [record for record in (header,
                        model_changes[-1] if model_changes else None,
                        thinking_changes[-1] if thinking_changes else None,
                        assistant_messages[-1] if assistant_messages else None) if record is not None]
    digest = hashlib.sha256(json_text(identity_records).encode("utf-8")).hexdigest()
    return {"status": "verified", "adapter": "pi", "path": path, "session_id": session_id,
            "thread_id": session_id, "model": model, "provider": provider, "effort": effort,
            "identity_sha256": digest}


def verify_role_identity(spec, session_id, cwd, session_dir=None):
    cli = role_cli(spec)
    if cli == "kimi":
        identity, _usage = verify_kimi_session(session_id, spec)
        identity = dict(identity)
        identity.setdefault("thread_id", session_id)
        identity["adapter"] = "kimi"
        return identity
    if cli == "pi":
        return verify_pi_session(session_id, spec, session_dir, cwd)
    identity = dict(verify_codex_rollout(session_id, spec, cwd))
    if identity.get("status") == "verified":
        identity["adapter"] = "codex"
    return identity


def parse_kimi(path):
    try:
        with open(path, "rb") as stream:
            data = stream.read()
    except OSError as exc:
        raise DeliveryError("Kimi stdout log is unreadable") from exc
    return parse_kimi_bytes(data)


def parse_codex_bytes(data, last_message_bytes):
    events = []
    try:
        for line in data.decode("utf-8").splitlines():
            if line.strip():
                events.append(json.loads(line))
    except (UnicodeDecodeError, json.JSONDecodeError) as exc:
        raise DeliveryError("Codex returned malformed JSONL; see the saved stdout log") from exc
    started = [event for event in events if isinstance(event, dict) and event.get("type") == "thread.started"]
    if len(started) != 1:
        raise DeliveryError("Codex JSONL needs exactly one thread.started event")
    thread_id = started[0].get("thread_id")
    try:
        valid_thread = str(uuid.UUID(thread_id)) == thread_id.lower()
    except (ValueError, AttributeError):
        valid_thread = False
    if not valid_thread:
        raise DeliveryError("Codex thread.started needs a valid UUID thread_id")
    failures = [event for event in events if isinstance(event, dict)
                and event.get("type") in ("turn.failed", "error")]
    completions = sum(isinstance(event, dict) and event.get("type") == "turn.completed" for event in events)
    try:
        message = last_message_bytes.decode("utf-8")
    except UnicodeDecodeError as exc:
        raise DeliveryError("Codex last-message file is not valid UTF-8") from exc
    completed_events = [event for event in events if isinstance(event, dict) and event.get("type") == "turn.completed"]
    usage = completed_events[-1].get("usage") if completed_events else None
    return thread_id, {"result": message, "is_error": bool(failures), "failure_events": failures,
                       "completed": completions == 1, "usage": usage}


def read_jsonl_bounded(path, limit=MAX_SESSION_BYTES):
    check_deadline()
    if not os.path.isfile(path) or os.path.getsize(path) > limit:
        raise DeliveryError(f"JSONL evidence is missing or exceeds {limit} bytes: {path}")
    events = []
    with open(path, encoding="utf-8") as stream:
        for line in stream:
            check_deadline()
            try:
                events.append(json.loads(line))
            except json.JSONDecodeError as exc:
                raise DeliveryError(f"saved JSONL identity record is malformed: {path}") from exc
    return events


def _stream_rollout_identity_records(path):
    check_deadline()
    if not os.path.isfile(path) or os.path.getsize(path) > MAX_SESSION_BYTES:
        raise DeliveryError(f"saved JSONL identity record exceeds {MAX_SESSION_BYTES} bytes: {path}")
    metadata = []
    identity_records = []
    with open(path, encoding="utf-8") as stream:
        for line in stream:
            check_deadline()
            if '"session_meta"' not in line and '"turn_context"' not in line:
                continue
            try:
                event = json.loads(line)
            except json.JSONDecodeError as exc:
                raise DeliveryError(f"saved JSONL identity record is malformed: {path}") from exc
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
    for directory, dirs, files in os.walk(sessions, followlinks=False, onerror=raise_walk_error):
        dirs[:] = sorted(dirs)
        for name in sorted(files):
            check_deadline()
            if name.startswith("rollout-") and name.endswith(".jsonl"):
                rollout_paths.append(os.path.join(directory, name))
    if isinstance(thread_id, str):
        by_name = [path for path in rollout_paths if thread_id in os.path.basename(path)]
    else:
        by_name = []
    by_name_set = set(by_name)
    candidates = []
    for path in (by_name if by_name else rollout_paths):
        metadata, identity_records = _stream_rollout_identity_records(path)
        if path in by_name_set or any(isinstance(payload, dict) and payload.get("id") == thread_id
                                       for payload in metadata):
            candidates.append((path, identity_records, metadata))
    if not candidates:
        return {"status": "unavailable"}
    if len(candidates) != 1:
        raise DeliveryError("Codex rollout identity is ambiguous for the assigned thread")
    path, identity_events, metadata = candidates[0]
    if len(metadata) != 1 or not isinstance(metadata[0], dict) or metadata[0].get("id") != thread_id:
        raise DeliveryError("Codex saved rollout session_meta.id is missing or differs from the assigned thread")
    session_meta = metadata[0]
    if os.path.realpath(session_meta.get("cwd", "")) != os.path.realpath(cwd):
        raise DeliveryError("Codex saved rollout cwd differs from the isolated workspace")
    origin = (session_meta.get("source"), session_meta.get("originator"))
    if origin not in (("cli", "codex_cli_rs"), ("exec", "codex_exec")):
        raise DeliveryError("Codex saved rollout is not a fresh top-level CLI session")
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
        raise DeliveryError("Codex saved rollout model, effort or provider differs from the contract")
    digest = hashlib.sha256(json_text(identity_records).encode("utf-8")).hexdigest()
    return {"status": "verified", "path": path, "model": model, "effort": effort, "provider": provider,
            "thread_id": thread_id, "cwd": os.path.realpath(cwd), "identity_sha256": digest}


def codex_delegation_metrics(identity_path, stdout_path, final_usage, duration_seconds):
    if not isinstance(identity_path, str) or not os.path.isfile(identity_path):
        return {"model_calls": 0, "tool_calls": 0, "reconciliation": "unavailable",
                "duration_seconds": duration_seconds}
    if os.path.getsize(identity_path) > MAX_SESSION_BYTES:
        raise DeliveryError(f"saved JSONL identity record exceeds {MAX_SESSION_BYTES} bytes: {identity_path}")
    token_events = []
    with open(identity_path, encoding="utf-8") as stream:
        for line in stream:
            check_deadline()
            if '"token_count"' not in line:
                continue
            try:
                event = json.loads(line)
            except json.JSONDecodeError as exc:
                raise DeliveryError(f"saved JSONL identity record is malformed: {identity_path}") from exc
            if isinstance(event, dict) and event.get("type") == "event_msg" \
                    and isinstance(event.get("payload"), dict) and event["payload"].get("type") == "token_count":
                token_events.append(event.get("payload", {}).get("info", {}))
    usages = [info.get("last_token_usage", {}) for info in token_events]
    sums = {}
    for key in ("input_tokens", "cached_input_tokens", "output_tokens", "reasoning_output_tokens", "total_tokens"):
        values = [usage.get(key) for usage in usages]
        sums[key] = sum(value for value in values if type(value) is int) if any(type(value) is int for value in values) else None
    stdout = read_jsonl_bounded(stdout_path)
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
        raise DeliveryError("Kimi saved session identity is unavailable")
    matches = []
    session_roots = {}
    for directory, _, files in os.walk(root, followlinks=False, onerror=raise_walk_error):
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
        raise DeliveryError("Kimi saved session identity is missing or ambiguous")
    events = read_jsonl_bounded(matches[0])
    identities = []
    usage = None
    for event in events:
        if not isinstance(event, dict):
            continue
        if event.get("session_id") not in (None, session_id):
            continue
        if all(key in event for key in ("model", "provider")):
            identities.append(event)
        candidate = normalized_kimi_usage(event.get("usage"))
        if candidate is not None:
            usage = candidate
    session_log = os.path.join(session_roots[matches[0]], "logs", "kimi-code.log")
    if os.path.isfile(session_log):
        if os.path.getsize(session_log) > MAX_SESSION_BYTES:
            raise DeliveryError(f"Kimi session log exceeds {MAX_SESSION_BYTES} bytes")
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
        raise DeliveryError(f"Kimi isolated config has no section [{name}]")
    return match.group(1)


def toml_string(section, key):
    match = re.search(r"(?m)^\s*" + re.escape(key) + r"\s*=\s*\"([^\"]*)\"", section)
    if not match:
        raise DeliveryError(f"Kimi isolated config has no string value for {key}")
    return match.group(1)


def toml_positive_int(section, key):
    match = re.search(r"(?m)^\s*" + re.escape(key) + r"\s*=\s*([0-9]+)\s*$", section)
    if not match or int(match.group(1)) <= 0:
        raise DeliveryError(f"Kimi isolated config needs a positive {key}")
    return int(match.group(1))


KIMI_HOOKS_HEADER = re.compile(r"\[{1,2}\s*hooks\s*\]{1,2}\s*(?:#.*)?$")


def strip_kimi_hooks(text):
    kept = []
    in_hooks = False
    for line in text.splitlines(keepends=True):
        stripped = line.strip()
        if KIMI_HOOKS_HEADER.match(stripped):
            in_hooks = True
            continue
        if in_hooks and stripped.startswith("["):
            in_hooks = False
        if not in_hooks:
            kept.append(line)
    result = "".join(kept)
    if any(KIMI_HOOKS_HEADER.match(line.strip()) for line in result.splitlines()):
        raise DeliveryError("internal Kimi hooks sanitizer left a hooks table header")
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
    if not isinstance(effort, str) or not effort:
        return
    config = os.path.join(os.path.expanduser(str(home)), "config.toml")
    if os.path.islink(config) or not os.path.isfile(config):
        return
    with open(config, encoding="utf-8") as stream:
        text = stream.read()
    new_text = strip_kimi_hooks(text)
    if offline_fake_enabled():
        if new_text != text:
            write_kimi_config_atomic(config, new_text)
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
        write_kimi_config_atomic(config, new_text)


def verify_kimi_service(spec):
    if "service_type" not in spec:
        return None
    config = os.path.join(spec["home"], "config.toml")
    if os.path.islink(config) or not os.path.isfile(config):
        raise DeliveryError("Kimi isolated config.toml is missing or is a symlink")
    if os.path.getsize(config) > MAX_CAPTURE_BYTES:
        raise DeliveryError("Kimi isolated config.toml exceeds the capture limit")
    with open(config, "r", encoding="utf-8") as stream:
        text = stream.read(MAX_CAPTURE_BYTES + 1)
    alias = toml_section(text, f'models."{spec["model_alias"]}"')
    toml_positive_int(alias, "max_context_size")
    if toml_string(alias, "model") != spec["model"]:
        raise DeliveryError("Kimi model alias resolves to a different upstream model")
    provider_name = toml_string(alias, "provider")
    provider = toml_section(text, f'providers."{provider_name}"')
    service_type = toml_string(provider, "type")
    endpoint = toml_string(provider, "base_url").rstrip("/")
    if service_type != spec["service_type"]:
        raise DeliveryError("Kimi service type differs from the contract")
    if endpoint != spec["service_endpoint"].rstrip("/"):
        raise DeliveryError("Kimi service endpoint differs from the contract")
    return {"type": service_type, "vendor": spec["service_vendor"], "endpoint": endpoint,
            "model_alias": spec["model_alias"]}


def verify_kimi_session(session_id, spec):
    path, identities, usage = kimi_session_evidence(session_id, spec)
    if not identities:
        raise DeliveryError("Kimi saved session has no runtime model/provider identity")
    identity = identities[-1]
    actual_effort = identity.get("thinkingEffort", identity.get("effort"))
    if identity.get("model") != spec["model"] or identity.get("provider") != spec["provider"] \
            or spec.get("effort") is not None and actual_effort != spec["effort"]:
        raise DeliveryError("Kimi saved session model, provider or effort differs from the contract")
    if spec.get("model_alias") is not None and identity.get("modelAlias") != spec["model_alias"]:
        raise DeliveryError("Kimi saved session model alias differs from the contract")
    service = verify_kimi_service(spec)
    return {"status": "verified", "path": path, "session_id": session_id,
            "model": identity["model"], "provider": identity["provider"], "effort": actual_effort,
            "model_alias": identity.get("modelAlias"), "service": service,
            "identity_sha256": hashlib.sha256(json_text(identities).encode("utf-8")).hexdigest()}, usage


def recover_legacy_usage(kind, directory, process, spec):
    if isinstance(process.get("usage"), dict):
        return process["usage"]
    stdout_name = {"controller": "stdout.jsonl", "executor": "stdout.json", "reviewer": "stdout.log",
                   "check": "stdout.log"}[kind]
    path = os.path.join(directory, stdout_name)
    if not isinstance(process.get("stdout_sha256"), str) or optional_sha256_file(path) != process["stdout_sha256"]:
        raise DeliveryError(f"legacy {kind} stdout is missing or differs from its process hash")
    with open(path, "rb") as stream:
        stdout = stream.read()
    cli = role_cli(spec, kind) if isinstance(spec, dict) else ("kimi" if kind == "controller" else "codex")
    if kind == "controller":
        if cli == "pi":
            _session_id, _final_text, usage, _meta = parse_pi_bytes(stdout)
            return usage
        if cli == "codex":
            message = b""
            message_path = os.path.join(directory, "last-message.txt")
            if os.path.isfile(message_path):
                with open(message_path, "rb") as stream:
                    message = stream.read()
            _thread_id, response = parse_codex_bytes(stdout, message)
            return response.get("usage") if response["completed"] else None
        session_id, _ = parse_kimi_bytes(stdout)
        _, _, usage = kimi_session_evidence(session_id, spec)
        return usage
    if kind in ("executor", "reviewer"):
        if cli == "kimi":
            session_id, _text = parse_kimi_stream(stdout, expect_json=False)
            _, _, usage = kimi_session_evidence(session_id, spec)
            return usage
        if cli == "pi":
            _session_id, _final_text, usage, _meta = parse_pi_bytes(stdout)
            return usage
        _, response = parse_codex_bytes(stdout, b"")
        return response.get("usage") if response["completed"] else None
    return external_check_usage(path)


def evaluate_required_changes(manifest, baseline, repository):
    results = []
    for item in manifest:
        path = item["path"]
        before = baseline.get(path)
        after = path_record(os.path.join(repository, path))
        reasons = []
        if after is None or after.get("type") != "file":
            reasons.append("required path is missing or is not a regular file")
        if item["must_change"] and before == after:
            reasons.append("baseline bytes/tree entry did not change")
        text = None
        if after is not None and after.get("type") == "file" \
                and (item["required_strings"] or item["forbidden_strings"]):
            try:
                with open(os.path.join(repository, path), encoding="utf-8") as stream:
                    text = stream.read()
            except UnicodeDecodeError:
                reasons.append("required file is not valid UTF-8 for string checks")
        if text is not None:
            reasons.extend("missing required string: " + value for value in item["required_strings"] if value not in text)
            reasons.extend("surviving forbidden string: " + value for value in item["forbidden_strings"] if value in text)
        results.append({"path": path, "pass": not reasons, "reason": "; ".join(reasons) or "all requirements met",
                        "before": before, "after": after})
    return results


def render(template, values):
    return re.sub(r"\{\{([A-Za-z0-9_]+)\}\}",
                  lambda match: values.get(match.group(1), match.group(0)), template)


V2_VERDICT_TOP_KEYS = ("checkpoint", "attempt", "evidence_sha256", "verdict", "summary",
                       "findings", "notes", "missing_evidence", "observations")
V2_FINDING_REQUIRED = ("id", "severity", "spec_ref", "file", "scenario", "expected", "actual", "minimal_fix")
V2_FINDING_ALLOWED = V2_FINDING_REQUIRED + ("kind", "caused_by")


def reviewer_verdict_schema(verdict_format=1):
    if int(verdict_format) == 2:
        non_empty = {"type": "string", "minLength": 1}
        finding_props = {key: dict(non_empty) for key in V2_FINDING_REQUIRED}
        finding_props["severity"] = {"type": "string", "enum": ["P0", "P1", "P2"]}
        finding_props["kind"] = {"type": "string", "enum": ["prior_open", "fix_regression"]}
        finding_props["caused_by"] = dict(non_empty)
        return {
            "$schema": "https://json-schema.org/draft/2020-12/schema",
            "type": "object", "additionalProperties": False,
            "required": list(V2_VERDICT_TOP_KEYS),
            "properties": {
                "checkpoint": {"type": "integer", "minimum": 1},
                "attempt": {"type": "integer", "minimum": 1},
                "evidence_sha256": {"type": "string", "pattern": "^[0-9a-f]{64}$"},
                "verdict": {"type": "string", "enum": ["pass", "reject", "needs_evidence"]},
                "summary": dict(non_empty),
                "findings": {"type": "array", "items": {
                    "type": "object", "additionalProperties": False,
                    "required": list(V2_FINDING_REQUIRED), "properties": finding_props}},
                "notes": {"type": "array", "items": {"type": "string"}},
                "missing_evidence": {"type": "array", "items": {
                    "type": "object", "additionalProperties": False,
                    "required": ["path", "reason"],
                    "properties": {"path": dict(non_empty), "reason": dict(non_empty)}}},
                "observations": {"type": "array", "items": {
                    "type": "object", "additionalProperties": False,
                    "required": ["reference", "detail"],
                    "properties": {"reference": dict(non_empty), "detail": dict(non_empty)}}},
            },
        }
    return {
        "$schema": "https://json-schema.org/draft/2020-12/schema",
        "type": "object", "additionalProperties": False,
        "required": ["checkpoint", "attempt", "evidence_sha256", "verdict", "summary", "findings", "observations"],
        "properties": {
            "checkpoint": {"type": "integer", "minimum": 1},
            "attempt": {"type": "integer", "minimum": 1},
            "evidence_sha256": {"type": "string", "pattern": "^[0-9a-f]{64}$"},
            "verdict": {"type": "string", "enum": ["pass", "reject"]},
            "summary": {"type": "string", "minLength": 1},
            "findings": {"type": "array", "items": {"type": "string", "minLength": 1}},
            "observations": {"type": "array", "items": {
                "type": "object", "additionalProperties": False,
                "required": ["reference", "detail"],
                "properties": {"reference": {"type": "string", "minLength": 1},
                               "detail": {"type": "string", "minLength": 1}}}},
        },
    }


def normalize_v2_verdict(candidate, checkpoint, attempt, evidence_digest, allowed_refs):
    if not isinstance(candidate, dict) or set(candidate) != set(V2_VERDICT_TOP_KEYS):
        raise DeliveryError("v2 reviewer verdict must have exactly the 9 required top-level keys")
    if type(candidate["checkpoint"]) is not int or type(candidate["attempt"]) is not int \
            or candidate["checkpoint"] < 1 or candidate["attempt"] < 1 \
            or candidate["checkpoint"] != checkpoint or candidate["attempt"] != attempt \
            or not isinstance(candidate["evidence_sha256"], str) \
            or not re.fullmatch(r"[0-9a-f]{64}", candidate["evidence_sha256"]) \
            or candidate["evidence_sha256"] != evidence_digest:
        raise DeliveryError("reviewer verdict is tied to a different checkpoint, attempt or evidence hash")
    if candidate["verdict"] not in ("pass", "reject", "needs_evidence") \
            or not isinstance(candidate["summary"], str) or not candidate["summary"].strip() \
            or not isinstance(candidate["findings"], list) \
            or not isinstance(candidate["notes"], list) \
            or any(not isinstance(note, str) for note in candidate["notes"]) \
            or not isinstance(candidate["missing_evidence"], list) \
            or not isinstance(candidate["observations"], list):
        raise DeliveryError("v2 reviewer verdict fields have invalid types or enum values")
    for finding in candidate["findings"]:
        if not isinstance(finding, dict) or not set(V2_FINDING_REQUIRED) <= set(finding) \
                or not set(finding) <= set(V2_FINDING_ALLOWED):
            raise DeliveryError("v2 finding keys do not match the structured finding contract")
        for key in V2_FINDING_REQUIRED:
            if key == "severity":
                continue
            if not isinstance(finding[key], str) or not finding[key].strip():
                raise DeliveryError(f"v2 finding field {key} must be a non-empty string")
        if finding["severity"] not in ("P0", "P1", "P2"):
            raise DeliveryError("v2 finding severity must be P0, P1 or P2")
        if "kind" in finding and finding["kind"] not in ("prior_open", "fix_regression"):
            raise DeliveryError("v2 finding kind must be prior_open or fix_regression")
        if "caused_by" in finding and (not isinstance(finding["caused_by"], str) or not finding["caused_by"].strip()):
            raise DeliveryError("v2 finding caused_by must be a non-empty string when present")
    for item in candidate["missing_evidence"]:
        if not isinstance(item, dict) or set(item) != {"path", "reason"} \
                or not isinstance(item["path"], str) or not item["path"].strip() \
                or not isinstance(item["reason"], str) or not item["reason"].strip():
            raise DeliveryError("missing_evidence entries require exact non-empty path and reason strings")
    for observation in candidate["observations"]:
        if not isinstance(observation, dict) or set(observation) != {"reference", "detail"} \
                or not isinstance(observation["reference"], str) or not observation["reference"].strip() \
                or not isinstance(observation["detail"], str) or not observation["detail"].strip():
            raise DeliveryError("observations entries require exact non-empty reference and detail strings")

    normalized = copy.deepcopy(candidate)
    kept_findings = []
    for finding in normalized["findings"]:
        if finding["severity"] == "P2":
            normalized["notes"].append(
                f"{finding['id']} ({finding['spec_ref']}): {finding['minimal_fix']} [{finding['file']}]")
        else:
            kept_findings.append(finding)
    normalized["findings"] = kept_findings
    for finding in kept_findings:
        if finding.get("kind") == "fix_regression" \
                and (not isinstance(finding.get("caused_by"), str) or not finding["caused_by"].strip()):
            raise DeliveryError("fix_regression findings require non-empty caused_by naming the changed diff hunk")

    allowed = set(allowed_refs)
    for observation in normalized["observations"]:
        if observation["reference"] not in allowed:
            raise DeliveryError(f"observation reference is not in ALLOWED OBSERVATION REFERENCES: {observation['reference']}")
    verdict = normalized["verdict"]
    if verdict == "pass" and (normalized["findings"] or normalized["missing_evidence"] or not normalized["observations"]):
        raise DeliveryError("v2 pass requires zero findings after P2 demotion, empty missing_evidence and >=1 observation")
    if verdict == "reject" and (not normalized["findings"] or normalized["missing_evidence"]):
        raise DeliveryError("v2 reject requires >=1 P0/P1 finding and empty missing_evidence")
    if verdict == "needs_evidence" and (not normalized["missing_evidence"] or normalized["findings"]):
        raise DeliveryError("v2 needs_evidence requires non-empty missing_evidence and zero findings")
    return normalized


def merge_contract_matrix(existing, incoming):
    merged = copy.deepcopy(existing or [])
    known = {row["id"] for row in merged if isinstance(row, dict) and "id" in row}
    for row in incoming or []:
        if row["id"] not in known:
            merged.append(copy.deepcopy(row))
            known.add(row["id"])
    return merged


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


def evaluate_deterministic_review(repository, rules):
    violations = []

    def read_rule_text(path):
        try:
            with open(os.path.join(repository, path), encoding="utf-8") as stream:
                return stream.read()
        except (OSError, UnicodeDecodeError) as exc:
            violations.append(f"deterministic_review: cannot read UTF-8 file {path}: {exc}")
            return None

    for rule in rules.get("required_strings", []):
        text = read_rule_text(rule["path"])
        if text is not None:
            for value in rule["values"]:
                if value not in text:
                    violations.append(f"deterministic_review: {rule['path']} lacks required string: {value}")
    for rule in rules.get("forbidden_strings", []):
        text = read_rule_text(rule["path"])
        if text is not None:
            for value in rule["values"]:
                if value in text:
                    violations.append(f"deterministic_review: {rule['path']} retains forbidden string: {value}")

    tsv_tables = {}
    for rule in rules.get("tsv", []):
        text = read_rule_text(rule["path"])
        if text is None:
            continue
        rows = [row for row in csv.reader(text.splitlines(), delimiter="\t") if row and not row[0].startswith("#")]
        if not rows:
            violations.append(f"deterministic_review: {rule['path']} has no TSV rows")
            continue
        header, data = rows[0], rows[1:]
        if len(header) != rule["columns"]:
            violations.append(f"deterministic_review: {rule['path']} header has {len(header)} columns, expected {rule['columns']}")
        for index, row in enumerate(data, 2):
            if len(row) != rule["columns"]:
                violations.append(f"deterministic_review: {rule['path']} row {index} has {len(row)} columns, expected {rule['columns']}")
        for column in rule.get("required_columns", []):
            if column not in header:
                violations.append(f"deterministic_review: {rule['path']} lacks required column: {column}")
        if rule["unique_key"] not in header:
            violations.append(f"deterministic_review: {rule['path']} lacks unique key column: {rule['unique_key']}")
            continue
        key_index = header.index(rule["unique_key"])
        seen = set()
        for index, row in enumerate(data, 2):
            value = row[key_index] if key_index < len(row) else ""
            if not value:
                violations.append(f"deterministic_review: {rule['path']} row {index} has empty unique key")
            elif value in seen:
                violations.append(f"deterministic_review: {rule['path']} duplicates unique key: {value}")
            seen.add(value)
        tsv_tables[rule["path"]] = (header, data)

    for rule in rules.get("links", []):
        for endpoint in (rule["from"], rule["to"]):
            path = endpoint.rsplit(":", 1)[0]
            if path not in tsv_tables:
                text = read_rule_text(path)
                if text is None:
                    continue
                rows = [row for row in csv.reader(text.splitlines(), delimiter="\t") if row and not row[0].startswith("#")]
                if not rows:
                    violations.append(f"deterministic_review: link source {path} has no TSV rows")
                    continue
                tsv_tables[path] = (rows[0], rows[1:])
        from_path, from_key = rule["from"].rsplit(":", 1)
        to_path, to_key = rule["to"].rsplit(":", 1)
        if from_path not in tsv_tables or to_path not in tsv_tables:
            continue
        from_header, from_rows = tsv_tables[from_path]
        to_header, to_rows = tsv_tables[to_path]
        if from_key not in from_header or to_key not in to_header:
            violations.append(f"deterministic_review: link key missing: {rule['from']} or {rule['to']}")
            continue
        from_index, to_index = from_header.index(from_key), to_header.index(to_key)
        targets = {row[to_index] for row in to_rows if to_index < len(row) and row[to_index]}
        for row in from_rows:
            value = row[from_index] if from_index < len(row) else ""
            if value and value not in targets:
                violations.append(f"deterministic_review: dangling link {rule['from']}={value} -> {rule['to']}")
    return violations


class Delivery:
    def __init__(self, contract_path, state_dir, confirmed_sha256=None):
        global WALL_DEADLINE
        self.contract_path = os.path.realpath(os.path.abspath(contract_path))
        self.confirmed_sha256 = confirmed_sha256
        short_secrets = sorted(key for key, value in os.environ.items()
                               if SECRET_KEY.search(key) and 0 < len(value) < 4)
        if short_secrets:
            raise ContractError("unset short secret-looking environment values before running; affected variable names: "
                                + ", ".join(short_secrets))
        try:
            with open(self.contract_path, "rb") as stream:
                self.contract_bytes = stream.read()
            source = json.loads(self.contract_bytes.decode("utf-8"))
        except (OSError, UnicodeDecodeError, json.JSONDecodeError) as exc:
            raise ContractError(f"cannot read a valid JSON contract: {self.contract_path}") from exc
        self.contract_sha256 = hashlib.sha256(self.contract_bytes).hexdigest()
        requested_wall = source.get("budgets", {}).get("wall_seconds", 14400) if isinstance(source, dict) else 14400
        if type(requested_wall) is not int or requested_wall <= 0:
            requested_wall = 14400
        WALL_DEADLINE = time.monotonic() + requested_wall
        resolved_state_dir = os.path.realpath(os.path.abspath(os.path.expanduser(state_dir)))
        floor = None if not os.path.exists(os.path.join(resolved_state_dir, "state.json")) else False
        contract_base_dir = os.path.dirname(self.contract_path)
        saved_state_file = os.path.join(resolved_state_dir, "state.json")
        if os.path.isfile(saved_state_file):
            saved_orig = load_json(saved_state_file).get("contract_path")
            if isinstance(saved_orig, str) and os.path.isabs(saved_orig):
                contract_base_dir = os.path.dirname(os.path.realpath(saved_orig))
        self.contract = validate_contract(source, contract_base_dir, enforce_reviewer_floor=floor)
        self.source_repository = self.contract["repository"]
        self.state_dir = resolved_state_dir
        if same_or_inside(self.state_dir, self.source_repository):
            raise ContractError("state directory must be outside the target repository")
        if os.path.isdir(self.state_dir) and not os.path.exists(os.path.join(self.state_dir, "state.json")):
            existing = set(os.listdir(self.state_dir)) - allowed_initial_state_names(self.contract)
            if existing:
                raise ContractError("a new run needs an empty dedicated state directory")
        os.makedirs(self.state_dir, mode=0o700, exist_ok=True)
        os.chmod(self.state_dir, 0o700)
        if os.stat(self.state_dir).st_dev != os.stat(self.source_repository).st_dev:
            raise ContractError("state directory and source repository must be on the same filesystem for safe apply recovery")
        self.repository = os.path.join(self.state_dir, "workspace")
        if os.path.islink(self.repository):
            raise ContractError("workspace must not be a symlink")
        self.state_path = os.path.join(self.state_dir, "state.json")
        self.events_path = os.path.join(self.state_dir, "events.jsonl")
        self.baseline_path = os.path.join(self.state_dir, "baseline.json")
        self.state = None
        self.baseline = None
        self.run_lock = None
        self.repository_lock = None
        specs = [self.contract["controller"], self.contract["executor"]] + self.contract["reviewers"]
        validate_home_boundaries([spec["home"] for spec in specs], self.source_repository, self.state_dir)

    def prepare_homes(self):
        specs = [self.contract["controller"], self.contract["executor"]] + self.contract["reviewers"]
        labels = ["controller", "executor"] + [f"reviewer {reviewer['id']}" for reviewer in self.contract["reviewers"]]
        if offline_fake_enabled():
            for spec in specs:
                os.makedirs(spec["home"], mode=0o700, exist_ok=True)
        validate_distinct_homes([spec["home"] for spec, label in zip(specs, labels)
                                 if role_cli(spec, label) != "pi"])
        for spec, label in zip(specs, labels):
            home = spec["home"]
            if not os.path.isdir(home) or os.path.islink(home):
                raise ContractError(f"isolated CLI home is missing or is a symlink: {home}")
            mode = os.stat(home, follow_symlinks=False).st_mode & 0o777
            if mode & 0o077:
                raise ContractError(f"isolated CLI home must be owner-only: {home}")
            if role_cli(spec, label) == "kimi":
                config = os.path.join(home, "config.toml")
                if os.path.isfile(config) and not os.path.islink(config):
                    with open(config, encoding="utf-8") as stream:
                        text = stream.read()
                    cleaned = strip_kimi_hooks(text)
                    if cleaned != text:
                        write_kimi_config_atomic(config, cleaned)
            if not offline_fake_enabled() and not os.listdir(home):
                raise ContractError(f"real CLI home must contain owner-prepared native authentication/configuration: {home}")
        if not offline_fake_enabled():
            for spec, label in zip(specs, labels):
                if role_cli(spec, label) == "kimi" and spec.get("service_type") is not None:
                    verify_kimi_service(spec)

    def policy(self, name):
        state = getattr(self, "state", None)
        policies = state.get("policies") if isinstance(state, dict) else None
        if isinstance(policies, dict) and name in policies:
            return policies[name]
        contract = getattr(self, "contract", None) or {}
        legacy = {"verdict_format": 1, "review_policy": "every_stage",
                  "executor_check_policy": contract.get("executor_check_policy", "launcher_only"),
                  "controller_review_policy": "llm_evaluate"}
        return legacy[name]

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
            contract["authorized_external_actions"] = [role_action("executor", "", self.contract["executor"])]
        elif kind == "reviewer":
            contract["review_context"] = copy.deepcopy(self.contract["review_context"])
            contract["authorized_external_actions"] = []
        else:
            raise DeliveryError(f"unsupported role contract projection: {kind}")
        if int(self.policy("verdict_format")) == 2:
            state = getattr(self, "state", None) or {}
            contract["review_policy"] = self.policy("review_policy")
            contract["contract_matrix"] = copy.deepcopy(state.get("contract_matrix") or [])
            contract["spec_sources"] = copy.deepcopy(state.get("spec_sources") or [])
        return contract

    def lessons_snapshot(self):
        tags = list(self.contract.get("tags") or [])
        stack = detect_stack_tag(self.source_repository)
        if stack != "generic" and stack not in tags:
            tags.append(stack)
        repo_name = os.path.basename(os.path.normpath(self.source_repository))
        return lessons_for_prompt(tags=tags, repo=repo_name)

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
            ensure_inside(absolute, self.repository, "executor context path")
            if os.path.islink(absolute) or not os.path.isfile(absolute):
                raise DeliveryError(f"executor context is no longer a regular file: {path}")
            size = os.path.getsize(absolute)
            if size > context["max_file_bytes"] or total + size > context["max_total_bytes"]:
                raise DeliveryError(f"executor context exceeds its confirmed byte limit: {path}")
            with open(absolute, "rb") as stream:
                data = stream.read()
            try:
                text = data.decode("utf-8")
            except UnicodeDecodeError as exc:
                raise DeliveryError(f"executor context is not UTF-8 text: {path}") from exc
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
            sections.append("Contract matrix rows assigned to this checkpoint (JSON):\n" + prompt_json_text(selected_rows))
        if not sections:
            return "No preloaded executor context is declared."
        return "\n\n".join(sections)

    def write_diagnostic(self, kind, details):
        directory = os.path.join(self.state_dir, "diagnostics")
        os.makedirs(directory, mode=0o700, exist_ok=True)
        execution_id = f"{self.state['run_id']}-{self.state['next_intent_id']}"
        record = {"execution_id": execution_id, "kind": kind, "details": redact_value(details),
                  "at": utcnow(), "revision": None}
        path = os.path.join(directory, execution_id + ".json")
        atomic_write_noreplace(path, json_text(record))
        return relative_path(path, self.state_dir)

    def event(self, kind, **details):
        append_json(self.events_path, {"time": utcnow(), "run_id": self.state["run_id"], "kind": kind, **details})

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
        summary = usage_summary(state)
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
        summary_doc = session_summary(state, self.contract.get("task"), contract=self.contract)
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
            evidence = state.get("current_evidence_document") or load_json(evidence_path)
            lines.extend(["## Artifact refs", ""])
            for ref in evidence.get("artifact_refs", []):
                lines.append(f"- `{ref['path']}` sha256={ref.get('sha256')} bytes={ref.get('bytes')} "
                             f"revision={ref.get('evidence_revision')} required={ref.get('required')}")
            lines.extend(["", "## Evidence gaps", ""])
            gaps = evidence.get("evidence_gaps", [])
            lines.extend(["- None declared."] if not gaps else [f"- {gap}" for gap in gaps])
            lines.append("")
        for checkpoint in state["checkpoints"]:
            lines.append(f"## Checkpoint {checkpoint['number']}: {checkpoint['name']}")
            lines.append("")
            for attempt in checkpoint["attempts"]:
                lines.append(f"- Attempt {attempt['number']}: **{attempt['decision']}**; evidence: `{attempt['evidence']}`")
                if attempt.get("correction"):
                    lines.append(f"  Correction: {attempt['correction']}")
            lines.append("")
        secure_write(os.path.join(self.state_dir, "report.md"), "\n".join(lines))

    def save(self):
        self.state["updated_at"] = utcnow()
        atomic_json(self.state_path, self.state)
        self.report()

    def finish_initialization(self):
        saved_contract = os.path.join(self.state_dir, "contract.json")
        if not self.state.get("legacy_sources_ingested"):
            base_dir = original_contract_base_dir(self.state, os.path.dirname(self.contract_path))
            adapter_specs, adapter_records = ingest_sources(
                self.contract.get("sources") or [], base_dir, self.state_dir,
                self.contract["authorized_external_actions"], timeout_fn=self.remaining_seconds)
            legacy_specs = self.state.get("spec_sources") or []
            self.state["spec_sources"] = legacy_specs + adapter_specs
            self.state["spec_source_records"] = legacy_spec_records(legacy_specs) + adapter_records
            self.state["legacy_sources_ingested"] = True
            self.save()
        contract_matches = False
        if os.path.exists(saved_contract):
            with open(saved_contract, "rb") as stream:
                contract_matches = stream.read() == self.contract_bytes
        if not contract_matches and load_json(self.state_path)["contract_sha256"] != self.contract_sha256:
            raise ContractError("saved contract.json differs from the contract being resumed")
        if not contract_matches:
            atomic_write(saved_contract, self.contract_bytes.decode("utf-8"))
        original_secret_ledger = os.path.join(self.state_dir, "original-secrets.json")
        trusted_ledgers = self.state.setdefault("secret_ledger_sha256", {})
        if os.path.exists(self.baseline_path):
            self.baseline = load_json(self.baseline_path)
            if not os.path.isfile(original_secret_ledger) or not isinstance(trusted_ledgers.get("original"), str):
                raise DeliveryError("trusted original secret metadata is missing after interrupted initialization; "
                                    "refusing to establish it from the current repository")
        else:
            if os.path.lexists(original_secret_ledger):
                raise DeliveryError("original secret metadata exists without its initialization baseline")
            self.baseline = preflight(self.contract, self.state_dir)
            self._exclusions_cache = None
            self._tracked_paths_cache = None
            self._baseline_paths_cache = None
            self._ignore_decisions_cache = None
            trusted_ledgers["original"] = sha256_file(original_secret_ledger)
            self.save()
        self.guard_secret_file("original", "initialization")
        saved = load_json(os.path.join(self.state_dir, "preflight.json"))
        expected_git = {key: saved[key] for key in GIT_STATE_KEYS}
        if self.snapshot_for(self.source_repository) != self.baseline or git_state(self.source_repository) != expected_git:
            raise DeliveryError("source repository changed during interrupted initialization")
        if os.path.isdir(self.repository):
            shutil.rmtree(self.repository)
        exclusions = self._snapshot_exclusions()
        self.state["snapshot_exclusions"] = exclusions
        copy_repository_tree(self.source_repository, self.repository, self.baseline,
                             exclusions["skip_dirs"], exclusions["skip_files"],
                             self.contract.get("workspace_copy_ignored") or ())
        reject_git_symlinks(self.repository)
        copied = self.snapshot_for(self.repository)
        copied_root = git_output(self.repository, ["rev-parse", "--show-toplevel"]).strip()
        if os.path.realpath(copied_root) != self.repository:
            raise DeliveryError("isolated Git commands resolve outside the copied repository")
        copied_status, copied_dirty = git_status(self.repository)
        conflicts = sorted(path for path in copied_dirty if allowed(path, self.contract["allowed_writes"]))
        if conflicts:
            raise ContractError("allowed_writes acquired pre-existing changes during preflight; clean or preserve them first: "
                                + ", ".join(conflicts))
        if copied != self.baseline or copied_status != saved["status"] or git_state(self.repository) != expected_git:
            raise DeliveryError("source repository changed while the isolated workspace was being copied")
        workspace_secret_ledger = os.path.join(self.state_dir, "workspace-secrets.json")
        atomic_json(workspace_secret_ledger, secret_metadata(self.repository, skip_dirs=exclusions["skip_dirs"]))
        trusted_ledgers["workspace"] = sha256_file(workspace_secret_ledger)
        self.save()
        self.guard_secret_files("initialization")
        atomic_json(os.path.join(self.state_dir, "applied.json"), self.baseline)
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
            journal = load_json(journal_path)
            reconcile_intent_unlocked(self.state_dir, saved_intent["intent_id"],
                                      os.path.join(directory, "reconciliation-observation.json"), journal["decision"])
            self.state = load_json(self.state_path)

    def initialize(self):
        global WALL_DEADLINE
        if os.path.exists(self.state_path):
            saved = load_json(self.state_path)
            if saved.get("schema_version") != SCHEMA_VERSION:
                raise DeliveryError("migration_required: unfinished schema 1 runs are read-only until an explicit schema 2 migration")
            if saved["contract_sha256"] != self.contract_sha256 or saved["repository"] != self.source_repository:
                raise ContractError("contract or repository differs from the saved run")
            self.state = saved
            transition = build_transition(saved.get("build_identity"), build_identity())
            self.state["build_identity"] = build_identity()
            if transition["changed"]:
                self.event("build_transition", **transition)
            self.state.setdefault("controller_session_ids", [self.state["controller_session_id"]]
                                  if self.state["controller_session_id"] else [])
            legacy_policies = {"verdict_format": 1, "review_policy": "every_stage",
                               "executor_check_policy": self.contract.get("executor_check_policy", "launcher_only"),
                               "controller_review_policy": "llm_evaluate"}
            if not isinstance(self.state.get("policies"), dict):
                self.state["policies"] = {}
            backfilled = False
            for policy_name, legacy_value in legacy_policies.items():
                if policy_name not in self.state["policies"]:
                    self.state["policies"][policy_name] = legacy_value
                    backfilled = True
            for state_key, default_value in (("spec_sources", []), ("spec_source_records", []), ("lessons_snapshot", []),
                                             ("contract_matrix", []),
                                             ("stack_tag", detect_stack_tag(self.source_repository)),
                                             ("reviewer_specs", reviewer_identity_specs(self.contract["reviewers"]))):
                if state_key not in self.state:
                    self.state[state_key] = copy.deepcopy(default_value)
                    backfilled = True
            if backfilled:
                self.save()
            for intent in self.state.get("intents", []):
                record_usage_profile(self.state["run_id"], intent)
            deadline = datetime.datetime.fromisoformat(saved["wall_deadline_at"]).timestamp()
            WALL_DEADLINE = time.monotonic() + max(0, deadline - time.time())
            self.prepare_homes()
            if self.state["phase"] == "initializing":
                self.finish_initialization()
                return
            if not os.path.exists(self.baseline_path) or not os.path.isdir(self.repository):
                raise DeliveryError("saved run has no baseline.json or isolated workspace")
            self.baseline = load_json(self.baseline_path)
            self.guard_secret_files("recovery")
            self.recover_reconciliation_journals()
            if self.state["status"] == "running":
                self.state["status"] = "interrupted"
                self.event("recovered_after_launcher_exit")
                self.save()
            return
        if self.confirmed_sha256 != self.contract_sha256:
            raise ContractError("a new run requires --confirm-contract-sha256 from a successful validate result")
        self.prepare_homes()
        spec_sources = load_spec_sources(self.contract.get("spec_paths") or [],
                                         os.path.dirname(self.contract_path))
        policies = {"verdict_format": self.contract.get("verdict_format", 2),
                    "review_policy": self.contract.get("review_policy", "final_only"),
                    "executor_check_policy": self.contract.get("executor_check_policy", "executor_must_test"),
                    "controller_review_policy": self.contract.get("controller_review_policy", "aggregate")}
        created = datetime.datetime.now(datetime.timezone.utc)
        self.state = {
            "schema_version": SCHEMA_VERSION, "plugin_version": VERSION,
            "build_identity": build_identity(),
            "run_id": created.strftime("%Y%m%dT%H%M%S") + "-" + uuid.uuid4().hex[:12],
            "created_at": created.isoformat(),
            "wall_deadline_at": datetime.datetime.fromtimestamp(time.time() + self.contract["budgets"]["wall_seconds"],
                                                               datetime.timezone.utc).isoformat(),
            "updated_at": utcnow(), "repository": self.source_repository,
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
            "stack_tag": (self.contract.get("tags") or [detect_stack_tag(self.source_repository)])[0],
            "task_size": self.contract.get("task_size", "M"),
            "reviewer_specs": reviewer_identity_specs(self.contract["reviewers"]),
        }
        self.save()
        atomic_write(os.path.join(self.state_dir, "contract.json"), self.contract_bytes.decode("utf-8"))
        self.finish_initialization()

    def remaining_seconds(self):
        deadline = datetime.datetime.fromisoformat(self.state["wall_deadline_at"]).timestamp()
        remaining = deadline - time.time()
        if WALL_DEADLINE is not None:
            remaining = min(remaining, WALL_DEADLINE - time.monotonic())
        if remaining <= 0:
            raise DeliveryError("wall-clock budget exhausted")
        return max(0.001, remaining)

    def check_budget(self, kind):
        budgets = self.contract["budgets"]
        self.remaining_seconds()
        key = kind + "_turns" if kind in ("controller", "executor", "discovery") else "reviewer_calls"
        used = self.state.setdefault(key, 0)
        if used >= budgets[key]:
            raise BudgetExhausted(f"budget exhausted: {key} ({used}/{budgets[key]})", key, str(used), str(used + 1))

    def intent_for(self, directory):
        relative = relative_path(directory, self.state_dir) if os.path.isabs(directory) else directory
        return next((item for item in self.state.setdefault("intents", []) if item["directory"] == relative), None)

    def retry_allowed(self, directory):
        intent = self.intent_for(directory)
        return intent is not None and intent.get("status") == "reconciled" \
            and intent.get("reconciliation", {}).get("decision") == "allow_retry"

    def sync_intents(self):
        for intent in self.state.setdefault("intents", []):
            process_path = os.path.join(self.state_dir, intent["directory"], "process.json")
            if os.path.isfile(process_path) and intent["status"] not in ("reconciled", "completed", "failed"):
                result = load_json(process_path)
                if intent["kind"] == "controller" and "controller_identity" not in result and "usage" not in result:
                    continue
                self.complete_intent(intent, result, save=False)

    def usage_reconciled(self, intent, result):
        usage = result.get("usage")
        if not intent.get("paid"):
            return {"availability": "not_applicable", "input_tokens": None, "output_tokens": None,
                    "total_tokens": None, "cost_usd": None}
        if not isinstance(usage, dict):
            return {"availability": "unknown", "input_tokens": None, "output_tokens": None,
                    "total_tokens": None, "cost_usd": None}
        actual = {"availability": "known"}
        for key in ("input_tokens", "output_tokens", "total_tokens"):
            value = usage.get(key)
            actual[key] = value if type(value) is int and value >= 0 else None
        cached = usage.get("cached_input_tokens")
        actual["cached_input_tokens"] = cached if type(cached) is int and cached >= 0 \
            and actual["input_tokens"] is not None and cached <= actual["input_tokens"] else None
        actual["uncached_input_tokens"] = actual["input_tokens"] - actual["cached_input_tokens"] \
            if actual["input_tokens"] is not None and actual["cached_input_tokens"] is not None else None
        if actual["total_tokens"] is None and actual["input_tokens"] is not None and actual["output_tokens"] is not None:
            actual["total_tokens"] = actual["input_tokens"] + actual["output_tokens"]
        cost = usage.get("cost_usd")
        actual["cost_usd"] = None
        if isinstance(cost, (str, int, float)) and not isinstance(cost, bool):
            try:
                parsed_cost = decimal.Decimal(str(cost))
                if parsed_cost.is_finite() and parsed_cost >= 0:
                    actual["cost_usd"] = str(cost)
            except decimal.InvalidOperation:
                pass
        if any(actual[key] is None for key in ("input_tokens", "output_tokens", "total_tokens", "cost_usd")):
            actual["availability"] = "partial"
        return actual

    def complete_intent(self, intent, result, save=True):
        intent["status"] = "completed" if result.get("exit_code") == 0 else "failed"
        intent["completed_at"] = utcnow()
        intent["delegation_metrics"] = copy.deepcopy(result.get("delegation_metrics"))
        intent["actual"] = self.usage_reconciled(intent, result)
        intent["reserved"] = {"estimated_tokens": 0, "estimated_cost_usd": None}
        intent["exit_code"] = result.get("exit_code")
        self.update_intent_index(intent)
        record_usage_profile(self.state["run_id"], intent)
        if save:
            self.save()

    def usage_total(self, key):
        total = decimal.Decimal(0)
        unknown = False
        for intent in self.state.setdefault("intents", []):
            if not intent.get("paid"):
                continue
            reserved = intent.get("reserved", {})
            actual = intent.get("actual", {})
            if intent["status"] in ("intended", "started", "reconciliation_required"):
                value = reserved.get("estimated_tokens" if key != "cost_usd" else "estimated_cost_usd")
            else:
                value = actual.get(key)
            if value is None:
                if intent["status"] not in ("intended", "started", "reconciliation_required") \
                        and intent.get("actual", {}).get("availability") != "not_applicable":
                    unknown = True
                continue
            total += decimal.Decimal(value)
        return total, unknown

    def intent_index_path(self):
        return os.path.splitext(self.shared_lock_path(create=False))[0] + "-intents.json"

    def update_intent_index(self, intent):
        path = self.intent_index_path()
        index = load_json(path) if os.path.isfile(path) else {"intents": []}
        action = intent.get("action")
        if action is None and intent["kind"] == "check":
            action = canonical_action(intent["kind"], intent["name"], intent["argv"])
        action_sha256 = hashlib.sha256(action.encode("utf-8")).hexdigest() if action is not None else None
        record = {"repository": self.source_repository, "action": action, "action_sha256": action_sha256,
                  "state_dir": self.state_dir,
                  "run_id": self.state["run_id"], "intent_id": intent["intent_id"], "kind": intent["kind"],
                  "name": intent["name"], "status": intent["status"],
                  "decision": intent.get("reconciliation", {}).get("decision"), "updated_at": utcnow()}
        entries = [item for item in index.get("intents", [])
                   if not (item.get("state_dir") == self.state_dir and item.get("intent_id") == intent["intent_id"])]
        entries.append(record)
        atomic_json(path, {"intents": entries})

    def guard_cross_run_intent(self, kind, name, argv, spec=None):
        path = self.intent_index_path()
        if not os.path.isfile(path):
            return
        index = load_json(path)
        action = canonical_check_action({"id": name, "command": argv, "env": (spec or {}).get("env")}) if kind == "check" \
            else role_action(kind, name, spec) if spec is not None else None
        action_sha256 = hashlib.sha256(action.encode("utf-8")).hexdigest() if action is not None else None

        def matches(item):
            if item.get("state_dir") == self.state_dir:
                return False
            if item.get("kind") != kind or item.get("name") != name:
                return False
            if item.get("action") is not None:
                return item["action"] == action
            if kind == "check":
                return item.get("action_sha256") == action_sha256
            return True

        conflict = next((item for item in index.get("intents", [])
                         if matches(item)
                         and (item.get("status") in ("intended", "started", "reconciliation_required")
                              or item.get("status") == "reconciled"
                              and item.get("decision") == "keep_stopped")), None)
        if conflict:
            raise DeliveryError(f"equivalent external action is unresolved in {conflict['state_dir']} "
                                f"at intent {conflict['intent_id']}; reconcile it before a new run")

    def admit_call(self, kind, name, directory, argv, binding, external=True, protocol_retry=False):
        self.sync_intents()
        unresolved = [item for item in self.state["intents"] if item.get("paid")
                      and item["status"] in ("intended", "started", "reconciliation_required")]
        self.remaining_seconds()
        spec = None
        if kind in ("controller", "executor", "discovery"):
            self.check_budget(kind)
        elif kind == "reviewer":
            reviewer = next(item for item in self.contract["reviewers"] if item["id"] == name)
            if protocol_retry:
                self.remaining_seconds()
            else:
                self.check_budget("reviewer")
                if self.state["reviewer_usage"].get(name, 0) >= reviewer["max_calls"]:
                    raise BudgetExhausted(f"reviewer budget exhausted: {name}", "reviewer_calls",
                                          str(self.state["reviewer_usage"][name]),
                                          str(self.state["reviewer_usage"][name] + 1))
        elif kind == "check":
            if self.state["check_invocations"] >= self.contract["budgets"]["check_invocations"]:
                raise BudgetExhausted("budget exhausted: check_invocations", "check_invocations",
                                      str(self.state["check_invocations"]), str(self.state["check_invocations"] + 1))
            check = next(item for item in self.contract["definition_of_done"]["checks"] if item["id"] == name)
            if self.state["check_usage"].get(name, 0) >= check.get("max_calls", 1000):
                raise BudgetExhausted(f"check budget exhausted: {name}", "check_invocations",
                                      str(self.state["check_usage"][name]), str(self.state["check_usage"][name] + 1))
            spec = check
        if kind not in ("controller", "executor", "discovery", "reviewer", "check"):
            raise DeliveryError(f"unsupported durable intent kind: {kind}")
        if kind in ("controller", "executor", "discovery"):
            spec = self.contract[kind]
        elif kind == "reviewer":
            spec = next(item for item in self.contract["reviewers"] if item["id"] == name)
        paid = external and (kind != "check" or "estimated_tokens" in spec or "estimated_cost_usd" in spec)
        if paid:
            unknown_usage = next((item for item in self.state["intents"] if item.get("paid")
                                  and item["status"] not in ("intended", "started", "reconciliation_required")
                                  and item.get("actual", {}).get("availability") == "unknown"), None)
            has_token_caps = any(key in self.contract["budgets"] for key in
                                 ("max_total_tokens", "max_input_tokens", "max_output_tokens", "max_cost_usd"))
            if unknown_usage is not None and (has_token_caps or unknown_usage.get("kind") == "check"):
                raise DeliveryError(f"actual usage is unreconciled for paid intent {unknown_usage['intent_id']}; "
                                    "no further paid call is admitted")
        self.guard_cross_run_intent(kind, name, argv, spec)
        effective_unresolved = unresolved
        if kind == "executor" and isinstance(binding, dict) and binding.get("lane") is not None:
            effective_unresolved = [item for item in unresolved if not (
                item.get("kind") == "executor" and isinstance(item.get("binding"), dict)
                and item["binding"].get("lane") is not None
                and item["binding"].get("checkpoint") == binding.get("checkpoint")
                and item["binding"].get("attempt") == binding.get("attempt"))]
        if effective_unresolved and external:
            raise DeliveryError(f"owner reconciliation is required for unresolved external intent "
                                f"{effective_unresolved[0]['intent_id']}; no new external call will be made")
        estimated = spec.get("estimated_tokens", 0) if spec else 0
        budgets = self.contract["budgets"]
        for budget_key, usage_key in (("max_total_tokens", "total_tokens"), ("max_input_tokens", "input_tokens"),
                                      ("max_output_tokens", "output_tokens")):
            if budget_key not in budgets or not paid:
                continue
            used, unknown = self.usage_total(usage_key)
            if unknown:
                raise DeliveryError(f"actual usage is unreconciled with {budget_key}; no further paid call is admitted")
            if used + decimal.Decimal(estimated) > decimal.Decimal(budgets[budget_key]):
                raise BudgetExhausted(f"budget exhausted before paid call: {budget_key}", budget_key,
                                      str(used), str(used + decimal.Decimal(estimated)))
        if "max_cost_usd" in budgets and paid:
            used, unknown = self.usage_total("cost_usd")
            estimate = spec.get("estimated_cost_usd") if spec else None
            if unknown or estimate is None:
                raise DeliveryError("actual or estimated cost is unknown; no further paid call is admitted")
            if used + decimal.Decimal(estimate) > decimal.Decimal(budgets["max_cost_usd"]):
                raise BudgetExhausted("budget exhausted before paid call: max_cost_usd", "max_cost_usd",
                                      str(used), str(used + decimal.Decimal(estimate)))
        intent = {"intent_id": self.state["next_intent_id"], "kind": kind, "name": name,
                  "directory": relative_path(directory, self.state_dir), "argv": argv, "binding": binding,
                  "action": role_action(kind, name, spec) if kind != "check" else canonical_check_action({**spec, "command": argv}),
                  "external": external, "paid": paid, "status": "intended", "created_at": utcnow(),
                  "estimated": {"estimated_tokens": estimated,
                                "estimated_cost_usd": spec.get("estimated_cost_usd") if spec else None},
                  "reserved": {"estimated_tokens": estimated if paid else 0,
                               "estimated_cost_usd": spec.get("estimated_cost_usd") if spec and paid else None},
                  "actual": {"availability": "pending", "input_tokens": None, "output_tokens": None,
                             "total_tokens": None, "cost_usd": None}}
        if protocol_retry:
            intent["protocol_retry"] = True
        self.state["next_intent_id"] += 1
        self.state["intents"].append(intent)
        if kind in ("controller", "executor", "discovery"):
            self.state[kind + "_turns"] = self.state.get(kind + "_turns", 0) + 1
        elif kind == "reviewer":
            self.state["reviewer_calls"] += 1
            self.state["reviewer_usage"][name] += 1
        elif kind == "check":
            self.state["check_invocations"] += 1
            self.state["check_usage"][name] = self.state["check_usage"].get(name, 0) + 1
        self.save()
        self.update_intent_index(intent)
        return intent

    def guard_git(self):
        saved = load_json(os.path.join(self.state_dir, "preflight.json"))
        expected = {key: saved[key] for key in GIT_STATE_KEYS}
        current = git_state(self.repository)
        if current != expected:
            raise DeliveryError(f"Git state changed during the run: expected {expected}, got {current}")

    def protected_state_hashes(self):
        paths = ["contract.json", "preflight.json", "baseline.json", "applied.json",
                 "original-secrets.json", "workspace-secrets.json"]
        if self.state.get("current_evidence"):
            paths.append(self.state["current_evidence"])
        return {path: optional_sha256_file(os.path.join(self.state_dir, path)) for path in paths}

    def _snapshot_exclusions(self):
        cached = getattr(self, "_exclusions_cache", None)
        if cached is not None:
            return cached
        state_dir = getattr(self, "state_dir", None)
        if not state_dir:
            return {"skip_dirs": [], "skip_files": []}
        preflight_path = os.path.join(state_dir, "preflight.json")
        if not os.path.isfile(preflight_path):
            return {"skip_dirs": [], "skip_files": []}
        saved = load_json(preflight_path)
        raw = saved.get("snapshot_exclusions") if isinstance(saved, dict) else None
        if isinstance(raw, dict):
            exclusions = {"skip_dirs": list(raw.get("skip_dirs") or []),
                          "skip_files": list(raw.get("skip_files") or [])}
        else:
            exclusions = {"skip_dirs": [], "skip_files": []}
        self._exclusions_cache = exclusions
        return exclusions

    def snapshot_for(self, root):
        exclusions = self._snapshot_exclusions()
        snap = snapshot_tree(root, exclusions["skip_dirs"], exclusions["skip_files"])
        state_dir = getattr(self, "state_dir", None)
        if not state_dir or not os.path.isdir(os.path.join(root, ".git")):
            return snap
        patterns = (getattr(self, "contract", None) or {}).get("allowed_writes", [])
        tracked = getattr(self, "_tracked_paths_cache", None)
        if tracked is None:
            tracked = {p for p in git_output(root, ["ls-files", "-z"]).split("\0") if p}
            self._tracked_paths_cache = tracked
        baseline_paths = getattr(self, "_baseline_paths_cache", None)
        if baseline_paths is None:
            baseline_path = os.path.join(self.state_dir, "baseline.json")
            baseline_paths = set(load_json(baseline_path)) if os.path.isfile(baseline_path) else set()
            self._baseline_paths_cache = baseline_paths
        ignore_cache = getattr(self, "_ignore_decisions_cache", None)
        if ignore_cache is None:
            ignore_cache = self._ignore_decisions_cache = {}
        candidates = [p for p in snap
                      if p != "." and p not in tracked and p not in baseline_paths
                      and not secret_file_path(p) and not allowed(p, patterns)
                      and p not in ignore_cache]
        for chunk_start in range(0, len(candidates), 2000):
            ignored = git_ignored_paths(root, candidates[chunk_start:chunk_start + 2000])
            for candidate in candidates[chunk_start:chunk_start + 2000]:
                ignore_cache[candidate] = candidate in ignored
        return {p: record for p, record in snap.items() if not ignore_cache.get(p, False)}

    def guard_secret_file(self, label, actor):
        root = self.source_repository if label == "original" else self.repository
        ledger_path = os.path.join(self.state_dir, label + "-secrets.json")
        expected_hash = self.state.get("secret_ledger_sha256", {}).get(label)
        if not isinstance(expected_hash, str) or optional_sha256_file(ledger_path) != expected_hash:
            raise DeliveryError(f"{actor} changed or removed the {label} secret metadata ledger; "
                                "its result is not accepted")
        expected = load_json(ledger_path)
        if secret_metadata(root, skip_dirs=self._snapshot_exclusions()["skip_dirs"]) != expected:
            raise DeliveryError(f"{actor} changed {label} secret-file metadata; its result is not accepted")

    def guard_secret_files(self, actor):
        for label in ("original", "workspace"):
            self.guard_secret_file(label, actor)

    def guard_unchanged(self, before, actor):
        self.guard_git()
        self.guard_secret_files(actor)
        current = self.snapshot_for(self.repository)
        changes = changed_paths(before, current)
        if changes:
            raise DeliveryError(f"{actor} changed the repository despite its read-only role: " + ", ".join(changes))
        turn = self.state.get("read_only_turn") or {}
        if turn.get("protected_state") and self.protected_state_hashes() != turn["protected_state"]:
            raise DeliveryError(f"{actor} changed protected state evidence; its result is not accepted")
        expected_original = load_json(os.path.join(self.state_dir, "applied.json"))
        if self.snapshot_for(self.source_repository) != expected_original:
            raise DeliveryError(f"{actor} changed the original repository; its result is not accepted")
        return current

    def begin_read_only(self, actor, before):
        self.state["read_only_turn"] = {
            "actor": actor,
            "tree_sha256": hashlib.sha256(json_text(before).encode("utf-8")).hexdigest(),
            "protected_state": self.protected_state_hashes(),
        }
        self.save()

    def end_read_only(self):
        self.state["read_only_turn"] = None
        self.save()

    def verify_interrupted_read_only(self):
        if self.state["read_only_turn"] is None:
            return
        current = self.snapshot_for(self.repository)
        current_hash = hashlib.sha256(json_text(current).encode("utf-8")).hexdigest()
        actor = self.state["read_only_turn"]["actor"]
        if current_hash != self.state["read_only_turn"]["tree_sha256"]:
            raise DeliveryError(f"{actor} changed the workspace before interruption; refusing to use that evidence")
        self.guard_unchanged(current, actor)
        self.end_read_only()

    def retain_backup(self, path, old):
        active = self.state["active_attempt"]
        journal = active["apply_backups"].get(path)
        if journal is None:
            return
        source = os.path.join(self.source_repository, journal["source"])
        retained = os.path.join(self.state_dir, journal["retained"])
        parent_fd, source_name = open_parent(self.source_repository, source)
        try:
            temporary = source_name + ".new"
            if old is not None:
                os.makedirs(os.path.dirname(retained), mode=0o700, exist_ok=True)
                if os.path.lexists(retained):
                    if path_record(retained) != old:
                        raise DeliveryError(f"retained apply backup has unexpected content: {path}")
                elif path_lexists(source_name, parent_fd):
                    rename_noreplace(source_name, retained, parent_fd, None)
                else:
                    raise DeliveryError(f"apply backup is missing before retention: {path}")
            if path_lexists(temporary, parent_fd):
                self.quarantine_apply_path(parent_fd, temporary, path)
            if path_lexists(source_name, parent_fd):
                self.quarantine_apply_path(parent_fd, source_name, path)
        finally:
            os.close(parent_fd)
        if old is not None:
            active["retained_backups"][path] = journal["retained"]
            record = {"checkpoint": self.state["current_checkpoint"], "attempt": active["number"],
                      "path": path, "backup": journal["retained"]}
            if record not in self.state["backup_history"]:
                self.state["backup_history"].append(record)
        active["apply_backups"].pop(path, None)

    def quarantine_apply_path(self, parent_fd, name, path):
        directory = os.path.join(self.state_dir, "apply-history")
        os.makedirs(directory, mode=0o700, exist_ok=True)
        target = os.path.join(directory, uuid.uuid4().hex + ".rollback")
        rename_noreplace(name, target, parent_fd, None)
        self.event("apply_rollback_quarantined", path=path, retained=relative_path(target, self.state_dir))

    def apply_path(self, path, current, applied, original):
        active = self.state["active_attempt"]
        source = os.path.join(self.repository, path)
        destination = os.path.join(self.source_repository, path)
        desired = current.get(path)
        old = applied.get(path)
        parent_fd, name = open_parent(self.source_repository, destination)
        published_identity = None
        prepared_identity = None
        created_directory_identity = None
        journal = None
        backup_name = None
        temporary = None
        moved_original = False
        original_in_backup = False
        exchange_attempted = False
        deletion_completed = False
        try:
            if not parent_is_current(self.source_repository, destination, parent_fd):
                raise DeliveryError(f"accepted parent directory moved or was replaced before apply: {path}")
            journal = active["apply_backups"].get(path)
            backup_name = os.path.basename(journal["source"]) if journal else None
            if journal:
                retained = os.path.join(self.state_dir, journal["retained"])
                if old is not None and not path_lexists(backup_name, parent_fd) and not os.path.lexists(retained) \
                        and original.get(path) != old:
                    raise DeliveryError(f"both apply backup copies are missing: {path}")
                if not path_lexists(backup_name, parent_fd) and os.path.lexists(retained) \
                        and path_record(retained) != old:
                    raise DeliveryError(f"retained backup differs from the expected original version: {path}")
                if path_lexists(backup_name, parent_fd) and path_record(backup_name, parent_fd) != old:
                    if journal.get("exchange") and not path_lexists(name, parent_fd):
                        raise DeliveryError(f"owner removed an exchanged target; its backup was preserved: {path}")
                    if not path_lexists(name, parent_fd):
                        rename_noreplace(backup_name, name, parent_fd, parent_fd)
                        raise DeliveryError(f"newer owner content was restored from the apply backup; accepted changes were not applied: {path}")
                    raise DeliveryError(f"apply backup differs from the expected original version: {path}")
            if journal and (original.get(path) not in (old, desired)
                            or journal.get("publication_attempted") and original.get(path) != desired
                            or journal.get("deletion_attempted") and desired is None and original.get(path) == old):
                raise DeliveryError(f"original target contains a newer owner version; it was not replaced: {path}")
            if original.get(path) != desired:
                if original.get(path) != old and not journal:
                    raise DeliveryError(f"original path changed concurrently; it was not overwritten: {path}")
                if desired is not None and desired["type"] == "dir":
                    intent = active["directory_intents"].get(path)
                    if intent is None:
                        intent = {"temporary": ".supervised-delivery-" + uuid.uuid4().hex + ".directory",
                                  "publication_attempted": False}
                        active["directory_intents"][path] = intent
                        self.save()
                    temporary_directory = intent["temporary"]
                    if not path_lexists(temporary_directory, parent_fd):
                        os.mkdir(temporary_directory, 0o700, dir_fd=parent_fd)
                    directory_fd = os.open(temporary_directory, os.O_RDONLY | os.O_DIRECTORY
                                           | getattr(os, "O_NOFOLLOW", 0), dir_fd=parent_fd)
                    try:
                        os.fchmod(directory_fd, desired["mode"])
                    finally:
                        os.close(directory_fd)
                    if path_record(temporary_directory, parent_fd) != desired:
                        raise DeliveryError(f"prepared directory differs from the accepted version: {path}")
                    if not parent_is_current(self.source_repository, destination, parent_fd):
                        raise DeliveryError(f"accepted parent directory moved before directory publication: {path}")
                    self.remaining_seconds()
                    directory_stat = os.stat(temporary_directory, dir_fd=parent_fd, follow_symlinks=False)
                    intent["publication_attempted"] = True
                    self.save()
                    rename_noreplace(temporary_directory, name, parent_fd, parent_fd)
                    created_directory_identity = (directory_stat.st_dev, directory_stat.st_ino)
                else:
                    if journal is None:
                        backup = os.path.join(os.path.dirname(path),
                                              ".supervised-delivery-" + uuid.uuid4().hex + ".backup")
                        retained = os.path.join("apply-history", uuid.uuid4().hex + ".backup")
                        active["apply_backups"][path] = {"source": backup, "retained": retained, "old": old,
                                                        "exchange": old is not None and desired is not None,
                                                        "publication_attempted": False, "deletion_attempted": False}
                        journal = active["apply_backups"][path]
                        backup_name = os.path.basename(backup)
                        self.save()
                    temporary = backup_name + ".new"
                    if desired is not None:
                        if desired["type"] != "file":
                            raise DeliveryError(f"only regular file changes can be applied: {path}")
                        if path_lexists(temporary, parent_fd):
                            self.quarantine_apply_path(parent_fd, temporary, path)
                        fd = os.open(temporary, os.O_WRONLY | os.O_CREAT | os.O_EXCL | getattr(os, "O_NOFOLLOW", 0),
                                     0o600, dir_fd=parent_fd)
                        prepared_stat = os.fstat(fd)
                        prepared_identity = (prepared_stat.st_dev, prepared_stat.st_ino)
                        with os.fdopen(fd, "wb") as output, open(source, "rb") as source_file:
                            shutil.copyfileobj(source_file, output)
                            os.fchmod(output.fileno(), desired["mode"])
                            output.flush()
                            os.fsync(output.fileno())
                        prepared_stat = os.stat(temporary, dir_fd=parent_fd, follow_symlinks=False)
                        prepared_identity = (prepared_stat.st_dev, prepared_stat.st_ino)
                        if path_record(temporary, parent_fd) != desired:
                            raise DeliveryError(f"prepared file differs from the accepted version; nothing was published: {path}")
                    if not journal.get("exchange"):
                        if old is not None and not path_lexists(name, parent_fd) and not path_lexists(backup_name, parent_fd):
                            raise DeliveryError(f"original path disappeared before its backup was created: {path}")
                        if path_lexists(name, parent_fd) and path_lexists(backup_name, parent_fd):
                            destination_stat = os.stat(name, dir_fd=parent_fd, follow_symlinks=False)
                            backup_stat = os.stat(backup_name, dir_fd=parent_fd, follow_symlinks=False)
                            if (destination_stat.st_dev, destination_stat.st_ino) == (backup_stat.st_dev, backup_stat.st_ino) \
                                    and path_record(name, parent_fd) == old:
                                self.quarantine_apply_path(parent_fd, backup_name, path)
                            else:
                                raise DeliveryError(f"refusing to replace an existing apply backup: {path}")
                        self.remaining_seconds()
                        actual_original = path_record(name, parent_fd)
                        if old is None and actual_original is not None and actual_original["type"] != "file":
                            raise DeliveryError(f"concurrent non-file path was not moved into a backup: {path}")
                        if path_lexists(name, parent_fd) or (old is not None and not path_lexists(backup_name, parent_fd)):
                            if not parent_is_current(self.source_repository, destination, parent_fd):
                                raise DeliveryError(f"accepted parent directory moved before backup: {path}")
                            if desired is None:
                                journal["deletion_target_fingerprint"] = path_fingerprint(name, parent_fd)
                                journal["deletion_attempted"] = True
                                self.save()
                            moved_original = True
                            original_in_backup = True
                            rename_noreplace(name, backup_name, parent_fd, parent_fd)
                            deletion_completed = desired is None
                            if path_record(backup_name, parent_fd) != old:
                                try:
                                    rename_noreplace(backup_name, name, parent_fd, parent_fd)
                                except FileExistsError:
                                    pass
                                raise DeliveryError(f"original path changed at apply time; its content was preserved: {path}")
                        if desired is not None:
                            if not parent_is_current(self.source_repository, destination, parent_fd):
                                raise DeliveryError(f"accepted parent directory moved before file publication: {path}")
                            self.remaining_seconds()
                            journal["publication_attempted"] = True
                            self.save()
                            rename_noreplace(temporary, name, parent_fd, parent_fd)
                            published_stat = os.stat(name, dir_fd=parent_fd, follow_symlinks=False)
                            published_identity = (published_stat.st_dev, published_stat.st_ino)
                    elif path_lexists(name, parent_fd) and path_lexists(temporary, parent_fd):
                        if not parent_is_current(self.source_repository, destination, parent_fd):
                            raise DeliveryError(f"accepted parent directory moved before file exchange: {path}")
                        self.remaining_seconds()
                        journal["exchange_target_identity"] = path_identity(name, parent_fd)
                        journal["exchange_prepared_identity"] = path_identity(temporary, parent_fd)
                        journal["publication_attempted"] = True
                        self.save()
                        moved_original = True
                        exchange_attempted = True
                        rename_exchange(name, temporary, parent_fd, parent_fd)
                        published_stat = os.stat(name, dir_fd=parent_fd, follow_symlinks=False)
                        published_identity = (published_stat.st_dev, published_stat.st_ino)
                        if path_record(temporary, parent_fd) != old:
                            if path_record(name, parent_fd) == desired:
                                self.quarantine_apply_path(parent_fd, temporary, path)
                            elif not path_lexists(backup_name, parent_fd):
                                rename_noreplace(temporary, backup_name, parent_fd, parent_fd)
                            raise DeliveryError(f"original path changed at apply time; concurrent content was preserved: {path}")
                        rename_noreplace(temporary, backup_name, parent_fd, parent_fd)
                    if path_record(name, parent_fd) != desired:
                        raise DeliveryError(f"accepted path changed during apply; concurrent content was preserved: {path}")
                    original_in_backup = False
            if not parent_is_current(self.source_repository, destination, parent_fd):
                raise DeliveryError(f"accepted parent directory moved or was replaced during apply: {path}")
            intent = active["directory_intents"].get(path)
            if intent and path_lexists(intent["temporary"], parent_fd):
                if path_record(intent["temporary"], parent_fd) != desired:
                    raise DeliveryError(f"stale prepared directory has unexpected content: {path}")
                self.quarantine_apply_path(parent_fd, intent["temporary"], path)
            if desired is None:
                applied.pop(path, None)
            else:
                applied[path] = desired
            atomic_json(os.path.join(self.state_dir, "applied.json"), applied)
            if journal:
                self.retain_backup(path, old)
            active["directory_intents"].pop(path, None)
            self.save()
        except BaseException:
            if journal and journal.get("deletion_attempted") and not deletion_completed \
                    and path_record(name, parent_fd) == old \
                    and journal.get("deletion_target_fingerprint") == path_fingerprint(name, parent_fd):
                journal["deletion_attempted"] = False
                journal.pop("deletion_target_fingerprint", None)
                self.save()
            if not parent_is_current(self.source_repository, destination, parent_fd):
                if published_identity is not None and path_lexists(name, parent_fd):
                    current_stat = os.stat(name, dir_fd=parent_fd, follow_symlinks=False)
                    if (current_stat.st_dev, current_stat.st_ino) == published_identity:
                        self.quarantine_apply_path(parent_fd, name, path)
                if created_directory_identity is not None and path_lexists(name, parent_fd):
                    current_stat = os.stat(name, dir_fd=parent_fd, follow_symlinks=False)
                    if (current_stat.st_dev, current_stat.st_ino) == created_directory_identity:
                        self.quarantine_apply_path(parent_fd, name, path)
                if moved_original and not path_lexists(name, parent_fd):
                    if path_lexists(backup_name, parent_fd):
                        rename_noreplace(backup_name, name, parent_fd, parent_fd)
                        if journal and journal.get("deletion_attempted") and desired is None \
                                and path_record(name, parent_fd) == old:
                            journal["deletion_attempted"] = False
                            journal.pop("deletion_target_fingerprint", None)
                            self.save()
                    elif journal and journal.get("exchange") and path_lexists(temporary, parent_fd):
                        rename_noreplace(temporary, name, parent_fd, parent_fd)
                    elif journal and os.path.lexists(os.path.join(self.state_dir, journal["retained"])) \
                            and path_record(os.path.join(self.state_dir, journal["retained"])) == old:
                        os.link(os.path.join(self.state_dir, journal["retained"]), name,
                                dst_dir_fd=parent_fd, follow_symlinks=False)
            if exchange_attempted and journal and path_lexists(temporary, parent_fd):
                if path_record(temporary, parent_fd) != old and path_record(name, parent_fd) == desired:
                    self.quarantine_apply_path(parent_fd, temporary, path)
                elif path_record(name, parent_fd) != old and not path_lexists(backup_name, parent_fd):
                    rename_noreplace(temporary, backup_name, parent_fd, parent_fd)
            intent = active["directory_intents"].get(path)
            if intent and path_lexists(intent["temporary"], parent_fd) \
                    and not (intent.get("publication_attempted") and not path_lexists(name, parent_fd)):
                self.quarantine_apply_path(parent_fd, intent["temporary"], path)
            if prepared_identity is not None and path_lexists(temporary, parent_fd):
                prepared_stat = os.stat(temporary, dir_fd=parent_fd, follow_symlinks=False)
                if (prepared_stat.st_dev, prepared_stat.st_ino) == prepared_identity \
                        and not (journal.get("publication_attempted") and path_record(name, parent_fd) == old):
                    self.quarantine_apply_path(parent_fd, temporary, path)
            if original_in_backup and not path_lexists(name, parent_fd):
                if path_lexists(backup_name, parent_fd):
                    rename_noreplace(backup_name, name, parent_fd, parent_fd)
                    if journal and journal.get("deletion_attempted") and desired is None \
                            and path_record(name, parent_fd) == old:
                        journal["deletion_attempted"] = False
                        journal.pop("deletion_target_fingerprint", None)
                        self.save()
                elif journal and os.path.lexists(os.path.join(self.state_dir, journal["retained"])) \
                        and path_record(os.path.join(self.state_dir, journal["retained"])) == old:
                    os.link(os.path.join(self.state_dir, journal["retained"]), name,
                            dst_dir_fd=parent_fd, follow_symlinks=False)
            raise
        finally:
            os.close(parent_fd)

    def recover_apply_journal(self, applied):
        active = self.state["active_attempt"]
        for path, journal in active["apply_backups"].items():
            destination = os.path.join(self.source_repository, path)
            parent_fd, name = open_parent(self.source_repository, destination)
            try:
                backup_name = os.path.basename(journal["source"])
                temporary = backup_name + ".new"
                desired = active["accepted_records"].get(path)
                if journal.get("deletion_attempted") and desired is None \
                        and not path_lexists(backup_name, parent_fd) and path_record(name, parent_fd) == journal.get("old") \
                        and journal.get("deletion_target_fingerprint") is not None:
                    if path_fingerprint(name, parent_fd) == journal["deletion_target_fingerprint"]:
                        journal["deletion_attempted"] = False
                        journal.pop("deletion_target_fingerprint", None)
                        self.save()
                if journal.get("old") is None and journal.get("publication_attempted") \
                        and not path_lexists(name, parent_fd):
                    if path_lexists(temporary, parent_fd):
                        journal["publication_attempted"] = False
                        self.save()
                    else:
                        raise DeliveryError(f"published new file is missing after interruption; owner deletion is preserved: {path}")
                exchange_confirmed = path_identity(name, parent_fd) == journal.get("exchange_prepared_identity") is not None \
                    and path_identity(temporary, parent_fd) == journal.get("exchange_target_identity") is not None
                if journal.get("exchange") and journal.get("publication_attempted") and not exchange_confirmed \
                        and path_record(name, parent_fd) == journal.get("old") and path_record(temporary, parent_fd) == desired:
                    journal["publication_attempted"] = False
                    self.save()
                if path_lexists(temporary, parent_fd):
                    if journal.get("exchange") and exchange_confirmed \
                            and path_record(temporary, parent_fd) != journal.get("old"):
                        self.quarantine_apply_path(parent_fd, temporary, path)
                        raise DeliveryError(f"owner content changed after exchange; both versions are preserved, "
                                            f"and the current target was not replaced: {path}")
                    elif journal.get("exchange") and not path_lexists(backup_name, parent_fd) \
                            and (not path_lexists(name, parent_fd) or path_record(name, parent_fd) == desired):
                        rename_noreplace(temporary, backup_name, parent_fd, parent_fd)
                    else:
                        self.quarantine_apply_path(parent_fd, temporary, path)
                retained = os.path.join(self.state_dir, journal["retained"])
                if not path_lexists(backup_name, parent_fd) and os.path.lexists(retained):
                    continue
                if applied.get(path) != desired and not path_lexists(name, parent_fd):
                    if not path_lexists(backup_name, parent_fd):
                        continue
                    backup_record = path_record(backup_name, parent_fd)
                    if journal.get("exchange") or (desired is None and backup_record == journal.get("old")):
                        continue
                    rename_noreplace(backup_name, name, parent_fd, parent_fd)
                    if backup_record != journal.get("old"):
                        raise DeliveryError(f"newer owner content was restored from the apply backup; "
                                            f"accepted changes were not applied: {path}")
            finally:
                os.close(parent_fd)
        for path, intent in active["directory_intents"].items():
            destination = os.path.join(self.source_repository, path)
            parent_fd, name = open_parent(self.source_repository, destination)
            try:
                if intent.get("publication_attempted") and not path_lexists(name, parent_fd):
                    if path_lexists(intent["temporary"], parent_fd):
                        intent["publication_attempted"] = False
                        self.save()
                    else:
                        raise DeliveryError(f"published new directory is missing after interruption; "
                                            f"owner deletion is preserved: {path}")
                elif path_lexists(intent["temporary"], parent_fd):
                    self.quarantine_apply_path(parent_fd, intent["temporary"], path)
            finally:
                os.close(parent_fd)

    def apply_accepted(self, evidence_hash):
        self.guard_secret_files("apply")
        active = self.state["active_attempt"]
        active.setdefault("apply_backups", {})
        active.setdefault("retained_backups", {})
        active.setdefault("directory_intents", {})
        applied = load_json(os.path.join(self.state_dir, "applied.json"))
        self.recover_apply_journal(applied)
        current = self.snapshot_for(self.repository)
        current_hash = hashlib.sha256(json_text(current).encode("utf-8")).hexdigest()
        if current_hash != evidence_hash:
            raise DeliveryError("accepted workspace changed after evidence verification; nothing was applied")
        self.remaining_seconds()
        enforce_allowed(self.repository, self.baseline, self.contract["allowed_writes"], snapshot=self.snapshot_for)
        self.guard_git()
        saved = load_json(os.path.join(self.state_dir, "preflight.json"))
        expected_git = {key: saved[key] for key in GIT_STATE_KEYS}
        if git_state(self.source_repository) != expected_git:
            raise DeliveryError("original repository Git state changed before accepted changes could be applied")
        for path, journal in list(active["apply_backups"].items()):
            desired = current.get(path)
            destination = os.path.join(self.source_repository, path)
            if applied.get(path) == desired and path_record(destination) == desired:
                self.retain_backup(path, journal.get("old"))
            elif applied.get(path) == desired:
                raise DeliveryError(f"journaled path no longer matches its accepted version: {path}")
            elif journal.get("old") is None and journal.get("publication_attempted") \
                    and path_record(destination) == desired:
                applied[path] = desired
                atomic_json(os.path.join(self.state_dir, "applied.json"), applied)
                self.retain_backup(path, None)
            elif not os.path.lexists(os.path.join(self.source_repository, journal["source"])) \
                    and os.path.lexists(os.path.join(self.state_dir, journal["retained"])):
                if path_record(destination) != desired:
                    raise DeliveryError(f"owner changed a retained journaled path after publication: {path}")
                if desired is None:
                    applied.pop(path, None)
                else:
                    applied[path] = desired
                atomic_json(os.path.join(self.state_dir, "applied.json"), applied)
                self.retain_backup(path, journal.get("old"))
        self.save()
        paths = changed_paths(applied, current)
        for path in paths:
            old = applied.get(path)
            desired = current.get(path)
            if desired is not None and desired["type"] not in ("file", "dir"):
                raise DeliveryError(f"only regular files and new directories can be applied: {path}")
            if desired is not None and desired["type"] == "dir" and old is not None:
                raise DeliveryError(f"replacement by a directory is not supported: {path}")
            if old is not None and old["type"] == "dir":
                raise DeliveryError(f"deleting or replacing an existing directory is not supported: {path}")
        raw_original = self.snapshot_for(self.source_repository)
        for journal in active["apply_backups"].values():
            raw_original.pop(journal["source"], None)
            raw_original.pop(journal["source"] + ".new", None)
        for path, intent in active["directory_intents"].items():
            raw_original.pop(os.path.join(os.path.dirname(path), intent["temporary"]), None)
        for path in paths:
            if path not in active["apply_backups"] \
                    and raw_original.get(path) not in (applied.get(path), current.get(path)):
                raise DeliveryError(f"original target changed before apply; nothing was written for it: {path}")
        for path in paths:
            raw_original = self.snapshot_for(self.source_repository)
            original = dict(raw_original)
            for journal in active["apply_backups"].values():
                original.pop(journal["source"], None)
                original.pop(journal["source"] + ".new", None)
            for intent_path, intent in active["directory_intents"].items():
                original.pop(os.path.join(os.path.dirname(intent_path), intent["temporary"]), None)
            for other in set(original) | set(applied) | set(current):
                if other not in paths and original.get(other) != applied.get(other):
                    raise DeliveryError(f"original worktree changed during the run: {other}")
            self.remaining_seconds()
            self.guard_secret_files("apply")
            self.apply_path(path, current, applied, original)
        if active["apply_backups"]:
            raise DeliveryError("apply journal still contains backups")
        self.guard_secret_files("apply")
        if self.snapshot_for(self.source_repository) != current:
            raise DeliveryError("applied worktree does not match the accepted isolated snapshot")
        if git_state(self.source_repository) != expected_git:
            raise DeliveryError("original repository Git state changed during apply; inspect the applied paths and owner changes")
        self.remaining_seconds()
        self.event("accepted_changes_applied", checkpoint=self.state["current_checkpoint"])

    def template(self, name):
        base = os.path.join(os.path.dirname(os.path.abspath(__file__)), "templates")
        v2_path = os.path.join(base, "v2", name)
        path = v2_path if int(self.policy("verdict_format")) == 2 and os.path.isfile(v2_path) \
            else os.path.join(base, name)
        with open(path, encoding="utf-8") as stream:
            return stream.read()

    def validate_controller_response(self, response, phase):
        action = response.get("action")
        expected = {"execute", "needs_authorization"} if phase == "plan" else {"accept", "reject", "fail", "needs_authorization"}
        if not isinstance(action, str) or action not in expected:
            raise DeliveryError(f"controller action {action!r} is invalid for phase {phase}")
        if action == "execute":
            check_ids = {check["id"] for check in self.contract["definition_of_done"]["checks"]}
            artifacts = set(self.contract["definition_of_done"].get("artifacts", []))

            def validate_manifest(supplied):
                manifest = []
                if supplied is not None:
                    if not isinstance(supplied, list) or not supplied:
                        raise DeliveryError("required_changes, when supplied, must be a non-empty list")
                    paths = set()
                    for item in supplied:
                        if not isinstance(item, dict) or not isinstance(item.get("path"), str):
                            raise DeliveryError("each required_changes item needs a path")
                        path = item["path"]
                        try:
                            validate_repository_path(path, "required_changes path")
                        except ContractError as exc:
                            raise DeliveryError(f"required_changes path is invalid: {path}") from exc
                        if secret_file_path(path) or not allowed(path, self.contract["allowed_writes"]):
                            raise DeliveryError(f"required_changes path is secret or outside allowed_writes: {path}")
                        if path in paths or self.baseline.get(path, {}).get("type") in ("dir", "dirlink", "link"):
                            raise DeliveryError(f"required_changes path is duplicated or not a regular-file path: {path}")
                        paths.add(path)
                        must_change = item.get("must_change", True)
                        required_strings = item.get("required_strings", [])
                        forbidden_strings = item.get("forbidden_strings", [])
                        if type(must_change) is not bool or not isinstance(required_strings, list) \
                                or not isinstance(forbidden_strings, list) \
                                or any(not isinstance(value, str) or not value for value in required_strings + forbidden_strings) \
                                or ("required_strings" in item and not required_strings) \
                                or set(required_strings) & set(forbidden_strings) \
                                or (not must_change and not required_strings and not forbidden_strings):
                            raise DeliveryError(f"required_changes item is empty or contradictory: {path}")
                        manifest.append({"path": path, "must_change": must_change,
                                         "required_strings": required_strings, "forbidden_strings": forbidden_strings})
                return manifest

            def literal_prefix_parts(pattern):
                parts = []
                for part in pattern.split("/"):
                    if any(character in part for character in "*?["):
                        break
                    parts.append(part)
                return parts

            def writes_overlap(first, second):
                first_parts = literal_prefix_parts(first)
                second_parts = literal_prefix_parts(second)
                shared = min(len(first_parts), len(second_parts))
                return first_parts[:shared] == second_parts[:shared]

            def writes_inside_allowed(pattern):
                for allowed_pattern in self.contract["allowed_writes"]:
                    if pattern == allowed_pattern or allowed(pattern, [allowed_pattern]):
                        return True
                    if allowed_pattern.endswith("/**") and pattern == allowed_pattern[:-3]:
                        return True
                return False

            def validate_writes(raw_writes, require_nonempty):
                if raw_writes is None:
                    if require_nonempty:
                        raise DeliveryError("parallel stages require a non-empty writes list")
                    return None
                if not isinstance(raw_writes, list) or not raw_writes \
                        or not all(isinstance(item, str) and item for item in raw_writes):
                    raise DeliveryError("parallel stage writes must be a non-empty list of globs")
                for pattern in raw_writes:
                    try:
                        validate_repository_path(pattern, "parallel stage writes", glob=True)
                    except ContractError as exc:
                        raise DeliveryError(f"parallel stage writes are invalid: {pattern}") from exc
                    first_segment = pattern.split("/", 1)[0]
                    if any(character in first_segment for character in "*?["):
                        raise DeliveryError("parallel stage writes must use a literal first path segment")
                    if secret_file_path(pattern) or not writes_inside_allowed(pattern):
                        raise DeliveryError(f"parallel stage writes are secret or outside allowed_writes: {pattern}")
                if len(set(raw_writes)) != len(raw_writes):
                    raise DeliveryError("parallel stage writes must be unique")
                return list(raw_writes)

            state_matrix = (getattr(self, "state", None) or {}).get("contract_matrix") or []
            state_matrix_ids = {row["id"] for row in state_matrix if isinstance(row, dict) and "id" in row}
            matrix_ids = state_matrix_ids
            if "contract_matrix" in response:
                matrix = response["contract_matrix"]
                if not isinstance(matrix, list) or not matrix or len(matrix) > CONTRACT_MATRIX_MAX_ROWS:
                    raise DeliveryError(f"contract_matrix must be a 1..{CONTRACT_MATRIX_MAX_ROWS} row array")
                normalized_matrix = []
                seen_matrix_ids = set()
                for row in matrix:
                    if not isinstance(row, dict) or not set(CONTRACT_MATRIX_ROW_KEYS) <= set(row) \
                            or any(not isinstance(row[key], str) or not row[key].strip()
                                   for key in CONTRACT_MATRIX_ROW_KEYS):
                        raise DeliveryError("each contract_matrix row requires 7 non-empty string fields")
                    if row["id"] in seen_matrix_ids:
                        raise DeliveryError(f"duplicate contract_matrix row id: {row['id']}")
                    seen_matrix_ids.add(row["id"])
                    normalized_matrix.append({key: row[key] for key in CONTRACT_MATRIX_ROW_KEYS})
                if len(prompt_json_text(normalized_matrix).encode("utf-8")) > CONTRACT_MATRIX_MAX_BYTES:
                    raise DeliveryError("contract_matrix exceeds its byte size cap")
                response["contract_matrix"] = normalized_matrix
                matrix_ids = seen_matrix_ids | state_matrix_ids

            def validate_matrix_rows(raw, label):
                if raw is None:
                    return []
                if not isinstance(raw, list) or any(not isinstance(item, str) or not item for item in raw):
                    raise DeliveryError(f"{label} must be an array of non-empty row ID strings")
                if not set(raw) <= matrix_ids:
                    raise DeliveryError(f"{label} references unknown contract_matrix IDs")
                return list(dict.fromkeys(raw))

            top_matrix_rows = validate_matrix_rows(response.get("matrix_rows"), "matrix_rows")
            if "matrix_rows" in response:
                response["matrix_rows"] = top_matrix_rows

            def validate_stage_item(item):
                if not isinstance(item, dict):
                    raise DeliveryError("each parallel stage must be an object")
                if not isinstance(item.get("checkpoint"), str) or not item["checkpoint"].strip() \
                        or not isinstance(item.get("instruction"), str) or not item["instruction"].strip():
                    raise DeliveryError("each parallel stage needs non-empty checkpoint and instruction")
                if not isinstance(item.get("checks"), list) or not item["checks"] \
                        or not isinstance(item.get("artifacts"), list) \
                        or not all(isinstance(value, str) for value in item["checks"] + item["artifacts"]):
                    raise DeliveryError("each parallel stage needs a non-empty checks list and an artifacts list")
                if len(set(item["checks"])) != len(item["checks"]) or not set(item["checks"]) <= check_ids \
                        or not set(item["artifacts"]) <= artifacts:
                    raise DeliveryError("stage checks/artifacts must be unique declared definition-of-done IDs")
                return {"checkpoint": item["checkpoint"], "instruction": item["instruction"],
                        "checks": list(item["checks"]), "artifacts": list(item["artifacts"]),
                        "required_changes": validate_manifest(item.get("required_changes")),
                        "writes": item.get("writes"),
                        "matrix_rows": validate_matrix_rows(item.get("matrix_rows"), "stage matrix_rows")}

            if "stages" in response:
                raw_stages = response["stages"]
                if not isinstance(raw_stages, list) or not raw_stages:
                    raise DeliveryError("execute response needs a non-empty stages list")
                max_parallel = self.contract.get("max_parallel_executors", 1)
                if type(max_parallel) is not int or max_parallel not in (1, 2, 3):
                    max_parallel = 1
                if len(raw_stages) > max_parallel:
                    raise DeliveryError(f"parallel stages exceed max_parallel_executors: {len(raw_stages)} > {max_parallel}")
                stages = [validate_stage_item(item) for item in raw_stages]
                multi_stage = len(stages) > 1
                for stage in stages:
                    stage["writes"] = validate_writes(stage["writes"], require_nonempty=multi_stage)
                if len({stage["checkpoint"] for stage in stages}) != len(stages):
                    raise DeliveryError("parallel stage checkpoint names must be unique")
                if not isinstance(response.get("final"), bool):
                    raise DeliveryError("execute response needs final, a non-empty checks list and an artifacts list")
                wave_checks = []
                wave_artifacts = []
                for stage in stages:
                    for value in stage["checks"]:
                        if value not in wave_checks:
                            wave_checks.append(value)
                    for value in stage["artifacts"]:
                        if value not in wave_artifacts:
                            wave_artifacts.append(value)
                if response["final"] and (set(wave_checks) != check_ids or set(wave_artifacts) != artifacts):
                    raise DeliveryError("a final stage must select every definition-of-done check and artifact")
                if multi_stage:
                    for first_index, first_stage in enumerate(stages):
                        for second_stage in stages[first_index + 1:]:
                            for first_write in first_stage["writes"]:
                                for second_write in second_stage["writes"]:
                                    if writes_overlap(first_write, second_write):
                                        raise DeliveryError(
                                            f"parallel stage writes overlap: {first_write} and {second_write}")
                            for item in first_stage["required_changes"]:
                                if allowed(item["path"], second_stage["writes"]):
                                    raise DeliveryError(
                                        f"parallel stage writes overlap: required_changes path {item['path']} "
                                                f"is inside the other stage writes")
                            for item in second_stage["required_changes"]:
                                if allowed(item["path"], first_stage["writes"]):
                                    raise DeliveryError(
                                        f"parallel stage writes overlap: required_changes path {item['path']} "
                                                f"is inside the other stage writes")
                    for stage in stages:
                        for item in stage["required_changes"]:
                            if not allowed(item["path"], stage["writes"]):
                                raise DeliveryError(
                                    f"required_changes path is outside its parallel stage writes: {item['path']}")
                combined_manifest = [item for stage in stages for item in stage["required_changes"]]
                response["stages"] = stages
                response["checkpoint"] = stages[0]["checkpoint"]
                response["instruction"] = stages[0]["instruction"] if len(stages) == 1 else \
                    "\n\n".join(stage["instruction"] for stage in stages)
                response["final"] = response["final"]
                response["checks"] = wave_checks
                response["artifacts"] = wave_artifacts
                response["required_changes"] = combined_manifest
                self.state["planned_required_changes"] = combined_manifest
            else:
                if not isinstance(response.get("checkpoint"), str) or not response["checkpoint"].strip() \
                        or not isinstance(response.get("instruction"), str) or not response["instruction"].strip():
                    raise DeliveryError("execute response needs non-empty checkpoint and instruction")
                if not isinstance(response.get("final"), bool) \
                        or not isinstance(response.get("checks"), list) or not response["checks"] \
                        or not isinstance(response.get("artifacts"), list):
                    raise DeliveryError("execute response needs final, a non-empty checks list and an artifacts list")
                if not all(isinstance(item, str) for item in response["checks"] + response["artifacts"]):
                    raise DeliveryError("stage checks/artifacts must contain strings")
                if len(set(response["checks"])) != len(response["checks"]) or not set(response["checks"]) <= check_ids \
                        or not set(response["artifacts"]) <= artifacts:
                    raise DeliveryError("stage checks/artifacts must be unique declared definition-of-done IDs")
                if response["final"] and (set(response["checks"]) != check_ids or set(response["artifacts"]) != artifacts):
                    raise DeliveryError("a final stage must select every definition-of-done check and artifact")
                supplied = response.get("required_changes")
                manifest = validate_manifest(supplied)
                if supplied is not None:
                    response["required_changes"] = manifest
                self.state["planned_required_changes"] = manifest
                writes = validate_writes(response.get("writes"), require_nonempty=False) if "writes" in response else None
                response["stages"] = [{"checkpoint": response["checkpoint"], "instruction": response["instruction"],
                                        "checks": list(response["checks"]), "artifacts": list(response["artifacts"]),
                                        "required_changes": manifest, "writes": writes,
                                        "matrix_rows": list(top_matrix_rows)}]
        if action == "reject" and (not isinstance(response.get("correction"), str) or not response["correction"].strip()):
            raise DeliveryError("reject response needs a precise non-empty correction")
        if action == "fail" and (not isinstance(response.get("reason"), str) or not response["reason"].strip()):
            raise DeliveryError("fail response needs a non-empty reason")
        if action == "accept" and not isinstance(response.get("done"), bool):
            raise DeliveryError("accept response needs boolean done")
        if action == "needs_authorization" \
                and (not isinstance(response.get("required_action"), str) or not response["required_action"].strip()):
            raise DeliveryError("needs_authorization response needs the exact required_action")

    def guard_controller_interruptions(self):
        for intent in self.state.setdefault("controller_intents", []):
            if self.retry_allowed(intent["directory"]):
                continue
            if not os.path.isfile(os.path.join(self.state_dir, intent["directory"], "process.json")):
                raise DeliveryError("a previous controller exit status is unknown after interruption; "
                                    "owner reconciliation is required and no new external call will be made")
        turns = os.path.join(self.state_dir, "turns")
        if not os.path.exists(turns):
            return
        with os.scandir(turns) as entries:
            for entry in entries:
                if entry.name.startswith("controller-") and entry.is_dir(follow_symlinks=False) \
                        and os.path.lexists(os.path.join(entry.path, "started")) \
                        and not self.retry_allowed(entry.path) \
                        and not os.path.isfile(os.path.join(entry.path, "process.json")):
                    raise DeliveryError("a previous controller exit status is unknown after interruption; "
                                        "owner reconciliation is required and no new external call will be made")

    def _controller_adapter_parse(self, directory, stdout_bytes):
        controller = self.contract["controller"]
        cli = role_cli(controller, "controller")
        if cli == "kimi":
            session_id, response = parse_kimi_bytes(stdout_bytes)
            identity, usage = verify_kimi_session(session_id, controller)
            identity = dict(identity)
            identity["thread_id"] = session_id
            identity["adapter"] = "kimi"
            return session_id, response, identity, usage
        if cli == "pi":
            session_id, final_text, usage, meta = parse_pi_bytes(stdout_bytes)
            if meta["is_error"] or not meta["completed"]:
                raise DeliveryError("Pi controller stream needs one successful terminal turn")
            response = parse_json_document(final_text, "controller")
            identity = verify_pi_session(session_id, controller,
                                         os.path.join(self.state_dir, "pi-sessions", "controller"), self.repository)
            return session_id, response, identity, usage
        message_path = os.path.join(directory, "last-message.txt")
        message_bytes = b""
        if os.path.isfile(message_path):
            with open(message_path, "rb") as stream:
                message_bytes = stream.read()
        session_id, codex_response = parse_codex_bytes(stdout_bytes, message_bytes)
        if codex_response["is_error"] or not codex_response["completed"]:
            raise DeliveryError("Codex controller stream needs one successful terminal turn")
        response = parse_json_document(codex_response["result"], "controller")
        identity = dict(verify_codex_rollout(session_id, controller, self.repository))
        identity["adapter"] = "codex"
        return session_id, response, identity, codex_response.get("usage")

    def controller_turn(self, phase, evidence=None, evidence_sha256=None):
        self.guard_controller_interruptions()
        number = self.state["controller_turns"] + 1
        directory = os.path.join(self.state_dir, "turns", f"controller-{number:04d}")
        os.makedirs(directory, mode=0o700, exist_ok=True)
        binding = self.controller_binding(phase, evidence_sha256)
        atomic_json(os.path.join(directory, "request.json"), binding)
        controller = self.contract["controller"]
        fresh_acceptance = phase == "evaluate" and controller.get("controller_acceptance_mode", "resume") == "fresh"
        if fresh_acceptance:
            self.state["controller_session_id"] = None
        resumed = bool(self.state["controller_session_id"]) and not fresh_acceptance
        details = {"phase": phase, "checkpoint": self.state["current_checkpoint"],
                   "checkpoints": [{key: copy.deepcopy(item.get(key)) for key in
                                    ("number", "name", "final", "checks", "artifacts", "attempts")}
                                   for item in self.state["checkpoints"]]}
        if int(self.policy("verdict_format")) == 2:
            details["review_policy"] = self.policy("review_policy")
            details["contract_matrix"] = copy.deepcopy(self.state.get("contract_matrix") or [])
        lessons = list(self.state.get("lessons_snapshot") or []) if phase == "plan" else []
        if lessons:
            details["lessons"] = lessons
            merged_ids = list(dict.fromkeys(
                list(self.state.get("lessons_injected", [])) + [item["id"] for item in lessons]))
            self.state["lessons_injected"] = merged_ids
        if evidence is not None:
            details["evidence"] = {"path": self.state["current_evidence"], "sha256": evidence_sha256}
        if fresh_acceptance:
            prompt = render(self.template("controller-acceptance.md"), {
                "contract": prompt_json_text(self.role_contract("controller")), "state_dir": self.state_dir,
                "phase": phase, "context": prompt_json_text(details)})
        elif resumed and phase != "plan":
            prompt = render(self.template("controller-resume.md"), {
                "contract_sha256": self.contract_sha256, "state_dir": self.state_dir,
                "phase": phase, "context": prompt_json_text(details)})
        else:
            prompt = render(self.template("controller.md"), {
                "contract": prompt_json_text(self.role_contract("controller")), "state_dir": self.state_dir,
                "phase": phase, "context": prompt_json_text(details)})
        prompt = redact_text(prompt)
        prompt_path = os.path.join(directory, "prompt.txt")
        secure_write(prompt_path, prompt)
        cli = role_cli(controller, "controller")
        adapter_label = {"kimi": "Kimi", "codex": "Codex", "pi": "Pi"}[cli]
        stdin_text = None
        aux_path = None
        pi_session_id = None
        if cli == "kimi":
            ensure_kimi_thinking_effort(controller["home"], controller["effort"])
            command = list(controller["command"])
            if self.state["controller_session_id"]:
                command += ["-S", self.state["controller_session_id"]]
            else:
                profile_path = os.path.join(self.state_dir, "controller-agent.md")
                secure_write(profile_path, "---\nname: supervised-delivery-read-only\n"
                             "description: Read-only evidence controller\ntools:\n  - Read\n  - Grep\n  - Glob\n"
                             "disallowedTools:\n  - Shell\n  - Write\n  - Edit\n  - MultiEdit\n  - Agent\n"
                             "  - MCP\n  - WebSearch\n  - FetchURL\n---\nRead only the supplied evidence and repository.\n")
                command += ["--agent-file", profile_path]
            command += ["-p", prompt_argument(prompt, prompt_path, "Kimi controller"),
                        "--output-format", "stream-json", "--add-dir", self.state_dir,
                        "--model", controller.get("model_alias", controller["model"])]
        elif cli == "pi":
            pi_session_dir = os.path.join(self.state_dir, "pi-sessions", "controller")
            os.makedirs(pi_session_dir, mode=0o700, exist_ok=True)
            pi_session_id = str(uuid.uuid4()) if fresh_acceptance else (self.state["controller_session_id"] or str(uuid.uuid4()))
            self.state["controller_session_id"] = pi_session_id
            command = list(controller["command"]) + _pi_common_flags(controller) + [
                "--tools", "read,grep,find,ls", "--no-mcp", "--session-dir", pi_session_dir,
                "--session-id", pi_session_id, "--", prompt_argument(prompt, prompt_path, "controller")]
        else:
            aux_path = os.path.join(directory, "last-message.fifo")
            stdin_text = prompt
            command = list(controller["command"])
            if resumed:
                command += ["resume", self.state["controller_session_id"]]
            command += ["--model", controller["model"], "-c", f'model_reasoning_effort="{controller["effort"]}"',
                        "-c", f'model_provider="{controller["provider"]}"',
                        "-c", 'cli_auth_credentials_store="auto"',
                        "-c", 'sandbox_workspace_write.network_access=false', "--ignore-user-config", "--ignore-rules",
                        "--strict-config"]
            if resumed:
                command += ["-c", 'sandbox_mode="read-only"']
            else:
                command += ["--sandbox", "read-only", "-C", self.repository, "--color", "never"]
            command += ["--json", "--output-last-message", aux_path, "-"]
        intent = self.admit_call("controller", "", directory, command, binding)
        self.state.setdefault("controller_intents", []).append(
            {"number": number, "intent_id": intent["intent_id"],
             "directory": relative_path(directory, self.state_dir), "binding": binding})
        self.state["status"] = "running"
        self.save()
        before = self.snapshot_for(self.repository)
        self.begin_read_only("controller", before)

        def mark_started():
            intent["status"] = "started"
            self.save()

        controller_timeout = min(controller.get("timeout_seconds", 3600), self.remaining_seconds())
        result = run_process(command, self.repository, os.path.join(directory, "stdout.jsonl"),
                             os.path.join(directory, "stderr.log"), controller_timeout, stdin_text=stdin_text,
                             lock_fd=self.repository_lock.stream.fileno(), aux_path=aux_path, on_start=mark_started,
                             start_marker=os.path.join(directory, "started"),
                             home=None if cli == "pi" else controller["home"])
        result.update({"argv": command, "cwd": self.repository, "stdout": relative_path(directory, self.state_dir) + "/stdout.jsonl",
                       "stderr": relative_path(directory, self.state_dir) + "/stderr.log"})
        if cli == "codex":
            message = redact_malformed_text(result.pop("aux_output", b"").decode("utf-8", errors="replace"))
            last_message_path = os.path.join(directory, "last-message.txt")
            secure_write(last_message_path, message)
            result["last_message"] = relative_path(last_message_path, self.state_dir)
            result["last_message_sha256"] = hashlib.sha256(message.encode("utf-8")).hexdigest()
        result["stdout_sha256"] = sha256_file(os.path.join(directory, "stdout.jsonl"))
        result["stderr_sha256"] = sha256_file(os.path.join(directory, "stderr.log"))
        atomic_json(os.path.join(directory, "process.json"), result)
        self.guard_unchanged(before, "controller")
        self.end_read_only()
        if result["exit_code"] == 127:
            raise DeliveryError(f"{adapter_label} controller CLI could not start; see {directory}")
        if result["exit_code"] != 0:
            with open(os.path.join(directory, "stderr.log"), "rb") as stream:
                diagnostic = stream.read(4096).decode("utf-8", "replace").strip().splitlines()
            detail = redact_text(diagnostic[0]) if diagnostic else f"see {directory}/stderr.log"
            raise DeliveryError(f"{adapter_label} controller CLI failed with exit {result['exit_code']}: {detail}")
        try:
            with open(os.path.join(directory, "stdout.jsonl"), "rb") as stream:
                stdout_bytes = stream.read()
            if hashlib.sha256(stdout_bytes).hexdigest() != result["stdout_sha256"]:
                raise DeliveryError(f"{adapter_label} stdout changed after its process record; the decision is discarded")
            if cli == "codex" and sha256_file(os.path.join(directory, "last-message.txt")) != result.get("last_message_sha256"):
                raise DeliveryError("Codex controller last-message changed after its process record; the decision is discarded")
            session_id, response, identity, usage = self._controller_adapter_parse(directory, stdout_bytes)
            result["controller_identity"] = identity
            result["usage"] = usage
            if cli == "kimi":
                result["delegation_metrics"] = {"model_calls": 1, "tool_calls": 0,
                                                 "duration_seconds": result["duration_seconds"], "reconciliation": "matches"}
            elif cli == "codex":
                result["delegation_metrics"] = codex_delegation_metrics(
                    identity.get("path"), os.path.join(directory, "stdout.jsonl"), usage, result["duration_seconds"])
            else:
                result["delegation_metrics"] = {"model_calls": None, "tool_calls": None,
                                                 "duration_seconds": result["duration_seconds"], "reconciliation": "unavailable"}
            atomic_json(os.path.join(directory, "process.json"), result)
            self.complete_intent(intent, result)
        except DeliveryError as exc:
            if result["timed_out"]:
                raise DeliveryError(f"{adapter_label} controller timed out without a resumable response; see {directory}") from exc
            raise
        response = redact_value(response)
        if self.state["controller_session_id"] and session_id != self.state["controller_session_id"]:
            raise DeliveryError(f"{adapter_label} resumed a different controller session")
        self.record_controller_session(session_id)
        if result["exit_code"] != 0:
            raise DeliveryError(f"{adapter_label} controller CLI failed with exit {result['exit_code']}; see {directory}")
        self.validate_controller_response(response, phase)
        if self.controller_binding(phase) != binding:
            raise DeliveryError("controller input evidence changed during the turn; its decision was not saved")
        atomic_json(os.path.join(directory, "decision.json"), {"session_id": session_id, "response": response})
        self.state["pending_controller_decision"] = {"binding": binding, "response": response}
        self.event("controller_decision", phase=phase, action=response["action"], log=relative_path(directory, self.state_dir))
        self.save()
        return response

    def record_controller_session(self, session_id):
        self.state["controller_session_id"] = session_id
        sessions = self.state.setdefault("controller_session_ids", [])
        if session_id not in sessions:
            sessions.append(session_id)

    def controller_binding(self, phase, evidence_sha256=None):
        active = self.state["active_attempt"]
        evidence_path = os.path.join(self.state_dir, self.state["current_evidence"]) \
            if phase == "evaluate" else None
        return {"phase": phase, "checkpoint": self.state["current_checkpoint"],
                "attempt": active["number"] if active else None,
                "evidence": self.state.get("current_evidence") if phase == "evaluate" else None,
                "evidence_sha256": (evidence_sha256 or sha256_file(evidence_path)) if evidence_path else None}

    def verified_saved_controller_decision(self, directory, phase):
        saved_decision = load_json(os.path.join(directory, "decision.json"))
        session_id = saved_decision.get("session_id") if isinstance(saved_decision, dict) else None
        response = saved_decision.get("response") if isinstance(saved_decision, dict) else None
        controller_cli = role_cli(self.contract["controller"], "controller")
        valid_session = valid_id(session_id, "kimi") if controller_cli == "kimi" else valid_id(session_id, "codex")
        if not valid_session or not isinstance(response, dict):
            raise DeliveryError("saved controller decision needs a session ID and JSON object response")
        process = load_json(os.path.join(directory, "process.json"))
        stdout_path = os.path.join(directory, "stdout.jsonl")
        with open(stdout_path, "rb") as stream:
            stdout_bytes = stream.read()
        if process.get("exit_code") != 0 or not isinstance(process.get("stdout_sha256"), str) \
                or not isinstance(process.get("stderr_sha256"), str) \
                or hashlib.sha256(stdout_bytes).hexdigest() != process["stdout_sha256"] \
                or sha256_file(os.path.join(directory, "stderr.log")) != process["stderr_sha256"]:
            raise DeliveryError("saved controller process or logs are invalid for its decision")
        recorded_session, recorded_response, identity, usage = self._controller_adapter_parse(directory, stdout_bytes)
        recorded_response = redact_value(recorded_response)
        self.validate_controller_response(recorded_response, phase)
        if recorded_session != session_id or recorded_response != response:
            raise DeliveryError("saved controller decision does not match its hashed process output")
        if process.get("controller_identity", {}).get("identity_sha256") != identity["identity_sha256"] \
                or process.get("usage") != usage:
            raise DeliveryError("saved controller identity or usage changed after its decision")
        return session_id, response

    def controller_decision(self, phase, evidence=None, evidence_sha256=None):
        binding = self.controller_binding(phase, evidence_sha256)
        pending = self.state.get("pending_controller_decision")
        if pending is None:
            intent = next((item for item in reversed(self.state.setdefault("controller_intents", []))
                           if item.get("binding") == binding and not self.retry_allowed(item["directory"])), None)
            if intent is not None:
                directory = os.path.join(self.state_dir, intent["directory"])
                request_path = os.path.join(directory, "request.json")
                if os.path.isfile(request_path) and load_json(request_path) != binding:
                    raise DeliveryError("saved controller request does not match its pre-start intent")
                decision_path = os.path.join(directory, "decision.json")
                if os.path.isfile(decision_path):
                    session_id, response = self.verified_saved_controller_decision(directory, phase)
                else:
                    process_path = os.path.join(directory, "process.json")
                    stdout_path = os.path.join(directory, "stdout.jsonl")
                    if os.path.isfile(process_path):
                        process = load_json(process_path)
                        with open(stdout_path, "rb") as stream:
                            stdout_bytes = stream.read()
                        if process.get("exit_code") != 0:
                            raise DeliveryError("saved controller process failed without a decision; inspect its logs")
                        if not isinstance(process.get("stdout_sha256"), str) \
                                or not isinstance(process.get("stderr_sha256"), str) \
                                or hashlib.sha256(stdout_bytes).hexdigest() != process["stdout_sha256"] \
                                or sha256_file(os.path.join(directory, "stderr.log")) != process["stderr_sha256"]:
                            raise DeliveryError("saved controller output changed after interruption; its decision is not recovered")
                    else:
                        raise DeliveryError("controller exit status is unknown after interruption; "
                                            "owner reconciliation is required and the external call will not be repeated")
                    session_id, response, identity, usage = self._controller_adapter_parse(directory, stdout_bytes)
                    if "controller_identity" not in process and "usage" not in process:
                        process["controller_identity"] = identity
                        process["usage"] = usage
                        atomic_json(process_path, process)
                        durable_intent = self.intent_for(directory)
                        if durable_intent is None:
                            raise DeliveryError("saved controller process has no durable intent")
                        self.complete_intent(durable_intent, process, save=False)
                    elif process.get("controller_identity", {}).get("identity_sha256") != identity["identity_sha256"] \
                            or process.get("usage") != usage:
                        raise DeliveryError("saved controller identity or usage changed during recovery")
                    response = redact_value(response)
                    self.validate_controller_response(response, phase)
                    atomic_json(decision_path, {"session_id": session_id, "response": response})
                if self.state["controller_session_id"] and session_id != self.state["controller_session_id"]:
                    raise DeliveryError("saved controller decision belongs to a different session")
                self.record_controller_session(session_id)
                self.state["pending_controller_decision"] = {"binding": binding, "response": response}
                self.save()
                return response
            return self.controller_turn(phase, evidence, evidence_sha256)
        if pending.get("binding") != binding or not isinstance(pending.get("response"), dict):
            raise DeliveryError("saved controller decision does not match the current checkpoint and evidence")
        directory = os.path.join(self.state_dir, "turns", f"controller-{self.state['controller_turns']:04d}")
        request_path = os.path.join(directory, "request.json")
        if os.path.isfile(request_path) and load_json(request_path) != binding:
            raise DeliveryError("pending controller decision does not match its saved request")
        session_id, response = self.verified_saved_controller_decision(directory, phase)
        if response != pending["response"] or session_id != self.state["controller_session_id"]:
            raise DeliveryError("pending controller decision does not match its hashed process output")
        return response

    def _executor_adapter_outcome(self, directory, result, expected_session=None, session_dir=None,
                                  update_state_session=True, cwd=None):
        if cwd is None:
            cwd = self.repository
        executor = self.contract["executor"]
        cli = role_cli(executor, "executor")
        label = {"kimi": "Kimi", "codex": "Codex", "pi": "Pi"}[cli]
        if result.get("timed_out"):
            return f"{label} executor timed out; evidence covers the actual partial workspace"
        with open(os.path.join(directory, "stdout.json"), "rb") as stream:
            stdout_bytes = stream.read()
        if hashlib.sha256(stdout_bytes).hexdigest() != result["stdout_sha256"]:
            raise DeliveryError("executor stdout changed before its result was interpreted")
        if cli == "codex":
            try:
                with open(os.path.join(directory, "last-message.txt"), "rb") as stream:
                    message_bytes = stream.read()
            except OSError as exc:
                raise DeliveryError("Codex last-message file is unreadable") from exc
            if hashlib.sha256(message_bytes).hexdigest() != result.get("last_message_sha256"):
                raise DeliveryError("Codex last-message changed after its process record; refusing to recover it")
            session_id, response = parse_codex_bytes(stdout_bytes, message_bytes)
            if expected_session and session_id != expected_session:
                raise DeliveryError("Codex resumed a different executor thread")
            if update_state_session:
                self.state["executor_session_id"] = session_id
            result["executor_response"] = redact_value(response)
            result["usage"] = response.get("usage")
            result["rollout_identity"] = verify_codex_rollout(session_id, executor, cwd)
            result["executor_session_id"] = session_id
            result["delegation_metrics"] = codex_delegation_metrics(
                result["rollout_identity"].get("path"), os.path.join(directory, "stdout.json"),
                response.get("usage"), result["duration_seconds"])
            failure = None
            if result["exit_code"] != 0:
                failure = f"Codex CLI exited {result['exit_code']}"
            if response["is_error"]:
                failure = (failure + "; " if failure else "") + "Codex stream contains turn.failed/error"
            if failure is None and not response["completed"]:
                failure = "Codex stream needs exactly one turn.completed event"
            if failure is None and result["rollout_identity"]["status"] != "verified":
                failure = "Codex rollout identity could not be verified"
            return failure
        if cli == "kimi":
            session_id, text = parse_kimi_stream(stdout_bytes, expect_json=False)
            if expected_session and session_id != expected_session:
                raise DeliveryError("Kimi resumed a different executor session")
            if update_state_session:
                self.state["executor_session_id"] = session_id
            last_message_path = os.path.join(directory, "last-message.txt")
            secure_write(last_message_path, redact_text(text))
            result["last_message"] = relative_path(last_message_path, self.state_dir)
            result["last_message_sha256"] = sha256_file(last_message_path)
            result["executor_response"] = {"result": redact_text(text), "completed": True, "is_error": False}
            identity, usage = verify_kimi_session(session_id, executor)
            identity = dict(identity)
            identity["thread_id"] = session_id
            identity["adapter"] = "kimi"
            result["rollout_identity"] = identity
            result["usage"] = usage
            result["executor_session_id"] = session_id
            result["delegation_metrics"] = {"model_calls": None, "tool_calls": None,
                                             "duration_seconds": result.get("duration_seconds"),
                                             "reconciliation": "unavailable"}
            if result["exit_code"] != 0:
                return f"Kimi CLI exited {result['exit_code']}"
            if identity.get("status") != "verified":
                return "Kimi session identity could not be verified"
            return None
        session_id, final_text, usage, meta = parse_pi_bytes(stdout_bytes)
        if expected_session and session_id != expected_session:
            raise DeliveryError("Pi resumed a different executor session")
        if update_state_session:
            self.state["executor_session_id"] = session_id
        last_message_path = os.path.join(directory, "last-message.txt")
        secure_write(last_message_path, redact_text(final_text))
        result["last_message"] = relative_path(last_message_path, self.state_dir)
        result["last_message_sha256"] = sha256_file(last_message_path)
        result["executor_response"] = {"result": redact_text(final_text), "is_error": meta["is_error"],
                                        "completed": meta["completed"], "usage": usage}
        identity = verify_pi_session(session_id, executor,
                                     session_dir or os.path.join(self.state_dir, "pi-sessions", "executor"),
                                     cwd)
        result["rollout_identity"] = identity
        result["usage"] = usage
        result["executor_session_id"] = session_id
        result["delegation_metrics"] = {"model_calls": None, "tool_calls": None,
                                         "duration_seconds": result.get("duration_seconds"),
                                         "reconciliation": "unavailable"}
        failure = None
        if result["exit_code"] != 0:
            failure = f"Pi CLI exited {result['exit_code']}"
        if meta["is_error"]:
            failure = (failure + "; " if failure else "") + "Pi stream ended with an error"
        if failure is None and not meta["completed"]:
            failure = "Pi stream needs one agent_settled event"
        if failure is None and identity.get("status") != "verified":
            failure = "Pi session identity could not be verified"
        return failure

    def executor_turn(self, checkpoint, instruction, correction):
        attempt_number = len(checkpoint["attempts"]) + 1
        attempt_dir = os.path.join("checkpoints", f"{checkpoint['number']:04d}", f"attempt-{attempt_number:02d}")
        directory = os.path.join(self.state_dir, attempt_dir, f"executor-turn-{self.state['executor_turns'] + 1:04d}")
        os.makedirs(directory, mode=0o700, exist_ok=True)
        manifest = checkpoint.get("required_changes")
        if manifest is None:
            manifest = self.state.pop("planned_required_changes", [])
            checkpoint["required_changes"] = manifest
        atomic_json(os.path.join(self.state_dir, attempt_dir, "required-changes.json"), manifest)
        self.state["active_attempt"] = {
            "number": attempt_number, "directory": attempt_dir, "required_changes": manifest,
            "required_change_results": None, "required_change_failures": [],
            "executor_log": relative_path(directory, self.state_dir),
            "executor_stdout_sha256": None, "executor_stderr_sha256": None, "executor_process": None,
            "executor_failure": "executor turn did not return", "checks": [], "artifacts": [], "reviews": [],
            "evidence_revision": 0, "evidence": None, "evidence_sha256": None, "evidence_tree_sha256": None,
            "apply_backups": {}, "retained_backups": {}, "directory_intents": {}, "check_rounds": 1,
            "accepted_records": None,
        }
        prompt = render(self.template("executor.md"), {
            "contract": prompt_json_text(self.role_contract("executor")), "checkpoint": checkpoint["name"],
            "instruction": instruction, "correction": correction or "None.",
            "executor_context": self.executor_context_text(checkpoint=checkpoint),
            "required_changes": prompt_json_text(manifest or []), "stage_name": checkpoint["name"],
            "role_label": "isolated workspace executor"})
        prompt = redact_text(prompt)
        prompt_path = os.path.join(directory, "prompt.txt")
        secure_write(prompt_path, prompt)
        executor = self.contract["executor"]
        cli = role_cli(executor, "executor")
        binding = {"checkpoint": checkpoint["number"], "attempt": attempt_number,
                   "prompt_sha256": hashlib.sha256(prompt.encode("utf-8")).hexdigest()}
        stdin_text = None
        output_path = None
        if cli == "codex":
            command = list(executor["command"])
            resumed = self.state["executor_started"]
            if resumed:
                if not self.state["executor_session_id"]:
                    raise DeliveryError("cannot resume Codex before its assigned thread ID was persisted")
                command += ["resume", self.state["executor_session_id"]]
            command += ["--model", executor["model"], "-c", f'model_reasoning_effort="{executor["effort"]}"',
                        "-c", f'model_provider="{executor["provider"]}"',
                        "-c", 'cli_auth_credentials_store="auto"',
                        "-c", 'sandbox_workspace_write.network_access=false', "--ignore-user-config", "--ignore-rules",
                        "--strict-config"]
            if resumed:
                command += ["-c", 'sandbox_mode="workspace-write"']
            else:
                command += ["--sandbox", "workspace-write", "-C", self.repository, "--color", "never"]
            output_path = os.path.join(directory, "last-message.fifo")
            command += ["--json", "--output-last-message", output_path, "-"]
            stdin_text = prompt
        elif cli == "kimi":
            ensure_kimi_thinking_effort(executor["home"], executor["effort"])
            command = list(executor["command"])
            if self.state["executor_started"]:
                if not self.state["executor_session_id"]:
                    raise DeliveryError("cannot resume Kimi before its assigned session ID was persisted")
                command += ["-S", self.state["executor_session_id"]]
            else:
                profile_path = os.path.join(self.state_dir, "executor-0-agent.md")
                secure_write(profile_path, "---\nname: supervised-delivery-executor\n"
                             "description: Isolated workspace executor\ntools:\n  - Read\n  - Grep\n  - Glob\n"
                             "  - Edit\n  - Write\n  - Bash\n---\nWork only in the isolated workspace.\n")
                command += ["--agent-file", profile_path]
            command += ["-p", prompt_argument(prompt, prompt_path, "executor"),
                        "--output-format", "stream-json",
                        "--model", executor.get("model_alias", executor["model"]), "--yolo"]
        else:
            pi_session_dir = os.path.join(self.state_dir, "pi-sessions", "executor")
            os.makedirs(pi_session_dir, mode=0o700, exist_ok=True)
            pi_session_id = self.state["executor_session_id"] or str(uuid.uuid4())
            self.state["executor_session_id"] = pi_session_id
            command = list(executor["command"]) + _pi_common_flags(executor) + [
                "--tools", "read,bash,edit,write,grep,find,ls", "--no-mcp", "--session-dir", pi_session_dir,
                "--session-id", pi_session_id, "--", prompt_argument(prompt, prompt_path, "executor")]
        intent = self.admit_call("executor", "", directory, command, binding)
        self.state["status"] = "running"
        self.save()

        def mark_started():
            self.state["executor_started"] = True
            intent["status"] = "started"
            self.save()

        executor_timeout = min(executor.get("timeout_seconds", 3600), self.remaining_seconds())
        with FileLock(os.path.join(self.state_dir, "executor.lock")):
            result = run_process(command, self.repository, os.path.join(directory, "stdout.json"),
                                 os.path.join(directory, "stderr.log"), executor_timeout, stdin_text=stdin_text,
                                 lock_fd=self.repository_lock.stream.fileno(), aux_path=output_path, on_start=mark_started,
                                 start_marker=os.path.join(directory, "started"),
                                 home=None if cli == "pi" else executor["home"])
        if cli == "codex":
            message = redact_malformed_text(result.pop("aux_output").decode("utf-8", errors="replace"))
            last_message = os.path.join(directory, "last-message.txt")
            secure_write(last_message, message)
            result.update({"argv": command, "cwd": self.repository, "stdout": relative_path(directory, self.state_dir) + "/stdout.json",
                           "stderr": relative_path(directory, self.state_dir) + "/stderr.log",
                           "last_message": relative_path(last_message, self.state_dir)})
            result["stdout_sha256"] = sha256_file(os.path.join(directory, "stdout.json"))
            result["stderr_sha256"] = sha256_file(os.path.join(directory, "stderr.log"))
            result["last_message_sha256"] = hashlib.sha256(message.encode("utf-8")).hexdigest()
        else:
            result.update({"argv": command, "cwd": self.repository, "stdout": relative_path(directory, self.state_dir) + "/stdout.json",
                           "stderr": relative_path(directory, self.state_dir) + "/stderr.log"})
            result["stdout_sha256"] = sha256_file(os.path.join(directory, "stdout.json"))
            result["stderr_sha256"] = sha256_file(os.path.join(directory, "stderr.log"))
        atomic_json(os.path.join(directory, "process.json"), result)
        self.complete_executor_turn(checkpoint, directory, result)

    def complete_executor_turn(self, checkpoint, directory, result):
        expected_stdout = relative_path(directory, self.state_dir) + "/stdout.json"
        expected_stderr = relative_path(directory, self.state_dir) + "/stderr.log"
        if result.get("cwd") != self.repository or result.get("stdout") != expected_stdout \
                or result.get("stderr") != expected_stderr or not isinstance(result.get("argv"), list):
            raise DeliveryError("saved executor process does not match the active attempt")
        self.guard_secret_files("executor")
        if not isinstance(result.get("stdout_sha256"), str) or not isinstance(result.get("stderr_sha256"), str) \
                or sha256_file(os.path.join(directory, "stdout.json")) != result["stdout_sha256"] \
                or sha256_file(os.path.join(directory, "stderr.log")) != result["stderr_sha256"]:
            raise DeliveryError("executor output changed after its process record; refusing to recover it")
        _, changes = enforce_allowed(self.repository, self.baseline, self.contract["allowed_writes"], snapshot=self.snapshot_for)
        self.guard_git()
        active = self.state["active_attempt"]
        required_results = evaluate_required_changes(active["required_changes"], self.baseline, self.repository)
        active["required_change_results"] = required_results
        active["required_change_failures"] = [item["path"] + ": " + item["reason"] for item in required_results if not item["pass"]]
        result["required_changes"] = required_results
        result["required_changes_ok"] = not active["required_change_failures"]
        cli = role_cli(self.contract["executor"], "executor")
        adapter_label = {"kimi": "Kimi", "codex": "Codex", "pi": "Pi"}[cli]
        if result["exit_code"] == 127:
            raise DeliveryError(f"{adapter_label} executor CLI could not start; see {directory}")
        failure = self._executor_adapter_outcome(
            directory, result, expected_session=self.state.get("executor_session_id"),
            session_dir=os.path.join(self.state_dir, "pi-sessions", "executor") if cli == "pi" else None,
            update_state_session=True)
        active["executor_stdout_sha256"] = result["stdout_sha256"]
        active["executor_stderr_sha256"] = result["stderr_sha256"]
        active["executor_process"] = copy.deepcopy(result)
        active["executor_failure"] = failure
        atomic_json(os.path.join(directory, "process.json"), result)
        intent = self.intent_for(directory)
        if intent is not None:
            self.complete_intent(intent, result, save=False)
        self.state["phase"] = "checks"
        self.save()
        self.event("executor_turn", checkpoint=checkpoint["number"], attempt=active["number"],
                   exit_code=result["exit_code"], resumed="resume" in result["argv"], changed_paths=changes,
                   required_changes_ok=result["required_changes_ok"])

    def _parallel_scope_failures(self, checkpoint, pre_wave_path):
        if not os.path.isfile(pre_wave_path):
            return ["parallel pre-wave snapshot is missing"]
        before = load_json(pre_wave_path)
        after = self.snapshot_for(self.repository)
        stages = checkpoint.get("stages", [])

        def in_scope(path):
            for stage in stages:
                writes = stage.get("writes") or []
                if allowed(path, writes):
                    return True
                probe = path + "/__parallel_scope_probe__"
                if allowed(probe, writes):
                    return True
                for pattern in writes:
                    literal_parts = []
                    for part in pattern.split("/"):
                        if any(character in part for character in "*?["):
                            break
                        literal_parts.append(part)
                    prefix = "/".join(literal_parts)
                    if prefix == path or prefix.startswith(path + "/"):
                        return True
            return False

        return [f"parallel stage writes scope violation: {path}" for path in changed_paths(before, after)
                if path != "." and not in_scope(path)]

    def _finish_parallel_lane(self, lane, intent, result):
        executor = self.contract["executor"]
        cli = role_cli(executor, "executor")
        label = {"kimi": "Kimi", "codex": "Codex", "pi": "Pi"}[cli]
        directory = os.path.join(self.state_dir, lane["executor_log"])
        already_outcome = isinstance(result.get("executor_response"), dict) and "rollout_identity" in result
        if cli == "codex" and not already_outcome:
            aux_bytes = result.pop("aux_output", None)
            if aux_bytes is not None:
                message = redact_malformed_text(aux_bytes.decode("utf-8", errors="replace"))
                secure_write(os.path.join(directory, "last-message.txt"), message)
                result["last_message"] = relative_path(os.path.join(directory, "last-message.txt"), self.state_dir)
                result["last_message_sha256"] = hashlib.sha256(message.encode("utf-8")).hexdigest()
            elif "last_message_sha256" not in result and os.path.isfile(os.path.join(directory, "last-message.txt")):
                result["last_message"] = relative_path(os.path.join(directory, "last-message.txt"), self.state_dir)
                result["last_message_sha256"] = sha256_file(os.path.join(directory, "last-message.txt"))
        result.update({"argv": lane.get("argv") or result.get("argv"), "cwd": self.repository,
                       "stdout": lane["executor_log"] + "/stdout.json", "stderr": lane["executor_log"] + "/stderr.log"})
        if cli == "codex" and "last_message" not in result:
            result["last_message"] = lane["executor_log"] + "/last-message.txt"
        result["stdout_sha256"] = sha256_file(os.path.join(directory, "stdout.json"))
        result["stderr_sha256"] = sha256_file(os.path.join(directory, "stderr.log"))
        if not already_outcome:
            atomic_json(os.path.join(directory, "process.json"), result)
        if result.get("exit_code") == 127:
            raise DeliveryError(f"{label} executor CLI could not start; see {directory}")
        required_results = evaluate_required_changes(lane.get("required_changes", []), self.baseline, self.repository)
        lane["required_change_results"] = required_results
        lane["required_change_failures"] = [item["path"] + ": " + item["reason"] for item in required_results if not item["pass"]]
        result["required_changes"] = required_results
        result["required_changes_ok"] = not lane["required_change_failures"]
        if already_outcome:
            failure = result.get("executor_failure")
            if failure is None and result.get("exit_code") not in (0, None):
                failure = f"{label} CLI exited {result['exit_code']}"
        else:
            try:
                failure = self._executor_adapter_outcome(
                    directory, result, expected_session=lane.get("session_id"),
                    session_dir=lane.get("session_dir"), update_state_session=False)
            except DeliveryError as exc:
                failure = str(exc)
            result["executor_failure"] = failure
        lane["executor_failure"] = failure
        identity = result.get("rollout_identity") or {}
        lane["rollout_identity"] = copy.deepcopy(identity)
        lane["session_id"] = identity.get("thread_id") or identity.get("session_id") or result.get("executor_session_id") or lane.get("session_id")
        lane["executor_stdout_sha256"] = result["stdout_sha256"]
        lane["executor_stderr_sha256"] = result["stderr_sha256"]
        atomic_json(os.path.join(directory, "process.json"), result)
        lane["executor_process_sha256"] = sha256_file(os.path.join(directory, "process.json"))
        lane["executor_process"] = copy.deepcopy(result)
        lane["status"] = "processed"
        intent_obj = intent if intent is not None else self.intent_for(directory)
        if intent_obj is not None:
            self.complete_intent(intent_obj, result, save=False)
        return lane

    def _aggregate_parallel_attempt(self, checkpoint, lane_records, changes):
        active = self.state["active_attempt"]
        attempt_dir = os.path.join(self.state_dir, active["directory"])
        scope_failures = self._parallel_scope_failures(checkpoint, os.path.join(attempt_dir, "pre-wave-tree.json"))
        combined_results = []
        combined_failures = []
        outcome_failures = []
        for lane in lane_records:
            combined_results.extend(lane.get("required_change_results") or [])
            combined_failures.extend(lane.get("required_change_failures") or [])
            if lane.get("executor_failure"):
                outcome_failures.append(lane["executor_failure"])
        outcome_failures.extend(scope_failures)
        first_lane = lane_records[0] if lane_records else {}
        first_process = first_lane.get("executor_process") or {}
        active["lanes"] = lane_records
        active["executor_log"] = first_lane.get("executor_log")
        active["executor_process"] = copy.deepcopy(first_process) if first_process else None
        active["executor_stdout_sha256"] = first_lane.get("executor_stdout_sha256")
        active["executor_stderr_sha256"] = first_lane.get("executor_stderr_sha256")
        active["required_change_results"] = combined_results
        active["required_change_failures"] = combined_failures
        active["executor_failure"] = "; ".join(outcome_failures) if outcome_failures else None
        lane_sessions = {str(lane.get("lane_index")): lane.get("session_id") for lane in lane_records if lane.get("session_id")}
        if lane_sessions:
            self.state["executor_lane_sessions"] = lane_sessions
            self.state["executor_session_id"] = lane_sessions.get("0") or self.state.get("executor_session_id")
        if any(lane.get("started") or lane.get("executor_process") for lane in lane_records):
            self.state["executor_started"] = True
        self.state["phase"] = "checks"
        self.save()
        self.event("executor_turn", checkpoint=checkpoint["number"], attempt=active["number"],
                   exit_code=first_process.get("exit_code"), parallel=True, lanes=len(lane_records),
                   resumed=any("resume" in (lane.get("argv") or []) for lane in lane_records),
                   changed_paths=changes, required_changes_ok=not combined_failures)

    def _recover_parallel_executor_turn(self, checkpoint):
        active = self.state["active_attempt"]
        lanes = active.get("lanes") or []
        if not lanes:
            raise DeliveryError("parallel executor active attempt has no lane records; owner reconciliation is required")
        self.guard_secret_files("executor")
        _, changes = enforce_allowed(self.repository, self.baseline, self.contract["allowed_writes"], snapshot=self.snapshot_for)
        self.guard_git()
        lane_records = []
        for lane in lanes:
            directory = os.path.join(self.state_dir, lane["executor_log"])
            process_path = os.path.join(directory, "process.json")
            if os.path.isfile(process_path):
                lane_records.append(self._finish_parallel_lane(lane, self.intent_for(directory), load_json(process_path)))
                continue
            intent = self.intent_for(directory)
            if intent is not None and intent.get("status") in ("intended", "started", "reconciliation_required") \
                    and not self.retry_allowed(directory):
                raise DeliveryError(f"executor intent {intent['intent_id']} has an unknown outcome; "
                                    "owner reconciliation is required before any further call")
            required_results = evaluate_required_changes(lane.get("required_changes", []), self.baseline, self.repository)
            lane["required_change_results"] = required_results
            lane["required_change_failures"] = [item["path"] + ": " + item["reason"] for item in required_results if not item["pass"]]
            lane["executor_failure"] = "previous parallel executor lane was interrupted; evidence covers the actual partial workspace"
            lane["rollout_identity"] = lane.get("rollout_identity") or {}
            lane["executor_stdout_sha256"] = optional_sha256_file(os.path.join(directory, "stdout.json"))
            lane["executor_stderr_sha256"] = optional_sha256_file(os.path.join(directory, "stderr.log"))
            lane["executor_process_sha256"] = None
            lane["executor_process"] = None
            lane["status"] = "interrupted"
            lane_records.append(lane)
        self._aggregate_parallel_attempt(checkpoint, lane_records, changes)

    def parallel_executor_turn(self, checkpoint):
        existing_active = self.state.get("active_attempt")
        if existing_active and existing_active.get("parallel"):
            self._recover_parallel_executor_turn(checkpoint)
            return
        stages = checkpoint.get("stages") or []
        max_parallel = self.contract.get("max_parallel_executors", 2)
        if type(max_parallel) is not int or max_parallel not in (2, 3) or not 2 <= len(stages) <= max_parallel:
            raise DeliveryError("parallel executor turn requires 2..max_parallel_executors stages (2 or 3)")
        executor = self.contract["executor"]
        cli = role_cli(executor, "executor")
        if cli == "kimi":
            ensure_kimi_thinking_effort(executor["home"], executor["effort"])
        attempt_number = len(checkpoint["attempts"]) + 1
        attempt_dir = os.path.join("checkpoints", f"{checkpoint['number']:04d}", f"attempt-{attempt_number:02d}")
        attempt_abs = os.path.join(self.state_dir, attempt_dir)
        os.makedirs(attempt_abs, mode=0o700, exist_ok=True)
        correction = self.state.get("pending_correction") or "None."
        existing_sessions = self.state.get("executor_lane_sessions") or {}
        lanes = []
        prompts = []
        combined_manifest = []
        for index, stage in enumerate(stages):
            global_turn = self.state["executor_turns"] + index + 1
            lane_dir_rel = os.path.join(attempt_dir, f"lane-{index}-executor-turn-{global_turn:04d}")
            lane_abs = os.path.join(self.state_dir, lane_dir_rel)
            os.makedirs(lane_abs, mode=0o700, exist_ok=True)
            lane_manifest = copy.deepcopy(stage.get("required_changes") or [])
            combined_manifest.extend(copy.deepcopy(lane_manifest))
            prompt = render(self.template("executor.md"), {
                "contract": prompt_json_text(self.role_contract("executor")), "checkpoint": stage["checkpoint"],
                "instruction": stage["instruction"], "correction": correction,
                "executor_context": self.executor_context_text(checkpoint=checkpoint),
                "required_changes": prompt_json_text(lane_manifest), "stage_name": stage["checkpoint"],
                "role_label": f"parallel executor lane {index}"})
            prompt = redact_text(prompt)
            secure_write(os.path.join(lane_abs, "prompt.txt"), prompt)
            prompts.append(prompt)
            lane_session = existing_sessions.get(str(index))
            if index == 0 and lane_session is None and self.state.get("executor_started") and self.state.get("executor_session_id"):
                lane_session = self.state["executor_session_id"]
            lane_session_dir = None
            if cli == "pi":
                lane_session = lane_session or str(uuid.uuid4())
                lane_session_dir = os.path.join(self.state_dir, "pi-sessions", f"executor-lane-{index}")
                os.makedirs(lane_session_dir, mode=0o700, exist_ok=True)
            lanes.append({
                "lane_index": index, "stage": copy.deepcopy(stage), "directory": lane_dir_rel,
                "executor_log": lane_dir_rel, "session_id": lane_session, "session_dir": lane_session_dir,
                "required_changes": lane_manifest, "prompt_sha256": hashlib.sha256(prompt.encode("utf-8")).hexdigest(),
                "intent_id": None, "status": "prepared", "started": False,
            })
        atomic_json(os.path.join(attempt_abs, "required-changes.json"), combined_manifest)
        checkpoint["required_changes"] = copy.deepcopy(combined_manifest)
        atomic_json(os.path.join(attempt_abs, "pre-wave-tree.json"), self.snapshot_for(self.repository))
        self.state["active_attempt"] = {
            "number": attempt_number, "directory": attempt_dir, "required_changes": combined_manifest,
            "required_change_results": None, "required_change_failures": [],
            "executor_log": lanes[0]["executor_log"],
            "executor_stdout_sha256": None, "executor_stderr_sha256": None, "executor_process": None,
            "executor_failure": "executor turn did not return", "checks": [], "artifacts": [], "reviews": [],
            "evidence_revision": 0, "evidence": None, "evidence_sha256": None, "evidence_tree_sha256": None,
            "apply_backups": {}, "retained_backups": {}, "directory_intents": {}, "check_rounds": 1,
            "accepted_records": None, "parallel": True, "lanes": lanes,
        }
        if cli == "pi":
            self.state["executor_lane_sessions"] = {str(lane["lane_index"]): lane["session_id"] for lane in lanes}
            self.state["executor_session_id"] = lanes[0]["session_id"]
        self.save()
        lane_stdin = []
        lane_aux = []
        intents = []
        for index, lane in enumerate(lanes):
            lane_abs = os.path.join(self.state_dir, lane["executor_log"])
            prompt = prompts[index]
            prompt_path = os.path.join(lane_abs, "prompt.txt")
            lane_session = lane.get("session_id")
            stdin_text = None
            aux_path = None
            if cli == "codex":
                command = list(executor["command"])
                if lane_session:
                    command += ["resume", lane_session]
                command += ["--model", executor["model"], "-c", f'model_reasoning_effort="{executor["effort"]}"',
                            "-c", f'model_provider="{executor["provider"]}"',
                            "-c", 'cli_auth_credentials_store="auto"',
                            "-c", 'sandbox_workspace_write.network_access=false', "--ignore-user-config", "--ignore-rules",
                            "--strict-config"]
                if lane_session:
                    command += ["-c", 'sandbox_mode="workspace-write"']
                else:
                    command += ["--sandbox", "workspace-write", "-C", self.repository, "--color", "never"]
                aux_path = os.path.join(lane_abs, "last-message.fifo")
                command += ["--json", "--output-last-message", aux_path, "-"]
                stdin_text = prompt
            elif cli == "kimi":
                command = list(executor["command"])
                if lane_session:
                    command += ["-S", lane_session]
                else:
                    profile_path = os.path.join(self.state_dir, f"executor-{index}-agent.md")
                    secure_write(profile_path, "---\nname: supervised-delivery-executor\n"
                                 "description: Isolated workspace executor\ntools:\n  - Read\n  - Grep\n  - Glob\n"
                                 "  - Edit\n  - Write\n  - Bash\n---\nWork only in the isolated workspace.\n")
                    command += ["--agent-file", profile_path]
                command += ["-p", prompt_argument(prompt, prompt_path, "executor"),
                            "--output-format", "stream-json",
                            "--model", executor.get("model_alias", executor["model"]), "--yolo"]
            else:
                command = list(executor["command"]) + _pi_common_flags(executor) + [
                    "--tools", "read,bash,edit,write,grep,find,ls", "--no-mcp", "--session-dir", lane["session_dir"],
                    "--session-id", lane_session, "--", prompt_argument(prompt, prompt_path, "executor")]
            lane["argv"] = command
            lane_stdin.append(stdin_text)
            lane_aux.append(aux_path)
            binding = {"checkpoint": checkpoint["number"], "attempt": attempt_number, "lane": index,
                       "prompt_sha256": lane["prompt_sha256"]}
            intents.append(self.admit_call("executor", "", lane_abs, command, binding))
            lane["intent_id"] = intents[-1]["intent_id"]
        self.state["status"] = "running"
        self.save()
        timeouts = [min(executor.get("timeout_seconds", 3600), self.remaining_seconds()) for _lane in lanes]

        def run_lane(index):
            lane = lanes[index]
            lane_abs = os.path.join(self.state_dir, lane["executor_log"])
            intent = intents[index]

            def mark_started_no_save():
                intent["status"] = "started"
                lane["started"] = True

            return run_process(lane["argv"], self.repository, os.path.join(lane_abs, "stdout.json"),
                               os.path.join(lane_abs, "stderr.log"), timeouts[index], stdin_text=lane_stdin[index],
                               lock_fd=self.repository_lock.stream.fileno(), aux_path=lane_aux[index],
                               on_start=mark_started_no_save, start_marker=os.path.join(lane_abs, "started"),
                               home=None if cli == "pi" else executor["home"])

        results = [None] * len(lanes)
        with FileLock(os.path.join(self.state_dir, "executor.lock")):
            with concurrent.futures.ThreadPoolExecutor(max_workers=len(lanes)) as pool:
                futures = [pool.submit(run_lane, index) for index in range(len(lanes))]
                for index, future in enumerate(futures):
                    results[index] = future.result()
        self.guard_secret_files("executor")
        _, changes = enforce_allowed(self.repository, self.baseline, self.contract["allowed_writes"], snapshot=self.snapshot_for)
        self.guard_git()
        lane_records = []
        for index, lane in enumerate(lanes):
            lane_records.append(self._finish_parallel_lane(lane, intents[index], results[index]))
        self._aggregate_parallel_attempt(checkpoint, lane_records, changes)

    def invalidate_active_evidence(self):
        active = self.state["active_attempt"]
        self.state["pending_controller_decision"] = None
        active["evidence_revision"] += 1
        active["checks"] = []
        active["artifacts"] = []
        active["reviews"] = []
        active["evidence"] = None
        active["evidence_sha256"] = None
        active["evidence_tree_sha256"] = None

    def validate_saved_check(self, check_id, result, directory=None):
        if not isinstance(result, dict) or result.get("id") != check_id \
                or not isinstance(result.get("exit_code"), int) \
                or not isinstance(result.get("stdout_sha256"), str) \
                or not isinstance(result.get("stderr_sha256"), str):
            raise DeliveryError(f"saved external check {check_id} result is invalid; "
                                "owner reconciliation is required; refusing to repeat it")
        if directory is None:
            if not isinstance(result.get("stdout"), str):
                raise DeliveryError(f"saved external check {check_id} result is invalid; "
                                "owner reconciliation is required; refusing to repeat it")
            directory = os.path.join(self.state_dir, os.path.dirname(result["stdout"]))
        ensure_inside(directory, self.state_dir, "saved external check")
        expected_stdout = relative_path(os.path.join(directory, "stdout.log"), self.state_dir)
        expected_stderr = relative_path(os.path.join(directory, "stderr.log"), self.state_dir)
        if result.get("stdout") != expected_stdout or result.get("stderr") != expected_stderr \
                or optional_sha256_file(os.path.join(directory, "stdout.log")) != result["stdout_sha256"] \
                or optional_sha256_file(os.path.join(directory, "stderr.log")) != result["stderr_sha256"]:
            raise DeliveryError(f"saved external check {check_id} logs are missing or changed; refusing to repeat it")
        process_path = os.path.join(directory, "process.json")
        if not os.path.isfile(process_path) or load_json(process_path) != result:
            raise DeliveryError(f"saved external check {check_id} process record is missing or changed; refusing to repeat it")

    def checks_turn(self, checkpoint):
        enforce_allowed(self.repository, self.baseline, self.contract["allowed_writes"], snapshot=self.snapshot_for)
        self.guard_git()
        active = self.state["active_attempt"]
        attempt_dir = os.path.join(self.state_dir, active["directory"])
        external_ids = {check["id"] for check in self.contract["definition_of_done"]["checks"]
                        if check.get("external_call", True)}
        history = self.state.setdefault("check_history", [])
        for saved in history:
            if saved.get("id") in external_ids:
                self.validate_saved_check(saved["id"], saved)
        intents = self.state.setdefault("external_check_intents", [])
        history_changed = False
        for intent in intents:
            if intent.get("id") not in external_ids or self.retry_allowed(intent["directory"]):
                continue
            directory = os.path.join(self.state_dir, intent["directory"])
            ensure_inside(directory, self.state_dir, "external check intent")
            expected_stdout = relative_path(os.path.join(directory, "stdout.log"), self.state_dir)
            saved = next((item for item in history if item.get("stdout") == expected_stdout), None)
            if saved is not None:
                if any(saved.get(key) != intent[key] for key in ("id", "argv", "cwd", "round", "before_tree_sha256")):
                    raise DeliveryError(f"saved external check {intent['id']} does not match its pre-start intent")
                continue
            process_path = os.path.join(directory, "process.json")
            if not os.path.isfile(process_path):
                raise DeliveryError(f"external check {intent['id']} has no saved result for its pre-start intent; "
                                    "owner reconciliation is required; refusing to repeat it")
            result = load_json(process_path)
            self.validate_saved_check(intent["id"], result, directory)
            if any(result.get(key) != intent[key] for key in ("id", "argv", "cwd", "round", "before_tree_sha256")):
                raise DeliveryError(f"saved external check {intent['id']} does not match its pre-start intent")
            history.append(copy.deepcopy(result))
            history_changed = True
        checks_directory = os.path.join(attempt_dir, "checks")
        if os.path.isdir(checks_directory):
            with os.scandir(checks_directory) as entries:
                for entry in entries:
                    check_id = entry.name.rsplit("-turn-", 1)[0]
                    if check_id in external_ids and entry.is_dir(follow_symlinks=False) \
                            and not self.retry_allowed(entry.path) and os.path.isfile(os.path.join(entry.path, "started")):
                        process_path = os.path.join(entry.path, "process.json")
                        if not os.path.isfile(process_path):
                            raise DeliveryError(f"external check {check_id} was interrupted without a saved result; "
                                                "owner reconciliation is required; refusing to repeat it")
                        result = load_json(process_path)
                        self.validate_saved_check(check_id, result, entry.path)
                        if not any(saved.get("stdout") == result.get("stdout") for saved in history):
                            history.append(copy.deepcopy(result))
                            history_changed = True
        if history_changed:
            self.save()
        if active["checks"]:
            current_hash = hashlib.sha256(json_text(self.snapshot_for(self.repository)).encode("utf-8")).hexdigest()
            if current_hash != active["checks"][-1]["tree_sha256"]:
                active["check_rounds"] += 1
                if active["check_rounds"] > 2:
                    raise DeliveryError("definition-of-done checks did not converge on one tree after two rounds")
                self.invalidate_active_evidence()
                active = self.state["active_attempt"]
                self.event("check_evidence_invalidated", checkpoint=checkpoint["number"])
                self.save()
        completed = {result["id"] for result in active["checks"]}
        selected = {check["id"]: check for check in self.contract["definition_of_done"]["checks"]}
        for check_id in checkpoint["checks"]:
            if check_id in completed:
                continue
            check = selected[check_id]
            cwd = os.path.realpath(os.path.join(self.repository, check.get("cwd", ".")))
            ensure_inside(cwd, self.repository, "check cwd")
            if self.state["check_invocations"]:
                previous_directory = os.path.join(attempt_dir, "checks",
                                                  f"{check_id}-turn-{self.state['check_invocations']:04d}")
                previous = os.path.join(previous_directory, "process.json")
                if not os.path.isfile(previous) and check.get("external_call", True) \
                        and not self.retry_allowed(previous_directory) \
                        and os.path.isfile(os.path.join(previous_directory, "started")):
                    raise DeliveryError(f"external check {check_id} was interrupted without a saved result; "
                                        "owner reconciliation is required; refusing to repeat it")
                if os.path.isfile(previous):
                    result = load_json(previous)
                    current_hash = hashlib.sha256(json_text(self.snapshot_for(self.repository)).encode("utf-8")).hexdigest()
                    if result.get("id") == check_id and result.get("argv") == check["command"] \
                            and result.get("cwd") == cwd and result.get("tree_sha256") == current_hash \
                            and result.get("round") == active["check_rounds"] \
                            and isinstance(result.get("before_tree_sha256"), str) \
                            and isinstance(result.get("stdout_sha256"), str) \
                            and isinstance(result.get("stderr_sha256"), str) \
                            and isinstance(result.get("exit_code"), int):
                        active["checks"].append(result)
                        self.save()
                        continue
            invocation = self.state["check_invocations"] + 1
            directory = os.path.join(attempt_dir, "checks", f"{check_id}-turn-{invocation:04d}")
            os.makedirs(directory, mode=0o700, exist_ok=True)
            check_before_hash = hashlib.sha256(json_text(self.snapshot_for(self.repository)).encode("utf-8")).hexdigest()
            binding = {"round": active["check_rounds"], "before_tree_sha256": check_before_hash, "cwd": cwd}
            intent = self.admit_call("check", check_id, directory, check["command"], binding,
                                     external=check.get("external_call", True))
            if check.get("external_call", True):
                intents.append({"id": check_id, "intent_id": intent["intent_id"],
                                "directory": relative_path(directory, self.state_dir),
                                "argv": check["command"], "cwd": cwd, "round": active["check_rounds"],
                                "before_tree_sha256": check_before_hash})
            self.save()

            def mark_started():
                intent["status"] = "started"
                self.save()

            check_home = os.path.join(self.state_dir, "check-home")
            os.makedirs(check_home, mode=0o700, exist_ok=True)
            result = run_process(check["command"], cwd, os.path.join(directory, "stdout.log"),
                                 os.path.join(directory, "stderr.log"),
                                 min(check.get("timeout_seconds", 300), self.remaining_seconds()),
                                 lock_fd=self.repository_lock.stream.fileno(), on_start=mark_started,
                                 start_marker=os.path.join(directory, "started"), home=check_home,
                                 extra_env=check.get("env"))
            enforce_allowed(self.repository, self.baseline, self.contract["allowed_writes"], snapshot=self.snapshot_for)
            self.guard_git()
            self.guard_secret_files(f"check {check_id}")
            result.update({"id": check_id, "argv": check["command"], "cwd": cwd, "round": active["check_rounds"],
                           "stdout": relative_path(directory, self.state_dir) + "/stdout.log",
                           "stderr": relative_path(directory, self.state_dir) + "/stderr.log",
                           "before_tree_sha256": check_before_hash,
                           "tree_sha256": hashlib.sha256(json_text(self.snapshot_for(self.repository)).encode("utf-8")).hexdigest()})
            if check.get("env"):
                result["env"] = copy.deepcopy(check["env"])
            result["stdout_sha256"] = sha256_file(os.path.join(directory, "stdout.log"))
            result["stderr_sha256"] = sha256_file(os.path.join(directory, "stderr.log"))
            if intent["paid"]:
                result["usage"] = external_check_usage(os.path.join(directory, "stdout.log"))
            atomic_json(os.path.join(directory, "process.json"), result)
            self.complete_intent(intent, result, save=False)
            active["checks"].append(result)
            if check.get("external_call", True):
                history.append(copy.deepcopy(result))
            self.save()
        artifacts = []
        for path in checkpoint["artifacts"]:
            absolute = os.path.realpath(os.path.join(self.repository, path))
            ensure_inside(absolute, self.repository, "artifact")
            item = {"path": path, "exists": os.path.isfile(absolute)}
            if item["exists"]:
                item["sha256"] = sha256_file(absolute)
            artifacts.append(item)
        active["artifacts"] = artifacts
        final_hash = hashlib.sha256(json_text(self.snapshot_for(self.repository)).encode("utf-8")).hexdigest()
        if any(result["before_tree_sha256"] != final_hash or result["tree_sha256"] != final_hash
               for result in active["checks"]):
            active["check_rounds"] += 1
            if active["check_rounds"] > 2:
                raise DeliveryError("definition-of-done checks changed the tree and did not converge after two rounds")
            self.invalidate_active_evidence()
            self.event("mixed_check_trees_invalidated", checkpoint=checkpoint["number"])
            self.save()
            return
        active["evidence_tree_sha256"] = final_hash
        if self.write_evidence(checkpoint) is None:
            return
        if self.base_ok(active):
            self.state["phase"] = "review"
            self.save()
            return
        evidence = self.state.get("current_evidence_document") \
            or load_json(os.path.join(self.state_dir, self.state["current_evidence"]))
        correction = self.build_deterministic_correction(active, evidence)
        self.record_product_rejection(checkpoint, active["evidence_sha256"], correction, "deterministic_checks")

    def base_ok(self, active):
        parallel_lanes = active.get("lanes") or []
        parallel_ok = not active.get("parallel") or (
            2 <= len(parallel_lanes) <= self.contract.get("max_parallel_executors", 2)
            and all((lane.get("rollout_identity") or {}).get("status") == "verified"
                    for lane in parallel_lanes))
        return isinstance(active.get("executor_process"), dict) and not active["executor_failure"] \
            and (active["executor_process"].get("rollout_identity") or {}).get("status") == "verified" \
            and parallel_ok \
            and not active.get("required_change_failures") \
            and not active.get("deterministic_review_violations") \
            and all(x["exit_code"] == 0 for x in active["checks"]) \
            and all(x["exists"] for x in active["artifacts"])

    def review_text(self, path, include_contents=True):
        if not include_contents:
            return {"content": None, "content_status": "omitted_for_bundle_limit"}
        if os.path.islink(path) or not os.path.isfile(path):
            return {"content": None, "content_status": "not_regular_file"}
        size = os.path.getsize(path)
        if size > MAX_REVIEW_FILE_BYTES:
            return {"content": None, "content_status": "oversized", "size": size}
        with open(path, "rb") as stream:
            data = stream.read()
        try:
            text = data.decode("utf-8")
        except UnicodeDecodeError:
            return {"content": None, "content_status": "binary_or_non_utf8", "size": size}
        return {"content": text, "content_status": "included", "size": size}

    def review_context_sources(self, include_contents=True):
        sources = []
        for path in self.contract["review_context"]["paths"]:
            absolute = path if os.path.isabs(path) else os.path.join(self.repository, path)
            record = {"path": path, "sha256": sha256_file(absolute)}
            record.update(self.review_text(absolute, include_contents))
            sources.append(record)
        return sources

    def _last_evidence_attempt(self, checkpoint):
        for item in reversed(checkpoint.get("attempts") or []):
            if item.get("evidence") and item.get("evidence_sha256"):
                return item
        return None

    def repair_review_context(self, checkpoint, evidence):
        previous_attempt = self._last_evidence_attempt(checkpoint)
        if previous_attempt is None:
            return None
        previous_path = os.path.join(self.state_dir, previous_attempt["evidence"])
        if optional_sha256_file(previous_path) != previous_attempt["evidence_sha256"]:
            raise DeliveryError("previous attempt evidence changed before repair review")
        previous = load_json(previous_path)
        reviews = previous.get("reviews", []) if isinstance(previous.get("reviews"), list) else []
        verdicts = [item for item in reviews if isinstance(item.get("verdict"), dict)
                    and not item.get("verdict_error")
                    and item["verdict"].get("verdict") in ("pass", "reject")]
        verdict = verdicts[-1]["verdict"] if verdicts else None
        previous_bundle = previous.get("review_bundle")
        previous_verdict = {"summary": verdict.get("summary"), "findings": copy.deepcopy(verdict.get("findings"))} \
            if verdict else None

        open_findings = []
        prev_attempt_number = previous_attempt.get("number", len(checkpoint["attempts"]))
        for entry in reviews:
            entry_verdict = entry.get("verdict") if isinstance(entry, dict) else None
            if not isinstance(entry_verdict, dict) or entry.get("verdict_error") \
                    or entry_verdict.get("verdict") != "reject":
                continue
            raw_findings = entry_verdict.get("findings")
            if not isinstance(raw_findings, list):
                continue
            id_counts = {}
            for finding in raw_findings:
                if isinstance(finding, dict) and isinstance(finding.get("id"), str) and finding["id"]:
                    id_counts[finding["id"]] = id_counts.get(finding["id"], 0) + 1
            used_locals = set()
            for index, finding in enumerate(raw_findings):
                if isinstance(finding, dict):
                    base = copy.deepcopy(finding)
                    explicit_id = finding.get("id") if isinstance(finding.get("id"), str) else ""
                    origin_id = explicit_id or None
                    local = explicit_id if explicit_id and id_counts.get(explicit_id, 0) == 1 else str(index + 1)
                else:
                    text = str(finding)
                    base = {"severity": "P1", "spec_ref": "prior review", "file": "",
                            "scenario": "prior reviewer finding", "expected": "satisfy reviewer requirement",
                            "actual": text, "minimal_fix": text, "text": text}
                    origin_id = None
                    local = str(index + 1)
                base_local = local
                suffix = 2
                while local in used_locals:
                    local = f"{base_local}-{suffix}"
                    suffix += 1
                used_locals.add(local)
                tracking_id = f"{entry.get('id', 'reviewer')}:a{prev_attempt_number}:{local}"
                base["origin_id"] = origin_id
                base["from_reviewer"] = entry.get("id")
                base["tracking_id"] = tracking_id
                base["id"] = tracking_id
                base["kind"] = "prior_open"
                open_findings.append(base)

        result = {"source_evidence": previous_attempt["evidence"],
                  "source_evidence_sha256": previous_attempt["evidence_sha256"],
                  "previous_verdict": previous_verdict,
                  "previous_correction": previous_attempt.get("correction"),
                  "previous_failures": copy.deepcopy(previous.get("failures", [])),
                  "full_review_required": not verdicts or not isinstance(previous_bundle, dict)
                  or previous_bundle.get("version") != 2,
                  "open_findings": open_findings, "artifacts": {}, "delta": {}}

        def load_bundle_payload(meta):
            if not isinstance(meta, dict) or not meta.get("path"):
                return None
            cached = (self.state.get("review_bundle_payloads") or {}).get(meta["path"])
            if cached is not None:
                return cached
            path = meta["path"] if os.path.isabs(meta["path"]) else os.path.join(self.state_dir, meta["path"])
            return load_json(path) if os.path.isfile(path) else None

        current_bundle = evidence.get("review_bundle")
        bundle = load_bundle_payload(previous_bundle)
        current = load_bundle_payload(current_bundle)
        if result["full_review_required"] or not isinstance(current_bundle, dict) \
                or current_bundle.get("version") != 2 or bundle is None or current is None \
                or bundle.get("review_requirements") != current.get("review_requirements"):
            result["full_review_required"] = True
            return result
        old_artifacts = {item["path"]: item for item in bundle.get("required_artifacts", [])}
        for item in current.get("required_artifacts", []):
            path = item["path"]
            old = old_artifacts.get(path)
            if old is not None:
                result["artifacts"][path] = {"sha256": old.get("sha256"), "content": old.get("content")}
            before = (old or {}).get("content")
            after = item.get("content")
            if not isinstance(before, str) or not isinstance(after, str):
                result["delta"][path] = {"status": "full", "content": after}
                continue
            diff = "\n".join(difflib.unified_diff(before.splitlines(), after.splitlines(), n=2, lineterm=""))
            if diff and len(diff) < len(after) / 2:
                result["delta"][path] = {"status": "delta", "content": diff}
            else:
                result["delta"][path] = {"status": "full", "content": after}
        return result

    def artifact_refs(self, evidence, revision):
        bundle_path = evidence.get("review_bundle", {}).get("path")
        bundle = self.state.get("review_bundle_payloads", {}).get(bundle_path) \
            or (load_json(os.path.join(self.state_dir, bundle_path)) if bundle_path else {})
        contents = {item["path"]: item for item in bundle.get("required_artifacts", [])}
        refs = []
        for item in evidence["artifacts"]:
            path = item["path"]
            content = contents.get(path, {})
            refs.append({"path": path, "sha256": item.get("sha256"),
                         "bytes": content.get("size"), "required": True,
                         "evidence_revision": revision, "exists": item["exists"]})
        return refs

    def evidence_gaps(self, evidence):
        gaps = list(self.contract["declared_evidence_gaps"])
        gaps.extend(evidence["failures"])
        bundle_path = evidence.get("review_bundle", {}).get("path")
        bundle = self.state.get("review_bundle_payloads", {}).get(bundle_path) \
            or (load_json(os.path.join(self.state_dir, bundle_path)) if bundle_path else {})
        for group in ("changed_files", "required_artifacts", "context_sources"):
            for item in bundle.get(group, []):
                status = item.get("content_status")
                if status != "included":
                    gaps.append(f"{group}:{item['path']}:{status}")
        return sorted(set(gaps))

    def review_bundle_payload(self, evidence, include_contents=True):
        changed = []
        for item in evidence["changed_paths"]:
            record = {"path": item["path"], "before": item.get("before"), "after": item.get("after")}
            if (item.get("after") or {}).get("type") == "file":
                record.update(self.review_text(os.path.join(self.repository, item["path"]), include_contents))
            else:
                record.update({"content": None, "content_status": "not_present"})
            changed.append(record)
        checks = []
        for item in evidence["checks"]:
            record = {key: copy.deepcopy(item.get(key)) for key in
                      ("id", "argv", "cwd", "exit_code", "timed_out", "output_truncated",
                       "stdout_sha256", "stderr_sha256", "tree_sha256")}
            for stream_name in ("stdout", "stderr"):
                path = os.path.join(self.state_dir, item[stream_name])
                record[stream_name] = self.review_text(path, include_contents)
            checks.append(record)
        required_artifacts = []
        for path in self.contract["definition_of_done"]["artifacts"]:
            absolute = os.path.join(self.repository, path)
            record = {"path": path, "sha256": optional_sha256_file(absolute)}
            record.update(self.review_text(absolute, include_contents))
            required_artifacts.append(record)
        return {
            "version": 2, "checkpoint": evidence["checkpoint"], "attempt": evidence["attempt"],
            "task": self.contract["task"],
            "review_requirements": [{"id": reviewer["id"], "requirements": reviewer["requirements"]}
                                    for reviewer in self.contract["reviewers"]],
            "tree_sha256": evidence["tree_sha256"],
            "changed_files": changed,
            "required_artifacts": required_artifacts,
            "context_sources": self.review_context_sources(include_contents),
            "tracked_diff": git_output(self.repository, ["diff", "--no-ext-diff", "--no-textconv", "HEAD"]),
            "checks": checks,
            "required_changes": evidence["required_changes"],
            "artifacts": evidence["artifacts"],
            "git_status": evidence["git_status"],
            "launcher_verified": {
                "git_state": evidence["git_state"],
                "executor_failure": evidence["executor_failure"],
                "rollout_identity": evidence.get("rollout_identity"),
            },
            "review_boundary": "Launcher-verified facts are trusted; inspect omitted content and actual workspace when needed. "
                               "Do not re-audit launcher internals without a concrete anomaly.",
        }

    def write_review_bundle(self, evidence, attempt_directory, revision):
        payload = self.review_bundle_payload(evidence)
        text = prompt_json_text(payload)
        if len(text.encode("utf-8")) > MAX_REVIEW_BUNDLE_BYTES:
            payload = self.review_bundle_payload(evidence, include_contents=False)
            text = prompt_json_text(payload)
        if len(text.encode("utf-8")) > MAX_REVIEW_BUNDLE_BYTES:
            raise DeliveryError("review bundle exceeds its size limit even with contents omitted")
        path = os.path.join(self.state_dir, attempt_directory, f"review-bundle-{revision:02d}.json")
        if os.path.isfile(path):
            with open(path, encoding="utf-8") as stream:
                if stream.read() != text:
                    raise DeliveryError("review bundle changed for an unchanged evidence tree")
        else:
            atomic_write_noreplace(path, text)
        self.state.setdefault("review_bundle_payloads", {})[relative_path(path, self.state_dir)] = payload
        return {"path": relative_path(path, self.state_dir), "sha256": sha256_file(path),
                "bytes": os.path.getsize(path), "version": 2}

    def evidence_process(self, result):
        item = copy.deepcopy(result)
        for stream_name in ("stdout", "stderr"):
            if item.get(stream_name):
                digest_key = stream_name + "_sha256"
                actual = sha256_file(os.path.join(self.state_dir, item[stream_name]))
                if item.get(digest_key) is not None and item[digest_key] != actual:
                    raise DeliveryError("a process log changed after its result was recorded")
                item[digest_key] = actual
        return item

    def verify_review_bundle(self, evidence):
        bundle = evidence.get("review_bundle")
        if bundle is None:
            return
        path = os.path.join(self.state_dir, bundle["path"])
        ensure_inside(path, self.state_dir, "review bundle")
        if optional_sha256_file(path) != bundle.get("sha256"):
            raise DeliveryError("review bundle content changed after evidence publication")

    def verify_evidence_logs(self, evidence):
        references = [
            (os.path.join(self.state_dir, evidence["executor_log"], "stdout.json"), evidence["executor_stdout_sha256"]),
            (os.path.join(self.state_dir, evidence["executor_log"], "stderr.log"), evidence["executor_stderr_sha256"]),
            (os.path.join(self.state_dir, evidence["executor_log"], "process.json"), evidence["executor_process_sha256"]),
        ]
        for lane in evidence.get("lanes") or []:
            if lane.get("executor_log"):
                if lane.get("executor_stdout_sha256"):
                    references.append((os.path.join(self.state_dir, lane["executor_log"], "stdout.json"),
                                       lane["executor_stdout_sha256"]))
                if lane.get("executor_stderr_sha256"):
                    references.append((os.path.join(self.state_dir, lane["executor_log"], "stderr.log"),
                                       lane["executor_stderr_sha256"]))
                if lane.get("executor_process_sha256"):
                    references.append((os.path.join(self.state_dir, lane["executor_log"], "process.json"),
                                       lane["executor_process_sha256"]))
        for item in evidence["checks"] + evidence["reviews"]:
            for stream_name in ("stdout", "stderr"):
                expected_key = stream_name + "_sha256"
                if expected_key not in item:
                    raise DeliveryError("published evidence lacks a process log hash")
                references.append((os.path.join(self.state_dir, item[stream_name]), item[expected_key]))
        for path, expected in references:
            if optional_sha256_file(path) != expected:
                raise DeliveryError(f"process log content changed after evidence publication: {relative_path(path, self.state_dir)}")
        self.verify_review_bundle(evidence)

    def verify_acceptance_identities(self, evidence):
        executor = self.contract["executor"]

        def session_dir_for(identity, fallback):
            path = identity.get("path") if isinstance(identity, dict) else None
            if isinstance(path, str) and path:
                return os.path.dirname(path)
            return fallback

        def verify_one(identity_record, fallback_session_dir):
            record = identity_record or {}
            sid = record.get("thread_id") or record.get("session_id")
            current = verify_role_identity(executor, sid, self.repository,
                                           session_dir=session_dir_for(record, fallback_session_dir))
            if current.get("status") != "verified" or current.get("identity_sha256") != record.get("identity_sha256"):
                raise DeliveryError("accepted executor rollout identity is missing or changed")

        verify_one(evidence.get("rollout_identity"), os.path.join(self.state_dir, "pi-sessions", "executor"))
        for lane in evidence.get("lanes") or []:
            lane_identity = lane.get("rollout_identity") or {}
            if lane_identity.get("status") != "verified":
                continue
            lane_dir = lane.get("session_dir")
            fallback = os.path.join(self.state_dir, lane_dir) if isinstance(lane_dir, str) and lane_dir \
                and not os.path.isabs(lane_dir) else lane_dir
            if not fallback:
                fallback = os.path.join(self.state_dir, "pi-sessions", f"executor-lane-{lane.get('index')}")
            verify_one(lane_identity, fallback)
        reviewers = {reviewer["id"]: reviewer for reviewer in self.contract["reviewers"]}
        for review in evidence.get("reviews", []):
            if review["id"] in reviewers:
                self.verify_saved_reviewer_identity(review, reviewers[review["id"]])

    def write_evidence(self, checkpoint):
        active = self.state["active_attempt"]
        current = self.snapshot_for(self.repository)
        current_hash = hashlib.sha256(json_text(current).encode("utf-8")).hexdigest()
        if current_hash != active["evidence_tree_sha256"]:
            self.invalidate_active_evidence()
            self.state["phase"] = "checks"
            self.event("evidence_tree_changed_during_review", checkpoint=checkpoint["number"])
            self.save()
            return None
        status, _ = git_status(self.repository)
        changes = [path for path in changed_paths(self.baseline, current)
                   if (current.get(path) or {}).get("type") != "dir"]
        revision = active["evidence_revision"] + 1
        path = os.path.join(self.state_dir, active["directory"], f"evidence-{revision:02d}.json")
        executor_process_path = os.path.join(self.state_dir, active["executor_log"], "process.json")
        executor_stdout_hash = active["executor_stdout_sha256"]
        executor_stderr_hash = active["executor_stderr_sha256"]
        saved_executor_process = active["executor_process"]
        if (saved_executor_process is not None) != os.path.isfile(executor_process_path):
            raise DeliveryError("executor process record is missing or appeared after interruption recovery")
        executor_process_hash = None
        if saved_executor_process is not None:
            with open(executor_process_path, "rb") as stream:
                executor_process_bytes = stream.read()
            executor_process_hash = hashlib.sha256(executor_process_bytes).hexdigest()
            try:
                executor_process = json.loads(executor_process_bytes.decode("utf-8"))
            except (UnicodeDecodeError, json.JSONDecodeError) as exc:
                raise DeliveryError("executor process record is not valid UTF-8 JSON") from exc
            if executor_process != saved_executor_process:
                raise DeliveryError("executor process record changed after its completion")
        if optional_sha256_file(os.path.join(self.state_dir, active["executor_log"], "stdout.json")) \
                != executor_stdout_hash \
                or optional_sha256_file(os.path.join(self.state_dir, active["executor_log"], "stderr.log")) \
                != executor_stderr_hash:
            raise DeliveryError("executor logs changed after interruption recovery")
        required_results = evaluate_required_changes(
            active.get("required_changes", checkpoint.get("required_changes", [])), self.baseline, self.repository)
        active["required_change_results"] = required_results
        active["required_change_failures"] = [
            item["path"] + ": " + item["reason"] for item in required_results if not item["pass"]]
        evidence = {
            "checkpoint": checkpoint["number"], "attempt": active["number"],
            "executor_failure": active["executor_failure"], "executor_log": active["executor_log"],
            "executor_stdout_sha256": executor_stdout_hash,
            "executor_stderr_sha256": executor_stderr_hash,
            "executor_process_sha256": executor_process_hash,
            "required_changes": required_results,
            "rollout_identity": (active.get("executor_process") or {}).get("rollout_identity"),
            "checks": [self.evidence_process(item) for item in active["checks"]],
            "artifacts": active["artifacts"], "reviews": [self.evidence_process(item) for item in active["reviews"]],
            "git_status": status, "git_state": git_state(self.repository),
            "tree_sha256": active["evidence_tree_sha256"],
            "changed_paths": [{"path": path, "before": self.baseline.get(path), "after": current.get(path)} for path in changes],
            "diff_stat": git_output(self.repository, ["diff", "--stat", "HEAD"]),
            "diff_numstat": git_output(self.repository, ["diff", "--numstat", "HEAD"]),
        }
        if active.get("parallel"):
            lane_evidence = []
            for lane in active.get("lanes", []):
                lane_session_dir = lane.get("session_dir")
                lane_evidence.append({
                    "index": lane.get("lane_index"), "executor_log": lane.get("executor_log"),
                    "executor_stdout_sha256": lane.get("executor_stdout_sha256"),
                    "executor_stderr_sha256": lane.get("executor_stderr_sha256"),
                    "executor_process_sha256": lane.get("executor_process_sha256"),
                    "rollout_identity": copy.deepcopy(lane.get("rollout_identity")),
                    "session_dir": relative_path(lane_session_dir, self.state_dir) if lane_session_dir else None,
                    "executor_failure": lane.get("executor_failure"),
                    "required_change_failures": list(lane.get("required_change_failures") or []),
                })
            evidence["lanes"] = lane_evidence
            evidence["lane_evidence"] = copy.deepcopy(lane_evidence)
        evidence["failures"] = ([active["executor_failure"]] if active["executor_failure"] else []) \
            + list(active.get("required_change_failures", [])) \
            + [f"check {x['id']} exited {x['exit_code']}" for x in active["checks"] if x["exit_code"] != 0] \
            + [f"artifact missing: {x['path']}" for x in active["artifacts"] if not x["exists"]]
        for review in active["reviews"]:
            if review["exit_code"] != 0:
                evidence["failures"].append(f"reviewer {review['id']} exited {review['exit_code']}")
            if review["verdict_error"]:
                evidence["failures"].append(f"reviewer {review['id']} verdict invalid: {review['verdict_error']}")
            elif review["verdict"]["verdict"] == "reject":
                evidence["failures"].append(f"reviewer {review['id']} rejected: {review['verdict']['summary']}")
        evidence["deterministic_ok"] = self.base_ok(active) \
            and len(active["reviews"]) == len(self.contract["reviewers"]) \
            and all(x["exit_code"] == 0 and not x["verdict_error"] and x["verdict"]["verdict"] == "pass"
                    for x in active["reviews"])
        legacy_reviews = False
        previous = None
        if active.get("evidence"):
            previous = load_json(os.path.join(self.state_dir, active["evidence"]))
            self.verify_review_bundle(previous)
        if active["reviews"] and previous is not None:
            legacy_reviews = previous.get("review_bundle", {}).get("version") != 2
        if not legacy_reviews:
            evidence["review_bundle"] = self.write_review_bundle(evidence, active["directory"], revision)
        evidence["repair_review"] = self.repair_review_context(checkpoint, evidence)
        evidence["artifact_refs"] = self.artifact_refs(evidence, revision)
        violations = evaluate_deterministic_review(self.repository, self.contract["deterministic_review"])
        active["deterministic_review_violations"] = violations
        evidence["deterministic_review"] = {"violations": violations}
        evidence["failures"].extend(violations)
        evidence["evidence_gaps"] = self.evidence_gaps(evidence)
        evidence["deterministic_ok"] = self.base_ok(active) \
            and not active.get("deterministic_review_violations") \
            and len(active["reviews"]) == len(self.contract["reviewers"]) \
            and all(x["exit_code"] == 0 and not x["verdict_error"] and x["verdict"]["verdict"] == "pass"
                    for x in active["reviews"])
        base_hash = hashlib.sha256(json_text(self.reviewer_evidence(evidence)).encode("utf-8")).hexdigest()
        for review in active["reviews"]:
            if review["verdict"] is not None and review["verdict"].get("evidence_sha256") != base_hash:
                raise DeliveryError("evidence content or log hashes changed after an independent review")
        if (evidence.get("rollout_identity") or {}).get("status") == "verified":
            self.verify_acceptance_identities(evidence)
        evidence_text = json_text(evidence)
        if len(evidence_text.encode("utf-8")) > MAX_EVIDENCE_BYTES:
            raise DeliveryError("persisted evidence exceeds its size limit")
        atomic_write_noreplace(path, evidence_text)
        active["evidence"] = relative_path(path, self.state_dir)
        active["evidence_revision"] = revision
        active["evidence_sha256"] = hashlib.sha256(evidence_text.encode("utf-8")).hexdigest()
        self.state["current_evidence"] = active["evidence"]
        self.state["current_evidence_document"] = evidence
        return evidence

    def reviewer_evidence(self, evidence):
        base = copy.deepcopy(evidence)
        base["reviews"] = []
        base["failures"] = ([base["executor_failure"]] if base["executor_failure"] else []) \
            + [item["path"] + ": " + item["reason"] for item in base.get("required_changes", []) if not item["pass"]] \
            + [f"check {item['id']} exited {item['exit_code']}" for item in base["checks"] if item["exit_code"] != 0] \
            + [f"artifact missing: {item['path']}" for item in base["artifacts"] if not item["exists"]]
        base["deterministic_ok"] = False
        if base.get("review_bundle"):
            base["review_bundle"] = {"sha256": base["review_bundle"]["sha256"],
                                     "bytes": base["review_bundle"]["bytes"]}
        if base.get("artifact_refs"):
            base["artifact_refs"] = [{key: value for key, value in ref.items() if key != "evidence_revision"}
                                     for ref in base["artifact_refs"]]
        base["evidence_gaps"] = self.evidence_gaps({**base, "failures": base["failures"]})
        return base

    def guard_reviewer_interruptions(self, reviewer_id):
        for intent in self.state.setdefault("reviewer_intents", []):
            if intent.get("id") == reviewer_id and not self.retry_allowed(intent["directory"]) \
                    and not os.path.isfile(os.path.join(self.state_dir, intent["directory"], "process.json")):
                raise DeliveryError(f"reviewer {reviewer_id} exit status is unknown after interruption; "
                                    "owner reconciliation is required and the external call will not be repeated: "
                                    + intent["directory"])
        checkpoints_directory = os.path.join(self.state_dir, "checkpoints")
        if not os.path.isdir(checkpoints_directory):
            return
        for saved_directory, _, files in os.walk(checkpoints_directory, followlinks=False, onerror=raise_walk_error):
            if os.path.basename(os.path.dirname(saved_directory)) == "reviews" \
                    and os.path.basename(saved_directory).startswith(reviewer_id + "-turn-") \
                    and not self.retry_allowed(saved_directory) \
                    and "started" in files and "process.json" not in files:
                raise DeliveryError(f"reviewer {reviewer_id} exit status is unknown after interruption; "
                                    "owner reconciliation is required and the external call will not be repeated: "
                                    + relative_path(saved_directory, self.state_dir))

    def observation_reference_set(self, evidence, mode):
        refs = {f"check:{item['id']}" for item in evidence.get("checks", [])} \
            | {f"artifact:{item['path']}" for item in evidence.get("artifacts", [])}
        if mode == "interactive":
            for path, entry in self.snapshot_for(self.repository).items():
                if isinstance(entry, dict) and entry.get("type") == "file":
                    refs.add(f"file:{path}")
        else:
            refs.update(f"file:{item['path']}" for item in evidence.get("changed_paths", [])
                        if isinstance(item, dict) and item.get("path"))
            bundle = None
            bundle_meta = evidence.get("review_bundle") or {}
            bundle_path = bundle_meta.get("path")
            if bundle_path:
                bundle = (getattr(self, "state", None) or {}).get("review_bundle_payloads", {}).get(bundle_path)
                if bundle is None:
                    candidate_path = bundle_path if os.path.isabs(bundle_path) else os.path.join(self.state_dir, bundle_path)
                    if os.path.isfile(candidate_path):
                        bundle = load_json(candidate_path)
            for group in ("changed_files", "required_artifacts", "context_sources"):
                for item in (bundle or {}).get(group, []):
                    if item.get("content_status") == "included" and item.get("path"):
                        refs.add(f"file:{item['path']}")
        return sorted(refs)

    def validate_reviewer_verdict(self, candidate, current_evidence, checkpoint, attempt, evidence_digest,
                                  mode="interactive", allowed_refs=None):
        if int(self.policy("verdict_format")) == 2:
            if allowed_refs is None:
                allowed_refs = self.observation_reference_set(current_evidence, mode)
            return normalize_v2_verdict(candidate, checkpoint["number"], attempt, evidence_digest, allowed_refs)
        if type(candidate.get("checkpoint")) is not int or type(candidate.get("attempt")) is not int \
                or candidate.get("checkpoint") != checkpoint["number"] or candidate.get("attempt") != attempt \
                or candidate.get("evidence_sha256") != evidence_digest:
            raise DeliveryError("reviewer verdict is tied to a different checkpoint, attempt or evidence hash")
        if candidate.get("verdict") not in ("pass", "reject") \
                or not isinstance(candidate.get("summary"), str) or not candidate["summary"].strip() \
                or not isinstance(candidate.get("findings"), list) \
                or not isinstance(candidate.get("observations"), list):
            raise DeliveryError("reviewer verdict needs verdict, summary, findings and observations")
        if candidate["verdict"] == "pass" and candidate["findings"]:
            raise DeliveryError("a passing reviewer verdict cannot contain findings")
        if candidate["verdict"] == "reject" and not candidate["findings"]:
            raise DeliveryError("a rejecting reviewer verdict must contain findings")
        if candidate["verdict"] == "pass" and not candidate["observations"]:
            raise DeliveryError("a passing reviewer verdict needs concrete observations")
        valid_references = {f"check:{item['id']}" for item in current_evidence["checks"]} \
            | {f"artifact:{item['path']}" for item in current_evidence["artifacts"]} \
            | {f"file:{item['path']}" for item in current_evidence["changed_paths"]}
        for observation in candidate["observations"]:
            if not isinstance(observation, dict) or not isinstance(observation.get("reference"), str) \
                    or observation["reference"] not in valid_references \
                    or not isinstance(observation.get("detail"), str) or not observation["detail"].strip():
                raise DeliveryError("reviewer observation must reference a current check, artifact or changed file")
        return candidate

    def parse_reviewer_candidate_text(self, text, label, checkpoint, attempt, evidence_digest):
        stripped = text.strip() if isinstance(text, str) else ""
        plain = stripped
        if stripped.startswith('"') and stripped.endswith('"'):
            try:
                decoded = json.loads(stripped)
            except ValueError:
                decoded = None
            if isinstance(decoded, str):
                plain = decoded.strip()
        if int(self.policy("verdict_format")) == 2 and plain.startswith("insufficient_evidence:"):
            return redact_value({"checkpoint": checkpoint["number"], "attempt": attempt,
                                "evidence_sha256": evidence_digest,
                                "verdict": "needs_evidence", "summary": plain, "findings": [],
                                "missing_evidence": [{"path": "unspecified-in-message (see summary)", "reason": plain}],
                                "notes": [], "observations": []})
        return redact_value(parse_json_document(text, label))

    def verify_saved_reviewer_identity(self, result, reviewer):
        thread_id = result.get("thread_id")
        cli = role_cli(reviewer, f"reviewer {reviewer['id']}")
        if cli == "kimi":
            valid_thread = valid_id(thread_id, "kimi")
        elif cli == "pi":
            valid_thread = valid_id(thread_id, "pi")
        else:
            valid_thread = valid_id(thread_id, "codex")
        if not valid_thread:
            raise DeliveryError(f"saved reviewer {reviewer['id']} has no valid thread identity")
        recorded = result.get("reviewer_identity", {}) or {}
        if cli == "kimi":
            identity, _usage = verify_kimi_session(thread_id, reviewer)
            identity = dict(identity)
            identity["thread_id"] = thread_id
            identity["adapter"] = "kimi"
        elif cli == "pi":
            recorded_path = recorded.get("path")
            session_dir = os.path.dirname(recorded_path) if isinstance(recorded_path, str) and recorded_path else os.path.join(
                self.state_dir, "pi-sessions", f"reviewer-{reviewer['id']}")
            identity = verify_pi_session(thread_id, reviewer, session_dir, self.repository)
        else:
            identity = verify_codex_rollout(thread_id, reviewer, self.repository)
        if identity.get("status") != "verified" or recorded.get("identity_sha256") != identity.get("identity_sha256") \
                or recorded.get("thread_id") != thread_id:
            raise DeliveryError(f"saved reviewer {reviewer['id']} identity is missing, ambiguous or changed")
        verdict = result.get("verdict")
        if isinstance(verdict, dict) and (verdict.get("thread_id") != thread_id
                                         or verdict.get("identity_sha256") != identity["identity_sha256"]):
            raise DeliveryError(f"saved reviewer {reviewer['id']} verdict is not bound to its verified identity")
        thread_ids = self.state.setdefault("reviewer_thread_ids", [])
        if thread_id not in thread_ids:
            thread_ids.append(thread_id)
        return identity

    def _reviewer_kimi_verdict(self, reviewer, reviewer_id, directory, result, current_evidence, checkpoint, attempt, evidence_digest,
                               mode="interactive", allowed_refs=None):
        session_id = None
        stage = "verdict"
        try:
            with open(os.path.join(directory, "stdout.log"), "rb") as stream:
                stdout_bytes = stream.read()
            if result.get("output_truncated"):
                raise DeliveryError(f"reviewer {reviewer_id} output exceeded its bounded capture")
            session_id, candidate_text = parse_kimi_stream(stdout_bytes, expect_json=False)
            stage = "identity"
            identity, usage = verify_kimi_session(session_id, reviewer)
            result["usage"] = usage
            result["thread_id"] = session_id
            executor_sessions = {self.state.get("executor_session_id"), self.state.get("controller_session_id")} \
                | set((self.state.get("executor_lane_sessions") or {}).values())
            executor_sessions.discard(None)
            if session_id in self.state["reviewer_thread_ids"] or session_id in executor_sessions:
                raise DeliveryError(f"reviewer {reviewer_id} reused a previous or executor thread")
            if identity.get("status") != "verified":
                raise DeliveryError(f"reviewer {reviewer_id} rollout identity is unavailable")
            stage = "verdict"
            candidate = self.parse_reviewer_candidate_text(candidate_text, f"reviewer {reviewer_id}",
                                                          checkpoint, attempt, evidence_digest)
            candidate = self.validate_reviewer_verdict(candidate, current_evidence, checkpoint, attempt, evidence_digest,
                                                      mode, allowed_refs=allowed_refs)
            stage = "identity"
            try:
                accepted_identity, _accepted_usage = verify_kimi_session(session_id, reviewer)
            except DeliveryError as exc:
                raise DeliveryError(f"reviewer {reviewer_id} identity changed between review and acceptance") from exc
            if accepted_identity.get("identity_sha256") != identity["identity_sha256"]:
                raise DeliveryError(f"reviewer {reviewer_id} identity changed between review and acceptance")
            candidate["thread_id"] = session_id
            candidate["identity_sha256"] = identity["identity_sha256"]
            identity = dict(identity)
            identity["thread_id"] = session_id
            identity["adapter"] = "kimi"
            self.state["reviewer_thread_ids"].append(session_id)
            result["thread_id"] = session_id
            result["reviewer_identity"] = identity
            result["usage"] = usage
            result["delegation_metrics"] = {"model_calls": None, "tool_calls": None,
                                             "duration_seconds": result.get("duration_seconds"),
                                             "reconciliation": "unavailable"}
            return candidate, None
        except (DeliveryError, UnicodeDecodeError) as exc:
            result["identity_error"] = stage == "identity"
            if isinstance(session_id, str):
                result["thread_id"] = session_id
                try:
                    recovered_identity, _recovered_usage = verify_kimi_session(session_id, reviewer)
                    recovered_identity = dict(recovered_identity)
                    recovered_identity["thread_id"] = session_id
                    recovered_identity["adapter"] = "kimi"
                    result["reviewer_identity"] = recovered_identity
                except DeliveryError:
                    pass
            return None, str(exc)

    def _reviewer_pi_verdict(self, reviewer, reviewer_id, directory, result, current_evidence, checkpoint, attempt, evidence_digest, session_dir, expected_session_id,
                             mode="interactive", allowed_refs=None):
        session_id = None
        stage = "verdict"
        try:
            with open(os.path.join(directory, "stdout.log"), "rb") as stream:
                stdout_bytes = stream.read()
            if result.get("output_truncated"):
                raise DeliveryError(f"reviewer {reviewer_id} output exceeded its bounded capture")
            session_id, final_text, usage, meta = parse_pi_bytes(stdout_bytes)
            stage = "identity"
            result["usage"] = usage
            result["thread_id"] = session_id
            if expected_session_id and session_id != expected_session_id:
                raise DeliveryError(f"reviewer {reviewer_id} resumed a different session")
            executor_sessions = {self.state.get("executor_session_id"), self.state.get("controller_session_id")} \
                | set((self.state.get("executor_lane_sessions") or {}).values())
            executor_sessions.discard(None)
            if session_id in self.state["reviewer_thread_ids"] or session_id in executor_sessions:
                raise DeliveryError(f"reviewer {reviewer_id} reused a previous or executor thread")
            identity = verify_pi_session(session_id, reviewer, session_dir, self.repository)
            if identity.get("status") != "verified":
                raise DeliveryError(f"reviewer {reviewer_id} rollout identity is unavailable")
            if result["exit_code"] == 0 and (meta["is_error"] or not meta["completed"]):
                raise DeliveryError(f"reviewer {reviewer_id} needs one successful terminal Pi turn")
            if re.search(r"-----BEGIN [^-]*PRIVATE KEY-----", final_text):
                raise DeliveryError("reviewer verdict contains private key material and was discarded")
            stage = "verdict"
            candidate = self.parse_reviewer_candidate_text(final_text, f"reviewer {reviewer_id}",
                                                          checkpoint, attempt, evidence_digest)
            candidate = self.validate_reviewer_verdict(candidate, current_evidence, checkpoint, attempt, evidence_digest,
                                                      mode, allowed_refs=allowed_refs)
            stage = "identity"
            try:
                accepted_identity = verify_pi_session(session_id, reviewer, session_dir, self.repository)
            except DeliveryError as exc:
                raise DeliveryError(f"reviewer {reviewer_id} identity changed between review and acceptance") from exc
            if accepted_identity.get("identity_sha256") != identity["identity_sha256"]:
                raise DeliveryError(f"reviewer {reviewer_id} identity changed between review and acceptance")
            candidate["thread_id"] = session_id
            candidate["identity_sha256"] = identity["identity_sha256"]
            self.state["reviewer_thread_ids"].append(session_id)
            result["thread_id"] = session_id
            result["reviewer_identity"] = identity
            result["usage"] = usage
            result["delegation_metrics"] = {"model_calls": None, "tool_calls": None,
                                             "duration_seconds": result.get("duration_seconds"),
                                             "reconciliation": "unavailable"}
            return candidate, None
        except (DeliveryError, UnicodeDecodeError) as exc:
            result["identity_error"] = stage == "identity"
            if isinstance(session_id, str):
                result["thread_id"] = session_id
                try:
                    result["reviewer_identity"] = verify_pi_session(session_id, reviewer, session_dir, self.repository)
                except DeliveryError:
                    pass
            return None, str(exc)

    def review_turn(self, reviewer, checkpoint, attempt, evidence_path,
                    force_new=False, retry_feedback=None, mode_override=None):
        reviewer_id = reviewer["id"]
        mode = mode_override or reviewer.get("review_mode", "interactive")
        with open(evidence_path, "rb") as stream:
            evidence_bytes = stream.read()
        if hashlib.sha256(evidence_bytes).hexdigest() != self.state["active_attempt"]["evidence_sha256"]:
            raise DeliveryError("published evidence changed before reviewer input was prepared")
        evidence = json.loads(evidence_bytes.decode("utf-8"))
        self.verify_evidence_logs(evidence)
        allowed_refs = self.observation_reference_set(evidence, mode) \
            if int(self.policy("verdict_format")) == 2 else None
        base_text = json_text(self.reviewer_evidence(evidence))
        base_hash = hashlib.sha256(base_text.encode("utf-8")).hexdigest()
        for previous in self.state["active_attempt"]["reviews"]:
            if previous["verdict"] is not None and previous["verdict"].get("evidence_sha256") != base_hash:
                raise DeliveryError("evidence content or log hashes changed between independent reviewers")
        usage = self.state["reviewer_usage"][reviewer_id]
        if usage and not force_new:
            directory = os.path.join(os.path.dirname(evidence_path), "reviews", f"{reviewer_id}-turn-{usage:02d}")
            process_path = os.path.join(directory, "process.json")
            if os.path.isfile(process_path):
                result = load_json(process_path)
                verdict = result.get("verdict")
                expected_hash = base_hash
                input_path = os.path.join(directory, "evidence-input.json")
                input_matches = os.path.isfile(input_path) and sha256_file(input_path) == expected_hash
                if not isinstance(result.get("stdout_sha256"), str) \
                        or not isinstance(result.get("stderr_sha256"), str) \
                        or sha256_file(os.path.join(directory, "stdout.log")) != result["stdout_sha256"] \
                        or sha256_file(os.path.join(directory, "stderr.log")) != result["stderr_sha256"]:
                    raise DeliveryError(f"saved reviewer {reviewer_id} log hashes are missing or changed")
                self.verify_saved_reviewer_identity(result, reviewer)
                if result.get("id") == reviewer_id and input_matches:
                    if verdict is None and isinstance(result.get("verdict_error"), str):
                        return result
                    if isinstance(verdict, dict):
                        try:
                            validation_copy = {key: value for key, value in verdict.items()
                                               if key not in ("thread_id", "identity_sha256")}
                            normalized = self.validate_reviewer_verdict(
                                validation_copy, json.loads(base_text), checkpoint, attempt, expected_hash, mode,
                                allowed_refs=allowed_refs)
                            if "thread_id" in verdict:
                                normalized["thread_id"] = verdict["thread_id"]
                            if "identity_sha256" in verdict:
                                normalized["identity_sha256"] = verdict["identity_sha256"]
                            result["verdict"] = normalized
                        except DeliveryError as exc:
                            result["verdict"] = None
                            result["verdict_error"] = str(exc)
                        return result
                bound_hash = verdict.get("evidence_sha256") if isinstance(verdict, dict) else None
                if input_matches or not os.path.isfile(input_path) or not isinstance(bound_hash, str) \
                        or bound_hash == base_hash:
                    raise DeliveryError(f"saved reviewer {reviewer_id} process is invalid; refusing to repeat it")
        self.guard_reviewer_interruptions(reviewer_id)
        invocation = usage + 1
        directory = os.path.join(os.path.dirname(evidence_path), "reviews", f"{reviewer_id}-turn-{invocation:02d}")
        os.makedirs(directory, mode=0o700, exist_ok=True)
        input_path = os.path.join(directory, "evidence-input.json")
        input_text = base_text
        secure_write(input_path, input_text)
        evidence_digest = hashlib.sha256(input_text.encode("utf-8")).hexdigest()
        current_evidence = load_json(input_path)
        schema_path = None
        if mode == "one_shot":
            if not evidence.get("review_bundle"):
                raise DeliveryError("one-shot reviewer requires a current review bundle")
            bundle_path = os.path.join(self.state_dir, evidence["review_bundle"]["path"])
            packet = {
                "contract": self.role_contract("reviewer"),
                "requirements": reviewer["requirements"],
                "checkpoint": checkpoint["name"], "instruction": checkpoint["instruction"],
                "evidence": current_evidence,
                "review_bundle": self.state.get("review_bundle_payloads", {}).get(bundle_path) or load_json(bundle_path),
            }
            if int(self.policy("verdict_format")) == 2:
                packet["repair_review"] = current_evidence.get("repair_review")
            prompt = render(self.template("reviewer-one-shot.md"), {
                "packet": prompt_json_text(packet),
                "requirements": reviewer["requirements"],
                "evidence_path": input_path, "state_dir": self.state_dir,
                "checkpoint": checkpoint["name"], "instruction": checkpoint["instruction"],
                "checkpoint_number": str(checkpoint["number"]),
                "attempt": str(attempt), "evidence_hash": evidence_digest,
                "review_bundle": bundle_path})
            schema_path = os.path.join(directory, "verdict-schema.json")
            secure_write(schema_path, prompt_json_text(reviewer_verdict_schema(self.policy("verdict_format"))))
        else:
            prompt = render(self.template("reviewer.md"), {
                "contract": prompt_json_text(self.role_contract("reviewer")), "requirements": reviewer["requirements"],
                "evidence_path": input_path, "state_dir": self.state_dir,
                "checkpoint": checkpoint["name"], "instruction": checkpoint["instruction"],
                "checkpoint_number": str(checkpoint["number"]),
                "attempt": str(attempt), "evidence_hash": evidence_digest,
                "repair_review": prompt_json_text(evidence.get("repair_review")),
                "review_bundle": os.path.join(self.state_dir, evidence["review_bundle"]["path"])
                if evidence.get("review_bundle") else "not present (legacy evidence)"})
        spec_sources = self.state.get("spec_sources") or []
        if int(self.policy("verdict_format")) == 2 and spec_sources:
            spec_block = "\n\n".join(
                f"--- VERBATIM SPEC {source['path']} sha256={source['sha256']} ---\n"
                f"{source['content']}\n--- END SPEC {source['path']} ---"
                for source in spec_sources)
            prompt += ("\n\nVERBATIM SPEC SOURCES (exact frozen specification text; authoritative over paraphrase):\n"
                       + spec_block)
        if allowed_refs is not None:
            prompt += ("\n\nALLOWED OBSERVATION REFERENCES (copy observation.reference verbatim from this JSON array):\n"
                       + json.dumps(allowed_refs, ensure_ascii=False))
            if retry_feedback:
                prompt += ("\n\nPROTOCOL RETRY FEEDBACK (fix ONLY your verdict format/references or requestable "
                           "evidence, output ONE valid JSON object):\n" + str(retry_feedback))
        prompt = redact_text(prompt)
        prompt_path = os.path.join(directory, "prompt.txt")
        secure_write(prompt_path, prompt)
        reviewer_cli = role_cli(reviewer, f"reviewer {reviewer_id}")
        output_path = None
        stdin_text = None
        reviewer_pi_session_dir = None
        reviewer_pi_session_id = None
        if reviewer_cli == "codex":
            output_path = os.path.join(directory, "verdict.fifo")
            command = list(reviewer["command"]) + [
                "--model", reviewer["model"], "-c", f'model_reasoning_effort="{reviewer["effort"]}"',
                "-c", f'model_provider="{reviewer["provider"]}"',
                "-c", 'cli_auth_credentials_store="auto"', "-c", 'sandbox_workspace_write.network_access=false',
                "--ignore-user-config", "--ignore-rules", "--strict-config", "--color", "never",
                "--sandbox", "read-only", "-C", self.repository,
            ]
            if not os.path.exists(os.path.join(self.repository, ".git")):
                command.append("--skip-git-repo-check")
            if mode == "one_shot":
                command += ["--disable", "shell_tool", "--output-schema", schema_path]
            command += ["--json", "--output-last-message", output_path, "-"]
            stdin_text = prompt
        elif reviewer_cli == "kimi":
            ensure_kimi_thinking_effort(reviewer["home"], reviewer["effort"])
            profile_path = os.path.join(self.state_dir, f"reviewer-{reviewer_id}-agent.md")
            secure_write(profile_path, "---\nname: supervised-delivery-reviewer\n"
                         "description: Read-only evidence reviewer\ntools:\n  - Read\n  - Grep\n  - Glob\n"
                         "disallowedTools:\n  - Shell\n  - Write\n  - Edit\n  - MultiEdit\n  - Agent\n"
                         "  - MCP\n  - WebSearch\n  - FetchURL\n---\nRead only the supplied evidence and repository.\n")
            command = list(reviewer["command"]) + [
                "--agent-file", profile_path, "-p", prompt_argument(prompt, prompt_path, f"reviewer {reviewer_id}"),
                "--output-format", "stream-json", "--add-dir", self.state_dir,
                "--model", reviewer.get("model_alias", reviewer["model"])]
        else:
            reviewer_pi_session_dir = os.path.join(self.state_dir, "pi-sessions", f"reviewer-{reviewer_id}")
            os.makedirs(reviewer_pi_session_dir, mode=0o700, exist_ok=True)
            reviewer_pi_session_id = str(uuid.uuid4())
            command = list(reviewer["command"]) + _pi_common_flags(reviewer)
            if mode == "one_shot":
                command += ["--no-tools", "--no-mcp"]
            else:
                command += ["--tools", "read,grep,find,ls", "--no-mcp"]
            command += ["--session-dir", reviewer_pi_session_dir, "--session-id", reviewer_pi_session_id]
            stdin_text = prompt
        binding = {"checkpoint": checkpoint["number"], "attempt": attempt, "evidence_sha256": evidence_digest}
        intent = self.admit_call("reviewer", reviewer_id, directory, command, binding,
                                 protocol_retry=bool(force_new))
        self.state.setdefault("reviewer_intents", []).append(
            {"id": reviewer_id, "intent_id": intent["intent_id"],
             "directory": relative_path(directory, self.state_dir), "evidence_sha256": evidence_digest, "argv": command})
        self.save()
        before = self.snapshot_for(self.repository)
        self.begin_read_only(f"reviewer {reviewer_id}", before)

        def mark_started():
            intent["status"] = "started"
            self.save()

        result = run_process(command, self.repository, os.path.join(directory, "stdout.log"),
                             os.path.join(directory, "stderr.log"),
                             min(reviewer.get("timeout_seconds", 600), self.remaining_seconds()), stdin_text=stdin_text,
                             lock_fd=self.repository_lock.stream.fileno(), aux_path=output_path, on_start=mark_started,
                             start_marker=os.path.join(directory, "started"),
                             home=None if reviewer_cli == "pi" else reviewer["home"])
        if not os.path.isfile(input_path) or sha256_file(input_path) != evidence_digest:
            raise DeliveryError(f"reviewer {reviewer_id} evidence input changed during the call; its verdict is discarded")
        self.guard_unchanged(before, f"reviewer {reviewer_id}")
        self.end_read_only()
        verdict = None
        verdict_error = None
        if reviewer_cli == "codex":
            aux_output = result.pop("aux_output", b"")
            stage = "verdict"
            try:
                with open(os.path.join(directory, "stdout.log"), "rb") as stream:
                    stdout_bytes = stream.read()
                if result.get("output_truncated"):
                    thread_id, response = parse_codex_bytes(stdout_bytes, b"")
                    result["usage"] = response.get("usage")
                    raise DeliveryError(f"reviewer {reviewer_id} output exceeded its bounded capture")
                try:
                    thread_id, response = parse_codex_bytes(stdout_bytes, aux_output)
                except DeliveryError:
                    thread_id, response = parse_codex_bytes(stdout_bytes, b"")
                    result["usage"] = response.get("usage")
                    raise
                result["usage"] = response.get("usage")
                stage = "identity"
                if thread_id in self.state["reviewer_thread_ids"] or thread_id == self.state.get("executor_session_id"):
                    raise DeliveryError(f"reviewer {reviewer_id} reused a previous or executor thread")
                identity = verify_codex_rollout(thread_id, reviewer, self.repository)
                if identity.get("status") != "verified":
                    raise DeliveryError(f"reviewer {reviewer_id} rollout identity is unavailable")
                stage = "verdict"
                if result["exit_code"] == 0 and (response["is_error"] or not response["completed"]):
                    raise DeliveryError(f"reviewer {reviewer_id} needs one successful terminal Codex turn")
                aux_text = aux_output.decode("utf-8")
                if re.search(r"-----BEGIN [^-]*PRIVATE KEY-----", aux_text):
                    raise DeliveryError("reviewer verdict contains private key material and was discarded")
                stage = "verdict"
                candidate = self.parse_reviewer_candidate_text(aux_text, f"reviewer {reviewer_id}",
                                                              checkpoint, attempt, evidence_digest)
                candidate = self.validate_reviewer_verdict(candidate, current_evidence, checkpoint, attempt,
                                                          evidence_digest, mode, allowed_refs=allowed_refs)
                stage = "identity"
                try:
                    accepted_identity = verify_codex_rollout(thread_id, reviewer, self.repository)
                except DeliveryError as exc:
                    raise DeliveryError(f"reviewer {reviewer_id} identity changed between review and acceptance") from exc
                if accepted_identity.get("identity_sha256") != identity["identity_sha256"]:
                    raise DeliveryError(f"reviewer {reviewer_id} identity changed between review and acceptance")
                candidate["thread_id"] = thread_id
                candidate["identity_sha256"] = identity["identity_sha256"]
                self.state["reviewer_thread_ids"].append(thread_id)
                verdict = candidate
                result["thread_id"] = thread_id
                result["reviewer_identity"] = identity
                result["delegation_metrics"] = codex_delegation_metrics(
                    identity["path"], os.path.join(directory, "stdout.log"), response.get("usage"), result["duration_seconds"])
                result["usage"] = response.get("usage")
            except (DeliveryError, UnicodeDecodeError) as exc:
                verdict = None
                verdict_error = str(exc)
                result["identity_error"] = stage == "identity"
                if "thread_id" in locals() and isinstance(thread_id, str):
                    result["thread_id"] = thread_id
                    try:
                        result["reviewer_identity"] = verify_codex_rollout(thread_id, reviewer, self.repository)
                    except DeliveryError:
                        pass
        elif reviewer_cli == "kimi":
            verdict, verdict_error = self._reviewer_kimi_verdict(
                reviewer, reviewer_id, directory, result, current_evidence, checkpoint, attempt, evidence_digest, mode,
                allowed_refs=allowed_refs)
        else:
            verdict, verdict_error = self._reviewer_pi_verdict(
                reviewer, reviewer_id, directory, result, current_evidence, checkpoint, attempt, evidence_digest,
                reviewer_pi_session_dir, reviewer_pi_session_id, mode, allowed_refs=allowed_refs)
        result.update({"id": reviewer_id, "argv": command, "cwd": self.repository,
                       "stdout": relative_path(directory, self.state_dir) + "/stdout.log",
                       "stderr": relative_path(directory, self.state_dir) + "/stderr.log",
                       "verdict": verdict, "verdict_error": verdict_error})
        result["stdout_sha256"] = sha256_file(os.path.join(directory, "stdout.log"))
        result["stderr_sha256"] = sha256_file(os.path.join(directory, "stderr.log"))
        atomic_json(os.path.join(directory, "process.json"), result)
        self.complete_intent(intent, result, save=False)
        self.event("reviewer_turn", reviewer=reviewer_id, exit_code=result["exit_code"],
                   verdict=verdict["verdict"] if verdict else "invalid", log=relative_path(directory, self.state_dir))
        self.save()
        return result

    def review_phase(self, checkpoint):
        active = self.state["active_attempt"]
        evidence_path = os.path.join(self.state_dir, active["evidence"])
        if sha256_file(evidence_path) != active["evidence_sha256"]:
            raise DeliveryError("published evidence changed before independent review")
        current_hash = hashlib.sha256(json_text(self.snapshot_for(self.repository)).encode("utf-8")).hexdigest()
        if current_hash != active["evidence_tree_sha256"]:
            self.invalidate_active_evidence()
            self.state["phase"] = "checks"
            self.event("review_evidence_invalidated", checkpoint=checkpoint["number"])
            self.save()
            return
        completed = {review["id"] for review in active["reviews"]}
        if not completed:
            current = load_json(evidence_path)
            if "review_bundle" not in current:
                if self.write_evidence(checkpoint) is None:
                    return
                evidence_path = os.path.join(self.state_dir, active["evidence"])
        if int(self.policy("verdict_format")) != 2:
            for reviewer in self.contract["reviewers"]:
                if reviewer["id"] in completed:
                    continue
                evidence_path = os.path.join(self.state_dir, active["evidence"])
                review = self.review_turn(reviewer, checkpoint, active["number"], evidence_path)
                active["reviews"].append(review)
                if self.write_evidence(checkpoint) is None:
                    return
                self.save()
            if self.write_evidence(checkpoint) is None:
                return
            self.state["phase"] = "evaluate"
            self.save()
            return

        retries_map = active.setdefault("protocol_retries", {})
        modes_map = active.setdefault("reviewer_modes", {})
        errors_log = active.setdefault("protocol_errors", [])
        for reviewer in self.contract["reviewers"]:
            reviewer_id = reviewer["id"]
            if reviewer_id in completed:
                continue
            default_mode = reviewer.get("review_mode", "interactive")
            review = None
            retry_feedback = None
            force_new = False
            while True:
                mode = modes_map.get(reviewer_id, default_mode)
                evidence_path = os.path.join(self.state_dir, active["evidence"])
                if not force_new and mode == default_mode:
                    review = self.review_turn(reviewer, checkpoint, active["number"], evidence_path)
                else:
                    review = self.review_turn(reviewer, checkpoint, active["number"], evidence_path,
                                              force_new=force_new, retry_feedback=retry_feedback, mode_override=mode)
                verdict = review.get("verdict") if isinstance(review.get("verdict"), dict) else None
                verdict_error = review.get("verdict_error")
                if review.get("identity_error") and verdict is None:
                    active["reviews"].append(review)
                    self.write_evidence(checkpoint)
                    self.save()
                    raise DeliveryError(verdict_error or "reviewer identity verification failed")
                if verdict is not None and not verdict_error and verdict.get("verdict") in ("pass", "reject"):
                    active["reviews"].append(review)
                    if self.write_evidence(checkpoint) is None:
                        return
                    self.save()
                    break
                if verdict is not None and not verdict_error and verdict.get("verdict") == "needs_evidence":
                    outcome_kind = "needs_evidence"
                    detail = verdict.get("summary") or "reviewer requested missing evidence"
                    missing_items = copy.deepcopy(verdict.get("missing_evidence") or [])
                    diagnostic = {"reviewer_id": reviewer_id, "kind": "needs_evidence",
                                  "detail": detail[:2000], "missing_evidence": missing_items[:20]}
                    if mode == "one_shot":
                        modes_map[reviewer_id] = "interactive"
                        note = "Switched to interactive mode with Read/Grep/Glob tools: read the needed files directly and return valid JSON."
                    else:
                        note = "Use available tools to inspect requestable files and return pass/reject, or needs_evidence only if truly unreadable."
                    retry_feedback = json.dumps({"missing_evidence": missing_items, "summary": detail},
                                                ensure_ascii=False) + "\n" + note
                else:
                    outcome_kind = "format"
                    detail = verdict_error or "reviewer returned an invalid or unsupported verdict"
                    diagnostic = {"reviewer_id": reviewer_id, "kind": "format", "detail": detail[:2000]}
                    retry_feedback = detail + ("\nOutput ONE JSON object with exact required keys and observation.reference "
                                               "copied verbatim from ALLOWED OBSERVATION REFERENCES.")
                errors_log.append(diagnostic)
                if len(errors_log) > 20:
                    del errors_log[:-20]
                count = retries_map.get(reviewer_id, 0)
                if count >= 2:
                    owner_kind = "reviewer_evidence_blocked" if outcome_kind == "needs_evidence" \
                        else "reviewer_protocol_failed"
                    missing = (verdict or {}).get("missing_evidence") if outcome_kind == "needs_evidence" else []
                    self.state["phase"] = "awaiting_owner"
                    self.state["status"] = "awaiting_owner"
                    self.state["pending_owner_action"] = {
                        "kind": owner_kind, "reviewer_id": reviewer_id, "detail": detail,
                        "missing_evidence": copy.deepcopy(missing or [])}
                    self.event("reviewer_protocol_owner_stop", reviewer=reviewer_id,
                               reason=owner_kind, detail=detail[:2000])
                    self.save()
                    return
                retries_map[reviewer_id] = count + 1
                self.save()
                force_new = True
        if self.write_evidence(checkpoint) is None:
            return
        self.state["phase"] = "evaluate"
        self.save()

    def max_attempts_per_checkpoint(self):
        return self.contract["budgets"].get("max_attempts_per_checkpoint", 3)

    def build_deterministic_correction(self, active, evidence):
        lines = ["Deterministic verification rejected this attempt without reviewer or controller calls. "
                 "Fix ALL causes below in the same stage and rerun the checks before finishing:"]

        def log_excerpt(relative):
            if not relative:
                return ""
            path = os.path.join(self.state_dir, relative)
            ensure_inside(path, self.state_dir, "check log")
            try:
                size = os.path.getsize(path)
                with open(path, "rb") as stream:
                    if size > 65536:
                        stream.seek(size - 65536)
                    data = stream.read(65536)
            except OSError:
                return ""
            text = redact_text(data.decode("utf-8", "replace"))
            nonempty = [line for line in text.splitlines() if line.strip()][-40:]
            return "\n".join(nonempty)[-4000:]

        if active.get("executor_failure"):
            lines.append(f"- executor failure: {active['executor_failure']}")
        rollout_status = (evidence.get("rollout_identity") or {}).get("status")
        if rollout_status != "verified":
            lines.append(f"- rollout identity status is {rollout_status!r}, expected 'verified'")
        for lane in active.get("lanes") or []:
            lane_status = (lane.get("rollout_identity") or {}).get("status")
            if lane_status != "verified" or lane.get("executor_failure"):
                lines.append(f"- parallel lane {lane.get('lane_index', lane.get('index'))} failure: "
                             f"{lane.get('executor_failure') or 'rollout status ' + str(lane_status)}")
        excerpts = []
        for item in active.get("checks") or []:
            if item.get("exit_code") != 0:
                lines.append(f"- check {item.get('id')} exited {item.get('exit_code')} (expected 0)")
                for stream_name in ("stdout", "stderr"):
                    excerpt = log_excerpt(item.get(stream_name))
                    if excerpt:
                        excerpts.append(f"  {stream_name} tail ({item.get('id')}):\n{excerpt}")
        for item in active.get("artifacts") or []:
            if not item.get("exists"):
                lines.append(f"- missing required artifact: {item.get('path')}")
        for failure in active.get("required_change_failures") or []:
            lines.append(utf8_byte_prefix(f"- required_change failure: {failure}", 2000))
        if not active.get("required_change_failures"):
            for item in evidence.get("required_changes") or []:
                if not item.get("pass"):
                    lines.append(utf8_byte_prefix(f"- required_change failure: {item.get('path')}: {item.get('reason')}", 2000))
        violations = active.get("deterministic_review_violations")
        if violations is None:
            violations = (evidence.get("deterministic_review") or {}).get("violations") or []
        for violation in violations:
            lines.append(utf8_byte_prefix(f"- deterministic_review violation: {violation}", 2000))
        if len(lines) == 1 and not excerpts:
            for failure in evidence.get("failures") or []:
                lines.append(utf8_byte_prefix(f"- {failure}", 2000))
        if len(lines) == 1 and not excerpts:
            lines.append("- base_ok is false; inspect published evidence and logs.")
        budget = 32000
        selected = [utf8_byte_prefix("\n".join(lines), budget)]
        used = len(selected[0].encode("utf-8"))
        for excerpt in excerpts:
            remaining = budget - used - 1
            if remaining <= 0:
                break
            piece = utf8_byte_prefix(excerpt, min(remaining, 6000))
            if not piece or used + len(piece.encode("utf-8")) + 1 > budget:
                continue
            selected.append(piece)
            used += len(piece.encode("utf-8")) + 1
        return "\n".join(selected)

    def record_product_rejection(self, checkpoint, evidence_sha256, correction, decision_source):
        unresolved = next((item for item in self.state.get("intents", [])
                           if item.get("external")
                           and item.get("status") in ("intended", "started", "reconciliation_required")
                           and not self.retry_allowed(item["directory"])), None)
        if unresolved is not None:
            raise DeliveryError(f"owner reconciliation is required for unresolved external intent "
                                f"{unresolved['intent_id']}; no new external call will be made")
        active = self.state["active_attempt"]
        evidence = self.state.get("current_evidence_document")
        if evidence is None or self.state.get("current_evidence") != active.get("evidence"):
            evidence = load_json(os.path.join(self.state_dir, self.state["current_evidence"]))
        correction = correction if isinstance(correction, str) and correction.strip() \
            else self.correction_for(evidence, {})
        attempt = {"number": active["number"], "decision": "rejected",
                   "evidence": self.state["current_evidence"], "evidence_sha256": evidence_sha256,
                   "tree_sha256": evidence.get("tree_sha256") or active.get("evidence_tree_sha256"),
                   "review_summary": attempt_review_summary(evidence),
                   "correction": correction, "decision_source": decision_source}
        next_state = copy.deepcopy(self.state)
        next_state["checkpoints"][-1]["attempts"].append(attempt)
        next_state.update({"active_attempt": None, "pending_correction": correction,
                           "pending_controller_decision": None})
        if attempt["number"] >= self.max_attempts_per_checkpoint():
            next_state.update({"phase": "executor", "status": "blocked_budget",
                               "pending_owner_action": {
                                   "kind": "budget_amendment", "budget": "max_attempts_per_checkpoint",
                                   "used": str(attempt["number"]), "required": str(attempt["number"] + 1)}})
        else:
            next_state.update({"phase": "executor", "status": "awaiting_correction"})
        self.state = next_state
        self.event("checkpoint_rejected", checkpoint=checkpoint["number"], attempt=attempt["number"],
                   decision_source=decision_source, correction=correction)
        self.save()

    def correction_for(self, evidence, response):
        if response.get("action") == "fail":
            active = self.state["active_attempt"]
            unmet = [item for item in evidence.get("required_changes", []) if not item["pass"]]
            detail = response["reason"]
            if unmet:
                detail += "; unmet required_changes: " + "; ".join(item["path"] + ": " + item["reason"] for item in unmet)
            attempt = {"number": active["number"], "decision": "failed", "evidence": self.state["current_evidence"],
                       "evidence_sha256": active["evidence_sha256"], "tree_sha256": evidence["tree_sha256"],
                       "review_summary": attempt_review_summary(evidence),
                       "correction": detail, "unmet_items": unmet}
            self.state["checkpoints"][-1]["attempts"].append(attempt)
            self.state.update({"pending_controller_decision": None, "pending_correction": None,
                               "phase": "failed", "status": "failed"})
            self.event("checkpoint_failed", checkpoint=self.state["current_checkpoint"], reason=detail)
            self.save()
            raise DeliveryError(detail)
        if response.get("action") == "reject":
            return response["correction"]
        failures = "; ".join(evidence["failures"]) or "controller accepted without a verified executor attempt"
        evidence_path = os.path.join(self.state_dir, self.state["current_evidence"])
        return f"The checkpoint was rejected by deterministic verification. Inspect {evidence_path} and its logs. " \
               "Correct exactly these failures in the same stage, then rerun the relevant checks: " + failures

    def finish_accepted(self):
        if self.state["pending_completion"]:
            self.state["status"] = "completed"
            self.state["phase"] = "completed"
            self.state["completed_at"] = utcnow()
            summary_doc = session_summary(self.state, self.contract.get("task"), contract=self.contract)
            atomic_json(os.path.join(self.state_dir, "session-summary.json"), summary_doc)
            try:
                record_run_history(summary_doc, self.source_repository)
            except (DeliveryError, OSError) as exc:
                self.event("run_history_record_failed", error=str(exc))
        else:
            self.state["phase"] = "plan"
            self.state["status"] = "ready"
        self.state["pending_instruction"] = None
        self.state["pending_correction"] = None
        self.state["active_attempt"] = None
        self.save()

    def cleanup_stale_fifos(self):
        for intent in self.state.get("intents", []):
            for name in ("last-message.fifo", "verdict.fifo"):
                path = os.path.join(self.state_dir, intent["directory"], name)
                ensure_inside(path, self.state_dir, "stale verdict FIFO")
                if not os.path.lexists(path):
                    continue
                if not stat.S_ISFIFO(os.lstat(path).st_mode):
                    raise DeliveryError(f"transient verdict path is not a FIFO: {path}")
                os.unlink(path)

    def run_state_machine(self):
        if self.state["phase"] == "completed" or self.state["status"] == "completed":
            return 0
        if self.state["status"] == "failed":
            raise DeliveryError("saved run is failed; inspect report.md and logs before starting a new run")
        if self.state["status"] == "blocked_budget":
            raise BudgetExhausted("saved run needs an owner-confirmed budget amendment; use amend-budgets")
        if self.state["status"] == "awaiting_reconciliation":
            raise DeliveryError("run remains stopped by the owner's reconciliation decision")
        if self.state["status"] == "needs_input":
            return 5
        self.sync_intents()
        self.cleanup_stale_fifos()
        if self.state["phase"] == "awaiting_owner" or self.state["status"] == "awaiting_owner":
            return 5
        self.verify_interrupted_read_only()
        if self.state["phase"] == "executor" and self.state["active_attempt"] is not None \
                and not self.state["active_attempt"].get("parallel") \
                and self.retry_allowed(self.state["active_attempt"]["executor_log"]):
            self.state["active_attempt"] = None
        if self.state["phase"] == "executor" and self.state["active_attempt"] is not None \
                and not self.state["active_attempt"].get("parallel"):
            enforce_allowed(self.repository, self.baseline, self.contract["allowed_writes"], snapshot=self.snapshot_for)
            self.guard_git()
            marker = os.path.join(self.state_dir, self.state["active_attempt"]["executor_log"], "started")
            if os.path.isfile(marker):
                with open(marker, encoding="utf-8") as stream:
                    launch_state = stream.read()
                if launch_state == "started\n":
                    self.state["executor_started"] = True
                elif not self.state["executor_started"]:
                    raise DeliveryError("first executor spawn was interrupted before acknowledgement; "
                                        "owner reconciliation is required before choosing a new or resumed session")
            active = self.state["active_attempt"]
            directory = os.path.join(self.state_dir, active["executor_log"])
            process_path = os.path.join(directory, "process.json")
            if os.path.isfile(process_path):
                self.complete_executor_turn(checkpoint=self.state["checkpoints"][-1], directory=directory,
                                            result=load_json(process_path))
                self.event("executor_completion_recovered_without_repeating_stage")
            else:
                intent = self.intent_for(directory)
                if intent is not None and intent.get("status") in ("intended", "started", "reconciliation_required"):
                    raise DeliveryError(f"executor intent {intent['intent_id']} has an unknown outcome; "
                                        "owner reconciliation is required before any further call")
                for name in ("last-message.fifo", "last-message.txt"):
                    try:
                        os.unlink(os.path.join(directory, name))
                    except FileNotFoundError:
                        pass
                stdout_path = os.path.join(directory, "stdout.json")
                if os.path.isfile(stdout_path) and not self.state["executor_session_id"]:
                    try:
                        with open(stdout_path, "rb") as stream:
                            partial_events = [json.loads(line) for line in stream.read().decode("utf-8").splitlines() if line.strip()]
                        started = [event for event in partial_events if isinstance(event, dict) and event.get("type") == "thread.started"]
                        if len(started) == 1:
                            thread_id = started[0].get("thread_id")
                            if str(uuid.UUID(thread_id)) == thread_id.lower():
                                self.state["executor_session_id"] = thread_id
                    except (UnicodeDecodeError, json.JSONDecodeError, ValueError, AttributeError):
                        pass
                active["executor_failure"] = \
                    "previous executor turn was interrupted; evidence covers the actual partial workspace"
                active["required_change_results"] = evaluate_required_changes(
                    active.get("required_changes", self.state["checkpoints"][-1].get("required_changes", [])), self.baseline, self.repository)
                active["required_change_failures"] = [item["path"] + ": " + item["reason"]
                    for item in active["required_change_results"] if not item["pass"]]
                active["executor_stdout_sha256"] = optional_sha256_file(os.path.join(directory, "stdout.json"))
                active["executor_stderr_sha256"] = optional_sha256_file(os.path.join(directory, "stderr.log"))
                self.state["phase"] = "checks"
                self.event("executor_interruption_recovered_without_repeating_stage")
            self.save()
        self.state["status"] = "running"
        self.save()
        while True:
            if self.state.get("status") in ("blocked_budget", "awaiting_owner", "needs_input") \
                    or self.state.get("phase") in ("awaiting_owner",):
                return 5
            phase = self.state["phase"]
            if phase == "plan":
                decision = self.controller_decision("plan")
                self.state["pending_controller_decision"] = None
                if decision["action"] == "needs_authorization":
                    self.state["pending_owner_action"] = decision["required_action"]
                    self.state["phase"] = "awaiting_owner"
                    self.state["status"] = "awaiting_owner"
                    self.event("owner_authorization_required", action=decision["required_action"])
                    self.save()
                    return 5
                number = self.state["current_checkpoint"] + 1
                decision_stages = decision.get("stages") or []
                matrix_rows = list(decision.get("matrix_rows") or [])
                for stage in decision_stages:
                    for row_id in stage.get("matrix_rows") or []:
                        if row_id not in matrix_rows:
                            matrix_rows.append(row_id)
                checkpoint = {"number": number, "name": decision["checkpoint"], "instruction": decision["instruction"],
                              "final": decision["final"], "checks": decision["checks"], "artifacts": decision["artifacts"],
                              "attempts": [], "matrix_rows": matrix_rows}
                if len(decision_stages) > 1:
                    checkpoint["stages"] = copy.deepcopy(decision_stages)
                    checkpoint["parallel"] = True
                    checkpoint["required_changes"] = copy.deepcopy(decision.get("required_changes", []))
                next_state = copy.deepcopy(self.state)
                next_state["contract_matrix"] = merge_contract_matrix(
                    self.state.get("contract_matrix"), decision.get("contract_matrix"))
                next_state["checkpoints"].append(checkpoint)
                next_state.update({"current_checkpoint": number, "pending_instruction": decision["instruction"],
                                   "pending_correction": None, "phase": "executor"})
                self.state = next_state
                self.save()
                continue
            checkpoint = self.state["checkpoints"][-1]
            if phase == "applying":
                applied = load_json(os.path.join(self.state_dir, "applied.json"))
                self.recover_apply_journal(applied)
                accepted_attempt = checkpoint["attempts"][-1]
                if accepted_attempt.get("decision") != "accepted" \
                        or accepted_attempt.get("number") != self.state["active_attempt"]["number"] \
                        or accepted_attempt.get("evidence") != self.state["current_evidence"] \
                        or not isinstance(accepted_attempt.get("evidence_sha256"), str) \
                        or not isinstance(accepted_attempt.get("tree_sha256"), str):
                    raise DeliveryError("applying state has no matching accepted attempt")
                evidence_path = os.path.join(self.state_dir, self.state["current_evidence"])
                with open(evidence_path, "rb") as stream:
                    evidence_bytes = stream.read()
                if hashlib.sha256(evidence_bytes).hexdigest() != accepted_attempt["evidence_sha256"]:
                    raise DeliveryError("accepted evidence changed after the controller decision; nothing was applied")
                try:
                    evidence = json.loads(evidence_bytes.decode("utf-8"))
                except (UnicodeDecodeError, json.JSONDecodeError) as exc:
                    raise DeliveryError("accepted evidence is not valid UTF-8 JSON") from exc
                self.verify_evidence_logs(evidence)
                if (evidence.get("rollout_identity") or {}).get("status") != "verified":
                    raise DeliveryError("accepted evidence lacks verified Codex rollout identity; nothing was applied")
                self.verify_acceptance_identities(evidence)
                if evidence["tree_sha256"] != accepted_attempt["tree_sha256"]:
                    raise DeliveryError("accepted evidence names a different workspace tree; nothing was applied")
                self.apply_accepted(accepted_attempt["tree_sha256"])
                self.finish_accepted()
                if self.state["status"] == "completed":
                    return 0
                continue
            if phase == "executor":
                if checkpoint.get("parallel"):
                    self.parallel_executor_turn(checkpoint)
                else:
                    self.executor_turn(checkpoint, self.state["pending_instruction"], self.state["pending_correction"])
                continue
            if phase == "checks":
                self.checks_turn(checkpoint)
                continue
            if phase == "review":
                self.review_phase(checkpoint)
                continue
            if phase == "evaluate":
                active = self.state["active_attempt"]
                evidence_path = os.path.join(self.state_dir, self.state["current_evidence"])
                with open(evidence_path, "rb") as stream:
                    evidence_bytes = stream.read()
                evidence_sha256 = hashlib.sha256(evidence_bytes).hexdigest()
                if evidence_sha256 != active["evidence_sha256"]:
                    raise DeliveryError("published evidence changed before controller evaluation")
                try:
                    evidence = json.loads(evidence_bytes.decode("utf-8"))
                except (UnicodeDecodeError, json.JSONDecodeError) as exc:
                    raise DeliveryError("published evidence is not valid UTF-8 JSON") from exc
                self.verify_evidence_logs(evidence)
                current = self.snapshot_for(self.repository)
                current_hash = hashlib.sha256(json_text(current).encode("utf-8")).hexdigest()
                if current_hash != evidence["tree_sha256"]:
                    self.invalidate_active_evidence()
                    self.state["phase"] = "checks"
                    self.event("stale_evidence_invalidated", checkpoint=checkpoint["number"])
                    self.save()
                    continue
                if self.policy("controller_review_policy") == "aggregate":
                    accepted = bool(evidence.get("deterministic_ok")) \
                        and (evidence.get("rollout_identity") or {}).get("status") == "verified"
                    if accepted:
                        attempt = {"number": active["number"], "decision": "accepted",
                                   "evidence": self.state["current_evidence"],
                                   "evidence_sha256": evidence_sha256, "tree_sha256": evidence["tree_sha256"],
                                   "review_summary": attempt_review_summary(evidence),
                                   "decision_source": "gate_aggregate"}
                        next_state = copy.deepcopy(self.state)
                        next_state["active_attempt"]["accepted_records"] = copy.deepcopy(current)
                        next_state["checkpoints"][-1]["attempts"].append(attempt)
                        next_state.update({"pending_controller_decision": None,
                                           "pending_completion": bool(checkpoint["final"]), "phase": "applying"})
                        self.state = next_state
                        self.event("checkpoint_accepted", checkpoint=checkpoint["number"], attempt=attempt["number"])
                        self.save()
                        continue
                    lines = []
                    for review in active.get("reviews", []):
                        verdict = review.get("verdict")
                        if not isinstance(verdict, dict) or verdict.get("verdict") != "reject":
                            continue
                        reviewer_lines = []
                        for finding in verdict.get("findings") or []:
                            if isinstance(finding, dict):
                                reviewer_lines.append(
                                    f"[{finding.get('id')}] ({finding.get('severity')}, {finding.get('spec_ref')}, "
                                    f"{finding.get('file')}): {finding.get('expected')} -> {finding.get('actual')}; "
                                    f"fix: {finding.get('minimal_fix')}")
                            else:
                                reviewer_lines.append(str(finding))
                        if reviewer_lines:
                            lines.append(f"Reviewer {review.get('id')}: {verdict.get('summary', '')}".rstrip())
                            lines.extend("- " + item for item in reviewer_lines)
                    if not lines:
                        lines = list(evidence.get("failures") or [])
                        lines.extend((evidence.get("deterministic_review") or {}).get("violations") or [])
                    if not lines:
                        lines.append(self.correction_for(evidence, {}))
                    bounded_lines = [utf8_byte_prefix(str(line), 1200) for line in lines]
                    correction = utf8_byte_prefix("\n".join(bounded_lines), 32000)
                    self.record_product_rejection(checkpoint, evidence_sha256, correction,
                                                  "reviewer_reject_aggregate")
                    continue
                decision = self.controller_decision("evaluate", evidence, evidence_sha256)
                if sha256_file(evidence_path) != evidence_sha256:
                    raise DeliveryError("evidence changed during controller evaluation; its decision was not applied")
                self.verify_evidence_logs(evidence)
                if decision["action"] == "needs_authorization":
                    required_action = decision["required_action"]
                    next_state = copy.deepcopy(self.state)
                    next_state["checkpoints"][-1]["attempts"].append(
                        {"number": active["number"], "decision": "awaiting_owner",
                         "evidence": self.state["current_evidence"], "required_action": required_action})
                    next_state.update({"pending_owner_action": required_action, "pending_controller_decision": None,
                                       "phase": "awaiting_owner", "status": "awaiting_owner"})
                    self.state = next_state
                    self.event("owner_authorization_required", checkpoint=checkpoint["number"], action=required_action)
                    self.save()
                    return 5
                accepted = decision["action"] == "accept" and evidence["deterministic_ok"] \
                    and (evidence.get("rollout_identity") or {}).get("status") == "verified"
                if accepted and decision["done"] and not checkpoint["final"]:
                    diagnostic = self.write_diagnostic("invalid_controller_decision", {
                        "reason": "controller declared completion for a non-final stage",
                        "checkpoint": checkpoint["number"], "attempt": active["number"],
                        "evidence": self.state["current_evidence"],
                        "intent_id": self.state["next_intent_id"] - 1})
                    raise ControllerDecisionError("controller declared completion for a non-final stage",
                                                  self.state["next_intent_id"] - 1, diagnostic)
                self.state["pending_controller_decision"] = None
                attempt = {"number": active["number"], "decision": "accepted" if accepted else "rejected",
                           "evidence": self.state["current_evidence"], "evidence_sha256": evidence_sha256,
                           "tree_sha256": evidence["tree_sha256"],
                           "review_summary": attempt_review_summary(evidence)}
                if accepted:
                    next_state = copy.deepcopy(self.state)
                    next_state["active_attempt"]["accepted_records"] = copy.deepcopy(current)
                    next_state["checkpoints"][-1]["attempts"].append(attempt)
                    next_state.update({"pending_completion": decision["done"], "phase": "applying"})
                    self.state = next_state
                    self.event("checkpoint_accepted", checkpoint=checkpoint["number"], attempt=attempt["number"])
                else:
                    if decision["action"] == "fail":
                        self.correction_for(evidence, decision)
                    correction = self.correction_for(evidence, decision)
                    self.record_product_rejection(checkpoint, evidence_sha256, correction, "controller_reject")
                    continue
                self.save()
                continue
            raise DeliveryError(f"unknown saved phase: {phase}")

    def verify_budget_amendment_safety(self, state):
        self.state = state
        self.baseline = load_json(os.path.join(self.state_dir, "baseline.json"))
        self.guard_secret_files("budget amendment")
        applied_path = os.path.join(self.state_dir, "applied.json")
        applied = load_json(applied_path) if os.path.isfile(applied_path) else self.baseline
        preflight = load_json(os.path.join(self.state_dir, "preflight.json"))
        expected_git = {key: preflight[key] for key in GIT_STATE_KEYS}
        if self.snapshot_for(self.source_repository) != applied or git_state(self.source_repository) != expected_git:
            raise DeliveryError("original repository differs from the applied baseline; budget amendment is unsafe")
        enforce_allowed(self.repository, self.baseline, self.contract["allowed_writes"], snapshot=self.snapshot_for)
        if git_state(self.repository) != expected_git:
            raise DeliveryError("workspace Git state differs from the saved baseline; budget amendment is unsafe")
        active = state.get("active_attempt")
        if active and active.get("evidence_tree_sha256"):
            current_hash = hashlib.sha256(json_text(self.snapshot_for(self.repository)).encode("utf-8")).hexdigest()
            if current_hash != active["evidence_tree_sha256"]:
                raise DeliveryError("workspace differs from the active evidence; budget amendment is unsafe")

    def shared_lock_path(self, create=True):
        home = pwd.getpwuid(os.getuid()).pw_dir
        directory = os.path.join(home, ".local", "state", "supervised-delivery", "locks")
        if create:
            os.makedirs(directory, mode=0o700, exist_ok=True)
        identity = hashlib.sha256(self.source_repository.encode("utf-8", "surrogateescape")).hexdigest()
        return os.path.join(directory, identity + ".lock")

    def run(self):
        with FileLock(self.shared_lock_path()) as repository_lock:
            self.repository_lock = repository_lock
            with FileLock(os.path.join(self.state_dir, "run.lock")) as run_lock:
                self.run_lock = run_lock
                try:
                    self.initialize()
                    return self.run_state_machine()
                except KeyboardInterrupt:
                    error = Interrupted("interrupted while the launcher was active")
                    if self.state is not None:
                        if self.state.get("phase") == "completed" or self.state.get("status") == "completed":
                            self.state.update({"phase": "completed", "status": "completed"})
                        elif self.state.get("phase") == "awaiting_owner" or self.state.get("status") == "awaiting_owner":
                            self.state.update({"phase": "awaiting_owner", "status": "awaiting_owner"})
                        else:
                            self.state["status"] = "interrupted"
                        self.event("interrupted", reason=str(error))
                        self.save()
                    raise error
                except (Interrupted, DeliveryError) as exc:
                    if isinstance(exc, Interrupted) and self.state is not None:
                        try:
                            self.verify_interrupted_read_only()
                        except DeliveryError as violation:
                            self.state["status"] = "failed"
                            self.event("failed", reason=str(violation))
                            self.save()
                            raise violation
                    if self.state is not None and self.state["status"] != "completed":
                        if isinstance(exc, ControllerDecisionError):
                            self.state["status"] = "needs_input"
                            self.state["pending_owner_action"] = {
                                "kind": "invalid_controller_decision", "intent_id": exc.intent_id,
                                "diagnostic": exc.reason}
                            self.event("invalid_controller_decision", intent_id=exc.intent_id,
                                       diagnostic=exc.reason)
                        elif isinstance(exc, BudgetExhausted):
                            self.state["status"] = "blocked_budget"
                            self.state["pending_owner_action"] = {
                                "kind": "budget_amendment", "budget": exc.budget_key,
                                "used": exc.used, "required": exc.required}
                        elif isinstance(exc, ScopeOwnerStop):
                            self.save()
                            raise
                        else:
                            self.state["status"] = "interrupted" if isinstance(exc, Interrupted) else "failed"
                        self.event("interrupted" if isinstance(exc, Interrupted) else "failed", reason=str(exc))
                        self.save()
                    raise
                except (OSError, subprocess.CalledProcessError) as exc:
                    if self.state is not None:
                        self.state["status"] = "failed"
                        try:
                            self.event("failed", reason=str(exc))
                            self.save()
                        except OSError:
                            pass
                    raise DeliveryError(f"local file or process operation failed: {exc}") from exc


def light_git_state(repo_path):
    def file_hash(p):
        return sha256_file(p) if os.path.isfile(p) else None

    return {
        "branch": repo_branch_name(repo_path),
        "head_sha": repo_head_commit(repo_path),
        "index_sha256": file_hash(git_path(repo_path, "index")),
        "config_sha256": file_hash(git_path(repo_path, "config")),
        "packed_refs_sha256": file_hash(git_path(repo_path, "packed-refs")),
    }


def repo_branch_name(repo_path):
    result = local_process(["git", "-C", repo_path, "rev-parse", "--abbrev-ref", "HEAD"], check=False)
    if result.returncode != 0:
        return ""
    return result.stdout.decode("utf-8", "surrogateescape").strip()


def repo_head_commit(repo_path):
    result = local_process(["git", "-C", repo_path, "rev-parse", "--verify", "HEAD"], check=False)
    if result.returncode != 0:
        return None
    return result.stdout.decode("ascii", "replace").strip() or None


def repo_status_porcelain(repo_path):
    result = local_process(["git", "-C", repo_path, "status", "--porcelain=v1", "-z", "--untracked-files=all"],
                           check=False)
    if result.returncode != 0:
        raise DeliveryError(f"git status failed for repository {repo_path}")
    return result.stdout.decode("utf-8", "surrogateescape")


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


def scan_workspace_inventory(workspace_root, max_depth=1, workspace_config=None):
    workspace_config = workspace_config or {}
    found = {}

    def consider_dir(abs_path, rel):
        git_dir = os.path.join(abs_path, ".git")
        if os.path.islink(git_dir) or not (os.path.isdir(git_dir) or os.path.isfile(git_dir)):
            return False
        top = local_process(["git", "-C", abs_path, "rev-parse", "--show-toplevel"], check=False)
        if top.returncode != 0:
            return False
        resolved_top = os.path.realpath(top.stdout.decode("utf-8", "surrogateescape").strip())
        if resolved_top != os.path.realpath(abs_path):
            return False
        if rel not in found:
            found[rel] = {
                "path": rel, "repo_id": rel, "branch": repo_branch_name(abs_path),
                "head_sha": repo_head_commit(abs_path), "status": repo_status_porcelain(abs_path),
                "git": light_git_state(abs_path), "excluded": excluded_repo_rel(rel, workspace_config),
            }
        return True

    frontier = []
    with os.scandir(workspace_root) as entries:
        level_one = sorted((e for e in entries if not e.name.startswith(".")), key=lambda e: e.name)
    for entry in level_one:
        if not entry.is_dir(follow_symlinks=False) or excluded_dir_rel(rel=entry.name, name=entry.name, workspace_config=workspace_config):
            continue
        abs_p = os.path.join(workspace_root, entry.name)
        rel = entry.name
        is_repo = consider_dir(abs_p, rel)
        if not is_repo:
            frontier.append((abs_p, rel))

    depth = 1
    while frontier and depth < max_depth:
        next_frontier = []
        for abs_p, rel in frontier:
            if excluded_repo_rel(rel, workspace_config):
                continue
            try:
                with os.scandir(abs_p) as entries:
                    children = sorted((e for e in entries if not e.name.startswith(".")), key=lambda e: e.name)
            except OSError:
                continue
            for child in children:
                child_rel = rel + "/" + child.name
                if excluded_dir_rel(child_rel, child.name, workspace_config):
                    continue
                if child.is_dir(follow_symlinks=False):
                    child_abs = os.path.join(abs_p, child.name)
                    is_repo = consider_dir(child_abs, child_rel)
                    if not is_repo and depth + 1 < max_depth:
                        next_frontier.append((child_abs, child_rel))
        frontier = next_frontier
        depth += 1
    return [found[key] for key in sorted(found)]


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


def topological_waves(repo_entries):
    names = [entry["repo"] for entry in repo_entries]
    if len(set(names)) != len(names):
        raise ContractError("scope contains duplicate repository entries")
    name_set = set(names)
    deps = {}
    for entry in repo_entries:
        raw_deps = entry.get("depends_on") or []
        unknown = sorted(set(raw_deps) - name_set)
        if unknown:
            raise ContractError(f"depends_on for {entry['repo']} references repos outside scope: {unknown}")
        if entry["repo"] in raw_deps:
            raise ContractError(f"repository depends on itself: {entry['repo']}")
        deps[entry["repo"]] = set(raw_deps)
    waves = []
    placed = set()
    remaining = set(names)
    while remaining:
        ready = sorted(r for r in remaining if deps[r] <= placed)
        if not ready:
            raise ContractError("depends_on graph contains a cycle: " + ", ".join(sorted(remaining)))
        waves.append(ready)
        placed.update(ready)
        remaining.difference_update(ready)
    return waves


def validate_allowed_write_patterns(patterns, label):
    if not isinstance(patterns, list) or not patterns:
        raise ContractError(f"{label} must be a non-empty array of glob strings")
    normalized = []
    for pattern in patterns:
        if not isinstance(pattern, str) or not pattern.strip():
            raise ContractError(f"{label} entries must be non-empty strings")
        validate_repository_path(pattern, label, glob=True)
        first_segment = pattern.split("/", 1)[0]
        if any(ch in first_segment for ch in "*?["):
            raise ContractError(f"{label} must use a literal first path segment: {pattern}")
        if secret_file_path(pattern) or pattern.startswith("~"):
            raise ContractError(f"{label} must not include secret or home paths: {pattern}")
        if pattern not in normalized:
            normalized.append(pattern)
    return normalized


def verify_evidence_item(item, workspace_root, inventory, default_repo_rel, label="evidence", workspace_config=None):
    if not isinstance(item, dict) or set(item) - {"path", "line", "symbol", "repo"}:
        raise ContractError(f"{label} must be an object with path and optional line, symbol, repo")
    if not isinstance(item.get("path"), str) or not item["path"].strip():
        raise ContractError(f"{label}.path must be a non-empty string")
    target_rel = resolve_repo_name(item["repo"], inventory) if "repo" in item else default_repo_rel
    if target_rel is None:
        raise ContractError(f"{label}.repo does not resolve to an inventoried repository: {item.get('repo')!r}")
    target_entry = next((e for e in inventory if e["path"] == target_rel), None)
    if (target_entry and target_entry.get("excluded")) \
            or (workspace_config is not None and excluded_repo_rel(target_rel, workspace_config)):
        raise ContractError(f"{label}.repo is an excluded repository: {target_rel}")
    repo_abs = os.path.realpath(os.path.join(workspace_root, target_rel))
    raw_path = item["path"].strip().replace("\\", "/")
    while raw_path.startswith("./"):
        raw_path = raw_path[2:]
    if raw_path.startswith(target_rel + "/"):
        candidates = [os.path.join(workspace_root, raw_path)]
    else:
        candidates = [os.path.join(repo_abs, raw_path), os.path.join(workspace_root, raw_path)]
    selected = None
    for candidate in candidates:
        if not os.path.lexists(candidate):
            continue
        real = os.path.realpath(candidate)
        try:
            ensure_inside(real, repo_abs, "evidence file")
        except DeliveryError:
            continue
        selected = (candidate, real)
        break
    if selected is None:
        raise ContractError(f"{label} file does not exist inside repository {target_rel}: {item['path']}")
    candidate, real = selected
    if os.path.islink(candidate):
        raise ContractError(f"{label} file must not be a symlink: {item['path']}")
    if not os.path.isfile(real):
        raise ContractError(f"{label} path is not a regular file: {item['path']}")
    rel_inner = os.path.relpath(real, repo_abs).replace(os.sep, "/")
    if secret_file_path(rel_inner):
        raise ContractError(f"{label} path is a secret file: {item['path']}")
    line = item.get("line")
    symbol = item.get("symbol")
    if line is not None and (type(line) is not int or line < 1):
        raise ContractError(f"{label}.line must be a positive integer")
    if symbol is not None and (not isinstance(symbol, str) or not symbol):
        raise ContractError(f"{label}.symbol must be a non-empty string")
    if line is not None or symbol is not None:
        size = os.path.getsize(real)
        if size > MAX_EVIDENCE_BYTES:
            raise ContractError(f"{label} file too large for line/symbol verification: {item['path']}")
        with open(real, "rb") as stream:
            raw = stream.read()
        try:
            text = raw.decode("utf-8")
        except UnicodeDecodeError as exc:
            raise ContractError(f"{label} file is not valid UTF-8: {item['path']}") from exc
        lines = text.splitlines()
        if line is not None:
            if line > len(lines):
                raise ContractError(f"{label}.line {line} exceeds file length {len(lines)} for {item['path']}")
            if symbol is not None and symbol not in lines[line - 1]:
                raise ContractError(f"{label}.symbol not found on line {line} of {item['path']}")
        elif symbol is not None and symbol not in text:
            raise ContractError(f"{label}.symbol not found in file {item['path']}")
    ws_rel = os.path.relpath(real, os.path.realpath(workspace_root)).replace(os.sep, "/")
    normalized = {"path": ws_rel, "repo": target_rel}
    if line is not None:
        normalized["line"] = line
    if symbol is not None:
        normalized["symbol"] = symbol
    return normalized


def normalize_spec_item_coverage(raw_items, required_items, inventory, label="spec_item_coverage"):
    items = raw_items or []
    if not isinstance(items, list):
        raise ContractError(f"{label} must be an array")
    required_set = set(required_items or [])
    normalized = []
    seen = set()
    for entry in items:
        if not isinstance(entry, dict) or not isinstance(entry.get("item"), str) or not entry["item"].strip():
            raise ContractError(f"{label} entries need a non-empty item string")
        item_key = entry["item"]
        if item_key in seen:
            raise ContractError(f"duplicate {label} entry for item: {item_key}")
        if required_set and item_key not in required_set:
            raise ContractError(f"{label} contains unexpected spec item not in required_coverage_spec_items: {item_key}")
        disposition = entry.get("disposition")
        if disposition not in ("covered", "not_applicable"):
            raise ContractError(f"{label} disposition must be covered or not_applicable for {item_key}")
        reason = entry.get("reason")
        if not isinstance(reason, str) or not reason.strip():
            raise ContractError(f"{label} reason must be non-empty for {item_key}")
        repos = entry.get("repos") or []
        if not isinstance(repos, list) or any(resolve_repo_name(r, inventory) is None for r in repos):
            raise ContractError(f"{label}.repos must resolve to inventoried repositories for {item_key}")
        normalized_repos = sorted({resolve_repo_name(r, inventory) for r in repos})
        if disposition == "covered" and entry.get("repos") is not None and not normalized_repos:
            raise ContractError(f"{label} covered row with empty repos is invalid for {item_key}")
        seen.add(item_key)
        normalized.append({"item": item_key, "disposition": disposition, "reason": reason.strip(),
                           "repos": normalized_repos})
    missing = sorted(required_set - seen)
    if missing:
        raise ContractError(f"{label} missing required spec items: {missing}")
    return sorted(normalized, key=lambda row: row["item"])


def validate_impact_map(document, workspace_root, inventory, workspace_config, check_ids):
    if not isinstance(document, dict):
        raise ContractError("discovery impact map must be a JSON object")
    allowed_top = {"summary", "repos", "spec_gaps", "spec_item_coverage", "contract_matrix", "checks"}
    if set(document) - allowed_top:
        raise ContractError(f"impact map has unsupported keys: {sorted(set(document) - allowed_top)}")
    summary_raw = document.get("summary")
    if summary_raw is not None and (not isinstance(summary_raw, str) or not summary_raw.strip()):
        raise ContractError("impact map summary must be a non-empty string when present")
    summary_text = summary_raw.strip() if isinstance(summary_raw, str) else ""
    top_checks = document.get("checks")
    if top_checks is not None and (not isinstance(top_checks, list) or not top_checks
                                   or any(not isinstance(c, str) or c not in check_ids for c in top_checks)):
        raise ContractError("impact map top-level checks must be a non-empty list of declared check IDs")
    raw_rows = document.get("repos")
    if not isinstance(raw_rows, list):
        raise ContractError("impact map repos must be an array")
    raw_gaps = document.get("spec_gaps", [])
    if not isinstance(raw_gaps, list):
        raise ContractError("spec_gaps must be an array when present")
    gaps = []
    for gap in raw_gaps:
        if not isinstance(gap, dict) or not isinstance(gap.get("question"), str) or not gap["question"].strip() \
                or set(gap) - {"id", "question"}:
            raise ContractError("each spec_gaps item must be {question} or {id, question} with non-empty strings")
        norm_gap = {"question": gap["question"].strip()}
        if "id" in gap:
            if not isinstance(gap["id"], str) or not gap["id"].strip():
                raise ContractError("spec_gaps id must be a non-empty string when present")
            norm_gap["id"] = gap["id"].strip()
        gaps.append(norm_gap)

    allowed_row_keys = {"repo", "disposition", "reason", "evidence", "allowed_writes", "expected_branch",
                        "base_branch", "depends_on", "checks", "notes", "instruction", "commit_title",
                        "no_changes_reason", "spec_items"}
    normalized_rows = []
    seen_repos = set()
    for row in raw_rows:
        if not isinstance(row, dict) or set(row) - allowed_row_keys:
            raise ContractError(f"impact map row keys invalid: {sorted(set(row) - allowed_row_keys) if isinstance(row, dict) else row}")
        rel = resolve_repo_name(row.get("repo"), inventory)
        if rel is None:
            raise ContractError(f"impact map row repo is not an inventoried repository: {row.get('repo')!r}")
        if rel in seen_repos:
            raise ContractError(f"impact map has duplicate row for repository: {rel}")
        seen_repos.add(rel)
        disposition = row.get("disposition")
        if disposition not in ("change", "not_required"):
            raise ContractError(f"disposition must be change or not_required for {rel}")
        reason = row.get("reason")
        if not isinstance(reason, str) or not reason.strip():
            raise ContractError(f"reason must be a non-empty string for {rel}")
        raw_ev = row.get("evidence")
        if not isinstance(raw_ev, list) or not raw_ev:
            raise ContractError(f"evidence must be a non-empty array for {rel}")
        evidence = [verify_evidence_item(ev, workspace_root, inventory, rel,
                                         label=f"evidence[{rel}]", workspace_config=workspace_config) for ev in raw_ev]
        if disposition == "not_required":
            item = {"repo": rel, "disposition": "not_required", "reason": reason.strip(), "evidence": evidence}
            if isinstance(row.get("no_changes_reason"), str) and row["no_changes_reason"].strip():
                item["no_changes_reason"] = row["no_changes_reason"].strip()
            normalized_rows.append(item)
            continue
        if excluded_repo_rel(rel, workspace_config) \
                or next(e for e in inventory if e["path"] == rel).get("excluded"):
            raise ContractError(f"excluded/dead repository cannot be marked change: {rel}")
        patterns = validate_allowed_write_patterns(row.get("allowed_writes"), f"allowed_writes[{rel}]")
        branch = row.get("expected_branch")
        if branch is not None and (not isinstance(branch, str) or not branch.strip()):
            raise ContractError(f"change row expected_branch must be a non-empty string when set for {rel}")
        base_branch = row.get("base_branch") or workspace_config.get("default_base_branch")
        if base_branch is not None and (not isinstance(base_branch, str) or not base_branch.strip()):
            raise ContractError(f"base_branch must be non-empty for {rel}")
        row_checks = row.get("checks")
        if row_checks is None:
            row_checks = list(top_checks) if top_checks else sorted(check_ids)[:1]
        if not isinstance(row_checks, list) or not row_checks \
                or any(not isinstance(c, str) or c not in check_ids for c in row_checks):
            raise ContractError(f"change row checks must be non-empty declared check IDs for {rel}")
        depends = row.get("depends_on") or []
        if not isinstance(depends, list) or any(not isinstance(d, str) or not d.strip() for d in depends):
            raise ContractError(f"depends_on must be an array of repo strings for {rel}")
        resolved_deps = []
        for dep in depends:
            dep_rel = resolve_repo_name(dep, inventory)
            if dep_rel is None:
                raise ContractError(f"depends_on entry does not resolve to an inventoried repo: {dep!r}")
            if dep_rel not in resolved_deps:
                resolved_deps.append(dep_rel)
        norm = {"repo": rel, "disposition": "change", "reason": reason.strip(), "evidence": evidence,
                "allowed_writes": patterns, "expected_branch": branch.strip() if branch else None,
                "checks": sorted(set(row_checks)), "depends_on": sorted(resolved_deps)}
        if base_branch:
            norm["base_branch"] = base_branch.strip()
        for optional_key in ("notes", "instruction", "commit_title", "no_changes_reason"):
            if optional_key in row:
                value = row[optional_key]
                if not isinstance(value, str) or not value.strip():
                    raise ContractError(f"{optional_key} must be a non-empty string when present for {rel}")
                if optional_key == "commit_title" and ("\n" in value or "\r" in value):
                    raise ContractError(f"commit_title must be single-line for {rel}")
                if optional_key == "commit_title" and (not value.isascii() or not re.search(r"[A-Za-z]", value)):
                    raise ContractError(f"commit_title must be an English ASCII string for {rel}")
                norm[optional_key] = value.strip()
        if "spec_items" in row:
            if not isinstance(row["spec_items"], list) or any(not isinstance(s, str) or not s.strip()
                                                             for s in row["spec_items"]):
                raise ContractError(f"spec_items must be non-empty strings for {rel}")
            norm["spec_items"] = list(dict.fromkeys(s.strip() for s in row["spec_items"]))
        normalized_rows.append(norm)

    map_row_repos = {r["repo"] for r in normalized_rows}
    for row in normalized_rows:
        if row["disposition"] == "change":
            missing_deps = sorted(d for d in (row.get("depends_on") or []) if d not in map_row_repos)
            if missing_deps:
                raise ContractError(f"depends_on targets missing from impact map rows for {row['repo']}: {missing_deps}")

    required_coverage = []
    for entry in workspace_config.get("required_coverage_repos") or []:
        resolved = resolve_repo_name(entry, inventory)
        if resolved is None:
            raise ContractError(f"required_coverage_repos entry not found in workspace inventory: {entry}")
        if resolved not in required_coverage:
            required_coverage.append(resolved)
    missing_repos = sorted(set(required_coverage) - seen_repos)
    if missing_repos:
        raise ContractError(f"impact map is missing required coverage repos: {missing_repos}")
    if not any(row["disposition"] == "change" for row in normalized_rows):
        raise ContractError("impact map must contain at least one repository with disposition change")

    spec_items_raw = document.get("spec_item_coverage") or []
    required_spec_items = workspace_config.get("required_coverage_spec_items") or []
    spec_items = normalize_spec_item_coverage(spec_items_raw, required_spec_items, inventory)
    matrix_rows = document.get("contract_matrix") or []
    if not isinstance(matrix_rows, list):
        raise ContractError("contract_matrix in impact map must be an array")
    for mrow in matrix_rows:
        if not isinstance(mrow, dict) or not set(CONTRACT_MATRIX_ROW_KEYS) <= set(mrow) \
                or not isinstance(mrow.get("id"), str) or not mrow["id"]:
            raise ContractError("each contract_matrix row needs all CONTRACT_MATRIX_ROW_KEYS and non-empty id")
    return {"summary": summary_text or f"Impact map covering {len(normalized_rows)} repositories",
            "repos": sorted(normalized_rows, key=lambda r: r["repo"]),
            "spec_gaps": gaps, "spec_item_coverage": spec_items, "contract_matrix": matrix_rows}


def normalize_assumptions(raw_items, label="assumptions"):
    if raw_items is None:
        return []
    if not isinstance(raw_items, list):
        raise ContractError(f"{label} must be an array of strings or question/answer objects")
    normalized = []
    seen = set()
    for item in raw_items:
        if isinstance(item, str) and item.strip():
            entry = {"question": item.strip(), "answer": item.strip()}
        elif isinstance(item, dict):
            question = item.get("question")
            answer = item.get("answer")
            if not isinstance(question, str) or not question.strip() \
                    or not isinstance(answer, str) or not answer.strip() \
                    or set(item) - {"id", "question", "answer"}:
                raise ContractError(f"{label} objects require non-empty question and answer strings")
            entry = {"question": question.strip(), "answer": answer.strip()}
            if "id" in item:
                if not isinstance(item["id"], str) or not item["id"].strip():
                    raise ContractError(f"{label} id must be non-empty when present")
                entry["id"] = item["id"].strip()
        else:
            raise ContractError(f"{label} entries must be non-empty strings or objects")
        key = (entry.get("id"), entry["question"], entry["answer"])
        if key not in seen:
            seen.add(key)
            normalized.append(entry)
    return normalized


def gaps_matched_by_assumptions(gaps, assumptions):
    unmatched = []
    for gap in gaps or []:
        found = False
        for assumption in assumptions:
            if assumption["question"] == gap["question"] \
                    or ("id" in assumption and "id" in gap and assumption["id"] == gap["id"]) \
                    or assumption["question"] == gap.get("id"):
                found = True
                break
        if not found:
            unmatched.append(gap.get("id") or gap["question"])
    return unmatched


def canonical_digest(payload):
    data = json.dumps(payload, ensure_ascii=False, sort_keys=True, separators=(",", ":")).encode("utf-8")
    return hashlib.sha256(data).hexdigest()


def build_normalized_scope(scope_doc, state, inventory, workspace_config, check_ids, expansion=False):
    if not isinstance(scope_doc, dict):
        raise ContractError("scope file must be a JSON object")
    allowed_top = {"repos", "assumptions", "spec_item_coverage", "spec_gap_policy", "rebaseline", "coverage_notes"}
    if set(scope_doc) - allowed_top:
        raise ContractError(f"scope file has unsupported keys: {sorted(set(scope_doc) - allowed_top)}")
    raw_repos = scope_doc.get("repos")
    if not isinstance(raw_repos, list) or not raw_repos:
        raise ContractError("scope repos must be a non-empty array")
    old_repos = {r["repo"]: copy.deepcopy(r) for r in (state.get("scope") or {}).get("repos") or []}
    merged = {rel: dict(entry) for rel, entry in old_repos.items()} if expansion else {}

    allowed_repo_keys = {"repo", "expected_branch", "base_branch", "allowed_writes", "checks", "depends_on",
                         "notes", "instruction", "commit_title", "no_changes_reason", "spec_items"}
    delta_rels = []
    for raw in raw_repos:
        if not isinstance(raw, dict) or set(raw) - allowed_repo_keys:
            raise ContractError("scope repo entry has unsupported keys")
        rel = resolve_repo_name(raw.get("repo"), inventory)
        if rel is None:
            raise ContractError(f"scope repo is not an inventoried git repository: {raw.get('repo')!r}")
        if excluded_repo_rel(rel, workspace_config) \
                or next(e for e in inventory if e["path"] == rel).get("excluded"):
            raise ContractError(f"excluded/dead repository cannot be added to scope: {rel}")
        if rel in delta_rels:
            raise ContractError(f"scope file lists repository twice: {rel}")
        delta_rels.append(rel)
        prior = merged.get(rel, {})
        branch = raw.get("expected_branch", prior.get("expected_branch"))
        if branch is None:
            inv_branch = next((e.get("branch") or "" for e in inventory if e["path"] == rel), "")
            inv_clean = inv_branch.strip()
            branch_norm = inv_clean if inv_clean and inv_clean != "HEAD" else None
        elif not isinstance(branch, str) or not branch.strip():
            raise ContractError(f"expected_branch must be a non-empty string for {rel}")
        else:
            branch_norm = None if branch.strip() == "HEAD" else branch.strip()
        base_branch = raw.get("base_branch", prior.get("base_branch") or workspace_config.get("default_base_branch") or "main")
        if not isinstance(base_branch, str) or not base_branch.strip():
            raise ContractError(f"base_branch must be a non-empty string for {rel}")
        patterns = raw.get("allowed_writes", prior.get("allowed_writes"))
        patterns = validate_allowed_write_patterns(patterns, f"allowed_writes[{rel}]")
        checks = raw.get("checks", prior.get("checks"))
        if not isinstance(checks, list) or not checks \
                or any(not isinstance(c, str) or c not in check_ids for c in checks):
            raise ContractError(f"checks must be non-empty declared check IDs for {rel}")
        merged_checks = sorted(set(checks) | (set(prior.get("checks") or []) if expansion and rel in old_repos else set()))
        merged_patterns = list(dict.fromkeys(
            (prior.get("allowed_writes") or []) + patterns)) if expansion and rel in old_repos else patterns
        raw_deps = raw.get("depends_on", prior.get("depends_on") or [])
        if not isinstance(raw_deps, list) or any(not isinstance(d, str) or not d.strip() for d in raw_deps):
            raise ContractError(f"depends_on must be an array of repo names for {rel}")
        deps = []
        for dep in raw_deps:
            dep_rel = resolve_repo_name(dep, inventory)
            if dep_rel is None:
                raise ContractError(f"depends_on repo not inventoried for {rel}: {dep!r}")
            if dep_rel not in deps:
                deps.append(dep_rel)
        entry = {"repo": rel, "expected_branch": branch_norm, "base_branch": base_branch.strip(),
                 "allowed_writes": merged_patterns, "checks": merged_checks, "depends_on": deps}
        for optional_key in ("notes", "instruction", "commit_title", "no_changes_reason"):
            value = raw.get(optional_key, prior.get(optional_key))
            if value is not None:
                if not isinstance(value, str) or not value.strip():
                    raise ContractError(f"{optional_key} must be non-empty string for {rel}")
                if optional_key == "commit_title" and ("\n" in value or "\r" in value):
                    raise ContractError(f"commit_title must be single-line for {rel}")
                if optional_key == "commit_title" and (not value.isascii() or not re.search(r"[A-Za-z]", value)):
                    raise ContractError(f"commit_title must be an English ASCII string for {rel}")
                entry[optional_key] = value.strip()
        if "spec_items" in raw or "spec_items" in prior:
            sitems = raw.get("spec_items", prior.get("spec_items") or [])
            if not isinstance(sitems, list) or any(not isinstance(s, str) or not s.strip() for s in sitems):
                raise ContractError(f"spec_items must be non-empty strings for {rel}")
            entry["spec_items"] = sorted(set(sitems))
        merged[rel] = entry

    all_repos = [merged[k] for k in sorted(merged)]
    all_names = {r["repo"] for r in all_repos}
    for entry in all_repos:
        unresolved = sorted(set(entry["depends_on"]) - all_names)
        if unresolved:
            raise ContractError(f"depends_on for {entry['repo']} references repos outside final scope: {unresolved}")
        entry["depends_on"] = sorted(entry["depends_on"])
    topological_waves(all_repos)

    if "assumptions" in scope_doc:
        new_assumptions = normalize_assumptions(scope_doc["assumptions"])
        if expansion:
            assumptions = normalize_assumptions((state.get("assumptions") or []) + new_assumptions)
        else:
            assumptions = new_assumptions
    else:
        assumptions = copy.deepcopy(state.get("assumptions") or []) if expansion else []

    spec_gap_policy = scope_doc.get("spec_gap_policy") or (
        state.get("spec_gap_policy") if expansion else None) or workspace_config["spec_gap_policy"]
    if spec_gap_policy not in ("proceed", "require_assumptions"):
        raise ContractError("spec_gap_policy must be proceed or require_assumptions")
    if spec_gap_policy == "require_assumptions":
        raw_policy_assumptions = scope_doc.get("assumptions")
        if isinstance(raw_policy_assumptions, list) \
                and any(isinstance(item, str) for item in raw_policy_assumptions):
            raise ContractError("spec_gap_policy=require_assumptions requires {question, answer} objects, not bare strings")
        unmatched = gaps_matched_by_assumptions(state.get("spec_gaps") or [], assumptions)
        if unmatched:
            raise ContractError(f"spec_gap_policy=require_assumptions but assumptions missing for gaps: {unmatched}")

    required_spec_items = workspace_config.get("required_coverage_spec_items") or []
    raw_spec_items = scope_doc.get("spec_item_coverage", state.get("spec_item_coverage") if expansion else
                                   (state.get("impact_map") or {}).get("spec_item_coverage"))
    spec_items = normalize_spec_item_coverage(raw_spec_items or [], required_spec_items, inventory)

    coverage_notes = copy.deepcopy(state.get("coverage_notes") or {})
    raw_notes = scope_doc.get("coverage_notes")
    if raw_notes is not None:
        if not isinstance(raw_notes, dict):
            raise ContractError("coverage_notes in scope file must be an object keyed by repo")
        for key, note in raw_notes.items():
            rel = resolve_repo_name(key, inventory)
            if rel is None or not isinstance(note, dict) or not isinstance(note.get("reason"), str) \
                    or not note["reason"].strip():
                raise ContractError(f"coverage_notes entry invalid for {key}")
            evidence = note.get("evidence") or []
            if not evidence or not isinstance(evidence, list):
                raise ContractError(f"coverage_notes evidence must be a non-empty array for {rel}")
            norm_ev = [verify_evidence_item(ev, state["workspace_root"], inventory, rel,
                                            label=f"coverage_notes[{rel}].evidence", workspace_config=workspace_config)
                       for ev in evidence]
            coverage_notes[rel] = {"reason": note["reason"].strip(), "evidence": norm_ev}

    scope_payload = {"repos": all_repos, "spec_item_coverage": spec_items}
    rebaseline = bool(scope_doc.get("rebaseline", False))
    target_version = int(state.get("scope_version") or 0) + 1
    digest_payload = {"scope": scope_payload, "assumptions": assumptions,
                      "coverage_notes": coverage_notes,
                      "spec_gap_policy": spec_gap_policy, "scope_version": target_version,
                      "spec_version": state.get("spec_version", 1), "rebaseline": rebaseline}
    return {"scope": scope_payload, "assumptions": assumptions, "spec_item_coverage": spec_items,
            "spec_gap_policy": spec_gap_policy, "coverage_notes": coverage_notes,
            "scope_version": target_version, "rebaseline": rebaseline,
            "scope_sha256": canonical_digest(digest_payload)}


def porcelain_paths(z_text):
    parts = [p for p in z_text.split("\0") if p]
    paths = []
    skip_next = False
    for part in parts:
        if skip_next:
            skip_next = False
            continue
        if len(part) > 3:
            xy = part[:2]
            if "R" in xy or "C" in xy:
                skip_next = True
            paths.append(part[3:].replace("\\", "/"))
    return sorted(set(paths))


def find_scope_violations(baseline_snap, current_snap, patterns):
    changes = changed_paths(baseline_snap, current_snap)
    ordinary = []
    hard = []

    def is_scope_violation(path):
        entry = current_snap.get(path) or {}
        if entry.get("type") == "dir" and baseline_snap.get(path) is None:
            if allowed(path, patterns):
                return False
            prefix = path + "/"
            return not any(c.startswith(prefix) and (current_snap.get(c) or {}).get("type") != "dir" for c in changes)
        return not allowed(path, patterns)

    for path in changes:
        entry = current_snap.get(path) or baseline_snap.get(path) or {}
        if contains_git_segment(path) or secret_file_path(path):
            hard.append(path)
        elif entry.get("type") in ("link", "dirlink"):
            hard.append(path)
        elif is_scope_violation(path):
            ordinary.append(path)
    return sorted(ordinary), sorted(hard)


def compute_workspace_coverage(state, workspace_root, inventory, baseline, current, repo_tree_hashes,
                               latest_checks, required_coverage_cfg, required_spec_items_cfg,
                               required_dod_checks=None):
    scope_repos = {r["repo"]: r for r in (state.get("scope") or {}).get("repos") or []}
    universe = set(scope_repos)
    unresolved_required = []
    for item in required_coverage_cfg or []:
        resolved = resolve_repo_name(item, inventory)
        if resolved is None:
            unresolved_required.append(item)
        else:
            universe.add(resolved)
    errors = [f"required coverage repo not inventoried: {r}" for r in sorted(unresolved_required)]
    impact_rows = {r["repo"]: r for r in (state.get("impact_map") or {}).get("repos") or []}
    notes = state.get("coverage_notes") or {}
    rows = []
    for rel in sorted(universe):
        prefix = rel + "/"
        changed_ws = sorted(
            k for k in set(baseline) | set(current)
            if k.startswith(prefix)
            and baseline.get(k) != current.get(k)
            and (current.get(k) or baseline.get(k) or {}).get("type") != "dir")
        scope_entry = scope_repos.get(rel) or {}
        branch = scope_entry.get("expected_branch") or next(
            (e.get("branch") for e in inventory if e["path"] == rel), "")
        row = {"service": rel, "repo": rel, "branch": branch,
               "from_branch": scope_entry.get("base_branch") or ""}
        if changed_ws:
            row["disposition"] = "changed"
            row["files"] = changed_ws
            green_checks = []
            for cid, result in sorted((latest_checks or {}).items()):
                if result.get("exit_code") == 0 and (result.get("repo_tree_hashes") or {}).get(rel) \
                        == (repo_tree_hashes or {}).get(rel):
                    green_checks.append(cid)
            row["green_checks"] = green_checks
            row["checks"] = [{"id": cid, "exit_code": 0} for cid in green_checks]
            required_for_repo = set(scope_entry.get("checks") or [])
            for dc in required_dod_checks or []:
                if not dc.get("repo") or resolve_repo_name(dc["repo"], inventory) == rel:
                    required_for_repo.add(dc["id"])
            missing_checks = sorted(required_for_repo - set(green_checks)) if scope_entry else []
            if missing_checks:
                errors.append(f"repo {rel} has non-current-green scope checks: {missing_checks}")
        else:
            note = notes.get(rel) or {}
            reason = note.get("reason") or scope_entry.get("no_changes_reason") \
                or (impact_rows.get(rel) or {}).get("no_changes_reason") or ""
            evidence = note.get("evidence") or (impact_rows.get(rel) or {}).get("evidence") or []
            verified_evidence = []
            if isinstance(reason, str) and reason.strip() and isinstance(evidence, list) and evidence:
                try:
                    verified_evidence = [verify_evidence_item(ev, workspace_root, inventory, rel,
                                                              label=f"coverage[{rel}]") for ev in evidence]
                except ContractError as exc:
                    errors.append(f"invalid coverage evidence for {rel}: {exc}")
            else:
                errors.append(f"unchanged/unscoped repo {rel} lacks non-empty reason or evidence")
            row["disposition"] = "not_required"
            row["reason"] = reason.strip() if isinstance(reason, str) else ""
            row["evidence"] = verified_evidence or evidence
            row["verified"] = bool(verified_evidence)
            row["files"] = []
        rows.append(row)

    spec_cov = {row["item"]: row for row in (state.get("spec_item_coverage") or [])}
    for item in required_spec_items_cfg or []:
        entry = spec_cov.get(item)
        if not entry:
            errors.append(f"missing spec item coverage: {item}")
            continue
        if not str(entry.get("reason") or "").strip():
            errors.append(f"empty spec item coverage reason: {item}")
        if entry.get("disposition") == "covered":
            refs = entry.get("repos") or sorted(scope_repos)
            if not refs or any(r not in scope_repos and r not in universe for r in refs):
                errors.append(f"spec item covered row has invalid repo refs: {item}")
    return {"ok": not errors, "errors": sorted(set(errors)), "rows": rows}


class WorkspaceDelivery(Delivery):
    def __init__(self, contract_path, state_dir, confirmed_sha256=None):
        global WALL_DEADLINE
        self.contract_path = os.path.realpath(os.path.abspath(contract_path))
        self.confirmed_sha256 = confirmed_sha256
        short_secrets = sorted(key for key, value in os.environ.items()
                               if SECRET_KEY.search(key) and 0 < len(value) < 4)
        if short_secrets:
            raise ContractError("unset short secret-looking environment values before running; affected variable names: "
                                + ", ".join(short_secrets))
        try:
            with open(self.contract_path, "rb") as stream:
                self.contract_bytes = stream.read()
            source = json.loads(self.contract_bytes.decode("utf-8"))
        except (OSError, UnicodeDecodeError, json.JSONDecodeError) as exc:
            raise ContractError(f"cannot read a valid JSON contract: {self.contract_path}") from exc
        self.contract_sha256 = hashlib.sha256(self.contract_bytes).hexdigest()
        requested_wall = source.get("budgets", {}).get("wall_seconds", 14400) if isinstance(source, dict) else 14400
        if type(requested_wall) is not int or requested_wall <= 0:
            requested_wall = 14400
        WALL_DEADLINE = time.monotonic() + requested_wall
        resolved_state_dir = os.path.realpath(os.path.abspath(os.path.expanduser(state_dir)))
        floor = None if not os.path.exists(os.path.join(resolved_state_dir, "state.json")) else False
        contract_base_dir = os.path.dirname(self.contract_path)
        saved_state_file = os.path.join(resolved_state_dir, "state.json")
        if os.path.isfile(saved_state_file):
            saved_orig = load_json(saved_state_file).get("contract_path")
            if isinstance(saved_orig, str) and os.path.isabs(saved_orig):
                contract_base_dir = os.path.dirname(os.path.realpath(saved_orig))
        self.contract = validate_contract(source, contract_base_dir,
                                          enforce_reviewer_floor=floor)
        if not self.contract.get("workspace_root"):
            raise ContractError("WorkspaceDelivery requires workspace_root contract")
        self.workspace_root = self.contract["workspace_root"]
        self.source_repository = self.workspace_root
        self.repository = self.workspace_root
        self.state_dir = resolved_state_dir
        if same_or_inside(self.state_dir, self.workspace_root):
            raise ContractError("state directory must be outside workspace_root")
        if os.path.islink(os.path.abspath(os.path.expanduser(state_dir))):
            raise ContractError("state directory must not be a symlink")
        if os.path.isdir(self.state_dir) and not os.path.exists(os.path.join(self.state_dir, "state.json")):
            existing = set(os.listdir(self.state_dir)) - allowed_initial_state_names(self.contract)
            if existing:
                raise ContractError("a new run needs an empty dedicated state directory")
        os.makedirs(self.state_dir, mode=0o700, exist_ok=True)
        os.chmod(self.state_dir, 0o700)
        self.state_path = os.path.join(self.state_dir, "state.json")
        self.events_path = os.path.join(self.state_dir, "events.jsonl")
        self.baseline_path = os.path.join(self.state_dir, "baseline.json")
        self.state = None
        self.baseline = {}
        self.run_lock = None
        self.repository_lock = None
        self._state_lock = threading.RLock()
        self._repo_exclusions_cache = {}
        labeled_specs = []
        if self.contract.get("controller") is not None:
            labeled_specs.append(("controller", self.contract["controller"]))
        labeled_specs += [("executor", self.contract["executor"]), ("discovery", self.contract["discovery"])]
        labeled_specs += [(f"reviewer {r['id']}", r) for r in self.contract["reviewers"]]
        validate_home_boundaries([s["home"] for _l, s in labeled_specs], self.workspace_root, self.state_dir)

    def prepare_homes(self):
        specs = []
        labels = []
        if self.contract.get("controller") is not None:
            specs.append(self.contract["controller"])
            labels.append("controller")
        specs += [self.contract["executor"], self.contract["discovery"]]
        labels += ["executor", "discovery"]
        for reviewer in self.contract["reviewers"]:
            specs.append(reviewer)
            labels.append(f"reviewer {reviewer['id']}")
        for spec in specs:
            if offline_fake_enabled():
                os.makedirs(spec["home"], mode=0o700, exist_ok=True)
        validate_distinct_homes([spec["home"] for spec, label in zip(specs, labels)
                                 if role_cli(spec, label) != "pi"])
        for spec, label in zip(specs, labels):
            home = spec["home"]
            if not os.path.isdir(home) or os.path.islink(home):
                raise ContractError(f"isolated CLI home is missing or is a symlink: {home}")
            mode = os.stat(home, follow_symlinks=False).st_mode & 0o777
            if mode & 0o077:
                raise ContractError(f"isolated CLI home must be owner-only: {home}")
            if role_cli(spec, label) == "kimi":
                config = os.path.join(home, "config.toml")
                if os.path.isfile(config) and not os.path.islink(config):
                    with open(config, encoding="utf-8") as stream:
                        text = stream.read()
                    cleaned = strip_kimi_hooks(text)
                    if cleaned != text:
                        write_kimi_config_atomic(config, cleaned)
            if not offline_fake_enabled() and not os.listdir(home):
                raise ContractError(f"real CLI home must contain owner-prepared native authentication/configuration: {home}")
        if not offline_fake_enabled():
            for spec, label in zip(specs, labels):
                if role_cli(spec, label) == "kimi" and spec.get("service_type") is not None:
                    verify_kimi_service(spec)

    def workspace_template(self, name):
        path = os.path.join(os.path.dirname(os.path.abspath(__file__)), "templates", "workspace", name)
        with open(path, encoding="utf-8") as stream:
            return stream.read()

    def role_contract(self, kind, repo_rel=None):
        base = {"schema_version": SCHEMA_VERSION, "task": self.contract["task"],
                "definition_of_done": copy.deepcopy(self.contract["definition_of_done"]),
                "allowed_actions": copy.deepcopy(self.contract["allowed_actions"]),
                "forbidden_actions": copy.deepcopy(self.contract["forbidden_actions"]),
                "declared_evidence_gaps": copy.deepcopy(self.contract.get("declared_evidence_gaps") or []),
                "workspace_root": self.workspace_root, "repository": self.workspace_root,
                "assumptions": copy.deepcopy(self.state.get("assumptions") or []) if self.state else [],
                "spec_gaps": copy.deepcopy(self.state.get("spec_gaps") or []) if self.state else []}
        if kind == "reviewer":
            base["spec_sources"] = copy.deepcopy(self.state.get("spec_sources") or []) if self.state else []
            base["review_context"] = copy.deepcopy(self.contract["review_context"])
            base["authorized_external_actions"] = []
            base["note"] = ("Work is in real repositories on owner branches under workspace_root; Git is read-only. "
                            "Changes are already in worktrees; review the provided baseline diff and actual files.")
            if self.state and self.state.get("scope"):
                base["scope"] = copy.deepcopy(self.state["scope"])
        elif kind == "executor":
            scope_repo = next((r for r in (self.state.get("scope") or {}).get("repos") or []
                               if r["repo"] == repo_rel), None)
            if scope_repo is None:
                raise DeliveryError(f"executor requested for repo outside approved scope: {repo_rel}")
            repo_abs = os.path.realpath(os.path.join(self.workspace_root, repo_rel))
            base["repository"] = repo_abs
            base["repo"] = repo_rel
            base["allowed_writes"] = copy.deepcopy(scope_repo["allowed_writes"])
            allowed_check_ids = set(scope_repo["checks"])
            base["definition_of_done"] = {
                "checks": [copy.deepcopy(c) for c in self.contract["definition_of_done"]["checks"]
                           if c["id"] in allowed_check_ids],
                "artifacts": [],
            }
            base["authorized_external_actions"] = [role_action("executor", "", self.contract["executor"])]
            base["note"] = ("Edit ONLY inside this repository path and allowed_writes. Git is read-only: never run "
                            "git add/commit/checkout/branch/reset/stash. Never touch pre-existing changes outside scope.")
        else:
            raise DeliveryError(f"unsupported workspace role contract projection: {kind}")
        return base

    def check_ids_list(self):
        return {c["id"] for c in self.contract["definition_of_done"]["checks"]}

    def finish_initialization(self):
        contract_copy = os.path.join(self.state_dir, "contract.json")
        if not os.path.exists(contract_copy):
            atomic_write(contract_copy, self.contract_bytes.decode("utf-8"))
        ws_cfg = self.contract["workspace_config"]
        base_dir = os.path.dirname(self.contract_path)
        adapter_specs, adapter_records = ingest_sources(
            self.contract.get("sources") or [], base_dir, self.state_dir,
            self.contract["authorized_external_actions"], timeout_fn=self.remaining_seconds)
        legacy_specs = load_spec_sources(self.contract.get("spec_paths") or [], base_dir)
        legacy_records = legacy_spec_records(legacy_specs)
        rule_sources = ingest_rule_sources(ws_cfg["rule_files"], self.workspace_root)
        inventory = scan_workspace_inventory(self.workspace_root, ws_cfg["repo_scan_depth"], ws_cfg)
        for required in ws_cfg["required_coverage_repos"]:
            if resolve_repo_name(required, inventory) is None:
                raise ContractError(f"required_coverage_repos entry not found in workspace inventory: {required}")
        self.state["spec_sources"] = legacy_specs + adapter_specs
        self.state["spec_source_records"] = legacy_records + adapter_records
        self.state["spec_version"] = 1
        self.state["rule_sources"] = rule_sources
        self.state["inventory"] = inventory
        self.state["assumptions"] = []
        self.state["spec_gaps"] = []
        self.state["spec_item_coverage"] = []
        self.state["coverage_notes"] = {}
        self.state["coverage_table"] = []
        self.state["coverage_ok"] = False
        self.state["external_status_deltas"] = {}
        self.state["discovery_turns"] = 0
        self.state["discovery_protocol_failures"] = 0
        self.state["discovery_correction"] = None
        self.state["repo_git_baselines"] = {}
        self.state["repo_secret_ledgers"] = {}
        self.state["repo_baselines_meta"] = {}
        self.state["repo_executor_sessions"] = {}
        self.state["repo_executor_started"] = {}
        self.state["repo_progress"] = {}
        self.state["executor_lane_sessions"] = {}
        self.baseline = {}
        atomic_json(self.baseline_path, {})
        atomic_json(os.path.join(self.state_dir, "preflight.json"),
                    {"workspace_root": self.workspace_root, "captured_at": utcnow(),
                     "inventory_count": len(inventory)})
        self.state["workspace_initialized"] = True
        self.state["workspace_root"] = self.workspace_root
        self.state["phase"] = "discover"
        self.state["status"] = "ready"
        self.save()
        self.event("workspace_phase0_complete", inventory_count=len(inventory),
                   spec_sources=len(self.state["spec_sources"]), rule_files=len(rule_sources))

    def _excluded_dirs_for_repo(self, repo_rel):
        scope_entry = next((r for r in (self.state.get("scope") or {}).get("repos") or []
                            if r["repo"] == repo_rel), None)
        patterns = scope_entry["allowed_writes"] if scope_entry else ["*"]
        cache_key = (repo_rel, tuple(sorted(patterns)))
        if cache_key not in self._repo_exclusions_cache:
            repo_abs = os.path.realpath(os.path.join(self.workspace_root, repo_rel))
            self._repo_exclusions_cache[cache_key] = git_snapshot_exclusions(
                {"repository": repo_abs, "allowed_writes": patterns})
        return self._repo_exclusions_cache[cache_key]

    def _repo_snapshot(self, repo_rel):
        ex = self._excluded_dirs_for_repo(repo_rel)
        repo_abs = os.path.realpath(os.path.join(self.workspace_root, repo_rel))
        snap = snapshot_tree(repo_abs, ex["skip_dirs"], ex["skip_files"])
        return {inner: record for inner, record in snap.items() if inner != "."}

    def snapshot_for(self, root=None):
        scope = (self.state or {}).get("scope") or {}
        combined = {}
        for entry in scope.get("repos") or []:
            repo_rel = entry["repo"]
            for inner, record in self._repo_snapshot(repo_rel).items():
                combined[f"{repo_rel}/{inner}"] = record
        return combined

    def protected_state_hashes(self):
        paths = ["contract.json", "baseline.json", "impact-map.json"]
        if self.state and self.state.get("current_evidence"):
            paths.append(self.state["current_evidence"])
        return {p: optional_sha256_file(os.path.join(self.state_dir, p)) for p in paths
                if os.path.isfile(os.path.join(self.state_dir, p))}

    def guard_git(self):
        expected = (self.state or {}).get("repo_git_baselines") or {}
        for repo_rel, expected_git in expected.items():
            repo_abs = os.path.realpath(os.path.join(self.workspace_root, repo_rel))
            current = git_state(repo_abs)
            if current != expected_git:
                if self.check_scope_drift_or_stop():
                    raise ScopeOwnerStop(f"Branch or HEAD drift in repository {repo_rel}; stopping with exit 5")
                raise DeliveryError(f"Git state changed in repository {repo_rel}: expected {expected_git}, got {current}")

    def review_turn(self, reviewer, checkpoint, attempt, evidence_path, *args, **kwargs):
        if self.check_scope_drift_or_stop():
            raise ScopeOwnerStop("Branch or HEAD drift before reviewer turn; stopping with exit 5")
        return super().review_turn(reviewer, checkpoint, attempt, evidence_path, *args, **kwargs)

    def guard_secret_file(self, label, actor):
        return None

    def guard_secret_files(self, actor):
        ledgers = (self.state or {}).get("repo_secret_ledgers") or {}
        for repo_rel, ledger_rel in ledgers.items():
            ledger_path = os.path.join(self.state_dir, ledger_rel)
            expected_hash = (self.state.get("secret_ledger_sha256") or {}).get(repo_rel)
            if optional_sha256_file(ledger_path) != expected_hash:
                raise DeliveryError(f"{actor} changed secret metadata ledger for {repo_rel}")
            ex = self._excluded_dirs_for_repo(repo_rel)
            repo_abs = os.path.realpath(os.path.join(self.workspace_root, repo_rel))
            if secret_metadata(repo_abs, skip_dirs=ex["skip_dirs"]) != load_json(ledger_path):
                raise DeliveryError(f"{actor} changed secret-file metadata in {repo_rel}; result is not accepted")

    def _discovery_guard_files(self):
        combined = {}
        for entry in (self.state or {}).get("inventory") or []:
            rel = entry["path"]
            for inner, record in self._repo_snapshot(rel).items():
                combined[f"{rel}/{inner}"] = record
        repo_rels = {e["path"] for e in (self.state or {}).get("inventory") or []}
        for item in os.scandir(self.workspace_root):
            if item.name == ".git" or secret_file_path(item.name):
                continue
            if item.is_file(follow_symlinks=False):
                combined[item.name] = {"type": "file", "mode": item.stat(follow_symlinks=False).st_mode & 0o7777,
                                       "sha256": sha256_file(item.path)}
            elif item.is_dir(follow_symlinks=False):
                tree = snapshot_tree(item.path)
                for inner, record in tree.items():
                    if inner == ".":
                        continue
                    key = f"{item.name}/{inner}"
                    if not any(key == r or key.startswith(r + "/") for r in repo_rels):
                        combined[key] = record
        return combined

    def _workspace_guard_snapshot(self, strict_all=True):
        inventory = (self.state or {}).get("inventory") or []
        status = {e["path"]: repo_status_porcelain(os.path.realpath(os.path.join(self.workspace_root, e["path"])))
                  for e in inventory}
        in_discover = (self.state or {}).get("phase") == "discover"
        return {"files": self._discovery_guard_files() if in_discover else self.snapshot_for(),
                "status": status, "strict_all": strict_all, "guard_all": in_discover,
                "protected_state": self.protected_state_hashes()}

    def guard_unchanged(self, before, actor):
        self.guard_git()
        self.guard_secret_files(actor)
        if isinstance(before, dict) and {"files", "status"} <= set(before):
            wrapper = before
        else:
            saved_path = os.path.join(self.state_dir, "read-only-before.json")
            if os.path.isfile(saved_path):
                wrapper = load_json(saved_path)
                if "guard_all" not in wrapper:
                    wrapper["files"] = before
            else:
                wrapper = {"files": before, "status": {}, "strict_all": False, "guard_all": False,
                           "protected_state": self.protected_state_hashes()}
        current_files = self._discovery_guard_files() if wrapper.get("guard_all") else self.snapshot_for()
        changed = changed_paths(wrapper["files"], current_files)
        if changed:
            raise DeliveryError(f"{actor} modified repository or workspace files during read-only turn: "
                                + ", ".join(changed[:20]))
        scope_set = {r["repo"] for r in ((self.state or {}).get("scope") or {}).get("repos") or []}
        inventory = (self.state or {}).get("inventory") or []
        deltas = []
        for entry in inventory:
            rel = entry["path"]
            current_status = repo_status_porcelain(os.path.realpath(os.path.join(self.workspace_root, rel)))
            prior_status = (wrapper.get("status") or {}).get(rel)
            if prior_status is not None and current_status != prior_status:
                if wrapper.get("strict_all") or rel in scope_set:
                    deltas.append(rel)
                else:
                    self.state.setdefault("external_status_deltas", {})[rel] = {
                        "observed_by": actor, "observed_at": utcnow(),
                        "before": prior_status, "after": current_status,
                    }
        if deltas:
            raise DeliveryError(f"{actor} modified repository status during read-only turn: " + ", ".join(deltas[:20]))
        turn = self.state.get("read_only_turn") or {}
        expected_protected = turn.get("protected_state", wrapper.get("protected_state"))
        if expected_protected and self.protected_state_hashes() != expected_protected:
            raise DeliveryError(f"{actor} changed protected state files during read-only turn")
        return current_files

    def begin_read_only(self, actor, before):
        if not (isinstance(before, dict) and {"files", "status"} <= set(before)):
            status = {e["path"]: repo_status_porcelain(os.path.realpath(os.path.join(self.workspace_root, e["path"])))
                      for e in (self.state.get("inventory") or [])}
            strict_all = str(actor).startswith("reviewer")
            files_snap = self._discovery_guard_files() if strict_all else before
            before = {"files": files_snap, "status": status, "strict_all": strict_all,
                      "guard_all": strict_all, "protected_state": self.protected_state_hashes()}
        self.state["read_only_turn"] = {"actor": actor, "protected_state": before.get("protected_state"),
                                        "strict_all": before.get("strict_all", True)}
        atomic_json(os.path.join(self.state_dir, "read-only-before.json"), before)
        self.save()

    def end_read_only(self):
        self.state["read_only_turn"] = None
        self.save()

    def verify_interrupted_read_only(self):
        if self.state.get("read_only_turn") is None:
            return
        path = os.path.join(self.state_dir, "read-only-before.json")
        if not os.path.isfile(path):
            raise DeliveryError("interrupted read-only turn has no saved before snapshot")
        before = load_json(path)
        actor = self.state["read_only_turn"]["actor"]
        self.guard_unchanged(before, actor)
        self.end_read_only()

    def spec_block_text(self):
        if not self.state.get("spec_sources"):
            return "No external spec source files configured."
        parts = []
        for source in self.state["spec_sources"]:
            parts.append(f"--- VERBATIM SPEC {source['path']} sha256={source['sha256']} ---\n"
                         f"{source['content']}\n--- END SPEC {source['path']} ---")
        return "\n\n".join(parts)

    def rule_block_text(self, repo_rel=None, all_rules=False):
        rules = self.state.get("rule_sources") or []
        if all_rules:
            selected = rules
        else:
            repo_paths = [e["path"] for e in self.state.get("inventory") or []]
            root_rules = [r for r in rules if not any(r["path"] == rp or r["path"].startswith(rp + "/")
                                                      for rp in repo_paths)]
            own_rules = [r for r in rules if repo_rel and r["path"].startswith(repo_rel + "/")]
            seen = set()
            selected = []
            for item in root_rules + own_rules:
                if item["path"] not in seen:
                    seen.add(item["path"])
                    selected.append(item)
        if not selected:
            return "No rule files configured in workspace_config.rule_files."
        return "\n\n".join(f"--- RULE {r['path']} sha256={r['sha256']} ---\n{r['content']}\n--- END RULE {r['path']} ---"
                           for r in selected)

    def discovery_turn(self, correction):
        number = self.state.get("discovery_turns", 0) + 1
        directory = os.path.join(self.state_dir, "discovery", f"turn-{number:04d}")
        os.makedirs(directory, mode=0o700, exist_ok=True)
        checks_brief = [{k: c[k] for k in ("id", "command", "repo", "cwd") if k in c}
                        for c in self.contract["definition_of_done"]["checks"]]
        inventory_brief = [{k: e[k] for k in ("path", "branch", "head_sha", "excluded")} for e in self.state["inventory"]]
        ws_cfg = self.contract["workspace_config"]
        ws_brief = {k: v for k, v in ws_cfg.items() if k != "branch_required_template"}
        prompt = render(self.workspace_template("discovery.md"), {
            "task": self.contract["task"], "workspace_root": self.workspace_root, "state_dir": self.state_dir,
            "inventory_json": prompt_json_text(inventory_brief),
            "workspace_config_json": prompt_json_text(ws_brief),
            "checks_json": prompt_json_text(checks_brief),
            "rules_block": self.rule_block_text(all_rules=True),
            "spec_block": self.spec_block_text(), "correction": correction or "None."})
        prompt = redact_text(prompt)
        prompt_path = os.path.join(directory, "prompt.txt")
        secure_write(prompt_path, prompt)
        spec = self.contract["discovery"]
        cli = role_cli(spec, "discovery")
        binding = {"kind": "discovery", "turn": number,
                   "prompt_sha256": hashlib.sha256(prompt.encode("utf-8")).hexdigest()}
        stdin_text = None
        output_path = None
        pi_session_dir = None
        if cli == "kimi":
            ensure_kimi_thinking_effort(spec["home"], spec["effort"])
            profile_path = os.path.join(self.state_dir, "discovery-agent.md")
            secure_write(profile_path, "---\nname: supervised-delivery-discovery\n"
                         "description: Read-only discovery agent\ntools:\n  - Read\n  - Grep\n  - Glob\n"
                         "disallowedTools:\n  - Shell\n  - Bash\n  - Write\n  - Edit\n  - MultiEdit\n  - Agent\n"
                         "  - MCP\n  - WebSearch\n  - FetchURL\n---\nRead only and return the requested JSON.\n")
            command = list(spec["command"]) + [
                "--agent-file", profile_path, "-p", prompt_argument(prompt, prompt_path, "discovery"),
                "--output-format", "stream-json", "--add-dir", self.state_dir,
                "--model", spec.get("model_alias", spec["model"])]
        elif cli == "pi":
            pi_session_dir = os.path.join(self.state_dir, "pi-sessions", f"discovery-{number}")
            os.makedirs(pi_session_dir, mode=0o700, exist_ok=True)
            pi_session_id = str(uuid.uuid4())
            command = list(spec["command"]) + _pi_common_flags(spec) + [
                "--tools", "read,grep,find,ls", "--no-mcp", "--session-dir", pi_session_dir,
                "--session-id", pi_session_id, "--", prompt_argument(prompt, prompt_path, "discovery")]
        else:
            output_path = os.path.join(directory, "last-message.fifo")
            command = list(spec["command"]) + [
                "--model", spec["model"], "-c", f'model_reasoning_effort="{spec["effort"]}"',
                "-c", f'model_provider="{spec["provider"]}"',
                "-c", 'cli_auth_credentials_store="auto"',
                "-c", 'sandbox_workspace_write.network_access=false', "--ignore-user-config", "--ignore-rules",
                "--strict-config", "--sandbox", "read-only", "-C", self.workspace_root, "--color", "never"]
            if not os.path.isdir(os.path.join(self.workspace_root, ".git")):
                command.append("--skip-git-repo-check")
            command += ["--json", "--output-last-message", output_path, "-"]
            stdin_text = prompt

        intent = self.admit_call("discovery", "", directory, command, binding)
        self.state["status"] = "running"
        self.save()
        before = self._workspace_guard_snapshot(strict_all=True)
        self.begin_read_only("discovery", before)

        def mark_started():
            intent["status"] = "started"
            self.save()

        result = run_process(command, self.workspace_root, os.path.join(directory, "stdout.json"),
                             os.path.join(directory, "stderr.log"),
                             min(spec.get("timeout_seconds", 3600), self.remaining_seconds()),
                             stdin_text=stdin_text, lock_fd=self.repository_lock.stream.fileno(),
                             aux_path=output_path, on_start=mark_started,
                             start_marker=os.path.join(directory, "started"),
                             home=None if cli == "pi" else spec["home"])
        if cli == "codex":
            aux_bytes = result.pop("aux_output", b"")
            message = redact_malformed_text(aux_bytes.decode("utf-8", errors="replace"))
            last_path = os.path.join(directory, "last-message.txt")
            secure_write(last_path, message)
            result["last_message"] = relative_path(last_path, self.state_dir)
            result["last_message_sha256"] = hashlib.sha256(message.encode("utf-8")).hexdigest()
        result.update({"argv": command, "cwd": self.workspace_root,
                       "stdout": relative_path(directory, self.state_dir) + "/stdout.json",
                       "stderr": relative_path(directory, self.state_dir) + "/stderr.log"})
        result["stdout_sha256"] = sha256_file(os.path.join(directory, "stdout.json"))
        result["stderr_sha256"] = sha256_file(os.path.join(directory, "stderr.log"))
        atomic_json(os.path.join(directory, "process.json"), result)
        self.guard_unchanged(before, "discovery")
        self.end_read_only()

        raw_text = ""
        failure = None
        with open(os.path.join(directory, "stdout.json"), "rb") as stream:
            stdout_bytes = stream.read()
        if cli == "codex":
            with open(os.path.join(directory, "last-message.txt"), "rb") as stream:
                message_bytes = stream.read()
            session_id, response = parse_codex_bytes(stdout_bytes, message_bytes)
            raw_text = response["result"]
            identity = verify_role_identity(spec, session_id, self.workspace_root)
            result["usage"] = response.get("usage")
            result["delegation_metrics"] = codex_delegation_metrics(
                identity.get("path"), os.path.join(directory, "stdout.json"), result.get("usage"), result["duration_seconds"])
            if not response["completed"] or response["is_error"]:
                failure = "Codex discovery stream did not complete cleanly"
        elif cli == "kimi":
            session_id, raw_text = parse_kimi_stream(stdout_bytes, expect_json=False)
            identity, usage = verify_kimi_session(session_id, spec)
            result["usage"] = usage
            result["delegation_metrics"] = {"model_calls": None, "tool_calls": None,
                                             "duration_seconds": result.get("duration_seconds"),
                                             "reconciliation": "unavailable"}
        else:
            session_id, raw_text, usage, meta = parse_pi_bytes(stdout_bytes)
            identity = verify_pi_session(session_id, spec, pi_session_dir, self.workspace_root)
            result["usage"] = usage
            result["delegation_metrics"] = {"model_calls": None, "tool_calls": None,
                                             "duration_seconds": result.get("duration_seconds"),
                                             "reconciliation": "unavailable"}
            if not meta["completed"] or meta["is_error"]:
                failure = "Pi discovery stream did not settle cleanly"
        if identity.get("status") != "verified" or result["exit_code"] != 0 or result.get("timed_out") or failure:
            atomic_json(os.path.join(directory, "process.json"), result)
            self.complete_intent(intent, result, save=False)
            self.save()
            raise DeliveryError(f"discovery turn failed or identity not verified: {failure or identity.get('status')} "
                                f"(exit={result['exit_code']}, dir={directory})")
        result["discovery_session_id"] = session_id
        result["discovery_text"] = redact_text(raw_text)
        atomic_json(os.path.join(directory, "process.json"), result)
        self.complete_intent(intent, result, save=False)
        self.save()
        try:
            candidate = parse_json_document(raw_text, "discovery impact map")
        except DeliveryError as exc:
            return None, f"discovery response is not valid JSON: {exc}"
        if not isinstance(candidate, dict):
            return None, "discovery response must be a JSON object"
        return candidate, None

    def _workspace_rules_and_context(self):
        return self.rule_block_text(all_rules=True)

    def suggested_scope_from_impact(self, impact_map):
        repos = []
        change_rels = {r["repo"] for r in impact_map["repos"] if r["disposition"] == "change"}
        for row in impact_map["repos"]:
            if row["disposition"] != "change":
                continue
            entry = {"repo": row["repo"], "expected_branch": row.get("expected_branch"),
                     "base_branch": row.get("base_branch")
                     or self.contract["workspace_config"].get("default_base_branch") or "main",
                     "allowed_writes": row["allowed_writes"], "checks": row["checks"],
                     "depends_on": sorted(d for d in (row.get("depends_on") or []) if d in change_rels),
                     "notes": row["reason"]}
            for k in ("commit_title", "instruction"):
                if k in row:
                    entry[k] = row[k]
            repos.append(entry)
        return {"repos": sorted(repos, key=lambda r: r["repo"]), "assumptions": []}

    def phase_discover(self):
        ws_cfg = self.contract["workspace_config"]
        max_retries = ws_cfg["max_discovery_protocol_retries"]
        correction = self.state.get("discovery_correction")
        failures = self.state.get("discovery_protocol_failures", 0)
        while True:
            if failures > max_retries:
                self.state.update({"phase": "awaiting_owner", "status": "awaiting_owner",
                                   "pending_owner_action": {
                                       "kind": "discovery_blocked", "failures": failures,
                                       "last_error": (correction or "discovery output invalid")[:2000]}})
                self.save()
                return 5
            try:
                candidate, parse_error = self.discovery_turn(correction)
            except BudgetExhausted as exc:
                if exc.budget_key != "discovery_turns":
                    raise
                self.state.update({"phase": "awaiting_owner", "status": "awaiting_owner",
                                   "pending_owner_action": {
                                       "kind": "discovery_blocked", "failures": failures + 1,
                                       "last_error": (correction or str(exc))[:2000],
                                       "budget": "discovery_turns"}})
                self.save()
                return 5
            error = parse_error
            impact_map = None
            if error is None:
                try:
                    impact_map = validate_impact_map(candidate, self.workspace_root, self.state["inventory"],
                                                     self.contract["workspace_config"], self.check_ids_list())
                except ContractError as exc:
                    error = str(exc)
            if impact_map is not None:
                atomic_json(os.path.join(self.state_dir, "impact-map.json"), impact_map)
                notes = self.state.get("coverage_notes") or {}
                for row in impact_map["repos"]:
                    if row["disposition"] == "not_required":
                        notes[row["repo"]] = {"reason": row["reason"], "evidence": row["evidence"]}
                self.state["coverage_notes"] = notes
                self.state["spec_gaps"] = impact_map["spec_gaps"]
                self.state["spec_item_coverage"] = impact_map["spec_item_coverage"]
                if impact_map.get("contract_matrix"):
                    self.state["contract_matrix"] = merge_contract_matrix(
                        self.state.get("contract_matrix"), impact_map["contract_matrix"])
                self.state["impact_map"] = impact_map
                self.state["discovery_correction"] = None
                suggested = self.suggested_scope_from_impact(impact_map)
                suggested_path = os.path.join(self.state_dir, "suggested-scope.json")
                atomic_json(suggested_path, suggested)
                self.state.update({"phase": "awaiting_scope", "status": "awaiting_owner",
                                   "pending_owner_action": {
                                       "kind": "scope_approval",
                                       "impact_map_path": os.path.join(self.state_dir, "impact-map.json"),
                                       "suggested_scope_path": suggested_path,
                                       "change_repos": [r["repo"] for r in impact_map["repos"]
                                                        if r["disposition"] == "change"],
                                       "spec_gaps": impact_map["spec_gaps"]}})
                self.save()
                self.event("discovery_complete_awaiting_scope",
                           change_repos=self.state["pending_owner_action"]["change_repos"])
                return 5
            failures += 1
            correction = f"Previous discovery output failed launcher validation: {error}"
            self.state["discovery_protocol_failures"] = failures
            self.state["discovery_correction"] = correction
            self.event("discovery_protocol_rejected", failures=failures, reason=error[:2000])
            self.save()

    def run_state_machine(self):
        if self.state["phase"] == "completed" or self.state["status"] == "completed":
            return 0
        if self.state["status"] == "failed":
            raise DeliveryError("saved run is failed; inspect report.md and logs before starting a new run")
        if self.state["status"] == "blocked_budget":
            raise BudgetExhausted("saved run needs an owner-confirmed budget amendment; use amend-budgets")
        if self.state["status"] == "awaiting_reconciliation":
            raise DeliveryError("run remains stopped by the owner's reconciliation decision")
        if self.state["status"] == "needs_input":
            return 5
        self.sync_intents()
        self.cleanup_stale_fifos()
        if self.state["status"] == "awaiting_owner":
            action_kind = (self.state.get("pending_owner_action") or {}).get("kind")
            if action_kind in ("branch_required", "head_drift"):
                self.state["status"] = "ready"
                self.state["pending_owner_action"] = None
            else:
                return 5
        if self.state["phase"] == "awaiting_owner" or self.state["phase"] == "awaiting_scope":
            return 5
        self.verify_interrupted_read_only()
        if os.path.isfile(self.baseline_path):
            self.baseline = load_json(self.baseline_path)
        self.state["status"] = "running"
        self.save()
        while True:
            if self.state.get("status") in ("blocked_budget", "awaiting_owner", "needs_input") \
                    or self.state.get("phase") in ("awaiting_owner",):
                return 5
            phase = self.state["phase"]
            if phase == "discover":
                code = self.phase_discover()
                if code is not None:
                    return code
                continue
            if phase == "awaiting_scope":
                return 5
            code = self.phase_workspace_execution(phase)
            if code is not None:
                return code

    def report(self):
        super().report()
        rows = self.state.get("coverage_table") or []
        lines = ["", "## Coverage table", "",
                 "| Service | Branch | From branch | Disposition | Files | Green checks | Reason |",
                 "|---|---|---|---|---|---|---|"]
        for row in rows:
            files = ", ".join(f"`{f}`" for f in (row.get("files") or [])[:12]) or "-"
            checks = ", ".join(row.get("green_checks") or []) or "-"
            lines.append(f"| `{row.get('service')}` | `{row.get('branch') or '-'}` | `{row.get('from_branch') or '-'}` "
                         f"| {row.get('disposition')} | {files} | {checks} | {row.get('reason') or '-'} |")
        lines.append("")
        report_path = os.path.join(self.state_dir, "report.md")
        with open(report_path, encoding="utf-8") as stream:
            base_text = stream.read()
        secure_write(report_path, base_text + "\n".join(lines) + "\n")

    def verify_budget_amendment_safety(self, state):
        self.state = state
        self.baseline = load_json(self.baseline_path) if os.path.isfile(self.baseline_path) else {}
        self.guard_git()
        self.guard_secret_files("budget amendment")
        active = state.get("active_attempt")
        if active and active.get("evidence_tree_sha256"):
            current_hash = hashlib.sha256(json_text(self.snapshot_for()).encode("utf-8")).hexdigest()
            if current_hash != active["evidence_tree_sha256"]:
                raise DeliveryError("workspace differs from the active evidence; budget amendment is unsafe")

    def phase_workspace_execution(self, phase):
        if phase == "preflight_scope":
            return self.phase_preflight_scope()
        if phase == "plan":
            return self.phase_plan_next()
        if phase == "executor":
            return self.phase_executor_run()
        if phase == "checks":
            return self.phase_checks_run()
        if phase == "review":
            self.review_phase(self.state["checkpoints"][-1])
            return 5 if self.state.get("status") == "awaiting_owner" else None
        if phase == "evaluate":
            return self.phase_evaluate(self.state["checkpoints"][-1])
        raise DeliveryError(f"unknown workspace phase: {phase}")

    def _repo_slug(self, repo_rel):
        safe = re.sub(r"[^A-Za-z0-9._-]+", "_", repo_rel)[:60]
        return f"{safe}-{hashlib.sha256(repo_rel.encode('utf-8')).hexdigest()[:10]}"

    def _baseline_snapshot_for(self, repo_rel):
        meta = (self.state.get("repo_baselines_meta") or {}).get(repo_rel)
        if not meta:
            return {}
        return load_json(os.path.join(self.state_dir, meta["snapshot_rel"]))

    def _read_head_file_bytes(self, repo_abs, inner_rel):
        completed = local_process(["git", "-C", repo_abs, "show", f"HEAD:{inner_rel}"], check=False)
        if completed.returncode != 0:
            return None
        return completed.stdout

    def _baseline_bytes_for(self, repo_rel, inner_rel):
        meta = (self.state.get("repo_baselines_meta") or {}).get(repo_rel) or {}
        blob_rel = f"baseline-blobs/{self._repo_slug(repo_rel)}/{inner_rel}"
        blob_abs = os.path.join(self.state_dir, blob_rel)
        if inner_rel in (meta.get("backed_up_paths") or []) and os.path.isfile(blob_abs):
            with open(blob_abs, "rb") as stream:
                return stream.read()
        if inner_rel in (meta.get("pre_dirty_paths") or []):
            raise DeliveryError(f"baseline backup missing for pre-dirty file {repo_rel}:{inner_rel}; refusing HEAD overwrite")
        repo_abs = os.path.realpath(os.path.join(self.workspace_root, repo_rel))
        return self._read_head_file_bytes(repo_abs, inner_rel)

    def _baseline_repo(self, entry):
        repo_rel = entry["repo"]
        repo_abs = os.path.realpath(os.path.join(self.workspace_root, repo_rel))
        ex = self._excluded_dirs_for_repo(repo_rel)
        snap = snapshot_tree(repo_abs, ex["skip_dirs"], ex["skip_files"])
        snap.pop(".", None)
        tracked = set(x for x in git_output(repo_abs, ["ls-files", "-z"]).split("\0") if x)
        dirty = set(porcelain_paths(repo_status_porcelain(repo_abs)))
        slug = self._repo_slug(repo_rel)
        backed_up = []
        for inner, rec in sorted(snap.items()):
            if rec.get("type") != "file" or secret_file_path(inner) or rec.get("mode", 0) is None:
                continue
            if inner in tracked and inner not in dirty:
                continue
            full = os.path.join(repo_abs, inner)
            if os.path.islink(full) or not os.path.isfile(full):
                continue
            blob_abs = os.path.join(self.state_dir, "baseline-blobs", slug, inner)
            os.makedirs(os.path.dirname(blob_abs), mode=0o700, exist_ok=True)
            secure_copy_stream(full, blob_abs)
            os.chmod(blob_abs, 0o600)
            backed_up.append(inner)
        os.makedirs(os.path.join(self.state_dir, "baselines"), mode=0o700, exist_ok=True)
        snap_rel = os.path.join("baselines", slug + ".json")
        atomic_json(os.path.join(self.state_dir, snap_rel), snap)
        ledger_rel = os.path.join("secrets", slug + ".json")
        ledger_abs = os.path.join(self.state_dir, ledger_rel)
        os.makedirs(os.path.dirname(ledger_abs), mode=0o700, exist_ok=True)
        atomic_json(ledger_abs, secret_metadata(repo_abs, skip_dirs=ex["skip_dirs"]))
        self.state.setdefault("repo_secret_ledgers", {})[repo_rel] = relative_path(ledger_abs, self.state_dir)
        self.state.setdefault("secret_ledger_sha256", {})[repo_rel] = sha256_file(ledger_abs)
        self.state.setdefault("repo_git_baselines", {})[repo_rel] = git_state(repo_abs)
        self.state.setdefault("repo_baselines_meta", {})[repo_rel] = {
            "snapshot_rel": snap_rel, "head_sha": repo_head_commit(repo_abs),
            "branch": repo_branch_name(repo_abs), "base_branch": entry["base_branch"],
            "pre_dirty_paths": sorted(dirty), "backed_up_paths": sorted(backed_up),
            "tree_sha256": hashlib.sha256(json_text(snap).encode("utf-8")).hexdigest(),
        }
        for inner, record in snap.items():
            self.baseline[f"{repo_rel}/{inner}"] = record
        atomic_json(self.baseline_path, self.baseline)
        self.state.setdefault("repo_progress", {})[repo_rel] = self.state["repo_progress"].get(repo_rel) \
            or {"status": "pending"}

    def _prepare_turn_isolation_guard(self, turn_repos):
        turn_set = set(turn_repos or [])
        pre_snaps = {}
        backups = {}
        guard_root = os.path.join(self.state_dir, "turn-isolation-backups",
                                  time.strftime("%Y%m%dT%H%M%S") + "-" + uuid.uuid4().hex[:6])
        for entry in (self.state.get("scope") or {}).get("repos") or []:
            repo_rel = entry["repo"]
            if repo_rel in turn_set:
                continue
            snap = self._repo_snapshot(repo_rel)
            pre_snaps[repo_rel] = snap
            base_snap = self._baseline_snapshot_for(repo_rel)
            repo_backups = {}
            repo_abs = os.path.realpath(os.path.join(self.workspace_root, repo_rel))
            for inner, rec in sorted(snap.items()):
                if rec.get("type") != "file" or base_snap.get(inner) == rec:
                    continue
                full = os.path.join(repo_abs, inner)
                if os.path.islink(full) or not os.path.isfile(full):
                    continue
                blob_abs = os.path.join(guard_root, self._repo_slug(repo_rel), inner)
                os.makedirs(os.path.dirname(blob_abs), mode=0o700, exist_ok=True)
                secure_copy_stream(full, blob_abs)
                os.chmod(blob_abs, 0o600)
                repo_backups[inner] = blob_abs
            backups[repo_rel] = repo_backups
        return {"turn_repos": sorted(turn_set), "pre_snaps": pre_snaps, "backups": backups}

    def _prune_new_empty_dirs(self, repo_abs, keep_snap, quarantine_root, label):
        after = snapshot_tree(repo_abs)
        dirs = sorted((d for d, r in after.items() if r.get("type") == "dir" and d != "." and d not in keep_snap),
                      key=lambda d: (-d.count("/"), d))
        moved = []
        for d in dirs:
            full = os.path.join(repo_abs, d)
            if not os.path.isdir(full) or os.path.islink(full):
                continue
            try:
                if os.listdir(full):
                    continue
            except OSError:
                continue
            qdest = os.path.join(quarantine_root, label, d)
            if os.path.lexists(qdest):
                qdest = qdest + "." + uuid.uuid4().hex[:6]
            os.makedirs(os.path.dirname(qdest), mode=0o700, exist_ok=True)
            shutil.move(full, qdest)
            moved.append(d)
        return moved

    def _restore_repo_baseline_paths(self, repo_rel, inner_rels, quarantine_root, byte_map=None, snap_override=None,
                                     repo_label=None):
        repo_abs = os.path.realpath(os.path.join(self.workspace_root, repo_rel))
        snap_base = snap_override if snap_override is not None else self._baseline_snapshot_for(repo_rel)
        qrepo = os.path.join(quarantine_root, repo_label or repo_rel)
        for inner in sorted(set(inner_rels)):
            target = os.path.join(repo_abs, inner)
            parts = inner.split("/")[:-1]
            prefix = ""
            for part in parts:
                prefix = f"{prefix}/{part}" if prefix else part
                pabs = os.path.join(repo_abs, prefix)
                if os.path.lexists(pabs) and not os.path.isdir(pabs):
                    qdest = os.path.join(qrepo, "parent-blockers", prefix)
                    os.makedirs(os.path.dirname(qdest), mode=0o700, exist_ok=True)
                    if os.path.lexists(qdest):
                        qdest = qdest + "." + uuid.uuid4().hex[:6]
                    shutil.move(pabs, qdest)
            parent = os.path.dirname(target)
            os.makedirs(parent, mode=0o700, exist_ok=True)
            if os.path.islink(target):
                qdest = os.path.join(qrepo, inner + ".symlink")
                os.makedirs(os.path.dirname(qdest), mode=0o700, exist_ok=True)
                shutil.move(target, qdest)
            elif os.path.lexists(target) and (not os.path.isfile(target) or os.path.isdir(target)):
                qdest = os.path.join(qrepo, inner + ".dir-or-other")
                os.makedirs(os.path.dirname(qdest), mode=0o700, exist_ok=True)
                if os.path.isdir(target):
                    qdest = os.path.join(qrepo, inner + ".replaced-dir")
                if os.path.lexists(qdest):
                    qdest = qdest + "." + uuid.uuid4().hex[:6]
                shutil.move(target, qdest)
            if byte_map is not None and inner in byte_map:
                with open(byte_map[inner], "rb") as stream:
                    data = stream.read()
            else:
                data = self._baseline_bytes_for(repo_rel, inner)
            if data is None:
                raise DeliveryError(f"cannot restore baseline bytes for {repo_rel}:{inner}")
            baseline_rec = snap_base.get(inner) or {}
            secure_write_bytes(target, data)
            os.chmod(target, (baseline_rec.get("mode") or 0o644) & 0o7777)

    def enforce_scope_and_quarantine(self, actor, turn_guard=None):
        ordinary_reports = []
        quarantine_root = os.path.join(self.state_dir, "quarantine", time.strftime("%Y%m%dT%H%M%S"),
                                       uuid.uuid4().hex[:6])
        for entry in (self.state.get("scope") or {}).get("repos") or []:
            repo_rel = entry["repo"]
            repo_abs = os.path.realpath(os.path.join(self.workspace_root, repo_rel))
            ex = self._excluded_dirs_for_repo(repo_rel)
            baseline_snap = self._baseline_snapshot_for(repo_rel)
            current_snap = snapshot_tree(repo_abs, ex["skip_dirs"], ex["skip_files"])
            current_snap.pop(".", None)
            q_sub = f"{self._repo_slug(repo_rel)}-{uuid.uuid4().hex[:4]}"
            qbase = os.path.join(quarantine_root, q_sub)
            if turn_guard is not None and repo_rel not in set(turn_guard["turn_repos"]):
                pre_snap = turn_guard["pre_snaps"].get(repo_rel, {})
                nonturn_ordinary, nonturn_hard = find_scope_violations(pre_snap, current_snap, [])
                if nonturn_hard:
                    self.guard_git()
                    self.guard_secret_files(actor)
                    raise DeliveryError(f"{actor} touched protected Git/secret/symlink paths in non-target {repo_rel}: "
                                        f"{nonturn_hard[:10]}")
                if nonturn_ordinary:
                    restore_inner = [p for p, rec in pre_snap.items()
                                     if rec.get("type") == "file" and current_snap.get(p) != rec]
                    new_roots = []
                    for p in sorted((x for x in nonturn_ordinary if x not in pre_snap),
                                    key=lambda x: (x.count("/"), x)):
                        if not any(p == r or p.startswith(r + "/") for r in new_roots):
                            new_roots.append(p)
                    moved = []
                    for p in new_roots:
                        target = os.path.join(repo_abs, p)
                        if os.path.lexists(target):
                            qdest = os.path.join(qbase, "new-files", p)
                            os.makedirs(os.path.dirname(qdest), mode=0o700, exist_ok=True)
                            shutil.move(target, qdest)
                            moved.append(p)
                    self._restore_repo_baseline_paths(repo_rel, restore_inner, quarantine_root,
                                                      byte_map=turn_guard["backups"].get(repo_rel, {}),
                                                      snap_override=pre_snap, repo_label=f"{repo_rel}-{q_sub}")
                    self._prune_new_empty_dirs(repo_abs, pre_snap, qbase, "empty-dirs")
                    roots = []
                    for p in sorted(nonturn_ordinary, key=lambda x: (x.count("/"), x)):
                        if not any(p.startswith(r + "/") for r in roots):
                            roots.append(p)
                    for p in roots:
                        ordinary_reports.append({"repo": repo_rel, "path": f"{repo_rel}/{p}",
                                                 "cross_repo_write": True})
                continue

            ordinary, hard = find_scope_violations(baseline_snap, current_snap, entry["allowed_writes"])
            if hard:
                self.guard_git()
                self.guard_secret_files(actor)
                raise DeliveryError(f"{actor} violated protected Git/secret/symlink paths in {repo_rel}: {hard[:10]}")
            if not ordinary:
                continue
            to_restore = sorted(p for p, rec in baseline_snap.items()
                                if rec.get("type") == "file" and not allowed(p, entry["allowed_writes"])
                                and current_snap.get(p) != rec)
            new_roots = []
            for p in sorted((x for x in ordinary if x not in baseline_snap), key=lambda x: (x.count("/"), x)):
                if not any(p == r or p.startswith(r + "/") for r in new_roots):
                    new_roots.append(p)
            extra_quar = [p for p in ordinary
                          if p in baseline_snap and baseline_snap[p].get("type") == "dir"
                          and os.path.lexists(os.path.join(repo_abs, p))
                          and not os.path.isdir(os.path.join(repo_abs, p))]
            moved = []
            for p in sorted(set(new_roots + extra_quar), key=lambda p: (p.count("/"), p)):
                target = os.path.join(repo_abs, p)
                if os.path.lexists(target):
                    if any(p == m or p.startswith(m + "/") for m in moved):
                        continue
                    qdest = os.path.join(qbase, "new-files", p)
                    os.makedirs(os.path.dirname(qdest), mode=0o700, exist_ok=True)
                    shutil.move(target, qdest)
                    moved.append(p)
            self._restore_repo_baseline_paths(repo_rel, to_restore, quarantine_root, repo_label=f"{repo_rel}-{q_sub}")
            for d_name, d_rec in sorted(baseline_snap.items()):
                if d_rec.get("type") == "dir" and d_name != ".":
                    dp_abs = os.path.join(repo_abs, d_name)
                    if os.path.isdir(dp_abs) and not os.path.islink(dp_abs):
                        os.chmod(dp_abs, (d_rec.get("mode") or 0o755) & 0o7777)
            self._prune_new_empty_dirs(repo_abs, baseline_snap, qbase, "empty-dirs")
            after_snap = snapshot_tree(repo_abs, ex["skip_dirs"], ex["skip_files"])
            after_snap.pop(".", None)
            remaining, hard_after = find_scope_violations(baseline_snap, after_snap, entry["allowed_writes"])
            if remaining or hard_after:
                raise DeliveryError(f"{actor} left unrestorable out-of-scope changes in {repo_rel}: "
                                    f"{(remaining + hard_after)[:10]}")
            roots = []
            for p in sorted(ordinary, key=lambda x: (x.count("/"), x)):
                if not any(p.startswith(r + "/") for r in roots):
                    roots.append(p)
            for p in roots:
                ordinary_reports.append({"repo": repo_rel, "path": f"{repo_rel}/{p}"})
        if ordinary_reports:
            self.state.setdefault("scope_violations_history", []).append(
                {"actor": actor, "at": utcnow(), "paths": [r["path"] for r in ordinary_reports]})
        return ordinary_reports

    def check_scope_drift_or_stop(self):
        branch_issues = []
        head_issues = []
        for entry in (self.state.get("scope") or {}).get("repos") or []:
            repo_rel = entry["repo"]
            repo_abs = os.path.realpath(os.path.join(self.workspace_root, repo_rel))
            branch = repo_branch_name(repo_abs)
            expected_branch = entry.get("expected_branch")
            branch_bad = branch in ("", "HEAD") or bool(expected_branch and branch != expected_branch)
            if branch_bad:
                template = self.contract["workspace_config"]["branch_required_template"]
                shown_branch = expected_branch or branch or "non-detached"
                branch_issues.append({"service": repo_rel, "repo": repo_rel,
                                      "expected_branch": shown_branch, "current_branch": branch or None,
                                      "base_branch": entry["base_branch"],
                                      "owner_line": render(template, {"service": repo_rel,
                                                                    "expected_branch": shown_branch,
                                                                    "base_branch": entry["base_branch"]})})
                continue
            meta = (self.state.get("repo_baselines_meta") or {}).get(repo_rel)
            if meta and not self.state.get("rebaseline_requested"):
                head = repo_head_commit(repo_abs)
                if head != meta["head_sha"]:
                    head_issues.append({"repo": repo_rel, "expected_head": meta["head_sha"], "actual_head": head})
        if branch_issues:
            self.state.update({"status": "awaiting_owner", "read_only_turn": None,
                               "pending_owner_action": {"kind": "branch_required", "repos": branch_issues,
                                                        "owner_line": branch_issues[0]["owner_line"]}})
            self.save()
            return True
        if head_issues:
            self.state.update({"status": "awaiting_owner", "read_only_turn": None,
                               "pending_owner_action": {"kind": "head_drift", "repos": head_issues}})
            self.save()
            return True
        return False

    def phase_preflight_scope(self):
        repos = (self.state.get("scope") or {}).get("repos") or []
        if not repos:
            raise ContractError("approved scope has no repositories")
        if self.state.get("rebaseline_requested"):
            for entry in repos:
                repo_rel = entry["repo"]
                self.state.get("repo_baselines_meta", {}).pop(repo_rel, None)
                self.state.get("repo_secret_ledgers", {}).pop(repo_rel, None)
                self.state.get("repo_git_baselines", {}).pop(repo_rel, None)
            self.baseline = {k: v for k, v in self.baseline.items()
                             if not any(k.startswith(r["repo"] + "/") for r in repos)}
            atomic_json(self.baseline_path, self.baseline)
        missing_meta = [entry for entry in repos if entry["repo"] not in self.state.get("repo_baselines_meta", {})]
        branch_mismatches = []
        for entry in repos:
            repo_rel = entry["repo"]
            repo_abs = os.path.realpath(os.path.join(self.workspace_root, repo_rel))
            git_marker = os.path.join(repo_abs, ".git")
            if os.path.islink(git_marker) or not (os.path.isdir(git_marker) or os.path.isfile(git_marker)):
                raise DeliveryError(f"scope repo lacks a local .git directory or gitfile: {repo_rel}")
            top = local_process(["git", "-C", repo_abs, "rev-parse", "--show-toplevel"], check=False)
            if top.returncode != 0 or os.path.realpath(top.stdout.decode("utf-8", "replace").strip()) != repo_abs:
                raise DeliveryError(f"scope repo is not its own git worktree root: {repo_rel}")
            branch = repo_branch_name(repo_abs)
            expected_branch = entry.get("expected_branch")
            if branch in ("", "HEAD") or (expected_branch and branch != expected_branch):
                template = self.contract["workspace_config"]["branch_required_template"]
                shown_branch = expected_branch or branch or "non-detached"
                branch_mismatches.append({"service": repo_rel, "repo": repo_rel,
                                          "expected_branch": shown_branch, "current_branch": branch or None,
                                          "base_branch": entry["base_branch"],
                                          "owner_line": render(template, {"service": repo_rel,
                                                                        "expected_branch": shown_branch,
                                                                        "base_branch": entry["base_branch"]})})
        if branch_mismatches:
            self.state.update({"status": "awaiting_owner",
                               "pending_owner_action": {"kind": "branch_required", "repos": branch_mismatches,
                                                        "owner_line": branch_mismatches[0]["owner_line"]}})
            self.save()
            return 5
        if self.check_scope_drift_or_stop():
            return 5
        for entry in missing_meta:
            self._baseline_repo(entry)
        if self.state.get("rebaseline_requested"):
            self.state["rebaseline_requested"] = False
        self.guard_git()
        self.guard_secret_files("preflight_scope")
        scope_set = {r["repo"] for r in repos}
        self.state["non_scope_status_baseline"] = {
            e["path"]: repo_status_porcelain(os.path.realpath(os.path.join(self.workspace_root, e["path"])))
            for e in self.state.get("inventory") or [] if e["path"] not in scope_set}
        self.state.update({"phase": "plan", "status": "ready"})
        self.save()
        self.event("workspace_scope_preflight_done", scope_version=self.state.get("scope_version"))
        return None

    def new_active_attempt(self, checkpoint, target_repos, check_ids, final_stage):
        number = len(checkpoint["attempts"]) + 1
        attempt_dir = os.path.join("checkpoints", f"{checkpoint['number']:04d}", f"attempt-{number:02d}")
        os.makedirs(os.path.join(self.state_dir, attempt_dir), mode=0o700, exist_ok=True)
        active = {
            "number": number, "directory": attempt_dir, "target_repos": list(target_repos),
            "final_stage": bool(final_stage), "check_ids": list(check_ids), "lanes": [],
            "executor_log": None, "executor_stdout_sha256": None, "executor_stderr_sha256": None,
            "executor_process_sha256": None, "executor_process": None, "executor_failure": None,
            "required_changes": [], "required_change_failures": [], "checks": [], "artifacts": [],
            "reviews": [], "evidence_revision": 0, "evidence": None, "evidence_sha256": None,
            "evidence_tree_sha256": None, "scope_violations_this_attempt": [], "protocol_retries": {},
            "reviewer_modes": {}, "protocol_errors": [],
        }
        self.state["active_attempt"] = active
        self.save()
        return active

    def phase_plan_next(self):
        scope_repos = self.state["scope"]["repos"]
        scope_map = {r["repo"]: r for r in scope_repos}
        base_waves = topological_waves(scope_repos)
        correction = self.state.get("correction_repos")
        if correction:
            wave_sets = [w for w in base_waves]
            targets_all = set(correction)
            ready = []
            for wave in wave_sets:
                for repo in wave:
                    if repo not in targets_all:
                        continue
                    deps = scope_map[repo].get("depends_on") or []
                    if all(dep not in targets_all for dep in deps):
                        ready.append(repo)
            wave_repos = sorted(ready)
            if not wave_repos:
                wave_repos = sorted(targets_all)
            remaining_corr = sorted(targets_all - set(wave_repos))
            self.state["correction_repos"] = remaining_corr or None
            checkpoint = {"number": len(self.state["checkpoints"]) + 1,
                          "name": f"scope-fix-{len(self.state['checkpoints']) + 1}",
                          "instruction": self.state.get("pending_correction") or self.contract["task"],
                          "repos": wave_repos, "checks": sorted({c for r in wave_repos for c in scope_map[r]["checks"]}),
                          "artifacts": [], "final": False, "base_run_mode": "targeted", "run_mode": "targeted",
                          "attempts": []}
            self.state["checkpoints"].append(checkpoint)
            self.state["current_checkpoint"] = checkpoint["number"]
            self.state["pending_instruction"] = checkpoint["instruction"]
            self.state["phase"] = "executor"
            self.state["status"] = "running"
            self.state["active_attempt"] = None
            self.save()
            return None

        next_wave = None
        for wave in base_waves:
            pending_in_wave = [r for r in wave
                               if (self.state.get("repo_progress") or {}).get(r, {}).get("status") != "completed"]
            if pending_in_wave:
                next_wave = pending_in_wave
                break
        if next_wave is not None:
            check_ids = sorted({c for r in next_wave for c in scope_map[r]["checks"]}
                               | set(self.contract["workspace_config"]["wave_gate_checks"]))
            instruction = "; ".join(f"{r}: {scope_map[r].get('instruction') or scope_map[r].get('notes') or ''}"
                                   for r in next_wave)
            checkpoint = {"number": len(self.state["checkpoints"]) + 1, "name": f"wave-{len(self.state['checkpoints']) + 1}",
                          "instruction": instruction or self.contract["task"], "repos": next_wave, "checks": check_ids,
                          "artifacts": [], "final": False, "base_run_mode": "wave", "run_mode": "wave", "attempts": []}
            self.state["checkpoints"].append(checkpoint)
            self.state["current_checkpoint"] = checkpoint["number"]
            self.state["pending_instruction"] = checkpoint["instruction"]
            self.state["active_attempt"] = None
            self.state["phase"] = "executor"
            self.state["status"] = "running"
            self.save()
            return None

        scope_check_union = {c for r in scope_repos for c in r["checks"]}
        scope_repo_set = set(scope_map)
        applicable_dod = {c["id"] for c in self.contract["definition_of_done"]["checks"]
                          if not c.get("repo")
                          or resolve_repo_name(c["repo"], self.state["inventory"]) in scope_repo_set}
        all_scope_ids = sorted(scope_check_union | applicable_dod)
        checkpoint = {"number": len(self.state["checkpoints"]) + 1, "name": "final-review",
                      "instruction": self.contract["task"], "repos": sorted(scope_map), "checks": all_scope_ids,
                      "artifacts": [], "final": True, "base_run_mode": "final", "run_mode": "final", "attempts": []}
        self.state["checkpoints"].append(checkpoint)
        self.state["current_checkpoint"] = checkpoint["number"]
        self.new_active_attempt(checkpoint, sorted(scope_map), all_scope_ids, final_stage=True)
        self.state["phase"] = "checks"
        self.state["status"] = "running"
        self.save()
        return None

    def build_executor_lane(self, repo_rel, checkpoint, active, index, correction):
        executor = self.contract["executor"]
        cli = role_cli(executor, "executor")
        if cli == "kimi":
            ensure_kimi_thinking_effort(executor["home"], executor["effort"])
        repo_abs = os.path.realpath(os.path.join(self.workspace_root, repo_rel))
        scope_entry = next(r for r in self.state["scope"]["repos"] if r["repo"] == repo_rel)
        impact_row = next((r for r in (self.state.get("impact_map") or {}).get("repos") or []
                           if r["repo"] == repo_rel), {})
        instruction = scope_entry.get("instruction") or scope_entry.get("notes") or impact_row.get("reason") or ""
        upstream = []
        for rel, prog in sorted((self.state.get("repo_progress") or {}).items()):
            if prog.get("status") == "completed" and rel != repo_rel:
                upstream.append({"repo": rel, "status": "completed",
                                 "summary": (prog.get("summary") or "")[:1000]})
        prompt = render(self.workspace_template("executor.md"), {
            "task": self.contract["task"],
            "contract": prompt_json_text(self.role_contract("executor", repo_rel)),
            "repository": repo_abs, "repo": repo_rel,
            "allowed_writes": prompt_json_text(scope_entry["allowed_writes"]),
            "checkpoint": checkpoint["name"], "stage_name": checkpoint["name"],
            "instruction": instruction or self.contract["task"],
            "impact_json": prompt_json_text(impact_row or {}),
            "upstream_json": prompt_json_text(upstream),
            "assumptions_block": prompt_json_text(self.state.get("assumptions") or []),
            "spec_gaps_block": prompt_json_text(self.state.get("spec_gaps") or []),
            "rules_block": self.rule_block_text(repo_rel=repo_rel),
            "spec_block": self.spec_block_text(),
            "correction": correction or "None."})
        prompt = redact_text(prompt)
        global_turn = self.state.get("executor_turns", 0) + index + 1
        lane_dir_rel = os.path.join(active["directory"], f"repo-{index}-executor-turn-{global_turn:04d}")
        lane_abs = os.path.join(self.state_dir, lane_dir_rel)
        os.makedirs(lane_abs, mode=0o700, exist_ok=True)
        prompt_path = os.path.join(lane_abs, "prompt.txt")
        secure_write(prompt_path, prompt)
        repo_session_id = (self.state.get("repo_executor_sessions") or {}).get(repo_rel)
        resumed = bool(self.state.get("repo_executor_started", {}).get(repo_rel) and repo_session_id)
        pi_session_dir = None
        if cli == "pi":
            session_id = repo_session_id or str(uuid.uuid4())
            self.state.setdefault("repo_executor_sessions", {})[repo_rel] = session_id
            pi_session_dir = os.path.join(self.state_dir, "pi-sessions", f"executor-{self._repo_slug(repo_rel)}")
            os.makedirs(pi_session_dir, mode=0o700, exist_ok=True)
        else:
            session_id = repo_session_id
        stdin_text = None
        aux_path = None
        command = None
        if cli == "codex":
            command = list(executor["command"])
            if resumed:
                command += ["resume", session_id]
            command += ["--model", executor["model"], "-c", f'model_reasoning_effort="{executor["effort"]}"',
                        "-c", f'model_provider="{executor["provider"]}"',
                        "-c", 'cli_auth_credentials_store="auto"',
                        "-c", 'sandbox_workspace_write.network_access=false', "--ignore-user-config", "--ignore-rules",
                        "--strict-config"]
            if resumed:
                command += ["-c", 'sandbox_mode="workspace-write"']
            else:
                command += ["--sandbox", "workspace-write", "-C", repo_abs, "--color", "never"]
            aux_path = os.path.join(lane_abs, "last-message.fifo")
            command += ["--json", "--output-last-message", aux_path, "-"]
            stdin_text = prompt
        elif cli == "kimi":
            command = list(executor["command"])
            if resumed:
                command += ["-S", session_id]
            else:
                profile_path = os.path.join(self.state_dir, f"executor-{self._repo_slug(repo_rel)}-agent.md")
                secure_write(profile_path, "---\nname: supervised-delivery-workspace-executor\n"
                             "description: Workspace service repo executor\ntools:\n  - Read\n  - Grep\n  - Glob\n"
                             "  - Edit\n  - Write\n  - Bash\n---\nEdit only approved scope in your repository.\n")
                command += ["--agent-file", profile_path]
            command += ["-p", prompt_argument(prompt, prompt_path, "executor"),
                        "--output-format", "stream-json",
                        "--model", executor.get("model_alias", executor["model"]), "--yolo"]
        else:
            command = list(executor["command"]) + _pi_common_flags(executor) + [
                "--tools", "read,bash,edit,write,grep,find,ls", "--no-mcp", "--session-dir", pi_session_dir,
                "--session-id", session_id, "--", prompt_argument(prompt, prompt_path, "executor")]
        return {"index": index, "repo": repo_rel, "cwd": repo_abs, "directory": lane_dir_rel,
                "executor_log": lane_dir_rel, "session_id": session_id, "session_dir": pi_session_dir,
                "argv": command, "stdin_text": stdin_text, "aux_path": aux_path,
                "prompt_sha256": hashlib.sha256(prompt.encode("utf-8")).hexdigest(),
                "status": "prepared", "started": False}

    def complete_workspace_lane(self, lane, intent, result):
        directory = os.path.join(self.state_dir, lane["directory"])
        cli = role_cli(self.contract["executor"], "executor")
        lane["status"] = "completed_process"
        lane["started"] = True
        if cli == "codex":
            message = redact_malformed_text(result.pop("aux_output", b"").decode("utf-8", errors="replace"))
            last_path = os.path.join(directory, "last-message.txt")
            secure_write(last_path, message)
            result["last_message"] = relative_path(last_path, self.state_dir)
            result["last_message_sha256"] = hashlib.sha256(message.encode("utf-8")).hexdigest()
        result.update({"argv": lane["argv"], "cwd": lane["cwd"],
                       "stdout": relative_path(directory, self.state_dir) + "/stdout.json",
                       "stderr": relative_path(directory, self.state_dir) + "/stderr.log"})
        result["stdout_sha256"] = sha256_file(os.path.join(directory, "stdout.json"))
        result["stderr_sha256"] = sha256_file(os.path.join(directory, "stderr.log"))
        if result["exit_code"] == 127:
            raise DeliveryError(f"executor CLI could not start for {lane['repo']}; see {directory}")
        failure = self._executor_adapter_outcome(
            directory, result, expected_session=lane.get("session_id") or None,
            session_dir=lane.get("session_dir"), update_state_session=False, cwd=lane["cwd"])
        lane["executor_stdout_sha256"] = result["stdout_sha256"]
        lane["executor_stderr_sha256"] = result["stderr_sha256"]
        lane["rollout_identity"] = result.get("rollout_identity")
        lane["executor_failure"] = failure
        lane["executor_session_id"] = result.get("executor_session_id") or lane.get("session_id")
        lane["session_id"] = lane["executor_session_id"]
        lane["last_message"] = result.get("last_message")
        if lane["executor_session_id"]:
            self.state.setdefault("repo_executor_sessions", {})[lane["repo"]] = lane["executor_session_id"]
            self.state.setdefault("repo_executor_started", {})[lane["repo"]] = True
        result["executor_failure"] = failure
        result["executor_session_id"] = lane["executor_session_id"]
        result["executor_log"] = lane.get("executor_log")
        atomic_json(os.path.join(directory, "process.json"), result)
        lane["executor_process_sha256"] = sha256_file(os.path.join(directory, "process.json"))
        self.complete_intent(intent, result, save=False)
        response_text = (result.get("executor_response") or {}).get("result") or ""
        requests = self.parse_scope_expansion_requests(response_text)
        lane["scope_expansions"] = copy.deepcopy(requests)
        return lane, requests

    def lane_public_from_saved_process(self, lane, result):
        lane_obj = {k: v for k, v in lane.items() if k not in ("stdin_text", "aux_path")}
        lane_obj.update({"status": "completed_process", "started": True})
        for key in ("executor_stdout_sha256", "executor_stderr_sha256", "rollout_identity",
                    "executor_failure", "executor_session_id", "last_message", "executor_log"):
            if result.get(key) is not None or key in lane_obj:
                lane_obj[key] = result.get(key)
        lane_obj["executor_stdout_sha256"] = result.get("stdout_sha256") or result.get("executor_stdout_sha256")
        lane_obj["executor_stderr_sha256"] = result.get("stderr_sha256") or result.get("executor_stderr_sha256")
        if lane_obj.get("executor_session_id"):
            lane_obj["session_id"] = lane_obj["executor_session_id"]
            self.state.setdefault("repo_executor_sessions", {})[lane_obj["repo"]] = lane_obj["executor_session_id"]
            self.state.setdefault("repo_executor_started", {})[lane_obj["repo"]] = True
        process_path = os.path.join(self.state_dir, lane["directory"], "process.json")
        lane_obj["executor_process_sha256"] = optional_sha256_file(process_path)
        return lane_obj

    def parse_scope_expansion_requests(self, text):
        candidates = []
        ignored = []
        for match in re.finditer(r"^SCOPE_EXPANSION_REQUEST:\s*(\[.*\])\s*$", text or "", re.M):
            try:
                items = json.loads(match.group(1))
            except ValueError:
                ignored.append({"raw": match.group(1)[:200], "reason": "invalid JSON"})
                continue
            if not isinstance(items, list):
                ignored.append({"raw": match.group(1)[:200], "reason": "not a JSON array"})
                continue
            for item in items:
                if not isinstance(item, dict) or not isinstance(item.get("reason"), str) \
                        or not item["reason"].strip() or not isinstance(item.get("evidence_file"), str) \
                        or not item["evidence_file"].strip():
                    ignored.append({"item": str(item)[:200], "reason": "missing reason or evidence_file"})
                    continue
                if item.get("line") is None and item.get("symbol") is None:
                    ignored.append({"item": str(item)[:200], "reason": "missing line or symbol"})
                    continue
                hint = item.get("repo") or item.get("repo_path_hint")
                rel = resolve_repo_name(hint, self.state["inventory"]) if hint else None
                if rel is None:
                    ev_path = item["evidence_file"].replace("\\", "/")
                    matches = [e["path"] for e in self.state["inventory"]
                               if ev_path == e["path"] or ev_path.startswith(e["path"] + "/")]
                    rel = max(matches, key=len) if matches else None
                if rel is None or excluded_repo_rel(rel, self.contract["workspace_config"]) \
                        or next((e for e in self.state["inventory"] if e["path"] == rel), {}).get("excluded"):
                    ignored.append({"item": str(item)[:200], "reason": "repo not inventoried or excluded"})
                    continue
                scope_map = {r["repo"]: r for r in self.state["scope"]["repos"]}
                if rel in scope_map:
                    ignored.append({"item": str(item)[:200], "reason": "repo already in approved scope"})
                    continue
                ev_ref = {"path": item["evidence_file"], "repo": rel}
                if item.get("line") is not None:
                    ev_ref["line"] = item["line"]
                if item.get("symbol") is not None:
                    ev_ref["symbol"] = item["symbol"]
                try:
                    verified = verify_evidence_item(
                        ev_ref, self.workspace_root,
                        self.state["inventory"], rel, label="scope_expansion.evidence_file",
                        workspace_config=self.contract["workspace_config"])
                except ContractError as exc:
                    ignored.append({"item": str(item)[:200], "reason": str(exc)[:300]})
                    continue
                candidate = {"repo": rel, "reason": item["reason"].strip(), "evidence": [verified]}
                for k in ("expected_branch", "base_branch"):
                    if isinstance(item.get(k), str) and item[k].strip():
                        candidate[k] = item[k].strip()
                candidates.append(candidate)
        if ignored:
            self.state.setdefault("ignored_scope_requests", []).extend(ignored)
        return candidates

    def phase_executor_run(self):
        checkpoint = self.state["checkpoints"][-1]
        if self.check_scope_drift_or_stop():
            return 5
        scope_map = {r["repo"]: r for r in self.state["scope"]["repos"]}
        mode = checkpoint.get("run_mode") or checkpoint.get("base_run_mode") or "wave"
        if mode == "targeted":
            remaining_corr = self.state.get("correction_repos")
            if remaining_corr:
                targets_all = set(remaining_corr)
                targets = []
                for wave in topological_waves(list(scope_map.values())):
                    ready_wave = sorted(r for r in wave if r in targets_all and all(
                        dep not in targets_all for dep in (scope_map[r].get("depends_on") or [])))
                    if ready_wave:
                        targets = ready_wave
                        break
                if not targets:
                    targets = sorted(targets_all)
            else:
                targets = [r for r in checkpoint["repos"]
                           if (self.state.get("repo_progress") or {}).get(r, {}).get("status") != "completed"]
        else:
            targets = [r for r in checkpoint["repos"]
                       if (self.state.get("repo_progress") or {}).get(r, {}).get("status") != "completed"]
        targets = sorted(set(targets))
        if not targets:
            self.state["phase"] = "plan"
            self.state["status"] = "running"
            self.save()
            return None

        verify_repos = sorted(set(targets) | {
            r for r in checkpoint["repos"]
            if (self.state.get("repo_progress") or {}).get(r, {}).get("status") != "completed"})
        clean_tree_map = self.state.get("repo_clean_executor_tree") or {}
        current_repo_hashes = self.repo_tree_hashes_map()
        exec_targets = [r for r in targets if clean_tree_map.get(r) != current_repo_hashes.get(r)]
        if not exec_targets:
            self.state["active_attempt"] = None
            active = self.new_active_attempt(checkpoint, verify_repos, sorted({
                c for r in verify_repos for c in scope_map[r]["checks"]} | set(self.contract["workspace_config"]["wave_gate_checks"])),
                final_stage=False)
            active["verify_repos"] = verify_repos
            active["lanes"] = []
            self.state["phase"] = "checks"
            self.state["status"] = "running"
            self.save()
            return None
        targets = exec_targets

        active = self.state.get("active_attempt")
        prepared = active is not None and active.get("lanes_prepared") and not active.get("lanes_finished")
        if active is None or not prepared:
            check_ids = sorted({c for r in verify_repos for c in scope_map[r]["checks"]}
                               | set(self.contract["workspace_config"]["wave_gate_checks"]))
            active = self.new_active_attempt(checkpoint, targets, check_ids, final_stage=False)
            active["verify_repos"] = verify_repos
            correction = self.state.get("pending_correction")
            if mode == "targeted" and checkpoint.get("base_run_mode") == "final":
                prior_review = self._last_evidence_attempt(checkpoint)
                base_corr = (prior_review or {}).get("correction")
                if base_corr and correction and correction != base_corr:
                    correction = utf8_byte_prefix(
                        base_corr + "\n\nSub-wave check failure in current targets:\n" + correction, 32000)
                elif base_corr and not correction:
                    correction = base_corr
            lanes = []
            for index, repo_rel in enumerate(targets):
                lane = self.build_executor_lane(repo_rel, checkpoint, active, index, correction)
                lane_abs = os.path.join(self.state_dir, lane["directory"])
                prompt = open(os.path.join(lane_abs, "prompt.txt"), encoding="utf-8").read()
                binding = {"checkpoint": checkpoint["number"], "attempt": active["number"], "lane": index,
                           "repo": repo_rel, "prompt_sha256": lane["prompt_sha256"]}
                intent = self.admit_call("executor", "", lane_abs, lane["argv"], binding)
                lane["intent_id"] = intent["intent_id"]
                lanes.append(lane)
            active["lanes"] = [{k: v for k, v in lane.items() if k not in ("stdin_text", "aux_path")}
                               for lane in lanes]
            active["lanes_prepared"] = True
            active["lanes_finished"] = False
            atomic_json(os.path.join(self.state_dir, active["directory"], "lanes-private.json"),
                        [{k: lane[k] for k in ("stdin_text", "aux_path")} for lane in lanes])
            self.save()
        else:
            lanes_meta = active["lanes"]
            lanes = []
            priv = load_json(os.path.join(self.state_dir, active["directory"], "lanes-private.json"))
            for index, meta in enumerate(lanes_meta):
                lane = dict(meta)
                lane["stdin_text"] = priv[index]["stdin_text"]
                lane["aux_path"] = priv[index]["aux_path"]
                lane["argv"] = [x for x in lane.get("argv") or []] or self._reload_lane_argv(meta)
                lanes.append(lane)

        executor = self.contract["executor"]
        cli = role_cli(executor, "executor")
        max_workers = min(self.contract.get("max_parallel_executors", 2), len(lanes))
        timeouts = [min(executor.get("timeout_seconds", 3600), self.remaining_seconds()) for _ in lanes]
        intents = []
        for lane in lanes:
            if lane.get("intent_id"):
                intents.append(next(i for i in self.state["intents"] if i["intent_id"] == lane["intent_id"]))
            else:
                lane_abs = os.path.join(self.state_dir, lane["directory"])
                intents.append(self.admit_call("executor", "", lane_abs, lane["argv"],
                                               {"checkpoint": checkpoint["number"], "attempt": active["number"],
                                                "lane": lane["index"], "repo": lane["repo"]}))
                lane["intent_id"] = intents[-1]["intent_id"]

        def run_lane(index):
            lane = lanes[index]
            lane_abs = os.path.join(self.state_dir, lane["directory"])
            intent = intents[index]

            def mark_started_no_save():
                intent["status"] = "started"

            return run_process(lane["argv"], lane["cwd"], os.path.join(lane_abs, "stdout.json"),
                               os.path.join(lane_abs, "stderr.log"), timeouts[index],
                               stdin_text=lane.get("stdin_text"), lock_fd=self.repository_lock.stream.fileno(),
                               aux_path=lane.get("aux_path"), on_start=mark_started_no_save,
                               start_marker=os.path.join(lane_abs, "started"),
                               home=None if cli == "pi" else executor["home"])

        turn_guard = self.state.get("active_attempt", {}).get("turn_isolation_guard") if prepared else None
        if turn_guard is None:
            turn_guard = self._prepare_turn_isolation_guard(targets)
        active["turn_isolation_guard"] = turn_guard
        self.save()

        lane_public_by_index = {}
        expansions_by_index = {}
        for index, lane in enumerate(lanes):
            lane_abs = os.path.join(self.state_dir, lane["directory"])
            process_path = os.path.join(lane_abs, "process.json")
            if lane.get("executor_process_sha256") and os.path.isfile(process_path) \
                    and sha256_file(process_path) == lane["executor_process_sha256"]:
                lane_pub = {k: v for k, v in lane.items() if k not in ("stdin_text", "aux_path")}
                lane_public_by_index[index] = lane_pub
                if "scope_expansions" in lane_pub:
                    expansions_by_index[index] = copy.deepcopy(lane_pub.get("scope_expansions") or [])
                else:
                    saved_res = load_json(process_path)
                    resp = (saved_res.get("executor_response") or {}).get("result") or ""
                    expansions_by_index[index] = self.parse_scope_expansion_requests(resp)
                    lane_pub["scope_expansions"] = copy.deepcopy(expansions_by_index[index])
            elif prepared and os.path.isfile(process_path) \
                    and intents[index].get("status") in ("completed", "failed"):
                result_saved = load_json(process_path)
                lane_pub = self.lane_public_from_saved_process(lane, result_saved)
                lane_public_by_index[index] = lane_pub
                resp = (result_saved.get("executor_response") or {}).get("result") or ""
                expansions_by_index[index] = self.parse_scope_expansion_requests(resp)
                lane_pub["scope_expansions"] = copy.deepcopy(expansions_by_index[index])
                active["lanes"][index] = lane_pub
                self.event("workspace_lane_completion_recovered", repo=lane["repo"], index=index)
        if lane_public_by_index:
            self.save()

        to_run = []
        for index, lane in enumerate(lanes):
            if index in lane_public_by_index:
                continue
            if prepared:
                intent = intents[index]
                retryable = intent.get("status") == "reconciled" \
                    and (intent.get("reconciliation") or {}).get("decision") == "allow_retry"
                if not retryable:
                    raise DeliveryError(
                        f"workspace lane executor intent {intent['intent_id']} for {lane['repo']} has unknown or closed "
                        "outcome without a verified saved lane result; owner reconciliation is required before repeating")
            to_run.append(index)

        results = [None] * len(lanes)
        if to_run:
            with FileLock(os.path.join(self.state_dir, "executor.lock")):
                with concurrent.futures.ThreadPoolExecutor(max_workers=min(max_workers, len(to_run))) as pool:
                    futures = {pool.submit(run_lane, i): i for i in to_run}
                    for future, index in futures.items():
                        results[index] = future.result()
                        lane_obj, req = self.complete_workspace_lane(lanes[index], intents[index], results[index])
                        lane_public = {k: v for k, v in lane_obj.items() if k not in ("stdin_text", "aux_path")}
                        lane_public_by_index[index] = lane_public
                        expansions_by_index[index] = req
                        active["lanes"][index] = lane_public
                        self.save()

        lane_out = [lane_public_by_index[i] for i in sorted(lane_public_by_index)]
        expansions = []
        failures = []
        for index in sorted(lane_public_by_index):
            lane_public = lane_public_by_index[index]
            expansions.extend(expansions_by_index.get(index) or [])
            if lane_public.get("executor_failure"):
                failures.append(f"{lane_public['repo']}: {lane_public['executor_failure']}")

        active["lanes"] = lane_out
        active["lanes_finished"] = True
        self.state["last_executor_lanes"] = copy.deepcopy(lane_out)
        active["executor_failure"] = "; ".join(failures) if failures else None
        active["executor_log"] = lane_out[0]["executor_log"] if lane_out else None
        if lane_out:
            active["executor_stdout_sha256"] = lane_out[0].get("executor_stdout_sha256")
            active["executor_stderr_sha256"] = lane_out[0].get("executor_stderr_sha256")
            active["executor_process_sha256"] = lane_out[0].get("executor_process_sha256")
        violations = self.enforce_scope_and_quarantine("executor", turn_guard=turn_guard)
        active["scope_violations_this_attempt"] = violations
        clean_map = self.state.setdefault("repo_clean_executor_tree", {})
        for lane in lane_out:
            if not lane.get("executor_failure"):
                clean_map[lane["repo"]] = self.repo_tree_hashes_map().get(lane["repo"])
        self.guard_git()
        self.guard_secret_files("executor")
        self.save()

        if expansions:
            suggested_repos = []
            first_branch = next((r["expected_branch"] for r in self.state["scope"]["repos"]), "feature/change")
            default_base = self.contract["workspace_config"].get("default_base_branch") or "main"
            for cand in expansions:
                existing = next((r for r in self.state["scope"]["repos"] if r["repo"] == cand["repo"]), None)
                entry = {"repo": cand["repo"],
                         "expected_branch": cand.get("expected_branch") or (existing or {}).get("expected_branch") or first_branch,
                         "base_branch": cand.get("base_branch") or (existing or {}).get("base_branch") or default_base,
                         "allowed_writes": (existing or {}).get("allowed_writes") or [],
                         "checks": (existing or {}).get("checks") or list(self.check_ids_list())[:1],
                         "depends_on": (existing or {}).get("depends_on") or [], "notes": cand["reason"]}
                ev_inner = os.path.relpath(os.path.join(self.workspace_root, cand["evidence"][0]["path"]),
                                          os.path.join(self.workspace_root, cand["repo"]))
                if not entry["allowed_writes"]:
                    entry["allowed_writes"] = [ev_inner]
                suggested_repos.append(entry)
            sug_path = os.path.join(self.state_dir, "suggested-expansion.json")
            atomic_json(sug_path, {"repos": suggested_repos, "assumptions": []})
            exp_action = {"kind": "scope_expansion", "candidates": expansions,
                          "suggested_scope_path": sug_path,
                          "scope_version": self.state.get("scope_version", 1)}
            exp_action["request_id"] = _expansion_request_id(exp_action)
            self.state.update({"status": "awaiting_owner", "pending_owner_action": exp_action})
            self.event("scope_expansion_requested", repos=[c["repo"] for c in expansions])
            self.save()
            return 5

        self.state["phase"] = "checks"
        self.state["status"] = "running"
        self.save()
        return None

    def _reload_lane_argv(self, meta):
        lane_abs = os.path.join(self.state_dir, meta["directory"])
        proc = load_json(os.path.join(lane_abs, "process.json")) if os.path.isfile(os.path.join(lane_abs, "process.json")) else None
        if proc and isinstance(proc.get("argv"), list):
            return proc["argv"]
        raise DeliveryError(f"cannot recover executor argv for interrupted lane {meta['repo']}; owner reconciliation needed")

    def check_workdir(self, check):
        scope_paths = {r["repo"] for r in self.state["scope"]["repos"]}
        cwd_rel = check.get("cwd", ".")
        if check.get("repo") and check["repo"] not in ("<workspace>", "."):
            rel = resolve_repo_name(check["repo"], self.state["inventory"]) or check["repo"]
            if rel not in scope_paths:
                raise ContractError(f"check {check['id']} targets repo outside approved scope: {rel}")
            base = os.path.realpath(os.path.join(self.workspace_root, rel))
        else:
            base = os.path.realpath(self.workspace_root)
        cwd = os.path.realpath(os.path.join(base, cwd_rel))
        ensure_inside(cwd, base, f"check {check['id']} cwd")
        ensure_inside(cwd, self.workspace_root, f"check {check['id']} cwd workspace")
        if not os.path.isdir(cwd):
            raise ContractError(f"check {check['id']} cwd is not a directory: {cwd}")
        return cwd

    def repo_tree_hashes_map(self):
        result = {}
        for entry in self.state["scope"]["repos"]:
            repo_rel = entry["repo"]
            snap = self._repo_snapshot(repo_rel)
            result[repo_rel] = hashlib.sha256(json_text(snap).encode("utf-8")).hexdigest()
        return result

    def run_dod_checks(self, check_ids, active):
        selected = {c["id"]: c for c in self.contract["definition_of_done"]["checks"]}
        unknown = sorted(set(check_ids) - set(selected))
        if unknown:
            raise ContractError(f"unknown DoD check ids referenced: {unknown}")
        if self.check_scope_drift_or_stop():
            return False
        latest = self.state.setdefault("check_results_latest", {})
        history = self.state.setdefault("check_history", [])
        ids = list(dict.fromkeys(check_ids))
        out = []
        check_home = os.path.join(self.state_dir, "check-home")
        os.makedirs(check_home, mode=0o700, exist_ok=True)
        for check_id in ids:
            if self.check_scope_drift_or_stop():
                return False
            check = selected[check_id]
            cwd = self.check_workdir(check)
            cur_hashes = self.repo_tree_hashes_map()
            prev = latest.get(check_id)
            if prev and prev.get("exit_code") == 0 and prev.get("argv") == check["command"] \
                    and prev.get("env") == check.get("env") and prev.get("cwd") == cwd \
                    and (prev.get("repo_tree_hashes") or {}) == cur_hashes \
                    and optional_sha256_file(os.path.join(self.state_dir, prev["stdout"])) == prev.get("stdout_sha256") \
                    and optional_sha256_file(os.path.join(self.state_dir, prev["stderr"])) == prev.get("stderr_sha256"):
                out.append(prev)
                continue
            invocation = self.state["check_invocations"] + 1
            directory = os.path.join(self.state_dir, active["directory"], "checks",
                                     f"{check_id}-turn-{invocation:04d}")
            os.makedirs(directory, mode=0o700, exist_ok=True)
            binding = {"round": 1, "before_tree_sha256": cur_hashes.get("__combined__", ""),
                       "cwd": cwd, "repo_hashes": cur_hashes}
            intent = self.admit_call("check", check_id, directory, check["command"], binding,
                                     external=check.get("external_call", True))

            def mark_started():
                intent["status"] = "started"
                self.save()

            result = run_process(check["command"], cwd, os.path.join(directory, "stdout.log"),
                                 os.path.join(directory, "stderr.log"),
                                 min(check.get("timeout_seconds", 300), self.remaining_seconds()),
                                 lock_fd=self.repository_lock.stream.fileno(), on_start=mark_started,
                                 start_marker=os.path.join(directory, "started"), home=check_home,
                                 extra_env=check.get("env"))
            self.guard_git()
            self.guard_secret_files(f"check {check_id}")
            violations = self.enforce_scope_and_quarantine(f"check {check_id}")
            after_hashes = self.repo_tree_hashes_map()
            result.update({"id": check_id, "argv": check["command"], "cwd": cwd,
                           "stdout": relative_path(directory, self.state_dir) + "/stdout.log",
                           "stderr": relative_path(directory, self.state_dir) + "/stderr.log",
                           "before_repo_tree_hashes": cur_hashes, "repo_tree_hashes": after_hashes,
                           "tree_sha256": hashlib.sha256(json_text(after_hashes).encode("utf-8")).hexdigest(),
                           "scope_violations": violations})
            if check.get("env"):
                result["env"] = copy.deepcopy(check["env"])
            result["stdout_sha256"] = sha256_file(os.path.join(directory, "stdout.log"))
            result["stderr_sha256"] = sha256_file(os.path.join(directory, "stderr.log"))
            if intent["paid"]:
                result["usage"] = external_check_usage(os.path.join(directory, "stdout.log"))
            atomic_json(os.path.join(directory, "process.json"), result)
            self.complete_intent(intent, result, save=False)
            latest[check_id] = result
            if check.get("external_call", True):
                history.append(copy.deepcopy(result))
            out.append(result)
            self.save()
        active["checks"] = out
        current_hashes = self.repo_tree_hashes_map()
        self.guard_git()
        checks_green = all(r["exit_code"] == 0 and (r.get("repo_tree_hashes") or {}) == current_hashes for r in out) \
            and not (set(ids) - {r["id"] for r in out})
        active["checks_current_green"] = checks_green
        active["artifacts"] = []
        for rel_artifact in self.contract["definition_of_done"].get("artifacts") or []:
            absolute = os.path.realpath(os.path.join(self.workspace_root, rel_artifact))
            try:
                ensure_inside(absolute, self.workspace_root, "artifact")
            except DeliveryError:
                active["artifacts"].append({"path": rel_artifact, "exists": False})
                continue
            item = {"path": rel_artifact, "exists": os.path.isfile(absolute)}
            if item["exists"]:
                item["sha256"] = sha256_file(absolute)
            active["artifacts"].append(item)
        self.save()
        return checks_green

    def _repo_scope_checks_green(self, repo_rel):
        scope_entry = next(r for r in self.state["scope"]["repos"] if r["repo"] == repo_rel)
        cur_hashes = self.repo_tree_hashes_map()
        latest = self.state.get("check_results_latest") or {}
        for cid in scope_entry["checks"]:
            result = latest.get(cid)
            if not result or result.get("exit_code") != 0 \
                    or (result.get("repo_tree_hashes") or {}).get(repo_rel) != cur_hashes.get(repo_rel):
                return False
        return True

    def phase_checks_run(self):
        checkpoint = self.state["checkpoints"][-1]
        active = self.state.get("active_attempt")
        if active is None:
            if checkpoint.get("base_run_mode") == "final":
                active = self.new_active_attempt(checkpoint, list(checkpoint["repos"]), checkpoint["checks"],
                                                 final_stage=True)
            else:
                self.state["phase"] = "executor"
                self.save()
                return None
        ok = self.run_dod_checks(active.get("check_ids") or checkpoint["checks"], active)
        if self.state.get("status") == "awaiting_owner":
            return 5
        if self.state.get("active_attempt") is not active:
            active = self.state["active_attempt"]

        if active.get("final_stage"):
            if not ok or active.get("executor_failure"):
                correction = self._check_failure_text(active)
                self.reject_workspace_attempt(checkpoint, correction, "final_dod_checks",
                                              self._repos_for_failed_checks(active) or list(checkpoint["repos"]),
                                              active.get("evidence"), active.get("evidence_sha256"))
                return None
            active["evidence_tree_sha256"] = hashlib.sha256(json_text(self.snapshot_for()).encode("utf-8")).hexdigest()
            evidence = self.write_evidence(checkpoint)
            if evidence is None:
                return None
            self.state["phase"] = "review"
            self.state["status"] = "running"
            self.save()
            return None

        failed_targets = []
        completed_now = []
        violations = active.get("scope_violations_this_attempt") or []
        violation_repos = {v["repo"] for v in violations}
        lane_failures_by_repo = {lane["repo"]: lane.get("executor_failure") for lane in (active.get("lanes") or [])}
        verify_repos = active.get("verify_repos") or active.get("target_repos") or []
        for repo_rel in verify_repos:
            clean_repo = self._repo_scope_checks_green(repo_rel) and not lane_failures_by_repo.get(repo_rel) \
                and repo_rel not in violation_repos
            if clean_repo:
                self.state["repo_progress"][repo_rel] = {"status": "completed"}
                completed_now.append(repo_rel)
            else:
                failed_targets.append(repo_rel)
        if not failed_targets and (active["check_ids"] and all(
                (self.state.get("check_results_latest", {}).get(cid) or {}).get("exit_code") == 0 for cid in active["check_ids"])) \
                and not violations and not active.get("executor_failure"):
            active["evidence_tree_sha256"] = hashlib.sha256(json_text(self.snapshot_for()).encode("utf-8")).hexdigest()
            if checkpoint.get("base_run_mode") == "final":
                remaining_corr = sorted(set(self.state.get("correction_repos") or []) - set(completed_now))
                self.state["active_attempt"] = None
                if remaining_corr:
                    self.state["correction_repos"] = remaining_corr
                    self.state["phase"] = "executor"
                else:
                    self.state["correction_repos"] = None
                    self.state["pending_correction"] = None
                    checkpoint["run_mode"] = "final"
                    self.new_active_attempt(checkpoint, list(checkpoint["repos"]), checkpoint["checks"],
                                             final_stage=True)
                    self.state["phase"] = "checks"
            else:
                attempt_record = {"number": active["number"], "decision": "accepted",
                                  "evidence": None, "evidence_sha256": None,
                                  "tree_sha256": active["evidence_tree_sha256"],
                                  "review_summary": [], "decision_source": "wave_checks"}
                checkpoint["attempts"].append(attempt_record)
                self.state["active_attempt"] = None
                self.state["pending_correction"] = None
                self.state["correction_repos"] = None
                self.state["phase"] = "plan"
            self.state["status"] = "running"
            self.save()
            return None

        targets = failed_targets or verify_repos or list(checkpoint["repos"])
        correction = self._check_failure_text(active)
        if checkpoint.get("base_run_mode") == "final" and (
                checkpoint.get("run_mode") == "targeted" or self.state.get("correction_repos")):
            prior_corr = self.state.get("correction_repos") or list(active.get("target_repos") or targets)
            remaining = set(prior_corr) - set(completed_now)
            remaining.update(failed_targets or targets)
            self.state["active_attempt"] = None
            self.state["pending_correction"] = correction
            self.state["correction_repos"] = sorted(remaining)
            clean_map = self.state.get("repo_clean_executor_tree") or {}
            for rel in (active.get("target_repos") or targets):
                clean_map.pop(rel, None)
            checkpoint["run_mode"] = "targeted"
            self.state["phase"] = "executor"
            self.state["status"] = "running"
            self.event("workspace_subwave_checks_failed", checkpoint=checkpoint["number"],
                       failed_targets=targets, remaining_corr=self.state["correction_repos"])
            self.save()
            return None
        self.reject_workspace_attempt(checkpoint, correction, "wave_checks", targets,
                                      active.get("evidence"), active.get("evidence_sha256"),
                                      keep_mode_for_wave=(checkpoint.get("base_run_mode") != "final"))
        return None

    def _repos_for_failed_checks(self, active):
        repos = []
        for result in active.get("checks") or []:
            if result.get("exit_code") == 0:
                continue
            check = next((c for c in self.contract["definition_of_done"]["checks"] if c["id"] == result["id"]), None)
            if check and check.get("repo"):
                rel = resolve_repo_name(check["repo"], self.state["inventory"])
                if rel and rel not in repos:
                    repos.append(rel)
            else:
                for entry in self.state["scope"]["repos"]:
                    if entry["repo"] not in repos:
                        repos.append(entry["repo"])
        return repos

    def _check_failure_text(self, active):
        lines = []
        if active.get("executor_failure"):
            lines.append("Executor failure: " + str(active["executor_failure"]))
        for v in active.get("scope_violations_this_attempt") or []:
            lines.append(f"Out-of-scope write was quarantined/restored (stay inside allowed_writes): {v['path']}")
        for result in active.get("checks") or []:
            if result.get("exit_code") != 0:
                stderr_path = os.path.join(self.state_dir, result.get("stderr", ""))
                stdout_path = os.path.join(self.state_dir, result.get("stdout", ""))
                err_tail = open(stderr_path, encoding="utf-8", errors="replace").read()[-1500:] \
                    if os.path.isfile(stderr_path) else ""
                out_tail = open(stdout_path, encoding="utf-8", errors="replace").read()[-1000:] \
                    if os.path.isfile(stdout_path) else ""
                lines.append(f"Check {result['id']} exited {result['exit_code']}: {err_tail} {out_tail}".strip())
        for f in active.get("required_change_failures") or []:
            lines.append("Required change failed: " + str(f))
        return utf8_byte_prefix("\n".join(lines) or "Required checks or scope constraints did not pass.", 32000)

    def reject_workspace_attempt(self, checkpoint, correction, source, target_repos,
                                 evidence=None, evidence_sha256=None, keep_mode_for_wave=False):
        active = self.state.get("active_attempt") or {}
        number = active.get("number") or (len(checkpoint["attempts"]) + 1)
        attempt = {"number": number, "decision": "rejected", "evidence": evidence,
                   "evidence_sha256": evidence_sha256, "tree_sha256": active.get("evidence_tree_sha256"),
                   "correction": correction, "decision_source": source, "review_summary": []}
        checkpoint["attempts"].append(attempt)
        self.state["active_attempt"] = None
        self.state["pending_correction"] = correction
        self.state["correction_repos"] = list(dict.fromkeys(target_repos or checkpoint["repos"]))
        clean_map = self.state.get("repo_clean_executor_tree") or {}
        for rel in self.state["correction_repos"]:
            clean_map.pop(rel, None)
        if not keep_mode_for_wave:
            checkpoint["run_mode"] = "targeted"
        else:
            checkpoint["run_mode"] = "wave"
        self.state["phase"] = "executor"
        self.state["status"] = "awaiting_correction"
        self.state["pending_controller_decision"] = None
        if number >= self.max_attempts_per_checkpoint():
            self.state.update({"phase": "executor", "status": "blocked_budget",
                               "pending_owner_action": {
                                   "kind": "budget_amendment", "budget": "max_attempts_per_checkpoint",
                                   "used": str(number), "required": str(number + 1)}})
        self.event("workspace_attempt_rejected", checkpoint=checkpoint["number"], attempt=number,
                   source=source, targets=self.state["correction_repos"])
        self.save()

    def base_ok(self, active):
        cur_hashes = self.repo_tree_hashes_map()
        lanes_ok = all(not lane.get("executor_failure")
                       and (lane.get("rollout_identity") or {}).get("status") == "verified"
                       for lane in (active.get("lanes") or []))
        if not active.get("final_stage") and not active.get("lanes"):
            lanes_ok = False
        checks_ok = bool(active.get("checks")) and all(
            r.get("exit_code") == 0 and (r.get("repo_tree_hashes") or {}) == cur_hashes
            for r in active["checks"])
        return (lanes_ok and checks_ok and not active.get("executor_failure")
                and not active.get("required_change_failures")
                and not active.get("deterministic_review_violations")
                and not active.get("scope_violations_this_attempt")
                and all(x.get("exists") for x in active.get("artifacts") or []))

    def verify_evidence_logs(self, evidence):
        references = []
        if evidence.get("executor_log"):
            references.extend([
                (os.path.join(self.state_dir, evidence["executor_log"], "stdout.json"), evidence["executor_stdout_sha256"]),
                (os.path.join(self.state_dir, evidence["executor_log"], "stderr.log"), evidence["executor_stderr_sha256"]),
                (os.path.join(self.state_dir, evidence["executor_log"], "process.json"), evidence["executor_process_sha256"]),
            ])
        for lane in evidence.get("lanes") or []:
            if lane.get("executor_log"):
                references.extend([
                    (os.path.join(self.state_dir, lane["executor_log"], "stdout.json"), lane.get("executor_stdout_sha256")),
                    (os.path.join(self.state_dir, lane["executor_log"], "stderr.log"), lane.get("executor_stderr_sha256")),
                    (os.path.join(self.state_dir, lane["executor_log"], "process.json"), lane.get("executor_process_sha256")),
                ])
        for item in (evidence.get("checks") or []) + (evidence.get("reviews") or []):
            for stream_name in ("stdout", "stderr"):
                expected_key = stream_name + "_sha256"
                if expected_key not in item or not item.get(stream_name):
                    raise DeliveryError("published evidence lacks a process log hash")
                references.append((os.path.join(self.state_dir, item[stream_name]), item[expected_key]))
        seen = set()
        for path, expected in references:
            if path in seen:
                continue
            seen.add(path)
            if expected is None or optional_sha256_file(path) != expected:
                raise DeliveryError(f"process log content changed after evidence publication: {path}")
        self.verify_review_bundle(evidence)

    def verify_acceptance_identities(self, evidence):
        executor = self.contract["executor"]

        def session_dir_for(identity, fallback):
            path = identity.get("path") if isinstance(identity, dict) else None
            if isinstance(path, str) and path:
                return os.path.dirname(path)
            return fallback

        seen_lanes = set()
        for lane in evidence.get("lanes") or []:
            lane_key = lane.get("repo")
            if lane_key in seen_lanes or not lane.get("rollout_identity"):
                continue
            seen_lanes.add(lane_key)
            record = lane["rollout_identity"]
            sid = record.get("thread_id") or record.get("session_id")
            fallback = lane.get("session_dir") or os.path.join(
                self.state_dir, "pi-sessions", f"executor-{self._repo_slug(lane_key or '')}")
            current = verify_role_identity(executor, sid, lane["cwd"], session_dir=session_dir_for(record, fallback))
            if current.get("status") != "verified" or current.get("identity_sha256") != record.get("identity_sha256"):
                raise DeliveryError(f"executor rollout identity changed for {lane_key}; nothing is accepted")
        reviewers = {reviewer["id"]: reviewer for reviewer in self.contract["reviewers"]}
        for review in evidence.get("reviews", []):
            if review["id"] in reviewers:
                self.verify_saved_reviewer_identity(review, reviewers[review["id"]])

    def review_bundle_payload(self, evidence, include_contents=True):
        changed = []
        for item in evidence["changed_paths"]:
            record = {"path": item["path"], "before": item.get("before"), "after": item.get("after")}
            abs_path = os.path.join(self.workspace_root, item["path"])
            current_view = self.review_text(abs_path, include_contents)
            record.update(current_view)
            scope_paths = sorted((r["repo"] for r in ((self.state.get("scope") or {}).get("repos") or [])),
                                 key=len, reverse=True)
            matched_repo = next((rp for rp in scope_paths if item["path"].startswith(rp + "/")), None)
            if matched_repo:
                repo_rel, inner_rel = matched_repo, item["path"][len(matched_repo) + 1:]
            else:
                repo_rel, inner_rel = item["path"].split("/", 1) if "/" in item["path"] else ("", item["path"])
            base_bytes = self._baseline_bytes_for(repo_rel, inner_rel) if include_contents else None
            base_text = base_bytes.decode("utf-8", errors="replace") if base_bytes is not None else ""
            if include_contents and isinstance(current_view.get("content"), str):
                after_lines = current_view["content"].splitlines()
                before_lines = base_text.splitlines() if base_text else []
                record["baseline_diff"] = "\n".join(
                    difflib.unified_diff(before_lines, after_lines, fromfile="baseline/" + item["path"],
                                         tofile=item["path"], lineterm=""))
            else:
                record["baseline_diff"] = None
            changed.append(record)
        checks = []
        for item in evidence["checks"]:
            record = {key: copy.deepcopy(item.get(key)) for key in
                      ("id", "argv", "cwd", "env", "exit_code", "timed_out", "output_truncated",
                       "stdout_sha256", "stderr_sha256", "tree_sha256")}
            for stream_name in ("stdout", "stderr"):
                record[stream_name] = self.review_text(os.path.join(self.state_dir, item[stream_name]), include_contents)
            checks.append(record)
        required_artifacts = []
        for item in evidence["artifacts"]:
            absolute = os.path.join(self.workspace_root, item["path"])
            record = {"path": item["path"], "sha256": optional_sha256_file(absolute)}
            record.update(self.review_text(absolute, include_contents))
            required_artifacts.append(record)
        scope = (self.state.get("scope") or {}).get("repos") or []
        return {
            "version": 2, "checkpoint": evidence["checkpoint"], "attempt": evidence["attempt"],
            "task": self.contract["task"],
            "review_requirements": [{"id": reviewer["id"], "requirements": reviewer["requirements"]}
                                    for reviewer in self.contract["reviewers"]],
            "tree_sha256": evidence["tree_sha256"],
            "changed_files": changed,
            "tracked_diff": "\n\n".join(c.get("baseline_diff") or "" for c in changed),
            "required_artifacts": required_artifacts,
            "context_sources": self.review_context_sources(include_contents),
            "checks": checks, "required_changes": evidence["required_changes"], "artifacts": evidence["artifacts"],
            "git_status": evidence["git_status"],
            "assumptions": copy.deepcopy(self.state.get("assumptions") or []),
            "spec_gaps": copy.deepcopy(self.state.get("spec_gaps") or []),
            "rule_sources": [{"path": r["path"], "content": r["content"]} if include_contents
                             else {"path": r["path"], "sha256": r["sha256"]}
                             for r in (self.state.get("rule_sources") or [])],
            "workspace_scope": [{"repo": r["repo"], "allowed_writes": r["allowed_writes"]} for r in scope],
            "coverage": evidence.get("coverage"),
            "executor_lane_identities": [
                {"repo": lane.get("repo"), "rollout_identity": lane.get("rollout_identity")}
                for lane in evidence.get("lanes") or []],
            "launcher_verified": {
                "git_states": evidence["git_state"],
                "executor_failure": evidence["executor_failure"],
            },
            "review_boundary": ("Launcher-verified facts (tests, hashes, scope diffs vs run baseline, coverage) are trusted. "
                                "Review cross-service correctness, spec compliance, and check for UNLISTED consumers/callers "
                                "of changed interfaces or response/error contracts across workspace repositories using Read/Grep. "
                                "Owner pre-existing dirty changes outside the baseline diff are out of scope."),
        }

    def write_review_bundle(self, evidence, attempt_directory, revision):
        payload = self.review_bundle_payload(evidence)
        text = prompt_json_text(payload)
        if len(text.encode("utf-8")) > MAX_REVIEW_BUNDLE_BYTES:
            payload = self.review_bundle_payload(evidence, include_contents=False)
            text = prompt_json_text(payload)
        if len(text.encode("utf-8")) > MAX_REVIEW_BUNDLE_BYTES:
            raise DeliveryError("workspace review bundle exceeds its size limit even with contents omitted")
        path = os.path.join(self.state_dir, attempt_directory, f"review-bundle-{revision:02d}.json")
        if os.path.isfile(path):
            with open(path, encoding="utf-8") as stream:
                if stream.read() != text:
                    raise DeliveryError("review bundle changed for an unchanged evidence tree")
        else:
            atomic_write_noreplace(path, text)
        return {"path": relative_path(path, self.state_dir), "sha256": sha256_file(path),
                "bytes": os.path.getsize(path), "version": 2}

    def write_evidence(self, checkpoint):
        active = self.state["active_attempt"]
        current = self.snapshot_for()
        current_hash = hashlib.sha256(json_text(current).encode("utf-8")).hexdigest()
        if current_hash != active.get("evidence_tree_sha256"):
            self.invalidate_active_evidence()
            self.state["phase"] = "checks"
            self.event("workspace_evidence_invalidated_tree_changed", checkpoint=checkpoint["number"])
            self.save()
            return None
        changes = changed_paths(self.baseline, current)
        changed_entries = [{"path": p, "before": self.baseline.get(p), "after": current.get(p)}
                           for p in changes
                           if (current.get(p) or self.baseline.get(p) or {}).get("type") != "dir"]
        lanes_for_evidence = active.get("lanes") or self.state.get("last_executor_lanes") or []
        lane_summaries = []
        for lane in lanes_for_evidence:
            lane_summaries.append({
                "repo": lane.get("repo"), "cwd": lane.get("cwd"), "executor_log": lane.get("executor_log"),
                "executor_stdout_sha256": lane.get("executor_stdout_sha256"),
                "executor_stderr_sha256": lane.get("executor_stderr_sha256"),
                "executor_process_sha256": lane.get("executor_process_sha256"),
                "rollout_identity": copy.deepcopy(lane.get("rollout_identity")),
                "executor_failure": lane.get("executor_failure"), "session_dir": lane.get("session_dir"),
            })
        first_lane = lane_summaries[0] if lane_summaries else None
        required_results = evaluate_required_changes(active.get("required_changes") or [],
                                                      self.baseline, self.workspace_root)
        active["required_change_results"] = required_results
        active["required_change_failures"] = [item["path"] + ": " + item["reason"] for item in required_results
                                              if not item["pass"]]
        violations = evaluate_deterministic_review(self.workspace_root, self.contract["deterministic_review"])
        active["deterministic_review_violations"] = violations
        repo_hashes = self.repo_tree_hashes_map()
        coverage = compute_workspace_coverage(
            self.state, self.workspace_root, self.state["inventory"], self.baseline, current,
            repo_hashes, self.state.get("check_results_latest") or {},
            self.contract["workspace_config"]["required_coverage_repos"],
            self.contract["workspace_config"]["required_coverage_spec_items"],
            required_dod_checks=self.contract["definition_of_done"]["checks"])
        evidence = {
            "checkpoint": checkpoint["number"], "attempt": active["number"],
            "executor_failure": active.get("executor_failure"),
            "executor_log": first_lane["executor_log"] if first_lane else None,
            "executor_stdout_sha256": first_lane.get("executor_stdout_sha256") if first_lane else None,
            "executor_stderr_sha256": first_lane.get("executor_stderr_sha256") if first_lane else None,
            "executor_process_sha256": first_lane.get("executor_process_sha256") if first_lane else None,
            "required_changes": required_results,
            "rollout_identity": first_lane.get("rollout_identity") if first_lane else None,
            "lanes": lane_summaries,
            "checks": [self.evidence_process(item) for item in active["checks"]],
            "artifacts": active["artifacts"],
            "reviews": [self.evidence_process(item) for item in active["reviews"]],
            "git_status": {e["repo"]: repo_status_porcelain(e["cwd"]) if e.get("cwd") and os.path.isdir(e["cwd"])
                           else "" for e in
                           [{"repo": r["repo"], "cwd": os.path.realpath(os.path.join(self.workspace_root, r["repo"]))}
                            for r in self.state["scope"]["repos"]]},
            "git_state": {r["repo"]: light_git_state(os.path.realpath(os.path.join(self.workspace_root, r["repo"])))
                          for r in self.state["scope"]["repos"]},
            "tree_sha256": current_hash,
            "changed_paths": changed_entries,
            "diff_stat": "\n".join(c["path"] for c in changed_entries),
            "diff_numstat": "",
            "deterministic_review": {"violations": violations},
            "coverage": coverage,
        }
        failures = ([evidence["executor_failure"]] if evidence["executor_failure"] else []) \
            + list(active["required_change_failures"]) \
            + [f"check {x['id']} exited {x['exit_code']}" for x in evidence["checks"] if x["exit_code"] != 0] \
            + [f"artifact missing: {x['path']}" for x in evidence["artifacts"] if not x["exists"]] \
            + list(coverage["errors"])
        for review in active["reviews"]:
            if review["exit_code"] != 0:
                failures.append(f"reviewer {review['id']} exited {review['exit_code']}")
            if review.get("verdict_error"):
                failures.append(f"reviewer {review['id']} verdict invalid: {review['verdict_error']}")
            elif review.get("verdict") and review["verdict"]["verdict"] == "reject":
                failures.append(f"reviewer {review['id']} rejected: {review['verdict']['summary']}")
        evidence["failures"] = sorted(set(failures))
        evidence["deterministic_ok"] = self.base_ok(active) and coverage["ok"] and not violations
        revision = active["evidence_revision"] + 1
        if not (active.get("reviews") and active.get("evidence")):
            evidence["review_bundle"] = self.write_review_bundle(evidence, active["directory"], revision)
        elif active.get("evidence"):
            previous_evidence = load_json(os.path.join(self.state_dir, active["evidence"]))
            evidence["review_bundle"] = previous_evidence.get("review_bundle")
        else:
            evidence["review_bundle"] = self.write_review_bundle(evidence, active["directory"], revision)
        self.verify_review_bundle(evidence)
        if self._last_evidence_attempt(checkpoint) is not None:
            evidence["repair_review"] = self.repair_review_context(checkpoint, evidence)
        else:
            evidence["repair_review"] = None
        evidence["artifact_refs"] = self.artifact_refs(evidence, revision)
        evidence["evidence_gaps"] = self.evidence_gaps(evidence)
        base_hash = hashlib.sha256(json_text(self.reviewer_evidence(evidence)).encode("utf-8")).hexdigest()
        for review in active["reviews"]:
            if review["verdict"] is not None and review["verdict"].get("evidence_sha256") != base_hash:
                raise DeliveryError("evidence content or log hashes changed after an independent review")
        self.verify_acceptance_identities(evidence)
        evidence_text = json_text(evidence)
        if len(evidence_text.encode("utf-8")) > MAX_EVIDENCE_BYTES:
            raise DeliveryError("persisted workspace evidence exceeds its size limit")
        path = os.path.join(self.state_dir, active["directory"], f"evidence-{revision:02d}.json")
        atomic_write_noreplace(path, evidence_text)
        active["evidence"] = relative_path(path, self.state_dir)
        active["evidence_revision"] = revision
        active["evidence_sha256"] = hashlib.sha256(evidence_text.encode("utf-8")).hexdigest()
        self.state["current_evidence"] = active["evidence"]
        self.save()
        return evidence

    def phase_evaluate(self, checkpoint):
        active = self.state["active_attempt"]
        current_hash = hashlib.sha256(json_text(self.snapshot_for()).encode("utf-8")).hexdigest()
        if current_hash != active.get("evidence_tree_sha256"):
            self.invalidate_active_evidence()
            self.state["phase"] = "checks"
            self.state["status"] = "running"
            self.save()
            return None
        evidence_path = os.path.join(self.state_dir, active["evidence"])
        if not active.get("evidence_sha256") or optional_sha256_file(evidence_path) != active["evidence_sha256"]:
            raise DeliveryError("published workspace evidence changed before evaluation")
        evidence = load_json(evidence_path)
        self.verify_evidence_logs(evidence)
        coverage = compute_workspace_coverage(
            self.state, self.workspace_root, self.state["inventory"], self.baseline, self.snapshot_for(),
            self.repo_tree_hashes_map(), self.state.get("check_results_latest") or {},
            self.contract["workspace_config"]["required_coverage_repos"],
            self.contract["workspace_config"]["required_coverage_spec_items"],
            required_dod_checks=self.contract["definition_of_done"]["checks"])
        cur_hashes = self.repo_tree_hashes_map()
        done_check_ids = {r.get("id") for r in (active.get("checks") or [])}
        checks_ok = bool(active.get("checks")) and not (set(active.get("check_ids") or []) - done_check_ids) and all(
            r.get("exit_code") == 0 and (r.get("repo_tree_hashes") or {}) == cur_hashes for r in active["checks"])
        reviewers_ok = len(active.get("reviews") or []) == len(self.contract["reviewers"]) and all(
            r.get("exit_code") == 0 and not r.get("verdict_error") and (r.get("verdict") or {}).get("verdict") == "pass"
            for r in (active.get("reviews") or []))
        required_failures = active.get("required_change_failures") or []
        deterministic_violations = evaluate_deterministic_review(
            self.workspace_root, self.contract["deterministic_review"])
        missing_artifacts = [a["path"] for a in (active.get("artifacts") or []) if not a.get("exists")]
        if checks_ok and reviewers_ok and not active.get("executor_failure") \
                and not required_failures and not deterministic_violations and not missing_artifacts:
            if not coverage["ok"]:
                self.state.update({"status": "awaiting_owner", "phase": "awaiting_owner",
                                   "pending_owner_action": {
                                       "kind": "coverage_notes_required", "errors": coverage["errors"],
                                       "coverage_rows": coverage["rows"]}})
                self.event("coverage_notes_required", errors=coverage["errors"])
                self.save()
                return 5
            return self.finish_workspace_completed(evidence, coverage)

        lines = []
        for review in active.get("reviews") or []:
            verdict = review.get("verdict")
            if not isinstance(verdict, dict) or verdict.get("verdict") != "reject":
                continue
            lines.append(f"Reviewer {review.get('id')}: {verdict.get('summary', '')}".rstrip())
            for finding in verdict.get("findings") or []:
                if isinstance(finding, dict):
                    lines.append(f"[{finding.get('id')}] ({finding.get('severity')}, {finding.get('spec_ref')}, "
                                 f"{finding.get('file')}): {finding.get('expected')} -> {finding.get('actual')}; "
                                 f"fix: {finding.get('minimal_fix')}")
                else:
                    lines.append(str(finding))
        for err in coverage["errors"]:
            lines.append("Coverage: " + err)
        for item in required_failures:
            lines.append("Required change failed: " + str(item))
        for item in deterministic_violations:
            lines.append("Deterministic review violation: " + str(item))
        for item in missing_artifacts:
            lines.append("Missing required artifact: " + str(item))
        if not lines:
            lines = self._check_failure_text(active).splitlines()
        correction = utf8_byte_prefix("\n".join(lines), 32000)
        targets = self.target_repos_for_review_findings(active)
        self.reject_workspace_attempt(checkpoint, correction, "review_or_coverage_reject", targets,
                                      active.get("evidence"), active.get("evidence_sha256"))
        return None

    def target_repos_for_review_findings(self, active):
        scope_paths = [r["repo"] for r in self.state["scope"]["repos"]]
        matched = []
        for review in active.get("reviews") or []:
            verdict = review.get("verdict") or {}
            if verdict.get("verdict") != "reject":
                continue
            for finding in verdict.get("findings") or []:
                if not isinstance(finding, dict):
                    continue
                fpath = str(finding.get("file") or "").split(":", 1)[0].strip()
                for cand in (fpath, os.path.relpath(os.path.realpath(os.path.join(self.workspace_root, fpath)),
                                                   os.path.realpath(self.workspace_root))
                             if fpath else ""):
                    hits = [rp for rp in scope_paths if cand == rp or cand.startswith(rp + "/")]
                    if hits:
                        best = max(hits, key=len)
                        if best not in matched:
                            matched.append(best)
        return sorted(matched) if matched else sorted(set(active.get("target_repos") or scope_paths))

    def write_owner_handover(self):
        plan_repos = []
        script_lines = ["#!/usr/bin/env bash", "set -euo pipefail", ""]
        scope_map = {r["repo"]: r for r in self.state["scope"]["repos"]}
        handover_rows = []
        for repo_rel in sorted(scope_map):
            entry = scope_map[repo_rel]
            meta = self.state.get("repo_baselines_meta", {}).get(repo_rel) or {}
            baseline_snap = self._baseline_snapshot_for(repo_rel)
            current_snap = self._repo_snapshot(repo_rel)
            inner_changed = sorted(
                inner for inner in set(baseline_snap) | set(current_snap)
                if baseline_snap.get(inner) != current_snap.get(inner)
                and (current_snap.get(inner) or baseline_snap.get(inner) or {}).get("type") != "dir"
                and not secret_file_path(inner) and not contains_git_segment(inner))
            if not inner_changed:
                continue
            repo_abs = os.path.realpath(os.path.join(self.workspace_root, repo_rel))
            task_first = self.contract["task"].splitlines()[0].strip()
            default_title = task_first[:72] if (task_first.isascii() and re.search(r"[A-Za-z]", task_first)) \
                else "Update repository files"
            title = entry.get("commit_title") or default_title
            if "\n" in title or "\r" in title or not title.isascii():
                title = default_title
            shown_branch = entry.get("expected_branch") or repo_branch_name(repo_abs) or "current"
            pre_dirty_included = sorted(set(meta.get("pre_dirty_paths") or []) & set(inner_changed))
            plan_repos.append({"repo": repo_rel, "service": repo_rel, "branch": shown_branch,
                               "from_branch": entry["base_branch"], "commit_title": title,
                               "files": inner_changed, "pre_dirty_included": pre_dirty_included})
            handover_rows.append({"service": repo_rel, "branch": shown_branch,
                                  "from_branch": entry["base_branch"], "commit_title": title})
            script_lines.append(f"# {repo_rel}: branch {shown_branch}")
            script_lines.append(f"git -C {shlex.quote(repo_abs)} add -- " + " ".join(shlex.quote(p) for p in inner_changed))
            script_lines.append(f"git -C {shlex.quote(repo_abs)} commit -m {shlex.quote(title)}")
            script_lines.append("")
        if not plan_repos:
            script_lines.append('echo "No changed files to commit." >&2')
        return plan_repos, script_lines, handover_rows

    def record_non_scope_status_deltas(self):
        baseline_status = self.state.get("non_scope_status_baseline") or {}
        for rel, prior in baseline_status.items():
            current = repo_status_porcelain(os.path.realpath(os.path.join(self.workspace_root, rel)))
            if current != prior:
                self.state.setdefault("external_status_deltas", {})[rel] = {
                    "observed_by": "phase_boundary_check", "observed_at": utcnow(),
                    "before": prior, "after": current,
                }

    def finish_workspace_completed(self, evidence, coverage):
        self.record_non_scope_status_deltas()
        plan_repos, script_lines, handover_rows = self.write_owner_handover()
        script_path = os.path.join(self.state_dir, "owner-commit.sh")
        script_text = "\n".join(script_lines) + "\n"
        atomic_write(script_path, script_text)
        os.chmod(script_path, 0o700)
        local_process(["bash", "-n", script_path], check=True)
        plan_doc = {"workspace_root": self.workspace_root, "generated_at": utcnow(), "repos": plan_repos,
                    "script": script_path, "note": "Launcher never executes this script; owner reviews and runs it."}
        atomic_json(os.path.join(self.state_dir, "owner-commit-plan.json"), plan_doc)
        self.state["coverage_table"] = coverage["rows"]
        self.state["coverage_ok"] = True
        self.state["handover_table"] = handover_rows
        self.state["status"] = "completed"
        self.state["phase"] = "completed"
        self.state["completed_at"] = utcnow()
        self.state["pending_owner_action"] = None
        summary_doc = session_summary(self.state, self.contract.get("task"), contract=self.contract)
        summary_doc.update({"coverage_table": coverage["rows"], "coverage_ok": True,
                            "workspace_repos": [r["repo"] for r in self.state["scope"]["repos"]],
                            "handover_table": handover_rows, "assumptions": self.state.get("assumptions") or [],
                            "spec_gaps": self.state.get("spec_gaps") or [],
                            "external_status_deltas": self.state.get("external_status_deltas") or {}})
        atomic_json(os.path.join(self.state_dir, "session-summary.json"), summary_doc)
        self.save()
        self.event("completed", workspace_repos=len(self.state["scope"]["repos"]))
        try:
            record_run_history(summary_doc, self.source_repository)
        except (DeliveryError, OSError) as exc:
            self.event("run_history_record_failed", error=str(exc))
        return 0


def executable_path(command):
    executable = command[0]
    if os.path.isabs(executable):
        return executable if os.path.isfile(executable) and os.access(executable, os.X_OK) else None
    return shutil.which(executable, path=clean_environment().get("PATH"))


def build_identity():
    launcher_path = os.path.realpath(__file__)
    plugin_root = os.path.realpath(os.path.join(os.path.dirname(launcher_path), "..", ".."))
    manifest_path = os.path.join(plugin_root, ".claude-plugin", "plugin.json")
    manifest_version = None
    if os.path.isfile(manifest_path):
        manifest_version = load_json(manifest_path).get("version")
    result = {"plugin_version": VERSION, "launcher_path": launcher_path,
              "manifest_version": manifest_version, "manifest_matches": manifest_version == VERSION,
              "git": None}
    completed = local_process(["git", "-C", plugin_root, "rev-parse", "--show-toplevel"], check=False)
    if completed.returncode == 0:
        root = completed.stdout.decode("utf-8", "replace").strip()
        head = local_process(["git", "-C", root, "rev-parse", "HEAD"]).stdout.decode("ascii", "replace").strip()
        branch = local_process(["git", "-C", root, "branch", "--show-current"]).stdout.decode("utf-8", "replace").strip()
        status, dirty = git_status(root)
        result["git"] = {"root": root, "head": head, "branch": branch,
                         "dirty": bool(dirty), "status": sorted(status, key=lambda item: item["path"])}
    return result


def build_transition(saved, current):
    if not isinstance(saved, dict):
        return {"status": "unrecorded", "changed": True}
    if saved.get("plugin_version") != current["plugin_version"]:
        return {"status": "version_transition", "changed": True,
                "from": saved.get("plugin_version"), "to": current["plugin_version"]}
    differences = []
    for key in ("launcher_path", "manifest_version", "manifest_matches"):
        if saved.get(key) != current.get(key):
            differences.append(key)
    saved_git = saved.get("git") or {}
    current_git = current.get("git") or {}
    for key in ("root", "head", "branch", "dirty"):
        if saved_git.get(key) != current_git.get(key):
            differences.append("git." + key)
    if differences:
        raise ContractError("launcher build changed without a version transition: " + ", ".join(differences))
    return {"status": "unchanged", "changed": False}


def validate_cli(spec, kind):
    path = executable_path(spec["command"])
    if path is None:
        raise ContractError(f"required {kind} executable is unavailable: {spec['command'][0]}")
    if offline_fake_enabled():
        if len(spec["command"]) < 2 or not os.path.isfile(spec["command"][1]):
            raise ContractError(f"offline fake {kind} launcher is unavailable")
        return {"path": path, "version": "offline-fake", "capabilities": ["fixture"]}
    cli = role_cli(spec, kind)
    completed = local_process([path, "--version"], timeout=60)
    version = completed.stdout.decode("utf-8", "replace").strip()
    if cli == "kimi":
        help_command = [path, "--help"]
        help_text = local_process(help_command, timeout=60).stdout.decode("utf-8", "replace")
        required = ["--prompt", "--session", "--agent-file", "stream-json"]
        missing = [capability for capability in required if capability not in help_text]
        if missing:
            raise ContractError(f"{kind} CLI lacks required capabilities: {', '.join(missing)}")
    elif cli == "pi":
        help_command = [path, "--help"]
        help_text = local_process(help_command, timeout=60).stdout.decode("utf-8", "replace")
        required = ["--mode", "--print", "--model", "--thinking", "--session-dir", "--session-id", "--tools"]
        missing = [capability for capability in required if capability not in help_text]
        if missing:
            raise ContractError(f"{kind} CLI lacks required capabilities: {', '.join(missing)}")
    else:
        help_command = [path, "exec", "--help"]
        help_text = local_process(help_command, timeout=60).stdout.decode("utf-8", "replace")
        required = [
            "--sandbox", "read-only", "workspace-write", "--ignore-user-config", "--ignore-rules", "--json",
            "--output-last-message",
        ]
        missing = [capability for capability in required if capability not in help_text]
        if missing:
            raise ContractError(f"{kind} CLI lacks required capabilities: {', '.join(missing)}")
        resume_help = local_process([path, "exec", "resume", "--help"], timeout=60).stdout.decode("utf-8", "replace")
        resume_required = ["--model", "--strict-config", "--ignore-user-config", "--ignore-rules",
                           "--json", "--output-last-message"]
        missing = [capability for capability in resume_required if capability not in resume_help]
        if missing:
            raise ContractError(f"{kind} CLI resume lacks required capabilities: {', '.join(missing)}")
        required += ["resume:" + capability for capability in resume_required]
    if cli == "codex" and kind == "reviewer" and spec.get("review_mode") == "one_shot":
        missing = [capability for capability in ("--disable", "--output-schema") if capability not in help_text]
        if missing:
            raise ContractError(f"one-shot reviewer CLI lacks required capabilities: {', '.join(missing)}")
        features = local_process([path, "features", "list"], timeout=60).stdout.decode("utf-8", "replace")
        if not re.search(r"(?m)^shell_tool\s+\S+\s+true\s*$", features):
            raise ContractError("one-shot reviewer requires stable enabled shell_tool that can be disabled")
        required += ["--disable", "--output-schema", "feature:shell_tool"]
    home = spec["home"]
    if not os.path.isdir(home) or os.path.islink(home) or os.stat(home).st_mode & 0o077 or not os.listdir(home):
        raise ContractError(f"{kind} home must be a nonempty owner-only isolated directory")
    if cli == "kimi" and spec.get("service_type") is not None:
        verify_kimi_service(spec)
    return {"path": path, "version": version, "capabilities": required}


def schema2_migration_candidate(source):
    candidate = copy.deepcopy(source)
    candidate["schema_version"] = SCHEMA_VERSION
    missing = []
    for role in ("controller", "executor"):
        spec = candidate.get(role, {})
        for key in ("model", "provider", "home", "estimated_tokens"):
            if key not in spec:
                missing.append(f"{role}.{key}")
    for index, reviewer in enumerate(candidate.get("reviewers", [])):
        for key in ("model", "provider", "home", "estimated_tokens", "effort", "max_calls"):
            if key not in reviewer:
                missing.append(f"reviewers[{index}].{key}")
    if "check_invocations" not in candidate.get("budgets", {}):
        missing.append("budgets.check_invocations")
    for index, check in enumerate(candidate.get("definition_of_done", {}).get("checks", [])):
        if "max_calls" not in check:
            missing.append(f"definition_of_done.checks[{index}].max_calls")
    candidate_bytes = json_text(candidate).encode("utf-8")
    return {"valid": False, "migration_required": True, "schema_version": 1,
            "target_schema_version": SCHEMA_VERSION, "missing_fields": missing,
            "candidate": candidate, "candidate_sha256": hashlib.sha256(candidate_bytes).hexdigest(),
            "error": "complete the schema 2 security, identity and budget decisions, then validate the new raw contract"}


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
        action = role_action(kind, name, spec)
        statistics = usage_statistics(action)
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


def workspace_owner_confirmation_summary(contract):
    roles = []
    role_limits = []
    if contract.get("controller") is not None:
        role_limits.append(("controller", "", contract["controller"], contract["budgets"]["controller_turns"]))
    role_limits.append(("executor", "", contract["executor"], contract["budgets"]["executor_turns"]))
    role_limits.append(("discovery", "", contract["discovery"], contract["budgets"]["discovery_turns"]))
    role_limits += [("reviewer", reviewer["id"], reviewer,
                     min(reviewer["max_calls"], contract["budgets"]["reviewer_calls"]))
                    for reviewer in contract["reviewers"]]
    for kind, name, spec, maximum in role_limits:
        role = {"kind": kind, "name": name, "command": copy.deepcopy(spec["command"]),
                "cli": spec.get("cli") or role_cli(spec, kind), "model": spec["model"],
                "provider": spec["provider"], "effort": spec.get("effort"), "home": spec["home"],
                "estimated_tokens": spec["estimated_tokens"], "external_call": True, "max_calls": maximum,
                "action": role_action(kind, name, spec)}
        roles.append(role)
    checks = []
    for check in contract["definition_of_done"]["checks"]:
        item = {key: copy.deepcopy(check[key]) for key in
                ("id", "command", "cwd", "repo", "timeout_seconds", "external_call", "max_calls",
                 "estimated_tokens", "estimated_cost_usd") if key in check}
        if check.get("env"):
            item["env"] = copy.deepcopy(check["env"])
        item["action"] = canonical_check_action(check)
        checks.append(item)
    source_items = []
    for entry in contract.get("sources") or []:
        info = {key: copy.deepcopy(entry[key]) for key in entry if key != "command"}
        if entry["kind"] == "command":
            info["command"] = copy.deepcopy(entry["command"])
            info["action"] = canonical_source_action(entry)
        source_items.append(info)
    summary_budgets = copy.deepcopy(contract["budgets"])
    summary_budgets.setdefault("max_attempts_per_checkpoint", 3)
    return {"confirmation_question": "Run this workspace delivery contract?",
            "workspace_root": contract["workspace_root"],
            "task": contract["task"], "sources": source_items,
            "spec_paths": copy.deepcopy(contract.get("spec_paths") or []),
            "workspace_config": copy.deepcopy(contract["workspace_config"]),
            "allowed_writes": copy.deepcopy(contract["allowed_writes"]),
            "allowed_actions": copy.deepcopy(contract["allowed_actions"]),
            "forbidden_actions": copy.deepcopy(contract["forbidden_actions"]),
            "checks": checks, "roles": roles, "budgets": summary_budgets,
            "max_parallel_executors": contract.get("max_parallel_executors", 2),
            "task_size": contract.get("task_size", "M"),
            "budget_analysis": budget_analysis(contract),
            "authorized_external_actions": copy.deepcopy(contract["authorized_external_actions"])}


def owner_confirmation_summary(contract):
    if contract.get("workspace_root"):
        return workspace_owner_confirmation_summary(contract)
    roles = []
    role_limits = [("controller", "", contract["controller"], contract["budgets"]["controller_turns"]),
                   ("executor", "", contract["executor"], contract["budgets"]["executor_turns"])]
    role_limits += [("reviewer", reviewer["id"], reviewer,
                     min(reviewer["max_calls"], contract["budgets"]["reviewer_calls"]))
                    for reviewer in contract["reviewers"]]
    for kind, name, spec, maximum in role_limits:
        try:
            cli_value = role_cli(spec, kind)
        except DeliveryError:
            cli_value = spec.get("cli")
        role = {"kind": kind, "name": name, "command": copy.deepcopy(spec["command"]), "cli": cli_value,
                "model": spec["model"], "provider": spec["provider"], "effort": spec.get("effort"),
                "home": spec["home"], "estimated_tokens": spec["estimated_tokens"],
                "external_call": spec.get("external_call", True), "max_calls": maximum,
                "action": role_action(kind, name, spec)}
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
            "max_parallel_executors": contract.get("max_parallel_executors", 2),
            "task_size": contract.get("task_size", "M"),
            "workspace_copy_ignored": copy.deepcopy(contract.get("workspace_copy_ignored") or []),
            "executor_check_policy": contract.get("executor_check_policy", "launcher_only"),
            "executor_context": copy.deepcopy(contract["executor_context"]),
            "review_context": copy.deepcopy(contract["review_context"]),
            "deterministic_review": copy.deepcopy(contract["deterministic_review"]),
            "declared_evidence_gaps": copy.deepcopy(contract["declared_evidence_gaps"]),
            "budget_analysis": budget_analysis(contract),
            "authorized_external_actions": copy.deepcopy(contract["authorized_external_actions"])}


def validate_dry_run(contract_path, state_dir):
    global WALL_DEADLINE
    if sys.platform not in ("darwin", "linux") or not (3, 9) <= sys.version_info[:2] < (3, 14):
        raise ContractError("supported runtime is macOS/Linux with Python 3.9 through 3.13")
    path = os.path.realpath(os.path.abspath(contract_path))
    with open(path, "rb") as stream:
        contract_bytes = stream.read()
    try:
        source = json.loads(contract_bytes.decode("utf-8"))
    except (UnicodeDecodeError, json.JSONDecodeError) as exc:
        raise ContractError("contract must be valid UTF-8 JSON") from exc
    requested_wall = source.get("budgets", {}).get("wall_seconds", 14400) if isinstance(source, dict) else 14400
    WALL_DEADLINE = time.monotonic() + (requested_wall if type(requested_wall) is int and requested_wall > 0 else 14400)
    if isinstance(source, dict) and source.get("schema_version") == 1:
        result = schema2_migration_candidate(source)
        result["contract_sha256"] = hashlib.sha256(contract_bytes).hexdigest()
        result.update({"spawned_roles": 0, "spawned_checks": 0, "product_writes": 0, "state_writes": 0})
        return result
    contract = validate_contract(source, os.path.dirname(path))
    if contract.get("workspace_root"):
        canonical_state = os.path.realpath(os.path.abspath(os.path.expanduser(state_dir)))
        return validate_workspace_dry_run(contract, contract_bytes, canonical_state, path)
    load_spec_sources(contract.get("spec_paths") or [], os.path.dirname(path))
    canonical_state = os.path.realpath(os.path.abspath(os.path.expanduser(state_dir)))
    if same_or_inside(canonical_state, contract["repository"]):
        raise ContractError("state directory must be outside the target repository")
    if os.path.lexists(canonical_state):
        if os.path.islink(canonical_state) or not os.path.isdir(canonical_state):
            raise ContractError("state directory must be a real directory")
        existing = set(os.listdir(canonical_state)) - allowed_initial_state_names(contract)
        if existing:
            raise ContractError("validate for a new run needs an empty dedicated state directory")
    parent = canonical_state
    while not os.path.exists(parent):
        next_parent = os.path.dirname(parent)
        if next_parent == parent:
            raise ContractError("state directory has no existing parent")
        parent = next_parent
    if os.stat(parent).st_dev != os.stat(contract["repository"]).st_dev:
        raise ContractError("state directory and repository must be on the same filesystem")
    specs = [contract["controller"], contract["executor"]] + contract["reviewers"]
    validate_home_boundaries([spec["home"] for spec in specs], contract["repository"], canonical_state)
    _, inspection = inspect_repository(contract)
    status = inspection["status"]
    binaries = {"controller": validate_cli(contract["controller"], "controller"),
                "executor": validate_cli(contract["executor"], "executor")}
    for reviewer in contract["reviewers"]:
        binaries["reviewer:" + reviewer["id"]] = validate_cli(reviewer, "reviewer")
    for check in contract["definition_of_done"]["checks"]:
        if executable_path(check["command"]) is None:
            raise ContractError(f"required check executable is unavailable: {check['id']}")
    planned = []
    for kind, name, spec, maximum in [
        ("controller", "", contract["controller"], contract["budgets"]["controller_turns"]),
        ("executor", "", contract["executor"], contract["budgets"]["executor_turns"]),
    ]:
        planned.append({"kind": kind, "name": name, "max_calls": maximum, "action": role_action(kind, name, spec)})
    for reviewer in contract["reviewers"]:
        planned.append({"kind": "reviewer", "name": reviewer["id"],
                        "max_calls": min(reviewer["max_calls"], contract["budgets"]["reviewer_calls"]),
                        "action": role_action("reviewer", reviewer["id"], reviewer)})
    for check in contract["definition_of_done"]["checks"]:
        planned.append({"kind": "check", "name": check["id"],
                        "max_calls": min(check.get("max_calls", 1000), contract["budgets"]["check_invocations"]),
                        "external_call": check.get("external_call", True),
                        "action": canonical_check_action(check)})
    validator = object.__new__(Delivery)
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
    summary = owner_confirmation_summary(contract)
    summary["build"] = build_identity()
    summary.update({"state_dir": canonical_state, "git_status": copy.deepcopy(status)})
    return {"valid": True, "schema_version": SCHEMA_VERSION, "plugin_version": VERSION,
            "contract_sha256": hashlib.sha256(contract_bytes).hexdigest(), "repository": contract["repository"],
            "state_dir": canonical_state, "git_status": status, "binaries": binaries, "planned_calls": planned,
            "build": build_identity(),
            "owner_summary": summary,
            "maximum_counts": {key: contract["budgets"][key]
                               for key in ("controller_turns", "executor_turns", "reviewer_calls", "check_invocations")},
            "spawned_roles": 0, "spawned_checks": 0, "product_writes": 0, "state_writes": 0}


def legacy_role_directories(state_dir, state, kind):
    directories = []
    if kind == "controller":
        root = os.path.join(state_dir, "turns")
        if os.path.isdir(root):
            directories = [os.path.join(root, name) for name in os.listdir(root)
                           if name.startswith("controller-") and os.path.isdir(os.path.join(root, name))]
    else:
        root = os.path.join(state_dir, "checkpoints")
        for directory, _, files in os.walk(root, followlinks=False, onerror=raise_walk_error):
            name = os.path.basename(directory)
            selected = kind == "executor" and name.startswith("executor-turn-") \
                or kind == "reviewer" and "-turn-" in name and os.path.basename(os.path.dirname(directory)) == "reviews" \
                or kind == "check" and "-turn-" in name and os.path.basename(os.path.dirname(directory)) == "checks"
            if selected and ("started" in files or "process.json" in files):
                directories.append(directory)
    return sorted(set(directories))


def migrate_legacy_intents(state_dir, state, contract):
    intents = []
    seen = set()

    def add(kind, name, directory, binding=None, argv=None, external=True):
        relative = relative_path(directory, state_dir)
        if relative in seen:
            return
        seen.add(relative)
        process_path = os.path.join(directory, "process.json")
        process = load_json(process_path) if os.path.isfile(process_path) else None
        spec = contract.get(kind) if kind in ("controller", "executor") else None
        if kind == "reviewer":
            spec = next((item for item in contract["reviewers"] if item["id"] == name), None)
        elif kind == "check":
            spec = next((item for item in contract["definition_of_done"]["checks"] if item["id"] == name), None)
        paid = external and (kind in ("controller", "executor", "reviewer")
                             or spec is not None and ("estimated_tokens" in spec or "estimated_cost_usd" in spec))
        estimated = spec.get("estimated_tokens", 0) if spec else 0
        estimated_cost = spec.get("estimated_cost_usd") if spec else None
        unresolved = process is None
        status = "started" if unresolved else "completed" if process.get("exit_code") == 0 else "failed"
        intent = {"intent_id": len(intents) + 1, "kind": kind, "name": name, "directory": relative,
                  "argv": process.get("argv", []) if process else (argv or []), "binding": binding or {},
                  "external": external, "paid": paid, "status": status, "created_at": state["created_at"],
                  "estimated": {"estimated_tokens": estimated, "estimated_cost_usd": estimated_cost},
                  "reserved": {"estimated_tokens": estimated if unresolved and paid else 0,
                               "estimated_cost_usd": estimated_cost if unresolved and paid else None},
                  "actual": {"availability": "pending", "input_tokens": None, "output_tokens": None,
                             "total_tokens": None, "cost_usd": None}, "legacy": True}
        if process is not None:
            if paid:
                process = copy.deepcopy(process)
                usage = recover_legacy_usage(kind, directory, process, spec)
                if usage is not None:
                    process["usage"] = usage
            intent["actual"] = Delivery.usage_reconciled(None, intent, process)
            intent["exit_code"] = process.get("exit_code")
            intent["completed_at"] = state["updated_at"]
        intents.append(intent)

    controller_bindings = {saved["directory"]: saved.get("binding", {})
                           for saved in state.get("controller_intents", [])}
    for kind in ("controller", "executor"):
        for directory in legacy_role_directories(state_dir, state, kind):
            relative = relative_path(directory, state_dir)
            add(kind, "", directory, controller_bindings.get(relative))
    for saved in state.get("reviewer_intents", []):
        directory = os.path.join(state_dir, saved["directory"])
        binding = {"evidence_sha256": saved.get("evidence_sha256")}
        match = re.search(r"(?:^|/)checkpoints/(\d+)-[^/]+/attempt-(\d+)/reviews/", saved["directory"])
        if match:
            binding.update({"checkpoint": int(match.group(1)), "attempt": int(match.group(2))})
        add("reviewer", saved["id"], directory, binding, saved.get("argv"))
    for directory in legacy_role_directories(state_dir, state, "reviewer"):
        name = os.path.basename(directory).rsplit("-turn-", 1)[0]
        add("reviewer", name, directory)
    for saved in state.get("external_check_intents", []):
        add("check", saved["id"], os.path.join(state_dir, saved["directory"]),
            {key: saved.get(key) for key in ("round", "before_tree_sha256", "cwd")}, saved.get("argv"))
    return intents


def migrate_secret_ledgers(instance):
    baseline_path = os.path.join(instance.state_dir, "baseline.json")
    preflight_path = os.path.join(instance.state_dir, "preflight.json")
    if not os.path.isfile(baseline_path) or not os.path.isfile(preflight_path) or not os.path.isdir(instance.repository):
        raise DeliveryError("schema 1 migration needs its saved baseline, preflight and initialized workspace")
    baseline = load_json(baseline_path)
    applied_path = os.path.join(instance.state_dir, "applied.json")
    applied = load_json(applied_path) if os.path.isfile(applied_path) else baseline
    saved = load_json(preflight_path)
    expected_git = {key: saved[key] for key in GIT_STATE_KEYS}
    if instance.snapshot_for(instance.source_repository) != applied or git_state(instance.source_repository) != expected_git:
        raise DeliveryError("original repository differs from the schema 1 applied baseline; secret migration is not safe")
    enforce_allowed(instance.repository, baseline, instance.contract["allowed_writes"], snapshot=instance.snapshot_for)
    if git_state(instance.repository) != expected_git:
        raise DeliveryError("workspace Git state differs from the schema 1 baseline; secret migration is not safe")
    digests = {}
    for label, root in (("original", instance.source_repository), ("workspace", instance.repository)):
        metadata = secret_metadata(root)
        path = os.path.join(instance.state_dir, label + "-secrets.json")
        if os.path.lexists(path):
            if os.path.islink(path) or not os.path.isfile(path) or load_json(path) != metadata:
                raise DeliveryError(f"existing {label} secret metadata does not match the migration baseline")
        else:
            atomic_write_noreplace(path, json_text(metadata))
        digest = hashlib.sha256(json_text(metadata).encode("utf-8")).hexdigest()
        if sha256_file(path) != digest:
            raise DeliveryError(f"cannot establish the {label} secret metadata migration digest")
        digests[label] = digest
    return digests


def budget_amount(value):
    return decimal.Decimal(str(value))


def legacy_budget_failure(state_dir):
    path = os.path.join(state_dir, "events.jsonl")
    if not os.path.isfile(path):
        return False
    events = read_jsonl_bounded(path)
    failures = [event for event in events if isinstance(event, dict) and event.get("kind") == "failed"]
    return bool(failures) and str(failures[-1].get("reason", "")).startswith(
        "budget exhausted before paid call: max_")


def compare_amended_budgets(old_contract, new_contract):
    old_other = copy.deepcopy(old_contract)
    new_other = copy.deepcopy(new_contract)
    old_budgets = old_other.pop("budgets")
    new_budgets = new_other.pop("budgets")
    if old_other != new_other:
        raise ContractError("budget amendment must not change any non-budget contract field")
    if (set(old_budgets) - {"max_attempts_per_checkpoint"}) != (set(new_budgets) - {"max_attempts_per_checkpoint"}):
        raise ContractError("budget amendment must not add or remove budget fields")
    changes = {}
    for key in old_budgets:
        if key == "max_attempts_per_checkpoint":
            continue
        before = budget_amount(old_budgets[key])
        after = budget_amount(new_budgets[key])
        if after < before:
            raise ContractError(f"budget amendment may only raise budgets: {key}")
        if after > before:
            changes[key] = {"before": old_budgets[key], "after": new_budgets[key]}
    before_raw = old_budgets.get("max_attempts_per_checkpoint", 3)
    after_raw = new_budgets.get("max_attempts_per_checkpoint", 3)
    before_attempts = budget_amount(before_raw)
    after_attempts = budget_amount(after_raw)
    if after_attempts < before_attempts:
        raise ContractError("budget amendment may only raise budgets: max_attempts_per_checkpoint")
    if after_attempts > before_attempts:
        changes["max_attempts_per_checkpoint"] = {"before": before_raw, "after": after_raw}
    if not changes:
        raise ContractError("budget amendment requires at least one budget increase")
    return changes


def recover_budget_amendment_journal(contract_path, canonical_state, new_contract_bytes, new_digest):
    directory = os.path.join(canonical_state, "budget-amendments", new_digest)
    journal_path = os.path.join(directory, "journal.json")
    if not os.path.isfile(journal_path):
        return None
    journal = load_json(journal_path)
    if journal.get("new_contract_sha256") != new_digest:
        raise DeliveryError("budget amendment journal has a conflicting contract digest")
    state_path = os.path.join(canonical_state, "state.json")
    saved_contract_path = os.path.join(canonical_state, "contract.json")
    new_state_path = os.path.join(directory, "new-state.json")
    new_contract_path = os.path.join(directory, "new-contract.json")
    old_state_path = os.path.join(directory, "old-state.json")
    old_contract_path = os.path.join(directory, "old-contract.json")
    for path in (new_state_path, new_contract_path, old_state_path, old_contract_path):
        if not os.path.isfile(path):
            raise DeliveryError("budget amendment journal is incomplete")
    with open(new_contract_path, "rb") as stream:
        journaled_contract = stream.read()
    if sha256_file(new_contract_path) != new_digest or new_contract_bytes != journaled_contract:
        raise DeliveryError("budget amendment input differs from its journaled contract")
    if sha256_file(old_state_path) != journal.get("old_state_sha256") \
            or sha256_file(old_contract_path) != journal.get("old_contract_sha256") \
            or sha256_file(new_state_path) != journal.get("new_state_sha256"):
        raise DeliveryError("budget amendment backup hashes do not match the journal")
    repository = load_json(new_state_path)["repository"]
    home = pwd.getpwuid(os.getuid()).pw_dir
    locks = os.path.join(home, ".local", "state", "supervised-delivery", "locks")
    os.makedirs(locks, mode=0o700, exist_ok=True)
    identity = hashlib.sha256(repository.encode("utf-8", "surrogateescape")).hexdigest()
    with FileLock(os.path.join(locks, identity + ".lock")):
        with FileLock(os.path.join(canonical_state, "run.lock")):
            journal = load_json(journal_path)
            current_state_hash = sha256_file(state_path)
            current_contract_hash = sha256_file(saved_contract_path)
            allowed_state_hashes = {journal["old_state_sha256"], journal["new_state_sha256"]}
            allowed_contract_hashes = {journal["old_contract_sha256"], new_digest}
            if current_state_hash not in allowed_state_hashes or current_contract_hash not in allowed_contract_hashes:
                raise DeliveryError("budget amendment recovery would overwrite a conflicting state")
            instance = make_delivery(contract_path, canonical_state, new_digest)
            instance.prepare_homes()
            instance.verify_budget_amendment_safety(load_json(old_state_path))
            recovered = False
            if journal.get("status") == "prepared":
                with open(new_state_path, encoding="utf-8") as stream:
                    atomic_write(state_path, stream.read())
                atomic_write(saved_contract_path, new_contract_bytes.decode("utf-8"))
                journal["status"] = "completed"
                journal["completed_at"] = utcnow()
                atomic_json(journal_path, journal)
                recovered = True
            elif journal.get("status") != "completed":
                raise DeliveryError("budget amendment journal has an invalid status")
            if sha256_file(state_path) != journal["new_state_sha256"] or sha256_file(saved_contract_path) != new_digest:
                raise DeliveryError("completed budget amendment does not match current state")
            instance.state = load_json(new_state_path)
            if recovered:
                instance.event("budget_amendment_recovered", contract_sha256=new_digest)
            instance.report()
            return {"amended": True, "idempotent": not recovered, "changes": journal.get("changes"),
                    "contract_sha256": new_digest, "status": instance.state["status"]}


def amend_budgets(contract_path, state_dir, confirmed_sha256):
    contract_path = os.path.realpath(os.path.abspath(contract_path))
    with open(contract_path, "rb") as stream:
        new_contract_bytes = stream.read()
    new_digest = hashlib.sha256(new_contract_bytes).hexdigest()
    if confirmed_sha256 != new_digest:
        raise ContractError("budget amendment requires --confirm-contract-sha256 from a successful validate result")
    try:
        source = json.loads(new_contract_bytes.decode("utf-8"))
    except (UnicodeDecodeError, json.JSONDecodeError) as exc:
        raise ContractError("amended contract must be valid UTF-8 JSON") from exc
    new_contract = validate_contract(source, os.path.dirname(contract_path), enforce_reviewer_floor=False)
    canonical_state = os.path.realpath(os.path.abspath(state_dir))
    recovered = recover_budget_amendment_journal(contract_path, canonical_state, new_contract_bytes, new_digest)
    if recovered is not None:
        return recovered
    state_path = os.path.join(canonical_state, "state.json")
    old_contract_path = os.path.join(canonical_state, "contract.json")
    with open(state_path, "rb") as stream:
        old_state_bytes = stream.read()
    with open(old_contract_path, "rb") as stream:
        old_contract_bytes = stream.read()
    state = json.loads(old_state_bytes.decode("utf-8"))
    if state.get("schema_version") != SCHEMA_VERSION:
        raise ContractError("budget amendment supports only schema 2 runs")
    if state.get("contract_sha256") != hashlib.sha256(old_contract_bytes).hexdigest():
        raise DeliveryError("saved state and contract digests differ before budget amendment")
    if state.get("repository") != new_contract["repository"]:
        raise ContractError("budget amendment cannot change the repository")
    eligible = state.get("status") == "blocked_budget" \
        or state.get("status") == "needs_input" and state.get("pending_owner_action", {}).get("kind") == "invalid_controller_decision" \
        or state.get("status") == "failed" and legacy_budget_failure(canonical_state)
    if not eligible:
        raise ContractError("only a blocked-budget run (including a legacy budget-failed run) can be amended")
    if state.get("phase") in ("completed", "applying", "initializing", "failed") \
            or state.get("status") == "completed":
        raise ContractError("budget amendment is unsafe in the saved phase")
    unresolved = [item for item in state.get("intents", [])
                  if item.get("status") in ("intended", "started", "reconciliation_required")]
    if unresolved:
        raise DeliveryError("budget amendment requires reconciliation of unresolved external intents first")
    old_contract = validate_contract(json.loads(old_contract_bytes.decode("utf-8")),
                                     original_contract_base_dir(state, canonical_state),
                                     enforce_reviewer_floor=False)
    changes = compare_amended_budgets(old_contract, new_contract)

    instance = make_delivery(contract_path, canonical_state, confirmed_sha256)
    instance.prepare_homes()
    instance.verify_budget_amendment_safety(state)

    new_state = copy.deepcopy(state)
    new_state.update({"contract_path": contract_path, "contract_sha256": new_digest,
                      "plugin_version": VERSION, "status": "ready", "pending_owner_action": None,
                      "updated_at": utcnow()})
    if "wall_seconds" in changes:
        old_deadline = datetime.datetime.fromisoformat(state["wall_deadline_at"])
        candidate = datetime.datetime.now(datetime.timezone.utc) + datetime.timedelta(
            seconds=new_contract["budgets"]["wall_seconds"])
        new_state["wall_deadline_at"] = max(old_deadline, candidate).isoformat()

    home = pwd.getpwuid(os.getuid()).pw_dir
    locks = os.path.join(home, ".local", "state", "supervised-delivery", "locks")
    os.makedirs(locks, mode=0o700, exist_ok=True)
    identity = hashlib.sha256(state["repository"].encode("utf-8", "surrogateescape")).hexdigest()
    with FileLock(os.path.join(locks, identity + ".lock")):
        with FileLock(os.path.join(canonical_state, "run.lock")):
            if sha256_file(state_path) != hashlib.sha256(old_state_bytes).hexdigest() \
                    or sha256_file(old_contract_path) != hashlib.sha256(old_contract_bytes).hexdigest():
                raise DeliveryError("saved run changed during budget amendment; inspect and retry against current state")
            instance.verify_budget_amendment_safety(state)
            directory = os.path.join(canonical_state, "budget-amendments", new_digest)
            os.makedirs(directory, mode=0o700, exist_ok=True)
            journal_path = os.path.join(directory, "journal.json")
            journal = load_json(journal_path) if os.path.isfile(journal_path) else None
            if journal is not None and journal.get("new_contract_sha256") == new_digest \
                    and journal.get("status") == "completed":
                new_saved = load_json(os.path.join(directory, "new-state.json"))
                if sha256_file(state_path) != sha256_file(os.path.join(directory, "new-state.json")) \
                        or sha256_file(old_contract_path) != new_digest:
                    raise DeliveryError("completed budget amendment journal conflicts with current state")
                instance.state = new_saved
                instance.report()
                return {"amended": True, "idempotent": True, "changes": changes,
                        "contract_sha256": new_digest, "status": new_saved["status"]}

            expected_journal = {"version": 1,
                                "old_state_sha256": hashlib.sha256(old_state_bytes).hexdigest(),
                                "old_contract_sha256": hashlib.sha256(old_contract_bytes).hexdigest(),
                                "new_contract_sha256": new_digest}
            if journal is not None and any(journal.get(key) != value for key, value in expected_journal.items()):
                raise DeliveryError("budget amendment journal conflicts with this owner-confirmed amendment")
            backups = {
                "old-state.json": old_state_bytes,
                "old-contract.json": old_contract_bytes,
                "new-contract.json": new_contract_bytes,
            }
            for name, data in backups.items():
                path = os.path.join(directory, name)
                if os.path.isfile(path):
                    with open(path, "rb") as stream:
                        if stream.read() != data:
                            raise DeliveryError(f"budget amendment backup conflicts: {name}")
                else:
                    atomic_write_noreplace(path, data.decode("utf-8"))
            new_state_path = os.path.join(directory, "new-state.json")
            if os.path.isfile(new_state_path):
                if load_json(new_state_path) != new_state:
                    raise DeliveryError("budget amendment new-state backup conflicts")
            else:
                atomic_write_noreplace(new_state_path, json_text(new_state))
            journal = dict(expected_journal)
            journal.update({"status": "prepared", "created_at": utcnow(), "changes": changes,
                            "new_state_sha256": sha256_file(new_state_path)})
            atomic_json(journal_path, journal)
            atomic_write(state_path, json_text(load_json(new_state_path)))
            atomic_write(old_contract_path, new_contract_bytes.decode("utf-8"))
            journal["status"] = "completed"
            journal["completed_at"] = utcnow()
            atomic_json(journal_path, journal)
            instance.state = load_json(new_state_path)
            instance.event("budgets_amended", changes=changes, contract_sha256=new_digest)
            for intent in instance.state.get("intents", []):
                record_usage_profile(instance.state["run_id"], intent)
            instance.report()
            return {"amended": True, "idempotent": False, "changes": changes,
                    "contract_sha256": new_digest, "status": instance.state["status"]}


def migrate_state(contract_path, state_dir, confirmed_sha256):
    contract_path = os.path.realpath(os.path.abspath(contract_path))
    with open(contract_path, "rb") as stream:
        contract_bytes = stream.read()
    contract_sha256 = hashlib.sha256(contract_bytes).hexdigest()
    if confirmed_sha256 != contract_sha256:
        raise ContractError("migration requires --confirm-contract-sha256 from a successful validate result")
    try:
        source = json.loads(contract_bytes.decode("utf-8"))
    except (UnicodeDecodeError, json.JSONDecodeError) as exc:
        raise ContractError("migration contract must be valid UTF-8 JSON") from exc
    contract = validate_contract(source, os.path.dirname(contract_path), enforce_reviewer_floor=False)
    if contract.get("workspace_copy_ignored"):
        raise ContractError("workspace_copy_ignored is not supported when migrating a legacy schema 1 baseline")
    canonical_state = os.path.realpath(os.path.abspath(state_dir))
    state_path = os.path.join(canonical_state, "state.json")
    old_contract_path = os.path.join(canonical_state, "contract.json")
    current_state = load_json(state_path)
    if current_state.get("schema_version") == SCHEMA_VERSION \
            and current_state.get("contract_sha256") == contract_sha256 \
            and sha256_file(old_contract_path) == contract_sha256:
        journal_path = os.path.join(canonical_state, "migration", "journal.json")
        if os.path.isfile(journal_path):
            journal = load_json(journal_path)
            if journal.get("new_contract_sha256") != contract_sha256 \
                    or journal.get("new_state_sha256") != sha256_file(state_path):
                raise DeliveryError("migration journal does not match the saved schema 2 state")
            if journal.get("status") == "prepared":
                journal["status"] = "completed"
                journal["completed_at"] = utcnow()
                atomic_json(journal_path, journal)
            elif journal.get("status") != "completed":
                raise DeliveryError("migration journal has an invalid status")
        return {"migrated": False, "idempotent": True, "schema_version": SCHEMA_VERSION}
    instance = make_delivery(contract_path, canonical_state, confirmed_sha256)
    instance.prepare_homes()
    home = pwd.getpwuid(os.getuid()).pw_dir
    locks = os.path.join(home, ".local", "state", "supervised-delivery", "locks")
    os.makedirs(locks, mode=0o700, exist_ok=True)
    identity = hashlib.sha256(contract["repository"].encode("utf-8", "surrogateescape")).hexdigest()
    with FileLock(os.path.join(locks, identity + ".lock")):
        with FileLock(os.path.join(canonical_state, "run.lock")):
            migration_dir = os.path.join(canonical_state, "migration")
            state_backup = os.path.join(migration_dir, "state-v1.json")
            contract_backup = os.path.join(migration_dir, "contract-v1.json")
            journal_path = os.path.join(migration_dir, "journal.json")
            backups_exist = os.path.isfile(state_backup) and os.path.isfile(contract_backup)
            if backups_exist:
                with open(state_backup, "rb") as stream:
                    old_state_bytes = stream.read()
                with open(contract_backup, "rb") as stream:
                    old_contract_bytes = stream.read()
            else:
                if os.path.lexists(state_backup) or os.path.lexists(contract_backup):
                    raise DeliveryError("incomplete schema 1 migration backup requires owner inspection")
                with open(state_path, "rb") as stream:
                    old_state_bytes = stream.read()
                with open(old_contract_path, "rb") as stream:
                    old_contract_bytes = stream.read()
            old_state = json.loads(old_state_bytes.decode("utf-8"))
            if old_state.get("schema_version") != 1:
                raise DeliveryError("only unfinished schema 1 state can be migrated")
            if old_state.get("phase") == "completed" or old_state.get("status") == "completed":
                raise ContractError("completed schema 1 state is status-readable and needs no migration")
            if old_state.get("repository") != contract["repository"]:
                raise ContractError("migration repository differs from the saved run")
            journal = {"from_schema": 1, "to_schema": SCHEMA_VERSION,
                       "old_state_sha256": hashlib.sha256(old_state_bytes).hexdigest(),
                       "old_contract_sha256": hashlib.sha256(old_contract_bytes).hexdigest(),
                       "new_contract_sha256": contract_sha256}
            saved_journal = load_json(journal_path) if os.path.isfile(journal_path) else None
            if saved_journal is not None and any(saved_journal.get(key) != value for key, value in journal.items()):
                raise DeliveryError("migration journal conflicts with this owner-confirmed migration")
            os.makedirs(migration_dir, mode=0o700, exist_ok=True)
            if not backups_exist:
                atomic_write_noreplace(state_backup, old_state_bytes.decode("utf-8"))
                atomic_write_noreplace(contract_backup, old_contract_bytes.decode("utf-8"))
            state = copy.deepcopy(old_state)
            intents = migrate_legacy_intents(canonical_state, state, contract)
            secret_ledgers = migrate_secret_ledgers(instance)
            state.update({"schema_version": SCHEMA_VERSION, "plugin_version": VERSION,
                          "contract_path": contract_path, "contract_sha256": contract_sha256,
                          "intents": intents, "next_intent_id": len(intents) + 1,
                          "reviewer_thread_ids": [], "check_usage": {}, "secret_ledger_sha256": secret_ledgers})
            for directory in legacy_role_directories(canonical_state, state, "check"):
                name = os.path.basename(directory).rsplit("-turn-", 1)[0]
                state["check_usage"][name] = state["check_usage"].get(name, 0) + 1
            old_created = datetime.datetime.fromisoformat(state["created_at"])
            old_deadline = old_created + datetime.timedelta(seconds=86400)
            try:
                old_contract = json.loads(old_contract_bytes.decode("utf-8"))
                old_deadline = old_created + datetime.timedelta(seconds=old_contract["budgets"]["wall_seconds"])
            except (KeyError, TypeError, ValueError, json.JSONDecodeError):
                pass
            new_deadline = datetime.datetime.now(datetime.timezone.utc) + datetime.timedelta(
                seconds=contract["budgets"]["wall_seconds"])
            state["wall_deadline_at"] = min(old_deadline, new_deadline).isoformat()
            if state.get("status") == "running":
                state["status"] = "interrupted"
            active = state.get("active_attempt")
            if active is not None:
                active["reviews"] = []
                active["evidence"] = None
                active["evidence_sha256"] = None
                active["evidence_tree_sha256"] = None
                state["current_evidence"] = None
                state["pending_controller_decision"] = None
                state["phase"] = "checks"
            journal.update({"new_state_sha256": hashlib.sha256(json_text(state).encode("utf-8")).hexdigest(),
                            "status": "prepared", "created_at": utcnow()})
            if saved_journal is not None and saved_journal.get("new_state_sha256") not in (
                    None, journal["new_state_sha256"]):
                raise DeliveryError("migration journal contains a different migrated state")
            instance.state = state
            for intent in intents:
                if intent["status"] in ("intended", "started", "reconciliation_required"):
                    instance.update_intent_index(intent)
            atomic_json(journal_path, journal)
            atomic_json(state_path, state)
            atomic_write(old_contract_path, contract_bytes.decode("utf-8"))
            journal["status"] = "completed"
            journal["completed_at"] = utcnow()
            atomic_json(journal_path, journal)
            return {"migrated": True, "idempotent": False, "schema_version": SCHEMA_VERSION,
                    "intents_preserved": len(intents), "unresolved_intents": sum(
                        item["status"] in ("intended", "started", "reconciliation_required") for item in intents)}


def validate_reconciled_process(instance, intent, process):
    if not isinstance(process, dict) or type(process.get("exit_code")) is not int \
            or process.get("argv") != intent["argv"]:
        raise DeliveryError("observation process result does not match the durable intent")
    directory = os.path.join(instance.state_dir, intent["directory"])
    names = {"controller": ("stdout.jsonl", "stderr.log"), "executor": ("stdout.json", "stderr.log"),
             "reviewer": ("stdout.log", "stderr.log"), "check": ("stdout.log", "stderr.log")}
    stdout_name, stderr_name = names[intent["kind"]]
    expected_stdout = intent["directory"] + "/" + stdout_name
    expected_stderr = intent["directory"] + "/" + stderr_name
    if process.get("stdout") != expected_stdout or process.get("stderr") != expected_stderr \
            or optional_sha256_file(os.path.join(directory, stdout_name)) != process.get("stdout_sha256") \
            or optional_sha256_file(os.path.join(directory, stderr_name)) != process.get("stderr_sha256"):
        raise DeliveryError("observation log paths or hashes do not match the durable evidence")
    expected_cwd = intent.get("binding", {}).get("cwd", instance.repository)
    if process.get("cwd") != expected_cwd:
        raise DeliveryError("observation process cwd differs from the durable intent")
    kind = intent["kind"]
    if process["exit_code"] != 0:
        return
    with open(os.path.join(directory, stdout_name), "rb") as stream:
        stdout = stream.read()
    if kind == "controller":
        session_id, response, identity, usage = instance._controller_adapter_parse(directory, stdout)
        response = redact_value(response)
        instance.validate_controller_response(response, intent["binding"]["phase"])
        if "controller_identity" in process \
                and process["controller_identity"].get("identity_sha256") != identity["identity_sha256"] \
                or "usage" in process and process["usage"] != usage:
            raise DeliveryError("reconciled controller identity or usage differs from runtime evidence")
        return {"controller_identity": identity, "usage": usage}
    elif kind == "executor":
        executor_cli = role_cli(instance.contract["executor"], "executor")
        if executor_cli == "kimi":
            session_id, _text = parse_kimi_stream(stdout, expect_json=False)
            if process.get("last_message_sha256") is not None:
                with open(os.path.join(directory, "last-message.txt"), "rb") as stream:
                    message = stream.read()
                if hashlib.sha256(message).hexdigest() != process.get("last_message_sha256"):
                    raise DeliveryError("reconciled executor last-message hash differs")
            if instance.state.get("executor_session_id") not in (None, session_id):
                raise DeliveryError("reconciled executor thread differs from the assigned session")
            rollout, usage = verify_kimi_session(session_id, instance.contract["executor"])
            rollout = dict(rollout)
            rollout["thread_id"] = session_id
            rollout["adapter"] = "kimi"
            if rollout.get("status") != "verified" \
                    or "rollout_identity" in process \
                    and process["rollout_identity"].get("identity_sha256") != rollout["identity_sha256"] \
                    or "usage" in process and process["usage"] != usage:
                raise DeliveryError("reconciled executor response or rollout identity is invalid")
            return {"rollout_identity": rollout, "usage": usage}
        if executor_cli == "pi":
            session_id, _final_text, usage, meta = parse_pi_bytes(stdout)
            if process.get("last_message_sha256") is not None:
                with open(os.path.join(directory, "last-message.txt"), "rb") as stream:
                    message = stream.read()
                if hashlib.sha256(message).hexdigest() != process.get("last_message_sha256"):
                    raise DeliveryError("reconciled executor last-message hash differs")
            lane_index = intent.get("binding", {}).get("lane")
            expected_session = (instance.state.get("executor_lane_sessions") or {}).get(str(lane_index)) \
                if lane_index is not None else instance.state.get("executor_session_id")
            if expected_session not in (None, session_id):
                raise DeliveryError("reconciled executor thread differs from the assigned session")
            recorded_rollout = process.get("rollout_identity") or {}
            recorded_path = recorded_rollout.get("path") if isinstance(recorded_rollout, dict) else None
            if isinstance(recorded_path, str) and recorded_path:
                session_dir = os.path.dirname(recorded_path)
            elif lane_index is not None:
                session_dir = os.path.join(instance.state_dir, "pi-sessions", f"executor-lane-{lane_index}")
            else:
                session_dir = os.path.join(instance.state_dir, "pi-sessions", "executor")
            rollout = verify_pi_session(session_id, instance.contract["executor"], session_dir, instance.repository)
            if rollout.get("status") != "verified" \
                    or "rollout_identity" in process \
                    and process["rollout_identity"].get("identity_sha256") != rollout["identity_sha256"] \
                    or "usage" in process and process["usage"] != usage \
                    or not meta["completed"] or meta["is_error"]:
                raise DeliveryError("reconciled executor response or rollout identity is invalid")
            return {"rollout_identity": rollout, "usage": usage}
        message_path = os.path.join(directory, "last-message.txt")
        with open(message_path, "rb") as stream:
            message = stream.read()
        if hashlib.sha256(message).hexdigest() != process.get("last_message_sha256"):
            raise DeliveryError("reconciled executor last-message hash differs")
        thread_id, response = parse_codex_bytes(stdout, message)
        if instance.state.get("executor_session_id") not in (None, thread_id):
            raise DeliveryError("reconciled executor thread differs from the assigned session")
        rollout = verify_codex_rollout(thread_id, instance.contract["executor"], instance.repository)
        if rollout.get("status") != "verified" \
                or "rollout_identity" in process \
                and process["rollout_identity"].get("identity_sha256") != rollout["identity_sha256"] \
                or "usage" in process and process["usage"] != response.get("usage") \
                or not response["completed"] or response["is_error"]:
            raise DeliveryError("reconciled executor response or rollout identity is invalid")
        return {"rollout_identity": rollout, "usage": response.get("usage")}
    elif kind == "reviewer":
        reviewer = next(item for item in instance.contract["reviewers"] if item["id"] == intent["name"])
        verdict = process.get("verdict")
        if not isinstance(verdict, dict):
            raise DeliveryError("accepted reviewer reconciliation needs a structured verdict")
        reviewer_cli = role_cli(reviewer, f"reviewer {reviewer['id']}")
        reconciled_usage = None
        reconciled_terminal_ok = True
        expected_reviewer_session = None
        response = None
        if reviewer_cli == "codex":
            thread_id, response = parse_codex_bytes(stdout, json_text(verdict).encode("utf-8"))
            reconciled_usage = response.get("usage")
            reconciled_terminal_ok = response["completed"] and not response["is_error"]
        elif reviewer_cli == "kimi":
            thread_id, _parsed_verdict = parse_kimi_bytes(stdout)
            _identity, reconciled_usage = verify_kimi_session(thread_id, reviewer)
        else:
            thread_id, _final_text, reconciled_usage, meta = parse_pi_bytes(stdout)
            reconciled_terminal_ok = meta["completed"] and not meta["is_error"]
            intent_argv = intent.get("argv") or []
            if "--session-id" in intent_argv and intent_argv.index("--session-id") + 1 < len(intent_argv):
                expected_reviewer_session = intent_argv[intent_argv.index("--session-id") + 1]
        lane_sessions = set((instance.state.get("executor_lane_sessions") or {}).values())
        if process.get("thread_id") != thread_id or thread_id == instance.state.get("executor_session_id") \
                or thread_id == instance.state.get("controller_session_id") or thread_id in lane_sessions \
                or expected_reviewer_session is not None and thread_id != expected_reviewer_session \
                or thread_id in instance.state.get("reviewer_thread_ids", []):
            raise DeliveryError("reconciled reviewer thread is mismatched or reused")
        input_path = os.path.join(directory, "evidence-input.json")
        if sha256_file(input_path) != intent["binding"]["evidence_sha256"]:
            raise DeliveryError("reconciled reviewer evidence input differs")
        if int(instance.policy("verdict_format")) == 2:
            intent_argv = intent.get("argv") or []
            reviewer_mode = "one_shot" if ("--no-tools" in intent_argv or "--output-schema" in intent_argv) \
                else "interactive"
            active = instance.state.get("active_attempt") or {}
            full_evidence = instance.state.get("current_evidence_document")
            if not isinstance(full_evidence, dict) and active.get("evidence"):
                full_evidence = load_json(os.path.join(instance.state_dir, active["evidence"]))
            if not isinstance(full_evidence, dict) or not (full_evidence.get("review_bundle") or {}).get("path"):
                full_evidence = load_json(input_path)
            instance.validate_reviewer_verdict(
                verdict, load_json(input_path),
                {"number": intent["binding"]["checkpoint"]}, intent["binding"]["attempt"],
                intent["binding"]["evidence_sha256"], reviewer_mode,
                allowed_refs=instance.observation_reference_set(full_evidence, reviewer_mode))
        else:
            instance.validate_reviewer_verdict(verdict, load_json(input_path),
                                               {"number": intent["binding"]["checkpoint"]}, intent["binding"]["attempt"],
                                               intent["binding"]["evidence_sha256"])
        if reviewer_cli == "codex":
            if response.get("usage") != process.get("usage") or not response["completed"] or response["is_error"]:
                raise DeliveryError("reconciled reviewer Codex response is invalid")
        elif reconciled_usage != process.get("usage") or not reconciled_terminal_ok:
            raise DeliveryError("reconciled reviewer response is invalid")
        instance.verify_saved_reviewer_identity(process, reviewer)
    elif kind == "check":
        if process.get("id") != intent["name"] or not isinstance(process.get("tree_sha256"), str) \
                or not isinstance(process.get("before_tree_sha256"), str):
            raise DeliveryError("reconciled check lacks its tree binding")
        if intent.get("paid") and process.get("usage") != external_check_usage(os.path.join(directory, stdout_name)):
            raise DeliveryError("reconciled metered check usage differs from its stdout JSON object")


def reconcile_intent_unlocked(state_dir, intent_id, observation_path, decision):
    canonical_state = os.path.realpath(os.path.abspath(state_dir))
    state_path = os.path.join(canonical_state, "state.json")
    state = load_json(state_path)
    if state.get("schema_version") != SCHEMA_VERSION:
        raise DeliveryError("reconciliation requires schema 2 state")
    intent = next((item for item in state.get("intents", []) if item.get("intent_id") == intent_id), None)
    if intent is None:
        raise DeliveryError(f"unknown durable intent: {intent_id}")
    if decision not in ("accept_result", "record_failure", "allow_retry", "keep_stopped"):
        raise ContractError("decision must be accept_result, record_failure, allow_retry or keep_stopped")
    if os.path.getsize(observation_path) > MAX_CAPTURE_BYTES:
        raise DeliveryError("observation exceeds its size limit")
    observation = load_json(observation_path)
    check_no_secrets(observation, "observation")
    outcome = observation.get("observed_outcome") if isinstance(observation, dict) else None
    if outcome not in ("completed", "failed", "not_started", "ambiguous"):
        raise ContractError("observation.observed_outcome must be completed, failed, not_started or ambiguous")
    valid_decisions = {"completed": {"accept_result", "record_failure", "keep_stopped"},
                       "failed": {"record_failure", "keep_stopped"},
                       "not_started": {"allow_retry", "keep_stopped"},
                       "ambiguous": {"keep_stopped"}}
    if decision not in valid_decisions[outcome]:
        raise ContractError(f"decision {decision} is invalid for observed outcome {outcome}")
    with open(observation_path, "rb") as stream:
        observation_bytes = stream.read()
    observation_hash = hashlib.sha256(observation_bytes).hexdigest()
    previous = intent.get("reconciliation")
    if previous:
        if previous.get("observation_sha256") != observation_hash or previous.get("decision") != decision:
            raise DeliveryError("durable intent already has a conflicting reconciliation")
        return {"reconciled": True, "idempotent": True, "intent_id": intent_id, "decision": decision}
    if intent.get("status") not in ("intended", "started", "reconciliation_required"):
        raise DeliveryError("only an unresolved durable intent can be reconciled")
    contract_path = os.path.join(canonical_state, "contract.json")
    instance = make_delivery(contract_path, canonical_state)
    instance.state = state
    instance.baseline = load_json(os.path.join(canonical_state, "baseline.json"))
    process = observation.get("process")
    process_path = os.path.join(canonical_state, intent["directory"], "process.json")
    if decision in ("accept_result", "record_failure"):
        if outcome == "not_started" or not isinstance(process, dict):
            raise ContractError("a completed/failed observation needs a process result")
        if decision == "accept_result" and (outcome != "completed" or process.get("exit_code") != 0):
            raise ContractError("accept_result requires a completed process with exit code zero")
        if decision == "record_failure" and process.get("exit_code") == 0:
            raise ContractError("record_failure requires a nonzero process exit code")
        verified_enrichment = validate_reconciled_process(instance, intent, process)
        if os.path.isfile(process_path) and load_json(process_path) != process:
            raise DeliveryError("a different process result is already persisted for the durable intent")
        if verified_enrichment:
            process = copy.deepcopy(process)
            process.update(verified_enrichment)
    journal_directory = os.path.join(canonical_state, intent["directory"])
    os.makedirs(journal_directory, mode=0o700, exist_ok=True)
    journal_path = os.path.join(journal_directory, "reconciliation.json")
    saved_observation_path = os.path.join(journal_directory, "reconciliation-observation.json")
    journal = {"intent_id": intent_id, "decision": decision, "observation_sha256": observation_hash}
    if os.path.isfile(journal_path):
        if load_json(journal_path) != journal or sha256_file(saved_observation_path) != observation_hash:
            raise DeliveryError("durable reconciliation journal conflicts with the owner observation")
    else:
        atomic_write(saved_observation_path, observation_bytes.decode("utf-8"))
        atomic_json(journal_path, journal)
    if decision == "allow_retry":
        intent["actual"] = {"availability": "not_applicable", "input_tokens": None, "output_tokens": None,
                            "total_tokens": None, "cost_usd": None}
        intent["reserved"] = {"estimated_tokens": 0, "estimated_cost_usd": None}
    if decision in ("accept_result", "record_failure"):
        atomic_json(process_path, process)
        intent["actual"] = instance.usage_reconciled(intent, process)
        intent["reserved"] = {"estimated_tokens": 0, "estimated_cost_usd": None}
        intent["exit_code"] = process["exit_code"]
    intent["status"] = "reconciled"
    intent["reconciliation"] = {"decision": decision, "observed_outcome": outcome,
                                "observation_sha256": observation_hash, "observation": redact_value(observation),
                                "recorded_at": utcnow()}
    state["status"] = "awaiting_reconciliation" if decision == "keep_stopped" else "ready"
    instance.update_intent_index(intent)
    instance.event("intent_reconciled", intent_id=intent_id, decision=decision, observed_outcome=outcome)
    instance.save()
    return {"reconciled": True, "idempotent": False, "intent_id": intent_id, "decision": decision,
            "status": state["status"]}


def reconcile_intent(state_dir, intent_id, observation_path, decision):
    canonical_state = os.path.realpath(os.path.abspath(state_dir))
    state = load_json(os.path.join(canonical_state, "state.json"))
    home = pwd.getpwuid(os.getuid()).pw_dir
    locks = os.path.join(home, ".local", "state", "supervised-delivery", "locks")
    os.makedirs(locks, mode=0o700, exist_ok=True)
    identity = hashlib.sha256(state["repository"].encode("utf-8", "surrogateescape")).hexdigest()
    with FileLock(os.path.join(locks, identity + ".lock")):
        with FileLock(os.path.join(canonical_state, "run.lock")):
            return reconcile_intent_unlocked(canonical_state, intent_id, observation_path, decision)


def retry_controller_decision(state_dir, intent_id):
    canonical_state = os.path.realpath(os.path.abspath(state_dir))
    state_path = os.path.join(canonical_state, "state.json")
    state = load_json(state_path)
    intent = next((item for item in state.get("intents", []) if item.get("intent_id") == intent_id), None)
    if intent is not None and intent.get("kind") == "controller":
        directory = os.path.join(canonical_state, intent["directory"])
        journal_path = os.path.join(directory, "controller-decision-retry.json")
        if os.path.isfile(journal_path):
            journal = load_json(journal_path)
            if journal.get("intent_id") != intent_id:
                raise DeliveryError("controller retry journal conflicts with the requested intent")
            return {"retried": False, "idempotent": True, "intent_id": intent_id,
                    "spawned_roles": 0, "spawned_checks": 0, "product_writes": 0}
    pending = state.get("pending_owner_action") or {}
    if state.get("status") != "needs_input" or pending.get("kind") != "invalid_controller_decision" \
            or pending.get("intent_id") != intent_id:
        raise ContractError("no matching invalid controller decision awaits retry")
    intent = next((item for item in state.get("intents", []) if item.get("intent_id") == intent_id), None)
    if intent is None or intent.get("kind") != "controller" or intent.get("status") != "completed":
        raise ContractError("retry-controller-decision requires a completed controller intent")
    if state.get("pending_controller_decision", {}).get("binding") != intent.get("binding"):
        raise DeliveryError("pending controller decision does not match the durable intent")
    directory = os.path.join(canonical_state, intent["directory"])
    journal_path = os.path.join(directory, "controller-decision-retry.json")
    if os.path.isfile(journal_path):
        journal = load_json(journal_path)
        if journal.get("intent_id") != intent_id:
            raise DeliveryError("controller retry journal conflicts with the requested intent")
        return {"retried": False, "idempotent": True, "intent_id": intent_id,
                    "spawned_roles": 0, "spawned_checks": 0, "product_writes": 0}
    instance = make_delivery(os.path.join(canonical_state, "contract.json"), canonical_state)
    instance.verify_budget_amendment_safety(state)
    atomic_json(journal_path, {"intent_id": intent_id, "decision": "retry", "created_at": utcnow()})
    state["pending_controller_decision"] = None
    state["pending_owner_action"] = None
    state["status"] = "ready"
    instance.state = state
    instance.event("controller_decision_retry_authorized", intent_id=intent_id)
    instance.save()
    return {"retried": True, "idempotent": False, "intent_id": intent_id,
            "spawned_roles": 0, "spawned_checks": 0, "product_writes": 0}


def resolve_review_block(state_dir):
    canonical_state = os.path.realpath(os.path.abspath(os.path.expanduser(state_dir)))
    contract_path = os.path.join(canonical_state, "contract.json")
    if not os.path.isfile(contract_path):
        raise ContractError("resolve-review-block requires a saved run contract.json")
    instance = make_delivery(contract_path, canonical_state)
    with FileLock(instance.shared_lock_path()) as repo_lock:
        instance.repository_lock = repo_lock
        with FileLock(os.path.join(canonical_state, "run.lock")) as run_lock:
            instance.run_lock = run_lock
            state = load_json(os.path.join(canonical_state, "state.json"))
            pending = state.get("pending_owner_action")
            if state.get("phase") != "awaiting_owner" or not isinstance(pending, dict) \
                    or pending.get("kind") not in (
                        "reviewer_protocol_failed", "reviewer_evidence_blocked"):
                raise ContractError("no reviewer protocol or evidence block awaits owner resolution")
            reviewer_id = pending.get("reviewer_id")
            active = state.get("active_attempt") or {}
            if reviewer_id:
                active.setdefault("protocol_retries", {}).pop(reviewer_id, None)
                active.setdefault("reviewer_modes", {}).pop(reviewer_id, None)
            state["phase"] = "review"
            state["status"] = "ready"
            state["pending_owner_action"] = None
            instance.state = state
            instance.baseline = load_json(instance.baseline_path)
            instance.event("review_block_resolved", reviewer_id=reviewer_id)
            instance.save()
            return {"resolved": True, "status": "ready", "phase": "review",
                    "reviewer_id": reviewer_id, "spawned_roles": 0, "product_writes": 0}


def doctor_report(state_dir):
    canonical_state = os.path.realpath(os.path.abspath(state_dir))
    current = build_identity()
    state_path = os.path.join(canonical_state, "state.json")
    saved = load_json(state_path) if os.path.isfile(state_path) else None
    try:
        transition = build_transition(saved.get("build_identity") if saved else None, current)
    except ContractError as exc:
        transition = {"status": "mismatch", "changed": True, "error": str(exc)}
    roles = []
    contract_path = os.path.join(canonical_state, "contract.json")
    if os.path.isfile(contract_path):
        contract = load_json(contract_path)
        controller_rows = [("controller", "", contract["controller"])] if contract.get("controller") else []
        for kind, name, spec in controller_rows + [("executor", "", contract["executor"])] + [
                                    ("reviewer", reviewer["id"], reviewer)
                                    for reviewer in contract["reviewers"]]:
            roles.append({"kind": kind, "name": name, "model": spec["model"],
                          "provider": spec["provider"], "effort": spec.get("effort"),
                          "access_mode": spec.get("access_mode"),
                          "controller_acceptance_mode": spec.get("controller_acceptance_mode"),
                          "review_mode": spec.get("review_mode", "interactive"),
                          "action": role_action(kind, name, spec)})
    return {"status": transition["status"], "current_build": current,
            "saved_build": saved.get("build_identity") if saved else None,
            "transition": transition, "roles": roles,
            "git_status": saved.get("git_status") if saved else None,
            "product_writes": 0, "spawned_roles": 0, "spawned_checks": 0}


def print_status(state_dir, as_json=False):
    state_path = os.path.join(os.path.realpath(os.path.abspath(state_dir)), "state.json")
    state = load_json(state_path)
    valid = isinstance(state, dict) and isinstance(state.get("status"), str) and isinstance(state.get("phase"), str) \
        and isinstance(state.get("checkpoints"), list) \
        and all(key in state and isinstance(state[key], (str, type(None)))
                for key in ("controller_session_id", "executor_session_id")) \
        and all(isinstance(checkpoint, dict) and isinstance(checkpoint.get("attempts"), list)
                and all(isinstance(attempt, dict) and isinstance(attempt.get("decision"), str)
                        for attempt in checkpoint["attempts"]) for checkpoint in state["checkpoints"])
    if not valid:
        raise DeliveryError("saved state has an invalid structure")
    task = None
    saved_contract = None
    contract_path = os.path.join(os.path.dirname(state_path), "contract.json")
    if os.path.isfile(contract_path):
        try:
            saved_contract = load_json(contract_path)
            if not isinstance(saved_contract, dict):
                saved_contract = None
            elif isinstance(saved_contract.get("task"), str):
                task = saved_contract["task"]
        except (DeliveryError, OSError):
            saved_contract = None
            task = None
    summary_doc = session_summary(state, task, contract=saved_contract)
    if state.get("workspace_root"):
        summary_doc["coverage_table"] = copy.deepcopy(state.get("coverage_table") or [])
        summary_doc["coverage_ok"] = bool(state.get("coverage_ok"))
    if as_json:
        state = copy.deepcopy(state)
        state["usage_summary"] = usage_summary(state)
        state["session_summary"] = summary_doc
        print(json.dumps(state, ensure_ascii=False, indent=2, sort_keys=True))
    else:
        accepted = sum(1 for c in state["checkpoints"] for a in c["attempts"] if a["decision"] == "accepted")
        rejected = sum(1 for c in state["checkpoints"] for a in c["attempts"] if a["decision"] == "rejected")
        print(f"STATUS={state['status']}")
        print(f"PHASE={state['phase']}")
        print(f"CHECKPOINTS_ACCEPTED={accepted}")
        print(f"CHECKPOINTS_REJECTED={rejected}")
        print(f"CONTROLLER_SESSION={state['controller_session_id'] or '-'}")
        print(f"EXECUTOR_SESSION={state['executor_session_id'] or '-'}")
        print(f"UNRESOLVED_INTENTS={sum(item.get('status') in ('intended', 'started', 'reconciliation_required') for item in state.get('intents', []))}")
        print(f"ACTUAL_TOTAL_TOKENS={summary_doc['tokens']['total']}")
        for reviewer_id in sorted(summary_doc.get("reviewers") or {}):
            rstats = summary_doc["reviewers"][reviewer_id]
            rv = rstats["verdicts"]
            fbs = rstats["findings_by_severity"]
            nbs = rstats["new_findings_by_severity"]
            print(f"REVIEWER_STATS={reviewer_id} model={rstats.get('model')} effort={rstats.get('effort')} "
                  f"pass={rv['pass']} reject={rv['reject']} invalid={rv['invalid']} "
                  f"P0={fbs.get('P0', 0)} P1={fbs.get('P1', 0)} new_P0={nbs.get('P0', 0)} new_P1={nbs.get('P1', 0)} "
                  f"prior_open_repeats={rstats['prior_open_repeats']} total_tokens={rstats['total_tokens']}")
        summary_path = os.path.join(os.path.dirname(state_path), "session-summary.json")
        if os.path.isfile(summary_path):
            print(f"SESSION_SUMMARY={summary_path}")
        print(f"REPORT={os.path.join(os.path.dirname(state_path), 'report.md')}")


def _expansion_request_id(action):
    req_id = (action or {}).get("request_id")
    if isinstance(req_id, str) and req_id.strip():
        return req_id.strip()
    return "exp-" + canonical_digest({"candidates": (action or {}).get("candidates") or [],
                                      "scope_version": (action or {}).get("scope_version")})[:16]


def _scope_eligible(state, expansion, rebaseline=False):
    if not expansion:
        if state.get("phase") == "awaiting_scope":
            return True
        action = state.get("pending_owner_action") or {}
        if state.get("phase") == "awaiting_owner" and action.get("kind") in ("scope_approval", "discovery_blocked"):
            return True
        return bool(rebaseline and state.get("status") == "awaiting_owner"
                    and action.get("kind") in ("head_drift", "branch_required"))
    action = state.get("pending_owner_action") or {}
    return bool(state.get("scope")) and state.get("status") == "awaiting_owner" \
        and action.get("kind") == "scope_expansion"


def _scope_summary(built, expansion, applied):
    return {"applied": applied, "dry_run": not applied, "scope_sha256": built["scope_sha256"],
            "scope_version": built["scope_version"], "phase": None,
            "kind": "scope_expansion" if expansion else "scope_approval",
            "repos": [{k: r[k] for k in ("repo", "expected_branch", "base_branch", "checks", "depends_on")}
                      for r in built["scope"]["repos"]],
            "assumptions": built["assumptions"], "spec_gap_policy": built["spec_gap_policy"],
            "spec_gaps_count": len((built.get("scope") or {}).get("spec_gaps") or [])}


def scope_action(state_dir, scope_file, confirm_sha256=None, dry_run=False, expansion=False,
                 request_id=None, confirm_request_sha256=None):
    canonical_state = os.path.realpath(os.path.abspath(os.path.expanduser(state_dir)))
    state_path = os.path.join(canonical_state, "state.json")
    if not os.path.isfile(state_path):
        raise ContractError(f"state.json is missing in {canonical_state}")
    if not scope_file:
        raise ContractError("scope_file or delta_file is required")
    saved_contract = load_json(os.path.join(canonical_state, "contract.json"))
    contract = validate_contract(
        saved_contract, original_contract_base_dir(load_json(state_path), canonical_state),
        enforce_reviewer_floor=False)
    ws_root = contract["workspace_root"]
    ws_cfg = contract["workspace_config"]
    check_ids = {c["id"] for c in contract["definition_of_done"]["checks"]}
    scope_file_real = os.path.realpath(os.path.abspath(os.path.expanduser(scope_file)))
    scope_doc = load_json(scope_file_real)
    rebaseline_req = bool(scope_doc.get("rebaseline", False))

    def build_for(current_state):
        inventory = scan_workspace_inventory(ws_root, ws_cfg["repo_scan_depth"], ws_cfg)
        state_view = dict(current_state, workspace_root=ws_root)
        built = build_normalized_scope(scope_doc, state_view, inventory, ws_cfg, check_ids, expansion=expansion)
        return built, inventory

    def request_info_for(current_state, built_sha):
        pend = current_state.get("pending_owner_action") or {}
        rid = _expansion_request_id(pend)
        return rid, canonical_digest({"request_id": rid, "scope_sha256": built_sha})

    def check_eligibility(st):
        if expansion and request_id is not None:
            pend = st.get("pending_owner_action") or {}
            if pend.get("kind") == "scope_expansion" and _expansion_request_id(pend) != request_id:
                raise ContractError("request_id does not match the pending scope_expansion request")
        return _scope_eligible(st, expansion, rebaseline=rebaseline_req)

    initial_state = load_json(state_path)
    if not check_eligibility(initial_state):
        raise ContractError(f"approve-scope cannot run in phase={initial_state.get('phase')} "
                            f"status={initial_state.get('status')} (expansion={expansion})")

    has_confirm = confirm_sha256 is not None or (expansion and confirm_request_sha256 is not None)
    if not has_confirm or dry_run:
        built, _inventory = build_for(initial_state)
        result = _scope_summary(built, expansion, applied=False)
        result.update({"scope": built["scope"], "scope_version": built["scope_version"]})
        if expansion:
            rid, req_sha = request_info_for(initial_state, built["scope_sha256"])
            result.update({"request_id": rid, "request_sha256": req_sha})
        return result

    with FileLock(os.path.join(canonical_state, "run.lock")):
        state = load_json(state_path)
        if not check_eligibility(state):
            raise ContractError("run state changed before scope approval; re-run dry-run")
        built, inventory = build_for(state)
        if expansion:
            _rid, req_sha = request_info_for(state, built["scope_sha256"])
            if confirm_request_sha256 is not None and confirm_request_sha256 != req_sha:
                raise ContractError("request sha256 mismatch; re-run approve-scope-expansion dry-run")
            if confirm_sha256 is not None and confirm_sha256 != built["scope_sha256"]:
                raise ContractError("scope sha256 does not match --confirm-scope-sha256; re-run dry-run")
        elif confirm_sha256 != built["scope_sha256"]:
            raise ContractError("scope sha256 does not match --confirm-scope-sha256; re-run approve-scope dry-run")
        was_expansion = expansion and bool(state.get("scope_ever_approved"))
        state["scope"] = built["scope"]
        state["scope_version"] = built["scope_version"]
        state["assumptions"] = built["assumptions"]
        state["spec_item_coverage"] = built["spec_item_coverage"]
        state["spec_gap_policy"] = built["spec_gap_policy"]
        state["coverage_notes"] = built["coverage_notes"]
        state["inventory"] = inventory
        state["rebaseline_requested"] = built["rebaseline"]
        state["scope_ever_approved"] = True
        state["pending_owner_action"] = None
        state["status"] = "ready"
        state["phase"] = "preflight_scope"
        if not was_expansion:
            state["pending_correction"] = None
        state["updated_at"] = utcnow()
        atomic_json(state_path, state)
        append_json(os.path.join(canonical_state, "events.jsonl"),
                    {"time": utcnow(), "kind": "scope_expansion_approved" if was_expansion else "scope_approved",
                     "scope_version": state["scope_version"], "scope_sha256": built["scope_sha256"]})
    result = _scope_summary(built, expansion, applied=True)
    result["phase"] = "preflight_scope"
    result["scope_version"] = state["scope_version"]
    if expansion:
        result["request_id"] = _rid
        result["request_sha256"] = req_sha
    return result


def make_delivery(contract_path, state_dir, confirmed_sha256=None):
    with open(contract_path, "rb") as stream:
        source = json.loads(stream.read().decode("utf-8"))
    if isinstance(source, dict) and source.get("workspace_root"):
        return WorkspaceDelivery(contract_path, state_dir, confirmed_sha256)
    return Delivery(contract_path, state_dir, confirmed_sha256)


def validate_workspace_dry_run(contract, contract_bytes, canonical_state, contract_path):
    ws_root = contract["workspace_root"]
    ws_cfg = contract["workspace_config"]
    if same_or_inside(canonical_state, ws_root):
        raise ContractError("state directory must be outside workspace_root")
    if os.path.lexists(canonical_state):
        if os.path.islink(canonical_state) or not os.path.isdir(canonical_state):
            raise ContractError("state directory must be a real directory")
        existing = set(os.listdir(canonical_state)) - allowed_initial_state_names(contract)
        if existing:
            raise ContractError("validate for a new run needs an empty dedicated state directory")
    parent = canonical_state
    while not os.path.exists(parent):
        parent = os.path.dirname(parent)
    labeled_specs = []
    if contract.get("controller") is not None:
        labeled_specs.append(("controller", contract["controller"]))
    labeled_specs += [("executor", contract["executor"]), ("discovery", contract["discovery"])]
    labeled_specs += [(f"reviewer {r['id']}", r) for r in contract["reviewers"]]
    validate_home_boundaries([s["home"] for _l, s in labeled_specs], ws_root, canonical_state)
    ingest_rule_sources(ws_cfg["rule_files"], ws_root)
    base_dir = os.path.dirname(contract_path)
    for entry in contract.get("sources") or []:
        if entry["kind"] == "local_files":
            entry_total = 0
            for declared in entry["paths"]:
                candidate = _resolve_adapter_path(declared, base_dir)
                if os.path.islink(candidate) or not os.path.isfile(candidate):
                    raise ContractError(f"local_files source is not a regular non-symlink file: {declared}")
                size = os.path.getsize(candidate)
                entry_total += size
                if size > entry["max_file_bytes"] or entry_total > entry["max_total_bytes"]:
                    raise ContractError(f"local_files source exceeds configured byte limits: {declared}")
        elif entry["kind"] == "mcp_bridge":
            expanded_in = os.path.expanduser(entry["input_file"])
            candidate = expanded_in if os.path.isabs(expanded_in) else os.path.join(canonical_state, expanded_in)
            if os.path.islink(candidate):
                raise ContractError(f"mcp_bridge source input must not be a symlink: {entry['input_file']}")
            absolute_in = os.path.realpath(os.path.abspath(candidate))
            if not os.path.isabs(expanded_in):
                ensure_inside(absolute_in, canonical_state, "mcp_bridge input_file")
            if secret_file_path(absolute_in) or secret_file_path(entry["input_file"]):
                raise ContractError(f"mcp_bridge source input is a secret path: {entry['input_file']}")
            if not os.path.isfile(absolute_in) or os.path.getsize(absolute_in) > entry["max_output_bytes"]:
                raise ContractError(f"mcp_bridge source input is missing or oversized: {entry['input_file']}")
            with open(absolute_in, "rb") as stream:
                raw_bridge = stream.read(entry["max_output_bytes"] + 1)
            if entry.get("expected_sha256") and hashlib.sha256(raw_bridge).hexdigest() != entry["expected_sha256"]:
                raise ContractError(f"mcp_bridge expected_sha256 mismatch for source {entry['id']}")
            _decode_source_bytes(raw_bridge, f"mcp_bridge source {entry['id']}", entry["max_output_bytes"],
                                 require_nonempty=True)
        elif entry["kind"] == "command" and executable_path(entry["command"]) is None:
            raise ContractError(f"source fetch executable is unavailable: {entry['id']}")
    inventory = scan_workspace_inventory(ws_root, ws_cfg["repo_scan_depth"], ws_cfg)
    for required in ws_cfg["required_coverage_repos"]:
        if resolve_repo_name(required, inventory) is None:
            raise ContractError(f"required_coverage_repos entry not found in workspace inventory: {required}")
    binaries = {}
    for label, spec in labeled_specs:
        binaries[label] = validate_cli(spec, label)
    for check in contract["definition_of_done"]["checks"]:
        if executable_path(check["command"]) is None:
            raise ContractError(f"required check executable is unavailable: {check['id']}")
    planned = []
    for kind, name, spec in [("discovery", "", contract["discovery"]), ("executor", "", contract["executor"])] \
            + ([("controller", "", contract["controller"])] if contract.get("controller") is not None else []):
        budget_key = "discovery_turns" if kind == "discovery" else kind + "_turns"
        planned.append({"kind": kind, "name": name, "max_calls": contract["budgets"][budget_key],
                        "action": role_action(kind, name, spec)})
    for reviewer in contract["reviewers"]:
        planned.append({"kind": "reviewer", "name": reviewer["id"],
                        "max_calls": min(reviewer["max_calls"], contract["budgets"]["reviewer_calls"]),
                        "action": role_action("reviewer", reviewer["id"], reviewer)})
    for check in contract["definition_of_done"]["checks"]:
        planned.append({"kind": "check", "name": check["id"],
                        "max_calls": min(check.get("max_calls", 1000), contract["budgets"]["check_invocations"]),
                        "external_call": check.get("external_call", True),
                        "action": canonical_check_action(check)})
    for entry in contract.get("sources") or []:
        if entry["kind"] == "command":
            planned.append({"kind": "source", "name": entry["id"], "max_calls": 1,
                            "external_call": True, "action": canonical_source_action(entry)})
    validator = object.__new__(Delivery)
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
    summary = owner_confirmation_summary(contract)
    summary.update({"state_dir": canonical_state,
                    "inventory": [{"path": e["path"], "branch": e["branch"], "excluded": e["excluded"]}
                                  for e in inventory]})
    return {"valid": True, "schema_version": SCHEMA_VERSION, "plugin_version": VERSION,
            "contract_sha256": hashlib.sha256(contract_bytes).hexdigest(), "workspace_root": ws_root,
            "repository": ws_root, "state_dir": canonical_state,
            "inventory": [{"path": e["path"], "branch": e["branch"], "excluded": e["excluded"]} for e in inventory],
            "binaries": binaries, "planned_calls": planned, "build": build_identity(),
            "owner_summary": summary,
            "maximum_counts": {key: contract["budgets"][key]
                               for key in ("controller_turns", "executor_turns", "reviewer_calls",
                                           "check_invocations", "discovery_turns")},
            "spawned_roles": 0, "spawned_checks": 0, "product_writes": 0, "state_writes": 0}


def record_coverage_notes(state_dir, notes_file, confirm_sha256=None, dry_run=False):
    canonical_state = os.path.realpath(os.path.abspath(os.path.expanduser(state_dir)))
    state_path = os.path.join(canonical_state, "state.json")
    if not os.path.isfile(state_path):
        raise ContractError(f"state.json is missing in {canonical_state}")
    saved_contract_path = os.path.join(canonical_state, "contract.json")
    contract = validate_contract(load_json(saved_contract_path),
                                 original_contract_base_dir(load_json(state_path), canonical_state),
                                 enforce_reviewer_floor=False)
    if not contract.get("workspace_root"):
        raise ContractError("record-coverage-notes is only for workspace_root runs")
    ws_root = contract["workspace_root"]
    ws_cfg = contract["workspace_config"]
    inventory = scan_workspace_inventory(ws_root, ws_cfg["repo_scan_depth"], ws_cfg)
    raw_doc = load_json(os.path.realpath(os.path.abspath(os.path.expanduser(notes_file))))
    if not isinstance(raw_doc, dict):
        raise ContractError("coverage notes file must contain a JSON object")

    def build_for(state):
        merged_notes = copy.deepcopy(state.get("coverage_notes") or {})
        if set(raw_doc) & {"coverage_notes", "spec_item_coverage"}:
            raw_notes = raw_doc.get("coverage_notes") or {}
            raw_spec = raw_doc.get("spec_item_coverage")
        else:
            raw_notes = raw_doc
            raw_spec = None
        if not isinstance(raw_notes, dict):
            raise ContractError("coverage_notes must be an object keyed by repo")
        for key, note in raw_notes.items():
            rel = resolve_repo_name(key, inventory)
            if rel is None or not isinstance(note, dict) or not isinstance(note.get("reason"), str) \
                    or not note["reason"].strip():
                raise ContractError(f"coverage_notes entry needs non-empty reason and valid repo for {key}")
            evidence = note.get("evidence")
            if not isinstance(evidence, list) or not evidence:
                raise ContractError(f"coverage_notes evidence must be a non-empty array for {rel}")
            norm_ev = [verify_evidence_item(ev, ws_root, inventory, rel,
                                            label=f"coverage_notes[{rel}]") for ev in evidence]
            merged_notes[rel] = {"reason": note["reason"].strip(), "evidence": norm_ev}
        merged_items = state.get("spec_item_coverage") or []
        if raw_spec is not None:
            by_item = {row["item"]: row for row in merged_items}
            for row in raw_spec:
                if not isinstance(row, dict) or not isinstance(row.get("item"), str):
                    raise ContractError("spec_item_coverage rows need an item string")
                by_item[row["item"]] = row
            merged_items = normalize_spec_item_coverage(list(by_item.values()),
                                                        ws_cfg["required_coverage_spec_items"], inventory)
        merged_notes = {k: merged_notes[k] for k in sorted(merged_notes)}
        payload = {"coverage_notes": merged_notes, "spec_item_coverage": merged_items}
        return {"coverage_notes": merged_notes, "spec_item_coverage": merged_items,
                "notes_sha256": canonical_digest(payload)}

    initial = load_json(state_path)
    built = build_for(initial)
    if confirm_sha256 is None or dry_run:
        return {"applied": False, "dry_run": True, "notes_sha256": built["notes_sha256"],
                "coverage_notes_repos": sorted(built["coverage_notes"]),
                "spec_item_coverage_count": len(built["spec_item_coverage"])}
    with FileLock(os.path.join(canonical_state, "run.lock")):
        state = load_json(state_path)
        if state.get("status") == "completed":
            raise ContractError("cannot modify coverage notes of a completed run")
        built = build_for(state)
        if confirm_sha256 != built["notes_sha256"]:
            raise ContractError("coverage notes sha256 mismatch; re-run record-coverage-notes dry-run")
        state["coverage_notes"] = built["coverage_notes"]
        state["spec_item_coverage"] = built["spec_item_coverage"]
        if state.get("status") == "awaiting_owner" \
                and (state.get("pending_owner_action") or {}).get("kind") == "coverage_notes_required":
            state["pending_owner_action"] = None
            state["status"] = "ready"
            state["phase"] = "evaluate"
        state["updated_at"] = utcnow()
        atomic_json(state_path, state)
        append_json(os.path.join(canonical_state, "events.jsonl"),
                    {"time": utcnow(), "kind": "coverage_notes_recorded", "notes_sha256": built["notes_sha256"]})
    return {"applied": True, "dry_run": False, "notes_sha256": built["notes_sha256"],
            "coverage_notes_repos": sorted(built["coverage_notes"])}


def refresh_sources_action(state_dir, confirm_sha256=None, dry_run=False):
    canonical_state = os.path.realpath(os.path.abspath(os.path.expanduser(state_dir)))
    state_path = os.path.join(canonical_state, "state.json")
    if not os.path.isfile(state_path):
        raise ContractError(f"state.json is missing in {canonical_state}")
    saved_contract_path = os.path.join(canonical_state, "contract.json")
    initial = load_json(state_path)
    base_dir = original_contract_base_dir(initial, os.path.dirname(saved_contract_path))
    contract = validate_contract(load_json(saved_contract_path), base_dir, enforce_reviewer_floor=False)
    is_ws = bool(contract.get("workspace_root"))
    ws_root = contract.get("workspace_root")

    def compute_digest(state):
        return canonical_digest({"state_updated_at": state.get("updated_at"),
                                 "spec_version_next": int(state.get("spec_version") or 1) + 1,
                                 "contract_sha256": state.get("contract_sha256")})

    if initial.get("status") in ("completed", "failed"):
        raise ContractError("cannot refresh sources on a completed or failed run")
    if confirm_sha256 is None or dry_run:
        return {"applied": False, "dry_run": True, "refresh_sha256": compute_digest(initial),
                "current_spec_version": initial.get("spec_version")}

    with FileLock(os.path.join(canonical_state, "run.lock")):
        state = load_json(state_path)
        if state.get("status") in ("completed", "failed"):
            raise ContractError("cannot refresh sources on a completed or failed run")
        if compute_digest(state) != confirm_sha256:
            raise ContractError("refresh sha256 does not match current state; re-run refresh-sources dry-run")
        if is_ws:
            probe = object.__new__(WorkspaceDelivery)
            probe.state = state
            probe.workspace_root = ws_root
            probe.state_dir = canonical_state
            probe._repo_exclusions_cache = {}
            probe.baseline = load_json(os.path.join(canonical_state, "baseline.json")) \
                if os.path.isfile(os.path.join(canonical_state, "baseline.json")) else {}
            for repo_rel in list((state.get("repo_baselines_meta") or {}).keys()):
                base_snap = probe._baseline_snapshot_for(repo_rel)
                cur_snap = probe._repo_snapshot(repo_rel)
                changed = [p for p in changed_paths(base_snap, cur_snap)
                           if (cur_snap.get(p) or base_snap.get(p) or {}).get("type") != "dir"]
                if changed:
                    raise ContractError(f"cannot refresh sources: repository {repo_rel} already has workspace changes "
                                        f"since run baseline ({len(changed)} files); owner edits must be protected")

        adapter_specs, adapter_records = ingest_sources(
            contract.get("sources") or [], base_dir, canonical_state,
            contract["authorized_external_actions"])
        legacy_specs = load_spec_sources(contract.get("spec_paths") or [], base_dir)
        state["spec_sources"] = legacy_specs + adapter_specs
        state["spec_source_records"] = legacy_spec_records(legacy_specs) + adapter_records
        prev_spec_version = int(state.get("spec_version") or 1)
        state["spec_version"] = prev_spec_version + 1
        if is_ws:
            rule_sources = ingest_rule_sources(contract["workspace_config"]["rule_files"], ws_root)
            old_map_path = os.path.join(canonical_state, "impact-map.json")
            if os.path.isfile(old_map_path):
                history_dir = os.path.join(canonical_state, "impact-history")
                os.makedirs(history_dir, mode=0o700, exist_ok=True)
                atomic_json(os.path.join(history_dir, f"impact-map-spec-{prev_spec_version}.json"),
                            load_json(old_map_path))
            state["rule_sources"] = rule_sources
            state["inventory"] = scan_workspace_inventory(ws_root, contract["workspace_config"]["repo_scan_depth"],
                                                          contract["workspace_config"])
            for key in ("scope", "assumptions", "spec_gaps", "spec_item_coverage", "impact_map", "contract_matrix",
                        "repo_baselines_meta", "repo_git_baselines", "repo_secret_ledgers", "repo_secret_paths",
                        "repo_progress", "repo_executor_sessions", "repo_executor_started",
                        "repo_clean_executor_tree", "active_attempt", "check_results_latest",
                        "coverage_table", "handover_table", "last_executor_lanes"):
                state[key] = [] if key in ("contract_matrix", "coverage_table", "spec_item_coverage") else \
                    (None if key in ("scope", "active_attempt", "impact_map") else {})
            state["coverage_notes"] = {}
            state["coverage_ok"] = False
            state["assumptions"] = []
            state["spec_gaps"] = []
            state["secret_ledger_sha256"] = {}
            state["scope_version"] = 0
            state["scope_ever_approved"] = False
            state["rebaseline_requested"] = False
            state["checkpoints"] = []
            state["current_checkpoint"] = 0
            state["current_evidence"] = None
            state["pending_correction"] = None
            state["correction_repos"] = None
            state["pending_instruction"] = None
            state["discovery_protocol_failures"] = 0
            state["discovery_correction"] = None
            atomic_json(os.path.join(canonical_state, "baseline.json"), {})
            state["pending_owner_action"] = None
            state["phase"] = "discover"
            state["status"] = "ready"
        else:
            work_copy = os.path.join(canonical_state, "workspace")
            baseline_path = os.path.join(canonical_state, "baseline.json")
            if os.path.isdir(work_copy) and os.path.isfile(baseline_path):
                legacy_probe = object.__new__(Delivery)
                legacy_probe.state_dir = canonical_state
                legacy_probe.contract = contract
                legacy_probe.state = state
                legacy_probe._exclusions_cache = None
                legacy_probe._tracked_paths_cache = None
                legacy_probe._baseline_paths_cache = None
                legacy_probe._ignore_decisions_cache = None
                base_snap = load_json(baseline_path)
                cur_snap = legacy_probe.snapshot_for(work_copy)
                edited = [p for p in changed_paths(base_snap, cur_snap)
                          if (cur_snap.get(p) or base_snap.get(p) or {}).get("type") != "dir"]
                if edited:
                    raise ContractError(f"cannot refresh sources: workspace copy already has {len(edited)} changed files")
            state["legacy_sources_ingested"] = True
        state["updated_at"] = utcnow()
        atomic_json(state_path, state)
        append_json(os.path.join(canonical_state, "events.jsonl"),
                    {"time": utcnow(), "kind": "sources_refreshed", "spec_version": state["spec_version"]})
    return {"applied": True, "dry_run": False, "spec_version": state["spec_version"],
            "refresh_sha256": confirm_sha256}


def main(argv=None):
    parser = argparse.ArgumentParser(
        description="Evidence-based supervised delivery with Kimi, Codex and Pi controller, executor and reviewer adapters")
    parser.add_argument("--version", action="version", version=VERSION)
    subparsers = parser.add_subparsers(dest="command", required=True)
    run_parser = subparsers.add_parser("run", help="start or resume a delivery")
    run_parser.add_argument("contract", help="delivery contract JSON")
    run_parser.add_argument("--state-dir", required=True, help="persistent state outside the target repository")
    run_parser.add_argument("--confirm-contract-sha256", help="digest emitted by validate for a new run")
    validate_parser = subparsers.add_parser("validate", help="validate a contract without starting roles or checks")
    validate_parser.add_argument("contract", help="delivery contract JSON")
    validate_parser.add_argument("--state-dir", required=True)
    validate_parser.add_argument("--json", action="store_true")
    migrate_parser = subparsers.add_parser("migrate", help="migrate an unfinished schema 1 run with owner confirmation")
    migrate_parser.add_argument("contract", help="completed schema 2 delivery contract JSON")
    migrate_parser.add_argument("--state-dir", required=True)
    migrate_parser.add_argument("--confirm-contract-sha256", required=True)
    migrate_parser.add_argument("--json", action="store_true")
    amend_parser = subparsers.add_parser("amend-budgets", help="raise budgets with owner confirmation without repeating completed roles")
    amend_parser.add_argument("contract", help="amended schema 2 delivery contract JSON")
    amend_parser.add_argument("--state-dir", required=True)
    amend_parser.add_argument("--confirm-contract-sha256", required=True)
    amend_parser.add_argument("--json", action="store_true")
    retry_controller_parser = subparsers.add_parser("retry-controller-decision", help="clear an invalid pending controller decision after owner authorization")
    retry_controller_parser.add_argument("--state-dir", required=True)
    retry_controller_parser.add_argument("--intent-id", required=True, type=int)
    retry_controller_parser.add_argument("--json", action="store_true")
    reconcile_parser = subparsers.add_parser("reconcile", help="record an owner-observed outcome without a new call")
    reconcile_parser.add_argument("--state-dir", required=True)
    reconcile_parser.add_argument("--intent-id", required=True, type=int)
    reconcile_parser.add_argument("--observation", required=True)
    reconcile_parser.add_argument("--decision", required=True)
    reconcile_parser.add_argument("--json", action="store_true")
    status_parser = subparsers.add_parser("status", help="read a saved delivery")
    status_parser.add_argument("--state-dir", required=True)
    status_parser.add_argument("--json", action="store_true")
    resolve_review_parser = subparsers.add_parser(
        "resolve-review-block", help="clear an owner-resolved reviewer protocol/evidence stop so review resumes")
    resolve_review_parser.add_argument("--state-dir", required=True)
    resolve_review_parser.add_argument("--json", action="store_true")
    doctor_parser = subparsers.add_parser("doctor", help="inspect launcher build and saved/current identity without starting roles")
    doctor_parser.add_argument("--state-dir", required=True)
    doctor_parser.add_argument("--json", action="store_true")
    lessons_parser = subparsers.add_parser("lessons", help="list or add curated cross-run lessons")
    lessons_parser.add_argument("--text", action="append", default=[], help="lesson text to add (repeatable, max 8)")
    lessons_parser.add_argument("--add", help="JSON file with a list of strings or {text,tags} objects (or {lessons:[...]})")
    lessons_parser.add_argument("--source-run-id", help="source run ID for added lessons")
    lessons_parser.add_argument("--json", action="store_true")
    scope_parser = subparsers.add_parser("approve-scope", help="dry-run or confirm approved workspace scope")
    scope_parser.add_argument("--state-dir", required=True)
    scope_parser.add_argument("--scope-file", required=True)
    scope_parser.add_argument("--confirm-scope-sha256")
    scope_parser.add_argument("--dry-run", action="store_true")
    scope_parser.add_argument("--json", action="store_true")
    expand_parser = subparsers.add_parser("approve-scope-expansion",
                                         help="dry-run or confirm approved scope expansion delta")
    expand_parser.add_argument("--state-dir", required=True)
    expand_parser.add_argument("--scope-file", required=False)
    expand_parser.add_argument("--delta-file", required=False)
    expand_parser.add_argument("--request-id", required=False)
    expand_parser.add_argument("--confirm-scope-sha256", required=False)
    expand_parser.add_argument("--confirm-request-sha256", required=False)
    expand_parser.add_argument("--dry-run", action="store_true")
    expand_parser.add_argument("--json", action="store_true")
    notes_parser = subparsers.add_parser("record-coverage-notes",
                                        help="record owner coverage reasons/evidence for unchanged repos")
    notes_parser.add_argument("--state-dir", required=True)
    notes_parser.add_argument("--file", required=True)
    notes_parser.add_argument("--confirm-notes-sha256")
    notes_parser.add_argument("--dry-run", action="store_true")
    notes_parser.add_argument("--json", action="store_true")
    refresh_parser = subparsers.add_parser("refresh-sources",
                                          help="explicitly re-ingest source adapters and invalidate downstream state")
    refresh_parser.add_argument("--state-dir", required=True)
    refresh_parser.add_argument("--confirm-refresh-sha256")
    refresh_parser.add_argument("--dry-run", action="store_true")
    refresh_parser.add_argument("--json", action="store_true")
    args = parser.parse_args(argv)
    delivery = None
    try:
        if args.command == "lessons":
            items = []
            if args.add:
                document = load_json(os.path.realpath(os.path.abspath(os.path.expanduser(args.add))))
                if isinstance(document, dict) and isinstance(document.get("lessons"), list):
                    document = document["lessons"]
                if not isinstance(document, list):
                    raise ContractError("lessons --add file must contain a JSON list of lessons")
                items.extend(document)
            items.extend(args.text)
            if items:
                added = add_lessons(items, source_run_id=args.source_run_id)
                result = {"added": added, "lessons": load_lessons()["lessons"]}
            else:
                result = load_lessons()
            if args.json or items:
                print(json.dumps(result, ensure_ascii=True, sort_keys=True))
            else:
                for item in result["lessons"]:
                    print(f"{item['id']}\t{item['text']}")
            return 0
        if args.command == "status":
            print_status(args.state_dir, args.json)
            return 0
        if args.command == "resolve-review-block":
            result = resolve_review_block(args.state_dir)
            print(json.dumps(result, ensure_ascii=True, sort_keys=True) if args.json
                  else f"RESOLVED={str(result['resolved']).lower()}\nSTATUS={result['status']}")
            return 0
        if args.command == "doctor":
            result = doctor_report(args.state_dir)
            if args.json:
                print(json.dumps(result, ensure_ascii=False, sort_keys=True))
            else:
                print(f"BUILD_STATUS={result['status']}")
                print(f"PLUGIN_VERSION={result['current_build']['plugin_version']}")
                print(f"LAUNCHER_PATH={result['current_build']['launcher_path']}")
                print(f"TRANSITION={json.dumps(result['transition'], sort_keys=True)}")
                print(f"SPAWNED_ROLES={result['spawned_roles']}")
                print(f"SPAWNED_CHECKS={result['spawned_checks']}")
                print(f"PRODUCT_WRITES={result['product_writes']}")
            return 0 if result["status"] != "mismatch" else 2
        if args.command == "migrate":
            result = migrate_state(args.contract, args.state_dir, args.confirm_contract_sha256)
            print(json.dumps(result, ensure_ascii=True, sort_keys=True) if args.json
                  else f"MIGRATED={str(result['migrated']).lower()}\nSCHEMA_VERSION={result['schema_version']}")
            return 0
        if args.command == "amend-budgets":
            result = amend_budgets(args.contract, args.state_dir, args.confirm_contract_sha256)
            print(json.dumps(result, ensure_ascii=True, sort_keys=True) if args.json
                  else f"AMENDED=true\nIDEMPOTENT={str(result['idempotent']).lower()}\nSTATUS={result['status']}")
            return 0
        if args.command == "retry-controller-decision":
            result = retry_controller_decision(args.state_dir, args.intent_id)
            print(json.dumps(result, ensure_ascii=True, sort_keys=True) if args.json
                  else f"RETRIED={str(result['retried']).lower()}\nIDEMPOTENT={str(result['idempotent']).lower()}")
            return 0
        if args.command == "reconcile":
            result = reconcile_intent(args.state_dir, args.intent_id, args.observation, args.decision)
            print(json.dumps(result, ensure_ascii=True, sort_keys=True) if args.json
                  else f"RECONCILED={result['intent_id']}\nDECISION={result['decision']}\nIDEMPOTENT={result['idempotent']}")
            return 0
        if args.command == "validate":
            try:
                result = validate_dry_run(args.contract, args.state_dir)
            except (DeliveryError, OSError, subprocess.CalledProcessError, subprocess.TimeoutExpired) as exc:
                if args.json:
                    print(json.dumps({"valid": False, "error": str(exc)}, ensure_ascii=True, sort_keys=True))
                    return exc.exit_code if isinstance(exc, DeliveryError) else 3
                raise
            if args.json:
                print(json.dumps(result, ensure_ascii=True, sort_keys=True))
            else:
                print(f"VALID={str(result['valid']).lower()}\nCONTRACT_SHA256={result['contract_sha256']}")
                if result["valid"]:
                    print(f"PLANNED_CALLS={len(result['planned_calls'])}")
                else:
                    print("MIGRATION_REQUIRED=true")
            return 0 if result["valid"] else 2
        if args.command in ("approve-scope", "approve-scope-expansion"):
            scope_file_arg = getattr(args, "delta_file", None) or args.scope_file
            result = scope_action(args.state_dir, scope_file_arg, args.confirm_scope_sha256,
                                  args.dry_run, expansion=(args.command == "approve-scope-expansion"),
                                  request_id=getattr(args, "request_id", None),
                                  confirm_request_sha256=getattr(args, "confirm_request_sha256", None))
            if args.json:
                print(json.dumps(result, ensure_ascii=False, sort_keys=True))
            else:
                print(f"SCOPE_SHA256={result['scope_sha256']}")
                if result.get("request_id"):
                    print(f"REQUEST_ID={result['request_id']}")
                    print(f"REQUEST_SHA256={result['request_sha256']}")
                print(f"APPLIED={str(result['applied']).lower()}")
                print(f"STATUS={result.get('phase') or 'dry-run'}")
            return 0
        if args.command == "record-coverage-notes":
            result = record_coverage_notes(args.state_dir, args.file, args.confirm_notes_sha256, args.dry_run)
            if args.json:
                print(json.dumps(result, ensure_ascii=False, sort_keys=True))
            else:
                print(f"NOTES_SHA256={result['notes_sha256']}")
                print(f"APPLIED={str(result['applied']).lower()}")
            return 0
        if args.command == "refresh-sources":
            result = refresh_sources_action(args.state_dir, args.confirm_refresh_sha256, args.dry_run)
            if args.json:
                print(json.dumps(result, ensure_ascii=False, sort_keys=True))
            else:
                print(f"REFRESH_SHA256={result.get('refresh_sha256')}")
                print(f"APPLIED={str(result['applied']).lower()}")
            return 0
        delivery = make_delivery(args.contract, args.state_dir, args.confirm_contract_sha256)
        code = delivery.run()
    except Interrupted as exc:
        print(f"ERROR {exc}", file=sys.stderr)
        return 130
    except DeliveryError as exc:
        print(f"ERROR {exc}", file=sys.stderr)
        return exc.exit_code
    except (OSError, subprocess.CalledProcessError, subprocess.TimeoutExpired) as exc:
        print(f"ERROR local file or process operation failed: {exc}", file=sys.stderr)
        return 3
    print(f"STATE={delivery.state_path}")
    print_status(delivery.state_dir)
    return code


if __name__ == "__main__":
    sys.exit(main())
