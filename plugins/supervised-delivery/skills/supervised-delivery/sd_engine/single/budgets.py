"""Delivery mixin for attempt budgets and wall-clock accounting."""

import copy
import datetime
import decimal
import hashlib
import json
import os
import shlex
import sys
import threading
import time

from sd_engine.adapters import codex as _m_adapters_codex
from sd_engine.adapters import common as _m_adapters_common
from sd_engine.adapters import kimi as _m_adapters_kimi
from sd_engine.adapters import pi as _m_adapters_pi
from sd_engine.single.init import _state_lock_for
from sd_engine import contract as _m_contract
from sd_engine import errors as _m_errors
from sd_engine import files as _m_files
from sd_engine import gitrepo as _m_gitrepo
from sd_engine import process as _m_process
from sd_engine import runtime as _m_runtime
from sd_engine import secret_guard as _m_secret_guard
from sd_engine import snapshots as _m_snapshots
from sd_engine import usage as _m_usage



_PROVIDER_MAX_WAIT_SECONDS = 86400.0
_PROVIDER_CLOCK_GUARD = threading.Lock()


def detect_provider_error(cli, stdout_path, stderr_path=None, home=None, since=None, result=None, argv=None):
    if cli == "codex":
        return _m_adapters_codex.provider_error_from_logs(
            stdout_path, stderr_path, home=home, since=since, argv=argv, result=result)
    if cli == "kimi":
        return _m_adapters_kimi.kimi_provider_error_from_logs(
            stdout_path, stderr_path, home=home, since=since, argv=argv, result=result)
    if cli == "pi":
        return _m_adapters_pi.pi_provider_error_from_logs(stdout_path, stderr_path)
    return None


def _has_complete_final_answer(cli, stdout_path):
    try:
        with open(stdout_path, "rb") as stream:
            data = stream.read()
    except OSError:
        return False
    if cli == "kimi":
        try:
            _m_adapters_kimi.parse_kimi_stream(data, expect_json=False)
            return True
        except Exception:
            return False
    if cli == "pi":
        try:
            meta = _m_adapters_pi.parse_pi_bytes(data)[3]
            return bool(meta["completed"] and not meta["is_error"])
        except Exception:
            return False
    events = []
    for line in data.decode("utf-8", errors="replace").splitlines():
        if line.strip():
            try:
                ev = json.loads(line)
            except ValueError:
                continue
            if isinstance(ev, dict):
                events.append(ev)
    comp = max((i for i, e in enumerate(events) if e.get("type") == "turn.completed"), default=-1)
    if comp < 0:
        return False
    return not any(e.get("type") == "turn.failed" for e in events[comp + 1:])


def _sleep_provider_pause(seconds, abort_event=None):
    end_at = time.time() + max(0.0, seconds)
    slept = 0.0
    while slept < seconds - 1e-6:
        if abort_event is not None and abort_event.is_set():
            raise _m_errors.Interrupted("provider wait interrupted")
        chunk = min(0.5, seconds - slept)
        before = time.time()
        time.sleep(chunk)
        elapsed = max(0.0, time.time() - before)
        slept += elapsed if elapsed > 0 else chunk
        if time.time() >= end_at and elapsed <= 0:
            break
    if abort_event is not None and abort_event.is_set():
        raise _m_errors.Interrupted("provider wait interrupted")


def _provider_pause_seconds(info, retry_index, now):
    reset_at = info.get("reset_at")
    if reset_at is not None:
        delta = float(reset_at) - now
        if delta > 0:
            return max(0.5, delta)
    retry_ms = info.get("retry_after_ms")
    if retry_ms is not None and float(retry_ms) > 0:
        return max(0.5, float(retry_ms) / 1000.0)
    return min(300.0, 5.0 * (2 ** min(retry_index, 6)))


class SingleBudgetsMixin:
    def _provider_clock_pause(self):
        with _state_lock_for(self), _PROVIDER_CLOCK_GUARD:
            count = getattr(self, "_provider_clock_waiters", 0)
            if count == 0:
                self._pause_active_clock()
            self._provider_clock_waiters = count + 1

    def _provider_clock_resume(self):
        with _state_lock_for(self), _PROVIDER_CLOCK_GUARD:
            count = max(0, getattr(self, "_provider_clock_waiters", 0) - 1)
            self._provider_clock_waiters = count
            if count == 0:
                self._start_active_clock()

    def _archive_provider_attempt_logs(self, stdout_path, stderr_path, attempt_no):
        directory = os.path.dirname(stdout_path)
        for path in (stdout_path, stderr_path):
            try:
                if not os.path.isfile(path):
                    continue
                with open(path, "rb") as stream:
                    data = stream.read(8 * 1024 * 1024)
                target = os.path.join(directory, f"provider-attempt-{attempt_no}-{os.path.basename(path)}")
                _m_files.secure_write_bytes(target, data)
            except OSError:
                pass

    def _provider_terminal_stop(self, kind, cli, info, spec, result, intent, stdout_path, stderr_path,
                               extra_action=None):
        with _state_lock_for(self):
            directory = os.path.dirname(stdout_path)
            clean_result = {k: v for k, v in result.items() if k != "aux_output"}
            clean_result["exit_code"] = clean_result.get("exit_code") or 1
            clean_result.setdefault("argv", list(intent["argv"]) if intent is not None and intent.get("argv") else [])
            clean_result["stdout"] = os.path.relpath(stdout_path, self.state_dir)
            clean_result["stderr"] = os.path.relpath(stderr_path, self.state_dir)
            os.makedirs(directory, mode=0o700, exist_ok=True)
            _m_files.atomic_json(os.path.join(directory, "process.json"), clean_result)
            if intent is not None:
                intent.pop("provider_waiting", None)
                reserved_before = copy.deepcopy(intent.get("reserved") or {})
                self.complete_intent(intent, clean_result, save=False)
                intent["status"] = "reconciled"
                if intent.get("paid"):
                    intent["reserved"] = reserved_before
                    intent["usage_kept_reserved"] = True
                    intent["actual"] = {"availability": "unknown", "input_tokens": None, "output_tokens": None,
                                        "total_tokens": None, "cost_usd": None}
                intent["reconciliation"] = {"decision": "record_failure", "observed_outcome": "failed",
                                            "reason": "provider_" + kind, "recorded_at": _m_runtime.utcnow()}
                self.update_intent_index(intent)
            self.state["read_only_turn"] = None
            waits = self.state.setdefault("provider_waits", {})
            wkey = _m_files.relative_path(directory, self.state_dir)
            waits.pop(wkey, None)
            run_cmd = (f"{shlex.quote(sys.executable)} {shlex.quote(_m_runtime.LAUNCHER_PATH)} "
                       f"run {shlex.quote(self.contract_path)} --state-dir {shlex.quote(self.state_dir)}")
            reset_at = (extra_action or {}).get("reset_at", info.get("reset_at"))
            if kind == "provider_login_required":
                detail = (f"Provider {info['kind']} error ({info.get('code') or info.get('status')}) for model "
                          f"{spec.get('model')} will not be waited out automatically")
            else:
                detail = f"Provider {info['kind']} waiting for model {spec.get('model')} stopped after 24h limit"
            if reset_at is not None and kind == "provider_wait_exhausted":
                reset_iso = datetime.datetime.fromtimestamp(
                    float(reset_at), datetime.timezone.utc).isoformat()
                detail += f" or reset too far in future (reset at {reset_iso}, epoch {reset_at})"
            action = {"kind": kind, "provider_kind": info.get("kind"), "code": info.get("code"),
                      "model": spec.get("model"), "provider": spec.get("provider"), "detail": detail,
                      "resume_phase": self.state.get("phase"), "command": run_cmd, "commands": [run_cmd]}
            if reset_at is not None:
                action["reset_at"] = reset_at
            self.state.update({"status": "awaiting_owner", "pending_owner_action": action})
            self.event("provider_terminal_owner_stop", stop_kind=kind, provider_kind=info.get("kind"),
                       code=info.get("code"))
            self.save()
        raise _m_errors.ScopeOwnerStop(detail + f". After resolving it, run:\n{run_cmd}")

    @staticmethod
    def _check_provider_abort(abort_event):
        if abort_event is not None and abort_event.is_set():
            raise _m_errors.Interrupted("provider wait interrupted")

    def _clear_provider_wait(self, wkey, intent=None):
        with _state_lock_for(self):
            changed = wkey in (self.state.get("provider_waits") or {})
            (self.state.get("provider_waits") or {}).pop(wkey, None)
            if intent is not None and "provider_waiting" in intent:
                intent.pop("provider_waiting", None)
                changed = True
            if changed:
                self.save()

    def _begin_provider_wait(self, wkey, cli, spec, info, pause, waited_total, retry_index, intent,
                             stdout_path, stderr_path):
        now = time.time()
        reset_at = info.get("reset_at")
        next_iso = datetime.datetime.fromtimestamp(now + pause, datetime.timezone.utc).isoformat()
        with _state_lock_for(self):
            self.state.setdefault("provider_waits", {})[wkey] = {
                "kind": info["kind"], "code": info.get("code"), "cli": cli, "model": spec.get("model"),
                "attempt": retry_index + 1, "next_retry_index": retry_index + 1,
                "pause_seconds": round(pause, 3), "waited_seconds": round(waited_total, 3),
                "next_attempt_epoch": now + pause, "next_attempt_at": next_iso,
                "attempt_ended": True, "reset_at": reset_at, "info": info,
                "intent_id": intent.get("intent_id") if intent is not None else None,
                "stdout_path": stdout_path, "stderr_path": stderr_path,
                "resumed_sleep_done": False}
            history = self.state.setdefault("provider_wait_history", [])
            history.append({"kind": info["kind"], "code": info.get("code"), "model": spec.get("model"),
                            "pause_seconds": round(pause, 3), "at": _m_runtime.utcnow()})
            del history[:-50]
            if intent is not None:
                intent["provider_waiting"] = True
                intent.setdefault("provider_waits", []).append(
                    {"kind": info["kind"], "pause_seconds": round(pause, 3), "at": _m_runtime.utcnow()})
            self._provider_clock_pause()
            self.save()

    def _resume_provider_wait_on_reentry(self, intent, wkey):
        retry_index = 0
        waited_total = 0.0
        if intent is None or not intent.get("provider_waiting"):
            return retry_index, waited_total, False
        waits = self.state.get("provider_waits") or {}
        entry = next((w for w in waits.values()
                      if isinstance(w, dict) and w.get("intent_id") == intent.get("intent_id")), None)
        if entry is None:
            entry = waits.get(wkey)
        if entry is not None and not entry.get("resumed_sleep_done"):
            remaining = max(0.0, float(entry.get("next_attempt_epoch") or 0.0) - time.time())
            self._provider_clock_pause()
            try:
                _sleep_provider_pause(remaining, None)
            finally:
                self._provider_clock_resume()
        with _state_lock_for(self):
            key = next((k for k, w in (self.state.get("provider_waits") or {}).items()
                        if isinstance(w, dict) and w.get("intent_id") == intent.get("intent_id")), wkey)
            popped = (self.state.get("provider_waits") or {}).pop(key, None)
            intent.pop("provider_waiting", None)
            info_entry = popped or entry
            if info_entry is not None:
                waited_total = float(info_entry.get("waited_seconds") or 0.0)
                retry_index = int(info_entry.get("next_retry_index", info_entry.get("attempt", 1)))
            self.save()
        return retry_index, waited_total, True

    def _resume_saved_provider_waits(self):
        waits = self.state.get("provider_waits") or {}
        pending = [(k, w) for k, w in list(waits.items())
                   if isinstance(w, dict) and w.get("attempt_ended") and not w.get("resumed_sleep_done")]
        for wkey, entry in pending:
            intent = next((i for i in self.state.get("intents", [])
                           if i.get("intent_id") == entry.get("intent_id")), None)
            now = time.time()
            next_epoch = float(entry.get("next_attempt_epoch") or now)
            prior_waited = float(entry.get("waited_seconds") or 0.0)
            pause = float(entry.get("pause_seconds") or 0.0)
            remaining = max(0.0, next_epoch - now)
            reset_at = entry.get("reset_at")
            far_reset = reset_at is not None and float(reset_at) - now > _PROVIDER_MAX_WAIT_SECONDS
            if far_reset or prior_waited + max(pause, remaining) >= _PROVIDER_MAX_WAIT_SECONDS - 1e-6:
                info = entry.get("info") if isinstance(entry.get("info"), dict) \
                    else {"kind": entry.get("kind") or "quota", "code": entry.get("code")}
                self._provider_terminal_stop(
                    "provider_wait_exhausted", entry.get("cli") or "kimi", info,
                    {"model": entry.get("model")}, {"exit_code": 1}, intent,
                    entry.get("stdout_path") or os.path.join(self.state_dir, wkey, "stdout.log"),
                    entry.get("stderr_path") or os.path.join(self.state_dir, wkey, "stderr.log"),
                    extra_action={"reset_at": reset_at} if reset_at is not None else None)
            if intent is not None:
                intent["provider_waiting"] = True
            if remaining > 0:
                self._provider_clock_pause()
                self.save()
                try:
                    _sleep_provider_pause(remaining, None)
                finally:
                    self._provider_clock_resume()
            with _state_lock_for(self):
                entry["waited_seconds"] = round(prior_waited + max(pause, remaining), 3)
                entry["resumed_sleep_done"] = True
                entry["next_attempt_epoch"] = time.time()
                self.save()

    def _run_model_process(self, cli, spec, stdout_path, stderr_path, run_once, intent=None, abort_event=None):
        if not self.policy("provider_wait"):
            return run_once()
        home = spec.get("home") if cli != "pi" else None
        wkey = _m_files.relative_path(os.path.dirname(stdout_path), self.state_dir)
        retry_index, waited_total, _resumed = self._resume_provider_wait_on_reentry(intent, wkey)
        clock_paused = False
        try:
            while True:
                self._check_provider_abort(abort_event)
                started = time.time()
                result = run_once()
                self._check_provider_abort(abort_event)
                if result.get("exit_code") == 0 and not result.get("timed_out") \
                        and _has_complete_final_answer(cli, stdout_path):
                    self._clear_provider_wait(wkey, intent)
                    return result
                info = detect_provider_error(cli, stdout_path, stderr_path, home=home, since=started,
                                             result=result, argv=(intent or {}).get("argv"))
                if info is None:
                    self._clear_provider_wait(wkey, intent)
                    return result
                result["provider_error"] = info
                if info["kind"] == "login":
                    return self._provider_terminal_stop(
                        "provider_login_required", cli, info, spec, result, intent, stdout_path, stderr_path)
                now = time.time()
                reset_at = info.get("reset_at")
                if reset_at is not None and float(reset_at) - now > _PROVIDER_MAX_WAIT_SECONDS:
                    return self._provider_terminal_stop(
                        "provider_wait_exhausted", cli, info, spec, result, intent, stdout_path, stderr_path,
                        extra_action={"reset_at": reset_at})
                pause = _provider_pause_seconds(info, retry_index, now)
                remaining_cap = max(0.0, _PROVIDER_MAX_WAIT_SECONDS - waited_total)
                if pause > remaining_cap:
                    pause = remaining_cap
                self._begin_provider_wait(wkey, cli, spec, info, pause, waited_total, retry_index, intent,
                                          stdout_path, stderr_path)
                clock_paused = True
                self.event("provider_wait_started", provider_kind=info["kind"], pause_seconds=round(pause, 3))
                try:
                    _sleep_provider_pause(pause, abort_event)
                except BaseException:
                    self.save()
                    raise
                with _state_lock_for(self):
                    waited_total += pause
                    retry_index += 1
                self._archive_provider_attempt_logs(stdout_path, stderr_path, retry_index)
                self._provider_clock_resume()
                clock_paused = False
                self._clear_provider_wait(wkey, intent)
                if waited_total >= _PROVIDER_MAX_WAIT_SECONDS - 1e-6:
                    return self._provider_terminal_stop(
                        "provider_wait_exhausted", cli, info, spec, result, intent, stdout_path, stderr_path,
                        extra_action={"reset_at": reset_at} if reset_at is not None else None)
        finally:
            if clock_paused:
                self._provider_clock_resume()

    def _active_wall_used(self):
        state = self.state or {}
        used = float(state.get("active_elapsed_seconds") or 0.0)
        started = state.get("active_clock_resumed_at")
        if started is not None:
            used += max(0.0, time.time() - float(started))
        return used

    def _active_wall_remaining_raw(self):
        budget = (self.contract.get("budgets") or {}).get("wall_seconds", 14400)
        return budget - self._active_wall_used()

    def _start_active_clock(self):
        if self.state is not None and self.policy("active_wall_clock"):

            if self.state.get("active_clock_resumed_at") is None:
                now = time.time()
                self.state["active_clock_resumed_at"] = now
                self.state["active_clock_last_seen"] = now
            _m_runtime.WALL_DEADLINE = time.monotonic() + max(0.0, self._active_wall_remaining_raw())

    def _pause_active_clock(self):
        if self.state is not None and self.policy("active_wall_clock"):
            started = self.state.get("active_clock_resumed_at")
            if started is not None:
                self.state["active_elapsed_seconds"] = float(
                    self.state.get("active_elapsed_seconds") or 0.0) + max(0.0, time.time() - float(started))
                self.state["active_clock_resumed_at"] = None

    def remaining_seconds(self):
        if self.policy("active_wall_clock"):
            remaining = self._active_wall_remaining_raw()
            if _m_runtime.WALL_DEADLINE is not None:
                remaining = min(remaining, _m_runtime.WALL_DEADLINE - time.monotonic())
            if remaining <= 0:
                used = self._active_wall_used()
                raise _m_errors.BudgetExhausted("wall-clock budget exhausted", "wall_seconds",
                                      str(round(used, 3)), str(round(used + 1, 3)))
            return max(0.001, remaining)
        deadline = datetime.datetime.fromisoformat(self.state["wall_deadline_at"]).timestamp()
        remaining = deadline - time.time()
        if _m_runtime.WALL_DEADLINE is not None:
            remaining = min(remaining, _m_runtime.WALL_DEADLINE - time.monotonic())
        if remaining <= 0:
            raise _m_errors.DeliveryError("wall-clock budget exhausted")
        return max(0.001, remaining)

    def check_budget(self, kind):
        budgets = self.contract["budgets"]
        self.remaining_seconds()
        key = kind + "_turns" if kind in ("controller", "executor", "discovery", "architect") else "reviewer_calls"
        cap = budgets.get("architect_turns", 20) if key == "architect_turns" else budgets[key]
        used = self.state.setdefault(key, 0)
        if used >= cap:
            raise _m_errors.BudgetExhausted(f"budget exhausted: {key} ({used}/{cap})", key, str(used), str(used + 1))

    def intent_for(self, directory):
        relative = _m_files.relative_path(directory, self.state_dir) if os.path.isabs(directory) else directory
        return next((item for item in self.state.setdefault("intents", []) if item["directory"] == relative), None)

    def retry_allowed(self, directory):
        intent = self.intent_for(directory)
        return intent is not None and intent.get("status") == "reconciled" \
            and intent.get("reconciliation", {}).get("decision") == "allow_retry"

    def mark_last_read_only_protocol_rejected(self):
        intent_id = getattr(self, "_last_read_only_intent_id", None)
        intent = next((i for i in self.state.get("intents", []) if i.get("intent_id") == intent_id), None)
        if intent is not None:
            intent["protocol_rejected"] = True

    def mark_last_read_only_intent_consumed(self):
        intent_id = getattr(self, "_last_read_only_intent_id", None)
        intent = next((i for i in self.state.get("intents", []) if i.get("intent_id") == intent_id), None)
        if intent is not None:
            intent["phase_consumed"] = True

    def sync_intents(self):
        for intent in self.state.setdefault("intents", []):
            process_path = os.path.join(self.state_dir, intent["directory"], "process.json")
            if os.path.isfile(process_path) and intent["status"] not in ("reconciled", "completed", "failed", "superseded"):
                result = _m_files.load_json(process_path)
                if intent["kind"] == "controller" and "controller_identity" not in result and "usage" not in result:
                    continue
                self.complete_intent(intent, result, save=False)

    def usage_reconciled(self, intent, result):
        usage = result.get("usage")
        if not intent.get("paid"):
            return {"availability": "not_applicable", "input_tokens": None, "output_tokens": None,
                    "total_tokens": None, "cost_usd": None}
        if not isinstance(usage, dict):
            return {"availability": "unknown", "input_tokens": None, "output_tokens": None,
                    "total_tokens": None, "cost_usd": None}
        actual = {"availability": "known"}
        for key in ("input_tokens", "output_tokens", "total_tokens"):
            value = usage.get(key)
            actual[key] = value if type(value) is int and value >= 0 else None
        cached = usage.get("cached_input_tokens")
        actual["cached_input_tokens"] = cached if type(cached) is int and cached >= 0 \
            and actual["input_tokens"] is not None and cached <= actual["input_tokens"] else None
        actual["uncached_input_tokens"] = actual["input_tokens"] - actual["cached_input_tokens"] \
            if actual["input_tokens"] is not None and actual["cached_input_tokens"] is not None else None
        if actual["total_tokens"] is None and actual["input_tokens"] is not None and actual["output_tokens"] is not None:
            actual["total_tokens"] = actual["input_tokens"] + actual["output_tokens"]
        cost = usage.get("cost_usd")
        actual["cost_usd"] = None
        if isinstance(cost, (str, int, float)) and not isinstance(cost, bool):
            try:
                parsed_cost = decimal.Decimal(str(cost))
                if parsed_cost.is_finite() and parsed_cost >= 0:
                    actual["cost_usd"] = str(cost)
            except decimal.InvalidOperation:
                pass
        if any(actual[key] is None for key in ("input_tokens", "output_tokens", "total_tokens", "cost_usd")):
            actual["availability"] = "partial"
        return actual

    def complete_intent(self, intent, result, save=True):
        intent["status"] = "completed" if result.get("exit_code") == 0 else "failed"
        intent["completed_at"] = _m_runtime.utcnow()
        intent["delegation_metrics"] = copy.deepcopy(result.get("delegation_metrics"))
        intent["actual"] = self.usage_reconciled(intent, result)
        intent["reserved"] = {"estimated_tokens": 0, "estimated_cost_usd": None}
        intent["exit_code"] = result.get("exit_code")
        self.update_intent_index(intent)
        _m_usage.record_usage_profile(self.state["run_id"], intent)
        if save:
            self.save()

    def supersede_interrupted_intent(self, intent, reason):
        reserved = copy.deepcopy(intent.get("reserved") or {})
        intent["status"] = "superseded"
        intent["completed_at"] = _m_runtime.utcnow()
        if intent.get("paid"):
            intent["actual"] = {"availability": "unknown", "input_tokens": None, "output_tokens": None,
                                "total_tokens": None, "cost_usd": None}
            intent["reserved"] = reserved
        intent["superseded"] = {"reason": reason, "at": _m_runtime.utcnow()}
        self.update_intent_index(intent)
        self.event("read_only_intent_superseded", intent_id=intent["intent_id"], reason=reason)
        self.save()

    def _interrupted_executor_files(self):
        changed_files = []
        try:
            if self.state.get("workspace_root"):
                for row in (self.state.get("scope") or {}).get("repos") or []:
                    rel = row["repo"]
                    changed = _m_snapshots.changed_paths(self._review_base_snapshot(rel), self._repo_snapshot(rel))
                    changed_files.extend(f"{rel}/{path}" for path in changed)
            else:
                base = self.baseline if isinstance(self.baseline, dict) else {}
                changed_files = list(_m_snapshots.changed_paths(base, self.snapshot_for(self.repository)))
        except Exception as exc:
            return None, str(exc) or type(exc).__name__
        return sorted(changed_files), None

    def process_log_names(self, intent):
        kind = intent.get("kind")
        if kind == "controller":
            return "stdout.jsonl", "stderr.log"
        if kind in ("reviewer", "check"):
            return "stdout.log", "stderr.log"
        return "stdout.json", "stderr.log"

    def intent_process_cwd(self, intent):
        binding = intent.get("binding") or {}
        if isinstance(binding.get("cwd"), str):
            return binding["cwd"]
        if intent.get("kind") == "executor" and binding.get("lane") is not None and self.state.get("workspace_root"):
            for lane in (self.state.get("active_attempt") or {}).get("lanes") or []:
                if lane.get("index") == binding.get("lane") and lane.get("cwd"):
                    return lane["cwd"]
            return os.path.join(self.state["workspace_root"], binding.get("repo") or "")
        return self.repository

    def _write_recovery_observation(self, intent):
        stdout_name, stderr_name = self.process_log_names(intent)
        rel_dir = intent["directory"]
        directory = os.path.join(self.state_dir, rel_dir)
        process = {"exit_code": 1, "timed_out": False, "duration_seconds": 0,
                   "argv": list(intent["argv"]), "cwd": self.intent_process_cwd(intent),
                   "stdout": rel_dir + "/" + stdout_name, "stderr": rel_dir + "/" + stderr_name,
                   "stdout_sha256": _m_files.optional_sha256_file(os.path.join(directory, stdout_name)),
                   "stderr_sha256": _m_files.optional_sha256_file(os.path.join(directory, stderr_name))}
        obs = {"observed_outcome": "failed", "process": process}
        path = os.path.join(self.state_dir, f"reconcile-observation-{intent['intent_id']}.json")
        _m_files.atomic_json(path, obs)
        return path

    def _recovery_command_strings(self, targets):
        py = shlex.quote(sys.executable)
        launcher = shlex.quote(_m_runtime.LAUNCHER_PATH)
        state_q = shlex.quote(self.state_dir)
        commands = []
        obs_paths = []
        for item in targets:
            obs_path = self._write_recovery_observation(item)
            obs_paths.append(obs_path)
            commands.append(f"{py} {launcher} reconcile --state-dir {state_q} "
                            f"--intent-id {item['intent_id']} --observation {shlex.quote(obs_path)} "
                            "--decision record_failure")
        commands.append(f"{py} {launcher} run {shlex.quote(self.contract_path)} --state-dir {state_q}")
        return commands, obs_paths

    def stop_for_interrupted_executor(self, directory):
        intent = self.intent_for(directory)
        open_exec = sorted((i for i in self.state.get("intents", []) if i.get("kind") == "executor"
                            and i.get("status") in ("intended", "started", "reconciliation_required")),
                           key=lambda i: i["intent_id"])
        intent_id = intent["intent_id"] if intent is not None else (open_exec[0]["intent_id"] if open_exec else None)
        intent_ids = sorted({i["intent_id"] for i in open_exec} | ({intent_id} if intent_id is not None else set()))
        if intent is not None:
            targets = [intent] + [i for i in open_exec if i["intent_id"] != intent["intent_id"]]
        else:
            targets = open_exec
        changed_files, unknown_reason = self._interrupted_executor_files()
        commands, obs_paths = self._recovery_command_strings(targets) if targets else ([], [])
        detail = ("Executor was interrupted and is never repeated automatically because it may have changed files. "
                  "Inspect changed_files and turn logs, then run each printed reconcile command in order and the final "
                  "run command. record_failure with unknown usage keeps the budget reservation and allows one new call. "
                  "Manual alternatives remain allow_retry only with a verified not_started observation and accept_result "
                  "for a verified exit 0.")
        action = {
            "kind": "executor_interrupted", "intent_id": intent_id, "intent_ids": intent_ids,
            "changed_files": "unknown" if changed_files is None else changed_files[:200],
            "changed_files_total": None if changed_files is None else len(changed_files),
            "command": "\n".join(commands), "commands": commands, "observations": obs_paths, "detail": detail}
        if unknown_reason is not None:
            action["changed_files_reason"] = unknown_reason
            files_text = f"unknown ({unknown_reason})"
        else:
            files_text = ", ".join(changed_files[:20]) or "none"
            if len(changed_files) > 200:
                files_text += f" (total {len(changed_files)}, first {len(action['changed_files'])} listed)"
            elif len(changed_files) > 20:
                files_text += f" (total {len(changed_files)})"
        self.state["status"] = "awaiting_owner"
        self.state["pending_owner_action"] = action
        self.event("executor_interrupted_owner_stop", intent_id=intent_id,
                   changed_count=len(changed_files or []))
        self.save()
        raise _m_errors.ScopeOwnerStop(
            f"executor call interrupted (intent {intent_id}); changed files: {files_text}\n" + "\n".join(commands))

    def stop_for_interrupted_read_only(self):
        open_calls = sorted((i for i in self.state.get("intents", []) if i.get("kind") != "executor"
                             and i.get("status") in ("intended", "started", "reconciliation_required")
                             and not self.retry_allowed(i["directory"])), key=lambda i: i["intent_id"])
        intent_ids = [i["intent_id"] for i in open_calls]
        commands, obs_paths = self._recovery_command_strings(open_calls) if open_calls else ([], [])
        detail = ("Interrupted read-only automatic repeat is never repeated a second time automatically. Run each "
                  "printed reconcile command (record_failure) in order and then the run command; each reconciled role "
                  "call starts one new call. Unknown usage keeps its budget reservation and does not block admission. "
                  "Manual alternatives remain allow_retry with a verified not_started observation and accept_result "
                  "with a verified exit 0.")
        self.state["status"] = "awaiting_owner"
        self.state["pending_owner_action"] = {
            "kind": "read_only_interrupted",
            "intent_id": open_calls[0]["intent_id"] if open_calls else None,
            "intent_ids": intent_ids, "command": "\n".join(commands), "commands": commands,
            "observations": obs_paths, "detail": detail}
        self.event("read_only_interrupted_owner_stop", intent_ids=intent_ids)
        self.save()
        raise _m_errors.ScopeOwnerStop(
            f"read-only automatic repeat interrupted; {len(open_calls)} open call(s); owner reconciliation required\n"
            + "\n".join(commands))

    def usage_total(self, key):
        total = decimal.Decimal(0)
        unknown = False
        for intent in self.state.setdefault("intents", []):
            if not intent.get("paid"):
                continue
            reserved = intent.get("reserved", {})
            actual = intent.get("actual", {})
            kept_unknown_reservation = (
                (intent["status"] == "reconciled"
                 and (intent.get("reconciliation") or {}).get("decision") == "allow_retry"
                 and actual.get("availability") == "unknown")
                or intent["status"] == "superseded" or bool(intent.get("usage_kept_reserved")))
            if intent["status"] in ("intended", "started", "reconciliation_required") or kept_unknown_reservation:
                value = reserved.get("estimated_tokens" if key != "cost_usd" else "estimated_cost_usd")
            else:
                value = actual.get(key)
            if value is None:
                if intent["status"] not in ("intended", "started", "reconciliation_required") \
                        and intent["status"] != "superseded" and not intent.get("usage_kept_reserved") \
                        and intent.get("actual", {}).get("availability") != "not_applicable":
                    unknown = True
                continue
            total += decimal.Decimal(value)
        return total, unknown

    def intent_index_path(self):
        return os.path.splitext(self.shared_lock_path(create=False))[0] + "-intents.json"

    def update_intent_index(self, intent):
        path = self.intent_index_path()
        index = _m_files.load_json(path) if os.path.isfile(path) else {"intents": []}
        action = intent.get("action")
        if action is None and intent["kind"] == "check":
            action = _m_runtime.canonical_action(intent["kind"], intent["name"], intent["argv"])
        action_sha256 = hashlib.sha256(action.encode("utf-8")).hexdigest() if action is not None else None
        record = {"repository": self.source_repository, "action": action, "action_sha256": action_sha256,
                  "state_dir": self.state_dir,
                  "run_id": self.state["run_id"], "intent_id": intent["intent_id"], "kind": intent["kind"],
                  "name": intent["name"], "status": intent["status"],
                  "decision": intent.get("reconciliation", {}).get("decision"), "updated_at": _m_runtime.utcnow()}
        entries = [item for item in index.get("intents", [])
                   if not (item.get("state_dir") == self.state_dir and item.get("intent_id") == intent["intent_id"])]
        entries.append(record)
        _m_files.atomic_json(path, {"intents": entries})

    def guard_cross_run_intent(self, kind, name, argv, spec=None):
        path = self.intent_index_path()
        if not os.path.isfile(path):
            return
        index = _m_files.load_json(path)
        action = _m_contract.canonical_check_action({"id": name, "command": argv, "env": (spec or {}).get("env")}) if kind == "check" \
            else _m_adapters_common.role_action(kind, name, spec) if spec is not None else None
        action_sha256 = hashlib.sha256(action.encode("utf-8")).hexdigest() if action is not None else None

        def matches(item):
            if item.get("state_dir") == self.state_dir:
                return False
            if item.get("kind") != kind or item.get("name") != name:
                return False
            if item.get("action") is not None:
                return item["action"] == action
            if kind == "check":
                return item.get("action_sha256") == action_sha256
            return True

        conflict = next((item for item in index.get("intents", [])
                         if matches(item)
                         and (item.get("status") in ("intended", "started", "reconciliation_required")
                              or item.get("status") == "reconciled"
                              and item.get("decision") == "keep_stopped")), None)
        if conflict:
            raise _m_errors.DeliveryError(f"equivalent external action is unresolved in {conflict['state_dir']} "
                                f"at intent {conflict['intent_id']}; reconcile it before a new run")

    def effective_checks(self):
        return copy.deepcopy((self.contract.get("definition_of_done") or {}).get("checks") or [])

    def compute_test_line_counts(self):
        counts = {}
        is_ws = isinstance(self, _m_runtime.late.WorkspaceDelivery)
        if is_ws:
            repos = [(r["repo"], os.path.realpath(os.path.join(self.workspace_root, r["repo"])),
                      self._review_base_snapshot(r["repo"]))
                     for r in (self.state.get("scope") or {}).get("repos") or []]
        else:
            rel_key = os.path.basename(os.path.realpath(self.repository)) or "repository"
            repos = [(rel_key, self.repository, self.baseline or {})]
        for rel_key, repo_abs, base_snap in repos:
            cur_snap = self._repo_snapshot(rel_key) if is_ws else self.snapshot_for(repo_abs)
            prod_lines = 0
            test_lines = 0
            for path in _m_snapshots.changed_paths(base_snap, cur_snap):
                rec = cur_snap.get(path) or {}
                if rec.get("type") != "file" or _m_usage.is_fixture_path(path) or _m_usage.is_generated_file_path(path):
                    continue
                full = os.path.join(repo_abs, path)
                try:
                    with open(full, "rb") as fh:
                        cur_bytes = fh.read()
                except OSError:
                    continue
                if b"DO NOT EDIT" in cur_bytes[:2048]:
                    continue
                base_bytes = b""
                if path in base_snap:
                    try:
                        if is_ws:
                            base_bytes = self._review_base_bytes_for(rel_key, path) or b""
                        else:
                            proc = _m_process.local_process(["git", "-C", repo_abs, "show", f"HEAD:{path}"], check=False)
                            base_bytes = proc.stdout if proc.returncode == 0 else b""
                    except (OSError, _m_errors.DeliveryError):
                        base_bytes = b""
                n = _m_usage._added_text_lines(base_bytes, cur_bytes)
                if _m_usage.is_test_file_path(path):
                    test_lines += n
                else:
                    prod_lines += n
            counts[rel_key] = {"product_lines": prod_lines, "test_lines": test_lines}
        return counts

    def _maybe_start_test_ratio_prompt(self, checkpoint):
        if self.state.get("test_ratio_prompt_done"):
            return "skip"
        counts = self.compute_test_line_counts()
        self.state["test_line_counts"] = counts
        triggered = sorted(rel for rel, c in counts.items()
                           if c["test_lines"] > 150 and c["test_lines"] > 1.5 * c["product_lines"])
        self.state["test_ratio_prompt_done"] = True
        if not triggered:
            self.save()
            return "skip"
        lines = [
            "TEST CONSOLIDATION REQUEST (this is NOT a rejection and NOT a correction round; your session continues).",
            "The launcher counted added lines (excluding generated files and data fixtures): added test lines exceed "
            "both 150 and 1.5x added product lines in these repositories:",
        ]
        for rel in triggered:
            c = counts[rel]
            lines.append(f"- {rel}: added product lines={c['product_lines']}, added test lines={c['test_lines']}")
        lines.append("Either merge/remove redundant tests in this same session (keep every matrix row covered via "
                     "shared parameterized tests with confirmed examples as cases) OR reply naming the one distinct "
                     "rule/boundary/reproduced defect that each large test protects. Do not change product behavior "
                     "or delete tests that cover an uncovered matrix row.")
        prev_active = self.state.get("active_attempt") or {}
        prev_num = prev_active.get("number")
        attempts = checkpoint.setdefault("attempts", [])
        if prev_num and (not attempts or attempts[-1].get("number") != prev_num):
            attempts.append({"number": prev_num, "decision": "accepted",
                             "evidence": prev_active.get("evidence") or self.state.get("current_evidence"),
                             "evidence_sha256": prev_active.get("evidence_sha256"),
                             "tree_sha256": prev_active.get("evidence_tree_sha256"),
                             "decision_source": "test_ratio_pre_prompt", "review_summary": []})
        self.state["pending_correction"] = "\n".join(lines)
        self.state["pending_findings_structured"] = []
        self.state.pop("last_rejected_tree_sha256", None)
        self.state.pop("pending_dispute_context", None)
        self.state["active_attempt"] = None
        self.state["status"] = "running"
        self.state["phase"] = "executor"
        if isinstance(self, _m_runtime.late.WorkspaceDelivery):
            self.state["pending_completion"] = False
            self.state["correction_repos"] = sorted(triggered)
            checkpoint["run_mode"] = "targeted"
            clean_map = self.state.get("repo_clean_executor_tree") or {}
            for rel in self.state["correction_repos"]:
                clean_map.pop(rel, None)
        self.event("test_ratio_prompt_started", repos=triggered)
        self.save()
        return "started"

    def admit_call(self, kind, name, directory, argv, binding, external=True, protocol_retry=False,
                   automatic_repeat_of=None):
        self.sync_intents()
        unresolved = [item for item in self.state["intents"] if item.get("paid")
                      and item["status"] in ("intended", "started", "reconciliation_required")]
        self.remaining_seconds()
        spec = None
        if kind in ("controller", "executor", "discovery", "architect"):
            self.check_budget(kind)
        elif kind == "reviewer":
            reviewer = next(item for item in self.contract["reviewers"] if item["id"] == name)
            if protocol_retry:
                self.remaining_seconds()
            else:
                self.check_budget("reviewer")
                if self.state["reviewer_usage"].get(name, 0) >= reviewer["max_calls"]:
                    raise _m_errors.BudgetExhausted(f"reviewer budget exhausted: {name}", "reviewer_calls",
                                          str(self.state["reviewer_usage"][name]),
                                          str(self.state["reviewer_usage"][name] + 1))
        elif kind == "check":
            if self.state["check_invocations"] >= self.contract["budgets"]["check_invocations"]:
                raise _m_errors.BudgetExhausted("budget exhausted: check_invocations", "check_invocations",
                                      str(self.state["check_invocations"]), str(self.state["check_invocations"] + 1))
            check = next(item for item in self.effective_checks() if item["id"] == name)
            if self.state["check_usage"].get(name, 0) >= check.get("max_calls", 1000):
                raise _m_errors.BudgetExhausted(f"check budget exhausted: {name}", "check_invocations",
                                      str(self.state["check_usage"][name]), str(self.state["check_usage"][name] + 1))
            spec = check
        if kind not in ("controller", "executor", "discovery", "architect", "reviewer", "check"):
            raise _m_errors.DeliveryError(f"unsupported durable intent kind: {kind}")
        if kind in ("controller", "executor", "discovery", "architect"):
            spec = self.contract[kind]
        elif kind == "reviewer":
            spec = next(item for item in self.contract["reviewers"] if item["id"] == name)
        paid = external and (kind != "check" or "estimated_tokens" in spec or "estimated_cost_usd" in spec)
        if paid:
            unknown_usage = next((item for item in self.state["intents"] if item.get("paid")
                                  and item["status"] not in ("intended", "started", "reconciliation_required", "superseded")
                                  and not item.get("usage_kept_reserved")
                                  and item.get("actual", {}).get("availability") == "unknown"
                                  and (item.get("reconciliation") or {}).get("decision") != "allow_retry"), None)
            has_token_caps = any(key in self.contract["budgets"] for key in
                                 ("max_total_tokens", "max_input_tokens", "max_output_tokens", "max_cost_usd"))
            if unknown_usage is not None and (has_token_caps or unknown_usage.get("kind") == "check"):
                raise _m_errors.DeliveryError(f"actual usage is unreconciled for paid intent {unknown_usage['intent_id']}; "
                                    "no further paid call is admitted")
        self.guard_cross_run_intent(kind, name, argv, spec)
        effective_unresolved = [item for item in unresolved if not item.get("provider_waiting")]
        if kind == "executor" and isinstance(binding, dict) and binding.get("lane") is not None:
            effective_unresolved = [item for item in unresolved if not (
                item.get("kind") == "executor" and isinstance(item.get("binding"), dict)
                and item["binding"].get("lane") is not None
                and item["binding"].get("checkpoint") == binding.get("checkpoint")
                and item["binding"].get("attempt") == binding.get("attempt"))]
        if kind == "discovery" and isinstance(binding, dict) and binding.get("lane") is not None \
                and binding.get("wave") is not None:
            effective_unresolved = [item for item in effective_unresolved if not (
                item.get("kind") == "discovery" and isinstance(item.get("binding"), dict)
                and item["binding"].get("lane") is not None
                and item["binding"].get("wave") == binding.get("wave"))]
        if effective_unresolved and external:
            raise _m_errors.DeliveryError(f"owner reconciliation is required for unresolved external intent "
                                f"{effective_unresolved[0]['intent_id']}; no new external call will be made")
        estimated = spec.get("estimated_tokens", 0) if spec else 0
        budgets = self.contract["budgets"]
        for budget_key, usage_key in (("max_total_tokens", "total_tokens"), ("max_input_tokens", "input_tokens"),
                                      ("max_output_tokens", "output_tokens")):
            if budget_key not in budgets or not paid:
                continue
            used, unknown = self.usage_total(usage_key)
            if unknown:
                raise _m_errors.DeliveryError(f"actual usage is unreconciled with {budget_key}; no further paid call is admitted")
            if used + decimal.Decimal(estimated) > decimal.Decimal(budgets[budget_key]):
                raise _m_errors.BudgetExhausted(f"budget exhausted before paid call: {budget_key}", budget_key,
                                      str(used), str(used + decimal.Decimal(estimated)))
        if "max_cost_usd" in budgets and paid:
            used, unknown = self.usage_total("cost_usd")
            estimate = spec.get("estimated_cost_usd") if spec else None
            if unknown or estimate is None:
                raise _m_errors.DeliveryError("actual or estimated cost is unknown; no further paid call is admitted")
            if used + decimal.Decimal(estimate) > decimal.Decimal(budgets["max_cost_usd"]):
                raise _m_errors.BudgetExhausted("budget exhausted before paid call: max_cost_usd", "max_cost_usd",
                                      str(used), str(used + decimal.Decimal(estimate)))
        intent = {"intent_id": self.state["next_intent_id"], "kind": kind, "name": name,
                  "directory": _m_files.relative_path(directory, self.state_dir), "argv": argv, "binding": binding,
                  "action": _m_adapters_common.role_action(kind, name, spec) if kind != "check" else _m_contract.canonical_check_action({**spec, "command": argv}),
                  "external": external, "paid": paid, "status": "intended", "created_at": _m_runtime.utcnow(),
                  "estimated": {"estimated_tokens": estimated,
                                "estimated_cost_usd": spec.get("estimated_cost_usd") if spec else None},
                  "reserved": {"estimated_tokens": estimated if paid else 0,
                               "estimated_cost_usd": spec.get("estimated_cost_usd") if spec and paid else None},
                  "actual": {"availability": "pending", "input_tokens": None, "output_tokens": None,
                             "total_tokens": None, "cost_usd": None}}
        if protocol_retry:
            intent["protocol_retry"] = True
        if automatic_repeat_of is not None:
            intent["automatic_repeat"] = {"of_intent_id": automatic_repeat_of, "at": _m_runtime.utcnow()}
        self.state["next_intent_id"] += 1
        self.state["intents"].append(intent)
        if kind in ("controller", "executor", "discovery", "architect"):
            self.state[kind + "_turns"] = self.state.get(kind + "_turns", 0) + 1
        elif kind == "reviewer":
            self.state["reviewer_calls"] += 1
            self.state["reviewer_usage"][name] += 1
        elif kind == "check":
            self.state["check_invocations"] += 1
            self.state["check_usage"][name] = self.state["check_usage"].get(name, 0) + 1
        self.save()
        self.update_intent_index(intent)
        return intent

    def guard_git(self):
        saved = _m_files.load_json(os.path.join(self.state_dir, "preflight.json"))
        expected = {key: saved[key] for key in _m_gitrepo.GIT_STATE_KEYS}
        current = _m_gitrepo.git_state(self.repository)
        if current != expected:
            raise _m_errors.DeliveryError(f"Git state changed during the run: expected {expected}, got {current}")

    def protected_state_hashes(self):
        paths = ["contract.json", "preflight.json", "baseline.json", "applied.json",
                 "original-secrets.json", "workspace-secrets.json"]
        if self.state.get("current_evidence"):
            paths.append(self.state["current_evidence"])
        return {path: _m_files.optional_sha256_file(os.path.join(self.state_dir, path)) for path in paths}

    def _snapshot_exclusions(self):
        cached = getattr(self, "_exclusions_cache", None)
        if cached is not None:
            return cached
        state_dir = getattr(self, "state_dir", None)
        if not state_dir:
            return {"skip_dirs": [], "skip_files": []}
        preflight_path = os.path.join(state_dir, "preflight.json")
        if not os.path.isfile(preflight_path):
            return {"skip_dirs": [], "skip_files": []}
        saved = _m_files.load_json(preflight_path)
        raw = saved.get("snapshot_exclusions") if isinstance(saved, dict) else None
        if isinstance(raw, dict):
            exclusions = {"skip_dirs": list(raw.get("skip_dirs") or []),
                          "skip_files": list(raw.get("skip_files") or [])}
        else:
            exclusions = {"skip_dirs": [], "skip_files": []}
        self._exclusions_cache = exclusions
        return exclusions

    def snapshot_for(self, root):
        exclusions = self._snapshot_exclusions()
        snap = _m_snapshots.snapshot_tree(root, exclusions["skip_dirs"], exclusions["skip_files"])
        state_dir = getattr(self, "state_dir", None)
        if not state_dir or not os.path.isdir(os.path.join(root, ".git")):
            return snap
        patterns = (getattr(self, "contract", None) or {}).get("allowed_writes", [])
        tracked = getattr(self, "_tracked_paths_cache", None)
        if tracked is None:
            tracked = {p for p in _m_gitrepo.git_output(root, ["ls-files", "-z"]).split("\0") if p}
            self._tracked_paths_cache = tracked
        baseline_paths = getattr(self, "_baseline_paths_cache", None)
        if baseline_paths is None:
            baseline_path = os.path.join(self.state_dir, "baseline.json")
            baseline_paths = set(_m_files.load_json(baseline_path)) if os.path.isfile(baseline_path) else set()
            self._baseline_paths_cache = baseline_paths
        ignore_cache = getattr(self, "_ignore_decisions_cache", None)
        if ignore_cache is None:
            ignore_cache = self._ignore_decisions_cache = {}
        candidates = [p for p in snap
                      if p != "." and p not in tracked and p not in baseline_paths
                      and not _m_secret_guard.secret_file_path(p) and not _m_snapshots.allowed(p, patterns)
                      and p not in ignore_cache]
        for chunk_start in range(0, len(candidates), 2000):
            ignored = _m_gitrepo.git_ignored_paths(root, candidates[chunk_start:chunk_start + 2000])
            for candidate in candidates[chunk_start:chunk_start + 2000]:
                ignore_cache[candidate] = candidate in ignored
        return {p: record for p, record in snap.items() if not ignore_cache.get(p, False)}

    def guard_secret_file(self, label, actor):
        root = self.source_repository if label == "original" else self.repository
        ledger_path = os.path.join(self.state_dir, label + "-secrets.json")
        expected_hash = self.state.get("secret_ledger_sha256", {}).get(label)
        if not isinstance(expected_hash, str) or _m_files.optional_sha256_file(ledger_path) != expected_hash:
            raise _m_errors.DeliveryError(f"{actor} changed or removed the {label} secret metadata ledger; "
                                "its result is not accepted")
        expected = _m_files.load_json(ledger_path)
        if _m_snapshots.secret_metadata(root, skip_dirs=self._snapshot_exclusions()["skip_dirs"]) != expected:
            raise _m_errors.DeliveryError(f"{actor} changed {label} secret-file metadata; its result is not accepted")

    def guard_secret_files(self, actor):
        for label in ("original", "workspace"):
            self.guard_secret_file(label, actor)

    def guard_unchanged(self, before, actor):
        self.guard_git()
        self.guard_secret_files(actor)
        current = self.snapshot_for(self.repository)
        changes = _m_snapshots.changed_paths(before, current)
        if changes:
            raise _m_errors.DeliveryError(f"{actor} changed the repository despite its read-only role: " + ", ".join(changes))
        turn = self.state.get("read_only_turn") or {}
        if turn.get("protected_state") and self.protected_state_hashes() != turn["protected_state"]:
            raise _m_errors.DeliveryError(f"{actor} changed protected state evidence; its result is not accepted")
        expected_original = _m_files.load_json(os.path.join(self.state_dir, "applied.json"))
        if self.snapshot_for(self.source_repository) != expected_original:
            raise _m_errors.DeliveryError(f"{actor} changed the original repository; its result is not accepted")
        return current

    def begin_read_only(self, actor, before):
        self.state["read_only_turn"] = {
            "actor": actor,
            "tree_sha256": hashlib.sha256(_m_runtime.json_text(before).encode("utf-8")).hexdigest(),
            "protected_state": self.protected_state_hashes(),
        }
        self.save()

    def end_read_only(self):
        self.state["read_only_turn"] = None
        self.save()

    def verify_interrupted_read_only(self, end_turn=True):
        if self.state["read_only_turn"] is None:
            return
        current = self.snapshot_for(self.repository)
        current_hash = hashlib.sha256(_m_runtime.json_text(current).encode("utf-8")).hexdigest()
        actor = self.state["read_only_turn"]["actor"]
        if current_hash != self.state["read_only_turn"]["tree_sha256"]:
            raise _m_errors.DeliveryError(f"{actor} changed the workspace before interruption; refusing to use that evidence")
        self.guard_unchanged(current, actor)
        if end_turn:
            self.end_read_only()
