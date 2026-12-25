"""Reviewer verdict normalization, schemas, required changes and rendering."""

import copy
import os
import re
import sys

from sd_engine import errors as _m_errors
from sd_engine import files as _m_files
from sd_engine import snapshots as _m_snapshots
_m_verdicts = sys.modules[__name__]



def evaluate_required_changes(manifest, baseline, repository):
    results = []
    for item in manifest:
        path = item["path"]
        before = baseline.get(path)
        after = _m_snapshots.path_record(os.path.join(repository, path))
        reasons = []
        if after is None or after.get("type") != "file":
            reasons.append("required path is missing or is not a regular file")
        if item["must_change"] and before == after:
            reasons.append("baseline bytes/tree entry did not change")
        text = None
        if after is not None and after.get("type") == "file" \
                and (item["required_strings"] or item["forbidden_strings"]):
            try:
                with open(os.path.join(repository, path), encoding="utf-8") as stream:
                    text = stream.read()
            except UnicodeDecodeError:
                reasons.append("required file is not valid UTF-8 for string checks")
        if text is not None:
            reasons.extend("missing required string: " + value for value in item["required_strings"] if value not in text)
            reasons.extend("surviving forbidden string: " + value for value in item["forbidden_strings"] if value in text)
        results.append({"path": path, "pass": not reasons, "reason": "; ".join(reasons) or "all requirements met",
                        "before": before, "after": after})
    return results


def render(template, values):
    return re.sub(r"\{\{([A-Za-z0-9_]+)\}\}",
                  lambda match: values.get(match.group(1), match.group(0)), template)


V2_VERDICT_TOP_KEYS = ("checkpoint", "attempt", "evidence_sha256", "verdict", "summary",
                       "findings", "notes", "missing_evidence", "observations")


V2_FINDING_REQUIRED = ("id", "severity", "spec_ref", "file", "scenario", "expected", "actual", "minimal_fix")


V2_FINDING_ALLOWED = _m_verdicts.V2_FINDING_REQUIRED + ("kind", "caused_by", "origin_id")


TRACKING_FINDING_ID_RE = re.compile(r"^[^:]+:a\d+:.+$")


def late_finding_key(item):
    if not isinstance(item, dict):
        return _m_files.canonical_digest(item)
    return str(item.get("origin_id") or item.get("id") or _m_files.canonical_digest(item))


def _dismissed_finding_aliases(state):
    aliases = set()
    for d in (state or {}).get("dismissed_findings") or []:
        if not isinstance(d, dict):
            continue
        values = [d.get("id"), d.get("origin_id")] + list(d.get("aliases") or [])
        f = d.get("finding")
        if isinstance(f, dict):
            values.extend([f.get("id"), f.get("origin_id")])
        for value in values:
            if isinstance(value, str) and value:
                aliases.add(value)
    return aliases


def reviewer_verdict_schema(verdict_format=1):
    if int(verdict_format) == 2:
        non_empty = {"type": "string", "minLength": 1}
        finding_props = {key: dict(non_empty) for key in _m_verdicts.V2_FINDING_REQUIRED}
        finding_props["severity"] = {"type": "string", "enum": ["P0", "P1", "P2"]}
        finding_props["kind"] = {"type": "string", "enum": ["prior_open", "fix_regression"]}
        finding_props["caused_by"] = dict(non_empty)
        finding_props["origin_id"] = dict(non_empty)
        return {
            "$schema": "https://json-schema.org/draft/2020-12/schema",
            "type": "object", "additionalProperties": False,
            "required": list(_m_verdicts.V2_VERDICT_TOP_KEYS),
            "properties": {
                "checkpoint": {"type": "integer", "minimum": 1},
                "attempt": {"type": "integer", "minimum": 1},
                "evidence_sha256": {"type": "string", "pattern": "^[0-9a-f]{64}$"},
                "verdict": {"type": "string", "enum": ["pass", "reject", "needs_evidence"]},
                "summary": dict(non_empty),
                "findings": {"type": "array", "items": {
                    "type": "object", "additionalProperties": False,
                    "required": list(_m_verdicts.V2_FINDING_REQUIRED), "properties": finding_props}},
                "notes": {"type": "array", "items": {"type": "string"}},
                "missing_evidence": {"type": "array", "items": {
                    "type": "object", "additionalProperties": False,
                    "required": ["path", "reason"],
                    "properties": {"path": dict(non_empty), "reason": dict(non_empty)}}},
                "observations": {"type": "array", "items": {
                    "type": "object", "additionalProperties": False,
                    "required": ["reference", "detail"],
                    "properties": {"reference": dict(non_empty), "detail": dict(non_empty)}}},
            },
        }
    return {
        "$schema": "https://json-schema.org/draft/2020-12/schema",
        "type": "object", "additionalProperties": False,
        "required": ["checkpoint", "attempt", "evidence_sha256", "verdict", "summary", "findings", "observations"],
        "properties": {
            "checkpoint": {"type": "integer", "minimum": 1},
            "attempt": {"type": "integer", "minimum": 1},
            "evidence_sha256": {"type": "string", "pattern": "^[0-9a-f]{64}$"},
            "verdict": {"type": "string", "enum": ["pass", "reject"]},
            "summary": {"type": "string", "minLength": 1},
            "findings": {"type": "array", "items": {"type": "string", "minLength": 1}},
            "observations": {"type": "array", "items": {
                "type": "object", "additionalProperties": False,
                "required": ["reference", "detail"],
                "properties": {"reference": {"type": "string", "minLength": 1},
                               "detail": {"type": "string", "minLength": 1}}}},
        },
    }


def normalize_v2_verdict(candidate, checkpoint, attempt, evidence_digest, allowed_refs):
    if not isinstance(candidate, dict) or set(candidate) != set(_m_verdicts.V2_VERDICT_TOP_KEYS):
        raise _m_errors.DeliveryError("v2 reviewer verdict must have exactly the 9 required top-level keys")
    if type(candidate["checkpoint"]) is not int or type(candidate["attempt"]) is not int \
            or candidate["checkpoint"] < 1 or candidate["attempt"] < 1 \
            or candidate["checkpoint"] != checkpoint or candidate["attempt"] != attempt \
            or not isinstance(candidate["evidence_sha256"], str) \
            or not re.fullmatch(r"[0-9a-f]{64}", candidate["evidence_sha256"]) \
            or candidate["evidence_sha256"] != evidence_digest:
        raise _m_errors.DeliveryError("reviewer verdict is tied to a different checkpoint, attempt or evidence hash")
    if candidate["verdict"] not in ("pass", "reject", "needs_evidence") \
            or not isinstance(candidate["summary"], str) or not candidate["summary"].strip() \
            or not isinstance(candidate["findings"], list) \
            or not isinstance(candidate["notes"], list) \
            or any(not isinstance(note, str) for note in candidate["notes"]) \
            or not isinstance(candidate["missing_evidence"], list) \
            or not isinstance(candidate["observations"], list):
        raise _m_errors.DeliveryError("v2 reviewer verdict fields have invalid types or enum values")
    for finding in candidate["findings"]:
        if not isinstance(finding, dict) or not set(_m_verdicts.V2_FINDING_REQUIRED) <= set(finding) \
                or not set(finding) <= set(_m_verdicts.V2_FINDING_ALLOWED):
            raise _m_errors.DeliveryError("v2 finding keys do not match the structured finding contract")
        for key in _m_verdicts.V2_FINDING_REQUIRED:
            if key == "severity":
                continue
            if not isinstance(finding[key], str) or not finding[key].strip():
                raise _m_errors.DeliveryError(f"v2 finding field {key} must be a non-empty string")
        if finding["severity"] not in ("P0", "P1", "P2"):
            raise _m_errors.DeliveryError("v2 finding severity must be P0, P1 or P2")
        if "kind" in finding and finding["kind"] not in ("prior_open", "fix_regression"):
            raise _m_errors.DeliveryError("v2 finding kind must be prior_open or fix_regression")
        if "caused_by" in finding and (not isinstance(finding["caused_by"], str) or not finding["caused_by"].strip()):
            raise _m_errors.DeliveryError("v2 finding caused_by must be a non-empty string when present")
        if "origin_id" in finding and (not isinstance(finding["origin_id"], str) or not finding["origin_id"].strip()):
            raise _m_errors.DeliveryError("v2 finding origin_id must be a non-empty string when present")
    for item in candidate["missing_evidence"]:
        if not isinstance(item, dict) or set(item) != {"path", "reason"} \
                or not isinstance(item["path"], str) or not item["path"].strip() \
                or not isinstance(item["reason"], str) or not item["reason"].strip():
            raise _m_errors.DeliveryError("missing_evidence entries require exact non-empty path and reason strings")
    for observation in candidate["observations"]:
        if not isinstance(observation, dict) or set(observation) != {"reference", "detail"} \
                or not isinstance(observation["reference"], str) or not observation["reference"].strip() \
                or not isinstance(observation["detail"], str) or not observation["detail"].strip():
            raise _m_errors.DeliveryError("observations entries require exact non-empty reference and detail strings")

    normalized = copy.deepcopy(candidate)
    kept_findings = []
    for finding in normalized["findings"]:
        if finding["severity"] == "P2":
            normalized["notes"].append(
                f"{finding['id']} ({finding['spec_ref']}): {finding['minimal_fix']} [{finding['file']}]")
        else:
            kept_findings.append(finding)
    normalized["findings"] = kept_findings
    for finding in kept_findings:
        if finding.get("kind") == "fix_regression" \
                and (not isinstance(finding.get("caused_by"), str) or not finding["caused_by"].strip()):
            raise _m_errors.DeliveryError("fix_regression findings require non-empty caused_by naming the changed diff hunk")

    allowed = set(allowed_refs)
    for observation in normalized["observations"]:
        if observation["reference"] not in allowed:
            raise _m_errors.DeliveryError(f"observation reference is not in ALLOWED OBSERVATION REFERENCES: {observation['reference']}")
    verdict = normalized["verdict"]
    if verdict == "pass" and (normalized["findings"] or normalized["missing_evidence"] or not normalized["observations"]):
        raise _m_errors.DeliveryError("v2 pass requires zero findings after P2 demotion, empty missing_evidence and >=1 observation")
    if verdict == "reject" and (not normalized["findings"] or normalized["missing_evidence"]):
        raise _m_errors.DeliveryError("v2 reject requires >=1 P0/P1 finding and empty missing_evidence")
    if verdict == "needs_evidence" and (not normalized["missing_evidence"] or normalized["findings"]):
        raise _m_errors.DeliveryError("v2 needs_evidence requires non-empty missing_evidence and zero findings")
    return normalized


def structured_rejected_findings(source, state_dir=None):
    items = []
    for review in source.get("reviews") or []:
        verdict = review.get("verdict") if isinstance(review, dict) else None
        if not isinstance(verdict, dict) or verdict.get("verdict") != "reject":
            continue
        for f in verdict.get("findings") or []:
            if not isinstance(f, dict):
                items.append({"id": "unstructured", "scenario": str(f), "expected": "spec rule",
                              "actual": str(f), "location": ""})
                continue
            loc = f.get("location") or f.get("file") or ""
            entry = {"id": str(f.get("id") or "finding"), "scenario": str(f.get("scenario") or f.get("spec_ref") or ""),
                     "expected": str(f.get("expected") or ""), "actual": str(f.get("actual") or ""),
                     "location": str(loc)}
            if f.get("origin_id"):
                entry["origin_id"] = str(f["origin_id"])
            if f.get("minimal_fix"):
                entry["minimal_fix"] = str(f["minimal_fix"])
            if f.get("spec_ref"):
                entry["spec_ref"] = str(f["spec_ref"])
            if f.get("severity"):
                entry["severity"] = str(f["severity"])
            items.append(entry)
    if not items:
        for r in source.get("checks") or []:
            if isinstance(r, dict) and r.get("exit_code") != 0:
                actual = f"exit code {r.get('exit_code')}"
                tail_path = os.path.join(state_dir, r["stderr"]) if state_dir and r.get("stderr") else None
                if tail_path and os.path.isfile(tail_path):
                    with open(tail_path, "rb") as stream:
                        tail = stream.read()[-2000:].decode("utf-8", errors="replace").strip()
                    if tail:
                        actual += ": " + tail[-400:]
                items.append({"id": f"check-{r.get('id')}", "scenario": f"declared check {r.get('id')}",
                              "expected": "exit code 0 on current tree", "actual": actual,
                              "location": str(r.get("cwd") or "")})
    return items
