"""Deterministic document checks for deliverable_kind=document/mixed and documents rules (stdlib only)."""

import ipaddress
import os
import re
from urllib.parse import unquote


FENCE_OPEN = re.compile(r"^ {0,3}(```+|~~~+)")


HEADING_RE = re.compile(r"^ {0,3}(#{1,6})\s+(.+?)\s*#*\s*$")


SETEXT_RE = re.compile(r"^ {0,3}(=+|-+)\s*$")


LINK_RE = re.compile(r"\[[^\]]*\]\(([^)\s]+)(?:\s+[^)]*)?\)")


PLACEHOLDER_RE = re.compile(r"\b(?:TODO|TBD)\b|\{\{[^}\n]*\}\}")


REF_RE = re.compile(r"(?<![\w/.-])([A-Za-z0-9_][A-Za-z0-9_./-]*\.[A-Za-z0-9]{1,6}):(\d+)\b")


EXTERNAL_SCHEME_RE = re.compile(r"^(?:[A-Za-z][A-Za-z0-9+.-]*://|mailto:|tel:)", re.I)


INLINE_CODE_RE = re.compile(r"`+[^`\n]+`+")


CUSTOM_ID_RE = re.compile(r"\{#([^}]+)\}")


HTML_ID_RE = re.compile(r"\bid\s*=\s*(?:\"([^\"]+)\"|'([^']+)'|([^\s>\"']+))")


DOMAIN_HOST_RE = re.compile(
    r"^[A-Za-z0-9-]+(?:\.[A-Za-z0-9-]+)*\.(?:com|net|org|io|ru|dev|internal|local|example|ai|app|co)$", re.I)


def _strip_inline_code(line):
    return INLINE_CODE_RE.sub(lambda m: " " * len(m.group(0)), line)


def _is_host_or_ip(ref_path):
    host_part = ref_path.split("/", 1)[0]
    bare = host_part.strip("[]")
    try:
        ipaddress.ip_address(bare)
        return True
    except ValueError:
        pass
    return bool(DOMAIN_HOST_RE.match(host_part))


def _slug(text):
    clean = CUSTOM_ID_RE.sub("", text)
    clean = re.sub(r"!?\[([^\]]*)\]\([^)]*\)", r"\1", clean)
    clean = re.sub(r"<[^>]+>", "", clean)
    clean = re.sub(r"[`*_]", "", clean).strip().lower()
    clean = "".join(ch for ch in clean if ch.isalnum() or ch in " _-")
    return clean.replace(" ", "-")


def _split_fences(lines):
    """Return (in_fence_flags, unclosed_open_line_or_None)."""
    in_fence = [False] * len(lines)
    open_char = None
    open_len = 0
    open_line = None
    for idx, line in enumerate(lines):
        if open_char is None:
            match = FENCE_OPEN.match(line)
            if match:
                marker = match.group(1)
                open_char = marker[0]
                open_len = len(marker)
                open_line = idx + 1
                in_fence[idx] = True
            else:
                in_fence[idx] = False
        else:
            in_fence[idx] = True
            stripped = line.strip()
            if stripped and set(stripped) == {open_char} and len(stripped) >= open_len:
                open_char = None
                open_len = 0
                open_line = None
    return in_fence, open_line


def _headings_for_lines(lines, in_fence):
    headings = []
    anchors = set()
    slug_counts = {}
    consumed = set()

    def add_heading(level, raw_text):
        custom = CUSTOM_ID_RE.search(raw_text)
        clean_text = CUSTOM_ID_RE.sub("", raw_text).strip()
        base = _slug(clean_text)
        if base:
            n = slug_counts.get(base, 0)
            cand = base if n == 0 else f"{base}-{n}"
            while cand in anchors:
                n += 1
                cand = f"{base}-{n}"
            slug_counts[base] = n + 1
            anchors.add(cand)
        if custom:
            anchors.add(custom.group(1))
        headings.append((level, clean_text))

    for idx, line in enumerate(lines):
        if in_fence[idx] or idx in consumed:
            continue
        match = HEADING_RE.match(line)
        if match:
            add_heading(len(match.group(1)), match.group(2))
            continue
        text = line.strip()
        if text and not text.startswith(("#", "-", "*", ">")) and not re.fullmatch(r"[=-]+", text) \
                and idx + 1 < len(lines) and not in_fence[idx + 1]:
            sm = SETEXT_RE.match(lines[idx + 1])
            if sm:
                add_heading(1 if sm.group(1).startswith("=") else 2, text)
                consumed.add(idx + 1)

    for idx, line in enumerate(lines):
        if in_fence[idx]:
            continue
        for hm in HTML_ID_RE.finditer(line):
            value = next((g for g in hm.groups() if g), None)
            if value:
                anchors.add(value)
    return headings, anchors


def _read_lines(path):
    with open(path, encoding="utf-8") as stream:
        return stream.read().splitlines()


def _anchors_for_doc(path):
    lines = _read_lines(path)
    in_fence, _ = _split_fences(lines)
    _, anchors = _headings_for_lines(lines, in_fence)
    return anchors


def check_document_file(root_dir, doc_rel, rule):
    root_real = os.path.realpath(root_dir)
    doc_abs = os.path.realpath(os.path.join(root_real, doc_rel))
    violations = []

    def report(line_no, message):
        violations.append(f"deterministic_review: {doc_rel}:{line_no}: {message}")

    if not os.path.isfile(doc_abs):
        report(1, f"document file does not exist ({rule.get('id', doc_rel)})")
        return violations
    try:
        lines = _read_lines(doc_abs)
    except (OSError, UnicodeDecodeError) as exc:
        report(1, f"document cannot be read as UTF-8: {exc}")
        return violations

    in_fence, unclosed_line = _split_fences(lines)
    if rule.get("check_fences", True) and unclosed_line is not None:
        report(unclosed_line, "unclosed code fence")

    headings, anchors = _headings_for_lines(lines, in_fence)
    for required in rule.get("required_headings") or []:
        want = re.sub(r"^#+\s*", "", required).strip().lower()
        if not any(h_text.strip().lower() == want for _, h_text in headings):
            report(1, f"required heading missing: {required}")

    if rule.get("check_placeholders", True):
        for idx, line in enumerate(lines):
            if in_fence[idx]:
                continue
            for match in PLACEHOLDER_RE.finditer(_strip_inline_code(line)):
                report(idx + 1, f"unresolved placeholder: {match.group(0)}")

    if rule.get("check_links", True) or rule.get("check_anchors", True):
        doc_dir = os.path.dirname(doc_abs)
        for idx, line in enumerate(lines):
            if in_fence[idx]:
                continue
            for match in LINK_RE.finditer(_strip_inline_code(line)):
                target = match.group(1).strip("<>")
                if EXTERNAL_SCHEME_RE.match(target):
                    continue
                link_part, _, anchor = target.partition("#")
                link_part = unquote(link_part)
                anchor = unquote(anchor)
                if link_part:
                    link_abs = os.path.realpath(os.path.join(doc_dir, link_part))
                    inside = False
                    try:
                        inside = os.path.commonpath([link_abs, root_real]) == root_real
                    except ValueError:
                        inside = False
                    if not inside or not os.path.exists(link_abs):
                        if rule.get("check_links", True):
                            report(idx + 1, f"broken relative link: {target}")
                        continue
                    if anchor and rule.get("check_anchors", True) and os.path.isfile(link_abs) \
                            and link_abs.lower().endswith(".md"):
                        try:
                            target_anchors = _anchors_for_doc(link_abs)
                        except (UnicodeDecodeError, OSError):
                            report(idx + 1,
                                   f"link target is not valid UTF-8 (cannot verify anchor #{anchor}): {link_part}")
                            continue
                        if anchor not in target_anchors and _slug(anchor) not in target_anchors:
                            report(idx + 1, f"broken anchor #{anchor} in {link_part}")
                elif anchor and rule.get("check_anchors", True):
                    if anchor not in anchors and _slug(anchor) not in anchors:
                        report(idx + 1, f"broken anchor #{anchor}")

    if rule.get("check_refs", True):
        for idx, line in enumerate(lines):
            if in_fence[idx]:
                continue
            plain = LINK_RE.sub("", _strip_inline_code(line))
            for match in REF_RE.finditer(plain):
                ref_path = match.group(1)
                ref_line = int(match.group(2))
                if _is_host_or_ip(ref_path):
                    continue
                candidates = [os.path.join(root_real, ref_path),
                              os.path.join(os.path.dirname(doc_abs), ref_path)]
                existing = next((os.path.realpath(c) for c in candidates if os.path.isfile(c)), None)
                if existing is None:
                    if "/" in ref_path:
                        report(idx + 1, f"cited reference file does not exist: {ref_path}:{ref_line}")
                    continue
                try:
                    total = len(_read_lines(existing))
                except (UnicodeDecodeError, OSError):
                    report(idx + 1, f"cited reference file cannot be read as UTF-8: {ref_path}:{ref_line}")
                    continue
                if ref_line < 1 or ref_line > total:
                    report(idx + 1, f"cited reference line out of range: {ref_path}:{ref_line} (file has {total} lines)")
    return violations


def evaluate_documents(root_dir, document_rules):
    violations = []
    seen = set()
    for rule in document_rules or []:
        paths = []
        if isinstance(rule.get("path"), str):
            paths.append(rule["path"])
        for p in rule.get("paths") or []:
            if p not in paths:
                paths.append(p)
        for doc_rel in paths:
            for item in check_document_file(root_dir, doc_rel, rule):
                if item not in seen:
                    seen.add(item)
                    violations.append(item)
    return violations