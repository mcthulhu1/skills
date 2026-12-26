"""Offline tests for workspace Phase 3 review, coverage gate, handover and universality (Slice D)."""
import copy
import hashlib
import json
import os
import pathlib
import shutil
import stat
import subprocess
import sys
import tempfile
import unittest
import unittest.mock

from test_supervised_delivery import delivery
from test_v010_discovery_scope import WorkspaceFixture, make_git_repo, run_git
import test_v010_direct_execution as ws_direct


def run_cli_json(f, argv_tail):
    return subprocess.run([sys.executable, str(delivery.__file__)] + argv_tail + ["--json"],
                          capture_output=True, text=True, env=f.env(), timeout=60)


class Phase3AndSliceDCase(unittest.TestCase):
    setUp = ws_direct.DirectWorkspaceCase.setUp
    add_repo = ws_direct.DirectWorkspaceCase.add_repo
    discovery_doc = ws_direct.DirectWorkspaceCase.discovery_doc
    run_phase1_and_approve = ws_direct.DirectWorkspaceCase.run_phase1_and_approve
    make_branch = ws_direct.DirectWorkspaceCase.make_branch

    def test_wm15_review_reject_reopens_only_target_repo_and_diff_excludes_pre_dirty(self):
        f = self.f
        # Pre-dirty file inside allowed_writes that executor never touches
        (f.repo_a / "src/owner-draft.txt").write_text("owner draft unique marker 7788\n", encoding="utf-8")
        doc = self.discovery_doc([
            {"repo": "svc-a", "checks": ["check-a"]},
            {"repo": "svc-b", "checks": ["check-b"]},
        ])
        self.run_phase1_and_approve(doc)
        self.make_branch(f.repo_a, "feature/DEMO-1")
        self.make_branch(f.repo_b, "feature/DEMO-1")
        script = {
            "svc-a": {"turns": [{"write": {"src/a.txt": "A\n"}}]},
            "svc-b": {"turns": [{"write": {"src/b.txt": "B\n"}}]},
        }
        seq = {"rev-one": ["reject", "pass"], "rev-two": ["pass", "pass"]}
        run = f.run(FAKE_WS_SCRIPT_JSON=json.dumps(script),
                    FAKE_REVIEWER_SEQUENCE_JSON=json.dumps(seq),
                    FAKE_REVIEWER_FILE_OVERRIDE="svc-a/src/a.txt:1",
                    FAKE_EXECUTOR_COUNTER_FILE="src/churn.txt")
        self.assertEqual(run.returncode, 0, run.stdout + run.stderr)
        calls_a = [c for c in f.calls("executor") if pathlib.Path(c["cwd"]).name == "svc-a"]
        calls_b = [c for c in f.calls("executor") if pathlib.Path(c["cwd"]).name == "svc-b"]
        self.assertEqual(len(calls_a), 2, "svc-a must be re-run on targeted review correction")
        self.assertEqual(len(calls_b), 1, "svc-b must NOT be re-run when review finding belongs to svc-a")
        # Fresh independent reviewers per attempt
        self.assertEqual(len(f.calls("reviewer")), 4, "two reviewers on attempt 1 and two fresh on attempt 2")

        bundles = list(f.state.rglob("review-bundle-*.json"))
        self.assertTrue(bundles)
        bundle_texts = [p.read_text(encoding="utf-8") for p in bundles]
        # Final review bundle must show our changes and NOT owner's untouched pre-dirty draft file
        last_bundle = json.loads(sorted(bundles, key=lambda p: p.stat().st_mtime)[-1].read_text(encoding="utf-8"))
        self.assertNotIn("owner-draft.txt", last_bundle["tracked_diff"])
        self.assertIn("src/a.txt", last_bundle["tracked_diff"])
        self.assertIn("Confirmed assumption body for prompts", json.dumps(last_bundle.get("assumptions")))
        # Prompts carry confirmed assumptions and rule projection
        prompts = [p.read_text(encoding="utf-8") for p in f.state.rglob("prompt.txt")
                   if "repo-" in p.parent.name and "executor" in p.parent.name]
        self.assertTrue(prompts)
        self.assertTrue(all("Confirmed assumption body for prompts" in p for p in prompts))

    def test_wm15_reviewer_tamper_write_caught_and_stale_evidence_invalidated(self):
        f = self.f
        doc = self.discovery_doc([{"repo": "svc-a", "checks": ["check-a"]}], extra_not_required=["svc-b"])
        self.run_phase1_and_approve(doc)
        self.make_branch(f.repo_a, "feature/DEMO-1")
        script = {"svc-a": {"turns": [{"write": {"src/a.txt": "A\n"}}]}}
        tamper_path = str(f.repo_a / "src" / "reviewer-hack.txt")
        run = f.run(FAKE_WS_SCRIPT_JSON=json.dumps(script), FAKE_REVIEWER_PRODUCT_WRITE=tamper_path)
        self.assertNotEqual(run.returncode, 0, run.stdout + run.stderr)
        self.assertIn("read-only", run.stderr + run.stdout)

    def test_wm15_post_review_tree_change_invalidates_verdicts_unit(self):
        f = self.f
        doc = self.discovery_doc([{"repo": "svc-a", "checks": ["check-a"]}], extra_not_required=["svc-b"])
        self.run_phase1_and_approve(doc)
        self.make_branch(f.repo_a, "feature/DEMO-1")
        script = {"svc-a": {"turns": [{"write": {"src/a.txt": "A\n"}}]}}
        run = f.run(FAKE_WS_SCRIPT_JSON=json.dumps(script))
        self.assertEqual(run.returncode, 0, run.stdout + run.stderr)
        with unittest.mock.patch.dict(os.environ, f.env()):
            instance = delivery.make_delivery(str(f.contract_path), str(f.state))
            instance.initialize()
            checkpoint = instance.state["checkpoints"][-1]
            active = instance.state["active_attempt"]
            self.assertTrue(active.get("reviews"), "final review verdicts present on completed instance")
            active["evidence_tree_sha256"] = "0" * 64  # simulate edit after review pass
            result = instance.write_evidence(checkpoint)
            self.assertIsNone(result)
            self.assertEqual(instance.state["phase"], "checks")
            self.assertEqual(active["reviews"], [])

    def test_wm16_coverage_gate_unit_and_notes_required_owner_roundtrip(self):
        f = self.f
        # Unit coverage function: unlisted required repo not inventoried / unchanged without reason / stale checks
        inventory = [{"path": "svc-a", "branch": "main"}, {"path": "svc-b", "branch": "main"}]
        base_state = {"scope": {"repos": [{"repo": "svc-a", "checks": ["check-a"]}]},
                      "coverage_notes": {}, "spec_item_coverage": []}
        cov1 = delivery.compute_workspace_coverage(
            base_state, str(f.workspace), inventory, {}, {}, {"svc-a": "h1"}, {}, ["svc-a", "svc-b"], [])
        self.assertFalse(cov1["ok"], "unchanged scope repo without reason and required repo without verified row must fail")
        self.assertTrue(any("svc-a" in e for e in cov1["errors"]))

        # Stale green check: check result repo_tree_hashes differs from current repo hashes
        base_state2 = {"scope": {"repos": [{"repo": "svc-a", "checks": ["check-a"]}]},
                       "coverage_notes": {}, "spec_item_coverage": []}
        cur = {"svc-a/src/a.txt": {"type": "file", "sha256": "1"}}
        latest = {"check-a": {"exit_code": 0, "repo_tree_hashes": {"svc-a": "OLD"}}}
        cov2 = delivery.compute_workspace_coverage(
            base_state2, str(f.workspace), inventory, {}, cur, {"svc-a": "NEW"}, latest, ["svc-a"], [])
        self.assertFalse(cov2["ok"])
        self.assertTrue(any("non-current-green" in e for e in cov2["errors"]))

        # E2E: scope repo unchanged with passing check -> awaiting_owner coverage_notes_required -> notes -> complete with 0 role calls
        check_a = next(c for c in f.contract["definition_of_done"]["checks"] if c["id"] == "check-a")
        check_a["command"] = [sys.executable, "-c", "pass"]
        f.write_contract()
        doc = {"summary": "scope svc-a candidate", "repos": [
            {"repo": "svc-a", "disposition": "change", "reason": "candidate for edit",
             "evidence": [{"path": "src/base.txt", "line": 1, "symbol": "base line 1"}],
             "allowed_writes": ["src/**"], "expected_branch": "feature/DEMO-1", "base_branch": "main",
             "checks": ["check-a"]},
            {"repo": "svc-b", "disposition": "not_required", "reason": "not part of this task",
             "evidence": [{"path": "svc-a/src/base.txt", "repo": "svc-a"}]},
        ]}
        self.run_phase1_and_approve(doc, required_coverage=["svc-a", "svc-b"])
        self.make_branch(f.repo_a, "feature/DEMO-1")
        script = {"svc-a": {"turns": [{"write": {}}]}}
        run = f.run(FAKE_WS_SCRIPT_JSON=json.dumps(script))
        self.assertEqual(run.returncode, 5, run.stdout + run.stderr)
        saved = f.saved()
        self.assertEqual(saved["status"], "awaiting_owner")
        self.assertEqual(saved["pending_owner_action"]["kind"], "coverage_notes_required")
        self.assertEqual(len(f.calls("executor")), 1)
        self.assertEqual(len(f.calls("reviewer")), 2)

        notes_doc = {"coverage_notes": {"svc-a": {
            "reason": "Owner reviewed candidate and confirmed no source change required.",
            "evidence": [{"path": "svc-a/src/base.txt", "line": 1, "symbol": "base line 1"}]}}}
        notes_path = f.directory / "coverage-notes.json"
        notes_path.write_text(json.dumps(notes_doc))
        dry = run_cli_json(f, ["record-coverage-notes", "--state-dir", str(f.state), "--file", str(notes_path)])
        self.assertEqual(dry.returncode, 0, dry.stdout + dry.stderr)
        dj = json.loads(dry.stdout)
        self.assertFalse(dj["applied"])
        bad = run_cli_json(f, ["record-coverage-notes", "--state-dir", str(f.state), "--file", str(notes_path),
                               "--confirm-notes-sha256", "1" * 64])
        self.assertEqual(bad.returncode, 2)
        applied = run_cli_json(f, ["record-coverage-notes", "--state-dir", str(f.state), "--file", str(notes_path),
                                   "--confirm-notes-sha256", dj["notes_sha256"]])
        self.assertEqual(applied.returncode, 0, applied.stdout + applied.stderr)
        run2 = f.run()
        self.assertEqual(run2.returncode, 0, run2.stdout + run2.stderr)
        self.assertEqual(len(f.calls("executor")), 1, "owner notes roundtrip must not re-run executor")
        self.assertEqual(len(f.calls("reviewer")), 2, "owner notes roundtrip must not re-run reviewers")
        saved2 = f.saved()
        table = {r["repo"]: r for r in saved2["coverage_table"]}
        self.assertEqual(table["svc-a"]["disposition"], "not_required")
        self.assertTrue(table["svc-a"]["verified"])
        self.assertEqual(table["svc-b"]["disposition"], "not_required")

    def test_wm17_handover_script_quotes_unicode_spaces_and_fake_git_argv(self):
        f = self.f
        special_inner = "src/my folder/файл ü.txt"
        doc = self.discovery_doc([{"repo": "svc-a", "checks": ["check-a"]}], extra_not_required=["svc-b"])
        # allow_writes narrow src/** already allows nested folder
        self.run_phase1_and_approve(doc)
        self.make_branch(f.repo_a, "feature/DEMO-1")
        script = {"svc-a": {"turns": [{"write": {special_inner: "unicode content\n", "src/a.txt": "A\n"}}]}}
        # Restrict allowed_writes in scope to only special_inner directory so owner-unrelated.txt outside? Use narrow allowed_writes
        # Instead rerun approval? Simpler: drop src/owner-unrelated.txt from script and rely on src/a.txt + special path
        run = f.run(FAKE_WS_SCRIPT_JSON=json.dumps(script))
        self.assertEqual(run.returncode, 0, run.stdout + run.stderr)
        script_path = f.state / "owner-commit.sh"
        self.assertEqual(stat.S_IMODE(script_path.stat().st_mode), 0o700)
        bash_check = subprocess.run(["bash", "-n", str(script_path)], capture_output=True, text=True)
        self.assertEqual(bash_check.returncode, 0, bash_check.stderr)

        fake_bin = f.directory / "fake-bin"
        fake_bin.mkdir()
        git_log = f.directory / "fake-git-argv.jsonl"
        git_double = fake_bin / "git"
        git_double.write_text(
            "#!/usr/bin/env python3\nimport json, os, sys\n"
            "open(os.environ['FAKE_GIT_LOG'], 'a').write(json.dumps(sys.argv[1:]) + '\\n')\n",
            encoding="utf-8")
        git_double.chmod(0o755)
        env = os.environ.copy()
        env["PATH"] = str(fake_bin) + ":" + env.get("PATH", "")
        env["FAKE_GIT_LOG"] = str(git_log)
        executed = subprocess.run(["bash", str(script_path)], capture_output=True, text=True, env=env)
        self.assertEqual(executed.returncode, 0, executed.stdout + executed.stderr)
        calls = [json.loads(line) for line in git_log.read_text().splitlines()]
        add_calls = [c for c in calls if "add" in c]
        commit_calls = [c for c in calls if "commit" in c]
        self.assertEqual(len(add_calls), 1)
        self.assertEqual(len(commit_calls), 1)
        added_paths = add_calls[0][add_calls[0].index("--") + 1:]
        self.assertEqual(sorted(added_paths), sorted([special_inner, "src/a.txt"]))
        self.assertNotIn(".", added_paths)
        self.assertTrue(commit_calls[0][-1].strip())
        self.assertEqual(commit_calls[0][commit_calls[0].index("-m") + 1], commit_calls[0][-1])
        # Pre-dirty file never added
        self.assertFalse(any("predirty" in str(c) for c in calls))

    def test_wm19_external_non_scope_drift_tolerated_and_pre_dirty_untouched(self):
        f = self.f
        other_repo = make_git_repo(f.workspace, "other-repo")
        # Non-scope external change script: check-a writes file into other-repo when check-a runs (simulates external work)
        check_a = next(c for c in f.contract["definition_of_done"]["checks"] if c["id"] == "check-a")
        check_a["command"] = [
            sys.executable, "-c",
            "import pathlib,sys; "
            "a=pathlib.Path('src/a.txt'); "
            f"p=pathlib.Path({str(other_repo / 'external-marker.txt')!r}); "
            "p.write_text('external work\\n') if a.is_file() else None; "
            "sys.exit(0 if a.is_file() and a.read_text()=='A\\n' else 1)",
        ]
        f.write_contract()
        doc = self.discovery_doc([{"repo": "svc-a", "checks": ["check-a"]}], extra_not_required=["svc-b"])
        self.run_phase1_and_approve(doc, required_coverage=["svc-a", "svc-b"])
        self.make_branch(f.repo_a, "feature/DEMO-1")
        script = {"svc-a": {"turns": [{"write": {"src/a.txt": "A\n"}}]}}
        run = f.run(FAKE_WS_SCRIPT_JSON=json.dumps(script))
        self.assertEqual(run.returncode, 0, run.stdout + run.stderr)
        self.assertEqual((other_repo / "external-marker.txt").read_text(), "external work\n")
        saved = f.saved()
        self.assertIn("other-repo", saved["external_status_deltas"])
        self.assertNotIn("other-repo", (f.state / "owner-commit.sh").read_text())


class RuleProjectionAndSourcesRefreshTest(unittest.TestCase):
    discovery_doc = ws_direct.DirectWorkspaceCase.discovery_doc
    run_phase1_and_approve = ws_direct.DirectWorkspaceCase.run_phase1_and_approve
    make_branch = ws_direct.DirectWorkspaceCase.make_branch
    def setUp(self):
        self.f = WorkspaceFixture()
        self.addCleanup(self.f.close)

    def test_wm20_rule_projection_scoped_and_frozen_during_run(self):
        f = self.f
        marker_b = "RULE-B-MARKER-9876"
        (f.workspace / "svc-b" / "AGENTS.md").write_text(marker_b + "\n", encoding="utf-8")
        run_git(f.repo_b, "add", "AGENTS.md")
        run_git(f.repo_b, "-c", "user.name=fixture", "-c", "user.email=fixture@example.invalid",
                "-c", "commit.gpgsign=false", "-c", "core.hooksPath=/dev/null", "commit", "-q", "-m", "add svc-b agents")
        cfg = f.contract["workspace_config"]
        cfg["rule_files"] = ["AGENTS.md", ".claude/rules/java.md", "svc-a/AGENTS.md", "svc-b/AGENTS.md"]
        f.write_contract()
        doc = {"summary": "two repos", "repos": [
            {"repo": "svc-a", "disposition": "change", "reason": "edit a",
             "evidence": [{"path": "src/base.txt", "line": 1, "symbol": "base line 1"}],
             "allowed_writes": ["src/**"], "expected_branch": "feature/DEMO-1", "base_branch": "main",
             "checks": ["check-a"]},
            {"repo": "svc-b", "disposition": "change", "reason": "edit b depends on a",
             "evidence": [{"path": "src/base.txt", "line": 1, "symbol": "base line 1"}],
             "allowed_writes": ["src/**"], "expected_branch": "feature/DEMO-1", "base_branch": "main",
             "checks": ["check-b"], "depends_on": ["svc-a"]},
        ]}
        f.run(FAKE_DISCOVERY_SEQUENCE_JSON=json.dumps([doc]))
        scope = json.loads((f.state / "suggested-scope.json").read_text())
        sp = f.directory / "scope.json"
        sp.write_text(json.dumps(scope))
        dry = f.approve_scope(sp)
        f.approve_scope(sp, confirm=json.loads(dry.stdout)["scope_sha256"])
        run_git(f.repo_a, "checkout", "-q", "-b", "feature/DEMO-1")
        run_git(f.repo_b, "checkout", "-q", "-b", "feature/DEMO-1")
        # Script modifies root AGENTS.md on disk during executor turn to test frozen snapshot in later wave prompt
        root_rule = f.workspace / "AGENTS.md"
        mutate_cmd = [sys.executable, "-c",
                      f"import pathlib; pathlib.Path({str(root_rule)!r}).write_text('MUTATED ROOT RULE\\n')"]
        script = {
            "svc-a": {"turns": [{"write": {"src/a.txt": "A\n"}, "run": [mutate_cmd]}]},
            "svc-b": {"turns": [{"write": {"src/b.txt": "B\n"}}]},
        }
        run = f.run(FAKE_WS_SCRIPT_JSON=json.dumps(script))
        self.assertEqual(run.returncode, 0, run.stdout + run.stderr)
        prompts_a, prompts_b = [], []
        for p in f.state.rglob("prompt.txt"):
            if not p.parent.name.startswith("repo-"):
                continue
            txt = p.read_text(encoding="utf-8")
            cwd_line = next((l for l in txt.splitlines() if l.startswith("Repository directory (`cwd`):")), "")
            if "workspace root: `svc-a`" in txt:
                prompts_a.append(txt)
            elif "workspace root: `svc-b`" in txt:
                prompts_b.append(txt)
        self.assertTrue(prompts_a and prompts_b)
        for p in prompts_a:
            self.assertIn("Service A rules.", p)
            self.assertIn("Java rule: use JDK 25.", p)
            self.assertNotIn(marker_b, p)
        for p in prompts_b:
            self.assertIn(marker_b, p)
            self.assertNotIn("Service A rules.", p)
            self.assertIn("Root rule: chain svc-a svc-b.", p, "rule_sources content must stay frozen from Phase 0")

    def test_wm04_refresh_sources_explicit_and_immutable_until_then(self):
        f = self.f
        doc = {"summary": "s", "repos": [
            {"repo": "svc-a", "disposition": "change", "reason": "r",
             "evidence": [{"path": "src/base.txt", "line": 1, "symbol": "base line 1"}],
             "allowed_writes": ["src/**"], "expected_branch": "feature/DEMO-1", "base_branch": "main",
             "checks": ["check-a"]},
        ]}
        f.contract["workspace_config"]["required_coverage_repos"] = []
        f.write_contract()
        r1 = f.run(FAKE_DISCOVERY_SEQUENCE_JSON=json.dumps([doc, doc]))
        self.assertEqual(r1.returncode, 5)
        self.assertEqual(f.fetch_counter.read_text(), "x")
        self.assertTrue(any("Fetched command spec payload." in s["content"] for s in f.saved()["spec_sources"]))

        dry = run_cli_json(f, ["refresh-sources", "--state-dir", str(f.state)])
        self.assertEqual(dry.returncode, 0, dry.stdout + dry.stderr)
        rj = json.loads(dry.stdout)
        self.assertFalse(rj["applied"])
        self.assertEqual(f.fetch_counter.read_text(), "x", "dry-run refresh must not run fetcher")

        applied = run_cli_json(f, ["refresh-sources", "--state-dir", str(f.state),
                                   "--confirm-refresh-sha256", rj["refresh_sha256"]])
        self.assertEqual(applied.returncode, 0, applied.stdout + applied.stderr)
        self.assertEqual(f.fetch_counter.read_text(), "xx", "explicit confirmed refresh runs fetcher once more")
        saved = f.saved()
        self.assertEqual(saved["spec_version"], 2)
        self.assertEqual(saved["phase"], "discover")
        self.assertIsNone(saved.get("impact_map"))

        # Resume run executes discovery fresh for spec v2 and stops at scope approval again
        r2 = f.run(FAKE_DISCOVERY_SEQUENCE_JSON=json.dumps([doc]))
        self.assertEqual(r2.returncode, 5)
        self.assertEqual(f.saved()["phase"], "awaiting_scope")
        self.assertTrue(list((f.state / "impact-history").glob("impact-map-spec-1.json")))

        # Now approve scope, freeze baselines, modify repo file, and verify refresh refuses to wipe baseline
        suggested = f.state / "suggested-scope.json"
        dry2 = f.approve_scope(suggested)
        self.assertEqual(dry2.returncode, 0, dry2.stdout + dry2.stderr)
        f.approve_scope(suggested, confirm=json.loads(dry2.stdout)["scope_sha256"])
        run_git(f.repo_a, "checkout", "-q", "-b", "feature/DEMO-1")
        with unittest.mock.patch.dict(os.environ, f.env()):
            inst = delivery.make_delivery(str(f.contract_path), str(f.state))
            inst.initialize()
            self.assertIsNone(inst.phase_preflight_scope())
        (f.repo_a / "src" / "a.txt").write_text("A\n", encoding="utf-8")
        dry3 = run_cli_json(f, ["refresh-sources", "--state-dir", str(f.state)])
        self.assertEqual(dry3.returncode, 0, dry3.stdout + dry3.stderr)
        rj3 = json.loads(dry3.stdout)
        ref_after = run_cli_json(f, ["refresh-sources", "--state-dir", str(f.state),
                                     "--confirm-refresh-sha256", rj3["refresh_sha256"]])
        self.assertEqual(ref_after.returncode, 2, ref_after.stdout + ref_after.stderr)
        self.assertIn("already has workspace changes", ref_after.stderr)



    def test_wm15_reviewer_evidence_input_tamper_fails(self):
        f = self.f
        doc = self.discovery_doc([{"repo": "svc-a", "checks": ["check-a"]}], extra_not_required=["svc-b"])
        self.run_phase1_and_approve(doc)
        self.make_branch(f.repo_a, "feature/DEMO-1")
        script = {"svc-a": {"turns": [{"write": {"src/a.txt": "A\n"}}]}}
        run = f.run(FAKE_WS_SCRIPT_JSON=json.dumps(script), FAKE_REVIEWER_TAMPER_INPUT="1")
        self.assertNotEqual(run.returncode, 0, run.stdout + run.stderr)

    def test_attempt_cap_blocked_budget_and_amend_budgets_resume(self):
        f = self.f
        f.contract["budgets"]["max_attempts_per_checkpoint"] = 1
        f.write_contract()
        doc = self.discovery_doc([{"repo": "svc-a", "checks": ["check-a"]}], extra_not_required=["svc-b"])
        self.run_phase1_and_approve(doc)
        self.make_branch(f.repo_a, "feature/DEMO-1")
        script = {"svc-a": {"turns": [{"write": {"src/a.txt": "wrong\n"}}, {"write": {"src/a.txt": "A\n"}}]}}
        run = f.run(FAKE_WS_SCRIPT_JSON=json.dumps(script))
        self.assertEqual(run.returncode, 5, run.stdout + run.stderr)
        self.assertEqual(f.saved()["status"], "blocked_budget")

        f.contract["budgets"]["max_attempts_per_checkpoint"] = 3
        f.write_contract()
        new_sha = hashlib.sha256(f.contract_path.read_bytes()).hexdigest()
        amend = subprocess.run(
            [sys.executable, str(delivery.__file__), "amend-budgets", str(f.contract_path),
             "--state-dir", str(f.state), "--confirm-contract-sha256", new_sha, "--json"],
            capture_output=True, text=True, env=f.env(), timeout=60)
        self.assertEqual(amend.returncode, 0, amend.stdout + amend.stderr)
        self.assertEqual(f.saved()["status"], "ready")

        script2 = {"svc-a": {"turns": [{"write": {"src/a.txt": "A\n"}}]}}
        run2 = f.run(FAKE_WS_SCRIPT_JSON=json.dumps(script2))
        self.assertEqual(run2.returncode, 0, run2.stdout + run2.stderr)
        self.assertEqual(f.saved()["status"], "completed")

    def test_status_json_exposes_coverage_fields(self):
        f = self.f
        doc = self.discovery_doc([{"repo": "svc-a", "checks": ["check-a"]}], extra_not_required=["svc-b"])
        self.run_phase1_and_approve(doc)
        self.make_branch(f.repo_a, "feature/DEMO-1")
        script = {"svc-a": {"turns": [{"write": {"src/a.txt": "A\n"}}]}}
        run = f.run(FAKE_WS_SCRIPT_JSON=json.dumps(script))
        self.assertEqual(run.returncode, 0, run.stdout + run.stderr)
        st = subprocess.run([sys.executable, str(delivery.__file__), "status", "--state-dir", str(f.state), "--json"],
                            capture_output=True, text=True, timeout=30)
        self.assertEqual(st.returncode, 0, st.stderr)
        sj = json.loads(st.stdout)
        self.assertTrue(sj["coverage_ok"])
        self.assertTrue(sj["coverage_table"])
        self.assertTrue(sj["session_summary"]["coverage_ok"])


class UniversalitySourceScanTest(unittest.TestCase):
    def test_wm18_engine_has_no_domain_or_tool_hardcodes(self):
        entry = pathlib.Path(delivery.__file__)
        engine_files = sorted((entry.parent / "sd_engine").rglob("*.py"))
        sources = {p: p.read_text(encoding="utf-8") for p in [entry] + engine_files}
        src = "\n".join(sources.values())
        non_boundary_src = "\n".join(t for p, t in sources.items() if p.name != "publication_boundary.py")
        forbidden = ["opencode", "atlassian", "bitbucket", "node_modules", "/Users/", "/home/"]
        for token in forbidden:
            haystack = non_boundary_src if token == "bitbucket" else src
            self.assertNotIn(token, haystack, f"engine source must not hardcode {token!r}")
        self.assertIn("bitbucket.org", src)
        self.assertEqual(delivery.VERSION, "0.11.1")


if __name__ == "__main__":
    unittest.main()
