"""Doctor diagnostics report command."""

import os

from sd_engine.adapters import common as _m_adapters_common
from sd_engine import errors as _m_errors
from sd_engine import files as _m_files
from sd_engine import gitrepo as _m_gitrepo



def doctor_report(state_dir):
    canonical_state = os.path.realpath(os.path.abspath(state_dir))
    current = _m_gitrepo.build_identity()
    state_path = os.path.join(canonical_state, "state.json")
    saved = _m_files.load_json(state_path) if os.path.isfile(state_path) else None
    try:
        transition = _m_gitrepo.build_transition(saved.get("build_identity") if saved else None, current)
    except _m_errors.ContractError as exc:
        transition = {"status": "mismatch", "changed": True, "error": str(exc)}
    roles = []
    contract_path = os.path.join(canonical_state, "contract.json")
    if os.path.isfile(contract_path):
        contract = _m_files.load_json(contract_path)
        controller_rows = [("controller", "", contract["controller"])] if contract.get("controller") else []
        arch_rows = [("architect", "", contract["architect"])] if contract.get("architect") else []
        for kind, name, spec in controller_rows + [("executor", "", contract["executor"])] + arch_rows + [
                                    ("reviewer", reviewer["id"], reviewer)
                                    for reviewer in contract["reviewers"]]:
            roles.append({"kind": kind, "name": name, "model": spec["model"],
                          "provider": spec["provider"], "effort": spec.get("effort"),
                          "access_mode": spec.get("access_mode"),
                          "controller_acceptance_mode": spec.get("controller_acceptance_mode"),
                          "review_mode": spec.get("review_mode", "interactive"),
                          "action": _m_adapters_common.role_action(kind, name, spec)})
    return {"status": transition["status"], "current_build": current,
            "saved_build": saved.get("build_identity") if saved else None,
            "transition": transition, "roles": roles,
            "git_status": saved.get("git_status") if saved else None,
            "product_writes": 0, "spawned_roles": 0, "spawned_checks": 0}
