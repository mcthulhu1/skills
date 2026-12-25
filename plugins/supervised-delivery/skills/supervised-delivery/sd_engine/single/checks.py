"""Delivery mixin for running and validating verification checks."""

import copy
import hashlib
import os

from sd_engine import errors as _m_errors
from sd_engine import files as _m_files
from sd_engine import process as _m_process
from sd_engine import runtime as _m_runtime
from sd_engine import snapshots as _m_snapshots
from sd_engine import usage as _m_usage
from sd_engine import publication_boundary as sd_publication_boundary



class SingleChecksMixin:
    def invalidate_active_evidence(self):
        active = self.state["active_attempt"]
        self.state["pending_controller_decision"] = None
        active["evidence_revision"] += 1
        active["checks"] = []
        active["artifacts"] = []
        active["reviews"] = []
        active["evidence"] = None
        active["evidence_sha256"] = None
        active["evidence_tree_sha256"] = None

    def validate_saved_check(self, check_id, result, directory=None):
        if not isinstance(result, dict) or result.get("id") != check_id \
                or not isinstance(result.get("exit_code"), int) \
                or not isinstance(result.get("stdout_sha256"), str) \
                or not isinstance(result.get("stderr_sha256"), str):
            raise _m_errors.DeliveryError(f"saved external check {check_id} result is invalid; "
                                "owner reconciliation is required; refusing to repeat it")
        if directory is None:
            if not isinstance(result.get("stdout"), str):
                raise _m_errors.DeliveryError(f"saved external check {check_id} result is invalid; "
                                "owner reconciliation is required; refusing to repeat it")
            directory = os.path.join(self.state_dir, os.path.dirname(result["stdout"]))
        _m_files.ensure_inside(directory, self.state_dir, "saved external check")
        expected_stdout = _m_files.relative_path(os.path.join(directory, "stdout.log"), self.state_dir)
        expected_stderr = _m_files.relative_path(os.path.join(directory, "stderr.log"), self.state_dir)
        if result.get("stdout") != expected_stdout or result.get("stderr") != expected_stderr \
                or _m_files.optional_sha256_file(os.path.join(directory, "stdout.log")) != result["stdout_sha256"] \
                or _m_files.optional_sha256_file(os.path.join(directory, "stderr.log")) != result["stderr_sha256"]:
            raise _m_errors.DeliveryError(f"saved external check {check_id} logs are missing or changed; refusing to repeat it")
        process_path = os.path.join(directory, "process.json")
        if not os.path.isfile(process_path) or _m_files.load_json(process_path) != result:
            raise _m_errors.DeliveryError(f"saved external check {check_id} process record is missing or changed; refusing to repeat it")

    def checks_turn(self, checkpoint):
        _m_snapshots.enforce_allowed(self.repository, self.baseline, self.contract["allowed_writes"], snapshot=self.snapshot_for)
        self.guard_git()
        active = self.state["active_attempt"]
        attempt_dir = os.path.join(self.state_dir, active["directory"])
        external_ids = {check["id"] for check in self.effective_checks()
                        if check.get("external_call", True)}
        history = self.state.setdefault("check_history", [])
        for saved in history:
            if saved.get("id") in external_ids:
                self.validate_saved_check(saved["id"], saved)
        intents = self.state.setdefault("external_check_intents", [])
        history_changed = False
        for intent in intents:
            if intent.get("id") not in external_ids or self.retry_allowed(intent["directory"]):
                continue
            directory = os.path.join(self.state_dir, intent["directory"])
            _m_files.ensure_inside(directory, self.state_dir, "external check intent")
            expected_stdout = _m_files.relative_path(os.path.join(directory, "stdout.log"), self.state_dir)
            saved = next((item for item in history if item.get("stdout") == expected_stdout), None)
            if saved is not None:
                if any(saved.get(key) != intent[key] for key in ("id", "argv", "cwd", "round", "before_tree_sha256")):
                    raise _m_errors.DeliveryError(f"saved external check {intent['id']} does not match its pre-start intent")
                continue
            process_path = os.path.join(directory, "process.json")
            if not os.path.isfile(process_path):
                raise _m_errors.DeliveryError(f"external check {intent['id']} has no saved result for its pre-start intent; "
                                    "owner reconciliation is required; refusing to repeat it")
            result = _m_files.load_json(process_path)
            self.validate_saved_check(intent["id"], result, directory)
            if any(result.get(key) != intent[key] for key in ("id", "argv", "cwd", "round", "before_tree_sha256")):
                raise _m_errors.DeliveryError(f"saved external check {intent['id']} does not match its pre-start intent")
            history.append(copy.deepcopy(result))
            history_changed = True
        checks_directory = os.path.join(attempt_dir, "checks")
        if os.path.isdir(checks_directory):
            with os.scandir(checks_directory) as entries:
                for entry in entries:
                    check_id = entry.name.rsplit("-turn-", 1)[0]
                    if check_id in external_ids and entry.is_dir(follow_symlinks=False) \
                            and not self.retry_allowed(entry.path) and os.path.isfile(os.path.join(entry.path, "started")):
                        process_path = os.path.join(entry.path, "process.json")
                        if not os.path.isfile(process_path):
                            raise _m_errors.DeliveryError(f"external check {check_id} was interrupted without a saved result; "
                                                "owner reconciliation is required; refusing to repeat it")
                        result = _m_files.load_json(process_path)
                        self.validate_saved_check(check_id, result, entry.path)
                        if not any(saved.get("stdout") == result.get("stdout") for saved in history):
                            history.append(copy.deepcopy(result))
                            history_changed = True
        if history_changed:
            self.save()
        if active["checks"]:
            current_hash = hashlib.sha256(_m_runtime.json_text(self.snapshot_for(self.repository)).encode("utf-8")).hexdigest()
            if current_hash != active["checks"][-1]["tree_sha256"]:
                active["check_rounds"] += 1
                if active["check_rounds"] > 2:
                    raise _m_errors.DeliveryError("definition-of-done checks did not converge on one tree after two rounds")
                self.invalidate_active_evidence()
                active = self.state["active_attempt"]
                self.event("check_evidence_invalidated", checkpoint=checkpoint["number"])
                self.save()
        completed = {result["id"] for result in active["checks"]}
        selected = {check["id"]: check for check in self.effective_checks()}
        for check_id in checkpoint["checks"]:
            if check_id in completed:
                continue
            check = selected[check_id]
            cwd = os.path.realpath(os.path.join(self.repository, check.get("cwd", ".")))
            _m_files.ensure_inside(cwd, self.repository, "check cwd")
            if self.state["check_invocations"]:
                previous_directory = os.path.join(attempt_dir, "checks",
                                                  f"{check_id}-turn-{self.state['check_invocations']:04d}")
                previous = os.path.join(previous_directory, "process.json")
                if not os.path.isfile(previous) and check.get("external_call", True) \
                        and not self.retry_allowed(previous_directory) \
                        and os.path.isfile(os.path.join(previous_directory, "started")):
                    raise _m_errors.DeliveryError(f"external check {check_id} was interrupted without a saved result; "
                                        "owner reconciliation is required; refusing to repeat it")
                if os.path.isfile(previous):
                    result = _m_files.load_json(previous)
                    current_hash = hashlib.sha256(_m_runtime.json_text(self.snapshot_for(self.repository)).encode("utf-8")).hexdigest()
                    if result.get("id") == check_id and result.get("argv") == check["command"] \
                            and result.get("cwd") == cwd and result.get("tree_sha256") == current_hash \
                            and result.get("round") == active["check_rounds"] \
                            and isinstance(result.get("before_tree_sha256"), str) \
                            and isinstance(result.get("stdout_sha256"), str) \
                            and isinstance(result.get("stderr_sha256"), str) \
                            and isinstance(result.get("exit_code"), int):
                        active["checks"].append(result)
                        self.save()
                        continue
            invocation = self.state["check_invocations"] + 1
            directory = os.path.join(attempt_dir, "checks", f"{check_id}-turn-{invocation:04d}")
            os.makedirs(directory, mode=0o700, exist_ok=True)
            check_before_hash = hashlib.sha256(_m_runtime.json_text(self.snapshot_for(self.repository)).encode("utf-8")).hexdigest()
            binding = {"round": active["check_rounds"], "before_tree_sha256": check_before_hash, "cwd": cwd}
            intent = self.admit_call("check", check_id, directory, check["command"], binding,
                                     external=check.get("external_call", True))
            if check.get("external_call", True):
                intents.append({"id": check_id, "intent_id": intent["intent_id"],
                                "directory": _m_files.relative_path(directory, self.state_dir),
                                "argv": check["command"], "cwd": cwd, "round": active["check_rounds"],
                                "before_tree_sha256": check_before_hash})
            self.save()

            def mark_started():
                intent["status"] = "started"
                self.save()

            check_home = os.path.join(self.state_dir, "check-home")
            os.makedirs(check_home, mode=0o700, exist_ok=True)
            result = _m_process.run_process(check["command"], cwd, os.path.join(directory, "stdout.log"),
                                 os.path.join(directory, "stderr.log"),
                                 min(check.get("timeout_seconds", 300), self.remaining_seconds()),
                                 lock_fd=self.repository_lock.stream.fileno(), on_start=mark_started,
                                 start_marker=os.path.join(directory, "started"), home=check_home,
                                 extra_env=check.get("env"))
            _m_snapshots.enforce_allowed(self.repository, self.baseline, self.contract["allowed_writes"], snapshot=self.snapshot_for)
            self.guard_git()
            self.guard_secret_files(f"check {check_id}")
            result.update({"id": check_id, "argv": check["command"], "cwd": cwd, "round": active["check_rounds"],
                           "stdout": _m_files.relative_path(directory, self.state_dir) + "/stdout.log",
                           "stderr": _m_files.relative_path(directory, self.state_dir) + "/stderr.log",
                           "before_tree_sha256": check_before_hash,
                           "tree_sha256": hashlib.sha256(_m_runtime.json_text(self.snapshot_for(self.repository)).encode("utf-8")).hexdigest()})
            if check.get("env"):
                result["env"] = copy.deepcopy(check["env"])
            result["stdout_sha256"] = _m_files.sha256_file(os.path.join(directory, "stdout.log"))
            result["stderr_sha256"] = _m_files.sha256_file(os.path.join(directory, "stderr.log"))
            if intent["paid"]:
                result["usage"] = _m_usage.external_check_usage(os.path.join(directory, "stdout.log"))
            _m_files.atomic_json(os.path.join(directory, "process.json"), result)
            self.complete_intent(intent, result, save=False)
            active["checks"].append(result)
            if check.get("external_call", True):
                history.append(copy.deepcopy(result))
            self.save()
        artifacts = []
        for path in checkpoint["artifacts"]:
            absolute = os.path.realpath(os.path.join(self.repository, path))
            _m_files.ensure_inside(absolute, self.repository, "artifact")
            item = {"path": path, "exists": os.path.isfile(absolute)}
            if item["exists"]:
                item["sha256"] = _m_files.sha256_file(absolute)
            artifacts.append(item)
        active["artifacts"] = artifacts
        final_hash = hashlib.sha256(_m_runtime.json_text(self.snapshot_for(self.repository)).encode("utf-8")).hexdigest()
        if any(result["before_tree_sha256"] != final_hash or result["tree_sha256"] != final_hash
               for result in active["checks"]):
            active["check_rounds"] += 1
            if active["check_rounds"] > 2:
                raise _m_errors.DeliveryError("definition-of-done checks changed the tree and did not converge after two rounds")
            self.invalidate_active_evidence()
            self.event("mixed_check_trees_invalidated", checkpoint=checkpoint["number"])
            self.save()
            return
        active["evidence_tree_sha256"] = final_hash
        if self.write_evidence(checkpoint) is None:
            return
        if self.base_ok(active):
            self.state["phase"] = "review"
            self.save()
            return
        evidence = self.state.get("current_evidence_document") \
            or _m_files.load_json(os.path.join(self.state_dir, self.state["current_evidence"]))
        correction = self.build_deterministic_correction(active, evidence)
        self.record_product_rejection(checkpoint, active["evidence_sha256"], correction, "deterministic_checks")

    def _process_trace_forbidden_values(self):
        values = {self.state.get("run_id"), self.state_dir,
                  os.path.realpath(self.state_dir), sd_publication_boundary.SKILL_NAME_MARKER}
        return sorted(v for v in values if isinstance(v, str) and v)

    def _process_trace_violations(self):
        line_items = []
        try:
            if getattr(self, "workspace_root", None):
                rb_baseline = self._review_base_combined_snapshot()
                current = self.snapshot_for()
                scope_paths = sorted((r["repo"] for r in ((self.state.get("scope") or {}).get("repos") or [])),
                                     key=len, reverse=True)
                for path in _m_snapshots.changed_paths(rb_baseline, current):
                    abs_path = os.path.join(self.workspace_root, path)
                    if not os.path.isfile(abs_path) or os.path.islink(abs_path):
                        continue
                    matched_repo = next((rp for rp in scope_paths if path.startswith(rp + "/")), None)
                    if matched_repo:
                        repo_rel, inner_rel = matched_repo, path[len(matched_repo) + 1:]
                    else:
                        repo_rel, inner_rel = path.split("/", 1) if "/" in path else ("", path)
                    base_bytes = self._review_base_bytes_for(repo_rel, inner_rel)
                    with open(abs_path, "rb") as stream:
                        raw = stream.read(2 * 1024 * 1024 + 1)
                    if len(raw) > 2 * 1024 * 1024:
                        continue
                    before_text = sd_publication_boundary.decode_text_bytes(base_bytes or b"")
                    after_text = sd_publication_boundary.decode_text_bytes(raw)
                    if after_text is None:
                        continue
                    for line in sd_publication_boundary.added_lines(before_text or "", after_text):
                        line_items.append((path, line))
            else:
                current = self.snapshot_for(self.repository)
                for rel in _m_snapshots.changed_paths(self.baseline or {}, current):
                    abs_path = os.path.join(self.repository, rel)
                    if not os.path.isfile(abs_path) or os.path.islink(abs_path):
                        continue
                    with open(abs_path, "rb") as stream:
                        raw = stream.read(2 * 1024 * 1024 + 1)
                    if len(raw) > 2 * 1024 * 1024:
                        continue
                    after_text = sd_publication_boundary.decode_text_bytes(raw)
                    if after_text is None:
                        continue
                    proc = _m_process.local_process(["git", "-C", self.repository, "show", f"HEAD:{rel}"],
                                         check=False, timeout=15)
                    before_text = sd_publication_boundary.decode_text_bytes(
                        proc.stdout if proc.returncode == 0 else b"")
                    for line in sd_publication_boundary.added_lines(before_text or "", after_text):
                        line_items.append((rel, line))
        except OSError as exc:
            return [f"process trace scan could not read added file content: {exc}"]
        return sd_publication_boundary.find_process_traces(
            self._process_trace_forbidden_values(), line_items, [])

    def base_ok(self, active):
        parallel_lanes = active.get("lanes") or []
        parallel_ok = not active.get("parallel") or (
            2 <= len(parallel_lanes) <= self.contract.get("max_parallel_executors", 2)
            and all((lane.get("rollout_identity") or {}).get("status") == "verified"
                    for lane in parallel_lanes))
        return isinstance(active.get("executor_process"), dict) and not active["executor_failure"] \
            and (active["executor_process"].get("rollout_identity") or {}).get("status") == "verified" \
            and parallel_ok \
            and not active.get("required_change_failures") \
            and not active.get("deterministic_review_violations") \
            and all(x["exit_code"] == 0 for x in active["checks"]) \
            and all(x["exists"] for x in active["artifacts"])
