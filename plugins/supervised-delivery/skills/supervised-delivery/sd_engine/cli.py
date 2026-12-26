"""Command-line argument parsing, main entry point and status output."""

import argparse
import copy
import datetime
import json
import os
import subprocess
import sys
import time

_m_cli = sys.modules[__name__]
from sd_engine.commands import budgets as _m_commands_budgets
from sd_engine.commands import doctor as _m_commands_doctor
from sd_engine.commands import dryrun as _m_commands_dryrun
from sd_engine.commands import migrate as _m_commands_migrate
from sd_engine.commands import phase0 as _m_commands_phase0
from sd_engine.commands import publish as _m_commands_publish
from sd_engine.commands import reconcile as _m_commands_reconcile
from sd_engine.commands import scope as _m_commands_scope
from sd_engine import errors as _m_errors
from sd_engine import factory as _m_factory
from sd_engine import files as _m_files
from sd_engine import history as _m_history
from sd_engine import runtime as _m_runtime
from sd_engine import usage as _m_usage



def _status_progress(state, state_dir, wall_budget=None):
    phase = str(state.get("phase") or "-")
    current_step = f"{phase}/{state['phase0_step']}" if phase == "discover" and state.get("phase0_step") else phase
    last_progress = str(state.get("updated_at") or "-")
    events_path = os.path.join(state_dir, "events.jsonl")
    try:
        with open(events_path, "rb") as stream:
            stream.seek(0, os.SEEK_END)
            size = stream.tell()
            stream.seek(max(0, size - 65536))
            lines = [ln for ln in stream.read().decode("utf-8", errors="replace").splitlines() if ln.strip()]
        if lines:
            last_event = json.loads(lines[-1])
            if isinstance(last_event, dict):
                last_progress = f"{last_event.get('time', '-')}: {last_event.get('kind', '-')}"
    except (OSError, ValueError):
        pass
    pending = state.get("pending_owner_action") if isinstance(state.get("pending_owner_action"), dict) else {}
    status = state.get("status")
    if status in ("awaiting_owner", "awaiting_reconciliation", "blocked_budget", "needs_input") or pending:
        waiting_for = f"owner_action:{pending.get('kind') or status}"
        waiting_until = "-"
    elif state.get("provider_waits"):
        waits = [w for w in state["provider_waits"].values() if isinstance(w, dict)]
        first = waits[0] if waits else {}
        waiting_for = f"provider_{first.get('kind', 'limit')}:{first.get('model') or '-'}"
        waiting_until = max((str(w.get("next_attempt_at")) for w in waits if w.get("next_attempt_at")), default="-")
    elif status == "completed":
        waiting_for = "none (completed)"
        waiting_until = "-"
    else:
        open_intent = next((i for i in reversed(state.get("intents", []))
                            if i.get("status") in ("started", "intended")), None)
        waiting_for = f"{open_intent['kind']}:{open_intent.get('name') or open_intent['directory']}" \
            if open_intent else f"launcher:{status}"
        until_ts = None
        if state.get("active_clock_resumed_at") is not None and isinstance(wall_budget, (int, float)):
            elapsed = float(state.get("active_elapsed_seconds") or 0.0) + max(
                0.0, time.time() - float(state["active_clock_resumed_at"]))
            until_ts = time.time() + max(0.0, float(wall_budget) - elapsed)
        if until_ts is None:
            waiting_until = str(state.get("wall_deadline_at") or "-")
        else:
            waiting_until = datetime.datetime.fromtimestamp(until_ts, datetime.timezone.utc).isoformat()
    return {"current_step": current_step, "last_progress": last_progress,
            "waiting_for": waiting_for, "waiting_until": waiting_until}


def owner_action_commands(action):
    if not isinstance(action, dict):
        return []
    found = []
    commands = action.get("commands")
    if isinstance(commands, list):
        for item in commands:
            if isinstance(item, str) and item.strip():
                found.extend(line for line in item.splitlines() if line.strip())
    command = action.get("command")
    if isinstance(command, str) and command.strip():
        found.extend(line for line in command.splitlines() if line.strip())
    for item in action.get("items") or []:
        if isinstance(item, dict):
            for line in owner_action_commands(item):
                if line not in found:
                    found.append(line)
    out = []
    for line in found:
        if line not in out:
            out.append(line)
    return out


def print_status(state_dir, as_json=False):
    state_path = os.path.join(os.path.realpath(os.path.abspath(state_dir)), "state.json")
    state = _m_files.load_json(state_path)
    valid = isinstance(state, dict) and isinstance(state.get("status"), str) and isinstance(state.get("phase"), str) \
        and isinstance(state.get("checkpoints"), list) \
        and all(key in state and isinstance(state[key], (str, type(None)))
                for key in ("controller_session_id", "executor_session_id")) \
        and all(isinstance(checkpoint, dict) and isinstance(checkpoint.get("attempts"), list)
                and all(isinstance(attempt, dict) and isinstance(attempt.get("decision"), str)
                        for attempt in checkpoint["attempts"]) for checkpoint in state["checkpoints"])
    if not valid:
        raise _m_errors.DeliveryError("saved state has an invalid structure")
    task = None
    saved_contract = None
    contract_path = os.path.join(os.path.dirname(state_path), "contract.json")
    if os.path.isfile(contract_path):
        try:
            saved_contract = _m_files.load_json(contract_path)
            if not isinstance(saved_contract, dict):
                saved_contract = None
            elif isinstance(saved_contract.get("task"), str):
                task = saved_contract["task"]
        except (_m_errors.DeliveryError, OSError):
            saved_contract = None
            task = None
    summary_doc = _m_history.session_summary(state, task, contract=saved_contract)
    if state.get("workspace_root"):
        summary_doc["coverage_table"] = copy.deepcopy(state.get("coverage_table") or [])
        summary_doc["coverage_ok"] = bool(state.get("coverage_ok"))
    wall_budget = ((saved_contract or {}).get("budgets") or {}).get("wall_seconds") if isinstance(saved_contract, dict) else None
    progress = _status_progress(state, os.path.dirname(state_path), wall_budget)
    if as_json:
        state = copy.deepcopy(state)
        state["usage_summary"] = _m_usage.usage_summary(state)
        state["session_summary"] = summary_doc
        state["status_progress"] = progress
        print(json.dumps(state, ensure_ascii=False, indent=2, sort_keys=True))
    else:
        accepted = sum(1 for c in state["checkpoints"] for a in c["attempts"] if a["decision"] == "accepted")
        rejected = sum(1 for c in state["checkpoints"] for a in c["attempts"] if a["decision"] == "rejected")
        print(f"STATUS={state['status']}")
        print(f"PHASE={state['phase']}")
        print(f"CURRENT_STEP={progress['current_step']}")
        print(f"LAST_PROGRESS={progress['last_progress']}")
        print(f"WAITING_FOR={progress['waiting_for']}")
        print(f"WAITING_UNTIL={progress['waiting_until']}")
        print(f"CHECKPOINTS_ACCEPTED={accepted}")
        print(f"CHECKPOINTS_REJECTED={rejected}")
        print(f"CONTROLLER_SESSION={state['controller_session_id'] or '-'}")
        print(f"EXECUTOR_SESSION={state['executor_session_id'] or '-'}")
        print(f"UNRESOLVED_INTENTS={sum(item.get('status') in ('intended', 'started', 'reconciliation_required') for item in state.get('intents', []))}")
        print(f"ACTUAL_TOTAL_TOKENS={summary_doc['tokens']['total']}")
        late_findings = summary_doc.get("late_findings") or []
        print(f"LATE_FINDINGS={len(late_findings)}")
        frozen_profile = state.get("operator_profile") or {}
        prof_digest = frozen_profile.get("digest")
        if not prof_digest or prof_digest == "no profile":
            prof_text = "no profile"
        elif prof_digest == "legacy-not-frozen":
            prof_text = "legacy-not-frozen"
        else:
            prof_text = f"{frozen_profile.get('path')} sha256={prof_digest}"
        print(f"OPERATOR_PROFILE={prof_text}")
        for item in late_findings:
            print("LATE_FINDING=" + json.dumps(item, ensure_ascii=True, sort_keys=True))
        for line in owner_action_commands(state.get("pending_owner_action")):
            print(line)
        for reviewer_id in sorted(summary_doc.get("reviewers") or {}):
            rstats = summary_doc["reviewers"][reviewer_id]
            rv = rstats["verdicts"]
            fbs = rstats["findings_by_severity"]
            nbs = rstats["new_findings_by_severity"]
            print(f"REVIEWER_STATS={reviewer_id} model={rstats.get('model')} effort={rstats.get('effort')} "
                  f"pass={rv['pass']} reject={rv['reject']} invalid={rv['invalid']} "
                  f"P0={fbs.get('P0', 0)} P1={fbs.get('P1', 0)} new_P0={nbs.get('P0', 0)} new_P1={nbs.get('P1', 0)} "
                  f"prior_open_repeats={rstats['prior_open_repeats']} total_tokens={rstats['total_tokens']}")
        summary_path = os.path.join(os.path.dirname(state_path), "session-summary.json")
        if os.path.isfile(summary_path):
            print(f"SESSION_SUMMARY={summary_path}")
        print(f"REPORT={os.path.join(os.path.dirname(state_path), 'report.md')}")


def _add_run_and_state_parsers(subparsers):
    run_parser = subparsers.add_parser("run", help="start or resume a delivery")
    run_parser.add_argument("contract", help="delivery contract JSON")
    run_parser.add_argument("--state-dir", required=True, help="persistent state outside the target repository")
    run_parser.add_argument("--confirm-contract-sha256", help="digest emitted by validate for a new run")
    validate_parser = subparsers.add_parser("validate", help="validate a contract without starting roles or checks")
    validate_parser.add_argument("contract", help="delivery contract JSON")
    validate_parser.add_argument("--state-dir", required=True)
    validate_parser.add_argument("--json", action="store_true")
    migrate_parser = subparsers.add_parser("migrate", help="migrate an unfinished schema 1 run with owner confirmation")
    migrate_parser.add_argument("contract", help="completed schema 2 delivery contract JSON")
    migrate_parser.add_argument("--state-dir", required=True)
    migrate_parser.add_argument("--confirm-contract-sha256", required=True)
    migrate_parser.add_argument("--json", action="store_true")
    amend_parser = subparsers.add_parser("amend-budgets", help="raise budgets with owner confirmation without repeating completed roles")
    amend_parser.add_argument("contract", help="amended schema 2 delivery contract JSON")
    amend_parser.add_argument("--state-dir", required=True)
    amend_parser.add_argument("--confirm-contract-sha256", required=True)
    amend_parser.add_argument("--json", action="store_true")
    retry_controller_parser = subparsers.add_parser("retry-controller-decision", help="clear an invalid pending controller decision after owner authorization")
    retry_controller_parser.add_argument("--state-dir", required=True)
    retry_controller_parser.add_argument("--intent-id", required=True, type=int)
    retry_controller_parser.add_argument("--json", action="store_true")
    reconcile_parser = subparsers.add_parser("reconcile", help="record an owner-observed outcome without a new call")
    reconcile_parser.add_argument("--state-dir", required=True)
    reconcile_parser.add_argument("--intent-id", required=True, type=int)
    reconcile_parser.add_argument("--observation", required=True)
    reconcile_parser.add_argument("--decision", required=True)
    reconcile_parser.add_argument("--json", action="store_true")
    status_parser = subparsers.add_parser("status", help="read a saved delivery")
    status_parser.add_argument("--state-dir", required=True)
    status_parser.add_argument("--json", action="store_true")
    resolve_review_parser = subparsers.add_parser(
        "resolve-review-block", help="clear an owner-resolved reviewer protocol/evidence stop so review resumes")
    resolve_review_parser.add_argument("--state-dir", required=True)
    resolve_review_parser.add_argument("--json", action="store_true")
    doctor_parser = subparsers.add_parser("doctor", help="inspect launcher build and saved/current identity without starting roles")
    doctor_parser.add_argument("--state-dir", required=True)
    doctor_parser.add_argument("--json", action="store_true")
    lessons_parser = subparsers.add_parser("lessons", help="list or add curated cross-run lessons")
    lessons_parser.add_argument("--text", action="append", default=[], help="lesson text to add (repeatable, max 8)")
    lessons_parser.add_argument("--add", help="JSON file with a list of strings or {text,tags} objects (or {lessons:[...]})")
    lessons_parser.add_argument("--source-run-id", help="source run ID for added lessons")
    lessons_parser.add_argument("--json", action="store_true")


def _add_owner_command_parsers(subparsers):
    scope_parser = subparsers.add_parser("approve-scope", help="dry-run or confirm approved workspace scope")
    scope_parser.add_argument("--state-dir", required=True)
    scope_parser.add_argument("--scope-file", required=True)
    scope_parser.add_argument("--confirm-scope-sha256")
    scope_parser.add_argument("--dry-run", action="store_true")
    scope_parser.add_argument("--json", action="store_true")
    expand_parser = subparsers.add_parser("approve-scope-expansion",
                                         help="dry-run or confirm approved scope expansion delta")
    expand_parser.add_argument("--state-dir", required=True)
    expand_parser.add_argument("--scope-file", required=False)
    expand_parser.add_argument("--delta-file", required=False)
    expand_parser.add_argument("--request-id", required=False)
    expand_parser.add_argument("--confirm-scope-sha256", required=False)
    expand_parser.add_argument("--confirm-request-sha256", required=False)
    expand_parser.add_argument("--dry-run", action="store_true")
    expand_parser.add_argument("--json", action="store_true")
    notes_parser = subparsers.add_parser("record-coverage-notes",
                                        help="record owner coverage reasons/evidence for unchanged repos")
    notes_parser.add_argument("--state-dir", required=True)
    notes_parser.add_argument("--file", required=True)
    notes_parser.add_argument("--confirm-notes-sha256")
    notes_parser.add_argument("--dry-run", action="store_true")
    notes_parser.add_argument("--json", action="store_true")
    refresh_parser = subparsers.add_parser("refresh-sources",
                                          help="explicitly re-ingest source adapters and invalidate downstream state")
    refresh_parser.add_argument("--state-dir", required=True)
    refresh_parser.add_argument("--confirm-refresh-sha256")
    refresh_parser.add_argument("--dry-run", action="store_true")
    refresh_parser.add_argument("--json", action="store_true")
    publish_parser = subparsers.add_parser("record-publish",
                                          help="record owner publication of an externally reviewed publish_after repo")
    publish_parser.add_argument("--state-dir", required=True)
    publish_parser.add_argument("--repo", required=True)
    publish_parser.add_argument("--artifact-version", required=True)
    publish_parser.add_argument("--confirm-publish-sha256")
    publish_parser.add_argument("--dry-run", action="store_true")
    publish_parser.add_argument("--apply", action="store_true")
    publish_parser.add_argument("--json", action="store_true")
    return_p0 = subparsers.add_parser("return-phase0",
                                     help="return comments/answers verbatim to Phase 0 chief (dry-run, then digest)")
    return_p0.add_argument("--state-dir", required=True)
    return_p0.add_argument("--file", required=True)
    return_p0.add_argument("--confirm-return-sha256")
    return_p0.add_argument("--dry-run", action="store_true")
    return_p0.add_argument("--json", action="store_true")
    spec_gap_p = subparsers.add_parser("answer-spec-gap",
                                      help="answer pending spec_gap questions and resume the executor (dry-run, then digest)")
    spec_gap_p.add_argument("--state-dir", required=True)
    spec_gap_p.add_argument("--file")
    spec_gap_p.add_argument("--question")
    spec_gap_p.add_argument("--answer")
    spec_gap_p.add_argument("--blocked-row", action="append", dest="blocked_rows")
    spec_gap_p.add_argument("--confirm-answer-sha256", "--confirm-spec-gap-sha256", dest="confirm_answer_sha256")
    spec_gap_p.add_argument("--dry-run", action="store_true")
    spec_gap_p.add_argument("--apply", action="store_true")
    spec_gap_p.add_argument("--json", action="store_true")
    resolve_p = subparsers.add_parser("resolve-findings",
                                     help="uphold or dismiss disputed findings (dry-run, then digest)")
    resolve_p.add_argument("--state-dir", required=True)
    resolve_p.add_argument("--file", required=True)
    resolve_p.add_argument("--confirm-resolution-sha256", "--confirm-findings-sha256", dest="confirm_resolution_sha256")
    resolve_p.add_argument("--dry-run", action="store_true")
    resolve_p.add_argument("--apply", action="store_true")
    resolve_p.add_argument("--json", action="store_true")


def _build_argument_parser():
    parser = argparse.ArgumentParser(
        description="Evidence-based supervised delivery with Kimi, Codex and Pi controller, executor and reviewer adapters")
    parser.add_argument("--version", action="version", version=_m_runtime.VERSION)
    subparsers = parser.add_subparsers(dest="command", required=True)
    _add_run_and_state_parsers(subparsers)
    _add_owner_command_parsers(subparsers)
    return parser


def _dispatch_info_commands(args):
    if args.command == "lessons":
        items = []
        if args.add:
            document = _m_files.load_json(os.path.realpath(os.path.abspath(os.path.expanduser(args.add))))
            if isinstance(document, dict) and isinstance(document.get("lessons"), list):
                document = document["lessons"]
            if not isinstance(document, list):
                raise _m_errors.ContractError("lessons --add file must contain a JSON list of lessons")
            items.extend(document)
        items.extend(args.text)
        if items:
            added = _m_history.add_lessons(items, source_run_id=args.source_run_id)
            result = {"added": added, "lessons": _m_history.load_lessons()["lessons"]}
        else:
            result = _m_history.load_lessons()
        if args.json or items:
            print(json.dumps(result, ensure_ascii=True, sort_keys=True))
        else:
            for item in result["lessons"]:
                print(f"{item['id']}\t{item['text']}")
        return 0
    if args.command == "status":
        _m_cli.print_status(args.state_dir, args.json)
        return 0
    if args.command == "resolve-review-block":
        result = _m_commands_reconcile.resolve_review_block(args.state_dir)
        print(json.dumps(result, ensure_ascii=True, sort_keys=True) if args.json
              else f"RESOLVED={str(result['resolved']).lower()}\nSTATUS={result['status']}")
        return 0
    if args.command == "doctor":
        result = _m_commands_doctor.doctor_report(args.state_dir)
        if args.json:
            print(json.dumps(result, ensure_ascii=False, sort_keys=True))
        else:
            print(f"BUILD_STATUS={result['status']}")
            print(f"PLUGIN_VERSION={result['current_build']['plugin_version']}")
            print(f"LAUNCHER_PATH={result['current_build']['launcher_path']}")
            print(f"TRANSITION={json.dumps(result['transition'], sort_keys=True)}")
            print(f"SPAWNED_ROLES={result['spawned_roles']}")
            print(f"SPAWNED_CHECKS={result['spawned_checks']}")
            print(f"PRODUCT_WRITES={result['product_writes']}")
        return 0 if result["status"] != "mismatch" else 2
    return None


def _dispatch_state_admin_commands(args):
    if args.command == "migrate":
        result = _m_commands_migrate.migrate_state(args.contract, args.state_dir, args.confirm_contract_sha256)
        print(json.dumps(result, ensure_ascii=True, sort_keys=True) if args.json
              else f"MIGRATED={str(result['migrated']).lower()}\nSCHEMA_VERSION={result['schema_version']}")
        return 0
    if args.command == "amend-budgets":
        result = _m_commands_budgets.amend_budgets(args.contract, args.state_dir, args.confirm_contract_sha256)
        print(json.dumps(result, ensure_ascii=True, sort_keys=True) if args.json
              else f"AMENDED=true\nIDEMPOTENT={str(result['idempotent']).lower()}\nSTATUS={result['status']}")
        return 0
    if args.command == "retry-controller-decision":
        result = _m_commands_reconcile.retry_controller_decision(args.state_dir, args.intent_id)
        print(json.dumps(result, ensure_ascii=True, sort_keys=True) if args.json
              else f"RETRIED={str(result['retried']).lower()}\nIDEMPOTENT={str(result['idempotent']).lower()}")
        return 0
    if args.command == "reconcile":
        result = _m_commands_reconcile.reconcile_intent(args.state_dir, args.intent_id, args.observation, args.decision)
        print(json.dumps(result, ensure_ascii=True, sort_keys=True) if args.json
              else f"RECONCILED={result['intent_id']}\nDECISION={result['decision']}\nIDEMPOTENT={result['idempotent']}")
        return 0
    return None


def _dispatch_validate_command(args):
    try:
        result = _m_commands_dryrun.validate_dry_run(args.contract, args.state_dir)
    except (_m_errors.DeliveryError, OSError, subprocess.CalledProcessError, subprocess.TimeoutExpired) as exc:
        if args.json:
            print(json.dumps({"valid": False, "error": str(exc)}, ensure_ascii=True, sort_keys=True))
            return exc.exit_code if isinstance(exc, _m_errors.DeliveryError) else 3
        raise
    if args.json:
        print(json.dumps(result, ensure_ascii=True, sort_keys=True))
    else:
        print(f"VALID={str(result['valid']).lower()}\nCONTRACT_SHA256={result['contract_sha256']}")
        op_info = result.get("operator_profile") or {}
        op_display = op_info.get("display") or (
            "no profile" if op_info.get("digest") == "no profile"
            else f"{op_info.get('path')} sha256={op_info.get('digest')}" if op_info else "no profile")
        print(f"OPERATOR_PROFILE={op_display}")
        if result["valid"]:
            print(f"PLANNED_CALLS={len(result['planned_calls'])}")
        else:
            print("MIGRATION_REQUIRED=true")
    return 0 if result["valid"] else 2


def _dispatch_scope_commands(args):
    if args.command in ("approve-scope", "approve-scope-expansion"):
        scope_file_arg = getattr(args, "delta_file", None) or args.scope_file
        result = _m_commands_scope.scope_action(args.state_dir, scope_file_arg, args.confirm_scope_sha256,
                              args.dry_run, expansion=(args.command == "approve-scope-expansion"),
                              request_id=getattr(args, "request_id", None),
                              confirm_request_sha256=getattr(args, "confirm_request_sha256", None))
        if args.json:
            print(json.dumps(result, ensure_ascii=False, sort_keys=True))
        else:
            print(f"SCOPE_SHA256={result['scope_sha256']}")
            if result.get("request_id"):
                print(f"REQUEST_ID={result['request_id']}")
                print(f"REQUEST_SHA256={result['request_sha256']}")
            print(f"APPLIED={str(result['applied']).lower()}")
            print(f"STATUS={result.get('phase') or 'dry-run'}")
        return 0
    if args.command == "record-coverage-notes":
        result = _m_commands_publish.record_coverage_notes(args.state_dir, args.file, args.confirm_notes_sha256, args.dry_run)
        if args.json:
            print(json.dumps(result, ensure_ascii=False, sort_keys=True))
        else:
            print(f"NOTES_SHA256={result['notes_sha256']}")
            print(f"APPLIED={str(result['applied']).lower()}")
        return 0
    if args.command == "refresh-sources":
        result = _m_commands_scope.refresh_sources_action(args.state_dir, args.confirm_refresh_sha256, args.dry_run)
        if args.json:
            print(json.dumps(result, ensure_ascii=False, sort_keys=True))
        else:
            print(f"REFRESH_SHA256={result.get('refresh_sha256')}")
            print(f"APPLIED={str(result['applied']).lower()}")
        return 0
    return None


def _dispatch_publish_and_phase0_commands(args):
    if args.command == "record-publish":
        result = _m_commands_publish.record_publish_action(args.state_dir, args.repo, args.artifact_version,
                                       args.confirm_publish_sha256, args.dry_run, apply=args.apply)
        if args.json:
            print(json.dumps(result, ensure_ascii=False, sort_keys=True))
        else:
            print(f"PUBLISH_SHA256={result.get('publish_sha256')}")
            print(f"APPLIED={str(result.get('applied')).lower()}")
        return 0
    if args.command == "return-phase0":
        result = _m_commands_phase0.return_phase0_action(args.state_dir, args.file, args.confirm_return_sha256, args.dry_run)
        if args.json:
            print(json.dumps(result, ensure_ascii=False, sort_keys=True))
        else:
            print(f"RETURN_SHA256={result.get('return_sha256')}")
            print(f"APPLIED={str(result.get('applied')).lower()}")
        return 0
    if args.command == "resolve-findings":
        result = _m_commands_phase0.resolve_findings_action(args.state_dir, args.file, args.confirm_resolution_sha256, args.dry_run,
                                                           apply=args.apply)
        if args.json:
            print(json.dumps(result, ensure_ascii=False, sort_keys=True))
        else:
            print(f"RESOLUTION_SHA256={result.get('resolution_sha256')}")
            print(f"APPLIED={str(result.get('applied')).lower()}")
        return 0
    if args.command == "answer-spec-gap":
        result = _m_commands_phase0.answer_spec_gap_action(
            args.state_dir, args.file, args.confirm_answer_sha256, args.dry_run,
            question=args.question, answer=args.answer, blocked_rows=args.blocked_rows, apply=args.apply)
        if args.json:
            print(json.dumps(result, ensure_ascii=False, sort_keys=True))
        else:
            print(f"ANSWER_SHA256={result.get('answer_sha256')}")
            print(f"APPLIED={str(result.get('applied')).lower()}")
        return 0
    return None


def main(argv=None):
    parser = _m_cli._build_argument_parser()
    args = parser.parse_args(argv)
    delivery = None
    try:
        for handler in (_m_cli._dispatch_info_commands, _m_cli._dispatch_state_admin_commands):
            code = handler(args)
            if code is not None:
                return code
        if args.command == "validate":
            return _m_cli._dispatch_validate_command(args)
        for handler in (_m_cli._dispatch_scope_commands, _m_cli._dispatch_publish_and_phase0_commands):
            code = handler(args)
            if code is not None:
                return code
        if args.command == "run":
            _m_runtime.check_runtime()
        delivery = _m_factory.make_delivery(args.contract, args.state_dir, args.confirm_contract_sha256)
        code = delivery.run()
    except _m_errors.Interrupted as exc:
        print(f"ERROR {exc}", file=sys.stderr)
        return 130
    except _m_errors.DeliveryError as exc:
        print(f"ERROR {exc}", file=sys.stderr)
        return exc.exit_code
    except (OSError, subprocess.CalledProcessError, subprocess.TimeoutExpired) as exc:
        print(f"ERROR local file or process operation failed: {exc}", file=sys.stderr)
        return 3
    print(f"STATE={delivery.state_path}")
    _m_cli.print_status(delivery.state_dir)
    return code
