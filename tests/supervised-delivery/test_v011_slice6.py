"""Slice 6 tests: delta, delta lock, finding dispute, unchanged tree and correction cap."""
import copy
import hashlib
import json
import os
import pathlib
import subprocess
import sys
import unittest

from test_supervised_delivery import delivery, Fixture
from sd_engine import delta_lock as sd_delta_lock
from sd_engine import disputes as sd_disputes


class DeltaAndLockUnitTests(unittest.TestCase):
    def test_compute_repair_delta_covers_all_changed_kinds_and_ranges(self):
        prev = {
            "changed_files": [
                {"path": "src/keep.txt", "content": "same\n", "content_status": "included"},
                {"path": "src/change.txt", "content": "a\nb\nc\n", "content_status": "included"},
                {"path": "src/omit.txt", "content": None, "content_status": "omitted_for_bundle_limit"},
                {"path": "src/del.txt", "content": "gone\n", "content_status": "included"},
            ],
            "required_artifacts": [],
        }
        cur = {
            "changed_files": [
                {"path": "src/keep.txt", "content": "same\n", "content_status": "included"},
                {"path": "src/change.txt", "content": "a\nB\nc\n", "content_status": "included"},
                {"path": "src/omit.txt", "content": "new\n", "content_status": "included"},
                {"path": "src/del.txt", "content": None, "content_status": "not_present"},
                {"path": "src/add.txt", "content": "new line\n", "content_status": "included"},
            ],
            "required_artifacts": [],
        }
        out = sd_delta_lock.compute_repair_delta(prev, cur)
        self.assertNotIn("src/keep.txt", out["delta"])
        self.assertIn("src/change.txt", out["delta"])
        self.assertIn({"start": 2, "end": 2}, out["delta_files"]["src/change.txt"])
        self.assertEqual(out["delta"]["src/omit.txt"]["status"], "full")
        self.assertEqual(out["delta"]["src/del.txt"]["status"], "deleted")
        self.assertIn("src/add.txt", out["delta"])

    def test_apply_delta_lock_rules(self):
        norm_base = {"checkpoint": 1, "attempt": 2, "evidence_sha256": "a" * 64, "summary": "s",
                     "verdict": "reject", "notes": [], "missing_evidence": [],
                     "observations": [{"reference": "check:content", "detail": "ok"}]}
        f_prior = {"id": "r1:a1:f1", "kind": "prior_open", "severity": "P1", "spec_ref": "M1",
                   "file": "x:1", "scenario": "s", "expected": "e", "actual": "a", "minimal_fix": "m"}
        f_reg = {"id": "new-reg", "kind": "fix_regression", "caused_by": "src/a.py:3", "severity": "P0",
                 "spec_ref": "M1", "file": "b:1", "scenario": "s", "expected": "e", "actual": "a", "minimal_fix": "m"}
        repair = {"full_review_required": False, "open_findings": [{"id": "r1:a1:f1"}],
                  "delta_files": {"src/a.py": [{"start": 2, "end": 4}]}}
        ok_verdict = dict(norm_base, findings=[f_prior, f_reg])
        out, late = sd_delta_lock.apply_delta_lock(ok_verdict, repair, ["check:content"])
        self.assertEqual(out["verdict"], "reject")
        self.assertEqual(late, [])

        with self.assertRaises(sd_delta_lock.DeltaLockError):
            sd_delta_lock.apply_delta_lock(dict(norm_base, findings=[dict(f_prior, id="nope")]), repair, [])
        with self.assertRaises(sd_delta_lock.DeltaLockError):
            sd_delta_lock.apply_delta_lock(
                dict(norm_base, findings=[dict(f_reg, caused_by="other.py:1")]), repair, [])
        with self.assertRaises(sd_delta_lock.DeltaLockError):
            sd_delta_lock.apply_delta_lock(
                dict(norm_base, findings=[dict(f_reg, caused_by="src/a.py:99")]), repair, [])

        only_new_p1 = dict(f_prior, id="fresh-p1", kind=None)
        only_new_p1.pop("kind")
        out2, late2 = sd_delta_lock.apply_delta_lock(dict(norm_base, findings=[only_new_p1]), repair, ["check:content"])
        self.assertEqual(out2["verdict"], "pass")
        self.assertEqual(out2["findings"], [])
        self.assertEqual(late2[0]["id"], "fresh-p1")

    def test_empty_delta_with_changed_tree_is_engine_error(self):
        fixture = Fixture()
        self.addCleanup(fixture.close)
        state_dir = fixture.state
        os.makedirs(state_dir, exist_ok=True)
        prev_doc = {
            "tree_sha256": "prev-tree", "reviews": [{"id": "r1", "verdict": {
                "verdict": "reject", "summary": "no", "findings": ["bad"]}}],
            "review_bundle": {"path": "bundle-prev.json", "version": 2},
        }
        prev_path = state_dir / "prev.json"
        prev_path.write_text(json.dumps(prev_doc))
        instance = object.__new__(delivery.Delivery)
        instance.state_dir = str(state_dir)
        instance.state = {"review_bundle_payloads": {
            "bundle-prev.json": {"version": 2, "required_artifacts": [], "changed_files": [],
                                 "review_requirements": []},
            "bundle-cur.json": {"version": 2, "required_artifacts": [], "changed_files": [],
                                "review_requirements": []}}}
        instance.contract = {}
        checkpoint = {"number": 1, "attempts": [{
            "number": 1, "evidence": "prev.json",
            "evidence_sha256": delivery.sha256_file(str(prev_path)), "correction": "fix"}]}
        with self.assertRaises(delivery.DeliveryError) as ctx:
            instance.repair_review_context(checkpoint, {
                "tree_sha256": "cur-tree", "review_bundle": {"path": "bundle-cur.json", "version": 2}})
        self.assertIn("empty repair delta", str(ctx.exception))


class SingleConvergenceE2ETests(unittest.TestCase):
    def make_fixture(self):
        f = Fixture()
        self.addCleanup(f.close)
        f.contract["task_size"] = "S"
        f.contract["allowed_writes"] = list(set(f.contract["allowed_writes"]) | {"extra.txt", "second.txt"})
        f.write_contract()
        return f

    def run_cli(self, f, args):
        proc = subprocess.run([sys.executable, str(delivery.__file__)] + args + ["--json"],
                              capture_output=True, text=True, env=f.environment(), timeout=60)
        payload = json.loads(proc.stdout) if proc.stdout.strip() else {}
        return proc, payload

    def test_delta_lock_late_findings_visible_in_evidence_status_report_and_summary(self):
        f = self.make_fixture()
        seq = json.dumps({"fresh": ["reject", "lock_new_p1", "pass"]})
        res = f.run(FAKE_START_CORRECT="1", FAKE_EXECUTOR_COUNTER_FILE="extra.txt",
                    FAKE_REVIEWER_SEQUENCE_JSON=seq)
        self.assertEqual(res.returncode, 0, res.stdout + res.stderr)
        st = f.saved()
        self.assertEqual(st["status"], "completed")
        self.assertTrue(st.get("late_findings_round_done"))
        ev2_files = sorted(f.state.glob("checkpoints/0001/attempt-02/evidence-*.json"))
        ev = json.loads(ev2_files[-1].read_text(encoding="utf-8"))
        review = ev["reviews"][0]
        self.assertEqual(review["verdict"]["verdict"], "pass")
        self.assertEqual(review["raw_verdict"]["verdict"], "reject")
        self.assertEqual(review["late_findings"][0]["id"], "new-late-1")
        self.assertIn("extra.txt", ev["repair_review"]["delta_files"])
        self.assertEqual(st["late_findings"][0]["id"], "new-late-1")
        self.assertEqual(st["late_findings"][0]["late_status"], "fixed")
        report = (f.state / "report.md").read_text(encoding="utf-8")
        self.assertIn("## Late findings", report)
        self.assertIn("new-late-1", report)
        summary_doc = json.loads((f.state / "session-summary.json").read_text(encoding="utf-8"))
        self.assertEqual(summary_doc["late_findings"][0]["id"], "new-late-1")
        status_proc = subprocess.run([sys.executable, str(delivery.__file__), "status",
                                      "--state-dir", str(f.state)],
                                     capture_output=True, text=True, env=f.environment(), timeout=30)
        self.assertIn("LATE_FINDINGS=1", status_proc.stdout)

    def test_prior_open_unknown_id_uses_protocol_retry(self):
        f = self.make_fixture()
        seq = json.dumps({"fresh": ["reject", "lock_bad_prior", "pass"]})
        res = f.run(FAKE_START_CORRECT="1", FAKE_EXECUTOR_COUNTER_FILE="extra.txt",
                    FAKE_REVIEWER_SEQUENCE_JSON=seq)
        self.assertEqual(res.returncode, 0, res.stdout + res.stderr)
        self.assertEqual(len(f.calls("reviewer")), 3)
        self.assertEqual(f.saved()["status"], "completed")

    def test_dispute_uphold_returns_to_executor_and_cannot_redispute(self):
        f = self.make_fixture()
        dispute = 'FINDING_DISPUTE: [{"id": "f1", "reason": "spec permits current value", "spec_ref": "M1", "evidence": [{"path": "result.txt", "line": 1}]}]'
        seq = json.dumps({"fresh": ["reject", "pass"]})
        run1 = f.run(FAKE_START_CORRECT="1", FAKE_EXECUTOR_COUNTER_FILE="extra.txt",
                     FAKE_REVIEWER_SEQUENCE_JSON=seq, FAKE_EXECUTOR_FINAL_TEXT="reply\n" + dispute)
        self.assertEqual(run1.returncode, 5, run1.stdout + run1.stderr)
        st = f.saved()
        self.assertEqual((st["pending_owner_action"] or {}).get("kind"), "finding_dispute")
        pend = st["pending_owner_action"]
        self.assertEqual(pend["disputes"][0]["id"], "fresh:a1:f1")
        self.assertEqual(pend["disputes"][0]["finding"]["id"], "fresh:a1:f1")
        self.assertEqual(pend["disputes"][0]["finding"].get("origin_id"), "f1")
        self.assertTrue(pend["disputes"][0]["dispute"]["reason"])
        self.assertEqual(len(f.calls("reviewer")), 1)
        self.assertEqual(len(st["checkpoints"][0]["attempts"]), 1)

        res_file = f.directory / "resolutions.json"
        res_file.write_text(json.dumps({"resolutions": [
            {"id": "f1", "decision": "uphold", "reason": "Owner confirms spec rule X"}]}))
        dry_proc, dry_json = self.run_cli(f, ["resolve-findings", "--state-dir", str(f.state),
                                              "--file", str(res_file), "--dry-run"])
        self.assertEqual(dry_proc.returncode, 0, dry_proc.stdout + dry_proc.stderr)
        app_proc, app_json = self.run_cli(f, ["resolve-findings", "--state-dir", str(f.state), "--file",
                                             str(res_file), "--confirm-resolution-sha256",
                                             dry_json["resolution_sha256"]])
        self.assertEqual(app_proc.returncode, 0, app_proc.stdout + app_proc.stderr)
        self.assertTrue(app_json["applied"])

        run2 = f.run(FAKE_START_CORRECT="1", FAKE_EXECUTOR_COUNTER_FILE="extra.txt",
                     FAKE_REVIEWER_SEQUENCE_JSON=seq, FAKE_EXECUTOR_FINAL_TEXT="still disagree\n" + dispute)
        self.assertEqual(run2.returncode, 0, run2.stdout + run2.stderr)
        st2 = f.saved()
        self.assertEqual(st2["status"], "completed")
        self.assertIn("fresh:a1:f1", st2["upheld_disputed_ids"])
        self.assertEqual(len(f.calls("executor")), 3)
        exec_calls = f.calls("executor")
        self.assertIn("resume", exec_calls[2]["argv"])
        prompts = sorted(f.state.glob("checkpoints/*/*/executor-turn-*/prompt.txt"))
        self.assertIn("Owner confirms spec rule X", prompts[-1].read_text(encoding="utf-8"))

    def test_dispute_dismiss_skips_executor_and_reaches_reviewers(self):
        f = self.make_fixture()
        dispute = 'FINDING_DISPUTE: [{"id": "f1", "reason": "spec permits current value", "spec_ref": "M1", "evidence": [{"path": "result.txt", "line": 1}]}]'
        seq = json.dumps({"fresh": ["reject", "pass"]})
        run1 = f.run(FAKE_START_CORRECT="1", FAKE_EXECUTOR_COUNTER_FILE="extra.txt",
                     FAKE_REVIEWER_SEQUENCE_JSON=seq, FAKE_EXECUTOR_FINAL_TEXT=dispute)
        self.assertEqual(run1.returncode, 5, run1.stdout + run1.stderr)
        res_file = f.directory / "resolutions-dismiss.json"
        res_file.write_text(json.dumps({"resolutions": [
            {"id": "f1", "decision": "dismiss", "reason": "Accepted deviation by owner"}]}))
        dry_proc, dry_json = self.run_cli(f, ["resolve-findings", "--state-dir", str(f.state),
                                              "--file", str(res_file)])
        self.assertEqual(dry_proc.returncode, 0, dry_proc.stdout + dry_proc.stderr)
        app_proc, _ = self.run_cli(f, ["resolve-findings", "--state-dir", str(f.state), "--file",
                                      str(res_file), "--confirm-resolution-sha256",
                                      dry_json["resolution_sha256"]])
        self.assertEqual(app_proc.returncode, 0, app_proc.stdout + app_proc.stderr)
        exec_before = len(f.calls("executor"))
        run2 = f.run(FAKE_START_CORRECT="1", FAKE_EXECUTOR_COUNTER_FILE="extra.txt",
                     FAKE_REVIEWER_SEQUENCE_JSON=seq)
        self.assertEqual(run2.returncode, 0, run2.stdout + run2.stderr)
        self.assertEqual(len(f.calls("executor")), exec_before)
        self.assertEqual(len(f.calls("reviewer")), 2)
        st2 = f.saved()
        self.assertIn("fresh:a1:f1", [d["id"] for d in st2["dismissed_findings"]])
        self.assertIn("f1", [d.get("origin_id") for d in st2["dismissed_findings"]])
        rev_prompts = sorted(f.state.glob("checkpoints/*/*/reviews/*/prompt.txt"))
        last_rev_prompt = max(rev_prompts, key=lambda p: p.stat().st_mtime).read_text(encoding="utf-8")
        self.assertIn("OWNER DISMISSED FINDINGS", last_rev_prompt)
        self.assertIn("Accepted deviation by owner", last_rev_prompt)

    def test_dispute_unknown_id_and_missing_evidence_rejected_and_unchanged_tree_stops(self):
        ok, err, _ = sd_disputes.verify_dispute_evidence(
            [{"path": "no-such-file.txt", "line": 1}], str(Fixture().directory)) if False else (False, None, [])
        f = self.make_fixture()
        ok, err, _ = sd_disputes.verify_dispute_evidence([{"path": "nope.txt", "line": 1}], str(f.repository))
        self.assertFalse(ok)
        ok2, _, _ = sd_disputes.verify_dispute_evidence([{"path": "result.txt", "line": 99}], str(f.repository))
        self.assertFalse(ok2)

        bad_dispute = 'FINDING_DISPUTE: [{"id": "unknown-id", "reason": "x", "evidence": [{"path": "result.txt", "line": 1}]}]'
        seq = json.dumps({"fresh": ["reject", "pass"]})
        run1 = f.run(FAKE_START_CORRECT="1", FAKE_REVIEWER_SEQUENCE_JSON=seq,
                     FAKE_EXECUTOR_FINAL_TEXT=bad_dispute)
        self.assertEqual(run1.returncode, 5, run1.stdout + run1.stderr)
        st = f.saved()
        self.assertEqual((st["pending_owner_action"] or {}).get("kind"), "unchanged_tree_after_reject")
        self.assertTrue(st["malformed_dispute_markers"])
        self.assertEqual(len(f.calls("reviewer")), 1)

        run2 = f.run(FAKE_START_CORRECT="1", FAKE_REVIEWER_SEQUENCE_JSON=seq, FAKE_TWO_FILES="1")
        self.assertEqual(run2.returncode, 0, run2.stdout + run2.stderr)
        self.assertEqual(f.saved()["status"], "completed")

    def test_correction_cap_counts_rounds_and_amend_budgets_resumes_pending_correction(self):
        f = self.make_fixture()
        f.contract["budgets"]["max_attempts_per_checkpoint"] = 2
        f.write_contract()
        seq = json.dumps({"fresh": ["reject", "reject", "pass", "pass"]})
        run1 = f.run(FAKE_START_CORRECT="1", FAKE_EXECUTOR_COUNTER_FILE="extra.txt",
                     FAKE_REVIEWER_SEQUENCE_JSON=seq)
        self.assertEqual(run1.returncode, 5, run1.stdout + run1.stderr)
        st = f.saved()
        self.assertEqual(st["status"], "blocked_budget")
        self.assertEqual((st["pending_owner_action"] or {}).get("budget"), "max_attempts_per_checkpoint")
        self.assertEqual(len(f.calls("executor")), 2)
        cp = st["checkpoints"][0]
        self.assertEqual(cp["correction_rounds"], 2)
        self.assertEqual([a["number"] for a in cp["attempts"]], [1, 2])
        pending_corr = st["pending_correction"]
        self.assertTrue(pending_corr)

        new_contract = copy.deepcopy(f.contract)
        new_contract["budgets"]["max_attempts_per_checkpoint"] = 4
        amended_path = f.directory / "amended-contract.json"
        amended_path.write_text(json.dumps(new_contract))
        new_sha = hashlib.sha256(amended_path.read_bytes()).hexdigest()
        amend_proc = subprocess.run(
            [sys.executable, str(delivery.__file__), "amend-budgets", str(amended_path),
             "--state-dir", str(f.state), "--confirm-contract-sha256", new_sha, "--json"],
            capture_output=True, text=True, env=f.environment(), timeout=60)
        self.assertEqual(amend_proc.returncode, 0, amend_proc.stdout + amend_proc.stderr)
        st2 = f.saved()
        self.assertEqual(st2["status"], "ready")
        self.assertEqual(st2["pending_correction"], pending_corr)

        f.contract = new_contract
        run2 = f.run(FAKE_START_CORRECT="1", FAKE_EXECUTOR_COUNTER_FILE="extra.txt",
                     FAKE_REVIEWER_SEQUENCE_JSON=seq)
        self.assertEqual(run2.returncode, 0, run2.stdout + run2.stderr)
        self.assertEqual(len(f.calls("executor")), 3)
        prompts = sorted(f.state.glob("checkpoints/*/*/executor-turn-*/prompt.txt"))
        self.assertIn(pending_corr[:60], prompts[-1].read_text(encoding="utf-8"))


class SubWaveCapUnitTests(unittest.TestCase):
    def test_red_subwave_increments_correction_rounds_and_stops_at_cap(self):
        ws = object.__new__(delivery.WorkspaceDelivery)
        ws.state = {
            "policies": {"correction_cap": True},
            "checkpoints": [{"number": 1, "name": "c", "repos": ["svc-a"], "checks": ["c1"],
                             "attempts": [], "base_run_mode": "final", "run_mode": "targeted"}],
            "active_attempt": {"number": 1, "check_ids": ["c1"], "checks": [],
                               "target_repos": ["svc-a"], "final_stage": False, "lanes": []},
            "correction_rounds": 0,
            "correction_repos": ["svc-a"],
            "repo_clean_executor_tree": {"svc-a": "h"},
        }
        ws.contract = {"budgets": {"max_attempts_per_checkpoint": 2}}
        ws.state_dir = "/tmp"
        ws.workspace_root = "/tmp"
        ws.state["checkpoints"][0]["correction_rounds"] = 1
        ws.run_dod_checks = lambda ids, active: False
        ws._repo_scope_checks_green = lambda rel: False
        ws._check_failure_text = lambda active: "subwave red"
        ws._convergence_tree_hash = lambda root: "tree-hash"
        ws.event = lambda *args, **kwargs: None
        ws.save = lambda: None
        result = ws.phase_checks_run()
        self.assertEqual(result, 5)
        self.assertEqual(ws.state["checkpoints"][0]["correction_rounds"], 2)
        self.assertEqual(ws.state["status"], "blocked_budget")
        self.assertEqual(ws.state["pending_owner_action"]["budget"], "max_attempts_per_checkpoint")


if __name__ == "__main__":
    unittest.main()
