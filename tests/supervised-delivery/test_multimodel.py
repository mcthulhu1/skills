"""Multi-CLI (kimi/codex/pi), parallel-wave and budget-limit tests for v0.6.

Offline only: every role command stays the fake CLI
``[sys.executable, str(FAKE), role]`` and only the ``cli``/model fields change.
"""
import copy
import json
import os
import pathlib
import sys
import tempfile
import unittest
import unittest.mock
import uuid

from test_supervised_delivery import FAKE, PLUGIN, Fixture, delivery


def refresh_actions(fixture):
    fixture.contract["authorized_external_actions"] = [
        delivery.role_action("controller", "", fixture.contract["controller"]),
        delivery.role_action("executor", "", fixture.contract["executor"]),
    ] + [delivery.role_action("reviewer", r["id"], r) for r in fixture.contract["reviewers"]]


def pop_service_fields(spec):
    for key in ("service_type", "service_vendor", "service_endpoint", "model_alias"):
        spec.pop(key, None)


def configure_pi(fixture, spec, role, home_name, effort):
    pop_service_fields(spec)
    spec["command"] = [sys.executable, str(FAKE), role]
    spec.update({"cli": "pi", "model": "muse-ember-1.1", "provider": "opencode-go",
                 "effort": effort, "home": str(fixture.directory / home_name)})


def configure_kimi_reviewer(fixture):
    spec = fixture.contract["reviewers"][0]
    for key in ("service_type", "service_vendor", "service_endpoint"):
        spec.pop(key, None)
    spec["command"] = [sys.executable, str(FAKE), "reviewer"]
    spec.update({"cli": "kimi", "model": "k3.2-flash", "model_alias": "kimi-code/k3.2-flash",
                 "provider": "openai", "effort": "max",
                 "home": str(fixture.directory / "kimi-reviewer-home")})
    return spec


def configure_kimi_executor(fixture):
    spec = fixture.contract["executor"]
    for key in ("service_type", "service_vendor", "service_endpoint"):
        spec.pop(key, None)
    spec["command"] = [sys.executable, str(FAKE), "executor"]
    spec.update({"cli": "kimi", "model": "k3.2-flash", "model_alias": "kimi-code/k3.2-flash",
                 "provider": "openai", "effort": "max",
                 "home": str(fixture.directory / "kimi-executor-home")})
    return spec


def content_check(check_id, filename):
    return {"id": check_id,
            "command": [sys.executable, "-c",
                        "import pathlib,sys; sys.exit(pathlib.Path(%r).read_text() != 'done\\n')" % filename],
            "timeout_seconds": 10, "external_call": False, "max_calls": 20}


def load_evidence(fixture):
    state = fixture.saved()
    return state, json.loads((fixture.state / state["current_evidence"]).read_text())


def assert_verified_identities(testcase, fixture):
    state, evidence = load_evidence(fixture)
    testcase.assertEqual(evidence["rollout_identity"]["status"], "verified")
    testcase.assertEqual(evidence["reviews"][0]["reviewer_identity"]["status"], "verified")
    controller_process = json.loads(sorted(fixture.state.glob("turns/controller-*/process.json"))[-1].read_text())
    testcase.assertEqual(controller_process["controller_identity"]["status"], "verified")
    return state, evidence, controller_process


class MultiModelFixtureTest(unittest.TestCase):
    def setUp(self):
        fake_mode = unittest.mock.patch.dict(os.environ, {"SUPERVISED_DELIVERY_OFFLINE_FAKE": "1"})
        fake_mode.start()
        self.addCleanup(fake_mode.stop)

    def make_fixture(self):
        fixture = Fixture()
        fixture.contract["task_size"] = "S"
        self.addCleanup(fixture.close)
        return fixture

    # --- example contract and role validation -----------------------------

    def test_example_contract_defaults_and_authorizations(self):
        example = json.loads((PLUGIN / "contract.example.json").read_text())
        controller, executor, reviewer = example["controller"], example["executor"], example["reviewers"][0]
        self.assertEqual((controller["cli"], controller["command"]), ("kimi", ["kimi"]))
        self.assertEqual((controller["model"], controller["model_alias"], controller["provider"], controller["effort"]),
                         ("synthetic-chief-model", "kimi-code/synthetic-chief-model", "openai", "high"))
        self.assertEqual((executor["cli"], executor["command"]), ("pi", ["pi"]))
        self.assertEqual((executor["model"], executor["provider"], executor["effort"]),
                         ("synthetic-exec-model", "synthetic-provider", "high"))
        self.assertEqual((reviewer["cli"], reviewer["model"], reviewer["effort"]), ("kimi", "synthetic-review-kimi", "max"))
        self.assertEqual(example["max_parallel_executors"], 2)
        self.assertEqual(example["executor_check_policy"], "executor_must_test")
        self.assertEqual(example["verdict_format"], 2)
        self.assertEqual(example["review_policy"], "final_only")
        self.assertNotIn("max_total_tokens", example["budgets"])
        tdir = PLUGIN / "templates"
        ctrl_t, exec_t, rev_t = ((tdir / n).read_text() for n in ("controller.md", "executor.md", "reviewer.md"))
        self.assertIn("null/missing/empty", ctrl_t)
        self.assertIn("expected test", ctrl_t)
        self.assertIn("50–150", ctrl_t)
        self.assertIn("Author Pre-Flight before first edit", exec_t)
        self.assertIn("Mapping and slice audit", rev_t)
        for kind, name, spec in (("controller", "", controller), ("executor", "", executor),
                                 ("reviewer", reviewer["id"], reviewer)):
            self.assertIn(delivery.role_action(kind, name, spec), example["authorized_external_actions"])
        # validate_role on deep copies (validation normalizes specs in place).
        for spec, label, is_reviewer in ((controller, "controller", False), (executor, "executor", False),
                                         (reviewer, f"reviewer {reviewer['id']}", True)):
            delivery.validate_role(copy.deepcopy(spec), label, reviewer=is_reviewer)

    def base_role_spec(self, **overrides):
        spec = {"command": [sys.executable, str(FAKE), "executor"], "model": "some-model",
                "provider": "some-provider", "effort": "max",
                "home": str(pathlib.Path(tempfile.gettempdir()) / "sd-multimodel-home"),
                "estimated_tokens": 10, "external_call": True}
        spec.update(overrides)
        return spec

    def test_validate_role_pi_muse_executor_and_reviewer_accepted(self):
        with unittest.mock.patch("sd_engine.runtime.offline_fake_enabled", return_value=False):
            executor = self.base_role_spec(command=["pi-muse"], cli="pi", model="muse-ember-1.1",
                                           provider="opencode-go", effort="max")
            delivery.validate_role(executor, "executor")
            self.assertEqual(executor["cli"], "pi")
            reviewer = self.base_role_spec(command=["pi-muse"], cli="pi", model="muse-ember-1.1",
                                           provider="opencode-go", effort="max", review_mode="interactive",
                                           requirements="review it")
            delivery.validate_role(reviewer, "reviewer fresh", reviewer=True)
            self.assertEqual(reviewer["cli"], "pi")

    def test_validate_role_invalid_effort_per_adapter_rejected(self):
        cases = [
            ("kimi executor medium", self.base_role_spec(command=["kimi"], cli="kimi", effort="medium"), "executor", False),
            ("pi executor ultra", self.base_role_spec(command=["pi-muse"], cli="pi", effort="ultra"), "executor", False),
            ("codex executor minimal", self.base_role_spec(command=["codex", "exec"], cli="codex", effort="minimal"), "executor", False),
        ]
        with unittest.mock.patch("sd_engine.runtime.offline_fake_enabled", return_value=False):
            for name, spec, label, is_reviewer in cases:
                with self.subTest(name=name):
                    with self.assertRaisesRegex(delivery.ContractError, "effort must be"):
                        delivery.validate_role(spec, label, reviewer=is_reviewer)

    def test_validate_role_rejects_pi_service_fields_and_kimi_one_shot(self):
        pi_spec = self.base_role_spec(command=["pi-muse"], cli="pi", model="muse-ember-1.1",
                                      provider="opencode-go", effort="max", service_type="kimi",
                                      service_vendor="moonshot",
                                      service_endpoint="https://api.kimi.ai/coding/v1",
                                      model_alias="kimi-code/k3.2-flash")
        kimi_reviewer = self.base_role_spec(command=["kimi"], cli="kimi", model="k3.2-flash",
                                            provider="openai", effort="max", review_mode="one_shot",
                                            requirements="review it")
        with unittest.mock.patch("sd_engine.runtime.offline_fake_enabled", return_value=False):
            with self.assertRaises(delivery.ContractError):
                delivery.validate_role(pi_spec, "executor")
            with self.assertRaisesRegex(delivery.ContractError, "one_shot"):
                delivery.validate_role(kimi_reviewer, "reviewer fresh", reviewer=True)

    def test_validate_command_nonoffline_shapes(self):
        valid = [(["pi-muse"], "executor", "pi"), (["pi"], "executor", "pi"),
                 (["codex", "exec"], "executor", "codex"), (["kimi"], "reviewer", "kimi")]
        invalid = [(["pi-muse", "--model", "x"], "executor", "pi"),
                   (["pi", "--no-mcp"], "executor", "pi"),
                   (["claude"], "executor", None)]
        with unittest.mock.patch("sd_engine.runtime.offline_fake_enabled", return_value=False):
            for command, label, cli in valid:
                with self.subTest(command=command):
                    delivery.validate_command(command, label, cli=cli)
            for command, label, cli in invalid:
                with self.subTest(command=command):
                    with self.assertRaises(delivery.ContractError):
                        delivery.validate_command(command, label, cli=cli)

    def test_shared_pi_home_allowed_and_shared_non_pi_home_rejected(self):
        fixture = self.make_fixture()
        configure_pi(fixture, fixture.contract["executor"], "executor", "shared-pi-home", "max")
        configure_pi(fixture, fixture.contract["reviewers"][0], "reviewer", "shared-pi-home", "max")
        fixture.contract["reviewers"][0]["review_mode"] = "interactive"
        fixture.contract["controller"]["cli"] = "kimi"
        refresh_actions(fixture)
        validated = delivery.validate_contract(copy.deepcopy(fixture.contract))
        self.assertEqual(validated["executor"]["home"], validated["reviewers"][0]["home"])

        other = self.make_fixture()
        shared = str(other.directory / "shared-codex-home")
        other.contract["controller"]["cli"] = "kimi"
        other.contract["executor"].update({"cli": "codex", "home": shared})
        other.contract["reviewers"][0].update({"cli": "codex", "home": shared})
        refresh_actions(other)
        with self.assertRaisesRegex(delivery.ContractError, "CLI homes must be distinct"):
            delivery.validate_contract(copy.deepcopy(other.contract))

    # --- pure parsers and identity helpers --------------------------------

    def test_parse_pi_bytes_sums_usage_and_extracts_last_text(self):
        sid = str(uuid.uuid4())
        def assistant(texts, usage):
            return {"type": "message_end", "message": {
                "role": "assistant", "provider": "opencode-go", "model": "muse-ember-1.1",
                "thinkingLevel": "max", "stopReason": "stop", "usage": usage,
                "content": [{"type": "text", "text": t} for t in texts]}}
        lines = [
            {"type": "session", "version": 3, "id": sid, "cwd": "/tmp/workspace",
             "timestamp": "2026-12-23T00:00:00.000Z"},
            {"type": "agent_start"},
            assistant(["first"], {"input": 7, "output": 2, "cacheRead": 1, "cacheWrite": 0,
                                  "totalTokens": 10, "cost": {"total": 0.01}}),
            assistant(["hel", "lo"], {"input": 2, "output": 1, "cacheRead": 0, "cacheWrite": 2,
                                     "totalTokens": 5, "cost": {"total": 0.02}}),
            {"type": "agent_end", "messages": []},
            {"type": "agent_settled", "aborted": False},
        ]
        data = "".join(json.dumps(line) + "\n" for line in lines).encode()
        session_id, final_text, usage, meta = delivery.parse_pi_bytes(data)
        self.assertEqual(session_id, sid)
        self.assertEqual(final_text, "hello")
        self.assertEqual(usage["total_tokens"], 15)
        self.assertEqual(usage["output_tokens"], 3)
        self.assertEqual(usage["input_tokens"], 12)
        self.assertEqual(usage["cached_input_tokens"], 3)
        self.assertIsNotNone(usage["cost_usd"])
        self.assertAlmostEqual(float(usage["cost_usd"]), 0.03, places=6)
        self.assertIs(meta["completed"], True)
        self.assertIs(meta["is_error"], False)

    def test_verify_pi_session_match_and_mismatches(self):
        with tempfile.TemporaryDirectory() as directory:
            root = pathlib.Path(directory)
            workspace, session_dir = root / "workspace", root / "sessions"
            workspace.mkdir()
            session_dir.mkdir()
            sid = str(uuid.uuid4())
            header = {"type": "session", "version": 3, "id": sid, "cwd": str(workspace)}
            entries = [
                header,
                {"type": "model_change", "provider": "opencode-go", "modelId": "muse-ember-1.1"},
                {"type": "thinking_level_change", "thinkingLevel": "max"},
                {"type": "message", "message": {"role": "assistant", "provider": "opencode-go",
                                                "model": "muse-ember-1.1", "thinkingLevel": "max"}},
            ]
            (session_dir / f"session_{sid}.jsonl").write_text(
                "".join(json.dumps(e) + "\n" for e in entries))
            spec = {"command": ["pi-muse"], "model": "muse-ember-1.1",
                    "provider": "opencode-go", "effort": "max"}
            with unittest.mock.patch("sd_engine.runtime.WALL_DEADLINE", None):
                identity = delivery.verify_pi_session(sid, spec, str(session_dir), str(workspace))
                self.assertEqual(identity["status"], "verified")
                self.assertEqual((identity["session_id"], identity["thread_id"]), (sid, sid))
                for name, bad_spec, bad_cwd, bad_sid in (
                        ("wrong model", {**spec, "model": "other-model"}, str(workspace), sid),
                        ("wrong thinking", {**spec, "effort": "low"}, str(workspace), sid),
                        ("wrong provider", {**spec, "provider": "other-provider"}, str(workspace), sid),
                        ("wrong cwd", spec, str(root), sid),
                        ("missing file", spec, str(workspace), str(uuid.uuid4()))):
                    with self.subTest(name=name):
                        with self.assertRaises(delivery.DeliveryError):
                            delivery.verify_pi_session(bad_sid, bad_spec, str(session_dir), bad_cwd)

    def test_parse_kimi_stream_returns_plain_text_for_executor(self):
        sid = "01KFAKEEXECUTORSESSION0099"
        data = "".join(json.dumps(line) + "\n" for line in (
            {"role": "assistant", "content": "stage finished"},
            {"type": "session.resume_hint", "session_id": sid})).encode()
        session_id, text = delivery.parse_kimi_stream(data, expect_json=False)
        self.assertEqual(session_id, sid)
        self.assertEqual(text, "stage finished")

    def test_ensure_kimi_thinking_effort_updates_and_inserts(self):
        with tempfile.TemporaryDirectory() as directory:
            home = pathlib.Path(directory)
            (home / "config.toml").write_text('[thinking]\neffort = "high"\n\n[other]\nvalue = 1\n')
            with unittest.mock.patch("sd_engine.runtime.offline_fake_enabled", return_value=False):
                delivery.ensure_kimi_thinking_effort(str(home), "max")
            text = (home / "config.toml").read_text()
            self.assertIn('effort = "max"', text)
            self.assertNotIn('effort = "high"', text)
            self.assertIn("[other]", text)

            (home / "config.toml").write_text('[models]\nvalue = 2\n')
            with unittest.mock.patch("sd_engine.runtime.offline_fake_enabled", return_value=False):
                delivery.ensure_kimi_thinking_effort(str(home), "high")
            text = (home / "config.toml").read_text()
            self.assertIn("[thinking]", text)
            self.assertIn('effort = "high"', text)
            self.assertIn('[models]\nvalue = 2\n', text)

    # --- end-to-end offline runs ------------------------------------------

    def test_e2e_kimi_controller_pi_executor_kimi_reviewer(self):
        fixture = self.make_fixture()
        fixture.contract["controller"]["cli"] = "kimi"
        configure_pi(fixture, fixture.contract["executor"], "executor", "pi-executor-home", "max")
        configure_kimi_reviewer(fixture)
        refresh_actions(fixture)
        result = fixture.run(FAKE_START_CORRECT="1")
        self.assertEqual(result.returncode, 0, result.stdout + result.stderr)
        self.assertEqual((fixture.repository / "result.txt").read_text(), "done\n")
        state, _evidence, _process = assert_verified_identities(self, fixture)
        reviewer_sid = state["reviewer_thread_ids"][-1]
        self.assertNotEqual(reviewer_sid, state["controller_session_id"])
        self.assertNotEqual(reviewer_sid, state["executor_session_id"])

    def test_e2e_pi_controller_pi_executor_pi_interactive_reviewer(self):
        fixture = self.make_fixture()
        configure_pi(fixture, fixture.contract["controller"], "controller", "pi-controller-home", "high")
        configure_pi(fixture, fixture.contract["executor"], "executor", "pi-executor-home", "max")
        configure_pi(fixture, fixture.contract["reviewers"][0], "reviewer", "pi-reviewer-home", "max")
        fixture.contract["reviewers"][0]["review_mode"] = "interactive"
        refresh_actions(fixture)
        result = fixture.run(FAKE_START_CORRECT="1")
        self.assertEqual(result.returncode, 0, result.stdout + result.stderr)
        self.assertEqual((fixture.repository / "result.txt").read_text(), "done\n")
        state, _evidence, _process = assert_verified_identities(self, fixture)
        self.assertNotEqual(state["reviewer_thread_ids"][-1], state["controller_session_id"])
        controller_argv = fixture.calls("controller")[0]["argv"]
        self.assertIn("--mode", controller_argv)
        self.assertIn("--session-id", controller_argv)
        reviewer_argv = fixture.calls("reviewer")[0]["argv"]
        self.assertIn("--tools", reviewer_argv)
        self.assertNotIn("--no-tools", reviewer_argv)

    def test_e2e_pi_reviewer_one_shot(self):
        fixture = self.make_fixture()
        configure_pi(fixture, fixture.contract["controller"], "controller", "pi-controller-home", "high")
        configure_pi(fixture, fixture.contract["executor"], "executor", "pi-executor-home", "max")
        configure_pi(fixture, fixture.contract["reviewers"][0], "reviewer", "pi-reviewer-home", "max")
        fixture.contract["reviewers"][0]["review_mode"] = "one_shot"
        refresh_actions(fixture)
        result = fixture.run(FAKE_START_CORRECT="1")
        self.assertEqual(result.returncode, 0, result.stdout + result.stderr)
        self.assertEqual((fixture.repository / "result.txt").read_text(), "done\n")
        assert_verified_identities(self, fixture)
        reviewer_argv = fixture.calls("reviewer")[0]["argv"]
        self.assertIn("--no-tools", reviewer_argv)

    def test_e2e_pi_controller_kimi_executor_kimi_reviewer(self):
        fixture = self.make_fixture()
        configure_pi(fixture, fixture.contract["controller"], "controller", "pi-controller-home", "high")
        configure_kimi_executor(fixture)
        configure_kimi_reviewer(fixture)
        refresh_actions(fixture)
        result = fixture.run(FAKE_START_CORRECT="1")
        self.assertEqual(result.returncode, 0, result.stdout + result.stderr)
        self.assertEqual((fixture.repository / "result.txt").read_text(), "done\n")
        state, _evidence, _process = assert_verified_identities(self, fixture)
        reviewer_sid = state["reviewer_thread_ids"][-1]
        self.assertNotEqual(reviewer_sid, state["controller_session_id"])
        if state.get("executor_session_id"):
            self.assertNotEqual(reviewer_sid, state["executor_session_id"])

    def test_e2e_parallel_two_lane_wave_overlaps_and_reviews_once(self):
        fixture = self.make_fixture()
        fixture.contract["max_parallel_executors"] = 2
        fixture.contract["allowed_writes"] = ["lane-a.txt", "lane-b.txt"]
        fixture.contract["definition_of_done"] = {
            "checks": [content_check("content", "lane-a.txt"), content_check("content-b", "lane-b.txt")],
            "artifacts": ["lane-a.txt", "lane-b.txt"],
        }
        configure_pi(fixture, fixture.contract["controller"], "controller", "pi-controller-home", "high")
        configure_pi(fixture, fixture.contract["executor"], "executor", "pi-executor-home", "max")
        configure_pi(fixture, fixture.contract["reviewers"][0], "reviewer", "pi-reviewer-home", "max")
        fixture.contract["reviewers"][0]["review_mode"] = "interactive"
        refresh_actions(fixture)
        stages = [
            {"checkpoint": "lane-a", "instruction": "Write TARGET_FILE=lane-a.txt now.",
             "writes": ["lane-a.txt"], "checks": ["content"], "artifacts": ["lane-a.txt"]},
            {"checkpoint": "lane-b", "instruction": "Write TARGET_FILE=lane-b.txt now.",
             "writes": ["lane-b.txt"], "checks": ["content-b"], "artifacts": ["lane-b.txt"]},
        ]
        result = fixture.run(FAKE_PARALLEL_STAGES_JSON=json.dumps(stages),
                             FAKE_LANE_SLEEP="0.4", FAKE_START_CORRECT="1")
        self.assertEqual(result.returncode, 0, result.stdout + result.stderr)
        self.assertEqual((fixture.repository / "lane-a.txt").read_text(), "done\n")
        self.assertEqual((fixture.repository / "lane-b.txt").read_text(), "done\n")
        self.assertEqual(len(fixture.calls("reviewer")), 1)

        executor_calls = fixture.calls("executor")
        self.assertEqual(len(executor_calls), 2)
        session_ids = []
        intervals = []
        for call in executor_calls:
            argv = call["argv"]
            sid = argv[argv.index("--session-id") + 1]
            session_ids.append(sid)
            start = json.loads((fixture.logs / f"lane-start-{sid}.json").read_text())["t"]
            end = json.loads((fixture.logs / f"lane-end-{sid}.json").read_text())["t"]
            intervals.append((start, end))
        self.assertEqual(len(set(session_ids)), 2)
        self.assertLess(max(start for start, _end in intervals),
                        min(end for _start, end in intervals))

    def test_parallel_overlapping_writes_rejected_and_single_lane_cap(self):
        instance = object.__new__(delivery.Delivery)
        instance.contract = {
            "definition_of_done": {"checks": [{"id": "content"}, {"id": "content-b"}],
                                   "artifacts": ["lane-a.txt", "lane-b.txt"]},
            "allowed_writes": ["lane-a.txt", "lane-b.txt"],
            "max_parallel_executors": 2,
        }
        instance.baseline = {}
        instance.state = {}
        overlapping = {"action": "execute", "final": False, "stages": [
            {"checkpoint": "a", "instruction": "do a", "writes": ["lane-a.txt"],
             "checks": ["content"], "artifacts": ["lane-a.txt"]},
            {"checkpoint": "b", "instruction": "do b", "writes": ["lane-a.txt"],
             "checks": ["content-b"], "artifacts": ["lane-a.txt"]},
        ]}
        with self.assertRaisesRegex(delivery.DeliveryError, "overlap"):
            instance.validate_controller_response(copy.deepcopy(overlapping), "plan")

        instance.contract["max_parallel_executors"] = 1
        instance.state = {}
        disjoint = {"action": "execute", "final": False, "stages": [
            {"checkpoint": "a", "instruction": "do a", "writes": ["lane-a.txt"],
             "checks": ["content"], "artifacts": ["lane-a.txt"]},
            {"checkpoint": "b", "instruction": "do b", "writes": ["lane-b.txt"],
             "checks": ["content-b"], "artifacts": ["lane-b.txt"]},
        ]}
        with self.assertRaises(delivery.DeliveryError):
            instance.validate_controller_response(disjoint, "plan")

    def test_subscription_unknown_usage_without_token_caps_completes(self):
        fixture = self.make_fixture()
        for key in ("max_total_tokens", "max_input_tokens", "max_output_tokens", "max_cost_usd"):
            fixture.contract["budgets"].pop(key, None)
        result = fixture.run(FAKE_START_CORRECT="1", FAKE_EXECUTOR_MODE="missing-usage")
        self.assertEqual(result.returncode, 0, result.stdout + result.stderr)
        self.assertEqual((fixture.repository / "result.txt").read_text(), "done\n")
        executor = next(item for item in fixture.saved()["intents"] if item["kind"] == "executor")
        self.assertEqual(executor["actual"]["availability"], "unknown")
        executor_argv = fixture.calls("executor")[0]["argv"]
        self.assertIn('cli_auth_credentials_store="auto"', executor_argv)
        self.assertIn("--ignore-user-config", executor_argv)

    def test_required_changes_rendered_into_executor_prompt(self):
        fixture = self.make_fixture()
        fixture.contract["definition_of_done"]["checks"][0]["command"] = [
            sys.executable, "-c", "import pathlib,sys; sys.exit(pathlib.Path('result.txt').read_text() != 'beta\\n')"]
        result = fixture.run(FAKE_REQUIRED_CHANGES="1", FAKE_START_CORRECT="1")
        self.assertEqual(result.returncode, 0, result.stdout + result.stderr)
        prompts = sorted(p for p in fixture.state.glob("checkpoints/**/prompt.txt")
                         if p.parent.name.startswith("executor-turn"))
        self.assertTrue(prompts)
        prompt_text = prompts[0].read_text()
        self.assertIn("REQUIRED CHANGES", prompt_text)
        self.assertIn("beta", prompt_text)


if __name__ == "__main__":
    unittest.main()
