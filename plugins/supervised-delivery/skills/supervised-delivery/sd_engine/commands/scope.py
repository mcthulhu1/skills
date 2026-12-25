"""Scope approval, matrix approval and source refresh owner commands."""

import copy
import os
import sys

_m_commands_scope = sys.modules[__name__]
from sd_engine import contract as _m_contract
from sd_engine import errors as _m_errors
from sd_engine import files as _m_files
from sd_engine import matrix as _m_matrix
from sd_engine import runtime as _m_runtime
from sd_engine import scope as _m_scope
from sd_engine import single as _m_single
from sd_engine import snapshots as _m_snapshots
from sd_engine import sources as _m_sources
from sd_engine import workspace as _m_workspace



def _scope_eligible(state, expansion, rebaseline=False):
    if not expansion:
        if state.get("phase") == "awaiting_scope":
            return True
        action = state.get("pending_owner_action") or {}
        if state.get("phase") == "awaiting_owner" and action.get("kind") in (
                "scope_approval", "discovery_blocked", "baseline_checks_red",
                "phase0_blocked", "scope_commit_title_invalid"):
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


def matrix_approval_action(canonical_state, scope_file_real, confirm_sha256=None, dry_run=False, contract=None):
    state_path = os.path.join(canonical_state, "state.json")
    initial = _m_files.load_json(state_path)

    def build_for(state):
        pend = state.get("pending_owner_action") or {}
        eligible = state.get("status") == "awaiting_owner" and pend.get("kind") == "matrix_approval"
        if not eligible:
            raise _m_errors.ContractError("approve-scope for matrix_approval requires a pending matrix_approval owner stop")
        doc = _m_files.load_json(scope_file_real)
        if not isinstance(doc, dict) or set(doc) - {"contract_matrix"}:
            raise _m_errors.ContractError("matrix approval file accepts only optional contract_matrix key")
        raw_rows = doc.get("contract_matrix", state.get("contract_matrix") or [])
        rows = _m_matrix.normalize_matrix_rows(raw_rows, inventory=None, require_repos=False)
        if not rows:
            raise _m_errors.ContractError("matrix approval requires at least one approved matrix row")
        matrix_sha = _m_files.canonical_digest(rows)
        scope_sha = _m_files.canonical_digest({"kind": "matrix_approval", "matrix_sha256": matrix_sha,
                                      "gate_id": pend.get("gate_id")})
        return rows, matrix_sha, scope_sha

    rows, matrix_sha, scope_sha = build_for(initial)
    if confirm_sha256 is None or dry_run:
        return {"applied": False, "dry_run": True, "scope_sha256": scope_sha, "matrix_sha256": matrix_sha,
                "contract_matrix": rows, "phase": initial.get("phase")}
    with _m_files.FileLock(os.path.join(canonical_state, "run.lock")):
        state = _m_files.load_json(state_path)
        rows, matrix_sha, scope_sha = build_for(state)
        if confirm_sha256 != scope_sha:
            raise _m_errors.ContractError("matrix approval sha256 does not match --confirm-scope-sha256; re-run dry-run")
        state["contract_matrix"] = rows
        _m_files.atomic_json(os.path.join(canonical_state, "contract-matrix.json"), rows)
        checkpoint = state.pop("matrix_gate_checkpoint", None)
        if checkpoint is not None:
            checkpoint = copy.deepcopy(checkpoint)
            state["checkpoints"].append(checkpoint)
            state["current_checkpoint"] = checkpoint["number"]
            state["pending_instruction"] = checkpoint["instruction"]
        state["pending_correction"] = None
        state["active_attempt"] = None
        state["pending_owner_action"] = None
        state["status"] = "ready"
        state["phase"] = "executor"
        state["matrix_gate_done"] = True
        state["matrix_gate_feedback"] = None
        state.setdefault("matrix_approval_history", []).append(
            {"matrix_sha256": matrix_sha, "at": _m_runtime.utcnow(), "rows": len(rows)})
        state["updated_at"] = _m_runtime.utcnow()
        _m_files.atomic_json(state_path, state)
        _m_files.append_json(os.path.join(canonical_state, "events.jsonl"),
                    {"time": _m_runtime.utcnow(), "kind": "matrix_approved", "matrix_sha256": matrix_sha})
    return {"applied": True, "dry_run": False, "scope_sha256": scope_sha, "matrix_sha256": matrix_sha,
            "phase": "executor", "status": "ready"}


def scope_action(state_dir, scope_file, confirm_sha256=None, dry_run=False, expansion=False,
                 request_id=None, confirm_request_sha256=None):
    canonical_state = os.path.realpath(os.path.abspath(os.path.expanduser(state_dir)))
    state_path = os.path.join(canonical_state, "state.json")
    if not os.path.isfile(state_path):
        raise _m_errors.ContractError(f"state.json is missing in {canonical_state}")
    if not scope_file:
        raise _m_errors.ContractError("scope_file or delta_file is required")
    saved_contract = _m_files.load_json(os.path.join(canonical_state, "contract.json"))
    contract = _m_contract.validate_contract(
        saved_contract, _m_sources.original_contract_base_dir(_m_files.load_json(state_path), canonical_state),
        enforce_reviewer_floor=False)
    scope_file_real = os.path.realpath(os.path.abspath(os.path.expanduser(scope_file)))
    if not contract.get("workspace_root"):
        return _m_commands_scope.matrix_approval_action(canonical_state, scope_file_real, confirm_sha256, dry_run, contract)
    ws_root = contract["workspace_root"]
    ws_cfg = contract["workspace_config"]
    check_ids = {c["id"] for c in contract["definition_of_done"]["checks"]}
    scope_doc = _m_files.load_json(scope_file_real)
    rebaseline_req = bool(scope_doc.get("rebaseline", False))

    def build_for(current_state):
        pend = current_state.get("pending_owner_action") or {}
        if current_state.get("phase0_pipeline_version") == 2 and not expansion \
                and current_state.get("chief_acceptance") and pend.get("kind") != "phase0_blocked":
            acc = current_state["chief_acceptance"]
            impact_file = os.path.join(canonical_state, "impact-map.json")
            matrix_file = os.path.join(canonical_state, "contract-matrix.json")
            disk_map = _m_files.load_json(impact_file) if os.path.isfile(impact_file) else None
            disk_matrix = _m_files.load_json(matrix_file) if os.path.isfile(matrix_file) else None
            if disk_map is None or disk_matrix is None \
                    or _m_files.canonical_digest(disk_map) != acc.get("map_sha256") \
                    or _m_files.canonical_digest(current_state.get("contract_matrix") or []) != acc.get("matrix_sha256") \
                    or _m_files.canonical_digest(disk_matrix) != acc.get("matrix_sha256"):
                raise _m_errors.ContractError("impact map or contract matrix changed after chief acceptance; "
                                    "chief acceptance invalidated and approval refused")
        inventory = _m_scope.scan_workspace_inventory(ws_root, ws_cfg["repo_scan_depth"], ws_cfg)
        state_view = dict(current_state, workspace_root=ws_root, state_dir=canonical_state)
        built = _m_scope.build_normalized_scope(scope_doc, state_view, inventory, ws_cfg, check_ids, expansion=expansion,
                                       declared_checks=contract["definition_of_done"]["checks"])
        return built, inventory

    def request_info_for(current_state, built_sha):
        pend = current_state.get("pending_owner_action") or {}
        rid = _m_scope._expansion_request_id(pend)
        return rid, _m_files.canonical_digest({"request_id": rid, "scope_sha256": built_sha})

    def check_eligibility(st):
        if expansion and request_id is not None:
            pend = st.get("pending_owner_action") or {}
            if pend.get("kind") == "scope_expansion" and _m_scope._expansion_request_id(pend) != request_id:
                raise _m_errors.ContractError("request_id does not match the pending scope_expansion request")
        return _m_commands_scope._scope_eligible(st, expansion, rebaseline=rebaseline_req)

    initial_state = _m_files.load_json(state_path)
    if not check_eligibility(initial_state):
        raise _m_errors.ContractError(f"approve-scope cannot run in phase={initial_state.get('phase')} "
                            f"status={initial_state.get('status')} (expansion={expansion})")

    has_confirm = confirm_sha256 is not None or (expansion and confirm_request_sha256 is not None)
    if not has_confirm or dry_run:
        built, _inventory = build_for(initial_state)
        result = _m_commands_scope._scope_summary(built, expansion, applied=False)
        result.update({"scope": built["scope"], "scope_version": built["scope_version"],
                       "contract_matrix_sha256": built.get("contract_matrix_sha256"),
                       "matrix_path": os.path.join(canonical_state, "contract-matrix.json")})
        if expansion:
            rid, req_sha = request_info_for(initial_state, built["scope_sha256"])
            result.update({"request_id": rid, "request_sha256": req_sha})
        return result

    with _m_files.FileLock(os.path.join(canonical_state, "run.lock")):
        state = _m_files.load_json(state_path)
        if not check_eligibility(state):
            raise _m_errors.ContractError("run state changed before scope approval; re-run dry-run")
        built, inventory = build_for(state)
        if expansion:
            _rid, req_sha = request_info_for(state, built["scope_sha256"])
            if confirm_request_sha256 is not None and confirm_request_sha256 != req_sha:
                raise _m_errors.ContractError("request sha256 mismatch; re-run approve-scope-expansion dry-run")
            if confirm_sha256 is not None and confirm_sha256 != built["scope_sha256"]:
                raise _m_errors.ContractError("scope sha256 does not match --confirm-scope-sha256; re-run dry-run")
        elif confirm_sha256 != built["scope_sha256"]:
            raise _m_errors.ContractError("scope sha256 does not match --confirm-scope-sha256; re-run approve-scope dry-run")
        was_expansion = expansion and bool(state.get("scope_ever_approved"))
        state["scope"] = built["scope"]
        state["generated_checks"] = built.get("generated_checks") or []
        state["scope_version"] = built["scope_version"]
        state["assumptions"] = built["assumptions"]
        state["spec_item_coverage"] = built["spec_item_coverage"]
        state["spec_gap_policy"] = built["spec_gap_policy"]
        state["coverage_notes"] = built["coverage_notes"]
        state["inventory"] = inventory
        if built.get("contract_matrix") is not None:
            state["contract_matrix"] = built["contract_matrix"]
            _m_files.atomic_json(os.path.join(canonical_state, "contract-matrix.json"), built["contract_matrix"])
        state["rebaseline_requested"] = built["rebaseline"]
        state["scope_ever_approved"] = True
        if state.get("phase0_pipeline_version") == 2 and not expansion:
            state["confirmed_examples"] = built["confirmed_examples"]
            state["question_dispositions"] = built["question_dispositions"]
            state["deferred_row_ids"] = built["deferred_row_ids"]
            state["owner_matrix_diff"] = built["owner_matrix_diff"]
            state["owner_approval_digest"] = built["owner_approval_digest"]
            state["accepted_phase0_findings"] = built.get("accepted_findings") or []
            state.pop("example_corrections_disagreement", None)
            if ((state.get("pending_owner_action") or {}).get("kind")) == "phase0_blocked":
                state["owner_phase0_override"] = {"scope_sha256": built["scope_sha256"], "at": _m_runtime.utcnow()}
            _m_files.atomic_json(os.path.join(canonical_state, "confirmed-examples.json"), built["confirmed_examples"])
            state["baseline_checks_done"] = False
        state["pending_owner_action"] = None
        state["status"] = "ready"
        state["phase"] = "preflight_scope"
        if not was_expansion:
            state["pending_correction"] = None
        state["updated_at"] = _m_runtime.utcnow()
        _m_files.atomic_json(state_path, state)
        _m_files.append_json(os.path.join(canonical_state, "events.jsonl"),
                    {"time": _m_runtime.utcnow(), "kind": "scope_expansion_approved" if was_expansion else "scope_approved",
                     "scope_version": state["scope_version"], "scope_sha256": built["scope_sha256"]})
    result = _m_commands_scope._scope_summary(built, expansion, applied=True)
    result["phase"] = "preflight_scope"
    result["scope_version"] = state["scope_version"]
    result["contract_matrix_sha256"] = built.get("contract_matrix_sha256")
    result["matrix_path"] = os.path.join(canonical_state, "contract-matrix.json")
    if expansion:
        result["request_id"] = _rid
        result["request_sha256"] = req_sha
    return result


def refresh_sources_action(state_dir, confirm_sha256=None, dry_run=False):
    canonical_state = os.path.realpath(os.path.abspath(os.path.expanduser(state_dir)))
    state_path = os.path.join(canonical_state, "state.json")
    if not os.path.isfile(state_path):
        raise _m_errors.ContractError(f"state.json is missing in {canonical_state}")
    saved_contract_path = os.path.join(canonical_state, "contract.json")
    initial = _m_files.load_json(state_path)
    base_dir = _m_sources.original_contract_base_dir(initial, os.path.dirname(saved_contract_path))
    contract = _m_contract.validate_contract(_m_files.load_json(saved_contract_path), base_dir, enforce_reviewer_floor=False)
    is_ws = bool(contract.get("workspace_root"))
    ws_root = contract.get("workspace_root")

    def compute_digest(state):
        return _m_files.canonical_digest({"state_updated_at": state.get("updated_at"),
                                 "spec_version_next": int(state.get("spec_version") or 1) + 1,
                                 "contract_sha256": state.get("contract_sha256")})

    if initial.get("status") in ("completed", "failed"):
        raise _m_errors.ContractError("cannot refresh sources on a completed or failed run")
    if confirm_sha256 is None or dry_run:
        return {"applied": False, "dry_run": True, "refresh_sha256": compute_digest(initial),
                "current_spec_version": initial.get("spec_version")}

    with _m_files.FileLock(os.path.join(canonical_state, "run.lock")):
        state = _m_files.load_json(state_path)
        if state.get("status") in ("completed", "failed"):
            raise _m_errors.ContractError("cannot refresh sources on a completed or failed run")
        if compute_digest(state) != confirm_sha256:
            raise _m_errors.ContractError("refresh sha256 does not match current state; re-run refresh-sources dry-run")
        if is_ws:
            probe = object.__new__(_m_workspace.WorkspaceDelivery)
            probe.state = state
            probe.workspace_root = ws_root
            probe.state_dir = canonical_state
            probe._repo_exclusions_cache = {}
            probe.baseline = _m_files.load_json(os.path.join(canonical_state, "baseline.json")) \
                if os.path.isfile(os.path.join(canonical_state, "baseline.json")) else {}
            for repo_rel in list((state.get("repo_baselines_meta") or {}).keys()):
                base_snap = probe._baseline_snapshot_for(repo_rel)
                cur_snap = probe._repo_snapshot(repo_rel)
                changed = [p for p in _m_snapshots.changed_paths(base_snap, cur_snap)
                           if (cur_snap.get(p) or base_snap.get(p) or {}).get("type") != "dir"]
                if changed:
                    raise _m_errors.ContractError(f"cannot refresh sources: repository {repo_rel} already has workspace changes "
                                        f"since run baseline ({len(changed)} files); owner edits must be protected")

        adapter_specs, adapter_records = _m_sources.ingest_sources(
            contract.get("sources") or [], base_dir, canonical_state,
            contract["authorized_external_actions"])
        legacy_specs = _m_sources.load_spec_sources(contract.get("spec_paths") or [], base_dir)
        state["spec_sources"] = legacy_specs + adapter_specs
        state["spec_source_records"] = _m_sources.legacy_spec_records(legacy_specs) + adapter_records
        prev_spec_version = int(state.get("spec_version") or 1)
        state["spec_version"] = prev_spec_version + 1
        if is_ws:
            rule_sources = _m_sources.ingest_rule_sources(contract["workspace_config"]["rule_files"], ws_root)
            old_map_path = os.path.join(canonical_state, "impact-map.json")
            if os.path.isfile(old_map_path):
                history_dir = os.path.join(canonical_state, "impact-history")
                os.makedirs(history_dir, mode=0o700, exist_ok=True)
                _m_files.atomic_json(os.path.join(history_dir, f"impact-map-spec-{prev_spec_version}.json"),
                            _m_files.load_json(old_map_path))
            state["rule_sources"] = rule_sources
            state["inventory"] = _m_scope.scan_workspace_inventory(ws_root, contract["workspace_config"]["repo_scan_depth"],
                                                          contract["workspace_config"])
            for key in ("scope", "assumptions", "spec_gaps", "spec_item_coverage", "impact_map", "contract_matrix",
                        "repo_baselines_meta", "repo_git_baselines", "repo_secret_ledgers", "repo_secret_paths",
                        "repo_progress", "repo_executor_sessions", "repo_executor_started",
                        "repo_clean_executor_tree", "active_attempt", "check_results_latest",
                        "coverage_table", "handover_table", "last_executor_lanes", "review_bases",
                        "publish_passes", "publish_queue", "published_versions"):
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
            state.update({"phase0_step": "analysts", "analyst_lanes": {}, "analyst_lane_shares": None,
                          "analyst_lane_generations": {}, "analyst_lane_feedback": {},
                          "analyst_lane_protocol_failures": {}, "analyst_merge_protocol_failures": {},
                          "architect_turn1": None, "architect_session_id": None,
                          "architect_t2_protocol_attempts": {}, "architect_t2_last_feedback": None,
                          "chief_protocol_attempts": {}, "chief_acceptance": None, "baseline_checks_done": False,
                          "phase0_examples": [], "phase0_correction_rounds": 0, "phase0_rereview_note": None,
                          "not_implemented_blocks": [], "cross_lane_notes": [], "phase0_gaps_detail": []})
            _m_files.atomic_json(os.path.join(canonical_state, "baseline.json"), {})
            state["pending_owner_action"] = None
            state["phase"] = "discover"
            state["status"] = "ready"
        else:
            work_copy = os.path.join(canonical_state, "workspace")
            baseline_path = os.path.join(canonical_state, "baseline.json")
            if os.path.isdir(work_copy) and os.path.isfile(baseline_path):
                legacy_probe = object.__new__(_m_single.Delivery)
                legacy_probe.state_dir = canonical_state
                legacy_probe.contract = contract
                legacy_probe.state = state
                legacy_probe._exclusions_cache = None
                legacy_probe._tracked_paths_cache = None
                legacy_probe._baseline_paths_cache = None
                legacy_probe._ignore_decisions_cache = None
                base_snap = _m_files.load_json(baseline_path)
                cur_snap = legacy_probe.snapshot_for(work_copy)
                edited = [p for p in _m_snapshots.changed_paths(base_snap, cur_snap)
                          if (cur_snap.get(p) or base_snap.get(p) or {}).get("type") != "dir"]
                if edited:
                    raise _m_errors.ContractError(f"cannot refresh sources: workspace copy already has {len(edited)} changed files")
            state["legacy_sources_ingested"] = True
        state["updated_at"] = _m_runtime.utcnow()
        _m_files.atomic_json(state_path, state)
        _m_files.append_json(os.path.join(canonical_state, "events.jsonl"),
                    {"time": _m_runtime.utcnow(), "kind": "sources_refreshed", "spec_version": state["spec_version"]})
    return {"applied": True, "dry_run": False, "spec_version": state["spec_version"],
            "refresh_sha256": confirm_sha256}
