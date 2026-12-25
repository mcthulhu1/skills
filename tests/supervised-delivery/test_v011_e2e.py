"""v0.11 combined end-to-end workspace test (offline fake CLI, full state machine and CLI owner commands)."""
import json
import os
import pathlib
import stat
import subprocess
import sys
import unittest

from test_v010_discovery_scope import run_git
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


if __name__ == "__main__":
    unittest.main()
