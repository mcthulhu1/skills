"""Slice 5 tests: SPEC_GAP stop, answer-spec-gap command and repeat-question handling."""
import json
import subprocess
import sys
import unittest

from test_supervised_delivery import delivery, Fixture
from test_v010_discovery_scope import run_git
from sd_engine import spec_gaps as sd_spec_gaps
from v011_common import WsV011Case, matrix_row


class SpecGapParserTests(unittest.TestCase):
    def test_valid_and_malformed_markers_are_separated(self):
        text = "\n".join([
            'SPEC_GAP: [{"question": "Q one?", "spec_ref": "S1", "options": ["a", "b"], "blocked_rows": ["M3"]}]',
            'SPEC_GAP: not-json',
            'SPEC_GAP: {"question": "dict is not array"}',
            'SPEC_GAP: [{"question": "   "}]',
            'SPEC_GAP: []',
            'prefix SPEC_GAP: [{"question": "not at line start"}]',
        ])
        report = sd_spec_gaps.parse_spec_gap_markers(text)
        self.assertEqual(report["gaps"], [
            {"question": "Q one?", "spec_ref": "S1", "options": ["a", "b"], "blocked_rows": ["M3"]}])
        self.assertEqual(len(report["malformed"]), 4)


class SpecGapSingleRepoTests(unittest.TestCase):
    def run_cli(self, f, args, extra_env=None):
        env = f.environment(**(extra_env or {}))
        proc = subprocess.run([sys.executable, str(delivery.__file__)] + args + ["--json"],
                              capture_output=True, text=True, env=env, timeout=60)
        try:
            payload = json.loads(proc.stdout) if proc.stdout.strip() else {}
        except ValueError:
            payload = {"raw_stdout": proc.stdout}
        return proc, payload

    def test_spec_gap_stop_answer_resume_and_repeat_question(self):
        f = Fixture()
        self.addCleanup(f.close)
        f.contract["task_size"] = "S"
        f.contract["allowed_writes"].append("extra.txt")
        f.write_contract()
        marker = 'SPEC_GAP: [{"question": "Q gap?", "spec_ref": "S1", "options": ["a", "b"]}]\nSPEC_GAP: garbage-json'
        run1 = f.run(FAKE_EXECUTOR_FINAL_TEXT="stage finished\n" + marker)
        self.assertEqual(run1.returncode, 5, run1.stdout + run1.stderr)
        st = f.saved()
        pend = st["pending_owner_action"] or {}
        self.assertEqual(pend.get("kind"), "spec_gap")
        self.assertEqual(st["status"], "awaiting_owner")
        self.assertEqual(pend["gaps"][0]["question"], "Q gap?")
        self.assertEqual(len(st["checkpoints"][0].get("attempts", [])), 0)
        self.assertEqual(len(f.calls("executor")), 1)
        self.assertEqual(len(f.calls("reviewer")), 0)
        self.assertTrue(st["malformed_spec_gap_markers"])
        self.assertTrue(delivery.session_summary(st)["malformed_spec_gaps"])
        self.assertTrue(pend["malformed_spec_gaps"])

        answers_path = f.directory / "spec-gap-answers.json"
        answers_path.write_text(json.dumps({"answers": [{"question": "q   GAP?", "answer": "Use option b"}]}))
        dry, dry_json = self.run_cli(f, ["answer-spec-gap", "--state-dir", str(f.state),
                                         "--file", str(answers_path)])
        self.assertEqual(dry.returncode, 0, dry.stdout + dry.stderr)
        self.assertTrue(dry_json["dry_run"])
        digest = dry_json["answer_sha256"]

        bad, _ = self.run_cli(f, ["answer-spec-gap", "--state-dir", str(f.state), "--file", str(answers_path),
                                  "--confirm-answer-sha256", "0" * 64])
        self.assertEqual(bad.returncode, 2, bad.stdout + bad.stderr)

        applied, app_json = self.run_cli(f, ["answer-spec-gap", "--state-dir", str(f.state), "--file",
                                            str(answers_path), "--confirm-answer-sha256", digest])
        self.assertEqual(applied.returncode, 0, applied.stdout + applied.stderr)
        self.assertTrue(app_json["applied"])
        st2 = f.saved()
        self.assertEqual(st2["phase"], "executor")
        self.assertIsNone(st2["pending_owner_action"])
        self.assertTrue(any(a["question"] == "Q gap?" and a["answer"] == "Use option b"
                            for a in st2["assumptions"]))
        self.assertEqual(st2["spec_gap_answers"][0]["answer"], "Use option b")

        seq = json.dumps({"fresh": ["reject", "pass"]})
        run2 = f.run(FAKE_EXECUTOR_FINAL_TEXT="stage finished\n" + marker,
                     FAKE_REVIEWER_SEQUENCE_JSON=seq, FAKE_START_CORRECT="1",
                     FAKE_EXECUTOR_COUNTER_FILE="extra.txt")
        self.assertEqual(run2.returncode, 0, run2.stdout + run2.stderr)
        st3 = f.saved()
        self.assertEqual(st3["status"], "completed")
        self.assertEqual(st3["pending_owner_action"] if isinstance(st3["pending_owner_action"], str) else
                         (st3["pending_owner_action"] or {}).get("kind"), None)
        exec_calls = f.calls("executor")
        self.assertEqual(len(exec_calls), 3)
        self.assertIn("resume", exec_calls[1]["argv"])
        prompts = sorted(f.state.glob("checkpoints/*/*/executor-turn-*/prompt.txt"))
        self.assertIn("Use option b", prompts[1].read_text(encoding="utf-8"))
        corr_text = prompts[2].read_text(encoding="utf-8")
        self.assertIn("SPEC_GAP already answered", corr_text)
        self.assertIn("Use option b", corr_text)
        rejected_attempts = [a for a in st3["checkpoints"][0]["attempts"] if a.get("decision") == "rejected"]
        self.assertEqual(len(rejected_attempts), 1)
        self.assertIn("Use option b", rejected_attempts[0]["correction"])


class SpecGapWorkspaceTests(WsV011Case):
    def run_gap_cli(self, args):
        proc = subprocess.run([sys.executable, str(delivery.__file__)] + args + ["--json"],
                              capture_output=True, text=True, env=self.f.env(), timeout=60)
        try:
            payload = json.loads(proc.stdout) if proc.stdout.strip() else {}
        except ValueError:
            payload = {"raw_stdout": proc.stdout}
        return proc, payload

    def test_ws_spec_gap_stops_before_review_updates_matrix_and_resumes_session(self):
        f = self.f
        row = matrix_row("M-a", "svc-a")
        doc = self.discovery_doc([{"repo": "svc-a", "checks": ["check-a"]}],
                                 extra_not_required=["svc-b"], matrix_rows=[row])
        self.approve_from_suggested(doc)
        run_git(f.repo_a, "checkout", "-q", "-b", "feature/example-task")

        full_id = (self.f.saved().get("contract_matrix") or [row])[0]["id"]
        gap_item = {"question": "WS gap question?", "spec_ref": "spec-1",
                    "options": ["x", "y"], "blocked_rows": ["M-a"]}
        script = json.dumps({"svc-a": {"turns": [{"write": {"src/a.txt": "A\n"}}]}})
        run1 = f.run(FAKE_WS_SCRIPT_JSON=script,
                     FAKE_EXECUTOR_FINAL_EXTRA_LINES="SPEC_GAP: " + json.dumps([gap_item]) + "\nSPEC_GAP: [broken")
        self.assertEqual(run1.returncode, 5, run1.stdout + run1.stderr)
        st = f.saved()
        pend = st["pending_owner_action"] or {}
        self.assertEqual(pend.get("kind"), "spec_gap")
        self.assertEqual(pend["gaps"][0]["question"], "WS gap question?")
        self.assertEqual(st["checkpoints"][-1].get("attempts", []), [])
        self.assertEqual(len(f.calls("reviewer")), 0)
        exec_count_before = len(f.calls("executor"))
        self.assertGreaterEqual(exec_count_before, 1)
        self.assertTrue(st["malformed_spec_gap_markers"])

        answers_path = f.directory / "ws-gap-answers.json"
        answers_path.write_text(json.dumps({"answers": [
            {"question": "WS gap question?", "answer": "Choose y for WS", "blocked_rows": ["M-a"]}]}))
        dry_proc, dry_json = self.run_gap_cli(
            ["answer-spec-gap", "--state-dir", str(f.state), "--file", str(answers_path), "--dry-run"])
        self.assertEqual(dry_proc.returncode, 0, dry_proc.stdout + dry_proc.stderr)
        app_proc, app_json = self.run_gap_cli(
            ["answer-spec-gap", "--state-dir", str(f.state), "--file", str(answers_path),
             "--confirm-answer-sha256", dry_json["answer_sha256"]])
        self.assertEqual(app_proc.returncode, 0, app_proc.stdout + app_proc.stderr)
        self.assertTrue(app_json["applied"])

        st2 = f.saved()
        updated_row = next(r for r in st2["contract_matrix"] if r["id"] == full_id)
        self.assertIn("Choose y for WS", updated_row.get("owner_decision", ""))
        disk_matrix = json.loads((f.state / "contract-matrix.json").read_text(encoding="utf-8"))
        self.assertIn("Choose y for WS",
                      next(r for r in disk_matrix if r["id"] == full_id).get("owner_decision", ""))

        run2 = f.run(FAKE_WS_SCRIPT_JSON=script)
        self.assertEqual(run2.returncode, 0, run2.stdout + run2.stderr)
        self.assertEqual(f.saved()["status"], "completed")
        exec_calls = f.calls("executor")
        self.assertGreater(len(exec_calls), exec_count_before)
        self.assertTrue(any("resume" in c["argv"] for c in exec_calls[exec_count_before:]))


if __name__ == "__main__":
    unittest.main()
