"""Slice 4 tests: workspace executor template and structured rejected findings."""
import json
import pathlib
import unittest

from test_supervised_delivery import delivery, Fixture
from test_v010_discovery_scope import WorkspaceFixture, run_git


class Slice4TemplateAndFindingsTests(unittest.TestCase):
    def test_workspace_executor_template_ordered_steps_and_no_stale_wording(self):
        tpl = (pathlib.Path(delivery.__file__).parent / "templates" / "workspace" / "executor.md").read_text(
            encoding="utf-8")
        self.assertNotIn("if helpful", tpl)
        self.assertNotIn("conservative existing behavior", tpl)
        self.assertIn("existing behavior is evidence of current structure, never a substitute for the spec", tpl)
        self.assertIn("Running the declared checks is mandatory", tpl)
        self.assertIn("never from observed output", tpl)
        self.assertIn("{{structured_findings_block}}", tpl)
        self.assertIn("{{document_section}}", tpl)
        markers = ["1. Read the verbatim spec", "2. For every matrix row", "3. Build one vertical slice",
                   "4. Write tests from the row's expected values", "5. Running the declared checks is mandatory",
                   "6. Before finishing, reread the full diff", "7. Final report"]
        positions = [tpl.index(m) for m in markers]
        self.assertEqual(positions, sorted(positions), "7 executor steps are present and in order")

    def test_ws_rejected_findings_reach_executor_in_structured_form(self):
        f = WorkspaceFixture()
        self.addCleanup(f.close)
        f.write_contract()
        run1 = f.run()
        self.assertEqual(run1.returncode, 5, run1.stdout + run1.stderr)
        self.assertEqual(f.saved()["pending_owner_action"]["kind"], "scope_approval")
        scope = f.state / "suggested-scope.json"
        dry = f.approve_scope(scope)
        self.assertEqual(dry.returncode, 0, dry.stdout + dry.stderr)
        app = f.approve_scope(scope, confirm=json.loads(dry.stdout)["scope_sha256"])
        self.assertEqual(app.returncode, 0, app.stdout + app.stderr)
        run_git(f.repo_a, "checkout", "-q", "-b", "feature/DEMO-1")
        run_git(f.repo_b, "checkout", "-q", "-b", "feature/DEMO-1")
        script = json.dumps({"svc-a": {"turns": [{"write": {"src/a.txt": "A\n"}}]},
                             "svc-b": {"turns": [{"write": {"src/b.txt": "B\n"}}]}})
        rseq = {"rev-one": ["reject", "pass"], "rev-two": ["pass", "pass"]}
        run2 = f.run(FAKE_WS_SCRIPT_JSON=script, FAKE_REVIEWER_SEQUENCE_JSON=json.dumps(rseq),
                     FAKE_REVIEWER_FILE_OVERRIDE="svc-a/src/a.txt:1",
                     FAKE_EXECUTOR_COUNTER_FILE="src/churn.txt")
        self.assertEqual(run2.returncode, 0, run2.stdout + run2.stderr)
        self.assertEqual(f.saved()["status"], "completed")
        exec_prompts = sorted(p for p in f.state.rglob("prompt.txt")
                              if "repo-" in p.parent.name and "executor" in p.parent.name)
        self.assertGreaterEqual(len(exec_prompts), 2)
        corr_prompts = [p.read_text(encoding="utf-8") for p in exec_prompts
                        if "svc-a/src/a.txt:1" in p.read_text(encoding="utf-8")]
        self.assertTrue(corr_prompts)
        corr_prompt = corr_prompts[-1]
        self.assertNotIn("{{", corr_prompt, "no unfilled placeholders in rendered workspace executor prompt")
        self.assertIn("STRUCTURED REJECTED FINDINGS", corr_prompt)
        self.assertIn('"origin_id": "f1"', corr_prompt)
        self.assertIn('"id": "rev-one:a1:f1"', corr_prompt)
        self.assertIn('"location": "svc-a/src/a.txt:1"', corr_prompt)
        self.assertIn('"scenario":', corr_prompt)
        self.assertIn('"expected":', corr_prompt)
        self.assertIn('"actual":', corr_prompt)
        self.assertIn('"location"', corr_prompt)


class Slice4SingleRepoFindingsTest(unittest.TestCase):
    def test_single_repo_executor_receives_structured_findings_json(self):
        fixture = Fixture()
        self.addCleanup(fixture.close)
        fixture.contract["task_size"] = "S"
        fixture.contract["allowed_writes"].append("extra.txt")
        fixture.write_contract()
        seq = {"fresh": ["reject", "pass"]}
        result = fixture.run(FAKE_START_CORRECT="1", FAKE_REVIEWER_SEQUENCE_JSON=json.dumps(seq),
                             FAKE_EXECUTOR_COUNTER_FILE="extra.txt")
        self.assertEqual(result.returncode, 0, result.stdout + result.stderr)
        prompts = sorted(fixture.state.glob("checkpoints/*/*/executor-turn-*/prompt.txt"))
        self.assertEqual(len(prompts), 2)
        corr = prompts[-1].read_text(encoding="utf-8")
        self.assertIn("STRUCTURED REJECTED FINDINGS", corr)
        self.assertIn('"origin_id": "f1"', corr)
        self.assertIn('"id": "fresh:a1:f1"', corr)
        self.assertIn('"location": "result.txt:1"', corr)
        self.assertIn('"scenario": "check result.txt"', corr)


if __name__ == "__main__":
    unittest.main()
