"""FINDING_DISPUTE parsing, evidence verification and resolution input helpers (stdlib only)."""

import json
import os
import re

DISPUTE_LINE = re.compile(r"^FINDING_DISPUTE:\s*(.+?)\s*$", re.M)


class DisputeInputError(ValueError):
    pass


def parse_finding_disputes(text):
    disputes = []
    malformed = []
    for match in DISPUTE_LINE.finditer(text or ""):
        raw = match.group(1)
        try:
            items = json.loads(raw)
        except ValueError:
            malformed.append({"raw": raw[:500], "reason": "invalid JSON"})
            continue
        if not isinstance(items, list) or not items:
            malformed.append({"raw": raw[:500], "reason": "expected a non-empty JSON array"})
            continue
        for item in items:
            if not isinstance(item, dict) or not isinstance(item.get("id"), str) or not item["id"].strip():
                malformed.append({"raw": raw[:500], "item": str(item)[:200],
                                  "reason": "dispute requires a non-empty id"})
                continue
            if not isinstance(item.get("reason"), str) or not item["reason"].strip():
                malformed.append({"raw": raw[:500], "item": str(item)[:200],
                                  "reason": "dispute requires a non-empty reason"})
                continue
            ev_items = item.get("evidence")
            if not isinstance(ev_items, list) or not ev_items:
                malformed.append({"raw": raw[:500], "item": str(item)[:200],
                                  "reason": "dispute requires a non-empty evidence array"})
                continue
            ev_ok = True
            for ev in ev_items:
                if not isinstance(ev, dict) or not isinstance(ev.get("path"), str) or not ev["path"].strip() \
                        or ("line" in ev and (type(ev["line"]) is not int or ev["line"] < 1)):
                    ev_ok = False
                    break
            if not ev_ok:
                malformed.append({"raw": raw[:500], "item": str(item)[:200],
                                  "reason": "evidence items require path and positive integer line"})
                continue
            entry = {"id": item["id"].strip(), "reason": item["reason"].strip(), "evidence": []}
            for ev in ev_items:
                ev_entry = {"path": ev["path"].strip(), "line": int(ev.get("line", 1))}
                if isinstance(ev.get("repo"), str) and ev["repo"].strip():
                    ev_entry["repo"] = ev["repo"].strip()
                entry["evidence"].append(ev_entry)
            if isinstance(item.get("spec_ref"), str) and item["spec_ref"].strip():
                entry["spec_ref"] = item["spec_ref"].strip()
            disputes.append(entry)
    return {"disputes": disputes, "malformed": malformed}


def verify_dispute_evidence(evidence_items, root_dir):
    root_real = os.path.realpath(root_dir)
    verified = []
    for item in evidence_items:
        rel = item["path"]
        candidates = []
        if item.get("repo"):
            candidates.append(os.path.join(root_real, item["repo"], rel))
        candidates.append(os.path.join(root_real, rel))
        chosen = None
        for cand in candidates:
            cand_real = os.path.realpath(cand)
            try:
                if os.path.commonpath([cand_real, root_real]) != root_real:
                    continue
            except ValueError:
                continue
            if os.path.islink(cand) or not os.path.isfile(cand):
                continue
            chosen = cand
            chosen_real = cand_real
            break
        if chosen is None:
            return False, f"dispute evidence file does not exist: {rel}", []
        with open(chosen_real, encoding="utf-8", errors="replace") as stream:
            text = stream.read()
        line_no = int(item.get("line", 1))
        total = len(text.splitlines())
        if line_no < 1 or line_no > total:
            return False, f"dispute evidence line {line_no} out of range (1..{total}) in {rel}", []
        verified.append({"path": rel, "line": line_no})
    return True, None, verified


def normalize_resolutions(raw_doc):
    if isinstance(raw_doc, list):
        items = raw_doc
    elif isinstance(raw_doc, dict) and "resolutions" in raw_doc:
        items = raw_doc["resolutions"]
    else:
        raise DisputeInputError("resolve-findings input must be an object with resolutions or an array")
    if not isinstance(items, list) or not items:
        raise DisputeInputError("resolutions must be a non-empty array")
    out = []
    seen = set()
    for item in items:
        if not isinstance(item, dict) or not isinstance(item.get("id"), str) or not item["id"].strip():
            raise DisputeInputError("each resolution requires a non-empty id")
        decision = item.get("decision")
        if decision not in ("uphold", "dismiss", "accept", "return"):
            raise DisputeInputError(f"resolution decision must be uphold or dismiss for {item['id']}")
        reason = item.get("reason")
        if not isinstance(reason, str) or not reason.strip():
            raise DisputeInputError(f"resolution reason must be non-empty for {item['id']}")
        rid = item["id"].strip()
        if rid in seen:
            raise DisputeInputError(f"duplicate resolution id: {rid}")
        seen.add(rid)
        out.append({"id": rid, "decision": decision, "reason": reason.strip()})
    return sorted(out, key=lambda r: r["id"])
