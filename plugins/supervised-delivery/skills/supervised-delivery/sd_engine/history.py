"""Session and attempt summaries, reviewer statistics, lessons and run history."""

import copy
import datetime
import hashlib
import os
import sys

from sd_engine.adapters import common as _m_adapters_common
from sd_engine import errors as _m_errors
from sd_engine import files as _m_files
_m_history = sys.modules[__name__]
from sd_engine import runtime as _m_runtime
from sd_engine import secret_guard as _m_secret_guard
from sd_engine import usage as _m_usage



def reviewer_identity_specs(reviewers):
    specs = {}
    for item in reviewers or []:
        if isinstance(item, dict) and isinstance(item.get("id"), str) and item["id"]:
            command = copy.deepcopy(item.get("command")) if isinstance(item.get("command"), list) else None
            cli = item.get("cli")
            if cli is None and command and isinstance(command[0], str):
                cli = _m_adapters_common._cli_from_executable(os.path.basename(command[0]).lower())
            specs[item["id"]] = {"model": item.get("model"), "provider": item.get("provider"),
                                 "effort": item.get("effort"), "cli": cli, "command": command}
    return specs


def attempt_review_summary(evidence):
    summary = []
    reviews = (evidence or {}).get("reviews") if isinstance(evidence, dict) else None
    for review in reviews or []:
        if not isinstance(review, dict) or not isinstance(review.get("id"), str) or not review["id"]:
            continue
        verdict = review.get("verdict") if isinstance(review.get("verdict"), dict) else None
        name = verdict.get("verdict") if verdict is not None and not review.get("verdict_error") else None
        if name not in ("pass", "reject", "needs_evidence"):
            summary.append({"id": review["id"], "verdict": "invalid", "findings": [], "notes": 0})
            continue
        findings = []
        if name in ("pass", "reject"):
            for finding in verdict.get("findings") or []:
                severity = finding.get("severity") if isinstance(finding, dict) else None
                if not isinstance(severity, str) or not severity:
                    severity = "unspecified"
                prior = isinstance(finding, dict) and finding.get("kind") == "prior_open"
                findings.append({"severity": severity, "prior_open": prior})
        notes = verdict.get("notes")
        entry = {"id": review["id"], "verdict": name, "findings": findings,
                 "notes": len(notes) if isinstance(notes, list) else 0}
        if review.get("carried"):
            entry["carried"] = True
        summary.append(entry)
    return summary


def reviewer_stats_summary(state, contract=None, by_role=None):
    specs = state.get("reviewer_specs") if isinstance(state.get("reviewer_specs"), dict) else {}
    if not specs and contract:
        specs = _m_history.reviewer_identity_specs(contract.get("reviewers"))
    ordered_ids = list(specs)
    for rid in (state.get("reviewer_usage") or {}):
        if rid not in ordered_ids:
            ordered_ids.append(rid)
    by_role = by_role or {}
    exec_model = (contract or {}).get("executor", {}).get("model") or state.get("executor_model")
    entries = {}

    def ensure_entry(rid):
        if rid not in entries:
            spec = specs.get(rid) or {}
            bucket = by_role.get(f"reviewer:{rid}") or {}
            same_model = bool(exec_model and spec.get("model") == exec_model)
            entries[rid] = {
                "model": spec.get("model"), "provider": spec.get("provider"),
                "effort": spec.get("effort"), "cli": spec.get("cli"),
                "command": copy.deepcopy(spec.get("command")) if isinstance(spec.get("command"), list) else None,
                "same_model_as_executor": same_model,
                "cross_model_pass_count": 0,
                "verdicts": {"pass": 0, "reject": 0, "needs_evidence": 0, "invalid": 0},
                "findings_total": 0, "findings_by_severity": {"P0": 0, "P1": 0},
                "new_findings_total": 0, "new_findings_by_severity": {"P0": 0, "P1": 0},
                "prior_open_repeats": 0, "notes_total": 0,
                "total_tokens": bucket.get("total_tokens") if bucket else None,
            }
        return entries[rid]

    for rid in ordered_ids:
        ensure_entry(rid)
    for checkpoint in state.get("checkpoints") or []:
        for attempt in checkpoint.get("attempts") or []:
            for review in attempt.get("review_summary") or []:
                if not isinstance(review, dict) or not isinstance(review.get("id"), str) or not review["id"]:
                    continue
                entry = ensure_entry(review["id"])
                name = review.get("verdict")
                if name not in ("pass", "reject", "needs_evidence"):
                    entry["verdicts"]["invalid"] += 1
                    continue
                entry["verdicts"][name] += 1
                if name == "pass" and not entry["same_model_as_executor"]:
                    entry["cross_model_pass_count"] += 1
                notes = review.get("notes")
                if type(notes) is int and notes > 0:
                    entry["notes_total"] += notes
                for finding in review.get("findings") or []:
                    if not isinstance(finding, dict):
                        continue
                    severity = finding.get("severity") if isinstance(finding.get("severity"), str) else "unspecified"
                    entry["findings_total"] += 1
                    entry["findings_by_severity"][severity] = entry["findings_by_severity"].get(severity, 0) + 1
                    if finding.get("prior_open"):
                        entry["prior_open_repeats"] += 1
                    else:
                        entry["new_findings_total"] += 1
                        new_by_sev = entry["new_findings_by_severity"]
                        new_by_sev[severity] = new_by_sev.get(severity, 0) + 1
    return entries


def session_summary(state, task=None, contract=None):
    usage = _m_usage.usage_summary(state)
    reviewers_stats = _m_history.reviewer_stats_summary(state, contract=contract, by_role=usage["by_role"])
    task_size = (state.get("task_size") or (contract or {}).get("task_size") or "M")
    totals = usage["actual_totals"]
    accepted = rejected = 0
    corrections = []
    checkpoints = state.get("checkpoints", [])
    for checkpoint in checkpoints:
        for attempt in checkpoint.get("attempts", []):
            decision = attempt.get("decision")
            if decision == "accepted":
                accepted += 1
            elif decision == "rejected":
                rejected += 1
            note = attempt.get("correction")
            if isinstance(note, str) and note.strip():
                compact_note = " ".join(_m_secret_guard.redact_text(note).split())
                corrections.append({"checkpoint": checkpoint.get("number"),
                                    "attempt": attempt.get("number"), "decision": decision,
                                    "correction": compact_note[:4000]})
    wall_seconds = None
    try:
        created = datetime.datetime.fromisoformat(state["created_at"])
        updated = datetime.datetime.fromisoformat(state.get("completed_at") or state["updated_at"])
        wall_seconds = round(max(0.0, (updated - created).total_seconds()), 3)
    except (KeyError, TypeError, ValueError):
        pass
    decided = accepted + rejected
    decided_checkpoints = first_pass_accepted = 0
    first_pass_values = []
    review_rounds_total = 0
    correction_rounds_total = 0
    for checkpoint in checkpoints:
        attempts = checkpoint.get("attempts", [])
        review_rounds_total += int(checkpoint["review_rounds"]) if checkpoint.get("review_rounds") is not None \
            else sum(1 for a in attempts if a.get("review_summary"))
        correction_rounds_total += int(checkpoint["correction_rounds"]) if checkpoint.get("correction_rounds") is not None \
            else sum(1 for a in attempts if a.get("decision") == "rejected")
        externally_reviewed_cp = bool(checkpoint.get("external_review")) \
            or bool(checkpoint.get("review_rounds")) \
            or any(isinstance(item, dict) and item.get("review_summary") for item in attempts)
        if not externally_reviewed_cp:
            continue
        if checkpoint.get("first_review_pass") is not None:
            passed = bool(checkpoint["first_review_pass"])
        else:
            product_decisions = [item.get("decision") for item in attempts
                                 if item.get("decision") in ("accepted", "rejected")]
            passed = bool(product_decisions) and product_decisions[0] == "accepted"
        first_pass_values.append(passed)
        decided_checkpoints += 1
        if passed:
            first_pass_accepted += 1
    first_review_pass = all(first_pass_values) if first_pass_values else None
    summary = {
        "schema_version": 1,
        "run_id": state.get("run_id"),
        "status": state.get("status"),
        "phase": state.get("phase"),
        "wall_seconds": wall_seconds,
        "wall_time_note": "wall_seconds is elapsed wall time including owner waits",
        "stack_tag": state.get("stack_tag", "generic"),
        "task_size": task_size,
        "tokens": {
            "total": totals["total_tokens"], "input": totals["input_tokens"],
            "cached_input": totals["cached_input_tokens"], "uncached_input": totals["uncached_input_tokens"],
            "output": totals["output_tokens"], "model_calls": totals["model_calls"],
            "tool_calls": totals["tool_calls"],
            "unknown_actual_intents": usage["unknown_actual_intents"],
            "by_role": usage["by_role"], "by_executor": usage["by_executor"],
            "semantics": usage["semantics"],
        },
        "quality": {
            "checkpoints_total": len(checkpoints),
            "accepted_attempts": accepted,
            "rejected_attempts": rejected,
            "attempt_rejection_rate": (round(rejected / decided, 4) if decided else None),
            "first_pass_accept_rate": (round(first_pass_accepted / decided_checkpoints, 4)
                                       if decided_checkpoints else None),
            "first_review_pass": first_review_pass,
            "review_rounds": review_rounds_total,
            "correction_rounds": correction_rounds_total,
            "disputes": len(state.get("dispute_history") or []),
            "reviewer_calls_total": state.get("reviewer_calls", 0),
            "corrections": corrections,
        },
        "first_review_pass": first_review_pass,
        "review_rounds": review_rounds_total,
        "correction_rounds": correction_rounds_total,
        "disputes": len(state.get("dispute_history") or []),
        "reviewers": reviewers_stats,
        "lessons_injected": list(state.get("lessons_injected", [])),
        "scope_note": "tokens cover launcher-paid role intents only; measure outer-session tokens with your own tool "
                      "and never sum them into launcher role tokens here",
        "malformed_spec_gaps": copy.deepcopy(state.get("malformed_spec_gap_markers") or []),
        "late_findings": copy.deepcopy(state.get("late_findings") or []),
        "test_line_counts": copy.deepcopy(state.get("test_line_counts") or {}),
    }
    summary["quality"]["late_findings"] = copy.deepcopy(state.get("late_findings") or [])
    if task is not None:
        summary["task"] = task
    return summary


def persistent_memory_enabled():
    return not (_m_runtime.offline_fake_enabled() and not os.environ.get("XDG_STATE_HOME"))


def lessons_path():
    return os.path.join(_m_usage.user_state_root(create=True), "lessons.json")


def run_history_path():
    return os.path.join(_m_usage.user_state_root(create=True), "runs-history.json")


def load_lessons():
    path = os.path.join(_m_usage.user_state_root(), "lessons.json")
    if not os.path.isfile(path):
        return {"version": 1, "lessons": []}
    if os.path.getsize(path) > _m_runtime.MAX_EVIDENCE_BYTES:
        raise _m_errors.DeliveryError("lessons store exceeds its size limit")
    value = _m_files.load_json(path)
    if not isinstance(value, dict) or value.get("version") != 1 or not isinstance(value.get("lessons"), list) \
            or any(not isinstance(item, dict) or not isinstance(item.get("id"), str)
                   or not isinstance(item.get("text"), str) for item in value["lessons"]):
        raise _m_errors.DeliveryError("lessons store has an invalid structure")
    return value


def normalize_lesson_input(item):
    if isinstance(item, str):
        raw_text, tags = item, []
    elif isinstance(item, dict):
        raw_text, tags = item.get("text"), item.get("tags", [])
    else:
        raise _m_errors.ContractError("each lesson must be a string or an object with text and optional tags")
    if not isinstance(raw_text, str):
        raise _m_errors.ContractError("lesson text must be a string")
    text = " ".join(_m_secret_guard.redact_text(raw_text).split())
    if not 1 <= len(text) <= _m_runtime.LESSON_TEXT_MAX_CHARS:
        raise _m_errors.ContractError(f"lesson text must be 1..{_m_runtime.LESSON_TEXT_MAX_CHARS} characters after redaction")
    if not isinstance(tags, list) or len(tags) > 5 \
            or any(not isinstance(tag, str) or not tag.strip() or len(tag) > 40 for tag in tags):
        raise _m_errors.ContractError("lesson tags must be up to 5 non-empty strings of at most 40 characters")
    return text, list(dict.fromkeys(tag.strip() for tag in tags))


def add_lessons(items, source_run_id=None):
    if not isinstance(items, list) or not 1 <= len(items) <= 8:
        raise _m_errors.ContractError("add 1..8 lessons per call")
    normalized = [_m_history.normalize_lesson_input(item) for item in items]
    if source_run_id is not None and (not isinstance(source_run_id, str) or not source_run_id.strip()):
        raise _m_errors.ContractError("source_run_id must be a non-empty string")
    path = _m_history.lessons_path()
    with _m_files.FileLock(path + ".lock"):
        data = _m_history.load_lessons()
        lessons = list(data["lessons"])
        changed = []
        for text, tags in normalized:
            existing = next((item for item in lessons if item["text"].casefold() == text.casefold()), None)
            if existing is not None:
                merged_tags = list(dict.fromkeys(list(existing.get("tags", [])) + tags))[:5]
                existing["tags"] = merged_tags
                provenance = []
                for value in list(existing.get("source_run_ids") or []) + [existing.get("source_run_id"), source_run_id]:
                    if isinstance(value, str) and value and value not in provenance:
                        provenance.append(value)
                existing["source_run_ids"] = provenance
                existing["source_run_id"] = provenance[0] if provenance else None
                existing["confirmations"] = existing.get("confirmations", 1) + 1
                changed.append(existing)
            else:
                entry = {"id": hashlib.sha256(text.encode("utf-8")).hexdigest()[:12],
                         "text": text, "tags": tags, "source_run_id": source_run_id,
                         "source_run_ids": [source_run_id] if source_run_id else [],
                         "confirmations": 1, "created_at": _m_runtime.utcnow()}
                lessons.append(entry)
                changed.append(entry)
        if len(lessons) > _m_runtime.LESSONS_LIMIT:
            ranked = sorted(enumerate(lessons), key=lambda pair: (-pair[1].get("confirmations", 1), pair[0]))
            kept = sorted(ranked[:_m_runtime.LESSONS_LIMIT], key=lambda pair: pair[0])
            lessons = [item for _, item in kept]
        _m_files.atomic_json(path, {"version": 1, "lessons": lessons})
        return changed


def lessons_for_prompt(limit=_m_runtime.LESSONS_PROMPT_MAX, max_chars=_m_runtime.LESSONS_PROMPT_MAX_CHARS, tags=None, repo=None):
    if not _m_history.persistent_memory_enabled():
        return []
    try:
        lessons = _m_history.load_lessons()["lessons"]
    except (_m_errors.DeliveryError, OSError):
        return []
    task_tags = {tag.casefold().strip() for tag in (tags or []) if isinstance(tag, str) and tag.strip()}
    repo_folded = repo.casefold() if isinstance(repo, str) and repo else None
    scored = []
    for index, item in enumerate(lessons):
        lesson_tags = [tag for tag in (item.get("tags") or []) if isinstance(tag, str)]
        lesson_folded = {tag.casefold().strip() for tag in lesson_tags}
        overlap = len(lesson_folded & task_tags)
        repo_bonus = 1 if repo_folded and repo_folded in {tag.casefold() for tag in lesson_tags} else 0
        if task_tags:
            if overlap == 0 and repo_bonus == 0:
                continue
        elif "general" not in lesson_folded:
            continue
        score = 2 * overlap + repo_bonus
        confirmations = item.get("confirmations", 1)
        confirmations = confirmations if type(confirmations) is int else 1
        scored.append((-score, -confirmations, -index, index, item))
    scored.sort(key=lambda row: row[:4])
    selected = []
    total_chars = 0
    for _ns, _nc, _ni, _index, item in scored:
        if len(selected) >= limit:
            break
        if total_chars + len(item["text"]) > max_chars:
            continue
        selected.append({"id": item["id"], "text": item["text"]})
        total_chars += len(item["text"])
    return selected


def detect_stack_tag(repository):
    for name, tag in (("pom.xml", "java"), ("build.gradle", "java"), ("build.gradle.kts", "java"),
                      ("package.json", "node"), ("pyproject.toml", "python"),
                      ("setup.py", "python"), ("requirements.txt", "python")):
        if os.path.isfile(os.path.join(repository, name)):
            return tag
    return "generic"


def record_run_history(summary, source_repository):
    if not _m_history.persistent_memory_enabled():
        return False
    path = _m_history.run_history_path()
    with _m_files.FileLock(path + ".lock"):
        runs = []
        if os.path.isfile(path):
            if os.path.getsize(path) > _m_runtime.MAX_EVIDENCE_BYTES:
                raise _m_errors.DeliveryError("run history exceeds its size limit")
            value = _m_files.load_json(path)
            if not isinstance(value, dict) or value.get("version") != 1 or not isinstance(value.get("runs"), list):
                raise _m_errors.DeliveryError("run history has an invalid structure")
            runs = list(value["runs"])
        run_id = summary.get("run_id")
        if any(item.get("run_id") == run_id for item in runs if isinstance(item, dict)):
            return False
        tokens = summary["tokens"]
        quality = summary["quality"]
        runs.append({
            "run_id": run_id, "recorded_at": _m_runtime.utcnow(), "repository": source_repository,
            "status": summary.get("status"), "wall_seconds": summary.get("wall_seconds"),
            "total_tokens": tokens["total"], "unknown_actual_intents": tokens["unknown_actual_intents"],
            "by_role_tokens": {key: bucket["total_tokens"] for key, bucket in tokens["by_role"].items()},
            "by_executor_tokens": {key: bucket["total_tokens"] for key, bucket in tokens["by_executor"].items()},
            "accepted_attempts": quality["accepted_attempts"], "rejected_attempts": quality["rejected_attempts"],
            "attempt_rejection_rate": quality["attempt_rejection_rate"],
            "first_pass_accept_rate": quality.get("first_pass_accept_rate"),
            "first_review_pass": quality.get("first_review_pass"),
            "review_rounds": quality.get("review_rounds"),
            "correction_rounds": quality.get("correction_rounds"),
            "disputes": quality.get("disputes"),
            "late_findings": copy.deepcopy(quality.get("late_findings") or []),
            "checkpoints_total": quality["checkpoints_total"], "stack_tag": summary.get("stack_tag"),
            "task_size": summary.get("task_size"),
            "reviewers": copy.deepcopy(summary.get("reviewers") or {}),
            "lessons_injected": list(summary.get("lessons_injected", [])),
        })
        _m_files.atomic_json(path, {"version": 1, "runs": runs[-_m_runtime.RUN_HISTORY_LIMIT:]})
        return True
