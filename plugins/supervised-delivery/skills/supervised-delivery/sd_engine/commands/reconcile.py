"""Intent reconciliation, review block resolution and controller retry commands."""

import copy
import hashlib
import os
import pwd
import sys

from sd_engine.adapters import codex as _m_adapters_codex
from sd_engine.adapters import common as _m_adapters_common
from sd_engine.adapters import kimi as _m_adapters_kimi
from sd_engine.adapters import pi as _m_adapters_pi
_m_commands_reconcile = sys.modules[__name__]
from sd_engine import errors as _m_errors
from sd_engine import factory as _m_factory
from sd_engine import files as _m_files
from sd_engine import runtime as _m_runtime
from sd_engine import secret_guard as _m_secret_guard
from sd_engine import usage as _m_usage



def validate_reconciled_process(instance, intent, process):
    if not isinstance(process, dict) or type(process.get("exit_code")) is not int \
            or process.get("argv") != intent["argv"]:
        raise _m_errors.DeliveryError("observation process result does not match the durable intent")
    directory = os.path.join(instance.state_dir, intent["directory"])
    stdout_name, stderr_name = instance.process_log_names(intent)
    expected_stdout = intent["directory"] + "/" + stdout_name
    expected_stderr = intent["directory"] + "/" + stderr_name
    if process.get("stdout") != expected_stdout or process.get("stderr") != expected_stderr \
            or _m_files.optional_sha256_file(os.path.join(directory, stdout_name)) != process.get("stdout_sha256") \
            or _m_files.optional_sha256_file(os.path.join(directory, stderr_name)) != process.get("stderr_sha256"):
        raise _m_errors.DeliveryError("observation log paths or hashes do not match the durable evidence")
    expected_cwd = instance.intent_process_cwd(intent)
    if process.get("cwd") != expected_cwd:
        raise _m_errors.DeliveryError("observation process cwd differs from the durable intent")
    kind = intent["kind"]
    if process["exit_code"] != 0:
        return
    with open(os.path.join(directory, stdout_name), "rb") as stream:
        stdout = stream.read()
    if kind == "controller":
        session_id, response, identity, usage = instance._controller_adapter_parse(directory, stdout)
        response = _m_secret_guard.redact_value(response)
        instance.validate_controller_response(response, intent["binding"]["phase"])
        if "controller_identity" in process \
                and process["controller_identity"].get("identity_sha256") != identity["identity_sha256"] \
                or "usage" in process and process["usage"] != usage:
            raise _m_errors.DeliveryError("reconciled controller identity or usage differs from runtime evidence")
        return {"controller_identity": identity, "usage": usage}
    elif kind == "executor":
        executor_cli = _m_adapters_common.role_cli(instance.contract["executor"], "executor")
        if executor_cli == "kimi":
            session_id, _text = _m_adapters_kimi.parse_kimi_stream(stdout, expect_json=False)
            if process.get("last_message_sha256") is not None:
                with open(os.path.join(directory, "last-message.txt"), "rb") as stream:
                    message = stream.read()
                if hashlib.sha256(message).hexdigest() != process.get("last_message_sha256"):
                    raise _m_errors.DeliveryError("reconciled executor last-message hash differs")
            if instance.state.get("executor_session_id") not in (None, session_id):
                raise _m_errors.DeliveryError("reconciled executor thread differs from the assigned session")
            rollout, usage = _m_adapters_kimi.verify_kimi_session(session_id, instance.contract["executor"])
            rollout = dict(rollout)
            rollout["thread_id"] = session_id
            rollout["adapter"] = "kimi"
            if rollout.get("status") != "verified" \
                    or "rollout_identity" in process \
                    and process["rollout_identity"].get("identity_sha256") != rollout["identity_sha256"] \
                    or "usage" in process and process["usage"] != usage:
                raise _m_errors.DeliveryError("reconciled executor response or rollout identity is invalid")
            return {"rollout_identity": rollout, "usage": usage}
        if executor_cli == "pi":
            session_id, _final_text, usage, meta = _m_adapters_pi.parse_pi_bytes(stdout)
            if process.get("last_message_sha256") is not None:
                with open(os.path.join(directory, "last-message.txt"), "rb") as stream:
                    message = stream.read()
                if hashlib.sha256(message).hexdigest() != process.get("last_message_sha256"):
                    raise _m_errors.DeliveryError("reconciled executor last-message hash differs")
            lane_index = intent.get("binding", {}).get("lane")
            expected_session = (instance.state.get("executor_lane_sessions") or {}).get(str(lane_index)) \
                if lane_index is not None else instance.state.get("executor_session_id")
            if expected_session not in (None, session_id):
                raise _m_errors.DeliveryError("reconciled executor thread differs from the assigned session")
            recorded_rollout = process.get("rollout_identity") or {}
            recorded_path = recorded_rollout.get("path") if isinstance(recorded_rollout, dict) else None
            if isinstance(recorded_path, str) and recorded_path:
                session_dir = os.path.dirname(recorded_path)
            elif lane_index is not None:
                session_dir = os.path.join(instance.state_dir, "pi-sessions", f"executor-lane-{lane_index}")
            else:
                session_dir = os.path.join(instance.state_dir, "pi-sessions", "executor")
            rollout = _m_adapters_pi.verify_pi_session(session_id, instance.contract["executor"], session_dir, instance.repository)
            if rollout.get("status") != "verified" \
                    or "rollout_identity" in process \
                    and process["rollout_identity"].get("identity_sha256") != rollout["identity_sha256"] \
                    or "usage" in process and process["usage"] != usage \
                    or not meta["completed"] or meta["is_error"]:
                raise _m_errors.DeliveryError("reconciled executor response or rollout identity is invalid")
            return {"rollout_identity": rollout, "usage": usage}
        message_path = os.path.join(directory, "last-message.txt")
        with open(message_path, "rb") as stream:
            message = stream.read()
        if hashlib.sha256(message).hexdigest() != process.get("last_message_sha256"):
            raise _m_errors.DeliveryError("reconciled executor last-message hash differs")
        thread_id, response = _m_adapters_codex.parse_codex_bytes(stdout, message)
        if instance.state.get("executor_session_id") not in (None, thread_id):
            raise _m_errors.DeliveryError("reconciled executor thread differs from the assigned session")
        rollout = _m_adapters_codex.verify_codex_rollout(thread_id, instance.contract["executor"], instance.repository)
        if rollout.get("status") != "verified" \
                or "rollout_identity" in process \
                and process["rollout_identity"].get("identity_sha256") != rollout["identity_sha256"] \
                or "usage" in process and process["usage"] != response.get("usage") \
                or not response["completed"] or response["is_error"]:
            raise _m_errors.DeliveryError("reconciled executor response or rollout identity is invalid")
        return {"rollout_identity": rollout, "usage": response.get("usage")}
    elif kind == "reviewer":
        reviewer = next(item for item in instance.contract["reviewers"] if item["id"] == intent["name"])
        verdict = process.get("verdict")
        if not isinstance(verdict, dict):
            raise _m_errors.DeliveryError("accepted reviewer reconciliation needs a structured verdict")
        reviewer_cli = _m_adapters_common.role_cli(reviewer, f"reviewer {reviewer['id']}")
        reconciled_usage = None
        reconciled_terminal_ok = True
        expected_reviewer_session = None
        response = None
        if reviewer_cli == "codex":
            thread_id, response = _m_adapters_codex.parse_codex_bytes(stdout, _m_runtime.json_text(verdict).encode("utf-8"))
            reconciled_usage = response.get("usage")
            reconciled_terminal_ok = response["completed"] and not response["is_error"]
        elif reviewer_cli == "kimi":
            thread_id, _parsed_verdict = _m_adapters_kimi.parse_kimi_bytes(stdout)
            _identity, reconciled_usage = _m_adapters_kimi.verify_kimi_session(thread_id, reviewer)
        else:
            thread_id, _final_text, reconciled_usage, meta = _m_adapters_pi.parse_pi_bytes(stdout)
            reconciled_terminal_ok = meta["completed"] and not meta["is_error"]
            intent_argv = intent.get("argv") or []
            if "--session-id" in intent_argv and intent_argv.index("--session-id") + 1 < len(intent_argv):
                expected_reviewer_session = intent_argv[intent_argv.index("--session-id") + 1]
        lane_sessions = set((instance.state.get("executor_lane_sessions") or {}).values())
        if process.get("thread_id") != thread_id or thread_id == instance.state.get("executor_session_id") \
                or thread_id == instance.state.get("controller_session_id") or thread_id in lane_sessions \
                or expected_reviewer_session is not None and thread_id != expected_reviewer_session \
                or thread_id in instance.state.get("reviewer_thread_ids", []):
            raise _m_errors.DeliveryError("reconciled reviewer thread is mismatched or reused")
        input_path = os.path.join(directory, "evidence-input.json")
        if _m_files.sha256_file(input_path) != intent["binding"]["evidence_sha256"]:
            raise _m_errors.DeliveryError("reconciled reviewer evidence input differs")
        if int(instance.policy("verdict_format")) == 2:
            intent_argv = intent.get("argv") or []
            reviewer_mode = "one_shot" if ("--no-tools" in intent_argv or "--output-schema" in intent_argv) \
                else "interactive"
            active = instance.state.get("active_attempt") or {}
            full_evidence = instance.state.get("current_evidence_document")
            if not isinstance(full_evidence, dict) and active.get("evidence"):
                full_evidence = _m_files.load_json(os.path.join(instance.state_dir, active["evidence"]))
            if not isinstance(full_evidence, dict) or not (full_evidence.get("review_bundle") or {}).get("path"):
                full_evidence = _m_files.load_json(input_path)
            instance.validate_reviewer_verdict(
                verdict, _m_files.load_json(input_path),
                {"number": intent["binding"]["checkpoint"]}, intent["binding"]["attempt"],
                intent["binding"]["evidence_sha256"], reviewer_mode,
                allowed_refs=instance.observation_reference_set(full_evidence, reviewer_mode),
                reviewer_id=(reviewer or {}).get("id"))
        else:
            instance.validate_reviewer_verdict(verdict, _m_files.load_json(input_path),
                                               {"number": intent["binding"]["checkpoint"]}, intent["binding"]["attempt"],
                                               intent["binding"]["evidence_sha256"],
                                               reviewer_id=(reviewer or {}).get("id"))
        if reviewer_cli == "codex":
            if response.get("usage") != process.get("usage") or not response["completed"] or response["is_error"]:
                raise _m_errors.DeliveryError("reconciled reviewer Codex response is invalid")
        elif reconciled_usage != process.get("usage") or not reconciled_terminal_ok:
            raise _m_errors.DeliveryError("reconciled reviewer response is invalid")
        instance.verify_saved_reviewer_identity(process, reviewer)
    elif kind == "check":
        if process.get("id") != intent["name"] or not isinstance(process.get("tree_sha256"), str) \
                or not isinstance(process.get("before_tree_sha256"), str):
            raise _m_errors.DeliveryError("reconciled check lacks its tree binding")
        if intent.get("paid") and process.get("usage") != _m_usage.external_check_usage(os.path.join(directory, stdout_name)):
            raise _m_errors.DeliveryError("reconciled metered check usage differs from its stdout JSON object")


def reconcile_intent_unlocked(state_dir, intent_id, observation_path, decision):
    canonical_state = os.path.realpath(os.path.abspath(state_dir))
    state_path = os.path.join(canonical_state, "state.json")
    state = _m_files.load_json(state_path)
    if state.get("schema_version") != _m_runtime.SCHEMA_VERSION:
        raise _m_errors.DeliveryError("reconciliation requires schema 2 state")
    intent = next((item for item in state.get("intents", []) if item.get("intent_id") == intent_id), None)
    if intent is None:
        raise _m_errors.DeliveryError(f"unknown durable intent: {intent_id}")
    if decision not in ("accept_result", "record_failure", "allow_retry", "keep_stopped"):
        raise _m_errors.ContractError("decision must be accept_result, record_failure, allow_retry or keep_stopped")
    if os.path.getsize(observation_path) > _m_runtime.MAX_CAPTURE_BYTES:
        raise _m_errors.DeliveryError("observation exceeds its size limit")
    observation = _m_files.load_json(observation_path)
    _m_secret_guard.check_no_secrets(observation, "observation")
    outcome = observation.get("observed_outcome") if isinstance(observation, dict) else None
    if outcome not in ("completed", "failed", "not_started", "ambiguous"):
        raise _m_errors.ContractError("observation.observed_outcome must be completed, failed, not_started or ambiguous")
    valid_decisions = {"completed": {"accept_result", "record_failure", "keep_stopped"},
                       "failed": {"record_failure", "keep_stopped"},
                       "not_started": {"allow_retry", "keep_stopped"},
                       "ambiguous": {"keep_stopped"}}
    if decision not in valid_decisions[outcome]:
        raise _m_errors.ContractError(f"decision {decision} is invalid for observed outcome {outcome}")
    with open(observation_path, "rb") as stream:
        observation_bytes = stream.read()
    observation_hash = hashlib.sha256(observation_bytes).hexdigest()
    previous = intent.get("reconciliation")
    if previous:
        if previous.get("observation_sha256") != observation_hash or previous.get("decision") != decision:
            raise _m_errors.DeliveryError("durable intent already has a conflicting reconciliation")
        return {"reconciled": True, "idempotent": True, "intent_id": intent_id, "decision": decision}
    if intent.get("status") not in ("intended", "started", "reconciliation_required"):
        raise _m_errors.DeliveryError("only an unresolved durable intent can be reconciled")
    contract_path = os.path.join(canonical_state, "contract.json")
    instance = _m_factory.make_delivery(contract_path, canonical_state)
    instance.state = state
    instance.baseline = _m_files.load_json(os.path.join(canonical_state, "baseline.json"))
    process = observation.get("process")
    process_path = os.path.join(canonical_state, intent["directory"], "process.json")
    if decision in ("accept_result", "record_failure"):
        if outcome == "not_started" or not isinstance(process, dict):
            raise _m_errors.ContractError("a completed/failed observation needs a process result")
        if decision == "accept_result" and (outcome != "completed" or process.get("exit_code") != 0):
            raise _m_errors.ContractError("accept_result requires a completed process with exit code zero")
        if decision == "record_failure" and process.get("exit_code") == 0:
            raise _m_errors.ContractError("record_failure requires a nonzero process exit code")
        verified_enrichment = _m_commands_reconcile.validate_reconciled_process(instance, intent, process)
        if os.path.isfile(process_path) and _m_files.load_json(process_path) != process:
            raise _m_errors.DeliveryError("a different process result is already persisted for the durable intent")
        if verified_enrichment:
            process = copy.deepcopy(process)
            process.update(verified_enrichment)
    journal_directory = os.path.join(canonical_state, intent["directory"])
    os.makedirs(journal_directory, mode=0o700, exist_ok=True)
    journal_path = os.path.join(journal_directory, "reconciliation.json")
    saved_observation_path = os.path.join(journal_directory, "reconciliation-observation.json")
    journal = {"intent_id": intent_id, "decision": decision, "observation_sha256": observation_hash}
    if os.path.isfile(journal_path):
        if _m_files.load_json(journal_path) != journal or _m_files.sha256_file(saved_observation_path) != observation_hash:
            raise _m_errors.DeliveryError("durable reconciliation journal conflicts with the owner observation")
    else:
        _m_files.atomic_write(saved_observation_path, observation_bytes.decode("utf-8"))
        _m_files.atomic_json(journal_path, journal)
    if decision == "allow_retry":
        intent["actual"] = {"availability": "not_applicable", "input_tokens": None, "output_tokens": None,
                            "total_tokens": None, "cost_usd": None}
        intent["reserved"] = {"estimated_tokens": 0, "estimated_cost_usd": None}
    if decision in ("accept_result", "record_failure"):
        _m_files.atomic_json(process_path, process)
        actual_usage = instance.usage_reconciled(intent, process)
        intent["actual"] = actual_usage
        if decision == "record_failure" and intent.get("kind") != "check" \
                and actual_usage.get("availability") == "unknown":
            intent["usage_kept_reserved"] = True
        else:
            intent["reserved"] = {"estimated_tokens": 0, "estimated_cost_usd": None}
            intent.pop("usage_kept_reserved", None)
        intent["exit_code"] = process["exit_code"]
    intent["status"] = "reconciled"
    intent["reconciliation"] = {"decision": decision, "observed_outcome": outcome,
                                "observation_sha256": observation_hash, "observation": _m_secret_guard.redact_value(observation),
                                "recorded_at": _m_runtime.utcnow()}
    state["status"] = "awaiting_reconciliation" if decision == "keep_stopped" else "ready"
    pend = state.get("pending_owner_action") if isinstance(state.get("pending_owner_action"), dict) else {}
    if decision != "keep_stopped" and pend.get("kind") in ("executor_interrupted", "read_only_interrupted"):
        remaining_open = [i for i in state.get("intents", [])
                          if i.get("status") in ("intended", "started", "reconciliation_required")]
        if remaining_open:
            state["status"] = "awaiting_owner"
        else:
            state["pending_owner_action"] = None
    instance.update_intent_index(intent)
    instance.event("intent_reconciled", intent_id=intent_id, decision=decision, observed_outcome=outcome)
    instance.save()
    return {"reconciled": True, "idempotent": False, "intent_id": intent_id, "decision": decision,
            "status": state["status"]}


def reconcile_intent(state_dir, intent_id, observation_path, decision):
    canonical_state = os.path.realpath(os.path.abspath(state_dir))
    state = _m_files.load_json(os.path.join(canonical_state, "state.json"))
    home = pwd.getpwuid(os.getuid()).pw_dir
    locks = os.path.join(home, ".local", "state", "supervised-delivery", "locks")
    os.makedirs(locks, mode=0o700, exist_ok=True)
    identity = hashlib.sha256(state["repository"].encode("utf-8", "surrogateescape")).hexdigest()
    with _m_files.FileLock(os.path.join(locks, identity + ".lock")):
        with _m_files.FileLock(os.path.join(canonical_state, "run.lock")):
            return _m_commands_reconcile.reconcile_intent_unlocked(canonical_state, intent_id, observation_path, decision)


def retry_controller_decision(state_dir, intent_id):
    canonical_state = os.path.realpath(os.path.abspath(state_dir))
    state_path = os.path.join(canonical_state, "state.json")
    state = _m_files.load_json(state_path)
    intent = next((item for item in state.get("intents", []) if item.get("intent_id") == intent_id), None)
    if intent is not None and intent.get("kind") == "controller":
        directory = os.path.join(canonical_state, intent["directory"])
        journal_path = os.path.join(directory, "controller-decision-retry.json")
        if os.path.isfile(journal_path):
            journal = _m_files.load_json(journal_path)
            if journal.get("intent_id") != intent_id:
                raise _m_errors.DeliveryError("controller retry journal conflicts with the requested intent")
            return {"retried": False, "idempotent": True, "intent_id": intent_id,
                    "spawned_roles": 0, "spawned_checks": 0, "product_writes": 0}
    pending = state.get("pending_owner_action") or {}
    if state.get("status") != "needs_input" or pending.get("kind") != "invalid_controller_decision" \
            or pending.get("intent_id") != intent_id:
        raise _m_errors.ContractError("no matching invalid controller decision awaits retry")
    intent = next((item for item in state.get("intents", []) if item.get("intent_id") == intent_id), None)
    if intent is None or intent.get("kind") != "controller" or intent.get("status") != "completed":
        raise _m_errors.ContractError("retry-controller-decision requires a completed controller intent")
    if state.get("pending_controller_decision", {}).get("binding") != intent.get("binding"):
        raise _m_errors.DeliveryError("pending controller decision does not match the durable intent")
    directory = os.path.join(canonical_state, intent["directory"])
    journal_path = os.path.join(directory, "controller-decision-retry.json")
    if os.path.isfile(journal_path):
        journal = _m_files.load_json(journal_path)
        if journal.get("intent_id") != intent_id:
            raise _m_errors.DeliveryError("controller retry journal conflicts with the requested intent")
        return {"retried": False, "idempotent": True, "intent_id": intent_id,
                    "spawned_roles": 0, "spawned_checks": 0, "product_writes": 0}
    instance = _m_factory.make_delivery(os.path.join(canonical_state, "contract.json"), canonical_state)
    instance.verify_budget_amendment_safety(state)
    _m_files.atomic_json(journal_path, {"intent_id": intent_id, "decision": "retry", "created_at": _m_runtime.utcnow()})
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
        raise _m_errors.ContractError("resolve-review-block requires a saved run contract.json")
    instance = _m_factory.make_delivery(contract_path, canonical_state)
    with _m_files.FileLock(instance.shared_lock_path()) as repo_lock:
        instance.repository_lock = repo_lock
        with _m_files.FileLock(os.path.join(canonical_state, "run.lock")) as run_lock:
            instance.run_lock = run_lock
            state = _m_files.load_json(os.path.join(canonical_state, "state.json"))
            pending = state.get("pending_owner_action")
            if state.get("phase") != "awaiting_owner" or not isinstance(pending, dict) \
                    or pending.get("kind") not in (
                        "reviewer_protocol_failed", "reviewer_evidence_blocked"):
                raise _m_errors.ContractError("no reviewer protocol or evidence block awaits owner resolution")
            reviewer_id = pending.get("reviewer_id")
            active = state.get("active_attempt") or {}
            if reviewer_id:
                active.setdefault("protocol_retries", {}).pop(reviewer_id, None)
                active.setdefault("reviewer_modes", {}).pop(reviewer_id, None)
            state["phase"] = "review"
            state["status"] = "ready"
            state["pending_owner_action"] = None
            instance.state = state
            instance.baseline = _m_files.load_json(instance.baseline_path)
            instance.event("review_block_resolved", reviewer_id=reviewer_id)
            instance.save()
            return {"resolved": True, "status": "ready", "phase": "review",
                    "reviewer_id": reviewer_id, "spawned_roles": 0, "product_writes": 0}

_m_runtime.late.reconcile_intent_unlocked = _m_commands_reconcile.reconcile_intent_unlocked
