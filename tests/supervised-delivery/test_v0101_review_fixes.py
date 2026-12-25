"""Offline regression tests for v0.10.1 external Round 1 review fixes (Kimi, pi, pi-muse)."""
import copy
import hashlib
import json
import os
import pathlib
import shutil
import subprocess
import sys
import tempfile
import unittest
import unittest.mock

from test_supervised_delivery import Fixture, delivery
from test_v010_discovery_scope import WorkspaceFixture, make_git_repo, run_git
import test_v010_direct_execution as ws_direct


class BaselineAndQuarantineFixesTest(unittest.TestCase):
    def setUp(self):
        patch = unittest.mock.patch.dict(os.environ, {"SUPERVISED_DELIVERY_OFFLINE_FAKE": "1"})
        patch.start()
        self.addCleanup(patch.stop)
        self.tmp = pathlib.Path(tempfile.mkdtemp(prefix="sd-v0101-bq-"))
        self.addCleanup(shutil.rmtree, self.tmp, True)
        self.ws = self.tmp / "ws"
        self.state_dir = self.tmp / "state"
        self.ws.mkdir()
        self.state_dir.mkdir()

    def unit_instance(self, scope_repos):
        w = object.__new__(delivery.WorkspaceDelivery)
        w.state_dir = str(self.state_dir)
        w.workspace_root = str(self.ws)
        w.baseline_path = str(self.state_dir / "baseline.json")
        w.baseline = {}
        w._repo_exclusions_cache = {}
        w.state = {"scope": {"repos": copy.deepcopy(scope_repos)}, "workspace_root": str(self.ws),
                   "repo_progress": {}}
        w.contract = {"workspace_config": delivery.validate_workspace_config({}, check_ids=["check-a"])}
        w.save = lambda *a, **k: None
        w.event = lambda *a, **k: None
        return w

    def test_large_pre_dirty_tracked_file_backed_up_and_restored_not_head(self):
        repo = make_git_repo(self.ws, "svc-a")
        big_rel = "src/big.txt"
        head_bytes = b"H" * (17 * 1024 * 1024) + b"\n"
        dirty_bytes = b"D" * (17 * 1024 * 1024) + b" owner dirty tail\n"
        (repo / big_rel).parent.mkdir(parents=True, exist_ok=True)
        (repo / big_rel).write_bytes(head_bytes)
        run_git(repo, "add", big_rel)
        run_git(repo, "-c", "user.name=t", "-c", "user.email=t@example.invalid", "commit", "-qm", "add big")
        (repo / big_rel).write_bytes(dirty_bytes)
        untracked_rel = "src/untracked-big.txt"
        untracked_bytes = b"U" * (17 * 1024 * 1024) + b" untracked tail\n"
        (repo / untracked_rel).write_bytes(untracked_bytes)

        entry = {"repo": "svc-a", "allowed_writes": ["src/a.txt"], "base_branch": "main",
                 "expected_branch": "main", "checks": ["check-a"]}
        w = self.unit_instance([entry])
        w._baseline_repo(entry)
        meta = w.state["repo_baselines_meta"]["svc-a"]
        self.assertIn(big_rel, meta["backed_up_paths"])
        self.assertIn(untracked_rel, meta["backed_up_paths"])
        self.assertEqual(w._baseline_bytes_for("svc-a", big_rel), dirty_bytes)
        self.assertEqual(w._baseline_bytes_for("svc-a", untracked_rel), untracked_bytes)

        (repo / big_rel).write_bytes(b"CLOBBERED BY EXECUTOR\n")
        os.remove(repo / untracked_rel)
        blob_path = self.state_dir / "baseline-blobs" / w._repo_slug("svc-a") / big_rel
        self.assertEqual(blob_path.stat().st_mode & 0o777, 0o600)
        w._restore_repo_baseline_paths("svc-a", [big_rel, untracked_rel],
                                       str(self.state_dir / "quarantine-test"))
        self.assertEqual((repo / big_rel).read_bytes(), dirty_bytes)
        self.assertEqual((repo / untracked_rel).read_bytes(), untracked_bytes)

        os.remove(blob_path)
        with self.assertRaises(delivery.DeliveryError):
            w._baseline_bytes_for("svc-a", big_rel)

    def test_deleted_baseline_dir_and_new_empty_dir_quarantine_recover_without_error(self):
        repo = make_git_repo(self.ws, "svc-a")
        (repo / "legacy").mkdir()
        (repo / "legacy/a.txt").write_text("committed a\n")
        (repo / "legacy/b.txt").write_text("committed b\n")
        run_git(repo, "add", "legacy")
        run_git(repo, "-c", "user.name=t", "-c", "user.email=t@example.invalid", "commit", "-qm", "legacy")
        (repo / "legacy/owner-note.txt").write_text("owner untracked note\n")
        entry = {"repo": "svc-a", "allowed_writes": ["src/**"], "base_branch": "main",
                 "expected_branch": "main", "checks": ["check-a"]}
        w = self.unit_instance([entry])
        w._baseline_repo(entry)

        shutil.rmtree(repo / "legacy")
        (repo / "brandnew/sub").mkdir(parents=True)
        (repo / "brandnew/sub/rogue.txt").write_text("rogue\n")
        (repo / "src/ok.txt").write_text("allowed change\n")

        reports = w.enforce_scope_and_quarantine("executor")
        self.assertTrue(reports)
        self.assertEqual((repo / "legacy/a.txt").read_text(), "committed a\n")
        self.assertEqual((repo / "legacy/b.txt").read_text(), "committed b\n")
        self.assertEqual((repo / "legacy/owner-note.txt").read_text(), "owner untracked note\n")
        self.assertFalse((repo / "brandnew").exists(), "new out-of-scope dir must be fully quarantined")
        self.assertEqual((repo / "src/ok.txt").read_text(), "allowed change\n")

    def test_cross_repo_lane_isolation_blocks_writes_in_other_scope_repo(self):
        repo_a = make_git_repo(self.ws, "svc-a")
        repo_b = make_git_repo(self.ws, "svc-b")
        entries = [
            {"repo": "svc-a", "allowed_writes": ["src/**"], "base_branch": "main", "expected_branch": "main", "checks": ["check-a"]},
            {"repo": "svc-b", "allowed_writes": ["src/**"], "base_branch": "main", "expected_branch": "main", "checks": ["check-a"]},
        ]
        w = self.unit_instance(entries)
        for e in entries:
            w._baseline_repo(e)
        guard = w._prepare_turn_isolation_guard(["svc-a"])

        (repo_b / "src/unrequested.py").write_text("written by svc-a lane\n")
        (repo_b / "src/base.txt").write_text("svc-b base clobbered by svc-a lane\n")
        (repo_a / "src/a.txt").write_text("A\n")
        reports = w.enforce_scope_and_quarantine("executor", turn_guard=guard)
        self.assertTrue(reports)
        self.assertFalse((repo_b / "src/unrequested.py").exists())
        self.assertEqual((repo_b / "src/base.txt").read_text(), "base line 1\nbase line 2\n")
        self.assertEqual((repo_a / "src/a.txt").read_text(), "A\n")


class SourcesAndPathFixesTest(unittest.TestCase):
    def setUp(self):
        patch = unittest.mock.patch.dict(os.environ, {"SUPERVISED_DELIVERY_OFFLINE_FAKE": "1"})
        patch.start()
        self.addCleanup(patch.stop)
        self.tmp = pathlib.Path(tempfile.mkdtemp(prefix="sd-v0101-src-"))
        self.addCleanup(shutil.rmtree, self.tmp, True)

    def test_command_cwd_and_source_max_bytes_and_local_caps(self):
        sub = self.tmp / "fetcher"
        sub.mkdir()
        (sub / "payload.txt").write_text("from subdir cwd\n")
        entries = delivery.validate_sources([{
            "kind": "command", "id": "cmd-cwd", "cwd": "fetcher", "source_max_bytes": 1024,
            "command": [sys.executable, "-c", "import sys; sys.stdout.write(open('payload.txt').read())"],
        }], str(self.tmp))
        self.assertEqual(entries[0]["max_output_bytes"], 1024)
        self.assertEqual(entries[0]["cwd"], "fetcher")
        sdir = self.tmp / "state-cmd"
        specs, _ = delivery.ingest_sources(entries, str(self.tmp), str(sdir),
                                           [delivery.canonical_source_action(entries[0])])
        self.assertEqual(specs[0]["content"], "from subdir cwd\n")
        no_cwd = delivery.validate_sources([{
            "kind": "command", "id": "cmd-plain",
            "command": [sys.executable, "-c", "print('ok')"],
        }], str(self.tmp))
        self.assertEqual(no_cwd[0]["max_output_bytes"], 1024 * 1024)
        self.assertNotIn("cwd", delivery.canonical_source_action(no_cwd[0]))
        self.assertNotEqual(delivery.canonical_source_action(entries[0]),
                            delivery.canonical_source_action(dict(entries[0], cwd="other")))

        for bad in ({"kind": "command", "id": "c1", "command": ["true"], "cwd": "../outside"},
                    {"kind": "command", "id": "c2", "command": ["true"], "source_max_bytes": 5 * 1024 * 1024},
                    {"kind": "local_files", "paths": ["x"], "max_file_bytes": 600 * 1024},
                    {"kind": "local_files", "paths": ["x"], "max_total_bytes": 300 * 1024}):
            with self.subTest(bad=bad), self.assertRaises(delivery.ContractError):
                delivery.validate_sources([bad], str(self.tmp))

    def test_mcp_bridge_state_dir_relative_secret_reject_and_atomic_snapshot(self):
        sdir = self.tmp / "state"
        cdir = self.tmp / "cdir"
        sdir.mkdir()
        cdir.mkdir()
        (sdir / "bridge.json").write_text("bridge content from state dir\n")
        entries = delivery.validate_sources([{"kind": "mcp_bridge", "id": "b-rel", "input_file": "bridge.json"}],
                                            str(cdir))
        specs, _ = delivery.ingest_sources(entries, str(cdir), str(sdir), [])
        self.assertEqual(specs[0]["content"], "bridge content from state dir\n")
        snap = pathlib.Path(specs[0]["path"])
        self.assertEqual(snap.stat().st_mode & 0o777, 0o600)
        self.assertFalse(list(snap.parent.glob(".state-*")), "atomic temp files must be renamed cleanly")

        (sdir / ".env").write_text("LOCAL_VALUE=not-a-process-secret\n")
        dotenv_entry = delivery.validate_sources([{"kind": "mcp_bridge", "id": "b-env", "input_file": ".env"}],
                                                 str(cdir))
        with self.assertRaises(delivery.ContractError):
            delivery.ingest_sources(dotenv_entry, str(cdir), str(sdir), [])

    def test_legacy_sources_ingested_into_prompts_and_refresh_action_supported(self):
        fixture = Fixture()
        self.addCleanup(fixture.close)
        spec_file = fixture.directory / "extra-spec.md"
        spec_file.write_text("Extra adapter spec sentence unique 4242.\n")
        fixture.contract["sources"] = [{"kind": "local_files", "id": "leg-src", "paths": [str(spec_file)]}]
        fixture.write_contract()
        run = fixture.run(FAKE_START_CORRECT="1")
        self.assertEqual(run.returncode, 0, run.stdout + run.stderr)
        saved = json.loads((fixture.state / "state.json").read_text())
        self.assertTrue(any("Extra adapter spec sentence unique 4242." in s["content"]
                            for s in saved["spec_sources"]))
        self.assertTrue(any(r.get("source_id") == "leg-src" for r in saved["spec_source_records"]))
        with unittest.mock.patch.dict(os.environ, fixture.environment()):
            inst = delivery.make_delivery(str(fixture.contract_path), str(fixture.state))
            inst.initialize()
            controller_contract = json.dumps(inst.role_contract("controller"))
            exec_context_text = inst.executor_context_text()
        self.assertIn("Extra adapter spec sentence unique 4242.", controller_contract)
        self.assertIn("Extra adapter spec sentence unique 4242.", exec_context_text)

    def test_legacy_refresh_sources_action_and_records_consistency(self):
        fixture = Fixture()
        self.addCleanup(fixture.close)
        spec_file = fixture.directory / "refresh-spec.md"
        spec_file.write_text("first version text\n")
        fixture.contract["sources"] = [{"kind": "local_files", "id": "ref-local", "paths": [str(spec_file)]}]
        fixture.write_contract()
        sdir = fixture.directory / "synthetic-state"
        sdir.mkdir()
        shutil.copyfile(fixture.contract_path, sdir / "contract.json")
        state = {"status": "ready", "phase": "plan", "spec_version": 1, "contract_path": str(fixture.contract_path),
                 "contract_sha256": hashlib.sha256(fixture.contract_path.read_bytes()).hexdigest(),
                 "spec_sources": [], "spec_source_records": [], "intents": []}
        (sdir / "state.json").write_text(json.dumps(state))
        dry = delivery.refresh_sources_action(str(sdir))
        self.assertTrue(dry["dry_run"])
        spec_file.write_text("second version text updated\n")
        applied = delivery.refresh_sources_action(str(sdir), confirm_sha256=dry["refresh_sha256"])
        self.assertTrue(applied["applied"])
        saved = json.loads((sdir / "state.json").read_text())
        self.assertEqual(saved["spec_version"], 2)
        self.assertTrue(any("second version text updated" in s["content"] for s in saved["spec_sources"]))
        self.assertTrue(saved["spec_source_records"])

    def test_relative_workspace_root_and_bridge_file_inside_state_dir_e2e(self):
        fixture = WorkspaceFixture()
        self.addCleanup(fixture.close)
        ws_rel = os.path.relpath(str(fixture.workspace), str(fixture.directory))
        fixture.contract["workspace_root"] = ws_rel
        local_rel = os.path.relpath(str(fixture.spec_file), str(fixture.directory))
        fixture.contract["sources"] = [
            {"kind": "local_files", "id": "rel-local", "paths": [local_rel]},
            {"kind": "mcp_bridge", "id": "rel-mcp", "input_file": "bridge-in.json"},
        ]
        fixture.state.mkdir()
        (fixture.state / "bridge-in.json").write_text("bridge payload inside state dir\n")
        fixture.write_contract()

        v = fixture.validate()
        self.assertEqual(v.returncode, 0, v.stdout + v.stderr)
        doc = ws_direct.DirectWorkspaceCase.discovery_doc(
            fixture, [{"repo": "svc-a", "checks": ["check-a"]}], extra_not_required=["svc-b"])
        run1 = fixture.run(FAKE_DISCOVERY_SEQUENCE_JSON=json.dumps([doc]))
        self.assertEqual(run1.returncode, 5, run1.stdout + run1.stderr)
        saved = fixture.saved()
        self.assertEqual(saved["phase"], "awaiting_scope")
        self.assertTrue(any("bridge payload inside state dir" in s["content"] for s in saved["spec_sources"]))

        scope_file = fixture.directory / "scope-rel.json"
        scope_file.write_text(json.dumps({
            "repos": [{"repo": "svc-a", "allowed_writes": ["src/**"], "checks": ["check-a"], "base_branch": "main"}],
        }))
        dry = fixture.approve_scope(scope_file)
        self.assertEqual(dry.returncode, 0, dry.stdout + dry.stderr)

    def test_rfc_small_unit_invariants_auth_rebaseline_and_repo_dod_coverage(self):
        fx = Fixture()
        self.addCleanup(fx.close)
        contract = copy.deepcopy(fx.contract)
        contract["definition_of_done"]["checks"][0]["external_call"] = False
        contract["definition_of_done"]["checks"][0]["env"] = {"JAVA_HOME": "/opt/test-jdk"}
        contract["definition_of_done"]["checks"][0]["command"] = ["python3", "-c", "print('ok')"]
        with self.assertRaises(delivery.ContractError):
            delivery.validate_contract(contract, enforce_reviewer_floor=False)
        env_action = delivery.canonical_check_action(contract["definition_of_done"]["checks"][0])
        contract["authorized_external_actions"].append(env_action)
        validated = delivery.validate_contract(contract, enforce_reviewer_floor=False)
        self.assertIn(env_action, validated["authorized_external_actions"])

        drift_state = {"phase": "executor", "status": "awaiting_owner",
                       "pending_owner_action": {"kind": "head_drift"}, "scope": {"repos": [{"repo": "svc-a"}]}}
        self.assertFalse(delivery._scope_eligible(drift_state, expansion=False, rebaseline=False))
        self.assertTrue(delivery._scope_eligible(drift_state, expansion=False, rebaseline=True))

        inv = [{"path": "svc-a", "branch": "main"}]
        state = {"scope": {"repos": [{"repo": "svc-a", "checks": ["check-a"]}]},
                 "coverage_notes": {}, "spec_item_coverage": []}
        cur = {"svc-a/src/a.txt": {"type": "file", "sha256": "new"}}
        base_snap = {}
        cur_hashes = {"svc-a": "cur-hash"}
        green_a = {"exit_code": 0, "repo_tree_hashes": dict(cur_hashes)}
        latest_only_a = {"check-a": green_a}
        cov_missing = delivery.compute_workspace_coverage(
            state, str(fx.directory), inv, base_snap, cur, cur_hashes, latest_only_a, [], [],
            required_dod_checks=[{"id": "check-a"}, {"id": "global-extra", "repo": "svc-a"}])
        self.assertFalse(cov_missing["ok"])
        self.assertTrue(any("global-extra" in e for e in cov_missing["errors"]))
        latest_both = {"check-a": green_a, "global-extra": dict(green_a)}
        cov_ok = delivery.compute_workspace_coverage(
            state, str(fx.directory), inv, base_snap, cur, cur_hashes, latest_both, [], [],
            required_dod_checks=[{"id": "check-a"}, {"id": "global-extra", "repo": "svc-a"}])
        self.assertTrue(cov_ok["ok"], cov_ok["errors"])

    def test_clean_environment_extra_env_overrides_home_and_reserved_values(self):
        env = delivery.clean_environment(home="/tmp/internal-home", extra_env={
            "JAVA_HOME": "/jdk-ok", "HOME": "/custom-home", "XDG_CONFIG_HOME": "/custom-xdg",
        })
        self.assertEqual(env["JAVA_HOME"], "/jdk-ok")
        self.assertEqual(env["HOME"], "/custom-home")
        self.assertEqual(env["XDG_CONFIG_HOME"], "/custom-xdg")


class InventoryAndContractFixesTest(unittest.TestCase):
    def setUp(self):
        patch = unittest.mock.patch.dict(os.environ, {"SUPERVISED_DELIVERY_OFFLINE_FAKE": "1"})
        patch.start()
        self.addCleanup(patch.stop)
        self.tmp = pathlib.Path(tempfile.mkdtemp(prefix="sd-v0101-inv-"))
        self.addCleanup(shutil.rmtree, self.tmp, True)
        self.ws = self.tmp / "ws"
        self.ws.mkdir()

    def test_rfc_workspace_config_keys_depth3_exclusions_and_gitfile_worktree(self):
        cfg = delivery.validate_workspace_config({
            "max_scan_depth": 3, "exclude_dirs": ["vendor"], "excluded_repos": ["dead-repo"],
            "source_max_bytes": 1048576,
        })
        self.assertEqual(cfg["max_scan_depth"], 3)
        self.assertEqual(cfg["repo_scan_depth"], 3)
        default_cfg = delivery.validate_workspace_config({})
        self.assertEqual(default_cfg["max_scan_depth"], 3)

        make_git_repo(self.ws, "group/sub/repo-deep")
        make_git_repo(self.ws / "vendor", "bad-vendor")
        make_git_repo(self.ws, "dead-repo")
        base = make_git_repo(self.tmp / "outside-base", "origin-repo")
        wt_path = self.ws / "linked-wt"
        run_git(base, "worktree", "add", "-q", "-b", "wt-feature", str(wt_path))
        self.assertTrue((wt_path / ".git").is_file(), "git worktree add must create a .git gitfile")

        inv = delivery.scan_workspace_inventory(str(self.ws), cfg["max_scan_depth"], cfg)
        paths = [e["path"] for e in inv]
        self.assertIn("group/sub/repo-deep", paths)
        self.assertNotIn("vendor/bad-vendor", paths)
        self.assertIn("linked-wt", paths)
        self.assertIn("dead-repo", paths)
        self.assertTrue(next(e for e in inv if e["path"] == "dead-repo")["excluded"])
        self.assertFalse(next(e for e in inv if e["path"] == "linked-wt")["excluded"])

    def test_impact_map_optional_fields_evidence_dot_prefix_excluded_and_scope_closure(self):
        ws = self.ws
        make_git_repo(ws, "svc-a")
        dead = make_git_repo(ws, "dead-repo")
        (dead / ".github/workflows").mkdir(parents=True)
        (dead / ".github/workflows/x.yml").write_text("jobs: ok\n")
        (ws / "svc-a/.github/workflows").mkdir(parents=True)
        (ws / "svc-a/.github/workflows/build.yml").write_text("jobs: build\n")
        ws_cfg = delivery.validate_workspace_config({"excluded_repos": ["dead-repo"]}, check_ids=["check-a"])
        inv = delivery.scan_workspace_inventory(str(ws), 3, ws_cfg)
        self.assertTrue(next(e for e in inv if e["path"] == "dead-repo")["excluded"])

        ev_dot = delivery.verify_evidence_item(
            {"path": "./.github/workflows/build.yml", "repo": "svc-a", "line": 1}, str(ws), inv, "svc-a")
        self.assertIn(".github/workflows/build.yml", ev_dot["path"])

        with self.assertRaises(delivery.ContractError):
            delivery.verify_evidence_item(
                {"path": ".github/workflows/x.yml", "repo": "dead-repo"}, str(ws), inv, "svc-a",
                workspace_config=ws_cfg)

        doc = {"repos": [
            {"repo": "svc-a", "disposition": "change", "reason": "edit a",
             "evidence": [{"path": "src/base.txt"}], "allowed_writes": ["src/**"], "depends_on": ["dead-repo"]},
            {"repo": "dead-repo", "disposition": "not_required", "reason": "excluded, keep as is",
             "evidence": [{"path": "src/base.txt", "repo": "svc-a"}]},
        ]}
        good = delivery.validate_impact_map(doc, str(ws), inv, ws_cfg, ["check-a"])
        change_row = next(r for r in good["repos"] if r["repo"] == "svc-a")
        self.assertEqual(change_row["checks"], ["check-a"])
        w = object.__new__(delivery.WorkspaceDelivery)
        w.contract = {"workspace_config": ws_cfg}
        sug = w.suggested_scope_from_impact(good)
        self.assertEqual(sug["repos"][0]["depends_on"], [])
        state_view = {"workspace_root": str(ws), "scope_version": 0, "spec_version": 1, "impact_map": good}
        built = delivery.build_normalized_scope(sug, state_view, inv, ws_cfg, ["check-a"])
        self.assertEqual(built["scope"]["repos"][0]["expected_branch"], "main")
        self.assertEqual(built["scope"]["repos"][0]["base_branch"], "main")

    def test_require_assumptions_rejects_bare_strings_and_digest_binds_coverage_notes(self):
        ws = self.ws
        make_git_repo(ws, "svc-a")
        inv = delivery.scan_workspace_inventory(str(ws), 1, {})
        ws_cfg = delivery.validate_workspace_config({}, check_ids=["check-a"])
        state = {"workspace_root": str(ws), "scope_version": 0, "spec_version": 1,
                 "spec_gaps": [{"question": "Which timeout?"}]}
        base = {"repos": [{"repo": "svc-a", "allowed_writes": ["src/**"], "checks": ["check-a"]}],
                "spec_gap_policy": "require_assumptions", "assumptions": ["Which timeout?"]}
        with self.assertRaises(delivery.ContractError):
            delivery.build_normalized_scope(base, state, inv, ws_cfg, ["check-a"])
        base["assumptions"] = [{"question": "Which timeout?", "answer": "30 seconds"}]
        b1 = delivery.build_normalized_scope(base, state, inv, ws_cfg, ["check-a"])
        base["coverage_notes"] = {"svc-a": {"reason": "note text", "evidence": [{"path": "src/base.txt"}]}}
        b2 = delivery.build_normalized_scope(base, state, inv, ws_cfg, ["check-a"])
        self.assertNotEqual(b1["scope_sha256"], b2["scope_sha256"])


class DriftScopeAndExpansionFixesTest(unittest.TestCase):
    def setUp(self):
        self.f = WorkspaceFixture()
        self.addCleanup(self.f.close)

    def test_drift_scope_owner_stop_exit5_preserves_awaiting_owner_status(self):
        helper = ws_direct.DirectWorkspaceCase(
            methodName="test_wm14_scope_expansion_stop_approve_and_resume")
        helper.f = self.f
        doc = helper.discovery_doc([{"repo": "svc-a", "checks": ["check-a"]}], extra_not_required=["svc-b"])
        helper.run_phase1_and_approve(doc)
        helper.make_branch(self.f.repo_a, "feature/DEMO-1")

        with unittest.mock.patch.dict(os.environ, self.f.env()):
            instance = delivery.make_delivery(str(self.f.contract_path), str(self.f.state))
            instance.initialize()
            self.assertIsNone(instance.phase_preflight_scope())
        run_git(self.f.repo_a, "checkout", "-q", "-b", "owner-switched-branch")
        with unittest.mock.patch.dict(os.environ, self.f.env()):
            self.assertTrue(instance.check_scope_drift_or_stop())
            self.assertEqual(instance.state["pending_owner_action"]["kind"], "branch_required")
            with self.assertRaises(delivery.ScopeOwnerStop):
                instance.guard_git()

        self.assertEqual(instance.state["status"], "awaiting_owner")
        with unittest.mock.patch.dict(os.environ, self.f.env()):
            instance2 = delivery.make_delivery(str(self.f.contract_path), str(self.f.state))
            with unittest.mock.patch.object(instance2, "initialize", return_value=None):
                def boom():
                    raise delivery.ScopeOwnerStop("stop")
                with unittest.mock.patch.object(instance2, "run_state_machine", side_effect=boom):
                    with self.assertRaises(delivery.ScopeOwnerStop) as ctx:
                        instance2.run()
        self.assertEqual(ctx.exception.exit_code, 5)
        saved = json.loads((self.f.state / "state.json").read_text())
        self.assertEqual(saved["status"], "awaiting_owner")

    def test_scope_expansion_marker_verification_and_rfc_cli_request_binding(self):
        f = self.f
        helper = ws_direct.DirectWorkspaceCase(
            methodName="test_wm14_scope_expansion_stop_approve_and_resume")
        helper.f = f
        repo_c = helper.add_repo("svc-c", "c")
        doc = helper.discovery_doc([{"repo": "svc-a", "checks": ["check-a"]}],
                                   extra_not_required=["svc-b", "svc-c"])
        helper.run_phase1_and_approve(doc, required_coverage=["svc-a", "svc-b", "svc-c"])
        helper.make_branch(f.repo_a, "feature/DEMO-1")
        marker = [{"repo": "svc-c", "evidence_file": "src/base.txt", "line": 1, "symbol": "base line 1",
                   "expected_branch": "feature/DEMO-1", "base_branch": "main",
                   "reason": "Consumer needs update"}]
        bad_line_marker = [{"repo": "svc-c", "evidence_file": "src/base.txt", "line": 999,
                            "symbol": "NO_SUCH", "reason": "Bad line"}]
        in_scope_marker = [{"repo": "svc-a", "evidence_file": "README.md", "line": 1, "reason": "In scope"}]
        (f.repo_a / "README.md").write_text("readme\n")
        marker_item_text = "\n".join("SCOPE_EXPANSION_REQUEST: " + json.dumps(m)
                                     for m in (bad_line_marker, in_scope_marker, marker))
        script = {"svc-a": {"turns": [{"write": {"src/a.txt": "A\n"}}]}}
        run1 = f.run(FAKE_WS_SCRIPT_JSON=json.dumps(script), FAKE_EXECUTOR_FINAL_EXTRA_LINES=marker_item_text)
        self.assertEqual(run1.returncode, 5, run1.stdout + run1.stderr)
        saved1 = f.saved()
        pend = saved1["pending_owner_action"]
        self.assertEqual(pend["kind"], "scope_expansion")
        self.assertEqual(len(pend["candidates"]), 1, "only verified out-of-scope marker with valid line accepted")
        self.assertTrue(pend.get("request_id"))

        helper.make_branch(repo_c, "feature/DEMO-1")
        delta_path = f.directory / "delta.json"
        delta_path.write_text(json.dumps({
            "repos": [{"repo": "svc-c", "expected_branch": "feature/DEMO-1", "base_branch": "main",
                       "allowed_writes": ["src/**"], "checks": ["check-c"], "depends_on": []}],
        }))

        def expand_cli(*extra):
            return subprocess.run([sys.executable, str(delivery.__file__), "approve-scope-expansion",
                                   "--state-dir", str(f.state), "--json"] + list(extra),
                                  capture_output=True, text=True, env=f.env(), timeout=30)

        wrong_id = expand_cli("--delta-file", str(delta_path), "--request-id", "exp-wrong", "--dry-run")
        self.assertEqual(wrong_id.returncode, 2, wrong_id.stdout + wrong_id.stderr)

        dry = expand_cli("--delta-file", str(delta_path), "--request-id", pend["request_id"], "--dry-run")
        self.assertEqual(dry.returncode, 0, dry.stdout + dry.stderr)
        dj = json.loads(dry.stdout)
        self.assertEqual(dj["request_id"], pend["request_id"])
        self.assertTrue(dj["request_sha256"])

        applied = expand_cli("--delta-file", str(delta_path), "--request-id", pend["request_id"],
                             "--confirm-request-sha256", dj["request_sha256"])
        self.assertEqual(applied.returncode, 0, applied.stdout + applied.stderr)
        replay = expand_cli("--delta-file", str(delta_path), "--request-id", pend["request_id"],
                            "--confirm-request-sha256", dj["request_sha256"])
        self.assertEqual(replay.returncode, 2, "replaying the same expansion after apply must fail closed")


class Phase3AndMiscFixesTest(unittest.TestCase):
    setUp = ws_direct.DirectWorkspaceCase.setUp
    add_repo = ws_direct.DirectWorkspaceCase.add_repo
    discovery_doc = ws_direct.DirectWorkspaceCase.discovery_doc
    run_phase1_and_approve = ws_direct.DirectWorkspaceCase.run_phase1_and_approve
    make_branch = ws_direct.DirectWorkspaceCase.make_branch

    def test_review_reopen_cap2_keeps_single_attempt_increment_and_repair_review(self):
        f = self.f
        doc = self.discovery_doc([{"repo": "svc-a", "checks": ["check-a"]}], extra_not_required=["svc-b"])
        f.contract["budgets"]["max_attempts_per_checkpoint"] = 2
        f.write_contract()
        self.run_phase1_and_approve(doc)
        self.make_branch(f.repo_a, "feature/DEMO-1")
        script = {"svc-a": {"turns": [{"write": {"src/a.txt": "A\n"}}]}}
        seq = {"rev-one": ["reject", "pass"], "rev-two": ["pass", "pass"]}
        run = f.run(FAKE_WS_SCRIPT_JSON=json.dumps(script), FAKE_REVIEWER_SEQUENCE_JSON=json.dumps(seq),
                    FAKE_REVIEWER_FILE_OVERRIDE="svc-a/src/a.txt:1",
                    FAKE_EXECUTOR_COUNTER_FILE="src/churn.txt")
        self.assertEqual(run.returncode, 0, run.stdout + run.stderr)
        self.assertEqual(len(f.calls("executor")), 2)
        evidences = [json.loads(p.read_text()) for p in f.state.rglob("evidence-*.json")]
        reviewed = [e for e in evidences if e.get("reviews") and e.get("attempt") == 2]
        self.assertTrue(reviewed, "re-review must run on attempt 2, not attempt 3")
        self.assertTrue(any(e.get("repair_review") for e in reviewed), "repair_review must survive targeted correction")

        f2 = WorkspaceFixture()
        self.addCleanup(f2.close)
        helper2 = ws_direct.DirectWorkspaceCase(
            methodName="test_wm14_scope_expansion_stop_approve_and_resume")
        helper2.f = f2
        doc2 = helper2.discovery_doc([{"repo": "svc-a", "checks": ["check-a"]}], extra_not_required=["svc-b"])
        f2.contract["budgets"]["max_attempts_per_checkpoint"] = 2
        f2.write_contract()
        helper2.run_phase1_and_approve(doc2)
        helper2.make_branch(f2.repo_a, "feature/DEMO-1")
        seq2 = {"rev-one": ["reject", "reject"], "rev-two": ["pass", "reject"]}
        run2 = f2.run(FAKE_WS_SCRIPT_JSON=json.dumps(script), FAKE_REVIEWER_SEQUENCE_JSON=json.dumps(seq2),
                      FAKE_REVIEWER_FILE_OVERRIDE="svc-a/src/a.txt:1",
                      FAKE_EXECUTOR_COUNTER_FILE="src/churn.txt")
        self.assertEqual(run2.returncode, 5, run2.stdout + run2.stderr)
        saved2 = f2.saved()
        self.assertEqual(saved2["status"], "blocked_budget")
        self.assertEqual(saved2["pending_owner_action"]["kind"], "budget_amendment")
        self.assertEqual(saved2["pending_owner_action"]["budget"], "max_attempts_per_checkpoint")

    def test_codex_reviewer_non_git_workspace_adds_skip_flag_and_doctor_optional_controller(self):
        f = self.f
        doc = self.discovery_doc([{"repo": "svc-a", "checks": ["check-a"]}], extra_not_required=["svc-b"])
        self.run_phase1_and_approve(doc)
        self.make_branch(f.repo_a, "feature/DEMO-1")
        run = f.run(FAKE_WS_SCRIPT_JSON=json.dumps({"svc-a": {"turns": [{"write": {"src/a.txt": "A\n"}}]}}))
        self.assertEqual(run.returncode, 0, run.stdout + run.stderr)
        self.assertFalse((f.workspace / ".git").exists(), "fixture workspace_root is non-git")
        rev_calls = f.calls("reviewer")
        self.assertTrue(rev_calls)
        self.assertTrue(all("--skip-git-repo-check" in c["argv"] for c in rev_calls))

        doctor = subprocess.run([sys.executable, str(delivery.__file__), "doctor",
                                 "--state-dir", str(f.state), "--json"],
                                capture_output=True, text=True, env=f.env(), timeout=30)
        self.assertEqual(doctor.returncode, 0, doctor.stdout + doctor.stderr)
        roles = json.loads(doctor.stdout)["roles"]
        self.assertTrue(any(r["kind"] == "controller" for r in roles))
        self.assertTrue(any(r["kind"] == "executor" for r in roles))

    def test_phase_evaluate_blocks_deterministic_violations_missing_artifacts_and_tamper(self):
        f = self.f
        instance = object.__new__(delivery.WorkspaceDelivery)
        tmp = pathlib.Path(tempfile.mkdtemp(prefix="sd-eval-"))
        self.addCleanup(shutil.rmtree, tmp, True)
        ev_dir = tmp / "att"
        ev_dir.mkdir()
        ev_file = ev_dir / "evidence-01.json"
        ev_file.write_text("{}")
        ev_rel = str(ev_file.relative_to(tmp))
        tree_snap = {"svc-a/src/a.txt": {"type": "file", "sha256": "1"}}
        cur_hash = hashlib.sha256(delivery.json_text(tree_snap).encode("utf-8")).hexdigest()
        active = {
            "number": 1, "evidence": ev_rel, "evidence_sha256": delivery.sha256_file(str(ev_file)),
            "evidence_tree_sha256": cur_hash, "checks": [{"id": "c1", "exit_code": 0, "repo_tree_hashes": {}}],
            "check_ids": ["c1"], "reviews": [{"id": "r1", "exit_code": 0, "verdict": {"verdict": "pass"}}],
            "artifacts": [], "required_change_failures": [], "deterministic_review_violations": [],
        }
        instance.baseline = {}
        instance.state = {"active_attempt": active, "inventory": [], "check_results_latest": {},
                          "scope": {"repos": [{"repo": "svc-a", "checks": ["c1"]}]}}
        instance.contract = {"reviewers": [{"id": "r1"}], "deterministic_review": {"forbidden_strings": []},
                             "definition_of_done": {"checks": []},
                             "workspace_config": {"required_coverage_repos": [],
                                                  "required_coverage_spec_items": []}}
        instance.state_dir = str(tmp)
        instance.workspace_root = str(tmp)
        instance.snapshot_for = lambda *a, **k: tree_snap
        instance._repo_snapshot = lambda *a, **k: tree_snap
        instance.repo_tree_hashes_map = lambda: {}
        instance.verify_evidence_logs = lambda ev: None
        instance.save = lambda *a, **k: None
        instance.event = lambda *a, **k: None
        checkpoint = {"number": 1}
        with unittest.mock.patch("sd_engine.scope.compute_workspace_coverage", return_value={"ok": True, "errors": [], "rows": []}):
            with unittest.mock.patch("sd_engine.evidence.evaluate_deterministic_review", return_value=["forbidden found"]):
                with unittest.mock.patch.object(instance, "reject_workspace_attempt") as rej, \
                        unittest.mock.patch.object(instance, "finish_workspace_completed") as fin:
                    instance.phase_evaluate(checkpoint)
                    self.assertTrue(rej.called)
                    self.assertFalse(fin.called)
            active["deterministic_review_violations"] = []
            with unittest.mock.patch("sd_engine.evidence.evaluate_deterministic_review", return_value=[]):
                with unittest.mock.patch.object(instance, "reject_workspace_attempt") as rej, \
                        unittest.mock.patch.object(instance, "finish_workspace_completed") as fin:
                    instance.phase_evaluate(checkpoint)
                    self.assertTrue(fin.called)

        ev_file.write_text('{"tampered": true}')
        with self.assertRaises(delivery.DeliveryError):
            instance.phase_evaluate(checkpoint)

    def test_prepared_lane_crash_resume_requires_reconcile_and_recovers_process_json(self):
        f = self.f
        doc = self.discovery_doc([{"repo": "svc-a", "checks": ["check-a"]}], extra_not_required=["svc-b"])
        self.run_phase1_and_approve(doc)
        self.make_branch(f.repo_a, "feature/DEMO-1")
        with unittest.mock.patch.dict(os.environ, f.env()):
            instance = delivery.make_delivery(str(f.contract_path), str(f.state))
            instance.initialize()
        state = instance.state
        repo_a = state["scope"]["repos"][0]
        lane_dir = "checkpoints/0099/attempt-01/repo-0"
        lane_abs = f.state / lane_dir
        lane_abs.mkdir(parents=True, exist_ok=True)
        (lane_abs / "prompt.txt").write_text("prompt")
        active = {
            "number": 1, "directory": lane_dir.rsplit("/", 1)[0], "target_repos": ["svc-a"],
            "verify_repos": ["svc-a"], "check_ids": ["check-a"], "lanes": [],
            "lanes_prepared": True, "lanes_finished": False, "final_stage": False,
        }
        lane = {"repo": "svc-a", "index": 0, "directory": lane_dir, "cwd": str(f.repo_a),
                "argv": ["python3", "-c", "pass"], "intent_id": "intent-1", "executor_log": lane_dir}
        active["lanes"] = [dict(lane)]
        (f.state / active["directory"] / "lanes-private.json").write_text(json.dumps([{"stdin_text": "", "aux_path": None}]))
        state["active_attempt"] = active
        state["intents"] = [{"intent_id": "intent-1", "directory": lane_dir, "kind": "executor", "status": "started"}]
        state["checkpoints"] = [{"number": 1, "repos": ["svc-a"], "checks": ["check-a"], "run_mode": "wave",
                                 "base_run_mode": "wave", "attempts": []}]
        state["phase"] = "executor"
        state["status"] = "running"

        with unittest.mock.patch.dict(os.environ, f.env()), \
                unittest.mock.patch.object(instance, "check_scope_drift_or_stop", return_value=False), \
                unittest.mock.patch.object(instance, "repo_tree_hashes_map", return_value={"svc-a": "h1"}), \
                unittest.mock.patch.object(instance, "save", return_value=None), \
                unittest.mock.patch.object(instance, "enforce_scope_and_quarantine", return_value=[]), \
                unittest.mock.patch.object(instance, "guard_git", return_value=None), \
                unittest.mock.patch.object(instance, "guard_secret_files", return_value=None), \
                unittest.mock.patch("sd_engine.process.run_process") as rp:
            with self.assertRaises(delivery.DeliveryError):
                instance.phase_executor_run()
            self.assertFalse(rp.called, "unresolved started lane must not be blindly rerun without reconciliation")

        (lane_abs / "process.json").write_text(json.dumps({
            "exit_code": 0, "stdout_sha256": "s", "stderr_sha256": "e",
            "executor_failure": None, "executor_session_id": None, "executor_response": {"result": "ok"},
        }))
        state["intents"][0]["status"] = "completed"
        with unittest.mock.patch.dict(os.environ, f.env()), \
                unittest.mock.patch.object(instance, "check_scope_drift_or_stop", return_value=False), \
                unittest.mock.patch.object(instance, "repo_tree_hashes_map", return_value={"svc-a": "h1"}), \
                unittest.mock.patch.object(instance, "save", return_value=None), \
                unittest.mock.patch.object(instance, "enforce_scope_and_quarantine", return_value=[]), \
                unittest.mock.patch.object(instance, "guard_git", return_value=None), \
                unittest.mock.patch.object(instance, "guard_secret_files", return_value=None), \
                unittest.mock.patch("sd_engine.process.run_process") as rp2:
            instance.phase_executor_run()
            self.assertFalse(rp2.called, "completed lane with persisted process.json must recover without re-running")
        self.assertTrue(state["active_attempt"]["lanes_finished"] or state["phase"] == "checks")

    def test_reviewer_turn_external_non_scope_change_recorded_without_failing(self):
        f = self.f
        doc = self.discovery_doc([{"repo": "svc-a", "checks": ["check-a"]}], extra_not_required=["svc-b"])
        self.run_phase1_and_approve(doc)
        self.make_branch(f.repo_a, "feature/DEMO-1")
        with unittest.mock.patch.dict(os.environ, f.env()):
            instance = delivery.make_delivery(str(f.contract_path), str(f.state))
            instance.initialize()
            before_files = instance.snapshot_for()
            instance.begin_read_only("reviewer rev-one", before_files)
            saved_before = json.loads((f.state / "read-only-before.json").read_text())
            self.assertFalse(saved_before["strict_all"], "v0.11 reviewer turns protect scope, external changes recorded")
            (f.repo_b / "src/reviewer-cross-repo.txt").write_text("reviewer cross write\n")
            instance.guard_unchanged(saved_before, "reviewer rev-one")
            instance.end_read_only()
            self.assertIn("svc-b", f.saved()["external_status_deltas"])

    def test_nested_scope_repo_baseline_diff_uses_longest_repo_prefix(self):
        repo = make_git_repo(self.f.workspace, "plain-group/nested-repo")
        f = self.f
        doc = {"summary": "nested", "repos": [{
            "repo": "plain-group/nested-repo", "disposition": "change", "reason": "nested edit",
            "evidence": [{"path": "src/base.txt", "line": 1}], "allowed_writes": ["src/**"],
            "expected_branch": "main", "base_branch": "main", "checks": ["check-nested"],
        }]}
        f.contract["definition_of_done"]["checks"].append({
            "id": "check-nested", "command": [sys.executable, "-c", "import pathlib,sys; sys.exit(0 if pathlib.Path('src/base.txt').is_file() else 1)"],
            "timeout_seconds": 10, "external_call": False, "max_calls": 20, "repo": "plain-group/nested-repo"})
        f.contract["workspace_config"]["repo_scan_depth"] = 2
        f.contract["workspace_config"]["max_scan_depth"] = 2
        f.contract["workspace_config"]["required_coverage_repos"] = ["plain-group/nested-repo"]
        f.write_contract()
        run1 = f.run(FAKE_DISCOVERY_SEQUENCE_JSON=json.dumps([doc]))
        self.assertEqual(run1.returncode, 5, run1.stdout + run1.stderr)
        scope_path = f.directory / "nested-scope.json"
        scope_path.write_text(json.dumps({"repos": [{
            "repo": "plain-group/nested-repo", "allowed_writes": ["src/**"], "checks": ["check-nested"],
            "expected_branch": "main", "base_branch": "main"}]}))
        dry = f.approve_scope(scope_path)
        self.assertEqual(dry.returncode, 0, dry.stdout + dry.stderr)
        applied = f.approve_scope(scope_path, confirm=json.loads(dry.stdout)["scope_sha256"])
        self.assertEqual(applied.returncode, 0, applied.stdout + applied.stderr)
        with unittest.mock.patch.dict(os.environ, f.env()):
            inst = delivery.make_delivery(str(f.contract_path), str(f.state))
            inst.initialize()
            self.assertIsNone(inst.phase_preflight_scope())
        (repo / "src/base.txt").write_text("CHANGED line 1\nbase line 2\n")
        payload_ev = {"changed_paths": [{"path": "plain-group/nested-repo/src/base.txt", "before": None, "after": None}],
                      "checkpoint": 1, "attempt": 1, "tree_sha256": "x", "git_status": {},
                      "git_state": {}, "executor_failure": None,
                      "checks": [], "lanes": [], "artifacts": [], "required_changes": []}
        with unittest.mock.patch.dict(os.environ, f.env()):
            bundle_payload = inst.review_bundle_payload(payload_ev, include_contents=True)
        text = bundle_payload["tracked_diff"]
        self.assertIn("-base line 1", text)
        self.assertNotIn("-base line 2", text)

    def test_targeted_correction_subwaves_track_remaining_and_preserve_rejected_attempt(self):
        w = object.__new__(delivery.WorkspaceDelivery)
        tmp = pathlib.Path(tempfile.mkdtemp(prefix="sd-subwave-"))
        self.addCleanup(shutil.rmtree, tmp, True)
        scope_repos = [
            {"repo": "svc-a", "checks": ["c1"], "depends_on": [], "allowed_writes": ["src/**"]},
            {"repo": "svc-b", "checks": ["c2"], "depends_on": ["svc-a"], "allowed_writes": ["src/**"]},
        ]
        checkpoint = {"number": 1, "name": "final-review", "repos": ["svc-a", "svc-b"], "checks": ["c1"],
                      "base_run_mode": "final", "run_mode": "targeted", "final": True,
                      "attempts": [{"number": 1, "decision": "rejected", "evidence": "ev-01.json",
                                    "evidence_sha256": "x", "tree_sha256": "t"}]}
        w.state = {"checkpoints": [checkpoint], "current_checkpoint": 1, "active_attempt": None,
                   "scope": {"repos": scope_repos}, "correction_repos": ["svc-a", "svc-b"],
                   "pending_correction": "fix both", "repo_progress": {},
                   "check_results_latest": {"c1": {"exit_code": 0}}}
        w.contract = {"budgets": {"max_attempts_per_checkpoint": 3}}
        w.state_dir = str(tmp)
        w.workspace_root = str(tmp)
        w.baseline_path = str(tmp / "baseline.json")
        w.baseline = {}
        w.save = lambda *a, **k: None
        w.event = lambda *a, **k: None
        w.snapshot_for = lambda *a, **k: {}
        w.run_dod_checks = lambda ids, active: True
        w._repo_scope_checks_green = lambda r: True

        w.new_active_attempt(checkpoint, ["svc-a"], ["c1"], final_stage=False)
        w.state["active_attempt"]["verify_repos"] = ["svc-a"]
        self.assertIsNone(w.phase_checks_run())
        self.assertEqual(w.state["phase"], "executor")
        self.assertEqual(w.state["correction_repos"], ["svc-b"])
        self.assertEqual(len(checkpoint["attempts"]), 1, "no synthetic accepted attempt appended")
        self.assertIsNone(w.state["active_attempt"])

        w.new_active_attempt(checkpoint, ["svc-b"], ["c1"], final_stage=False)
        w.state["active_attempt"]["verify_repos"] = ["svc-b"]
        self.assertIsNone(w.phase_checks_run())
        self.assertEqual(w.state["phase"], "checks")
        self.assertIsNone(w.state["correction_repos"])
        self.assertEqual(len(checkpoint["attempts"]), 1)
        self.assertEqual(w.state["active_attempt"]["number"], 2)
        self.assertTrue(w.state["active_attempt"]["final_stage"])


class Round2ReviewFixesTest(unittest.TestCase):
    setUp = ws_direct.DirectWorkspaceCase.setUp
    add_repo = ws_direct.DirectWorkspaceCase.add_repo
    discovery_doc = ws_direct.DirectWorkspaceCase.discovery_doc
    run_phase1_and_approve = ws_direct.DirectWorkspaceCase.run_phase1_and_approve
    make_branch = ws_direct.DirectWorkspaceCase.make_branch

    def test_workspace_config_source_max_bytes_default_cap_applies(self):
        f = self.f
        with unittest.mock.patch.dict(os.environ, f.env()):
            f.contract["workspace_config"]["source_max_bytes"] = 1024
            f.contract["sources"] = [{
                "kind": "command", "id": "cmd-ws-cap",
                "command": [sys.executable, "-c", "import sys; sys.stdout.write('x' * 2048)"],
                "timeout_seconds": 15,
            }]
            f.write_contract()
            raw = json.loads(f.contract_path.read_text())
            validated = delivery.validate_contract(raw, str(f.directory), enforce_reviewer_floor=False)
            self.assertEqual(validated["sources"][0]["max_output_bytes"], 1024)
            with self.assertRaises(delivery.ContractError):
                delivery.ingest_sources(validated["sources"], str(f.directory), str(f.directory / "st1"),
                                        validated["authorized_external_actions"])

            f.contract["workspace_config"]["source_max_bytes"] = 2 * 1024 * 1024
            f.contract["sources"][0]["command"] = [
                sys.executable, "-c", "import sys; sys.stdout.write('y' * (1536 * 1024))"]
            f.write_contract()
            raw2 = json.loads(f.contract_path.read_text())
            validated2 = delivery.validate_contract(raw2, str(f.directory), enforce_reviewer_floor=False)
            self.assertEqual(validated2["sources"][0]["max_output_bytes"], 2 * 1024 * 1024)
            specs, _ = delivery.ingest_sources(validated2["sources"], str(f.directory), str(f.directory / "st2"),
                                               validated2["authorized_external_actions"])
            self.assertEqual(len(specs[0]["content"]), 1536 * 1024)

            per_entry = delivery.validate_sources([{
                "kind": "command", "id": "cmd-own", "command": ["true"], "source_max_bytes": 4096,
            }], str(f.directory), default_source_max_bytes=1024)
            self.assertEqual(per_entry[0]["max_output_bytes"], 4096)

    def test_gitfile_worktree_git_state_preflight_baseline_and_guard_git(self):
        f = self.f
        origin = make_git_repo(f.directory / "wt-origin-parent", "origin-repo")
        wt = f.workspace / "linked-wt"
        run_git(origin, "worktree", "add", "-q", "-b", "wt-feature", str(wt))
        self.assertTrue((wt / ".git").is_file())

        gs1 = delivery.git_state(str(wt))
        gs2 = delivery.git_state(str(wt))
        self.assertEqual(gs1, gs2)
        self.assertEqual(gs1["branch"], "wt-feature")
        snap = delivery.snapshot_tree(str(wt))
        self.assertNotIn(".git", snap)

        sdir = f.directory / "wt-state"
        sdir.mkdir()
        w = object.__new__(delivery.WorkspaceDelivery)
        w.workspace_root = str(f.workspace)
        w.state_dir = str(sdir)
        w.baseline_path = str(sdir / "baseline.json")
        w.baseline = {}
        w._repo_exclusions_cache = {}
        w.save = lambda *a, **k: None
        w.event = lambda *a, **k: None
        w.contract = {"workspace_config": delivery.validate_workspace_config({}, check_ids=["check-a"])}
        w.state = {
            "workspace_root": str(f.workspace),
            "inventory": delivery.scan_workspace_inventory(str(f.workspace), 3, w.contract["workspace_config"]),
            "scope": {"repos": [{"repo": "linked-wt", "expected_branch": "wt-feature", "base_branch": "main",
                                 "allowed_writes": ["src/**"], "checks": ["check-a"], "depends_on": []}]},
            "repo_baselines_meta": {}, "repo_git_baselines": {}, "repo_secret_ledgers": {},
            "secret_ledger_sha256": {}, "repo_progress": {},
        }
        self.assertIsNone(w.phase_preflight_scope())
        self.assertIn("linked-wt", w.state["repo_baselines_meta"])
        self.assertIn("linked-wt", w.state["repo_git_baselines"])
        w.guard_git()

    def test_detached_head_defaults_none_and_stops_branch_required(self):
        f = self.f
        ws_cfg = delivery.validate_workspace_config({}, check_ids=["check-a"])
        inv = [{"path": "svc-a", "branch": "HEAD"}]
        scope_doc = {"repos": [{"repo": "svc-a", "allowed_writes": ["src/**"], "checks": ["check-a"],
                                "depends_on": [], "base_branch": "main"}], "assumptions": []}
        state_view = {"workspace_root": str(f.workspace), "scope_version": 0, "spec_version": 1,
                      "impact_map": None}
        built = delivery.build_normalized_scope(scope_doc, state_view, inv, ws_cfg, ["check-a"])
        self.assertIsNone(built["scope"]["repos"][0]["expected_branch"])

        doc = self.discovery_doc([{"repo": "svc-a", "checks": ["check-a"]}], extra_not_required=["svc-b"])
        self.run_phase1_and_approve(doc, scope_mutator=lambda s: s["repos"][0].pop("expected_branch", None))
        run_git(f.repo_a, "checkout", "--detach", "-q")
        run = f.run(FAKE_WS_SCRIPT_JSON=json.dumps({"svc-a": {"turns": [{"write": {"src/a.txt": "A\n"}}]}}))
        self.assertEqual(run.returncode, 5, run.stdout + run.stderr)
        saved = f.saved()
        self.assertEqual(saved["status"], "awaiting_owner")
        self.assertEqual(saved["pending_owner_action"]["kind"], "branch_required")
        self.assertEqual(len(f.calls("executor")), 0)

    def test_impact_map_depends_on_target_requires_map_row(self):
        ws = self.f.workspace
        ws_cfg = delivery.validate_workspace_config({}, check_ids=["check-a", "check-b"])
        inv = delivery.scan_workspace_inventory(str(ws), 3, ws_cfg)
        ev = [{"path": "src/base.txt", "line": 1, "symbol": "base line 1"}]
        doc_missing = {"repos": [
            {"repo": "svc-a", "disposition": "change", "reason": "a", "evidence": ev,
             "allowed_writes": ["src/**"], "checks": ["check-a"], "depends_on": ["svc-b"]},
        ]}
        with self.assertRaises(delivery.ContractError):
            delivery.validate_impact_map(doc_missing, str(ws), inv, ws_cfg, ["check-a", "check-b"])

        doc_with_row = copy.deepcopy(doc_missing)
        doc_with_row["repos"].append({"repo": "svc-b", "disposition": "not_required",
                                      "reason": "dep row present", "evidence": ev})
        good = delivery.validate_impact_map(doc_with_row, str(ws), inv, ws_cfg, ["check-a", "check-b"])
        w = object.__new__(delivery.WorkspaceDelivery)
        w.contract = {"workspace_config": ws_cfg}
        sug = w.suggested_scope_from_impact(good)
        self.assertEqual(sug["repos"][0]["depends_on"], [])

    def test_expansion_marker_null_line_and_symbol_ignored(self):
        ws = self.f.workspace
        ws_cfg = delivery.validate_workspace_config({}, check_ids=["check-a"])
        inv = delivery.scan_workspace_inventory(str(ws), 3, ws_cfg)
        w = object.__new__(delivery.WorkspaceDelivery)
        w.workspace_root = str(ws)
        w.contract = {"workspace_config": ws_cfg}
        w.state = {"inventory": inv, "scope": {"repos": [{"repo": "svc-a"}]}, "ignored_scope_requests": []}
        markers = [
            {"repo": "svc-b", "evidence_file": "src/base.txt", "line": None, "symbol": None, "reason": "both null"},
            {"repo": "svc-b", "evidence_file": "src/base.txt", "line": None, "symbol": "base line 1", "reason": "symbol ok"},
            {"repo": "svc-b", "evidence_file": "src/base.txt", "line": 1, "symbol": None, "reason": "line ok"},
        ]
        text = "\n".join("SCOPE_EXPANSION_REQUEST: " + json.dumps([m]) for m in markers)
        candidates = w.parse_scope_expansion_requests(text)
        self.assertEqual(len(candidates), 2, candidates)
        for cand in candidates:
            ev = cand["evidence"][0]
            self.assertFalse("line" in ev and ev["line"] is None)
            self.assertFalse("symbol" in ev and ev["symbol"] is None)
        ignored = [x for x in w.state["ignored_scope_requests"] if "both null" in str(x)]
        self.assertEqual(len(ignored), 1)

    def test_reviewer_guard_allows_root_and_non_scope_external_edits_records_deltas(self):
        f = self.f
        doc = self.discovery_doc([{"repo": "svc-a", "checks": ["check-a"]}], extra_not_required=["svc-b"])
        self.run_phase1_and_approve(doc)
        with unittest.mock.patch.dict(os.environ, f.env()):
            instance = delivery.make_delivery(str(f.contract_path), str(f.state))
            instance.initialize()
            before = instance.snapshot_for()
            instance.begin_read_only("reviewer rev-one", before)
            instance.guard_unchanged(before, "reviewer rev-one")
            root_agents = f.workspace / "AGENTS.md"
            original_text = root_agents.read_text()
            root_agents.write_text("tampered root rule\n")
            instance.guard_unchanged(before, "reviewer rev-one")
            self.assertIn("AGENTS.md", instance.state["external_status_deltas"])
            root_agents.write_text(original_text)
            instance.end_read_only()

            untracked = f.repo_b / "untracked-note.txt"
            untracked.write_text("first\n")
            status_before = delivery.repo_status_porcelain(str(f.repo_b))
            before2 = instance.snapshot_for()
            instance.begin_read_only("reviewer rev-one", before2)
            untracked.write_text("second changed content\n")
            self.assertEqual(delivery.repo_status_porcelain(str(f.repo_b)), status_before,
                             "untracked content edit must keep identical porcelain status")
            instance.guard_unchanged(before2, "reviewer rev-one")
            instance.end_read_only()

    def test_reviewer_e2e_write_to_root_agents_recorded_external(self):
        f = self.f
        doc = self.discovery_doc([{"repo": "svc-a", "checks": ["check-a"]}], extra_not_required=["svc-b"])
        self.run_phase1_and_approve(doc)
        self.make_branch(f.repo_a, "feature/DEMO-1")
        script = {"svc-a": {"turns": [{"write": {"src/a.txt": "A\n"}}]}}
        run = f.run(FAKE_WS_SCRIPT_JSON=json.dumps(script),
                    FAKE_REVIEWER_PRODUCT_WRITE=str(f.workspace / "AGENTS.md"))
        self.assertEqual(run.returncode, 0, run.stdout + run.stderr)
        self.assertIn("AGENTS.md", f.saved()["external_status_deltas"])

    def test_recovered_lanes_keep_expansions_and_real_log_hashes(self):
        f = self.f
        make_git_repo(f.workspace, "svc-c")
        doc = self.discovery_doc([{"repo": "svc-a", "checks": ["check-a"]},
                                  {"repo": "svc-b", "checks": ["check-b"]}], extra_not_required=["svc-c"])
        self.run_phase1_and_approve(doc)
        with unittest.mock.patch.dict(os.environ, f.env()):
            instance = delivery.make_delivery(str(f.contract_path), str(f.state))
            instance.initialize()
        state = instance.state

        lanes_meta = []
        intents = []
        private = []
        for idx, (repo, repo_path) in enumerate((("svc-a", f.repo_a), ("svc-b", f.repo_b))):
            lane_dir = f"checkpoints/0098/attempt-01/repo-{idx}"
            lane_abs = f.state / lane_dir
            lane_abs.mkdir(parents=True, exist_ok=True)
            (lane_abs / "prompt.txt").write_text("prompt")
            out_bytes = f"lane {idx} stdout\n".encode()
            err_bytes = b""
            (lane_abs / "stdout.json").write_bytes(out_bytes)
            (lane_abs / "stderr.log").write_bytes(err_bytes)
            sha_out = hashlib.sha256(out_bytes).hexdigest()
            sha_err = hashlib.sha256(err_bytes).hexdigest()
            proc = {"exit_code": 0, "stdout_sha256": sha_out, "stderr_sha256": sha_err,
                    "executor_failure": None, "executor_session_id": None, "executor_log": lane_dir,
                    "executor_response": {"result": "ok"}}
            if idx == 0:
                marker = [{"repo": "svc-c", "evidence_file": "src/base.txt", "line": 1,
                           "reason": "need svc-c in recovered lane"}]
                proc["executor_response"]["result"] = "done\nSCOPE_EXPANSION_REQUEST: " + json.dumps(marker)
            (lane_abs / "process.json").write_text(json.dumps(proc))
            meta = {"repo": repo, "index": idx, "directory": lane_dir, "cwd": str(repo_path),
                    "argv": ["python3", "-c", "pass"], "intent_id": f"intent-{idx}", "executor_log": lane_dir}
            if idx == 0:
                meta["executor_process_sha256"] = delivery.sha256_file(str(lane_abs / "process.json"))
            lanes_meta.append(meta)
            intents.append({"intent_id": f"intent-{idx}", "directory": lane_dir,
                            "kind": "executor", "status": "completed"})
            private.append({"stdin_text": "", "aux_path": None})

        active = {
            "number": 1, "directory": "checkpoints/0098/attempt-01", "target_repos": ["svc-a", "svc-b"],
            "verify_repos": ["svc-a", "svc-b"], "check_ids": ["check-a", "check-b"], "lanes": lanes_meta,
            "lanes_prepared": True, "lanes_finished": False, "final_stage": False,
        }
        (f.state / active["directory"] / "lanes-private.json").write_text(json.dumps(private))
        state["active_attempt"] = active
        state["intents"] = intents
        state["checkpoints"] = [{"number": 98, "repos": ["svc-a", "svc-b"], "checks": ["check-a", "check-b"],
                                 "run_mode": "wave", "base_run_mode": "wave", "attempts": []}]
        state["phase"] = "executor"
        state["status"] = "running"

        with unittest.mock.patch.dict(os.environ, f.env()), \
                unittest.mock.patch.object(instance, "check_scope_drift_or_stop", return_value=False), \
                unittest.mock.patch.object(instance, "repo_tree_hashes_map", return_value={"svc-a": "h1", "svc-b": "h2"}), \
                unittest.mock.patch.object(instance, "_prepare_turn_isolation_guard", return_value={}), \
                unittest.mock.patch.object(instance, "save", return_value=None), \
                unittest.mock.patch.object(instance, "enforce_scope_and_quarantine", return_value=[]), \
                unittest.mock.patch.object(instance, "guard_git", return_value=None), \
                unittest.mock.patch.object(instance, "guard_secret_files", return_value=None), \
                unittest.mock.patch("sd_engine.process.run_process") as rp:
            rc = instance.phase_executor_run()
            self.assertFalse(rp.called, "neither verified lane may be re-run")

        self.assertEqual(rc, 5)
        self.assertEqual(state["status"], "awaiting_owner")
        self.assertEqual(state["pending_owner_action"]["kind"], "scope_expansion")
        self.assertEqual(state["pending_owner_action"]["candidates"][0]["repo"], "svc-c")
        lane1_pub = next(l for l in state["last_executor_lanes"] if l["repo"] == "svc-b")
        self.assertEqual(lane1_pub["executor_stdout_sha256"], hashlib.sha256(b"lane 1 stdout\n").hexdigest())
        self.assertEqual(lane1_pub["executor_stderr_sha256"], hashlib.sha256(b"").hexdigest())
        with unittest.mock.patch.object(instance, "verify_review_bundle", return_value=None):
            instance.verify_evidence_logs({"lanes": [lane1_pub], "checks": [], "reviews": []})

    def test_targeted_subwave_check_failure_keeps_remaining_and_review_cap(self):
        f = self.f
        doc = self.discovery_doc([
            {"repo": "svc-a", "checks": ["check-a"]},
            {"repo": "svc-b", "checks": ["check-b"], "depends_on": ["svc-a"]},
        ])
        f.contract["budgets"]["max_attempts_per_checkpoint"] = 3
        f.write_contract()
        self.run_phase1_and_approve(doc)
        self.make_branch(f.repo_a, "feature/DEMO-1")
        self.make_branch(f.repo_b, "feature/DEMO-1")
        script = {
            "svc-a": {"turns": [{"write": {"src/a.txt": "A\n"}},
                                 {"write": {"src/a.txt": "WRONG\n"}},
                                 {"write": {"src/a.txt": "A\n"}}]},
            "svc-b": {"turns": [{"write": {"src/b.txt": "B\n"}},
                                 {"write": {"src/b.txt": "B\n"}}]},
        }
        seq = {"rev-one": ["reject", "pass"], "rev-two": ["pass", "pass"]}
        run = f.run(FAKE_WS_SCRIPT_JSON=json.dumps(script),
                    FAKE_REVIEWER_SEQUENCE_JSON=json.dumps(seq),
                    FAKE_REVIEWER_FILE_OVERRIDE="README.md:1")
        self.assertEqual(run.returncode, 0, run.stdout + run.stderr)
        saved = f.saved()
        self.assertEqual(saved["status"], "completed")
        exec_calls = f.calls("executor")
        a_calls = [c for c in exec_calls if str(c["cwd"]).endswith("svc-a")]
        b_calls = [c for c in exec_calls if str(c["cwd"]).endswith("svc-b")]
        self.assertEqual(len(a_calls), 3, "svc-a runs initial plus failed subwave plus retry")
        self.assertEqual(len(b_calls), 2, "svc-b must still run its deferred correction subwave after svc-a passes")
        self.assertEqual((f.repo_a / "src/a.txt").read_text(), "A\n")
        self.assertEqual((f.repo_b / "src/b.txt").read_text(), "B\n")
        evidences = [json.loads(p.read_text()) for p in f.state.rglob("evidence-*.json")]
        reviewed = [e for e in evidences if e.get("reviews") and e.get("attempt") == 2]
        self.assertTrue(reviewed, "re-review must be attempt 2 despite failed sub-wave checks")
        self.assertTrue(any(e.get("repair_review") for e in reviewed), "repair_review derived from attempt 1 evidence")
        self.assertEqual(saved["checkpoints"][-1]["correction_rounds"], 2,
                         "correction_rounds counts both review reject and red sub-wave")


if __name__ == "__main__":
    unittest.main()
