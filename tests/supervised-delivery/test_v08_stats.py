"""Offline tests for v0.8 per-reviewer finding statistics (CM-10..CM-13)."""
import copy
import json
import os
import subprocess
import sys
import unittest
import unittest.mock

from test_supervised_delivery import LAUNCHER, Fixture, delivery
from test_multimodel import refresh_actions


def finding(fid, severity, kind=None):
    item = {"id": fid, "severity": severity, "spec_ref": "M1", "file": "result.txt:1",
            "scenario": "input", "expected": "expected", "actual": "actual", "minimal_fix": "fix"}
    if kind is not None:
        item["kind"] = kind
    return item


class ReviewerStatsUnitTest(unittest.TestCase):
    def setUp(self):
        self.contract = {
            "task_size": "L",
            "reviewers": [
                {"id": "r-kimi", "model": "k3.2-flash", "provider": "openai", "effort": "max",
                 "cli": "kimi", "command": ["kimi"]},
                {"id": "r-muse", "model": "muse-ember-1.1", "provider": "opencode-go", "effort": "max",
                 "cli": "pi", "command": ["pi-muse"]},
                {"id": "r-unused", "model": "unused-model", "provider": "p", "effort": "max",
                 "cli": "pi", "command": ["pi"]},
            ],
        }
        self.state = {
            "run_id": "run-1", "status": "completed", "phase": "completed",
            "created_at": "2026-12-24T00:00:00+00:00", "completed_at": "2026-12-24T00:01:00+00:00",
            "updated_at": "2026-12-24T00:01:00+00:00",
            "reviewer_usage": {"r-kimi": 0, "r-muse": 0, "r-unused": 0},
            "reviewer_specs": delivery.reviewer_identity_specs(self.contract["reviewers"]),
            "intents": [{
                "intent_id": 1, "kind": "reviewer", "name": "r-kimi", "status": "completed", "paid": True,
                "estimated": {"estimated_tokens": 10},
                "actual": {"input_tokens": 100, "output_tokens": 20, "total_tokens": 120,
                           "cached_input_tokens": 0, "uncached_input_tokens": 100},
            }],
            "checkpoints": [],
        }

    def add_attempt(self, checkpoint_no, number, decision, reviews, include_summary=True):
        while len(self.state["checkpoints"]) < checkpoint_no:
            self.state["checkpoints"].append({"number": len(self.state["checkpoints"]) + 1, "attempts": []})
        attempt = {"number": number, "decision": decision, "evidence": "checkpoints/e.json",
                   "evidence_sha256": "a" * 64}
        if include_summary:
            attempt["review_summary"] = delivery.attempt_review_summary({"reviews": reviews})
        self.state["checkpoints"][checkpoint_no - 1]["attempts"].append(attempt)

    def test_cm10_cm11_verdicts_severities_new_vs_prior_open_and_pure_state(self):
        self.add_attempt(1, 1, "rejected", [
            {"id": "r-kimi", "verdict": {"verdict": "reject",
                                         "findings": [finding("f1", "P0"), finding("f2", "P1")],
                                         "notes": ["n1", "n2"]}, "verdict_error": None},
            {"id": "r-muse", "verdict": {"verdict": "reject",
                                         "findings": [finding("m1", "P1")], "notes": []}, "verdict_error": None},
        ])
        self.add_attempt(1, 2, "accepted", [
            {"id": "r-kimi", "verdict": {"verdict": "pass", "findings": [], "notes": ["n3"]}, "verdict_error": None},
            {"id": "r-muse", "verdict": {"verdict": "reject",
                                         "findings": [finding("m1", "P1", "prior_open"),
                                                      finding("m2", "P1", "fix_regression")],
                                         "notes": []}, "verdict_error": None},
        ])
        self.add_attempt(2, 1, "rejected", [
            {"id": "r-kimi", "verdict": None, "verdict_error": "invalid schema"},
            {"id": "r-muse", "verdict": {"verdict": "needs_evidence", "findings": [], "notes": []},
             "verdict_error": None},
        ])
        self.add_attempt(2, 2, "rejected", [
            {"id": "r-kimi", "verdict": {"verdict": "reject",
                                         "findings": [finding("legacy", "P0")] * 5, "notes": []},
             "verdict_error": None},
        ], include_summary=False)

        with unittest.mock.patch.object(delivery, "load_json",
                                        side_effect=AssertionError("session_summary must not read files")):
            summary = delivery.session_summary(self.state, task="T", contract=self.contract)
        self.assertEqual(summary["task_size"], "L")
        reviewers = summary["reviewers"]
        self.assertEqual(set(reviewers), {"r-kimi", "r-muse", "r-unused"})

        kimi = reviewers["r-kimi"]
        self.assertEqual(kimi["model"], "k3.2-flash")
        self.assertEqual(kimi["verdicts"], {"pass": 1, "reject": 1, "needs_evidence": 0, "invalid": 1})
        self.assertEqual(kimi["findings_by_severity"], {"P0": 1, "P1": 1})
        self.assertEqual(kimi["new_findings_by_severity"], {"P0": 1, "P1": 1})
        self.assertEqual(kimi["findings_total"], 2)
        self.assertEqual(kimi["new_findings_total"], 2)
        self.assertEqual(kimi["prior_open_repeats"], 0)
        self.assertEqual(kimi["notes_total"], 3)
        self.assertEqual(kimi["total_tokens"], 120)

        muse = reviewers["r-muse"]
        self.assertEqual(muse["command"], ["pi-muse"])
        self.assertEqual(muse["verdicts"], {"pass": 0, "reject": 2, "needs_evidence": 1, "invalid": 0})
        self.assertEqual(muse["findings_total"], 3)
        self.assertEqual(muse["findings_by_severity"], {"P0": 0, "P1": 3})
        self.assertEqual(muse["new_findings_total"], 2)
        self.assertEqual(muse["new_findings_by_severity"], {"P0": 0, "P1": 2})
        self.assertEqual(muse["prior_open_repeats"], 1)
        self.assertEqual(muse["findings_total"], muse["new_findings_total"] + muse["prior_open_repeats"])
        self.assertIsNone(muse["total_tokens"])

        unused = reviewers["r-unused"]
        self.assertEqual(unused["verdicts"], {"pass": 0, "reject": 0, "needs_evidence": 0, "invalid": 0})
        self.assertEqual(unused["findings_total"], 0)

    def test_cm13_no_specs_and_reviewless_attempts_are_zeroed(self):
        fixture_state = {"reviewer_usage": {"solo": 0}, "checkpoints": [{"number": 1, "attempts": [
            {"number": 1, "decision": "rejected", "evidence": "x.json", "evidence_sha256": "b" * 64}]}]}
        summary = delivery.session_summary(fixture_state, task="T")
        self.assertEqual(summary["task_size"], "M")
        self.assertEqual(summary["reviewers"]["solo"]["verdicts"]["pass"], 0)
        self.assertEqual(summary["reviewers"]["solo"]["findings_total"], 0)

        self.add_attempt(1, 1, "rejected", [])
        summary = delivery.session_summary(self.state, task="T", contract=self.contract)
        self.assertEqual(summary["reviewers"]["r-kimi"]["findings_total"], 0)
        self.assertEqual(summary["reviewers"]["r-kimi"]["verdicts"]["reject"], 0)

    def test_decision_paths_persist_review_summary_on_attempts(self):
        doc = {"reviews": [
            {"id": "r-kimi", "verdict": {"verdict": "reject",
                                         "findings": [finding("f1", "P0", "prior_open")], "notes": []}},
        ]}
        summary = delivery.attempt_review_summary(doc)
        self.assertEqual(summary, [{"id": "r-kimi", "verdict": "reject",
                                    "findings": [{"severity": "P0", "prior_open": True}], "notes": 0}])


class ReviewerStatsE2ETest(unittest.TestCase):
    def setUp(self):
        fake_mode = unittest.mock.patch.dict(os.environ, {"SUPERVISED_DELIVERY_OFFLINE_FAKE": "1"})
        fake_mode.start()
        self.addCleanup(fake_mode.stop)

    def test_cm12_completed_two_reviewer_run_summary_report_status_history(self):
        fixture = Fixture()
        self.addCleanup(fixture.close)
        second = copy.deepcopy(fixture.contract["reviewers"][0])
        second["id"] = "second"
        second["home"] = str(fixture.directory / "reviewer-codex-home-2")
        fixture.contract["reviewers"].append(second)
        refresh_actions(fixture)
        fixture.add_fake_architect()
        fixture.contract["task_size"] = "L"
        fixture.contract["allowed_writes"].append("extra.txt")
        plan = {"action": "execute", "checkpoint": "m1", "instruction": "Write result.txt done.",
                "final": True, "checks": ["content"], "artifacts": ["result.txt"],
                "matrix_rows": ["M1"],
                "contract_matrix": [{"id": "M1", "spec_ref": "S1", "field_case": "f",
                                     "input_units_null": "u", "formula_guard": "g",
                                     "expected": "done", "test_spec": "t"}]}
        result = fixture.run(FAKE_REVIEWER_SEQUENCE_JSON=json.dumps(
            {"fresh": ["reject", "pass"], "second": ["reject", "pass"]}),
            FAKE_EXECUTOR_COUNTER_FILE="extra.txt", FAKE_PLAN_DECISION_JSON=json.dumps(plan))
        self.assertEqual(result.returncode, 0, result.stdout + result.stderr)

        summary = json.loads((fixture.state / "session-summary.json").read_text())
        self.assertEqual(summary["task_size"], "L")
        self.assertEqual(set(summary["reviewers"]), {"fresh", "second"})
        for rid in ("fresh", "second"):
            entry = summary["reviewers"][rid]
            self.assertGreaterEqual(entry["verdicts"]["reject"], 1)
            self.assertGreaterEqual(entry["verdicts"]["pass"], 1)
            self.assertGreaterEqual(entry["findings_by_severity"]["P1"], 1)
            self.assertGreater(entry["total_tokens"], 0)
            self.assertEqual(entry["findings_total"],
                             entry["new_findings_total"] + entry["prior_open_repeats"])

        saved_state = fixture.saved()
        rejected_attempts = [a for cp in saved_state["checkpoints"] for a in cp["attempts"]
                             if a["decision"] == "rejected"]
        self.assertTrue(rejected_attempts)
        self.assertTrue(all("review_summary" in a for a in rejected_attempts))

        report = (fixture.state / "report.md").read_text()
        self.assertIn("## Session summary (tokens by role and executor)", report)
        self.assertIn("### Reviewer findings", report)
        self.assertIn("`fresh`", report)
        self.assertIn("`second`", report)
        self.assertIn("P0 found", report)

        state_path = fixture.state / "state.json"
        report_path = fixture.state / "report.md"
        summary_path = fixture.state / "session-summary.json"
        before = {p: (p.read_bytes(), p.stat().st_mtime_ns) for p in (state_path, report_path, summary_path)}

        env = fixture.environment()
        status_json = subprocess.run(
            [sys.executable, str(LAUNCHER), "status", "--state-dir", str(fixture.state), "--json"],
            env=env, capture_output=True, text=True, timeout=60, check=True)
        self.assertEqual(json.loads(status_json.stdout)["session_summary"], summary)
        status_text = subprocess.run(
            [sys.executable, str(LAUNCHER), "status", "--state-dir", str(fixture.state)],
            env=env, capture_output=True, text=True, timeout=60, check=True)
        self.assertIn("REVIEWER_STATS=fresh", status_text.stdout)
        self.assertIn("REVIEWER_STATS=second", status_text.stdout)
        after = {p: (p.read_bytes(), p.stat().st_mtime_ns) for p in (state_path, report_path, summary_path)}
        self.assertEqual(before, after)

        history_path = fixture.directory / "xdg-state" / "supervised-delivery" / "runs-history.json"
        runs = json.loads(history_path.read_text())["runs"]
        self.assertEqual(len(runs), 1)
        self.assertEqual(runs[0]["task_size"], "L")
        self.assertEqual(runs[0]["reviewers"], summary["reviewers"])


if __name__ == "__main__":
    unittest.main()
