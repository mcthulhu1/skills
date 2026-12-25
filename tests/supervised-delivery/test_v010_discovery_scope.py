"""Offline tests for workspace inventory, Phase 1 discovery and scope approval (Slice B)."""
import copy
import hashlib
import json
import os
import pathlib
import shutil
import subprocess
import sys
import tempfile
import time
import unittest
import unittest.mock

from test_supervised_delivery import FAKE, delivery


def run_git(repo, *args):
    subprocess.run(["git", "-C", str(repo), *args], check=True, capture_output=True, text=True)


def make_git_repo(parent, name, branch="main", files=None):
    repo = pathlib.Path(parent) / name
    repo.mkdir(parents=True, exist_ok=True)
    run_git(repo, "init", "-q", "-b", branch, str(repo))
    run_git(repo, "config", "--local", "gc.auto", "0")
    run_git(repo, "config", "--local", "maintenance.auto", "false")
    for rel, content in (files or {"src/base.txt": "base line 1\nbase line 2\n"}).items():
        p = repo / rel
        p.parent.mkdir(parents=True, exist_ok=True)
        p.write_text(content, encoding="utf-8")
    run_git(repo, "add", ".")
    run_git(repo, "-c", "user.name=fixture", "-c", "user.email=fixture@example.invalid",
            "-c", "commit.gpgsign=false", "-c", "core.hooksPath=/dev/null", "commit", "-q", "-m", "base")
    return repo


class WorkspaceFixture:
    def __init__(self):
        self.directory = pathlib.Path(tempfile.mkdtemp(prefix="sd-ws-b-"))
        self.workspace = self.directory / "ws"
        self.workspace.mkdir()
        self.repo_a = make_git_repo(self.workspace, "svc-a")
        self.repo_b = make_git_repo(self.workspace, "svc-b")
        self.plain_dir = self.workspace / "plain-notes"
        self.plain_dir.mkdir()
        (self.plain_dir / "readme.txt").write_text("plain folder not a repo\n", encoding="utf-8")
        (self.workspace / "AGENTS.md").write_text("Root rule: chain svc-a svc-b.\n", encoding="utf-8")
        rules_dir = self.workspace / ".claude" / "rules"
        rules_dir.mkdir(parents=True)
        (rules_dir / "java.md").write_text("Java rule: use JDK 25.\n", encoding="utf-8")
        self.state = self.directory / "state"
        self.logs = self.directory / "fake-logs"
        self.contract_path = self.directory / "contract.json"
        self.fetch_counter = self.directory / "fetch-counter.txt"
        self.spec_file = self.directory / "spec.md"
        self.spec_file.write_text("Verbatim spec requirement line 1.\n", encoding="utf-8")
        self.bridge_file = self.directory / "bridge.txt"
        self.bridge_file.write_text("Bridge MCP payload text\n", encoding="utf-8")
        bridge_sha = hashlib.sha256(self.bridge_file.read_bytes()).hexdigest()
        fetch_script = (
            "import sys;"
            f"p={str(self.fetch_counter)!r};"
            "open(p,'a').write('x');"
            "sys.stdout.write('Fetched command spec payload.\\n')"
        )
        checks = [
            {"id": "check-a", "command": [sys.executable, "-c",
                                          "import pathlib,sys; p=pathlib.Path('src/a.txt'); sys.exit(0 if p.is_file() and p.read_text()=='A\\n' else 1)"],
             "timeout_seconds": 10, "external_call": False, "max_calls": 50, "repo": "svc-a"},
            {"id": "check-b", "command": [sys.executable, "-c",
                                          "import pathlib,sys; p=pathlib.Path('src/b.txt'); sys.exit(0 if p.is_file() and p.read_text()=='B\\n' else 1)"],
             "timeout_seconds": 10, "external_call": False, "max_calls": 50, "repo": "svc-b"},
        ]
        self.architect = {
            "command": [sys.executable, str(FAKE), "architect"], "cli": "kimi",
            "model": "synthetic-arch-model", "provider": "moonshot", "effort": "high",
            "home": str(self.directory / "arch-home"), "estimated_tokens": 10,
            "external_call": True, "timeout_seconds": 30,
        }
        self.chief = {
            "command": [sys.executable, str(FAKE), "controller"], "cli": "kimi",
            "model": "synthetic-chief-model", "provider": "moonshot", "effort": "high",
            "home": str(self.directory / "chief-home"), "estimated_tokens": 10,
            "external_call": True, "timeout_seconds": 30,
        }
        self.contract = {
            "schema_version": 2,
            "workspace_root": str(self.workspace),
            "architect": self.architect,
            "controller": self.chief,
            "task": "Add src/a.txt in svc-a and src/b.txt in svc-b.",
            "task_size": "M",
            "sources": [
                {"kind": "local_files", "id": "spec-local", "paths": [str(self.spec_file)]},
                {"kind": "command", "id": "spec-cmd", "command": [sys.executable, "-c", fetch_script],
                 "timeout_seconds": 15},
                {"kind": "mcp_bridge", "id": "spec-mcp", "input_file": str(self.bridge_file),
                 "expected_sha256": bridge_sha, "source_ref": "demo://spec"},
            ],
            "definition_of_done": {"checks": checks, "artifacts": []},
            "allowed_actions": ["Edit allowed files in approved scope repositories only."],
            "forbidden_actions": ["No Git writes, no out-of-scope edits, no external network calls from roles."],
            "workspace_config": {
                "dead_repo_names": ["dead-provider"],
                "required_coverage_repos": ["svc-a", "svc-b"],
                "rule_files": ["AGENTS.md", ".claude/rules/java.md", "svc-a/AGENTS.md"],
                "default_base_branch": "main",
                "branch_required_template": "в {{service}} нужна ветка {{expected_branch}} от {{base_branch}}",
                "spec_gap_policy": "proceed",
                "max_discovery_protocol_retries": 3,
            },
            "discovery": {"command": [sys.executable, str(FAKE), "discovery"], "cli": "codex",
                          "model": "gpt-6.3-astra", "provider": "openai", "effort": "medium",
                          "home": str(self.directory / "disc-home"), "estimated_tokens": 10,
                          "external_call": True, "timeout_seconds": 30},
            "executor": {"command": [sys.executable, str(FAKE), "executor"], "cli": "codex",
                         "model": "gpt-6.3-astra", "provider": "openai", "effort": "medium",
                         "home": str(self.directory / "exec-home"), "estimated_tokens": 10,
                         "external_call": True, "timeout_seconds": 30},
            "reviewers": [
                {"id": "rev-one", "command": [sys.executable, str(FAKE), "reviewer"], "cli": "codex",
                 "model": "gpt-6.3-astra", "provider": "openai", "effort": "medium",
                 "home": str(self.directory / "rev-one-home"), "estimated_tokens": 10,
                 "requirements": "Pass only verified changes.", "external_call": True, "max_calls": 10},
                {"id": "rev-two", "command": [sys.executable, str(FAKE), "reviewer"], "cli": "codex",
                 "model": "gpt-6.3-astra", "provider": "openai", "effort": "medium",
                 "home": str(self.directory / "rev-two-home"), "estimated_tokens": 10,
                 "requirements": "Pass only verified cross-repo changes.", "external_call": True, "max_calls": 10},
            ],
            "budgets": {"controller_turns": 40, "executor_turns": 30, "discovery_turns": 40,
                        "architect_turns": 30, "reviewer_calls": 20, "check_invocations": 100, "wall_seconds": 120,
                        "max_total_tokens": 100000, "max_attempts_per_checkpoint": 3},
            "max_parallel_executors": 2,
        }
        (self.workspace / "svc-a" / "AGENTS.md").write_text("Service A rules.\n", encoding="utf-8")
        run_git(self.repo_a, "add", "AGENTS.md")
        run_git(self.repo_a, "-c", "user.name=fixture", "-c", "user.email=fixture@example.invalid",
                "-c", "commit.gpgsign=false", "-c", "core.hooksPath=/dev/null", "commit", "-q", "-m", "add agents")
        self.write_contract()

    def refresh_auth(self):
        auth = [delivery.role_action("discovery", "", self.contract["discovery"]),
                delivery.role_action("executor", "", self.contract["executor"])]
        for opt_role in ("controller", "architect"):
            if self.contract.get(opt_role):
                auth.append(delivery.role_action(opt_role, "", self.contract[opt_role]))
        for r in self.contract["reviewers"]:
            auth.append(delivery.role_action("reviewer", r["id"], r))
        for s in self.contract.get("sources") or []:
            if s["kind"] == "command":
                norm = delivery.validate_sources([s])[0]
                auth.append(delivery.canonical_source_action(norm))
        for c in self.contract["definition_of_done"]["checks"]:
            if c.get("external_call") or c.get("env"):
                auth.append(delivery.canonical_check_action(c))
        self.contract["authorized_external_actions"] = auth

    def write_contract(self):
        self.refresh_auth()
        self.contract_path.write_text(json.dumps(self.contract), encoding="utf-8")

    def env(self, **extra):
        env = os.environ.copy()
        env.update({
            "FAKE_LOG_DIR": str(self.logs), "XDG_STATE_HOME": str(self.directory / "xdg"),
            "PYTHONDONTWRITEBYTECODE": "1", "SUPERVISED_DELIVERY_OFFLINE_FAKE": "1",
            "FAKE_WS_SESSION_PER_CWD": "1",
        })
        env.update(extra)
        return env

    def validate(self):
        return subprocess.run(
            [sys.executable, str(delivery.__file__), "validate", str(self.contract_path),
             "--state-dir", str(self.state), "--json"],
            capture_output=True, text=True, env=self.env(), timeout=60)

    def run(self, state_dir=None, **extra):
        selected = pathlib.Path(state_dir or self.state)
        argv = [sys.executable, str(delivery.__file__), "run", str(self.contract_path), "--state-dir", str(selected)]
        if not (selected / "state.json").exists():
            argv += ["--confirm-contract-sha256",
                     hashlib.sha256(self.contract_path.read_bytes()).hexdigest()]
        return subprocess.run(argv, capture_output=True, text=True, env=self.env(**extra), timeout=90)

    def cli(self, command, **kwargs):
        return subprocess.run([sys.executable, str(delivery.__file__), command] + kwargs.get("extra", []),
                              capture_output=True, text=True, env=self.env(), timeout=30)

    def approve_scope(self, scope_file, confirm=None, dry_run=False, expansion=False, raw=False):
        if not expansion and not raw and (self.state / "state.json").exists():
            saved = json.loads((self.state / "state.json").read_text(encoding="utf-8"))
            if saved.get("phase0_pipeline_version") == 2:
                doc = json.loads(pathlib.Path(scope_file).read_text(encoding="utf-8"))
                doc.setdefault("confirmed_examples", [ex["id"] for ex in saved.get("phase0_examples") or []])
                default_qd = []
                for gap in saved.get("spec_gaps") or []:
                    gid = gap.get("id") or gap["question"]
                    default_qd.append({"id": gid, "disposition": "assumption",
                                       "answer": "Owner accepted default test assumption",
                                       "reason": "owner default disposition in test helper"})
                doc.setdefault("question_dispositions", default_qd)
                for row in doc.get("repos") or []:
                    if isinstance(row, dict) and row.get("checks"):
                        row.setdefault("baseline_may_fail", list(row["checks"]))
                scope_file = pathlib.Path(str(scope_file) + ".operator-defaults.json")
                scope_file.write_text(json.dumps(doc), encoding="utf-8")
        cmd = "approve-scope-expansion" if expansion else "approve-scope"
        argv = [sys.executable, str(delivery.__file__), cmd, "--state-dir", str(self.state),
                "--scope-file", str(scope_file), "--json"]
        if confirm is not None:
            argv += ["--confirm-scope-sha256", confirm]
        if dry_run:
            argv.append("--dry-run")
        return subprocess.run(argv, capture_output=True, text=True, env=self.env(), timeout=30)

    def calls(self, role):
        p = self.logs / (role + ".jsonl")
        return [json.loads(line) for line in p.read_text().splitlines()] if p.exists() else []

    def saved(self):
        return json.loads((self.state / "state.json").read_text())

    def close(self):
        for target in (str(self.workspace),):
            identity = hashlib.sha256(target.encode("utf-8", "surrogateescape")).hexdigest()
            stale = pathlib.Path.home() / ".local" / "state" / "supervised-delivery" / "locks" / (identity + ".lock")
            for p in (stale, stale.with_name(stale.stem + "-intents.json")):
                if p.exists():
                    p.unlink()
        shutil.rmtree(self.directory, ignore_errors=True)


def valid_discovery_map(extra_repos=True):
    rows = [
        {"repo": "svc-a", "disposition": "change", "reason": "Needs file a",
         "evidence": [{"path": "src/base.txt", "line": 1, "symbol": "base line 1"}],
         "allowed_writes": ["src/**"], "expected_branch": "feature/DEMO-1", "base_branch": "main",
         "checks": ["check-a"], "depends_on": [], "notes": "Write A"},
        {"repo": "svc-b", "disposition": "change", "reason": "Needs file b",
         "evidence": [{"path": "src/base.txt", "line": 1, "symbol": "base line 1"}],
         "allowed_writes": ["src/**"], "expected_branch": "feature/DEMO-1", "base_branch": "main",
         "checks": ["check-b"], "depends_on": ["svc-a"], "notes": "Write B"},
    ]
    matrix = [{"id": f"M-{i + 1}", "repos": [r["repo"]], "blocks": ["B1"], "spec_ref": f"spec-{r['repo']}",
               "field_case": f"case {r['repo']}", "input_units_null": "null/unit",
               "formula_guard": "guard", "expected": f"expected {r['repo']}",
               "test_spec": f"test {r['repo']}"}
              for i, r in enumerate(rows)]
    doc = {"summary": "Impact map from discovery", "repos": rows,
           "spec_gaps": [{"id": "g1", "question": "Which priority default?", "spec_ref": "B1"}],
           "contract_matrix": matrix}
    return doc


class WorkspaceInventoryTest(unittest.TestCase):
    def setUp(self):
        fake_mode = unittest.mock.patch.dict(os.environ, {"SUPERVISED_DELIVERY_OFFLINE_FAKE": "1"})
        fake_mode.start()
        self.addCleanup(fake_mode.stop)

    def test_wm05_inventory_depth_exclusions_worktree_and_state_dir_placement(self):
        tmp = pathlib.Path(tempfile.mkdtemp(prefix="sd-wm05-"))
        self.addCleanup(lambda: shutil.rmtree(tmp, ignore_errors=True))
        ws = tmp / "root"
        ws.mkdir()
        for i in range(5):
            make_git_repo(ws, f"repo{i}")
        make_git_repo(ws / "repo0", "inner", branch="main")  # nested inside a repo -> never scanned
        plain = ws / "plain-dir"
        plain.mkdir()
        (plain / "file.txt").write_text("plain")
        make_git_repo(plain, "nested-repo")  # depth 2
        fake_wt = ws / "worktree-pointer"
        fake_wt.mkdir()
        (fake_wt / ".git").write_text("gitdir: /elsewhere/.git/worktrees/x\n", encoding="utf-8")

        inv1 = delivery.scan_workspace_inventory(str(ws), 1, {"dead_repo_names": ["repo4"]})
        paths1 = [e["path"] for e in inv1]
        self.assertEqual(paths1, ["repo0", "repo1", "repo2", "repo3", "repo4"])
        self.assertNotIn("plain-dir", paths1)
        self.assertNotIn("plain-dir/nested-repo", paths1)
        self.assertNotIn("worktree-pointer", paths1)
        self.assertTrue(next(e for e in inv1 if e["path"] == "repo4")["excluded"])

        inv2 = delivery.scan_workspace_inventory(str(ws), 2, {})
        self.assertIn("plain-dir/nested-repo", [e["path"] for e in inv2])
        self.assertEqual(len(inv2), 6, "nested inner repo inside repo0 must not be inventoried")

        fixture = WorkspaceFixture()
        self.addCleanup(fixture.close)
        inside_state = fixture.workspace / "state-inside"
        res = subprocess.run(
            [sys.executable, str(delivery.__file__), "validate", str(fixture.contract_path),
             "--state-dir", str(inside_state), "--json"],
            capture_output=True, text=True, env=fixture.env(), timeout=30)
        self.assertEqual(res.returncode, 2, res.stdout + res.stderr)


class ImpactMapValidationTest(unittest.TestCase):
    def setUp(self):
        fake_mode = unittest.mock.patch.dict(os.environ, {"SUPERVISED_DELIVERY_OFFLINE_FAKE": "1"})
        fake_mode.start()
        self.addCleanup(fake_mode.stop)
        self.f = WorkspaceFixture()
        self.addCleanup(self.f.close)
        inv = delivery.scan_workspace_inventory(str(self.f.workspace), 1, self.f.contract["workspace_config"])
        self.inv = inv
        self.ws_cfg = delivery.validate_workspace_config(self.f.contract["workspace_config"],
                                                         {"check-a", "check-b"})
        self.ws_root = str(self.f.workspace)

    def validate_map(self, doc):
        return delivery.validate_impact_map(doc, self.ws_root, self.inv, self.ws_cfg, {"check-a", "check-b"})

    def test_wm06_impact_map_coverage_evidence_and_blacklist_guards(self):
        good = self.validate_map(valid_discovery_map())
        self.assertEqual(len(good["repos"]), 2)
        self.assertEqual(good["repos"][0]["repo"], "svc-a")
        self.assertEqual(good["spec_gaps"][0]["id"], "g1")

        missing_cov = valid_discovery_map()
        missing_cov["repos"] = [r for r in missing_cov["repos"] if r["repo"] != "svc-b"]
        with self.assertRaisesRegex(delivery.ContractError, "svc-b"):
            self.validate_map(missing_cov)

        bad_cases = []
        m = valid_discovery_map()
        m["repos"][1]["reason"] = ""
        bad_cases.append(m)
        m = valid_discovery_map()
        m["repos"][0]["evidence"] = [{"path": "src/base.txt", "line": 1, "symbol": "NOT_IN_FILE"}]
        bad_cases.append(m)
        m = valid_discovery_map()
        m["repos"][0]["evidence"] = [{"path": "src/base.txt", "line": 999}]
        bad_cases.append(m)
        m = valid_discovery_map()
        m["repos"][0]["evidence"] = [{"path": "src/does-not-exist.txt"}]
        bad_cases.append(m)
        m = valid_discovery_map()
        m["repos"][0]["allowed_writes"] = ["../outside/**"]
        bad_cases.append(m)
        m = valid_discovery_map()
        m["repos"][0]["allowed_writes"] = ["*/src"]
        bad_cases.append(m)
        m = valid_discovery_map()
        m["repos"][0]["allowed_writes"] = ["src/.git/config"]
        bad_cases.append(m)
        m = valid_discovery_map()
        m["repos"][0]["checks"] = ["unknown-check"]
        bad_cases.append(m)
        m = valid_discovery_map()
        m["repos"].append({"repo": "plain-notes", "disposition": "change", "reason": "not git",
                           "allowed_writes": ["a/**"], "expected_branch": "x", "checks": ["check-a"],
                           "evidence": [{"path": "src/base.txt"}]})
        bad_cases.append(m)
        for i, bad in enumerate(bad_cases):
            with self.subTest(case=i):
                with self.assertRaises(delivery.ContractError):
                    self.validate_map(bad)

        not_req = {"summary": "s", "repos": [
            {"repo": "svc-a", "disposition": "not_required", "reason": "", "evidence": [{"path": "src/base.txt"}]},
            valid_discovery_map()["repos"][1],
        ]}
        with self.assertRaises(delivery.ContractError):
            self.validate_map(not_req)

    def test_wm08_scope_validation_rejects_bad_scope_and_cycles(self):
        state = {"workspace_root": str(self.f.workspace), "scope_version": 0, "spec_version": 1,
                 "impact_map": valid_discovery_map(), "spec_gaps": [{"id": "g1", "question": "Q?"}]}
        base_scope = {
            "repos": [
                {"repo": "svc-a", "expected_branch": "feature/DEMO-1", "base_branch": "main",
                 "allowed_writes": ["src/**"], "checks": ["check-a"], "depends_on": []},
                {"repo": "svc-b", "expected_branch": "feature/DEMO-1", "base_branch": "main",
                 "allowed_writes": ["src/**"], "checks": ["check-b"], "depends_on": ["svc-a"]},
            ], "assumptions": [],
        }
        inv = self.inv
        ok = delivery.build_normalized_scope(base_scope, state, inv, self.ws_cfg, {"check-a", "check-b"})
        self.assertEqual(ok["scope_version"], 1)
        self.assertEqual(ok["scope"]["repos"][0]["repo"], "svc-a")

        bad_scopes = []
        s = copy.deepcopy(base_scope)
        s["repos"][0]["allowed_writes"] = ["../x/**"]
        bad_scopes.append(s)
        s = copy.deepcopy(base_scope)
        s["repos"][0]["allowed_writes"] = [".git/**"]
        bad_scopes.append(s)
        s = copy.deepcopy(base_scope)
        s["repos"][0]["allowed_writes"] = ["src/.env"]
        bad_scopes.append(s)
        s = copy.deepcopy(base_scope)
        s["repos"].append({"repo": "missing-repo", "expected_branch": "b", "base_branch": "main",
                           "allowed_writes": ["src/**"], "checks": ["check-a"]})
        bad_scopes.append(s)
        s = copy.deepcopy(base_scope)
        s["repos"][0]["depends_on"] = ["svc-b"]
        s["repos"][1]["depends_on"] = ["svc-a"]
        bad_scopes.append(s)
        s = copy.deepcopy(base_scope)
        s["repos"][0]["depends_on"] = ["other-outside-scope"]
        bad_scopes.append(s)
        s = copy.deepcopy(base_scope)
        s["repos"][0]["expected_branch"] = ""
        bad_scopes.append(s)
        s = copy.deepcopy(base_scope)
        s["repos"][0]["checks"] = ["nope"]
        bad_scopes.append(s)
        s = copy.deepcopy(base_scope)
        s["assumptions"] = [{"question": "", "answer": "x"}]
        bad_scopes.append(s)
        for i, bad in enumerate(bad_scopes):
            with self.subTest(bad=i):
                with self.assertRaises(delivery.ContractError):
                    delivery.build_normalized_scope(bad, state, inv, self.ws_cfg, {"check-a", "check-b"})

        strict_state = dict(state, spec_gaps=[{"id": "g1", "question": "Q?"}])
        gap_scope = copy.deepcopy(base_scope)
        gap_scope["spec_gap_policy"] = "require_assumptions"
        with self.assertRaisesRegex(delivery.ContractError, "assumptions missing"):
            delivery.build_normalized_scope(gap_scope, strict_state, inv, self.ws_cfg, {"check-a", "check-b"})
        gap_scope["assumptions"] = [{"question": "g1", "answer": "Analyst answered: default 0"}]
        with_gaps = delivery.build_normalized_scope(gap_scope, strict_state, inv, self.ws_cfg, {"check-a", "check-b"})
        plain = delivery.build_normalized_scope(base_scope, strict_state, inv, self.ws_cfg, {"check-a", "check-b"})
        self.assertNotEqual(with_gaps["scope_sha256"], plain["scope_sha256"])


class Phase1DiscoveryE2ETest(unittest.TestCase):
    def setUp(self):
        self.f = WorkspaceFixture()
        self.addCleanup(self.f.close)

    def test_wm07_phase1_stops_exit5_scope_approval_and_cached_sources(self):
        f = self.f
        v = f.validate()
        self.assertEqual(v.returncode, 0, v.stdout + v.stderr)
        vj = json.loads(v.stdout)
        self.assertTrue(vj["valid"])
        self.assertEqual(vj["spawned_roles"], 0)
        self.assertEqual(vj["state_writes"], 0)
        self.assertFalse(f.state.exists(), "validate dry-run must not create state_dir")

        bad_map = valid_discovery_map()
        bad_map["repos"] = [r for r in bad_map["repos"] if r["repo"] != "svc-b"]
        seq = [bad_map, valid_discovery_map()]
        run1 = f.run(FAKE_DISCOVERY_SEQUENCE_JSON=json.dumps(seq))
        self.assertEqual(run1.returncode, 5, run1.stdout + run1.stderr)
        saved1 = f.saved()
        self.assertEqual(saved1["status"], "awaiting_owner")
        self.assertEqual(saved1["phase"], "awaiting_scope")
        self.assertEqual(saved1["pending_owner_action"]["kind"], "scope_approval")
        self.assertEqual(len(f.calls("discovery")), 3,
                         "only lane missing svc-b coverage is retried; lane-0 cached result is not paid twice")
        prompts_l1 = sorted(f.state.glob("discovery/turn-*-lane-1/prompt.txt"))
        self.assertGreaterEqual(len(prompts_l1), 2)
        prompt2 = prompts_l1[-1].read_text(encoding="utf-8")
        self.assertIn("missing required coverage repository svc-b", prompt2,
                      "merge feedback naming missing coverage repo reaches owning lane prompt")
        self.assertEqual(len(f.calls("executor")), 0)
        self.assertEqual(len(f.calls("reviewer")), 0)
        self.assertEqual(f.fetch_counter.read_text(), "x")
        self.assertEqual(saved1["rule_sources"][0]["path"], "AGENTS.md")
        self.assertTrue((f.state / "impact-map.json").is_file())
        self.assertTrue((f.state / "suggested-scope.json").is_file())
        self.assertFalse((f.repo_a / "src/a.txt").exists(), "Phase 1 must write zero product files")

        # External source changes after ingestion are ignored on resume; command fetch not repeated.
        f.spec_file.write_text("CHANGED SPEC AFTER PHASE 0\n", encoding="utf-8")
        f.bridge_file.write_text("CHANGED BRIDGE\n", encoding="utf-8")
        run2 = f.run()
        self.assertEqual(run2.returncode, 5, run2.stdout + run2.stderr)
        self.assertEqual(len(f.calls("discovery")), 3, "resume at awaiting_scope must not call discovery again")
        self.assertEqual(f.fetch_counter.read_text(), "x", "resume must use cached command snapshot")
        saved2 = f.saved()
        self.assertTrue(any("Verbatim spec requirement line 1." in s["content"] for s in saved2["spec_sources"]))
        self.assertFalse(any("CHANGED" in s["content"] for s in saved2["spec_sources"]))

        # approve-scope dry-run + digest mismatch + apply
        scope_file = f.state / "suggested-scope.json"
        dry = f.approve_scope(scope_file)
        self.assertEqual(dry.returncode, 0, dry.stdout + dry.stderr)
        dj = json.loads(dry.stdout)
        self.assertFalse(dj["applied"])
        digest = dj["scope_sha256"]
        self.assertEqual(len(digest), 64)

        wrong = f.approve_scope(scope_file, confirm="0" * 64)
        self.assertEqual(wrong.returncode, 2, wrong.stdout + wrong.stderr)
        self.assertEqual(f.saved()["phase"], "awaiting_scope")

        applied = f.approve_scope(scope_file, confirm=digest)
        self.assertEqual(applied.returncode, 0, applied.stdout + applied.stderr)
        saved3 = f.saved()
        self.assertEqual(saved3["phase"], "preflight_scope")
        self.assertEqual(saved3["status"], "ready")
        self.assertEqual(saved3["scope_version"], 1)
        self.assertIsNone(saved3["pending_owner_action"])

    def test_wm21_assumptions_and_require_policy_cli(self):
        f = self.f
        doc = valid_discovery_map()
        run1 = f.run(FAKE_DISCOVERY_SEQUENCE_JSON=json.dumps([doc]))
        self.assertEqual(run1.returncode, 5)
        # Build explicit scope from suggested with strict gap policy but no matching assumptions
        suggested = json.loads((f.state / "suggested-scope.json").read_text())
        suggested["spec_gap_policy"] = "require_assumptions"
        suggested["confirmed_examples"] = [ex["id"] for ex in f.saved().get("phase0_examples") or []]
        fstate_dir = f.state
        scope_path = f.directory / "scope-strict.json"
        scope_path.write_text(json.dumps(suggested))
        res = f.approve_scope(scope_path, raw=True)
        self.assertEqual(res.returncode, 2)
        self.assertIn("disposition", res.stderr)
        row_id = (f.saved().get("contract_matrix") or [{}])[0].get("id")
        suggested["question_dispositions"] = [
            {"id": "g1", "disposition": "deferred", "reason": "Owner deferred for now",
             "affects_rows": [row_id] if row_id else ["row-1"]}]
        scope_path.write_text(json.dumps(suggested))
        res_deferred = f.approve_scope(scope_path, raw=True)
        self.assertEqual(res_deferred.returncode, 2)
        self.assertIn("assumptions missing", res_deferred.stderr)
        suggested["assumptions"] = [{"question": "g1", "answer": "Analyst answer: use A"}]
        suggested["question_dispositions"] = [
            {"id": "g1", "disposition": "assumption", "answer": "Analyst answer: use A"}]
        scope_path.write_text(json.dumps(suggested))
        res2 = f.approve_scope(scope_path, raw=True)
        self.assertEqual(res2.returncode, 0, res2.stdout + res2.stderr)
        self.assertEqual(res2.returncode, 0)

    def test_wm05_rule_sources_validation(self):
        f = self.f
        cfg = dict(f.contract["workspace_config"])
        cfg["rule_files"] = ["../outside.txt"]
        bad = dict(f.contract, workspace_config=cfg)
        with self.assertRaises(delivery.ContractError):
            delivery.validate_contract(bad, enforce_reviewer_floor=False)
        missing_cfg = dict(f.contract["workspace_config"], rule_files=["missing-rule.md"])
        bad2 = dict(f.contract, workspace_config=missing_cfg)
        with unittest.mock.patch.dict(os.environ, {"SUPERVISED_DELIVERY_OFFLINE_FAKE": "1"}):
            delivery.validate_contract(bad2, enforce_reviewer_floor=False)
        res = subprocess.run(
            [sys.executable, str(delivery.__file__), "validate", str(f.contract_path),
             "--state-dir", str(f.directory / "state-validate-rule"), "--json"],
            capture_output=True, text=True, env=f.env(), timeout=30)
        self.assertEqual(res.returncode, 0, res.stdout + res.stderr)
        # Now point to missing file in contract file -> dry-run catches rule file missing
        f.contract["workspace_config"] = missing_cfg
        f.write_contract()
        res2 = subprocess.run(
            [sys.executable, str(delivery.__file__), "validate", str(f.contract_path),
             "--state-dir", str(f.directory / "state-validate-rule2"), "--json"],
            capture_output=True, text=True, env=f.env(), timeout=30)
        self.assertEqual(res2.returncode, 2, res2.stdout + res2.stderr)

    def test_discovery_external_change_recorded_and_run_continues(self):
        f = self.f
        target = f.repo_b / "rogue.txt"
        run = f.run(FAKE_DISCOVERY_SEQUENCE_JSON=json.dumps([valid_discovery_map()]),
                    FAKE_DISCOVERY_WRITE_PATH=str(target))
        self.assertEqual(run.returncode, 5, run.stdout + run.stderr)
        self.assertEqual(f.saved()["pending_owner_action"]["kind"], "scope_approval")
        self.assertIn(str(target.relative_to(f.workspace)), f.saved()["external_status_deltas"])


if __name__ == "__main__":
    unittest.main()
