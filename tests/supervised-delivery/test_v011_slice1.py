"""Slice 1 regressions: review_base vs git baseline (D1), publish_after and record-publish."""
import json
import os
import pathlib
import subprocess
import sys
import unittest
import unittest.mock

from v011_common import WsV011Case, run_git, delivery, matrix_row


class Slice1ReviewBaseTests(WsV011Case):
    def test_d1_owner_commit_mid_run_rebaseline_keeps_all_changes_and_uncommitted(self):
        f = self.f
        # Pre-dirty untracked file inside allowed_writes whose original bytes are pre-dirty content, not HEAD.
        (f.repo_a / "src/pre.txt").write_text("owner draft original\n", encoding="utf-8")
        doc = self.discovery_doc([
            {"repo": "svc-a", "checks": ["check-a"]},
            {"repo": "svc-b", "checks": ["check-b"], "depends_on": ["svc-a"]},
        ], extra_not_required=[])
        self.approve_from_suggested(doc)
        self.make_branch(f.repo_a)
        self.make_branch(f.repo_b)

        script = json.dumps({
            "svc-a": {"turns": [{"write": {"src/a.txt": "A\n", "src/pre.txt": "delivery merged pre\n"}}]},
            "svc-b": {"turns": [{"write": {"src/b.txt": "B\n"}}]},
        })
        with unittest.mock.patch.dict(os.environ, f.env(FAKE_WS_SCRIPT_JSON=script)):
            instance = delivery.make_delivery(str(f.contract_path), str(f.state))
            committed = {"done": False}
            orig_plan = instance.phase_plan_next

            def wrapped_plan():
                prog = (instance.state.get("repo_progress") or {}).get("svc-a", {})
                if prog.get("status") == "completed" and not committed["done"]:
                    (f.repo_a / "owner-doc.md").write_text("owner side commit note\n", encoding="utf-8")
                    run_git(f.repo_a, "add", "src/a.txt", "owner-doc.md")
                    run_git(f.repo_a, "-c", "user.name=owner", "-c", "user.email=owner@example.invalid",
                            "commit", "-q", "-m", "owner commits library step")
                    committed["done"] = True
                return orig_plan()

            instance.phase_plan_next = wrapped_plan
            code = instance.run()
        self.assertTrue(committed["done"], "owner commit must happen after svc-a wave completed")
        self.assertEqual(code, 5, "HEAD drift on svc-a must stop exit 5")
        self.assertEqual(instance.state["status"], "awaiting_owner")
        self.assertEqual(instance.state["pending_owner_action"]["kind"], "head_drift")

        meta_b_before = dict(instance.state["repo_baselines_meta"]["svc-b"])
        snap_b_before = instance._baseline_snapshot_for("svc-b")

        # Reapprove scope with rebaseline=true.
        scope_path = f.directory / "rebaseline-scope.json"
        scope_doc = {"repos": instance.state["scope"]["repos"], "assumptions": instance.state["assumptions"],
                     "rebaseline": True}
        scope_path.write_text(json.dumps(scope_doc), encoding="utf-8")
        dry = f.approve_scope(scope_path)
        self.assertEqual(dry.returncode, 0, dry.stdout + dry.stderr)
        digest = json.loads(dry.stdout)["scope_sha256"]
        app = f.approve_scope(scope_path, confirm=digest)
        self.assertEqual(app.returncode, 0, app.stdout + app.stderr)

        # resume run; svc-b executor writes src/b.txt uncommitted
        run2 = f.run(FAKE_WS_SCRIPT_JSON=script)
        self.assertEqual(run2.returncode, 0, run2.stdout + run2.stderr)
        saved = f.saved()
        self.assertEqual(saved["status"], "completed")

        # rebaseline refreshed only moved repo: svc-b git baseline unchanged
        self.assertEqual(saved["repo_baselines_meta"]["svc-b"]["head_sha"], meta_b_before["head_sha"])
        self.assertEqual(saved["repo_baselines_meta"]["svc-b"]["tree_sha256"], meta_b_before["tree_sha256"])
        self.assertNotEqual(saved["repo_baselines_meta"]["svc-a"]["head_sha"],
                            saved["review_bases"]["svc-a"]["head_sha"])

        # Final review bundle contains both svc-a (committed by owner) and svc-b (uncommitted), plus pre-dirty diff.
        bundles = sorted(f.state.rglob("review-bundle-*.json"), key=lambda p: p.stat().st_mtime)
        final_bundle = json.loads(bundles[-1].read_text(encoding="utf-8"))
        paths = {c["path"] for c in final_bundle["changed_files"]}
        self.assertIn("svc-a/src/a.txt", paths)
        self.assertIn("svc-b/src/b.txt", paths)
        self.assertIn("svc-a/src/pre.txt", paths)
        pre_rec = next(c for c in final_bundle["changed_files"] if c["path"] == "svc-a/src/pre.txt")
        self.assertIn("owner draft original", pre_rec["baseline_diff"])
        ext_paths = {(e["repo"], e["path"]) for e in final_bundle.get("external_commits") or []}
        self.assertIn(("svc-a", "owner-doc.md"), ext_paths)
        ext_rec = next(e for e in final_bundle["external_commits"] if e["path"] == "owner-doc.md")
        self.assertFalse(ext_rec.get("authored_by_delivery", True))

        # owner-commit.sh stages only files still differing from current HEAD.
        script_text = (f.state / "owner-commit.sh").read_text(encoding="utf-8")
        self.assertIn("src/b.txt", script_text)
        self.assertIn("src/pre.txt", script_text)
        self.assertNotIn("owner-doc.md", script_text)
        add_lines = [l for l in script_text.splitlines() if l.startswith("git ") and " add -- " in l]
        joined_adds = "\n".join(add_lines)
        self.assertNotIn("src/a.txt", joined_adds, "already committed src/a.txt must be skipped by git add")
        plan_doc = json.loads((f.state / "owner-commit-plan.json").read_text(encoding="utf-8"))
        repo_a_plan = next(r for r in plan_doc["repos"] if r["repo"] == "svc-a")
        self.assertIn("src/pre.txt", repo_a_plan["pre_dirty_included"])

    def test_rebaseline_does_not_overwrite_original_pre_dirty_blob(self):
        f = self.f
        (f.repo_a / "src/pre.txt").write_text("original dirty v1\n", encoding="utf-8")
        doc = self.discovery_doc([{"repo": "svc-a", "checks": ["check-a"]}], extra_not_required=["svc-b"])
        scope = self.approve_from_suggested(doc, scope_mutator=lambda s: s.update(repos=[s["repos"][0]]))
        self.make_branch(f.repo_a)
        with unittest.mock.patch.dict(os.environ, f.env()):
            instance = delivery.make_delivery(str(f.contract_path), str(f.state))
            instance.initialize()
            instance.phase_preflight_scope()
            rb_base_bytes = instance._review_base_bytes_for("svc-a", "src/pre.txt")
            self.assertEqual(rb_base_bytes, b"original dirty v1\n")
            # Owner edits pre.txt and commits (HEAD moves), then rebaseline refreshes git baseline only.
            (f.repo_a / "src/pre.txt").write_text("owner commit v2\n", encoding="utf-8")
            run_git(f.repo_a, "add", "src/pre.txt")
            run_git(f.repo_a, "-c", "user.name=owner", "-c", "user.email=owner@example.invalid",
                    "commit", "-q", "-m", "owner v2")
            instance.state["rebaseline_requested"] = True
            instance.phase_preflight_scope()
            self.assertEqual(instance._review_base_bytes_for("svc-a", "src/pre.txt"), b"original dirty v1\n")
            self.assertEqual(instance._baseline_bytes_for("svc-a", "src/pre.txt"), b"owner commit v2\n")

    def test_completion_invariant_refuses_mismatched_reviewed_bundle(self):
        f = self.f
        doc = self.discovery_doc([{"repo": "svc-a", "checks": ["check-a"]}], extra_not_required=["svc-b"])
        self.approve_from_suggested(doc, scope_mutator=lambda s: s.update(repos=[s["repos"][0]]))
        self.make_branch(f.repo_a)
        run = f.run(FAKE_WS_SCRIPT_JSON=json.dumps({"svc-a": {"turns": [{"write": {"src/a.txt": "A\n"}}]}}))
        self.assertEqual(run.returncode, 0, run.stdout + run.stderr)
        with unittest.mock.patch.dict(os.environ, f.env()):
            instance = delivery.make_delivery(str(f.contract_path), str(f.state))
            instance.initialize()
            evidence = json.loads((f.state / instance.state["current_evidence"]).read_text(encoding="utf-8"))
            # Tamper bundle path list in memory: repo differs from review_base but bundle omits src/a.txt
            orig_loader = delivery.load_json

            def fake_load(path):
                data = orig_loader(path)
                if os.path.basename(str(path)).startswith("review-bundle-"):
                    data = dict(data)
                    data["changed_files"] = []
                return data

            with unittest.mock.patch.object(delivery, "load_json", side_effect=fake_load):
                with self.assertRaises(delivery.DeliveryError):
                    instance.finish_workspace_completed(evidence, {"ok": True, "rows": []})


class Slice1PublishTests(WsV011Case):
    def setUp(self):
        super().setUp()
        self.repo_lib = self.f.repo_a
        self.repo_b = self.f.repo_b
        self.repo_c = self.add_repo("svc-c", "check-c", letter="c")
        self.f.contract["workspace_config"]["required_coverage_repos"] = ["lib-a", "svc-b", "svc-c"]
        # Rename svc-a on disk? Keep directory name svc-a as library repo path.
        self.f.contract["workspace_config"]["required_coverage_repos"] = ["svc-a", "svc-b", "svc-c"]
        # Make check-a only require presence so review can reject content independently of checks.
        self.f.contract["definition_of_done"]["checks"][0]["command"] = [
            sys.executable, "-c",
            "import pathlib,sys; p=pathlib.Path('src/lib.txt'); sys.exit(0 if p.is_file() else 1)"]
        self.f.contract["definition_of_done"]["checks"][0]["repo"] = "svc-a"
        self.f.write_contract()
        # Discovery repo rows use svc-a as library.

    def lib_scope_doc(self):
        return self.discovery_doc([
            {"repo": "svc-a", "checks": ["check-a"], "publish_after": True, "commit_title": "feat: publish lib-a"},
            {"repo": "svc-b", "checks": ["check-b"], "depends_on": ["svc-a"]},
            {"repo": "svc-c", "checks": ["check-c"], "depends_on": ["svc-a"]},
        ], matrix_rows=[matrix_row("M-lib", "svc-a", "spec-lib"),
                        matrix_row("M-b", "svc-b", "spec-b"),
                        matrix_row("M-c", "svc-c", "spec-c")])

    def test_publish_after_two_dependants_review_before_publish_and_version_in_upstream(self):
        f = self.f
        doc = self.lib_scope_doc()
        self.approve_from_suggested(doc, scope_mutator=lambda s: None)
        # Scope repo order / expected_branch: lib repo path is svc-a
        for r in (f.repo_a, f.repo_b, self.repo_c):
            self.make_branch(r)
        script = json.dumps({
            "svc-a": {"turns": [{"write": {"src/lib.txt": "L\n"}}]},
            "svc-b": {"turns": [{"write": {"src/b.txt": "B\n"}}]},
            "svc-c": {"turns": [{"write": {"src/c.txt": "C\n"}}]},
        })
        run1 = f.run(FAKE_WS_SCRIPT_JSON=script)
        self.assertEqual(run1.returncode, 5, run1.stdout + run1.stderr)
        saved1 = f.saved()
        act = saved1["pending_owner_action"]
        self.assertEqual(act["kind"], "publish_required")
        self.assertEqual(act["repo"], "svc-a")
        self.assertIn("src/lib.txt", act["files"])
        self.assertEqual(act["commit_title"], "feat: publish lib-a")
        self.assertEqual(len(f.calls("executor")), 1, "no dependant may run before library publish")
        self.assertTrue(len(f.calls("reviewer")) >= 1, "library must be externally reviewed before publish stop")

        # Owner commits reviewed library files.
        run_git(f.repo_a, "add", "src/lib.txt")
        run_git(f.repo_a, "-c", "user.name=owner", "-c", "user.email=owner@example.invalid",
                "commit", "-q", "-m", "owner publish lib-a")
        dry = self.cli_json(["record-publish", "--state-dir", str(f.state),
                             "--repo", "svc-a", "--artifact-version", "1.4.2"])
        self.assertEqual(dry[0].returncode, 0, dry[0].stdout + dry[0].stderr)
        self.assertFalse(dry[1]["applied"])
        pub_digest = dry[1]["publish_sha256"]
        bad = self.cli_json(["record-publish", "--state-dir", str(f.state),
                             "--repo", "svc-a", "--artifact-version", "1.4.2",
                             "--confirm-publish-sha256", "0" * 64])
        self.assertEqual(bad[0].returncode, 2)
        app = self.cli_json(["record-publish", "--state-dir", str(f.state),
                             "--repo", "svc-a", "--artifact-version", "1.4.2",
                             "--confirm-publish-sha256", pub_digest])
        self.assertEqual(app[0].returncode, 0, app[0].stdout + app[0].stderr)
        self.assertTrue(app[1]["applied"])

        # Replay of record-publish is rejected (or idempotent) and never double-applies.
        replay = self.cli_json(["record-publish", "--state-dir", str(f.state),
                                "--repo", "svc-a", "--artifact-version", "1.4.2",
                                "--confirm-publish-sha256", pub_digest])
        self.assertIn(replay[0].returncode, (0, 2))
        if replay[0].returncode == 0:
            self.assertTrue(replay[1].get("idempotent") or not replay[1].get("applied"))

        run2 = f.run(FAKE_WS_SCRIPT_JSON=script)
        self.assertEqual(run2.returncode, 0, run2.stdout + run2.stderr)
        saved2 = f.saved()
        self.assertEqual(saved2["status"], "completed")
        b_prompts = [p.read_text(encoding="utf-8") for p in f.state.rglob("prompt.txt")
                     if "repo-" in p.parent.name and "executor" in p.parent.name]
        b_only = []
        for p in b_prompts:
            if '"repo": "svc-b"' in p or '"repo":"svc-b"' in p:
                b_only.append(p)
        self.assertTrue(b_only, "svc-b executor prompt found")
        self.assertTrue(any("1.4.2" in p for p in b_only), "published version reaches dependant upstream summary")
        bundles = sorted(f.state.rglob("review-bundle-*.json"), key=lambda p: p.stat().st_mtime)
        final_bundle = json.loads(bundles[-1].read_text(encoding="utf-8"))
        prior_passes = final_bundle.get("prior_publish_passes") or final_bundle.get("publish_passes") or []
        self.assertTrue(prior_passes, "final bundle lists library earlier pass")
        self.assertTrue(any(pp.get("evidence_sha256") or pp.get("sha256") for pp in prior_passes))
        self.assertIn("svc-a/src/lib.txt", {c["path"] for c in final_bundle["changed_files"]})
        self.assertIn("svc-b/src/b.txt", {c["path"] for c in final_bundle["changed_files"]})

    def test_rejected_library_corrected_before_publish_stop_or_dependants(self):
        f = self.f
        doc = self.lib_scope_doc()
        self.approve_from_suggested(doc)
        for r in (f.repo_a, f.repo_b, self.repo_c):
            self.make_branch(r)
        script = json.dumps({
            "svc-a": {"turns": [{"write": {"src/lib.txt": "wrong-lib\n"}},
                                 {"write": {"src/lib.txt": "L\n"}}]},
            "svc-b": {"turns": [{"write": {"src/b.txt": "B\n"}}]},
            "svc-c": {"turns": [{"write": {"src/c.txt": "C\n"}}]},
        })
        seq = {"rev-one": ["reject", "pass", "pass", "pass", "pass"],
               "rev-two": ["pass", "pass", "pass", "pass", "pass"]}
        run1 = f.run(FAKE_WS_SCRIPT_JSON=script, FAKE_REVIEWER_SEQUENCE_JSON=json.dumps(seq),
                     FAKE_REVIEWER_FILE_OVERRIDE="svc-a/src/lib.txt:1")
        self.assertEqual(run1.returncode, 5, run1.stdout + run1.stderr)
        saved = f.saved()
        self.assertEqual(saved["pending_owner_action"]["kind"], "publish_required")
        lib_calls = [c for c in f.calls("executor") if pathlib.Path(c["cwd"]).name == "svc-a"]
        self.assertEqual(len(lib_calls), 2, "rejected library must be corrected by executor before publish stop")
        other_calls = [c for c in f.calls("executor") if pathlib.Path(c["cwd"]).name != "svc-a"]
        self.assertEqual(other_calls, [], "no dependant executor may run before publish")

    def test_record_publish_content_mismatch_goes_back_to_checks_and_review(self):
        f = self.f
        doc = self.lib_scope_doc()
        self.approve_from_suggested(doc)
        for r in (f.repo_a, f.repo_b, self.repo_c):
            self.make_branch(r)
        script = json.dumps({
            "svc-a": {"turns": [{"write": {"src/lib.txt": "L\n"}}]},
            "svc-b": {"turns": [{"write": {"src/b.txt": "B\n"}}]},
            "svc-c": {"turns": [{"write": {"src/c.txt": "C\n"}}]},
        })
        run1 = f.run(FAKE_WS_SCRIPT_JSON=script)
        self.assertEqual(run1.returncode, 5)
        # Owner commits DIFFERENT content than reviewed tree.
        (f.repo_a / "src/lib.txt").write_text("tampered after review\n", encoding="utf-8")
        run_git(f.repo_a, "add", "src/lib.txt")
        run_git(f.repo_a, "-c", "user.name=owner", "-c", "user.email=owner@example.invalid",
                "commit", "-q", "-m", "owner tampered")
        dry = self.cli_json(["record-publish", "--state-dir", str(f.state),
                             "--repo", "svc-a", "--artifact-version", "1.0.0"])
        self.assertEqual(dry[0].returncode, 0)
        app = self.cli_json(["record-publish", "--state-dir", str(f.state),
                             "--repo", "svc-a", "--artifact-version", "1.0.0",
                             "--confirm-publish-sha256", dry[1]["publish_sha256"]])
        self.assertEqual(app[0].returncode, 0)
        saved = f.saved()
        self.assertNotEqual(saved["status"], "completed")
        self.assertNotEqual((saved.get("pending_owner_action") or {}).get("kind"), "publish_required")
        # Next run goes back to checks/executor correction and review rather than publishing unreviewed content.
        (f.repo_a / "src/lib.txt").write_text("L\n", encoding="utf-8")
        run2 = f.run(FAKE_WS_SCRIPT_JSON=script)
        self.assertIn(run2.returncode, (0, 5), run2.stdout + run2.stderr)


if __name__ == "__main__":
    unittest.main()
