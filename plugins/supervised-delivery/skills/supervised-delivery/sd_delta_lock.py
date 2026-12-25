"""Repair delta construction and delta lock helpers (stdlib only)."""

import copy
import difflib
import re

HUNK_RE = re.compile(r"^@@ -(\d+)(?:,\d+)? \+(\d+)(?:,(\d+))? @@")


class DeltaLockError(Exception):
    pass


def _hunk_ranges(diff_text):
    added_lines = []
    deleted_ranges = []
    current_old = None
    current_new = None
    del_group = []

    def flush_deleted():
        if del_group:
            deleted_ranges.append({
                "deleted": True,
                "old_start": del_group[0][0],
                "old_end": del_group[-1][0],
                "new_position": del_group[0][1],
            })
            del_group.clear()

    for line in diff_text.splitlines():
        match = HUNK_RE.match(line)
        if match:
            flush_deleted()
            current_old = int(match.group(1))
            current_new = int(match.group(2))
            continue
        if current_new is None or line.startswith("\\"):
            continue
        if line.startswith("+"):
            flush_deleted()
            added_lines.append(current_new)
            current_new += 1
        elif line.startswith("-"):
            del_group.append((current_old, current_new))
            current_old += 1
        else:
            flush_deleted()
            current_old += 1
            current_new += 1
    flush_deleted()
    ranges = []
    for line_no in added_lines:
        if ranges and line_no == ranges[-1]["end"] + 1:
            ranges[-1]["end"] = line_no
        else:
            ranges.append({"start": line_no, "end": line_no})
    return ranges + deleted_ranges


def _content_map(payload):
    items = {}
    for group in ("changed_files", "required_artifacts"):
        for item in (payload or {}).get(group) or []:
            if isinstance(item, dict) and isinstance(item.get("path"), str) and item["path"]:
                items[item["path"]] = item
    return items


def compute_repair_delta(previous_payload, current_payload):
    old_map = _content_map(previous_payload)
    new_map = _content_map(current_payload)
    delta = {}
    delta_files = {}
    for path in sorted(set(old_map) | set(new_map)):
        old = old_map.get(path)
        new = new_map.get(path)
        old_content = old.get("content") if isinstance(old, dict) else None
        new_content = new.get("content") if isinstance(new, dict) else None
        old_status = old.get("content_status") if isinstance(old, dict) else None
        new_status = new.get("content_status") if isinstance(new, dict) else None
        if isinstance(old_content, str) and isinstance(new_content, str) and old_content == new_content:
            continue
        old_sha = (old.get("sha256") or (old.get("after") or {}).get("sha256")) if isinstance(old, dict) else None
        new_sha = (new.get("sha256") or (new.get("after") or {}).get("sha256")) if isinstance(new, dict) else None
        if old_content is None and new_content is None and old_sha and old_sha == new_sha and old_status == new_status:
            continue
        if new is None:
            delta[path] = {"status": "reverted", "content": ""}
            delta_files[path] = []
            continue
        if new_content is None and new_status == "not_present":
            delta[path] = {"status": "deleted", "content": ""}
            delta_files[path] = []
            continue
        if not isinstance(new_content, str):
            delta[path] = {"status": "full", "content": new_content}
            delta_files[path] = []
            continue
        if new_status == "not_present":
            delta[path] = {"status": "deleted", "content": ""}
            delta_files[path] = []
            continue
        before = ""
        before_available = True
        if isinstance(old, dict):
            if isinstance(old_content, str):
                before = old_content
            elif old_status == "not_present":
                before = ""
            else:
                before_available = False
        if not before_available:
            delta[path] = {"status": "full", "content": new_content}
            delta_files[path] = []
            continue
        diff = "\n".join(difflib.unified_diff(before.splitlines(), new_content.splitlines(), n=2, lineterm=""))
        ranges = _hunk_ranges(diff)
        if diff and len(diff) < len(new_content) / 2:
            delta[path] = {"status": "delta", "content": diff}
        else:
            delta[path] = {"status": "full", "content": new_content}
        delta_files[path] = ranges
    return {"delta": delta, "delta_files": delta_files}


def _valid_ranges_summary(ranges):
    parts = []
    for r in ranges:
        if r.get("deleted"):
            parts.append(
                f"deleted old_start={r.get('old_start')} old_end={r.get('old_end')} "
                f"new_position={r.get('new_position')}")
        else:
            parts.append(f"changed start={r.get('start')} end={r.get('end')}")
    return "; ".join(parts)


def apply_delta_lock(normalized_verdict, repair_review, allowed_refs=None):
    normalized = copy.deepcopy(normalized_verdict)
    late = []
    if not isinstance(repair_review, dict):
        return normalized, late
    open_ids = {item.get("id") for item in repair_review.get("open_findings") or [] if isinstance(item, dict)}
    delta_files = repair_review.get("delta_files") or {}
    full_review = bool(repair_review.get("full_review_required"))
    kept = []
    for finding in normalized.get("findings") or []:
        kind = finding.get("kind")
        if kind == "prior_open":
            if finding.get("id") not in open_ids:
                raise DeltaLockError(f"prior_open finding id {finding.get('id')!r} is not in open_findings")
            kept.append(finding)
            continue
        if kind == "fix_regression":
            caused = finding.get("caused_by") or ""
            path, sep, line_part = caused.partition(":")
            path = path.strip()
            if not path or path not in delta_files:
                raise DeltaLockError(f"fix_regression caused_by {caused!r} path is not inside delta_files")
            ranges = delta_files.get(path) or []
            if sep and line_part.strip():
                parts = line_part.strip().split("-", 1)
                if not parts[0].strip().isdigit() or (len(parts) == 2 and not parts[1].strip().isdigit()):
                    raise DeltaLockError(f"fix_regression caused_by {caused!r} has an invalid line number")
                lo_l = int(parts[0].strip())
                hi_l = int(parts[1].strip()) if len(parts) == 2 else lo_l
                intervals = []
                for r in ranges:
                    if r.get("deleted"):
                        intervals.append((r.get("old_start", 0), r.get("old_end", 0)))
                        pos = r.get("new_position", 0)
                        intervals.append((pos, pos))
                    else:
                        intervals.append((r.get("start", 0), r.get("end", 0)))
                matched = not ranges or any(lo_l <= b + 3 and hi_l >= a - 3 for a, b in intervals)
                if not matched:
                    raise DeltaLockError(
                        f"fix_regression caused_by {caused!r} line is outside changed delta lines "
                        f"(accepted form: path:line or path:start-end inside a changed or deleted range or within "
                        f"3 lines of one; valid ranges for {path}: {_valid_ranges_summary(ranges)})")
            kept.append(finding)
            continue
        if finding.get("severity") == "P1" and not full_review:
            late.append(finding)
        else:
            kept.append(finding)
    normalized["findings"] = kept
    if not kept and not normalized.get("missing_evidence") and normalized.get("verdict") == "reject":
        normalized["verdict"] = "pass"
        if not normalized.get("observations") and allowed_refs:
            normalized["observations"] = [{
                "reference": allowed_refs[0],
                "detail": "Delta lock moved remaining new P1 findings to non-blocking late_findings."}]
    return normalized, late
