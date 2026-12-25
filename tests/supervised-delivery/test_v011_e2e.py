"""v0.11 combined end-to-end workspace test (offline fake CLI, full state machine and CLI owner commands)."""
import hashlib
import json
import os
import pathlib
import pwd
import shlex
import signal
import stat
import subprocess
import sys
import tempfile
import time
import unittest
import unittest.mock

from test_supervised_delivery import FAKE, LAUNCHER, Fixture, delivery
from test_v010_discovery_scope import WorkspaceFixture, run_git
from test_v011_part_a_lanes import exact_lane
from test_v011_part_a_matrix import full_plan
from sd_engine.adapters import kimi as sd_kimi
from sd_engine import files as sd_files
from sd_engine import process as sd_process
from sd_engine import read_only as sd_read_only
from sd_engine import runtime as sd_runtime
from v011_common import WsV011Case


def git_out(repo, *args):
    return subprocess.run(["git", "-C", str(repo), *args], check=True,
                          capture_output=True, text=True).stdout.strip()


class CombinedWorkspaceEndToEndTest(WsV011Case):
    def test_full_pipeline_two_lanes_publish_dismissed_and_valid_findings_idea_and_commit_script(self):
        f = self.f
        f.contract["workspace_config"]["max_parallel_discovery"] = 2
        f.write_contract()

        doc = self.discovery_doc([
            {"repo": "svc-a", "checks": ["check-a"], "publish_after": True,
             "commit_title": "feat: publish library artifact"},
            {"repo": "svc-b", "checks": ["check-b"], "depends_on": ["svc-a"],
             "commit_title": "feat: consume library artifact"},
        ])
        run_p0 = self.run_phase1(doc)
        st0 = f.saved()
        self.assertEqual(st0.get("phase0_pipeline_version"), 2)
        self.assertEqual(st0["pending_owner_action"]["kind"], "scope_approval")
        self.assertEqual(len(f.calls("discovery")), 2, "two analyst lanes must run in Phase 0")
        self.assertEqual(len(f.calls("architect")), 2)
        self.assertEqual(len(f.calls("controller")), 1, "one chief acceptance call")
        self.assertTrue(st0.get("chief_acceptance"))
        self.assertEqual(len(f.calls("executor")), 0, "no executor call before owner scope approval")

        self.approve_scope()
        self.make_branch(f.repo_a)
        self.make_branch(f.repo_b)

        idea_dir = f.workspace / ".idea"
        idea_dir.mkdir(exist_ok=True)
        idea_file = idea_dir / "workspace.xml"
        idea_file.write_text("<project>before</project>\n", encoding="utf-8")

        script = json.dumps({
            "svc-a": {"turns": [{"write": {"src/a.txt": "A\n"}}]},
            "svc-b": {"turns": [
                {"write": {"src/b.txt": "B\n", "src/detail.txt": "bad-value\n"}},
                {"write": {"src/b.txt": "B\n", "src/detail.txt": "good-value\n"}},
            ]},
        })

        run_lib = f.run(FAKE_WS_SCRIPT_JSON=script,
                        FAKE_REVIEWER_PRODUCT_WRITE_ONCE=str(idea_file))
        self.assertEqual(run_lib.returncode, 5, run_lib.stdout + run_lib.stderr)
        st_lib = f.saved()
        self.assertEqual(st_lib["pending_owner_action"]["kind"], "publish_required")
        self.assertEqual(st_lib["pending_owner_action"]["repo"], "svc-a")
        self.assertTrue(st_lib.get("external_status_deltas"),
                        "unrelated .idea change must be recorded in external_status_deltas")
        self.assertIn("workspace.xml", json.dumps(st_lib["external_status_deltas"]))
        self.assertEqual(idea_file.read_text(encoding="utf-8"),
                         "reviewer unauthorized write once\n", "launcher must not roll back .idea")

        run_git(f.repo_a, "add", "src/a.txt")
        run_git(f.repo_a, "-c", "user.name=owner", "-c", "user.email=owner@example.invalid",
                "-c", "commit.gpgsign=false", "commit", "-q", "-m", "feat: publish library artifact")
        lib_published_head = git_out(f.repo_a, "rev-parse", "HEAD")
        dry_pub = self.cli_json(["record-publish", "--state-dir", str(f.state),
                                 "--repo", "svc-a", "--artifact-version", "1.4.2"])
        self.assertEqual(dry_pub[0].returncode, 0, dry_pub[0].stdout + dry_pub[0].stderr)
        self.assertFalse(dry_pub[1]["applied"])
        pub_digest = dry_pub[1]["publish_sha256"]
        app_pub = self.cli_json(["record-publish", "--state-dir", str(f.state),
                                 "--repo", "svc-a", "--artifact-version", "1.4.2",
                                 "--confirm-publish-sha256", pub_digest])
        self.assertEqual(app_pub[0].returncode, 0, app_pub[0].stdout + app_pub[0].stderr)
        self.assertTrue(app_pub[1]["applied"])

        reviewer_ids = [r["id"] for r in f.contract["reviewers"]]
        rev_seq = {rid: (["reject", "pass", "pass"] if i == 0 else ["pass"])
                   for i, rid in enumerate(reviewer_ids)}
        rev_seq[reviewer_ids[0]][0] = {
            "verdict": "reject", "summary": "one valid defect and one disputable defect",
            "findings": [
                {"id": "valid-1", "severity": "P1", "spec_ref": "library consumer detail",
                 "file": "svc-b/src/detail.txt:1",
                 "scenario": "detail.txt carries bad-value", "expected": "good-value",
                 "actual": "bad-value", "minimal_fix": "write good-value to src/detail.txt"},
                {"id": "dismiss-1", "severity": "P1", "spec_ref": "consumer format",
                 "file": "svc-b/src/b.txt:1",
                 "scenario": "reviewer prefers C content", "expected": "C",
                 "actual": "B", "minimal_fix": "write C"},
            ],
        }
        dispute = ('FINDING_DISPUTE: [{"id": "dismiss-1", '
                   '"reason": "check-b and spec pin exact B content", "spec_ref": "consumer format", '
                   '"evidence": [{"path": "svc-b/src/b.txt", "line": 1}]}]')
        seq_env = {"FAKE_WS_SCRIPT_JSON": script, "FAKE_REVIEWER_SEQUENCE_JSON": json.dumps(rev_seq)}
        run_dep = f.run(FAKE_EXECUTOR_FINAL_TEXT=dispute, **seq_env)
        self.assertEqual(run_dep.returncode, 5, run_dep.stdout + run_dep.stderr)
        st_dispute = f.saved()
        self.assertEqual(st_dispute["status"], "awaiting_owner")
        self.assertEqual(st_dispute["pending_owner_action"]["kind"], "finding_dispute")
        self.assertEqual((f.repo_b / "src/detail.txt").read_text(encoding="utf-8"),
                         "good-value\n", "executor must fix the valid finding before disputing the other")
        self.assertTrue(any(d.get("origin_id") == "dismiss-1"
                            for d in st_dispute["pending_owner_action"].get("disputes") or []))

        res_path = f.directory / "dispute-resolutions.json"
        res_path.write_text(json.dumps({"resolutions": [
            {"id": "dismiss-1", "decision": "dismiss",
             "reason": "Owner verified check-b and spec require B"}]}), encoding="utf-8")
        dry_res = self.cli_json(["resolve-findings", "--state-dir", str(f.state), "--file", str(res_path)])
        self.assertEqual(dry_res[0].returncode, 0, dry_res[0].stdout + dry_res[0].stderr)
        app_res = self.cli_json(["resolve-findings", "--state-dir", str(f.state), "--file", str(res_path),
                                 "--confirm-resolution-sha256", dry_res[1]["resolution_sha256"]])
        self.assertEqual(app_res[0].returncode, 0, app_res[0].stdout + app_res[0].stderr)

        exec_before_final = len(f.calls("executor"))
        run_final = f.run(**seq_env)
        self.assertEqual(run_final.returncode, 0, run_final.stdout + run_final.stderr)
        st_final = f.saved()
        self.assertEqual(st_final["status"], "completed")
        self.assertTrue(st_final.get("coverage_ok"))
        self.assertEqual(len(f.calls("executor")), exec_before_final,
                         "dismiss resolution resumes checks directly without another executor turn")
        self.assertTrue(any(d.get("origin_id") == "dismiss-1" for d in st_final.get("dismissed_findings") or []))
        rev_prompts_with_dismiss = [
            p for p in f.state.rglob("prompt.txt")
            if "OWNER DISMISSED FINDINGS" in p.read_text(encoding="utf-8", errors="replace")
            and "Owner verified check-b and spec require B" in p.read_text(encoding="utf-8", errors="replace")
        ]
        self.assertTrue(rev_prompts_with_dismiss, "final reviewers must see owner-dismissed finding context")

        summary = json.loads((f.state / "session-summary.json").read_text(encoding="utf-8"))
        self.assertEqual(summary["quality"]["disputes"], 1)
        self.assertGreaterEqual(summary["quality"]["review_rounds"], 2)

        script_path = f.state / "owner-commit.sh"
        self.assertTrue(script_path.is_file())
        self.assertEqual(stat.S_IMODE(os.stat(script_path).st_mode), 0o700)
        bash_n = subprocess.run(["bash", "-n", str(script_path)], capture_output=True, text=True, timeout=15)
        self.assertEqual(bash_n.returncode, 0, bash_n.stderr)
        script_text = script_path.read_text(encoding="utf-8")
        self.assertIn("git -C", script_text)
        self.assertIn("src/b.txt", script_text)
        self.assertIn("src/detail.txt", script_text)
        self.assertNotIn("git add .", script_text)
        self.assertNotIn(".idea", script_text)

        run_env = dict(os.environ)
        run_env.update({"GIT_AUTHOR_NAME": "owner", "GIT_AUTHOR_EMAIL": "owner@example.invalid",
                        "GIT_COMMITTER_NAME": "owner", "GIT_COMMITTER_EMAIL": "owner@example.invalid",
                        "GIT_CONFIG_NOSYSTEM": "1"})
        applied = subprocess.run(["bash", str(script_path)], capture_output=True, text=True,
                                 env=run_env, timeout=60)
        self.assertEqual(applied.returncode, 0, applied.stdout + applied.stderr)
        svc_b_commit_msg = git_out(f.repo_b, "log", "-1", "--format=%s")
        self.assertEqual(svc_b_commit_msg, "feat: consume library artifact")
        committed_files = git_out(f.repo_b, "show", "--name-only", "--format=", "HEAD").split()
        self.assertIn("src/b.txt", committed_files)
        self.assertIn("src/detail.txt", committed_files)
        self.assertEqual(git_out(f.repo_b, "status", "--porcelain"), "")
        self.assertEqual(git_out(f.repo_a, "rev-parse", "HEAD"), lib_published_head,
                         "already committed published library file is not committed a second time")


ARCH_T2_APPROVE = {"decision": "approve", "findings": [], "notes": [], "repo_resolutions": []}
CHIEF_ACCEPT = {"decision": "accept", "digest": "$DIGEST",
                "reasons": "Phase 0 map and matrix cover the task and definition of done.", "risks": []}


class RecoveryAndRoleGuardTests(WsV011Case):
    def setUp(self):
        prev_deadline = sd_runtime.WALL_DEADLINE
        self.addCleanup(setattr, sd_runtime, "WALL_DEADLINE", prev_deadline)
        super().setUp()

    def _env_fn(self, fx):
        return fx.environment if hasattr(fx, "environment") else fx.env

    def _run_argv(self, fx):
        argv = [sys.executable, str(LAUNCHER), "run", str(fx.contract_path), "--state-dir", str(fx.state)]
        if not (fx.state / "state.json").exists():
            argv += ["--confirm-contract-sha256", hashlib.sha256(fx.contract_path.read_bytes()).hexdigest()]
        return argv

    def _plain_run(self, fx, extra_env=None):
        return subprocess.run(self._run_argv(fx), capture_output=True, text=True,
                              env=self._env_fn(fx)(**(extra_env or {})), timeout=180)

    def _popen_run(self, fx, extra_env=None):
        proc = subprocess.Popen(self._run_argv(fx), stdout=subprocess.PIPE, stderr=subprocess.PIPE,
                                text=True, env=self._env_fn(fx)(**(extra_env or {})))

        def reap():
            if proc.poll() is None:
                proc.kill()
            try:
                proc.communicate(timeout=10)
            except Exception:
                pass

        self.addCleanup(reap)
        return proc

    def _wait_markers(self, log_dir, names, proc):
        deadline = time.monotonic() + 30
        while time.monotonic() < deadline and not all((log_dir / n).exists() for n in names):
            if proc.poll() is not None:
                out, err = proc.communicate(timeout=5)
                self.fail(f"launcher exited early rc={proc.returncode}: {out} {err}")
            time.sleep(0.05)
        self.assertTrue(all((log_dir / n).exists() for n in names),
                        f"missing sleeping markers: {names}")

    def _kill_proc_and_children(self, proc, role, fx, min_calls=1):
        try:
            proc.kill()
        except OSError:
            pass
        try:
            proc.communicate(timeout=10)
        except subprocess.TimeoutExpired:
            pass
        deadline = time.monotonic() + 5
        while time.monotonic() < deadline and len(fx.calls(role)) < min_calls:
            time.sleep(0.05)
        for rec in fx.calls(role):
            try:
                os.kill(rec["pid"], signal.SIGKILL)
            except OSError:
                pass
        self._wait_shared_lock_free(fx)

    def _wait_shared_lock_free(self, fx):
        home = pwd.getpwuid(os.getuid()).pw_dir
        repo = fx.saved().get("repository") or str(fx.state)
        identity = hashlib.sha256(str(repo).encode("utf-8", "surrogateescape")).hexdigest()
        lock_path = os.path.join(home, ".local", "state", "supervised-delivery", "locks", identity + ".lock")
        deadline = time.monotonic() + 10
        while time.monotonic() < deadline:
            try:
                with delivery.FileLock(lock_path):
                    return
            except delivery.LockBusy:
                time.sleep(0.05)
        self.fail("killed launcher children did not release the shared lock")

    def _make_in_process_delivery(self, fx):
        sha = hashlib.sha256(fx.contract_path.read_bytes()).hexdigest()
        return delivery.make_delivery(str(fx.contract_path), str(fx.state), sha)

    def _single_fixture(self, size="S"):
        fx = Fixture()
        self.addCleanup(fx.close)
        if size != "S":
            fx.contract["task_size"] = size
            fx.add_fake_architect()
        fx.write_contract()
        return fx

    def _ws_exact_env(self, fx):
        fx.contract["workspace_config"]["discovery_lane_split"] = [["svc-a"], ["svc-b"]]
        fx.write_contract()
        lane0 = exact_lane("lane-0", "svc-a", "check-a", "R0")
        lane1 = exact_lane("lane-1", "svc-b", "check-b", "R1")
        t1 = {"expected_change_repos": ["svc-a", "svc-b"], "consumers": [],
              "dependency_order": ["svc-a", "svc-b"], "key_rules": ["key rule"]}
        return {"FAKE_DISCOVERY_BY_LANE_JSON": json.dumps({"lane-0": [lane0], "lane-1": [lane1]}),
                "FAKE_ARCHITECT_SEQUENCE_JSON": json.dumps([t1, ARCH_T2_APPROVE]),
                "FAKE_CHIEF_SEQUENCE_JSON": json.dumps([CHIEF_ACCEPT])}

    def _single_env(self, reviewer_seq=None):
        plan = {"action": "execute", "checkpoint": "c1", "instruction": "Write result.txt done.",
                "final": True, "checks": ["content"], "artifacts": ["result.txt"], "matrix_rows": []}
        env = {"FAKE_PLAN_DECISION_JSON": json.dumps(plan), "FAKE_START_CORRECT": "1"}
        if reviewer_seq is not None:
            env["FAKE_REVIEWER_SEQUENCE_JSON"] = json.dumps({"fresh": reviewer_seq})
        return env

    def _open_intents(self, state):
        return [i for i in state["intents"] if i["status"] in ("intended", "started", "reconciliation_required")]

    def _printed_commands(self, text):
        prefix = shlex.quote(sys.executable) + " "
        lines = [ln for ln in text.splitlines() if ln.startswith(prefix)]
        self.assertTrue(lines, f"no paste-ready commands printed:\n{text}")
        for line in lines:
            self.assertNotIn("<", line, f"placeholder left in command: {line}")
            self.assertIn(str(LAUNCHER), line)
        reconcile_lines = [ln for ln in lines if " reconcile " in ln]
        run_lines = [ln for ln in lines if " run " in ln]
        self.assertTrue(reconcile_lines, text)
        self.assertEqual(len(run_lines), 1, text)
        self.assertEqual(lines[-1], run_lines[0], "run command must come after all reconcile commands")
        return reconcile_lines, run_lines[0]

    def _run_shell_line(self, fx, line, extra_env=None):
        return subprocess.run(line, shell=True, capture_output=True, text=True,
                              env=self._env_fn(fx)(**(extra_env or {})), timeout=120)

    def _assert_pids_gone(self, pids, timeout=5):
        deadline = time.monotonic() + timeout
        remaining = list(pids)
        while remaining and time.monotonic() < deadline:
            remaining = []
            for pid in pids:
                try:
                    os.kill(pid, 0)
                    remaining.append(pid)
                except ProcessLookupError:
                    pass
                except PermissionError:
                    remaining.append(pid)
            if remaining:
                time.sleep(0.05)
        self.assertEqual(remaining, [], f"processes still alive: {remaining}")

    def test_bounded_lock_wait_acquires_after_release_and_gives_up_bounded(self):
        holder_script = ("import fcntl,os,time,sys; fd=os.open(sys.argv[1], os.O_CREAT|os.O_RDWR, 0o600); "
                         "fcntl.flock(fd, fcntl.LOCK_EX); time.sleep(float(sys.argv[2]))")
        with tempfile.TemporaryDirectory() as tmp:
            lock_path = str(pathlib.Path(tmp) / "test.lock")
            holder = subprocess.Popen([sys.executable, "-c", holder_script, lock_path, "0.7"])
            self.addCleanup(lambda: holder.poll() is None and holder.kill())
            time.sleep(0.15)
            started = time.monotonic()
            with sd_files.BoundedFileLocks([lock_path], wait_seconds=4.0) as locks:
                self.assertEqual(len(locks), 1)
                self.assertLess(time.monotonic() - started, 3.5, "must acquire once child releases")
            holder.wait(timeout=5)
            holder2 = subprocess.Popen([sys.executable, "-c", holder_script, lock_path, "3"])
            self.addCleanup(lambda: holder2.poll() is None and holder2.kill())
            time.sleep(0.15)
            started = time.monotonic()
            with self.assertRaises(delivery.LockBusy):
                with sd_files.BoundedFileLocks([lock_path], wait_seconds=0.4):
                    self.fail("must not acquire while child holds lock")
            elapsed = time.monotonic() - started
            self.assertGreaterEqual(elapsed, 0.35)
            self.assertLess(elapsed, 2.5)
            holder2.kill()
            holder2.wait(timeout=5)

    def test_analyst_kill_mid_wave_waits_for_child_lock_and_repeats_each_once(self):
        f = self.f
        env = self._ws_exact_env(f)
        kill_env = dict(env, FAKE_CALL_SLEEP_JSON=json.dumps({"discovery": {"1": 30, "2": 30}}))
        proc = self._popen_run(f, kill_env)
        self.addCleanup(lambda: proc.poll() is None and proc.kill())
        self._wait_markers(f.logs, ["discovery-1-sleeping", "discovery-2-sleeping"], proc)
        child_pids = [rec["pid"] for rec in f.calls("discovery")]
        proc.kill()
        proc.communicate(timeout=10)
        self._assert_pids_gone(child_pids)
        resumed = self._plain_run(f, env)
        self.assertEqual(resumed.returncode, 5, resumed.stdout + resumed.stderr)
        st = f.saved()
        self.assertEqual(st["pending_owner_action"]["kind"], "scope_approval", st["pending_owner_action"])
        self.assertEqual(len(f.calls("discovery")), 4, "two interrupted lanes each repeat once")
        repeats = [i for i in st["intents"] if i.get("automatic_repeat")]
        self.assertEqual(len(repeats), 2)
        self.assertTrue(all("reconciliation" not in i for i in repeats),
                        "automatic repeat is never recorded as an owner reconciliation decision")
        for i in repeats:
            self.assertNotIn("resume", i["argv"])
            self.assertNotIn("-S", i["argv"])
        self.assertEqual(self._open_intents(st), [])

    def test_kill_during_architect_chief_reviewer_repeats_once_fresh_and_keeps_prior_work(self):
        for role in ("architect", "chief", "reviewer"):
            with self.subTest(role=role):
                if role in ("architect", "chief"):
                    f = self._fresh_ws_fixture()
                    env = self._ws_exact_env(f)
                    cli_role = "architect" if role == "architect" else "controller"
                    sleep_map = {cli_role: {"1": 30}}
                    expected_calls = {"discovery": 2, "architect": 3 if role == "architect" else 2,
                                      "controller": 2 if role == "chief" else 1}
                else:
                    f = self._single_fixture("S")
                    env = self._single_env(["pass"])
                    cli_role = "reviewer"
                    sleep_map = {"reviewer": {"1": 30}}
                    expected_calls = {"reviewer": 2, "executor": 1}
                kill_env = dict(env, FAKE_CALL_SLEEP_JSON=json.dumps(sleep_map))
                proc = self._popen_run(f, kill_env)
                try:
                    self._wait_markers(f.logs, [f"{cli_role}-1-sleeping"], proc)
                    self._kill_proc_and_children(proc, cli_role, f, min_calls=1)
                    prior_controller_calls = len(f.calls("controller"))
                    resumed = self._plain_run(f, env)
                finally:
                    if proc.poll() is None:
                        proc.kill()
                        proc.wait(timeout=5)
                self.assertEqual(resumed.returncode, 0 if role == "reviewer" else 5,
                                 resumed.stdout + resumed.stderr)
                st = f.saved()
                if role != "reviewer":
                    self.assertEqual(st["pending_owner_action"]["kind"], "scope_approval")
                for r, cnt in expected_calls.items():
                    self.assertEqual(len(f.calls(r)), cnt, f"{role} recovery {r} call count")
                if role == "reviewer":
                    self.assertEqual(len(f.calls("controller")), prior_controller_calls)
                repeats = [i for i in st["intents"] if i.get("automatic_repeat")]
                self.assertEqual(len(repeats), 1, f"{role} must record exactly one automatic repeat intent")
                self.assertNotIn("reconciliation", repeats[0])
                self.assertNotIn("-S", repeats[0]["argv"])
                self.assertNotIn("resume", repeats[0]["argv"])
                self.assertEqual(self._open_intents(st), [])
                if role == "reviewer":
                    old_rev = [i for i in st["intents"] if i["kind"] == "reviewer" and not i.get("automatic_repeat")]
                    self.assertTrue(any(i["status"] == "superseded" and "reconciliation" not in i for i in old_rev))

        with self.subTest(role="codex_reviewer_fifo_after_launcher_death"):
            fx = self._single_fixture("S")
            self.assertEqual(fx.contract["reviewers"][0].get("cli", "codex"), "codex")
            base_env = self._single_env(["pass"])
            kill_env = dict(base_env, FAKE_REVIEWER_MODE="fifo-after-delay")
            proc = self._popen_run(fx, kill_env)
            self._wait_markers(fx.logs, ["reviewer-1-before-fifo"], proc)
            child_pid = fx.calls("reviewer")[0]["pid"]
            proc.kill()
            proc.communicate(timeout=10)
            self._assert_pids_gone([child_pid])
            resumed = self._plain_run(fx, base_env)
            self.assertEqual(resumed.returncode, 0, resumed.stdout + resumed.stderr)
            self.assertEqual(len(fx.calls("reviewer")), 2, "interrupted Codex reviewer repeats once after FIFO unblock")

    def _fresh_ws_fixture(self):
        fx = WorkspaceFixture()
        self.addCleanup(fx.close)
        fx.contract["architect"] = {
            "command": [sys.executable, str(FAKE), "architect"], "cli": "kimi",
            "model": "synthetic-arch-model", "provider": "moonshot", "effort": "high",
            "home": str(fx.directory / "arch-home"), "estimated_tokens": 10, "external_call": True,
            "timeout_seconds": 30}
        fx.contract["controller"] = {
            "command": [sys.executable, str(FAKE), "controller"], "cli": "kimi",
            "model": "synthetic-chief-model", "provider": "moonshot", "effort": "high",
            "home": str(fx.directory / "chief-home"), "estimated_tokens": 10, "external_call": True,
            "timeout_seconds": 30}
        fx.contract["budgets"]["architect_turns"] = 20
        fx.contract["budgets"]["controller_turns"] = 40
        fx.contract["budgets"]["discovery_turns"] = 30
        fx.write_contract()
        return fx

    def test_second_kill_during_automatic_repeat_stops_for_owner_recovery(self):
        for role in ("reviewer", "architect", "analyst", "chief"):
            with self.subTest(role=role):
                if role == "reviewer":
                    f = self._single_fixture("S")
                    base_env = self._single_env(["pass"])
                    cli_role = "reviewer"
                    p1_names = ["reviewer-1-sleeping"]
                    p2_names = ["reviewer-2-sleeping"]
                elif role == "architect":
                    f = self._fresh_ws_fixture()
                    base_env = self._ws_exact_env(f)
                    cli_role = "architect"
                    p1_names = ["architect-1-sleeping"]
                    p2_names = ["architect-2-sleeping"]
                elif role == "chief":
                    f = self._fresh_ws_fixture()
                    base_env = self._ws_exact_env(f)
                    cli_role = "controller"
                    p1_names = ["controller-1-sleeping"]
                    p2_names = ["controller-2-sleeping"]
                else:
                    f = self._fresh_ws_fixture()
                    base_env = self._ws_exact_env(f)
                    cli_role = "discovery"
                    p1_names = ["discovery-1-sleeping", "discovery-2-sleeping"]
                    p2_names = ["discovery-3-sleeping", "discovery-4-sleeping"]
                expected_open = len(p2_names)
                expected_before = len(p1_names) + len(p2_names)
                kill_env = dict(base_env, FAKE_CALL_SLEEP_JSON=json.dumps({cli_role: {"*": 30}}))
                p1 = self._popen_run(f, kill_env)
                self._wait_markers(f.logs, p1_names, p1)
                self._kill_proc_and_children(p1, cli_role, f, min_calls=len(p1_names))
                p2 = self._popen_run(f, kill_env)
                try:
                    self._wait_markers(f.logs, p2_names, p2)
                    self._kill_proc_and_children(p2, cli_role, f, min_calls=expected_before)
                finally:
                    for p in (p1, p2):
                        if p.poll() is None:
                            p.kill()
                            p.wait(timeout=5)
                third = self._plain_run(f, base_env)
                self.assertEqual(third.returncode, 5, third.stdout + third.stderr)
                st = f.saved()
                self.assertEqual(st["status"], "awaiting_owner")
                self.assertNotEqual(st["status"], "failed")
                action = st["pending_owner_action"]
                self.assertEqual(action["kind"], "read_only_interrupted", action)
                self.assertEqual(len(action["intent_ids"]), expected_open, action)
                self.assertEqual(len(self._open_intents(st)), expected_open)
                self.assertEqual(len(f.calls(cli_role)), expected_before,
                                 "interrupted repeat must never start a third call on bare run")
                rec_lines, run_line = self._printed_commands(third.stderr)
                self.assertEqual(len(rec_lines), expected_open)
                for line in rec_lines:
                    argv = shlex.split(line)
                    self.assertEqual(argv[argv.index("--decision") + 1], "record_failure")
                    obs_path = pathlib.Path(argv[argv.index("--observation") + 1])
                    self.assertTrue(obs_path.is_file(), str(obs_path))
                    obs = json.loads(obs_path.read_text(encoding="utf-8"))
                    self.assertEqual(obs["observed_outcome"], "failed")
                    self.assertNotIn("usage", obs["process"])
                    rec = self._run_shell_line(f, line, base_env)
                    self.assertEqual(rec.returncode, 0, rec.stdout + rec.stderr)
                self.assertIsNone(f.saved().get("pending_owner_action"),
                                  "pending_owner_action clears once last open call is reconciled")
                repeats_before = sum(1 for i in f.saved()["intents"] if i.get("automatic_repeat"))
                after = self._run_shell_line(f, run_line, base_env)
                self.assertIn(after.returncode, (0, 5), after.stdout + after.stderr)
                self.assertNotEqual(f.saved()["status"], "failed")
                expected_after = expected_open + (1 if role == "architect" else 0)
                self.assertEqual(len(f.calls(cli_role)) - expected_before, expected_after,
                                 "after record_failure each reconciled role call gets one new call "
                                 "(then normal Phase 0 steps continue)")
                self.assertEqual(sum(1 for i in f.saved()["intents"] if i.get("automatic_repeat")),
                                 repeats_before, "reconciled failure is never auto-repeated again")

    def test_finished_saved_responses_used_without_new_model_call(self):
        for role in ("architect", "analyst", "reviewer"):
            with self.subTest(role=role):
                real_atomic = sd_files.atomic_json
                fired = [False]
                if role == "architect":
                    fx = self._single_fixture("M")
                    env = {"FAKE_PLAN_DECISION_JSON": json.dumps(full_plan()),
                           "FAKE_ARCHITECT_SEQUENCE_JSON": json.dumps(
                               [{"decision": "approve", "findings": [], "notes": ["ok"]}])}
                    suffix = os.path.join("architect", "turn-0001", "process.json")
                elif role == "analyst":
                    fx = self._fresh_ws_fixture()
                    env = self._ws_exact_env(fx)
                    suffix = os.path.join("turn-0001-lane-0", "process.json")
                else:
                    fx = self._single_fixture("S")
                    rev = dict(fx.contract["reviewers"][0], cli="kimi", model="k3.2-flash",
                               provider="openai", effort="max", home=str(fx.directory / "rev-kimi-home"))
                    fx.contract["reviewers"] = [rev]
                    fx.contract["authorized_external_actions"] = [
                        delivery.role_action("controller", "", fx.contract["controller"]),
                        delivery.role_action("executor", "", fx.contract["executor"]),
                        delivery.role_action("reviewer", rev["id"], rev)]
                    fx.write_contract()
                    env = self._single_env(["pass"])
                    suffix = "process.json"

                def interrupt_process_json(path, value, suffix=suffix, role=role):
                    sp = str(path)
                    match = sp.endswith(suffix)
                    if role == "reviewer":
                        match = sp.endswith("process.json") and "/reviews/" in sp
                    if match and not fired[0]:
                        fired[0] = True
                        raise KeyboardInterrupt()
                    real_atomic(path, value)

                env_full = (fx.environment(**env) if hasattr(fx, "environment") else fx.env(**env))
                with unittest.mock.patch.dict(os.environ, env_full), \
                        unittest.mock.patch.object(sd_files, "atomic_json", side_effect=interrupt_process_json):
                    inst1 = self._make_in_process_delivery(fx)
                    with self.assertRaises(delivery.Interrupted):
                        inst1.run()
                kind_before = "discovery" if role == "analyst" else role
                count_before = sum(1 for i in fx.saved()["intents"] if i["kind"] == kind_before)
                with unittest.mock.patch.dict(os.environ, env_full):
                    inst2 = self._make_in_process_delivery(fx)
                    rc2 = inst2.run()
                self.assertEqual(rc2, 0 if role == "reviewer" else 5)
                if role == "reviewer":
                    self.assertEqual(len(fx.calls("reviewer")), 1, "valid saved reviewer verdict must be reused")
                    self.assertEqual(fx.saved()["reviewer_calls"], 1)
                else:
                    self.assertEqual(fx.saved()["pending_owner_action"]["kind"], "scope_approval"
                                     if role == "analyst" else "matrix_approval")
                    if role == "architect":
                        self.assertEqual(len(fx.calls("architect")), 1, "saved architect response must be reused")
                        self.assertEqual(len(fx.calls("controller")), 1, "saved plan decision must be reused")
                    else:
                        self.assertEqual(len(fx.calls("discovery")), 2,
                                         "both saved lane responses must be reused without new lane calls")
                    count_after = sum(1 for i in fx.saved()["intents"] if i["kind"] == kind_before)
                    self.assertEqual(count_after, count_before, "reusing saved responses admits no new intents")

    def test_executor_kill_never_repeats_and_stops_recoverable_with_files_and_command(self):
        fx = self._single_fixture("S")
        fx.contract["executor"] = dict(fx.contract["executor"], cli="kimi", model="k3.2-flash",
                                       provider="openai", effort="max",
                                       home=str(fx.directory / "exec-kimi-home"))
        fx.contract["authorized_external_actions"] = [
            delivery.role_action("controller", "", fx.contract["controller"]),
            delivery.role_action("executor", "", fx.contract["executor"]),
            delivery.role_action("reviewer", fx.contract["reviewers"][0]["id"], fx.contract["reviewers"][0])]
        fx.write_contract()
        env = self._single_env()
        kill_env = dict(env, FAKE_CALL_SLEEP_JSON=json.dumps({"executor": {"1": 30}}))
        proc = self._popen_run(fx, kill_env)
        try:
            self._wait_markers(fx.logs, ["executor-1-sleeping"], proc)
            (fx.state / "workspace" / "result.txt").write_text("partial\n", encoding="utf-8")
            self._kill_proc_and_children(proc, "executor", fx, min_calls=1)
            resumed = self._plain_run(fx, env)
        finally:
            if proc.poll() is None:
                proc.kill()
                proc.wait(timeout=5)
        self.assertEqual(resumed.returncode, 5, resumed.stdout + resumed.stderr)
        st = fx.saved()
        self.assertEqual(st["status"], "awaiting_owner")
        self.assertNotEqual(st["status"], "failed")
        self.assertEqual(st["phase"], "executor")
        action = st["pending_owner_action"]
        self.assertEqual(action["kind"], "executor_interrupted")
        self.assertIn("result.txt", action["changed_files"])
        self.assertIn("reconcile", action["command"])
        self.assertIn(str(action["intent_id"]), action["command"])
        self.assertIn("result.txt", resumed.stderr)
        self.assertIn("reconcile", resumed.stderr)
        self.assertEqual(len(fx.calls("executor")), 1)

        again = self._plain_run(fx, env)
        self.assertEqual(again.returncode, 5)
        self.assertEqual(len(fx.calls("executor")), 1, "bare run must never auto-repeat an interrupted executor")
        status_proc = subprocess.run([sys.executable, str(LAUNCHER), "status", "--state-dir", str(fx.state)],
                                     capture_output=True, text=True, env=fx.environment(), timeout=30)
        self.assertEqual(status_proc.returncode, 0, status_proc.stderr)
        for prefix in ("CURRENT_STEP=", "LAST_PROGRESS=", "WAITING_FOR=", "WAITING_UNTIL="):
            line = next((ln for ln in status_proc.stdout.splitlines() if ln.startswith(prefix)), None)
            self.assertIsNotNone(line, f"missing {prefix} in status output")
            self.assertTrue(line.split("=", 1)[1].strip(), f"empty {prefix} value")

        intent = next(i for i in st["intents"] if i["intent_id"] == action["intent_id"])
        reserved_before = dict(intent["reserved"])
        self.assertGreater(reserved_before.get("estimated_tokens", 0), 0)
        self.assertIn("max_total_tokens", fx.contract["budgets"])
        rec_lines, run_line = self._printed_commands(resumed.stderr)
        self.assertEqual(len(rec_lines), 1)
        argv = shlex.split(rec_lines[0])
        obs_path = pathlib.Path(argv[argv.index("--observation") + 1])
        obs = json.loads(obs_path.read_text(encoding="utf-8"))
        self.assertEqual(obs["observed_outcome"], "failed")
        self.assertNotIn("usage", obs["process"])
        rec = self._run_shell_line(fx, rec_lines[0], env)
        self.assertEqual(rec.returncode, 0, rec.stdout + rec.stderr)
        st_rec = fx.saved()
        self.assertEqual(st_rec["status"], "ready")
        self.assertIsNone(st_rec.get("pending_owner_action"))
        rec_intent = next(i for i in st_rec["intents"] if i["intent_id"] == action["intent_id"])
        self.assertEqual(rec_intent["reserved"], reserved_before,
                         "unknown usage after record_failure keeps the budget reservation")
        self.assertEqual(rec_intent["actual"]["availability"], "unknown")
        after = self._run_shell_line(fx, run_line, env)
        self.assertEqual(after.returncode, 0, after.stdout + after.stderr)
        self.assertEqual(len(fx.calls("executor")), 2, "only owner reconciliation authorizes the next executor turn")

    def test_workspace_executor_kill_stops_recoverably_without_repeat(self):
        f = self.f
        env = self._ws_exact_env(f)
        f.contract["max_parallel_executors"] = 1
        for cid, repo in (("check-a", "svc-a"), ("check-b", "svc-b")):
            f.contract["definition_of_done"]["checks"].append({
                "id": cid + "-ok", "command": [sys.executable, "-c", "import sys; sys.exit(0)"],
                "timeout_seconds": 10, "external_call": False, "max_calls": 50, "repo": repo})
        f.write_contract()
        p0 = f.run(**env)
        self.assertEqual(p0.returncode, 5, p0.stdout + p0.stderr)
        self.assertEqual(f.saved()["pending_owner_action"]["kind"], "scope_approval")
        st0 = f.saved()
        scope = json.loads((f.state / "suggested-scope.json").read_text(encoding="utf-8"))
        green_by_repo = {"svc-a": "check-a-ok", "svc-b": "check-b-ok"}
        for row in scope["repos"]:
            if row["repo"] in green_by_repo:
                row["checks"] = [green_by_repo[row["repo"]]]
            row["baseline_may_fail"] = []
        scope["confirmed_examples"] = [e["id"] for e in st0.get("phase0_examples") or []]
        scope["question_dispositions"] = []
        sp = f.directory / "explicit-scope.json"
        sp.write_text(json.dumps(scope), encoding="utf-8")
        dry = self.cli_json(["approve-scope", "--state-dir", str(f.state), "--scope-file", str(sp)])
        self.assertEqual(dry[0].returncode, 0, dry[0].stdout + dry[0].stderr)
        sha = dry[1]["scope_sha256"]
        app = self.cli_json(["approve-scope", "--state-dir", str(f.state), "--scope-file", str(sp),
                             "--confirm-scope-sha256", sha])
        self.assertEqual(app[0].returncode, 0, app[0].stdout + app[0].stderr)
        self.make_branch(f.repo_a)
        self.make_branch(f.repo_b)
        kill_env = dict(env, FAKE_CALL_SLEEP_JSON=json.dumps({"executor": {"*": 30}}),
                        FAKE_WS_SCRIPT_JSON=json.dumps({}))
        p1 = self._popen_run(f, kill_env)
        try:
            self._wait_markers(f.logs, ["executor-1-sleeping"], p1)
            self._kill_proc_and_children(p1, "executor", f, min_calls=1)
            resumed = self._plain_run(f, env)
        finally:
            if p1.poll() is None:
                p1.kill()
                p1.wait(timeout=5)
        self.assertEqual(resumed.returncode, 5, resumed.stdout + resumed.stderr)
        st = f.saved()
        self.assertEqual(st["status"], "awaiting_owner")
        self.assertEqual((st.get("pending_owner_action") or {}).get("kind"), "executor_interrupted",
                         st.get("pending_owner_action"))
        calls_after = len(f.calls("executor"))
        again = self._plain_run(f, env)
        self.assertEqual(again.returncode, 5)
        self.assertEqual(len(f.calls("executor")), calls_after, "workspace executor never auto-repeats")
        rec_lines, run_line = self._printed_commands(resumed.stderr)
        for line in rec_lines:
            rec = self._run_shell_line(f, line, env)
            self.assertEqual(rec.returncode, 0, rec.stdout + rec.stderr)
        self.assertIsNone(f.saved().get("pending_owner_action"))
        ws_script = {"svc-a": {"turns": [{"write": {"src/a.txt": "A\n"}}]},
                     "svc-b": {"turns": [{"write": {"src/b.txt": "B\n"}}]}}
        after = self._run_shell_line(f, run_line, dict(env, FAKE_WS_SCRIPT_JSON=json.dumps(ws_script)))
        self.assertIn(after.returncode, (0, 5), after.stdout + after.stderr)
        self.assertNotEqual(f.saved()["status"], "failed")
        self.assertGreater(len(f.calls("executor")), calls_after,
                           "reconciled workspace executor starts one new call")

    def test_single_architect_guard_before_process_and_session_after_guard(self):
        arch_ok = {"decision": "approve", "findings": [], "notes": ["ok"]}
        env = {"FAKE_PLAN_DECISION_JSON": json.dumps(full_plan()),
               "FAKE_ARCHITECT_SEQUENCE_JSON": json.dumps([arch_ok])}
        fx1 = self._single_fixture("M")
        guard_flags = []
        real_rp = sd_process.run_process

        def spy_run(command, cwd, stdout_path, stderr_path, timeout, **kw):
            if os.path.basename(str(stdout_path)).startswith("stdout") and "architect" in str(stdout_path):
                saved = json.loads((pathlib.Path(stdout_path).resolve().parents[2] / "state.json").read_text())
                guard_flags.append(saved.get("read_only_turn") is not None)
            return real_rp(command, cwd, stdout_path, stderr_path, timeout, **kw)

        with unittest.mock.patch.dict(os.environ, fx1.environment(**env)), \
                unittest.mock.patch.object(sd_process, "run_process", side_effect=spy_run):
            inst1 = self._make_in_process_delivery(fx1)
            rc = inst1.run()
        self.assertEqual(rc, 5)
        self.assertEqual(guard_flags, [True], "single architect read-only guard must start before the process")
        self.assertIsNotNone(fx1.saved().get("architect_session_id"))

        fx2 = self._single_fixture("M")

        def rogue_run(command, cwd, stdout_path, stderr_path, timeout, **kw):
            result = real_rp(command, cwd, stdout_path, stderr_path, timeout, **kw)
            if "architect" in str(stdout_path):
                (fx2.repository / "architect-wrote.txt").write_text("violation\n", encoding="utf-8")
            return result

        with unittest.mock.patch.dict(os.environ, fx2.environment(**env)), \
                unittest.mock.patch.object(sd_process, "run_process", side_effect=rogue_run):
            inst2 = self._make_in_process_delivery(fx2)
            with self.assertRaises(delivery.DeliveryError):
                inst2.run()
        st2 = fx2.saved()
        self.assertIsNone(st2.get("architect_session_id"), "session must not be accepted before guard passes")
        idir = fx2.state / "architect" / "turn-0001"
        prec = json.loads((idir / "process.json").read_text(encoding="utf-8"))
        self.assertEqual(prec["exit_code"], 0)
        intent = next(i for i in st2["intents"] if i["directory"] == "architect/turn-0001")
        self.assertNotIn(intent["status"], ("intended", "started", "reconciliation_required"))

    def test_exceptions_close_intent_record_process_keep_guard_until_next_run(self):
        env_ws = None
        for case in ("ws_architect", "ws_chief", "single_architect"):
            with self.subTest(case=case):
                raised = [False]
                real_parse = sd_read_only.parse_read_only_stream

                if case.startswith("ws"):
                    fx = self._fresh_ws_fixture()
                    env_ws = self._ws_exact_env(fx)
                    if case == "ws_architect":
                        t1 = json.loads(env_ws["FAKE_ARCHITECT_SEQUENCE_JSON"])[0]
                        env_ws = dict(env_ws, FAKE_ARCHITECT_SEQUENCE_JSON=json.dumps(
                            [t1, t1, ARCH_T2_APPROVE]))
                    fx.contract["workspace_config"]["max_discovery_protocol_retries"] = 0
                    fx.write_contract()
                    target_style = "architect" if case == "ws_architect" else "chief"
                    turn_rel = "architect/turn-0001" if case == "ws_architect" else "chief/turn-0001"
                    source = "architect_t1" if case == "ws_architect" else "chief_protocol"

                    def fake_parse(role_style, *args, **kw):
                        if role_style == target_style and not raised[0]:
                            raised[0] = True
                            raise UnicodeDecodeError("utf-8", b"\xff", 0, 1, "damaged session bytes")
                        return real_parse(role_style, *args, **kw)

                    with unittest.mock.patch.dict(os.environ, fx.env(**env_ws)), \
                            unittest.mock.patch.object(sd_read_only, "parse_read_only_stream", side_effect=fake_parse):
                        inst = self._make_in_process_delivery(fx)
                        rc1 = inst.run()
                    self.assertEqual(rc1, 5)
                    st1 = fx.saved()
                    self.assertEqual(st1["status"], "awaiting_owner", st1["status"])
                    self.assertEqual(st1["pending_owner_action"]["source"], source)
                    prec = json.loads((fx.state / turn_rel / "process.json").read_text(encoding="utf-8"))
                    self.assertEqual(prec["exit_code"], 0)
                    self.assertIsInstance(prec["argv"], list)
                    self.assertIn("duration_seconds", prec)
                    intent = next(i for i in st1["intents"] if i["directory"] == turn_rel)
                    self.assertIn(intent["status"], ("completed", "failed"))
                    self.assertIsNotNone(st1.get("read_only_turn"), "guard record kept for next run")

                    resumed = self._plain_run(fx, env_ws)
                    self.assertEqual(resumed.returncode, 5, resumed.stdout + resumed.stderr)
                    st2 = fx.saved()
                    self.assertEqual(st2["pending_owner_action"]["kind"], "scope_approval")
                    self.assertIsNone(st2.get("read_only_turn"))
                else:
                    fx = self._single_fixture("M")
                    env_s = {"FAKE_PLAN_DECISION_JSON": json.dumps(full_plan()),
                             "FAKE_ARCHITECT_SEQUENCE_JSON": json.dumps(
                                 [{"decision": "approve", "findings": [], "notes": ["ok"]}])}
                    real_verify = sd_kimi.verify_kimi_session
                    events = []

                    def bad_verify(sid, spec):
                        if spec.get("model") == "synthetic-arch-model" and not raised[0]:
                            raised[0] = True
                            events.append("parse")
                            raise delivery.DeliveryError("simulated architect identity failure")
                        return real_verify(sid, spec)

                    with unittest.mock.patch.dict(os.environ, fx.environment(**env_s)), \
                            unittest.mock.patch("sd_engine.adapters.kimi.verify_kimi_session", side_effect=bad_verify):
                        inst = self._make_in_process_delivery(fx)
                        orig_end = inst.end_read_only

                        def tracked_end(orig_end=orig_end, inst=inst):
                            turn = inst.state.get("read_only_turn") or {}
                            if turn.get("actor") == "architect":
                                events.append("end")
                            return orig_end()

                        inst.end_read_only = tracked_end
                        rc1 = inst.run()
                    self.assertEqual(rc1, 5)
                    st1 = fx.saved()
                    self.assertNotEqual(st1["status"], "failed")
                    self.assertEqual(st1["pending_owner_action"]["kind"], "matrix_approval")
                    self.assertEqual(events[:2], ["parse", "end"],
                                     f"guard record must be kept on exception and verified before retry: {events}")
                    prec = json.loads((fx.state / "architect" / "turn-0001" / "process.json").read_text(encoding="utf-8"))
                    self.assertEqual(prec["exit_code"], 0)
                    intent = next(i for i in st1["intents"] if i["directory"] == "architect/turn-0001")
                    self.assertIn(intent["status"], ("completed", "failed"))
                    self.assertEqual(len(fx.calls("architect")), 2)

    def test_chief_codex_unavailable_identity_rejected(self):
        f = self.f
        f.contract["workspace_config"]["max_discovery_protocol_retries"] = 0
        f.contract["discovery"].update({"cli": "kimi", "effort": "high", "model": "synthetic-disc-model",
                                        "provider": "moonshot"})
        f.contract["controller"] = dict(
            f.contract["controller"], cli="codex", model="gpt-6.3-astra", provider="openai",
            effort="medium", home=str(f.directory / "chief-codex-home"))
        f.write_contract()
        env = self._ws_exact_env(f)
        env["FAKE_ROLLOUT_MODE"] = "missing"
        run = f.run(**env)
        st = f.saved()
        self.assertIsNone(st.get("chief_acceptance"), "chief must not accept unavailable Codex identity")
        self.assertIsNone(st.get("chief_session_id"), "unavailable Codex chief session must not be persisted")
        self.assertEqual(st["pending_owner_action"]["kind"], "phase0_blocked")
        self.assertEqual(st["pending_owner_action"]["source"], "chief_protocol")

    def test_sigint_and_runner_abort_keep_open_intent_and_guard(self):
        arch_ok = {"decision": "approve", "findings": [], "notes": ["ok"]}
        single_env = {"FAKE_PLAN_DECISION_JSON": json.dumps(full_plan()),
                      "FAKE_ARCHITECT_SEQUENCE_JSON": json.dumps([arch_ok])}
        ws1 = self._fresh_ws_fixture()
        ws2 = self._fresh_ws_fixture()
        ws3 = self._fresh_ws_fixture()
        cases = [
            ("single_arch", self._single_fixture("M"), single_env, "architect", ["architect-1-sleeping"]),
            ("ws_arch", ws1, self._ws_exact_env(ws1), "architect", ["architect-1-sleeping"]),
            ("chief", ws2, self._ws_exact_env(ws2), "controller", ["controller-1-sleeping"]),
            ("lanes", ws3, self._ws_exact_env(ws3), "discovery",
             ["discovery-1-sleeping", "discovery-2-sleeping"]),
        ]
        for label, fx, base_env, cli_role, markers in cases:
            with self.subTest(sigint=label):
                kill_env = dict(base_env, FAKE_CALL_SLEEP_JSON=json.dumps({cli_role: {"1": 15}}))
                if label == "lanes":
                    kill_env["FAKE_CALL_SLEEP_JSON"] = json.dumps({"discovery": {"1": 15, "2": 15}})
                proc = self._popen_run(fx, kill_env)
                try:
                    self._wait_markers(fx.logs, markers, proc)
                    t0 = time.monotonic()
                    proc.send_signal(signal.SIGINT)
                    out, err = proc.communicate(timeout=8)
                except subprocess.TimeoutExpired:
                    self.fail(f"{label}: SIGINT waited for sleeping children instead of terminating them")
                finally:
                    if proc.poll() is None:
                        proc.kill()
                    for rec in fx.calls(cli_role):
                        try:
                            os.kill(rec["pid"], signal.SIGKILL)
                        except OSError:
                            pass
                elapsed = time.monotonic() - t0
                self.assertEqual(proc.returncode, 130, f"{label}: {out} {err}")
                self.assertLess(elapsed, 8)
                st = fx.saved()
                self.assertEqual(st["status"], "interrupted", st["status"])
                self.assertIsNotNone(st.get("read_only_turn"), f"{label}: read-only record was cleared")
                open_here = [i for i in self._open_intents(st)
                             if i["kind"] == ("controller" if label == "chief" else cli_role)]
                self.assertTrue(open_here, f"{label}: no open intent left after SIGINT")
                self._assert_pids_gone([rec["pid"] for rec in fx.calls(cli_role)])
                resumed = self._plain_run(fx, base_env)
                self.assertEqual(resumed.returncode, 5, resumed.stdout + resumed.stderr)
                expected_stop = "matrix_approval" if label == "single_arch" else "scope_approval"
                self.assertEqual(fx.saved()["pending_owner_action"]["kind"], expected_stop)

        role_envs = {
            "single_arch": ("M", single_env, "architect", "architect"),
            "ws_arch": ("ws", None, "architect", "architect"),
            "chief": ("ws", None, "controller", "controller"),
            "reviewer": ("S", self._single_env(["pass"]), "reviewer", "reviewer"),
        }
        real_rp = sd_process.run_process
        for role in role_envs:
            for exc in (delivery.Interrupted("ctrl-c"), KeyboardInterrupt(),
                        delivery.BudgetExhausted("wall-clock budget exhausted", "wall_seconds")):
                with self.subTest(runner_exc=(role, type(exc).__name__)):
                    mode, env, intent_kind, cli_role = role_envs[role]
                    fx = self._single_fixture(mode) if mode != "ws" else self._fresh_ws_fixture()
                    if env is None:
                        env = self._ws_exact_env(fx)

                    def raise_for_role(command, cwd, stdout_path, stderr_path, timeout, **kw):
                        if len(command) > 2 and command[2] == cli_role:
                            raise type(exc)(*exc.args)
                        return real_rp(command, cwd, stdout_path, stderr_path, timeout, **kw)

                    with unittest.mock.patch.dict(os.environ, self._env_fn(fx)(**env)), \
                            unittest.mock.patch.object(sd_process, "run_process", side_effect=raise_for_role):
                        inst = self._make_in_process_delivery(fx)
                        with self.assertRaises((delivery.Interrupted, KeyboardInterrupt, delivery.BudgetExhausted)):
                            inst.run()
                    st = fx.saved()
                    self.assertIsNotNone(st.get("read_only_turn"),
                                         f"{role}: read-only record must stay for next run recovery")
                    open_here = [i for i in self._open_intents(st) if i["kind"] == intent_kind]
                    self.assertTrue(open_here, f"{role}: intent must stay open, got {st['intents']}")

    def test_interrupted_executor_files_unknown_and_total(self):
        fx = self._single_fixture("S")
        with unittest.mock.patch.dict(os.environ, fx.environment(**self._single_env())):
            inst = self._make_in_process_delivery(fx)
            inst.run()
        inst.state["status"] = "running"
        inst.state["phase"] = "executor"
        inst.state["intents"].append({
            "intent_id": 999, "kind": "executor", "name": "", "directory": "executor/interrupted-probe",
            "argv": ["true"], "binding": {}, "status": "started", "paid": False, "reserved": {}})
        with unittest.mock.patch.object(inst, "snapshot_for", side_effect=OSError("unreadable tree")):
            with self.assertRaises(delivery.ScopeOwnerStop) as cm:
                inst.stop_for_interrupted_executor("executor/interrupted-probe")
        self.assertIn("unknown", str(cm.exception))
        self.assertIn("unreadable tree", str(cm.exception))
        self.assertEqual(inst.state["pending_owner_action"]["changed_files"], "unknown")

        with unittest.mock.patch.object(inst, "snapshot_for", return_value={}), \
                unittest.mock.patch.object(inst, "baseline", {}), \
                unittest.mock.patch("sd_engine.snapshots.changed_paths",
                                    return_value=[f"src/file-{i:03d}.py" for i in range(250)]):
            with self.assertRaises(delivery.ScopeOwnerStop) as cm2:
                inst.stop_for_interrupted_executor("executor/interrupted-probe")
        action = inst.state["pending_owner_action"]
        self.assertEqual(len(action["changed_files"]), 200)
        self.assertEqual(action["changed_files_total"], 250)
        self.assertIn("250", str(cm2.exception))

    def test_superseded_before_admit_gap_derives_repeat_link(self):
        arch_ok = {"decision": "approve", "findings": [], "notes": ["ok"]}
        single_env = {"FAKE_PLAN_DECISION_JSON": json.dumps(full_plan()),
                      "FAKE_ARCHITECT_SEQUENCE_JSON": json.dumps([arch_ok])}
        for role in ("reviewer", "single_arch", "analyst"):
            with self.subTest(role=role):
                if role == "reviewer":
                    fx = self._single_fixture("S")
                    base_env = self._single_env(["pass"])
                    intent_kind = "reviewer"
                    cli_role = "reviewer"
                elif role == "single_arch":
                    fx = self._single_fixture("M")
                    base_env = single_env
                    intent_kind = "architect"
                    cli_role = "architect"
                else:
                    fx = self._fresh_ws_fixture()
                    base_env = self._ws_exact_env(fx)
                    intent_kind = "discovery"
                    cli_role = "discovery"

                real_rp = sd_process.run_process

                def interrupt_role_process(command, cwd, stdout_path, stderr_path, timeout, **kw):
                    if len(command) > 2 and command[2] == cli_role:
                        if intent_kind == "discovery":
                            marker = pathlib.Path(stdout_path).parent / "started"
                            if not marker.exists():
                                marker.write_text("started\n", encoding="utf-8")
                        raise KeyboardInterrupt()
                    return real_rp(command, cwd, stdout_path, stderr_path, timeout, **kw)

                with unittest.mock.patch.dict(os.environ, self._env_fn(fx)(**base_env)), \
                        unittest.mock.patch.object(sd_process, "run_process",
                                                   side_effect=interrupt_role_process):
                    inst1 = self._make_in_process_delivery(fx)
                    with self.assertRaises(delivery.Interrupted):
                        inst1.run()
                originals = [i for i in self._open_intents(fx.saved()) if i["kind"] == intent_kind]
                self.assertTrue(originals)

                with unittest.mock.patch.dict(os.environ, self._env_fn(fx)(**base_env)):
                    inst2 = self._make_in_process_delivery(fx)
                    orig_admit = inst2.admit_call

                    def admit_gap(*args, **kwargs):
                        if kwargs.get("automatic_repeat_of") is not None:
                            raise KeyboardInterrupt()
                        return orig_admit(*args, **kwargs)

                    with unittest.mock.patch.object(inst2, "admit_call", side_effect=admit_gap), \
                            unittest.mock.patch.object(sd_process, "run_process",
                                                       side_effect=interrupt_role_process):
                        with self.assertRaises(delivery.Interrupted):
                            inst2.run()
                mid = fx.saved()
                self.assertFalse([i for i in self._open_intents(mid) if i["kind"] == intent_kind])
                closed_ids = {i["intent_id"] for i in mid["intents"]
                              if i["status"] == "superseded" or (i["status"] == "reconciled"
                                  and (i.get("reconciliation") or {}).get("decision") == "allow_retry")}

                with unittest.mock.patch.dict(os.environ, self._env_fn(fx)(**base_env)), \
                        unittest.mock.patch.object(sd_process, "run_process",
                                                   side_effect=interrupt_role_process):
                    inst3 = self._make_in_process_delivery(fx)
                    with self.assertRaises(delivery.Interrupted):
                        inst3.run()
                open_now = [i for i in self._open_intents(fx.saved()) if i["kind"] == intent_kind]
                self.assertTrue(open_now)
                self.assertEqual(len(open_now), len(originals))
                for item in open_now:
                    link = item.get("automatic_repeat")
                    self.assertIsInstance(link, dict, f"repeat link lost in superseded gap: {item}")
                    self.assertIn(link.get("of_intent_id"), closed_ids)

                with unittest.mock.patch.dict(os.environ, self._env_fn(fx)(**base_env)), \
                        unittest.mock.patch.object(sd_process, "run_process") as rp:
                    inst4 = self._make_in_process_delivery(fx)
                    with self.assertRaises(delivery.ScopeOwnerStop):
                        inst4.run()
                    self.assertEqual(rp.call_count, 0, "an interrupted automatic repeat must never auto-repeat again")
                self.assertEqual(fx.saved()["status"], "awaiting_owner")

    def test_completed_response_reused_and_rejected_not_reused(self):
        arch_ok = {"decision": "approve", "findings": [], "notes": ["ok"]}
        single_env = {"FAKE_PLAN_DECISION_JSON": json.dumps(full_plan()),
                      "FAKE_ARCHITECT_SEQUENCE_JSON": json.dumps([arch_ok])}

        def run1_wrap(fx, env, attr):
            with unittest.mock.patch.dict(os.environ, self._env_fn(fx)(**env)):
                inst = self._make_in_process_delivery(fx)
                orig = getattr(inst, attr)

                def after_real(*a, **kw):
                    orig(*a, **kw)
                    raise KeyboardInterrupt()

                setattr(inst, attr, after_real)
                with self.assertRaises(delivery.Interrupted):
                    inst.run()

        positive = []
        fx1 = self._single_fixture("M")
        positive.append(("single_arch", fx1, single_env, "architect_turn", "architect", 1, 5, "matrix_approval"))
        fx2 = self._fresh_ws_fixture()
        positive.append(("ws_arch", fx2, self._ws_exact_env(fx2), "architect_turn", "architect", 2, 5, "scope_approval"))
        fx3 = self._fresh_ws_fixture()
        positive.append(("chief", fx3, self._ws_exact_env(fx3), "chief_phase0_turn", "controller", 1, 5, "scope_approval"))
        fx4 = self._single_fixture("S")
        positive.append(("reviewer", fx4, self._single_env(["pass"]), "review_turn", "reviewer", 1, 0, None))
        for label, fx, env, method, cli_role, expected_calls, exp_rc, exp_kind in positive:
            with self.subTest(completed_reuse=label):
                run1_wrap(fx, env, method)
                st1 = fx.saved()
                self.assertFalse(st1.get("matrix_gate_done"))
                with unittest.mock.patch.dict(os.environ, self._env_fn(fx)(**env)):
                    inst2 = self._make_in_process_delivery(fx)
                    rc2 = inst2.run()
                self.assertEqual(rc2, exp_rc)
                st2 = fx.saved()
                if exp_kind:
                    self.assertEqual((st2.get("pending_owner_action") or {}).get("kind"), exp_kind)
                self.assertEqual(len(fx.calls(cli_role)), expected_calls,
                                 f"{label}: completed unconsumed answer must be reused, not paid twice")

        with self.subTest(completed_reuse="analyst"):
            fx = self._fresh_ws_fixture()
            env = self._ws_exact_env(fx)
            fired = [False]
            with unittest.mock.patch.dict(os.environ, self._env_fn(fx)(**env)):
                inst1 = self._make_in_process_delivery(fx)
                orig_ci = inst1.complete_intent

                def ci_then_crash(intent, result, save=True):
                    orig_ci(intent, result, save=save)
                    if intent.get("kind") == "discovery" and not fired[0]:
                        fired[0] = True
                        inst1.save()
                        raise KeyboardInterrupt()
                    return None

                inst1.complete_intent = ci_then_crash
                with self.assertRaises(delivery.Interrupted):
                    inst1.run()
            st1 = fx.saved()
            cached = st1.get("analyst_lanes") or {}
            done_not_consumed = [i for i in st1["intents"] if i.get("kind") == "discovery"
                                 and i.get("status") == "completed"
                                 and (i.get("binding") or {}).get("lane") not in cached
                                 and (fx.state / i["directory"] / "process.json").is_file()]
            self.assertTrue(done_not_consumed, "expected completed lane intent before lane cache save")
            lid = done_not_consumed[0]["binding"]["lane"]
            lane_intents_before = sum(1 for i in st1["intents"]
                                      if i.get("kind") == "discovery" and (i.get("binding") or {}).get("lane") == lid)
            with unittest.mock.patch.dict(os.environ, self._env_fn(fx)(**env)):
                inst2 = self._make_in_process_delivery(fx)
                rc2 = inst2.run()
            self.assertEqual(rc2, 5, "lane run must continue to owner stop")
            st2 = fx.saved()
            self.assertEqual((st2.get("pending_owner_action") or {}).get("kind"), "scope_approval")
            self.assertEqual(sum(1 for i in st2["intents"] if i.get("kind") == "discovery"
                                 and (i.get("binding") or {}).get("lane") == lid), lane_intents_before,
                             "completed saved lane answer must be reused without another lane call")
            self.assertIn(lid, st2.get("analyst_lanes") or {})

        for label in ("single_arch", "ws_arch", "chief", "reviewer", "analyst"):
            with self.subTest(rejected_not_reused=label):
                if label == "single_arch":
                    fx = self._single_fixture("M")
                    env = dict(single_env, FAKE_ARCHITECT_SEQUENCE_JSON=json.dumps([{}, arch_ok]))
                    method, cli_role, kind_filter, exp_calls, exp_rc = "architect_turn", "architect", None, 2, 5
                elif label == "ws_arch":
                    fx = self._fresh_ws_fixture()
                    env = self._ws_exact_env(fx)
                    orig_seq = json.loads(env["FAKE_ARCHITECT_SEQUENCE_JSON"])
                    env["FAKE_ARCHITECT_SEQUENCE_JSON"] = json.dumps([{}] + orig_seq)
                    method, cli_role, kind_filter, exp_calls, exp_rc = "architect_turn", "architect", None, 3, 5
                elif label == "chief":
                    fx = self._fresh_ws_fixture()
                    env = self._ws_exact_env(fx)
                    env["FAKE_CHIEF_SEQUENCE_JSON"] = json.dumps([{}, CHIEF_ACCEPT])
                    method, cli_role, kind_filter, exp_calls, exp_rc = "chief_phase0_turn", "controller", None, 2, 5
                elif label == "reviewer":
                    fx = self._single_fixture("S")
                    env = self._single_env(["pass"])
                    env["FAKE_REVIEWER_SEQUENCE_JSON"] = json.dumps({"fresh": ["bad_json", "pass"]})
                    method, cli_role, kind_filter, exp_calls, exp_rc = "review_turn", "reviewer", None, 2, 0
                else:
                    fx = self._fresh_ws_fixture()
                    env = self._ws_exact_env(fx)
                    by_lane = json.loads(env["FAKE_DISCOVERY_BY_LANE_JSON"])
                    lane0 = by_lane["lane-0"][0]
                    by_lane["lane-0"] = [{}, lane0]
                    env["FAKE_DISCOVERY_BY_LANE_JSON"] = json.dumps(by_lane)
                    method, cli_role, kind_filter, exp_calls, exp_rc = "_prepare_analyst_lane_call", "discovery", "lane-0", 3, 5

                calls_made = [0]
                with unittest.mock.patch.dict(os.environ, self._env_fn(fx)(**env)):
                    inst1 = self._make_in_process_delivery(fx)
                    orig = getattr(inst1, method)

                    def crash_on_retry(*a, **kw):
                        calls_made[0] += 1
                        if calls_made[0] >= (2 if kind_filter is None else 3):
                            raise KeyboardInterrupt()
                        return orig(*a, **kw)

                    setattr(inst1, method, crash_on_retry)
                    with self.assertRaises(delivery.Interrupted):
                        inst1.run()

                def role_intents():
                    return [i for i in fx.saved()["intents"] if i.get("kind") ==
                            ("reviewer" if kind_filter is None and cli_role == "reviewer" else
                             "controller" if cli_role == "controller" else cli_role)
                            and (kind_filter is None or (i.get("binding") or {}).get("lane") == kind_filter)]

                first_intent = role_intents()[0]
                with unittest.mock.patch.dict(os.environ, self._env_fn(fx)(**env)):
                    inst2 = self._make_in_process_delivery(fx)
                    rc2 = inst2.run()
                self.assertEqual(rc2, exp_rc, label)
                st2 = fx.saved()
                self.assertNotEqual(st2["status"], "failed")
                self.assertEqual(len(fx.calls(cli_role)), exp_calls)
                new_intents = [i for i in role_intents() if i["intent_id"] != first_intent["intent_id"]
                               and (fx.state / i["directory"] / "prompt.txt").is_file()]
                self.assertTrue(new_intents, f"{label}: rejected answer was reused without a new call")
                second_path = fx.state / sorted(new_intents, key=lambda i: i["intent_id"])[0]["directory"] / "prompt.txt"
                self.assertTrue(second_path.is_file() and second_path.read_text(encoding="utf-8"))


if __name__ == "__main__":
    unittest.main()
