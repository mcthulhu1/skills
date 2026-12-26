"""Shared adapter role, command, home and effort validation helpers."""

import datetime
import decimal
import os
import re
import shlex
import sys
import uuid

_m_adapters_common = sys.modules[__name__]
from sd_engine import errors as _m_errors
from sd_engine import files as _m_files
from sd_engine import runtime as _m_runtime
from sd_engine import operator_profile as sd_operator_profile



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


def valid_id(value, kind):
    if not isinstance(value, str):
        return False
    if kind in ("codex", "pi"):
        try:
            return str(uuid.UUID(value)) == value.lower()
        except (ValueError, AttributeError):
            return False
    return bool(_m_adapters_common.KIMI_ID.fullmatch(value))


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
        raise _m_errors.ContractError("unsupported CLI adapter: role spec must be an object; supported adapters are kimi, codex and pi")
    explicit = spec.get("cli")
    if explicit is not None:
        if explicit not in _m_adapters_common.SUPPORTED_ADAPTERS:
            raise _m_errors.ContractError(f"unsupported CLI adapter {explicit!r}: supported adapters are kimi, codex and pi")
        return explicit
    command = spec.get("command")
    if isinstance(command, list) and command and isinstance(command[0], str):
        inferred = _m_adapters_common._cli_from_executable(os.path.basename(command[0]).lower())
        if inferred is not None:
            return inferred
    if _m_runtime.offline_fake_enabled():
        return "kimi" if _m_adapters_common._role_base_word(role) == "controller" else "codex"
    raise _m_errors.ContractError(
        f"unsupported CLI for role {role!r}: supported adapters are kimi, codex and pi (pi-muse uses the pi adapter); "
        "set cli or use a kimi/codex/pi/pi-muse base command")


def is_pi_muse(spec):
    if not isinstance(spec, dict):
        return False
    command = spec.get("command")
    if not isinstance(command, list) or not command or not isinstance(command[0], str):
        return False
    return os.path.basename(command[0]).lower() == "pi-muse"


def validate_command(command, label, reviewer=False, agent=True, cli=None):
    if not isinstance(command, list) or not command or not all(isinstance(x, str) and x for x in command):
        raise _m_errors.ContractError(f"{label}.command must be a non-empty array of non-empty strings")
    if any(x.startswith("-") for x in command[:1]):
        raise _m_errors.ContractError(f"{label}.command[0] must be an executable, not an option")
    if not agent:
        return
    forbidden = _m_adapters_common.CONTROL_FLAGS | _m_adapters_common.DANGEROUS_FLAGS | {
        "--continue", "-c", "--config", "resume", "fork", "--agent", "--agent-file", "--mcp-config",
    }
    overlap = {argument for argument in command if argument in forbidden or argument.split("=", 1)[0] in forbidden}
    if any(argument in ("workspace-write", "danger-full-access") for argument in command):
        overlap.add("writable-or-full-access-sandbox")
    if overlap:
        raise _m_errors.ContractError(f"{label}.command must not fix launcher/session flags or unsafe flags: {sorted(overlap)}")
    executable = os.path.basename(command[0]).lower()
    if cli is not None:
        if cli not in _m_adapters_common.SUPPORTED_ADAPTERS:
            raise _m_errors.ContractError(f"unsupported CLI adapter {cli!r}: supported adapters are kimi, codex and pi")
        adapter = cli
    else:
        adapter = _m_adapters_common._cli_from_executable(executable)
        if adapter is None:
            if _m_runtime.offline_fake_enabled():
                adapter = "kimi" if _m_adapters_common._role_base_word(label) == "controller" else "codex"
            else:
                raise _m_errors.ContractError(
                    f"{label} is unsupported: supported adapters are kimi, codex and pi "
                    "(pi-muse uses the pi adapter); use a kimi, codex or pi/pi-muse base command")
    known_executable = _m_adapters_common._cli_from_executable(executable) is not None
    if not _m_runtime.offline_fake_enabled() or known_executable:
        if adapter == "kimi":
            if executable != "kimi" or len(command) != 1:
                raise _m_errors.ContractError(f"{label}.command must contain only the base kimi command")
        elif adapter == "codex":
            if executable != "codex" or command[1:] != ["exec"]:
                raise _m_errors.ContractError(f"{label}.command must contain only the base codex exec command")
        elif adapter == "pi":
            if executable not in ("pi", "pi-muse") or len(command) != 1:
                raise _m_errors.ContractError(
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
    return _m_runtime.canonical_action(kind, name, identity)


def role_home(spec, label):
    home = spec.get("home")
    if not isinstance(home, str) or not os.path.isabs(os.path.expanduser(home)):
        raise _m_errors.ContractError(f"{label}.home must be an absolute isolated CLI home path")
    home = os.path.realpath(os.path.abspath(os.path.expanduser(home)))
    spec["home"] = home
    return home


def positive_decimal(value, label):
    if not isinstance(value, str):
        raise _m_errors.ContractError(f"{label} must be a positive finite decimal string")
    try:
        parsed = decimal.Decimal(value)
        if not parsed.is_finite() or parsed <= 0:
            raise ValueError
    except (decimal.InvalidOperation, TypeError, ValueError) as exc:
        raise _m_errors.ContractError(f"{label} must be a positive finite decimal string") from exc
    return parsed


def validate_distinct_homes(homes):
    if len(set(homes)) != len(homes):
        raise _m_errors.ContractError("controller, executor and reviewer CLI homes must be distinct")
    for index, first in enumerate(homes):
        for second in homes[index + 1:]:
            if not os.path.exists(first) or not os.path.exists(second):
                continue
            try:
                identical = os.path.samefile(first, second)
            except OSError as exc:
                raise _m_errors.ContractError("cannot compare isolated CLI home identities") from exc
            if identical:
                raise _m_errors.ContractError("controller, executor and reviewer CLI homes must resolve to distinct directories")


def validate_home_boundaries(homes, repository, state_dir):
    for home in homes:
        if _m_files.same_or_inside(home, repository) or _m_files.same_or_inside(home, state_dir) \
                or _m_files.same_or_inside(repository, home) or _m_files.same_or_inside(state_dir, home):
            raise _m_errors.ContractError("CLI homes must be disjoint from the repository and evidence state")


def recommended_role_home(home_key):
    config_dir = os.path.dirname(sd_operator_profile.profile_path_from_env()[0])
    return os.path.join(config_dir, "homes", home_key)


def _iter_role_home_entries(contract):
    entries = []
    for key, hkey in (("controller", "chief"), ("executor", "executor"),
                      ("discovery", "discovery"), ("architect", "architect")):
        spec = (contract or {}).get(key)
        if isinstance(spec, dict):
            entries.append((key, hkey, spec))
    for rev in (contract or {}).get("reviewers") or []:
        if isinstance(rev, dict) and isinstance(rev.get("id"), str):
            entries.append((f"reviewer {rev['id']}", rev["id"], rev))
    return entries


def _entry_cli(label, spec):
    try:
        return _m_adapters_common.role_cli(spec, label)
    except Exception:
        return spec.get("cli")


def default_cli_home_problems(contract):
    problems = []
    for label, hkey, spec in _m_adapters_common._iter_role_home_entries(contract):
        cli = _m_adapters_common._entry_cli(label, spec)
        if cli not in ("kimi", "codex"):
            continue
        home = spec.get("home")
        if not isinstance(home, str) or not home.strip():
            continue
        expanded = os.path.expanduser(home)
        if not os.path.isabs(expanded):
            continue
        real_home = os.path.realpath(os.path.abspath(expanded))
        default_real = os.path.realpath(os.path.expanduser(f"~/.{'kimi-code' if cli == 'kimi' else 'codex'}"))
        if real_home == default_real:
            rec = _m_adapters_common.recommended_role_home(hkey)
            qrec = shlex.quote(rec)
            login_cmd = (f"KIMI_CODE_HOME={qrec} kimi login" if cli == "kimi"
                         else f"CODEX_HOME={qrec} codex login")
            problems.append(
                f"{label} home {home} is the everyday {cli} default home ({default_real}); refusing to modify it. "
                f"Use a separate home at {rec}: mkdir -p {qrec} && chmod 700 {qrec}, then log in: {login_cmd}, "
                f"and set role home to {rec}")
    return problems


def collect_home_problems(contract, repo_root, state_dir, check_filesystem=True):
    problems = _m_adapters_common.default_cli_home_problems(contract)
    entries = _m_adapters_common._iter_role_home_entries(contract)
    resolved = []
    for label, hkey, spec in entries:
        home = spec.get("home")
        if not isinstance(home, str) or not home.strip():
            continue
        expanded = os.path.expanduser(home)
        if not os.path.isabs(expanded):
            continue
        real_home = os.path.realpath(os.path.abspath(expanded))
        cli = _m_adapters_common._entry_cli(label, spec)
        resolved.append((label, hkey, real_home, home, cli))
        rec = _m_adapters_common.recommended_role_home(hkey)
        qrec = shlex.quote(rec)
        if repo_root and (_m_files.same_or_inside(real_home, repo_root) or _m_files.same_or_inside(repo_root, real_home)
                          or _m_files.same_or_inside(real_home, state_dir) or _m_files.same_or_inside(state_dir, real_home)):
            problems.append(
                f"CLI homes must be disjoint from the repository/workspace and evidence state: "
                f"{label} home {home} overlaps {repo_root} or {state_dir}; "
                f"fix: mkdir -p {qrec} && chmod 700 {qrec} and set home to {rec}")
        if check_filesystem:
            qhome = shlex.quote(real_home)
            if not os.path.isdir(real_home):
                problems.append(
                    f"{label} home directory is missing: {home}; fix: mkdir -p {qhome} && chmod 700 {qhome} "
                    f"(then log in with {cli})")
            else:
                try:
                    mode = os.stat(real_home, follow_symlinks=False).st_mode & 0o777
                except OSError:
                    mode = None
                if mode is not None and mode != 0o700:
                    problems.append(f"{label} home mode is {oct(mode)}, must be 0700: {home}; fix: chmod 700 {qhome}")
                try:
                    contents = os.listdir(real_home)
                except OSError:
                    contents = None
                if contents == []:
                    if cli == "kimi":
                        fix = f"KIMI_CODE_HOME={qhome} kimi login"
                    elif cli == "codex":
                        fix = f"CODEX_HOME={qhome} codex login"
                    else:
                        fix = f"pi --agent-dir {qhome} (complete native login in this home)"
                    problems.append(f"{label} home is empty (not logged in): {home}; fix: {fix}")
    non_pi = [(label, hkey, rh, raw, cli) for label, hkey, rh, raw, cli in resolved if cli != "pi"]
    for i, first in enumerate(non_pi):
        for second in non_pi[i + 1:]:
            same = first[2] == second[2]
            if not same and os.path.exists(first[2]) and os.path.exists(second[2]):
                try:
                    same = os.path.samefile(first[2], second[2])
                except OSError:
                    same = False
            if same:
                rec = _m_adapters_common.recommended_role_home(second[1])
                qrec = shlex.quote(rec)
                problems.append(
                    f"{first[0]} and {second[0]} share a CLI home ({first[3]}); non-Pi homes must be distinct: "
                    f"fix: mkdir -p {qrec} && chmod 700 {qrec} and set {second[0]} home to {rec}")
    return problems


def validate_role(spec, label, reviewer=False):
    _m_adapters_common.validate_command(spec.get("command"), label, reviewer=reviewer, cli=spec.get("cli") if isinstance(spec, dict) else None)
    cli = _m_adapters_common.role_cli(spec, label)
    spec["cli"] = cli
    if not reviewer and "review_mode" in spec:
        raise _m_errors.ContractError(f"{label}.review_mode is supported only for reviewers")
    if label != "controller" and "controller_acceptance_mode" in spec:
        raise _m_errors.ContractError(f"{label}.controller_acceptance_mode is supported only for the controller")
    if label == "controller":
        acceptance_mode = spec.get("controller_acceptance_mode", "resume")
        if acceptance_mode not in ("resume", "fresh"):
            raise _m_errors.ContractError("controller.controller_acceptance_mode must be resume or fresh")
        spec["controller_acceptance_mode"] = acceptance_mode
    if reviewer:
        mode = spec.get("review_mode", "interactive")
        if mode not in ("interactive", "one_shot"):
            raise _m_errors.ContractError(f"{label}.review_mode must be interactive or one_shot")
        if mode == "one_shot" and cli == "kimi":
            raise _m_errors.ContractError(f"{label}.review_mode one_shot is supported for codex and pi adapters only, not kimi")
        spec["review_mode"] = mode
    for key in ("model", "provider"):
        if not isinstance(spec.get(key), str) or not spec[key].strip():
            raise _m_errors.ContractError(f"{label}.{key} must be a non-empty string")
    allowed_efforts = _m_adapters_common.ADAPTER_EFFORTS[cli]
    if spec.get("effort") not in allowed_efforts:
        raise _m_errors.ContractError(f"{label}.effort must be {', '.join(allowed_efforts)} for the {cli} adapter")
    service_group = [key for key in ("service_type", "service_vendor", "service_endpoint") if key in spec]
    service_fields = service_group + (["model_alias"] if "model_alias" in spec else [])
    if service_fields and cli != "kimi":
        raise _m_errors.ContractError(f"{label}: Kimi service identity fields are supported only for the kimi adapter")
    if service_group and (len(service_group) != 3 or "model_alias" not in spec):
        raise _m_errors.ContractError("controller.service_type, service_vendor, service_endpoint and model_alias must be provided together")
    if label == "controller" and cli == "kimi" and not _m_runtime.offline_fake_enabled() and len(service_fields) != 4:
        raise _m_errors.ContractError("real Kimi controller needs service_type, service_vendor, service_endpoint and model_alias; wire provider alone is not vendor evidence")
    for key in service_fields:
        if not isinstance(spec.get(key), str) or not spec[key].strip():
            raise _m_errors.ContractError(f"{label}.{key} must be a non-empty string")
    if "service_endpoint" in spec and not spec["service_endpoint"].startswith("https://"):
        raise _m_errors.ContractError("controller.service_endpoint must use HTTPS")
    if "timeout_seconds" in spec and (type(spec["timeout_seconds"]) is not int or spec["timeout_seconds"] <= 0):
        raise _m_errors.ContractError(f"{label}.timeout_seconds must be positive")
    _m_adapters_common.role_home(spec, label)
    if type(spec.get("estimated_tokens")) is not int or spec["estimated_tokens"] <= 0:
        raise _m_errors.ContractError(f"{label}.estimated_tokens must be a positive integer")
    if "estimated_cost_usd" in spec:
        _m_adapters_common.positive_decimal(spec["estimated_cost_usd"], f"{label}.estimated_cost_usd")
    if spec.get("external_call", True) is not True:
        raise _m_errors.ContractError(f"{label}.external_call must be true; use exact authorization even for a local CLI double")


def validate_provider_access(spec, label):
    access_mode = spec.get("access_mode")
    attestation = spec.get("provider_spend_limit")
    if access_mode is None:
        if attestation is None:
            raise _m_errors.ContractError(
                f"{label}.access_mode must explicitly be subscription or metered_api; "
                "legacy metered_api contracts require provider_spend_limit")
        access_mode = "metered_api"
    if access_mode not in ("subscription", "metered_api"):
        raise _m_errors.ContractError(f"{label}.access_mode must be subscription or metered_api")
    spec["access_mode"] = access_mode
    if access_mode == "subscription":
        if attestation is not None:
            raise _m_errors.ContractError(f"{label}.provider_spend_limit is not applicable to subscription access")
        return
    if attestation is None:
        return
    service_vendor = spec.get("service_vendor", spec["provider"])
    if not isinstance(attestation, dict) or attestation.get("provider") != service_vendor \
            or not isinstance(attestation.get("confirmed_at"), str) \
            or not isinstance(attestation.get("currency"), str):
        raise _m_errors.ContractError(f"{label} has an invalid non-secret provider_spend_limit attestation")
    _m_adapters_common.positive_decimal(attestation.get("cap"), f"{label} provider_spend_limit.cap")



PROVIDER_LOGIN_CODES = {
    "unauthorized", "unauthorized_error", "auth_error", "authentication_error", "authentication_failed",
    "invalid_api_key", "invalid_token", "login_required", "provider_auth_error", "gateway_login_required",
    "refresh_token_failed", "gateway_login",
}

PROVIDER_QUOTA_CODES = {
    "usage_limit_reached", "usage_limit_exceeded", "usage_limit_exceeded_error", "quota_exceeded",
    "quota_exhausted", "insufficient_quota", "exceeded_current_quota_error", "api_spend_limit_exceeded",
    "gateway_spend_limit_exceeded", "api_key_spend_limit_exceeded", "project_spend_limit_exceeded",
    "organization_spend_limit_exceeded", "workspace_owner_usage_limit_reached",
    "workspace_member_usage_limit_reached", "spend_limit_reached",
}

PROVIDER_RATE_CODES = {
    "rate_limit_exceeded", "rate_limit", "rate_limit_error", "rate_limit_reached_error",
    "rate_limit_reached", "http_429", "too_many_requests", "provider_rate_limit", "throttling",
    "throttling_error",
}

PROVIDER_OUTAGE_CODES = {
    "server_overloaded", "overloaded_error", "engine_overloaded_error", "provider_overloaded",
    "overloaded", "provider_connection_error", "connection_error", "connection_failed", "network_error",
    "http_connection_failed", "response_stream_connection_failed", "response_stream_failed",
    "response_stream_disconnected", "internal_server_error", "server_error", "provider_error",
    "http_5xx", "http_500", "http_502", "http_503", "http_504", "http_529", "provider_overloaded_error",
    "flex_unavailable", "policy_capacity_unavailable",
}

PROVIDER_NAMES = {
    "APIProviderQuotaExhaustedError": "quota",
    "APIProviderRateLimitError": "rate_limit",
    "APIProviderOverloadedError": "outage",
    "APIConnectionError": "outage",
    "APITimeoutError": "outage",
}


def provider_snake_code(value):
    text = re.sub(r"(?<!^)(?=[A-Z])", "_", str(value)).lower()
    return re.sub(r"[.\-\s]+", "_", text).strip("_")


def provider_epoch_seconds(value):
    if isinstance(value, bool):
        return None
    if isinstance(value, (int, float)):
        return float(value) / 1000.0 if value > 1e11 else float(value)
    if isinstance(value, str) and value.strip():
        text = value.strip()
        try:
            num = float(text)
            return num / 1000.0 if num > 1e11 else num
        except ValueError:
            pass
        try:
            return datetime.datetime.fromisoformat(text.replace("Z", "+00:00")).timestamp()
        except ValueError:
            return None
    return None


def _provider_number(value):
    if isinstance(value, bool):
        return None
    if isinstance(value, (int, float)):
        return float(value)
    if isinstance(value, str):
        try:
            return float(value.strip())
        except ValueError:
            return None
    return None


def provider_wait_fields(obj):
    if not isinstance(obj, dict):
        return {"retry_after_ms": None, "reset_at": None}
    details = obj.get("details") if isinstance(obj.get("details"), dict) else {}
    merged = dict(details)
    merged.update({k: v for k, v in obj.items() if v is not None})
    retry_ms = None
    for key in ("retry_after_ms", "retryAfterMs", "delay_ms"):
        num = _provider_number(merged.get(key))
        if num is not None and num >= 0:
            retry_ms = num
            break
    if retry_ms is None:
        for key in ("retry_after_seconds", "retry_after", "retryAfter"):
            num = _provider_number(merged.get(key))
            if num is not None and num >= 0:
                retry_ms = num * 1000.0
                break
    if retry_ms is None:
        for holder in (merged.get("headers"), details.get("headers")):
            if isinstance(holder, dict):
                low = {str(k).lower(): v for k, v in holder.items()}
                num = _provider_number(low.get("retry-after"))
                if num is not None and num >= 0:
                    retry_ms = num * 1000.0
                    break
    reset_at = None
    for key in ("resets_at", "reset_at", "resetAt", "resetsAt"):
        reset_at = provider_epoch_seconds(merged.get(key))
        if reset_at is not None:
            break
    return {"retry_after_ms": retry_ms, "reset_at": reset_at}


_PROVIDER_TEXT_NONTEMP_RE = re.compile(
    r"regionerror|certificate|self[ -]signed|unable to verify.*certificate", re.I)
_PROVIDER_TEXT_LOGIN_RE = re.compile(
    r"\b401\b|unauthorized|invalid[ _]api[ _]key|invalid[ _]token|token expired|authentication failed|login required", re.I)
_PROVIDER_TEXT_QUOTA_RE = re.compile(
    r"insufficient_quota|quota exhausted|quota_exceeded|quota exceeded|usage limit|spend limit|"
    r"exceeded_current_quota|out of budget|gousagelimiterror", re.I)
_PROVIDER_TEXT_RATE_RE = re.compile(r"rate[ _-]?limit|too many requests|\b429\b|throttling", re.I)
_PROVIDER_TEXT_OUTAGE_RE = re.compile(
    r"overloaded|server_busy|high demand|\b(?:500|502|503|504|520|524|525|529)\b|service.{0,20}unavailable|"
    r"connection(?:\s*[_.-]\s*|\s+)(?:error|refused|reset|lost|closed|failed)|provider\.connection|"
    r"network(?:\s|_|-)?error|timed?\s*out|timeout|"
    r"\b(?:ECONNRESET|ECONNABORTED|ECONNREFUSED|ETIMEDOUT|EPIPE|ENOTFOUND|EAI_AGAIN)\b|"
    r"fetch failed|getaddrinfo|socket hang up|stream (?:ended|interrupted|disconnected)|ended without", re.I)


def provider_error_text_kind(text):
    if not isinstance(text, str) or not text:
        return None
    if _PROVIDER_TEXT_NONTEMP_RE.search(text):
        return None
    if _PROVIDER_TEXT_LOGIN_RE.search(text):
        return "login"
    if _PROVIDER_TEXT_QUOTA_RE.search(text):
        return "quota"
    if _PROVIDER_TEXT_RATE_RE.search(text):
        return "rate_limit"
    if _PROVIDER_TEXT_OUTAGE_RE.search(text):
        return "outage"
    return None


def classify_provider_error_fields(code=None, status=None, kind_hint=None, name=None):
    if isinstance(name, str) and name in PROVIDER_NAMES:
        return PROVIDER_NAMES[name]
    hint = str(kind_hint).lower() if isinstance(kind_hint, str) else None
    status_num = _provider_number(status)
    status_int = int(status_num) if status_num is not None else None
    code_norm = provider_snake_code(code) if code is not None and str(code).strip() else ""
    if name == "OAuthConnectionError" and code_norm in ("", "internal", "provider_connection_error") \
            and status_int != 401:
        return "outage"

    if hint in ("auth", "login") or status_int == 401 or code_norm in PROVIDER_LOGIN_CODES:
        return "login"
    if "unauthorized" in code_norm or code_norm in ("invalid_grant", "token_expired"):
        return "login"
    if hint in ("quota_exhausted", "quota") or code_norm in PROVIDER_QUOTA_CODES \
            or "quota" in code_norm or "usage_limit" in code_norm or "spend_limit" in code_norm:
        return "quota"
    if hint == "rate_limit" or status_int == 429 or code_norm in PROVIDER_RATE_CODES or "rate_limit" in code_norm:
        return "rate_limit"
    if hint in ("overloaded", "connection", "timeout", "network") or status_int in (500, 502, 503, 504, 529) \
            or code_norm in PROVIDER_OUTAGE_CODES or "overload" in code_norm \
            or code_norm.startswith("http_5"):
        return "outage"
    return None


def make_provider_error(kind, code=None, status=None, message=None, wait_fields=None):
    info = {"kind": kind, "code": str(code) if code is not None else None,
            "status": int(status) if _provider_number(status) is not None else None}
    wait = wait_fields or {}
    info["retry_after_ms"] = wait.get("retry_after_ms")
    info["reset_at"] = wait.get("reset_at")
    if isinstance(message, str) and message:
        info["message"] = message[:300]
    return info
