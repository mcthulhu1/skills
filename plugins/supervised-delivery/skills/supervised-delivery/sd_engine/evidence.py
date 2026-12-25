"""Deterministic review evaluation and evidence item verification."""

import csv
import os

from sd_engine import errors as _m_errors
from sd_engine import files as _m_files
from sd_engine import runtime as _m_runtime
from sd_engine import secret_guard as _m_secret_guard
from sd_engine import document_checks as sd_document_checks



def evaluate_deterministic_review(repository, rules):
    violations = []

    def read_rule_text(path):
        try:
            with open(os.path.join(repository, path), encoding="utf-8") as stream:
                return stream.read()
        except (OSError, UnicodeDecodeError) as exc:
            violations.append(f"deterministic_review: cannot read UTF-8 file {path}: {exc}")
            return None

    for rule in rules.get("required_strings", []):
        text = read_rule_text(rule["path"])
        if text is not None:
            for value in rule["values"]:
                if value not in text:
                    violations.append(f"deterministic_review: {rule['path']} lacks required string: {value}")
    for rule in rules.get("forbidden_strings", []):
        text = read_rule_text(rule["path"])
        if text is not None:
            for value in rule["values"]:
                if value in text:
                    violations.append(f"deterministic_review: {rule['path']} retains forbidden string: {value}")

    tsv_tables = {}
    for rule in rules.get("tsv", []):
        text = read_rule_text(rule["path"])
        if text is None:
            continue
        rows = [row for row in csv.reader(text.splitlines(), delimiter="\t") if row and not row[0].startswith("#")]
        if not rows:
            violations.append(f"deterministic_review: {rule['path']} has no TSV rows")
            continue
        header, data = rows[0], rows[1:]
        if len(header) != rule["columns"]:
            violations.append(f"deterministic_review: {rule['path']} header has {len(header)} columns, expected {rule['columns']}")
        for index, row in enumerate(data, 2):
            if len(row) != rule["columns"]:
                violations.append(f"deterministic_review: {rule['path']} row {index} has {len(row)} columns, expected {rule['columns']}")
        for column in rule.get("required_columns", []):
            if column not in header:
                violations.append(f"deterministic_review: {rule['path']} lacks required column: {column}")
        if rule["unique_key"] not in header:
            violations.append(f"deterministic_review: {rule['path']} lacks unique key column: {rule['unique_key']}")
            continue
        key_index = header.index(rule["unique_key"])
        seen = set()
        for index, row in enumerate(data, 2):
            value = row[key_index] if key_index < len(row) else ""
            if not value:
                violations.append(f"deterministic_review: {rule['path']} row {index} has empty unique key")
            elif value in seen:
                violations.append(f"deterministic_review: {rule['path']} duplicates unique key: {value}")
            seen.add(value)
        tsv_tables[rule["path"]] = (header, data)

    for rule in rules.get("links", []):
        for endpoint in (rule["from"], rule["to"]):
            path = endpoint.rsplit(":", 1)[0]
            if path not in tsv_tables:
                text = read_rule_text(path)
                if text is None:
                    continue
                rows = [row for row in csv.reader(text.splitlines(), delimiter="\t") if row and not row[0].startswith("#")]
                if not rows:
                    violations.append(f"deterministic_review: link source {path} has no TSV rows")
                    continue
                tsv_tables[path] = (rows[0], rows[1:])
        from_path, from_key = rule["from"].rsplit(":", 1)
        to_path, to_key = rule["to"].rsplit(":", 1)
        if from_path not in tsv_tables or to_path not in tsv_tables:
            continue
        from_header, from_rows = tsv_tables[from_path]
        to_header, to_rows = tsv_tables[to_path]
        if from_key not in from_header or to_key not in to_header:
            violations.append(f"deterministic_review: link key missing: {rule['from']} or {rule['to']}")
            continue
        from_index, to_index = from_header.index(from_key), to_header.index(to_key)
        targets = {row[to_index] for row in to_rows if to_index < len(row) and row[to_index]}
        for row in from_rows:
            value = row[from_index] if from_index < len(row) else ""
            if value and value not in targets:
                violations.append(f"deterministic_review: dangling link {rule['from']}={value} -> {rule['to']}")
    if rules.get("documents"):
        violations.extend(sd_document_checks.evaluate_documents(repository, rules.get("documents")))
    return violations


def verify_evidence_item(item, workspace_root, inventory, default_repo_rel, label="evidence", workspace_config=None):
    if not isinstance(item, dict) or set(item) - {"path", "line", "symbol", "repo"}:
        raise _m_errors.ContractError(f"{label} must be an object with path and optional line, symbol, repo")
    if not isinstance(item.get("path"), str) or not item["path"].strip():
        raise _m_errors.ContractError(f"{label}.path must be a non-empty string")
    target_rel = _m_runtime.resolve_repo_name(item["repo"], inventory) if "repo" in item else default_repo_rel
    if target_rel is None:
        raise _m_errors.ContractError(f"{label}.repo does not resolve to an inventoried repository: {item.get('repo')!r}")
    target_entry = next((e for e in inventory if e["path"] == target_rel), None)
    if (target_entry and target_entry.get("excluded")) \
            or (workspace_config is not None and _m_runtime.excluded_repo_rel(target_rel, workspace_config)):
        raise _m_errors.ContractError(f"{label}.repo is an excluded repository: {target_rel}")
    repo_abs = os.path.realpath(os.path.join(workspace_root, target_rel))
    raw_path = item["path"].strip().replace("\\", "/")
    while raw_path.startswith("./"):
        raw_path = raw_path[2:]
    if raw_path.startswith(target_rel + "/"):
        candidates = [os.path.join(workspace_root, raw_path)]
    else:
        candidates = [os.path.join(repo_abs, raw_path), os.path.join(workspace_root, raw_path)]
    selected = None
    for candidate in candidates:
        if not os.path.lexists(candidate):
            continue
        real = os.path.realpath(candidate)
        try:
            _m_files.ensure_inside(real, repo_abs, "evidence file")
        except _m_errors.DeliveryError:
            continue
        selected = (candidate, real)
        break
    if selected is None:
        raise _m_errors.ContractError(f"{label} file does not exist inside repository {target_rel}: {item['path']}")
    candidate, real = selected
    if os.path.islink(candidate):
        raise _m_errors.ContractError(f"{label} file must not be a symlink: {item['path']}")
    if not os.path.isfile(real):
        raise _m_errors.ContractError(f"{label} path is not a regular file: {item['path']}")
    rel_inner = os.path.relpath(real, repo_abs).replace(os.sep, "/")
    if _m_secret_guard.secret_file_path(rel_inner):
        raise _m_errors.ContractError(f"{label} path is a secret file: {item['path']}")
    line = item.get("line")
    symbol = item.get("symbol")
    if line is not None and (type(line) is not int or line < 1):
        raise _m_errors.ContractError(f"{label}.line must be a positive integer")
    if symbol is not None and (not isinstance(symbol, str) or not symbol):
        raise _m_errors.ContractError(f"{label}.symbol must be a non-empty string")
    if line is not None or symbol is not None:
        size = os.path.getsize(real)
        if size > _m_runtime.MAX_EVIDENCE_BYTES:
            raise _m_errors.ContractError(f"{label} file too large for line/symbol verification: {item['path']}")
        with open(real, "rb") as stream:
            raw = stream.read()
        try:
            text = raw.decode("utf-8")
        except UnicodeDecodeError as exc:
            raise _m_errors.ContractError(f"{label} file is not valid UTF-8: {item['path']}") from exc
        lines = text.splitlines()
        if line is not None:
            if line > len(lines):
                raise _m_errors.ContractError(f"{label}.line {line} exceeds file length {len(lines)} for {item['path']}")
            if symbol is not None and symbol not in lines[line - 1]:
                raise _m_errors.ContractError(f"{label}.symbol not found on line {line} of {item['path']}")
        elif symbol is not None and symbol not in text:
            raise _m_errors.ContractError(f"{label}.symbol not found in file {item['path']}")
    ws_rel = os.path.relpath(real, os.path.realpath(workspace_root)).replace(os.sep, "/")
    normalized = {"path": ws_rel, "repo": target_rel}
    if line is not None:
        normalized["line"] = line
    if symbol is not None:
        normalized["symbol"] = symbol
    return normalized
