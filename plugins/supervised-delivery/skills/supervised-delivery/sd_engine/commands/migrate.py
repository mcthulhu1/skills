"""Legacy state, intent and secret ledger migration commands."""

import copy
import datetime
import hashlib
import json
import os
import pwd
import re
import sys

from sd_engine.adapters import identity as _m_adapters_identity
_m_commands_migrate = sys.modules[__name__]
from sd_engine import contract as _m_contract
from sd_engine import errors as _m_errors
from sd_engine import factory as _m_factory
from sd_engine import files as _m_files
from sd_engine import gitrepo as _m_gitrepo
from sd_engine import runtime as _m_runtime
from sd_engine import single as _m_single
from sd_engine import snapshots as _m_snapshots



def schema2_migration_candidate(source):
    candidate = copy.deepcopy(source)
    candidate["schema_version"] = _m_runtime.SCHEMA_VERSION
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
    candidate_bytes = _m_runtime.json_text(candidate).encode("utf-8")
    return {"valid": False, "migration_required": True, "schema_version": 1,
            "target_schema_version": _m_runtime.SCHEMA_VERSION, "missing_fields": missing,
            "candidate": candidate, "candidate_sha256": hashlib.sha256(candidate_bytes).hexdigest(),
            "error": "complete the schema 2 security, identity and budget decisions, then validate the new raw contract"}


def legacy_role_directories(state_dir, state, kind):
    directories = []
    if kind == "controller":
        root = os.path.join(state_dir, "turns")
        if os.path.isdir(root):
            directories = [os.path.join(root, name) for name in os.listdir(root)
                           if name.startswith("controller-") and os.path.isdir(os.path.join(root, name))]
    else:
        root = os.path.join(state_dir, "checkpoints")
        for directory, _, files in os.walk(root, followlinks=False, onerror=_m_snapshots.raise_walk_error):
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
        relative = _m_files.relative_path(directory, state_dir)
        if relative in seen:
            return
        seen.add(relative)
        process_path = os.path.join(directory, "process.json")
        process = _m_files.load_json(process_path) if os.path.isfile(process_path) else None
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
                usage = _m_adapters_identity.recover_legacy_usage(kind, directory, process, spec)
                if usage is not None:
                    process["usage"] = usage
            intent["actual"] = _m_single.Delivery.usage_reconciled(None, intent, process)
            intent["exit_code"] = process.get("exit_code")
            intent["completed_at"] = state["updated_at"]
        intents.append(intent)

    controller_bindings = {saved["directory"]: saved.get("binding", {})
                           for saved in state.get("controller_intents", [])}
    for kind in ("controller", "executor"):
        for directory in _m_commands_migrate.legacy_role_directories(state_dir, state, kind):
            relative = _m_files.relative_path(directory, state_dir)
            add(kind, "", directory, controller_bindings.get(relative))
    for saved in state.get("reviewer_intents", []):
        directory = os.path.join(state_dir, saved["directory"])
        binding = {"evidence_sha256": saved.get("evidence_sha256")}
        match = re.search(r"(?:^|/)checkpoints/(\d+)-[^/]+/attempt-(\d+)/reviews/", saved["directory"])
        if match:
            binding.update({"checkpoint": int(match.group(1)), "attempt": int(match.group(2))})
        add("reviewer", saved["id"], directory, binding, saved.get("argv"))
    for directory in _m_commands_migrate.legacy_role_directories(state_dir, state, "reviewer"):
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
        raise _m_errors.DeliveryError("schema 1 migration needs its saved baseline, preflight and initialized workspace")
    baseline = _m_files.load_json(baseline_path)
    applied_path = os.path.join(instance.state_dir, "applied.json")
    applied = _m_files.load_json(applied_path) if os.path.isfile(applied_path) else baseline
    saved = _m_files.load_json(preflight_path)
    expected_git = {key: saved[key] for key in _m_gitrepo.GIT_STATE_KEYS}
    if instance.snapshot_for(instance.source_repository) != applied or _m_gitrepo.git_state(instance.source_repository) != expected_git:
        raise _m_errors.DeliveryError("original repository differs from the schema 1 applied baseline; secret migration is not safe")
    _m_snapshots.enforce_allowed(instance.repository, baseline, instance.contract["allowed_writes"], snapshot=instance.snapshot_for)
    if _m_gitrepo.git_state(instance.repository) != expected_git:
        raise _m_errors.DeliveryError("workspace Git state differs from the schema 1 baseline; secret migration is not safe")
    digests = {}
    for label, root in (("original", instance.source_repository), ("workspace", instance.repository)):
        metadata = _m_snapshots.secret_metadata(root)
        path = os.path.join(instance.state_dir, label + "-secrets.json")
        if os.path.lexists(path):
            if os.path.islink(path) or not os.path.isfile(path) or _m_files.load_json(path) != metadata:
                raise _m_errors.DeliveryError(f"existing {label} secret metadata does not match the migration baseline")
        else:
            _m_files.atomic_write_noreplace(path, _m_runtime.json_text(metadata))
        digest = hashlib.sha256(_m_runtime.json_text(metadata).encode("utf-8")).hexdigest()
        if _m_files.sha256_file(path) != digest:
            raise _m_errors.DeliveryError(f"cannot establish the {label} secret metadata migration digest")
        digests[label] = digest
    return digests


def migrate_state(contract_path, state_dir, confirmed_sha256):
    contract_path = os.path.realpath(os.path.abspath(contract_path))
    with open(contract_path, "rb") as stream:
        contract_bytes = stream.read()
    contract_sha256 = hashlib.sha256(contract_bytes).hexdigest()
    if confirmed_sha256 != contract_sha256:
        raise _m_errors.ContractError("migration requires --confirm-contract-sha256 from a successful validate result")
    try:
        source = json.loads(contract_bytes.decode("utf-8"))
    except (UnicodeDecodeError, json.JSONDecodeError) as exc:
        raise _m_errors.ContractError("migration contract must be valid UTF-8 JSON") from exc
    contract = _m_contract.validate_contract(source, os.path.dirname(contract_path), enforce_reviewer_floor=False)
    if contract.get("workspace_copy_ignored"):
        raise _m_errors.ContractError("workspace_copy_ignored is not supported when migrating a legacy schema 1 baseline")
    canonical_state = os.path.realpath(os.path.abspath(state_dir))
    state_path = os.path.join(canonical_state, "state.json")
    old_contract_path = os.path.join(canonical_state, "contract.json")
    current_state = _m_files.load_json(state_path)
    if current_state.get("schema_version") == _m_runtime.SCHEMA_VERSION \
            and current_state.get("contract_sha256") == contract_sha256 \
            and _m_files.sha256_file(old_contract_path) == contract_sha256:
        journal_path = os.path.join(canonical_state, "migration", "journal.json")
        if os.path.isfile(journal_path):
            journal = _m_files.load_json(journal_path)
            if journal.get("new_contract_sha256") != contract_sha256 \
                    or journal.get("new_state_sha256") != _m_files.sha256_file(state_path):
                raise _m_errors.DeliveryError("migration journal does not match the saved schema 2 state")
            if journal.get("status") == "prepared":
                journal["status"] = "completed"
                journal["completed_at"] = _m_runtime.utcnow()
                _m_files.atomic_json(journal_path, journal)
            elif journal.get("status") != "completed":
                raise _m_errors.DeliveryError("migration journal has an invalid status")
        return {"migrated": False, "idempotent": True, "schema_version": _m_runtime.SCHEMA_VERSION}
    instance = _m_factory.make_delivery(contract_path, canonical_state, confirmed_sha256)
    instance.prepare_homes()
    home = pwd.getpwuid(os.getuid()).pw_dir
    locks = os.path.join(home, ".local", "state", "supervised-delivery", "locks")
    os.makedirs(locks, mode=0o700, exist_ok=True)
    identity = hashlib.sha256(contract["repository"].encode("utf-8", "surrogateescape")).hexdigest()
    with _m_files.FileLock(os.path.join(locks, identity + ".lock")):
        with _m_files.FileLock(os.path.join(canonical_state, "run.lock")):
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
                    raise _m_errors.DeliveryError("incomplete schema 1 migration backup requires owner inspection")
                with open(state_path, "rb") as stream:
                    old_state_bytes = stream.read()
                with open(old_contract_path, "rb") as stream:
                    old_contract_bytes = stream.read()
            old_state = json.loads(old_state_bytes.decode("utf-8"))
            if old_state.get("schema_version") != 1:
                raise _m_errors.DeliveryError("only unfinished schema 1 state can be migrated")
            if old_state.get("phase") == "completed" or old_state.get("status") == "completed":
                raise _m_errors.ContractError("completed schema 1 state is status-readable and needs no migration")
            if old_state.get("repository") != contract["repository"]:
                raise _m_errors.ContractError("migration repository differs from the saved run")
            journal = {"from_schema": 1, "to_schema": _m_runtime.SCHEMA_VERSION,
                       "old_state_sha256": hashlib.sha256(old_state_bytes).hexdigest(),
                       "old_contract_sha256": hashlib.sha256(old_contract_bytes).hexdigest(),
                       "new_contract_sha256": contract_sha256}
            saved_journal = _m_files.load_json(journal_path) if os.path.isfile(journal_path) else None
            if saved_journal is not None and any(saved_journal.get(key) != value for key, value in journal.items()):
                raise _m_errors.DeliveryError("migration journal conflicts with this owner-confirmed migration")
            os.makedirs(migration_dir, mode=0o700, exist_ok=True)
            if not backups_exist:
                _m_files.atomic_write_noreplace(state_backup, old_state_bytes.decode("utf-8"))
                _m_files.atomic_write_noreplace(contract_backup, old_contract_bytes.decode("utf-8"))
            state = copy.deepcopy(old_state)
            intents = _m_commands_migrate.migrate_legacy_intents(canonical_state, state, contract)
            secret_ledgers = _m_commands_migrate.migrate_secret_ledgers(instance)
            state.update({"schema_version": _m_runtime.SCHEMA_VERSION, "plugin_version": _m_runtime.VERSION,
                          "contract_path": contract_path, "contract_sha256": contract_sha256,
                          "intents": intents, "next_intent_id": len(intents) + 1,
                          "reviewer_thread_ids": [], "check_usage": {}, "secret_ledger_sha256": secret_ledgers})
            for directory in _m_commands_migrate.legacy_role_directories(canonical_state, state, "check"):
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
            journal.update({"new_state_sha256": hashlib.sha256(_m_runtime.json_text(state).encode("utf-8")).hexdigest(),
                            "status": "prepared", "created_at": _m_runtime.utcnow()})
            if saved_journal is not None and saved_journal.get("new_state_sha256") not in (
                    None, journal["new_state_sha256"]):
                raise _m_errors.DeliveryError("migration journal contains a different migrated state")
            instance.state = state
            for intent in intents:
                if intent["status"] in ("intended", "started", "reconciliation_required"):
                    instance.update_intent_index(intent)
            _m_files.atomic_json(journal_path, journal)
            _m_files.atomic_json(state_path, state)
            _m_files.atomic_write(old_contract_path, contract_bytes.decode("utf-8"))
            journal["status"] = "completed"
            journal["completed_at"] = _m_runtime.utcnow()
            _m_files.atomic_json(journal_path, journal)
            return {"migrated": True, "idempotent": False, "schema_version": _m_runtime.SCHEMA_VERSION,
                    "intents_preserved": len(intents), "unresolved_intents": sum(
                        item["status"] in ("intended", "started", "reconciliation_required") for item in intents)}
