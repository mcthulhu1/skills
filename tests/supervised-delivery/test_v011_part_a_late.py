"""Part A A22 tests: late P1 findings get one batch round before completion, then optional owner decision."""
import json
import os
import pathlib
import subprocess
import sys
import unittest

from test_supervised_delivery import Fixture, delivery
from test_v010_discovery_scope import run_git
from test_v011_part_a_workspace import approve, run_phase1, ws_doc
from test_v010_discovery_scope import WorkspaceFixture


def run_cli(f, args):
    proc = subprocess.run([sys.executable, str(delivery.__file__)] + args + ["--json"],
                          capture_output=True, text=True, env=f.environment() if hasattr(f, "environment")
                          else f.env(), timeout=60)
    return proc, json.loads(proc.stdout) if proc.stdout.strip() else {}


def resolve_late(tc, f, decision):
    st = f.saved()
    pend = st["pending_owner_action"]
    tc.assertEqual(pend["kind"], "late_findings_decision", pend)
    ids = [d["id"] for d in pend["disputes"]]
    res_file = f.directory / f"res-{decision}-{os.urandom(2).hex()}.json"
    res_file.write_text(json.dumps({"resolutions": [
        {"id": i, "decision": decision, "reason": f"owner {decision} reason for {i}"} for i in ids]}),
        encoding="utf-8")
    dry, djson = run_cli(f, ["resolve-findings", "--state-dir", str(f.state), "--file", str(res_file)])
    tc.assertEqual(dry.returncode, 0, dry.stdout + dry.stderr)
    app, ajson = run_cli(f, ["resolve-findings", "--state-dir", str(f.state), "--file", str(res_file),
                             "--confirm-resolution-sha256", djson["resolution_sha256"]])
    tc.assertEqual(app.returncode, 0, app.stdout + app.stderr)
    tc.assertTrue(ajson["applied"])
    return app


class LateFindingsSingleTests(unittest.TestCase):
    def make_f(self):
        f = Fixture()
        self.addCleanup(f.close)
        f.contract["task_size"] = "S"
        f.contract["allowed_writes"] = list(set(f.contract["allowed_writes"]) | {"extra.txt"})
        f.write_contract()
        return f

    def test_single_late_p1_fixed_in_one_extra_round_completes_without_stop(self):
        f = self.make_f()
        seq = json.dumps({"fresh": ["reject", "lock_new_p1", "pass"]})
        res = f.run(FAKE_START_CORRECT="1", FAKE_EXECUTOR_COUNTER_FILE="extra.txt",
                    FAKE_REVIEWER_SEQUENCE_JSON=seq)
        self.assertEqual(res.returncode, 0, res.stdout + res.stderr)
        st = f.saved()
        self.assertEqual(st["status"], "completed")
        self.assertTrue(st.get("late_findings_round_done"))
        self.assertEqual(len(st["checkpoints"][-1]["attempts"]), 3, st["checkpoints"][-1]["attempts"])
        self.assertEqual(st["checkpoints"][-1].get("correction_rounds"), 1)
        self.assertIsNone(st.get("pending_owner_action"))
        summary_doc = json.loads((f.state / "session-summary.json").read_text(encoding="utf-8"))
        self.assertTrue(summary_doc["late_findings"])
        self.assertEqual(summary_doc["late_findings"][0]["late_status"], "fixed")

    def test_single_unresolved_late_p1_stop_then_owner_accept_or_return(self):
        for decision, extra_seq in (("accept", None), ("return", ["pass"])):
            with self.subTest(decision=decision):
                f = self.make_f()
                seq_list = ["reject", "lock_new_p1", "lock_new_p1"] + (extra_seq or [])
                res = f.run(FAKE_START_CORRECT="1", FAKE_EXECUTOR_COUNTER_FILE="extra.txt",
                            FAKE_REVIEWER_SEQUENCE_JSON=json.dumps({"fresh": seq_list}))
                self.assertEqual(res.returncode, 5, res.stdout + res.stderr)
                st = f.saved()
                self.assertEqual(st["status"], "awaiting_owner")
                self.assertIsNone(st.get("completed_at"))
                pend = st["pending_owner_action"]
                self.assertEqual(pend["kind"], "late_findings_decision")
                self.assertFalse((f.state / "owner-commit.sh").exists())
                resolve_late(self, f, decision)
                after = f.saved()
                self.assertIsNone(after.get("pending_owner_action"))
                if decision == "return":
                    self.assertEqual(after["phase"], "executor")
                    self.assertIn("owner return reason", after["pending_correction"])
                r2 = f.run(FAKE_START_CORRECT="1", FAKE_EXECUTOR_COUNTER_FILE="extra.txt",
                           FAKE_REVIEWER_SEQUENCE_JSON=json.dumps({"fresh": seq_list}))
                self.assertEqual(r2.returncode, 0, r2.stdout + r2.stderr)
                self.assertEqual(f.saved()["status"], "completed")
                self.assertEqual(sum(int(v) for v in f.saved()["reviewer_usage"].values())
                                 - sum(int(v) for v in st["reviewer_usage"].values()),
                                 0 if decision == "accept" else 1,
                                 "accept must not run new reviews; return runs one normal review")


class LateFindingsWorkspaceTests(unittest.TestCase):
    def test_workspace_late_p1_stop_before_commit_script_then_accept_completes(self):
        f = WorkspaceFixture()
        try:
            doc = ws_doc([{"repo": "svc-a", "checks": ["check-a"]}, {"repo": "svc-b", "checks": ["check-b"]}])
            run_phase1(self, f, doc)
            for rp in (f.repo_a, f.repo_b):
                run_git(rp, "checkout", "-q", "-b", "feature/example-task")
            approve(f)
            script = {"svc-a": {"turns": [{"write": {"src/a.txt": "A\n", "src/extra.txt": "one\n"}},
                                          {"write": {"src/a.txt": "A\n", "src/extra.txt": "two\n"}},
                                          {"write": {"src/a.txt": "A\n", "src/extra.txt": "three\n"}}]},
                      "svc-b": {"turns": [{"write": {"src/b.txt": "B\n"}}]}}
            seq = json.dumps({"rev-one": ["reject", "lock_new_p1", "lock_new_p1", "pass"],
                              "rev-two": ["pass"]})
            env_extra = {"FAKE_WS_SCRIPT_JSON": json.dumps(script),
                         "FAKE_REVIEWER_SEQUENCE_JSON": seq,
                         "FAKE_REVIEWER_EXACT": "1"}
            # lock_new_p1 targets result.txt which is outside workspace delta -> apply_delta_lock keeps late regardless
            res = f.run(**env_extra)
            self.assertEqual(res.returncode, 5, res.stdout + res.stderr)
            st = f.saved()
            pend = st.get("pending_owner_action") or {}
            if pend.get("kind") != "late_findings_decision":
                self.fail(f"expected late_findings_decision, got {st['status']} {pend} "
                          f"late={st.get('late_findings')}")
            self.assertFalse((f.state / "owner-commit.sh").exists(), "commit script must not exist before owner decision")
            resolve_late(self, f, "accept")
            res2 = f.run(**env_extra)
            self.assertEqual(res2.returncode, 0, res2.stdout + res2.stderr)
            fin = f.saved()
            self.assertEqual(fin["status"], "completed")
            self.assertTrue((f.state / "owner-commit.sh").exists(), "commit script written only after owner accept")
            self.assertTrue(fin.get("test_line_counts"))
            plan_doc = json.loads((f.state / "owner-commit-plan.json").read_text(encoding="utf-8"))
            self.assertIn("test_line_counts", plan_doc)
            self.assertIn("Added product and test lines", (f.state / "report.md").read_text(encoding="utf-8"))
        finally:
            f.close()


if __name__ == "__main__":
    unittest.main()
