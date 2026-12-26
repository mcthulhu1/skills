"""Publish owner command and coverage notes recording."""

import copy
import json
import os

from sd_engine import contract as _m_contract
from sd_engine import errors as _m_errors
from sd_engine import evidence as _m_evidence
from sd_engine import factory as _m_factory
from sd_engine import files as _m_files
from sd_engine import gitrepo as _m_gitrepo
from sd_engine import matrix as _m_matrix
from sd_engine import runtime as _m_runtime
from sd_engine import scope as _m_scope
from sd_engine import sources as _m_sources
from sd_engine import workspace as _m_workspace



def pend_resume_phase(initial, state):
    pend = (initial.get("pending_owner_action") or {}).get("resume_phase") \
        or (state.get("pending_owner_action") or {}).get("resume_phase")
    return pend or (state.get("phase") if state.get("phase") not in ("awaiting_owner", "awaiting_scope") else None)


def record_publish_action(state_dir, repo, artifact_version, confirm_sha256=None, dry_run=False, apply=False):
    canonical_state = os.path.realpath(os.path.abspath(os.path.expanduser(state_dir)))
    state_path = os.path.join(canonical_state, "state.json")
    if not os.path.isfile(state_path):
        raise _m_errors.ContractError(f"state.json is missing in {canonical_state}")
    if not isinstance(artifact_version, str) or not artifact_version.strip() \
            or "\n" in artifact_version or "\r" in artifact_version or len(artifact_version) > 128:
        raise _m_errors.ContractError("artifact-version must be a single-line non-empty string of at most 128 characters")
    artifact_version = artifact_version.strip()
    initial = _m_files.load_json(state_path)
    saved_contract_path = os.path.join(canonical_state, "contract.json")
    contract = _m_contract.validate_contract(_m_files.load_json(saved_contract_path),
                                 _m_sources.original_contract_base_dir(initial, canonical_state),
                                 enforce_reviewer_floor=False)
    if not contract.get("workspace_root"):
        raise _m_errors.ContractError("record-publish is only for workspace_root runs")
    ws_root = contract["workspace_root"]
    ws_cfg = contract["workspace_config"]
    inventory = _m_scope.scan_workspace_inventory(ws_root, ws_cfg["repo_scan_depth"], ws_cfg)
    repo_rel = _m_runtime.resolve_repo_name(repo, inventory) or repo
    scope_entry = next((r for r in (initial.get("scope") or {}).get("repos") or [] if r["repo"] == repo_rel), None)
    if scope_entry is None:
        raise _m_errors.ContractError(f"repo is outside approved scope: {repo}")

    probe = object.__new__(_m_workspace.WorkspaceDelivery)
    probe.workspace_root = ws_root
    probe.state_dir = canonical_state
    probe.contract = contract
    probe._repo_exclusions_cache = {}
    probe._review_snap_cache = {}

    def evaluate(st):
        passes = st.get("publish_passes") or {}
        pass_record = passes.get(repo_rel)
        if not pass_record:
            raise _m_errors.ContractError(f"no reviewed publish pass for {repo_rel}")
        matches, mismatches = probe._publish_content_matches_review(repo_rel, pass_record)
        digest_payload = {"repo": repo_rel, "artifact_version": artifact_version,
                          "evidence_sha256": pass_record.get("evidence_sha256"),
                          "reviewed_tree_sha256": pass_record.get("repo_tree_sha256")}
        digest = _m_files.canonical_digest(digest_payload)
        pend = st.get("pending_owner_action") or {}
        in_items = any(b.get("kind") == "publish_required" and b.get("repo") == repo_rel
                       for b in (st.get("open_blockers") or []) if isinstance(b, dict))
        eligible = st.get("status") == "awaiting_owner" and (
            (pend.get("kind") == "publish_required" and pend.get("repo") == repo_rel)
            or (pend.get("is_blocker_collection") and in_items))
        last = st.get("last_recorded_publish") or {}
        idempotent_replay = bool(last and last.get("publish_sha256") == digest
                                 and last.get("repo") == repo_rel
                                 and last.get("artifact_version") == artifact_version)
        return matches, mismatches, digest, eligible, idempotent_replay

    initial_eval = evaluate(initial)
    if initial_eval[4] and (apply or confirm_sha256 is None or confirm_sha256 == initial_eval[2]):
        if dry_run or (confirm_sha256 is None and not apply):
            return {"applied": False, "idempotent": True, "dry_run": True,
                    "publish_sha256": initial_eval[2], "repo": repo_rel,
                    "artifact_version": artifact_version, "content_matches_review": initial_eval[0]}
        return {"applied": True, "idempotent": True, "dry_run": False,
                "publish_sha256": initial_eval[2], "repo": repo_rel,
                "artifact_version": artifact_version, "content_matches_review": True}
    if not initial_eval[3]:
        raise _m_errors.ContractError("record-publish requires the matching pending publish_required owner stop")

    if dry_run or (confirm_sha256 is None and not apply):
        return {"applied": False, "dry_run": True, "publish_sha256": initial_eval[2], "repo": repo_rel,
                "artifact_version": artifact_version, "content_matches_review": initial_eval[0],
                "mismatches": initial_eval[1][:20]}

    with _m_files.FileLock(os.path.join(canonical_state, "run.lock")):
        state = _m_files.load_json(state_path)
        matches, mismatches, digest, eligible, _ = evaluate(state)
        if not eligible:
            raise _m_errors.ContractError("run state changed before record-publish; re-run dry-run")
        if not apply and confirm_sha256 != digest:
            raise _m_errors.ContractError("publish sha256 mismatch; re-run record-publish dry-run")
        instance = _m_factory.make_delivery(saved_contract_path, canonical_state, state.get("contract_sha256"))
        instance.state = state
        instance.baseline = _m_files.load_json(instance.baseline_path) if os.path.isfile(instance.baseline_path) else {}
        instance._review_snap_cache = {}
        checkpoint = next((c for c in state["checkpoints"] if c["number"] == state.get("current_checkpoint")),
                          (state["checkpoints"][-1] if state.get("checkpoints") else None))
        if not matches:
            instance._baseline_repo(scope_entry)
            _m_files.atomic_json(instance.baseline_path, instance.baseline)
            state.setdefault("repo_progress", {})[repo_rel] = {"status": "pending"}
            state["publish_queue"] = [r for r in (state.get("publish_queue") or []) if r != repo_rel]
            remaining = [b for b in (state.get("open_blockers") or [])
                         if not (b.get("kind") == "publish_required" and b.get("repo") == repo_rel)]
            state["open_blockers"] = remaining
            if remaining and (state.get("policies") or {}).get("independent_blockers"):
                state["pending_owner_action"] = _m_scope.open_blockers_owner_action(remaining)
                state["status"] = "awaiting_owner"
            else:
                state["pending_owner_action"] = None
                state["status"] = "ready"
            correction = ("Owner-committed publish content does not match the reviewed tree for "
                          f"{repo_rel}: " + json.dumps(mismatches[:10])
                          + ". Restore the reviewed change and let checks and external review run again.")
            instance.reject_workspace_attempt(
                checkpoint, correction, "publish_content_mismatch", [repo_rel],
                (state.get("active_attempt") or {}).get("evidence"),
                (state.get("active_attempt") or {}).get("evidence_sha256"), keep_mode_for_wave=True)
            return {"applied": True, "idempotent": False, "dry_run": False, "publish_sha256": digest,
                    "repo": repo_rel, "artifact_version": artifact_version,
                    "content_matches_review": False, "routed_to": "correction_and_review",
                    "status": instance.state["status"]}

        instance._baseline_repo(scope_entry)
        _m_files.atomic_json(instance.baseline_path, instance.baseline)
        head_sha = _m_gitrepo.repo_head_commit(os.path.realpath(os.path.join(ws_root, repo_rel)))
        pass_record = state["publish_passes"][repo_rel]
        pass_record.update({"published": True, "artifact_version": artifact_version,
                            "published_head": head_sha, "published_at": _m_runtime.utcnow()})
        state.setdefault("published_versions", {})[repo_rel] = artifact_version
        state["publish_queue"] = [r for r in (state.get("publish_queue") or []) if r != repo_rel]
        state.setdefault("repo_progress", {})[repo_rel] = {
            "status": "completed",
            "summary": (f"Published {repo_rel} artifact version {artifact_version} in owner commit {head_sha}; "
                        f"externally reviewed before publication (evidence {pass_record.get('evidence_sha256')})."),
            "artifact_version": artifact_version, "publish_commit": head_sha}
        state["last_recorded_publish"] = {"repo": repo_rel, "artifact_version": artifact_version,
                                          "publish_sha256": digest}
        if (state.get("policies") or {}).get("independent_blockers") and state.get("open_blockers"):
            remaining = [b for b in state["open_blockers"]
                         if not (b.get("kind") == "publish_required" and b.get("repo") == repo_rel)]
            state["open_blockers"] = remaining
            state["publish_queue"] = sorted(b["repo"] for b in remaining if b.get("kind") == "publish_required")
            if remaining:
                state["pending_owner_action"] = _m_scope.open_blockers_owner_action(remaining)
                state["status"] = "awaiting_owner"
                state["phase"] = pend_resume_phase(initial, state) or "plan"
                state["active_attempt"] = None
            else:
                state["pending_owner_action"] = None
                state["status"] = "ready"
                if state.get("correction_by_repo"):
                    _m_scope.apply_decision_correction_state(state)
                else:
                    state["phase"] = "plan"
                    state["active_attempt"] = None
        elif state["publish_queue"]:
            nxt = sorted(state["publish_queue"])[0]
            nxt_entry = next(r for r in state["scope"]["repos"] if r["repo"] == nxt)
            nxt_pass = state["publish_passes"][nxt]
            state["pending_owner_action"] = {
                "kind": "publish_required", "repo": nxt, "files": nxt_pass["files"],
                "commit_title": nxt_entry.get("commit_title") or f"Publish {nxt}",
                "reviewed_evidence_sha256": nxt_pass.get("evidence_sha256"),
                "reviewed_tree_sha256": nxt_pass.get("repo_tree_sha256")}
            state["phase"] = "awaiting_owner"
            state["status"] = "awaiting_owner"
        else:
            state["pending_owner_action"] = None
            state["status"] = "ready"
            if state.get("correction_by_repo"):
                _m_scope.apply_decision_correction_state(state)
            else:
                state["phase"] = "plan"
                state["active_attempt"] = None
        state["updated_at"] = _m_runtime.utcnow()
        _m_files.atomic_json(state_path, state)
        _m_files.append_json(os.path.join(canonical_state, "events.jsonl"),
                    {"time": _m_runtime.utcnow(), "kind": "publish_recorded", "repo": repo_rel,
                     "artifact_version": artifact_version, "publish_sha256": digest})
    return {"applied": True, "idempotent": False, "dry_run": False, "publish_sha256": confirm_sha256,
            "repo": repo_rel, "artifact_version": artifact_version, "content_matches_review": True,
            "status": state["status"], "phase": state["phase"]}


def record_coverage_notes(state_dir, notes_file, confirm_sha256=None, dry_run=False):
    canonical_state = os.path.realpath(os.path.abspath(os.path.expanduser(state_dir)))
    state_path = os.path.join(canonical_state, "state.json")
    if not os.path.isfile(state_path):
        raise _m_errors.ContractError(f"state.json is missing in {canonical_state}")
    saved_contract_path = os.path.join(canonical_state, "contract.json")
    contract = _m_contract.validate_contract(_m_files.load_json(saved_contract_path),
                                 _m_sources.original_contract_base_dir(_m_files.load_json(state_path), canonical_state),
                                 enforce_reviewer_floor=False)
    if not contract.get("workspace_root"):
        raise _m_errors.ContractError("record-coverage-notes is only for workspace_root runs")
    ws_root = contract["workspace_root"]
    ws_cfg = contract["workspace_config"]
    inventory = _m_scope.scan_workspace_inventory(ws_root, ws_cfg["repo_scan_depth"], ws_cfg)
    raw_doc = _m_files.load_json(os.path.realpath(os.path.abspath(os.path.expanduser(notes_file))))
    if not isinstance(raw_doc, dict):
        raise _m_errors.ContractError("coverage notes file must contain a JSON object")

    def build_for(state):
        merged_notes = copy.deepcopy(state.get("coverage_notes") or {})
        if set(raw_doc) & {"coverage_notes", "spec_item_coverage"}:
            raw_notes = raw_doc.get("coverage_notes") or {}
            raw_spec = raw_doc.get("spec_item_coverage")
        else:
            raw_notes = raw_doc
            raw_spec = None
        if not isinstance(raw_notes, dict):
            raise _m_errors.ContractError("coverage_notes must be an object keyed by repo")
        for key, note in raw_notes.items():
            rel = _m_runtime.resolve_repo_name(key, inventory)
            if rel is None or not isinstance(note, dict) or not isinstance(note.get("reason"), str) \
                    or not note["reason"].strip():
                raise _m_errors.ContractError(f"coverage_notes entry needs non-empty reason and valid repo for {key}")
            evidence = note.get("evidence")
            if not isinstance(evidence, list) or not evidence:
                raise _m_errors.ContractError(f"coverage_notes evidence must be a non-empty array for {rel}")
            norm_ev = [_m_evidence.verify_evidence_item(ev, ws_root, inventory, rel,
                                            label=f"coverage_notes[{rel}]") for ev in evidence]
            merged_notes[rel] = {"reason": note["reason"].strip(), "evidence": norm_ev}
        merged_items = state.get("spec_item_coverage") or []
        if raw_spec is not None:
            by_item = {row["item"]: row for row in merged_items}
            for row in raw_spec:
                if not isinstance(row, dict) or not isinstance(row.get("item"), str):
                    raise _m_errors.ContractError("spec_item_coverage rows need an item string")
                by_item[row["item"]] = row
            merged_items = _m_matrix.normalize_spec_item_coverage(list(by_item.values()),
                                                        ws_cfg["required_coverage_spec_items"], inventory)
        merged_notes = {k: merged_notes[k] for k in sorted(merged_notes)}
        payload = {"coverage_notes": merged_notes, "spec_item_coverage": merged_items}
        return {"coverage_notes": merged_notes, "spec_item_coverage": merged_items,
                "notes_sha256": _m_files.canonical_digest(payload)}

    initial = _m_files.load_json(state_path)
    built = build_for(initial)
    if confirm_sha256 is None or dry_run:
        return {"applied": False, "dry_run": True, "notes_sha256": built["notes_sha256"],
                "coverage_notes_repos": sorted(built["coverage_notes"]),
                "spec_item_coverage_count": len(built["spec_item_coverage"])}
    with _m_files.FileLock(os.path.join(canonical_state, "run.lock")):
        state = _m_files.load_json(state_path)
        if state.get("status") == "completed":
            raise _m_errors.ContractError("cannot modify coverage notes of a completed run")
        built = build_for(state)
        if confirm_sha256 != built["notes_sha256"]:
            raise _m_errors.ContractError("coverage notes sha256 mismatch; re-run record-coverage-notes dry-run")
        state["coverage_notes"] = built["coverage_notes"]
        state["spec_item_coverage"] = built["spec_item_coverage"]
        if state.get("status") == "awaiting_owner" \
                and (state.get("pending_owner_action") or {}).get("kind") == "coverage_notes_required":
            state["pending_owner_action"] = None
            state["status"] = "ready"
            state["phase"] = "evaluate"
        state["updated_at"] = _m_runtime.utcnow()
        _m_files.atomic_json(state_path, state)
        _m_files.append_json(os.path.join(canonical_state, "events.jsonl"),
                    {"time": _m_runtime.utcnow(), "kind": "coverage_notes_recorded", "notes_sha256": built["notes_sha256"]})
    return {"applied": True, "dry_run": False, "notes_sha256": built["notes_sha256"],
            "coverage_notes_repos": sorted(built["coverage_notes"])}
