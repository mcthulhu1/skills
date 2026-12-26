"""v0.11 combined end-to-end workspace test (offline fake CLI, full state machine and CLI owner commands)."""
import contextlib
import hashlib
import io
import json
import os
import pathlib
import pwd
import shlex
import shutil
import signal
import stat
import subprocess
import sys
import tempfile
import threading
import time
import types
import unittest
import unittest.mock

from test_supervised_delivery import FAKE, LAUNCHER, Fixture, delivery
from test_v010_discovery_scope import WorkspaceFixture, run_git
from test_v011_part_a_lanes import exact_lane
from test_v011_part_a_matrix import full_plan
from sd_engine.adapters import codex as sd_codex
from sd_engine.adapters import kimi as sd_kimi
from sd_engine.adapters import pi as sd_pi
from sd_engine import cli as sd_cli
from sd_engine import files as sd_files
from sd_engine import process as sd_process
from sd_engine import read_only as sd_read_only
from sd_engine import runtime as sd_runtime
from sd_engine.single import budgets as sd_single_budgets
from sd_engine.single.init import SingleInitMixin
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

        rec_lines, run_line = self._printed_commands(resumed.stderr)
        again = self._plain_run(fx, env)
        self.assertEqual(again.returncode, 5)
        self.assertEqual(len(fx.calls("executor")), 1, "bare run must never auto-repeat an interrupted executor")
        for line in rec_lines + [run_line]:
            self.assertIn(line, again.stdout, "repeated bare run must print recovery commands again")
        status_proc = subprocess.run([sys.executable, str(LAUNCHER), "status", "--state-dir", str(fx.state)],
                                     capture_output=True, text=True, env=fx.environment(), timeout=30)
        self.assertEqual(status_proc.returncode, 0, status_proc.stderr)
        for line in rec_lines + [run_line]:
            self.assertIn(line, status_proc.stdout, "status must print recovery commands again")
        for prefix in ("CURRENT_STEP=", "LAST_PROGRESS=", "WAITING_FOR=", "WAITING_UNTIL="):
            line = next((ln for ln in status_proc.stdout.splitlines() if ln.startswith(prefix)), None)
            self.assertIsNotNone(line, f"missing {prefix} in status output")
            self.assertTrue(line.split("=", 1)[1].strip(), f"empty {prefix} value")

        intent = next(i for i in st["intents"] if i["intent_id"] == action["intent_id"])
        reserved_before = dict(intent["reserved"])
        self.assertGreater(reserved_before.get("estimated_tokens", 0), 0)
        self.assertIn("max_total_tokens", fx.contract["budgets"])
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
        second_intent = [i for i in fx.saved()["intents"] if i["kind"] == "executor"][-1]
        second_prompt = (fx.state / second_intent["directory"] / "prompt.txt").read_text(encoding="utf-8")
        self.assertIn("partial changes", second_prompt.lower(),
                      "new executor session repeating a cut-off call must warn about partial changes in the tree")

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
        for line in rec_lines + [run_line]:
            self.assertIn(line, again.stdout)
        for line in rec_lines:
            rec = self._run_shell_line(f, line, env)
            self.assertEqual(rec.returncode, 0, rec.stdout + rec.stderr)
        self.assertIsNone(f.saved().get("pending_owner_action"))
        ws_script = {"svc-a": {"turns": [{"write": {"src/a.txt": "A\n"}}]},
                     "svc-b": {"turns": [{"write": {"src/b.txt": "B\n"}}]}}
        after = self._run_shell_line(f, run_line, dict(env, FAKE_WS_SCRIPT_JSON=json.dumps(ws_script)))
        self.assertEqual(after.returncode, 0, after.stdout + after.stderr)
        self.assertEqual(f.saved()["status"], "completed")
        self.assertGreater(len(f.calls("executor")), calls_after,
                           "reconciled workspace executor starts one new call")

    def _green_parallel_ws_ready(self, env_extra=None):
        f = self.f
        env = self._ws_exact_env(f)
        for cid, repo in (("check-a", "svc-a"), ("check-b", "svc-b")):
            f.contract["definition_of_done"]["checks"].append({
                "id": cid + "-ok", "command": [sys.executable, "-c", "import sys; sys.exit(0)"],
                "timeout_seconds": 10, "external_call": False, "max_calls": 80, "repo": repo})
        f.contract["max_parallel_executors"] = 2
        f.write_contract()
        env_full = dict(env, **(env_extra or {}))
        p0 = f.run(**env_full)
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
        sp = f.directory / "parallel-scope.json"
        sp.write_text(json.dumps(scope), encoding="utf-8")
        dry = self.cli_json(["approve-scope", "--state-dir", str(f.state), "--scope-file", str(sp)], env_extra)
        self.assertEqual(dry[0].returncode, 0, dry[0].stdout + dry[0].stderr)
        app = self.cli_json(["approve-scope", "--state-dir", str(f.state), "--scope-file", str(sp),
                             "--confirm-scope-sha256", dry[1]["scope_sha256"]], env_extra)
        self.assertEqual(app[0].returncode, 0, app[0].stdout + app[0].stderr)
        self.make_branch(f.repo_a)
        self.make_branch(f.repo_b)
        return env_full

    def test_parallel_executors_sigint_terminates_groups_without_waiting(self):
        f = self.f
        ws_script = {"svc-a": {"turns": [{"write": {"src/a.txt": "A\n"}}]},
                     "svc-b": {"turns": [{"write": {"src/b.txt": "B\n"}}]}}
        base_env = self._green_parallel_ws_ready({"FAKE_WS_SCRIPT_JSON": json.dumps(ws_script)})
        kill_env = dict(base_env, FAKE_CALL_SLEEP_JSON=json.dumps({"executor": {"*": 20}}))
        proc = self._popen_run(f, kill_env)
        try:
            self._wait_markers(f.logs, ["executor-1-sleeping", "executor-2-sleeping"], proc)
            t0 = time.monotonic()
            proc.send_signal(signal.SIGINT)
            try:
                out, err = proc.communicate(timeout=8)
            except subprocess.TimeoutExpired:
                self.fail("SIGINT waited for parallel executors to finish their sleeps instead of terminating them")
            elapsed = time.monotonic() - t0
            self.assertEqual(proc.returncode, 130, f"{out}\n{err}")
            self.assertLess(elapsed, 8)
        finally:
            for rec in f.calls("executor"):
                try:
                    os.kill(rec["pid"], signal.SIGKILL)
                except OSError:
                    pass
        self._assert_pids_gone([rec["pid"] for rec in f.calls("executor")])
        st = f.saved()
        self.assertEqual(st["status"], "interrupted", st["status"])
        self.assertNotEqual(st.get("status"), "failed")
        self.assertFalse((st.get("active_attempt") or {}).get("lanes_finished"),
                         "SIGINT-terminated lanes must not be marked as a finished wave")

    def test_parallel_executors_crash_saves_finished_lane_before_other_finishes(self):
        f = self.f
        ws_script = {"svc-a": {"turns": [{"write": {"src/a.txt": "A\n"}}]},
                     "svc-b": {"turns": [{"write": {"src/b.txt": "B\n"}}]}}
        env = self._green_parallel_ws_ready({"FAKE_WS_SCRIPT_JSON": json.dumps(ws_script)})
        kill_env = dict(env, FAKE_CALL_SLEEP_JSON=json.dumps({"executor": {"1": 20, "2": 0}}))
        proc = self._popen_run(f, kill_env)
        saved_lane = None
        try:
            self._wait_markers(f.logs, ["executor-1-sleeping"], proc)
            deadline = time.monotonic() + 12
            st = f.saved()
            while time.monotonic() < deadline:
                st = f.saved()
                active = st.get("active_attempt") or {}
                lanes_state = active.get("lanes") or []
                saved_lane = next((ln for ln in lanes_state if ln.get("executor_process_sha256")), None)
                if saved_lane is not None:
                    break
                self.assertIsNone(proc.poll(), f"launcher exited early while one lane should still sleep: {proc.returncode}")
                time.sleep(0.05)
            self.assertIsNotNone(saved_lane, "finished lane result was not saved to state while other lane was still running")
            done_intent_id = saved_lane["intent_id"]
            self._kill_proc_and_children(proc, "executor", f, min_calls=2)
            resumed = self._plain_run(f, env)
        finally:
            if proc.poll() is None:
                proc.kill()
            for rec in f.calls("executor"):
                try:
                    os.kill(rec["pid"], signal.SIGKILL)
                except OSError:
                    pass
        self.assertEqual(resumed.returncode, 5, resumed.stdout + resumed.stderr)
        action = f.saved().get("pending_owner_action") or {}
        self.assertEqual(action.get("kind"), "executor_interrupted", action)
        open_exec_ids = [i["intent_id"] for i in f.saved()["intents"]
                         if i.get("kind") == "executor"
                         and i["status"] in ("intended", "started", "reconciliation_required")]
        self.assertEqual(len(open_exec_ids), 1, f"only one lane should remain open: {open_exec_ids}")
        self.assertNotIn(done_intent_id, open_exec_ids)
        self.assertEqual(action.get("intent_ids"), open_exec_ids,
                         f"only the still-open call may need the owner: {action.get('intent_ids')}")
        done_intent = next(i for i in f.saved()["intents"] if i["intent_id"] == done_intent_id)
        self.assertNotIn(done_intent["status"], ("intended", "started", "reconciliation_required"))

    def test_status_prints_command_for_command_only_owner_stop(self):
        state_dir = pathlib.Path(tempfile.mkdtemp(prefix="sd-status-cmd-"))
        self.addCleanup(lambda: shutil.rmtree(state_dir, ignore_errors=True))
        cmd = f"{shlex.quote(sys.executable)} {shlex.quote(str(LAUNCHER))} run --state-dir {shlex.quote(str(state_dir))}"
        state = {"status": "awaiting_owner", "phase": "awaiting_owner", "checkpoints": [],
                 "controller_session_id": None, "executor_session_id": None,
                 "intents": [], "created_at": "2026-01-01T00:00:00+00:00", "updated_at": "2026-01-01T00:00:00+00:00",
                 "pending_owner_action": {"kind": "finding_dispute", "command": cmd}}
        (state_dir / "state.json").write_text(json.dumps(state), encoding="utf-8")
        for as_json in (False, True):
            buf = io.StringIO()
            with contextlib.redirect_stdout(buf):
                sd_cli.print_status(str(state_dir), as_json=as_json)
            self.assertIn(cmd, buf.getvalue())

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

    def test_provider_quota_reset_and_outage_waits_preserve_budgets(self):
        cases = [
            ("quota_reset", [{"role": "reviewer", "call": 1, "kind": "quota", "resets_at": None}], 2, [120.0]),
            ("outage_ends", [{"role": "reviewer", "call": 1, "kind": "outage"},
                             {"role": "reviewer", "call": 2, "kind": "outage", "event_type": "error"}], 3, [5.0, 10.0]),
        ]
        for label, errors, expected_calls, expected_pauses in cases:
            with self.subTest(case=label):
                fx = self._single_fixture("S")
                fake_now = [time.time()]
                errors[0] = dict(errors[0])
                if label == "quota_reset":
                    errors[0]["resets_at"] = fake_now[0] + 120
                sleeps = []

                def fake_sleep(seconds):
                    sleeps.append(seconds)
                    fake_now[0] += seconds

                fake_time_ns = types.SimpleNamespace(time=lambda: fake_now[0], sleep=fake_sleep,
                                                     monotonic=time.monotonic)
                env = self._single_env(["pass"])
                env["FAKE_PROVIDER_ERRORS_JSON"] = json.dumps(errors)
                with unittest.mock.patch.dict(os.environ, fx.environment(**env)), \
                        unittest.mock.patch.object(sd_single_budgets, "time", fake_time_ns):
                    inst = self._make_in_process_delivery(fx)
                    rc = inst.run()
                self.assertEqual(rc, 0, inst.state.get("status"))
                self.assertEqual(len(fx.calls("reviewer")), expected_calls)
                self.assertEqual(inst.state["reviewer_calls"], 1,
                                 "provider waits must not consume additional reviewer call budget")
                self.assertEqual(len(inst.state["intents"]), len(
                    {i["intent_id"] for i in inst.state["intents"]}))
                reviewer_intents = [i for i in inst.state["intents"] if i["kind"] == "reviewer"]
                self.assertEqual(len(reviewer_intents), 1, "waiting must not admit extra paid intents")
                self.assertEqual(inst.state["checkpoints"][-1].get("correction_rounds", 0), 0)
                self.assertEqual(len(inst.state["checkpoints"][-1]["attempts"]), 1)
                pauses = [round(h["pause_seconds"], 3) for h in inst.state.get("provider_wait_history") or []]
                self.assertEqual(pauses, expected_pauses)
                self.assertAlmostEqual(sum(sleeps), sum(expected_pauses), places=2)
                self.assertLess(inst.state.get("active_elapsed_seconds") or 0.0, 20.0,
                                "provider waiting must not count against active wall time")
                models = [c["argv"][c["argv"].index("--model") + 1] for c in fx.calls("reviewer")]
                self.assertEqual(len(set(models)), 1, "launcher must never switch to another model")

    def test_provider_wait_in_read_only_role_and_24h_cap_stop(self):
        fx = self._fresh_ws_fixture()
        env = self._ws_exact_env(fx)
        fake_now = [time.time()]
        sleeps = []

        def fake_sleep(seconds):
            sleeps.append(seconds)
            fake_now[0] += seconds

        fake_time_ns = types.SimpleNamespace(time=lambda: fake_now[0], sleep=fake_sleep,
                                             monotonic=time.monotonic)
        outage_env = dict(env, FAKE_PROVIDER_ERRORS_JSON=json.dumps([
            {"role": "architect", "call": 1, "kind": "outage"}]))
        with unittest.mock.patch.dict(os.environ, fx.env(**outage_env)), \
                unittest.mock.patch.object(sd_single_budgets, "time", fake_time_ns):
            inst = self._make_in_process_delivery(fx)
            rc = inst.run()
        self.assertEqual(rc, 5, inst.state.get("pending_owner_action"))
        self.assertEqual(fx.saved()["pending_owner_action"]["kind"], "scope_approval")
        self.assertEqual(len(fx.calls("architect")), 3, "architect turn 1 retried once after outage and turn 2 ran")
        self.assertAlmostEqual(sum(sleeps), 5.0, places=2)

        fx2 = self._single_fixture("S")
        now2 = [time.time()]
        sleeps2 = []
        far_reset = now2[0] + 30 * 3600

        def fake_sleep2(seconds):
            sleeps2.append(seconds)
            now2[0] += seconds

        fake_time_ns2 = types.SimpleNamespace(time=lambda: now2[0], sleep=fake_sleep2,
                                              monotonic=time.monotonic)
        cap_env = dict(self._single_env(["pass"]), FAKE_PROVIDER_ERRORS_JSON=json.dumps([
            {"role": "reviewer", "call": 1, "kind": "quota", "resets_at": far_reset}]))
        with unittest.mock.patch.dict(os.environ, fx2.environment(**cap_env)), \
                unittest.mock.patch.object(sd_single_budgets, "time", fake_time_ns2):
            inst2 = self._make_in_process_delivery(fx2)
            with self.assertRaises(delivery.ScopeOwnerStop):
                inst2.run()
        st2 = fx2.saved()
        self.assertEqual(st2["status"], "awaiting_owner")
        action2 = st2["pending_owner_action"]
        self.assertEqual(action2["kind"], "provider_wait_exhausted")
        self.assertNotEqual(st2["status"], "failed")
        self.assertEqual(len(fx2.calls("reviewer")), 1, "after 24h waiting stop without another model call")
        self.assertEqual(sleeps2, [], "reset more than 24h away must stop at once without sleeping first")
        self.assertEqual(action2.get("reset_at"), far_reset)
        self.assertIn("reset", (action2.get("detail") or "").lower())
        self.assertLess(st2.get("active_elapsed_seconds") or 0.0, 20.0)
        resumed = self._plain_run(fx2, self._single_env(["pass"]))
        self.assertEqual(resumed.returncode, 0, resumed.stdout + resumed.stderr)

    def test_provider_login_error_stops_recoverably_without_waiting(self):
        fx = self._single_fixture("S")
        rev = dict(fx.contract["reviewers"][0], cli="kimi", model="k3.2-flash",
                   provider="openai", effort="max", home=str(fx.directory / "rev-kimi-login-home"))
        fx.contract["reviewers"] = [rev]
        fx.contract["authorized_external_actions"] = [
            delivery.role_action("controller", "", fx.contract["controller"]),
            delivery.role_action("executor", "", fx.contract["executor"]),
            delivery.role_action("reviewer", rev["id"], rev)]
        fx.write_contract()
        env = self._single_env(["pass"])
        errors = json.dumps([{"role": "reviewer", "call": 1, "kind": "login"}])
        r1 = fx.run(**dict(env, FAKE_PROVIDER_ERRORS_JSON=errors))
        self.assertEqual(r1.returncode, 5, r1.stdout + r1.stderr)
        st1 = fx.saved()
        self.assertEqual(st1["status"], "awaiting_owner")
        self.assertEqual(st1["pending_owner_action"]["kind"], "provider_login_required")
        self.assertEqual(len(fx.calls("reviewer")), 1, "login error must not be retried as a temporary outage")
        self.assertFalse(st1.get("provider_waits"), "login error must not schedule a provider wait")
        self.assertIn("run", st1["pending_owner_action"]["command"])
        r2 = fx.run(**env)
        self.assertEqual(r2.returncode, 0, r2.stdout + r2.stderr)
        self.assertEqual(fx.saved()["status"], "completed")
        self.assertEqual(len(fx.calls("reviewer")), 2)

    def test_adapter_provider_error_structured_only(self):
        tmp = pathlib.Path(tempfile.mkdtemp(prefix="sd-provider-detect-"))
        self.addCleanup(lambda: shutil.rmtree(tmp, ignore_errors=True))

        def detect(cli, events, stderr_text=""):
            sp = tmp / f"{cli}-stdout.json"
            ep = tmp / f"{cli}-stderr.log"
            sp.write_text("".join(json.dumps(e) + "\n" for e in events), encoding="utf-8")
            ep.write_text(stderr_text, encoding="utf-8")
            return sd_single_budgets.detect_provider_error(cli, str(sp), str(ep))

        codex_prose = [{"type": "item.completed", "item": {"type": "agent_message",
                                                           "text": "HTTP 429 insufficient_quota rate limit"}}]
        self.assertIsNone(detect("codex", codex_prose))
        c_out = detect("codex", [{"type": "turn.failed", "error": {
            "message": "limited", "codex_error_info": "rate_limit_exceeded", "retry_after": 30}}])
        self.assertEqual((c_out["kind"], c_out["retry_after_ms"]), ("rate_limit", 30000.0))
        c_login = detect("codex", [{"type": "error", "codex_error_info": "unauthorized"}])
        self.assertEqual(c_login["kind"], "login")

        kimi_prose = [{"role": "assistant", "content": "429 insufficient_quota rate limit overloaded"},
                      {"type": "session.resume_hint", "session_id": "01KABCDEF0123456789ABCDE"}]
        self.assertIsNone(detect("kimi", kimi_prose))
        k_out = detect("kimi", [{"type": "error", "code": "provider.api_error", "details": {
            "statusCode": 429, "retryAfterMs": 2500}}])
        self.assertEqual((k_out["kind"], k_out["retry_after_ms"]), ("rate_limit", 2500.0))
        k_home = tmp / "kimi-home"
        wire_dir = k_home / "sessions" / "s1" / "agents" / "main"
        wire_dir.mkdir(parents=True)
        (wire_dir / "wire.jsonl").write_text(json.dumps({"type": "turn.ended", "outcome": {
            "type": "failed", "error": {"code": "provider.api_error", "name": "APIProviderQuotaExhaustedError",
                                        "details": {"statusCode": 403}}}}) + "\n", encoding="utf-8")
        (tmp / "kimi-stdout.json").write_text("", encoding="utf-8")
        (tmp / "kimi-stderr.log").write_text("", encoding="utf-8")
        k_wire = sd_single_budgets.detect_provider_error("kimi", str(tmp / "kimi-stdout.json"),
                                                         str(tmp / "kimi-stderr.log"),
                                                         home=str(k_home), since=time.time() - 60,
                                                         argv=["kimi", "-S", "s1"])
        self.assertEqual(k_wire["kind"], "quota")

        pi_prose = [{"type": "message_end", "message": {
            "role": "assistant", "stopReason": "stop",
            "content": [{"type": "text", "text": "429 insufficient_quota overloaded"}]}}]
        self.assertIsNone(detect("pi", pi_prose))
        pi_out = detect("pi", [{"type": "message_end", "message": {
            "role": "assistant", "stopReason": "error", "errorMessage": "quota exhausted",
            "diagnostics": [{"type": "provider_error", "error": {"code": "insufficient_quota"}}]}}])
        self.assertEqual(pi_out["kind"], "quota")
        self.assertIsNone(detect("codex", codex_prose, stderr_text="model said rate limit in stderr prose\n"))

    def _explicit_scope_two_rows(self, f, st0, mutator):
        scope = json.loads((f.state / "suggested-scope.json").read_text(encoding="utf-8"))
        scope["confirmed_examples"] = [e["id"] for e in st0.get("phase0_examples") or []]
        scope["question_dispositions"] = []
        for row in scope["repos"]:
            row["baseline_may_fail"] = []
        mutator(scope)
        sp = f.directory / f"explicit-scope-{os.urandom(3).hex()}.json"
        sp.write_text(json.dumps(scope), encoding="utf-8")
        dry = f.approve_scope(sp, raw=True)
        self.assertEqual(dry.returncode, 0, dry.stdout + dry.stderr)
        app = f.approve_scope(sp, confirm=json.loads(dry.stdout)["scope_sha256"], raw=True)
        self.assertEqual(app.returncode, 0, app.stdout + app.stderr)
        return scope

    def test_spec_gap_blocks_only_its_repo_then_resumes_to_completion(self):
        f = self.f
        env = self._ws_exact_env(f)
        p0 = f.run(**env)
        self.assertEqual(p0.returncode, 5, p0.stdout + p0.stderr)
        st0 = f.saved()

        def mut(scope):
            for row in scope["repos"]:
                row["baseline_may_fail"] = list(row.get("checks") or [])
        self._explicit_scope_two_rows(f, st0, mut)
        self.assertEqual(subprocess.run(["bash", str(f.state / "owner-branches.sh")],
                                        capture_output=True, text=True).returncode, 0)
        script = {
            "svc-a": {"turns": [{}], "final_text": 'SPEC_GAP: [{"question": "Rounding mode for svc-a?"}]'},
            "svc-b": {"turns": [{"write": {"src/b.txt": "B\n"}}]},
        }
        run1 = f.run(**dict(env, FAKE_WS_SCRIPT_JSON=json.dumps(script)))
        self.assertEqual(run1.returncode, 5, run1.stdout + run1.stderr)
        st1 = f.saved()
        action = st1.get("pending_owner_action") or {}
        self.assertEqual(st1["status"], "awaiting_owner")
        self.assertEqual(action.get("kind"), "spec_gap", action)
        self.assertEqual(len(st1.get("open_blockers") or []), 1)
        self.assertEqual((st1.get("repo_progress") or {}).get("svc-b", {}).get("status"), "completed",
                         "independent repository svc-b must finish its wave work before the owner stop")
        self.assertNotEqual((st1.get("repo_progress") or {}).get("svc-a", {}).get("status"), "completed")
        self.assertEqual(len([c for c in f.calls("executor") if c["cwd"].endswith("svc-b")]), 1)
        self.assertEqual(len(f.calls("reviewer")), 0, "no final review while an open item exists")
        gap_cmd = action.get("command") or ""
        self.assertIn("answer-spec-gap", gap_cmd)
        self.assertNotIn("<", gap_cmd)

        status_p = subprocess.run([sys.executable, str(LAUNCHER), "status", "--state-dir", str(f.state)],
                                  capture_output=True, text=True, env=f.env(), timeout=30)
        self.assertIn(gap_cmd.splitlines()[0], status_p.stdout)
        argv = shlex.split(gap_cmd.splitlines()[0])
        ans_path = pathlib.Path(argv[argv.index("--file") + 1])
        doc = json.loads(ans_path.read_text(encoding="utf-8"))
        for entry in doc.get("answers") or []:
            entry["answer"] = "round half up"
        ans_path.write_text(json.dumps(doc), encoding="utf-8")
        rec = subprocess.run(gap_cmd.splitlines()[0], shell=True, capture_output=True, text=True,
                             env=f.env(), timeout=60)
        self.assertEqual(rec.returncode, 0, rec.stdout + rec.stderr)
        st2 = f.saved()
        self.assertFalse(st2.get("open_blockers"))
        self.assertIsNone(st2.get("pending_owner_action"))

        done_script = {"svc-a": {"turns": [{"write": {"src/a.txt": "A\n"}}]},
                       "svc-b": {"turns": [{"write": {"src/b.txt": "B\n"}}]}}
        run2 = f.run(**dict(env, FAKE_WS_SCRIPT_JSON=json.dumps(done_script)))
        self.assertEqual(run2.returncode, 0, run2.stdout + run2.stderr)
        self.assertEqual(f.saved()["status"], "completed")

    def test_two_blockers_in_one_stop_red_env_and_spec_gap(self):
        f = self._fresh_ws_fixture()
        env = self._ws_exact_env(f)
        p0 = f.run(**env)
        self.assertEqual(p0.returncode, 5, p0.stdout + p0.stderr)
        st0 = f.saved()
        self.assertEqual(st0["pending_owner_action"]["kind"], "scope_approval")
        binfo = st0["pending_owner_action"].get("baseline_checks") or {}
        self.assertIn("check-a", [r["id"] for r in binfo.get("red") or []],
                      "broken environment baseline red is shown in the Phase 0 stop")

        def mut(scope):
            for row in scope["repos"]:
                row["baseline_may_fail"] = ["check-b"] if row["repo"] == "svc-b" else []
        self._explicit_scope_two_rows(f, st0, mut)
        self.assertEqual(subprocess.run(["bash", str(f.state / "owner-branches.sh")],
                                        capture_output=True, text=True).returncode, 0)
        script = {"svc-b": {"turns": [{}], "final_text": 'SPEC_GAP: [{"question": "Unit for svc-b?"}]'}}
        run1 = f.run(**dict(env, FAKE_WS_SCRIPT_JSON=json.dumps(script)))
        self.assertEqual(run1.returncode, 5, run1.stdout + run1.stderr)
        st1 = f.saved()
        action = st1.get("pending_owner_action") or {}
        self.assertEqual(action.get("kind"), "open_blockers", action)
        self.assertEqual(len(action.get("items") or []), 2)
        self.assertEqual({it["kind"] for it in action["items"]}, {"baseline_checks_red", "spec_gap"})
        self.assertEqual(len(st1.get("open_blockers") or []), 2)
        for it in action["items"]:
            self.assertIn(it["command"], action["command"])
        self.assertEqual(len([c for c in f.calls("executor") if c["cwd"].endswith("svc-a")]), 0,
                         "repository blocked by red baseline environment must not run executor")
        self.assertEqual(len(f.calls("reviewer")), 0, "no final review while blockers are open")

        status_p = subprocess.run([sys.executable, str(LAUNCHER), "status", "--state-dir", str(f.state)],
                                  capture_output=True, text=True, env=f.env(), timeout=30)
        for it in action["items"]:
            self.assertIn(it["command"].splitlines()[0], status_p.stdout)

        gap_item = next(it for it in action["items"] if it["kind"] == "spec_gap")
        gargv = shlex.split(gap_item["command"].splitlines()[0])
        ans_path = pathlib.Path(gargv[gargv.index("--file") + 1])
        doc = json.loads(ans_path.read_text(encoding="utf-8"))
        for entry in doc.get("answers") or []:
            entry["answer"] = "meters"
        ans_path.write_text(json.dumps(doc), encoding="utf-8")
        rec = subprocess.run(gap_item["command"], shell=True, capture_output=True, text=True,
                             env=f.env(), timeout=60)
        self.assertEqual(rec.returncode, 0, rec.stdout + rec.stderr)
        st2 = f.saved()
        self.assertEqual(len(st2.get("open_blockers") or []), 1)
        self.assertEqual(st2["open_blockers"][0]["kind"], "baseline_checks_red")
        self.assertEqual(st2["status"], "awaiting_owner")
        self.assertEqual(st2["pending_owner_action"]["kind"], "baseline_checks_red")
        status2 = subprocess.run([sys.executable, str(LAUNCHER), "status", "--state-dir", str(f.state)],
                                 capture_output=True, text=True, env=f.env(), timeout=30)
        self.assertIn(st2["pending_owner_action"]["command"].splitlines()[0], status2.stdout)
        self.assertNotIn("answer-spec-gap", status2.stdout)

        done_script = {"svc-b": {"turns": [{"write": {"src/b.txt": "B\n"}}]}}
        cont = f.run(**dict(env, FAKE_WS_SCRIPT_JSON=json.dumps(done_script)))
        self.assertEqual(cont.returncode, 5, cont.stdout + cont.stderr)
        st3 = f.saved()
        self.assertEqual(len(st3.get("open_blockers") or []), 1)
        self.assertEqual(st3["open_blockers"][0]["kind"], "baseline_checks_red")
        self.assertEqual((st3.get("repo_progress") or {}).get("svc-b", {}).get("status"), "completed")
        again = self._plain_run(f, dict(env, FAKE_WS_SCRIPT_JSON=json.dumps(done_script)))
        self.assertEqual(again.returncode, 5)
        self.assertNotIn("answer-spec-gap", again.stdout)
        self.assertIn(st3["pending_owner_action"]["command"].splitlines()[0], again.stdout)

    def _dispute_ws_ready(self, finding):
        f = self._fresh_ws_fixture()
        env = self._ws_exact_env(f)
        p0 = f.run(**env)
        self.assertEqual(p0.returncode, 5, p0.stdout + p0.stderr)
        st0 = f.saved()

        def mut(scope):
            for row in scope["repos"]:
                row["baseline_may_fail"] = list(row.get("checks") or [])
                row["allowed_writes"] = sorted(set((row.get("allowed_writes") or [])
                                                  + ["src/a.txt", "src/b.txt", "src/extra.txt"]))
        self._explicit_scope_two_rows(f, st0, mut)
        self.assertEqual(subprocess.run(["bash", str(f.state / "owner-branches.sh")],
                                        capture_output=True, text=True).returncode, 0)
        tracking_id = "rev-one:a1:f1"
        dispute_line = "FINDING_DISPUTE: " + json.dumps([
            {"id": tracking_id, "reason": "Executor evidence: extra.txt layout is outside the rule",
             "evidence": [{"path": "svc-a/src/extra.txt", "line": 1}]}])
        script = {
            "svc-a": {"turns": [{"write": {"src/a.txt": "A\n", "src/extra.txt": "wrong\n"}},
                                {"write": {}},
                                {"write": {"src/extra.txt": "fixed\n"}}],
                      "final_text": ["round one done", dispute_line, "fixed extra.txt per correction"]},
            "svc-b": {"turns": [{"write": {"src/b.txt": "B\n"}}]},
        }
        rev_seq = {"rev-one": [{"verdict": "reject", "summary": "rule broken in extra.txt",
                                "findings": [finding]}, "pass"],
                   "rev-two": ["pass"]}
        run_env = dict(env, FAKE_REVIEWER_EXACT="1", FAKE_WS_SCRIPT_JSON=json.dumps(script),
                       FAKE_REVIEWER_SEQUENCE_JSON=json.dumps(rev_seq))
        return f, run_env, tracking_id

    def test_architect_decides_p1_dispute_for_and_against_and_lists_at_end(self):
        for decision in ("dismiss", "uphold"):
            with self.subTest(decision=decision):
                finding = {"id": "f1", "severity": "P1", "spec_ref": "R0",
                           "file": "svc-a/src/extra.txt:1",
                           "scenario": "extra.txt must follow layout rule",
                           "expected": "layout rule text", "actual": "wrong layout",
                           "minimal_fix": "rewrite extra.txt layout"}
                f, run_env, tid = self._dispute_ws_ready(finding)
                reason = f"architect {decision} binding reason 7f3a"
                arch_out = {"decisions": [{"id": tid, "decision": decision, "reason": reason}]}
                run_env["FAKE_DISPUTE_ARCHITECT_JSON"] = json.dumps([arch_out])
                proc = f.run(**run_env)
                self.assertEqual(proc.returncode, 0, proc.stdout + proc.stderr)
                st = f.saved()
                self.assertEqual(st["status"], "completed")

                decisions = st.get("architect_dispute_decisions") or []
                mine = [d for d in decisions if d.get("id") == tid]
                self.assertEqual(len(mine), 1, decisions)
                self.assertEqual(mine[0].get("decision"), decision)
                self.assertEqual(mine[0].get("decided_by"), "architect")
                self.assertEqual(mine[0].get("reason"), reason)
                for entry in st.get("finding_resolutions") or []:
                    self.assertNotIn(tid, [r.get("id") for r in entry.get("resolutions") or []],
                                     "architect decision must never be recorded as an owner resolution")

                dispute_intents = [it for it in st.get("intents") or []
                                   if str(it.get("directory") or "").startswith("dispute-architect")]
                self.assertEqual(len(dispute_intents), 1, dispute_intents)
                self.assertNotIn("-S", dispute_intents[0].get("argv") or [],
                                 "dispute architect must start a fresh session")
                prompt = (f.state / dispute_intents[0]["directory"] / "prompt.txt").read_text(encoding="utf-8")
                self.assertIn("Verbatim spec requirement line 1.", prompt)
                self.assertIn("extra.txt must follow layout rule", prompt)
                self.assertIn("Executor evidence: extra.txt layout is outside the rule", prompt)

                if decision == "dismiss":
                    dismissed = st.get("dismissed_findings") or []
                    self.assertTrue(any(d.get("id") == tid and d.get("decided_by") == "architect"
                                        for d in dismissed), dismissed)
                    self.assertNotIn(tid, st.get("upheld_disputed_ids") or [])
                else:
                    self.assertIn(tid, st.get("upheld_disputed_ids") or [])
                    lane_prompts = [p.read_text(encoding="utf-8")
                                    for p in f.state.glob("checkpoints/*/*/repo-*-executor-turn-*/prompt.txt")]
                    self.assertTrue(any(reason in txt for txt in lane_prompts),
                                    "executor correction prompt must carry architect uphold reason")

                summary = json.loads((f.state / "session-summary.json").read_text(encoding="utf-8"))
                self.assertTrue(any(d.get("id") == tid and d.get("decided_by") == "architect"
                                    for d in summary.get("architect_dispute_decisions") or []))
                report_text = (f.state / "report.md").read_text(encoding="utf-8")
                self.assertIn(tid, report_text)
                self.assertIn(reason, report_text)

    def test_p0_and_ambiguous_disputes_go_to_owner_not_architect_binding(self):
        for mode in ("p0", "ambiguous"):
            with self.subTest(mode=mode):
                severity = "P0" if mode == "p0" else "P1"
                finding = {"id": "f1", "severity": severity, "spec_ref": "R0",
                           "file": "svc-a/src/extra.txt:1",
                           "scenario": "extra.txt safety rule", "expected": "safe layout",
                           "actual": "unsafe layout", "minimal_fix": "rewrite extra.txt"}
                f, run_env, tid = self._dispute_ws_ready(finding)
                if mode == "p0":
                    run_env["FAKE_DISPUTE_ARCHITECT_JSON"] = json.dumps([{"decisions": [
                        {"id": tid, "decision": "dismiss", "reason": "architect must not decide P0"}]}])
                else:
                    run_env["FAKE_DISPUTE_ARCHITECT_JSON"] = json.dumps([{"decisions": [
                        {"id": tid, "decision": "ambiguous",
                         "reason": "spec does not define the rule for this file"}]}])
                proc = f.run(**run_env)
                self.assertEqual(proc.returncode, 5, proc.stdout + proc.stderr)
                st = f.saved()
                self.assertEqual(st["status"], "awaiting_owner")
                dispute_intents = [it for it in st.get("intents") or []
                                   if str(it.get("directory") or "").startswith("dispute-architect")]
                if mode == "p0":
                    self.assertEqual(dispute_intents, [], "P0 dispute must not go to architect decision")
                    self.assertFalse(st.get("architect_dispute_decisions"))
                else:
                    self.assertEqual(len(dispute_intents), 1)
                    self.assertNotIn("-S", dispute_intents[0].get("argv") or [])
                    amb = [d for d in (st.get("architect_dispute_decisions") or []) if d.get("id") == tid]
                    self.assertEqual(len(amb), 1)
                    self.assertEqual(amb[0].get("decision"), "ambiguous")
                    self.assertEqual(amb[0].get("decided_by"), "architect")
                    self.assertNotIn(tid, st.get("upheld_disputed_ids") or [])
                    self.assertFalse(any(d.get("id") == tid for d in st.get("dismissed_findings") or []))

                open_items = [b for b in (st.get("open_blockers") or []) if b.get("kind") == "finding_dispute"]
                self.assertTrue(open_items, st.get("open_blockers"))
                all_owner_disputes = [d for b in open_items for d in (b.get("disputes") or [])]
                self.assertIn(tid, [d["id"] for d in all_owner_disputes])
                if mode == "ambiguous":
                    self.assertIn("spec does not define the rule for this file",
                                  json.dumps(open_items, ensure_ascii=False))
                action = st["pending_owner_action"]
                cmd = (action.get("command") or "").splitlines()[0]
                self.assertIn("resolve-findings", cmd)
                self.assertNotIn("<", cmd)
                argv = shlex.split(cmd)
                res_path = pathlib.Path(argv[argv.index("--file") + 1])
                doc = json.loads(res_path.read_text(encoding="utf-8"))
                for entry in doc["resolutions"]:
                    if entry["id"] == tid:
                        entry["decision"] = "dismiss"
                        entry["reason"] = "Owner reviewed spec and dismissed this finding"
                res_path.write_text(json.dumps(doc), encoding="utf-8")
                rec = subprocess.run(cmd, shell=True, capture_output=True, text=True,
                                     env=f.env(), timeout=60)
                self.assertEqual(rec.returncode, 0, rec.stdout + rec.stderr)
                st2 = f.saved()
                self.assertFalse(st2.get("open_blockers"))
                self.assertEqual(st2.get("status"), "ready")

                again = self._plain_run(f, run_env)
                self.assertEqual(again.returncode, 0, again.stdout + again.stderr)
                st3 = f.saved()
                self.assertEqual(st3["status"], "completed")
                self.assertTrue(any("Owner reviewed spec and dismissed this finding" in json.dumps(fr)
                                    for fr in st3.get("finding_resolutions") or []))
                arch_binding = [d for d in (st3.get("architect_dispute_decisions") or [])
                                if d.get("id") == tid and d.get("decision") in ("uphold", "dismiss")]
                self.assertFalse(arch_binding)

    def test_owner_branches_script_and_preapproval_baseline_reuse_and_invalidation(self):
        for change_tree_after_phase0 in (False, True):
            with self.subTest(invalidate=change_tree_after_phase0):
                f = self.f if not change_tree_after_phase0 else self._fresh_ws_fixture()
                env = self._ws_exact_env(f)
                p0 = f.run(**env)
                self.assertEqual(p0.returncode, 5, p0.stdout + p0.stderr)
                st0 = f.saved()
                self.assertEqual(st0["pending_owner_action"]["kind"], "scope_approval")
                bdir = f.state / "baseline-checks"
                runs_before = len(list(bdir.glob("*-turn-*"))) if bdir.is_dir() else 0
                self.assertGreater(runs_before, 0, "baseline checks must run before the Phase 0 stop")
                self.assertEqual(len(f.calls("executor")), 0, "baseline checks run with zero executor calls")
                self.assertIn("baseline_checks", st0["pending_owner_action"])
                brief_text = (f.state / "phase0-brief.md").read_text(encoding="utf-8")
                self.assertIn("owner-branches.sh", brief_text)
                self.assertIn("check-a", brief_text)

                script_path = f.state / "owner-branches.sh"
                self.assertTrue(script_path.is_file(), "owner-branches.sh must be written with the brief")
                self.assertEqual(stat.S_IMODE(script_path.stat().st_mode), 0o700)
                self.assertEqual(subprocess.run(["bash", "-n", str(script_path)]).returncode, 0)
                for rp in (f.repo_a, f.repo_b):
                    self.assertEqual(git_out(rp, "branch", "--list", "feature/example-task"), "")

                (f.repo_a / "src" / "base.txt").write_text("dirty conflict\n", encoding="utf-8")
                dirty_run = subprocess.run(["bash", str(script_path)], capture_output=True, text=True)
                self.assertNotEqual(dirty_run.returncode, 0, "script must refuse a dirty worktree")
                self.assertEqual(git_out(f.repo_a, "branch", "--list", "feature/example-task"), "")
                run_git(f.repo_a, "checkout", "--", "src/base.txt")
                clean_run = subprocess.run(["bash", str(script_path)], capture_output=True, text=True)
                self.assertEqual(clean_run.returncode, 0, clean_run.stdout + clean_run.stderr)
                for rp in (f.repo_a, f.repo_b):
                    self.assertEqual(git_out(rp, "branch", "--show-current"), "feature/example-task")
                    self.assertEqual(git_out(rp, "rev-parse", "HEAD"), git_out(rp, "rev-parse", "main"))

                if change_tree_after_phase0:
                    (f.repo_a / "src" / "owner-note.txt").write_text("owner note\n", encoding="utf-8")

                scope = json.loads((f.state / "suggested-scope.json").read_text(encoding="utf-8"))
                scope["confirmed_examples"] = [e["id"] for e in st0.get("phase0_examples") or []]
                scope["question_dispositions"] = []
                for row in scope["repos"]:
                    row["baseline_may_fail"] = list(row.get("checks") or [])
                sp = f.directory / f"scope-reuse-{change_tree_after_phase0}.json"
                sp.write_text(json.dumps(scope), encoding="utf-8")
                dry = f.approve_scope(sp, raw=True)
                self.assertEqual(dry.returncode, 0, dry.stdout + dry.stderr)
                app = f.approve_scope(sp, confirm=json.loads(dry.stdout)["scope_sha256"], raw=True)
                self.assertEqual(app.returncode, 0, app.stdout + app.stderr)
                post = f.run(**dict(env, FAKE_WS_SCRIPT_JSON=json.dumps({})))
                self.assertIn(post.returncode, (0, 5), post.stdout + post.stderr)
                runs_after = len(list(bdir.glob("*-turn-*")))
                if change_tree_after_phase0:
                    self.assertGreater(runs_after, runs_before,
                                       "baseline checks must repeat when tree differs after Phase 0 stop")
                else:
                    # Both fixture checks were red pre-approval (src/a.txt, src/b.txt absent): red results
                    # are always re-run after approval; green-only reuse is proven in the dedicated test.
                    self.assertEqual(runs_after, runs_before * 2)

    def _s5_ws_approved(self, f):
        env = self._ws_exact_env(f)
        for c in f.contract["definition_of_done"]["checks"]:
            c["command"] = [sys.executable, "-c", "import sys; sys.exit(0)"]
        f.write_contract()
        p0 = f.run(**env)
        self.assertEqual(p0.returncode, 5, p0.stdout + p0.stderr)
        self._explicit_scope_two_rows(f, f.saved(), lambda scope: None)
        br = subprocess.run(["bash", str(f.state / "owner-branches.sh")],
                            capture_output=True, text=True, timeout=30)
        self.assertEqual(br.returncode, 0, br.stdout + br.stderr)
        return env

    def test_targeted_correction_after_gap_and_dispute_decisions(self):
        with self.subTest(case="spec_gap_answer"):
            f = self._fresh_ws_fixture()
            env = self._s5_ws_approved(f)
            script = {
                "svc-a": {"turns": [{"write": {"src/a.txt": "initial-a\n"}},
                                    {"write": {}},
                                    {"write": {"src/a.txt": "fixed-a\n"}}],
                          "final_text": ["initial a", 'SPEC_GAP: [{"question": "Rounding mode for svc-a?"}]',
                                         "applied owner rounding"]},
                "svc-b": {"turns": [{"write": {"src/b.txt": "initial-b\n"}},
                                    {"write": {"src/b.txt": "fixed-b\n"}}],
                          "final_text": ["initial b", "svc-b fixed"]},
            }
            finding_a = {"id": "f1", "severity": "P1", "spec_ref": "R0", "file": "svc-a/src/a.txt:1",
                         "scenario": "a rule", "expected": "fixed-a", "actual": "initial-a",
                         "minimal_fix": "write fixed-a"}
            finding_b = {"id": "f2", "severity": "P1", "spec_ref": "R0", "file": "svc-b/src/b.txt:1",
                         "scenario": "b rule", "expected": "fixed-b", "actual": "initial-b",
                         "minimal_fix": "write fixed-b"}
            rev_seq = {"rev-one": [{"verdict": "reject", "summary": "two findings", "findings": [finding_a, finding_b]},
                                   "pass"],
                       "rev-two": ["pass"]}
            run_env = dict(env, FAKE_REVIEWER_EXACT="1", FAKE_WS_SCRIPT_JSON=json.dumps(script),
                           FAKE_REVIEWER_SEQUENCE_JSON=json.dumps(rev_seq))
            r1 = f.run(**run_env)
            self.assertEqual(r1.returncode, 5, r1.stdout + r1.stderr)
            st1 = f.saved()
            self.assertEqual(st1["status"], "awaiting_owner", st1.get("pending_owner_action"))
            self.assertTrue(any(b.get("kind") == "spec_gap" for b in (st1.get("open_blockers") or [])),
                            st1.get("open_blockers"))
            exec_a_before = len([c for c in f.calls("executor") if c["cwd"].endswith("svc-a")])
            self.assertEqual(exec_a_before, 2,
                             "executor must not be called again for svc-a while its spec-gap blocker is open")
            self.assertEqual((f.repo_b / "src" / "b.txt").read_text(encoding="utf-8"), "fixed-b\n")

            action = st1["pending_owner_action"]
            item_cmd = next((b["command"] for b in st1["open_blockers"] if b.get("kind") == "spec_gap"),
                            action.get("command"))
            cmd_line = item_cmd.splitlines()[0]
            ans_path = pathlib.Path(shlex.split(cmd_line)[shlex.split(cmd_line).index("--file") + 1])
            doc = json.loads(ans_path.read_text(encoding="utf-8"))
            for entry in doc["answers"]:
                entry["answer"] = "round half up 42"
            ans_path.write_text(json.dumps(doc), encoding="utf-8")
            rec = subprocess.run(cmd_line, shell=True, capture_output=True, text=True,
                                 env=f.env(), timeout=60)
            self.assertEqual(rec.returncode, 0, rec.stdout + rec.stderr)

            exec_a_before_cont = len([c for c in f.calls("executor") if c["cwd"].endswith("svc-a")])
            rev_before_cont = len(f.calls("reviewer"))
            cont = f.run(**run_env)
            self.assertEqual(cont.returncode, 0, cont.stdout + cont.stderr)
            self.assertEqual(f.saved()["status"], "completed")
            self.assertEqual((f.repo_a / "src" / "a.txt").read_text(encoding="utf-8"), "fixed-a\n")
            self.assertEqual((f.repo_b / "src" / "b.txt").read_text(encoding="utf-8"), "fixed-b\n")
            exec_a_after_calls = [c for c in f.calls("executor") if c["cwd"].endswith("svc-a")]
            self.assertEqual(len(exec_a_after_calls), exec_a_before_cont + 1,
                             "exactly one targeted correction for svc-a after its answer")
            first_rev_cont = min((r["time"] for r in f.calls("reviewer")[rev_before_cont:]), default=float("inf"))
            self.assertLess(exec_a_after_calls[exec_a_before_cont]["time"], first_rev_cont,
                            "targeted correction after owner answer must run before the next review")
            prompts_a = [txt for _p, txt in self._lane_prompts_after(f.saved(), f, "svc-a", 0)
                         if "round half up 42" in txt]
            self.assertTrue(prompts_a, "svc-a targeted correction prompt must carry the owner answer")

        for owner_decision in ("uphold", "dismiss"):
            with self.subTest(case=f"p0_p1_disputes_owner_{owner_decision}"):
                f = self._fresh_ws_fixture()
                env = self._s5_ws_approved(f)
                tid_p0, tid_p1 = "rev-one:a1:f1", "rev-one:a1:f2"
                disp0 = "FINDING_DISPUTE: " + json.dumps([
                    {"id": tid_p0, "reason": "svc-a p0 disputed by executor",
                     "evidence": [{"path": "svc-a/src/extra.txt", "line": 1}]}])
                disp1 = "FINDING_DISPUTE: " + json.dumps([
                    {"id": tid_p1, "reason": "svc-b p1 disputed by executor",
                     "evidence": [{"path": "svc-b/src/b-extra.txt", "line": 1}]}])
                script = {
                    "svc-a": {"turns": [{"write": {"src/a.txt": "A\n", "src/extra.txt": "wrong\n"}},
                                        {"write": {}},
                                        {"write": {"src/extra.txt": "fixed\n"}}],
                              "final_text": ["round one done", disp0, "owner P0 handled"]},
                    "svc-b": {"turns": [{"write": {"src/b.txt": "B\n", "src/b-extra.txt": "wrong\n"}},
                                        {"write": {}},
                                        {"write": {"src/b-extra.txt": "fixed\n"}}],
                              "final_text": ["round one b", disp1, "architect P1 fixed"]},
                }
                f0 = {"id": "f1", "severity": "P0", "spec_ref": "R0", "file": "svc-a/src/extra.txt:1",
                      "scenario": "safety rule in svc-a", "expected": "safe extra", "actual": "wrong",
                      "minimal_fix": "write fixed to extra.txt"}
                f1 = {"id": "f2", "severity": "P1", "spec_ref": "R0", "file": "svc-b/src/b-extra.txt:1",
                      "scenario": "layout rule in svc-b", "expected": "fixed", "actual": "wrong",
                      "minimal_fix": "write fixed to b-extra.txt"}
                rev_seq = {"rev-one": [{"verdict": "reject", "summary": "P0 and P1", "findings": [f0, f1]}, "pass"],
                           "rev-two": ["pass"]}
                arch_reason = "architect upholds svc-b P1 rule 91b"
                run_env = dict(env, FAKE_REVIEWER_EXACT="1", FAKE_WS_SCRIPT_JSON=json.dumps(script),
                               FAKE_REVIEWER_SEQUENCE_JSON=json.dumps(rev_seq),
                               FAKE_DISPUTE_ARCHITECT_JSON=json.dumps([{"decisions": [
                                   {"id": tid_p1, "decision": "uphold", "reason": arch_reason}]}]))
                r1 = f.run(**run_env)
                self.assertEqual(r1.returncode, 5, r1.stdout + r1.stderr)
                st1 = f.saved()
                self.assertEqual(st1["status"], "awaiting_owner", st1.get("pending_owner_action"))
                open_disputes = [d["id"] for b in (st1.get("open_blockers") or [])
                                 if b.get("kind") == "finding_dispute" for d in (b.get("disputes") or [])]
                self.assertIn(tid_p0, open_disputes, f"P0 dispute must reach owner stop: {open_disputes}")

                cmd_line = (st1["pending_owner_action"].get("command") or "").splitlines()[0]
                if "resolve-findings" not in cmd_line:
                    item_cmd = next(b["command"] for b in st1["open_blockers"] if b.get("kind") == "finding_dispute")
                    cmd_line = item_cmd.splitlines()[0]
                argv = shlex.split(cmd_line)
                res_path = pathlib.Path(argv[argv.index("--file") + 1])
                doc = json.loads(res_path.read_text(encoding="utf-8"))
                for entry in doc["resolutions"]:
                    entry["decision"] = owner_decision
                    entry["reason"] = f"owner {owner_decision} reason 77c for svc-a"
                res_path.write_text(json.dumps(doc), encoding="utf-8")
                rec = subprocess.run(cmd_line, shell=True, capture_output=True, text=True,
                                     env=f.env(), timeout=60)
                self.assertEqual(rec.returncode, 0, rec.stdout + rec.stderr)

                exec_a_before = len([c for c in f.calls("executor") if c["cwd"].endswith("svc-a")])
                exec_b_before = len([c for c in f.calls("executor") if c["cwd"].endswith("svc-b")])
                rev_before = len(f.calls("reviewer"))
                cont = f.run(**run_env)
                self.assertEqual(cont.returncode, 0, cont.stdout + cont.stderr)
                st2 = f.saved()
                self.assertEqual(st2["status"], "completed")
                exec_a_calls = [c for c in f.calls("executor") if c["cwd"].endswith("svc-a")]
                exec_b_calls = [c for c in f.calls("executor") if c["cwd"].endswith("svc-b")]
                if owner_decision == "uphold":
                    self.assertGreater(len(exec_a_calls), exec_a_before,
                                       "owner-upheld P0 repo must get targeted correction after last decision")
                    self.assertEqual((f.repo_a / "src" / "extra.txt").read_text(encoding="utf-8"), "fixed\n")
                else:
                    self.assertEqual(len(exec_a_calls), exec_a_before,
                                     "repo whose only finding was dismissed must not be corrected again")
                    self.assertNotEqual((f.repo_a / "src" / "extra.txt").read_text(encoding="utf-8"), "fixed\n")
                self.assertGreater(len(exec_b_calls), exec_b_before,
                                   "architect-upheld P1 repo must get targeted correction after last decision")
                self.assertEqual((f.repo_b / "src" / "b-extra.txt").read_text(encoding="utf-8"), "fixed\n")

                first_rev_after = min((r["time"] for r in f.calls("reviewer")[rev_before:]), default=float("inf"))
                self.assertLess(exec_b_calls[exec_b_before]["time"], first_rev_after,
                                "targeted correction must finish before any post-decision reviewer call")
                prompts_b = self._lane_prompts_after(st2, f, "svc-b", 0)
                self.assertTrue(any(arch_reason in txt for _p, txt in prompts_b),
                                "upheld P1 correction prompt must carry architect finding/reason")
                if owner_decision == "uphold":
                    prompts_a = self._lane_prompts_after(st2, f, "svc-a", 0)
                    self.assertTrue(any("owner uphold reason 77c for svc-a" in txt for _p, txt in prompts_a))

    def _lane_prompts_after(self, st, f, repo_rel, since_mtime):
        out = []
        for p in f.state.glob("checkpoints/*/*/repo-*-executor-turn-*/prompt.txt"):
            txt = p.read_text(encoding="utf-8")
            if str(f.workspace / repo_rel) in txt and p.stat().st_mtime >= since_mtime - 1:
                out.append((p, txt))
        self.assertTrue(out, f"no executor lane prompt found for {repo_rel}")
        return out

    def test_provider_success_after_recovery_not_treated_as_provider_error(self):
        for cli in ("kimi", "codex"):
            with self.subTest(cli=cli):
                fx = self._single_fixture("S")
                if cli == "kimi":
                    rev = dict(fx.contract["reviewers"][0], cli="kimi", model="k3.2-flash",
                               provider="openai", effort="max",
                               home=str(fx.directory / "rev-kimi-s1-home"))
                    fx.contract["reviewers"] = [rev]
                    fx.contract["authorized_external_actions"] = [
                        delivery.role_action("controller", "", fx.contract["controller"]),
                        delivery.role_action("executor", "", fx.contract["executor"]),
                        delivery.role_action("reviewer", rev["id"], rev)]
                    fx.write_contract()
                entry = {"role": "reviewer", "call": 1, "kind": "outage",
                         "emit_retry": True, "continue_success": True}
                env = self._single_env(["pass"])
                env["FAKE_PROVIDER_ERRORS_JSON"] = json.dumps([entry])
                if cli == "kimi":
                    env["FAKE_KIMI_WIRE_OLD_QUOTA"] = "1"
                r = fx.run(**env)
                self.assertEqual(r.returncode, 0, r.stdout + r.stderr)
                st = fx.saved()
                self.assertEqual(st["status"], "completed")
                self.assertEqual((fx.state / "workspace" / "result.txt").read_text(encoding="utf-8"), "done\n")
                self.assertEqual(len(fx.calls("reviewer")), 1,
                                 "successful call with recovered intermediate retry must not be repeated")
                self.assertFalse(st.get("provider_wait_history"))
                self.assertFalse(st.get("provider_waits"))

    def test_kimi_wire_error_scoped_to_own_session_and_after_start(self):
        home = pathlib.Path(tempfile.mkdtemp(prefix="sd-kimi-wire-s1-"))
        self.addCleanup(lambda: shutil.rmtree(home, ignore_errors=True))
        sid_a = "01KAAAAAAAAAAAAAAAAAAAAAAA"
        sid_b = "01KBBBBBBBBBBBBBBBBBBBBBBB"
        now = time.time()

        def write_wire(sid, records):
            d = home / "sessions" / "grp" / f"session_{sid}" / "agents" / "main"
            d.mkdir(parents=True, exist_ok=True)
            (d / "wire.jsonl").write_text("".join(json.dumps(r) + "\n" for r in records), encoding="utf-8")

        quota_err = {"code": "provider.api_error", "name": "APIProviderQuotaExhaustedError",
                     "details": {"statusCode": 429}}
        # Own resumed session carries an OLD quota turn.ended from before this call's start only.
        write_wire(sid_a, [{"session_id": sid_a, "type": "turn.ended", "timestamp": now - 3600, "error": quota_err}])
        out = home / "stdout.json"
        err = home / "stderr.log"
        out.write_text(json.dumps({"type": "session.resume_hint", "session_id": sid_a}) + "\n", encoding="utf-8")
        err.write_text("", encoding="utf-8")
        self.assertIsNone(sd_single_budgets.detect_provider_error(
            "kimi", str(out), str(err), home=str(home), since=now, argv=["kimi", "-S", sid_a]))

        # Neighbour session failed quota after our start; our session failed on its own non-provider reason.
        write_wire(sid_b, [{"session_id": sid_b, "type": "turn.ended", "timestamp": now + 1, "error": quota_err}])
        write_wire(sid_a, [
            {"session_id": sid_a, "type": "turn.ended", "timestamp": now - 3600, "error": quota_err},
            {"session_id": sid_a, "type": "turn.step.retrying", "timestamp": now + 1,
             "error_name": "TypeError", "error_message": "local schema bug"},
        ])
        self.assertIsNone(sd_single_budgets.detect_provider_error(
            "kimi", str(out), str(err), home=str(home), since=now, argv=["kimi", "-S", sid_a]))
        # Call whose session cannot be determined must not guess from neighbour sessions.
        out.write_text("", encoding="utf-8")
        self.assertIsNone(sd_single_budgets.detect_provider_error(
            "kimi", str(out), str(err), home=str(home), since=now - 10, argv=["kimi", "-p", "hi"]))

        # Own session terminal turn.ended outage after start IS recognized, while neighbour quota is not used.
        out.write_text(json.dumps({"type": "session.resume_hint", "session_id": sid_a}) + "\n", encoding="utf-8")
        write_wire(sid_a, [
            {"session_id": sid_a, "type": "turn.step.retrying", "timestamp": now + 1, "error_name": "TypeError"},
            {"session_id": sid_a, "type": "turn.ended", "timestamp": now + 2,
             "outcome": {"type": "failed", "error": {"code": "provider.connection_error", "name": "APIConnectionError"}}},
        ])
        own = sd_single_budgets.detect_provider_error(
            "kimi", str(out), str(err), home=str(home), since=now, argv=["kimi", "-S", sid_a])
        self.assertIsNotNone(own)
        self.assertEqual(own["kind"], "outage")

    def _write_logs_and_detect(self, cli, events, stderr_text="", home=None, argv=None):
        tmp = pathlib.Path(tempfile.mkdtemp(prefix=f"sd-{cli}-realfmt-"))
        self.addCleanup(lambda: shutil.rmtree(tmp, ignore_errors=True))
        sp = tmp / "stdout.log"
        ep = tmp / "stderr.log"
        sp.write_text("".join(json.dumps(e) + "\n" for e in events), encoding="utf-8")
        ep.write_text(stderr_text, encoding="utf-8")
        return sd_single_budgets.detect_provider_error(cli, str(sp), str(ep), home=home, since=time.time() - 60,
                                                       argv=argv)

    def test_kimi_provider_errors_real_formats(self):
        cases = [
            ("stderr_no_network_connection", [], "error: failed to run prompt: provider.connection_error: fetch failed\n",
             None, "outage"),
            ("stderr_rate_limit", [], "error: failed to run prompt: provider.rate_limit: too many requests\n",
             None, "rate_limit"),
            ("stderr_login", [], "error: failed to run prompt: provider.auth_error: 401 unauthorized\n",
             None, "login"),
            ("turn_ended_quota_exact", [{"type": "turn.ended", "error": {
                "code": "provider.api_error", "name": "APIProviderQuotaExhaustedError",
                "details": {"statusCode": 429}}}], "", None, "quota"),
            ("oauth_connection_internal_is_outage", [{"type": "turn.ended", "error": {
                "code": "internal", "name": "OAuthConnectionError",
                "message": "token refresh timed out"}}], "", None, "outage"),
            ("intermediate_retrying_not_terminal", [
                {"role": "meta", "type": "turn.step.retrying", "failed_attempt": 1, "next_attempt": 2,
                 "delay_ms": 500, "error_name": "APIProviderRateLimitError", "status_code": 429},
            ], "", None, None),
            ("assistant_prose_never_matched", [
                {"role": "assistant", "content": "provider.connection_error: fetch failed and 429 quota"},
                {"type": "session.resume_hint", "session_id": "01KABCDEF0123456789ABCDE"},
            ], "", None, None),
            ("stderr_preferred_over_stale_stdout_retry", [
                {"type": "turn.ended", "error": {"code": "provider.api_error",
                                                "name": "APIProviderQuotaExhaustedError",
                                                "details": {"statusCode": 429}}},
            ], "error: failed to run prompt: provider.connection_error: fetch failed\n", None, "outage"),
        ]
        for label, events, stderr_text, argv, expected in cases:
            with self.subTest(case=label):
                info = self._write_logs_and_detect("kimi", events, stderr_text, argv=argv)
                if expected is None:
                    self.assertIsNone(info)
                else:
                    self.assertIsNotNone(info, label)
                    self.assertEqual(info["kind"], expected, info)

    def test_pi_provider_errors_real_formats(self):
        messages = [
            ("Connection error.: write EPIPE", "outage"),
            ("Connection error.: getaddrinfo ENOTFOUND api.example.test", "outage"),
            ("Request timed out.: read ETIMEDOUT", "outage"),
            ("terminated: read ECONNRESET", "outage"),
            ("Request timed out.: Connect Timeout Error (connect timeout 10000ms)", "outage"),
            ("synthetic-model-9 is temporarily rate-limited upstream. Please retry shortly", "rate_limit"),
            ("Stream ended without finish_reason", "outage"),
            ("GoUsageLimitError: usage limit reached", "quota"),
            ("Monthly usage limit reached", "quota"),
            ("429 Monthly usage limit reached: allowance exhausted", "quota"),
            ('API error (403): {"type":"RegionError","message":"unsupported region"}', None),
            ("API error: self signed certificate in certificate chain", None),
            ("Client network socket disconnected before secure TLS connection: unable to verify the first certificate",
             None),
        ]
        for text, expected in messages:
            with self.subTest(message=text[:50]):
                info = self._write_logs_and_detect("pi", [{"type": "message_end", "message": {
                    "role": "assistant", "stopReason": "error", "errorMessage": text, "content": []}}])
                if expected is None:
                    self.assertIsNone(info, f"{text} must not be waited out")
                else:
                    self.assertIsNotNone(info, f"unrecognized: {text}")
                    self.assertEqual(info["kind"], expected, info)
        prose_only = [{"type": "message_end", "message": {
            "role": "assistant", "stopReason": "stop",
            "content": [{"type": "text", "text": "Connection error.: write EPIPE; Monthly usage limit reached"}]}}]
        self.assertIsNone(self._write_logs_and_detect("pi", prose_only))
        recovered = [
            {"type": "message_end", "message": {"role": "assistant", "stopReason": "error",
                                                "errorMessage": "Connection error.: write EPIPE", "content": []}},
            {"type": "message_end", "message": {"role": "assistant", "stopReason": "stop", "content": [{"type": "text", "text": "ok"}]}},
            {"type": "agent_settled", "aborted": False},
        ]
        self.assertIsNone(self._write_logs_and_detect("pi", recovered))

    def test_codex_provider_errors_real_formats(self):
        home = pathlib.Path(tempfile.mkdtemp(prefix="sd-codex-home-s2-"))
        self.addCleanup(lambda: shutil.rmtree(home, ignore_errors=True))
        tid = "11111111-2222-4333-8444-555555555555"
        for label, text, expected in [
            ("stream_disconnected", "stream disconnected before completion: connection reset", "outage"),
            ("rate_limit_text", "429 Too Many Requests: rate limit exceeded", "rate_limit"),
            ("quota_text", "Error: usage limit reached (insufficient_quota)", "quota"),
            ("login_text", "401 Unauthorized: token expired, please log in", "login"),
            ("region_not_temporary", 'API error (403): {"type":"RegionError"}', None),
        ]:
            with self.subTest(case=label):
                info = self._write_logs_and_detect("codex", [
                    {"type": "thread.started", "thread_id": tid},
                    {"type": "error", "message": text}], home=str(home))
                if expected is None:
                    self.assertIsNone(info)
                else:
                    self.assertIsNotNone(info, text)
                    self.assertEqual(info["kind"], expected, info)

        rollout_dir = home / "sessions" / "2026" / "12" / "11"
        rollout_dir.mkdir(parents=True)
        rollout_dir.joinpath(f"rollout-2026-12-11T00-00-00-{tid}.jsonl").write_text(
            json.dumps({"type": "session_meta", "payload": {"id": tid}}) + "\n"
            + json.dumps({"type": "event_msg", "timestamp": time.time(), "payload": {
                "type": "error", "message": "request failed",
                "codex_error_info": "rate_limit_exceeded", "retry_after_ms": 2500}}) + "\n",
            encoding="utf-8")
        from_session = self._write_logs_and_detect("codex", [
            {"type": "thread.started", "thread_id": tid},
            {"type": "error", "message": "request failed"}], home=str(home))
        self.assertIsNotNone(from_session)
        self.assertEqual(from_session["kind"], "rate_limit")
        self.assertEqual(from_session["retry_after_ms"], 2500.0)

        recovered = [
            {"type": "thread.started", "thread_id": tid},
            {"type": "error", "message": "stream disconnected before completion: connection reset"},
            {"type": "turn.completed", "usage": {"input_tokens": 5, "output_tokens": 2}},
        ]
        self.assertIsNone(self._write_logs_and_detect("codex", recovered, home=str(home)))
        terminal_failed = recovered + [{"type": "turn.failed", "error": {
            "message": "connection failed again", "code": "provider.connection_error"}}]
        info_tf = self._write_logs_and_detect("codex", terminal_failed, home=str(home))
        self.assertIsNotNone(info_tf)
        self.assertEqual(info_tf["kind"], "outage")

    def test_sigint_during_parallel_executor_quota_wait_exits_at_once(self):
        f = self.f
        ws_script = {"svc-a": {"turns": [{"write": {"src/a.txt": "A\n"}}]},
                     "svc-b": {"turns": [{"write": {"src/b.txt": "B\n"}}]}}
        base_env = self._green_parallel_ws_ready({"FAKE_WS_SCRIPT_JSON": json.dumps(ws_script)})
        reset_at = time.time() + 60
        errors = [{"role": "executor", "call": n, "kind": "quota", "resets_at": reset_at} for n in (1, 2)]
        kill_env = dict(base_env, FAKE_PROVIDER_ERRORS_JSON=json.dumps(errors))
        proc = self._popen_run(f, kill_env)
        deadline = time.monotonic() + 20
        while time.monotonic() < deadline:
            st = f.saved() if (f.state / "state.json").exists() else {}
            if len(st.get("provider_waits") or {}) == 2:
                break
            if proc.poll() is not None:
                out, err = proc.communicate(timeout=5)
                self.fail(f"launcher exited before both executors waited: {proc.returncode}\n{out}\n{err}")
            time.sleep(0.05)
        st_wait = f.saved()
        self.assertTrue(all(w.get("attempt_ended") for w in st_wait["provider_waits"].values()),
                        "provider wait must be saved only after the attempt process has ended")
        self.assertEqual(len(st_wait.get("provider_waits") or {}), 2, st_wait.get("provider_waits"))
        t0 = time.monotonic()
        proc.send_signal(signal.SIGINT)
        try:
            out, err = proc.communicate(timeout=10)
        except subprocess.TimeoutExpired:
            self.fail("Ctrl+C during parallel provider wait did not end promptly")
        elapsed = time.monotonic() - t0
        self.assertEqual(proc.returncode, 130, f"{out}\n{err}")
        self.assertLess(elapsed, 8.0, f"Ctrl+C took {elapsed:.2f}s waiting for provider pause")
        self.assertEqual(f.saved()["status"], "interrupted")
        time.sleep(0.5)
        self.assertEqual(len(f.calls("executor")), 2, "no new paid model calls may start after Ctrl+C")
        self._assert_pids_gone([rec["pid"] for rec in f.calls("executor")])

    def test_kill_during_provider_wait_resumes_without_owner_and_keeps_cap(self):
        for role in ("executor", "reviewer"):
            with self.subTest(role=role):
                fx = self._single_fixture("S")
                base_env = self._single_env(["pass"])
                errors = [{"role": role, "call": 1, "kind": "outage", "retry_after_ms": 6000}]
                env = dict(base_env, FAKE_PROVIDER_ERRORS_JSON=json.dumps(errors))
                proc = self._popen_run(fx, env)
                deadline = time.monotonic() + 20
                st_w = None
                while time.monotonic() < deadline:
                    st_w = fx.saved() if (fx.state / "state.json").exists() else {}
                    if st_w.get("provider_waits"):
                        break
                    if proc.poll() is not None:
                        out, err = proc.communicate(timeout=5)
                        self.fail(f"launcher exited during provider wait: {proc.returncode}\n{out}\n{err}")
                    time.sleep(0.05)
                self.assertTrue(st_w and st_w.get("provider_waits"), "launcher never entered provider wait")
                wait_entries = list(st_w["provider_waits"].values())
                self.assertTrue(all(w.get("attempt_ended") for w in wait_entries),
                                "saved provider wait must record that the attempt process has ended")
                proc.kill()
                proc.communicate(timeout=10)
                time.sleep(0.2)

                state_path = fx.state / "state.json"
                saved_during = json.loads(state_path.read_text(encoding="utf-8"))
                for w in saved_during["provider_waits"].values():
                    w["next_attempt_epoch"] = time.time() + 1.0
                state_path.write_text(json.dumps(saved_during), encoding="utf-8")
                intent_count_before = len([i for i in saved_during["intents"] if i["kind"] == role])

                resumed = self._plain_run(fx, base_env)
                self.assertEqual(resumed.returncode, 0, resumed.stdout + resumed.stderr)
                st_done = fx.saved()
                self.assertEqual(st_done["status"], "completed", st_done.get("pending_owner_action"))
                self.assertIsNone(st_done.get("pending_owner_action"))
                self.assertEqual((fx.state / "workspace" / "result.txt").read_text(encoding="utf-8"), "done\n")
                self.assertEqual(len([i for i in st_done["intents"] if i["kind"] == role]), intent_count_before,
                                 "resume after wait must continue the same logical intent")
                self.assertEqual(len(fx.calls(role)), 2, "only the provider-failed call repeats once")
                self.assertFalse(st_done.get("provider_waits"))
                self.assertFalse([i for i in st_done["intents"] if i.get("provider_waiting")])

        fx = self._single_fixture("S")
        base_env = self._single_env(["pass"])
        errors = [{"role": "reviewer", "call": 1, "kind": "outage", "retry_after_ms": 60000}]
        proc = self._popen_run(fx, dict(base_env, FAKE_PROVIDER_ERRORS_JSON=json.dumps(errors)))
        deadline = time.monotonic() + 20
        while time.monotonic() < deadline:
            if (fx.state / "state.json").exists() and fx.saved().get("provider_waits"):
                break
            if proc.poll() is not None:
                out, err = proc.communicate(timeout=5)
                self.fail(f"launcher exited during provider wait: {proc.returncode}\n{out}\n{err}")
            time.sleep(0.05)
        proc.kill()
        proc.communicate(timeout=10)
        state_path = fx.state / "state.json"
        saved_during = json.loads(state_path.read_text(encoding="utf-8"))
        for w in saved_during["provider_waits"].values():
            w["waited_seconds"] = 86350.0
            w["pause_seconds"] = 60.0
            w["next_attempt_epoch"] = time.time() + 60.0
        state_path.write_text(json.dumps(saved_during), encoding="utf-8")
        t0 = time.monotonic()
        resumed = self._plain_run(fx, base_env)
        elapsed = time.monotonic() - t0
        self.assertEqual(resumed.returncode, 5, resumed.stdout + resumed.stderr)
        self.assertLess(elapsed, 30.0, "resume must not start a fresh 24h wait when total already exceeded cap")
        st_cap = fx.saved()
        self.assertEqual(st_cap["status"], "awaiting_owner")
        self.assertEqual(st_cap["pending_owner_action"]["kind"], "provider_wait_exhausted")
        self.assertEqual(len(fx.calls("reviewer")), 1, "no new model call when resumed cumulative wait is exhausted")

    def test_dispute_architect_kill_repeats_once_and_finishes_dispute(self):
        finding = {"id": "f1", "severity": "P1", "spec_ref": "R0", "file": "svc-a/src/extra.txt:1",
                   "scenario": "extra.txt must follow layout rule", "expected": "layout rule text",
                   "actual": "wrong layout", "minimal_fix": "rewrite extra.txt layout"}
        f, run_env, tid = self._dispute_ws_ready(finding)
        reason = "architect upholds after retry reason d31"
        run_env["FAKE_DISPUTE_ARCHITECT_JSON"] = json.dumps(
            [{"decisions": [{"id": tid, "decision": "uphold", "reason": reason}]}])
        next_arch = len(f.calls("architect")) + 1
        kill_env = dict(run_env, FAKE_CALL_SLEEP_JSON=json.dumps({"architect": {str(next_arch): 25}}))
        proc = self._popen_run(f, kill_env)
        try:
            self._wait_markers(f.logs, [f"architect-{next_arch}-sleeping"], proc)
            st_k = f.saved()
            open_disp = [i for i in self._open_intents(st_k)
                         if str(i.get("directory", "")).startswith("dispute-architect/")]
            self.assertTrue(open_disp, "kill marker must correspond to an open dispute-architect call")
            self._kill_proc_and_children(proc, "architect", f, min_calls=next_arch)
            resumed = self._plain_run(f, run_env)
        finally:
            if proc.poll() is None:
                proc.kill()
        self.assertEqual(resumed.returncode, 0, resumed.stdout + resumed.stderr)
        st = f.saved()
        self.assertEqual(st["status"], "completed", st.get("pending_owner_action"))
        self.assertNotEqual(st["status"], "failed")
        mine = [d for d in (st.get("architect_dispute_decisions") or []) if d.get("id") == tid]
        self.assertEqual(len(mine), 1, mine)
        self.assertEqual((mine[0].get("decision"), mine[0].get("decided_by")), ("uphold", "architect"))
        self.assertEqual((f.repo_a / "src" / "extra.txt").read_text(encoding="utf-8"), "fixed\n")
        dispute_turns = sorted((f.state / "dispute-architect").glob("turn-*"))
        self.assertEqual(len(dispute_turns), 2,
                         "interrupted dispute architect call must be automatically repeated exactly once")

    def test_red_preapproval_baseline_rerun_after_approval_green_reused(self):
        f = self._fresh_ws_fixture()
        env = self._ws_exact_env(f)
        marker = f.directory / "owner-env-repaired.flag"
        for c in f.contract["definition_of_done"]["checks"]:
            if c["id"] == "check-a":
                c["command"] = [sys.executable, "-c",
                                f"import pathlib,sys; sys.exit(0 if pathlib.Path({str(marker)!r}).is_file() else 1)"]
            elif c["id"] == "check-b":
                c["command"] = [sys.executable, "-c", "import sys; sys.exit(0)"]
        f.write_contract()
        p0 = f.run(**env)
        self.assertEqual(p0.returncode, 5, p0.stdout + p0.stderr)
        st0 = f.saved()
        binfo = st0["pending_owner_action"].get("baseline_checks") or {}
        self.assertEqual([r["id"] for r in (binfo.get("red") or [])], ["check-a"], binfo)

        marker.write_text("repaired by owner\n", encoding="utf-8")
        bdir = f.state / "baseline-checks"
        a_runs_before = len(list(bdir.glob("check-a-turn-*")))
        b_runs_before = len(list(bdir.glob("check-b-turn-*")))
        self._explicit_scope_two_rows(f, st0, lambda scope: None)
        br = subprocess.run(["bash", str(f.state / "owner-branches.sh")], capture_output=True, text=True)
        self.assertEqual(br.returncode, 0, br.stderr)
        ws_script = {"svc-a": {"turns": [{"write": {"src/a.txt": "A\n"}}]},
                     "svc-b": {"turns": [{"write": {"src/b.txt": "B\n"}}]}}
        post = f.run(**dict(env, FAKE_WS_SCRIPT_JSON=json.dumps(ws_script)))
        self.assertEqual(post.returncode, 0, post.stdout + post.stderr)
        st = f.saved()
        self.assertEqual(st["status"], "completed")
        self.assertFalse([b for b in (st.get("open_blockers") or []) if b.get("kind") == "baseline_checks_red"])
        self.assertEqual(len(list(bdir.glob("check-a-turn-*"))), a_runs_before + 1,
                         "red pre-approval baseline check must be re-run after approval")
        self.assertEqual(st["baseline_checks"]["check-a"]["exit_code"], 0)
        self.assertEqual(len(list(bdir.glob("check-b-turn-*"))), b_runs_before,
                         "green pre-approval baseline check on identical tree/commit/command stays reused")

    def test_concurrent_state_saves_are_serialized(self):
        fx = self._single_fixture("S")

        class _Dummy:
            pass

        os.makedirs(fx.state, exist_ok=True)
        d = _Dummy()
        d.state_path = str(fx.state / "state.json")
        d.state = {"run_id": "synthetic", "marker": "initial"}
        d.policy = lambda key: False
        d.report = lambda: None
        d._state_lock = threading.RLock()
        d.save = lambda: SingleInitMixin.save(d)
        orig_atomic_json = sd_files.atomic_json
        first_written = threading.Event()
        allow_second = threading.Event()

        def controlled_atomic_json(path, value):
            if threading.current_thread().name == "saver-A":
                snapshot_text = sd_runtime.json_text(value)
                first_written.set()
                allow_second.wait(timeout=5)
                sd_files.atomic_write(path, snapshot_text)
            else:
                orig_atomic_json(path, value)

        errors = []

        def run_a():
            try:
                d.state["marker"] = "A"
                d.save()
            except Exception as exc:
                errors.append(exc)

        def run_b():
            try:
                assert first_written.wait(timeout=5)
                d.state["marker"] = "B"
                d.save()
            except Exception as exc:
                errors.append(exc)

        with unittest.mock.patch.object(sd_files, "atomic_json", controlled_atomic_json):
            ta = threading.Thread(target=run_a, name="saver-A")
            tb = threading.Thread(target=run_b, name="saver-B")
            ta.start()
            tb.start()
            self.assertTrue(first_written.wait(timeout=5))
            time.sleep(0.2)
            allow_second.set()
            ta.join(timeout=5)
            tb.join(timeout=5)
        self.assertFalse(errors, errors)
        self.assertEqual(sd_files.load_json(d.state_path)["marker"], "B",
                         "an older concurrent save must not overwrite a newer state on disk")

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
