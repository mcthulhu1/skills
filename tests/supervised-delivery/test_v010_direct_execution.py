"""Offline e2e tests for workspace Phase 2 direct-worktree execution (WM-09..WM-14, WM-19)."""
import copy
import hashlib
import json
import os
import pathlib
import shutil
import subprocess
import sys
import time
import unittest

from test_supervised_delivery import delivery
from test_v010_discovery_scope import WorkspaceFixture, make_git_repo, run_git, valid_discovery_map


CHECK_SCRIPT_OK = (
    "import os,pathlib,sys;"
    "flag=pathlib.Path(os.environ.get('FLAG_FILE', '/nonexistent'));"
    "p=pathlib.Path('src/%s.txt');"
    "ok=p.is_file() and p.read_text()==%r and not flag.exists();"
    "flag.touch() if flag.exists() else None;"
    "sys.exit(0 if ok else 1)"
)


def simple_check(repo_letter, content, flag_file=None):
    p_name = f"src/{repo_letter}.txt"
    cmd = [sys.executable, "-c",
           f"import pathlib,sys; p=pathlib.Path({p_name!r}); sys.exit(0 if p.is_file() and p.read_text()=={content!r} else 1)"]
    return cmd


class DirectWorkspaceCase(unittest.TestCase):
    def setUp(self):
        self.f = WorkspaceFixture()
        self.addCleanup(self.f.close)

    def add_repo(self, name, letter, expected_branch="feature/DEMO-1"):
        f = self.f
        repo = make_git_repo(f.workspace, name)
        f.contract["definition_of_done"]["checks"].append({
            "id": f"check-{letter}", "command": simple_check(letter, letter.upper() + "\n"),
            "timeout_seconds": 10, "external_call": False, "max_calls": 50, "repo": name,
        })
        f.write_contract()
        return repo

    def discovery_doc(self, change_specs, extra_not_required=None):
        rows = []
        for spec in change_specs:
            rel = spec["repo"]
            row = {
                "repo": rel, "disposition": "change", "reason": spec.get("reason", f"change {rel}"),
                "evidence": [{"path": "src/base.txt", "line": 1, "symbol": "base line 1"}],
                "allowed_writes": spec.get("allowed_writes") or ["src/**"],
                "expected_branch": spec.get("expected_branch") or "feature/DEMO-1",
                "base_branch": "main", "checks": spec["checks"],
                "depends_on": spec.get("depends_on") or [],
                "commit_title": spec.get("commit_title") or f"feat: update {rel}",
            }
            if spec.get("notes"):
                row["notes"] = spec["notes"]
            rows.append(row)
        for rel in (extra_not_required or []):
            rows.append({"repo": rel, "disposition": "not_required",
                         "reason": f"{rel} not needed for this contract",
                         "evidence": [{"repo": "svc-a", "path": "src/base.txt", "line": 1, "symbol": "base line 1"}]})
        matrix = [{"id": f"M-{i + 1}", "repos": [r["repo"]], "blocks": ["B1"], "spec_ref": f"spec-{r['repo']}",
                   "field_case": f"case {r['repo']}", "input_units_null": "null/unit",
                   "formula_guard": "guard", "expected": f"expected {r['repo']}",
                   "test_spec": f"test {r['repo']}"}
                  for i, r in enumerate(rows) if r["disposition"] == "change"]
        doc = {"summary": "multi repo impact", "repos": rows, "contract_matrix": matrix}
        return doc

    def run_phase1_and_approve(self, doc, scope_mutator=None, required_coverage=None):
        f = self.f
        if required_coverage is not None:
            f.contract["workspace_config"]["required_coverage_repos"] = required_coverage
        f.write_contract()
        run1 = f.run(FAKE_DISCOVERY_SEQUENCE_JSON=json.dumps([doc]))
        self.assertEqual(run1.returncode, 5, run1.stdout + run1.stderr)
        suggested = json.loads((f.state / "suggested-scope.json").read_text())
        suggested["assumptions"] = [{"question": "clarify", "answer": "Confirmed assumption body for prompts"}]
        if scope_mutator is not None:
            scope_mutator(suggested)
        scope_path = f.directory / "approved-scope.json"
        scope_path.write_text(json.dumps(suggested))
        dry = f.approve_scope(scope_path)
        self.assertEqual(dry.returncode, 0, dry.stdout + dry.stderr)
        digest = json.loads(dry.stdout)["scope_sha256"]
        applied = f.approve_scope(scope_path, confirm=digest)
        self.assertEqual(applied.returncode, 0, applied.stdout + applied.stderr)
        return suggested

    def make_branch(self, repo_path, branch):
        run_git(repo_path, "checkout", "-q", "-b", branch)

    def test_wm09_branch_required_owner_line_and_resume_after_branch_created(self):
        f = self.f
        doc = self.discovery_doc([
            {"repo": "svc-a", "checks": ["check-a"]},
            {"repo": "svc-b", "checks": ["check-b"]},
        ])
        self.run_phase1_and_approve(doc)
        script = {"svc-a": {"turns": [{"write": {"src/a.txt": "A\n"}}]},
                  "svc-b": {"turns": [{"write": {"src/b.txt": "B\n"}}]}}
        # Write script to a persistent env file via FAKE_WS_SCRIPT_JSON on run env (read once per run; fine for one run).
        script_json = json.dumps(script)
        run = f.run(FAKE_WS_SCRIPT_JSON=script_json)
        self.assertEqual(run.returncode, 5, run.stdout + run.stderr)
        saved = f.saved()
        self.assertEqual(saved["status"], "awaiting_owner")
        self.assertEqual(saved["pending_owner_action"]["kind"], "branch_required")
        self.assertEqual(saved["pending_owner_action"]["owner_line"],
                         "в svc-a нужна ветка feature/DEMO-1 от main")
        self.assertEqual(saved["pending_owner_action"]["repos"][0]["current_branch"], "main")
        self.assertEqual(len(f.calls("executor")), 0)
        self.assertEqual(delivery.repo_branch_name(str(f.repo_a)), "main")

        self.make_branch(f.repo_a, "feature/DEMO-1")
        self.make_branch(f.repo_b, "feature/DEMO-1")
        run2 = f.run(FAKE_WS_SCRIPT_JSON=script_json)
        self.assertEqual(run2.returncode, 0, run2.stdout + run2.stderr)
        saved2 = f.saved()
        self.assertEqual(saved2["status"], "completed")
        self.assertEqual((f.repo_a / "src/a.txt").read_text(), "A\n")
        self.assertEqual((f.repo_b / "src/b.txt").read_text(), "B\n")
        # Files already written directly in real repos; NO scratchpad workspace copy made
        self.assertFalse((f.state / "workspace").exists())
        self.assertTrue((f.state / "owner-commit.sh").is_file())
        self.assertTrue((f.state / "session-summary.json").is_file())
        summary = json.loads((f.state / "session-summary.json").read_text())
        self.assertTrue(summary["coverage_ok"])
        self.assertEqual(len(summary["handover_table"]), 2)
        self.assertTrue(any("reviewers" in summary for _ in [1]))

    def test_wm10_workspace_env_and_wave_checks_with_java_home(self):
        f = self.f
        env_check = f.contract["definition_of_done"]["checks"][0]
        env_check["env"] = {"JAVA_HOME": "/fake/jdk-25-home"}
        env_check["command"] = [
            "python3", "-c",
            "import os,pathlib,sys; ok = os.environ.get('JAVA_HOME') == '/fake/jdk-25-home' and "
            "pathlib.Path('src/a.txt').is_file() and pathlib.Path('src/a.txt').read_text() == 'A\\n'; "
            "sys.exit(0 if ok else 17)",
        ]
        f.write_contract()
        doc = self.discovery_doc([{"repo": "svc-a", "checks": ["check-a"]}])
        self.run_phase1_and_approve(doc, scope_mutator=lambda s: s.update(repos=[s["repos"][0]]),
                                    required_coverage=[])
        # Restrict required_coverage_repos explicitly so only svc-a needed (change from default two)
        self.make_branch(f.repo_a, "feature/DEMO-1")
        script = json.dumps({"svc-a": {"turns": [{"write": {"src/a.txt": "A\n"}}]}})
        run = f.run(FAKE_WS_SCRIPT_JSON=script)
        self.assertEqual(run.returncode, 0, run.stdout + run.stderr)
        check_results = [r for r in f.saved()["check_results_latest"].values() if r["id"] == "check-a"]
        self.assertEqual(check_results[0]["env"]["JAVA_HOME"], "/fake/jdk-25-home")

    def test_wm11_pre_dirty_protection_quarantine_and_git_add_abort(self):
        f = self.f
        (f.repo_a / "predirty.txt").write_text("owner dirty bytes\n", encoding="utf-8")
        (f.repo_a / "predirty-outside.txt").write_text("untouched pre-dirty\n", encoding="utf-8")
        doc = self.discovery_doc([
            {"repo": "svc-a", "checks": ["check-a"]},
            {"repo": "svc-b", "checks": ["check-b"]},
        ])
        self.run_phase1_and_approve(doc)
        self.make_branch(f.repo_a, "feature/DEMO-1")
        self.make_branch(f.repo_b, "feature/DEMO-1")
        self._head_a_before = delivery.repo_head_commit(str(f.repo_a))
        script = {
            "svc-a": {"turns": [
                {"write": {"src/a.txt": "A\n", "predirty-outside.txt": "clobbered\n", "rogue.txt": "rogue\n"}},
                {"write": {"src/a.txt": "A\n"}},
            ]},
            "svc-b": {"turns": [{"write": {"src/b.txt": "B\n"}}]},
        }
        run = f.run(FAKE_WS_SCRIPT_JSON=json.dumps(script), FAKE_EXECUTOR_COUNTER_FILE="src/churn.txt")
        self.assertEqual(run.returncode, 0, run.stdout + run.stderr)
        self.assertEqual((f.repo_a / "predirty-outside.txt").read_text(), "untouched pre-dirty\n")
        self.assertEqual((f.repo_a / "predirty.txt").read_text(), "owner dirty bytes\n")
        self.assertFalse((f.repo_a / "rogue.txt").exists())
        quarantined = list((f.state / "quarantine").rglob("rogue.txt"))
        self.assertTrue(quarantined, "unauthorized new file must be moved to quarantine, not deleted")
        exec_calls_a = [c for c in f.calls("executor") if pathlib.Path(c["cwd"]).name == "svc-a"]
        exec_calls_b = [c for c in f.calls("executor") if pathlib.Path(c["cwd"]).name == "svc-b"]
        self.assertEqual(len(exec_calls_a), 2, "svc-a retried once after out-of-scope violation")
        self.assertEqual(len(exec_calls_b), 1, "clean svc-b lane must NOT be re-run when svc-a violates scope")
        # owner-commit.sh stages only our changed files, never pre-dirty files or 'git add .'
        script_text = (f.state / "owner-commit.sh").read_text()
        self.assertIn("src/a.txt", script_text)
        self.assertIn("src/b.txt", script_text)
        self.assertNotIn("predirty", script_text)
        self.assertNotIn("git add .", script_text)
        self.assertNotIn("rogue", script_text)
        self.assertEqual(delivery.repo_branch_name(str(f.repo_a)), "feature/DEMO-1")
        # Git commits never made by launcher: HEAD unchanged from pre-run HEAD
        self.assertEqual(delivery.repo_head_commit(str(f.repo_a)), self._head_a_before)

    def test_wm11_git_add_fails_closed_immediately(self):
        f = self.f
        doc = self.discovery_doc([{"repo": "svc-a", "checks": ["check-a"]}])
        self.run_phase1_and_approve(doc, scope_mutator=lambda s: s.update(repos=[s["repos"][0]]),
                                    required_coverage=[])
        self.make_branch(f.repo_a, "feature/DEMO-1")
        script = {"svc-a": {"turns": [{"write": {"src/a.txt": "A\n"},
                                       "run": [["git", "add", "src/a.txt"]]}]}}
        run = f.run(FAKE_WS_SCRIPT_JSON=json.dumps(script))
        self.assertEqual(run.returncode, 3, run.stdout + run.stderr)
        self.assertEqual(f.saved()["status"], "failed")
        self.assertIn("Git state changed", run.stderr)
        self.assertEqual(len(f.calls("reviewer")), 0)

    def test_wm12_branch_and_head_drift_unit_checks(self):
        f = self.f
        doc = self.discovery_doc([{"repo": "svc-a", "checks": ["check-a"]}])
        self.run_phase1_and_approve(doc, scope_mutator=lambda s: s.update(repos=[s["repos"][0]]),
                                    required_coverage=[])
        self.make_branch(f.repo_a, "feature/DEMO-1")
        import unittest.mock
        with unittest.mock.patch.dict(os.environ, f.env()):
            instance = delivery.make_delivery(str(f.contract_path), str(f.state))
            instance.initialize()
            self.assertIsNone(instance.phase_preflight_scope())
            self.assertIn("svc-a", instance.state["repo_baselines_meta"])
            self.assertEqual(len(f.calls("executor")), 0)

        run_git(f.repo_a, "checkout", "-q", "-b", "other-branch")
        with unittest.mock.patch.dict(os.environ, f.env()):
            instance2 = delivery.make_delivery(str(f.contract_path), str(f.state))
            instance2.initialize()
            self.assertTrue(instance2.check_scope_drift_or_stop())
        saved = f.saved()
        self.assertEqual(saved["status"], "awaiting_owner")
        self.assertEqual(saved["pending_owner_action"]["kind"], "branch_required")
        self.assertEqual(saved["pending_owner_action"]["owner_line"],
                         "в svc-a нужна ветка feature/DEMO-1 от main")
        self.assertEqual(len(f.calls("executor")), 0)

        run_git(f.repo_a, "checkout", "-q", "feature/DEMO-1")
        run_git(f.repo_a, "-c", "user.name=fixture", "-c", "user.email=fixture@example.invalid",
                "-c", "commit.gpgsign=false", "-c", "core.hooksPath=/dev/null",
                "commit", "--allow-empty", "-q", "-m", "owner external commit")
        with unittest.mock.patch.dict(os.environ, f.env()):
            instance3 = delivery.make_delivery(str(f.contract_path), str(f.state))
            instance3.initialize()
            instance3.state["phase"] = "executor"
            instance3.state["status"] = "ready"
            self.assertTrue(instance3.check_scope_drift_or_stop())
            self.assertEqual(instance3.state["pending_owner_action"]["kind"], "head_drift")
        self.assertEqual(len(f.calls("executor")), 0)

    def test_wm13_topological_waves_parallel_lanes_and_failed_lane_only_retry(self):
        f = self.f
        # Repos: svc-a (wave0), svc-b & svc-c (wave1 depends on svc-a). max_parallel = 2.
        self.add_repo("svc-c", "c")
        flag_file = str(f.directory / "flaky-b-once.flag")
        # Modify check-b so it fails once using external flag file created on first run
        check_b = next(c for c in f.contract["definition_of_done"]["checks"] if c["id"] == "check-b")
        check_b["command"] = simple_check("b", "B\n", flag_file=flag_file)
        # simple_check touches flag only when exists; invert logic: fail when flag missing and create it
        check_b["command"] = [
            sys.executable, "-c",
            f"import pathlib,sys; p=pathlib.Path('src/b.txt'); fl=pathlib.Path({flag_file!r}); "
            "ok = p.is_file() and p.read_text()=='B\\n' and fl.exists(); "
            "fl.touch() if p.is_file() and not fl.exists() else None; sys.exit(0 if ok else 1)",
        ]
        f.contract["workspace_config"]["required_coverage_repos"] = ["svc-a", "svc-b", "svc-c"]
        f.write_contract()
        doc = self.discovery_doc([
            {"repo": "svc-a", "checks": ["check-a"], "commit_title": "feat: write a"},
            {"repo": "svc-b", "checks": ["check-b"], "depends_on": ["svc-a"], "commit_title": "feat: write b"},
            {"repo": "svc-c", "checks": ["check-c"], "depends_on": ["svc-a"], "commit_title": "feat: write c"},
        ])
        self.run_phase1_and_approve(doc)
        for repo in (f.repo_a, f.repo_b, self.f.workspace / "svc-c"):
            self.make_branch(repo, "feature/DEMO-1")
        script = {
            "svc-a": {"turns": [{"write": {"src/a.txt": "A\n"}}]},
            "svc-b": {"turns": [{"write": {"src/b.txt": "B\n"}}]},
            "svc-c": {"turns": [{"write": {"src/c.txt": "C\n"}}]},
        }
        run = f.run(FAKE_WS_SCRIPT_JSON=json.dumps(script), FAKE_LANE_SLEEP="0.35",
                    FAKE_EXECUTOR_COUNTER_FILE="src/churn.txt")
        self.assertEqual(run.returncode, 0, run.stdout + run.stderr)

        calls_a = [c for c in f.calls("executor") if pathlib.Path(c["cwd"]).name == "svc-a"]
        calls_b = [c for c in f.calls("executor") if pathlib.Path(c["cwd"]).name == "svc-b"]
        calls_c = [c for c in f.calls("executor") if pathlib.Path(c["cwd"]).name == "svc-c"]
        self.assertEqual(len(calls_a), 1, "upstream svc-a runs once and before dependents")
        self.assertEqual(len(calls_c), 1, "green svc-c must NOT be restarted when svc-b wave check is red")
        self.assertEqual(len(calls_b), 2, "only svc-b retries after its red wave check")
        # Topological order: svc-a executor finished before svc-b/svc-c start
        # Persistent per-repo session: codex thread IDs per cwd stable and resume used on second svc-b turn
        self.assertIn("resume", calls_b[1]["argv"][:3], calls_b[1]["argv"])
        self.assertNotIn("resume", calls_b[0]["argv"][:1], calls_b[0]["argv"])
        windows = []
        for start_file in f.logs.glob("lane-ws-*-start.json"):
            end_file = f.logs / start_file.name.replace("-start.json", "-end.json")
            if end_file.exists():
                s = json.loads(start_file.read_text())
                e = json.loads(end_file.read_text())
                windows.append((s["t"], e["t"], pathlib.Path(s["cwd"]).name, s["local_count"]))
        a_end = max(w[1] for w in windows if w[2] == "svc-a")
        b_starts = [w[0] for w in windows if w[2] in ("svc-b", "svc-c")]
        self.assertTrue(all(s > a_end for s in b_starts), f"wave 1 must start after wave 0 finishes: {windows}")
        b_w1 = [w for w in windows if w[2] == "svc-b" and w[3] == 1][0]
        c_w1 = [w for w in windows if w[2] == "svc-c" and w[3] == 1][0]
        self.assertTrue(b_w1[0] < c_w1[1] and c_w1[0] < b_w1[1],
                        f"svc-b and svc-c first turns must overlap in parallel: {b_w1} vs {c_w1}")



    def test_wm14_scope_expansion_stop_approve_and_resume(self):
        f = self.f
        repo_c = self.add_repo("svc-c", "c")
        doc = self.discovery_doc([{"repo": "svc-a", "checks": ["check-a"]}],
                                 extra_not_required=["svc-b", "svc-c"])
        self.run_phase1_and_approve(doc, required_coverage=["svc-a", "svc-b", "svc-c"])
        self.make_branch(f.repo_a, "feature/DEMO-1")
        marker_item = [{"repo": "svc-c", "expected_branch": "feature/DEMO-1", "base_branch": "main",
                        "evidence_file": "src/base.txt", "line": 1,
                        "reason": "Consumer in svc-c also needs update"}]
        extra_lines = "SCOPE_EXPANSION_REQUEST: " + json.dumps(marker_item)
        script1 = {"svc-a": {"turns": [{"write": {"src/a.txt": "A\n"}}]}}
        run1 = f.run(FAKE_WS_SCRIPT_JSON=json.dumps(script1), FAKE_EXECUTOR_FINAL_EXTRA_LINES=extra_lines)
        self.assertEqual(run1.returncode, 5, run1.stdout + run1.stderr)
        saved1 = f.saved()
        self.assertEqual(saved1["status"], "awaiting_owner")
        self.assertEqual(saved1["pending_owner_action"]["kind"], "scope_expansion")
        self.assertEqual(saved1["pending_owner_action"]["candidates"][0]["repo"], "svc-c")
        self.assertTrue((f.state / "suggested-expansion.json").is_file())
        self.assertEqual((f.repo_a / "src/a.txt").read_text(), "A\n")
        self.assertEqual(len(f.calls("executor")), 1)

        self.make_branch(repo_c, "feature/DEMO-1")
        delta = {"repos": [{"repo": "svc-c", "expected_branch": "feature/DEMO-1", "base_branch": "main",
                            "allowed_writes": ["src/**"], "checks": ["check-c"], "depends_on": []}]}
        delta_path = f.directory / "delta-scope.json"
        delta_path.write_text(json.dumps(delta))
        dry = f.approve_scope(delta_path, expansion=True)
        self.assertEqual(dry.returncode, 0, dry.stdout + dry.stderr)
        dj = json.loads(dry.stdout)
        self.assertEqual(dj["scope_version"], 2)
        applied = f.approve_scope(delta_path, confirm=dj["scope_sha256"], expansion=True)
        self.assertEqual(applied.returncode, 0, applied.stdout + applied.stderr)

        script2 = {"svc-c": {"turns": [{"write": {"src/c.txt": "C\n"}}]}}
        run2 = f.run(FAKE_WS_SCRIPT_JSON=json.dumps(script2), FAKE_EXECUTOR_FINAL_EXTRA_LINES=extra_lines)
        self.assertEqual(run2.returncode, 0, run2.stdout + run2.stderr)
        saved2 = f.saved()
        self.assertEqual(saved2["status"], "completed")
        self.assertEqual(saved2["scope_version"], 2)
        calls_a = [c for c in f.calls("executor") if pathlib.Path(c["cwd"]).name == "svc-a"]
        calls_c = [c for c in f.calls("executor") if pathlib.Path(c["cwd"]).name == "svc-c"]
        self.assertEqual(len(calls_a), 1, "already-executed unchanged repo must not be re-run after expansion")
        self.assertEqual(len(calls_c), 1, "new scope-expansion repo executor runs once")
        table = {r["repo"]: r for r in saved2["coverage_table"]}
        self.assertEqual(table["svc-a"]["disposition"], "changed")
        self.assertEqual(table["svc-b"]["disposition"], "not_required")
        self.assertEqual(table["svc-c"]["disposition"], "changed")
        commit_script = (f.state / "owner-commit.sh").read_text()
        self.assertIn("svc-a", commit_script)
        self.assertIn("svc-c", commit_script)
        git_cmds = [line for line in commit_script.splitlines() if line.startswith("git -C")]
        self.assertEqual(len(git_cmds), 4)
        self.assertFalse(any("/svc-b " in line for line in git_cmds), git_cmds)

    def test_wm14_unverified_expansion_marker_ignored_without_stop(self):
        f = self.f
        doc = self.discovery_doc([{"repo": "svc-a", "checks": ["check-a"]}],
                                 extra_not_required=["svc-b"])
        self.run_phase1_and_approve(doc)
        self.make_branch(f.repo_a, "feature/DEMO-1")
        bad_item = [{"repo": "svc-b", "evidence_file": "src/DOES-NOT-EXIST.txt", "reason": "unverified"}]
        extra_lines = "SCOPE_EXPANSION_REQUEST: " + json.dumps(bad_item)
        script = {"svc-a": {"turns": [{"write": {"src/a.txt": "A\n"}}]}}
        run = f.run(FAKE_WS_SCRIPT_JSON=json.dumps(script), FAKE_EXECUTOR_FINAL_EXTRA_LINES=extra_lines)
        self.assertEqual(run.returncode, 0, run.stdout + run.stderr)
        saved = f.saved()
        self.assertEqual(saved["status"], "completed")
        self.assertTrue(saved.get("ignored_scope_requests"))


if __name__ == "__main__":
    unittest.main()
