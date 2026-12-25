"""Part A workspace tests for A11 (0.10.2 review base), A12 (snapshot OSError) and A16 (publish_after)."""
import copy
import json
import os
import pathlib
import shutil
import sys
import tempfile
import unittest
import unittest.mock

from test_supervised_delivery import delivery
from test_v010_discovery_scope import WorkspaceFixture, make_git_repo, run_git
from v011_common import matrix_row


def ws_doc(specs, extra_not_required=()):
    rows = []
    for s in specs:
        rows.append({
            "repo": s["repo"], "disposition": "change", "reason": f"change {s['repo']}",
            "evidence": [{"path": "src/base.txt", "line": 1, "symbol": "base line 1"}],
            "allowed_writes": s.get("allowed_writes") or ["src/**"],
            "expected_branch": "feature/example-task", "base_branch": "main",
            "checks": s["checks"], "depends_on": s.get("depends_on") or [],
            "commit_title": f"feat: update {s['repo']}",
            **{k: s[k] for k in ("publish_after",) if k in s},
        })
    for rel in extra_not_required:
        rows.append({"repo": rel, "disposition": "not_required", "reason": f"{rel} not needed",
                     "evidence": [{"path": "src/base.txt", "repo": "svc-a", "line": 1, "symbol": "b"}]})
    change_rows = [r for r in rows if r["disposition"] == "change"]
    return {"summary": "part a ws doc", "repos": rows,
            "contract_matrix": [matrix_row(f"M-{i + 1}", r["repo"], spec_ref="spec-1")
                                for i, r in enumerate(change_rows)]}


def run_phase1(tc, f, doc):
    f.write_contract()
    r = f.run(FAKE_DISCOVERY_SEQUENCE_JSON=json.dumps([doc]))
    tc.assertEqual(r.returncode, 5, r.stdout + r.stderr)
    tc.assertEqual((f.saved().get("pending_owner_action") or {}).get("kind"), "scope_approval",
                   json.dumps(f.saved().get("pending_owner_action"))[:1500])


def approve(f, mutator=None):
    scope = json.loads((f.state / "suggested-scope.json").read_text(encoding="utf-8"))
    scope["assumptions"] = scope.get("assumptions") or [{"question": "clarify", "answer": "Confirmed assumption"}]
    saved = f.saved()
    if saved.get("phase0_pipeline_version") == 2:
        scope.setdefault("confirmed_examples", [ex["id"] for ex in saved.get("phase0_examples") or []])
        scope.setdefault("question_dispositions", [
            {"id": gap.get("id") or gap["question"], "disposition": "assumption", "answer": "assumed",
             "reason": "owner accepted"} for gap in saved.get("spec_gaps") or []])
        for row in scope.get("repos") or []:
            if row.get("checks"):
                row.setdefault("baseline_may_fail", list(row["checks"]))
    if mutator:
        mutator(scope)
    p = f.directory / f"scope-{os.urandom(3).hex()}.json"
    p.write_text(json.dumps(scope), encoding="utf-8")
    dry = f.approve_scope(p)
    if dry.returncode != 0:
        raise AssertionError(f"approve dry failed: {dry.stdout} {dry.stderr}")
    sha = json.loads(dry.stdout)["scope_sha256"]
    app = f.approve_scope(p, confirm=sha)
    if app.returncode != 0:
        raise AssertionError(f"approve apply failed: {app.stdout} {app.stderr}")
    return scope


def strip_review_bases_0102(f):
    sp = f.state / "state.json"
    st = json.loads(sp.read_text(encoding="utf-8"))
    st.pop("review_bases", None)
    st["plugin_version"] = "0.10.2"
    sp.write_text(json.dumps(st), encoding="utf-8")
    shutil.rmtree(f.state / "review-bases", ignore_errors=True)
    shutil.rmtree(f.state / "review-base-blobs", ignore_errors=True)


class ReviewBase0102ResumeTests(unittest.TestCase):
    def test_resume_0102_at_awaiting_scope_scope_approved_and_correction_pending(self):
        for point in ("awaiting_scope", "scope_approved", "correction_pending"):
            with self.subTest(point=point):
                f = WorkspaceFixture()
                try:
                    self._run_point(f, point)
                finally:
                    f.close()

    def _run_point(self, f, point):
        (f.repo_a / "AGENTS.md").write_text("Service A rules PRE-DIRTY owner edit\n", encoding="utf-8")
        doc = ws_doc([{"repo": "svc-a", "checks": ["check-a"]}, {"repo": "svc-b", "checks": ["check-b"]}],
                     extra_not_required=[])
        run_phase1(self, f, doc)
        for rp in (f.repo_a, f.repo_b):
            run_git(rp, "checkout", "-q", "-b", "feature/example-task")
        if point == "awaiting_scope":
            strip_review_bases_0102(f)
            r0 = f.run()
            self.assertEqual(r0.returncode, 5, r0.stdout + r0.stderr)
            self.assertEqual(f.saved()["pending_owner_action"]["kind"], "scope_approval")
            approve(f)
        else:
            approve(f)

        script = {"svc-a": {"turns": [{"write": {"src/a.txt": "A\n"}}]},
                  "svc-b": {"turns": [{"write": {"src/b.txt": "B\n"}}]}}
        seq = {"rev-one": ["reject", "pass", "pass"], "rev-two": ["reject", "pass", "pass"]}
        if point != "awaiting_scope":
            with unittest.mock.patch.dict(os.environ, f.env(
                    FAKE_WS_SCRIPT_JSON=json.dumps(script), FAKE_REVIEWER_SEQUENCE_JSON=json.dumps(seq))):
                instance = delivery.make_delivery(str(f.contract_path), str(f.state))
                if point == "correction_pending":
                    orig = instance.reject_workspace_attempt

                    def pause(*a, **kw):
                        orig(*a, **kw)
                        raise delivery.ScopeOwnerStop("test pause at correction pending")

                    instance.reject_workspace_attempt = pause
                else:
                    orig_exec = instance.phase_executor_run

                    def pause_exec(*a, **kw):
                        raise delivery.ScopeOwnerStop("test pause after preflight baseline")

                    instance.phase_executor_run = pause_exec
                with self.assertRaises(delivery.ScopeOwnerStop):
                    instance.run()
            st = f.saved()
            self.assertTrue(st.get("repo_baselines_meta", {}).get("svc-a"), st.get("pending_owner_action"))
            if point == "correction_pending":
                self.assertTrue(st.get("pending_correction"))

        strip_review_bases_0102(f)
        if point == "awaiting_scope":
            res0 = f.run(FAKE_WS_SCRIPT_JSON=json.dumps(script))
            self.assertEqual(res0.returncode, 0, res0.stdout + res0.stderr)
            bmeta_after = f.saved()["repo_baselines_meta"]["svc-a"]
            self.assertTrue(f.saved()["review_bases"]["svc-a"])
            self.assertEqual(bmeta_after["head_sha"], f.saved()["review_bases"]["svc-a"]["head_sha"])
            bundles = sorted(f.state.rglob("review-bundle-*.json"), key=lambda p: p.stat().st_mtime)
            final_bundle = json.loads(bundles[-1].read_text(encoding="utf-8"))
            changed = {c["path"] for c in final_bundle["changed_files"]}
            self.assertIn("svc-a/src/a.txt", changed)
            self.assertNotIn("svc-a/AGENTS.md", changed)
            self.assertNotIn("svc-a/src/base.txt", changed)
            return

        bmeta = f.saved()["repo_baselines_meta"]["svc-a"]
        baseline_snap = json.loads((f.state / bmeta["snapshot_rel"]).read_text(encoding="utf-8"))
        self.assertIn("AGENTS.md", bmeta["pre_dirty_paths"])
        (f.repo_a / "AGENTS.md").write_text("Post-baseline external modification\n", encoding="utf-8")
        strip_review_bases_0102(f)
        with unittest.mock.patch.dict(os.environ, f.env()):
            inst = delivery.WorkspaceDelivery(str(f.contract_path), str(f.state))
            inst.state = json.loads((f.state / "state.json").read_text(encoding="utf-8"))
            inst.baseline = json.loads((f.state / "baseline.json").read_text(encoding="utf-8"))
            self.assertTrue(inst._ensure_review_bases_from_saved_baseline())
        restored = json.loads((f.state / inst.state["review_bases"]["svc-a"]["snapshot_rel"]).read_text())
        self.assertEqual(restored, baseline_snap)
        (f.repo_a / "AGENTS.md").write_text("Service A rules PRE-DIRTY owner edit\n", encoding="utf-8")
        strip_review_bases_0102(f)

        env_seq = {"rev-one": ["pass"], "rev-two": ["pass"]} if point == "scope_approved" else {
            "rev-one": ["reject", "pass", "pass"], "rev-two": ["reject", "pass", "pass"]}
        run_script = script if point == "scope_approved" else {
            "svc-a": {"turns": [{"write": {"src/extra.txt": "more\n"}}]},
            "svc-b": {"turns": [{"write": {"src/b.txt": "B\n"}}]}}
        res = f.run(FAKE_WS_SCRIPT_JSON=json.dumps(run_script),
                    FAKE_REVIEWER_SEQUENCE_JSON=json.dumps(env_seq))
        self.assertEqual(res.returncode, 0, res.stdout + res.stderr)
        saved = f.saved()
        self.assertEqual(saved["status"], "completed")
        rb_a = saved["review_bases"]["svc-a"]
        self.assertEqual(rb_a.get("head_sha"), bmeta["head_sha"])
        self.assertTrue(rb_a.get("restored_from_saved_baseline"), rb_a)
        slug = inst._repo_slug("svc-a")
        blob = f.state / "review-base-blobs" / slug / "AGENTS.md"
        self.assertEqual(blob.read_text(encoding="utf-8"), "Service A rules PRE-DIRTY owner edit\n")
        bundles = sorted(f.state.rglob("review-bundle-*.json"), key=lambda p: p.stat().st_mtime)
        final_bundle = json.loads(bundles[-1].read_text(encoding="utf-8"))
        changed = {c["path"] for c in final_bundle["changed_files"]}
        self.assertIn("svc-a/src/a.txt", changed)
        self.assertNotIn("svc-a/AGENTS.md", changed)
        self.assertNotIn("svc-a/src/base.txt", changed)

    def test_missing_saved_baseline_evidence_stops_recoverably_without_worktree_fallback(self):
        f = WorkspaceFixture()
        self.addCleanup(f.close)
        (f.repo_a / "AGENTS.md").write_text("Pre-dirty content that needs backup\n", encoding="utf-8")
        run_phase1(self, f, ws_doc([{"repo": "svc-a", "checks": ["check-a"]},
                                    {"repo": "svc-b", "checks": ["check-b"]}]))
        approve(f)
        for rp in (f.repo_a, f.repo_b):
            run_git(rp, "checkout", "-q", "-b", "feature/example-task")
        with unittest.mock.patch.dict(os.environ, f.env()):
            inst = delivery.WorkspaceDelivery(str(f.contract_path), str(f.state))
            inst.phase_executor_run = lambda *a, **k: (_ for _ in ()).throw(delivery.ScopeOwnerStop("pause"))
            with self.assertRaises(delivery.ScopeOwnerStop):
                inst.run()
        strip_review_bases_0102(f)
        bmeta = f.saved()["repo_baselines_meta"]["svc-a"]
        (f.state / bmeta["snapshot_rel"]).unlink()
        (f.state / "baseline.json").write_text("{}", encoding="utf-8")
        res = f.run()
        self.assertEqual(res.returncode, 5, res.stdout + res.stderr)
        saved = f.saved()
        self.assertNotEqual(saved["status"], "failed")
        self.assertEqual(saved["status"], "awaiting_owner")
        self.assertEqual(saved["pending_owner_action"]["kind"], "review_base_evidence_missing")
        self.assertIn("baseline", json.dumps(saved["pending_owner_action"]).lower())
        self.assertEqual(f.calls("executor"), [])


class SnapshotOSErrorTests(unittest.TestCase):
    def test_outside_scope_vanish_or_oserror_recorded_external_and_discovery_guard_safe(self):
        tmp = pathlib.Path(tempfile.mkdtemp(prefix="sd-a12-"))
        self.addCleanup(shutil.rmtree, tmp, True)
        (tmp / ".idea").mkdir()
        lock = tmp / ".idea" / "lock.tmp"
        lock.write_text("lock", encoding="utf-8")
        ws = object.__new__(delivery.WorkspaceDelivery)
        ws.workspace_root = str(tmp)
        ws.state_dir = str(tmp / "state")
        pathlib.Path(ws.state_dir).mkdir()
        ws.state = {"policies": {"external_guard_v2": True}, "inventory": [], "phase": "executor",
                    "scope": {"repos": []}, "external_status_deltas": {}}
        ws.save = lambda: None
        ws.event = lambda *a, **k: None
        ws.guard_git = lambda: None
        ws.guard_secret_files = lambda a: None
        ws.protected_state_hashes = lambda: {}
        ws.snapshot_for = lambda root=None: {}

        root_before = ws._workspace_root_non_repo_files()
        self.assertIn(".idea/lock.tmp", root_before)
        lock.unlink()
        current_root = ws._workspace_root_non_repo_files()
        self.assertNotIn(".idea/lock.tmp", current_root)

        before = {"files": {}, "status": {}, "strict_all": False, "guard_all": False,
                  "protected_state": {}, "root_files": root_before}
        ws.guard_unchanged(before, "reviewer fresh")
        self.assertIn(".idea/lock.tmp", ws.state["external_status_deltas"])

        lock.write_text("again", encoding="utf-8")
        ws.state["phase"] = "discover"
        with unittest.mock.patch.object(delivery, "sha256_file", side_effect=FileNotFoundError("gone")):
            disc_snap = ws._discovery_guard_files()
            root_snap = ws._workspace_root_non_repo_files()
        self.assertNotIn(".idea/lock.tmp", disc_snap)
        self.assertNotIn(".idea/lock.tmp", root_snap)

    def test_inside_scope_snapshot_retries_then_recoverable_stop(self):
        ws = object.__new__(delivery.WorkspaceDelivery)
        ws.state_dir = str(tempfile.mkdtemp(prefix="sd-a12-scope-"))
        self.addCleanup(shutil.rmtree, ws.state_dir, True)
        ws.state = {"scope": {"repos": [{"repo": "svc-a"}]}}
        ws.save = lambda: None
        calls = []
        seq = [OSError("io1"), OSError("io2"), {"src/a.py": {"type": "file"}}]

        def fake_repo_snap(repo_rel):
            calls.append(repo_rel)
            item = seq.pop(0)
            if isinstance(item, Exception):
                raise item
            return item

        ws._repo_snapshot = fake_repo_snap
        with unittest.mock.patch.object(delivery.time, "sleep", return_value=None):
            out = ws.snapshot_for()
            self.assertEqual(out["svc-a/src/a.py"]["type"], "file")
            self.assertEqual(len(calls), 3)

            ws._repo_snapshot = lambda repo_rel: (_ for _ in ()).throw(OSError("persistent unreadable"))
            with self.assertRaises(delivery.ScopeOwnerStop):
                ws.snapshot_for()
        self.assertEqual(ws.state["status"], "awaiting_owner")
        self.assertNotEqual(ws.state["status"], "failed")
        self.assertEqual(ws.state["pending_owner_action"]["kind"], "scope_snapshot_unreadable")


class PublishAfterScopeTests(unittest.TestCase):
    def test_phase_plan_next_gates_only_for_unfinished_direct_or_transitive_dependents(self):
        ws = object.__new__(delivery.WorkspaceDelivery)
        ws.contract = {"task": "t", "workspace_config": {"wave_gate_checks": []},
                       "definition_of_done": {"checks": []}}
        ws.save = lambda: None

        def run_case(repos, progress):
            ws.state = {"scope": {"repos": copy.deepcopy(repos)}, "repo_progress": copy.deepcopy(progress),
                        "checkpoints": [], "policies": {}}
            ws.phase_plan_next()
            return ws.state["checkpoints"][-1]

        base = [
            {"repo": "lib", "checks": [], "depends_on": [], "publish_after": True},
            {"repo": "mid", "checks": [], "depends_on": ["lib"]},
            {"repo": "app", "checks": [], "depends_on": ["mid"]},
        ]
        cp1 = run_case(base, {})
        self.assertTrue(cp1.get("publish_gate"), "transitive unfinished dependent app/mid must gate lib")
        self.assertEqual(cp1["repos"], ["lib"])

        repos2 = copy.deepcopy(base)
        repos2[2]["depends_on"] = []
        repos2[1]["depends_on"] = ["lib"]
        ws2 = run_case(repos2, {"mid": {"status": "completed"}})
        # mid is completed but app has no dep on lib: neither mid nor app is an unfinished dependent of lib.
        self.assertFalse(ws2.get("publish_gate"))
        self.assertIn("lib", ws2["repos"])

        only = [{"repo": "lib", "checks": [], "depends_on": [], "publish_after": True},
                {"repo": "other", "checks": [], "depends_on": []}]
        cp3 = run_case(only, {})
        self.assertFalse(cp3.get("publish_gate"))

    def test_e2e_publish_after_without_dependents_finishes_with_handover_no_publish_stop(self):
        f = WorkspaceFixture()
        self.addCleanup(f.close)
        doc = ws_doc([{"repo": "svc-a", "checks": ["check-a"], "publish_after": True}],
                     extra_not_required=["svc-b"])
        run_phase1(self, f, doc)
        approve(f, mutator=lambda s: [
            r.update({"publish_after": True}) if r["repo"] == "svc-a" else None for r in s["repos"]])
        run_git(f.repo_a, "checkout", "-q", "-b", "feature/example-task")
        script = json.dumps({"svc-a": {"turns": [{"write": {"src/a.txt": "A\n"}}]}})
        res = f.run(FAKE_WS_SCRIPT_JSON=script)
        self.assertEqual(res.returncode, 0, res.stdout + res.stderr)
        st = f.saved()
        self.assertEqual(st["status"], "completed")
        self.assertNotEqual((st.get("pending_owner_action") or {}).get("kind"), "publish_required")
        self.assertFalse(any(cp.get("publish_gate") for cp in st.get("checkpoints") or []))
        handover = (f.state / "owner-commit.sh").read_text(encoding="utf-8")
        self.assertIn("svc-a", handover)


if __name__ == "__main__":
    unittest.main()
