"""Contract matrix normalization, coverage checks and impact map validation."""

import copy
import re
import sys

from sd_engine import contract as _m_contract
from sd_engine import errors as _m_errors
from sd_engine import evidence as _m_evidence
_m_matrix = sys.modules[__name__]
from sd_engine import runtime as _m_runtime
from sd_engine import snapshots as _m_snapshots



CONTRACT_MATRIX_MAX_ROWS = 60


CONTRACT_MATRIX_MAX_BYTES = 200 * 1024


CONTRACT_MATRIX_ROW_KEYS = ("id", "spec_ref", "field_case", "input_units_null", "formula_guard",
                            "expected", "test_spec")


def merge_contract_matrix(existing, incoming):
    merged = copy.deepcopy(existing or [])
    known = {row["id"] for row in merged if isinstance(row, dict) and "id" in row}
    for row in incoming or []:
        if row["id"] not in known:
            merged.append(copy.deepcopy(row))
            known.add(row["id"])
    return merged


def normalize_spec_item_coverage(raw_items, required_items, inventory, label="spec_item_coverage"):
    items = raw_items or []
    if not isinstance(items, list):
        raise _m_errors.ContractError(f"{label} must be an array")
    required_set = set(required_items or [])
    normalized = []
    seen = set()
    for entry in items:
        if not isinstance(entry, dict) or not isinstance(entry.get("item"), str) or not entry["item"].strip():
            raise _m_errors.ContractError(f"{label} entries need a non-empty item string")
        item_key = entry["item"]
        if item_key in seen:
            raise _m_errors.ContractError(f"duplicate {label} entry for item: {item_key}")
        if required_set and item_key not in required_set:
            raise _m_errors.ContractError(f"{label} contains unexpected spec item not in required_coverage_spec_items: {item_key}")
        disposition = entry.get("disposition")
        if disposition not in ("covered", "not_applicable"):
            raise _m_errors.ContractError(f"{label} disposition must be covered or not_applicable for {item_key}")
        reason = entry.get("reason")
        if not isinstance(reason, str) or not reason.strip():
            raise _m_errors.ContractError(f"{label} reason must be non-empty for {item_key}")
        repos = entry.get("repos") or []
        if not isinstance(repos, list) or any(_m_runtime.resolve_repo_name(r, inventory) is None for r in repos):
            raise _m_errors.ContractError(f"{label}.repos must resolve to inventoried repositories for {item_key}")
        normalized_repos = sorted({_m_runtime.resolve_repo_name(r, inventory) for r in repos})
        if disposition == "covered" and entry.get("repos") is not None and not normalized_repos:
            raise _m_errors.ContractError(f"{label} covered row with empty repos is invalid for {item_key}")
        seen.add(item_key)
        normalized.append({"item": item_key, "disposition": disposition, "reason": reason.strip(),
                           "repos": normalized_repos})
    missing = sorted(required_set - seen)
    if missing:
        raise _m_errors.ContractError(f"{label} missing required spec items: {missing}")
    return sorted(normalized, key=lambda row: row["item"])


MATRIX_OPTIONAL_KEYS = ("repos", "spec_items", "blocks", "source_blocks", "owner_decision")


def normalize_matrix_rows(rows, inventory=None, require_repos=True, label="contract_matrix"):
    if not isinstance(rows, list):
        raise _m_errors.ContractError(f"{label} must be an array")
    allowed_keys = set(_m_matrix.CONTRACT_MATRIX_ROW_KEYS) | set(_m_matrix.MATRIX_OPTIONAL_KEYS)
    normalized = []
    seen = set()
    for row in rows:
        if not isinstance(row, dict) or not set(_m_matrix.CONTRACT_MATRIX_ROW_KEYS) <= set(row) or set(row) - allowed_keys:
            raise _m_errors.ContractError(f"{label} row keys must include the 7 matrix keys and optional repos/spec_items/blocks")
        for key in _m_matrix.CONTRACT_MATRIX_ROW_KEYS:
            if not isinstance(row[key], str) or not row[key].strip():
                raise _m_errors.ContractError(f"{label} row {row.get('id')!r} field {key} must be a non-empty string")
        rid = row["id"].strip()
        if rid in seen:
            raise _m_errors.ContractError(f"duplicate {label} row id: {rid}")
        seen.add(rid)
        norm = {key: row[key].strip() for key in _m_matrix.CONTRACT_MATRIX_ROW_KEYS}
        repos = row.get("repos")
        if require_repos or repos is not None:
            if not isinstance(repos, list) or (require_repos and not repos):
                raise _m_errors.ContractError(f"{label} row {rid} repos must be a non-empty array of repository paths")
            resolved = []
            for item_repo in repos:
                if inventory is None and not require_repos:
                    rel = item_repo if isinstance(item_repo, str) and item_repo.strip() else None
                else:
                    rel = _m_runtime.resolve_repo_name(item_repo, inventory or []) if isinstance(item_repo, str) else None
                if rel is None:
                    raise _m_errors.ContractError(f"{label} row {rid} references unknown repo: {item_repo!r}")
                if rel not in resolved:
                    resolved.append(rel)
            norm["repos"] = sorted(resolved)
        for opt in ("spec_items", "blocks", "source_blocks"):
            if opt in row:
                value = row[opt]
                if not isinstance(value, list) or any(not isinstance(s, str) or not s.strip() for s in value):
                    raise _m_errors.ContractError(f"{label} row {rid} {opt} must be an array of non-empty strings")
                norm[opt] = list(dict.fromkeys(s.strip() for s in value))
        if "owner_decision" in row:
            value = row["owner_decision"]
            if not isinstance(value, str) or not value.strip():
                raise _m_errors.ContractError(f"{label} row {rid} owner_decision must be a non-empty string when present")
            norm["owner_decision"] = value.strip()
        normalized.append(norm)
    return normalized


def matrix_row_referenced(row, item):
    return row.get("spec_ref") == item or item in (row.get("spec_items") or [])


def validate_matrix_coverage(matrix_rows, scope_or_change_repos, covered_spec_items, label="contract_matrix"):
    covered_repos = set()
    for row in matrix_rows:
        covered_repos.update(row.get("repos") or [])
    missing_repos = sorted(set(scope_or_change_repos) - covered_repos)
    if missing_repos:
        raise _m_errors.ContractError(f"{label}: every change repo needs at least one matrix row; uncovered repos: {missing_repos}")
    missing_items = [item for item in covered_spec_items
                     if not any(_m_matrix.matrix_row_referenced(row, item) for row in matrix_rows)]
    if missing_items:
        raise _m_errors.ContractError(f"{label}: spec items marked covered must be referenced by a row: {sorted(missing_items)}")


def _validate_impact_gaps(document):
    raw_gaps = document.get("spec_gaps", [])
    if not isinstance(raw_gaps, list):
        raise _m_errors.ContractError("spec_gaps must be an array when present")
    gaps = []
    for gap in raw_gaps:
        if not isinstance(gap, dict) or not isinstance(gap.get("question"), str) or not gap["question"].strip() \
                or set(gap) - {"id", "question", "spec_ref"}:
            raise _m_errors.ContractError("each spec_gaps item must be {question} or {id, question} with non-empty strings")
        norm_gap = {"question": gap["question"].strip()}
        if "id" in gap:
            if not isinstance(gap["id"], str) or not gap["id"].strip():
                raise _m_errors.ContractError("spec_gaps id must be a non-empty string when present")
            norm_gap["id"] = gap["id"].strip()
        if "spec_ref" in gap and isinstance(gap["spec_ref"], str) and gap["spec_ref"].strip():
            norm_gap["spec_ref"] = gap["spec_ref"].strip()
        gaps.append(norm_gap)
    return gaps


def _normalize_impact_row_base(row, workspace_root, inventory, workspace_config, seen_repos):
    allowed_row_keys = {"repo", "disposition", "reason", "evidence", "allowed_writes", "expected_branch",
                        "base_branch", "depends_on", "checks", "notes", "instruction", "commit_title",
                        "no_changes_reason", "spec_items", "publish_after", "baseline_may_fail", "document_paths",
                        "allow_public_repo", "check_template", "check_params"}
    if not isinstance(row, dict) or set(row) - allowed_row_keys:
        raise _m_errors.ContractError(f"impact map row keys invalid: {sorted(set(row) - allowed_row_keys) if isinstance(row, dict) else row}")
    rel = _m_runtime.resolve_repo_name(row.get("repo"), inventory)
    if rel is None:
        raise _m_errors.ContractError(f"impact map row repo is not an inventoried repository: {row.get('repo')!r}")
    if rel in seen_repos:
        raise _m_errors.ContractError(f"impact map has duplicate row for repository: {rel}")
    seen_repos.add(rel)
    disposition = row.get("disposition")
    if disposition not in ("change", "not_required"):
        raise _m_errors.ContractError(f"disposition must be change or not_required for {rel}")
    reason = row.get("reason")
    if not isinstance(reason, str) or not reason.strip():
        raise _m_errors.ContractError(f"reason must be a non-empty string for {rel}")
    raw_ev = row.get("evidence")
    if not isinstance(raw_ev, list) or not raw_ev:
        raise _m_errors.ContractError(f"evidence must be a non-empty array for {rel}")
    evidence = [_m_evidence.verify_evidence_item(ev, workspace_root, inventory, rel,
                                     label=f"evidence[{rel}]", workspace_config=workspace_config) for ev in raw_ev]
    if disposition == "not_required":
        item = {"repo": rel, "disposition": "not_required", "reason": reason.strip(), "evidence": evidence}
        if isinstance(row.get("no_changes_reason"), str) and row["no_changes_reason"].strip():
            item["no_changes_reason"] = row["no_changes_reason"].strip()
        return rel, reason.strip(), evidence, item
    return rel, reason.strip(), evidence, None


def _normalize_impact_change_row(row, rel, reason, evidence, workspace_root, inventory, workspace_config, check_ids,
                                 top_checks, declared_checks, gen_acc, top_known_ids, check_templates,
                                 unmatched_repos):
    if _m_runtime.excluded_repo_rel(rel, workspace_config) \
            or next(e for e in inventory if e["path"] == rel).get("excluded"):
        raise _m_errors.ContractError(f"excluded/dead repository cannot be marked change: {rel}")
    patterns = _m_snapshots.validate_allowed_write_patterns(row.get("allowed_writes"), f"allowed_writes[{rel}]")
    branch = row.get("expected_branch")
    if branch is not None and (not isinstance(branch, str) or not branch.strip()):
        raise _m_errors.ContractError(f"change row expected_branch must be a non-empty string when set for {rel}")
    base_branch = row.get("base_branch") or workspace_config.get("default_base_branch")
    if base_branch is not None and (not isinstance(base_branch, str) or not base_branch.strip()):
        raise _m_errors.ContractError(f"base_branch must be non-empty for {rel}")
    if declared_checks is None:
        row_checks = row.get("checks")
        if row_checks is None:
            row_checks = list(top_checks) if top_checks else sorted(check_ids)[:1]
        if not isinstance(row_checks, list) or not row_checks \
                or any(not isinstance(c, str) or c not in check_ids for c in row_checks):
            raise _m_errors.ContractError(f"change row checks must be non-empty declared check IDs for {rel}")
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
        else:
            unmatched_repos.discard(rel)
    depends = row.get("depends_on") or []
    if not isinstance(depends, list) or any(not isinstance(d, str) or not d.strip() for d in depends):
        raise _m_errors.ContractError(f"depends_on must be an array of repo strings for {rel}")
    resolved_deps = []
    for dep in depends:
        dep_rel = _m_runtime.resolve_repo_name(dep, inventory)
        if dep_rel is None:
            raise _m_errors.ContractError(f"depends_on entry does not resolve to an inventoried repo: {dep!r}")
        if dep_rel not in resolved_deps:
            resolved_deps.append(dep_rel)
    norm = {"repo": rel, "disposition": "change", "reason": reason.strip(), "evidence": evidence,
            "allowed_writes": patterns, "expected_branch": branch.strip() if branch else None,
            "checks": sorted(set(row_checks)), "depends_on": sorted(resolved_deps)}
    if base_branch:
        norm["base_branch"] = base_branch.strip()
    for optional_key in ("notes", "instruction", "commit_title", "no_changes_reason"):
        if optional_key in row:
            value = row[optional_key]
            if not isinstance(value, str) or not value.strip():
                raise _m_errors.ContractError(f"{optional_key} must be a non-empty string when present for {rel}")
            if optional_key == "commit_title" and ("\n" in value or "\r" in value):
                raise _m_errors.ContractError(f"commit_title must be single-line for {rel}")
            if optional_key == "commit_title" and (not value.isascii() or not re.search(r"[A-Za-z]", value)):
                raise _m_errors.ContractError(f"commit_title must be an English ASCII string for {rel}")
            if optional_key == "commit_title" and _m_contract.commit_title_trace_violations(value.strip(), rel):
                raise _m_errors.ContractError(f"commit_title for {rel} contains forbidden process trace values: {value.strip()!r}")
            norm[optional_key] = value.strip()
    if "publish_after" in row:
        if type(row["publish_after"]) is not bool:
            raise _m_errors.ContractError(f"publish_after must be a boolean for {rel}")
        if row["publish_after"]:
            norm["publish_after"] = True
    if "baseline_may_fail" in row:
        bmf = row["baseline_may_fail"]
        allowed_bmf = (set(check_ids) | top_known_ids | set(gen_acc)) if declared_checks is not None \
            else set(check_ids)
        if not isinstance(bmf, list) or any(c not in allowed_bmf for c in bmf):
            raise _m_errors.ContractError(f"baseline_may_fail must list declared check IDs for {rel}")
        norm["baseline_may_fail"] = sorted(set(bmf))
    if "spec_items" in row:
        if not isinstance(row["spec_items"], list) or any(not isinstance(s, str) or not s.strip()
                                                         for s in row["spec_items"]):
            raise _m_errors.ContractError(f"spec_items must be non-empty strings for {rel}")
        norm["spec_items"] = list(dict.fromkeys(s.strip() for s in row["spec_items"]))
    if "document_paths" in row:
        if not isinstance(row["document_paths"], list) or not row["document_paths"] \
                or any(not isinstance(p, str) or not p.strip() for p in row["document_paths"]):
            raise _m_errors.ContractError(f"document_paths must be non-empty strings for {rel}")
        norm["document_paths"] = sorted(set(p.strip() for p in row["document_paths"]))
    if "allow_public_repo" in row:
        if type(row["allow_public_repo"]) is not bool:
            raise _m_errors.ContractError(f"allow_public_repo must be a boolean for {rel}")
        if row["allow_public_repo"]:
            norm["allow_public_repo"] = True
    return norm


def _validate_impact_coverage_and_matrix(document, normalized_rows, seen_repos, workspace_config, inventory,
                                         enforce_matrix):
    map_row_repos = {r["repo"] for r in normalized_rows}
    for row in normalized_rows:
        if row["disposition"] == "change":
            missing_deps = sorted(d for d in (row.get("depends_on") or []) if d not in map_row_repos)
            if missing_deps:
                raise _m_errors.ContractError(f"depends_on targets missing from impact map rows for {row['repo']}: {missing_deps}")

    required_coverage = []
    for entry in workspace_config.get("required_coverage_repos") or []:
        resolved = _m_runtime.resolve_repo_name(entry, inventory)
        if resolved is None:
            raise _m_errors.ContractError(f"required_coverage_repos entry not found in workspace inventory: {entry}")
        if resolved not in required_coverage:
            required_coverage.append(resolved)
    missing_repos = sorted(set(required_coverage) - seen_repos)
    if missing_repos:
        raise _m_errors.ContractError(f"impact map is missing required coverage repos: {missing_repos}")
    if not any(row["disposition"] == "change" for row in normalized_rows):
        raise _m_errors.ContractError("impact map must contain at least one repository with disposition change")

    spec_items_raw = document.get("spec_item_coverage") or []
    required_spec_items = workspace_config.get("required_coverage_spec_items") or []
    spec_items = _m_matrix.normalize_spec_item_coverage(spec_items_raw, required_spec_items, inventory)
    matrix_rows = document.get("contract_matrix") or []
    if enforce_matrix:
        matrix_rows = _m_matrix.normalize_matrix_rows(matrix_rows, inventory, require_repos=True)
        change_rels = [r["repo"] for r in normalized_rows if r["disposition"] == "change"]
        covered_items = [s["item"] for s in spec_items if s.get("disposition") == "covered"]
        _m_matrix.validate_matrix_coverage(matrix_rows, change_rels, covered_items)
    else:
        if not isinstance(matrix_rows, list):
            raise _m_errors.ContractError("contract_matrix in impact map must be an array")
        for mrow in matrix_rows:
            if not isinstance(mrow, dict) or not set(_m_matrix.CONTRACT_MATRIX_ROW_KEYS) <= set(mrow) \
                    or not isinstance(mrow.get("id"), str) or not mrow["id"]:
                raise _m_errors.ContractError("each contract_matrix row needs all CONTRACT_MATRIX_ROW_KEYS and non-empty id")
    return spec_items, matrix_rows


def validate_impact_map(document, workspace_root, inventory, workspace_config, check_ids,
                        enforce_matrix=False, declared_checks=None, check_templates=None):
    if not isinstance(document, dict):
        raise _m_errors.ContractError("discovery impact map must be a JSON object")
    allowed_top = {"summary", "repos", "spec_gaps", "spec_item_coverage", "contract_matrix", "checks",
                   "generated_checks", "unmatched_check_repos"}
    if set(document) - allowed_top:
        raise _m_errors.ContractError(f"impact map has unsupported keys: {sorted(set(document) - allowed_top)}")
    summary_raw = document.get("summary")
    if summary_raw is not None and (not isinstance(summary_raw, str) or not summary_raw.strip()):
        raise _m_errors.ContractError("impact map summary must be a non-empty string when present")
    summary_text = summary_raw.strip() if isinstance(summary_raw, str) else ""
    gen_acc = {c["id"]: copy.deepcopy(c) for c in document.get("generated_checks") or []
               if isinstance(c, dict) and c.get("id")}
    unmatched_repos = set(document.get("unmatched_check_repos") or [])
    top_known_ids = set(check_ids) | {c["id"] for c in (declared_checks or []) if isinstance(c, dict) and c.get("id")} \
        | set(gen_acc)
    top_checks = document.get("checks")
    if top_checks is not None and (not isinstance(top_checks, list) or not top_checks
                                   or any(not isinstance(c, str) or c not in top_known_ids for c in top_checks)):
        raise _m_errors.ContractError("impact map top-level checks must be a non-empty list of declared check IDs")
    raw_rows = document.get("repos")
    if not isinstance(raw_rows, list):
        raise _m_errors.ContractError("impact map repos must be an array")
    gaps = _m_matrix._validate_impact_gaps(document)

    normalized_rows = []
    seen_repos = set()
    for row in raw_rows:
        rel, reason, evidence, base = _m_matrix._normalize_impact_row_base(
            row, workspace_root, inventory, workspace_config, seen_repos)
        if base is not None:
            normalized_rows.append(base)
            continue
        item = _m_matrix._normalize_impact_change_row(
            row, rel, reason, evidence, workspace_root, inventory, workspace_config, check_ids, top_checks,
            declared_checks, gen_acc, top_known_ids, check_templates, unmatched_repos)
        normalized_rows.append(item)

    spec_items, matrix_rows = _m_matrix._validate_impact_coverage_and_matrix(
        document, normalized_rows, seen_repos, workspace_config, inventory, enforce_matrix)
    return {"summary": summary_text or f"Impact map covering {len(normalized_rows)} repositories",
            "repos": sorted(normalized_rows, key=lambda r: r["repo"]),
            "spec_gaps": gaps, "spec_item_coverage": spec_items, "contract_matrix": matrix_rows,
            "generated_checks": [gen_acc[k] for k in sorted(gen_acc)],
            "unmatched_check_repos": sorted(unmatched_repos & {r["repo"] for r in normalized_rows
                                                              if r["disposition"] == "change"})}


def normalize_assumptions(raw_items, label="assumptions"):
    if raw_items is None:
        return []
    if not isinstance(raw_items, list):
        raise _m_errors.ContractError(f"{label} must be an array of strings or question/answer objects")
    normalized = []
    seen = set()
    for item in raw_items:
        if isinstance(item, str) and item.strip():
            entry = {"question": item.strip(), "answer": item.strip()}
        elif isinstance(item, dict):
            question = item.get("question")
            answer = item.get("answer")
            if not isinstance(question, str) or not question.strip() \
                    or not isinstance(answer, str) or not answer.strip() \
                    or set(item) - {"id", "question", "answer"}:
                raise _m_errors.ContractError(f"{label} objects require non-empty question and answer strings")
            entry = {"question": question.strip(), "answer": answer.strip()}
            if "id" in item:
                if not isinstance(item["id"], str) or not item["id"].strip():
                    raise _m_errors.ContractError(f"{label} id must be non-empty when present")
                entry["id"] = item["id"].strip()
        else:
            raise _m_errors.ContractError(f"{label} entries must be non-empty strings or objects")
        key = (entry.get("id"), entry["question"], entry["answer"])
        if key not in seen:
            seen.add(key)
            normalized.append(entry)
    return normalized


def gaps_matched_by_assumptions(gaps, assumptions):
    unmatched = []
    for gap in gaps or []:
        found = False
        for assumption in assumptions:
            if assumption["question"] == gap["question"] \
                    or ("id" in assumption and "id" in gap and assumption["id"] == gap["id"]) \
                    or assumption["question"] == gap.get("id"):
                found = True
                break
        if not found:
            unmatched.append(gap.get("id") or gap["question"])
    return unmatched


def diff_contract_matrix_rows(before_rows, after_rows):
    before = {r["id"]: r for r in before_rows or []}
    after = {r["id"]: r for r in after_rows or []}
    diff = []
    for rid in sorted(set(before) | set(after)):
        if rid not in before:
            diff.append({"id": rid, "change": "added", "row": copy.deepcopy(after[rid])})
        elif rid not in after:
            diff.append({"id": rid, "change": "removed", "row": copy.deepcopy(before[rid])})
        elif before[rid] != after[rid]:
            fields = sorted(k for k in set(before[rid]) | set(after[rid]) if before[rid].get(k) != after[rid].get(k))
            diff.append({"id": rid, "change": "modified", "fields": fields,
                         "before": {k: copy.deepcopy(before[rid].get(k)) for k in fields},
                         "after": {k: copy.deepcopy(after[rid].get(k)) for k in fields}})
    return diff
