"""Slice 8 tests: SKILL.md split to references, workspace example contract and honest D11 metrics."""
import copy
import json
import os
import pathlib
import subprocess
import sys
import tempfile
import unittest
import unittest.mock

from test_supervised_delivery import delivery, Fixture, FAKE
from test_v010_discovery_scope import make_git_repo

PLUGIN = pathlib.Path(delivery.__file__).parent
REFERENCES = PLUGIN / "references"


class SkillAndReferencesTests(unittest.TestCase):
    def test_skill_compact_frontmatter_links_and_no_owner_specifics(self):
        skill = (PLUGIN / "SKILL.md").read_text(encoding="utf-8")
        self.assertLess(len(skill.encode("utf-8")), 15000)
        self.assertGreater(len(skill.encode("utf-8")), 6000)
        self.assertIn(f'version: "{delivery.VERSION}"', skill)
        for name in ("contract.md", "workspace.md", "review-protocol.md", "recovery.md", "internals.md"):
            self.assertIn(f"references/{name}", skill)
            self.assertTrue((REFERENCES / name).is_file(), name)
        combined = skill + "\n".join((REFERENCES / n).read_text(encoding="utf-8")
                                     for n in ("contract.md", "workspace.md", "review-protocol.md",
                                               "recovery.md", "internals.md"))
        self.assertIn("outer-session tokens with your own tool", combined)
        for phrase in ("Verbatim spec attached", "Rule files listed", "Checks proven runnable",
                       "Matrix read", "Open questions answered"):
            self.assertIn(phrase, skill)

    def test_owner_stop_kinds_present_in_skill_table(self):
        skill = (PLUGIN / "SKILL.md").read_text(encoding="utf-8")
        for kind in ("scope_approval", "matrix_approval", "branch_required", "head_drift",
                     "baseline_checks_red", "publish_required", "spec_gap", "finding_dispute",
                     "unchanged_tree_after_reject", "scope_tree_changed_in_review", "scope_expansion",
                     "coverage_notes_required", "budget_amendment", "discovery_blocked", "phase0_blocked",
                     "reviewer_protocol_failed", "reviewer_evidence_blocked", "invalid_controller_decision"):
            self.assertIn(f"`{kind}`", skill)

    def test_generic_outer_session_wording_in_readme_and_summary(self):
        readme = (PLUGIN.parent.parent / "README.md").read_text(encoding="utf-8")
        self.assertIn("measure outer-session tokens with your own tool", readme)
        st = {"run_id": "r", "status": "completed", "phase": "completed",
              "created_at": "2026-12-24T00:00:00+00:00", "updated_at": "2026-12-24T00:00:01+00:00",
              "intents": [], "checkpoints": []}
        summary = delivery.session_summary(st)
        self.assertIn("with your own tool", summary["scope_note"])


class WorkspaceExampleContractTests(unittest.TestCase):
    def test_workspace_example_validates_structurally_and_cli_dry_run(self):
        example = json.loads((PLUGIN / "contract.workspace.example.json").read_text(encoding="utf-8"))
        specs = [example[k] for k in ("discovery", "architect", "controller", "executor")] \
            + list(example["reviewers"])
        self.assertTrue(all(str(s.get("model", "")).startswith("synthetic-") for s in specs))

        with tempfile.TemporaryDirectory(prefix="sd-wsexample-") as tmp:
            root = pathlib.Path(tmp)
            ws_root = root / "ws"
            ws_root.mkdir(mode=0o700)
            make_git_repo(ws_root, "svc-a")
            make_git_repo(ws_root, "svc-b")
            spec_file = root / "spec.md"
            spec_file.write_text("Spec B1: svc-a writes src/a.txt and svc-b writes src/b.txt.\n")
            contract = copy.deepcopy(example)
            contract["workspace_root"] = str(ws_root)
            contract["sources"][0]["paths"] = [str(spec_file)]
            roles = [contract["discovery"], contract["architect"], contract["controller"],
                     contract["executor"]] + list(contract["reviewers"])
            for idx, role in enumerate(roles):
                home = root / f"home-{idx}"
                home.mkdir(mode=0o700)
                role["home"] = str(home)
            with unittest.mock.patch.dict(os.environ, {"SUPERVISED_DELIVERY_OFFLINE_FAKE": "0"}, clear=False):
                os.environ.pop("SUPERVISED_DELIVERY_PROFILE", None)
                validated = delivery.validate_contract(copy.deepcopy(contract), enforce_reviewer_floor=True)
            self.assertEqual(validated["task_size"], "M")

            cli_contract = copy.deepcopy(contract)
            cli_roles = [("discovery", "", cli_contract["discovery"]),
                         ("architect", "", cli_contract["architect"]),
                         ("controller", "", cli_contract["controller"]),
                         ("executor", "", cli_contract["executor"])]
            for kind, rid, role in cli_roles:
                role["command"] = [sys.executable, str(FAKE)]
            for rev in cli_contract["reviewers"]:
                rev["command"] = [sys.executable, str(FAKE)]
                cli_roles.append(("reviewer", rev["id"], rev))
            cli_contract["authorized_external_actions"] = [
                delivery.role_action(kind, rid, role) for kind, rid, role in cli_roles]
            cpath = root / "contract.json"
            cpath.write_text(json.dumps(cli_contract))
            state_dir = root / "state"
            proc = subprocess.run(
                [sys.executable, str(delivery.__file__), "validate", str(cpath), "--state-dir", str(state_dir), "--json"],
                capture_output=True, text=True,
                env=dict(os.environ, SUPERVISED_DELIVERY_OFFLINE_FAKE="1", PYTHONDONTWRITEBYTECODE="1"),
                timeout=60)
            self.assertEqual(proc.returncode, 0, proc.stdout + proc.stderr)
            result = json.loads(proc.stdout)
            self.assertTrue(result["valid"])
            self.assertEqual(result["contract_sha256"], delivery.sha256_file(str(cpath)))


class HonestMetricsTests(unittest.TestCase):
    def test_first_pass_and_review_metrics_ignore_wave_checks_and_none_without_review(self):
        base = {"run_id": "m1", "status": "completed", "phase": "completed",
                "created_at": "2026-12-24T00:00:00+00:00", "updated_at": "2026-12-24T00:10:00+00:00",
                "intents": [], "checkpoints": [
                    {"number": 1, "attempts": [{"number": 1, "decision": "accepted",
                                               "decision_source": "wave_checks", "review_summary": []}]},
                    {"number": 2, "external_review": True, "review_rounds": 2,
                     "first_review_pass": False, "correction_rounds": 1,
                     "attempts": [{"number": 1, "decision": "rejected"}, {"number": 2, "decision": "accepted"}]},
                    {"number": 3, "external_review": True, "review_rounds": 1,
                     "first_review_pass": True, "correction_rounds": 0,
                     "attempts": [{"number": 1, "decision": "accepted"}]},
                ]}
        q = delivery.session_summary(base)["quality"]
        self.assertEqual(q["first_pass_accept_rate"], 0.5)
        self.assertFalse(q["first_review_pass"])
        self.assertEqual(q["review_rounds"], 3)
        self.assertEqual(q["correction_rounds"], 1)
        self.assertEqual(q["disputes"], 0)

        no_review = dict(base, checkpoints=[base["checkpoints"][0]])
        q2 = delivery.session_summary(no_review)["quality"]
        self.assertIsNone(q2["first_review_pass"])
        self.assertIsNone(q2["first_pass_accept_rate"])

    def test_record_run_history_adds_fields_and_loads_old_rows(self):
        with tempfile.TemporaryDirectory() as tmp:
            env = {"XDG_STATE_HOME": tmp, "SUPERVISED_DELIVERY_OFFLINE_FAKE": "1"}
            with unittest.mock.patch.dict(os.environ, env):
                hp = pathlib.Path(delivery.run_history_path())
                hp.parent.mkdir(parents=True, exist_ok=True)
                old_row = {"run_id": "old-1", "status": "completed", "total_tokens": 12}
                hp.write_text(json.dumps({"version": 1, "runs": [old_row]}))
                summary = {
                    "run_id": "new-1", "status": "completed", "wall_seconds": 10,
                    "tokens": {"total": 100, "unknown_actual_intents": 0, "by_role": {}, "by_executor": {}},
                    "quality": {"accepted_attempts": 1, "rejected_attempts": 1, "attempt_rejection_rate": 0.5,
                                "first_pass_accept_rate": 0.0, "first_review_pass": False,
                                "review_rounds": 2, "correction_rounds": 1, "disputes": 1,
                                "late_findings": [{"id": "late-1"}], "checkpoints_total": 1},
                    "task_size": "M",
                }
                self.assertTrue(delivery.record_run_history(summary, "/tmp/repo"))
                runs = json.loads(hp.read_text(encoding="utf-8"))["runs"]
        self.assertEqual(runs[0], old_row)
        self.assertEqual(runs[1]["first_review_pass"], False)
        self.assertEqual(runs[1]["review_rounds"], 2)
        self.assertEqual(runs[1]["correction_rounds"], 1)
        self.assertEqual(runs[1]["disputes"], 1)
        self.assertEqual(runs[1]["late_findings"], [{"id": "late-1"}])

    def test_real_runs_report_first_review_pass_and_externally_reviewed_rate(self):
        f1 = Fixture()
        self.addCleanup(f1.close)
        f1.contract["task_size"] = "S"
        f1.contract["allowed_writes"].append("extra.txt")
        f1.write_contract()
        r1 = f1.run(FAKE_START_CORRECT="1", FAKE_REVIEWER_REJECT_ONCE_CLEAN="1",
                    FAKE_EXECUTOR_COUNTER_FILE="extra.txt")
        self.assertEqual(r1.returncode, 0, r1.stdout + r1.stderr)
        s1 = json.loads((f1.state / "session-summary.json").read_text(encoding="utf-8"))
        self.assertFalse(s1["quality"]["first_review_pass"])
        self.assertEqual(s1["quality"]["first_pass_accept_rate"], 0.0)
        self.assertEqual(s1["quality"]["review_rounds"], 2)

        f2 = Fixture()
        self.addCleanup(f2.close)
        f2.contract["task_size"] = "S"
        f2.write_contract()
        r2 = f2.run(FAKE_START_CORRECT="1")
        self.assertEqual(r2.returncode, 0, r2.stdout + r2.stderr)
        s2 = json.loads((f2.state / "session-summary.json").read_text(encoding="utf-8"))
        self.assertTrue(s2["quality"]["first_review_pass"])
        self.assertEqual(s2["quality"]["first_pass_accept_rate"], 1.0)


if __name__ == "__main__":
    unittest.main()
