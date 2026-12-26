"""Normalized scope construction, workspace inventory scans, coverage and topological waves."""

import copy
import os
import re
import sys

from sd_engine import check_templates as _m_check_templates
from sd_engine import contract as _m_contract
from sd_engine import errors as _m_errors
from sd_engine import evidence as _m_evidence
from sd_engine import files as _m_files
from sd_engine import gitrepo as _m_gitrepo
from sd_engine import matrix as _m_matrix
from sd_engine import process as _m_process
from sd_engine import runtime as _m_runtime
_m_scope = sys.modules[__name__]
from sd_engine import secret_guard as _m_secret_guard
from sd_engine import snapshots as _m_snapshots
from sd_engine import publication_boundary as sd_publication_boundary



def scan_workspace_inventory(workspace_root, max_depth=1, workspace_config=None):
    workspace_config = workspace_config or {}
    found = {}

    def consider_dir(abs_path, rel):
        git_dir = os.path.join(abs_path, ".git")
        if os.path.islink(git_dir) or not (os.path.isdir(git_dir) or os.path.isfile(git_dir)):
            return False
        top = _m_process.local_process(["git", "-C", abs_path, "rev-parse", "--show-toplevel"], check=False)
        if top.returncode != 0:
            return False
        resolved_top = os.path.realpath(top.stdout.decode("utf-8", "surrogateescape").strip())
        if resolved_top != os.path.realpath(abs_path):
            return False
        if rel not in found:
            found[rel] = {
                "path": rel, "repo_id": rel, "branch": _m_gitrepo.repo_branch_name(abs_path),
                "head_sha": _m_gitrepo.repo_head_commit(abs_path), "status": _m_gitrepo.repo_status_porcelain(abs_path),
                "git": _m_gitrepo.light_git_state(abs_path), "excluded": _m_runtime.excluded_repo_rel(rel, workspace_config),
            }
        return True

    frontier = []
    with os.scandir(workspace_root) as entries:
        level_one = sorted((e for e in entries if not e.name.startswith(".")), key=lambda e: e.name)
    for entry in level_one:
        if not entry.is_dir(follow_symlinks=False) or _m_runtime.excluded_dir_rel(rel=entry.name, name=entry.name, workspace_config=workspace_config):
            continue
        abs_p = os.path.join(workspace_root, entry.name)
        rel = entry.name
        is_repo = consider_dir(abs_p, rel)
        if not is_repo:
            frontier.append((abs_p, rel))

    depth = 1
    while frontier and depth < max_depth:
        next_frontier = []
        for abs_p, rel in frontier:
            if _m_runtime.excluded_repo_rel(rel, workspace_config):
                continue
            try:
                with os.scandir(abs_p) as entries:
                    children = sorted((e for e in entries if not e.name.startswith(".")), key=lambda e: e.name)
            except OSError:
                continue
            for child in children:
                child_rel = rel + "/" + child.name
                if _m_runtime.excluded_dir_rel(child_rel, child.name, workspace_config):
                    continue
                if child.is_dir(follow_symlinks=False):
                    child_abs = os.path.join(abs_p, child.name)
                    is_repo = consider_dir(child_abs, child_rel)
                    if not is_repo and depth + 1 < max_depth:
                        next_frontier.append((child_abs, child_rel))
        frontier = next_frontier
        depth += 1
    return [found[key] for key in sorted(found)]


def topological_waves(repo_entries):
    names = [entry["repo"] for entry in repo_entries]
    if len(set(names)) != len(names):
        raise _m_errors.ContractError("scope contains duplicate repository entries")
    name_set = set(names)
    deps = {}
    for entry in repo_entries:
        raw_deps = entry.get("depends_on") or []
        unknown = sorted(set(raw_deps) - name_set)
        if unknown:
            raise _m_errors.ContractError(f"depends_on for {entry['repo']} references repos outside scope: {unknown}")
        if entry["repo"] in raw_deps:
            raise _m_errors.ContractError(f"repository depends on itself: {entry['repo']}")
        deps[entry["repo"]] = set(raw_deps)
    waves = []
    placed = set()
    remaining = set(names)
    while remaining:
        ready = sorted(r for r in remaining if deps[r] <= placed)
        if not ready:
            raise _m_errors.ContractError("depends_on graph contains a cycle: " + ", ".join(sorted(remaining)))
        waves.append(ready)
        placed.update(ready)
        remaining.difference_update(ready)
    return waves


def _apply_scope_repo_optional_fields(raw, prior, entry, rel, ctx):
    state = ctx["state"]
    all_known_ids = ctx["all_known_ids"]
    declared_checks = ctx["declared_checks"]
    check_ids = ctx["check_ids"]
    for optional_key in ("notes", "instruction", "commit_title", "no_changes_reason"):
        value = raw.get(optional_key, prior.get(optional_key))
        if value is not None:
            if not isinstance(value, str) or not value.strip():
                raise _m_errors.ContractError(f"{optional_key} must be non-empty string for {rel}")
            if optional_key == "commit_title" and ("\n" in value or "\r" in value):
                raise _m_errors.ContractError(f"commit_title must be single-line for {rel}")
            if optional_key == "commit_title" and (not value.isascii() or not re.search(r"[A-Za-z]", value)):
                raise _m_errors.ContractError(f"commit_title must be an English ASCII string for {rel}")
            if optional_key == "commit_title" and _m_contract.commit_title_trace_violations(
                    value.strip(), rel, run_id=state.get("run_id"), state_dir=state.get("state_dir")):
                raise _m_errors.ContractError(f"commit_title for {rel} contains forbidden process trace values: {value.strip()!r}")
            entry[optional_key] = value.strip()
    if "spec_items" in raw or "spec_items" in prior:
        sitems = raw.get("spec_items", prior.get("spec_items") or [])
        if not isinstance(sitems, list) or any(not isinstance(s, str) or not s.strip() for s in sitems):
            raise _m_errors.ContractError(f"spec_items must be non-empty strings for {rel}")
        entry["spec_items"] = sorted(set(sitems))
    pub_after = raw.get("publish_after", prior.get("publish_after"))
    if pub_after is not None:
        if type(pub_after) is not bool:
            raise _m_errors.ContractError(f"publish_after must be a boolean for {rel}")
        if pub_after:
            entry["publish_after"] = True
    bmf = raw.get("baseline_may_fail", prior.get("baseline_may_fail"))
    if bmf is not None:
        known_bmf = all_known_ids if declared_checks is not None else check_ids
        if not isinstance(bmf, list) or any(c not in known_bmf for c in bmf):
            raise _m_errors.ContractError(f"baseline_may_fail must list declared check IDs for {rel}")
        entry["baseline_may_fail"] = sorted(set(bmf))
    doc_paths = raw.get("document_paths", prior.get("document_paths"))
    if doc_paths is not None:
        if not isinstance(doc_paths, list) or not doc_paths \
                or any(not isinstance(p, str) or not p.strip() for p in doc_paths):
            raise _m_errors.ContractError(f"document_paths must be non-empty strings for {rel}")
        entry["document_paths"] = sorted(set(p.strip() for p in doc_paths))
    allow_pub = raw.get("allow_public_repo", prior.get("allow_public_repo", False))
    if type(allow_pub) is not bool:
        raise _m_errors.ContractError(f"allow_public_repo must be a boolean for {rel}")
    if allow_pub:
        entry["allow_public_repo"] = True
    return allow_pub


def _normalize_scope_repo_entry(raw, delta_rels, merged, ctx):
    state = ctx["state"]
    inventory = ctx["inventory"]
    workspace_config = ctx["workspace_config"]
    check_ids = ctx["check_ids"]
    expansion = ctx["expansion"]
    old_repos = ctx["old_repos"]
    declared_checks = ctx["declared_checks"]
    check_templates = ctx["check_templates"]
    all_map = ctx["all_map"]
    used_generated = ctx["used_generated"]
    all_known_ids = ctx["all_known_ids"]
    allowed_repo_keys = {"repo", "expected_branch", "base_branch", "allowed_writes", "checks", "depends_on",
                         "notes", "instruction", "commit_title", "no_changes_reason", "spec_items",
                         "publish_after", "baseline_may_fail", "document_paths", "allow_public_repo"}
    if not isinstance(raw, dict) or set(raw) - allowed_repo_keys:
        raise _m_errors.ContractError("scope repo entry has unsupported keys")
    rel = _m_runtime.resolve_repo_name(raw.get("repo"), inventory)
    if rel is None:
        raise _m_errors.ContractError(f"scope repo is not an inventoried git repository: {raw.get('repo')!r}")
    if _m_runtime.excluded_repo_rel(rel, workspace_config) \
            or next(e for e in inventory if e["path"] == rel).get("excluded"):
        raise _m_errors.ContractError(f"excluded/dead repository cannot be added to scope: {rel}")
    if rel in delta_rels:
        raise _m_errors.ContractError(f"scope file lists repository twice: {rel}")
    delta_rels.append(rel)
    prior = merged.get(rel, {})
    branch = raw.get("expected_branch", prior.get("expected_branch"))
    if branch is None:
        inv_branch = next((e.get("branch") or "" for e in inventory if e["path"] == rel), "")
        inv_clean = inv_branch.strip()
        branch_norm = inv_clean if inv_clean and inv_clean != "HEAD" else None
    elif not isinstance(branch, str) or not branch.strip():
        raise _m_errors.ContractError(f"expected_branch must be a non-empty string for {rel}")
    else:
        branch_norm = None if branch.strip() == "HEAD" else branch.strip()
    base_branch = raw.get("base_branch", prior.get("base_branch") or workspace_config.get("default_base_branch") or "main")
    if not isinstance(base_branch, str) or not base_branch.strip():
        raise _m_errors.ContractError(f"base_branch must be a non-empty string for {rel}")
    patterns = raw.get("allowed_writes", prior.get("allowed_writes"))
    patterns = _m_snapshots.validate_allowed_write_patterns(patterns, f"allowed_writes[{rel}]")
    if declared_checks is None:
        checks = raw.get("checks", prior.get("checks"))
        if not isinstance(checks, list) or not checks \
                or any(not isinstance(c, str) or c not in check_ids for c in checks):
            raise _m_errors.ContractError(f"checks must be non-empty declared check IDs for {rel}")
    else:
        raw_row_checks = raw.get("checks") if "checks" in raw else None
        if raw_row_checks is not None:
            if not isinstance(raw_row_checks, list):
                raise _m_errors.ContractError(f"checks must be an array of check IDs for {rel}")
            for c in raw_row_checks:
                _m_contract._validate_row_check_choice(c, rel, all_map, check_ids, inventory)
        if raw_row_checks:
            checks = list(raw_row_checks)
        else:
            cand_from_map = None
            if expansion and prior.get("checks"):
                cand_from_map = list(prior["checks"])
            checks, new_gen, unmatched_scope = _m_contract.resolve_repo_row_checks(
                rel, cand_from_map, None, check_ids, list(all_map.values()),
                state.get("workspace_root") or "", inventory, templates=check_templates)
            for gc in new_gen:
                all_map[gc["id"]] = gc
                used_generated[gc["id"]] = gc
            all_known_ids.update(g["id"] for g in new_gen)
            if unmatched_scope or not checks:
                raise _m_errors.ContractError(
                    f"no matching check template or declared check for repository {rel}: add an explicit "
                    f"contract check for {rel} or remove {rel} from approved scope (see Phase 0 question)")
    merged_checks = sorted(set(checks) | (set(prior.get("checks") or []) if expansion and rel in old_repos else set()))
    if declared_checks is not None:
        for c in merged_checks:
            _m_contract._validate_row_check_choice(c, rel, all_map, check_ids, inventory)
            if c in used_generated or all_map[c].get("generated"):
                used_generated[c] = all_map[c]
    merged_patterns = list(dict.fromkeys(
        (prior.get("allowed_writes") or []) + patterns)) if expansion and rel in old_repos else patterns
    raw_deps = raw.get("depends_on", prior.get("depends_on") or [])
    if not isinstance(raw_deps, list) or any(not isinstance(d, str) or not d.strip() for d in raw_deps):
        raise _m_errors.ContractError(f"depends_on must be an array of repo names for {rel}")
    deps = []
    for dep in raw_deps:
        dep_rel = _m_runtime.resolve_repo_name(dep, inventory)
        if dep_rel is None:
            raise _m_errors.ContractError(f"depends_on repo not inventoried for {rel}: {dep!r}")
        if dep_rel not in deps:
            deps.append(dep_rel)
    entry = {"repo": rel, "expected_branch": branch_norm, "base_branch": base_branch.strip(),
             "allowed_writes": merged_patterns, "checks": merged_checks, "depends_on": deps}
    allow_pub = _m_scope._apply_scope_repo_optional_fields(raw, prior, entry, rel, ctx)
    ws_root_for_remote = state.get("workspace_root")
    if ws_root_for_remote:
        repo_abs = os.path.realpath(os.path.join(ws_root_for_remote, rel))
        try:
            sd_publication_boundary.check_public_remote_allowed(repo_abs, allow_pub)
        except ValueError as exc:
            raise _m_errors.ContractError(str(exc)) from exc
    merged[rel] = entry


def _validate_scope_waves_and_gates(all_repos, declared_checks, workspace_config, all_map, inventory):
    all_names = {r["repo"] for r in all_repos}
    if declared_checks is not None:
        for wid in workspace_config.get("wave_gate_checks") or []:
            wc = all_map.get(wid)
            if wc is None:
                raise _m_errors.ContractError(f"wave_gate_checks entry {wid} is not a known check at approval")
            if wc.get("repo") not in _m_check_templates.WORKSPACE_CHECK_REPO_VALUES:
                target = _m_runtime.resolve_repo_name(wc.get("repo"), inventory) or wc.get("repo")
                if target not in all_names:
                    raise _m_errors.ContractError(f"wave_gate_checks entry {wid} targets repository {target} outside "
                                        f"approved scope")
    for entry in all_repos:
        unresolved = sorted(set(entry["depends_on"]) - all_names)
        if unresolved:
            raise _m_errors.ContractError(f"depends_on for {entry['repo']} references repos outside final scope: {unresolved}")
        entry["depends_on"] = sorted(entry["depends_on"])
    _m_scope.topological_waves(all_repos)
    return all_names


def _normalize_scope_assumptions(scope_doc, state, expansion):
    if "assumptions" in scope_doc:
        new_assumptions = _m_matrix.normalize_assumptions(scope_doc["assumptions"])
        if expansion:
            return _m_matrix.normalize_assumptions((state.get("assumptions") or []) + new_assumptions)
        return new_assumptions
    return copy.deepcopy(state.get("assumptions") or []) if expansion else []


def _confirm_scope_worked_examples(scope_doc, state):
    examples_state = state.get("phase0_examples") or []
    raw_conf = scope_doc.get("confirmed_examples")
    known_ids = {e["id"] for e in examples_state}
    if raw_conf is True:
        conf_set = set(known_ids)
    elif isinstance(raw_conf, list):
        conf_set = set()
        for item in raw_conf:
            key = item
            if type(item) is int and 1 <= item <= len(examples_state):
                key = examples_state[item - 1]["id"]
            if not isinstance(key, str) or key not in known_ids:
                raise _m_errors.ContractError(f"confirmed_examples references unknown example: {item!r}")
            conf_set.add(key)
    else:
        conf_set = set()
    missing_conf = [e["id"] for e in examples_state if e["id"] not in conf_set]
    if missing_conf or not isinstance(raw_conf, (list, bool)):
        raise _m_errors.ContractError("approval refused while worked examples are unconfirmed; confirm them via "
                            f"confirmed_examples (missing: {missing_conf or 'all'})")
    confirmed_examples = []
    for ex in examples_state:
        frozen = copy.deepcopy(ex)
        frozen["confirmed"] = True
        confirmed_examples.append(frozen)
    return confirmed_examples


def _apply_scope_question_dispositions(scope_doc, state, assumptions):
    open_gaps = state.get("spec_gaps") or []
    raw_qd = scope_doc.get("question_dispositions")
    if raw_qd is None and not open_gaps:
        raw_qd = []
    if not isinstance(raw_qd, list):
        raise _m_errors.ContractError("question_dispositions array is required for every open question")
    by_key = {}
    for d in raw_qd:
        if not isinstance(d, dict):
            raise _m_errors.ContractError("question_dispositions entries must be objects")
        key = d.get("id") or d.get("gap_id") or d.get("question")
        if not isinstance(key, str) or not key.strip():
            raise _m_errors.ContractError("each question_dispositions entry needs id or question")
        if key.strip() in by_key:
            raise _m_errors.ContractError(f"duplicate question disposition for: {key.strip()}")
        by_key[key.strip()] = d
    open_keys = {g.get("id") or g["question"] for g in open_gaps} | {g["question"] for g in open_gaps}
    unknown_qd = sorted(k for k in by_key if k not in open_keys)
    if unknown_qd:
        raise _m_errors.ContractError(f"question_dispositions references unknown open question keys: {unknown_qd}")
    question_dispositions = []
    extra_assumptions = []
    deferred_targets = {}
    for gap in open_gaps:
        gid = gap.get("id") or gap["question"]
        d = by_key.get(gid) or by_key.get(gap["question"])
        if d is None:
            raise _m_errors.ContractError(f"open question has no owner disposition: {gid} ({gap['question']})")
        disp = d.get("disposition")
        if disp in ("accepted_assumption", "assumed"):
            disp = "assumption"
        if disp not in ("answered", "assumption", "deferred"):
            raise _m_errors.ContractError(f"question {gid} disposition must be answered, assumption or deferred")
        answer = d.get("answer") if isinstance(d.get("answer"), str) else ""
        reason = d.get("reason") if isinstance(d.get("reason"), str) else ""
        if disp in ("answered", "assumption"):
            value = (answer or reason).strip()
            if not value:
                raise _m_errors.ContractError(f"question {gid} {disp} disposition requires a non-empty answer")
            entry = {"id": gid, "question": gap["question"], "disposition": disp, "answer": value}
            extra_assumptions.append({"id": gid, "question": gap["question"], "answer": value})
        else:
            if not reason.strip():
                raise _m_errors.ContractError(f"deferred question {gid} requires a non-empty reason")
            affects = d.get("affects_rows")
            if not isinstance(affects, list) or not affects:
                raise _m_errors.ContractError(f"deferred question {gid} must list non-empty affects_rows")
            entry = {"id": gid, "question": gap["question"], "disposition": "deferred",
                     "reason": reason.strip(), "affects_rows": sorted(set(affects))}
            deferred_targets[gid] = affects
        question_dispositions.append(entry)
    deferred_row_ids = []
    for d in question_dispositions:
        if d["disposition"] == "deferred":
            for rid in deferred_targets[d["id"]]:
                if rid not in deferred_row_ids:
                    deferred_row_ids.append(rid)
    deferred_row_ids = sorted(deferred_row_ids)
    merged_assumptions = list(assumptions)
    seen_ass = {(a.get("question"), a.get("answer")) for a in merged_assumptions}
    for a in extra_assumptions:
        if (a["question"], a["answer"]) not in seen_ass:
            merged_assumptions.append(a)
            seen_ass.add((a["question"], a["answer"]))
    return merged_assumptions, question_dispositions, deferred_row_ids


def _validate_scope_policy_and_coverage(scope_doc, state, inventory, workspace_config, expansion, assumptions):
    spec_gap_policy = scope_doc.get("spec_gap_policy") or (
        state.get("spec_gap_policy") if expansion else None) or workspace_config["spec_gap_policy"]
    if spec_gap_policy not in ("proceed", "require_assumptions"):
        raise _m_errors.ContractError("spec_gap_policy must be proceed or require_assumptions")
    if spec_gap_policy == "require_assumptions":
        raw_policy_assumptions = scope_doc.get("assumptions")
        if isinstance(raw_policy_assumptions, list) \
                and any(isinstance(item, str) for item in raw_policy_assumptions):
            raise _m_errors.ContractError("spec_gap_policy=require_assumptions requires {question, answer} objects, not bare strings")
        unmatched = _m_matrix.gaps_matched_by_assumptions(state.get("spec_gaps") or [], assumptions)
        if unmatched:
            raise _m_errors.ContractError(f"spec_gap_policy=require_assumptions but assumptions missing for gaps: {unmatched}")

    required_spec_items = workspace_config.get("required_coverage_spec_items") or []
    raw_spec_items = scope_doc.get("spec_item_coverage", state.get("spec_item_coverage") if expansion else
                                   (state.get("impact_map") or {}).get("spec_item_coverage"))
    spec_items = _m_matrix.normalize_spec_item_coverage(raw_spec_items or [], required_spec_items, inventory)

    coverage_notes = copy.deepcopy(state.get("coverage_notes") or {})
    raw_notes = scope_doc.get("coverage_notes")
    if raw_notes is not None:
        if not isinstance(raw_notes, dict):
            raise _m_errors.ContractError("coverage_notes in scope file must be an object keyed by repo")
        for key, note in raw_notes.items():
            rel = _m_runtime.resolve_repo_name(key, inventory)
            if rel is None or not isinstance(note, dict) or not isinstance(note.get("reason"), str) \
                    or not note["reason"].strip():
                raise _m_errors.ContractError(f"coverage_notes entry invalid for {key}")
            evidence = note.get("evidence") or []
            if not evidence or not isinstance(evidence, list):
                raise _m_errors.ContractError(f"coverage_notes evidence must be a non-empty array for {rel}")
            norm_ev = [_m_evidence.verify_evidence_item(ev, state["workspace_root"], inventory, rel,
                                            label=f"coverage_notes[{rel}].evidence", workspace_config=workspace_config)
                       for ev in evidence]
            coverage_notes[rel] = {"reason": note["reason"].strip(), "evidence": norm_ev}
    return spec_gap_policy, spec_items, coverage_notes


def _normalize_scope_matrix_binding(scope_doc, state, inventory, expansion, all_names, spec_items,
                                    question_dispositions, pipeline_v2):
    matrix_binding = bool((state.get("policies") or {}).get("matrix_binding"))
    base_matrix = state.get("contract_matrix") \
        or (state.get("impact_map") or {}).get("contract_matrix") or []
    raw_matrix = scope_doc.get("contract_matrix")
    matrix_rows = None
    if matrix_binding:
        matrix_rows = _m_matrix.normalize_matrix_rows(raw_matrix if raw_matrix is not None else base_matrix,
                                            inventory, require_repos=True)
        if expansion:
            new_by_id = {r["id"]: r for r in matrix_rows}
            for old in base_matrix:
                if new_by_id.get(old["id"]) != old:
                    raise _m_errors.ContractError(f"scope expansion may add matrix rows but must not change existing row: {old['id']}")
        if not (expansion and raw_matrix is None):
            covered_items = [s["item"] for s in spec_items if s.get("disposition") == "covered"]
            _m_matrix.validate_matrix_coverage(matrix_rows, all_names, covered_items)
    elif raw_matrix is not None:
        matrix_rows = raw_matrix if not raw_matrix else _m_matrix.normalize_matrix_rows(
            raw_matrix, inventory, require_repos=False)
    else:
        matrix_rows = copy.deepcopy(base_matrix)

    owner_matrix_diff = None
    if pipeline_v2 and not expansion:
        matrix_id_set = {r["id"] for r in matrix_rows or []}
        for entry in question_dispositions:
            if entry["disposition"] == "deferred":
                for rid in entry["affects_rows"]:
                    if rid not in matrix_id_set:
                        raise _m_errors.ContractError(f"deferred question {entry['id']} affects_rows references "
                                            f"unknown matrix row: {rid}")
        accepted_rows = (state.get("chief_acceptance") or {}).get("accepted_matrix") or base_matrix or []
        owner_matrix_diff = _m_matrix.diff_contract_matrix_rows(accepted_rows, matrix_rows or [])
    include_matrix_digest = matrix_binding or raw_matrix is not None
    return matrix_rows, matrix_binding, owner_matrix_diff, include_matrix_digest


def _normalize_scope_accepted_findings(scope_doc, state, expansion):
    pend = state.get("pending_owner_action") or {}
    from_p0_blocked = pend.get("kind") == "phase0_blocked" and not expansion
    accepted_findings = []
    raw_af = scope_doc.get("accepted_findings")
    if raw_af is not None:
        if not isinstance(raw_af, list):
            raise _m_errors.ContractError("accepted_findings must be an array of {id, reason} objects")
        seen_af = set()
        for item in raw_af:
            if not isinstance(item, dict) or set(item) - {"id", "reason"} \
                    or not isinstance(item.get("id"), str) or not item["id"].strip() \
                    or not isinstance(item.get("reason"), str) or not item["reason"].strip():
                raise _m_errors.ContractError("each accepted_findings entry requires non-empty id and reason strings only")
            aid = item["id"].strip()
            if aid in seen_af:
                raise _m_errors.ContractError(f"duplicate accepted_findings id: {aid}")
            seen_af.add(aid)
            accepted_findings.append({"id": aid, "reason": item["reason"].strip()})
        accepted_findings.sort(key=lambda x: x["id"])
    if from_p0_blocked:
        impact = state.get("impact_map") if isinstance(state.get("impact_map"), dict) else {}
        impact_repos = impact.get("repos")
        matrix_for_map = state.get("contract_matrix") or impact.get("contract_matrix") or []
        change_rows = [r for r in (impact_repos or []) if isinstance(r, dict) and r.get("disposition") == "change"] \
            if isinstance(impact_repos, list) else []
        if not isinstance(impact_repos, list) or not change_rows or not matrix_for_map:
            raise _m_errors.ContractError("approve-scope from phase0_blocked is not offered when no valid impact map and matrix exist")
        open_f_ids = sorted({str(f.get("id")) for f in (pend.get("findings") or [])
                             if isinstance(f, dict) and f.get("id") is not None and str(f.get("id")).strip()})
        given_af_ids = {a["id"] for a in accepted_findings}
        missing_af = sorted(set(open_f_ids) - given_af_ids)
        extra_af = sorted(given_af_ids - set(open_f_ids))
        if missing_af or extra_af:
            raise _m_errors.ContractError("accepted_findings must list exactly every open blocking finding of this phase0_blocked stop "
                                f"(missing={missing_af}, unknown={extra_af})")
    elif raw_af:
        raise _m_errors.ContractError("accepted_findings is only accepted when approving from a phase0_blocked owner stop")
    return accepted_findings


def build_normalized_scope(scope_doc, state, inventory, workspace_config, check_ids, expansion=False,
                           declared_checks=None, check_templates=None):
    gen_pool = {}
    if declared_checks is not None:
        for source in (state.get("generated_checks") or [],
                       (state.get("impact_map") or {}).get("generated_checks") or [],
                       (state.get("scope") or {}).get("generated_checks") or []):
            for gc in source:
                if isinstance(gc, dict) and gc.get("id"):
                    gen_pool.setdefault(gc["id"], gc)
    all_map = dict(gen_pool)
    for c in (declared_checks or []):
        if isinstance(c, dict) and c.get("id"):
            all_map[c["id"]] = c
    used_generated = {}
    all_known_ids = set(check_ids) | set(all_map)
    if not isinstance(scope_doc, dict):
        raise _m_errors.ContractError("scope file must be a JSON object")
    allowed_top = {"repos", "assumptions", "spec_item_coverage", "spec_gap_policy", "rebaseline", "coverage_notes",
                   "contract_matrix", "confirmed_examples", "question_dispositions", "accepted_findings"}
    if set(scope_doc) - allowed_top:
        raise _m_errors.ContractError(f"scope file has unsupported keys: {sorted(set(scope_doc) - allowed_top)}")
    raw_repos = scope_doc.get("repos")
    if not isinstance(raw_repos, list) or not raw_repos:
        raise _m_errors.ContractError("scope repos must be a non-empty array")
    old_repos = {r["repo"]: copy.deepcopy(r) for r in (state.get("scope") or {}).get("repos") or []}
    merged = {rel: dict(entry) for rel, entry in old_repos.items()} if expansion else {}
    ctx = {"state": state, "inventory": inventory, "workspace_config": workspace_config,
           "check_ids": check_ids, "expansion": expansion, "old_repos": old_repos,
           "declared_checks": declared_checks, "check_templates": check_templates,
           "all_map": all_map, "used_generated": used_generated, "all_known_ids": all_known_ids}
    delta_rels = []
    for raw in raw_repos:
        _m_scope._normalize_scope_repo_entry(raw, delta_rels, merged, ctx)

    all_repos = [merged[k] for k in sorted(merged)]
    all_names = _m_scope._validate_scope_waves_and_gates(
        all_repos, declared_checks, workspace_config, all_map, inventory)
    assumptions = _m_scope._normalize_scope_assumptions(scope_doc, state, expansion)
    pipeline_v2 = state.get("phase0_pipeline_version") == 2
    confirmed_examples = copy.deepcopy(state.get("confirmed_examples") or [])
    question_dispositions = copy.deepcopy(state.get("question_dispositions") or [])
    deferred_row_ids = list(state.get("deferred_row_ids") or [])
    if pipeline_v2 and not expansion:
        confirmed_examples = _m_scope._confirm_scope_worked_examples(scope_doc, state)
        assumptions, question_dispositions, deferred_row_ids = _m_scope._apply_scope_question_dispositions(
            scope_doc, state, assumptions)

    spec_gap_policy, spec_items, coverage_notes = _m_scope._validate_scope_policy_and_coverage(
        scope_doc, state, inventory, workspace_config, expansion, assumptions)
    matrix_rows, matrix_binding, owner_matrix_diff, include_matrix_digest = _m_scope._normalize_scope_matrix_binding(
        scope_doc, state, inventory, expansion, all_names, spec_items, question_dispositions, pipeline_v2)
    accepted_findings = _m_scope._normalize_scope_accepted_findings(scope_doc, state, expansion)

    scope_payload = {"repos": all_repos, "spec_item_coverage": spec_items}
    rebaseline = bool(scope_doc.get("rebaseline", False))
    target_version = int(state.get("scope_version") or 0) + 1
    digest_payload = {"scope": scope_payload, "assumptions": assumptions,
                      "coverage_notes": coverage_notes,
                      "spec_gap_policy": spec_gap_policy, "scope_version": target_version,
                      "spec_version": state.get("spec_version", 1), "rebaseline": rebaseline}
    if accepted_findings:
        digest_payload["accepted_findings"] = accepted_findings
    if declared_checks is not None and used_generated:
        digest_payload["generated_checks"] = [used_generated[k] for k in sorted(used_generated)]
    matrix_digest = _m_files.canonical_digest(matrix_rows)
    if include_matrix_digest:
        digest_payload["contract_matrix_sha256"] = matrix_digest
    if pipeline_v2 and not expansion:
        digest_payload["confirmed_examples_sha256"] = _m_files.canonical_digest(confirmed_examples)
        digest_payload["question_dispositions"] = question_dispositions
        digest_payload["deferred_row_ids"] = deferred_row_ids
        digest_payload["owner_matrix_diff"] = owner_matrix_diff or []
    scope_sha = _m_files.canonical_digest(digest_payload)
    return {"scope": scope_payload, "assumptions": assumptions, "spec_item_coverage": spec_items,
            "spec_gap_policy": spec_gap_policy, "coverage_notes": coverage_notes,
            "scope_version": target_version, "rebaseline": rebaseline,
            "contract_matrix": matrix_rows, "contract_matrix_sha256": matrix_digest,
            "matrix_binding": matrix_binding,
            "confirmed_examples": confirmed_examples, "question_dispositions": question_dispositions,
            "deferred_row_ids": deferred_row_ids, "owner_matrix_diff": owner_matrix_diff or [],
            "owner_approval_digest": _m_files.canonical_digest({"scope_sha256": scope_sha,
                                                       "owner_matrix_diff": owner_matrix_diff or [],
                                                       "assumptions": assumptions}),
            "accepted_findings": accepted_findings,
            "generated_checks": [used_generated[k] for k in sorted(used_generated)]
            if declared_checks is not None else [],
            "scope_sha256": scope_sha}


def find_scope_violations(baseline_snap, current_snap, patterns):
    changes = _m_snapshots.changed_paths(baseline_snap, current_snap)
    ordinary = []
    hard = []

    def is_scope_violation(path):
        entry = current_snap.get(path) or {}
        if entry.get("type") == "dir" and baseline_snap.get(path) is None:
            if _m_snapshots.allowed(path, patterns):
                return False
            prefix = path + "/"
            return not any(c.startswith(prefix) and (current_snap.get(c) or {}).get("type") != "dir" for c in changes)
        return not _m_snapshots.allowed(path, patterns)

    for path in changes:
        entry = current_snap.get(path) or baseline_snap.get(path) or {}
        if _m_snapshots.contains_git_segment(path) or _m_secret_guard.secret_file_path(path):
            hard.append(path)
        elif entry.get("type") in ("link", "dirlink"):
            hard.append(path)
        elif is_scope_violation(path):
            ordinary.append(path)
    return sorted(ordinary), sorted(hard)


def compute_workspace_coverage(state, workspace_root, inventory, baseline, current, repo_tree_hashes,
                               latest_checks, required_coverage_cfg, required_spec_items_cfg,
                               required_dod_checks=None):
    scope_repos = {r["repo"]: r for r in (state.get("scope") or {}).get("repos") or []}
    universe = set(scope_repos)
    unresolved_required = []
    for item in required_coverage_cfg or []:
        resolved = _m_runtime.resolve_repo_name(item, inventory)
        if resolved is None:
            unresolved_required.append(item)
        else:
            universe.add(resolved)
    errors = [f"required coverage repo not inventoried: {r}" for r in sorted(unresolved_required)]
    impact_rows = {r["repo"]: r for r in (state.get("impact_map") or {}).get("repos") or []}
    notes = state.get("coverage_notes") or {}
    rows = []
    for rel in sorted(universe):
        prefix = rel + "/"
        changed_ws = sorted(
            k for k in set(baseline) | set(current)
            if k.startswith(prefix)
            and baseline.get(k) != current.get(k)
            and (current.get(k) or baseline.get(k) or {}).get("type") != "dir")
        scope_entry = scope_repos.get(rel) or {}
        branch = scope_entry.get("expected_branch") or next(
            (e.get("branch") for e in inventory if e["path"] == rel), "")
        row = {"service": rel, "repo": rel, "branch": branch,
               "from_branch": scope_entry.get("base_branch") or ""}
        if changed_ws:
            row["disposition"] = "changed"
            row["files"] = changed_ws
            green_checks = []
            for cid, result in sorted((latest_checks or {}).items()):
                if result.get("exit_code") == 0 and (result.get("repo_tree_hashes") or {}).get(rel) \
                        == (repo_tree_hashes or {}).get(rel):
                    green_checks.append(cid)
            row["green_checks"] = green_checks
            row["checks"] = [{"id": cid, "exit_code": 0} for cid in green_checks]
            required_for_repo = set(scope_entry.get("checks") or [])
            for dc in required_dod_checks or []:
                if not dc.get("repo") or _m_runtime.resolve_repo_name(dc["repo"], inventory) == rel:
                    required_for_repo.add(dc["id"])
            missing_checks = sorted(required_for_repo - set(green_checks)) if scope_entry else []
            if missing_checks:
                errors.append(f"repo {rel} has non-current-green scope checks: {missing_checks}")
        else:
            note = notes.get(rel) or {}
            reason = note.get("reason") or scope_entry.get("no_changes_reason") \
                or (impact_rows.get(rel) or {}).get("no_changes_reason") or ""
            evidence = note.get("evidence") or (impact_rows.get(rel) or {}).get("evidence") or []
            verified_evidence = []
            if isinstance(reason, str) and reason.strip() and isinstance(evidence, list) and evidence:
                try:
                    verified_evidence = [_m_evidence.verify_evidence_item(ev, workspace_root, inventory, rel,
                                                              label=f"coverage[{rel}]") for ev in evidence]
                except _m_errors.ContractError as exc:
                    errors.append(f"invalid coverage evidence for {rel}: {exc}")
            else:
                errors.append(f"unchanged/unscoped repo {rel} lacks non-empty reason or evidence")
            row["disposition"] = "not_required"
            row["reason"] = reason.strip() if isinstance(reason, str) else ""
            row["evidence"] = verified_evidence or evidence
            row["verified"] = bool(verified_evidence)
            row["files"] = []
        rows.append(row)

    spec_cov = {row["item"]: row for row in (state.get("spec_item_coverage") or [])}
    for item in required_spec_items_cfg or []:
        entry = spec_cov.get(item)
        if not entry:
            errors.append(f"missing spec item coverage: {item}")
            continue
        if not str(entry.get("reason") or "").strip():
            errors.append(f"empty spec item coverage reason: {item}")
        if entry.get("disposition") == "covered":
            refs = entry.get("repos") or sorted(scope_repos)
            if not refs or any(r not in scope_repos and r not in universe for r in refs):
                errors.append(f"spec item covered row has invalid repo refs: {item}")
    return {"ok": not errors, "errors": sorted(set(errors)), "rows": rows}


def _expansion_request_id(action):
    req_id = (action or {}).get("request_id")
    if isinstance(req_id, str) and req_id.strip():
        return req_id.strip()
    return "exp-" + _m_files.canonical_digest({"candidates": (action or {}).get("candidates") or [],
                                      "scope_version": (action or {}).get("scope_version")})[:16]



def blocker_dependent_repos(scope_repos, seed_repos, include_seeds=True):
    seeds = {r for r in (seed_repos or []) if r}
    rev_deps = {}
    for row in scope_repos or []:
        rel = row.get("repo")
        for dep in row.get("depends_on") or []:
            rev_deps.setdefault(dep, set()).add(rel)
    seen = set(seeds) if include_seeds else set()
    stack = sorted(seeds)
    while stack:
        cur = stack.pop()
        for nxt in sorted(rev_deps.get(cur) or ()):
            if nxt not in seen:
                seen.add(nxt)
                stack.append(nxt)
    return sorted(seen)


def open_blockers_owner_action(blockers):
    items = [copy.deepcopy(b) for b in (blockers or [])]
    if not items:
        return None
    cmds = []
    for item in items:
        raw = []
        if isinstance(item.get("commands"), list):
            raw.extend(x for x in item["commands"] if isinstance(x, str))
        if isinstance(item.get("command"), str):
            raw.append(item["command"])
        for entry in raw:
            for line in entry.splitlines():
                line = line.strip()
                if line and line not in cmds:
                    cmds.append(line)
    blocked_repos = sorted({r for it in items for r in (it.get("blocked_repos") or [])})
    command_text = "\n".join(cmds)
    if len(items) == 1:
        out = dict(items[0])
        out.update({"items": items, "commands": cmds, "command": command_text,
                    "blocked_repos": blocked_repos, "is_blocker_collection": True})
        return out
    return {"kind": "open_blockers", "items": items, "commands": cmds, "command": command_text,
            "blocked_repos": blocked_repos, "is_blocker_collection": True,
            "detail": "Several repositories are blocked by independent items. Resolve them with each item's "
                      "command below; when the last item is resolved, run the delivery with run to continue."}


def finding_scope_repos(state, item, fallback=None):
    f = item.get("finding") if isinstance(item, dict) and isinstance(item.get("finding"), dict) else (item or {})
    scope_repos = [r["repo"] for r in ((state.get("scope") or {}).get("repos") or []) if r.get("repo")]
    frepo = f.get("repo") if isinstance(f, dict) else None
    loc_raw = (f.get("location") or f.get("file")) if isinstance(f, dict) else None
    loc = str(loc_raw).split(":", 1)[0] if loc_raw else ""
    matched = []
    for rel in scope_repos:
        if frepo == rel or (loc and (loc == rel or loc.startswith(rel + "/"))):
            if rel not in matched:
                matched.append(rel)
    if not matched and fallback:
        matched = [r for r in fallback if r in scope_repos or not scope_repos]
    return sorted(dict.fromkeys(matched))


def record_correction_note(state, repos, note):
    by_repo = state.setdefault("correction_by_repo", {})
    clean_note = (note or "").strip()
    if not clean_note:
        return
    for rel in repos or []:
        prev = by_repo.get(rel) or ""
        if clean_note not in prev:
            by_repo[rel] = (prev + "\n\n" + clean_note).strip() if prev else clean_note
    pc = state.get("pending_correction") or ""
    if clean_note not in pc:
        state["pending_correction"] = (clean_note + "\n\n" + pc).strip() if pc else clean_note


def apply_decision_correction_state(state, fallback_phase="plan"):
    by_repo = state.get("correction_by_repo") or {}
    decision_repos = sorted(by_repo.keys())
    if state.get("open_blockers"):
        merged = sorted(set(state.get("correction_repos") or []) | set(decision_repos))
        state["correction_repos"] = merged or None
        return False
    target_repos = decision_repos or list(state.get("correction_repos") or [])
    if state.get("workspace_root"):
        if target_repos:
            state["correction_repos"] = sorted(dict.fromkeys(target_repos))
            state["phase"] = "executor"
            state["active_attempt"] = None
            if state.get("checkpoints"):
                state["checkpoints"][-1]["run_mode"] = "targeted"
            clean_map = state.setdefault("repo_clean_executor_tree", {})
            for rel in state["correction_repos"]:
                clean_map.pop(rel, None)
            state["repo_clean_executor_tree"] = clean_map
            return True
        state["phase"] = fallback_phase if fallback_phase in ("plan", "checks", "executor") else "plan"
        state["active_attempt"] = None
        return False
    state["phase"] = "executor"
    state["active_attempt"] = None
    return True
