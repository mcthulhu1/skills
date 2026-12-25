"""CLI version validation, role identity verification and legacy usage recovery."""

import os
import re

from sd_engine.adapters import codex as _m_adapters_codex
from sd_engine.adapters import common as _m_adapters_common
from sd_engine.adapters import kimi as _m_adapters_kimi
from sd_engine.adapters import pi as _m_adapters_pi
from sd_engine import errors as _m_errors
from sd_engine import files as _m_files
from sd_engine import process as _m_process
from sd_engine import runtime as _m_runtime
from sd_engine import usage as _m_usage



def verify_role_identity(spec, session_id, cwd, session_dir=None):
    cli = _m_adapters_common.role_cli(spec)
    if cli == "kimi":
        identity, _usage = _m_adapters_kimi.verify_kimi_session(session_id, spec)
        identity = dict(identity)
        identity.setdefault("thread_id", session_id)
        identity["adapter"] = "kimi"
        return identity
    if cli == "pi":
        return _m_adapters_pi.verify_pi_session(session_id, spec, session_dir, cwd)
    identity = dict(_m_adapters_codex.verify_codex_rollout(session_id, spec, cwd))
    if identity.get("status") == "verified":
        identity["adapter"] = "codex"
    return identity


def recover_legacy_usage(kind, directory, process, spec):
    if isinstance(process.get("usage"), dict):
        return process["usage"]
    stdout_name = {"controller": "stdout.jsonl", "executor": "stdout.json", "reviewer": "stdout.log",
                   "check": "stdout.log"}[kind]
    path = os.path.join(directory, stdout_name)
    if not isinstance(process.get("stdout_sha256"), str) or _m_files.optional_sha256_file(path) != process["stdout_sha256"]:
        raise _m_errors.DeliveryError(f"legacy {kind} stdout is missing or differs from its process hash")
    with open(path, "rb") as stream:
        stdout = stream.read()
    cli = _m_adapters_common.role_cli(spec, kind) if isinstance(spec, dict) else ("kimi" if kind == "controller" else "codex")
    if kind == "controller":
        if cli == "pi":
            _session_id, _final_text, usage, _meta = _m_adapters_pi.parse_pi_bytes(stdout)
            return usage
        if cli == "codex":
            message = b""
            message_path = os.path.join(directory, "last-message.txt")
            if os.path.isfile(message_path):
                with open(message_path, "rb") as stream:
                    message = stream.read()
            _thread_id, response = _m_adapters_codex.parse_codex_bytes(stdout, message)
            return response.get("usage") if response["completed"] else None
        session_id, _ = _m_adapters_kimi.parse_kimi_bytes(stdout)
        _, _, usage = _m_adapters_kimi.kimi_session_evidence(session_id, spec)
        return usage
    if kind in ("executor", "reviewer"):
        if cli == "kimi":
            session_id, _text = _m_adapters_kimi.parse_kimi_stream(stdout, expect_json=False)
            _, _, usage = _m_adapters_kimi.kimi_session_evidence(session_id, spec)
            return usage
        if cli == "pi":
            _session_id, _final_text, usage, _meta = _m_adapters_pi.parse_pi_bytes(stdout)
            return usage
        _, response = _m_adapters_codex.parse_codex_bytes(stdout, b"")
        return response.get("usage") if response["completed"] else None
    return _m_usage.external_check_usage(path)


def validate_cli(spec, kind):
    path = _m_process.executable_path(spec["command"])
    if path is None:
        raise _m_errors.ContractError(f"required {kind} executable is unavailable: {spec['command'][0]}")
    if _m_runtime.offline_fake_enabled():
        if len(spec["command"]) < 2 or not os.path.isfile(spec["command"][1]):
            raise _m_errors.ContractError(f"offline fake {kind} launcher is unavailable")
        return {"path": path, "version": "offline-fake", "capabilities": ["fixture"]}
    cli = _m_adapters_common.role_cli(spec, kind)
    completed = _m_process.local_process([path, "--version"], timeout=60)
    version = completed.stdout.decode("utf-8", "replace").strip()
    if cli == "kimi":
        help_command = [path, "--help"]
        help_text = _m_process.local_process(help_command, timeout=60).stdout.decode("utf-8", "replace")
        required = ["--prompt", "--session", "--agent-file", "stream-json"]
        missing = [capability for capability in required if capability not in help_text]
        if missing:
            raise _m_errors.ContractError(f"{kind} CLI lacks required capabilities: {', '.join(missing)}")
    elif cli == "pi":
        help_command = [path, "--help"]
        help_text = _m_process.local_process(help_command, timeout=60).stdout.decode("utf-8", "replace")
        required = ["--mode", "--print", "--model", "--thinking", "--session-dir", "--session-id", "--tools"]
        missing = [capability for capability in required if capability not in help_text]
        if missing:
            raise _m_errors.ContractError(f"{kind} CLI lacks required capabilities: {', '.join(missing)}")
    else:
        help_command = [path, "exec", "--help"]
        help_text = _m_process.local_process(help_command, timeout=60).stdout.decode("utf-8", "replace")
        required = [
            "--sandbox", "read-only", "workspace-write", "--ignore-user-config", "--ignore-rules", "--json",
            "--output-last-message",
        ]
        missing = [capability for capability in required if capability not in help_text]
        if missing:
            raise _m_errors.ContractError(f"{kind} CLI lacks required capabilities: {', '.join(missing)}")
        resume_help = _m_process.local_process([path, "exec", "resume", "--help"], timeout=60).stdout.decode("utf-8", "replace")
        resume_required = ["--model", "--strict-config", "--ignore-user-config", "--ignore-rules",
                           "--json", "--output-last-message"]
        missing = [capability for capability in resume_required if capability not in resume_help]
        if missing:
            raise _m_errors.ContractError(f"{kind} CLI resume lacks required capabilities: {', '.join(missing)}")
        required += ["resume:" + capability for capability in resume_required]
    if cli == "codex" and kind == "reviewer" and spec.get("review_mode") == "one_shot":
        missing = [capability for capability in ("--disable", "--output-schema") if capability not in help_text]
        if missing:
            raise _m_errors.ContractError(f"one-shot reviewer CLI lacks required capabilities: {', '.join(missing)}")
        features = _m_process.local_process([path, "features", "list"], timeout=60).stdout.decode("utf-8", "replace")
        if not re.search(r"(?m)^shell_tool\s+\S+\s+true\s*$", features):
            raise _m_errors.ContractError("one-shot reviewer requires stable enabled shell_tool that can be disabled")
        required += ["--disable", "--output-schema", "feature:shell_tool"]
    home = spec["home"]
    if not os.path.isdir(home) or os.path.islink(home) or os.stat(home).st_mode & 0o077 or not os.listdir(home):
        raise _m_errors.ContractError(f"{kind} home must be a nonempty owner-only isolated directory")
    if cli == "kimi" and spec.get("service_type") is not None:
        _m_adapters_kimi.verify_kimi_service(spec)
    return {"path": path, "version": version, "capabilities": required}
