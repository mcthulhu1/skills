"""Slice 11 tests: operator profile, publication trace scan, state_dir placement and public remotes."""
import copy
import hashlib
import json
import os
import pathlib
import stat
import subprocess
import sys
import tempfile
import unittest
import unittest.mock

from test_supervised_delivery import delivery, Fixture, FAKE, LAUNCHER
from test_v010_discovery_scope import make_git_repo, run_git
from v011_common import WsV011Case, matrix_row

from sd_engine import publication_boundary as sd_publication_boundary
from sd_engine import operator_profile as sd_operator_profile


def write_profile(path, doc):
    p = pathlib.Path(path)
    p.parent.mkdir(parents=True, exist_ok=True)
    p.write_text(json.dumps(doc), encoding="utf-8")
    os.chmod(p, 0o600)
    return str(p)


class OperatorProfileSlice11Tests(unittest.TestCase):
    def test_profile_floor_enforces_exact_roles_and_reviewers_by_size(self):
        f = Fixture()
        self.addCleanup(f.close)
        prof = {
            "version": 1,
            "roles": {
                "executor": {"model": f.contract["executor"]["model"],
                             "provider": f.contract["executor"]["provider"]},
                "chief": {"model": f.contract["controller"]["model"]},
            },
            "reviewers_by_size": {"S": [{"model": f.contract["reviewers"][0]["model"]}]},
        }
        ppath = write_profile(f.directory / "profile.json", prof)
        c = copy.deepcopy(f.contract)
        c["task_size"] = "S"
        with unittest.mock.patch.dict(os.environ, {"SUPERVISED_DELIVERY_PROFILE": ppath,
                                                  "SUPERVISED_DELIVERY_OFFLINE_FAKE": "1"}):
            validated = delivery.validate_contract(c, enforce_reviewer_floor=True)
            self.assertEqual(validated["task_size"], "S")
            bad_exec = copy.deepcopy(c)
            bad_exec["executor"]["model"] = "synthetic-wrong-model"
            bad_exec["authorized_external_actions"][1] = delivery.role_action("executor", "", bad_exec["executor"])
            with self.assertRaisesRegex(delivery.ContractError, "profile"):
                delivery.validate_contract(bad_exec, enforce_reviewer_floor=True)
            bad_rev = copy.deepcopy(c)
            bad_rev["reviewers"][0]["model"] = "synthetic-other-rev"
            bad_rev["authorized_external_actions"][2] = delivery.role_action(
                "reviewer", bad_rev["reviewers"][0]["id"], bad_rev["reviewers"][0])
            with self.assertRaisesRegex(delivery.ContractError, "profile"):
                delivery.validate_contract(bad_rev, enforce_reviewer_floor=True)
            warnings = sd_operator_profile.reviewer_model_warnings(validated["reviewers"], validated["executor"])
            self.assertTrue(warnings)
            diff_rev = copy.deepcopy(validated["reviewers"])
            diff_rev[0] = dict(diff_rev[0], model="synthetic-distinct-reviewer-model")
            self.assertEqual(
                sd_operator_profile.reviewer_model_warnings(diff_rev, validated["executor"]), [])

    def test_run_with_synthetic_profile_freezes_digest_and_run_without_profile(self):
        prof_doc = {"version": 1, "reviewers_by_size": {"S": [{"model": "synthetic-prof-reviewer"}]}}
        with tempfile.TemporaryDirectory(prefix="sd-prof-run-") as tmp:
            ppath = write_profile(pathlib.Path(tmp) / "profile.json", prof_doc)
            orig_bytes = pathlib.Path(ppath).read_bytes()
            orig_digest = hashlib.sha256(orig_bytes).hexdigest()
            f = Fixture()
            self.addCleanup(f.close)
            res = f.run(SUPERVISED_DELIVERY_PROFILE=ppath, FAKE_START_CORRECT="1")
            self.assertEqual(res.returncode, 0, res.stdout + res.stderr)
            st = f.saved()
            self.assertEqual(st["operator_profile"]["digest"], orig_digest)
            self.assertEqual(st["operator_profile"]["path"], os.path.realpath(ppath))
            self.assertIn("OPERATOR_PROFILE=", res.stdout)

            new_doc = dict(prof_doc, version=1)
            pathlib.Path(ppath).write_text(json.dumps(new_doc) + "\n", encoding="utf-8")
            status_proc = subprocess.run(
                [sys.executable, str(LAUNCHER), "status", "--state-dir", str(f.state)],
                capture_output=True, text=True, env=f.environment(SUPERVISED_DELIVERY_PROFILE=ppath), timeout=60)
            self.assertEqual(status_proc.returncode, 0, status_proc.stderr)
            self.assertIn(f"OPERATOR_PROFILE={os.path.realpath(ppath)} sha256={orig_digest}", status_proc.stdout)
            self.assertEqual(f.saved()["operator_profile"]["digest"], orig_digest)

            f_clean = Fixture()
            self.addCleanup(f_clean.close)
            f_clean.write_contract()
            empty_xdg = str(pathlib.Path(tmp) / "empty-xdg")
            clean_env = f_clean.environment(SUPERVISED_DELIVERY_PROFILE="", XDG_CONFIG_HOME=empty_xdg)
            v_json = subprocess.run(
                [sys.executable, str(LAUNCHER), "validate", str(f_clean.contract_path),
                 "--state-dir", str(f_clean.directory / "validate-state"), "--json"],
                capture_output=True, text=True, env=clean_env, timeout=60)
            self.assertEqual(v_json.returncode, 0, v_json.stdout + v_json.stderr)
            vdoc = json.loads(v_json.stdout)
            self.assertEqual(vdoc["operator_profile"]["digest"], "no profile")
            self.assertEqual(vdoc["owner_summary"]["operator_profile"]["digest"], "no profile")
            v_plain = subprocess.run(
                [sys.executable, str(LAUNCHER), "validate", str(f_clean.contract_path),
                 "--state-dir", str(f_clean.directory / "validate-state2")],
                capture_output=True, text=True, env=clean_env, timeout=60)
            self.assertEqual(v_plain.returncode, 0, v_plain.stdout + v_plain.stderr)
            self.assertIn("OPERATOR_PROFILE=no profile", v_plain.stdout)
            res2 = f_clean.run(SUPERVISED_DELIVERY_PROFILE="", XDG_CONFIG_HOME=empty_xdg,
                               FAKE_START_CORRECT="1")
            self.assertEqual(res2.returncode, 0, res2.stdout + res2.stderr)
            self.assertEqual(f_clean.saved()["operator_profile"]["digest"], "no profile")

    def test_invalid_profile_fails_closed_in_validate_and_run(self):
        with tempfile.TemporaryDirectory(prefix="sd-bad-prof-") as tmp:
            tmp_path = pathlib.Path(tmp)
            missing = str(tmp_path / "does-not-exist.json")
            broken_json = tmp_path / "broken.json"
            broken_json.write_text("{not json", encoding="utf-8")
            bad_schema = write_profile(tmp_path / "schema.json",
                                       {"version": 1, "roles": {"executor": {"secret_token": "x"}}})
            real_file = write_profile(tmp_path / "real.json", {"version": 1, "reviewers_by_size": {"S": [{"model": "m"}]}})
            symlink_path = tmp_path / "link.json"
            os.symlink(real_file, symlink_path)

            for label, prof_path in (("missing", missing), ("json", str(broken_json)),
                                     ("schema", bad_schema), ("symlink", str(symlink_path))):
                with self.subTest(case=label):
                    f = Fixture()
                    self.addCleanup(f.close)
                    f.write_contract()
                    env = f.environment(SUPERVISED_DELIVERY_PROFILE=prof_path)
                    env.pop("SUPERVISED_DELIVERY_OFFLINE_FAKE", None)
                    v = subprocess.run(
                        [sys.executable, str(LAUNCHER), "validate", str(f.contract_path),
                         "--state-dir", str(f.directory / f"v-state-{label}"), "--json"],
                        capture_output=True, text=True, env=env, timeout=60)
                    self.assertEqual(v.returncode, 2, f"{label}: {v.stdout} {v.stderr}")
                    r = subprocess.run(
                        [sys.executable, str(LAUNCHER), "run", str(f.contract_path),
                         "--state-dir", str(f.directory / f"r-state-{label}"),
                         "--confirm-contract-sha256", hashlib.sha256(f.contract_path.read_bytes()).hexdigest()],
                        capture_output=True, text=True, env=env, timeout=60)
                    self.assertEqual(r.returncode, 2, f"{label}: {r.stdout} {r.stderr}")
                    self.assertEqual(f.calls("executor"), [])


class ProcessTraceBoundaryTests(unittest.TestCase):
    def test_unmistakable_matching_ignores_short_model_ids_and_flags_run_and_tracking_ids(self):
        run_id = "20261224T101010-a1b2c3d4e5f6"
        forbidden = [run_id, "M-42", "B7", "B1", "M2", "GAPID9", "supervised-delivery", "/tmp/state-dir-run"]
        good_lines = [
            ("src/a.py", "matrix = [[1, 2], [3, 4]]"),
            ("src/a.py", "GRADES = {'B1': 0}"),
            ("src/a.py", "M2 = 2; G1 = 1"),
            ("src/a.py", "# implements M-42 row"),
            ("src/a.py", "# block B7 case"),
            ("src/c.py", "# gap GAPID9 answer"),
        ]
        bad_lines = [
            ("src/a.py", f"# produced during {run_id}"),
            ("src/b.py", "# reviewer tracking fresh:a1:f1 repeated"),
            ("src/c.py", "# row lane-0-M1 done"),
            ("src/d.py", "# managed by supervised-delivery"),
            ("src/e.py", "# state at /tmp/state-dir-run"),
        ]
        self.assertEqual(sd_publication_boundary.find_process_traces(forbidden, good_lines, []), [])
        found = sd_publication_boundary.find_process_traces(forbidden, bad_lines, [])
        self.assertEqual(len(found), 5, found)
        commit_hits = sd_publication_boundary.find_process_traces(
            forbidden, [], [("svc-a", "feat: B1 and M-42 grade title"), ("svc-b", "feat: fresh:a1:f1 fix")])
        self.assertEqual(len(commit_hits), 1, commit_hits)
        self.assertIn("fresh:a1:f1", commit_hits[0])

    def test_process_id_in_comment_returns_before_review_and_ordinary_code_passes(self):
        class _Case(WsV011Case):
            def runTest(self):
                pass
        case = _Case()
        case.setUp()
        self.addCleanup(case.f.close)
        f = case.f
        doc = case.discovery_doc([{"repo": "svc-a", "checks": ["check-a"]}],
                                 extra_not_required=["svc-b"], matrix_rows=[matrix_row("M-a", "svc-a")])
        case.approve_from_suggested(doc)
        matrix_id = f.saved()["contract_matrix"][0]["id"]
        case.make_branch(f.repo_a)
        dirty_notes = f"matrix = [[1, 2]]\nphase = 'review'\nrole = 'worker'\n# marker {matrix_id} here\n"
        clean_notes = "matrix = [[1, 2]]\nphase = 'review'\nrole = 'worker'\n# ordinary matrix helper\n"
        script = json.dumps({"svc-a": {"turns": [
            {"write": {"src/a.txt": "A\n", "src/notes.py": dirty_notes}},
            {"write": {"src/a.txt": "A\n", "src/notes.py": clean_notes}},
        ]}})
        res = f.run(FAKE_WS_SCRIPT_JSON=script)
        self.assertEqual(res.returncode, 0, res.stdout + res.stderr)
        self.assertEqual(f.saved()["status"], "completed")
        self.assertEqual(len(f.calls("reviewer")), 2,
                         "process ID violation must be rejected before any reviewer call on that attempt")
        rejected = [a for cp in f.saved()["checkpoints"] for a in cp["attempts"] if a["decision"] == "rejected"]
        self.assertEqual(len(rejected), 1)
        self.assertEqual(rejected[0]["decision_source"], "publication_boundary")
        self.assertIn(matrix_id, rejected[0]["correction"])
        self.assertIn("src/notes.py", rejected[0]["correction"])
        self.assertEqual(stat.S_IMODE(os.stat(f.state).st_mode), 0o700)
        self.assertEqual(stat.S_IMODE(os.stat(f.state / "state.json").st_mode), 0o600)
        commit_script = f.state / "owner-commit.sh"
        self.assertTrue(commit_script.is_file())
        self.assertEqual(stat.S_IMODE(os.stat(commit_script).st_mode), 0o700)

    def test_matrix_id_in_commit_title_refused_at_approve_scope(self):
        class _Case(WsV011Case):
            def runTest(self):
                pass
        case = _Case()
        case.setUp()
        self.addCleanup(case.f.close)
        f = case.f
        doc = case.discovery_doc([{"repo": "svc-a", "checks": ["check-a"]}],
                                 extra_not_required=["svc-b"], matrix_rows=[matrix_row("M-a", "svc-a")])
        case.run_phase1(doc)
        matrix_id = f.saved()["contract_matrix"][0]["id"]
        scope = json.loads((f.state / "suggested-scope.json").read_text(encoding="utf-8"))
        scope["confirmed_examples"] = True
        scope["question_dispositions"] = []
        scope["repos"][0]["commit_title"] = f"feat: {matrix_id} update svc-a"
        sp = f.directory / "title-scope.json"
        sp.write_text(json.dumps(scope), encoding="utf-8")
        dry_bad = f.approve_scope(sp)
        self.assertEqual(dry_bad.returncode, 2, "lane-prefixed row ID in commit title refused at approve-scope")
        self.assertIn("commit_title", dry_bad.stderr)
        self.assertEqual(f.calls("executor"), [], "bad title never costs executor turns")
        self.assertEqual(f.calls("reviewer"), [])

        scope["repos"][0]["commit_title"] = "feat: B1 grade mapping update"
        sp.write_text(json.dumps(scope), encoding="utf-8")
        dry_ok = f.approve_scope(sp)
        self.assertEqual(dry_ok.returncode, 0, dry_ok.stdout + dry_ok.stderr)


    def test_single_repo_process_marker_in_comment_rejected_before_review(self):
        f = Fixture()
        self.addCleanup(f.close)
        f.contract["allowed_writes"] = ["result.txt", "notes.txt"]
        f.contract["authorized_external_actions"] = [
            delivery.role_action("controller", "", f.contract["controller"]),
            delivery.role_action("executor", "", f.contract["executor"]),
        ] + [delivery.role_action("reviewer", r["id"], r) for r in f.contract["reviewers"]]
        f.write_contract()
        files_env = json.dumps({"result.txt": "done\n",
                                "notes.txt": ["# built by supervised-delivery\n", "clean helper\n"]})
        res = f.run(FAKE_EXECUTOR_FILES_JSON=files_env)
        self.assertEqual(res.returncode, 0, res.stdout + res.stderr)
        self.assertEqual(f.saved()["status"], "completed")
        self.assertEqual(len(f.calls("reviewer")), 1)
        rejected = [a for cp in f.saved()["checkpoints"] for a in cp["attempts"] if a["decision"] == "rejected"]
        self.assertEqual(len(rejected), 1)
        self.assertEqual(rejected[0]["decision_source"], "deterministic_checks")
        self.assertIn("supervised-delivery", rejected[0]["correction"])


class StateDirAndRemoteBoundaryTests(unittest.TestCase):
    def test_state_dir_inside_other_git_repo_refused_in_validate_and_run(self):
        f = Fixture()
        self.addCleanup(f.close)
        f.write_contract()
        other_git = make_git_repo(pathlib.Path(f.directory), "other-git-repo")
        bad_state = other_git / "nested" / "state"
        env = f.environment()
        env.pop("SUPERVISED_DELIVERY_PROFILE", None)
        v = subprocess.run(
            [sys.executable, str(LAUNCHER), "validate", str(f.contract_path),
             "--state-dir", str(bad_state), "--json"],
            capture_output=True, text=True, env=env, timeout=60)
        self.assertEqual(v.returncode, 2, v.stdout + v.stderr)
        self.assertIn("Git worktree", v.stdout + v.stderr)
        r = f.run(state_dir=bad_state)
        self.assertEqual(r.returncode, 2, r.stdout + r.stderr)
        self.assertIn("Git worktree", r.stdout + r.stderr)
        self.assertFalse(bad_state.exists(), "rejected state directory must not even be created inside another repo")
        self.assertEqual(f.calls("executor"), [])

    def test_workspace_state_dir_inside_other_git_repo_refused_and_public_remote_flag(self):
        class _Case(WsV011Case):
            def runTest(self):
                pass
        case = _Case()
        case.setUp()
        self.addCleanup(case.f.close)
        f = case.f
        other_git = make_git_repo(pathlib.Path(f.directory), "other-ws-git")
        bad_state = other_git / "state-in-git"
        v = subprocess.run(
            [sys.executable, str(LAUNCHER), "validate", str(f.contract_path),
             "--state-dir", str(bad_state), "--json"],
            capture_output=True, text=True, env=f.env(), timeout=60)
        self.assertEqual(v.returncode, 2, v.stdout + v.stderr)
        r = f.run(state_dir=bad_state)
        self.assertEqual(r.returncode, 2, r.stdout + r.stderr)
        self.assertFalse(bad_state.exists())

    def test_public_remote_scope_row_refused_without_flag_and_allowed_with_flag(self):
        for url, expected_host in (("https://github.com/org/repo.git", "github.com"),
                                   ("git@gitlab.com:org/repo.git", "gitlab.com"),
                                   ("ssh://git@bitbucket.org/org/repo.git", "bitbucket.org")):
            self.assertEqual(
                sd_publication_boundary.PUBLIC_HOST_RE.search(url).group(1).lower(), expected_host)
        self.assertIsNone(sd_publication_boundary.PUBLIC_HOST_RE.search("https://github.com.evil.example/repo"))

        class _Case(WsV011Case):
            def runTest(self):
                pass
        case = _Case()
        case.setUp()
        self.addCleanup(case.f.close)
        f = case.f
        run_git(f.repo_a, "remote", "add", "origin", "https://github.com/example-org/svc-a.git")
        self.assertEqual(sd_publication_boundary.public_remote_hosts(str(f.repo_a)), ["github.com"])
        doc = case.discovery_doc([{"repo": "svc-a", "checks": ["check-a"]}],
                                 extra_not_required=["svc-b"], matrix_rows=[matrix_row("M-a", "svc-a")])
        case.run_phase1(doc)

        def scope_file_with(flag_value=None):
            scope = json.loads((f.state / "suggested-scope.json").read_text(encoding="utf-8"))
            scope["assumptions"] = scope.get("assumptions") or [
                {"question": "clarify", "answer": "Confirmed assumption body for prompts"}]
            saved = f.saved()
            if saved.get("phase0_pipeline_version") == 2:
                scope.setdefault("confirmed_examples", [ex["id"] for ex in saved.get("phase0_examples") or []])
                disps = [{"id": g.get("id") or g["question"], "disposition": "assumption",
                          "answer": "assumed", "reason": "owner accepted assumption"}
                         for g in saved.get("spec_gaps") or []]
                scope.setdefault("question_dispositions", disps)
                for row in scope.get("repos") or []:
                    if row.get("checks"):
                        row.setdefault("baseline_may_fail", list(row["checks"]))
            if flag_value is not None:
                for row in scope["repos"]:
                    if row["repo"] == "svc-a":
                        row["allow_public_repo"] = flag_value
            path = f.directory / f"scope-pub-{flag_value}.json"
            path.write_text(json.dumps(scope), encoding="utf-8")
            return path

        denied = f.approve_scope(scope_file_with(None))
        self.assertEqual(denied.returncode, 2, denied.stdout + denied.stderr)
        self.assertIn("allow_public_repo", denied.stderr)
        self.assertIn("public remote", denied.stderr)

        dry = f.approve_scope(scope_file_with(True), dry_run=True)
        self.assertEqual(dry.returncode, 0, dry.stdout + dry.stderr)
        digest = json.loads(dry.stdout)["scope_sha256"]
        applied = f.approve_scope(scope_file_with(True), confirm=digest)
        self.assertEqual(applied.returncode, 0, applied.stdout + applied.stderr)
        saved_row = next(r for r in f.saved()["scope"]["repos"] if r["repo"] == "svc-a")
        self.assertEqual(saved_row.get("allow_public_repo"), True)


if __name__ == "__main__":
    unittest.main()
