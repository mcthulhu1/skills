"""Phase 0 owner commands: return-phase0, resolve-findings and answer-spec-gap."""

import copy
import os

from sd_engine import errors as _m_errors
from sd_engine import files as _m_files
from sd_engine import matrix as _m_matrix
from sd_engine import runtime as _m_runtime
from sd_engine import scope as _m_scope
from sd_engine import verdicts as _m_verdicts
from sd_engine import disputes as sd_disputes
from sd_engine import spec_gaps as sd_spec_gaps



def return_phase0_action(state_dir, notes_file, confirm_sha256=None, dry_run=False):
    canonical_state = os.path.realpath(os.path.abspath(os.path.expanduser(state_dir)))
    state_path = os.path.join(canonical_state, "state.json")
    if not os.path.isfile(state_path):
        raise _m_errors.ContractError(f"state.json is missing in {canonical_state}")
    notes_path = os.path.realpath(os.path.abspath(os.path.expanduser(notes_file)))
    doc = _m_files.load_json(notes_path)
    if not isinstance(doc, dict):
        raise _m_errors.ContractError("return-phase0 notes file must be a JSON object")
    allowed = {"comments", "notes", "answers", "example_corrections", "partial"}
    if set(doc) - allowed:
        raise _m_errors.ContractError(f"return-phase0 notes has unsupported keys: {sorted(set(doc) - allowed)}")
    for key in ("comments", "notes"):
        val = doc.get(key)
        if val is not None and not (isinstance(val, str) and val.strip()
                                    or isinstance(val, list) and val and all(isinstance(s, str) and s.strip() for s in val)):
            raise _m_errors.ContractError(f"return-phase0 {key} must be a non-empty string or array of non-empty strings")
    if "answers" in doc and (not isinstance(doc["answers"], list) or not doc["answers"]):
        raise _m_errors.ContractError("return-phase0 answers must be a non-empty array when present")
    if "partial" in doc and type(doc["partial"]) is not bool:
        raise _m_errors.ContractError("return-phase0 partial must be a boolean when present")
    if not any(doc.get(k) for k in ("comments", "notes", "answers", "example_corrections")):
        raise _m_errors.ContractError("return-phase0 notes must contain comments, notes, answers or example_corrections")

    def digest_for(state):
        seq = len(state.get("phase0_owner_returns") or []) + 1
        return _m_files.canonical_digest({"kind": "return-phase0", "return_seq": seq, "notes": verbatim_notes,
                                 "acceptance_digest": (state.get("chief_acceptance") or {}).get("digest")})

    if "example_corrections" in doc and doc["example_corrections"] is not None:
        ec_raw = doc["example_corrections"]
        if not isinstance(ec_raw, list) or not ec_raw:
            raise _m_errors.ContractError("return-phase0 example_corrections must be a non-empty array when present")
        norm_ec = []
        for item in ec_raw:
            if not isinstance(item, dict):
                raise _m_errors.ContractError("each example_corrections item must be an object with id or example_id")
            ex_ref = item.get("id") or item.get("example_id")
            if not isinstance(ex_ref, str) or not ex_ref.strip():
                raise _m_errors.ContractError("each example_corrections item requires non-empty id (or example_id)")
            norm_item = {k: copy.deepcopy(v) for k, v in item.items() if k != "example_id"}
            norm_item["id"] = ex_ref.strip()
            if len(norm_item) <= 1:
                raise _m_errors.ContractError(f"example_corrections item {ex_ref} must include correction fields "
                                    "(expected, inputs and/or reasoning)")
            norm_ec.append(norm_item)
        doc["example_corrections"] = norm_ec
    verbatim_notes = copy.deepcopy(doc)

    def check_eligible(state):
        pend = state.get("pending_owner_action") or {}
        if state.get("phase0_pipeline_version") != 2 or state.get("status") != "awaiting_owner" \
                or pend.get("kind") not in ("scope_approval", "phase0_blocked"):
            raise _m_errors.ContractError("return-phase0 requires a pending Phase 0 scope_approval or phase0_blocked owner stop")
        ec_items = doc.get("example_corrections") or []
        if ec_items:
            known_ex = {e.get("id") for e in (state.get("phase0_examples") or []) if isinstance(e, dict)}
            bad_ex = [it["id"] for it in ec_items if it["id"] not in known_ex]
            if bad_ex:
                raise _m_errors.ContractError(f"example_corrections references unknown Phase 0 example IDs: {bad_ex}")

    initial = _m_files.load_json(state_path)
    check_eligible(initial)
    ret_sha = digest_for(initial)
    seq = len(initial.get("phase0_owner_returns") or []) + 1
    if confirm_sha256 is None or dry_run:
        return {"applied": False, "dry_run": True, "return_sha256": ret_sha,
                "notes": verbatim_notes, "return_seq": seq}

    with _m_files.FileLock(os.path.join(canonical_state, "run.lock")):
        state = _m_files.load_json(state_path)
        check_eligible(state)
        ret_sha = digest_for(state)
        if confirm_sha256 != ret_sha:
            raise _m_errors.ContractError("return sha256 does not match --confirm-return-sha256; re-run dry-run")
        seq = len(state.get("phase0_owner_returns") or []) + 1
        hist_dir = os.path.join(canonical_state, "phase0-history", f"{seq:04d}")
        os.makedirs(hist_dir, mode=0o700, exist_ok=True)
        os.chmod(hist_dir, 0o700)
        for name in ("phase0-brief.md", "analyst-questions.md", "impact-map.json", "contract-matrix.json"):
            src = os.path.join(canonical_state, name)
            if os.path.isfile(src):
                with open(src, "rb") as stream:
                    raw = stream.read()
                dst = os.path.join(hist_dir, name)
                _m_files.secure_write(dst, raw.decode("utf-8", errors="replace") if name.endswith(".md") else raw.decode("utf-8"))
        _m_files.atomic_json(os.path.join(hist_dir, "notes.json"), verbatim_notes)
        _m_files.atomic_json(os.path.join(hist_dir, "chief-acceptance.json"), state.get("chief_acceptance"))
        hist_entry = {"return_seq": seq, "at": _m_runtime.utcnow(), "directory": _m_files.relative_path(hist_dir, canonical_state),
                      "notes": verbatim_notes, "chief_acceptance": copy.deepcopy(state.get("chief_acceptance")),
                      "chief_decisions_so_far": copy.deepcopy(state.get("phase0_chief_decisions") or [])}
        state.setdefault("phase0_history", []).append(hist_entry)
        ret_entry = {"return_seq": seq, "at": _m_runtime.utcnow(), "notes": verbatim_notes}
        state.setdefault("phase0_owner_returns", []).append(ret_entry)
        state["phase0_correction_rounds"] = 0
        pend_kind_before_return = ((state.get("pending_owner_action") or {}).get("kind"))
        state["phase0_return_from_blocked"] = pend_kind_before_return == "phase0_blocked"
        state["architect_t2_protocol_attempts"] = {}
        state["architect_t2_last_feedback"] = None
        state["architect_t1_protocol_failures"] = 0
        state["chief_protocol_attempts"] = {}
        state.pop("example_corrections_disagreement", None)
        state["phase0_return_notes"] = copy.deepcopy(verbatim_notes)
        state["phase0_resume_mode"] = "owner_return"
        state["phase0_step"] = "owner_return_chief"
        state["pending_owner_action"] = None
        state["status"] = "ready"
        state["phase"] = "discover"
        state["updated_at"] = _m_runtime.utcnow()
        _m_files.atomic_json(state_path, state)
        _m_files.append_json(os.path.join(canonical_state, "events.jsonl"),
                    {"time": _m_runtime.utcnow(), "kind": "phase0_returned_to_chief", "return_seq": seq})
    return {"applied": True, "dry_run": False, "return_sha256": ret_sha,
            "return_seq": seq, "phase": "discover", "status": "ready"}


def resolve_findings_action(state_dir, resolution_file, confirm_sha256=None, dry_run=False, apply=False):
    canonical_state = os.path.realpath(os.path.abspath(os.path.expanduser(state_dir)))
    state_path = os.path.join(canonical_state, "state.json")
    if not os.path.isfile(state_path):
        raise _m_errors.ContractError(f"state.json is missing in {canonical_state}")
    doc = _m_files.load_json(os.path.realpath(os.path.abspath(os.path.expanduser(resolution_file))))
    try:
        raw_items = sd_disputes.normalize_resolutions(doc)
    except sd_disputes.DisputeInputError as exc:
        raise _m_errors.ContractError(str(exc)) from exc

    initial = _m_files.load_json(state_path)
    items = _resolve_findings_plan(initial, raw_items)
    res_sha = _resolve_findings_digest(initial, items)
    if dry_run or (confirm_sha256 is None and not apply):
        return {"applied": False, "dry_run": True, "resolution_sha256": res_sha, "resolutions": items}

    with _m_files.FileLock(os.path.join(canonical_state, "run.lock")):
        state = _m_files.load_json(state_path)
        items = _resolve_findings_plan(state, raw_items)
        res_sha = _resolve_findings_digest(state, items)
        if not apply and confirm_sha256 != res_sha:
            raise _m_errors.ContractError("resolution sha256 does not match --confirm-resolution-sha256; re-run dry-run")
        pend = state.get("pending_owner_action") or {}
        dispute_map = {d["id"]: d for _k, ds in _dispute_groups(state) for d in ds if isinstance(d, dict) and d.get("id")}
        if not dispute_map:
            dispute_map = {d["id"]: d for d in pend.get("disputes") or []}
        if pend.get("kind") == "late_findings_decision":
            return _resolve_late_findings_locked(state, items, dispute_map, state_path, canonical_state, res_sha)
        upheld_items = _resolve_disputes_locked(state, items, dispute_map, state_path, canonical_state, res_sha)
    return {"applied": True, "dry_run": False, "resolution_sha256": res_sha,
            "resolutions": items, "phase": state.get("phase")}


def _dispute_groups(state):
    groups = [(b.get("key"), b.get("disputes") or [])
              for b in (state.get("open_blockers") or []) if b.get("kind") == "finding_dispute"]
    if groups:
        return groups
    pend = state.get("pending_owner_action") if isinstance(state.get("pending_owner_action"), dict) else {}
    if pend.get("kind") == "finding_dispute":
        return [(None, pend.get("disputes") or [])]
    return []


def _resolve_findings_digest(state, resolved_items):
    pend = state.get("pending_owner_action") or {}
    ids = {r["id"] for r in resolved_items}
    disputes = next((ds for _k, ds in _dispute_groups(state) if {d.get("id") for d in ds} == ids),
                    pend.get("disputes") or [])
    return _m_files.canonical_digest({
        "kind": "resolve-findings", "run_id": state["run_id"],
        "seq": len(state.get("finding_resolutions") or []),
        "resolutions": resolved_items,
        "disputes_sha256": _m_files.canonical_digest(disputes)})


def _finding_dispute_aliases(d):
    f = d.get("finding") or {}
    values = [d.get("id"), d.get("origin_id")]
    if isinstance(f, dict):
        values.extend([f.get("id"), f.get("origin_id")])
    return {v for v in values if isinstance(v, str) and v}


def _plan_for_dispute_list(disputes, raw_use):
    pend_by_id = {d["id"]: d for d in disputes if isinstance(d, dict) and d.get("id")}
    pend_origin = {}
    for d in disputes:
        if not isinstance(d, dict) or not d.get("id"):
            continue
        for oid in {d.get("origin_id"), (d.get("finding") or {}).get("origin_id")}:
            if isinstance(oid, str) and oid:
                pend_origin.setdefault(oid, set()).add(d["id"])
    out = []
    seen_canon = set()
    for r in raw_use:
        rid = r["id"]
        if rid in pend_by_id:
            canon = rid
        elif rid in pend_origin:
            if len(pend_origin[rid]) != 1:
                raise _m_errors.ContractError(f"ambiguous resolution id {rid!r}; use the exact finding tracking ID")
            canon = next(iter(pend_origin[rid]))
        else:
            raise _m_errors.ContractError(f"resolution id {rid!r} does not name a pending disputed finding")
        if canon in seen_canon:
            raise _m_errors.ContractError(f"duplicate resolution for finding {canon}")
        seen_canon.add(canon)
        out.append({"id": canon, "decision": r["decision"], "reason": r["reason"]})
    pending_ids = set(pend_by_id)
    if pending_ids != {r["id"] for r in out}:
        raise _m_errors.ContractError(f"resolutions must cover exactly the pending disputed IDs: {sorted(pending_ids)}")
    return sorted(out, key=lambda r: r["id"])


def _resolve_findings_plan(state, raw_items):
    pend = state.get("pending_owner_action") if isinstance(state.get("pending_owner_action"), dict) else {}
    is_late = pend.get("kind") == "late_findings_decision"
    if is_late:
        if state.get("status") != "awaiting_owner":
            raise _m_errors.ContractError("late_findings_decision resolution requires awaiting_owner status")
        mapped_items = [{"id": r["id"],
                         "decision": {"accept": "accept", "dismiss": "accept", "return": "return", "uphold": "return"}[r["decision"]],
                         "reason": r["reason"]} for r in raw_items]
        return _plan_for_dispute_list(pend.get("disputes") or [], mapped_items)
    groups = _dispute_groups(state)
    if state.get("status") != "awaiting_owner" or not groups \
            or not (state.get("policies") or {}).get("review_convergence"):
        raise _m_errors.ContractError("resolve-findings requires a pending finding_dispute or late_findings_decision owner stop")
    if any(r["decision"] not in ("uphold", "dismiss") for r in raw_items):
        raise _m_errors.ContractError("finding_dispute resolution decision must be uphold or dismiss")
    last_err = None
    for _gkey, disputes in groups:
        try:
            return _plan_for_dispute_list(disputes, raw_items)
        except _m_errors.ContractError as exc:
            last_err = exc
    raise last_err or _m_errors.ContractError("no pending disputed findings")


def _resolve_late_findings_locked(state, items, dispute_map, state_path, canonical_state, res_sha):
    resolved_map = state.setdefault("late_findings_resolved_keys", {})
    late_entries = state.get("late_findings") or []
    accept_items = [r for r in items if r["decision"] == "accept"]
    return_items = [r for r in items if r["decision"] == "return"]
    for r in accept_items:
        f = dispute_map[r["id"]].get("finding") or {}
        k = _m_verdicts.late_finding_key(f)
        resolved_map[k] = {"resolution": "accepted", "reason": r["reason"], "at": _m_runtime.utcnow()}
        state.setdefault("accepted_late_findings", []).append(
            {"id": r["id"], "key": k, "reason": r["reason"], "at": _m_runtime.utcnow()})
    for r in return_items:
        f = dispute_map[r["id"]].get("finding") or {}
        k = _m_verdicts.late_finding_key(f)
        resolved_map[k] = {"resolution": "returned_to_executor", "reason": r["reason"], "at": _m_runtime.utcnow()}
    for entry in late_entries:
        if isinstance(entry, dict):
            k = _m_verdicts.late_finding_key(entry)
            hit = next((r for r in items if _m_verdicts.late_finding_key(dispute_map[r["id"]].get("finding") or {}) == k), None)
            if hit is not None:
                entry["late_status"] = "accepted" if hit["decision"] == "accept" else "returned"
                entry["owner_reason"] = hit["reason"]
    state.setdefault("finding_resolutions", []).append(
        {"seq": len(state.get("finding_resolutions") or []) + 1, "resolutions": items,
         "resolution_sha256": res_sha, "kind": "late_findings_decision", "at": _m_runtime.utcnow()})
    state["pending_owner_action"] = None
    state["status"] = "ready"
    if return_items:
        lines = ["Owner RETURNED these late P1 findings (fix them now):"]
        structured = []
        ret_repos = []
        scope_rels = [r["repo"] for r in (state.get("scope") or {}).get("repos") or []]
        for r in return_items:
            f = copy.deepcopy(dispute_map[r["id"]].get("finding") or {})
            lines.append(f"- [{r['id']}] owner reason: {r['reason']} | expected={f.get('expected')} "
                         f"actual={f.get('actual')} file={f.get('file') or f.get('location')}")
            sitem = {"id": str(f.get("id") or r["id"]), "scenario": str(f.get("scenario") or ""),
                     "expected": str(f.get("expected") or ""), "actual": str(f.get("actual") or ""),
                     "location": str(f.get("location") or f.get("file") or ""),
                     "owner_uphold_reason": r["reason"]}
            if f.get("origin_id"):
                sitem["origin_id"] = str(f["origin_id"])
            structured.append(sitem)
            fpath = str(f.get("file") or "").split(":", 1)[0].strip()
            for rel in scope_rels:
                if (fpath == rel or fpath.startswith(rel + "/") or f.get("repo") == rel) and rel not in ret_repos:
                    ret_repos.append(rel)
        state["pending_correction"] = "\n".join(lines)
        state["pending_findings_structured"] = structured
        state["last_rejected_findings"] = copy.deepcopy(structured)
        state.pop("last_rejected_tree_sha256", None)
        state.pop("pending_dispute_context", None)
        state["phase"] = "executor"
        state["active_attempt"] = None
        if state.get("workspace_root"):
            state["correction_repos"] = ret_repos or scope_rels
            checkpoint = (state.get("checkpoints") or [{}])[-1]
            if checkpoint:
                checkpoint["run_mode"] = "targeted"
            clean_map = state.setdefault("repo_clean_executor_tree", {})
            for rel in state["correction_repos"]:
                clean_map.pop(rel, None)
    else:
        state["pending_correction"] = None
        state["phase"] = "evaluate"
    state["updated_at"] = _m_runtime.utcnow()
    _m_files.atomic_json(state_path, state)
    _m_files.append_json(os.path.join(canonical_state, "events.jsonl"),
                {"time": _m_runtime.utcnow(), "kind": "late_findings_decision_resolved",
                 "accepted": [r["id"] for r in accept_items],
                 "returned": [r["id"] for r in return_items]})
    return {"applied": True, "dry_run": False, "resolution_sha256": res_sha,
            "resolutions": items, "phase": state["phase"]}


def _resolve_disputes_locked(state, items, dispute_map, state_path, canonical_state, res_sha):
    upheld_items = [r for r in items if r["decision"] == "uphold"]
    dismissed_items = [r for r in items if r["decision"] == "dismiss"]
    upheld_ids = state.setdefault("upheld_disputed_ids", [])
    upheld_aliases = state.setdefault("upheld_disputed_aliases", [])
    for r in upheld_items:
        if r["id"] not in upheld_ids:
            upheld_ids.append(r["id"])
        for alias in _finding_dispute_aliases(dispute_map[r["id"]]):
            if alias not in upheld_aliases:
                upheld_aliases.append(alias)
    dismissed_list = state.setdefault("dismissed_findings", [])
    existing_dismissed = {d.get("id") for d in dismissed_list if isinstance(d, dict)}
    for r in dismissed_items:
        if r["id"] not in existing_dismissed:
            f = dispute_map[r["id"]].get("finding")
            aliases = _finding_dispute_aliases(dispute_map[r["id"]])
            dismissed_list.append({
                "id": r["id"],
                "origin_id": dispute_map[r["id"]].get("origin_id")
                or (f.get("origin_id") if isinstance(f, dict) else None),
                "aliases": sorted(aliases),
                "finding": copy.deepcopy(f),
                "reason": r["reason"], "at": _m_runtime.utcnow()})
    all_dismissed_aliases = _m_verdicts._dismissed_finding_aliases(state)
    state.setdefault("finding_resolutions", []).append(
        {"seq": len(state.get("finding_resolutions") or []) + 1, "resolutions": items,
         "resolution_sha256": res_sha, "at": _m_runtime.utcnow()})
    _merge_upheld_findings_struct(state, upheld_items, dispute_map, all_dismissed_aliases)
    lines = []
    if upheld_items:
        lines.append("Owner UPHELD these disputed findings (fix them now; they cannot be disputed again):")
        for r in upheld_items:
            d_item = dispute_map.get(r["id"]) or {}
            f = d_item.get("finding") or {}
            lines.append(f"- [{r['id']}] ({f.get('location') or f.get('file') or ''} "
                         f"expected={f.get('expected')} actual={f.get('actual')}) owner reason: {r['reason']}")
            if state.get("workspace_root"):
                fallback_repos = (state.get("correction_repos") or
                                  [x["repo"] for x in (state.get("scope") or {}).get("repos") or []])
                repos = _m_scope.finding_scope_repos(state, d_item, fallback=fallback_repos)
                note = f"- [{r['id']}] owner UPHELD (binding owner decision; fix now): owner reason: {r['reason']}"
                _m_scope.record_correction_note(state, repos, note)
    if dismissed_items:
        lines.append("Owner DISMISSED these findings (owner decision: no longer blocking):")
        lines.extend(f"- [{r['id']}] owner reason: {r['reason']}" for r in dismissed_items)
    if lines:
        prior_corr = state.get("pending_correction") or ""
        block = "\n".join(lines)
        state["pending_correction"] = (block + f"\n\n{prior_corr}") if prior_corr and block not in prior_corr else (prior_corr or block)
    state.pop("last_rejected_tree_sha256", None)
    state.pop("pending_dispute_context", None)
    resolved_ids = {r["id"] for r in items}
    remaining = []
    for b in state.get("open_blockers") or []:
        if b.get("kind") == "finding_dispute":
            kept = [d for d in (b.get("disputes") or []) if d.get("id") not in resolved_ids]
            if kept:
                remaining.append(dict(b, disputes=kept))
        else:
            remaining.append(b)
    state["open_blockers"] = remaining
    if any(b.get("kind") == "finding_dispute" for b in remaining):
        _m_files.atomic_json(os.path.join(canonical_state, "finding-dispute-resolutions.json"), {"resolutions": [
            {"id": d["id"], "decision": "uphold", "reason": "REPLACE_WITH_REASON"}
            for b in remaining if b.get("kind") == "finding_dispute" for d in (b.get("disputes") or [])]})
    need_exec = bool(upheld_items) or bool(state.get("blockers_need_executor")) or bool(state.get("correction_by_repo"))
    if state.get("workspace_root") and (remaining or state.get("correction_by_repo") or need_exec):
        state["blockers_need_executor"] = need_exec
        state["pending_owner_action"] = None if not remaining else _m_scope.open_blockers_owner_action(remaining)
        state["status"] = "ready" if not remaining else "awaiting_owner"
        if not remaining:
            state.pop("blockers_need_executor", None)
            _m_scope.apply_decision_correction_state(state, fallback_phase="executor")
        else:
            _m_scope.apply_decision_correction_state(state, fallback_phase="executor")
            state["phase"] = "awaiting_owner"
    elif remaining:
        state["blockers_need_executor"] = need_exec
        state["pending_owner_action"] = _m_scope.open_blockers_owner_action(remaining)
        state["status"] = "awaiting_owner"
        state["phase"] = "awaiting_owner"
    else:
        state.pop("blockers_need_executor", None)
        state["pending_owner_action"] = None
        state["status"] = "ready"
        if need_exec:
            state["phase"] = "executor"
            state["active_attempt"] = None
            if state.get("workspace_root"):
                clean_map = state.setdefault("repo_clean_executor_tree", {})
                for rel in (state.get("correction_repos")
                            or [r["repo"] for r in (state.get("scope") or {}).get("repos") or []]):
                    clean_map.pop(rel, None)
        else:
            active = state.get("active_attempt")
            if isinstance(active, dict) and not active.get("executor_failure"):
                state["phase"] = "checks"
                active["reviews"] = []
                active["evidence"] = None
                active["evidence_sha256"] = None
            else:
                state["phase"] = "executor"
                state["active_attempt"] = None
    state["updated_at"] = _m_runtime.utcnow()
    _m_files.atomic_json(state_path, state)
    _m_files.append_json(os.path.join(canonical_state, "events.jsonl"),
                {"time": _m_runtime.utcnow(), "kind": "finding_disputes_resolved",
                 "upheld": [r["id"] for r in upheld_items],
                 "dismissed": [r["id"] for r in dismissed_items]})
    return upheld_items


def _merge_upheld_findings_struct(state, upheld_items, dispute_map, all_dismissed_aliases):
    upheld_reason = {r["id"]: r["reason"] for r in upheld_items}
    for r in upheld_items:
        for alias in _finding_dispute_aliases(dispute_map[r["id"]]):
            upheld_reason.setdefault(alias, r["reason"])
    prior_struct = [item for item in (state.get("pending_findings_structured") or []) if isinstance(item, dict)]
    merged_struct = []
    kept_struct_ids = set()
    for item in prior_struct:
        iid = item.get("id")
        iorigin = item.get("origin_id")
        if iid in all_dismissed_aliases or (iorigin and iorigin in all_dismissed_aliases):
            continue
        entry = copy.deepcopy(item)
        reason = upheld_reason.get(iid) or (upheld_reason.get(iorigin) if iorigin else None)
        if reason and "owner_uphold_reason" not in entry:
            entry["owner_uphold_reason"] = reason
        merged_struct.append(entry)
        if iid:
            kept_struct_ids.add(iid)
    for r in upheld_items:
        if r["id"] in kept_struct_ids:
            continue
        f = dispute_map[r["id"]].get("finding") or {}
        entry = {
            "id": r["id"], "scenario": str(f.get("scenario") or ""), "expected": str(f.get("expected") or ""),
            "actual": str(f.get("actual") or ""), "location": str(f.get("location") or f.get("file") or ""),
            "owner_uphold_reason": r["reason"]}
        if f.get("origin_id"):
            entry["origin_id"] = str(f["origin_id"])
        merged_struct.append(entry)
        kept_struct_ids.add(r["id"])
    state["pending_findings_structured"] = merged_struct
    state["last_rejected_findings"] = [
        item for item in (state.get("last_rejected_findings") or [])
        if isinstance(item, dict) and item.get("id") not in all_dismissed_aliases
        and not (item.get("origin_id") and item.get("origin_id") in all_dismissed_aliases)]


def answer_spec_gap_action(state_dir, answers_file=None, confirm_sha256=None, dry_run=False,
                           question=None, answer=None, blocked_rows=None, apply=False):
    canonical_state = os.path.realpath(os.path.abspath(os.path.expanduser(state_dir)))
    state_path = os.path.join(canonical_state, "state.json")
    if not os.path.isfile(state_path):
        raise _m_errors.ContractError(f"state.json is missing in {canonical_state}")
    if answers_file:
        doc = _m_files.load_json(os.path.realpath(os.path.abspath(os.path.expanduser(answers_file))))
    elif question and answer:
        doc = {"question": question, "answer": answer}
        if blocked_rows:
            doc["blocked_rows"] = list(blocked_rows)
    else:
        raise _m_errors.ContractError("answer-spec-gap requires --file or both --question and --answer")

    def digest_for(state, items):
        return _m_files.canonical_digest({
            "kind": "spec_gap_answer", "run_id": state["run_id"],
            "seq": len(state.get("spec_gap_answers") or []),
            "items": items,
            "prior_matrix_sha256": _m_files.canonical_digest(state.get("contract_matrix") or [])})

    def plan_for(state):
        pend = state.get("pending_owner_action") if isinstance(state.get("pending_owner_action"), dict) else {}
        spec_blockers = [b for b in (state.get("open_blockers") or []) if b.get("kind") == "spec_gap"]
        if not spec_blockers:
            if state.get("status") != "awaiting_owner" or pend.get("kind") != "spec_gap" \
                    or not (state.get("policies") or {}).get("spec_gap_stop"):
                raise _m_errors.ContractError("answer-spec-gap requires a pending spec_gap owner stop")
            try:
                return sd_spec_gaps.resolve_answer_plan(
                    state.get("contract_matrix") or [], pend.get("gaps") or [], doc)
            except sd_spec_gaps.SpecGapInputError as exc:
                raise _m_errors.ContractError(str(exc)) from exc
        if state.get("status") != "awaiting_owner" or not (state.get("policies") or {}).get("spec_gap_stop"):
            raise _m_errors.ContractError("answer-spec-gap requires pending open spec_gap items")
        all_gaps = []
        for b in spec_blockers:
            for g in b.get("gaps") or []:
                if not any(sd_spec_gaps.normalize_question(x["question"]) == sd_spec_gaps.normalize_question(g["question"])
                           for x in all_gaps):
                    all_gaps.append(g)
        raw_list = doc.get("answers") if isinstance(doc, dict) and "answers" in doc else (
            [doc] if isinstance(doc, dict) and "question" in doc else doc)
        nqs = {sd_spec_gaps.normalize_question(it["question"]) for it in raw_list
               if isinstance(it, dict) and isinstance(it.get("question"), str)} if isinstance(raw_list, list) else set()
        target_gaps = [g for g in all_gaps if sd_spec_gaps.normalize_question(g["question"]) in nqs]
        try:
            return sd_spec_gaps.resolve_answer_plan(state.get("contract_matrix") or [], target_gaps, doc)
        except sd_spec_gaps.SpecGapInputError as exc:
            raise _m_errors.ContractError(str(exc)) from exc

    initial = _m_files.load_json(state_path)
    initial_items = plan_for(initial)
    answer_sha = digest_for(initial, initial_items)
    if dry_run or (confirm_sha256 is None and not apply):
        return {"applied": False, "dry_run": True, "answer_sha256": answer_sha,
                "answers": initial_items}

    with _m_files.FileLock(os.path.join(canonical_state, "run.lock")):
        state = _m_files.load_json(state_path)
        items = plan_for(state)
        answer_sha = digest_for(state, items)
        if not apply and confirm_sha256 != answer_sha:
            raise _m_errors.ContractError("answer sha256 does not match --confirm-answer-sha256; re-run dry-run")
        pend = state.get("pending_owner_action") or {}
        state["assumptions"] = _m_matrix.normalize_assumptions(
            list(state.get("assumptions") or [])
            + [{"question": it["question"], "answer": it["answer"]} for it in items])
        matrix = state.get("contract_matrix") or []
        all_updated = []
        prior_answers = state.setdefault("spec_gap_answers", [])
        for it in items:
            matrix, changed = sd_spec_gaps.apply_gap_answer_to_matrix(
                matrix, it["blocked_rows"], it["question"], it["answer"])
            all_updated.extend(changed)
            prior_answers.append({
                "question": it["question"], "answer": it["answer"],
                "blocked_rows": list(it["blocked_rows"]), "updated_rows": list(changed),
                "assumption_sha256": _m_files.canonical_digest({"question": it["question"], "answer": it["answer"]}),
                "at": _m_runtime.utcnow()})
        state["contract_matrix"] = matrix
        if matrix:
            _m_files.atomic_json(os.path.join(canonical_state, "contract-matrix.json"), matrix)
        impact_map = state.get("impact_map")
        if isinstance(impact_map, dict) and "contract_matrix" in impact_map:
            impact_map["contract_matrix"] = copy.deepcopy(matrix)
        impact_path = os.path.join(canonical_state, "impact-map.json")
        if isinstance(impact_map, dict) and os.path.isfile(impact_path):
            disk_map = _m_files.load_json(impact_path)
            if isinstance(disk_map, dict) and "contract_matrix" in disk_map:
                disk_map["contract_matrix"] = copy.deepcopy(matrix)
                _m_files.atomic_json(impact_path, disk_map)

        answer_lines = ["Owner answered spec gaps (binding assumptions; apply them and do not re-ask):"]
        answer_lines.extend(f"- {it['question']} -> {it['answer']}" for it in items)
        prior_corr = state.get("pending_correction")
        state["pending_correction"] = "\n".join(answer_lines) + (f"\n\n{prior_corr}" if prior_corr else "")
        spec_blockers = [b for b in (state.get("open_blockers") or []) if b.get("kind") == "spec_gap"]
        answered_nqs = {sd_spec_gaps.normalize_question(it["question"]) for it in items}
        remaining_blockers = []
        remaining_gap_list = []
        answered_repo_set = set()
        if spec_blockers:
            for b in spec_blockers:
                for g in b.get("gaps") or []:
                    if sd_spec_gaps.normalize_question(g["question"]) in answered_nqs and g.get("repo"):
                        answered_repo_set.add(g["repo"])
            for b in state.get("open_blockers") or []:
                if b.get("kind") != "spec_gap":
                    remaining_blockers.append(b)
                else:
                    kept_gaps = [g for g in b.get("gaps") or []
                                 if sd_spec_gaps.normalize_question(g["question"]) not in answered_nqs]
                    if kept_gaps:
                        remaining_blockers.append(dict(b, gaps=kept_gaps))
                        remaining_gap_list.extend(kept_gaps)
            state["open_blockers"] = remaining_blockers
            if remaining_gap_list:
                _m_files.atomic_json(os.path.join(canonical_state, "spec-gap-blocker-answers.json"), {"answers": [
                    {"question": g["question"], "answer": "REPLACE_WITH_ANSWER"} for g in remaining_gap_list]})
        state["active_attempt"] = None
        if state.get("workspace_root") and spec_blockers:
            note = "\n".join(answer_lines)
            note_repos = sorted(answered_repo_set) or sorted(
                set(pend.get("resume_repos") or state.get("gap_resume_repos") or []))
            if not note_repos:
                note_repos = [r["repo"] for r in (state.get("scope") or {}).get("repos") or []]
            _m_scope.record_correction_note(state, note_repos, note)
            if remaining_blockers:
                state["pending_owner_action"] = _m_scope.open_blockers_owner_action(remaining_blockers)
                state["status"] = "awaiting_owner"
                _m_scope.apply_decision_correction_state(state)
                state["phase"] = "awaiting_owner"
                if remaining_gap_list:
                    state["pending_spec_gaps"] = remaining_gap_list
                else:
                    state.pop("pending_spec_gaps", None)
            else:
                state["pending_owner_action"] = None
                state["status"] = "ready"
                state.pop("pending_spec_gaps", None)
                _m_scope.apply_decision_correction_state(state)
        elif remaining_blockers:
            base_resume = answered_repo_set or set(pend.get("resume_repos") or [])
            state["correction_repos"] = sorted(set(state.get("correction_repos") or []) | base_resume)
            state["pending_owner_action"] = _m_scope.open_blockers_owner_action(remaining_blockers)
            state["status"] = "awaiting_owner"
            if remaining_gap_list:
                state["pending_spec_gaps"] = remaining_gap_list
            else:
                state.pop("pending_spec_gaps", None)
            state["phase"] = "awaiting_owner"
        else:
            state["pending_owner_action"] = None
            state["status"] = "ready"
            rp = pend.get("resume_phase")
            state["phase"] = rp if rp in ("plan", "executor", "checks") else "executor"
            if state["phase"] == "executor" and not state.get("checkpoints"):
                state["phase"] = "plan"
            state.pop("pending_spec_gaps", None)
            if state.get("workspace_root"):
                resume_repos = sorted(answered_repo_set | set(pend.get("resume_repos") or state.get("gap_resume_repos") or []))
                if not resume_repos:
                    resume_repos = [r["repo"] for r in (state.get("scope") or {}).get("repos") or []]
                prior_corr_repos = state.get("correction_repos") or []
                clean_map = state.setdefault("repo_clean_executor_tree", {})
                for rel in resume_repos:
                    clean_map.pop(rel, None)
                state["correction_repos"] = sorted(set(prior_corr_repos) | set(resume_repos))
        state["updated_at"] = _m_runtime.utcnow()
        _m_files.atomic_json(state_path, state)
        _m_files.append_json(os.path.join(canonical_state, "events.jsonl"),
                    {"time": _m_runtime.utcnow(), "kind": "spec_gap_answered", "count": len(items),
                     "updated_rows": sorted(set(all_updated))})
    return {"applied": True, "dry_run": False, "answer_sha256": answer_sha,
            "answers": items, "phase": state.get("phase"), "status": state.get("status")}
