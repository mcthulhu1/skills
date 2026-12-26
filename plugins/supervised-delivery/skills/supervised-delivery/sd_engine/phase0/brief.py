"""Architect turn validation, questions rendering and Phase 0 brief building."""

import os
import re
import shlex
import sys

_m_phase0_brief = sys.modules[__name__]



ARCHITECT_FINDING_KEYS = ("id", "severity", "repo", "spec_ref", "problem", "evidence", "required_change")


def validate_architect_review(candidate):
    if not isinstance(candidate, dict):
        return "architect response must be a JSON object"
    decision = candidate.get("decision")
    if decision not in ("approve", "reject"):
        return "architect decision must be approve or reject"
    findings = candidate.get("findings")
    if not isinstance(findings, list):
        return "architect findings must be an array"
    for finding in findings:
        if not isinstance(finding, dict) or any(
                not isinstance(finding.get(k), str) or not finding[k].strip() for k in _m_phase0_brief.ARCHITECT_FINDING_KEYS):
            return "each architect finding requires non-empty " + ", ".join(_m_phase0_brief.ARCHITECT_FINDING_KEYS)
    if decision == "reject" and not findings:
        return "architect reject requires at least one blocking finding"
    if decision == "approve" and findings:
        return "architect approve cannot carry non-empty findings (blocking defects require reject; remarks belong in notes)"
    notes = candidate.get("notes", [])
    if not isinstance(notes, list) or any(not isinstance(n, str) for n in notes):
        return "architect notes must be an array of strings"
    return None


def analyst_questions_markdown(gaps_detail, spec_blocks):
    lines = ["# Open questions", ""]
    mapping = []
    if not gaps_detail:
        lines.append("No open questions.")
        lines.append("")
    for idx, gap in enumerate(gaps_detail):
        question = gap["question"].strip()
        spec_ref = (gap.get("spec_ref") or "").strip()
        passage = next((block["text"] for block in spec_blocks if spec_ref and block["id"] == spec_ref), None)
        if passage is None:
            passage = "Spec passage is not specified."
        lines.append(f"{idx + 1}. {question}")
        lines.append("")
        lines.append("Spec passage:")
        for pline in passage.splitlines():
            lines.append(f"> {pline}")
        lines.append("")
        lines.append("Why it matters:")
        why = gap.get("why_it_matters") or gap.get("context") \
            or "This answer determines the required behavior and must not be guessed."
        lines.extend(f"  {line}" if i else line for i, line in enumerate(why.splitlines()))
        lines.append("")
        lines.append("Options:")
        options = gap.get("options") or []
        if options:
            for opt in options:
                lines.append(f"- {opt}")
        else:
            lines.append("- No fixed options; answer in plain terms.")
        lines.append("")
        mapping.append({"number": idx + 1, "gap_id": gap["id"], "question": question,
                        "matrix_rows": list(gap.get("affects_rows") or [])})
    return "\n".join(lines).rstrip() + "\n", mapping


def validate_architect_turn1(candidate):
    if not isinstance(candidate, dict):
        return "architect turn 1 response must be a JSON object"
    repos = candidate.get("expected_change_repos")
    if repos is None:
        repos = candidate.get("repos")
    if not isinstance(repos, list) or any(not isinstance(r, str) or not r.strip() for r in repos):
        return "architect turn 1 expected_change_repos must be an array of non-empty repo strings"
    for key in ("consumers", "dependency_order", "key_rules"):
        val = candidate.get(key)
        if val is not None and (not isinstance(val, list)
                                or any(not isinstance(v, (str, dict)) for v in val)):
            return f"architect turn 1 {key} must be an array when present"
    return None


def architect_repo_list(candidate):
    repos = candidate.get("expected_change_repos")
    if repos is None:
        repos = candidate.get("repos")
    return list(repos or [])


def validate_architect_turn2(candidate, repo_differences):
    err = _m_phase0_brief.validate_architect_review(candidate)
    if err:
        return err
    if candidate["decision"] == "approve" and repo_differences:
        resolutions = candidate.get("repo_resolutions")
        if not isinstance(resolutions, list):
            return "architect approve must include repo_resolutions resolving every repo difference"
        findings_repos = {str(f.get("repo") or "").strip() for f in candidate.get("findings") or []}
        for repo in repo_differences:
            matched = False
            for res in resolutions:
                if not isinstance(res, dict):
                    continue
                rname = str(res.get("repo") or "").strip()
                if rname != repo:
                    continue
                text_ok = any(isinstance(res.get(k), str) and res[k].strip()
                              for k in ("evidence", "reason", "explanation"))
                fid = res.get("finding_id")
                kind_ok = res.get("kind") in ("finding", "evidence", None)
                if (text_ok and kind_ok) or (isinstance(fid, str) and fid.strip()) \
                        or (res.get("kind") == "finding" and rname in findings_repos):
                    matched = True
                    break
            if not matched:
                return (f"architect approve left repo difference {repo} unresolved: add a repo_resolutions entry "
                        "with evidence/reason why the first list or the merged map differs, or reject with a finding")
    return None


def _plain_brief_value(value):
    if isinstance(value, dict):
        return "; ".join(f"{k}={_m_phase0_brief._plain_brief_value(value[k])}" for k in sorted(value, key=str)) or "empty object"
    if isinstance(value, (list, tuple)):
        return ", ".join(_m_phase0_brief._plain_brief_value(v) for v in value) or "empty list"
    if value is None:
        return "not set"
    if isinstance(value, bool):
        return "yes" if value else "no"
    text = str(value)
    return re.sub(r"\s+", " ", text).strip()


def _md_brief_cell(value):
    return _m_phase0_brief._plain_brief_value(value).replace("|", "\\|").replace("\n", " ") or "-"


def render_phase0_brief(info):
    impact = info.get("impact_map") or {}
    repos = impact.get("repos") or []
    matrix = info.get("matrix") or []
    examples = info.get("examples") or []
    gaps = info.get("gaps_detail") or []
    not_impl = info.get("not_implemented_blocks") or []
    unmatched = sorted(set(impact.get("unmatched_check_repos") or []) |
                       set(info.get("unmatched_check_repos") or []))
    change_rows = [r for r in repos if r.get("disposition") == "change"]
    other_rows = [r for r in repos if r.get("disposition") != "change"]
    waves = info.get("waves") or []
    pub_after = set(info.get("publish_after") or [])
    wave_of = {}
    for wave_no, wave in enumerate(waves, start=1):
        for rel in wave:
            wave_of[rel] = wave_no
    confirmed_cnt = sum(1 for ex in examples if ex.get("confirmed"))
    questions_file = info.get("questions_filename") or "analyst-questions.md"
    checks_map = info.get("checks_map") or {}

    summary_body = [
        f"- Task: {_m_phase0_brief._plain_brief_value(info.get('task'))}",
        f"- Scope: {len(change_rows)} repository(ies) to change"
        + (f" ({', '.join(r['repo'] for r in change_rows)}); " if change_rows else "; ")
        + f"{len(other_rows)} not required.",
        f"- Plan: {len(matrix)} contract matrix rule(s), {len(examples)} worked example(s) "
        f"({confirmed_cnt} confirmed), {len(gaps)} open question(s), {len(not_impl)} spec passage(s) not implemented.",
        "- Publication order: "
        + ("; ".join("wave " + str(n) + ": " + ", ".join(
            f"{r} (publication point)" if r in pub_after else r for r in w) for n, w in enumerate(waves, 1))
           if waves else "no separate waves recorded") + ".",
        "- What the owner must judge personally: the items under Decisions needed from the owner below.",
        "- Nothing is executed before your approval with approve-scope; open questions and examples are listed below.",
    ][:10]

    lines = ["# Phase 0 delivery brief", "", "## Summary", ""] + summary_body + ["", "## Decisions needed from the owner", ""]

    decisions_present = False
    if info.get("unresolved_findings"):
        decisions_present = True
        lines += ["Blocking Phase 0 findings still unresolved — either accept each with a reason in your scope "
                  "decision (accepted findings) or return Phase 0 with corrections:", ""]
        for f in info["unresolved_findings"]:
            if isinstance(f, dict):
                fid = f.get("id") or "finding"
                lines.append(f"- {fid} ({f.get('severity') or 'P1'}): {_m_phase0_brief._plain_brief_value(f.get('problem') or f.get('actual') or f.get('scenario'))}; "
                             f"evidence: {_m_phase0_brief._plain_brief_value(f.get('evidence') or f.get('location'))}; "
                             f"needed: {_m_phase0_brief._plain_brief_value(f.get('required_change'))}")
            else:
                lines.append(f"- {_m_phase0_brief._plain_brief_value(f)}")
        lines.append("")
    if info.get("example_corrections_review"):
        decisions_present = True
        lines += ["Owner example corrections and chief position (examples stay unconfirmed until you confirm them):", ""]
        lines.extend(f"- {_m_phase0_brief._plain_brief_value(line)}" for line in info["example_corrections_review"])
        lines.append("")
    if unmatched:
        decisions_present = True
        lines += ["Repositories without a declared check or a matching check template:", ""]
        for urel in unmatched:
            lines.append(f"- {urel}: no declared check belongs to this repository and no check template matched its "
                         f"build files. Provide a local verification command (declare a check for {urel}) or leave "
                         f"{urel} out of the approved scope.")
        lines.append("")
    lines += _m_phase0_brief._branch_and_baseline_block(info)
    lines += ["### Open questions", ""]
    if gaps:
        lines.append(f"Full forwardable file with verbatim spec quotes: [{questions_file}]({questions_file}).")
        for idx, g in enumerate(gaps, start=1):
            lines.append(f"{idx}. {g.get('question')}")
            opts = g.get("options") or []
            if opts:
                lines.append(f"   Options: {'; '.join(_m_phase0_brief._plain_brief_value(o) for o in opts)}")
            why = g.get("why_it_matters") or g.get("context")
            if why:
                lines.append(f"   Why it matters: {_m_phase0_brief._plain_brief_value(why)}")
        lines.append("")
    else:
        lines.append("No open questions.")
        lines.append("")
    lines += ["### Assumptions", ""]
    if info.get("assumptions"):
        for a in info["assumptions"]:
            lines.append(f"- {_m_phase0_brief._plain_brief_value(a.get('question'))} -> {_m_phase0_brief._plain_brief_value(a.get('answer'))}")
    else:
        lines.append("- None recorded yet.")
    if info.get("owner_returns"):
        lines += ["", "### Previous owner feedback", ""]
        for ret in info["owner_returns"]:
            notes = ret.get("notes") or {}
            parts = [f"{key}: {_m_phase0_brief._plain_brief_value(notes[key])}" for key in ("comments", "notes")
                     if notes.get(key)]
            if parts:
                lines.append(f"- Return {ret.get('return_seq')}: " + " | ".join(parts))
            dec = ret.get("chief_decision")
            if dec:
                lines.append(f"  Chief answer: {dec.get('decision')} — {_m_phase0_brief._plain_brief_value(dec.get('reasons') or dec.get('correction') or '')}")
    lines += ["", f"Chief conclusion: {info.get('chief_conclusion') or info.get('chief_reasons') or '(not recorded)'}", ""]
    risks = [str(r) for r in (info.get("chief_risks") or [])] + [f"Cross-lane note: {n}" for n in info.get("cross_lane_notes") or []]
    if risks:
        lines += ["Risks and notes to keep in mind:"] + [f"- {r}" for r in risks] + [""]

    lines += ["## Repositories in and out of scope (and why)", "",
              "| Repository | Change | Reason | Order | Check |", "|---|---|---|---|---|"]
    ordered_repos = sorted(repos, key=lambda r: (0 if r.get("disposition") == "change" else 1,
                                                 wave_of.get(r["repo"], 999), r["repo"]))
    for row in ordered_repos:
        rel = row["repo"]
        change_label = "yes (change)" if row["disposition"] == "change" else "no (not required)"
        order_bits = []
        if rel in wave_of:
            order_bits.append(f"wave {wave_of[rel]}")
        if row.get("depends_on"):
            order_bits.append("after " + ", ".join(row["depends_on"]))
        if row.get("publish_after") or rel in pub_after:
            order_bits.append("publication point")
        order_txt = "; ".join(order_bits) or "with the main batch"
        if row["disposition"] != "change":
            check_txt = "no check needed (out of scope)"
        elif rel in unmatched or not row.get("checks"):
            check_txt = "NO CHECK — owner decision needed above"
        else:
            parts = []
            for cid in row["checks"]:
                cobj = checks_map.get(cid) or {}
                cmd = " ".join(str(x) for x in (cobj.get("command") or []))
                label = f"{cid} ({cmd})" if cmd else str(cid)
                if cobj.get("generated") or str(cid).startswith("gen-"):
                    label += " [generated]"
                parts.append(label)
            check_txt = "; ".join(parts)
        lines.append(f"| {rel} | {change_label} | {_m_phase0_brief._md_brief_cell(row.get('reason'))} | "
                     f"{_m_phase0_brief._md_brief_cell(order_txt)} | {_m_phase0_brief._md_brief_cell(check_txt)} |")
    lines.append("")

    lines += ["## Contract matrix rules", "", "| Case | Rule | Expected result | Source |", "|---|---|---|---|"]
    for mrow in matrix:
        src = mrow.get("spec_ref") or ", ".join(mrow.get("blocks") or []) or mrow.get("source") or "owner decision"
        lines.append(f"| {_m_phase0_brief._md_brief_cell(mrow.get('field_case'))} | {_m_phase0_brief._md_brief_cell(mrow.get('formula_guard'))} "
                     f"| {_m_phase0_brief._md_brief_cell(mrow.get('expected'))} | {_m_phase0_brief._md_brief_cell(src)} |")
    if not matrix:
        lines.append("| - | No matrix rows proposed | - | - |")
    lines.append("")

    lines += ["## Worked examples", "",
              "Each example shows its input and the expected result. Confirm them in the scope decision; "
              "to change an example or correct a rule, use return-phase0.", ""]
    if examples:
        for ex in examples:
            state_label = "confirmed" if ex.get("confirmed") else "unconfirmed"
            lines.append(f"- Example {ex.get('id')} ({state_label}):")
            lines.append(f"  - Input: {_m_phase0_brief._plain_brief_value(ex.get('inputs'))}")
            lines.append(f"  - Expected result: {_m_phase0_brief._plain_brief_value(ex.get('expected'))}")
            lines.append(f"  - Reasoning: {_m_phase0_brief._plain_brief_value(ex.get('reasoning'))}")
    else:
        lines.append("- No worked examples recorded.")
    lines.append("")

    lines += ["## What will not be implemented", ""]
    if not_impl:
        lines.append("Spec blocks not implemented by this delivery:")
        for block in not_impl:
            src_info = f"{block.get('source') or 'spec'}"
            if isinstance(block.get("lines"), list) and len(block["lines"]) == 2:
                src_info += f" lines {block['lines'][0]}-{block['lines'][1]}"
            lines.append(f"- {src_info}: {_m_phase0_brief._plain_brief_value(block.get('text'))}")
    else:
        lines.append("Spec blocks not implemented by this delivery: none — every block was mapped or questioned.")
    lines.append("")

    lines += ["## Architect findings and their resolution", ""]
    if info.get("architect_history"):
        for item in info["architect_history"]:
            lines.append(f"- Review pass {item.get('round')} ({item.get('kind')}): architect decision {item.get('decision')}.")
            for f in item.get("findings") or []:
                lines.append(f"  - Finding ({f.get('severity') or 'severity not set'}, {f.get('repo') or 'repo not set'}): "
                             f"{_m_phase0_brief._plain_brief_value(f.get('problem'))}; evidence: {_m_phase0_brief._plain_brief_value(f.get('evidence'))}; "
                             f"required fix: {_m_phase0_brief._plain_brief_value(f.get('required_change'))}")
            for r in item.get("repo_resolutions") or []:
                lines.append(f"  - Resolution for {r.get('repo')}: {_m_phase0_brief._plain_brief_value(r.get('evidence') or r.get('reason'))}")
            for n in item.get("notes") or []:
                lines.append(f"  - Note: {_m_phase0_brief._plain_brief_value(n)}")
    else:
        lines.append("No architect findings were raised.")
    lines.append("")

    lines += ["## Linked JSON files", "",
              "Machine-readable files next to this brief (identical content, structured for tools):",
              "- [impact-map.json](impact-map.json)",
              "- [contract-matrix.json](contract-matrix.json)",
              "- [suggested-scope.json](suggested-scope.json)",
              f"- [{info.get('branches_filename') or 'owner-branches.sh'}]({info.get('branches_filename') or 'owner-branches.sh'})", ""]
    return "\n".join(lines) + "\n"



def owner_branches_script_text(workspace_root, repos):
    lines = ["#!/usr/bin/env bash", "set -euo pipefail", ""]
    entries = [r for r in (repos or []) if isinstance(r, dict) and r.get("expected_branch")]
    for row in sorted(entries, key=lambda r: r["repo"]):
        repo_abs = os.path.realpath(os.path.join(workspace_root, row["repo"]))
        branch = str(row["expected_branch"])
        base = str(row.get("base_branch") or "main")
        lines += [
            f"# {row['repo']}",
            f"repo={shlex.quote(repo_abs)}",
            f"branch={shlex.quote(branch)}",
            f"base={shlex.quote(base)}",
            'if [ ! -e "$repo/.git" ]; then echo "not a git repository: $repo" >&2; exit 1; fi',
            'git -C "$repo" check-ref-format --branch "$branch" >/dev/null',
            'cur="$(git -C "$repo" branch --show-current)"',
            'if [ "$cur" = "$branch" ]; then',
            '  echo "already on $branch in $repo"',
            "else",
            '  if [ -n "$(git -C "$repo" status --porcelain --untracked-files=normal)" ]; then',
            '    echo "refusing dirty worktree in $repo before switching to $branch" >&2',
            "    exit 1",
            "  fi",
            '  if git -C "$repo" show-ref --verify --quiet "refs/heads/$branch"; then',
            '    git -C "$repo" checkout -q "$branch"',
            "  else",
            '    git -C "$repo" rev-parse --verify --quiet "refs/heads/$base" >/dev/null || { echo "missing base branch $base in $repo" >&2; exit 1; }',
            '    git -C "$repo" checkout -q -b "$branch" "refs/heads/$base"',
            "  fi",
            '  echo "ready on $branch in $repo"',
            "fi",
            "",
        ]
    return "\n".join(lines) + "\n"



def _branch_and_baseline_block(info):
    branches_rel = info.get("branches_filename") or "owner-branches.sh"
    out = ["### Branch script and baseline checks", "",
           f"After approving scope, review and run [{branches_rel}]({branches_rel}) once to create missing "
           "branches from their base branches (or switch to existing ones) and refuse dirty worktrees. "
           "The launcher never runs this script.", ""]
    binfo = info.get("baseline_checks")
    if binfo:
        red_items = binfo.get("red") or []
        out.append(f"Baseline checks ran on the unchanged tree before this stop: {binfo.get('green_count', 0)} "
                   f"green checks; {len(red_items)} unexpected failing check(s).")
        for item in red_items:
            tail = (item.get("stderr_tail") or item.get("stdout_tail") or "")[-300:]
            out.append(f"- Check `{item.get('id')}` failed with exit {item.get('exit_code')} on the unchanged tree: "
                       f"{_m_phase0_brief._plain_brief_value(tail)}")
        out.append("")
    return out
