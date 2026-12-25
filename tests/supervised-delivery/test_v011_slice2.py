"""Slice 2 tests: external guards (D5), active wall clock (D6), runtime gate (D10)."""
import copy
import datetime
import hashlib
import json
import os
import pathlib
import subprocess
import sys
import time
import unittest
import unittest.mock

from test_supervised_delivery import Fixture, FAKE, delivery
from v011_common import WsV011Case, run_git


class Slice2WorkspaceGuardTests(WsV011Case):
    def test_d5_non_scope_repo_and_idea_xml_during_reviewer_turn_continues(self):
        f = self.f
        idea_dir = f.workspace / ".idea"
        idea_dir.mkdir(exist_ok=True)
        doc = self.discovery_doc([{"repo": "svc-a", "checks": ["check-a"]}], extra_not_required=["svc-b"])
        self.approve_from_suggested(doc, scope_mutator=lambda s: s.update(repos=[s["repos"][0]]))
        self.make_branch(f.repo_a)
        script = json.dumps({"svc-a": {"turns": [{"write": {"src/a.txt": "A\n"}}]}})
        run1 = f.run(FAKE_WS_SCRIPT_JSON=script,
                     FAKE_REVIEWER_PRODUCT_WRITE_ONCE=str(f.repo_b / "external-review-note.txt"))
        self.assertEqual(run1.returncode, 0, run1.stdout + run1.stderr)
        saved1 = f.saved()
        self.assertTrue(saved1["external_status_deltas"],
                        "non-scope change during reviewer turn must be recorded in external_status_deltas")

        # Fresh fixture for .idea/workspace.xml edit during reviewer turn
        from test_v010_discovery_scope import WorkspaceFixture
        f2f = WorkspaceFixture()
        self.addCleanup(f2f.close)
        idea_dir2 = f2f.workspace / ".idea"
        idea_dir2.mkdir(exist_ok=True)
        doc2 = self.discovery_doc([{"repo": "svc-a", "checks": ["check-a"]}], extra_not_required=["svc-b"])
        f2f.run(FAKE_DISCOVERY_SEQUENCE_JSON=json.dumps([doc2]))
        suggested = json.loads((f2f.state / "suggested-scope.json").read_text())
        suggested["repos"] = [r for r in suggested["repos"] if r["repo"] == "svc-a"]
        sfile = f2f.directory / "scope-idea.json"
        sfile.write_text(json.dumps(suggested))
        dry = f2f.approve_scope(sfile)
        self.assertEqual(dry.returncode, 0, dry.stdout + dry.stderr)
        app = f2f.approve_scope(sfile, confirm=json.loads(dry.stdout)["scope_sha256"])
        self.assertEqual(app.returncode, 0, app.stdout + app.stderr)
        run_git(f2f.repo_a, "checkout", "-q", "-b", "feature/example-task")
        run2 = f2f.run(FAKE_WS_SCRIPT_JSON=script,
                       FAKE_REVIEWER_PRODUCT_WRITE_ONCE=str(idea_dir2 / "workspace.xml"))
        self.assertEqual(run2.returncode, 0, run2.stdout + run2.stderr)
        saved2 = f2f.saved()
        self.assertTrue(any("workspace.xml" in k or "workspace.xml" in json.dumps(v)
                            for k, v in saved2["external_status_deltas"].items()))

    def test_scope_file_changed_during_reviewer_turn_stops_recovers_and_reruns_checks_review(self):
        f = self.f
        doc = self.discovery_doc([{"repo": "svc-a", "checks": ["check-a"]}], extra_not_required=["svc-b"])
        self.approve_from_suggested(doc, scope_mutator=lambda s: s.update(repos=[s["repos"][0]]))
        self.make_branch(f.repo_a)
        script = json.dumps({"svc-a": {"turns": [{"write": {"src/a.txt": "A\n"}}]}})
        run1 = f.run(FAKE_WS_SCRIPT_JSON=script,
                     FAKE_REVIEWER_PRODUCT_WRITE_ONCE=str(f.repo_a / "src/a.txt"))
        self.assertEqual(run1.returncode, 5, run1.stdout + run1.stderr)
        saved1 = f.saved()
        self.assertEqual(saved1["status"], "awaiting_owner")
        self.assertNotEqual(saved1["phase"], "failed")
        pend = saved1["pending_owner_action"]
        self.assertIn("files", pend)
        self.assertTrue(any("svc-a/src/a.txt" in p for p in pend["files"]))
        # Never revert file, never accept discarded verdict.
        self.assertEqual((f.repo_a / "src/a.txt").read_text(), "reviewer unauthorized write once\n")
        check_calls_before = len(list((f.state / "checkpoints").rglob("check-a-turn-*")))
        reviewer_calls_before = len(f.calls("reviewer"))

        # Owner restores file content, resumes run.
        (f.repo_a / "src/a.txt").write_text("A\n", encoding="utf-8")
        run2 = f.run(FAKE_WS_SCRIPT_JSON=script)
        self.assertEqual(run2.returncode, 0, run2.stdout + run2.stderr)
        saved2 = f.saved()
        self.assertEqual(saved2["status"], "completed")
        self.assertEqual(len(f.calls("reviewer")), reviewer_calls_before + len(f.contract["reviewers"]),
                         "all reviewers rerun on resumed tree (discarded verdict never accepted)")
        check_dirs_after = list((f.state / "checkpoints").rglob("check-a-turn-*"))
        self.assertGreaterEqual(len(check_dirs_after), check_calls_before + 1, "checks rerun on resumed tree")
        ev = json.loads((f.state / saved2["current_evidence"]).read_text())
        self.assertEqual(ev["tree_sha256"], saved2["active_attempt"]["evidence_tree_sha256"]
                         if saved2.get("active_attempt") else ev["tree_sha256"])
        self.assertTrue(all((r.get("verdict") or {}).get("verdict") == "pass" for r in ev["reviews"]))

    def test_discovery_external_change_recorded_and_cited_evidence_reverified(self):
        f = self.f
        # Non-cited write during discovery is external and does not fail run.
        run1 = f.run(FAKE_DISCOVERY_SEQUENCE_JSON=json.dumps([
            self.discovery_doc([{"repo": "svc-a", "checks": ["check-a"]}], extra_not_required=["svc-b"])
        ]), FAKE_DISCOVERY_WRITE_PATH=str(f.repo_b / "discovery-external.txt"))
        self.assertEqual(run1.returncode, 5, run1.stdout + run1.stderr)
        self.assertEqual(f.saved()["pending_owner_action"]["kind"], "scope_approval")
        self.assertTrue(f.saved()["external_status_deltas"])

        # Second fixture: cited evidence file content changed during discovery -> re-verified and rejected.
        from test_v010_discovery_scope import WorkspaceFixture
        f3 = WorkspaceFixture()
        self.addCleanup(f3.close)
        ra = f3.repo_a
        (ra / "src/second.txt").write_text("stable second anchor\n")
        run_git(ra, "add", "src/second.txt")
        run_git(ra, "-c", "user.name=t", "-c", "user.email=t@t", "-c", "commit.gpgsign=false",
                "-c", "core.hooksPath=/dev/null", "commit", "-q", "-m", "second file")
        doc1 = self.discovery_doc([{"repo": "svc-a", "checks": ["check-a"]}], extra_not_required=["svc-b"])
        doc1["repos"][0]["evidence"] = [{"path": "src/base.txt", "line": 1, "symbol": "base line 1"}]
        good_row = dict(doc1["repos"][0])
        good_row["evidence"] = [{"path": "src/second.txt", "line": 1, "symbol": "stable second anchor"}]
        nr_row = dict(doc1["repos"][1],
                      evidence=[{"path": "svc-a/src/second.txt", "repo": "svc-a",
                                 "line": 1, "symbol": "stable second anchor"}])
        doc1["repos"][1] = nr_row
        doc2 = {"summary": "fixed map", "repos": [good_row, nr_row],
                "contract_matrix": copy.deepcopy(doc1["contract_matrix"])}
        run_a = f3.run(FAKE_DISCOVERY_SEQUENCE_JSON=json.dumps([doc1, doc2]),
                       FAKE_DISCOVERY_WRITE_PATH=str(ra / "src/base.txt"))
        self.assertEqual(run_a.returncode, 5, run_a.stdout + run_a.stderr)
        self.assertEqual(f3.saved()["pending_owner_action"]["kind"], "scope_approval")
        self.assertEqual(len(f3.calls("discovery")), 3,
                         "only the lane whose cited evidence was invalidated retries once; other lane cached")


class Slice2WallClockTests(WsV011Case):
    def test_d6_owner_wait_past_wall_deadline_free_and_real_exhaustion_amendable(self):
        f = self.f
        f.contract["budgets"]["wall_seconds"] = 8
        f.write_contract()
        doc = self.discovery_doc([{"repo": "svc-a", "checks": ["check-a"]}], extra_not_required=["svc-b"])
        self.approve_from_suggested(doc, scope_mutator=lambda s: s.update(repos=[s["repos"][0]]))
        # Simulate days of owner waiting by pushing wall_deadline_at into the distant past while clock paused.
        st = f.saved()
        st["wall_deadline_at"] = "2000-01-01T00:00:00+00:00"
        (f.state / "state.json").write_text(json.dumps(st))
        self.make_branch(f.repo_a)
        run = f.run(FAKE_WS_SCRIPT_JSON=json.dumps({"svc-a": {"turns": [{"write": {"src/a.txt": "A\n"}}]}}))
        self.assertEqual(run.returncode, 0, run.stdout + run.stderr)
        self.assertEqual(f.saved()["status"], "completed")

        # Real active wall exhaustion on a fresh fixture -> blocked_budget wall_seconds, amendable.
        from test_v010_discovery_scope import WorkspaceFixture
        f2f = WorkspaceFixture()
        self.addCleanup(f2f.close)
        f2f.contract["budgets"]["wall_seconds"] = 8
        f2f.write_contract()
        doc2 = self.discovery_doc([{"repo": "svc-a", "checks": ["check-a"]}], extra_not_required=["svc-b"])
        run_p1 = f2f.run(FAKE_DISCOVERY_SEQUENCE_JSON=json.dumps([doc2]))
        self.assertEqual(run_p1.returncode, 5)
        sfile = f2f.directory / "scope-wall.json"
        sfile.write_text(json.dumps({"repos": [{"repo": "svc-a", "allowed_writes": ["src/**"],
                                               "checks": ["check-a"], "expected_branch": "feature/example-task"}]}))
        dry = f2f.approve_scope(sfile)
        self.assertEqual(dry.returncode, 0, dry.stdout + dry.stderr)
        app = f2f.approve_scope(sfile, confirm=json.loads(dry.stdout)["scope_sha256"])
        self.assertEqual(app.returncode, 0, app.stdout + app.stderr)
        st2 = f2f.saved()
        st2["active_elapsed_seconds"] = 10.0
        st2["active_clock_resumed_at"] = None
        st2["phase"] = "preflight_scope"
        st2["status"] = "ready"
        (f2f.state / "state.json").write_text(json.dumps(st2))
        res = f2f.run()
        self.assertEqual(res.returncode, 5, res.stdout + res.stderr)
        after = f2f.saved()
        self.assertEqual(after["status"], "blocked_budget")
        self.assertEqual(after["pending_owner_action"].get("budget"), "wall_seconds")

        amended = dict(f2f.contract)
        amended["budgets"] = dict(f2f.contract["budgets"], wall_seconds=120)
        a_path = f2f.directory / "amended-contract.json"
        a_path.write_text(json.dumps(amended))
        a_digest = hashlib.sha256(a_path.read_bytes()).hexdigest()
        amend_p = subprocess.run([sys.executable, str(delivery.__file__), "amend-budgets", str(a_path),
                                  "--state-dir", str(f2f.state), "--confirm-contract-sha256", a_digest, "--json"],
                                 capture_output=True, text=True, env=f2f.env())
        self.assertEqual(amend_p.returncode, 0, amend_p.stdout + amend_p.stderr)
        self.make_branch(f2f.repo_a)
        res2 = subprocess.run([sys.executable, str(delivery.__file__), "run", str(a_path),
                               "--state-dir", str(f2f.state)], capture_output=True, text=True, env=f2f.env(
                                   FAKE_WS_SCRIPT_JSON=json.dumps({"svc-a": {"turns": [{"write": {"src/a.txt": "A\n"}}]}})))
        self.assertEqual(res2.returncode, 0, res2.stdout + res2.stderr)
        self.assertEqual(f2f.saved()["status"], "completed")

    def test_crash_open_clock_recovery_is_bounded(self):
        f = self.f
        doc = self.discovery_doc([{"repo": "svc-a", "checks": ["check-a"]}], extra_not_required=["svc-b"])
        self.approve_from_suggested(doc, scope_mutator=lambda s: s.update(repos=[s["repos"][0]]))
        with unittest.mock.patch.dict(os.environ, f.env()):
            inst = delivery.make_delivery(str(f.contract_path), str(f.state))
            inst.initialize()
            st = inst.state
            now = time.time()
            st["active_elapsed_seconds"] = 10.0
            st["active_clock_resumed_at"] = now - 86400.0
            st["active_clock_last_seen"] = now - 86395.0  # crashed after ~5s active work a day ago
            (f.state / "state.json").write_text(json.dumps(st))
            inst2 = delivery.make_delivery(str(f.contract_path), str(f.state))
            inst2.initialize()
            used = inst2._active_wall_used()
            self.assertLess(used, 60.0, f"crash recovery must not charge a day of dead time ({used})")
            self.assertGreaterEqual(used, 14.0)


class Slice2RuntimeTests(unittest.TestCase):
    def test_d10_validate_and_run_share_runtime_check_and_real_py314(self):
        fixture = Fixture()
        self.addCleanup(fixture.close)
        fixture.write_contract()
        fake_env = fixture.environment()

        # Real python3.14 interpreter must pass validate and run.
        import shutil
        py314 = shutil.which("python3.14")
        if not py314:
            self.skipTest("python3.14 interpreter not on PATH")
        st_dir = fixture.directory / "state314"
        v = subprocess.run([py314, str(delivery.__file__), "validate", str(fixture.contract_path),
                            "--state-dir", str(st_dir), "--json"], capture_output=True, text=True, env=fake_env)
        self.assertEqual(v.returncode, 0, v.stdout + v.stderr)
        digest = json.loads(v.stdout)["contract_sha256"]
        r = subprocess.run([py314, str(delivery.__file__), "run", str(fixture.contract_path),
                            "--state-dir", str(st_dir), "--confirm-contract-sha256", digest],
                           capture_output=True, text=True, env=fake_env)
        self.assertEqual(r.returncode, 0, r.stdout + r.stderr)

        # Shared check rejects both validate and run on unsupported version with usable interpreter hint.
        for cmd in (["validate", str(fixture.contract_path), "--state-dir", str(fixture.directory / "vs"),
                     "--json"],
                    ["run", str(fixture.contract_path), "--state-dir", str(fixture.directory / "rs"),
                     "--confirm-contract-sha256", fixture.contract_path.read_bytes().hex() and
                     hashlib.sha256(fixture.contract_path.read_bytes()).hexdigest()]):
            with unittest.mock.patch.object(delivery.sys, "version_info", (3, 8, 0)), \
                    unittest.mock.patch.dict(os.environ, fake_env):
                code = delivery.main(cmd)
                self.assertEqual(code, 2)


if __name__ == "__main__":
    unittest.main()
