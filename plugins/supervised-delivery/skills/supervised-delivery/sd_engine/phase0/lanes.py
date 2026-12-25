"""Analyst lane splitting, lane output validation and result merging."""

import copy
import re
import sys

from sd_engine import contract as _m_contract
from sd_engine import errors as _m_errors
from sd_engine import evidence as _m_evidence
from sd_engine import matrix as _m_matrix
_m_phase0_lanes = sys.modules[__name__]
from sd_engine import runtime as _m_runtime
from sd_engine import snapshots as _m_snapshots



PHASE0_GAP_EXTRA_KEYS = ("spec_ref", "options", "affects_rows", "why_it_matters", "context")


def split_spec_blocks(spec_sources):
    blocks = []
    fence_open = re.compile(r"^\s*(```|~~~)")
    heading_re = re.compile(r"^\s*#{1,6}\s+")
    list_re = re.compile(r"^\s*(?:[-*+]|\d{1,3}[.)])\s+")
    for source in spec_sources or []:
        content = source.get("content") or ""
        source_path = source.get("path") or ""
        lines = content.splitlines()
        i = 0
        while i < len(lines):
            line = lines[i]
            if not line.strip():
                i += 1
                continue
            start = i
            fence = fence_open.match(line)
            if fence:
                marker = fence.group(1)
                i += 1
                while i < len(lines):
                    if lines[i].lstrip().startswith(marker):
                        i += 1
                        break
                    i += 1
            elif heading_re.match(line) or line.lstrip().startswith("|"):
                i += 1
            elif list_re.match(line):
                i += 1
                while i < len(lines) and lines[i].strip() and not list_re.match(lines[i]) \
                        and lines[i].startswith((" ", "\t")) and not heading_re.match(lines[i]) \
                        and not fence_open.match(lines[i]):
                    i += 1
            else:
                i += 1
                while i < len(lines) and lines[i].strip() and not heading_re.match(lines[i]) \
                        and not lines[i].lstrip().startswith("|") and not list_re.match(lines[i]) \
                        and not fence_open.match(lines[i]):
                    i += 1
            text = "\n".join(lines[start:i])
            if text.strip():
                blocks.append({"id": f"B{len(blocks) + 1}", "source": source_path,
                               "lines": [start + 1, i], "text": text})
    return blocks


def compute_analyst_lane_split(inventory, workspace_config, task_size, max_parallel=None):
    non_excluded = []
    for entry in inventory or []:
        rel = entry["path"]
        if entry.get("excluded") or _m_runtime.excluded_repo_rel(rel, workspace_config):
            continue
        non_excluded.append(rel)
    non_excluded_sorted = sorted(non_excluded)
    if task_size == "S":
        lane_count = 1
    else:
        lane_count = max_parallel if max_parallel in (1, 2) else (workspace_config.get("max_parallel_discovery") or 2)
        if lane_count not in (1, 2):
            lane_count = 2
    explicit = workspace_config.get("discovery_lane_split")
    shares = []
    if explicit:
        resolved_lanes = []
        for group in explicit:
            lane_repos = []
            for item in group:
                rel = _m_runtime.resolve_repo_name(item, inventory or [])
                if rel is None or rel not in non_excluded:
                    raise _m_errors.ContractError(f"discovery_lane_split entry is not a non-excluded inventoried repo: {item!r}")
                if rel not in lane_repos:
                    lane_repos.append(rel)
            resolved_lanes.append(lane_repos)
        if len(resolved_lanes) > 2:
            raise _m_errors.ContractError("discovery_lane_split supports at most 2 lanes")
        if lane_count == 1:
            merged = []
            for group in resolved_lanes:
                for rel in group:
                    if rel not in merged:
                        merged.append(rel)
            shares = [sorted(merged) or non_excluded_sorted]
        else:
            shares = [sorted(g) for g in resolved_lanes]
    else:
        required_first = []
        for item in workspace_config.get("required_coverage_repos") or []:
            rel = _m_runtime.resolve_repo_name(item, inventory or [])
            if rel and rel in non_excluded and rel not in required_first:
                required_first.append(rel)
        ordered = required_first + [r for r in non_excluded_sorted if r not in required_first]
        shares = [[] for _ in range(lane_count)]
        for idx, rel in enumerate(ordered):
            shares[idx % lane_count].append(rel)
        shares = [sorted(s) for s in shares]
    seen = set()
    for group in shares:
        for rel in group:
            if rel in seen:
                raise _m_errors.ContractError(f"discovery_lane_split assigns repo {rel} to more than one lane")
            seen.add(rel)
    active_pairs = [(f"lane-{idx}", group) for idx, group in enumerate(shares) if group]
    return [lid for lid, _g in active_pairs], {lid: group for lid, group in active_pairs}


def _analyst_row_matches_share(rel, share):
    return rel in share


def _apply_analyst_lane_row_optional_fields(row, lane_id, rel, norm, check_ids, gen_acc, top_known_ids,
                                            declared_checks):
    for optional_key in ("notes", "instruction", "commit_title", "no_changes_reason"):
        if optional_key in row:
            value = row[optional_key]
            if not isinstance(value, str) or not value.strip():
                raise _m_errors.ContractError(f"{lane_id} {optional_key} must be non-empty for {rel}")
            if optional_key == "commit_title" and ("\n" in value or not value.isascii()
                                                 or not re.search(r"[A-Za-z]", value)):
                raise _m_errors.ContractError(f"{lane_id} commit_title must be single-line English ASCII for {rel}")
            if optional_key == "commit_title" and _m_contract.commit_title_trace_violations(value.strip(), rel):
                raise _m_errors.ContractError(f"{lane_id} commit_title for {rel} contains forbidden process trace "
                                    f"values: {value.strip()!r}")
            norm[optional_key] = value.strip()
    if "publish_after" in row:
        if type(row["publish_after"]) is not bool:
            raise _m_errors.ContractError(f"{lane_id} publish_after must be boolean for {rel}")
        if row["publish_after"]:
            norm["publish_after"] = True
    if "baseline_may_fail" in row:
        bmf = row["baseline_may_fail"]
        allowed_bmf = set(check_ids) | set(gen_acc) | top_known_ids if declared_checks is not None \
            else set(check_ids)
        if not isinstance(bmf, list) or any(c not in allowed_bmf for c in bmf):
            raise _m_errors.ContractError(f"{lane_id} baseline_may_fail must list declared check IDs for {rel}")
        norm["baseline_may_fail"] = sorted(set(bmf))
    if "spec_items" in row:
        if not isinstance(row["spec_items"], list) or any(not isinstance(s, str) or not s.strip()
                                                         for s in row["spec_items"]):
            raise _m_errors.ContractError(f"{lane_id} spec_items must be non-empty strings for {rel}")
        norm["spec_items"] = list(dict.fromkeys(s.strip() for s in row["spec_items"]))
    if "document_paths" in row:
        if not isinstance(row["document_paths"], list) or not row["document_paths"] \
                or any(not isinstance(p, str) or not p.strip() for p in row["document_paths"]):
            raise _m_errors.ContractError(f"{lane_id} document_paths must be non-empty strings for {rel}")
        norm["document_paths"] = sorted(set(p.strip() for p in row["document_paths"]))


def _normalize_analyst_lane_row(row, lane_id, share_set, workspace_root, inventory, workspace_config,
                                check_ids, top_checks, declared_checks, gen_acc, unmatched_repos,
                                top_known_ids, check_templates, seen_repos):
    allowed_row_keys = {"repo", "disposition", "reason", "evidence", "allowed_writes", "expected_branch",
                        "base_branch", "depends_on", "checks", "notes", "instruction", "commit_title",
                        "no_changes_reason", "spec_items", "publish_after", "baseline_may_fail", "document_paths",
                        "check_template", "check_params"}
    if not isinstance(row, dict) or set(row) - allowed_row_keys:
        raise _m_errors.ContractError(f"{lane_id} impact row keys invalid: "
                            f"{sorted(set(row) - allowed_row_keys) if isinstance(row, dict) else row}")
    rel = _m_runtime.resolve_repo_name(row.get("repo"), inventory)
    if rel is None:
        raise _m_errors.ContractError(f"{lane_id} row repo is not an inventoried repository: {row.get('repo')!r}")
    if not _m_phase0_lanes._analyst_row_matches_share(rel, share_set):
        raise _m_errors.ContractError(f"{lane_id} owns rows only for its share: {rel} is outside lane share {sorted(share_set)}")
    if rel in seen_repos:
        raise _m_errors.ContractError(f"{lane_id} lists repository twice: {rel}")
    seen_repos.add(rel)
    disposition = row.get("disposition")
    if disposition not in ("change", "not_required"):
        raise _m_errors.ContractError(f"{lane_id} disposition must be change or not_required for {rel}")
    reason = row.get("reason")
    if not isinstance(reason, str) or not reason.strip():
        raise _m_errors.ContractError(f"{lane_id} reason must be non-empty for {rel}")
    raw_ev = row.get("evidence")
    if not isinstance(raw_ev, list) or not raw_ev:
        raise _m_errors.ContractError(f"{lane_id} evidence must be a non-empty array for {rel}")
    evidence = [_m_evidence.verify_evidence_item(ev, workspace_root, inventory, rel,
                                     label=f"{lane_id}.evidence[{rel}]", workspace_config=workspace_config)
                for ev in raw_ev]
    if disposition == "not_required":
        item = {"repo": rel, "disposition": "not_required", "reason": reason.strip(), "evidence": evidence}
        if isinstance(row.get("no_changes_reason"), str) and row["no_changes_reason"].strip():
            item["no_changes_reason"] = row["no_changes_reason"].strip()
        return item
    if _m_runtime.excluded_repo_rel(rel, workspace_config) \
            or next(e for e in inventory if e["path"] == rel).get("excluded"):
        raise _m_errors.ContractError(f"{lane_id} excluded repository cannot be marked change: {rel}")
    patterns = _m_snapshots.validate_allowed_write_patterns(row.get("allowed_writes"), f"{lane_id}.allowed_writes[{rel}]")
    branch = row.get("expected_branch")
    if branch is not None and (not isinstance(branch, str) or not branch.strip()):
        raise _m_errors.ContractError(f"{lane_id} expected_branch must be non-empty when set for {rel}")
    base_branch = row.get("base_branch") or workspace_config.get("default_base_branch")
    if declared_checks is None:
        row_checks = row.get("checks")
        if row_checks is None:
            row_checks = list(top_checks) if top_checks else sorted(check_ids)[:1]
        if not isinstance(row_checks, list) or not row_checks \
                or any(not isinstance(c, str) or c not in check_ids for c in row_checks):
            raise _m_errors.ContractError(f"{lane_id} checks must be declared check IDs for {rel}")
    else:
        pool = list(declared_checks) + list(gen_acc.values())
        row_checks, new_gen, unmatched_row = _m_contract.resolve_repo_row_checks(
            rel, row.get("checks"), top_checks, check_ids, pool, workspace_root, inventory,
            templates=check_templates, check_template=row.get("check_template"),
            check_params=row.get("check_params"))
        for gcheck in new_gen:
            gen_acc[gcheck["id"]] = gcheck
        if unmatched_row:
            unmatched_repos.add(rel)
            row_checks = []
    depends = row.get("depends_on") or []
    if not isinstance(depends, list) or any(not isinstance(d, str) or not d.strip() for d in depends):
        raise _m_errors.ContractError(f"{lane_id} depends_on must be repo strings for {rel}")
    resolved_deps = []
    for dep in depends:
        dep_rel = _m_runtime.resolve_repo_name(dep, inventory)
        if dep_rel is None:
            raise _m_errors.ContractError(f"{lane_id} depends_on entry does not resolve to a repo: {dep!r}")
        if dep_rel not in resolved_deps:
            resolved_deps.append(dep_rel)
    norm = {"repo": rel, "disposition": "change", "reason": reason.strip(), "evidence": evidence,
            "allowed_writes": patterns, "expected_branch": branch.strip() if branch else None,
            "checks": sorted(set(row_checks)), "depends_on": sorted(resolved_deps)}
    if base_branch:
        norm["base_branch"] = str(base_branch).strip()
    _m_phase0_lanes._apply_analyst_lane_row_optional_fields(
        row, lane_id, rel, norm, check_ids, gen_acc, top_known_ids, declared_checks)
    return norm


def _validate_analyst_lane_gaps(candidate, lane_id, block_ids, internal_ids, fail):
    raw_gaps = candidate.get("spec_gaps") or []
    if not isinstance(raw_gaps, list):
        fail(f"{lane_id} spec_gaps must be an array")
        raw_gaps = []
    gaps = []
    gap_ids = set()
    base_internal_tokens = [lane_id] + [t for t in (internal_ids or []) if isinstance(t, str) and t.strip()]
    for idx, gap in enumerate(raw_gaps):
        try:
            if not isinstance(gap, dict) or set(gap) - ({"id", "question"} | set(_m_phase0_lanes.PHASE0_GAP_EXTRA_KEYS)):
                raise _m_errors.ContractError(f"{lane_id} spec_gaps item has unsupported keys")
            gid = gap.get("id") or f"{lane_id}-g{idx + 1}"
            if not isinstance(gid, str) or not gid.strip():
                raise _m_errors.ContractError(f"{lane_id} spec_gaps id must be non-empty")
            gid = gid.strip()
            if gid in gap_ids:
                raise _m_errors.ContractError(f"{lane_id} duplicate spec_gaps id: {gid}")
            gap_ids.add(gid)
            item_errors = []
            if not isinstance(gap.get("question"), str) or not gap["question"].strip():
                item_errors.append(f"{lane_id} spec_gaps question must be non-empty")
            sref = gap.get("spec_ref")
            if not isinstance(sref, str) or not sref.strip() or sref.strip() not in block_ids:
                item_errors.append(f"{lane_id} gap {gid} spec_ref must be an existing spec block ID from "
                                   f"SPEC BLOCKS JSON (got {sref!r})")
            norm_gap = {"id": gid, "question": (gap.get("question") or "").strip()
                        if isinstance(gap.get("question"), str) else ""}
            if isinstance(sref, str) and sref.strip():
                norm_gap["spec_ref"] = sref.strip()
            for key in _m_phase0_lanes.PHASE0_GAP_EXTRA_KEYS:
                if key == "spec_ref" or key not in gap or gap[key] is None:
                    continue
                val = gap[key]
                if key == "options":
                    if not isinstance(val, list) or any(not isinstance(o, str) or not o.strip() for o in val):
                        item_errors.append(f"{lane_id} gap options must be an array of non-empty strings")
                    else:
                        norm_gap[key] = [o.strip() for o in val]
                elif key == "affects_rows":
                    if not isinstance(val, list) or any(not isinstance(o, str) or not o.strip() for o in val):
                        item_errors.append(f"{lane_id} gap affects_rows must be an array of row id strings")
                    else:
                        norm_gap[key] = list(dict.fromkeys(val))
                else:
                    if not isinstance(val, str) or not val.strip():
                        item_errors.append(f"{lane_id} gap {key} must be a non-empty string")
                    else:
                        norm_gap[key] = val.strip()
            leak_tokens = base_internal_tokens + [gid]
            check_texts = [norm_gap.get("question")] + list(norm_gap.get("options") or []) \
                + [norm_gap.get("why_it_matters"), norm_gap.get("context")]
            for text in check_texts:
                hit = _m_runtime._contains_any_token(text, leak_tokens)
                if hit:
                    item_errors.append(f"{lane_id} gap {gid} text/options/reasons must not contain run internal IDs "
                                       f"(found {hit!r})")
                    break
            if item_errors:
                for msg in item_errors:
                    fail(msg)
                continue
            gaps.append(norm_gap)
        except _m_errors.ContractError as exc:
            fail(str(exc))
    return gaps, gap_ids


def _validate_analyst_lane_matrix(candidate, lane_id, inventory, block_ids, share_set, fail):
    spec_items = []
    try:
        spec_items = _m_matrix.normalize_spec_item_coverage(candidate.get("spec_item_coverage") or [], [], inventory)
    except _m_errors.ContractError as exc:
        fail(str(exc))
    raw_matrix = candidate.get("contract_matrix") or []
    if not isinstance(raw_matrix, list):
        fail(f"{lane_id} contract_matrix must be an array")
        raw_matrix = []
    local_row_ids = {r.get("id").strip() for r in raw_matrix
                     if isinstance(r, dict) and isinstance(r.get("id"), str) and r.get("id").strip()}
    matrix_rows = []
    seen_matrix_ids = set()
    for raw_row in raw_matrix:
        try:
            row = _m_matrix.normalize_matrix_rows([raw_row], inventory, require_repos=True, label="contract_matrix")[0]
            if row["id"] in seen_matrix_ids:
                raise _m_errors.ContractError(f"{lane_id} duplicate contract_matrix row id: {row['id']}")
            seen_matrix_ids.add(row["id"])
            if not set(row.get("repos") or []) <= share_set:
                raise _m_errors.ContractError(f"{lane_id} matrix row {row['id']} owns repos outside its share: "
                                    f"{row.get('repos')} not subset of {sorted(share_set)}")
            cited_blocks = list(dict.fromkeys((row.get("blocks") or []) + (row.get("source_blocks") or [])))
            unknown_blocks = sorted(set(cited_blocks) - block_ids)
            if unknown_blocks:
                raise _m_errors.ContractError(f"{lane_id} matrix row {row['id']} cites unknown spec block IDs: {unknown_blocks}")
            if not cited_blocks and not (row.get("owner_decision") or "").strip():
                raise _m_errors.ContractError(f"{lane_id} matrix row {row['id']} has no source: cite at least one spec block "
                                    "in blocks/source_blocks or an owner_decision; uncited rows are invented requirements")
            row["blocks"] = cited_blocks
            matrix_rows.append(row)
        except _m_errors.ContractError as exc:
            fail(str(exc))
    return spec_items, matrix_rows, local_row_ids


def _validate_analyst_lane_dispositions(candidate, lane_id, block_ids, local_row_ids, gap_ids, fail):
    raw_disp = candidate.get("spec_block_dispositions") or []
    if not isinstance(raw_disp, list):
        fail(f"{lane_id} spec_block_dispositions must be an array")
        raw_disp = []
    dispositions = []
    disp_block_ids = set()
    for item in raw_disp:
        try:
            if not isinstance(item, dict):
                raise _m_errors.ContractError(f"{lane_id} spec_block_dispositions entries must be objects")
            bid = item.get("block_id")
            if bid not in block_ids:
                raise _m_errors.ContractError(f"{lane_id} spec_block_dispositions references unknown block ID: {bid!r}")
            disp = item.get("disposition")
            if disp not in ("matrix", "question", "not_applicable"):
                raise _m_errors.ContractError(f"{lane_id} block {bid} disposition must be matrix, question or not_applicable")
            norm_item = {"block_id": bid, "disposition": disp}
            if disp == "matrix":
                rids = item.get("row_ids")
                if not isinstance(rids, list) or not rids or any(r not in local_row_ids for r in rids):
                    raise _m_errors.ContractError(f"{lane_id} block {bid} matrix disposition needs row_ids from its own matrix")
                norm_item["row_ids"] = list(dict.fromkeys(rids))
            elif disp == "question":
                gid = item.get("gap_id")
                if not isinstance(gid, str) or gid not in gap_ids:
                    raise _m_errors.ContractError(f"{lane_id} block {bid} question disposition needs a gap_id from its spec_gaps")
                norm_item["gap_id"] = gid
            else:
                reason = item.get("reason")
                if not isinstance(reason, str) or not reason.strip():
                    raise _m_errors.ContractError(f"{lane_id} block {bid} not_applicable disposition requires a non-empty reason")
                norm_item["reason"] = reason.strip()
            if isinstance(item.get("reason"), str) and item["reason"].strip() and "reason" not in norm_item:
                norm_item["reason"] = item["reason"].strip()
            dispositions.append(norm_item)
            disp_block_ids.add(bid)
        except _m_errors.ContractError as exc:
            fail(str(exc))
    for bid in sorted(block_ids):
        if bid not in disp_block_ids:
            fail(f"{lane_id}: spec block {bid} has no disposition from lane {lane_id}; every lane must give a "
                 "disposition for every spec block with respect to its own share")
    return dispositions


def _validate_analyst_lane_examples(candidate, lane_id, block_ids, local_row_ids, fail):
    raw_examples = candidate.get("examples") or []
    if not isinstance(raw_examples, list):
        fail(f"{lane_id} examples must be an array")
        raw_examples = []
    examples = []
    for ex in raw_examples:
        try:
            if not isinstance(ex, dict):
                raise _m_errors.ContractError(f"{lane_id} each example must be an object")
            inputs = ex.get("inputs")
            expected = ex.get("expected")
            if inputs is None or (isinstance(inputs, (str, list, dict)) and len(inputs) == 0):
                raise _m_errors.ContractError(f"{lane_id} example inputs must be non-empty concrete inputs")
            if expected is None or expected == "" or (isinstance(expected, (list, dict)) and len(expected) == 0):
                raise _m_errors.ContractError(f"{lane_id} example expected result must be present and concrete")
            reasoning = None
            for rk in ("reasoning", "calculation", "steps"):
                rv = ex.get(rk)
                if isinstance(rv, str) and rv.strip():
                    reasoning = rv.strip()
                    break
                if isinstance(rv, list) and rv and all(isinstance(s, str) and s.strip() for s in rv):
                    reasoning = " -> ".join(s.strip() for s in rv)
                    break
            if not reasoning:
                raise _m_errors.ContractError(f"{lane_id} example requires non-empty reasoning/calculation steps")
            spec_block = ex.get("spec_block") or ex.get("block_id")
            if spec_block not in block_ids:
                raise _m_errors.ContractError(f"{lane_id} example spec_block must reference a known spec block ID: {spec_block!r}")
            mrow = ex.get("matrix_row") or ex.get("matrix_row_id")
            if mrow not in local_row_ids:
                raise _m_errors.ContractError(f"{lane_id} example matrix_row must reference one of its own matrix row IDs: {mrow!r}")
            examples.append({"inputs": copy.deepcopy(inputs), "expected": copy.deepcopy(expected),
                             "reasoning": reasoning, "spec_block": spec_block, "matrix_row": mrow})
        except _m_errors.ContractError as exc:
            fail(str(exc))
    return examples


def validate_analyst_lane_output(candidate, lane_id, share, workspace_root, inventory, workspace_config,
                                 check_ids, spec_blocks, internal_ids=None, declared_checks=None,
                                 check_templates=None):
    errors = []

    def fail(msg):
        errors.append(str(msg))

    block_ids = {b["id"] for b in spec_blocks}
    share_set = set(share)
    if not isinstance(candidate, dict):
        raise _m_errors.ContractError(f"analyst lane {lane_id} output must be a JSON object")
    allowed_top = {"summary", "repos", "spec_gaps", "spec_item_coverage", "contract_matrix", "checks",
                   "spec_block_dispositions", "examples", "cross_lane_notes"}
    if set(candidate) - allowed_top:
        fail(f"{lane_id} output has unsupported keys: {sorted(set(candidate) - allowed_top)}")
    summary_raw = candidate.get("summary")
    if summary_raw is not None and (not isinstance(summary_raw, str) or not summary_raw.strip()):
        fail(f"{lane_id} summary must be a non-empty string when present")
    gen_acc = {}
    unmatched_repos = set()
    top_known_ids = set(check_ids) | {c["id"] for c in (declared_checks or []) if isinstance(c, dict) and c.get("id")}
    top_checks = candidate.get("checks")
    if top_checks is not None and (not isinstance(top_checks, list)
                                   or any(c not in top_known_ids for c in top_checks)):
        fail(f"{lane_id} top-level checks must list declared check IDs")
        top_checks = None
    raw_rows = candidate.get("repos")
    if not isinstance(raw_rows, list):
        fail(f"{lane_id} repos must be an array")
        raw_rows = []
    normalized_rows = []
    seen_repos = set()
    for row in raw_rows:
        try:
            normalized_rows.append(_m_phase0_lanes._normalize_analyst_lane_row(
                row, lane_id, share_set, workspace_root, inventory, workspace_config, check_ids, top_checks,
                declared_checks, gen_acc, unmatched_repos, top_known_ids, check_templates, seen_repos))
        except _m_errors.ContractError as exc:
            fail(str(exc))

    gaps, gap_ids = _m_phase0_lanes._validate_analyst_lane_gaps(
        candidate, lane_id, block_ids, internal_ids, fail)
    spec_items, matrix_rows, local_row_ids = _m_phase0_lanes._validate_analyst_lane_matrix(
        candidate, lane_id, inventory, block_ids, share_set, fail)
    dispositions = _m_phase0_lanes._validate_analyst_lane_dispositions(
        candidate, lane_id, block_ids, local_row_ids, gap_ids, fail)
    examples = _m_phase0_lanes._validate_analyst_lane_examples(
        candidate, lane_id, block_ids, local_row_ids, fail)

    cross_notes = candidate.get("cross_lane_notes") or []
    if not isinstance(cross_notes, list) or any(not isinstance(n, (str, dict)) for n in cross_notes):
        fail(f"{lane_id} cross_lane_notes must be an array of strings or objects")
        cross_notes = []
    if errors:
        raise _m_errors.ContractError("; ".join(errors))
    return {"summary": (summary_raw or "").strip() if isinstance(summary_raw, str) and summary_raw.strip()
            else f"{lane_id} analyst result",
            "repos": sorted(normalized_rows, key=lambda r: r["repo"]),
            "spec_gaps": gaps, "spec_item_coverage": spec_items, "contract_matrix": matrix_rows,
            "spec_block_dispositions": dispositions, "examples": examples,
            "generated_checks": [gen_acc[k] for k in sorted(gen_acc)],
            "unmatched_check_repos": sorted(unmatched_repos),
            "cross_lane_notes": copy.deepcopy(cross_notes)}


def _merge_lane_matrix_rows(lane_results, lane_ids):
    matrix_rows = []
    row_maps = {}
    for lane_id in lane_ids:
        local = lane_results[lane_id]
        rmap = {}
        for row in local["contract_matrix"]:
            pref = row["id"] if row["id"].startswith(lane_id + "-") else f"{lane_id}-{row['id']}"
            new_row = copy.deepcopy(row)
            new_row["id"] = pref
            rmap[row["id"]] = pref
            matrix_rows.append(new_row)
        row_maps[lane_id] = rmap
    return matrix_rows, row_maps


def _merge_lane_gaps(lane_results, lane_ids, row_maps):
    merged_gaps_detail = []
    gap_maps = {}
    gap_key_index = {}
    used_gap_ids = set()
    for lane_id in lane_ids:
        gmap = {}
        for gap in lane_results[lane_id]["spec_gaps"]:
            local_gid = gap["id"]
            content_key = (gap["question"].strip(), (gap.get("spec_ref") or "").strip())
            mapped_rows = []
            for rid in gap.get("affects_rows") or []:
                pref = row_maps[lane_id].get(rid)
                if pref and pref not in mapped_rows:
                    mapped_rows.append(pref)
            if content_key in gap_key_index:
                existing = merged_gaps_detail[gap_key_index[content_key]]
                merged_rows = list(dict.fromkeys((existing.get("affects_rows") or []) + mapped_rows))
                if merged_rows:
                    existing["affects_rows"] = merged_rows
                for opt in gap.get("options") or []:
                    existing.setdefault("options", [])
                    if opt not in existing["options"]:
                        existing["options"].append(opt)
                gmap[local_gid] = existing["id"]
                continue
            gid = local_gid if local_gid not in used_gap_ids else f"{lane_id}-{local_gid}"
            suffix = 2
            base_gid = gid
            while gid in used_gap_ids:
                gid = f"{base_gid}-{suffix}"
                suffix += 1
            used_gap_ids.add(gid)
            entry = {k: copy.deepcopy(v) for k, v in gap.items() if k != "id"}
            entry["id"] = gid
            if mapped_rows:
                entry["affects_rows"] = mapped_rows
            gap_key_index[content_key] = len(merged_gaps_detail)
            merged_gaps_detail.append(entry)
            gmap[local_gid] = gid
        gap_maps[lane_id] = gmap
    return merged_gaps_detail, gap_maps


def _merge_lane_dispositions(lane_results, lane_ids, row_maps, gap_maps):
    merged_dispositions = []
    for lane_id in lane_ids:
        for item in lane_results[lane_id]["spec_block_dispositions"]:
            entry = {"block_id": item["block_id"], "disposition": item["disposition"]}
            if item["disposition"] == "matrix":
                entry["row_ids"] = list(dict.fromkeys(row_maps[lane_id][r] for r in item["row_ids"]))
            elif item["disposition"] == "question":
                entry["gap_id"] = gap_maps[lane_id][item["gap_id"]]
            if "reason" in item:
                entry["reason"] = item["reason"]
            merged_dispositions.append(entry)
    return merged_dispositions


def _owner_lane_for_repo(lane_ids, shares, repo_rel):
    for lid in lane_ids:
        if repo_rel in shares.get(lid, []):
            return lid
    return lane_ids[0]


def _add_lane_feedback(feedback, lane_id, msg):
    feedback.setdefault(lane_id, [])
    if msg not in feedback[lane_id]:
        feedback[lane_id].append(msg)


def _check_merged_lane_feedback(lane_results, lane_ids, shares, workspace_config, inventory,
                                spec_blocks, merged_repos, feedback):
    for lane_id in lane_ids:
        lane_disp_blocks = {d["block_id"] for d in lane_results[lane_id]["spec_block_dispositions"]}
        for block in spec_blocks:
            if block["id"] not in lane_disp_blocks:
                _m_phase0_lanes._add_lane_feedback(
                    feedback, lane_id, f"spec block {block['id']} has no disposition from lane {lane_id}; "
                                       "every lane must include a disposition for every spec block with respect to its own share")

    seen_repo_rels = {r["repo"] for r in merged_repos}
    ws_required = []
    for item in workspace_config.get("required_coverage_repos") or []:
        rel = _m_runtime.resolve_repo_name(item, inventory)
        if rel and rel not in ws_required:
            ws_required.append(rel)
    for rel in sorted(set(ws_required) - seen_repo_rels):
        _m_phase0_lanes._add_lane_feedback(
            feedback, _m_phase0_lanes._owner_lane_for_repo(lane_ids, shares, rel),
            f"impact map is missing required coverage repository {rel}; "
            "include it in your lane repos with disposition change or not_required")

    change_rels = sorted(r["repo"] for r in merged_repos if r["disposition"] == "change")
    if not change_rels:
        _m_phase0_lanes._add_lane_feedback(
            feedback, lane_ids[0], "merged impact map must contain at least one repository with disposition change")
    for row in merged_repos:
        if row["disposition"] != "change":
            continue
        missing_deps = sorted(set(row.get("depends_on") or []) - seen_repo_rels)
        if missing_deps:
            _m_phase0_lanes._add_lane_feedback(
                feedback, _m_phase0_lanes._owner_lane_for_repo(lane_ids, shares, row["repo"]),
                f"depends_on targets missing from merged impact map for {row['repo']}: {missing_deps}")
    return change_rels


def _merge_lane_spec_items(lane_results, lane_ids, workspace_config, inventory, feedback):
    covered_items_map = {}
    for lane_id in lane_ids:
        for entry in lane_results[lane_id]["spec_item_coverage"]:
            item = entry["item"]
            prior = covered_items_map.get(item)
            if prior is None or (entry["disposition"] == "covered" and prior["disposition"] != "covered"):
                covered_items_map[item] = entry
    spec_items = []
    try:
        spec_items = _m_matrix.normalize_spec_item_coverage(list(covered_items_map.values()),
                                                  workspace_config.get("required_coverage_spec_items") or [],
                                                  inventory)
    except _m_errors.ContractError as exc:
        _m_phase0_lanes._add_lane_feedback(feedback, lane_ids[0], str(exc))
    return spec_items


def _check_merged_matrix_feedback(lane_ids, shares, change_rels, matrix_rows, spec_items, feedback):
    matrix_repos_covered = {r for row in matrix_rows for r in row.get("repos") or []}
    for rel in sorted(set(change_rels) - matrix_repos_covered):
        _m_phase0_lanes._add_lane_feedback(
            feedback, _m_phase0_lanes._owner_lane_for_repo(lane_ids, shares, rel),
            f"every change repo needs at least one matrix row; uncovered change repo: {rel}")
    covered_spec_names = [s["item"] for s in spec_items if s.get("disposition") == "covered"]
    missing_spec_items = [item for item in covered_spec_names
                          if not any(_m_matrix.matrix_row_referenced(r, item) for r in matrix_rows)]
    for item in missing_spec_items:
        _m_phase0_lanes._add_lane_feedback(
            feedback, lane_ids[0], f"spec item marked covered must be referenced by at least one matrix row (spec_ref or "
                                   f"spec_items): {item}")


def _merge_lane_examples(lane_results, lane_ids, row_maps, task_size, feedback):
    by_lane_examples = {}
    for lane_id in lane_ids:
        by_lane_examples[lane_id] = []
        for ex in lane_results[lane_id]["examples"]:
            item = copy.deepcopy(ex)
            item["matrix_row"] = row_maps[lane_id][ex["matrix_row"]]
            by_lane_examples[lane_id].append(item)
    lo, hi = (1, 3) if task_size == "S" else (3, 7)
    total_examples = sum(len(v) for v in by_lane_examples.values())
    examples = []
    unselected_examples = []
    if total_examples > hi:
        pointers = {lid: 0 for lid in lane_ids}
        picked = set()
        while len(examples) < hi:
            progressed = False
            for lid in lane_ids:
                idx = pointers[lid]
                if idx < len(by_lane_examples[lid]) and len(examples) < hi:
                    examples.append(by_lane_examples[lid][idx])
                    picked.add((lid, idx))
                    pointers[lid] += 1
                    progressed = True
            if not progressed:
                break
        for lid in lane_ids:
            for idx, ex in enumerate(by_lane_examples[lid]):
                if (lid, idx) not in picked:
                    extra = copy.deepcopy(ex)
                    extra["lane"] = lid
                    unselected_examples.append(extra)
    else:
        for lid in lane_ids:
            examples.extend(by_lane_examples[lid])
    if total_examples < lo:
        change_lanes = [lid for lid in lane_ids
                        if any(r.get("disposition") == "change" for r in lane_results[lid]["repos"])] \
            or list(lane_ids[:1])
        for lid in change_lanes:
            _m_phase0_lanes._add_lane_feedback(
                feedback, lid, f"merged worked examples count {total_examples} is below minimum {lo} "
                               f"for task size {task_size}; add concrete worked examples for your change rows")
    return examples, unselected_examples


def merge_analyst_lane_results(lane_results, lane_ids, shares, spec_blocks, inventory, workspace_config,
                               task_size="M"):
    matrix_rows, row_maps = _m_phase0_lanes._merge_lane_matrix_rows(lane_results, lane_ids)
    merged_gaps_detail, gap_maps = _m_phase0_lanes._merge_lane_gaps(lane_results, lane_ids, row_maps)
    merged_dispositions = _m_phase0_lanes._merge_lane_dispositions(lane_results, lane_ids, row_maps, gap_maps)
    mapped_block_ids = {d["block_id"] for d in merged_dispositions if d["disposition"] in ("matrix", "question")}
    not_implemented = [{"block_id": b["id"], "source": b["source"], "lines": b["lines"], "text": b["text"]}
                       for b in spec_blocks if b["id"] not in mapped_block_ids]

    by_repo = {}
    gen_by_id = {}
    unmatched_set = set()
    for lane_id in lane_ids:
        for gcheck in lane_results[lane_id].get("generated_checks") or []:
            gen_by_id.setdefault(gcheck["id"], copy.deepcopy(gcheck))
        for urel in lane_results[lane_id].get("unmatched_check_repos") or []:
            unmatched_set.add(urel)
        for row in lane_results[lane_id]["repos"]:
            if row["repo"] not in by_repo:
                by_repo[row["repo"]] = copy.deepcopy(row)
            elif row.get("checks") and row["disposition"] == "change":
                by_repo[row["repo"]]["checks"] = sorted(set(by_repo[row["repo"]].get("checks") or []) | set(row["checks"]))
    merged_repos = [by_repo[k] for k in sorted(by_repo)]
    change_rel_set = {r["repo"] for r in merged_repos if r["disposition"] == "change"}
    unmatched_set &= change_rel_set

    feedback = {}
    change_rels = _m_phase0_lanes._check_merged_lane_feedback(
        lane_results, lane_ids, shares, workspace_config, inventory, spec_blocks, merged_repos, feedback)
    spec_items = _m_phase0_lanes._merge_lane_spec_items(
        lane_results, lane_ids, workspace_config, inventory, feedback)
    _m_phase0_lanes._check_merged_matrix_feedback(
        lane_ids, shares, change_rels, matrix_rows, spec_items, feedback)
    examples, unselected_examples = _m_phase0_lanes._merge_lane_examples(
        lane_results, lane_ids, row_maps, task_size, feedback)

    if feedback:
        return None, feedback

    for idx, item in enumerate(examples):
        item["id"] = f"EX-{idx + 1}"

    cross_notes = []
    for lane_id in lane_ids:
        cross_notes.extend(copy.deepcopy(lane_results[lane_id]["cross_lane_notes"]))

    merged_map = {
        "summary": " ".join(dict.fromkeys(lane_results[lid]["summary"] for lid in lane_ids))[:2000]
                   or "Phase 0 merged impact map",
        "repos": merged_repos,
        "spec_gaps": [{"id": g["id"], "question": g["question"]} for g in merged_gaps_detail],
        "spec_item_coverage": spec_items,
        "contract_matrix": matrix_rows,
        "generated_checks": [gen_by_id[k] for k in sorted(gen_by_id)],
        "unmatched_check_repos": sorted(unmatched_set),
    }
    return {"impact_map": merged_map, "matrix": matrix_rows, "examples": examples,
            "gaps_detail": merged_gaps_detail, "not_implemented_blocks": not_implemented,
            "unselected_examples": unselected_examples,
            "cross_lane_notes": cross_notes, "dispositions": merged_dispositions}, None
