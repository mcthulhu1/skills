"""Shared preparation, subprocess runner and turn lifecycle for read-only roles."""

import copy
import hashlib
import os
import uuid

from sd_engine.adapters import codex as _m_adapters_codex
from sd_engine.adapters import common as _m_adapters_common
from sd_engine.adapters import identity as _m_adapters_identity
from sd_engine.adapters import kimi as _m_adapters_kimi
from sd_engine.adapters import pi as _m_adapters_pi
from sd_engine import errors as _m_errors
from sd_engine import files as _m_files
from sd_engine import process as _m_process
from sd_engine import runtime as _m_runtime
from sd_engine import secret_guard as _m_secret_guard


def _agent_profile_text(name, description):
    return ("---\nname: " + name + "\n"
            "description: " + description + "\ntools:\n  - Read\n  - Grep\n  - Glob\n"
            "disallowedTools:\n  - Shell\n  - Bash\n  - Write\n  - Edit\n  - MultiEdit\n  - Agent\n"
            "  - MCP\n  - WebSearch\n  - FetchURL\n---\nRead only and return the requested JSON.\n")


def build_read_only_command(spec, cli, directory, state_dir, workspace_root, prompt, prompt_path,
                            prompt_label, prev_session, agent_profile, pi_session_dir):
    command = list(spec["command"])
    stdin_text = None
    aux_path = None
    if cli == "kimi":
        _m_adapters_kimi.ensure_kimi_thinking_effort(spec["home"], spec["effort"])
        if prev_session:
            command += ["-S", prev_session]
        else:
            profile_path = os.path.join(state_dir, agent_profile[0])
            _m_files.secure_write(profile_path, _agent_profile_text(agent_profile[1], agent_profile[2]))
            command += ["--agent-file", profile_path]
        command += ["-p", _m_runtime.prompt_argument(prompt, prompt_path, prompt_label),
                    "--output-format", "stream-json", "--add-dir", state_dir,
                    "--model", spec.get("model_alias") or spec["model"]]
    elif cli == "pi":
        os.makedirs(pi_session_dir, mode=0o700, exist_ok=True)
        pi_sid = prev_session or str(uuid.uuid4())
        command += _m_adapters_pi._pi_common_flags(spec) + [
            "--tools", "read,grep,find,ls", "--no-mcp", "--session-dir", pi_session_dir,
            "--session-id", pi_sid, "--", _m_runtime.prompt_argument(prompt, prompt_path, prompt_label)]
    else:
        aux_path = os.path.join(directory, "last-message.fifo")
        stdin_text = prompt
        if prev_session:
            command += ["resume", prev_session]
        command += ["--model", spec["model"], "-c", f'model_reasoning_effort="{spec["effort"]}"',
                    "-c", f'model_provider="{spec["provider"]}"',
                    "-c", 'cli_auth_credentials_store="auto"',
                    "-c", 'sandbox_workspace_write.network_access=false', "--ignore-user-config", "--ignore-rules",
                    "--strict-config"]
        if prev_session:
            command += ["-c", 'sandbox_mode="read-only"']
        else:
            command += ["--sandbox", "read-only", "-C", workspace_root, "--color", "never"]
        command += ["--json", "--output-last-message", aux_path, "-"]
    return command, stdin_text, aux_path


def prepare_read_only_call(spec, cli, directory, rel_dir, state_dir, workspace_root, prompt, prompt_label,
                           prev_session, agent_profile, pi_session_dir, timeout_default, remaining_seconds,
                           compute_timeout_now):
    os.makedirs(directory, mode=0o700, exist_ok=True)
    prompt_path = os.path.join(directory, "prompt.txt")
    _m_files.secure_write(prompt_path, prompt)
    active_pi_dir = pi_session_dir if cli == "pi" else None
    command, stdin_text, aux_path = build_read_only_command(
        spec, cli, directory, state_dir, workspace_root, prompt, prompt_path, prompt_label,
        prev_session, agent_profile, active_pi_dir)
    plan = {"directory": directory, "rel_dir": rel_dir, "argv": command,
            "stdin_text": stdin_text, "aux_path": aux_path, "pi_session_dir": active_pi_dir, "cli": cli,
            "prompt_sha256": hashlib.sha256(prompt.encode("utf-8")).hexdigest(),
            "prev_session": prev_session}
    if compute_timeout_now:
        plan["timeout"] = min(spec.get("timeout_seconds", timeout_default), remaining_seconds())
    return plan


def run_read_only_role(plan, spec, cwd, state_dir, lock_fd, on_start, stdout_name, compute_hashes,
                       codex_message_mode, result_box=None, active_processes=None, owner=None, intent=None,
                       abort_event=None):
    directory = plan["directory"]
    extra_kw = {"active_processes": active_processes} if active_processes is not None else {}

    def do_run():
        return _m_process.run_process(plan["argv"], cwd, os.path.join(directory, stdout_name),
                             os.path.join(directory, "stderr.log"), plan["timeout"],
                             stdin_text=plan["stdin_text"], lock_fd=lock_fd, aux_path=plan["aux_path"],
                             on_start=on_start, start_marker=os.path.join(directory, "started"),
                             home=None if plan["cli"] == "pi" else spec["home"], **extra_kw)

    if owner is not None:
        result = owner._run_model_process(
            plan["cli"], spec, os.path.join(directory, stdout_name),
            os.path.join(directory, "stderr.log"), do_run, intent=intent, abort_event=abort_event)
    else:
        result = do_run()
    result.update({"argv": plan["argv"], "cwd": cwd,
                   "stdout": _m_files.relative_path(directory, state_dir) + "/" + stdout_name,
                   "stderr": _m_files.relative_path(directory, state_dir) + "/stderr.log"})
    if result_box is not None:
        result_box.append(result)
    if plan["cli"] == "codex" and codex_message_mode != "none":
        message = _m_secret_guard.redact_malformed_text(
            result.pop("aux_output", b"").decode("utf-8", errors="replace"))
        last_path = os.path.join(directory, "last-message.txt")
        _m_files.secure_write(last_path, message)
        if codex_message_mode == "fields":
            result["last_message"] = _m_files.relative_path(last_path, state_dir)
            result["last_message_sha256"] = hashlib.sha256(message.encode("utf-8")).hexdigest()
    if compute_hashes:
        result["stdout_sha256"] = _m_files.sha256_file(os.path.join(directory, stdout_name))
        result["stderr_sha256"] = _m_files.sha256_file(os.path.join(directory, "stderr.log"))
    return result


def parse_read_only_stream(role_style, cli, spec, cwd, directory, result, pi_session_dir, stdout_name,
                           progress):
    with open(os.path.join(directory, stdout_name), "rb") as stream:
        stdout_bytes = stream.read()
    progress["raw_text"] = ""
    session_id = None
    raw_text = ""
    identity = None
    usage = None
    failure = None
    if cli == "kimi":
        session_id, raw_text = _m_adapters_kimi.parse_kimi_stream(stdout_bytes, expect_json=False)
        progress["raw_text"] = raw_text
        identity, usage = _m_adapters_kimi.verify_kimi_session(session_id, spec)
        if role_style in ("architect", "single_architect"):
            if identity.get("status") != "verified":
                raise _m_errors.DeliveryError("architect session identity not verified")
            result["usage"] = usage
            result["architect_session_id"] = session_id
            if role_style == "single_architect":
                result["architect_identity"] = identity
            result["delegation_metrics"] = {"model_calls": 1, "tool_calls": 0,
                                             "duration_seconds": result.get("duration_seconds"),
                                             "reconciliation": "unavailable"}
        elif role_style == "lane":
            result["usage"] = usage
            result["delegation_metrics"] = {"model_calls": None, "tool_calls": None,
                                             "duration_seconds": result.get("duration_seconds"),
                                             "reconciliation": "unavailable"}
        elif identity.get("status") != "verified":
            failure = "chief session identity not verified"
    elif cli == "pi":
        session_id, raw_text, usage, meta = _m_adapters_pi.parse_pi_bytes(stdout_bytes)
        progress["raw_text"] = raw_text
        identity = _m_adapters_pi.verify_pi_session(session_id, spec, pi_session_dir, cwd)
        if role_style == "lane":
            result["usage"] = usage
            result["delegation_metrics"] = {"model_calls": None, "tool_calls": None,
                                             "duration_seconds": result.get("duration_seconds"),
                                             "reconciliation": "unavailable"}
            if not meta["completed"] or meta["is_error"]:
                failure = "Pi analyst lane stream did not settle cleanly"
        elif not meta["completed"] or meta["is_error"]:
            failure = "Pi chief stream did not settle cleanly"
    else:
        with open(os.path.join(directory, "last-message.txt"), "rb") as stream:
            msg_bytes = stream.read()
        session_id, response = _m_adapters_codex.parse_codex_bytes(stdout_bytes, msg_bytes)
        raw_text = response["result"]
        progress["raw_text"] = raw_text
        if role_style == "lane":
            result["usage"] = response.get("usage")
            identity = _m_adapters_identity.verify_role_identity(spec, session_id, cwd)
            result["delegation_metrics"] = _m_adapters_codex.codex_delegation_metrics(
                identity.get("path"), os.path.join(directory, "stdout.json"),
                result.get("usage"), result.get("duration_seconds"))
            if not response["completed"] or response["is_error"]:
                failure = "Codex analyst lane stream did not complete cleanly"
        else:
            identity = _m_adapters_identity.verify_role_identity(spec, session_id, cwd)
            usage = response.get("usage")
            if not response["completed"] or response["is_error"]:
                failure = "Codex chief stream did not complete cleanly"
    if role_style == "chief":
        if not isinstance(identity, dict) or identity.get("status") != "verified":
            failure = failure or f"{cli} chief session identity not verified"
        result["usage"] = usage
        result["chief_session_id"] = session_id
        result["delegation_metrics"] = {"model_calls": None, "tool_calls": None,
                                         "duration_seconds": result.get("duration_seconds"),
                                         "reconciliation": "unavailable"}
    if role_style == "lane":
        if not isinstance(identity, dict) or identity.get("status") != "verified":
            failure = failure or f"{cli} analyst lane session identity not verified"
        result["discovery_text"] = _m_secret_guard.redact_text(raw_text)
        if session_id:
            result["discovery_session_id"] = session_id
    return session_id, raw_text, identity, failure


def _parse_role_json_candidate(raw_text, json_label, error_label):
    try:
        candidate = _m_runtime.parse_json_document(raw_text, json_label)
    except _m_errors.DeliveryError as exc:
        return None, f"{error_label} is not valid JSON: {exc}"
    if not isinstance(candidate, dict):
        return None, f"{error_label} must be a JSON object"
    return candidate, None


def _guard_and_end_read_only(owner, before, actor):
    guard_error = None
    try:
        owner.guard_unchanged(before, actor)
    except (_m_errors.DeliveryError, _m_errors.ScopeOwnerStop) as exc:
        guard_error = exc
    finally:
        owner.end_read_only()
    return guard_error


def _record_role_result(owner, directory, intent, result, result_box, plan, stdout_name, cwd):
    if result is None:
        result = result_box[0] if result_box else {"exit_code": 1, "duration_seconds": 0}
    result.pop("aux_output", None)
    rel_dir = _m_files.relative_path(directory, owner.state_dir)
    result.setdefault("argv", list(plan["argv"]))
    result.setdefault("cwd", cwd)
    result.setdefault("stdout", rel_dir + "/" + stdout_name)
    result.setdefault("stderr", rel_dir + "/stderr.log")
    if not isinstance(result.get("stdout_sha256"), str):
        result["stdout_sha256"] = _m_files.optional_sha256_file(os.path.join(directory, stdout_name))
    if not isinstance(result.get("stderr_sha256"), str):
        result["stderr_sha256"] = _m_files.optional_sha256_file(os.path.join(directory, "stderr.log"))
    reserved = copy.deepcopy(intent.get("reserved") or {})
    _m_files.atomic_json(os.path.join(directory, "process.json"), result)
    owner.complete_intent(intent, result, save=False)
    if intent.get("paid") and not isinstance(result.get("usage"), dict):
        intent["reserved"] = reserved
        intent["usage_kept_reserved"] = True
        intent["actual"] = dict(intent["actual"], availability="unknown")
    owner.save()
    return result


def _binding_kind_matches(item, role_style, binding_kind=None):
    bkind = (item.get("binding") or {}).get("kind")
    if binding_kind == "architect_dispute":
        return bkind == "architect_dispute"
    if role_style == "architect":
        return bkind != "architect_dispute"
    if role_style == "chief":
        return bkind == "phase0_chief"
    return True


def _open_role_intents(owner, intent_kind, role_style, binding_kind=None):
    owner.sync_intents()
    return [i for i in owner.state.get("intents", [])
            if i.get("kind") == intent_kind
            and i.get("status") in ("intended", "started", "reconciliation_required")
            and _binding_kind_matches(i, role_style, binding_kind)
            and not owner.retry_allowed(i["directory"])
            and not os.path.isfile(os.path.join(owner.state_dir, i["directory"], "process.json"))]


def _recover_saved_role_result(owner, old_intent, *, spec, cli, cwd, stdout_name, pi_session_dir,
                               session_key, role_style, json_label, json_error_prefix, prompt_sha256):
    if (old_intent.get("binding") or {}).get("prompt_sha256") != prompt_sha256:
        return None
    old_dir = os.path.join(owner.state_dir, old_intent["directory"])
    stdout_path = os.path.join(old_dir, stdout_name)
    if not os.path.isfile(stdout_path) or os.path.getsize(stdout_path) == 0:
        return None
    if _m_files.optional_sha256_file(os.path.join(old_dir, "stderr.log")) is None:
        return None
    result = {"exit_code": 0, "timed_out": False, "duration_seconds": 0, "argv": old_intent["argv"]}
    try:
        session_id, raw_text, identity, failure = parse_read_only_stream(
            role_style, cli, spec, cwd, old_dir, result, pi_session_dir if cli == "pi" else None,
            stdout_name, {})
    except Exception:
        return None
    if failure is not None or session_id is None or not isinstance(identity, dict) \
            or identity.get("status") != "verified":
        return None
    cand, err = _parse_role_json_candidate(raw_text, json_label, json_error_prefix)
    if err is not None:
        return None
    _record_role_result(owner, old_dir, old_intent, result, [], {"argv": old_intent["argv"]}, stdout_name, cwd)
    owner._last_read_only_intent_id = old_intent["intent_id"]
    owner.state[session_key] = session_id
    owner.event("read_only_saved_response_recovered", intent_id=old_intent["intent_id"], role=role_style)
    owner.save()
    return cand, None


def _is_runner_exit(exc):
    return isinstance(exc, (_m_errors.Interrupted, KeyboardInterrupt, _m_errors.BudgetExhausted,
                            _m_errors.ScopeOwnerStop)) \
        or (isinstance(exc, _m_errors.DeliveryError) and str(exc) == "wall-clock budget exhausted")


def _superseded_without_repeat(intents, predicate):
    children = {i.get("automatic_repeat", {}).get("of_intent_id")
                for i in intents if isinstance(i.get("automatic_repeat"), dict)}
    candidates = [i for i in intents if i.get("status") == "superseded"
                  and not i.get("automatic_repeat") and i["intent_id"] not in children and predicate(i)]
    return max(candidates, key=lambda i: i["intent_id"]) if candidates else None


def _recover_completed_role_result(owner, prompt_sha256, binding_kind=None, **role_args):
    role_style = role_args["role_style"]
    candidates = []
    for item in owner.state.get("intents", []):
        binding = item.get("binding") or {}
        done_status = item.get("status") == "completed" or (
            item.get("status") == "reconciled"
            and (item.get("reconciliation") or {}).get("decision") == "accept_result")
        if item.get("kind") != role_args["intent_kind"] or not done_status \
                or item.get("protocol_rejected") or item.get("phase_consumed"):
            continue
        if binding.get("prompt_sha256") != prompt_sha256 \
                or not _binding_kind_matches(item, role_style, binding_kind):
            continue
        candidates.append(item)
    if not candidates:
        return None
    if binding_kind != "architect_dispute":
        if role_style == "single_architect" and owner.state.get("matrix_gate_done"):
            return None
        if role_style == "architect" and owner.state.get("phase0_step") not in ("architect_t1", "architect_t2"):
            return None
        if role_style == "chief" and (owner.state.get("chief_acceptance")
                                     or owner.state.get("phase0_step") not in ("chief", "owner_return_chief")):
            return None
    old = max(candidates, key=lambda i: i["intent_id"])
    old_dir = os.path.join(owner.state_dir, old["directory"])
    process_path = os.path.join(old_dir, "process.json")
    if not os.path.isfile(process_path):
        return None
    process = _m_files.load_json(process_path)
    if process.get("exit_code") != 0 or process.get("timed_out"):
        return None
    for name, key in ((role_args["stdout_name"], "stdout_sha256"), ("stderr.log", "stderr_sha256")):
        expected = process.get(key)
        if not isinstance(expected, str) or _m_files.optional_sha256_file(os.path.join(old_dir, name)) != expected:
            return None
    try:
        session_id, raw_text, identity, failure = parse_read_only_stream(
            role_style, role_args["cli"], role_args["spec"], role_args["cwd"], old_dir,
            copy.deepcopy(process), role_args["pi_session_dir"] if role_args["cli"] == "pi" else None,
            role_args["stdout_name"], {})
    except Exception:
        return None
    if failure is not None or session_id is None or not isinstance(identity, dict) \
            or identity.get("status") != "verified":
        return None
    cand, err = _parse_role_json_candidate(raw_text, role_args["json_label"], role_args["json_error_prefix"])
    if err is not None:
        return None
    owner.state[role_args["session_key"]] = session_id
    owner._last_read_only_intent_id = old["intent_id"]
    owner.event("read_only_completed_response_reused", intent_id=old["intent_id"], role=role_style)
    owner.save()
    return cand, None


def _recover_interrupted_role_turn(owner, prompt_sha256, binding_kind=None, **role_args):
    if owner.state.get("read_only_turn") is not None:
        owner.verify_interrupted_read_only()
    open_intents = _open_role_intents(owner, role_args["intent_kind"], role_args["role_style"], binding_kind)
    if not open_intents:
        recovered = _recover_completed_role_result(owner, prompt_sha256, binding_kind=binding_kind, **role_args)
        if recovered is not None:
            return None, recovered
        def same_prompt(item):
            binding = item.get("binding") or {}
            return item.get("kind") == role_args["intent_kind"] \
                and binding.get("prompt_sha256") == prompt_sha256 \
                and _binding_kind_matches(item, role_args["role_style"], binding_kind)
        gap_old = _superseded_without_repeat(owner.state.get("intents", []), same_prompt)
        return (None, None) if gap_old is None else (gap_old["intent_id"], None)
    old = open_intents[0]
    if old.get("automatic_repeat"):
        owner.stop_for_interrupted_read_only()
    recovered = _recover_saved_role_result(
        owner, old, spec=role_args["spec"], cli=role_args["cli"], cwd=role_args["cwd"],
        stdout_name=role_args["stdout_name"], pi_session_dir=role_args["pi_session_dir"],
        session_key=role_args["session_key"], role_style=role_args["role_style"],
        json_label=role_args["json_label"], json_error_prefix=role_args["json_error_prefix"],
        prompt_sha256=prompt_sha256)
    if recovered is not None:
        return None, recovered
    owner.supersede_interrupted_intent(old, "interrupted_" + role_args["role_style"])
    return old["intent_id"], None


def _run_ws_read_only_turn(owner, plan, intent, spec, before, actor, role_style, session_key,
                           timeout_default, stdout_name, codex_message_mode, json_label,
                           json_error_prefix):
    directory = plan["directory"]
    cwd = owner.workspace_root
    failure = None
    session_id = None
    raw_text = ""
    identity = None
    result = None
    result_box = []
    skip_guard = False
    try:
        plan["timeout"] = min(spec.get("timeout_seconds", timeout_default), owner.remaining_seconds())
        lock_fd = owner.repository_lock.stream.fileno() if owner.repository_lock is not None else None
        result = run_read_only_role(plan, spec, cwd, owner.state_dir, lock_fd, None, stdout_name, True,
                                    codex_message_mode, result_box, owner=owner, intent=intent)
        session_id, raw_text, identity, failure = parse_read_only_stream(
            role_style, plan["cli"], spec, cwd, directory, result, plan["pi_session_dir"], stdout_name,
            {})
        if result["exit_code"] != 0 or result.get("timed_out"):
            if role_style == "architect":
                failure = f"architect CLI failed with exit {result['exit_code']}"
            else:
                failure = failure or f"chief CLI failed with exit {result['exit_code']}"
    except Exception as exc:
        if _is_runner_exit(exc):
            raise
        if isinstance(exc, (_m_errors.DeliveryError, OSError)):
            failure = str(exc)
        else:
            failure = str(exc) or type(exc).__name__
            skip_guard = True
    guard_error = None if skip_guard else _guard_and_end_read_only(owner, before, actor)
    result = _record_role_result(owner, directory, intent, result, result_box, plan, stdout_name, cwd)
    if guard_error is not None:
        raise guard_error
    if skip_guard:
        return None, failure
    if role_style == "architect":
        if failure is not None or identity is None or session_id is None:
            return None, f"architect turn failed: {failure or 'identity not verified'}"
    elif failure is not None:
        owner.save()
        return None, failure
    owner.state[session_key] = session_id
    owner.save()
    return _parse_role_json_candidate(raw_text, json_label, json_error_prefix)


def _run_single_architect_turn(owner, plan, intent, spec, before, actor, session_key, timeout_default):
    directory = plan["directory"]
    cwd = owner.repository

    def mark_started():
        intent["status"] = "started"
        owner.save()

    plan["timeout"] = min(spec.get("timeout_seconds", timeout_default), owner.remaining_seconds())
    lock_fd = owner.repository_lock.stream.fileno()
    owner.begin_read_only(actor, before)
    result = None
    result_box = []
    failure = None
    session_id = None
    raw_text = ""
    cli_failed = False
    skip_guard = False
    try:
        result = run_read_only_role(plan, spec, cwd, owner.state_dir, lock_fd, mark_started,
                                    "stdout.json", True, "none", result_box, owner=owner, intent=intent)
        if result["exit_code"] != 0 or result.get("timed_out"):
            cli_failed = True
            failure = f"architect CLI failed with exit {result['exit_code']} (dir={directory})"
        else:
            session_id, raw_text, _identity, failure = parse_read_only_stream(
                "single_architect", "kimi", spec, cwd, directory, result, None, "stdout.json", {})
    except Exception as exc:
        if _is_runner_exit(exc):
            raise
        failure = str(exc) or type(exc).__name__
        skip_guard = True
    guard_error = None if skip_guard else _guard_and_end_read_only(owner, before, actor)
    _record_role_result(owner, directory, intent, result, result_box, plan, "stdout.json", cwd)
    if guard_error is not None:
        raise guard_error
    if cli_failed and not skip_guard:
        raise _m_errors.DeliveryError(failure)
    if failure is not None or session_id is None:
        return None, failure or "architect session identity not verified"
    owner.state[session_key] = session_id
    owner.save()
    return _parse_role_json_candidate(raw_text, "architect response", "architect response")


def run_read_only_turn(owner, prompt, *, spec, cli, cwd, directory, prompt_label, agent_profile,
                       pi_session_dir, timeout_default, intent_kind, binding_base, session_key, actor,
                       role_style, guard_lifecycle, stdout_name, codex_message_mode, json_label,
                       json_error_prefix):
    repeat_of = None
    prompt_sha256 = hashlib.sha256(prompt.encode("utf-8")).hexdigest()
    binding_kind = (binding_base or {}).get("kind")
    wait_intent = next((i for i in _open_role_intents(owner, intent_kind, role_style, binding_kind)
                        if i.get("provider_waiting")
                        and (i.get("binding") or {}).get("prompt_sha256") == prompt_sha256), None)
    if wait_intent is not None:
        directory = os.path.join(owner.state_dir, wait_intent["directory"])
        rel_dir = wait_intent["directory"]
        prev_session = owner.state.get(session_key)
        plan = prepare_read_only_call(spec, cli, directory, rel_dir, owner.state_dir, cwd, prompt, prompt_label,
                                      prev_session, agent_profile, pi_session_dir, timeout_default,
                                      owner.remaining_seconds, compute_timeout_now=False)
        plan["argv"] = list(wait_intent.get("argv") or plan["argv"])
        intent = wait_intent
    else:
        if owner.policy("read_only_auto_repeat"):
            repeat_of, recovered = _recover_interrupted_role_turn(
                owner, prompt_sha256, binding_kind=binding_kind,
                intent_kind=intent_kind, role_style=role_style, spec=spec, cli=cli, cwd=cwd,
                stdout_name=stdout_name, pi_session_dir=pi_session_dir, session_key=session_key,
                json_label=json_label, json_error_prefix=json_error_prefix)
            if recovered is not None:
                return recovered
        rel_dir = os.path.relpath(directory, owner.state_dir)
        prev_session = None if repeat_of is not None else owner.state.get(session_key)
        plan = prepare_read_only_call(spec, cli, directory, rel_dir, owner.state_dir, cwd, prompt, prompt_label,
                                      prev_session, agent_profile, pi_session_dir, timeout_default,
                                      owner.remaining_seconds, compute_timeout_now=False)
        binding = dict(binding_base)
        binding["prompt_sha256"] = plan["prompt_sha256"]
        intent = owner.admit_call(intent_kind, "", directory, plan["argv"], binding,
                                  automatic_repeat_of=repeat_of)
    owner._last_read_only_intent_id = intent["intent_id"]
    owner.state["status"] = "running"
    owner.save()
    if guard_lifecycle == "workspace_strict":
        before = owner._workspace_guard_snapshot(strict_all=True)
        owner.begin_read_only(actor, before)
        return _run_ws_read_only_turn(owner, plan, intent, spec, before, actor, role_style, session_key,
                                      timeout_default, stdout_name, codex_message_mode, json_label,
                                      json_error_prefix)
    before = owner.snapshot_for(owner.repository)
    return _run_single_architect_turn(owner, plan, intent, spec, before, actor, session_key, timeout_default)


def architect_turn(owner, prompt, *, workspace):
    spec = owner.contract.get("architect")
    if not isinstance(spec, dict):
        raise _m_errors.ContractError("architect role spec is required in contract.architect")
    if _m_adapters_common.role_cli(spec, "architect") != "kimi":
        raise _m_errors.ContractError("architect role must use the kimi adapter")
    number = owner.state.get("architect_turns", 0) + 1
    directory = os.path.join(owner.state_dir, "architect", f"turn-{number:04d}")
    profile = ("architect-agent.md", "supervised-delivery-architect", "Read-only architect reviewer")
    if workspace:
        return run_read_only_turn(
            owner, prompt, spec=spec, cli="kimi", cwd=owner.workspace_root, directory=directory,
            prompt_label="architect", agent_profile=profile, pi_session_dir=None, timeout_default=1800,
            intent_kind="architect", binding_base={"architect_turn": number},
            session_key="architect_session_id", actor="discovery-architect", role_style="architect",
            guard_lifecycle="workspace_strict", stdout_name="stdout.json", codex_message_mode="none",
            json_label="architect response", json_error_prefix="architect response")
    return run_read_only_turn(
        owner, prompt, spec=spec, cli="kimi", cwd=owner.repository, directory=directory,
        prompt_label="architect", agent_profile=profile, pi_session_dir=None, timeout_default=1800,
        intent_kind="architect", binding_base={"architect_turn": number},
        session_key="architect_session_id", actor="architect", role_style="single_architect",
        guard_lifecycle="single_repository", stdout_name="stdout.json", codex_message_mode="none",
        json_label="architect response", json_error_prefix="architect response")
