"""Budget amendment command, budget comparison and amendment journal recovery."""

import copy
import datetime
import decimal
import hashlib
import json
import os
import pwd
import sys

from sd_engine.adapters import codex as _m_adapters_codex
_m_commands_budgets = sys.modules[__name__]
from sd_engine import contract as _m_contract
from sd_engine import errors as _m_errors
from sd_engine import factory as _m_factory
from sd_engine import files as _m_files
from sd_engine import runtime as _m_runtime
from sd_engine import sources as _m_sources
from sd_engine import usage as _m_usage



def budget_amount(value):
    return decimal.Decimal(str(value))


def legacy_budget_failure(state_dir):
    path = os.path.join(state_dir, "events.jsonl")
    if not os.path.isfile(path):
        return False
    events = _m_adapters_codex.read_jsonl_bounded(path)
    failures = [event for event in events if isinstance(event, dict) and event.get("kind") == "failed"]
    return bool(failures) and str(failures[-1].get("reason", "")).startswith(
        "budget exhausted before paid call: max_")


def compare_amended_budgets(old_contract, new_contract):
    old_other = copy.deepcopy(old_contract)
    new_other = copy.deepcopy(new_contract)
    old_budgets = old_other.pop("budgets")
    new_budgets = new_other.pop("budgets")
    if old_other != new_other:
        raise _m_errors.ContractError("budget amendment must not change any non-budget contract field")
    if (set(old_budgets) - {"max_attempts_per_checkpoint"}) != (set(new_budgets) - {"max_attempts_per_checkpoint"}):
        raise _m_errors.ContractError("budget amendment must not add or remove budget fields")
    changes = {}
    for key in old_budgets:
        if key == "max_attempts_per_checkpoint":
            continue
        before = _m_commands_budgets.budget_amount(old_budgets[key])
        after = _m_commands_budgets.budget_amount(new_budgets[key])
        if after < before:
            raise _m_errors.ContractError(f"budget amendment may only raise budgets: {key}")
        if after > before:
            changes[key] = {"before": old_budgets[key], "after": new_budgets[key]}
    before_raw = old_budgets.get("max_attempts_per_checkpoint", 3)
    after_raw = new_budgets.get("max_attempts_per_checkpoint", 3)
    before_attempts = _m_commands_budgets.budget_amount(before_raw)
    after_attempts = _m_commands_budgets.budget_amount(after_raw)
    if after_attempts < before_attempts:
        raise _m_errors.ContractError("budget amendment may only raise budgets: max_attempts_per_checkpoint")
    if after_attempts > before_attempts:
        changes["max_attempts_per_checkpoint"] = {"before": before_raw, "after": after_raw}
    if not changes:
        raise _m_errors.ContractError("budget amendment requires at least one budget increase")
    return changes


def recover_budget_amendment_journal(contract_path, canonical_state, new_contract_bytes, new_digest):
    directory = os.path.join(canonical_state, "budget-amendments", new_digest)
    journal_path = os.path.join(directory, "journal.json")
    if not os.path.isfile(journal_path):
        return None
    journal = _m_files.load_json(journal_path)
    if journal.get("new_contract_sha256") != new_digest:
        raise _m_errors.DeliveryError("budget amendment journal has a conflicting contract digest")
    state_path = os.path.join(canonical_state, "state.json")
    saved_contract_path = os.path.join(canonical_state, "contract.json")
    new_state_path = os.path.join(directory, "new-state.json")
    new_contract_path = os.path.join(directory, "new-contract.json")
    old_state_path = os.path.join(directory, "old-state.json")
    old_contract_path = os.path.join(directory, "old-contract.json")
    for path in (new_state_path, new_contract_path, old_state_path, old_contract_path):
        if not os.path.isfile(path):
            raise _m_errors.DeliveryError("budget amendment journal is incomplete")
    with open(new_contract_path, "rb") as stream:
        journaled_contract = stream.read()
    if _m_files.sha256_file(new_contract_path) != new_digest or new_contract_bytes != journaled_contract:
        raise _m_errors.DeliveryError("budget amendment input differs from its journaled contract")
    if _m_files.sha256_file(old_state_path) != journal.get("old_state_sha256") \
            or _m_files.sha256_file(old_contract_path) != journal.get("old_contract_sha256") \
            or _m_files.sha256_file(new_state_path) != journal.get("new_state_sha256"):
        raise _m_errors.DeliveryError("budget amendment backup hashes do not match the journal")
    repository = _m_files.load_json(new_state_path)["repository"]
    home = pwd.getpwuid(os.getuid()).pw_dir
    locks = os.path.join(home, ".local", "state", "supervised-delivery", "locks")
    os.makedirs(locks, mode=0o700, exist_ok=True)
    identity = hashlib.sha256(repository.encode("utf-8", "surrogateescape")).hexdigest()
    with _m_files.FileLock(os.path.join(locks, identity + ".lock")):
        with _m_files.FileLock(os.path.join(canonical_state, "run.lock")):
            journal = _m_files.load_json(journal_path)
            current_state_hash = _m_files.sha256_file(state_path)
            current_contract_hash = _m_files.sha256_file(saved_contract_path)
            allowed_state_hashes = {journal["old_state_sha256"], journal["new_state_sha256"]}
            allowed_contract_hashes = {journal["old_contract_sha256"], new_digest}
            if current_state_hash not in allowed_state_hashes or current_contract_hash not in allowed_contract_hashes:
                raise _m_errors.DeliveryError("budget amendment recovery would overwrite a conflicting state")
            instance = _m_factory.make_delivery(contract_path, canonical_state, new_digest)
            instance.prepare_homes()
            instance.verify_budget_amendment_safety(_m_files.load_json(old_state_path))
            recovered = False
            if journal.get("status") == "prepared":
                with open(new_state_path, encoding="utf-8") as stream:
                    _m_files.atomic_write(state_path, stream.read())
                _m_files.atomic_write(saved_contract_path, new_contract_bytes.decode("utf-8"))
                journal["status"] = "completed"
                journal["completed_at"] = _m_runtime.utcnow()
                _m_files.atomic_json(journal_path, journal)
                recovered = True
            elif journal.get("status") != "completed":
                raise _m_errors.DeliveryError("budget amendment journal has an invalid status")
            if _m_files.sha256_file(state_path) != journal["new_state_sha256"] or _m_files.sha256_file(saved_contract_path) != new_digest:
                raise _m_errors.DeliveryError("completed budget amendment does not match current state")
            instance.state = _m_files.load_json(new_state_path)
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
        raise _m_errors.ContractError("budget amendment requires --confirm-contract-sha256 from a successful validate result")
    try:
        source = json.loads(new_contract_bytes.decode("utf-8"))
    except (UnicodeDecodeError, json.JSONDecodeError) as exc:
        raise _m_errors.ContractError("amended contract must be valid UTF-8 JSON") from exc
    new_contract = _m_contract.validate_contract(source, os.path.dirname(contract_path), enforce_reviewer_floor=False)
    canonical_state = os.path.realpath(os.path.abspath(state_dir))
    recovered = _m_commands_budgets.recover_budget_amendment_journal(contract_path, canonical_state, new_contract_bytes, new_digest)
    if recovered is not None:
        return recovered
    state_path = os.path.join(canonical_state, "state.json")
    old_contract_path = os.path.join(canonical_state, "contract.json")
    with open(state_path, "rb") as stream:
        old_state_bytes = stream.read()
    with open(old_contract_path, "rb") as stream:
        old_contract_bytes = stream.read()
    state = json.loads(old_state_bytes.decode("utf-8"))
    if state.get("schema_version") != _m_runtime.SCHEMA_VERSION:
        raise _m_errors.ContractError("budget amendment supports only schema 2 runs")
    if state.get("contract_sha256") != hashlib.sha256(old_contract_bytes).hexdigest():
        raise _m_errors.DeliveryError("saved state and contract digests differ before budget amendment")
    if state.get("repository") != new_contract["repository"]:
        raise _m_errors.ContractError("budget amendment cannot change the repository")
    eligible = state.get("status") == "blocked_budget" \
        or state.get("status") == "needs_input" and state.get("pending_owner_action", {}).get("kind") == "invalid_controller_decision" \
        or state.get("status") == "failed" and _m_commands_budgets.legacy_budget_failure(canonical_state)
    if not eligible:
        raise _m_errors.ContractError("only a blocked-budget run (including a legacy budget-failed run) can be amended")
    if state.get("phase") in ("completed", "applying", "initializing", "failed") \
            or state.get("status") == "completed":
        raise _m_errors.ContractError("budget amendment is unsafe in the saved phase")
    unresolved = [item for item in state.get("intents", [])
                  if item.get("status") in ("intended", "started", "reconciliation_required")]
    if unresolved:
        raise _m_errors.DeliveryError("budget amendment requires reconciliation of unresolved external intents first")
    old_contract = _m_contract.validate_contract(json.loads(old_contract_bytes.decode("utf-8")),
                                     _m_sources.original_contract_base_dir(state, canonical_state),
                                     enforce_reviewer_floor=False)
    changes = _m_commands_budgets.compare_amended_budgets(old_contract, new_contract)

    instance = _m_factory.make_delivery(contract_path, canonical_state, confirmed_sha256)
    instance.prepare_homes()
    instance.verify_budget_amendment_safety(state)

    new_state = copy.deepcopy(state)
    new_state.update({"contract_path": contract_path, "contract_sha256": new_digest,
                      "plugin_version": _m_runtime.VERSION, "status": "ready", "pending_owner_action": None,
                      "updated_at": _m_runtime.utcnow()})
    if "wall_seconds" in changes:
        old_deadline = datetime.datetime.fromisoformat(state["wall_deadline_at"])
        candidate = datetime.datetime.now(datetime.timezone.utc) + datetime.timedelta(
            seconds=new_contract["budgets"]["wall_seconds"])
        new_state["wall_deadline_at"] = max(old_deadline, candidate).isoformat()
        if (state.get("policies") or {}).get("active_wall_clock"):
            new_state["active_clock_resumed_at"] = None

    home = pwd.getpwuid(os.getuid()).pw_dir
    locks = os.path.join(home, ".local", "state", "supervised-delivery", "locks")
    os.makedirs(locks, mode=0o700, exist_ok=True)
    identity = hashlib.sha256(state["repository"].encode("utf-8", "surrogateescape")).hexdigest()
    with _m_files.FileLock(os.path.join(locks, identity + ".lock")):
        with _m_files.FileLock(os.path.join(canonical_state, "run.lock")):
            if _m_files.sha256_file(state_path) != hashlib.sha256(old_state_bytes).hexdigest() \
                    or _m_files.sha256_file(old_contract_path) != hashlib.sha256(old_contract_bytes).hexdigest():
                raise _m_errors.DeliveryError("saved run changed during budget amendment; inspect and retry against current state")
            instance.verify_budget_amendment_safety(state)
            directory = os.path.join(canonical_state, "budget-amendments", new_digest)
            os.makedirs(directory, mode=0o700, exist_ok=True)
            journal_path = os.path.join(directory, "journal.json")
            journal = _m_files.load_json(journal_path) if os.path.isfile(journal_path) else None
            if journal is not None and journal.get("new_contract_sha256") == new_digest \
                    and journal.get("status") == "completed":
                new_saved = _m_files.load_json(os.path.join(directory, "new-state.json"))
                if _m_files.sha256_file(state_path) != _m_files.sha256_file(os.path.join(directory, "new-state.json")) \
                        or _m_files.sha256_file(old_contract_path) != new_digest:
                    raise _m_errors.DeliveryError("completed budget amendment journal conflicts with current state")
                instance.state = new_saved
                instance.report()
                return {"amended": True, "idempotent": True, "changes": changes,
                        "contract_sha256": new_digest, "status": new_saved["status"]}

            expected_journal = {"version": 1,
                                "old_state_sha256": hashlib.sha256(old_state_bytes).hexdigest(),
                                "old_contract_sha256": hashlib.sha256(old_contract_bytes).hexdigest(),
                                "new_contract_sha256": new_digest}
            if journal is not None and any(journal.get(key) != value for key, value in expected_journal.items()):
                raise _m_errors.DeliveryError("budget amendment journal conflicts with this owner-confirmed amendment")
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
                            raise _m_errors.DeliveryError(f"budget amendment backup conflicts: {name}")
                else:
                    _m_files.atomic_write_noreplace(path, data.decode("utf-8"))
            new_state_path = os.path.join(directory, "new-state.json")
            if os.path.isfile(new_state_path):
                if _m_files.load_json(new_state_path) != new_state:
                    raise _m_errors.DeliveryError("budget amendment new-state backup conflicts")
            else:
                _m_files.atomic_write_noreplace(new_state_path, _m_runtime.json_text(new_state))
            journal = dict(expected_journal)
            journal.update({"status": "prepared", "created_at": _m_runtime.utcnow(), "changes": changes,
                            "new_state_sha256": _m_files.sha256_file(new_state_path)})
            _m_files.atomic_json(journal_path, journal)
            _m_files.atomic_write(state_path, _m_runtime.json_text(_m_files.load_json(new_state_path)))
            _m_files.atomic_write(old_contract_path, new_contract_bytes.decode("utf-8"))
            journal["status"] = "completed"
            journal["completed_at"] = _m_runtime.utcnow()
            _m_files.atomic_json(journal_path, journal)
            instance.state = _m_files.load_json(new_state_path)
            instance.event("budgets_amended", changes=changes, contract_sha256=new_digest)
            for intent in instance.state.get("intents", []):
                _m_usage.record_usage_profile(instance.state["run_id"], intent)
            instance.report()
            return {"amended": True, "idempotent": False, "changes": changes,
                    "contract_sha256": new_digest, "status": instance.state["status"]}
