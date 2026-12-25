"""SPEC_GAP marker parsing and answer application helpers (stdlib only)."""

import copy
import json
import re

SPEC_GAP_LINE = re.compile(r"^SPEC_GAP:\s*(.+?)\s*$", re.M)


class SpecGapInputError(ValueError):
    pass


def normalize_question(question):
    return " ".join(str(question or "").lower().split())


def parse_spec_gap_markers(text):
    gaps = []
    malformed = []
    for match in SPEC_GAP_LINE.finditer(text or ""):
        raw = match.group(1)
        try:
            items = json.loads(raw)
        except ValueError:
            malformed.append({"raw": raw[:500], "reason": "invalid JSON"})
            continue
        if not isinstance(items, list):
            malformed.append({"raw": raw[:500], "reason": "not a JSON array"})
            continue
        if not items:
            malformed.append({"raw": raw[:500], "reason": "empty SPEC_GAP array"})
            continue
        for item in items:
            if not isinstance(item, dict) or not isinstance(item.get("question"), str) \
                    or not item["question"].strip():
                malformed.append({"raw": raw[:500], "item": str(item)[:200],
                                  "reason": "item requires a non-empty question"})
                continue
            spec_ref = item.get("spec_ref")
            if spec_ref is not None and not isinstance(spec_ref, str):
                malformed.append({"raw": raw[:500], "item": str(item)[:200],
                                  "reason": "spec_ref must be a string when present"})
                continue
            options = item.get("options")
            if options is not None and (not isinstance(options, list)
                                       or any(not isinstance(opt, str) for opt in options)):
                malformed.append({"raw": raw[:500], "item": str(item)[:200],
                                  "reason": "options must be an array of strings"})
                continue
            blocked = item.get("blocked_rows")
            if blocked is not None and (not isinstance(blocked, list)
                                       or any(not isinstance(b, str) or not b.strip() for b in blocked)):
                malformed.append({"raw": raw[:500], "item": str(item)[:200],
                                  "reason": "blocked_rows must be an array of non-empty strings"})
                continue
            entry = {"question": item["question"].strip()}
            if isinstance(spec_ref, str) and spec_ref.strip():
                entry["spec_ref"] = spec_ref.strip()
            if options is not None:
                entry["options"] = list(options)
            if blocked is not None:
                entry["blocked_rows"] = [b.strip() for b in blocked]
            gaps.append(entry)
    return {"gaps": gaps, "malformed": malformed}


def split_answered_gaps(gaps, prior_answers):
    answered_by_q = {}
    for entry in prior_answers or []:
        if isinstance(entry, dict) and entry.get("question"):
            answered_by_q[normalize_question(entry["question"])] = entry
    new_gaps, already = [], []
    for gap in gaps or []:
        prior = answered_by_q.get(normalize_question(gap.get("question")))
        if prior is None:
            new_gaps.append(gap)
        else:
            already.append({"question": gap["question"], "spec_ref": gap.get("spec_ref"),
                            "answer": prior.get("answer")})
    return new_gaps, already


def resolve_row_id(ref, matrix_rows):
    rows = matrix_rows or []
    exact = [row["id"] for row in rows if isinstance(row, dict) and row.get("id") == ref]
    if exact:
        return exact[0]
    suffixed = [row["id"] for row in rows
                if isinstance(row, dict) and isinstance(row.get("id"), str)
                and row["id"].endswith("-" + ref)]
    if len(suffixed) == 1:
        return suffixed[0]
    return None


def resolve_answer_plan(matrix_rows, pending_gaps, raw_doc):
    if isinstance(raw_doc, list):
        raw_items = raw_doc
    elif isinstance(raw_doc, dict) and "answers" in raw_doc:
        raw_items = raw_doc["answers"]
    elif isinstance(raw_doc, dict) and "question" in raw_doc:
        raw_items = [raw_doc]
    else:
        raise SpecGapInputError("answer-spec-gap input must be an object with answers, "
                                "a single {question, answer} object, or an array of answers")
    if not isinstance(raw_items, list) or not raw_items:
        raise SpecGapInputError("answers must be a non-empty array")
    answers_by_q = {}
    for item in raw_items:
        if not isinstance(item, dict) or not isinstance(item.get("question"), str) \
                or not item["question"].strip() or not isinstance(item.get("answer"), str) \
                or not item["answer"].strip():
            raise SpecGapInputError("each answer requires non-empty question and answer strings")
        blocked = item.get("blocked_rows")
        if blocked is not None and (not isinstance(blocked, list)
                                   or any(not isinstance(b, str) or not b.strip() for b in blocked)):
            raise SpecGapInputError("blocked_rows must be an array of non-empty strings when present")
        nq = normalize_question(item["question"])
        if nq in answers_by_q:
            raise SpecGapInputError(f"duplicate answer for question: {item['question'].strip()}")
        answers_by_q[nq] = item

    pending_by_q = {}
    for gap in pending_gaps or []:
        pending_by_q[normalize_question(gap["question"])] = gap
    unknown = sorted(set(answers_by_q) - set(pending_by_q))
    if unknown:
        raise SpecGapInputError(f"answers given for questions that are not pending: {unknown}")
    missing = [gap["question"] for nq, gap in pending_by_q.items() if nq not in answers_by_q]
    if missing:
        raise SpecGapInputError(f"missing answers for pending spec gaps: {missing}")

    rows = matrix_rows or []
    resolved = []
    for nq, gap in pending_by_q.items():
        item = answers_by_q[nq]
        requested = item.get("blocked_rows") if "blocked_rows" in item else (gap.get("blocked_rows") or [])
        target_ids = []
        for ref in requested:
            rid = resolve_row_id(ref.strip(), rows)
            if rid is None:
                if rows:
                    raise SpecGapInputError(f"blocked row does not match a contract matrix row: {ref}")
                continue
            if rid not in target_ids:
                target_ids.append(rid)
        if not target_ids and rows and gap.get("spec_ref"):
            for row in rows:
                if row.get("spec_ref") == gap["spec_ref"] or gap["spec_ref"] in (row.get("spec_items") or []):
                    if row["id"] not in target_ids:
                        target_ids.append(row["id"])
        resolved.append({"question": gap["question"], "answer": item["answer"].strip(),
                         "blocked_rows": target_ids, "spec_ref": gap.get("spec_ref")})
    return resolved


def apply_gap_answer_to_matrix(matrix_rows, target_row_ids, question, answer):
    updated_rows = copy.deepcopy(matrix_rows or [])
    targets = set(target_row_ids or [])
    changed = []
    decision = f"{question.strip()} -> {answer.strip()}"
    for row in updated_rows:
        if row.get("id") not in targets:
            continue
        existing = row.get("owner_decision")
        if isinstance(existing, str) and existing.strip():
            if decision not in existing:
                row["owner_decision"] = existing + "\n" + decision
        else:
            row["owner_decision"] = decision
        changed.append(row["id"])
    return updated_rows, changed
