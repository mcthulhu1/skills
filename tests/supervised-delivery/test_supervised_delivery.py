"""Offline unit and end-to-end tests for supervised-delivery.

    python3 -m unittest discover -s tests/supervised-delivery -p 'test_*.py' -v
"""
import copy
import fcntl
import hashlib
import json
import os
import pathlib
import shutil
import signal
import subprocess
import sys
import tempfile
import time
import unittest
import unittest.mock

HERE = pathlib.Path(__file__).resolve().parent
ROOT = HERE.parent.parent
PLUGIN = ROOT / "plugins" / "supervised-delivery" / "skills" / "supervised-delivery"
sys.path.insert(0, str(PLUGIN))
import supervised_delivery as delivery  # noqa: E402

LAUNCHER = PLUGIN / "supervised_delivery.py"
FAKE = HERE / "fake_cli.py"


class Fixture:
    def __init__(self):
        self.directory = pathlib.Path(tempfile.mkdtemp(prefix="supervised-delivery-test-"))
        self.repository = self.directory / "repository"
        self.repository.mkdir()
        self.state = self.directory / "state"
        self.logs = self.directory / "fake-logs"
        self.contract_path = self.directory / "contract.json"
        self.missing_cli = self.directory / "missing-kimi"
        subprocess.run(["git", "init", "-q", "-b", "main", str(self.repository)], check=True)
        subprocess.run(["git", "-C", str(self.repository), "config", "--local", "gc.auto", "0"], check=True)
        subprocess.run(["git", "-C", str(self.repository), "config", "--local", "maintenance.auto", "false"], check=True)
        (self.repository / "existing.txt").write_text("committed\n")
        subprocess.run(["git", "-C", str(self.repository), "add", "existing.txt"], check=True)
        subprocess.run(["git", "-C", str(self.repository), "-c", "user.name=fixture",
                        "-c", "user.email=fixture@example.invalid", "-c", "commit.gpgsign=false",
                        "-c", "core.hooksPath=/dev/null", "commit", "-q", "-m", "base"], check=True)
        (self.repository / "existing.txt").write_text("pre-existing edit\n")
        (self.repository / "untracked.txt").write_text("preserve me\n")
        self.contract = {
            "schema_version": 2,
            "repository": str(self.repository),
            "task_size": "S",
            "task": "Write result.txt containing exactly done.",
            "definition_of_done": {
                "checks": [{
                    "id": "content",
                    "command": [sys.executable, "-c",
                                "import pathlib,sys; sys.exit(pathlib.Path('result.txt').read_text() != 'done\\n')"],
                    "timeout_seconds": 10, "external_call": False, "max_calls": 20,
                }],
                "artifacts": ["result.txt"],
            },
            "allowed_writes": ["result.txt"],
            "allowed_actions": ["Edit result.txt and run the local content check."],
            "forbidden_actions": ["No other writes, Git mutations, external effects or dependency installation."],
            "controller": {"command": [sys.executable, str(FAKE), "controller"], "model": "kimi-for-coding",
                           "provider": "moonshot", "effort": "high", "home": str(self.directory / "kimi-home"),
                           "estimated_tokens": 10, "external_call": True},
            "executor": {"command": [sys.executable, str(FAKE), "executor"], "model": "gpt-6.3-astra",
                         "effort": "medium", "provider": "openai", "home": str(self.directory / "codex-home"),
                         "estimated_tokens": 10, "external_call": True},
            "reviewers": [{
                "id": "fresh", "command": [sys.executable, str(FAKE), "reviewer"],
                "model": "gpt-6.3-astra", "effort": "medium", "provider": "openai",
                "home": str(self.directory / "reviewer-codex-home"), "estimated_tokens": 10,
                "requirements": "Inspect the actual file and evidence; pass only exact content done.",
                "external_call": True, "timeout_seconds": 10, "max_calls": 4,
            }],
            "budgets": {"controller_turns": 10, "executor_turns": 5, "reviewer_calls": 5,
                        "check_invocations": 100, "wall_seconds": 60, "max_total_tokens": 10000},
        }
        self.contract["authorized_external_actions"] = [
            delivery.role_action("controller", "", self.contract["controller"]),
            delivery.role_action("executor", "", self.contract["executor"]),
            delivery.role_action("reviewer", "fresh", self.contract["reviewers"][0]),
        ]

    def add_fake_architect(self):
        self.contract["architect"] = {
            "command": [sys.executable, str(FAKE), "architect"], "cli": "kimi",
            "model": "synthetic-arch-model", "provider": "moonshot", "effort": "high",
            "home": str(self.directory / "arch-home"), "estimated_tokens": 10, "external_call": True,
        }
        self.contract.setdefault("budgets", {})["architect_turns"] = 10
        self.contract["authorized_external_actions"].append(
            delivery.role_action("architect", "", self.contract["architect"]))
        self.write_contract()

    def write_contract(self):
        self.contract_path.write_text(json.dumps(self.contract))

    def environment(self, **extra):
        env = os.environ.copy()
        env["FAKE_LOG_DIR"] = str(self.logs)
        env["XDG_STATE_HOME"] = str(self.directory / "xdg-state")
        env["PYTHONDONTWRITEBYTECODE"] = "1"
        env["SUPERVISED_DELIVERY_OFFLINE_FAKE"] = "1"
        env.update(extra)
        env["CODEX_HOME"] = str(self.directory / "codex-home")
        return env

    def require_fake_agents(self):
        roles = [("controller", self.contract["controller"]), ("executor", self.contract["executor"])]
        roles += [("reviewer", reviewer) for reviewer in self.contract["reviewers"]]
        if self.contract.get("architect"):
            roles.append(("architect", self.contract["architect"]))
        for role, spec in roles:
            if role == "controller" and spec["command"] == [str(self.missing_cli)]:
                try:
                    self.missing_cli.lstat()
                except FileNotFoundError:
                    continue
            expected = [sys.executable, str(FAKE), role]
            if spec["command"][:3] != expected:
                raise RuntimeError(f"offline fixture requires the fake {role} executable")

    def launcher_argv(self, state_dir=None):
        self.require_fake_agents()
        self.write_contract()
        selected_state = pathlib.Path(state_dir if state_dir is not None else self.state)
        arguments = [sys.executable, str(LAUNCHER), "run", str(self.contract_path), "--state-dir", str(selected_state)]
        if not selected_state.joinpath("state.json").exists():
            arguments += ["--confirm-contract-sha256", hashlib.sha256(self.contract_path.read_bytes()).hexdigest()]
        return arguments

    def run_raw(self, state_dir=None, **extra):
        return subprocess.run(self.launcher_argv(state_dir), capture_output=True, text=True,
                              env=self.environment(**extra), timeout=180)

    def run(self, state_dir=None, **extra):
        result = self.run_raw(state_dir=state_dir, **extra)
        for _ in range(4):
            if result.returncode != 5 or extra.get("FAKE_NO_AUTO_MATRIX_APPROVAL") == "1":
                break
            selected = pathlib.Path(state_dir if state_dir is not None else self.state)
            state_file = selected / "state.json"
            if not state_file.exists():
                break
            saved = json.loads(state_file.read_text())
            action = saved.get("pending_owner_action") or {}
            if not isinstance(action, dict) or action.get("kind") != "matrix_approval":
                break
            scope_file = self.directory / "auto-matrix-approve.json"
            scope_file.write_text(json.dumps({"contract_matrix": saved.get("contract_matrix") or []}))
            argv = [sys.executable, str(LAUNCHER), "approve-scope", "--state-dir", str(selected),
                    "--scope-file", str(scope_file), "--json"]
            env = self.environment(**extra)
            dry = subprocess.run(argv, capture_output=True, text=True, env=env, timeout=60)
            if dry.returncode != 0:
                break
            scope_sha = json.loads(dry.stdout)["scope_sha256"]
            subprocess.run(argv + ["--confirm-scope-sha256", scope_sha],
                           capture_output=True, text=True, env=env, timeout=60)
            result = self.run_raw(state_dir=state_dir, **extra)
        return result

    def start(self, **extra):
        return subprocess.Popen(self.launcher_argv(), stdout=subprocess.PIPE, stderr=subprocess.PIPE,
                                text=True, env=self.environment(**extra))

    def run_in_process(self, **extra):
        self.require_fake_agents()
        self.write_contract()
        with unittest.mock.patch.dict(os.environ, self.environment(**extra)):
            confirmation = hashlib.sha256(self.contract_path.read_bytes()).hexdigest()
            return delivery.Delivery(str(self.contract_path), str(self.state), confirmation).run()

    def saved(self):
        return json.loads((self.state / "state.json").read_text())

    def reconcile(self, intent_id, outcome, decision, process=None):
        observation = {"observed_outcome": outcome}
        if process is not None:
            observation["process"] = process
        path = self.directory / f"observation-{intent_id}-{decision}.json"
        path.write_text(json.dumps(observation))
        return delivery.reconcile_intent(str(self.state), intent_id, str(path), decision)

    def calls(self, role):
        path = self.logs / (role + ".jsonl")
        if not path.exists():
            return []
        return [json.loads(line) for line in path.read_text().splitlines()]

    def close(self):
        identity = hashlib.sha256(str(self.repository).encode("utf-8", "surrogateescape")).hexdigest()
        stale = pathlib.Path.home() / ".local" / "state" / "supervised-delivery" / "locks" / (identity + ".lock")
        if stale.exists():
            stale.unlink()
        index = stale.with_name(stale.stem + "-intents.json")
        if index.exists():
            index.unlink()

        def onerror(func, path, exc_info):
            if not isinstance(exc_info[1], FileNotFoundError):
                raise exc_info[1]

        for attempt in range(6):
            try:
                shutil.rmtree(self.directory, onerror=onerror)
                break
            except FileNotFoundError:
                time.sleep(0.05)
        else:
            shutil.rmtree(self.directory)


class FixtureTest(unittest.TestCase):
    def setUp(self):
        fake_mode = unittest.mock.patch.dict(os.environ, {"SUPERVISED_DELIVERY_OFFLINE_FAKE": "1"})
        fake_mode.start()
        self.addCleanup(fake_mode.stop)
        self.fixture = Fixture()

    def tearDown(self):
        self.fixture.close()

    def decisions(self):
        return [attempt["decision"] for checkpoint in self.fixture.saved()["checkpoints"]
                for attempt in checkpoint["attempts"]]

    def prepare_required_change(self):
        target = self.fixture.repository / "result.txt"
        target.write_text("alpha\n")
        subprocess.run(["git", "-C", str(self.fixture.repository), "add", "result.txt"], check=True)
        subprocess.run(["git", "-C", str(self.fixture.repository), "-c", "user.name=fixture",
                        "-c", "user.email=fixture@example.invalid", "-c", "commit.gpgsign=false",
                        "-c", "core.hooksPath=/dev/null", "commit", "-q", "-m", "required baseline"], check=True)
        self.fixture.contract["definition_of_done"]["checks"][0]["command"] = [
            sys.executable, "-c", "import pathlib,sys; sys.exit(pathlib.Path('result.txt').read_text() != 'beta\\n')"]

    def test_required_change_passes_with_verified_rollout(self):
        self.prepare_required_change()
        result = self.fixture.run(FAKE_REQUIRED_CHANGES="1", FAKE_START_CORRECT="1")
        self.assertEqual(result.returncode, 0, result.stdout + result.stderr)
        state = self.fixture.saved()
        evidence = json.loads((self.fixture.state / state["current_evidence"]).read_text())
        self.assertTrue(evidence["deterministic_ok"])
        self.assertTrue(evidence["required_changes"][0]["pass"])
        self.assertEqual(evidence["rollout_identity"]["status"], "verified")
        self.assertEqual((self.fixture.repository / "result.txt").read_text(), "beta\n")
        self.assertEqual(self.fixture.calls("executor")[0]["argv"][:2], ["--model", "gpt-6.3-astra"])

    def test_check_that_removes_required_string_blocks_application(self):
        self.fixture.contract["budgets"]["executor_turns"] = 1
        self.fixture.contract["definition_of_done"]["checks"][0]["command"] = [
            sys.executable, "-c", "from pathlib import Path; Path('result.txt').write_text('alpha\\n')"]
        result = self.fixture.run(FAKE_REQUIRED_CHANGES="1", FAKE_START_CORRECT="1")
        state = self.fixture.saved()
        evidence = json.loads((self.fixture.state / state["current_evidence"]).read_text())
        process = json.loads(next(self.fixture.state.glob("checkpoints/*/*/executor-turn-*/process.json")).read_text())
        self.assertTrue(process["required_changes_ok"])
        self.assertEqual([(check["round"], check["exit_code"]) for check in evidence["checks"]], [(2, 0)])
        self.assertFalse(evidence["deterministic_ok"])
        self.assertIn("missing required string: beta", evidence["required_changes"][0]["reason"])
        self.assertEqual(result.returncode, 5, result.stdout + result.stderr)
        self.assertEqual(self.decisions(), ["rejected"])
        self.assertEqual(self.fixture.calls("reviewer"), [])
        self.assertFalse((self.fixture.repository / "result.txt").exists())

    def test_rollout_must_verify_before_acceptance(self):
        for mode, error in (("missing", "rollout identity"), ("ambiguous", "identity is ambiguous"),
                            ("wrong-model", "model, effort or provider differs")):
            with self.subTest(mode=mode):
                fixture = Fixture()
                try:
                    fixture.contract["budgets"]["executor_turns"] = 1
                    result = fixture.run(FAKE_START_CORRECT="1", FAKE_ROLLOUT_MODE=mode)
                    expected_code = 5 if mode == "missing" else 3
                    self.assertEqual(result.returncode, expected_code, result.stdout + result.stderr)
                    self.assertEqual(fixture.calls("reviewer"), [])
                    self.assertFalse((fixture.repository / "result.txt").exists())
                    if mode == "missing":
                        evidence = json.loads((fixture.state / fixture.saved()["current_evidence"]).read_text())
                        self.assertFalse(evidence["deterministic_ok"])
                        self.assertEqual(evidence["rollout_identity"]["status"], "unavailable")
                        self.assertIn(error, evidence["executor_failure"])
                    else:
                        self.assertIn(error, result.stderr)
                finally:
                    fixture.close()

    def test_inherited_codex_home_is_untouched(self):
        with tempfile.TemporaryDirectory() as inherited_directory:
            inherited = pathlib.Path(inherited_directory)
            marker = inherited / "marker"
            marker.write_text("keep")
            with unittest.mock.patch.dict(os.environ, {"CODEX_HOME": str(inherited)}):
                result = self.fixture.run(FAKE_START_CORRECT="1")
            self.assertEqual(list(inherited.iterdir()), [marker])
            self.assertEqual(marker.read_text(), "keep")
        self.assertEqual(result.returncode, 0, result.stdout + result.stderr)
        evidence = json.loads((self.fixture.state / self.fixture.saved()["current_evidence"]).read_text())
        rollout = pathlib.Path(evidence["rollout_identity"]["path"])
        self.assertTrue(rollout.is_relative_to((self.fixture.directory / "codex-home").resolve()))
        self.assertTrue(rollout.is_file())

    def test_unsupported_avoidance_is_terminal_and_never_resumes(self):
        self.fixture.contract["controller_review_policy"] = "llm_evaluate"
        result = self.fixture.run(FAKE_START_CORRECT="1", FAKE_REVIEWER_MODE="reject-zero",
                                  FAKE_CONTROLLER_FAIL_EVALUATE="1")
        self.assertEqual(result.returncode, 3, result.stdout + result.stderr)
        state = self.fixture.saved()
        attempt = state["checkpoints"][0]["attempts"][0]
        evidence = json.loads((self.fixture.state / attempt["evidence"]).read_text())
        self.assertEqual(attempt["decision"], "failed")
        self.assertFalse(evidence["deterministic_ok"])
        self.assertTrue(evidence["reviews"])
        self.assertEqual(evidence["reviews"][0]["verdict"]["verdict"], "reject")
        self.assertEqual(len(self.fixture.calls("executor")), 1)
        self.assertFalse((self.fixture.repository / "result.txt").exists())
        recovered = self.fixture.run(FAKE_START_CORRECT="1", FAKE_REVIEWER_MODE="reject-zero",
                                     FAKE_CONTROLLER_FAIL_EVALUATE="1")
        self.assertEqual(recovered.returncode, 3)
        self.assertEqual(len(self.fixture.calls("executor")), 1)
        self.assertEqual(len(self.fixture.calls("controller")), 2)

    def test_ordinary_required_string_failure_resumes_once(self):
        self.prepare_required_change()
        result = self.fixture.run(FAKE_REQUIRED_CHANGES="1")
        self.assertEqual(result.returncode, 0, result.stdout + result.stderr)
        self.assertEqual(self.decisions(), ["rejected", "accepted"])
        self.assertEqual(len(self.fixture.calls("executor")), 2)
        self.assertEqual(self.fixture.calls("executor")[1]["argv"][:2],
                         ["resume", "abcdefab-cdef-4abc-8def-abcdefabcdef"])

    def test_rejected_checkpoint_resumes_same_executor_then_accepts(self):
        # A lock file from a dead launcher is only metadata; the kernel lock is free.
        self.fixture.state.mkdir()
        (self.fixture.state / "run.lock").write_text('{"pid": 99999999, "stale": true}')
        result = self.fixture.run()
        self.assertEqual(result.returncode, 0, result.stdout + result.stderr)
        self.assertEqual(self.decisions(), ["rejected", "accepted"])
        state = self.fixture.saved()
        self.assertEqual(state["status"], "completed")
        self.assertEqual(state["executor_session_id"], "abcdefab-cdef-4abc-8def-abcdefabcdef")
        self.assertEqual((self.fixture.repository / "result.txt").read_text(), "done\n")
        self.assertEqual((self.fixture.repository / "existing.txt").read_text(), "pre-existing edit\n")
        self.assertEqual((self.fixture.repository / "untracked.txt").read_text(), "preserve me\n")
        executor = self.fixture.calls("executor")
        self.assertEqual(len(executor), 2)
        self.assertEqual(executor[0]["argv"][0], "--model")
        self.assertEqual(executor[1]["argv"][:2], ["resume", state["executor_session_id"]])
        self.assertEqual(len(self.fixture.calls("reviewer")), 1)
        self.assertNotIn("resume", self.fixture.calls("reviewer")[0]["argv"])
        self.assertEqual(list(self.fixture.state.rglob("verdict.fifo")), [])
        first_evidence = self.fixture.state / state["checkpoints"][0]["attempts"][0]["evidence"]
        second_evidence = self.fixture.state / state["checkpoints"][0]["attempts"][1]["evidence"]
        self.assertNotEqual(first_evidence, second_evidence)
        self.assertIn("check content exited 1", json.loads(first_evidence.read_text())["failures"])
        self.assertTrue(json.loads(second_evidence.read_text())["deterministic_ok"])
        self.assertEqual(list(self.fixture.state.rglob("*.rollback")), [])
        correction = state["checkpoints"][0]["attempts"][0]["correction"]
        resumed_prompt = (self.fixture.state / state["checkpoints"][0]["attempts"][1]["evidence"]).parent / \
            f"executor-turn-{len(executor):04d}" / "prompt.txt"
        self.assertIn(correction, resumed_prompt.read_text())
        status = subprocess.run([sys.executable, str(LAUNCHER), "status", "--state-dir", str(self.fixture.state)],
                                capture_output=True, text=True, check=True).stdout
        self.assertIn("STATUS=completed", status)
        self.assertIn("CHECKPOINTS_ACCEPTED=1", status)
        self.assertIn("CHECKPOINTS_REJECTED=1", status)

    def test_nonzero_reviewer_is_rejected_and_freshly_retried(self):
        self.fixture.contract["allowed_writes"].append("extra.txt")
        result = self.fixture.run(FAKE_START_CORRECT="1", FAKE_REVIEWER_FAIL_ONCE="1",
                                  FAKE_EXECUTOR_COUNTER_FILE="extra.txt")
        self.assertEqual(result.returncode, 0, result.stdout + result.stderr)
        self.assertEqual(self.decisions(), ["rejected", "accepted"])
        self.assertEqual(len(self.fixture.calls("reviewer")), 2)
        state = self.fixture.saved()
        first = json.loads((self.fixture.state / state["checkpoints"][0]["attempts"][0]["evidence"]).read_text())
        self.assertIn("reviewer fresh exited 1", first["failures"])
        self.assertEqual(self.fixture.calls("executor")[1]["argv"][:2], ["resume", state["executor_session_id"]])

    def test_invalid_utf8_reviewer_verdict_is_rejected_then_corrected(self):
        result = self.fixture.run(FAKE_REVIEWER_INVALID_UTF8_ONCE="1")
        self.assertEqual(result.returncode, 0, result.stdout + result.stderr)
        self.assertEqual(self.decisions(), ["rejected", "accepted"])
        self.assertEqual(len(self.fixture.calls("executor")), 2)
        self.assertEqual(len(self.fixture.calls("reviewer")), 2)
        state = self.fixture.saved()
        self.assertEqual(state["checkpoints"][0]["attempts"][0]["decision_source"], "deterministic_checks")
        retry_prompt = next(self.fixture.state.glob("checkpoints/0001/attempt-02/reviews/fresh-turn-*/prompt.txt"))
        prompts = sorted(p.read_text() for p in self.fixture.state.glob("checkpoints/0001/attempt-02/reviews/*/prompt.txt"))
        self.assertTrue(any("PROTOCOL RETRY FEEDBACK" in p and "UTF-8" in p for p in prompts))
        self.assertEqual(self.fixture.calls("executor")[1]["argv"][:2], ["resume", state["executor_session_id"]])

    def test_executor_stdout_is_rechecked_before_interpreting_failure_events(self):
        real_guard = delivery.Delivery.guard_git
        changed = [False]

        def mutate_before_parse(instance):
            if instance.state.get("phase") == "executor" and instance.state.get("active_attempt") and not changed[0]:
                directory = pathlib.Path(instance.state_dir, instance.state["active_attempt"]["executor_log"])
                if directory.joinpath("process.json").exists():
                    changed[0] = True
                    stdout = directory / "stdout.json"
                    with stdout.open("a") as stream:
                        stream.write(json.dumps({"type": "turn.failed", "error": {"message": "changed"}}) + "\n")
            return real_guard(instance)

        with unittest.mock.patch.object(delivery.Delivery, "guard_git", side_effect=mutate_before_parse, autospec=True):
            with self.assertRaisesRegex(delivery.DeliveryError, "stdout changed before its result"):
                self.fixture.run_in_process(FAKE_START_CORRECT="1")
        self.assertTrue(changed[0])
        self.assertEqual(self.fixture.calls("reviewer"), [])

    def test_executor_cli_failure_is_logged_and_returned_for_correction(self):
        result = self.fixture.run(FAKE_EXECUTOR_MODE="cli-error")
        self.assertEqual(result.returncode, 0, result.stdout + result.stderr)
        self.assertEqual(self.decisions(), ["rejected", "accepted"])
        state = self.fixture.saved()
        first = json.loads((self.fixture.state / state["checkpoints"][0]["attempts"][0]["evidence"]).read_text())
        self.assertIn("Codex CLI exited 1", first["executor_failure"])
        self.assertIn("turn.failed/error", first["executor_failure"])

    def test_executor_requires_one_successful_terminal_turn(self):
        for mode, error in (("missing-completion", "exactly one turn.completed"),
                            ("duplicate-completion", "exactly one turn.completed"),
                            ("failed-turn", "turn.failed/error"),
                            ("nonzero-completed", "Codex CLI exited 1")):
            with self.subTest(mode=mode):
                fixture = Fixture()
                try:
                    fixture.contract["budgets"]["executor_turns"] = 1
                    result = fixture.run(FAKE_START_CORRECT="1", FAKE_EXECUTOR_MODE=mode)
                    evidence = json.loads((fixture.state / fixture.saved()["current_evidence"]).read_text())
                    self.assertEqual(result.returncode, 5, result.stdout + result.stderr)
                    self.assertEqual(fixture.saved()["status"], "blocked_budget")
                    self.assertFalse(evidence["deterministic_ok"])
                    self.assertIn(error, evidence["executor_failure"] or "")
                    self.assertEqual(fixture.calls("reviewer"), [])
                    self.assertFalse((fixture.repository / "result.txt").exists())
                finally:
                    fixture.close()

    def test_malformed_and_changed_executor_session_ids_fail(self):
        for mode in ("malformed-session", "changed-session"):
            with self.subTest(mode=mode):
                fixture = Fixture()
                try:
                    result = fixture.run(FAKE_EXECUTOR_MODE=mode)
                    self.assertEqual(result.returncode, 3, result.stdout + result.stderr)
                    self.assertEqual(fixture.saved()["status"], "failed")
                    self.assertIn("thread", result.stderr.lower())
                    self.assertNotEqual(fixture.saved()["phase"], "completed")
                finally:
                    fixture.close()

    def test_unauthorized_write_and_controller_write_stop(self):
        for variable in ("FAKE_EXECUTOR_MODE", "FAKE_CONTROLLER_WRITE"):
            with self.subTest(variable=variable):
                fixture = Fixture()
                try:
                    extra = {variable: "unauthorized-write" if variable == "FAKE_EXECUTOR_MODE" else "1"}
                    result = fixture.run(**extra)
                    self.assertEqual(result.returncode, 3, result.stdout + result.stderr)
                    self.assertEqual(fixture.saved()["status"], "failed")
                    expected = "allowed_writes" if variable == "FAKE_EXECUTOR_MODE" else "read-only role"
                    self.assertIn(expected, result.stderr)
                finally:
                    fixture.close()

    def test_git_index_mutation_is_rejected_even_for_an_allowed_file(self):
        result = self.fixture.run(FAKE_EXECUTOR_MODE="git-add", FAKE_START_CORRECT="1")
        self.assertEqual(result.returncode, 3, result.stdout + result.stderr)
        self.assertIn("Git state changed", result.stderr)
        self.assertEqual(self.fixture.saved()["status"], "failed")

    def test_missing_cli_fails_without_installing(self):
        self.fixture.contract["controller"]["command"] = [str(self.fixture.missing_cli)]
        self.fixture.contract["authorized_external_actions"][0] = delivery.role_action(
            "controller", "", self.fixture.contract["controller"])
        result = self.fixture.run()
        self.assertEqual(result.returncode, 3)
        self.assertIn("could not start", result.stderr)
        process = json.loads((self.fixture.state / "turns/controller-0001/process.json").read_text())
        self.assertEqual(process["exit_code"], 127)
        self.assertEqual(self.fixture.calls("executor"), [])
        self.fixture.missing_cli.symlink_to(self.fixture.directory / "also-missing")
        with self.assertRaisesRegex(RuntimeError, "fake controller executable"):
            self.fixture.launcher_argv()

    def test_active_lock_exits_four_before_any_model_call(self):
        self.fixture.state.mkdir()
        lock_path = self.fixture.state / "run.lock"
        with open(lock_path, "w") as stream:
            fcntl.flock(stream.fileno(), fcntl.LOCK_EX | fcntl.LOCK_NB)
            result = self.fixture.run()
        self.assertEqual(result.returncode, 4)
        self.assertIn("another launcher", result.stderr)
        self.assertEqual(self.fixture.calls("controller"), [])

    def test_preexisting_allowed_path_is_rejected_before_preflight_model_calls(self):
        self.fixture.contract["allowed_writes"].append("existing.txt")
        result = self.fixture.run()
        self.assertEqual(result.returncode, 2)
        self.assertIn("pre-existing changes", result.stderr)
        self.assertEqual((self.fixture.repository / "existing.txt").read_text(), "pre-existing edit\n")
        self.assertEqual(self.fixture.calls("controller"), [])

    def test_fixture_rejects_nonfake_agent_executables_before_launch(self):
        specs = [("controller", self.fixture.contract["controller"], "kimi"),
                 ("executor", self.fixture.contract["executor"], "codex"),
                 ("reviewer", self.fixture.contract["reviewers"][0], "codex")]
        for role, spec, binary in specs:
            with self.subTest(role=role):
                original = spec["command"]
                spec["command"] = [binary]
                with unittest.mock.patch.object(subprocess, "Popen", side_effect=AssertionError("unexpected spawn")):
                    for launch in (self.fixture.run, self.fixture.start, self.fixture.run_in_process):
                        with self.assertRaisesRegex(RuntimeError, f"fake {role} executable"):
                            launch()
                spec["command"] = original
                self.assertFalse(self.fixture.state.exists())

    def test_external_calls_and_external_checks_need_exact_authorization(self):
        authorizations = list(self.fixture.contract["authorized_external_actions"])
        self.fixture.contract["authorized_external_actions"] = authorizations[1:]
        self.fixture.write_contract()
        with self.assertRaisesRegex(delivery.ContractError, r"controller:"):
            delivery.validate_contract(json.loads(self.fixture.contract_path.read_text()))
        self.assertEqual(self.fixture.calls("controller"), [])
        self.fixture.contract["authorized_external_actions"] = authorizations
        self.fixture.contract["definition_of_done"]["checks"][0]["external_call"] = True
        self.fixture.write_contract()
        with self.assertRaisesRegex(delivery.ContractError, r"check:content:"):
            delivery.validate_contract(json.loads(self.fixture.contract_path.read_text()))
        self.fixture.contract["controller"]["external_call"] = False
        self.fixture.write_contract()
        with self.assertRaisesRegex(delivery.ContractError, "must be true"):
            delivery.validate_contract(json.loads(self.fixture.contract_path.read_text()))

    def test_path_like_ids_and_git_metadata_globs_are_rejected(self):
        self.fixture.contract["reviewers"][0]["id"] = "../outside"
        self.fixture.write_contract()
        with self.assertRaisesRegex(delivery.ContractError, "reviewer needs an id"):
            delivery.validate_contract(json.loads(self.fixture.contract_path.read_text()))
        self.fixture.contract["reviewers"][0]["id"] = "fresh"
        self.fixture.contract["allowed_writes"] = ["**"]
        self.fixture.write_contract()
        with self.assertRaisesRegex(delivery.ContractError, "literal first path segment"):
            delivery.validate_contract(json.loads(self.fixture.contract_path.read_text()))

    def test_secret_fields_and_reviewer_resume_are_rejected(self):
        self.fixture.contract["api_key"] = "not-a-real-value"
        self.fixture.write_contract()
        with self.assertRaisesRegex(delivery.ContractError, "secret"):
            delivery.validate_contract(json.loads(self.fixture.contract_path.read_text()))
        self.fixture.contract.pop("api_key")
        self.fixture.contract["reviewers"][0]["command"].append("resume")
        self.fixture.write_contract()
        with self.assertRaisesRegex(delivery.ContractError, "session flags"):
            delivery.validate_contract(json.loads(self.fixture.contract_path.read_text()))
        self.fixture.contract["reviewers"][0]["command"] = ["kimi", "-c", "{output}"]
        self.fixture.write_contract()
        with self.assertRaisesRegex(delivery.ContractError, "session flags"):
            delivery.validate_contract(json.loads(self.fixture.contract_path.read_text()))
        self.fixture.contract["controller"]["command"] = ["kimi", "-r", "old"]
        self.fixture.write_contract()
        with self.assertRaisesRegex(delivery.ContractError, "session flags"):
            delivery.validate_contract(json.loads(self.fixture.contract_path.read_text()))
        self.fixture.contract["controller"]["command"] = ["kimi"]
        self.fixture.contract["reviewers"][0]["command"] = ["codex", "exec", "fork", "session", "-o", "{output}"]
        self.fixture.write_contract()
        with self.assertRaisesRegex(delivery.ContractError, "session flags"):
            delivery.validate_contract(json.loads(self.fixture.contract_path.read_text()))
        self.fixture.contract["reviewers"][0]["command"] = ["codex", "exec", "-o", "{output}"]
        self.fixture.contract["executor"]["command"] = ["claude", "--no-session-persistence"]
        self.fixture.write_contract()
        with self.assertRaisesRegex(delivery.ContractError, "session flags"):
            delivery.validate_contract(json.loads(self.fixture.contract_path.read_text()))

    def test_killed_launcher_cannot_overlap_an_orphaned_executor(self):
        process = self.fixture.start(FAKE_EXECUTOR_MODE="interrupt-after-message")
        marker = self.fixture.logs / "last-message-written"
        deadline = time.monotonic() + 30
        while not marker.exists() and time.monotonic() < deadline:
            time.sleep(0.05)
        self.assertTrue(marker.exists(), "executor did not write the last message")
        child_pid = self.fixture.calls("executor")[0]["pid"]
        process.kill()
        process.wait(timeout=5)
        process.stdout.close()
        process.stderr.close()
        try:
            blocked = self.fixture.run()
            self.assertEqual(blocked.returncode, 4, blocked.stdout + blocked.stderr)
        finally:
            os.kill(child_pid, signal.SIGTERM)
        identity = hashlib.sha256(str(self.fixture.repository).encode()).hexdigest()
        shared_lock = pathlib.Path.home() / ".local" / "state" / "supervised-delivery" / "locks" / (identity + ".lock")
        deadline = time.monotonic() + 5
        while time.monotonic() < deadline:
            try:
                with delivery.FileLock(str(shared_lock)):
                    with delivery.FileLock(str(self.fixture.state / "run.lock")):
                        break
            except delivery.LockBusy:
                time.sleep(0.05)
        else:
            self.fail("orphaned executor and watchdog did not release the locks")
        time.sleep(0.2)
        result = self.fixture.run()
        self.assertEqual(result.returncode, 3, result.stdout + result.stderr)
        self.assertIn("owner reconciliation is required", result.stderr)
        self.assertEqual(len(self.fixture.calls("executor")), 1)
        self.assertFalse((self.fixture.repository / "result.txt").exists())
        self.assertEqual(list(self.fixture.state.rglob("last-message.*")), [])

    def test_intermediate_checkpoint_can_defer_final_artifact(self):
        result = self.fixture.run(FAKE_TWO_STAGE="1", FAKE_START_CORRECT="1")
        self.assertEqual(result.returncode, 0, result.stdout + result.stderr)
        state = self.fixture.saved()
        self.assertEqual(len(state["checkpoints"]), 2)
        self.assertFalse(state["checkpoints"][0]["final"])
        self.assertEqual(state["checkpoints"][0]["artifacts"], [])
        self.assertEqual(state["checkpoints"][0]["attempts"][0]["decision"], "accepted")
        self.assertEqual(state["checkpoints"][1]["artifacts"], ["result.txt"])
        self.assertEqual(len(self.fixture.calls("reviewer")), 2)

    def test_rejecting_or_empty_review_at_exit_zero_blocks_completion(self):
        for mode in ("reject-zero", "empty", "invalid-object", "invalid-ref"):
            with self.subTest(mode=mode):
                fixture = Fixture()
                try:
                    fixture.contract["allowed_writes"].append("extra.txt")
                    result = fixture.run(FAKE_START_CORRECT="1", FAKE_REVIEWER_MODE=mode,
                                         FAKE_EXECUTOR_COUNTER_FILE="extra.txt")
                    self.assertEqual(result.returncode, 5, result.stdout + result.stderr)
                    state = fixture.saved()
                    if mode == "reject-zero":
                        self.assertEqual(state["status"], "blocked_budget")
                        attempts = state["checkpoints"][0]["attempts"]
                        self.assertTrue(attempts)
                        self.assertTrue(all(attempt["decision"] == "rejected" for attempt in attempts))
                        first = json.loads((fixture.state / attempts[0]["evidence"]).read_text())
                        self.assertFalse(first["deterministic_ok"])
                        self.assertIn("rejected", first["failures"][0])
                    else:
                        self.assertEqual(state["status"], "awaiting_owner")
                        self.assertEqual(state["pending_owner_action"]["kind"], "reviewer_protocol_failed")
                        self.assertEqual(state["checkpoints"][0]["attempts"], [])
                        self.assertEqual(state["reviewer_calls"], 3)
                finally:
                    fixture.close()

    def test_stale_evidence_does_not_repeat_unknown_controller(self):
        self.fixture.contract["controller_review_policy"] = "llm_evaluate"
        process = self.fixture.start(FAKE_START_CORRECT="1", FAKE_CONTROLLER_SLEEP_ONCE="1")
        try:
            deadline = time.monotonic() + 30
            while len(self.fixture.calls("controller")) < 2 and time.monotonic() < deadline:
                time.sleep(0.05)
            self.assertGreaterEqual(len(self.fixture.calls("controller")), 2, "evaluation did not start")
            process.send_signal(signal.SIGINT)
            stdout, stderr = process.communicate(timeout=10)
            self.assertEqual(process.returncode, 130, stdout + stderr)
        finally:
            if process.poll() is None:
                process.kill()
                process.wait()
            process.stdout.close()
            process.stderr.close()
        (self.fixture.state / "workspace" / "result.txt").write_text("stale\n")
        result = self.fixture.run()
        self.assertEqual(result.returncode, 3, result.stdout + result.stderr)
        self.assertIn("owner reconciliation is required", result.stderr)
        state = self.fixture.saved()
        events = [json.loads(line) for line in (self.fixture.state / "events.jsonl").read_text().splitlines()]
        self.assertTrue(any(event["kind"] == "stale_evidence_invalidated" for event in events))
        self.assertEqual(len(self.fixture.calls("executor")), 1)
        self.assertGreaterEqual(state["check_invocations"], 2)

    def test_contract_mismatch_does_not_poison_completed_state(self):
        result = self.fixture.run(FAKE_START_CORRECT="1")
        self.assertEqual(result.returncode, 0, result.stdout + result.stderr)
        self.fixture.contract["task"] = "A different task"
        mismatch = self.fixture.run()
        self.assertEqual(mismatch.returncode, 2)
        self.assertEqual(self.fixture.saved()["status"], "completed")

    def test_original_worktree_is_not_overwritten_if_it_changes(self):
        self.fixture.contract["controller_review_policy"] = "llm_evaluate"
        result = self.fixture.run(FAKE_START_CORRECT="1", FAKE_ORIGINAL_EDIT="1")
        self.assertEqual(result.returncode, 3, result.stdout + result.stderr)
        self.assertIn("controller changed the original repository", result.stderr)
        self.assertEqual((self.fixture.repository / "result.txt").read_text(), "concurrent owner edit\n")

    def test_shared_repository_lock_blocks_a_different_state_directory(self):
        self.fixture.write_contract()
        other_state = self.fixture.directory / "other-state"
        with unittest.mock.patch.dict(os.environ, {"XDG_STATE_HOME": str(self.fixture.directory / "first-xdg")}):
            instance = delivery.Delivery(str(self.fixture.contract_path), str(self.fixture.state))
            with delivery.FileLock(instance.shared_lock_path()):
                result = self.fixture.run(state_dir=other_state, XDG_STATE_HOME=str(self.fixture.directory / "second-xdg"))
        self.assertEqual(result.returncode, 4)
        self.assertEqual(self.fixture.calls("executor"), [])

    def test_existing_ignored_allowed_file_is_protected(self):
        (self.fixture.repository / ".gitignore").write_text("ignored.txt\n")
        subprocess.run(["git", "-C", str(self.fixture.repository), "add", ".gitignore"], check=True)
        subprocess.run(["git", "-C", str(self.fixture.repository), "-c", "user.name=fixture",
                        "-c", "user.email=fixture@example.invalid", "-c", "commit.gpgsign=false",
                        "commit", "-q", "-m", "ignore"], check=True)
        (self.fixture.repository / "ignored.txt").write_text("owner data\n")
        self.fixture.contract["allowed_writes"] = ["ignored.txt"]
        self.fixture.contract["definition_of_done"]["artifacts"] = []
        result = self.fixture.run()
        self.assertEqual(result.returncode, 2)
        self.assertIn("untracked or ignored", result.stderr)
        self.assertEqual((self.fixture.repository / "ignored.txt").read_text(), "owner data\n")

    def test_nonempty_untrusted_state_directory_is_rejected_without_following_symlink(self):
        self.fixture.state.mkdir()
        os.symlink(self.fixture.repository / "existing.txt", self.fixture.state / "report.md")
        result = self.fixture.run()
        self.assertEqual(result.returncode, 2)
        self.assertIn("empty dedicated state", result.stderr)
        self.assertEqual((self.fixture.repository / "existing.txt").read_text(), "pre-existing edit\n")

    def test_partial_apply_resumes_without_new_controller_decision(self):
        self.fixture.contract["allowed_writes"] = ["result.txt", "second.txt"]
        self.fixture.contract["definition_of_done"]["artifacts"] = ["result.txt", "second.txt"]
        real_rename = delivery.rename_noreplace
        interrupted = [False]

        def interrupt_second(source, destination, *args):
            real_rename(source, destination, *args)
            if destination.endswith("second.txt") and str(source).endswith(".new") and not interrupted[0]:
                interrupted[0] = True
                raise KeyboardInterrupt()

        with unittest.mock.patch.object(delivery, "rename_noreplace", side_effect=interrupt_second):
            with self.assertRaises(delivery.Interrupted):
                self.fixture.run_in_process(FAKE_START_CORRECT="1", FAKE_TWO_FILES="1")
        state = self.fixture.saved()
        self.assertEqual(state["phase"], "applying")
        self.assertEqual(state["status"], "interrupted")
        controller_calls = len(self.fixture.calls("controller"))
        result = self.fixture.run_in_process(FAKE_START_CORRECT="1", FAKE_TWO_FILES="1")
        self.assertEqual(result, 0)
        self.assertEqual(len(self.fixture.calls("controller")), controller_calls)
        self.assertEqual((self.fixture.repository / "result.txt").read_text(), "done\n")
        self.assertEqual((self.fixture.repository / "second.txt").read_text(), "done\n")

    def test_owner_write_during_atomic_exchange_is_preserved(self):
        (self.fixture.repository / "result.txt").write_text("clean base\n")
        subprocess.run(["git", "-C", str(self.fixture.repository), "add", "result.txt"], check=True)
        subprocess.run(["git", "-C", str(self.fixture.repository), "-c", "user.name=fixture",
                        "-c", "user.email=fixture@example.invalid", "-c", "commit.gpgsign=false",
                        "commit", "-q", "-m", "clean target"], check=True)
        real_exchange = delivery.rename_exchange
        changed = [False]

        def owner_wins(source, destination, *args):
            if source == "result.txt" and not changed[0]:
                changed[0] = True
                (self.fixture.repository / source).write_text("owner concurrent write\n")
            return real_exchange(source, destination, *args)

        with unittest.mock.patch.object(delivery, "rename_exchange", side_effect=owner_wins):
            with self.assertRaisesRegex(delivery.DeliveryError, "content was preserved"):
                self.fixture.run_in_process(FAKE_START_CORRECT="1")
        self.assertEqual((self.fixture.repository / "result.txt").read_text(), "done\n")
        state = self.fixture.saved()
        backups = state["active_attempt"]["apply_backups"]
        self.assertTrue(backups)
        backup = self.fixture.repository / backups["result.txt"]["source"]
        self.assertFalse(backup.exists())
        retained = list(self.fixture.state.joinpath("apply-history").glob("*.rollback"))
        self.assertEqual([path.read_text() for path in retained], ["owner concurrent write\n"])

    def test_change_between_checks_and_review_does_not_repeat_unknown_reviewer(self):
        process = self.fixture.start(FAKE_START_CORRECT="1", FAKE_REVIEWER_SLEEP_ONCE="1")
        try:
            deadline = time.monotonic() + 30
            while not self.fixture.calls("reviewer") and time.monotonic() < deadline:
                time.sleep(0.05)
            self.assertTrue(self.fixture.calls("reviewer"), "reviewer did not start")
            process.send_signal(signal.SIGINT)
            stdout, stderr = process.communicate(timeout=10)
            self.assertEqual(process.returncode, 130, stdout + stderr)
        finally:
            if process.poll() is None:
                process.kill()
                process.wait()
            process.stdout.close()
            process.stderr.close()
        (self.fixture.state / "workspace" / "result.txt").write_text("stale\n")
        result = self.fixture.run()
        self.assertEqual(result.returncode, 3, result.stdout + result.stderr)
        self.assertIn("owner reconciliation is required", result.stderr)
        self.assertEqual(len(self.fixture.calls("reviewer")), 1)
        events = [json.loads(line) for line in (self.fixture.state / "events.jsonl").read_text().splitlines()]
        self.assertTrue(any(event["kind"] == "review_evidence_invalidated" for event in events))

    def test_checks_rerun_when_another_check_changes_the_tree(self):
        self.fixture.contract["allowed_writes"].append("generated.txt")
        self.fixture.contract["definition_of_done"]["checks"].append({
            "id": "generate", "external_call": True, "timeout_seconds": 10,
            "command": [sys.executable, "-c",
                        "import pathlib; p=pathlib.Path('generated.txt'); p.write_text('once\\n') if not p.exists() else None"],
        })
        check = self.fixture.contract["definition_of_done"]["checks"][-1]
        self.fixture.contract["authorized_external_actions"].append(
            delivery.canonical_action("check", check["id"], check["command"]))
        result = self.fixture.run(FAKE_START_CORRECT="1", FAKE_TWO_CHECKS="1")
        self.assertEqual(result.returncode, 0, result.stdout + result.stderr)
        state = self.fixture.saved()
        self.assertEqual(state["check_invocations"], 4)
        events = [json.loads(line) for line in (self.fixture.state / "events.jsonl").read_text().splitlines()]
        self.assertTrue(any(event["kind"] == "mixed_check_trees_invalidated" for event in events))

    def test_apply_journal_recovers_after_applied_json_before_state(self):
        real_atomic = delivery.atomic_json
        interrupted = [False]

        def interrupt_after_applied(path, value):
            applying = self.fixture.saved().get("phase") == "applying" if self.fixture.state.joinpath("state.json").exists() else False
            real_atomic(path, value)
            if applying and str(path).endswith("applied.json") and not interrupted[0]:
                interrupted[0] = True
                raise KeyboardInterrupt()

        with unittest.mock.patch.object(delivery, "atomic_json", side_effect=interrupt_after_applied):
            with self.assertRaises(delivery.Interrupted):
                self.fixture.run_in_process(FAKE_START_CORRECT="1")
        self.assertEqual(self.fixture.saved()["phase"], "applying")
        controller_calls = len(self.fixture.calls("controller"))
        self.assertEqual(self.fixture.run_in_process(FAKE_START_CORRECT="1"), 0)
        self.assertEqual(len(self.fixture.calls("controller")), controller_calls)
        self.assertEqual((self.fixture.repository / "result.txt").read_text(), "done\n")

    def test_interrupt_before_applied_record_keeps_journal_and_owner_rollback(self):
        target = self.fixture.repository / "result.txt"
        target.write_text("clean base\n")
        subprocess.run(["git", "-C", str(self.fixture.repository), "add", "result.txt"], check=True)
        subprocess.run(["git", "-C", str(self.fixture.repository), "-c", "user.name=fixture",
                        "-c", "user.email=fixture@example.invalid", "-c", "commit.gpgsign=false",
                        "commit", "-q", "-m", "clean target"], check=True)
        real_atomic = delivery.atomic_json
        stopped = [False]

        def before_applied(path, value):
            if str(path).endswith("applied.json") and target.read_text() == "done\n" and not stopped[0]:
                stopped[0] = True
                raise KeyboardInterrupt()
            real_atomic(path, value)

        with unittest.mock.patch.object(delivery, "atomic_json", side_effect=before_applied):
            with self.assertRaises(delivery.Interrupted):
                self.fixture.run_in_process(FAKE_START_CORRECT="1")
        self.assertTrue(self.fixture.saved()["active_attempt"]["apply_backups"])
        target.write_text("clean base\n")
        with self.assertRaisesRegex(delivery.DeliveryError, "newer owner version"):
            self.fixture.run_in_process(FAKE_START_CORRECT="1")
        self.assertEqual(target.read_text(), "clean base\n")

    def test_late_write_to_open_old_inode_is_retained(self):
        target = self.fixture.repository / "result.txt"
        target.write_text("clean base\n")
        subprocess.run(["git", "-C", str(self.fixture.repository), "add", "result.txt"], check=True)
        subprocess.run(["git", "-C", str(self.fixture.repository), "-c", "user.name=fixture",
                        "-c", "user.email=fixture@example.invalid", "-c", "commit.gpgsign=false",
                        "commit", "-q", "-m", "clean target"], check=True)
        with target.open("a") as old_inode:
            self.assertEqual(self.fixture.run_in_process(FAKE_START_CORRECT="1"), 0)
            old_inode.write("late owner write\n")
        history = self.fixture.saved()["backup_history"]
        retained = self.fixture.state / history[0]["backup"]
        self.assertEqual(retained.read_text(), "clean base\nlate owner write\n")
        self.assertEqual(target.read_text(), "done\n")

    def test_symlink_directory_and_hidden_index_flags_are_rejected(self):
        linked = self.fixture.repository / "linked"
        os.symlink(self.fixture.repository, linked)
        self.fixture.contract["allowed_writes"] = ["linked/result.txt"]
        self.fixture.contract["definition_of_done"]["artifacts"] = []
        result = self.fixture.run()
        self.assertEqual(result.returncode, 2)
        self.assertIn("repositories with symlinks", result.stderr)
        linked.unlink()
        self.fixture.state = self.fixture.directory / "second-state"
        (self.fixture.repository / "clean.txt").write_text("base\n")
        subprocess.run(["git", "-C", str(self.fixture.repository), "add", "clean.txt"], check=True)
        subprocess.run(["git", "-C", str(self.fixture.repository), "-c", "user.name=fixture",
                        "-c", "user.email=fixture@example.invalid", "-c", "commit.gpgsign=false",
                        "commit", "-q", "-m", "clean tracked"], check=True)
        subprocess.run(["git", "-C", str(self.fixture.repository), "update-index", "--assume-unchanged", "clean.txt"], check=True)
        (self.fixture.repository / "clean.txt").write_text("hidden edit\n")
        self.fixture.contract["allowed_writes"] = ["clean.txt"]
        result = self.fixture.run()
        self.assertEqual(result.returncode, 2)
        self.assertIn("assume-unchanged", result.stderr)
        self.assertEqual((self.fixture.repository / "clean.txt").read_text(), "hidden edit\n")

    def test_controller_write_before_interrupt_is_rejected_on_resume(self):
        process = self.fixture.start(FAKE_CONTROLLER_WRITE_THEN_SLEEP="1")
        try:
            deadline = time.monotonic() + 30
            while not self.fixture.calls("controller") and time.monotonic() < deadline:
                time.sleep(0.05)
            self.assertTrue(self.fixture.calls("controller"))
            process.send_signal(signal.SIGINT)
            stdout, stderr = process.communicate(timeout=10)
            self.assertEqual(process.returncode, 3, stdout + stderr)
            self.assertIn("before interruption", stderr)
        finally:
            if process.poll() is None:
                process.kill()
                process.wait()
            process.stdout.close()
            process.stderr.close()
        self.assertFalse((self.fixture.repository / "result.txt").exists())

    def test_bearer_in_fifo_json_is_redacted_after_parsing(self):
        result = self.fixture.run(FAKE_START_CORRECT="1", FAKE_REVIEWER_BEARER="1")
        self.assertEqual(result.returncode, 0, result.stdout + result.stderr)
        state = self.fixture.saved()
        evidence = json.loads((self.fixture.state / state["current_evidence"]).read_text())
        verdict = evidence["reviews"][0]["verdict"]
        self.assertEqual(verdict["verdict"], "pass")
        self.assertEqual(verdict["summary"], "[REDACTED]")
        review_log = self.fixture.state / evidence["reviews"][0]["stdout"]
        evidence_input = review_log.parent / "evidence-input.json"
        self.assertEqual(verdict["evidence_sha256"], hashlib.sha256(evidence_input.read_bytes()).hexdigest())

    def test_apply_intent_without_backup_is_resumable(self):
        target = self.fixture.repository / "result.txt"
        target.write_text("clean base\n")
        subprocess.run(["git", "-C", str(self.fixture.repository), "add", "result.txt"], check=True)
        subprocess.run(["git", "-C", str(self.fixture.repository), "-c", "user.name=fixture",
                        "-c", "user.email=fixture@example.invalid", "-c", "commit.gpgsign=false",
                        "commit", "-q", "-m", "clean target"], check=True)
        real_exchange = delivery.rename_exchange
        interrupted = [False]

        def before_exchange(source, destination, *args):
            if source == "result.txt" and not interrupted[0]:
                interrupted[0] = True
                raise KeyboardInterrupt()
            real_exchange(source, destination, *args)

        with unittest.mock.patch.object(delivery, "rename_exchange", side_effect=before_exchange):
            with self.assertRaises(delivery.Interrupted):
                self.fixture.run_in_process(FAKE_START_CORRECT="1")
        self.assertEqual(target.read_text(), "clean base\n")
        self.assertEqual(self.fixture.run_in_process(FAKE_START_CORRECT="1"), 0)
        self.assertEqual(target.read_text(), "done\n")

    def test_empty_new_directory_is_applied(self):
        self.fixture.contract["allowed_writes"] = ["generated", "generated/**"]
        self.fixture.contract["definition_of_done"]["checks"] = [{
            "id": "directory", "external_call": False, "timeout_seconds": 10,
            "command": [sys.executable, "-c", "import pathlib,sys; sys.exit(not pathlib.Path('generated').is_dir())"],
        }]
        self.fixture.contract["definition_of_done"]["artifacts"] = []
        result = self.fixture.run(FAKE_EMPTY_DIR="1")
        self.assertEqual(result.returncode, 0, result.stdout + result.stderr)
        self.assertTrue((self.fixture.repository / "generated").is_dir())
        self.assertEqual((self.fixture.repository / "generated").stat().st_mode & 0o777, 0o700)

    def test_new_parent_directory_of_allowed_file_is_applied_without_dir_pattern(self):
        self.fixture.contract["allowed_writes"] = ["generated/result.txt"]
        self.fixture.contract["definition_of_done"]["artifacts"] = ["generated/result.txt"]
        self.fixture.contract["definition_of_done"]["checks"][0]["command"] = [
            sys.executable, "-c",
            "import pathlib,sys; sys.exit(pathlib.Path('generated/result.txt').read_text() != 'done\\n')"]
        result = self.fixture.run(FAKE_NESTED="1")
        self.assertEqual(result.returncode, 0, result.stdout + result.stderr)
        self.assertEqual((self.fixture.repository / "generated" / "result.txt").read_text(), "done\n")

        baseline = json.loads((self.fixture.state / "baseline.json").read_text())
        workspace = self.fixture.state / "workspace"
        patterns = self.fixture.contract["allowed_writes"]
        delivery.enforce_allowed(str(workspace), baseline, patterns)

        nested = workspace / "generated" / "deeper"
        nested.mkdir()
        (nested / "extra.txt").write_text("extra\n")
        with self.assertRaisesRegex(delivery.DeliveryError, "writes outside allowed_writes.*extra.txt"):
            delivery.enforce_allowed(str(workspace), baseline, patterns)
        (nested / "extra.txt").unlink()
        nested.rmdir()

        unrelated = workspace / "unrelated-empty"
        unrelated.mkdir()
        with self.assertRaisesRegex(delivery.DeliveryError, "writes outside allowed_writes.*unrelated-empty"):
            delivery.enforce_allowed(str(workspace), baseline, patterns)

    def test_single_check_that_changes_its_input_is_rerun(self):
        self.fixture.contract["allowed_writes"].append("check-ran.txt")
        self.fixture.contract["definition_of_done"]["checks"][0]["command"] = [
            sys.executable, "-c",
            "import pathlib,sys; p=pathlib.Path('result.txt'); m=pathlib.Path('check-ran.txt'); "
            "first=not m.exists(); ok=p.read_text() == 'done\\n'; "
            "p.write_text('changed\\n') if first else None; m.write_text('ran\\n'); sys.exit(0 if ok else 1)",
        ]
        # The first green result is stale; correction restores the file and the next round stays unchanged.
        result = self.fixture.run(FAKE_START_CORRECT="1")
        self.assertEqual(result.returncode, 0, result.stdout + result.stderr)
        self.assertEqual(self.decisions(), ["rejected", "accepted"])
        self.assertGreaterEqual(self.fixture.saved()["check_invocations"], 2)

    def test_initialization_copy_interruption_rebuilds_workspace(self):
        real_copytree = shutil.copytree
        interrupted = [False]

        def interrupt_copy(source, destination, *args, **kwargs):
            real_copytree(source, destination, *args, **kwargs)
            if os.path.realpath(source) == os.path.realpath(self.fixture.repository) and not interrupted[0]:
                interrupted[0] = True
                raise KeyboardInterrupt()

        with unittest.mock.patch.object(delivery.shutil, "copytree", side_effect=interrupt_copy):
            with self.assertRaises(delivery.Interrupted):
                self.fixture.run_in_process(FAKE_START_CORRECT="1")
        self.assertEqual(self.fixture.saved()["phase"], "initializing")
        self.assertEqual(self.fixture.run_in_process(FAKE_START_CORRECT="1"), 0)
        self.assertEqual((self.fixture.repository / "result.txt").read_text(), "done\n")

    def test_interruption_preserves_thread_log_and_requires_reconciliation(self):
        process = self.fixture.start(FAKE_EXECUTOR_MODE="interrupt-after-message")
        try:
            marker = self.fixture.logs / "last-message-written"
            deadline = time.monotonic() + 30
            while not marker.exists() and time.monotonic() < deadline:
                time.sleep(0.05)
            self.assertTrue(marker.exists(), "executor did not emit its thread ID and last message")
            argv = self.fixture.calls("executor")[0]["argv"]
            output = pathlib.Path(argv[argv.index("--output-last-message") + 1])
            wrote_to_fifo = output.is_fifo()
            process.send_signal(signal.SIGINT)
            stdout, stderr = process.communicate(timeout=10)
        finally:
            if process.poll() is None:
                process.kill()
                process.wait(timeout=5)
            process.stdout.close()
            process.stderr.close()
        self.assertEqual(process.returncode, 130, stdout + stderr)
        self.assertEqual(self.fixture.saved()["status"], "interrupted")
        first = output.parent
        result = self.fixture.run(FAKE_START_CORRECT="1")
        with self.subTest("redaction"):
            for path in self.fixture.state.rglob("*"):
                if path.is_file():
                    self.assertNotIn(b"fixture-last-message-secret", path.read_bytes(), str(path))
            self.assertTrue(wrote_to_fifo)
            self.assertFalse(output.exists())
        with self.subTest("durable thread evidence"):
            thread_id = "abcdefab-cdef-4abc-8def-abcdefabcdef"
            records = (first / "stdout.json").read_text().splitlines()
            self.assertEqual(len(records), 1)
            self.assertEqual(json.loads(records[0]), {"type": "thread.started", "thread_id": thread_id})
            self.assertEqual(result.returncode, 3, result.stdout + result.stderr)
            self.assertIn("owner reconciliation is required", result.stderr)
            self.assertEqual(len(self.fixture.calls("executor")), 1)
            self.assertTrue((first / "prompt.txt").exists())

    def test_allowed_owner_edit_during_preflight_is_rejected_after_copy(self):
        target = self.fixture.repository / "result.txt"
        target.write_text("clean base\n")
        subprocess.run(["git", "-C", str(self.fixture.repository), "add", "result.txt"], check=True)
        subprocess.run(["git", "-C", str(self.fixture.repository), "-c", "user.name=fixture",
                        "-c", "user.email=fixture@example.invalid", "-c", "commit.gpgsign=false",
                        "commit", "-q", "-m", "clean target"], check=True)
        real_status = delivery.git_status
        changed = [False]

        def change_after_first_status(repository):
            result = real_status(repository)
            if os.path.realpath(repository) == os.path.realpath(self.fixture.repository) and not changed[0]:
                changed[0] = True
                target.write_text("owner edit during preflight\n")
            return result

        with unittest.mock.patch.object(delivery, "git_status", side_effect=change_after_first_status):
            with self.assertRaisesRegex(delivery.ContractError, "acquired pre-existing changes"):
                self.fixture.run_in_process(FAKE_START_CORRECT="1")
        self.assertEqual(target.read_text(), "owner edit during preflight\n")
        self.assertEqual(self.fixture.calls("controller"), [])

    def test_git_internal_symlink_is_rejected_before_any_role(self):
        external = self.fixture.directory / "external-git-data"
        external.write_text("synthetic external data\n")
        os.symlink(external, self.fixture.repository / ".git" / "info" / "fixture-link")
        result = self.fixture.run(FAKE_START_CORRECT="1")
        self.assertEqual(result.returncode, 2)
        self.assertIn(".git/info/fixture-link", result.stderr)
        self.assertEqual(self.fixture.calls("controller"), [])

    def test_unverified_prepared_file_is_never_published(self):
        target = self.fixture.repository / "result.txt"
        target.write_text("clean base\n")
        subprocess.run(["git", "-C", str(self.fixture.repository), "add", "result.txt"], check=True)
        subprocess.run(["git", "-C", str(self.fixture.repository), "-c", "user.name=fixture",
                        "-c", "user.email=fixture@example.invalid", "-c", "commit.gpgsign=false",
                        "commit", "-q", "-m", "clean target"], check=True)

        def corrupt_copy(source, destination):
            destination.write(b"unverified synthetic bytes\n")

        with unittest.mock.patch.object(delivery.shutil, "copyfileobj", side_effect=corrupt_copy):
            with self.assertRaisesRegex(delivery.DeliveryError, "nothing was published"):
                self.fixture.run_in_process(FAKE_START_CORRECT="1")
        self.assertEqual(target.read_text(), "clean base\n")

    def test_rollback_never_overwrites_a_second_owner_version(self):
        target = self.fixture.repository / "result.txt"
        target.write_text("clean base\n")
        subprocess.run(["git", "-C", str(self.fixture.repository), "add", "result.txt"], check=True)
        subprocess.run(["git", "-C", str(self.fixture.repository), "-c", "user.name=fixture",
                        "-c", "user.email=fixture@example.invalid", "-c", "commit.gpgsign=false",
                        "commit", "-q", "-m", "clean target"], check=True)
        real_exchange = delivery.rename_exchange
        changed = [False]

        def preserve_both_versions(source, destination, *args):
            result = real_exchange(source, destination, *args)
            if source == "result.txt" and not changed[0]:
                changed[0] = True
                pathlib.Path(self.fixture.repository / destination).write_text("first racing owner version\n")
                target.write_text("second racing owner version\n")
            return result

        with unittest.mock.patch.object(delivery, "rename_exchange", side_effect=preserve_both_versions):
            with self.assertRaisesRegex(delivery.DeliveryError, "content was preserved"):
                self.fixture.run_in_process(FAKE_START_CORRECT="1")
        self.assertEqual(target.read_text(), "second racing owner version\n")
        backups = self.fixture.saved()["active_attempt"]["apply_backups"]
        backup = self.fixture.repository / backups["result.txt"]["source"]
        self.assertEqual(backup.read_text(), "first racing owner version\n")

    def test_saved_evaluate_decision_is_used_once_after_interruption(self):
        self.fixture.contract["controller_review_policy"] = "llm_evaluate"
        real_turn = delivery.Delivery.controller_turn
        interrupted = [False]

        def interrupt_after_decision(instance, phase, evidence=None, evidence_sha256=None):
            response = real_turn(instance, phase, evidence, evidence_sha256)
            if phase == "evaluate" and not interrupted[0]:
                interrupted[0] = True
                raise KeyboardInterrupt()
            return response

        with unittest.mock.patch.object(delivery.Delivery, "controller_turn", side_effect=interrupt_after_decision,
                                        autospec=True):
            with self.assertRaises(delivery.Interrupted):
                self.fixture.run_in_process(FAKE_START_CORRECT="1")
        state = self.fixture.saved()
        self.assertEqual(state["phase"], "evaluate")
        self.assertEqual(state["pending_controller_decision"]["response"]["action"], "accept")
        controller_calls = len(self.fixture.calls("controller"))
        self.assertEqual(self.fixture.run_in_process(FAKE_START_CORRECT="1"), 0)
        self.assertEqual(len(self.fixture.calls("controller")), controller_calls)
        self.assertIsNone(self.fixture.saved()["pending_controller_decision"])

    def test_multiple_reviewers_receive_identical_evidence_without_peer_verdicts(self):
        second = json.loads(json.dumps(self.fixture.contract["reviewers"][0]))
        second["id"] = "fresh-two"
        second["home"] = str(self.fixture.directory / "reviewer-two-codex-home")
        self.fixture.contract["reviewers"].append(second)
        self.fixture.contract["authorized_external_actions"].append(
            delivery.role_action("reviewer", "fresh-two", second))
        result = self.fixture.run(FAKE_START_CORRECT="1")
        self.assertEqual(result.returncode, 0, result.stdout + result.stderr)
        state = self.fixture.saved()
        evidence = json.loads((self.fixture.state / state["current_evidence"]).read_text())
        self.assertEqual([review["id"] for review in evidence["reviews"]], ["fresh", "fresh-two"])
        inputs = []
        for review in evidence["reviews"]:
            path = self.fixture.state / review["stdout"]
            reviewer_input = path.parent / "evidence-input.json"
            inputs.append(reviewer_input.read_bytes())
            self.assertEqual(json.loads(reviewer_input.read_text())["reviews"], [])
        self.assertEqual(inputs[0], inputs[1])
        self.assertEqual([review["verdict"]["evidence_sha256"] for review in evidence["reviews"]],
                         [hashlib.sha256(inputs[0]).hexdigest()] * 2)

    def test_git_routing_environment_cannot_redirect_checks_to_original(self):
        result = self.fixture.run(
            FAKE_START_CORRECT="1", GIT_DIR=str(self.fixture.repository / ".git"),
            GIT_WORK_TREE=str(self.fixture.repository), GIT_INDEX_FILE=str(self.fixture.repository / ".git" / "index"),
            GIT_CONFIG_COUNT="1", GIT_CONFIG_KEY_0="core.worktree", GIT_CONFIG_VALUE_0=str(self.fixture.repository))
        self.assertEqual(result.returncode, 0, result.stdout + result.stderr)
        self.assertEqual((self.fixture.repository / "result.txt").read_text(), "done\n")

    def test_parent_directory_swap_cannot_publish_to_symlink_target(self):
        self.fixture.contract["allowed_writes"] = ["generated", "generated/**"]
        self.fixture.contract["definition_of_done"]["artifacts"] = ["generated/result.txt"]
        self.fixture.contract["definition_of_done"]["checks"][0]["command"] = [
            sys.executable, "-c",
            "import pathlib,sys; sys.exit(pathlib.Path('generated/result.txt').read_text() != 'done\\n')"]
        external = self.fixture.directory / "external-target"
        external.mkdir()
        real_parent_is_current = delivery.parent_is_current
        checks = [0]

        def swap_parent(root, path, descriptor):
            if os.path.basename(path) == "result.txt":
                checks[0] += 1
            if os.path.basename(path) == "result.txt" and checks[0] == 2:
                os.rename(self.fixture.repository / "generated", self.fixture.repository / "moved")
                os.symlink(external, self.fixture.repository / "generated")
                return True
            return real_parent_is_current(root, path, descriptor)

        with unittest.mock.patch.object(delivery, "parent_is_current", side_effect=swap_parent):
            with self.assertRaises(delivery.DeliveryError):
                self.fixture.run_in_process(FAKE_NESTED="1")
        self.assertFalse((external / "result.txt").exists())
        self.assertFalse((self.fixture.repository / "moved" / "result.txt").exists())

    def test_owner_deletion_before_backup_is_not_undone(self):
        target = self.fixture.repository / "result.txt"
        target.write_text("clean base\n")
        subprocess.run(["git", "-C", str(self.fixture.repository), "add", "result.txt"], check=True)
        subprocess.run(["git", "-C", str(self.fixture.repository), "-c", "user.name=fixture",
                        "-c", "user.email=fixture@example.invalid", "-c", "commit.gpgsign=false",
                        "commit", "-q", "-m", "clean target"], check=True)
        real_record = delivery.path_record
        deleted = [False]

        def delete_after_prepare(path, dir_fd=None):
            record = real_record(path, dir_fd)
            if dir_fd is not None and str(path).endswith(".backup.new") and not deleted[0]:
                deleted[0] = True
                target.unlink()
            return record

        with unittest.mock.patch.object(delivery, "path_record", side_effect=delete_after_prepare):
            with self.assertRaisesRegex(delivery.DeliveryError, "accepted path changed"):
                self.fixture.run_in_process(FAKE_START_CORRECT="1")
        self.assertTrue(deleted[0])
        self.assertFalse(target.exists())

    def test_contract_hash_and_saved_copy_use_the_same_bytes_as_execution(self):
        self.fixture.write_contract()
        expected = self.fixture.contract_path.read_bytes()
        instance = delivery.Delivery(str(self.fixture.contract_path), str(self.fixture.state),
                                     hashlib.sha256(expected).hexdigest())
        changed = json.loads(expected)
        changed["task"] = "A later contract edit"
        self.fixture.contract_path.write_text(json.dumps(changed))
        with unittest.mock.patch.dict(os.environ, self.fixture.environment(FAKE_START_CORRECT="1")):
            self.assertEqual(instance.run(), 0)
        state = self.fixture.saved()
        self.assertEqual((self.fixture.state / "contract.json").read_bytes(), expected)
        self.assertEqual(state["contract_sha256"], hashlib.sha256(expected).hexdigest())
        self.fixture.contract["task"] = "A resume mismatch"
        self.assertEqual(self.fixture.run().returncode, 2)
        self.assertEqual(self.fixture.saved()["status"], "completed")

    def test_decision_file_recovers_without_repeating_controller_call(self):
        self.fixture.contract["controller_review_policy"] = "llm_evaluate"
        real_atomic = delivery.atomic_json
        interrupted = [False]

        def interrupt_decision(path, value):
            real_atomic(path, value)
            if str(path).endswith("decision.json") and self.fixture.saved().get("phase") == "evaluate" \
                    and not interrupted[0]:
                interrupted[0] = True
                raise KeyboardInterrupt()

        with unittest.mock.patch.object(delivery, "atomic_json", side_effect=interrupt_decision):
            with self.assertRaises(delivery.Interrupted):
                self.fixture.run_in_process(FAKE_START_CORRECT="1")
        self.assertEqual(self.fixture.saved()["phase"], "evaluate")
        self.assertIsNone(self.fixture.saved()["pending_controller_decision"])
        calls = len(self.fixture.calls("controller"))
        self.assertEqual(self.fixture.run_in_process(FAKE_START_CORRECT="1"), 0)
        self.assertEqual(len(self.fixture.calls("controller")), calls)

    def test_reviewer_process_file_recovers_without_repeating_reviewer(self):
        real_atomic = delivery.atomic_json
        interrupted = [False]

        def interrupt_review(path, value):
            real_atomic(path, value)
            if str(path).endswith("process.json") and "/reviews/" in str(path) and not interrupted[0]:
                interrupted[0] = True
                raise KeyboardInterrupt()

        with unittest.mock.patch.object(delivery, "atomic_json", side_effect=interrupt_review):
            with self.assertRaises(delivery.Interrupted):
                self.fixture.run_in_process(FAKE_START_CORRECT="1")
        self.assertEqual(self.fixture.saved()["phase"], "review")
        self.assertEqual(self.fixture.saved()["active_attempt"]["reviews"], [])
        calls = len(self.fixture.calls("reviewer"))
        self.assertEqual(self.fixture.run_in_process(FAKE_START_CORRECT="1"), 0)
        self.assertEqual(len(self.fixture.calls("reviewer")), calls)

    def test_changed_evidence_discards_saved_controller_decision(self):
        self.fixture.contract["controller_review_policy"] = "llm_evaluate"
        real_turn = delivery.Delivery.controller_turn
        interrupted = [False]

        def interrupt_after_decision(instance, phase, evidence=None, evidence_sha256=None):
            response = real_turn(instance, phase, evidence, evidence_sha256)
            if phase == "evaluate" and not interrupted[0]:
                interrupted[0] = True
                raise KeyboardInterrupt()
            return response

        with unittest.mock.patch.object(delivery.Delivery, "controller_turn", side_effect=interrupt_after_decision,
                                        autospec=True):
            with self.assertRaises(delivery.Interrupted):
                self.fixture.run_in_process(FAKE_START_CORRECT="1")
        os.chmod(self.fixture.state / "workspace" / "result.txt", 0o600)
        calls = len(self.fixture.calls("controller"))
        self.assertEqual(self.fixture.run_in_process(FAKE_START_CORRECT="1"), 0)
        self.assertEqual(len(self.fixture.calls("controller")), calls + 1)
        self.assertEqual((self.fixture.repository / "result.txt").stat().st_mode & 0o777, 0o600)

    def test_new_directory_recovers_between_mkdir_and_chmod(self):
        self.fixture.contract["allowed_writes"] = ["generated", "generated/**"]
        self.fixture.contract["definition_of_done"]["checks"] = [{
            "id": "directory", "external_call": False, "timeout_seconds": 10,
            "command": [sys.executable, "-c", "import pathlib,sys; sys.exit(not pathlib.Path('generated').is_dir())"],
        }]
        self.fixture.contract["definition_of_done"]["artifacts"] = []
        interrupted = [False]

        def interrupt_chmod(descriptor, mode):
            if self.fixture.saved().get("phase") == "applying" and not interrupted[0]:
                interrupted[0] = True
                raise KeyboardInterrupt()
            return os.fchmod(descriptor, mode)

        with unittest.mock.patch.object(delivery.os, "fchmod", side_effect=interrupt_chmod):
            with self.assertRaises(delivery.Interrupted):
                self.fixture.run_in_process(FAKE_EMPTY_DIR="1", FAKE_EMPTY_DIR_MODE="755")
        self.assertFalse((self.fixture.repository / "generated").exists())
        intent = self.fixture.saved()["active_attempt"]["directory_intents"]["generated"]
        self.assertFalse((self.fixture.repository / intent["temporary"]).exists())
        self.assertTrue(list(self.fixture.state.joinpath("apply-history").glob("*.rollback")))
        self.assertEqual(self.fixture.run_in_process(FAKE_EMPTY_DIR="1", FAKE_EMPTY_DIR_MODE="755"), 0)
        self.assertEqual((self.fixture.repository / "generated").stat().st_mode & 0o777, 0o755)

    def test_owner_authorization_request_stops_without_another_executor(self):
        self.fixture.contract["controller_review_policy"] = "llm_evaluate"
        result = self.fixture.run(FAKE_START_CORRECT="1", FAKE_NEEDS_OWNER="1")
        self.assertEqual(result.returncode, 5, result.stdout + result.stderr)
        state = self.fixture.saved()
        self.assertEqual(state["status"], "awaiting_owner")
        self.assertIn("named staging target", state["pending_owner_action"])
        self.assertEqual(len(self.fixture.calls("executor")), 1)
        self.assertFalse((self.fixture.repository / "result.txt").exists())
        resumed = self.fixture.run(FAKE_START_CORRECT="1", FAKE_NEEDS_OWNER="1")
        self.assertEqual(resumed.returncode, 5)
        self.assertEqual(self.fixture.saved()["status"], "awaiting_owner")
        self.assertEqual(len(self.fixture.calls("executor")), 1)

    def test_owner_deletion_between_check_and_rename_blocks_publication(self):
        target = self.fixture.repository / "result.txt"
        target.write_text("clean base\n")
        subprocess.run(["git", "-C", str(self.fixture.repository), "add", "result.txt"], check=True)
        subprocess.run(["git", "-C", str(self.fixture.repository), "-c", "user.name=fixture",
                        "-c", "user.email=fixture@example.invalid", "-c", "commit.gpgsign=false",
                        "commit", "-q", "-m", "clean target"], check=True)
        real_exchange = delivery.rename_exchange

        def delete_then_exchange(source, destination, *args):
            os.unlink(source, dir_fd=args[0])
            return real_exchange(source, destination, *args)

        with unittest.mock.patch.object(delivery, "rename_exchange", side_effect=delete_then_exchange):
            with self.assertRaises(delivery.DeliveryError):
                self.fixture.run_in_process(FAKE_START_CORRECT="1")
        self.assertFalse(target.exists())

    def test_local_core_worktree_and_git_metadata_writes_are_rejected(self):
        subprocess.run(["git", "-C", str(self.fixture.repository), "config", "core.worktree",
                        str(self.fixture.repository)], check=True)
        result = self.fixture.run(FAKE_START_CORRECT="1")
        self.assertEqual(result.returncode, 2)
        self.assertIn("core.worktree", result.stderr)
        subprocess.run(["git", "-C", str(self.fixture.repository), "config", "--unset", "core.worktree"], check=True)
        self.fixture.contract["allowed_writes"] = ["./.git/config"]
        self.fixture.contract["definition_of_done"]["artifacts"] = ["./.git/config"]
        self.fixture.write_contract()
        with self.assertRaisesRegex(delivery.ContractError, "normalized"):
            delivery.validate_contract(json.loads(self.fixture.contract_path.read_text()))
        self.fixture.contract["allowed_writes"] = ["*HEAD"]
        self.fixture.contract["definition_of_done"]["artifacts"] = [".git/HEAD"]
        self.fixture.write_contract()
        with self.assertRaisesRegex(delivery.ContractError, "literal first path segment"):
            delivery.validate_contract(json.loads(self.fixture.contract_path.read_text()))
        self.fixture.contract["allowed_writes"] = [".GIT"]
        self.fixture.contract["definition_of_done"]["artifacts"] = [".GIT/HEAD"]
        self.fixture.write_contract()
        with self.assertRaisesRegex(delivery.ContractError, "Git metadata"):
            delivery.validate_contract(json.loads(self.fixture.contract_path.read_text()))

    def test_completed_check_process_recovers_without_another_invocation(self):
        self.fixture.contract["definition_of_done"]["checks"][0]["external_call"] = True
        check = self.fixture.contract["definition_of_done"]["checks"][0]
        self.fixture.contract["authorized_external_actions"].append(
            delivery.canonical_action("check", check["id"], check["command"]))
        real_atomic = delivery.atomic_json
        interrupted = [False]

        def interrupt_check(path, value):
            real_atomic(path, value)
            if str(path).endswith("process.json") and "/checks/" in str(path) and not interrupted[0]:
                interrupted[0] = True
                raise KeyboardInterrupt()

        with unittest.mock.patch.object(delivery, "atomic_json", side_effect=interrupt_check):
            with self.assertRaises(delivery.Interrupted):
                self.fixture.run_in_process(FAKE_START_CORRECT="1")
        self.assertEqual(self.fixture.saved()["phase"], "checks")
        self.assertEqual(self.fixture.saved()["active_attempt"]["checks"], [])
        invocations = self.fixture.saved()["check_invocations"]
        self.assertEqual(self.fixture.run_in_process(FAKE_START_CORRECT="1"), 0)
        self.assertEqual(self.fixture.saved()["check_invocations"], invocations)

    def test_external_check_without_saved_result_is_never_repeated(self):
        self.fixture.contract["definition_of_done"]["checks"][0]["external_call"] = True
        check = self.fixture.contract["definition_of_done"]["checks"][0]
        self.fixture.contract["authorized_external_actions"].append(
            delivery.canonical_action("check", check["id"], check["command"]))
        real_atomic = delivery.atomic_json
        interrupted = [False]

        def before_check_result(path, value):
            if str(path).endswith("process.json") and "/checks/" in str(path) and not interrupted[0]:
                interrupted[0] = True
                raise KeyboardInterrupt()
            real_atomic(path, value)

        with unittest.mock.patch.object(delivery, "atomic_json", side_effect=before_check_result):
            with self.assertRaises(delivery.Interrupted):
                self.fixture.run_in_process(FAKE_START_CORRECT="1")
        invocations = self.fixture.saved()["check_invocations"]
        with self.assertRaisesRegex(delivery.DeliveryError, "owner reconciliation is required"):
            self.fixture.run_in_process(FAKE_START_CORRECT="1")
        self.assertEqual(self.fixture.saved()["check_invocations"], invocations)

    def test_first_controller_decision_recovers_session_id(self):
        self.fixture.contract["controller_review_policy"] = "llm_evaluate"
        real_atomic = delivery.atomic_json
        interrupted = [False]

        def interrupt_plan_decision(path, value):
            real_atomic(path, value)
            if str(path).endswith("decision.json") and self.fixture.saved().get("phase") == "plan" \
                    and not interrupted[0]:
                interrupted[0] = True
                raise KeyboardInterrupt()

        with unittest.mock.patch.object(delivery, "atomic_json", side_effect=interrupt_plan_decision):
            with self.assertRaises(delivery.Interrupted):
                self.fixture.run_in_process(FAKE_START_CORRECT="1")
        state = self.fixture.saved()
        state["controller_session_id"] = None
        self.fixture.state.joinpath("state.json").write_text(json.dumps(state))
        self.assertEqual(self.fixture.run_in_process(FAKE_START_CORRECT="1"), 0)
        calls = self.fixture.calls("controller")
        self.assertEqual(len(calls), 2)
        self.assertEqual(calls[1]["argv"][:2], ["-S", "01KCONTROLLER000000000000001"])

    def test_controller_process_recovers_when_decision_file_was_not_written(self):
        self.fixture.contract["controller_review_policy"] = "llm_evaluate"
        real_atomic = delivery.atomic_json
        interrupted = [False]

        def before_plan_decision(path, value):
            if str(path).endswith("decision.json") and self.fixture.saved().get("phase") == "plan" \
                    and not interrupted[0]:
                interrupted[0] = True
                raise KeyboardInterrupt()
            real_atomic(path, value)

        with unittest.mock.patch.object(delivery, "atomic_json", side_effect=before_plan_decision):
            with self.assertRaises(delivery.Interrupted):
                self.fixture.run_in_process(FAKE_START_CORRECT="1")
        calls = len(self.fixture.calls("controller"))
        self.assertEqual(self.fixture.run_in_process(FAKE_START_CORRECT="1"), 0)
        self.assertEqual(len(self.fixture.calls("controller")), calls + 1)
        self.assertEqual(self.fixture.saved()["controller_session_id"], "01KCONTROLLER000000000000001")

    def test_interruption_before_first_codex_start_does_not_resume_missing_session(self):
        real_run_process = delivery.run_process
        interrupted = [False]

        def before_executor(command, *args, **kwargs):
            if any(str(FAKE) in argument for argument in command) and "executor" in command and not interrupted[0]:
                interrupted[0] = True
                raise KeyboardInterrupt()
            return real_run_process(command, *args, **kwargs)

        with unittest.mock.patch.object(delivery, "run_process", side_effect=before_executor):
            with self.assertRaises(delivery.Interrupted):
                self.fixture.run_in_process(FAKE_START_CORRECT="1")
        self.assertFalse(self.fixture.saved()["executor_started"])
        intent_id = self.fixture.saved()["intents"][-1]["intent_id"]
        self.fixture.reconcile(intent_id, "not_started", "allow_retry")
        self.assertEqual(self.fixture.run_in_process(FAKE_START_CORRECT="1"), 0)
        executors = self.fixture.calls("executor")
        self.assertEqual(len(executors), 1)
        self.assertEqual(executors[0]["argv"][0], "--model")

    def test_needs_authorization_during_plan_is_stable_and_stops_before_executor(self):
        result = self.fixture.run(FAKE_NEEDS_OWNER_PLAN="1")
        self.assertEqual(result.returncode, 5, result.stdout + result.stderr)
        self.assertEqual(self.fixture.saved()["status"], "awaiting_owner")
        self.assertEqual(self.fixture.calls("executor"), [])
        self.assertEqual(self.fixture.calls("reviewer"), [])
        self.assertEqual(self.fixture.run(FAKE_NEEDS_OWNER_PLAN="1").returncode, 5)
        self.assertEqual(len(self.fixture.calls("controller")), 1)

    def test_interrupted_initialization_restores_saved_contract(self):
        real_write = delivery.atomic_write
        interrupted = [False]

        def before_contract_copy(path, text):
            if str(path).endswith("state/contract.json") and not interrupted[0]:
                interrupted[0] = True
                pathlib.Path(path).write_text('{"partial"')
                raise KeyboardInterrupt()
            real_write(path, text)

        with unittest.mock.patch.object(delivery, "atomic_write", side_effect=before_contract_copy):
            with self.assertRaises(delivery.Interrupted):
                self.fixture.run_in_process(FAKE_START_CORRECT="1")
        self.assertEqual((self.fixture.state / "contract.json").read_text(), '{"partial"')
        self.assertEqual(self.fixture.run_in_process(FAKE_START_CORRECT="1"), 0)
        self.assertEqual((self.fixture.state / "contract.json").read_bytes(), self.fixture.contract_path.read_bytes())

    def test_large_controller_prompt_uses_saved_file_instead_of_huge_argv(self):
        self.fixture.contract["task"] = "Write result.txt containing exactly done. " + "x" * 40000
        result = self.fixture.run(FAKE_START_CORRECT="1")
        self.assertEqual(result.returncode, 0, result.stdout + result.stderr)
        controller = self.fixture.calls("controller")[0]
        prompt_argument = controller["argv"][controller["argv"].index("-p") + 1]
        self.assertLess(len(prompt_argument), 1000)
        prompt_path = self.fixture.state / "turns" / "controller-0001" / "prompt.txt"
        self.assertGreater(prompt_path.stat().st_size, 40000)

    def test_unresolved_external_check_blocks_the_entire_next_round(self):
        self.fixture.state = self.fixture.directory / "[draft]"
        self.fixture.contract["allowed_writes"].append("generated.txt")
        self.fixture.contract["definition_of_done"]["checks"].append({
            "id": "generate", "external_call": True, "timeout_seconds": 10,
            "command": [sys.executable, "-c", "import pathlib; pathlib.Path('generated.txt').write_text('once\\n')"],
        })
        check = self.fixture.contract["definition_of_done"]["checks"][-1]
        self.fixture.contract["authorized_external_actions"].append(
            delivery.canonical_action("check", check["id"], check["command"]))
        real_atomic = delivery.atomic_json
        interrupted = [False]

        def before_external_result(path, value):
            if str(path).endswith("process.json") and "/checks/generate-turn-" in str(path) and not interrupted[0]:
                interrupted[0] = True
                raise KeyboardInterrupt()
            real_atomic(path, value)

        with unittest.mock.patch.object(delivery, "atomic_json", side_effect=before_external_result):
            with self.assertRaises(delivery.Interrupted):
                self.fixture.run_in_process(FAKE_START_CORRECT="1", FAKE_TWO_CHECKS="1")
        self.assertEqual(len(self.fixture.saved()["active_attempt"]["checks"]), 1)
        invocations = self.fixture.saved()["check_invocations"]
        with self.assertRaisesRegex(delivery.DeliveryError, "owner reconciliation is required"):
            self.fixture.run_in_process(FAKE_START_CORRECT="1", FAKE_TWO_CHECKS="1")
        self.assertEqual(self.fixture.saved()["check_invocations"], invocations)

    def test_rollback_preserves_owner_edit_to_published_inode(self):
        self.fixture.contract["allowed_writes"] = ["generated", "generated/**"]
        self.fixture.contract["definition_of_done"]["artifacts"] = ["generated/result.txt"]
        self.fixture.contract["definition_of_done"]["checks"][0]["command"] = [
            sys.executable, "-c",
            "import pathlib,sys; sys.exit(pathlib.Path('generated/result.txt').read_text() != 'done\\n')"]
        external = self.fixture.directory / "external-target"
        external.mkdir()
        real_parent_is_current = delivery.parent_is_current
        real_rename = delivery.rename_noreplace
        checks = [0]

        def swap_and_edit(root, path, descriptor):
            if os.path.basename(path) == "result.txt":
                checks[0] += 1
            if os.path.basename(path) == "result.txt" and checks[0] == 2:
                os.rename(self.fixture.repository / "generated", self.fixture.repository / "moved")
                os.symlink(external, self.fixture.repository / "generated")
                return True
            if os.path.basename(path) == "result.txt" and checks[0] == 3:
                (self.fixture.repository / "moved" / "result.txt").write_text("owner edited published inode\n")
            return real_parent_is_current(root, path, descriptor)

        def replace_before_quarantine(source, destination, *args):
            if str(destination).endswith(".rollback"):
                replacement = self.fixture.repository / "moved" / "owner-replacement"
                replacement.write_text("owner atomic replacement during rollback\n")
                os.replace(replacement, self.fixture.repository / "moved" / "result.txt")
            return real_rename(source, destination, *args)

        with unittest.mock.patch.object(delivery, "parent_is_current", side_effect=swap_and_edit):
            with unittest.mock.patch.object(delivery, "rename_noreplace", side_effect=replace_before_quarantine):
                with self.assertRaises(delivery.DeliveryError):
                    self.fixture.run_in_process(FAKE_NESTED="1")
        self.assertFalse((self.fixture.repository / "moved" / "result.txt").exists())
        events = [json.loads(line) for line in (self.fixture.state / "events.jsonl").read_text().splitlines()]
        retained = self.fixture.state / [event for event in events if event["kind"] == "apply_rollback_quarantined"][-1]["retained"]
        self.assertEqual(retained.read_text(), "owner atomic replacement during rollback\n")
        self.assertFalse((external / "result.txt").exists())

    def test_controller_unknown_exit_is_never_accepted_or_repeated(self):
        real_atomic = delivery.atomic_json
        interrupted = [False]

        def before_controller_process(path, value):
            if str(path).endswith("process.json") and "/turns/controller-" in str(path) and not interrupted[0]:
                interrupted[0] = True
                raise KeyboardInterrupt()
            real_atomic(path, value)

        with unittest.mock.patch.object(delivery, "atomic_json", side_effect=before_controller_process):
            with self.assertRaises(delivery.Interrupted):
                self.fixture.run_in_process(FAKE_START_CORRECT="1")
        calls = len(self.fixture.calls("controller"))
        with self.assertRaisesRegex(delivery.DeliveryError, "owner reconciliation is required"):
            self.fixture.run_in_process(FAKE_START_CORRECT="1")
        self.assertEqual(len(self.fixture.calls("controller")), calls)
        self.assertEqual(self.fixture.saved()["status"], "failed")

    def test_controller_invokes_configured_model_alias(self):
        self.fixture.contract["controller_review_policy"] = "llm_evaluate"
        controller = self.fixture.contract["controller"]
        controller.update({"model": "k3.1-pro", "model_alias": "kimi-code/k3.1-pro",
                           "service_type": "kimi", "service_vendor": "moonshot",
                           "service_endpoint": "https://api.kimi.ai/coding/v1"})
        self.fixture.contract["authorized_external_actions"][0] = delivery.role_action(
            "controller", "", controller)
        home = pathlib.Path(controller["home"])
        home.mkdir(mode=0o700)
        home.joinpath("config.toml").write_text(
            '[models."kimi-code/k3.1-pro"]\nprovider = "managed:kimi-code"\nmodel = "k3.1-pro"\n'
            'max_context_size = 1048576\n\n[providers."managed:kimi-code"]\ntype = "kimi"\n'
            'base_url = "https://api.kimi.ai/coding/v1"\n')
        result = self.fixture.run(FAKE_START_CORRECT="1", FAKE_KIMI_UPSTREAM_MODEL="k3.1-pro")
        self.assertEqual(result.returncode, 0, result.stdout + result.stderr)
        calls = self.fixture.calls("controller")
        self.assertGreaterEqual(len(calls), 2)
        for call in calls:
            self.assertEqual(call["argv"][call["argv"].index("--model") + 1], "kimi-code/k3.1-pro")
        process = json.loads(next(self.fixture.state.glob("turns/controller-0001/process.json")).read_text())
        self.assertEqual(process["controller_identity"]["model"], "k3.1-pro")
        self.assertEqual(process["controller_identity"]["model_alias"], "kimi-code/k3.1-pro")

    def test_controller_cli_failure_preserves_diagnostic_for_reconciliation(self):
        result = self.fixture.run(FAKE_CONTROLLER_CONFIG_ERROR="1")
        self.assertEqual(result.returncode, 3, result.stdout + result.stderr)
        self.assertIn("Kimi controller CLI failed with exit 1", result.stderr)
        self.assertIn("positive max_context_size", result.stderr)
        self.assertNotIn("session.resume_hint", result.stderr)
        self.assertEqual(len(self.fixture.calls("controller")), 1)
        intent = self.fixture.saved()["intents"][0]
        self.assertEqual(intent["status"], "started")
        process = json.loads(next(self.fixture.state.glob("turns/controller-0001/process.json")).read_text())
        self.assertEqual(process["exit_code"], 1)
        reconciled = self.fixture.reconcile(intent["intent_id"], "not_started", "allow_retry")
        self.assertEqual(reconciled["status"], "ready")
        intent = self.fixture.saved()["intents"][0]
        self.assertEqual(intent["reconciliation"]["decision"], "allow_retry")
        self.assertEqual(intent["actual"]["availability"], "not_applicable")
        self.assertEqual(len(self.fixture.calls("controller")), 1)

    def test_numeric_secret_in_reviewer_fifo_is_redacted(self):
        result = self.fixture.run(FAKE_START_CORRECT="1", FAKE_REVIEWER_NUMERIC="1", FIXTURE_API_TOKEN="123456")
        self.assertEqual(result.returncode, 0, result.stdout + result.stderr)
        state = self.fixture.saved()
        evidence = json.loads((self.fixture.state / state["current_evidence"]).read_text())
        verdict = evidence["reviews"][0]["verdict"]
        self.assertEqual(verdict["summary"], "value=[REDACTED]")
        self.assertNotIn("123456", json.dumps(evidence))

    def test_executor_intent_does_not_forget_an_existing_session(self):
        real_run_process = delivery.run_process
        executor_turns = [0]

        def interrupt_second_executor(command, *args, **kwargs):
            if "executor" in command:
                executor_turns[0] += 1
                if executor_turns[0] == 2:
                    pathlib.Path(kwargs["start_marker"]).write_text("intent\n")
                    raise KeyboardInterrupt()
            return real_run_process(command, *args, **kwargs)

        with unittest.mock.patch.object(delivery, "run_process", side_effect=interrupt_second_executor):
            with self.assertRaises(delivery.Interrupted):
                self.fixture.run_in_process()
        self.assertTrue(self.fixture.saved()["executor_started"])
        intent_id = self.fixture.saved()["intents"][-1]["intent_id"]
        self.fixture.reconcile(intent_id, "not_started", "allow_retry")
        self.assertEqual(self.fixture.run_in_process(), 0)
        executors = self.fixture.calls("executor")
        self.assertEqual(len(executors), 2)
        self.assertEqual(executors[-1]["argv"][0], "resume")

    def test_owner_branch_change_during_apply_blocks_completion(self):
        real_git_state = delivery.git_state
        applying_calls = [0]

        def switch_branch(repository):
            if os.path.realpath(repository) == os.path.realpath(self.fixture.repository) \
                    and self.fixture.saved().get("phase") == "applying":
                applying_calls[0] += 1
                if applying_calls[0] == 2:
                    subprocess.run(["git", "-C", str(self.fixture.repository), "checkout", "-q", "-b", "owner-branch"],
                                   check=True)
            return real_git_state(repository)

        with unittest.mock.patch.object(delivery, "git_state", side_effect=switch_branch):
            with self.assertRaisesRegex(delivery.DeliveryError, "Git state changed during apply"):
                self.fixture.run_in_process(FAKE_START_CORRECT="1")
        self.assertEqual(self.fixture.saved()["status"], "failed")
        branch = subprocess.run(["git", "-C", str(self.fixture.repository), "branch", "--show-current"],
                                check=True, capture_output=True, text=True).stdout.strip()
        self.assertEqual(branch, "owner-branch")

    def test_forbidden_executor_partial_write_blocks_checks_on_recovery(self):
        real_run_process = delivery.run_process
        interrupted = [False]

        def interrupt_with_forbidden_write(command, *args, **kwargs):
            if "executor" in command and not interrupted[0]:
                interrupted[0] = True
                pathlib.Path(args[0], "forbidden.txt").write_text("partial forbidden write\n")
                raise KeyboardInterrupt()
            return real_run_process(command, *args, **kwargs)

        with unittest.mock.patch.object(delivery, "run_process", side_effect=interrupt_with_forbidden_write):
            with self.assertRaises(delivery.Interrupted):
                self.fixture.run_in_process(FAKE_START_CORRECT="1")
        self.assertEqual(self.fixture.saved()["check_invocations"], 0)
        with self.assertRaisesRegex(delivery.DeliveryError, "writes outside allowed_writes.*forbidden.txt"):
            self.fixture.run_in_process(FAKE_START_CORRECT="1")
        self.assertEqual(self.fixture.saved()["check_invocations"], 0)

    def test_first_executor_intent_without_ack_requires_reconciliation(self):
        real_run_process = delivery.run_process
        interrupted = [False]

        def interrupt_intent(command, *args, **kwargs):
            if "executor" in command and not interrupted[0]:
                interrupted[0] = True
                pathlib.Path(kwargs["start_marker"]).write_text("intent\n")
                raise KeyboardInterrupt()
            return real_run_process(command, *args, **kwargs)

        with unittest.mock.patch.object(delivery, "run_process", side_effect=interrupt_intent):
            with self.assertRaises(delivery.Interrupted):
                self.fixture.run_in_process(FAKE_START_CORRECT="1")
        self.assertFalse(self.fixture.saved()["executor_started"])
        with self.assertRaisesRegex(delivery.DeliveryError, "owner reconciliation is required"):
            self.fixture.run_in_process(FAKE_START_CORRECT="1")
        self.assertEqual(self.fixture.calls("executor"), [])

    def test_concurrent_owner_directory_is_retained_without_reverse_exchange(self):
        target = self.fixture.repository / "result.txt"
        target.write_text("clean base\n")
        subprocess.run(["git", "-C", str(self.fixture.repository), "add", "result.txt"], check=True)
        subprocess.run(["git", "-C", str(self.fixture.repository), "-c", "user.name=fixture",
                        "-c", "user.email=fixture@example.invalid", "-c", "commit.gpgsign=false",
                        "commit", "-q", "-m", "clean target"], check=True)
        real_exchange = delivery.rename_exchange

        def create_owner_directory(source, destination, *args):
            if source == "result.txt":
                os.unlink(source, dir_fd=args[0])
                os.mkdir(source, 0o700, dir_fd=args[0])
                directory_fd = os.open(source, os.O_RDONLY | os.O_DIRECTORY, dir_fd=args[0])
                fd = os.open("owner.txt", os.O_WRONLY | os.O_CREAT | os.O_EXCL, 0o600, dir_fd=directory_fd)
                with os.fdopen(fd, "w") as stream:
                    stream.write("owner directory content\n")
                os.close(directory_fd)
            return real_exchange(source, destination, *args)

        with unittest.mock.patch.object(delivery, "rename_exchange", side_effect=create_owner_directory):
            with self.assertRaises(delivery.DeliveryError):
                self.fixture.run_in_process(FAKE_START_CORRECT="1")
        self.assertEqual(target.read_text(), "done\n")
        retained = [path for path in (self.fixture.state / "apply-history").glob("*.rollback") if path.is_dir()]
        self.assertEqual(len(retained), 1)
        self.assertEqual((retained[0] / "owner.txt").read_text(), "owner directory content\n")

    def test_executor_tag_mutation_is_detected_before_checks(self):
        result = self.fixture.run(FAKE_START_CORRECT="1", FAKE_EXECUTOR_MODE="git-tag")
        self.assertEqual(result.returncode, 3)
        self.assertIn("Git state changed", result.stderr)
        self.assertEqual(self.fixture.saved()["check_invocations"], 0)

    def test_github_and_gitignore_are_not_mistaken_for_git_metadata(self):
        self.fixture.contract["allowed_writes"] += [".github/workflows/ci.yml", ".gitignore"]
        self.fixture.write_contract()
        validated = delivery.validate_contract(json.loads(self.fixture.contract_path.read_text()))
        self.assertIn(".github/workflows/ci.yml", validated["allowed_writes"])
        self.assertIn(".gitignore", validated["allowed_writes"])

    def test_short_secret_environment_is_rejected_before_any_call(self):
        result = self.fixture.run(FAKE_START_CORRECT="1", FIXTURE_API_TOKEN="123")
        self.assertEqual(result.returncode, 2)
        self.assertIn("FIXTURE_API_TOKEN", result.stderr)
        self.assertNotIn("123", result.stderr)
        self.assertEqual(self.fixture.calls("controller"), [])

    def test_wall_budget_stops_apply_before_original_write(self):
        real_remaining = delivery.Delivery.remaining_seconds

        def expired_at_apply(instance):
            if instance.state.get("phase") == "applying":
                raise delivery.DeliveryError("wall-clock budget exhausted")
            return real_remaining(instance)

        with unittest.mock.patch.object(delivery.Delivery, "remaining_seconds", side_effect=expired_at_apply,
                                        autospec=True):
            with self.assertRaisesRegex(delivery.DeliveryError, "wall-clock budget"):
                self.fixture.run_in_process(FAKE_START_CORRECT="1")
        self.assertFalse((self.fixture.repository / "result.txt").exists())

    def test_finish_accepted_never_clears_attempt_while_applying(self):
        real_save = delivery.Delivery.save

        def check_transition(instance):
            if instance.state.get("active_attempt") is None:
                self.assertNotEqual(instance.state.get("phase"), "applying")
            return real_save(instance)

        with unittest.mock.patch.object(delivery.Delivery, "save", side_effect=check_transition, autospec=True):
            self.assertEqual(self.fixture.run_in_process(FAKE_START_CORRECT="1"), 0)

    def test_delete_head_is_a_clean_failed_exit(self):
        result = self.fixture.run(FAKE_START_CORRECT="1", FAKE_EXECUTOR_MODE="delete-head")
        self.assertEqual(result.returncode, 3, result.stdout + result.stderr)
        self.assertNotIn("Traceback", result.stderr)
        self.assertEqual(self.fixture.saved()["status"], "failed")

    def test_git_root_mode_is_part_of_git_state(self):
        before = delivery.git_state(str(self.fixture.repository))
        os.chmod(self.fixture.repository / ".git", 0o700)
        after = delivery.git_state(str(self.fixture.repository))
        self.assertNotEqual(before["metadata_sha256"], after["metadata_sha256"])

    def test_wall_budget_after_file_prepare_precedes_original_write(self):
        real_remaining = delivery.Delivery.remaining_seconds
        applying_calls = [0]

        def expire_during_apply(instance):
            if instance.state.get("phase") == "applying":
                applying_calls[0] += 1
                if applying_calls[0] == 3:
                    raise delivery.DeliveryError("wall-clock budget exhausted")
            return real_remaining(instance)

        with unittest.mock.patch.object(delivery.Delivery, "remaining_seconds", side_effect=expire_during_apply,
                                        autospec=True):
            with self.assertRaisesRegex(delivery.DeliveryError, "wall-clock budget"):
                self.fixture.run_in_process(FAKE_START_CORRECT="1")
        self.assertEqual(applying_calls[0], 3)
        self.assertFalse((self.fixture.repository / "result.txt").exists())

    def test_executor_process_file_recovers_without_repeating_executor(self):
        real_atomic = delivery.atomic_json
        interrupted = [False]

        def interrupt_executor(path, value):
            real_atomic(path, value)
            if str(path).endswith("process.json") and "/executor-turn-" in str(path) and not interrupted[0]:
                interrupted[0] = True
                raise KeyboardInterrupt()

        with unittest.mock.patch.object(delivery, "atomic_json", side_effect=interrupt_executor):
            with self.assertRaises(delivery.Interrupted):
                self.fixture.run_in_process(FAKE_START_CORRECT="1", FAKE_EXECUTOR_MODE="secret-message")
        self.assertEqual(self.fixture.saved()["phase"], "executor")
        message = next(self.fixture.state.glob("checkpoints/*/*/executor-turn-*/last-message.txt"))
        self.assertEqual(message.read_text(), "[REDACTED]")
        calls = len(self.fixture.calls("executor"))
        self.assertEqual(self.fixture.run_in_process(FAKE_START_CORRECT="1"), 0)
        self.assertEqual(len(self.fixture.calls("executor")), calls)

    def test_executor_last_message_mutation_is_not_recovered(self):
        real_atomic = delivery.atomic_json

        def stop_after_process(path, value):
            real_atomic(path, value)
            if str(path).endswith("process.json") and "/executor-turn-" in str(path):
                raise KeyboardInterrupt()

        with unittest.mock.patch.object(delivery, "atomic_json", side_effect=stop_after_process):
            with self.assertRaises(delivery.Interrupted):
                self.fixture.run_in_process(FAKE_START_CORRECT="1")
        directory = next(self.fixture.state.glob("checkpoints/*/*/executor-turn-*"))
        message = directory / "last-message.txt"
        process = json.loads((directory / "process.json").read_text())
        self.assertEqual(process["last_message_sha256"], hashlib.sha256(message.read_bytes()).hexdigest())
        message.write_text("changed after interruption")
        with self.assertRaisesRegex(delivery.DeliveryError, "last-message.*changed"):
            self.fixture.run_in_process(FAKE_START_CORRECT="1")
        self.assertEqual(self.fixture.saved()["check_invocations"], 0)
        self.assertEqual(len(self.fixture.calls("executor")), 1)

    def test_reviewer_start_without_process_is_never_repeated(self):
        real_atomic = delivery.atomic_json
        interrupted = [False]

        def before_review_process(path, value):
            if str(path).endswith("process.json") and "/reviews/" in str(path) and not interrupted[0]:
                interrupted[0] = True
                raise KeyboardInterrupt()
            real_atomic(path, value)

        with unittest.mock.patch.object(delivery, "atomic_json", side_effect=before_review_process):
            with self.assertRaises(delivery.Interrupted):
                self.fixture.run_in_process(FAKE_START_CORRECT="1")
        calls = len(self.fixture.calls("reviewer"))
        with self.assertRaisesRegex(delivery.DeliveryError, "owner reconciliation is required"):
            self.fixture.run_in_process(FAKE_START_CORRECT="1")
        self.assertEqual(len(self.fixture.calls("reviewer")), calls)
        self.assertEqual(self.fixture.saved()["status"], "failed")

    def test_applying_rejects_substituted_evidence_and_workspace(self):
        interrupted = [False]

        def interrupt_apply(instance, evidence_hash):
            if not interrupted[0]:
                interrupted[0] = True
                raise KeyboardInterrupt()
            self.fail("unexpected apply call")

        with unittest.mock.patch.object(delivery.Delivery, "apply_accepted", side_effect=interrupt_apply,
                                        autospec=True):
            with self.assertRaises(delivery.Interrupted):
                self.fixture.run_in_process(FAKE_START_CORRECT="1")
        state = self.fixture.saved()
        self.assertEqual(state["phase"], "applying")
        evidence_path = self.fixture.state / state["current_evidence"]
        evidence = json.loads(evidence_path.read_text())
        (self.fixture.state / "workspace" / "result.txt").write_text("substituted\n")
        evidence["tree_sha256"] = hashlib.sha256(
            delivery.json_text(delivery.snapshot_tree(self.fixture.state / "workspace")).encode("utf-8")).hexdigest()
        evidence_path.write_text(delivery.json_text(evidence))
        with self.assertRaisesRegex(delivery.DeliveryError, "accepted evidence changed"):
            self.fixture.run_in_process(FAKE_START_CORRECT="1")
        self.assertFalse((self.fixture.repository / "result.txt").exists())

    def test_wall_budget_before_exchange_preserves_existing_file(self):
        target = self.fixture.repository / "result.txt"
        target.write_text("clean base\n")
        subprocess.run(["git", "-C", str(self.fixture.repository), "add", "result.txt"], check=True)
        subprocess.run(["git", "-C", str(self.fixture.repository), "-c", "user.name=fixture",
                        "-c", "user.email=fixture@example.invalid", "-c", "commit.gpgsign=false",
                        "commit", "-q", "-m", "clean target"], check=True)
        real_remaining = delivery.Delivery.remaining_seconds
        applying_calls = [0]

        def expire_before_exchange(instance):
            if instance.state.get("phase") == "applying":
                applying_calls[0] += 1
                if applying_calls[0] == 3:
                    raise delivery.DeliveryError("wall-clock budget exhausted")
            return real_remaining(instance)

        with unittest.mock.patch.object(delivery.Delivery, "remaining_seconds", side_effect=expire_before_exchange,
                                        autospec=True):
            with self.assertRaisesRegex(delivery.DeliveryError, "wall-clock budget"):
                self.fixture.run_in_process(FAKE_START_CORRECT="1")
        self.assertEqual(applying_calls[0], 3)
        self.assertEqual(target.read_text(), "clean base\n")
        self.assertEqual(list(self.fixture.repository.glob(".supervised-delivery-*")), [])

    def test_unresolved_reviewer_blocks_a_later_attempt(self):
        real_atomic = delivery.atomic_json
        interrupted = [False]

        def before_review_process(path, value):
            if str(path).endswith("process.json") and "/reviews/" in str(path) and not interrupted[0]:
                interrupted[0] = True
                raise KeyboardInterrupt()
            real_atomic(path, value)

        with unittest.mock.patch.object(delivery, "atomic_json", side_effect=before_review_process):
            with self.assertRaises(delivery.Interrupted):
                self.fixture.run_in_process(FAKE_START_CORRECT="1")
        (self.fixture.state / "workspace" / "result.txt").write_text("stale\n")
        calls = len(self.fixture.calls("reviewer"))
        with self.assertRaisesRegex(delivery.DeliveryError, "owner reconciliation is required"):
            self.fixture.run_in_process(FAKE_START_CORRECT="1")
        self.assertEqual(len(self.fixture.calls("reviewer")), calls)
        self.assertEqual(self.fixture.saved()["active_attempt"]["number"], 1)

    def test_evidence_change_during_controller_decision_is_not_accepted(self):
        self.fixture.contract["controller_review_policy"] = "llm_evaluate"
        real_decision = delivery.Delivery.controller_decision
        changed = [False]

        def change_evidence(instance, phase, *args):
            decision = real_decision(instance, phase, *args)
            if phase == "evaluate" and not changed[0]:
                changed[0] = True
                path = self.fixture.state / instance.state["current_evidence"]
                evidence = json.loads(path.read_text())
                evidence["reviews"][0]["verdict"]["summary"] = "substituted after the controller decision"
                path.write_text(delivery.json_text(evidence))
            return decision

        with unittest.mock.patch.object(delivery.Delivery, "controller_decision", side_effect=change_evidence,
                                        autospec=True):
            with self.assertRaisesRegex(delivery.DeliveryError, "changed during controller evaluation"):
                self.fixture.run_in_process(FAKE_START_CORRECT="1")
        self.assertTrue(changed[0])
        self.assertFalse((self.fixture.repository / "result.txt").exists())

    def test_interrupt_immediately_after_exchange_preserves_owner_version_without_swap(self):
        target = self.fixture.repository / "result.txt"
        target.write_text("clean base\n")
        subprocess.run(["git", "-C", str(self.fixture.repository), "add", "result.txt"], check=True)
        subprocess.run(["git", "-C", str(self.fixture.repository), "-c", "user.name=fixture",
                        "-c", "user.email=fixture@example.invalid", "-c", "commit.gpgsign=false",
                        "commit", "-q", "-m", "clean target"], check=True)
        real_exchange = delivery.rename_exchange
        interrupted = [False]

        def interrupt_after_exchange(source, destination, *args):
            if not interrupted[0]:
                target.write_text("latest owner version\n")
            result = real_exchange(source, destination, *args)
            if not interrupted[0]:
                interrupted[0] = True
                raise KeyboardInterrupt()
            return result

        with unittest.mock.patch.object(delivery, "rename_exchange", side_effect=interrupt_after_exchange):
            with self.assertRaises(delivery.Interrupted):
                self.fixture.run_in_process(FAKE_START_CORRECT="1")
        self.assertTrue(interrupted[0])
        self.assertEqual(target.read_text(), "done\n")
        self.assertEqual(list(self.fixture.repository.glob(".supervised-delivery-*")), [])
        self.assertTrue(any(path.read_text() == "latest owner version\n"
                            for path in (self.fixture.state / "apply-history").glob("*.rollback")))

    def test_evidence_changed_before_evaluate_cannot_forge_a_failed_check(self):
        real_review_phase = delivery.Delivery.review_phase
        changed = [False]

        def tamper_published_evidence(instance, checkpoint):
            real_review_phase(instance, checkpoint)
            if instance.state["phase"] == "evaluate" and not changed[0]:
                changed[0] = True
                path = self.fixture.state / instance.state["current_evidence"]
                evidence = json.loads(path.read_text())
                evidence["checks"][0]["exit_code"] = 1
                path.write_text(delivery.json_text(evidence))

        with unittest.mock.patch.object(delivery.Delivery, "review_phase", side_effect=tamper_published_evidence,
                                        autospec=True):
            with self.assertRaisesRegex(delivery.DeliveryError, "changed before controller evaluation"):
                self.fixture.run_in_process(FAKE_START_CORRECT="1")
        self.assertTrue(changed[0])
        self.assertFalse((self.fixture.repository / "result.txt").exists())

    def test_interrupt_during_file_prepare_cleans_partial_file(self):
        target = self.fixture.repository / "result.txt"
        target.write_text("clean base\n")
        subprocess.run(["git", "-C", str(self.fixture.repository), "add", "result.txt"], check=True)
        subprocess.run(["git", "-C", str(self.fixture.repository), "-c", "user.name=fixture",
                        "-c", "user.email=fixture@example.invalid", "-c", "commit.gpgsign=false",
                        "commit", "-q", "-m", "clean target"], check=True)
        with unittest.mock.patch.object(delivery.shutil, "copyfileobj", side_effect=KeyboardInterrupt()):
            with self.assertRaises(delivery.Interrupted):
                self.fixture.run_in_process(FAKE_START_CORRECT="1")
        self.assertEqual(target.read_text(), "clean base\n")
        self.assertEqual(list(self.fixture.repository.glob(".supervised-delivery-*")), [])

    def test_evidence_publication_hard_stop_recovers_without_repeating_review(self):
        real_atomic_write = delivery.atomic_write_noreplace
        stopped = [False]

        def stop_after_new_evidence(path, text):
            real_atomic_write(path, text)
            if "/attempt-01/evidence-" in str(path) and not stopped[0]:
                evidence = json.loads(text)
                state = self.fixture.saved()
                if evidence["reviews"] and state["current_evidence"] != delivery.relative_path(path, self.fixture.state):
                    stopped[0] = True
                    raise SystemExit(9)

        with unittest.mock.patch.object(delivery, "atomic_write_noreplace", side_effect=stop_after_new_evidence):
            with self.assertRaises(SystemExit):
                self.fixture.run_in_process(FAKE_START_CORRECT="1")
        self.assertTrue(stopped[0])
        calls = len(self.fixture.calls("reviewer"))
        self.assertEqual(self.fixture.run_in_process(FAKE_START_CORRECT="1"), 0)
        self.assertEqual(len(self.fixture.calls("reviewer")), calls)

    def test_review_turn_rejects_evidence_changed_after_review_phase(self):
        real_review_turn = delivery.Delivery.review_turn
        changed = [False]

        def tamper_before_review(instance, reviewer, checkpoint, attempt, evidence_path):
            if not changed[0]:
                changed[0] = True
                evidence = json.loads(pathlib.Path(evidence_path).read_text())
                evidence["checks"][0]["exit_code"] = 1
                pathlib.Path(evidence_path).write_text(delivery.json_text(evidence))
            return real_review_turn(instance, reviewer, checkpoint, attempt, evidence_path)

        with unittest.mock.patch.object(delivery.Delivery, "review_turn", side_effect=tamper_before_review,
                                        autospec=True):
            with self.assertRaisesRegex(delivery.DeliveryError, "before reviewer input"):
                self.fixture.run_in_process(FAKE_START_CORRECT="1")
        self.assertTrue(changed[0])
        self.assertFalse((self.fixture.repository / "result.txt").exists())

    def test_resume_restores_newer_owner_backup_before_failing(self):
        target = self.fixture.repository / "result.txt"
        target.write_text("clean base\n")
        subprocess.run(["git", "-C", str(self.fixture.repository), "add", "result.txt"], check=True)
        subprocess.run(["git", "-C", str(self.fixture.repository), "-c", "user.name=fixture",
                        "-c", "user.email=fixture@example.invalid", "-c", "commit.gpgsign=false",
                        "commit", "-q", "-m", "clean target"], check=True)
        interrupted = [False]

        def interrupt_apply(instance, evidence_hash):
            interrupted[0] = True
            raise KeyboardInterrupt()

        with unittest.mock.patch.object(delivery.Delivery, "apply_accepted", side_effect=interrupt_apply,
                                        autospec=True):
            with self.assertRaises(delivery.Interrupted):
                self.fixture.run_in_process(FAKE_START_CORRECT="1")
        self.assertTrue(interrupted[0])
        state = self.fixture.saved()
        old = json.loads((self.fixture.state / "applied.json").read_text())["result.txt"]
        backup = ".supervised-delivery-hard-stop.backup"
        state["active_attempt"]["apply_backups"]["result.txt"] = {
            "source": backup, "retained": "apply-history/hard-stop.backup", "old": old}
        state["created_at"] = "2000-01-01T00:00:00+00:00"
        (self.fixture.repository / (backup + ".new")).write_text("partial accepted version\n")
        (self.fixture.state / "state.json").write_text(json.dumps(state))
        (self.fixture.state / state["current_evidence"]).write_bytes(b"corrupt evidence")
        target.write_text("latest owner version\n")
        target.rename(self.fixture.repository / backup)
        with self.assertRaisesRegex(delivery.DeliveryError, "newer owner content was restored"):
            self.fixture.run_in_process(FAKE_START_CORRECT="1")
        self.assertEqual(target.read_text(), "latest owner version\n")
        self.assertFalse((self.fixture.repository / backup).exists())
        self.assertFalse((self.fixture.repository / (backup + ".new")).exists())

    def test_malformed_evidence_fails_cleanly_without_traceback(self):
        self.fixture.contract["controller_review_policy"] = "llm_evaluate"
        real_decision = delivery.Delivery.controller_decision

        def interrupt_evaluate(instance, phase, *args):
            if phase == "evaluate":
                raise KeyboardInterrupt()
            return real_decision(instance, phase, *args)

        with unittest.mock.patch.object(delivery.Delivery, "controller_decision", side_effect=interrupt_evaluate,
                                        autospec=True):
            with self.assertRaises(delivery.Interrupted):
                self.fixture.run_in_process(FAKE_START_CORRECT="1")
        state = self.fixture.saved()
        (self.fixture.state / state["current_evidence"]).write_bytes(b"\xff")
        result = self.fixture.run(FAKE_START_CORRECT="1")
        self.assertEqual(result.returncode, 3, result.stdout + result.stderr)
        self.assertNotIn("Traceback", result.stderr)
        self.assertEqual(self.fixture.saved()["status"], "failed")

    def test_state_directory_case_variant_inside_repository_is_rejected(self):
        variant = self.fixture.repository.parent / self.fixture.repository.name.swapcase()
        if not os.path.exists(variant):
            self.skipTest("filesystem is case-sensitive")
        self.fixture.write_contract()
        with self.assertRaisesRegex(delivery.ContractError, "outside the target repository"):
            delivery.Delivery(str(self.fixture.contract_path), str(variant / "state"))
        self.assertFalse((self.fixture.repository / "state").exists())

    def test_reviewer_input_mutation_invalidates_the_call(self):
        result = self.fixture.run(FAKE_START_CORRECT="1", FAKE_REVIEWER_TAMPER_INPUT="1")
        self.assertEqual(result.returncode, 3, result.stdout + result.stderr)
        self.assertIn("evidence input changed", result.stderr)
        self.assertEqual(len(self.fixture.calls("reviewer")), 1)
        self.assertFalse((self.fixture.repository / "result.txt").exists())

    def test_controller_and_apply_use_the_verified_evidence_without_reloading_it(self):
        real_load_json = delivery.load_json

        def reject_evidence_reload(path):
            if "/attempt-01/evidence-" in str(path) and self.fixture.saved()["phase"] in ("evaluate", "applying"):
                raise AssertionError(f"evidence was reloaded from {path}")
            return real_load_json(path)

        with unittest.mock.patch.object(delivery, "load_json", side_effect=reject_evidence_reload):
            self.assertEqual(self.fixture.run_in_process(FAKE_START_CORRECT="1"), 0)
        self.assertEqual(self.decisions(), ["accepted"])

    def test_interrupted_deletion_restores_newer_owner_backup(self):
        target = self.fixture.repository / "result.txt"
        target.write_text("clean base\n")
        subprocess.run(["git", "-C", str(self.fixture.repository), "add", "result.txt"], check=True)
        subprocess.run(["git", "-C", str(self.fixture.repository), "-c", "user.name=fixture",
                        "-c", "user.email=fixture@example.invalid", "-c", "commit.gpgsign=false",
                        "commit", "-q", "-m", "clean target"], check=True)
        self.fixture.contract["definition_of_done"]["artifacts"] = []
        self.fixture.contract["definition_of_done"]["checks"][0]["command"] = [
            sys.executable, "-c", "import pathlib,sys; sys.exit(pathlib.Path('result.txt').exists())"]

        def interrupt_apply(instance, evidence_hash):
            raise KeyboardInterrupt()

        with unittest.mock.patch.object(delivery.Delivery, "apply_accepted", side_effect=interrupt_apply,
                                        autospec=True):
            with self.assertRaises(delivery.Interrupted):
                self.fixture.run_in_process(FAKE_EXECUTOR_MODE="delete-result", FAKE_DELETE_RESULT="1")
        state = self.fixture.saved()
        self.assertIsNone(state["active_attempt"]["accepted_records"].get("result.txt"))
        old = json.loads((self.fixture.state / "applied.json").read_text())["result.txt"]
        backup = ".supervised-delivery-delete.backup"
        state["active_attempt"]["apply_backups"]["result.txt"] = {
            "source": backup, "retained": "apply-history/delete.backup", "old": old}
        state["created_at"] = "2000-01-01T00:00:00+00:00"
        (self.fixture.state / "state.json").write_text(json.dumps(state))
        target.write_text("latest owner version\n")
        target.rename(self.fixture.repository / backup)
        with self.assertRaisesRegex(delivery.DeliveryError, "newer owner content was restored"):
            self.fixture.run_in_process(FAKE_EXECUTOR_MODE="delete-result", FAKE_DELETE_RESULT="1")
        self.assertEqual(target.read_text(), "latest owner version\n")

    def test_owner_restoration_after_delete_intent_is_not_deleted_again(self):
        target = self.fixture.repository / "result.txt"
        target.write_text("clean base\n")
        subprocess.run(["git", "-C", str(self.fixture.repository), "add", "result.txt"], check=True)
        subprocess.run(["git", "-C", str(self.fixture.repository), "-c", "user.name=fixture",
                        "-c", "user.email=fixture@example.invalid", "-c", "commit.gpgsign=false",
                        "commit", "-q", "-m", "clean target"], check=True)
        self.fixture.contract["definition_of_done"]["artifacts"] = []
        self.fixture.contract["definition_of_done"]["checks"][0]["command"] = [
            sys.executable, "-c", "import pathlib,sys; sys.exit(pathlib.Path('result.txt').exists())"]

        def interrupt_apply(instance, evidence_hash):
            raise KeyboardInterrupt()

        with unittest.mock.patch.object(delivery.Delivery, "apply_accepted", side_effect=interrupt_apply,
                                        autospec=True):
            with self.assertRaises(delivery.Interrupted):
                self.fixture.run_in_process(FAKE_EXECUTOR_MODE="delete-result", FAKE_DELETE_RESULT="1")
        instance = delivery.Delivery(str(self.fixture.contract_path), str(self.fixture.state))
        instance.initialize()
        old = json.loads((self.fixture.state / "applied.json").read_text())["result.txt"]
        target_stat = target.stat()
        instance.state["active_attempt"]["apply_backups"]["result.txt"] = {
            "source": ".supervised-delivery-owner-restored.backup",
            "retained": "apply-history/owner-restored.backup", "old": old,
            "exchange": False, "publication_attempted": False, "deletion_attempted": True,
            "deletion_target_fingerprint": [target_stat.st_dev, target_stat.st_ino, target_stat.st_ctime_ns]}
        restored = self.fixture.repository / ".supervised-delivery-owner-restored.backup"
        target.rename(restored)
        restored.rename(target)
        with self.assertRaisesRegex(delivery.DeliveryError, "newer owner version"):
            instance.apply_path("result.txt", delivery.snapshot_tree(instance.repository),
                                json.loads((self.fixture.state / "applied.json").read_text()),
                                delivery.snapshot_tree(instance.source_repository))
        self.assertEqual(target.read_text(), "clean base\n")

    def test_interrupt_before_delete_rename_can_resume(self):
        target = self.fixture.repository / "result.txt"
        target.write_text("clean base\n")
        subprocess.run(["git", "-C", str(self.fixture.repository), "add", "result.txt"], check=True)
        subprocess.run(["git", "-C", str(self.fixture.repository), "-c", "user.name=fixture",
                        "-c", "user.email=fixture@example.invalid", "-c", "commit.gpgsign=false",
                        "commit", "-q", "-m", "clean target"], check=True)
        self.fixture.contract["definition_of_done"]["artifacts"] = []
        self.fixture.contract["definition_of_done"]["checks"][0]["command"] = [
            sys.executable, "-c", "import pathlib,sys; sys.exit(pathlib.Path('result.txt').exists())"]
        real_rename = delivery.rename_noreplace
        stopped = [False]

        def before_delete(source, destination, *args, **kwargs):
            if source == "result.txt" and str(destination).endswith(".backup") and not stopped[0]:
                stopped[0] = True
                raise KeyboardInterrupt()
            return real_rename(source, destination, *args, **kwargs)

        with unittest.mock.patch.object(delivery, "rename_noreplace", side_effect=before_delete):
            with self.assertRaises(delivery.Interrupted):
                self.fixture.run_in_process(FAKE_EXECUTOR_MODE="delete-result", FAKE_DELETE_RESULT="1")
        self.assertEqual(target.read_text(), "clean base\n")
        self.assertEqual(self.fixture.run_in_process(FAKE_EXECUTOR_MODE="delete-result", FAKE_DELETE_RESULT="1"), 0)
        self.assertFalse(target.exists())

    def test_owner_restore_during_delete_interrupt_is_not_deleted_again(self):
        target = self.fixture.repository / "result.txt"
        target.write_text("clean base\n")
        subprocess.run(["git", "-C", str(self.fixture.repository), "add", "result.txt"], check=True)
        subprocess.run(["git", "-C", str(self.fixture.repository), "-c", "user.name=fixture",
                        "-c", "user.email=fixture@example.invalid", "-c", "commit.gpgsign=false",
                        "commit", "-q", "-m", "clean target"], check=True)
        self.fixture.contract["definition_of_done"]["artifacts"] = []
        self.fixture.contract["definition_of_done"]["checks"][0]["command"] = [
            sys.executable, "-c", "import pathlib,sys; sys.exit(pathlib.Path('result.txt').exists())"]
        real_rename = delivery.rename_noreplace
        restored = [False]

        def restore_and_interrupt(source, destination, *args, **kwargs):
            if source == "result.txt" and str(destination).endswith(".backup") and not restored[0]:
                restored[0] = True
                real_rename(source, destination, *args, **kwargs)
                real_rename(destination, source, *args, **kwargs)
                raise KeyboardInterrupt()
            return real_rename(source, destination, *args, **kwargs)

        with unittest.mock.patch.object(delivery, "rename_noreplace", side_effect=restore_and_interrupt):
            with self.assertRaises(delivery.Interrupted):
                self.fixture.run_in_process(FAKE_EXECUTOR_MODE="delete-result", FAKE_DELETE_RESULT="1")
        self.assertEqual(target.read_text(), "clean base\n")
        journal = self.fixture.saved()["active_attempt"]["apply_backups"]["result.txt"]
        self.assertTrue(journal["deletion_attempted"])
        with self.assertRaisesRegex(delivery.DeliveryError, "newer owner version"):
            self.fixture.run_in_process(FAKE_EXECUTOR_MODE="delete-result", FAKE_DELETE_RESULT="1")
        self.assertEqual(target.read_text(), "clean base\n")

    def test_interrupt_after_delete_rename_and_rollback_can_resume(self):
        target = self.fixture.repository / "result.txt"
        target.write_text("clean base\n")
        subprocess.run(["git", "-C", str(self.fixture.repository), "add", "result.txt"], check=True)
        subprocess.run(["git", "-C", str(self.fixture.repository), "-c", "user.name=fixture",
                        "-c", "user.email=fixture@example.invalid", "-c", "commit.gpgsign=false",
                        "commit", "-q", "-m", "clean target"], check=True)
        self.fixture.contract["definition_of_done"]["artifacts"] = []
        self.fixture.contract["definition_of_done"]["checks"][0]["command"] = [
            sys.executable, "-c", "import pathlib,sys; sys.exit(pathlib.Path('result.txt').exists())"]
        real_rename = delivery.rename_noreplace
        interrupted = [False]

        def after_delete(source, destination, *args, **kwargs):
            if source == "result.txt" and str(destination).endswith(".backup") and not interrupted[0]:
                interrupted[0] = True
                real_rename(source, destination, *args, **kwargs)
                raise KeyboardInterrupt()
            return real_rename(source, destination, *args, **kwargs)

        with unittest.mock.patch.object(delivery, "rename_noreplace", side_effect=after_delete):
            with self.assertRaises(delivery.Interrupted):
                self.fixture.run_in_process(FAKE_EXECUTOR_MODE="delete-result", FAKE_DELETE_RESULT="1")
        self.assertEqual(target.read_text(), "clean base\n")
        journal = self.fixture.saved()["active_attempt"]["apply_backups"]["result.txt"]
        self.assertFalse(journal["deletion_attempted"])
        self.assertEqual(self.fixture.run_in_process(FAKE_EXECUTOR_MODE="delete-result", FAKE_DELETE_RESULT="1"), 0)
        self.assertFalse(target.exists())

    def test_hard_stop_before_delete_rename_can_resume(self):
        target = self.fixture.repository / "result.txt"
        target.write_text("clean base\n")
        subprocess.run(["git", "-C", str(self.fixture.repository), "add", "result.txt"], check=True)
        subprocess.run(["git", "-C", str(self.fixture.repository), "-c", "user.name=fixture",
                        "-c", "user.email=fixture@example.invalid", "-c", "commit.gpgsign=false",
                        "commit", "-q", "-m", "clean target"], check=True)
        self.fixture.contract["definition_of_done"]["artifacts"] = []
        self.fixture.contract["definition_of_done"]["checks"][0]["command"] = [
            sys.executable, "-c", "import pathlib,sys; sys.exit(pathlib.Path('result.txt').exists())"]

        def interrupt_apply(instance, evidence_hash):
            raise KeyboardInterrupt()

        with unittest.mock.patch.object(delivery.Delivery, "apply_accepted", side_effect=interrupt_apply,
                                        autospec=True):
            with self.assertRaises(delivery.Interrupted):
                self.fixture.run_in_process(FAKE_EXECUTOR_MODE="delete-result", FAKE_DELETE_RESULT="1")
        instance = delivery.Delivery(str(self.fixture.contract_path), str(self.fixture.state))
        instance.initialize()
        old = json.loads((self.fixture.state / "applied.json").read_text())["result.txt"]
        target_stat = target.stat()
        instance.state["active_attempt"]["apply_backups"]["result.txt"] = {
            "source": ".supervised-delivery-hard-stop.backup",
            "retained": "apply-history/hard-stop.backup", "old": old,
            "exchange": False, "publication_attempted": False, "deletion_attempted": True,
            "deletion_target_fingerprint": [target_stat.st_dev, target_stat.st_ino, target_stat.st_ctime_ns]}
        instance.save()
        self.assertEqual(self.fixture.run_in_process(FAKE_EXECUTOR_MODE="delete-result", FAKE_DELETE_RESULT="1"), 0)
        self.assertFalse(target.exists())

    def test_unknown_controller_result_blocks_a_new_evidence_binding(self):
        self.fixture.contract["controller_review_policy"] = "llm_evaluate"
        real_atomic = delivery.atomic_json
        interrupted = [False]

        def before_controller_process(path, value):
            if str(path).endswith("process.json") and "/turns/controller-" in str(path) \
                    and self.fixture.saved().get("phase") == "evaluate" and not interrupted[0]:
                interrupted[0] = True
                raise KeyboardInterrupt()
            real_atomic(path, value)

        with unittest.mock.patch.object(delivery, "atomic_json", side_effect=before_controller_process):
            with self.assertRaises(delivery.Interrupted):
                self.fixture.run_in_process(FAKE_START_CORRECT="1")
        (self.fixture.state / "workspace" / "result.txt").write_text("stale\n")
        state = self.fixture.saved()
        state["read_only_turn"] = None
        (self.fixture.state / "state.json").write_text(json.dumps(state))
        calls = len(self.fixture.calls("controller"))
        with self.assertRaisesRegex(delivery.DeliveryError, "owner reconciliation is required"):
            self.fixture.run_in_process(FAKE_START_CORRECT="1")
        self.assertEqual(len(self.fixture.calls("controller")), calls)

    def test_wall_budget_before_directory_publication_cleans_intent(self):
        self.fixture.contract["allowed_writes"] = ["generated", "generated/**"]
        self.fixture.contract["definition_of_done"]["checks"] = [{
            "id": "directory", "external_call": False, "timeout_seconds": 10,
            "command": [sys.executable, "-c", "import pathlib,sys; sys.exit(not pathlib.Path('generated').is_dir())"],
        }]
        self.fixture.contract["definition_of_done"]["artifacts"] = []
        real_remaining = delivery.Delivery.remaining_seconds
        applying_calls = [0]

        def expire_before_directory_rename(instance):
            if instance.state.get("phase") == "applying":
                applying_calls[0] += 1
                if applying_calls[0] == 3:
                    raise delivery.DeliveryError("wall-clock budget exhausted")
            return real_remaining(instance)

        with unittest.mock.patch.object(delivery.Delivery, "remaining_seconds",
                                        side_effect=expire_before_directory_rename, autospec=True):
            with self.assertRaisesRegex(delivery.DeliveryError, "wall-clock budget"):
                self.fixture.run_in_process(FAKE_EMPTY_DIR="1")
        self.assertEqual(applying_calls[0], 3)
        self.assertFalse((self.fixture.repository / "generated").exists())
        self.assertEqual(list(self.fixture.repository.glob(".supervised-delivery-*")), [])

    def test_hard_stop_directory_intent_is_quarantined_before_evidence_validation(self):
        self.fixture.contract["allowed_writes"] = ["generated", "generated/**"]
        self.fixture.contract["definition_of_done"]["checks"] = [{
            "id": "directory", "external_call": False, "timeout_seconds": 10,
            "command": [sys.executable, "-c", "import pathlib,sys; sys.exit(not pathlib.Path('generated').is_dir())"],
        }]
        self.fixture.contract["definition_of_done"]["artifacts"] = []

        def interrupt_apply(instance, evidence_hash):
            raise KeyboardInterrupt()

        with unittest.mock.patch.object(delivery.Delivery, "apply_accepted", side_effect=interrupt_apply,
                                        autospec=True):
            with self.assertRaises(delivery.Interrupted):
                self.fixture.run_in_process(FAKE_EMPTY_DIR="1")
        state = self.fixture.saved()
        temporary = ".supervised-delivery-hard-stop.directory"
        state["active_attempt"]["directory_intents"]["generated"] = {"temporary": temporary}
        (self.fixture.state / "state.json").write_text(json.dumps(state))
        (self.fixture.repository / temporary).mkdir()
        (self.fixture.state / state["current_evidence"]).write_bytes(b"corrupt")
        with self.assertRaisesRegex(delivery.DeliveryError, "accepted evidence changed"):
            self.fixture.run_in_process(FAKE_EMPTY_DIR="1")
        self.assertFalse((self.fixture.repository / temporary).exists())
        self.assertTrue(list(self.fixture.state.joinpath("apply-history").glob("*.rollback")))

    def test_log_mutation_between_reviewers_blocks_the_next_call(self):
        second = json.loads(json.dumps(self.fixture.contract["reviewers"][0]))
        second["id"] = "fresh-two"
        second["home"] = str(self.fixture.directory / "reviewer-two-codex-home")
        self.fixture.contract["reviewers"].append(second)
        self.fixture.contract["authorized_external_actions"].append(
            delivery.role_action("reviewer", "fresh-two", second))
        real_run_process = delivery.run_process
        mutated = [False]

        def mutate_check_log(command, *args, **kwargs):
            result = real_run_process(command, *args, **kwargs)
            if "reviewer" in command and not mutated[0]:
                mutated[0] = True
                state = self.fixture.saved()
                log = self.fixture.state / state["active_attempt"]["checks"][0]["stdout"]
                log.write_text("changed after the first review\n")
            return result

        with unittest.mock.patch.object(delivery, "run_process", side_effect=mutate_check_log):
            with self.assertRaisesRegex(delivery.DeliveryError, "process log changed"):
                self.fixture.run_in_process(FAKE_START_CORRECT="1")
        self.assertTrue(mutated[0])
        self.assertEqual(len(self.fixture.calls("reviewer")), 1)
        self.assertFalse((self.fixture.repository / "result.txt").exists())

    def test_recovered_verdict_uses_the_same_semantic_validation(self):
        real_atomic = delivery.atomic_json
        interrupted = [False]

        def invalid_saved_verdict(path, value):
            if str(path).endswith("process.json") and "/reviews/" in str(path) and not interrupted[0]:
                interrupted[0] = True
                value["verdict"]["findings"] = ["result.txt: substantive finding"]
                value["verdict"]["observations"] = []
                real_atomic(path, value)
                raise KeyboardInterrupt()
            real_atomic(path, value)

        with unittest.mock.patch.object(delivery, "atomic_json", side_effect=invalid_saved_verdict):
            with self.assertRaises(delivery.Interrupted):
                self.fixture.run_in_process(FAKE_START_CORRECT="1")
        self.assertEqual(self.fixture.run_in_process(FAKE_START_CORRECT="1"), 0)
        self.assertEqual(self.decisions(), ["accepted"])
        self.assertEqual(len(self.fixture.calls("executor")), 1)
        self.assertEqual(len(self.fixture.calls("reviewer")), 2)

    def test_published_evidence_revision_is_never_overwritten(self):
        real_publish = delivery.atomic_write_noreplace
        stopped = [False]

        def stop_after_new_evidence(path, text):
            real_publish(path, text)
            if "/attempt-01/evidence-" in str(path) and not stopped[0]:
                evidence = json.loads(text)
                state = self.fixture.saved()
                if evidence["reviews"] and state["current_evidence"] != delivery.relative_path(path, self.fixture.state):
                    stopped[0] = True
                    raise SystemExit(9)

        with unittest.mock.patch.object(delivery, "atomic_write_noreplace", side_effect=stop_after_new_evidence):
            with self.assertRaises(SystemExit):
                self.fixture.run_in_process(FAKE_START_CORRECT="1")
        state = self.fixture.saved()
        current = self.fixture.state / state["current_evidence"]
        published = next(path for path in current.parent.glob("evidence-*.json") if path != current)
        published.write_bytes(b"owner-preserved revision\n")
        with self.assertRaisesRegex(delivery.DeliveryError, "refusing to overwrite"):
            self.fixture.run_in_process(FAKE_START_CORRECT="1")
        self.assertEqual(published.read_bytes(), b"owner-preserved revision\n")
        self.assertEqual(len(self.fixture.calls("reviewer")), 1)

    def test_log_mutation_after_publication_blocks_the_next_reviewer(self):
        second = json.loads(json.dumps(self.fixture.contract["reviewers"][0]))
        second["id"] = "fresh-two"
        second["home"] = str(self.fixture.directory / "reviewer-two-codex-home")
        self.fixture.contract["reviewers"].append(second)
        self.fixture.contract["authorized_external_actions"].append(
            delivery.role_action("reviewer", "fresh-two", second))
        real_review_turn = delivery.Delivery.review_turn

        def mutate_before_second(instance, reviewer, checkpoint, attempt, evidence_path):
            if reviewer["id"] == "fresh-two":
                log = self.fixture.state / instance.state["active_attempt"]["checks"][0]["stdout"]
                log.write_text("changed after publication\n")
            return real_review_turn(instance, reviewer, checkpoint, attempt, evidence_path)

        with unittest.mock.patch.object(delivery.Delivery, "review_turn", side_effect=mutate_before_second,
                                        autospec=True):
            with self.assertRaisesRegex(delivery.DeliveryError, "log content changed"):
                self.fixture.run_in_process(FAKE_START_CORRECT="1")
        self.assertEqual(len(self.fixture.calls("reviewer")), 1)

    def test_log_mutation_during_controller_evaluation_blocks_acceptance(self):
        self.fixture.contract["controller_review_policy"] = "llm_evaluate"
        real_decision = delivery.Delivery.controller_decision

        def mutate_log(instance, phase, *args):
            decision = real_decision(instance, phase, *args)
            if phase == "evaluate":
                log = self.fixture.state / instance.state["active_attempt"]["checks"][0]["stdout"]
                log.write_text("changed during controller evaluation\n")
            return decision

        with unittest.mock.patch.object(delivery.Delivery, "controller_decision", side_effect=mutate_log,
                                        autospec=True):
            with self.assertRaisesRegex(delivery.DeliveryError, "log content changed"):
                self.fixture.run_in_process(FAKE_START_CORRECT="1")
        self.assertEqual(self.fixture.saved()["phase"], "evaluate")
        self.assertFalse((self.fixture.repository / "result.txt").exists())

    def test_saved_controller_plan_is_revalidated_before_execution(self):
        real_atomic = delivery.atomic_json
        interrupted = [False]

        def interrupt_plan(path, value):
            real_atomic(path, value)
            if str(path).endswith("decision.json") and self.fixture.saved().get("phase") == "plan" \
                    and not interrupted[0]:
                interrupted[0] = True
                raise KeyboardInterrupt()

        with unittest.mock.patch.object(delivery, "atomic_json", side_effect=interrupt_plan):
            with self.assertRaises(delivery.Interrupted):
                self.fixture.run_in_process(FAKE_START_CORRECT="1")
        decision_path = self.fixture.state / "turns" / "controller-0001" / "decision.json"
        decision = json.loads(decision_path.read_text())
        decision["response"]["checks"] = []
        decision_path.write_text(json.dumps(decision))
        with self.assertRaisesRegex(delivery.DeliveryError, "does not match its hashed process output"):
            self.fixture.run_in_process(FAKE_START_CORRECT="1")
        self.assertEqual(self.fixture.calls("executor"), [])

    def test_saved_controller_plan_with_default_string_lists_recovers(self):
        self.fixture.contract["controller_review_policy"] = "llm_evaluate"
        real_atomic = delivery.atomic_json

        def stop_after_initial_decision(path, value):
            real_atomic(path, value)
            if pathlib.Path(path).parts[-2:] == ("controller-0001", "decision.json"):
                raise KeyboardInterrupt()

        options = {"FAKE_START_CORRECT": "1", "FAKE_MUST_CHANGE_ONLY": "1"}
        with unittest.mock.patch.object(delivery, "atomic_json", side_effect=stop_after_initial_decision):
            with self.assertRaises(delivery.Interrupted):
                self.fixture.run_in_process(**options)
        directory = self.fixture.state / "turns" / "controller-0001"
        _, emitted = delivery.parse_kimi(str(directory / "stdout.jsonl"))
        self.assertNotIn("required_strings", emitted["required_changes"][0])
        saved = json.loads((directory / "decision.json").read_text())["response"]["required_changes"][0]
        self.assertEqual(saved, dict(emitted["required_changes"][0], required_strings=[], forbidden_strings=[]))
        self.assertEqual(self.fixture.run_in_process(**options), 0)
        self.assertEqual(len(self.fixture.calls("controller")), 2)
        self.assertEqual(len(self.fixture.calls("executor")), 1)
        evidence = json.loads((self.fixture.state / self.fixture.saved()["current_evidence"]).read_text())
        self.assertTrue(evidence["required_changes"][0]["pass"])

    def test_reviewer_log_mutation_during_another_review_is_rejected(self):
        second = json.loads(json.dumps(self.fixture.contract["reviewers"][0]))
        second["id"] = "fresh-two"
        second["home"] = str(self.fixture.directory / "reviewer-two-codex-home")
        self.fixture.contract["reviewers"].append(second)
        self.fixture.contract["authorized_external_actions"].append(
            delivery.role_action("reviewer", "fresh-two", second))
        real_run_process = delivery.run_process
        mutated = [False]

        def mutate_first_review_log(command, *args, **kwargs):
            result = real_run_process(command, *args, **kwargs)
            if "reviewer" in command and self.fixture.saved()["active_attempt"]["reviews"] and not mutated[0]:
                mutated[0] = True
                first = self.fixture.saved()["active_attempt"]["reviews"][0]
                (self.fixture.state / first["stdout"]).write_text("changed reviewer output\n")
            return result

        with unittest.mock.patch.object(delivery, "run_process", side_effect=mutate_first_review_log):
            with self.assertRaisesRegex(delivery.DeliveryError, "process log changed"):
                self.fixture.run_in_process(FAKE_START_CORRECT="1")
        self.assertTrue(mutated[0])
        self.assertEqual(len(self.fixture.calls("reviewer")), 2)
        self.assertFalse((self.fixture.repository / "result.txt").exists())

    def test_pending_controller_plan_is_revalidated_before_execution(self):
        real_save = delivery.Delivery.save
        interrupted = [False]

        def stop_after_pending(instance):
            real_save(instance)
            if instance.state.get("pending_controller_decision") and instance.state["phase"] == "plan" \
                    and not interrupted[0]:
                interrupted[0] = True
                raise SystemExit(9)

        with unittest.mock.patch.object(delivery.Delivery, "save", side_effect=stop_after_pending, autospec=True):
            with self.assertRaises(SystemExit):
                self.fixture.run_in_process(FAKE_START_CORRECT="1")
        state = self.fixture.saved()
        state["pending_controller_decision"]["response"]["checks"] = []
        (self.fixture.state / "state.json").write_text(json.dumps(state))
        with self.assertRaisesRegex(delivery.DeliveryError, "does not match its hashed process output"):
            self.fixture.run_in_process(FAKE_START_CORRECT="1")
        self.assertEqual(self.fixture.calls("executor"), [])

    def test_recovered_check_rejects_log_changed_after_process_record(self):
        real_atomic = delivery.atomic_json
        stopped = [False]

        def stop_after_check(path, value):
            real_atomic(path, value)
            if str(path).endswith("process.json") and "/checks/" in str(path) and not stopped[0]:
                stopped[0] = True
                raise SystemExit(9)

        with unittest.mock.patch.object(delivery, "atomic_json", side_effect=stop_after_check):
            with self.assertRaises(SystemExit):
                self.fixture.run_in_process(FAKE_START_CORRECT="1")
        state = self.fixture.saved()
        process_path = next(self.fixture.state.glob("checkpoints/0001/attempt-01/checks/*/process.json"))
        process_path.with_name("stdout.log").write_text("changed during interruption\n")
        with self.assertRaisesRegex(delivery.DeliveryError, "process log changed"):
            self.fixture.run_in_process(FAKE_START_CORRECT="1")
        self.assertEqual(self.fixture.calls("reviewer"), [])
        self.assertFalse((self.fixture.repository / "result.txt").exists())

    def test_controller_stdout_mutation_is_not_recovered_as_a_decision(self):
        real_atomic = delivery.atomic_json
        interrupted = [False]

        def before_decision(path, value):
            if str(path).endswith("decision.json") and self.fixture.saved().get("phase") == "plan" \
                    and not interrupted[0]:
                interrupted[0] = True
                raise KeyboardInterrupt()
            real_atomic(path, value)

        with unittest.mock.patch.object(delivery, "atomic_json", side_effect=before_decision):
            with self.assertRaises(delivery.Interrupted):
                self.fixture.run_in_process(FAKE_START_CORRECT="1")
        stdout = self.fixture.state / "turns" / "controller-0001" / "stdout.jsonl"
        events = [json.loads(line) for line in stdout.read_text().splitlines()]
        response = json.loads(events[0]["content"])
        response["instruction"] = "Substituted instruction after interruption"
        events[0]["content"] = json.dumps(response)
        stdout.write_text("".join(json.dumps(event) + "\n" for event in events))
        with self.assertRaisesRegex(delivery.DeliveryError, "output changed"):
            self.fixture.run_in_process(FAKE_START_CORRECT="1")
        self.assertEqual(self.fixture.calls("executor"), [])

    def test_incomplete_external_check_process_is_never_repeated(self):
        check = self.fixture.contract["definition_of_done"]["checks"][0]
        check["external_call"] = True
        self.fixture.contract["authorized_external_actions"].append(
            delivery.canonical_action("check", check["id"], check["command"]))
        real_atomic = delivery.atomic_json
        stopped = [False]

        def stop_after_check(path, value):
            real_atomic(path, value)
            if str(path).endswith("process.json") and "/checks/" in str(path) and not stopped[0]:
                stopped[0] = True
                raise SystemExit(9)

        with unittest.mock.patch.object(delivery, "atomic_json", side_effect=stop_after_check):
            with self.assertRaises(SystemExit):
                self.fixture.run_in_process(FAKE_START_CORRECT="1")
        process_path = next(self.fixture.state.glob("checkpoints/0001/attempt-01/checks/*/process.json"))
        process = json.loads(process_path.read_text())
        process.pop("stderr_sha256")
        process_path.write_text(json.dumps(process))
        invocations = self.fixture.saved()["check_invocations"]
        with self.assertRaisesRegex(delivery.DeliveryError, "owner reconciliation is required"):
            self.fixture.run_in_process(FAKE_START_CORRECT="1")
        self.assertEqual(self.fixture.saved()["check_invocations"], invocations)

    def test_executor_stdout_mutation_is_not_recovered(self):
        real_atomic = delivery.atomic_json
        interrupted = [False]

        def interrupt_executor(path, value):
            real_atomic(path, value)
            if str(path).endswith("process.json") and "/executor-turn-" in str(path) and not interrupted[0]:
                interrupted[0] = True
                raise KeyboardInterrupt()

        with unittest.mock.patch.object(delivery, "atomic_json", side_effect=interrupt_executor):
            with self.assertRaises(delivery.Interrupted):
                self.fixture.run_in_process(FAKE_START_CORRECT="1")
        stdout = next(self.fixture.state.glob("checkpoints/0001/attempt-01/executor-turn-*/stdout.json"))
        with stdout.open("a") as stream:
            stream.write(json.dumps({"type": "turn.failed", "error": {"message": "changed"}}) + "\n")
        with self.assertRaisesRegex(delivery.DeliveryError, "executor output changed"):
            self.fixture.run_in_process(FAKE_START_CORRECT="1")
        self.assertEqual(self.fixture.saved()["check_invocations"], 0)

    def test_invalid_reviewer_process_is_never_repeated(self):
        real_atomic = delivery.atomic_json
        stopped = [False]

        def save_invalid_review(path, value):
            if str(path).endswith("process.json") and "/reviews/" in str(path) and not stopped[0]:
                stopped[0] = True
                real_atomic(path, {})
                raise SystemExit(9)
            real_atomic(path, value)

        with unittest.mock.patch.object(delivery, "atomic_json", side_effect=save_invalid_review):
            with self.assertRaises(SystemExit):
                self.fixture.run_in_process(FAKE_START_CORRECT="1")
        calls = len(self.fixture.calls("reviewer"))
        with self.assertRaisesRegex(delivery.DeliveryError, "log hashes"):
            self.fixture.run_in_process(FAKE_START_CORRECT="1")
        self.assertEqual(len(self.fixture.calls("reviewer")), calls)

    def test_hard_stop_after_exchange_preserves_both_owner_versions_without_swap(self):
        target = self.fixture.repository / "result.txt"
        target.write_text("clean base\n")
        subprocess.run(["git", "-C", str(self.fixture.repository), "add", "result.txt"], check=True)
        subprocess.run(["git", "-C", str(self.fixture.repository), "-c", "user.name=fixture",
                        "-c", "user.email=fixture@example.invalid", "-c", "commit.gpgsign=false",
                        "commit", "-q", "-m", "clean target"], check=True)

        def interrupt_apply(instance, evidence_hash):
            raise KeyboardInterrupt()

        with unittest.mock.patch.object(delivery.Delivery, "apply_accepted", side_effect=interrupt_apply,
                                        autospec=True):
            with self.assertRaises(delivery.Interrupted):
                self.fixture.run_in_process(FAKE_START_CORRECT="1")
        state = self.fixture.saved()
        old = json.loads((self.fixture.state / "applied.json").read_text())["result.txt"]
        backup = ".supervised-delivery-hard-exchange.backup"
        temporary = backup + ".new"
        prepared = self.fixture.repository / temporary
        prepared.write_text("done\n")
        state["active_attempt"]["apply_backups"]["result.txt"] = {
            "source": backup, "retained": "apply-history/hard-exchange.backup", "old": old,
            "exchange": True, "exchange_target_identity": delivery.path_identity(target),
            "exchange_prepared_identity": delivery.path_identity(prepared)}
        (self.fixture.state / "state.json").write_text(json.dumps(state))
        delivery.rename_exchange(str(target), str(prepared))
        prepared.write_text("latest owner version\n")
        with self.assertRaisesRegex(delivery.DeliveryError, "current target was not replaced"):
            self.fixture.run_in_process(FAKE_START_CORRECT="1")
        self.assertEqual(target.read_text(), "done\n")
        self.assertFalse((self.fixture.repository / temporary).exists())
        self.assertTrue(any(path.read_text() == "latest owner version\n"
                            for path in (self.fixture.state / "apply-history").glob("*.rollback")))

    def test_invalid_external_check_history_blocks_the_next_round(self):
        self.fixture.contract["allowed_writes"].append("generated.txt")
        self.fixture.contract["definition_of_done"]["checks"].append({
            "id": "generate", "external_call": True, "timeout_seconds": 10,
            "command": [sys.executable, "-c", "import pathlib; pathlib.Path('generated.txt').write_text('once\\n')"],
        })
        check = self.fixture.contract["definition_of_done"]["checks"][-1]
        self.fixture.contract["authorized_external_actions"].append(
            delivery.canonical_action("check", check["id"], check["command"]))
        real_atomic = delivery.atomic_json
        stopped = [False]

        def stop_after_generate(path, value):
            real_atomic(path, value)
            if str(path).endswith("process.json") and "/checks/generate-turn-" in str(path) and not stopped[0]:
                stopped[0] = True
                raise SystemExit(9)

        with unittest.mock.patch.object(delivery, "atomic_json", side_effect=stop_after_generate):
            with self.assertRaises(SystemExit):
                self.fixture.run_in_process(FAKE_START_CORRECT="1", FAKE_TWO_CHECKS="1")
        process_path = next(self.fixture.state.glob("checkpoints/0001/attempt-01/checks/generate-*/process.json"))
        process = json.loads(process_path.read_text())
        process.pop("stderr_sha256")
        process_path.write_text(json.dumps(process))
        invocations = self.fixture.saved()["check_invocations"]
        with self.assertRaisesRegex(delivery.DeliveryError, "result is invalid"):
            self.fixture.run_in_process(FAKE_START_CORRECT="1", FAKE_TWO_CHECKS="1")
        self.assertEqual(self.fixture.saved()["check_invocations"], invocations)

    def test_malformed_external_check_json_fails_without_traceback(self):
        check = self.fixture.contract["definition_of_done"]["checks"][0]
        check["external_call"] = True
        self.fixture.contract["authorized_external_actions"].append(
            delivery.canonical_action("check", check["id"], check["command"]))
        real_atomic = delivery.atomic_json
        stopped = [False]

        def stop_after_check(path, value):
            real_atomic(path, value)
            if str(path).endswith("process.json") and "/checks/" in str(path) and not stopped[0]:
                stopped[0] = True
                raise SystemExit(9)

        with unittest.mock.patch.object(delivery, "atomic_json", side_effect=stop_after_check):
            with self.assertRaises(SystemExit):
                self.fixture.run_in_process(FAKE_START_CORRECT="1")
        process_path = next(self.fixture.state.glob("checkpoints/0001/attempt-01/checks/*/process.json"))
        process_path.write_text('{"partial"')
        result = self.fixture.run(FAKE_START_CORRECT="1")
        self.assertEqual(result.returncode, 3, result.stdout + result.stderr)
        self.assertIn("invalid JSON document", result.stderr)
        self.assertNotIn("Traceback", result.stderr)
        self.assertEqual(self.fixture.saved()["status"], "failed")

    def test_pre_exchange_partial_file_never_replaces_owner_content(self):
        target = self.fixture.repository / "result.txt"
        target.write_text("clean base\n")
        subprocess.run(["git", "-C", str(self.fixture.repository), "add", "result.txt"], check=True)
        subprocess.run(["git", "-C", str(self.fixture.repository), "-c", "user.name=fixture",
                        "-c", "user.email=fixture@example.invalid", "-c", "commit.gpgsign=false",
                        "commit", "-q", "-m", "clean target"], check=True)

        def interrupt_apply(instance, evidence_hash):
            raise KeyboardInterrupt()

        with unittest.mock.patch.object(delivery.Delivery, "apply_accepted", side_effect=interrupt_apply,
                                        autospec=True):
            with self.assertRaises(delivery.Interrupted):
                self.fixture.run_in_process(FAKE_START_CORRECT="1")
        state = self.fixture.saved()
        old = json.loads((self.fixture.state / "applied.json").read_text())["result.txt"]
        backup = ".supervised-delivery-pre-exchange.backup"
        prepared = self.fixture.repository / (backup + ".new")
        prepared.write_text("partial")
        state["active_attempt"]["apply_backups"]["result.txt"] = {
            "source": backup, "retained": "apply-history/pre-exchange.backup", "old": old,
            "exchange": True, "exchange_target_identity": delivery.path_identity(target),
            "exchange_prepared_identity": delivery.path_identity(prepared)}
        (self.fixture.state / "state.json").write_text(json.dumps(state))
        target.write_text("done\n")
        with self.assertRaisesRegex(delivery.DeliveryError, "apply backup differs"):
            self.fixture.run_in_process(FAKE_START_CORRECT="1")
        self.assertEqual(target.read_text(), "done\n")
        self.assertFalse(prepared.exists())

    def test_owner_deletion_of_published_new_file_is_not_undone(self):
        def interrupt_apply(instance, evidence_hash):
            raise KeyboardInterrupt()

        with unittest.mock.patch.object(delivery.Delivery, "apply_accepted", side_effect=interrupt_apply,
                                        autospec=True):
            with self.assertRaises(delivery.Interrupted):
                self.fixture.run_in_process(FAKE_START_CORRECT="1")
        state = self.fixture.saved()
        backup = ".supervised-delivery-new-publication.backup"
        state["active_attempt"]["apply_backups"]["result.txt"] = {
            "source": backup, "retained": "apply-history/new-publication.backup", "old": None,
            "exchange": False, "publication_attempted": True}
        (self.fixture.state / "state.json").write_text(json.dumps(state))
        with self.assertRaisesRegex(delivery.DeliveryError, "owner deletion is preserved"):
            self.fixture.run_in_process(FAKE_START_CORRECT="1")
        self.assertFalse((self.fixture.repository / "result.txt").exists())

    def test_executor_log_mutation_during_checks_is_rejected(self):
        real_run_process = delivery.run_process
        mutated = [False]

        def mutate_executor_log(command, *args, **kwargs):
            result = real_run_process(command, *args, **kwargs)
            if not any(str(FAKE) in argument for argument in command) and not mutated[0]:
                mutated[0] = True
                state = self.fixture.saved()
                log = self.fixture.state / state["active_attempt"]["executor_log"] / "stdout.json"
                log.write_text("changed during checks\n")
            return result

        with unittest.mock.patch.object(delivery, "run_process", side_effect=mutate_executor_log):
            with self.assertRaisesRegex(delivery.DeliveryError, "executor logs changed"):
                self.fixture.run_in_process(FAKE_START_CORRECT="1")
        self.assertTrue(mutated[0])
        self.assertEqual(self.fixture.calls("reviewer"), [])

    def test_reviewer_input_mutation_after_process_is_not_repeated(self):
        real_atomic = delivery.atomic_json
        stopped = [False]

        def stop_after_review(path, value):
            real_atomic(path, value)
            if str(path).endswith("process.json") and "/reviews/" in str(path) and not stopped[0]:
                stopped[0] = True
                raise SystemExit(9)

        with unittest.mock.patch.object(delivery, "atomic_json", side_effect=stop_after_review):
            with self.assertRaises(SystemExit):
                self.fixture.run_in_process(FAKE_START_CORRECT="1")
        review = next(self.fixture.state.glob("checkpoints/0001/attempt-01/reviews/fresh-*"))
        evidence_input = review / "evidence-input.json"
        changed = json.loads(evidence_input.read_text())
        changed["checks"][0]["exit_code"] = 1
        evidence_input.write_text(json.dumps(changed))
        calls = len(self.fixture.calls("reviewer"))
        with self.assertRaisesRegex(delivery.DeliveryError, "process is invalid"):
            self.fixture.run_in_process(FAKE_START_CORRECT="1")
        self.assertEqual(len(self.fixture.calls("reviewer")), calls)

    def test_reviewer_prompt_contains_owner_contract_and_stage_instruction(self):
        self.assertEqual(self.fixture.run_in_process(FAKE_START_CORRECT="1"), 0)
        prompt = (self.fixture.state / "checkpoints" / "0001" / "attempt-01" / "reviews" /
                  "fresh-turn-01" / "prompt.txt").read_text()
        self.assertIn(self.fixture.contract["task"], prompt)
        self.assertIn('"definition_of_done"', prompt)
        self.assertIn("Stage instruction:\nWrite exactly the required content to result.txt", prompt)

    def test_completed_executor_cannot_lose_its_directory_before_evidence(self):
        real_complete = delivery.Delivery.complete_executor_turn
        removed = [False]

        def remove_completed_logs(instance, checkpoint, directory, result):
            real_complete(instance, checkpoint, directory, result)
            if not removed[0]:
                removed[0] = True
                shutil.rmtree(directory)

        with unittest.mock.patch.object(delivery.Delivery, "complete_executor_turn",
                                        side_effect=remove_completed_logs, autospec=True):
            with self.assertRaisesRegex(delivery.DeliveryError, "executor process record"):
                self.fixture.run_in_process(FAKE_START_CORRECT="1")
        self.assertTrue(removed[0])
        self.assertEqual(self.fixture.calls("reviewer"), [])
        self.assertFalse((self.fixture.repository / "result.txt").exists())

    def test_saved_controller_decision_must_match_hashed_stdout(self):
        self.fixture.contract["controller_review_policy"] = "llm_evaluate"
        real_atomic = delivery.atomic_json
        interrupted = [False]

        def interrupt_decision(path, value):
            real_atomic(path, value)
            if str(path).endswith("decision.json") and self.fixture.saved().get("phase") == "evaluate" \
                    and not interrupted[0]:
                interrupted[0] = True
                raise KeyboardInterrupt()

        with unittest.mock.patch.object(delivery, "atomic_json", side_effect=interrupt_decision):
            with self.assertRaises(delivery.Interrupted):
                self.fixture.run_in_process(FAKE_START_CORRECT="1")
        decision_path = self.fixture.state / "turns" / "controller-0002" / "decision.json"
        decision = json.loads(decision_path.read_text())
        decision["response"] = {"action": "reject", "correction": "Do not accept this attempt.", "done": False}
        decision_path.write_text(json.dumps(decision))
        calls = len(self.fixture.calls("controller"))
        with self.assertRaisesRegex(delivery.DeliveryError, "does not match its hashed process output"):
            self.fixture.run_in_process(FAKE_START_CORRECT="1")
        self.assertEqual(len(self.fixture.calls("controller")), calls)
        self.assertFalse((self.fixture.repository / "result.txt").exists())

    def test_interruption_before_new_file_publication_can_resume(self):
        real_rename = delivery.rename_noreplace
        interrupted = [False]

        def before_publication(source, destination, *args, **kwargs):
            if os.path.basename(destination) == "result.txt" and str(source).endswith(".new") \
                    and not interrupted[0]:
                interrupted[0] = True
                raise KeyboardInterrupt()
            return real_rename(source, destination, *args, **kwargs)

        with unittest.mock.patch.object(delivery, "rename_noreplace", side_effect=before_publication):
            with self.assertRaises(delivery.Interrupted):
                self.fixture.run_in_process(FAKE_START_CORRECT="1")
        self.assertFalse((self.fixture.repository / "result.txt").exists())
        self.assertEqual(self.fixture.run_in_process(FAKE_START_CORRECT="1"), 0)
        self.assertEqual((self.fixture.repository / "result.txt").read_text(), "done\n")

    def test_pending_controller_decision_must_match_hashed_stdout(self):
        self.fixture.contract["controller_review_policy"] = "llm_evaluate"
        real_save = delivery.Delivery.save
        stopped = [False]

        def stop_after_pending(instance):
            real_save(instance)
            if instance.state.get("pending_controller_decision") and instance.state["phase"] == "evaluate" \
                    and not stopped[0]:
                stopped[0] = True
                raise SystemExit(9)

        with unittest.mock.patch.object(delivery.Delivery, "save", side_effect=stop_after_pending, autospec=True):
            with self.assertRaises(SystemExit):
                self.fixture.run_in_process(FAKE_REVIEWER_FAIL_ONCE="1")
        state = self.fixture.saved()
        self.assertEqual(state["pending_controller_decision"]["response"]["action"], "reject")
        state["pending_controller_decision"]["response"] = {"action": "accept", "done": True}
        (self.fixture.state / "state.json").write_text(json.dumps(state))
        calls = len(self.fixture.calls("controller"))
        with self.assertRaisesRegex(delivery.DeliveryError, "pending controller decision does not match"):
            self.fixture.run_in_process(FAKE_REVIEWER_FAIL_ONCE="1")
        self.assertEqual(len(self.fixture.calls("controller")), calls)
        self.assertFalse((self.fixture.repository / "result.txt").exists())

    def test_executor_process_and_log_cannot_be_replaced_as_a_pair(self):
        real_complete = delivery.Delivery.complete_executor_turn
        replaced = [False]

        def replace_completed_evidence(instance, checkpoint, directory, result):
            real_complete(instance, checkpoint, directory, result)
            if not replaced[0]:
                replaced[0] = True
                stdout = pathlib.Path(directory, "stdout.json")
                events = [json.loads(line) for line in stdout.read_text().splitlines() if line.strip()]
                events[-1]["result"] = "substituted executor narrative"
                stdout.write_text("\n".join(json.dumps(event) for event in events) + "\n")
                process_path = pathlib.Path(directory, "process.json")
                process = json.loads(process_path.read_text())
                process["stdout_sha256"] = delivery.sha256_file(str(stdout))
                process_path.write_text(json.dumps(process))

        with unittest.mock.patch.object(delivery.Delivery, "complete_executor_turn",
                                        side_effect=replace_completed_evidence, autospec=True):
            with self.assertRaisesRegex(delivery.DeliveryError, "process record changed"):
                self.fixture.run_in_process(FAKE_START_CORRECT="1")
        self.assertTrue(replaced[0])
        self.assertEqual(self.fixture.calls("reviewer"), [])
        self.assertFalse((self.fixture.repository / "result.txt").exists())

    def test_external_check_intent_survives_loss_of_the_entire_call_directory(self):
        check = self.fixture.contract["definition_of_done"]["checks"][0]
        check["external_call"] = True
        self.fixture.contract["authorized_external_actions"].append(
            delivery.canonical_action("check", check["id"], check["command"]))
        real_run_process = delivery.run_process
        stopped = [False]

        def lose_completed_call(command, cwd, stdout_path, stderr_path, *args, **kwargs):
            result = real_run_process(command, cwd, stdout_path, stderr_path, *args, **kwargs)
            if not any(str(FAKE) in argument for argument in command) and not stopped[0]:
                stopped[0] = True
                shutil.rmtree(os.path.dirname(stdout_path))
                raise SystemExit(9)
            return result

        with unittest.mock.patch.object(delivery, "run_process", side_effect=lose_completed_call):
            with self.assertRaises(SystemExit):
                self.fixture.run_in_process(FAKE_START_CORRECT="1")
        invocations = self.fixture.saved()["check_invocations"]
        with self.assertRaisesRegex(delivery.DeliveryError, "owner reconciliation"):
            self.fixture.run_in_process(FAKE_START_CORRECT="1")
        self.assertEqual(self.fixture.saved()["check_invocations"], invocations)
        self.assertEqual(self.fixture.calls("reviewer"), [])

    def test_executor_process_is_verified_after_evidence_publication(self):
        self.fixture.contract["controller_review_policy"] = "llm_evaluate"
        real_decision = delivery.Delivery.controller_decision
        stopped = [False]

        def stop_before_evaluation(instance, phase, *args, **kwargs):
            if phase == "evaluate" and not stopped[0]:
                stopped[0] = True
                raise KeyboardInterrupt()
            return real_decision(instance, phase, *args, **kwargs)

        with unittest.mock.patch.object(delivery.Delivery, "controller_decision",
                                        side_effect=stop_before_evaluation, autospec=True):
            with self.assertRaises(delivery.Interrupted):
                self.fixture.run_in_process(FAKE_START_CORRECT="1")
        state = self.fixture.saved()
        evidence = json.loads((self.fixture.state / state["current_evidence"]).read_text())
        process_path = self.fixture.state / evidence["executor_log"] / "process.json"
        process = json.loads(process_path.read_text())
        process["exit_code"] = 1
        process_path.write_text(json.dumps(process))
        with self.assertRaisesRegex(delivery.DeliveryError, "process log content changed"):
            self.fixture.run_in_process(FAKE_START_CORRECT="1")
        self.assertFalse((self.fixture.repository / "result.txt").exists())

    def test_two_owner_edits_after_exchange_keep_the_latest_target(self):
        target = self.fixture.repository / "result.txt"
        target.write_text("clean base\n")
        subprocess.run(["git", "-C", str(self.fixture.repository), "add", "result.txt"], check=True)
        subprocess.run(["git", "-C", str(self.fixture.repository), "-c", "user.name=fixture",
                        "-c", "user.email=fixture@example.invalid", "-c", "commit.gpgsign=false",
                        "commit", "-q", "-m", "clean target"], check=True)

        def interrupt_apply(instance, evidence_hash):
            raise KeyboardInterrupt()

        with unittest.mock.patch.object(delivery.Delivery, "apply_accepted", side_effect=interrupt_apply,
                                        autospec=True):
            with self.assertRaises(delivery.Interrupted):
                self.fixture.run_in_process(FAKE_START_CORRECT="1")
        state = self.fixture.saved()
        old = json.loads((self.fixture.state / "applied.json").read_text())["result.txt"]
        backup = ".supervised-delivery-two-owner-edits.backup"
        prepared = self.fixture.repository / (backup + ".new")
        prepared.write_text("done\n")
        state["active_attempt"]["apply_backups"]["result.txt"] = {
            "source": backup, "retained": "apply-history/two-owner-edits.backup", "old": old,
            "exchange": True, "exchange_target_identity": delivery.path_identity(target),
            "exchange_prepared_identity": delivery.path_identity(prepared)}
        (self.fixture.state / "state.json").write_text(json.dumps(state))
        delivery.rename_exchange(str(target), str(prepared))
        prepared.write_text("first owner edit on old inode\n")
        target.write_text("second owner edit on published path\n")
        with self.assertRaisesRegex(delivery.DeliveryError, "current target was not replaced"):
            self.fixture.run_in_process(FAKE_START_CORRECT="1")
        self.assertEqual(target.read_text(), "second owner edit on published path\n")
        self.assertTrue(any(path.read_text() == "first owner edit on old inode\n"
                            for path in (self.fixture.state / "apply-history").glob("*.rollback")))

    def test_controller_intent_blocks_repeat_when_call_directory_is_lost(self):
        real_run_process = delivery.run_process
        stopped = [False]

        def lose_controller(command, cwd, stdout_path, stderr_path, *args, **kwargs):
            result = real_run_process(command, cwd, stdout_path, stderr_path, *args, **kwargs)
            if "controller" in command and not stopped[0]:
                stopped[0] = True
                shutil.rmtree(os.path.dirname(stdout_path))
                raise SystemExit(9)
            return result

        with unittest.mock.patch.object(delivery, "run_process", side_effect=lose_controller):
            with self.assertRaises(SystemExit):
                self.fixture.run_in_process(FAKE_START_CORRECT="1")
        calls = len(self.fixture.calls("controller"))
        with self.assertRaisesRegex(delivery.DeliveryError, "owner reconciliation is required"):
            self.fixture.run_in_process(FAKE_START_CORRECT="1")
        self.assertEqual(len(self.fixture.calls("controller")), calls)
        self.assertEqual(self.fixture.calls("executor"), [])

    def test_reviewer_intent_blocks_repeat_when_call_directory_is_lost(self):
        real_run_process = delivery.run_process
        stopped = [False]

        def lose_reviewer(command, cwd, stdout_path, stderr_path, *args, **kwargs):
            result = real_run_process(command, cwd, stdout_path, stderr_path, *args, **kwargs)
            if "reviewer" in command and not stopped[0]:
                stopped[0] = True
                shutil.rmtree(os.path.dirname(stdout_path))
                raise SystemExit(9)
            return result

        with unittest.mock.patch.object(delivery, "run_process", side_effect=lose_reviewer):
            with self.assertRaises(SystemExit):
                self.fixture.run_in_process(FAKE_START_CORRECT="1")
        calls = len(self.fixture.calls("reviewer"))
        with self.assertRaisesRegex(delivery.DeliveryError, "owner reconciliation is required"):
            self.fixture.run_in_process(FAKE_START_CORRECT="1")
        self.assertEqual(len(self.fixture.calls("reviewer")), calls)
        self.assertFalse((self.fixture.repository / "result.txt").exists())

    def test_executor_process_hash_uses_the_same_bytes_as_semantic_validation(self):
        real_loads = json.loads
        original = [None]
        mutated = [False]

        def mutate_after_read(value, *args, **kwargs):
            if isinstance(value, str) and '"stdout_sha256"' in value and '"timed_out"' in value \
                    and '"executor_log"' not in value:
                process_path = pathlib.Path(self.fixture.state / self.fixture.saved()["active_attempt"]["executor_log"],
                                            "process.json")
                original[0] = process_path.read_bytes()
                changed = real_loads(value)
                changed["exit_code"] = 1
                process_path.write_text(json.dumps(changed))
                mutated[0] = True
            return real_loads(value, *args, **kwargs)

        real_write_evidence = delivery.Delivery.write_evidence

        def restore_after_evidence(instance, checkpoint):
            result = real_write_evidence(instance, checkpoint)
            if mutated[0] and original[0] is not None:
                process_path = pathlib.Path(self.fixture.state / instance.state["active_attempt"]["executor_log"],
                                            "process.json")
                process_path.write_bytes(original[0])
            return result

        with unittest.mock.patch.object(delivery.json, "loads", side_effect=mutate_after_read):
            with unittest.mock.patch.object(delivery.Delivery, "write_evidence",
                                            side_effect=restore_after_evidence, autospec=True):
                self.assertEqual(self.fixture.run_in_process(FAKE_START_CORRECT="1"), 0)
        self.assertTrue(mutated[0])
        state = self.fixture.saved()
        evidence = json.loads((self.fixture.state / state["current_evidence"]).read_text())
        self.assertEqual(evidence["executor_process_sha256"], hashlib.sha256(original[0]).hexdigest())

    def test_controller_stdout_is_hashed_and_parsed_from_one_version(self):
        real_atomic = delivery.atomic_json
        interrupted = [False]

        def before_decision(path, value):
            if str(path).endswith("decision.json") and not interrupted[0]:
                interrupted[0] = True
                raise KeyboardInterrupt()
            real_atomic(path, value)

        with unittest.mock.patch.object(delivery, "atomic_json", side_effect=before_decision):
            with self.assertRaises(delivery.Interrupted):
                self.fixture.run_in_process(FAKE_START_CORRECT="1")
        real_sha256 = delivery.sha256_file
        substituted = [False]

        def substitute_after_old_hash(path, *args, **kwargs):
            result = real_sha256(path, *args, **kwargs)
            if str(path).endswith("controller-0001/stdout.jsonl") and not substituted[0]:
                substituted[0] = True
                stdout = pathlib.Path(path)
                events = [json.loads(line) for line in stdout.read_text().splitlines()]
                response = json.loads(events[0]["content"])
                response["instruction"] = "SUBSTITUTED_CONTROLLER_INSTRUCTION"
                events[0]["content"] = json.dumps(response)
                stdout.write_text("".join(json.dumps(event) + "\n" for event in events))
            return result

        with unittest.mock.patch.object(delivery, "sha256_file", side_effect=substitute_after_old_hash):
            self.assertEqual(self.fixture.run_in_process(FAKE_START_CORRECT="1"), 0)
        prompt = self.fixture.state / "checkpoints" / "0001" / "attempt-01" / "executor-turn-0001" / "prompt.txt"
        self.assertNotIn("SUBSTITUTED_CONTROLLER_INSTRUCTION", prompt.read_text())

    def test_controller_recovers_process_when_request_file_is_lost(self):
        self.fixture.contract["controller_review_policy"] = "llm_evaluate"
        real_atomic = delivery.atomic_json
        interrupted = [False]

        def before_decision(path, value):
            if str(path).endswith("decision.json") and not interrupted[0]:
                interrupted[0] = True
                raise KeyboardInterrupt()
            real_atomic(path, value)

        with unittest.mock.patch.object(delivery, "atomic_json", side_effect=before_decision):
            with self.assertRaises(delivery.Interrupted):
                self.fixture.run_in_process(FAKE_START_CORRECT="1")
        (self.fixture.state / "turns" / "controller-0001" / "request.json").unlink()
        calls = len(self.fixture.calls("controller"))
        self.assertEqual(self.fixture.run_in_process(FAKE_START_CORRECT="1"), 0)
        self.assertEqual(len(self.fixture.calls("controller")), calls + 1)
        self.assertEqual(self.fixture.saved()["controller_intents"][-1]["binding"]["phase"], "evaluate")

    def test_recovery_does_not_replace_newer_owner_content_after_publication(self):
        target = self.fixture.repository / "result.txt"
        target.write_text("clean base\n")
        subprocess.run(["git", "-C", str(self.fixture.repository), "add", "result.txt"], check=True)
        subprocess.run(["git", "-C", str(self.fixture.repository), "-c", "user.name=fixture",
                        "-c", "user.email=fixture@example.invalid", "-c", "commit.gpgsign=false",
                        "commit", "-q", "-m", "clean target"], check=True)

        def interrupt_apply(instance, evidence_hash):
            raise KeyboardInterrupt()

        with unittest.mock.patch.object(delivery.Delivery, "apply_accepted", side_effect=interrupt_apply,
                                        autospec=True):
            with self.assertRaises(delivery.Interrupted):
                self.fixture.run_in_process(FAKE_START_CORRECT="1")
        instance = delivery.Delivery(str(self.fixture.contract_path), str(self.fixture.state))
        instance.initialize()
        old = json.loads((self.fixture.state / "applied.json").read_text())["result.txt"]
        backup = ".supervised-delivery-owner-after-publication.backup"
        (self.fixture.repository / backup).write_text("clean base\n")
        instance.state["active_attempt"]["apply_backups"]["result.txt"] = {
            "source": backup, "retained": "apply-history/owner-after-publication.backup", "old": old,
            "exchange": True, "publication_attempted": False}
        target.write_text("latest published owner edit\n")
        with self.assertRaisesRegex(delivery.DeliveryError, "newer owner version"):
            instance.apply_path("result.txt", delivery.snapshot_tree(instance.repository),
                                json.loads((self.fixture.state / "applied.json").read_text()),
                                delivery.snapshot_tree(instance.source_repository))
        self.assertEqual(target.read_text(), "latest published owner edit\n")
        instance.state["active_attempt"]["apply_backups"]["result.txt"]["publication_attempted"] = True
        target.write_text("clean base\n")
        with self.assertRaisesRegex(delivery.DeliveryError, "newer owner version"):
            instance.apply_path("result.txt", delivery.snapshot_tree(instance.repository),
                                json.loads((self.fixture.state / "applied.json").read_text()),
                                delivery.snapshot_tree(instance.source_repository))
        self.assertEqual(target.read_text(), "clean base\n")

    def test_live_controller_stdout_cannot_change_after_its_hash(self):
        real_sha256 = delivery.sha256_file
        changed = [False]

        def change_after_hash(path, *args, **kwargs):
            result = real_sha256(path, *args, **kwargs)
            if str(path).endswith("controller-0001/stdout.jsonl") and not changed[0]:
                changed[0] = True
                stdout = pathlib.Path(path)
                events = [json.loads(line) for line in stdout.read_text().splitlines()]
                response = json.loads(events[0]["content"])
                response["instruction"] = "SUBSTITUTED_LIVE_CONTROLLER_INSTRUCTION"
                events[0]["content"] = json.dumps(response)
                stdout.write_text("".join(json.dumps(event) + "\n" for event in events))
            return result

        with unittest.mock.patch.object(delivery, "sha256_file", side_effect=change_after_hash):
            with self.assertRaisesRegex(delivery.DeliveryError, "stdout changed after its process record"):
                self.fixture.run_in_process(FAKE_START_CORRECT="1")
        self.assertTrue(changed[0])
        self.assertEqual(self.fixture.calls("executor"), [])

    def test_pending_decision_recovers_when_request_file_is_lost(self):
        self.fixture.contract["controller_review_policy"] = "llm_evaluate"
        real_save = delivery.Delivery.save
        stopped = [False]

        def stop_after_pending(instance):
            real_save(instance)
            if instance.state.get("pending_controller_decision") and instance.state["phase"] == "plan" \
                    and not stopped[0]:
                stopped[0] = True
                raise SystemExit(9)

        with unittest.mock.patch.object(delivery.Delivery, "save", side_effect=stop_after_pending, autospec=True):
            with self.assertRaises(SystemExit):
                self.fixture.run_in_process(FAKE_START_CORRECT="1")
        (self.fixture.state / "turns" / "controller-0001" / "request.json").unlink()
        self.assertEqual(self.fixture.run_in_process(FAKE_START_CORRECT="1"), 0)
        intents = self.fixture.saved()["controller_intents"]
        self.assertEqual([item["binding"]["phase"] for item in intents], ["plan", "evaluate"])

    def configure_empty_directory(self):
        self.fixture.contract["allowed_writes"] = ["generated", "generated/**"]
        self.fixture.contract["definition_of_done"]["checks"] = [{
            "id": "directory", "external_call": False, "timeout_seconds": 10,
            "command": [sys.executable, "-c", "import pathlib,sys; sys.exit(not pathlib.Path('generated').is_dir())"],
        }]
        self.fixture.contract["definition_of_done"]["artifacts"] = []

    def test_interruption_before_directory_publication_can_resume(self):
        self.configure_empty_directory()
        real_rename = delivery.rename_noreplace
        interrupted = [False]

        def before_publication(source, destination, *args, **kwargs):
            if destination == "generated" and str(source).endswith(".directory") and not interrupted[0]:
                interrupted[0] = True
                raise KeyboardInterrupt()
            return real_rename(source, destination, *args, **kwargs)

        with unittest.mock.patch.object(delivery, "rename_noreplace", side_effect=before_publication):
            with self.assertRaises(delivery.Interrupted):
                self.fixture.run_in_process(FAKE_EMPTY_DIR="1")
        self.assertFalse((self.fixture.repository / "generated").exists())
        self.assertEqual(self.fixture.run_in_process(FAKE_EMPTY_DIR="1"), 0)
        self.assertTrue((self.fixture.repository / "generated").is_dir())

    def test_owner_deletion_of_published_directory_is_not_undone(self):
        self.configure_empty_directory()
        real_atomic = delivery.atomic_json
        interrupted = [False]

        def before_applied_record(path, value):
            if str(path).endswith("applied.json") and (self.fixture.repository / "generated").is_dir() \
                    and not interrupted[0]:
                interrupted[0] = True
                raise KeyboardInterrupt()
            real_atomic(path, value)

        with unittest.mock.patch.object(delivery, "atomic_json", side_effect=before_applied_record):
            with self.assertRaises(delivery.Interrupted):
                self.fixture.run_in_process(FAKE_EMPTY_DIR="1")
        target = self.fixture.repository / "generated"
        self.assertTrue(target.is_dir())
        target.rmdir()
        with self.assertRaisesRegex(delivery.DeliveryError, "owner deletion is preserved"):
            self.fixture.run_in_process(FAKE_EMPTY_DIR="1")
        self.assertFalse(target.exists())

    def test_external_check_logs_must_survive_until_the_next_round(self):
        self.fixture.contract["allowed_writes"].append("generated.txt")
        self.fixture.contract["definition_of_done"]["checks"].append({
            "id": "generate", "external_call": True, "timeout_seconds": 10,
            "command": [sys.executable, "-c",
                        "import pathlib; p=pathlib.Path('generated.txt'); p.write_text('once\\n') if not p.exists() else None"],
        })
        check = self.fixture.contract["definition_of_done"]["checks"][-1]
        self.fixture.contract["authorized_external_actions"].append(
            delivery.canonical_action("check", check["id"], check["command"]))
        real_save = delivery.Delivery.save
        stopped = [False]

        def stop_after_round_change(instance):
            real_save(instance)
            active = instance.state.get("active_attempt")
            if active and active.get("check_rounds") == 2 and not stopped[0]:
                stopped[0] = True
                raise SystemExit(9)

        with unittest.mock.patch.object(delivery.Delivery, "save", side_effect=stop_after_round_change, autospec=True):
            with self.assertRaises(SystemExit):
                self.fixture.run_in_process(FAKE_START_CORRECT="1", FAKE_TWO_CHECKS="1")
        log = next(self.fixture.state.glob("checkpoints/0001/attempt-01/checks/generate-*/stdout.log"))
        shutil.rmtree(log.parent)
        invocations = self.fixture.saved()["check_invocations"]
        with self.assertRaisesRegex(delivery.DeliveryError, "logs are missing or changed"):
            self.fixture.run_in_process(FAKE_START_CORRECT="1", FAKE_TWO_CHECKS="1")
        self.assertEqual(self.fixture.saved()["check_invocations"], invocations)

    def test_interrupt_during_reject_transition_resumes_with_same_executor(self):
        stopped = [False]
        real_save = delivery.Delivery.save

        def save(instance):
            real_save(instance)
            checkpoints = instance.state.get("checkpoints") or []
            attempts = checkpoints[-1].get("attempts", []) if checkpoints else []
            if not stopped[0] and attempts and attempts[-1].get("decision_source") == "deterministic_checks":
                stopped[0] = True
                raise KeyboardInterrupt()

        with unittest.mock.patch.object(delivery.Delivery, "save", side_effect=save, autospec=True):
            with self.assertRaises(delivery.Interrupted):
                self.fixture.run_in_process()
        saved = self.fixture.saved()
        self.assertEqual(saved["phase"], "executor")
        self.assertIsNone(saved["active_attempt"])
        self.assertEqual(len(saved["checkpoints"][0]["attempts"]), 1)
        self.assertIsNotNone(saved["pending_correction"])
        executor_id = saved["executor_session_id"]
        checks_at_stop = saved["check_invocations"]
        self.assertEqual(self.fixture.run_in_process(), 0)
        self.assertEqual(self.fixture.saved()["executor_session_id"], executor_id)
        self.assertEqual(self.fixture.saved()["check_invocations"], checks_at_stop + 1)
        self.assertEqual(len(self.fixture.calls("executor")), 2)
        attempts = self.fixture.saved()["checkpoints"][0]["attempts"]
        self.assertEqual([attempt["number"] for attempt in attempts], [1, 2])
        self.assertEqual([attempt["decision"] for attempt in attempts], ["rejected", "accepted"])

    def test_interrupt_during_plan_append_does_not_skip_checkpoint(self):
        self.fixture.contract["controller_review_policy"] = "llm_evaluate"
        stopped = [False]

        class InterruptingCheckpoints(list):
            def append(self, value):
                super().append(value)
                if not stopped[0]:
                    stopped[0] = True
                    raise KeyboardInterrupt()

        real_save = delivery.Delivery.save

        def save(instance):
            real_save(instance)
            if not isinstance(instance.state.get("checkpoints"), InterruptingCheckpoints):
                instance.state["checkpoints"] = InterruptingCheckpoints(instance.state.get("checkpoints", []))

        with unittest.mock.patch.object(delivery.Delivery, "save", side_effect=save, autospec=True):
            with self.assertRaises(delivery.Interrupted):
                self.fixture.run_in_process(FAKE_START_CORRECT="1")
        self.assertEqual(self.fixture.saved()["checkpoints"], [])
        self.assertEqual(self.fixture.run_in_process(FAKE_START_CORRECT="1"), 0)
        self.assertEqual(self.fixture.saved()["current_checkpoint"], 1)
        self.assertEqual(len(self.fixture.saved()["checkpoints"]), 1)
        self.assertEqual(len(self.fixture.calls("controller")), 2)

    def test_interrupt_during_accept_append_does_not_duplicate_attempt(self):
        stopped = [False]

        class InterruptingAttempts(list):
            def append(self, value):
                super().append(value)
                if value.get("decision") == "accepted" and not stopped[0]:
                    stopped[0] = True
                    raise KeyboardInterrupt()

        real_save = delivery.Delivery.save

        def save(instance):
            real_save(instance)
            for checkpoint in instance.state.get("checkpoints", []):
                if not isinstance(checkpoint["attempts"], InterruptingAttempts):
                    checkpoint["attempts"] = InterruptingAttempts(checkpoint["attempts"])

        with unittest.mock.patch.object(delivery.Delivery, "save", side_effect=save, autospec=True):
            with self.assertRaises(delivery.Interrupted):
                self.fixture.run_in_process(FAKE_START_CORRECT="1")
        self.assertEqual(self.fixture.saved()["checkpoints"][0]["attempts"], [])
        self.assertEqual(self.fixture.run_in_process(FAKE_START_CORRECT="1"), 0)
        attempts = self.fixture.saved()["checkpoints"][0]["attempts"]
        self.assertEqual([attempt["number"] for attempt in attempts], [1])

    def test_interrupt_during_owner_append_does_not_duplicate_attempt(self):
        self.fixture.contract["controller_review_policy"] = "llm_evaluate"
        stopped = [False]

        class InterruptingAttempts(list):
            def append(self, value):
                super().append(value)
                if value.get("decision") == "awaiting_owner" and not stopped[0]:
                    stopped[0] = True
                    raise KeyboardInterrupt()

        real_save = delivery.Delivery.save

        def save(instance):
            real_save(instance)
            for checkpoint in instance.state.get("checkpoints", []):
                if not isinstance(checkpoint["attempts"], InterruptingAttempts):
                    checkpoint["attempts"] = InterruptingAttempts(checkpoint["attempts"])

        environment = {"FAKE_START_CORRECT": "1", "FAKE_NEEDS_OWNER": "1"}
        with unittest.mock.patch.object(delivery.Delivery, "save", side_effect=save, autospec=True):
            with self.assertRaises(delivery.Interrupted):
                self.fixture.run_in_process(**environment)
        self.assertEqual(self.fixture.saved()["checkpoints"][0]["attempts"], [])
        self.assertEqual(self.fixture.run_in_process(**environment), 5)
        attempts = self.fixture.saved()["checkpoints"][0]["attempts"]
        self.assertEqual([attempt["number"] for attempt in attempts], [1])
        self.assertEqual(len(self.fixture.calls("executor")), 1)

    def test_interrupt_after_completed_save_preserves_terminal_state(self):
        real_save = delivery.Delivery.save
        stopped = [False]

        def save(instance):
            real_save(instance)
            if instance.state.get("phase") == "completed" and not stopped[0]:
                stopped[0] = True
                raise KeyboardInterrupt()

        with unittest.mock.patch.object(delivery.Delivery, "save", side_effect=save, autospec=True):
            with self.assertRaises(delivery.Interrupted):
                self.fixture.run_in_process(FAKE_START_CORRECT="1")
        self.assertEqual(self.fixture.saved()["status"], "completed")
        self.assertEqual(self.fixture.run_in_process(FAKE_START_CORRECT="1"), 0)
        self.assertEqual((self.fixture.repository / "result.txt").read_text(), "done\n")

    def test_interrupt_after_owner_wait_save_preserves_waiting_state(self):
        real_save = delivery.Delivery.save
        stopped = [False]

        def save(instance):
            real_save(instance)
            if instance.state.get("phase") == "awaiting_owner" and not stopped[0]:
                stopped[0] = True
                raise KeyboardInterrupt()

        with unittest.mock.patch.object(delivery.Delivery, "save", side_effect=save, autospec=True):
            with self.assertRaises(delivery.Interrupted):
                self.fixture.run_in_process(FAKE_NEEDS_OWNER_PLAN="1")
        self.assertEqual(self.fixture.saved()["status"], "awaiting_owner")
        self.assertEqual(self.fixture.run_in_process(FAKE_NEEDS_OWNER_PLAN="1"), 5)
        self.assertEqual(self.fixture.calls("executor"), [])


class LogicTest(unittest.TestCase):
    def setUp(self):
        fake_mode = unittest.mock.patch.dict(os.environ, {"SUPERVISED_DELIVERY_OFFLINE_FAKE": "1"})
        fake_mode.start()
        self.addCleanup(fake_mode.stop)

    def test_binary_required_change_only_decodes_for_string_checks(self):
        with tempfile.TemporaryDirectory() as directory:
            path = pathlib.Path(directory, "image.png")
            path.write_bytes(b"\x89PNG\x00before")
            baseline = {path.name: delivery.path_record(path)}
            path.write_bytes(b"\x89PNG\x00after")
            change = {"path": path.name, "must_change": True, "required_strings": [], "forbidden_strings": []}
            result, = delivery.evaluate_required_changes([change], baseline, directory)
            self.assertTrue(result["pass"], result["reason"])
            for key in ("required_strings", "forbidden_strings"):
                with self.subTest(key=key):
                    result, = delivery.evaluate_required_changes([dict(change, **{key: ["after"]})], baseline, directory)
                    self.assertFalse(result["pass"])
                    self.assertIn("not valid UTF-8 for string checks", result["reason"])

    def test_private_key_marker_is_rejected_in_task(self):
        with self.assertRaisesRegex(delivery.ContractError, "contract.task"):
            delivery.check_no_secrets({"task": "Synthetic marker: -----BEGIN PRIVATE KEY-----"})

    def test_embedded_json_secret_is_rejected_in_task(self):
        with self.assertRaisesRegex(delivery.ContractError, "contract.task.password"):
            delivery.check_no_secrets({"task": 'Use this example {"password": "SYNTHETIC_MARKER"}'})

    def test_tree_snapshot_detects_ignored_changes_and_symlinks(self):
        root = tempfile.mkdtemp(prefix="supervised-snapshot-")
        try:
            pathlib.Path(root, ".git").mkdir()
            pathlib.Path(root, ".git", "internal").write_text("not product")
            pathlib.Path(root, "ignored.log").write_text("before")
            os.symlink("ignored.log", os.path.join(root, "link"))
            pathlib.Path(root, "actual-dir").mkdir()
            os.symlink("actual-dir", os.path.join(root, "link-dir"))
            before = delivery.snapshot_tree(root)
            self.assertNotIn(".git/internal", before)
            self.assertEqual(before["link"]["type"], "link")
            self.assertEqual(before["link-dir"]["type"], "dirlink")
            pathlib.Path(root, "ignored.log").write_text("after")
            after = delivery.snapshot_tree(root)
            self.assertEqual(delivery.changed_paths(before, after), ["ignored.log"])
            self.assertTrue(delivery.allowed("dir/file.py", ["dir/**"]))
            self.assertFalse(delivery.allowed("other/file.py", ["dir/**"]))
        finally:
            shutil.rmtree(root)

    def test_unreadable_directories_fail_snapshot_instead_of_being_omitted(self):
        with tempfile.TemporaryDirectory() as directory:
            blocked = pathlib.Path(directory, "blocked")
            blocked.mkdir()
            os.chmod(blocked, 0)
            try:
                with self.assertRaises(PermissionError):
                    delivery.snapshot_tree(directory)
            finally:
                os.chmod(blocked, 0o700)

    def test_template_values_are_not_rescanned(self):
        rendered = delivery.render("{{contract}} {{checkpoint}}", {
            "contract": "Preserve literal {{checkpoint}}", "checkpoint": "edit-template"})
        self.assertEqual(rendered, "Preserve literal {{checkpoint}} edit-template")

    def test_nonstring_role_and_boolean_numeric_limits_are_handled(self):
        with tempfile.TemporaryDirectory() as directory:
            path = pathlib.Path(directory, "output.jsonl")
            delivery.save_process_output(str(path), b'{"role":[]}\n{"type":"delta","text":"ok"}\n')
            self.assertEqual(json.loads(path.read_text().splitlines()[1])["text"], "ok")
        contract = json.loads((PLUGIN / "contract.example.json").read_text())
        with tempfile.TemporaryDirectory() as repository:
            subprocess.run(["git", "-C", repository, "init", "-q"], check=True)
            subprocess.run(["git", "-C", repository, "-c", "user.name=fixture",
                            "-c", "user.email=fixture@example.invalid", "-c", "commit.gpgsign=false",
                            "commit", "-q", "--allow-empty", "-m", "fixture"], check=True)
            contract["repository"] = repository
            for field in ("controller_turns", "executor_turns", "reviewer_calls", "wall_seconds"):
                invalid = copy.deepcopy(contract)
                invalid["budgets"][field] = True
                with self.subTest(field=field):
                    with self.assertRaisesRegex(delivery.ContractError, "budgets\\." + field):
                        delivery.validate_contract(invalid)
            invalid = copy.deepcopy(contract)
            invalid["reviewers"][0]["max_calls"] = True
            with self.assertRaisesRegex(delivery.ContractError, "max_calls"):
                delivery.validate_contract(invalid)
            invalid = copy.deepcopy(contract)
            invalid["definition_of_done"]["checks"][0]["timeout_seconds"] = True
            with self.assertRaisesRegex(delivery.ContractError, "timeout_seconds"):
                delivery.validate_contract(invalid)

    def test_reviewer_verdict_rejects_boolean_checkpoint_and_attempt(self):
        instance = object.__new__(delivery.Delivery)
        for value in (True, 1.0):
            candidate = {"checkpoint": value, "attempt": value, "evidence_sha256": "digest"}
            with self.subTest(value=value):
                with self.assertRaisesRegex(delivery.DeliveryError, "different checkpoint"):
                    instance.validate_reviewer_verdict(candidate, {}, {"number": 1}, 1, "digest")

    def test_apply_parent_change_before_journal_load_is_a_clean_delivery_error(self):
        with tempfile.TemporaryDirectory() as temporary_directory:
            directory = os.path.realpath(temporary_directory)
            instance = object.__new__(delivery.Delivery)
            instance.repository = directory
            instance.source_repository = directory
            instance.state = {"active_attempt": {"apply_backups": {}, "directory_intents": {}}}
            with unittest.mock.patch.object(delivery, "parent_is_current", return_value=False):
                with self.assertRaisesRegex(delivery.DeliveryError, "parent directory moved"):
                    instance.apply_path("result.txt", {}, {}, {})

    def test_parsers_reject_malformed_ids_and_non_json(self):
        self.assertFalse(delivery.valid_id("../bad", "kimi"))
        self.assertFalse(delivery.valid_id("not-a-uuid", "codex"))
        self.assertTrue(delivery.valid_id("01KABC", "kimi"))
        with tempfile.TemporaryDirectory() as directory:
            path = pathlib.Path(directory, "result")
            message = pathlib.Path(directory, "last-message.txt")
            message.write_text("x")
            path.write_text("not json")
            with self.assertRaises(delivery.DeliveryError):
                delivery.parse_codex_bytes(path.read_bytes(), message.read_bytes())
            path.write_text(json.dumps({"type": "thread.started", "thread_id": "../bad"}))
            with self.assertRaisesRegex(delivery.DeliveryError, "UUID"):
                delivery.parse_codex_bytes(path.read_bytes(), message.read_bytes())

    def test_interrupt_before_watchdog_terminates_cli_and_cleans_fifo(self):
        real_popen = subprocess.Popen

        def interrupt_watchdog(*args, **kwargs):
            if len(args[0]) > 2 and args[0][1:3] == ["-c", delivery.WATCHDOG]:
                raise KeyboardInterrupt()
            return real_popen(*args, **kwargs)

        with tempfile.TemporaryDirectory() as directory:
            fifo = os.path.join(directory, "verdict.fifo")
            with unittest.mock.patch.object(delivery.subprocess, "Popen", side_effect=interrupt_watchdog):
                with unittest.mock.patch.object(delivery, "terminate_process",
                                                wraps=delivery.terminate_process) as terminate:
                    with self.assertRaises(KeyboardInterrupt):
                        delivery.run_process([sys.executable, "-c", "import pathlib; pathlib.Path('cli-started').write_text('yes')"],
                                             directory, os.path.join(directory, "out"), os.path.join(directory, "err"),
                                             30, aux_path=fifo)
            self.assertTrue(terminate.called)
            self.assertFalse(os.path.exists(fifo))
            self.assertFalse(os.path.exists(os.path.join(directory, "cli-started")))

    def test_interrupt_during_supervisor_flush_cleans_up_without_double_close(self):
        real_fdopen = delivery.os.fdopen

        class InterruptingControl:
            def __init__(self, stream):
                self.stream = stream

            def __enter__(self):
                return self

            def __exit__(self, *args):
                self.stream.close()

            def write(self, data):
                return self.stream.write(data)

            def flush(self):
                self.stream.close()
                raise KeyboardInterrupt()

        with tempfile.TemporaryDirectory() as directory:
            with unittest.mock.patch.object(delivery.os, "fdopen", side_effect=lambda *args: InterruptingControl(real_fdopen(*args))):
                with unittest.mock.patch.object(delivery, "terminate_process", wraps=delivery.terminate_process) as terminate:
                    with unittest.mock.patch.object(delivery, "finish_watchdog", wraps=delivery.finish_watchdog) as finish:
                        with self.assertRaises(KeyboardInterrupt):
                            delivery.run_process([sys.executable, "-c", "pass"], directory,
                                                 os.path.join(directory, "out"), os.path.join(directory, "err"), 5)
            self.assertTrue(terminate.called)
            self.assertTrue(finish.called)

    def test_incomplete_secret_field_and_secret_valued_key_are_redacted(self):
        marker = "synthetic-secret-valued-key"
        with tempfile.TemporaryDirectory() as directory:
            with unittest.mock.patch.dict(os.environ, {"FIXTURE_API_TOKEN": marker}):
                structured = pathlib.Path(directory, "structured.json")
                delivery.save_process_output(str(structured), json.dumps({marker: "ordinary"}).encode())
                self.assertNotIn(marker, structured.read_text())
                incomplete = pathlib.Path(directory, "incomplete.log")
                delivery.save_process_output(str(incomplete), b'{"password":"SYNTHETIC_ONLY')
                self.assertNotIn("SYNTHETIC_ONLY", incomplete.read_text())
                self.assertIn("[REDACTED]", incomplete.read_text())
                delivery.save_process_output(str(incomplete), b'{"password":"before\\"AFTER')
                self.assertNotIn("AFTER", incomplete.read_text())
                delivery.save_process_output(str(incomplete), b'{"token":123456')
                self.assertNotIn("123456", incomplete.read_text())
                delivery.save_process_output(str(incomplete), b'{"credentials":["first","SECOND_SYNTHETIC')
                self.assertNotIn("SECOND_SYNTHETIC", incomplete.read_text())
                delivery.save_process_output(str(incomplete), b'{"credentials":[\n"EXAMPLE_ONLY"')
                self.assertNotIn("EXAMPLE_ONLY", incomplete.read_text())
                delivery.save_process_output(str(incomplete), b'{"credentials":\n["FIRST","SECOND"],\n"other":\n1')
                self.assertNotIn("FIRST", incomplete.read_text())
                self.assertNotIn("SECOND", incomplete.read_text())
                delivery.save_process_output(str(incomplete), b'-----BEGIN PRIVATE KEY-----\nKEY_BODY\n{"ok":1}\n')
                self.assertNotIn("KEY_BODY", incomplete.read_text())
                delivery.save_process_output(str(incomplete), b'{"token":"first\nSECOND_MARKER}')
                self.assertNotIn("SECOND_MARKER", incomplete.read_text())

    def test_numeric_environment_secret_is_redacted_before_json_parsing(self):
        with tempfile.TemporaryDirectory() as directory:
            with unittest.mock.patch.dict(os.environ, {"FIXTURE_API_TOKEN": "123456"}):
                path = pathlib.Path(directory, "numeric.json")
                delivery.save_process_output(str(path), b"123456")
                self.assertNotIn("123456", path.read_text())
                delivery.save_process_output(str(path), b'{"ordinary":123456}')
                self.assertNotIn("123456", path.read_text())

    def test_process_timeout_is_124_and_logs_are_preserved(self):
        with tempfile.TemporaryDirectory() as directory:
            result = delivery.run_process([sys.executable, "-c", "import time; time.sleep(10)"], directory,
                                          os.path.join(directory, "out"), os.path.join(directory, "err"), 0.05)
            self.assertEqual(result["exit_code"], 124)
            self.assertTrue(result["timed_out"])
            self.assertTrue(os.path.exists(os.path.join(directory, "out")))

    def test_process_output_is_redacted_before_persisting(self):
        marker = "synthetic-fixture-credential-value"
        with tempfile.TemporaryDirectory() as directory:
            with unittest.mock.patch.dict(os.environ, {"FIXTURE_API_KEY": marker}):
                result = delivery.run_process([sys.executable, "-c",
                                               "import os; print('inherited=' + str('FIXTURE_API_KEY' in os.environ)); "
                                               f"print({marker!r}); print('api_key=another-fixture-value')"],
                                              directory, os.path.join(directory, "out"), os.path.join(directory, "err"), 5)
            self.assertEqual(result["exit_code"], 0)
            output = pathlib.Path(directory, "out").read_text()
            self.assertIn("inherited=False", output)
            self.assertNotIn(marker, output)
            self.assertNotIn("another-fixture-value", output)
            self.assertIn("[REDACTED]", output)

    def test_structured_output_is_redacted_without_breaking_json(self):
        with tempfile.TemporaryDirectory() as directory:
            path = pathlib.Path(directory, "codex.jsonl")
            message = pathlib.Path(directory, "last-message.txt")
            thread_id = "abcdefab-cdef-4abc-8def-abcdefabcdef"
            events = [{"type": "thread.started", "thread_id": thread_id},
                      {"type": "turn.completed", "nested": {"password": "synthetic-password-value"}}]
            delivery.save_process_output(str(path), "".join(json.dumps(event) + "\n" for event in events).encode())
            delivery.save_process_output(str(message), b"Bearer synthetic-value")
            session, result = delivery.parse_codex_bytes(path.read_bytes(), message.read_bytes())
            self.assertEqual(session, thread_id)
            self.assertEqual(result["result"], "[REDACTED]")
            self.assertIn("[REDACTED]", path.read_text())

    def test_mixed_and_nested_json_text_is_redacted(self):
        with tempfile.TemporaryDirectory() as directory:
            path = pathlib.Path(directory, "mixed.log")
            embedded = json.dumps({"password": "synthetic-nested-value"})
            data = ("notice\n" + embedded + "\n" + json.dumps({"content": embedded})).encode()
            delivery.save_process_output(str(path), data)
            saved = path.read_text()
            self.assertNotIn("synthetic-nested-value", saved)
            self.assertIn("REDACTED", saved)

    def test_redaction_preserves_nonsecret_json_instruction_bytes(self):
        text = 'Write exactly [1,2] and {"path":"result.txt","mode":"preserve-spacing"} without reformatting.'
        self.assertEqual(delivery.redact_text(text), text)

    def test_truncated_private_key_output_is_fully_redacted(self):
        with tempfile.TemporaryDirectory() as directory:
            path = pathlib.Path(directory, "truncated.log")
            delivery.save_process_output(
                str(path), b"-----BEGIN SYNTHETIC PRIVATE KEY-----\nFIXTURE_ONLY_PRIVATE_MATERIAL\n")
            saved = path.read_text()
            self.assertNotIn("FIXTURE_ONLY_PRIVATE_MATERIAL", saved)
            self.assertEqual(saved, "[REDACTED PRIVATE KEY]")

    def test_structured_output_redacts_cross_record_pem_and_incomplete_credentials(self):
        with tempfile.TemporaryDirectory() as directory:
            path = pathlib.Path(directory, "structured.log")
            delivery.save_process_output(
                str(path), b'{"content":"-----BEGIN PRIVATE KEY-----"}\n{"content":"FIXTURE_PEM_BODY"}\n')
            self.assertNotIn("FIXTURE_PEM_BODY", path.read_text())
            delivery.save_process_output(
                str(path), json.dumps({"log": ["-----BEGIN PRIVATE KEY-----", "FIXTURE_ARRAY_BODY"]}).encode())
            self.assertNotIn("FIXTURE_ARRAY_BODY", path.read_text())
            cleaned = delivery.redact_value({"log": ["-----BEGIN PRIVATE KEY-----", "FIXTURE_ARRAY_BODY",
                                                     "-----END PRIVATE KEY-----"]})
            self.assertNotIn("FIXTURE_ARRAY_BODY", json.dumps(cleaned))
            nested = {"result": 'partial {"credentials": ["FIXTURE_A", "FIXTURE_B'}
            delivery.save_process_output(str(path), json.dumps(nested).encode())
            saved = path.read_text()
            self.assertNotIn("FIXTURE_A", saved)
            self.assertNotIn("FIXTURE_B", saved)
            nested = {"result": 'partial {"credentials":[["first"],"EXAMPLE_TAIL'}
            delivery.save_process_output(str(path), json.dumps(nested).encode())
            self.assertNotIn("EXAMPLE_TAIL", path.read_text())
            nested = {"result": 'partial {"credentials":["FIRST","SECOND"'}
            delivery.save_process_output(str(path), json.dumps(nested).encode())
            saved = path.read_text()
            self.assertNotIn("FIRST", saved)
            self.assertNotIn("SECOND", saved)
            nested = {"result": 'partial {"credentials":{"client":"EXAMPLE_A","value":"EXAMPLE_B"},"other":'}
            delivery.save_process_output(str(path), json.dumps(nested).encode())
            saved = path.read_text()
            self.assertNotIn("EXAMPLE_A", saved)
            self.assertNotIn("EXAMPLE_B", saved)
            nested = {"result": 'partial {"creden\\u0074ials":{"one":"EXAMPLE_A","two":"EXAMPLE_B"},"more":'}
            delivery.save_process_output(str(path), json.dumps(nested).encode())
            saved = path.read_text()
            self.assertNotIn("EXAMPLE_A", saved)
            self.assertNotIn("EXAMPLE_B", saved)
            nested = {"result": 'partial {"to\\u006ben":"DEMO_MARKER","other":'}
            delivery.save_process_output(str(path), json.dumps(nested).encode())
            self.assertNotIn("DEMO_MARKER", path.read_text())
            with unittest.mock.patch.dict(os.environ, {"FIXTURE_TOKEN": "BLUE_CANARY"}):
                delivery.save_process_output(str(path), json.dumps([{"text": "BLUE_"}, {"text": "CANARY"}]).encode())
                saved = path.read_text()
                self.assertNotIn("BLUE_CANARY", saved)
                self.assertNotIn("BLUE_", saved)
                self.assertNotIn("CANARY", saved)

    def test_reviewer_ids_are_unique_on_case_insensitive_filesystems(self):
        fixture = Fixture()
        try:
            contract = fixture.contract
            second = json.loads(json.dumps(contract["reviewers"][0]))
            contract["reviewers"][0]["id"] = "Fresh"
            second["id"] = "fresh"
            contract["reviewers"].append(second)
            with self.assertRaisesRegex(delivery.ContractError, "ignoring case"):
                delivery.validate_contract(contract)
        finally:
            fixture.close()

    def test_automatic_correction_names_the_actual_evidence_path(self):
        instance = object.__new__(delivery.Delivery)
        instance.state_dir = "/tmp/supervised-state"
        instance.state = {"current_evidence": "checkpoints/0001/attempt-02/evidence-03.json"}
        correction = instance.correction_for({"failures": ["check content exited 1"]}, {"action": "accept"})
        self.assertIn("/tmp/supervised-state/checkpoints/0001/attempt-02/evidence-03.json", correction)
        self.assertNotIn("Inspect evidence.json", correction)

    def test_full_accepted_snapshot_does_not_undo_later_owner_deletion(self):
        with tempfile.TemporaryDirectory() as directory:
            root = pathlib.Path(directory)
            repository = root / "repository"
            state = root / "state"
            repository.mkdir()
            state.mkdir()
            retained = state / "apply-history" / "old.backup"
            retained.parent.mkdir()
            retained.write_text("B\n")
            accepted_a = {"type": "file", "mode": 0o644, "sha256": hashlib.sha256(b"A\n").hexdigest()}
            instance = object.__new__(delivery.Delivery)
            instance.source_repository = str(repository.resolve())
            instance.state_dir = str(state.resolve())
            instance.repository = str(root / "workspace")
            instance.state = {"active_attempt": {
                "accepted_records": {"result.txt": accepted_a},
                "apply_backups": {"result.txt": {
                    "source": ".supervised-delivery-old.backup", "retained": "apply-history/old.backup",
                    "old": delivery.path_record(retained)}},
                "directory_intents": {},
            }}
            instance.recover_apply_journal({"result.txt": delivery.path_record(retained)})
            self.assertFalse((repository / "result.txt").exists())
            self.assertEqual(retained.read_text(), "B\n")
            backup = repository / ".supervised-delivery-exchange.backup"
            backup.write_text("A\n")
            old = delivery.path_record(retained)
            instance.state["active_attempt"]["apply_backups"]["result.txt"] = {
                "source": backup.name, "retained": "apply-history/missing.backup", "old": old,
                "exchange": True}
            instance.recover_apply_journal({"result.txt": old})
            self.assertFalse((repository / "result.txt").exists())
            self.assertEqual(backup.read_text(), "A\n")
            with self.assertRaisesRegex(delivery.DeliveryError, "owner removed an exchanged target"):
                instance.apply_path("result.txt", {"result.txt": accepted_a}, {"result.txt": old}, {})
            self.assertFalse((repository / "result.txt").exists())
            self.assertEqual(backup.read_text(), "A\n")

    def test_plain_client_secret_is_redacted_before_persistence(self):
        with tempfile.TemporaryDirectory() as directory:
            path = pathlib.Path(directory, "output.log")
            for sample in ("client_secret=EXAMPLE_ONLY", "credentials=EXAMPLE_ONLY",
                           "token_value=EXAMPLE_ONLY", 'client_secret="EXAMPLE_ONLY with spaces"',
                           'client_secret="EXAMPLE_ONLY\\"quoted tail"', 'client_secret="EXAMPLE_ONLY with unclosed tail',
                           'client_secret="EXAMPLE ONLY"\nFAIL: check X'):
                delivery.save_process_output(str(path), sample.encode())
                saved = path.read_text()
                self.assertNotIn("EXAMPLE_ONLY", saved)
                self.assertNotIn("EXAMPLE ONLY", saved)
                self.assertNotIn("with spaces", saved)
                self.assertNotIn("quoted tail", saved)
                self.assertNotIn("unclosed tail", saved)
                self.assertIn("[REDACTED]", saved)
                if sample.endswith("FAIL: check X"):
                    self.assertTrue(saved.endswith("\nFAIL: check X"))

    def test_kimi_rejects_incomplete_last_assistant_message(self):
        accept = {"role": "assistant", "content": '{"action":"accept","done":true}'}
        hint = {"type": "session.resume_hint", "session_id": "01KCONTROLLER000000000000001"}
        for last in ({"role": "assistant", "content": None},
                     {"role": "assistant", "content": "working", "tool_calls": [{"name": "tool"}]}):
            data = "".join(json.dumps(event) + "\n" for event in [accept, last, hint]).encode()
            with self.assertRaisesRegex(delivery.DeliveryError, "no final assistant message"):
                delivery.parse_kimi_bytes(data)

    def test_multiline_quoted_secret_does_not_leak_or_remove_diagnostics(self):
        with tempfile.TemporaryDirectory() as directory:
            path = pathlib.Path(directory, "output.log")
            delivery.save_process_output(str(path), b'TOKEN="first line\nSECOND_LINE_MARKER"\nFAIL: check Y')
            self.assertEqual(path.read_text(), "[REDACTED]\nFAIL: check Y")
            delivery.save_process_output(str(path), b'1\nclient_secret=EXAMPLE_ONLY\nFAIL: check X')
            self.assertEqual(path.read_text(), "1\n[REDACTED]\nFAIL: check X")

    def test_secret_split_across_jsonl_events_is_not_persisted(self):
        with tempfile.TemporaryDirectory() as directory:
            path = pathlib.Path(directory, "output.jsonl")
            events = [{"text": 'TOKEN="first line'}, {"text": 'SECOND_LINE_MARKER"\nFAIL: check Y'}]
            data = "".join(json.dumps(event) + "\n" for event in events).encode()
            delivery.save_process_output(str(path), data)
            saved = path.read_text()
            self.assertNotIn("SECOND_LINE_MARKER", saved)
            self.assertIn("redacted", saved.casefold())

    def test_json_field_secret_and_broken_jsonl_tail_are_not_persisted(self):
        with tempfile.TemporaryDirectory() as directory:
            path = pathlib.Path(directory, "output.jsonl")
            variants = [
                [{"text": '{"token":"first'}, {"text": 'MARKER_END"}'}],
                [{"text": 'TOKEN="first line'}, {"text": "SECOND_LINE_MARKER\"\nFAIL"}],
            ]
            for index, events in enumerate(variants):
                data = "".join(json.dumps(event) + "\n" for event in events)
                if index == 1:
                    data += "{broken\n"
                delivery.save_process_output(str(path), data.encode())
                saved = path.read_text()
                self.assertNotIn("MARKER_END", saved)
                self.assertNotIn("SECOND_LINE_MARKER", saved)
                self.assertIn("redacted", saved.casefold())

    def test_secret_in_jsonl_key_is_not_persisted(self):
        with tempfile.TemporaryDirectory() as directory:
            path = pathlib.Path(directory, "output.jsonl")
            for escaped in (False, True):
                events = [{'TOKEN="first line': 1}, {"text": 'KEY_MARKER_END"'}]
                data = "".join(json.dumps(event) + "\n" for event in events) + "{broken\n"
                if escaped:
                    data = data.replace("TOKEN=", "TOK\\u0045N=", 1)
                delivery.save_process_output(str(path), data.encode())
                self.assertIn("redacted", path.read_text().casefold())
                self.assertNotIn("KEY_MARKER_END", path.read_text())

    def test_cross_event_bearer_and_unicode_pem_are_not_persisted(self):
        with tempfile.TemporaryDirectory() as directory, \
                unittest.mock.patch.dict(os.environ, {"FIXTURE_API_TOKEN": "SPLIT_ENV_MARKER"}):
            path = pathlib.Path(directory, "output.jsonl")
            variants = [
                ([{"text": "Bearer "}, {"text": "SPLIT_BEARER_MARKER"}], "SPLIT_BEARER_MARKER"),
                ([{"text": "Authorization: Bea", "type": "delta"},
                  {"text": "rer SPLIT_BEARER_MARKER", "type": "delta"}], "SPLIT_BEARER_MARKER"),
                ([{"text": "TO", "type": "delta"}, {"text": "KEN=", "type": "delta"},
                  {"text": "SPLIT_ASSIGNMENT_MARKER", "type": "delta"}], "SPLIT_ASSIGNMENT_MARKER"),
                ([{"text": '{"to', "type": "delta"}, {"text": 'ken":"SAMPLE_VALUE"}', "type": "delta"}],
                 "SAMPLE_VALUE"),
                ([{"text": "SPLIT_ENV", "type": "delta"}, {"text": "_MARKER", "type": "delta"}],
                 "SPLIT_ENV_MARKER"),
                ([{"text": "-----BEGIN PRIVATE KEY-----"}, {"text": "SPLIT_PEM_MARKER"}], "SPLIT_PEM_MARKER"),
                ([{"text": "-----BEGIN PRIVATE "}, {"text": "KEY-----"}, {"text": "SPLIT_PEM_MARKER"}],
                 "SPLIT_PEM_MARKER"),
                ([{"text": "-----BEGIN PRIVATE KEY-----"},
                  {"text": "-----END PRIVATE KEY-----"}, {"text": "Bearer "}, {"text": "SPLIT_BEARER_MARKER"}],
                 "SPLIT_BEARER_MARKER"),
                ([{"-----BEGIN PRIVATE KEY-----": 1}, {"SYNTHETIC_BODY": 2},
                  {"-----END PRIVATE KEY-----": 3}], "SYNTHETIC_BODY"),
                ([{'{"credentials":[["first"],"KEY_TAIL': 1}], "KEY_TAIL"),
            ]
            for events, marker in variants:
                data = "".join(json.dumps(event) + "\n" for event in events)
                if "PEM" in marker:
                    data = data.replace("-----BEGIN", "\\u002d\\u002d\\u002d\\u002d\\u002dBEGIN")
                delivery.save_process_output(str(path), data.encode())
                self.assertIn("redacted", path.read_text().casefold())
                self.assertNotIn(marker, path.read_text())

    def test_cross_event_secret_masks_only_intersecting_values(self):
        with tempfile.TemporaryDirectory() as directory:
            path = pathlib.Path(directory, "output.jsonl")
            variants = [
                (["Bea", "rer DEMO_VALUE\n", "FAIL: balance mismatch"], "FAIL: balance mismatch"),
                (["Bearer A", "DEMO_REMAINDER", "\nFAIL: balance mismatch"], "\nFAIL: balance mismatch"),
            ]
            for values, diagnostic in variants:
                events = [{"type": "delta", "text": value} for value in values]
                delivery.save_process_output(str(path), "".join(json.dumps(event) + "\n" for event in events).encode())
                saved = [json.loads(line) for line in path.read_text().splitlines()]
                self.assertNotIn("DEMO_", path.read_text())
                self.assertEqual(saved[0]["text"], "[REDACTED]")
                self.assertEqual(saved[1]["text"], "[REDACTED]")
                self.assertEqual(saved[2]["text"], diagnostic)
            tool_events = [{"role": "tool", "content": "Bearer "}, {"role": "tool", "content": "FIXTURE_TOOL_TAIL"}]
            delivery.save_process_output(str(path), "".join(json.dumps(event) + "\n" for event in tool_events).encode())
            self.assertNotIn("FIXTURE_TOOL_TAIL", path.read_text())

    def test_cross_event_secret_continues_into_malformed_jsonl(self):
        with tempfile.TemporaryDirectory() as directory:
            path = pathlib.Path(directory, "output.jsonl")
            first = json.dumps({"type": "delta", "text": "Authorization: Bea"})
            malformed = '{"type":"delta","text":"rer DEMO_REMAINDER'
            delivery.save_process_output(str(path), (first + "\n" + malformed + "\n").encode())
            saved = path.read_text()
            self.assertNotIn("DEMO_REMAINDER", saved)
            self.assertEqual(saved.splitlines(), ['{"type": "delta", "text": "[REDACTED]"}', "[REDACTED]"])
            earlier = {"type": "delta", "text": "Bearer ABC\n"}
            partial = {"type": "delta", "text": "Authorization: Bea"}
            malformed = '{"type":"delta","text":"rer FIXTURE_TAIL'
            delivery.save_process_output(str(path), "".join(json.dumps(event) + "\n" for event in [earlier, partial]).encode()
                                         + malformed.encode())
            self.assertNotIn("FIXTURE_TAIL", path.read_text())
            self.assertNotIn("Authorization: Bea", path.read_text())
            following = {"type": "delta", "text": "finished"}
            first = json.dumps({"type": "delta", "text": "Authorization: Bea"})
            delivery.save_process_output(str(path), (first + "\n" + malformed + "\n"
                                         + json.dumps(following) + "\n").encode())
            self.assertNotIn("FIXTURE_TAIL", path.read_text())
            self.assertNotIn("Authorization: Bea", path.read_text())
            self.assertEqual(json.loads(path.read_text().splitlines()[-1])["text"], "[REDACTED]")

    def test_secret_continues_across_malformed_line_to_valid_closure(self):
        with tempfile.TemporaryDirectory() as directory:
            path = pathlib.Path(directory, "output.jsonl")
            first = {"type": "delta", "text": "TOKEN=\"start\n"}
            last = {"type": "delta", "text": "FIXTURE_END\""}
            data = json.dumps(first) + "\nFAIL: private middle\n" + json.dumps(last) + "\n"
            delivery.save_process_output(str(path), data.encode())
            saved = path.read_text()
            self.assertNotIn("private middle", saved)
            self.assertNotIn("FIXTURE_END", saved)

    def test_plain_text_secret_continues_into_valid_json_event(self):
        with tempfile.TemporaryDirectory() as directory:
            path = pathlib.Path(directory, "output.jsonl")
            event = {"type": "delta", "text": "FIXTURE_TAIL\""}
            delivery.save_process_output(str(path), ("TOKEN=\"line1\n" + json.dumps(event) + "\n").encode())
            self.assertNotIn("FIXTURE_TAIL", path.read_text())
            delivery.save_process_output(str(path), ("TOKEN=\"head\n" + '{"text":"middle\n'
                                         + json.dumps({"type": "delta", "text": "SYNTH_TAIL\""}) + "\n").encode())
            self.assertNotIn("SYNTH_TAIL", path.read_text())
            delivery.save_process_output(str(path), ("TOKEN=\"head\n"
                                         + json.dumps({"type": "delta", 'SYNTH_KEY_TAIL"': 1}) + "\n").encode())
            self.assertNotIn("SYNTH_KEY_TAIL", path.read_text())
            delivery.save_process_output(str(path), ("TOKEN=\"head\n" + '{"text":\n'
                                         + json.dumps({"type": "delta", "text": "COLON_TAIL\""}) + "\n").encode())
            self.assertNotIn("COLON_TAIL", path.read_text())
            delivery.save_process_output(str(path), ("TOKEN=\"head\n" + '{"text":\n'
                                         + json.dumps({"type": "delta", 'COLON_KEY_TAIL"': 1}) + "\n").encode())
            self.assertNotIn("COLON_KEY_TAIL", path.read_text())

    def test_all_secret_channels_survive_interleaved_malformed_line(self):
        with tempfile.TemporaryDirectory() as directory:
            path = pathlib.Path(directory, "output.jsonl")
            first = {"type": "delta", "text": "TOKEN=\"start\n", "other": "TOKEN=\"other\n"}
            last = {"type": "delta", "text": "FIRST_END\"", "other": "OTHER_END\""}
            data = json.dumps(first) + "\nmalformed middle\n" + json.dumps(last) + "\n"
            delivery.save_process_output(str(path), data.encode())
            saved = path.read_text()
            self.assertNotIn("FIRST_END", saved)
            self.assertNotIn("OTHER_END", saved)

    def test_diagnostic_text_inside_quoted_secret_is_not_a_boundary(self):
        with tempfile.TemporaryDirectory() as directory:
            path = pathlib.Path(directory, "output.jsonl")
            events = [{"type": "delta", "text": value} for value in
                      ["TOKEN=\"start\n", "FAIL: private continuation\n", "FIXTURE_TAIL\""]]
            delivery.save_process_output(str(path), "".join(json.dumps(event) + "\n" for event in events).encode())
            saved = path.read_text()
            self.assertNotIn("private continuation", saved)
            self.assertNotIn("FIXTURE_TAIL", saved)

    def test_closed_cross_event_secret_does_not_redact_later_malformed_diagnostic(self):
        with tempfile.TemporaryDirectory() as directory:
            path = pathlib.Path(directory, "output.jsonl")
            events = [{"type": "delta", "text": "Bearer "}, {"type": "delta", "text": "FIXTURE_TAIL\n"}]
            delivery.save_process_output(str(path), "".join(json.dumps(event) + "\n" for event in events).encode()
                                         + b"FAIL: case 7\n")
            self.assertNotIn("FIXTURE_TAIL", path.read_text())
            self.assertIn("FAIL: case 7", path.read_text())

    def test_valid_jsonl_and_closed_secret_preserve_parsing_and_diagnostics(self):
        with tempfile.TemporaryDirectory() as directory:
            path = pathlib.Path(directory, "controller.jsonl")
            response = {"action": "needs_authorization", "required_action": "Perform the exact named action."}
            events = [
                {"type": {"name": "progress"}, "text": "checked"},
                {"type": {"name": "progress"}, "text": "checked again"},
                {"text": "Authorization: Bearer EXAMPLE"},
                {"text": '{"token":"example"}'},
                {"usage": {"input_tokens": 40}},
                {"role": "assistant", "content": json.dumps(response)},
                {"type": "session.resume_hint", "session_id": "01KCONTROLLER000000000000001"},
            ]
            delivery.save_process_output(str(path), "".join(json.dumps(event) + "\n" for event in events).encode())
            session, recovered = delivery.parse_kimi(str(path))
            self.assertEqual(session, "01KCONTROLLER000000000000001")
            self.assertEqual(recovered, response)
            previous = {"role": "assistant", "content": json.dumps({"action": "accept", "done": True})}
            latest = {"role": "assistant", "content": json.dumps(response),
                      "diagnostic": "Authorization: Bearer EXAMPLE"}
            delivery.save_process_output(str(path), "".join(json.dumps(event) + "\n" for event in
                                                            [previous, latest, events[-1]]).encode())
            self.assertEqual(delivery.parse_kimi(str(path))[1], response)
            reject = {"action": "reject", "correction": "Remove Bearer DEMO from result.txt and rerun.", "done": False}
            rejecting = {"role": "assistant", "content": json.dumps(reject), 'TOKEN="sample': "x"}
            delivery.save_process_output(str(path), "".join(json.dumps(event) + "\n" for event in
                                                            [previous, rejecting, events[-1]]).encode())
            redacted_reject = dict(reject, correction="Remove [REDACTED] from result.txt and rerun.")
            self.assertEqual(delivery.parse_kimi(str(path))[1], redacted_reject)
            plain_rejecting = {"role": "assistant", "content": json.dumps(reject)}
            delivery.save_process_output(str(path), "".join(json.dumps(event) + "\n" for event in
                                                            [plain_rejecting, events[-1]]).encode())
            self.assertEqual(delivery.parse_kimi(str(path))[1], redacted_reject)
            incomplete_assistant = dict(rejecting, tool_calls=[{"name": "unfinished"}])
            delivery.save_process_output(str(path), "".join(json.dumps(event) + "\n" for event in
                                                            [previous, incomplete_assistant, events[-1]]).encode())
            with self.assertRaisesRegex(delivery.DeliveryError, "no final assistant message"):
                delivery.parse_kimi(str(path))
            split = [{"type": "delta", "text": "Bearer "}, {"type": "delta", "text": "EXAMPLE"}]
            delivery.save_process_output(str(path), "".join(json.dumps(event) + "\n" for event in
                                                            split + [latest, events[-1]]).encode())
            self.assertEqual(delivery.parse_kimi(str(path))[1], response)
            tool = {"role": "tool", "content": "Bearer EXAMPLE"}
            assistant = {"role": "assistant", "content": json.dumps(response)}
            delivery.save_process_output(str(path), "".join(json.dumps(event) + "\n" for event in
                                                            [tool, assistant, events[-1]]).encode())
            self.assertEqual(delivery.parse_kimi(str(path))[1], response)
            key_events = [{"type": "delta", 'TOKEN="first': "x"},
                          {"type": "delta", 'KEY_TAIL"': "x"}, assistant, events[-1]]
            delivery.save_process_output(str(path), "".join(json.dumps(event) + "\n" for event in key_events).encode())
            self.assertNotIn("KEY_TAIL", path.read_text())
            self.assertEqual(delivery.parse_kimi(str(path))[1], response)
            key_to_value = [{"type": "delta", 'TOKEN="head': "x"},
                            {"type": "delta", "text": 'EXAMPLE_TAIL"'}, assistant, events[-1]]
            delivery.save_process_output(str(path), "".join(json.dumps(event) + "\n" for event in key_to_value).encode())
            self.assertNotIn("EXAMPLE_TAIL", path.read_text())
            self.assertEqual(delivery.parse_kimi(str(path))[1], response)
            key_to_content = [{"type": "delta", "role": "assistant", 'TOKEN="head': "x"},
                              {"type": "delta", "role": "assistant", "content": 'CONTENT_TAIL"'}, assistant, events[-1]]
            delivery.save_process_output(str(path), "".join(json.dumps(event) + "\n" for event in key_to_content).encode())
            self.assertNotIn("CONTENT_TAIL", path.read_text())
            self.assertEqual(delivery.parse_kimi(str(path))[1], response)
            with unittest.mock.patch.dict(os.environ, {"FIXTURE_API_TOKEN": "BLUE_CANARY"}):
                split_keys = [{"type": "delta", "BLUE_": 1}, {"type": "delta", "CANARY": 2}, assistant, events[-1]]
                delivery.save_process_output(str(path), "".join(json.dumps(event) + "\n" for event in split_keys).encode())
                self.assertNotIn("BLUE_", path.read_text())
                self.assertNotIn("CANARY", path.read_text())
                self.assertEqual(delivery.parse_kimi(str(path))[1], response)
                nested_keys = [{"type": "delta", "seq": 1, "metadata": {"BLUE_": 1}},
                               {"type": "delta", "seq": 2, "metadata": {"CANARY": 2}}, assistant, events[-1]]
                delivery.save_process_output(str(path), "".join(json.dumps(event) + "\n" for event in nested_keys).encode())
                self.assertNotIn("BLUE_", path.read_text())
                self.assertNotIn("CANARY", path.read_text())
                self.assertEqual(delivery.parse_kimi(str(path))[1], response)
                parent_keys = [{"type": "delta", "seq": 1, "BLUE_": {"detail": 1}},
                               {"type": "delta", "seq": 2, "CANARY": {"detail": 2}}, assistant, events[-1]]
                delivery.save_process_output(str(path), "".join(json.dumps(event) + "\n" for event in parent_keys).encode())
                self.assertNotIn("BLUE_", path.read_text())
                self.assertNotIn("CANARY", path.read_text())
                self.assertEqual(delivery.parse_kimi(str(path))[1], response)
                interleaved_keys = [
                    {"type": "delta", "metadata": {"BLUE_": {"detail": 1}, "time": 1}},
                    {"type": "delta", "metadata": {"CANARY": {"detail": 2}, "time": 2}}, assistant, events[-1]]
                delivery.save_process_output(str(path), "".join(json.dumps(event) + "\n" for event in interleaved_keys).encode())
                self.assertNotIn("BLUE_", path.read_text())
                self.assertNotIn("CANARY", path.read_text())
                self.assertEqual(delivery.parse_kimi(str(path))[1], response)
                repeated_keys = [
                    {"type": "delta", "metadata": {key: {"detail": index}, "time": index}}
                    for index, key in enumerate(("BLUE_", "CANARY", "BLUE_", "CANARY"))]
                delivery.save_process_output(str(path), "".join(json.dumps(event) + "\n" for event in
                                                                repeated_keys + [assistant, events[-1]]).encode())
                self.assertNotIn("BLUE_", path.read_text())
                self.assertNotIn("CANARY", path.read_text())
                self.assertEqual(delivery.parse_kimi(str(path))[1], response)
                overlapping_keys = [
                    {"type": "delta", "metadata": {key: {"detail": index}, "time": index}}
                    for index, key in enumerate(("BLUE_", "BLUE_", "CANARY", "CANARY"))]
                delivery.save_process_output(str(path), "".join(json.dumps(event) + "\n" for event in
                                                                overlapping_keys + [assistant, events[-1]]).encode())
                self.assertNotIn("BLUE_", path.read_text())
                self.assertNotIn("CANARY", path.read_text())
                self.assertEqual(delivery.parse_kimi(str(path))[1], response)
                keyed_tools = [
                    {"role": "tool", "content": "Authorization: Bea", "BLUE_": {"detail": 1}},
                    {"role": "tool", "content": "rer FIXTURE_END", "CANARY": {"detail": 2}}]
                delivery.save_process_output(str(path), "".join(json.dumps(event) + "\n" for event in keyed_tools).encode())
                self.assertNotIn("FIXTURE_END", path.read_text())
                self.assertNotIn("Authorization: Bea", path.read_text())
                self.assertNotIn("BLUE_", path.read_text())
                self.assertNotIn("CANARY", path.read_text())
                separated_keys = [{"type": "delta", "BLUE_": 1}, {"type": "delta", "CANARY": 2}]
                delivery.save_process_output(str(path), json.dumps(separated_keys[0]).encode()
                                             + b"\nordinary diagnostic\n" + json.dumps(separated_keys[1]).encode() + b"\n")
                self.assertNotIn("BLUE_", path.read_text())
                self.assertNotIn("CANARY", path.read_text())
                tools_with_diagnostic = keyed_tools + [{"role": "tool", "content": "FAIL: balance mismatch"}]
                delivery.save_process_output(str(path), "".join(json.dumps(event) + "\n" for event in
                                                                tools_with_diagnostic).encode())
                self.assertIn("FAIL: balance mismatch", path.read_text())
                closed_key_tools = [{"role": "tool", 'TOKEN="head': 1}, {"role": "tool", 'CLOSED"': 2},
                                    {"role": "tool", "content": "FAIL: balance mismatch"}]
                delivery.save_process_output(str(path), "".join(json.dumps(event) + "\n" for event in
                                                                closed_key_tools).encode())
                self.assertIn("FAIL: balance mismatch", path.read_text())
                self.assertNotIn("CLOSED", path.read_text())
            unicode_tool = {"role": "tool", "content": "valid \u2028 unicode"}
            delivery.save_process_output(str(path), "".join(json.dumps(event) + "\n" for event in
                                                            [unicode_tool, assistant, events[-1]]).encode())
            self.assertEqual(delivery.parse_kimi(str(path))[1], response)
            invalid_utf8 = "".join(json.dumps(event) + "\n" for event in [assistant, events[-1]]).encode() + b'{"text":"\xff"}\n'
            delivery.save_process_output(str(path), invalid_utf8)
            with self.assertRaises(delivery.DeliveryError):
                delivery.parse_kimi(str(path))
            malformed = "".join(json.dumps(event) + "\n" for event in [latest, events[-1]]) + "{broken\n"
            delivery.save_process_output(str(path), malformed.encode())
            with self.assertRaisesRegex(delivery.DeliveryError, "malformed stream-json"):
                delivery.parse_kimi(str(path))
            split_invalid = [{"type": "delta", "text": "Authorization: Bea"},
                             {"type": "delta", "text": "rer "}]
            delivery.save_process_output(str(path), "".join(json.dumps(event) + "\n" for event in split_invalid).encode()
                                         + b"DEMO_ONLY\n")
            self.assertNotIn("DEMO_ONLY", path.read_text())
            usage_split = [{"type": "delta", "content": "Authorization: Bea"},
                           {"type": "delta", "content": "rer DEMO_ONLY"}, {"usage": {"input_tokens": 40}}]
            delivery.save_process_output(str(path), "".join(json.dumps(event) + "\n" for event in usage_split).encode()
                                         + b"FAIL: split secret\n")
            self.assertNotIn("DEMO_ONLY", path.read_text())
            self.assertIn("FAIL: split secret", path.read_text())
            delivery.save_process_output(str(path), b'{"token":"EXAMPLE_ONLY"}\nFAIL: check X\n')
            saved = path.read_text()
            self.assertNotIn("EXAMPLE_ONLY", saved)
            self.assertIn("FAIL: check X", saved)
            delivery.save_process_output(str(path), b'{"message":"Bearer DEMO"}\nFAIL: balance mismatch\n')
            self.assertNotIn("DEMO", path.read_text())
            self.assertIn("FAIL: balance mismatch", path.read_text())
            delivery.save_process_output(str(path), b'{"message":"setup"}\n{"message":"Bearer DEMO"}\nFAIL: balance mismatch\n')
            self.assertNotIn("DEMO", path.read_text())
            self.assertIn("FAIL: balance mismatch", path.read_text())
            json_diagnostics = [{"message": "setup"}, {"message": "Bearer DEMO"},
                                {"message": "FAIL: balance mismatch"}]
            delivery.save_process_output(str(path), "".join(json.dumps(event) + "\n" for event in json_diagnostics).encode())
            saved_events = [json.loads(line) for line in path.read_text().splitlines()]
            self.assertEqual(saved_events[0]["message"], "setup")
            self.assertEqual(saved_events[2]["message"], "FAIL: balance mismatch")
            self.assertNotIn("DEMO", path.read_text())

    def test_status_with_malformed_state_is_a_clean_error(self):
        with tempfile.TemporaryDirectory() as directory:
            for content in ("{", "{}", '{"status":"running","phase":"checks","checkpoints":[]}'):
                pathlib.Path(directory, "state.json").write_text(content)
                for extra in ([], ["--json"]):
                    result = subprocess.run([sys.executable, str(LAUNCHER), "status", "--state-dir", directory] + extra,
                                            capture_output=True, text=True, timeout=10)
                    self.assertEqual(result.returncode, 3, result.stdout + result.stderr)
                    self.assertIn("ERROR", result.stderr)
                    self.assertNotIn("Traceback", result.stderr)

    def test_unreadable_reviewer_history_fails_closed(self):
        with tempfile.TemporaryDirectory() as directory:
            review = pathlib.Path(directory, "checkpoints", "0001", "attempt-01", "reviews", "fresh-turn-01")
            review.mkdir(parents=True)
            (review / "started").write_text("started\n")
            os.chmod(review, 0)
            instance = object.__new__(delivery.Delivery)
            instance.state_dir = directory
            instance.state = {}
            try:
                with self.assertRaises(PermissionError):
                    instance.guard_reviewer_interruptions("fresh")
            finally:
                os.chmod(review, 0o700)

    def test_tree_snapshot_detects_root_mode_changes(self):
        with tempfile.TemporaryDirectory() as directory:
            os.chmod(directory, 0o755)
            before = delivery.snapshot_tree(directory)
            os.chmod(directory, 0o700)
            after = delivery.snapshot_tree(directory)
            self.assertEqual(delivery.changed_paths(before, after), ["."])
            self.assertEqual(after["."], {"type": "dir", "mode": 0o700})

    def test_readme_reviewer_authorization_matches_a_valid_output_command(self):
        example = json.loads((PLUGIN / "contract.example.json").read_text())
        reviewer = example["reviewers"][0]
        line = next(line for line in (ROOT / "plugins" / "supervised-delivery" / "README.md").read_text().splitlines()
                    if line.startswith(f"reviewer:{reviewer['id']}:"))
        self.assertNotIn("{output}", line)
        self.assertEqual(line, delivery.role_action("reviewer", reviewer["id"], reviewer))

    def test_example_tests_command_rejects_empty_discovery(self):
        example = json.loads((PLUGIN / "contract.example.json").read_text())
        command = next(check["command"] for check in example["definition_of_done"]["checks"] if check["id"] == "tests")
        with tempfile.TemporaryDirectory() as directory:
            pathlib.Path(directory, "tests").mkdir()
            result = subprocess.run(command, cwd=directory, capture_output=True, timeout=10)
            self.assertNotEqual(result.returncode, 0)
            whitespace = next(check["command"] for check in example["definition_of_done"]["checks"]
                              if check["id"] == "whitespace")
            pathlib.Path(directory, "result.txt").write_text("done \n")
            self.assertNotEqual(subprocess.run(whitespace, cwd=directory).returncode, 0)
            pathlib.Path(directory, "result.txt").write_text("done\n")
            self.assertEqual(subprocess.run(whitespace, cwd=directory).returncode, 0)

    def test_invalid_controller_action_type_is_a_delivery_error(self):
        controller = object.__new__(delivery.Delivery)
        with self.assertRaisesRegex(delivery.DeliveryError, "invalid for phase"):
            controller.validate_controller_response({"action": []}, "plan")

    def test_example_contract_has_json_and_no_secret_placeholder(self):
        example = json.loads((PLUGIN / "contract.example.json").read_text())
        self.assertEqual(example["schema_version"], 2)
        reviewer = example["reviewers"][0]
        self.assertIn(delivery.role_action("reviewer", reviewer["id"], reviewer),
                      example["authorized_external_actions"])
        self.assertIn("-B", example["definition_of_done"]["checks"][1]["command"])
        roles = [example["controller"], example["executor"]] + example["reviewers"]
        self.assertTrue(all(role["access_mode"] == "subscription" for role in roles))
        self.assertTrue(all("provider_spend_limit" not in role for role in roles))
        self.assertNotIn("## What I did not check", (PLUGIN / "SKILL.md").read_text())
        delivery.check_no_secrets(example)


if __name__ == "__main__":
    unittest.main()
