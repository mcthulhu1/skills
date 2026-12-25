"""Post-approval session summary, per-executor tokens and cross-run lessons tests."""
import hashlib
import json
import os
import pathlib
import subprocess
import sys
import tempfile
import unittest
import unittest.mock

from test_multimodel import configure_pi, content_check, refresh_actions
from test_supervised_delivery import LAUNCHER, PLUGIN, Fixture, delivery


def make_intent(intent_id, kind, name, total, status="completed", binding=None, metrics=None):
    actual = {"availability": "ok" if total is not None else "unknown",
              "input_tokens": (total - 4) if type(total) is int else None,
              "cached_input_tokens": 2 if type(total) is int else None,
              "uncached_input_tokens": (total - 6) if type(total) is int else None,
              "output_tokens": 4 if type(total) is int else None,
              "total_tokens": total}
    return {"intent_id": intent_id, "kind": kind, "name": name, "status": status, "paid": True,
            "binding": binding or {}, "actual": actual, "estimated": {"estimated_tokens": 5},
            "delegation_metrics": metrics or {"model_calls": 2, "tool_calls": 1}}


class RetrospectiveUnitTest(unittest.TestCase):
    def setUp(self):
        tmp = tempfile.TemporaryDirectory(prefix="sd-retro-unit-")
        self.addCleanup(tmp.cleanup)
        patcher = unittest.mock.patch.dict(os.environ, {
            "XDG_STATE_HOME": tmp.name, "SUPERVISED_DELIVERY_OFFLINE_FAKE": "1"})
        patcher.start()
        self.addCleanup(patcher.stop)

    def test_usage_summary_by_role_and_by_executor(self):
        state = {"intents": [
            make_intent(1, "controller", "", 20),
            make_intent(2, "executor", "", 30, binding={"lane": 0}),
            make_intent(3, "executor", "", 40, binding={"lane": 0}),
            make_intent(4, "executor", "", 50, binding={"lane": 1}),
            make_intent(5, "executor", "", None, binding={"lane": 1}),
            make_intent(6, "reviewer", "fresh", 12),
            make_intent(7, "executor", "", 99, status="started", binding={"lane": 0}),
            {"intent_id": 8, "kind": "check", "name": "local", "status": "completed", "paid": False,
             "actual": {"total_tokens": 999}, "binding": {}},
        ]}
        summary = delivery.usage_summary(state)
        totals = summary["actual_totals"]
        self.assertEqual(totals["total_tokens"], 152)
        self.assertEqual(sum(b["total_tokens"] for b in summary["by_role"].values()), 152)
        self.assertEqual(set(summary["by_role"]), {"controller", "executor", "reviewer:fresh"})
        self.assertEqual(summary["by_role"]["executor"]["total_tokens"], 120)
        self.assertEqual(summary["by_role"]["executor"]["intents"], 4)
        self.assertEqual(summary["by_role"]["reviewer:fresh"]["model_calls"], 2)
        self.assertEqual(summary["by_executor"]["lane-0"]["total_tokens"], 70)
        self.assertEqual(summary["by_executor"]["lane-0"]["intents"], 2)
        self.assertEqual(summary["by_executor"]["lane-1"]["total_tokens"], 50)
        self.assertEqual(summary["by_executor"]["lane-1"]["unknown_actual"], 1)
        self.assertIs(summary["by_executor"]["lane-0"]["lane"], 0)

        single = delivery.usage_summary({"intents": [
            make_intent(1, "executor", "", 44, binding={"checkpoint": 1})]})
        self.assertEqual(single["by_executor"]["executor"]["total_tokens"], 44)
        self.assertIsNone(single["by_executor"]["executor"]["lane"])

    def test_session_summary_unknown_usage_and_attempt_rejection_rate(self):
        state = {
            "run_id": "r1", "status": "completed", "phase": "completed",
            "created_at": "2026-12-23T10:00:00+00:00", "updated_at": "2026-12-23T10:01:30+00:00",
            "intents": [make_intent(1, "executor", "", None)],
            "checkpoints": [{"number": 1, "attempts": [
                {"number": 1, "decision": "rejected", "correction": "Fix units\nin preflight"},
                {"number": 2, "decision": "accepted"},
            ]}],
        }
        summary = delivery.session_summary(state, task="T")
        self.assertEqual(summary["wall_seconds"], 90.0)
        self.assertEqual(summary["tokens"]["total"], 0)
        self.assertEqual(summary["tokens"]["unknown_actual_intents"], 1)
        self.assertEqual(summary["quality"]["attempt_rejection_rate"], 0.5)
        self.assertIsNone(summary["quality"]["first_pass_accept_rate"])
        self.assertIsNone(summary["quality"]["first_review_pass"])
        self.assertNotIn("rework_ratio", summary["quality"])
        self.assertEqual(summary["quality"]["corrections"][0]["correction"], "Fix units in preflight")
        self.assertEqual(summary["task"], "T")

    def test_lessons_bounds_dedup_redaction_and_prompt_cap(self):
        with self.assertRaises(delivery.ContractError):
            delivery.add_lessons(["x" * 601])
        with self.assertRaises(delivery.ContractError):
            delivery.add_lessons([str(i) for i in range(9)])
        with self.assertRaises(delivery.ContractError):
            delivery.add_lessons([])

        added = delivery.add_lessons([
            "Include units in pre-flight rows",
            "  include UNITS in pre-flight   rows  ",
            {"text": "Keep secrets out password = \"supersecretvalue123\"", "tags": ["security"]},
        ])
        self.assertEqual(len(added), 3)
        data = delivery.load_lessons()
        self.assertEqual(len(data["lessons"]), 2)
        stored_text = pathlib.Path(delivery.lessons_path()).read_text()
        self.assertNotIn("supersecretvalue123", stored_text)

        prompt_items = delivery.lessons_for_prompt(limit=10, max_chars=40)
        self.assertLessEqual(sum(len(item["text"]) for item in prompt_items), 40)
        self.assertTrue(all(set(item) == {"id", "text"} for item in prompt_items))

    def test_offline_fake_without_xdg_never_reads_or_writes_user_store(self):
        env = {k: v for k, v in os.environ.items() if k != "XDG_STATE_HOME"}
        env["SUPERVISED_DELIVERY_OFFLINE_FAKE"] = "1"
        with unittest.mock.patch.dict(os.environ, env, clear=True), \
                unittest.mock.patch("sd_engine.history.load_lessons") as mocked_load:
            self.assertEqual(delivery.lessons_for_prompt(), [])
            self.assertFalse(delivery.record_run_history({"run_id": "x"}, "/repo"))
            mocked_load.assert_not_called()


class RetrospectiveE2ETest(unittest.TestCase):
    def setUp(self):
        fake_mode = unittest.mock.patch.dict(os.environ, {"SUPERVISED_DELIVERY_OFFLINE_FAKE": "1"})
        fake_mode.start()
        self.addCleanup(fake_mode.stop)

    def make_fixture(self):
        fixture = Fixture()
        self.addCleanup(fixture.close)
        return fixture

    def in_xdg(self, fixture, fn, *args):
        with unittest.mock.patch.dict(os.environ, {
            "XDG_STATE_HOME": str(fixture.directory / "xdg-state"),
            "SUPERVISED_DELIVERY_OFFLINE_FAKE": "1",
        }):
            return fn(*args)

    def test_completed_run_writes_summary_report_status_and_history_once(self):
        fixture = self.make_fixture()
        result = fixture.run()
        self.assertEqual(result.returncode, 0, result.stdout + result.stderr)
        state = fixture.saved()
        summary_path = fixture.state / "session-summary.json"
        self.assertTrue(summary_path.is_file())
        saved_summary = json.loads(summary_path.read_text())
        self.assertEqual(saved_summary["status"], "completed")
        self.assertEqual(saved_summary["task"], fixture.contract["task"])
        self.assertEqual(saved_summary["tokens"]["total"], sum(
            b["total_tokens"] for b in saved_summary["tokens"]["by_role"].values()))
        self.assertIn("executor", saved_summary["tokens"]["by_executor"])
        self.assertGreaterEqual(saved_summary["quality"]["rejected_attempts"], 1)
        self.assertTrue(saved_summary["quality"]["corrections"])

        report = (fixture.state / "report.md").read_text()
        self.assertIn("## Session summary (tokens by role and executor)", report)
        self.assertIn("`reviewer:fresh`", report)
        self.assertIn("### Corrections and rework notes", report)

        status_json = subprocess.run(
            [sys.executable, str(LAUNCHER), "status", "--state-dir", str(fixture.state), "--json"],
            env=fixture.environment(), capture_output=True, text=True, timeout=60, check=True)
        self.assertEqual(json.loads(status_json.stdout)["session_summary"], saved_summary)
        status_text = subprocess.run(
            [sys.executable, str(LAUNCHER), "status", "--state-dir", str(fixture.state)],
            env=fixture.environment(), capture_output=True, text=True, timeout=60, check=True)
        self.assertIn(f"SESSION_SUMMARY={os.path.realpath(str(summary_path))}", status_text.stdout)

        history_path = fixture.directory / "xdg-state" / "supervised-delivery" / "runs-history.json"
        history = json.loads(history_path.read_text())["runs"]
        self.assertEqual(len(history), 1)
        self.assertEqual(history[0]["run_id"], state["run_id"])
        self.assertEqual(history[0]["rejected_attempts"], saved_summary["quality"]["rejected_attempts"])
        self.assertTrue(str(history_path).startswith(str(fixture.directory)))

        rerun = fixture.run()
        self.assertEqual(rerun.returncode, 0, rerun.stdout + rerun.stderr)
        self.assertEqual(len(json.loads(history_path.read_text())["runs"]), 1)

    def test_parallel_wave_summary_separates_executor_lanes(self):
        fixture = self.make_fixture()
        fixture.contract["max_parallel_executors"] = 2
        fixture.contract["allowed_writes"] = ["lane-a.txt", "lane-b.txt"]
        fixture.contract["definition_of_done"] = {
            "checks": [content_check("content", "lane-a.txt"), content_check("content-b", "lane-b.txt")],
            "artifacts": ["lane-a.txt", "lane-b.txt"],
        }
        configure_pi(fixture, fixture.contract["executor"], "executor", "pi-executor-home", "max")
        refresh_actions(fixture)
        stages = [
            {"checkpoint": "lane-a", "instruction": "Write TARGET_FILE=lane-a.txt now.",
             "writes": ["lane-a.txt"], "checks": ["content"], "artifacts": ["lane-a.txt"]},
            {"checkpoint": "lane-b", "instruction": "Write TARGET_FILE=lane-b.txt now.",
             "writes": ["lane-b.txt"], "checks": ["content-b"], "artifacts": ["lane-b.txt"]},
        ]
        result = fixture.run(FAKE_PARALLEL_STAGES_JSON=json.dumps(stages), FAKE_START_CORRECT="1")
        self.assertEqual(result.returncode, 0, result.stdout + result.stderr)
        summary = json.loads((fixture.state / "session-summary.json").read_text())
        by_executor = summary["tokens"]["by_executor"]
        self.assertIn("lane-0", by_executor)
        self.assertIn("lane-1", by_executor)
        self.assertGreater(by_executor["lane-0"]["total_tokens"], 0)
        self.assertGreater(by_executor["lane-1"]["total_tokens"], 0)
        self.assertEqual(by_executor["lane-0"]["total_tokens"] + by_executor["lane-1"]["total_tokens"],
                         summary["tokens"]["by_role"]["executor"]["total_tokens"])

    def test_lessons_cli_and_auto_injection_into_next_run(self):
        fixture = self.make_fixture()
        lessons_input = fixture.directory / "lessons-input.json"
        lessons_input.write_text(json.dumps([
            {"text": "Always pin timezone units in pre-flight rows", "tags": ["general"]},
            {"text": "Keep every required change inside lane writes", "tags": ["general"]},
        ]))
        cli = subprocess.run(
            [sys.executable, str(LAUNCHER), "lessons", "--json", "--add", str(lessons_input)],
            env=fixture.environment(), capture_output=True, text=True, timeout=60)
        self.assertEqual(cli.returncode, 0, cli.stderr)
        added_ids = sorted(item["id"] for item in json.loads(cli.stdout)["added"])
        self.assertEqual(len(added_ids), 2)

        lessons_file = fixture.directory / "xdg-state" / "supervised-delivery" / "lessons.json"
        before_bytes = lessons_file.read_bytes()

        run = fixture.run(FAKE_START_CORRECT="1")
        self.assertEqual(run.returncode, 0, run.stdout + run.stderr)
        self.assertEqual(lessons_file.read_bytes(), before_bytes)
        first_prompt = (fixture.state / "turns" / "controller-0001" / "prompt.txt").read_text()
        self.assertIn("Always pin timezone units in pre-flight rows", first_prompt)
        self.assertIn("Keep every required change inside lane writes", first_prompt)
        state = fixture.saved()
        self.assertEqual(sorted(state["lessons_injected"]), added_ids)
        summary = json.loads((fixture.state / "session-summary.json").read_text())
        self.assertEqual(sorted(summary["lessons_injected"]), added_ids)
        report = (fixture.state / "report.md").read_text()
        self.assertIn("Prior-run lessons injected:", report)

    def test_corrupt_lessons_store_never_blocks_delivery(self):
        fixture = self.make_fixture()
        xdg_root = fixture.directory / "xdg-state" / "supervised-delivery"
        xdg_root.mkdir(parents=True, exist_ok=True)
        (xdg_root / "lessons.json").write_text('{"version": 99, "broken": true}')
        self.assertEqual(self.in_xdg(fixture, delivery.lessons_for_prompt), [])
        run = fixture.run(FAKE_START_CORRECT="1")
        self.assertEqual(run.returncode, 0, run.stdout + run.stderr)
        self.assertEqual(fixture.saved().get("lessons_injected", []), [])

    def test_known_lesson_id_is_deterministic(self):
        text = "Pin spec anchors before naming files"
        expected_id = hashlib.sha256(text.encode("utf-8")).hexdigest()[:12]
        fixture = self.make_fixture()
        added = self.in_xdg(fixture, delivery.add_lessons, [text])
        self.assertEqual(added[0]["id"], expected_id)
        self.assertIn("context.lessons", (PLUGIN / "templates" / "controller.md").read_text())
        skill = (PLUGIN / "SKILL.md").read_text()
        self.assertIn("references/recovery.md", skill)
        self.assertIn("Post-approval session summary", skill)

    def test_all_role_templates_pin_english_interrole_text(self):
        names = ("controller.md", "controller-resume.md", "controller-acceptance.md",
                 "executor.md", "reviewer.md", "reviewer-one-shot.md")
        for name in names:
            text = (PLUGIN / "templates" / name).read_text()
            self.assertIn("Language: all inter-role free text", text, name)
            self.assertIn("is in English; only verbatim spec quotes", text, name)


if __name__ == "__main__":
    unittest.main()
