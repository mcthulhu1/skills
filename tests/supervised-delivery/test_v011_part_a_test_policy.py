"""Part A A24 tests: few precise tests policy in templates and launcher line counting/prompt."""
import json
import pathlib
import unittest

from test_supervised_delivery import PLUGIN, Fixture, delivery


class TestLinePolicyUnitTests(unittest.TestCase):
    def test_path_classification_and_template_rules_present(self):
        cases = [
            ("tests/test_service.py", "test"),
            ("src/test/java/AppTest.java", "test"),
            ("svc-b/pkg/foo_test.go", "test"),
            ("web/__tests__/a.spec.ts", "test"),
            ("src/main/service.py", "product"),
            ("build/generated/api.py", "skip"),
            ("src/generated/Gen.java", "skip"),
            ("tests/fixtures/cases.json", "skip"),
            ("testdata/input.json", "skip"),
        ]
        for rel, kind in cases:
            with self.subTest(rel=rel):
                if kind == "skip":
                    self.assertTrue(delivery.is_fixture_path(rel) or delivery.is_generated_file_path(rel))
                elif kind == "test":
                    self.assertTrue(delivery.is_test_file_path(rel))
                else:
                    self.assertFalse(delivery.is_test_file_path(rel))
        big = b"\n".join(f"line {i}".encode() for i in range(200)) + b"\n"
        self.assertEqual(delivery._added_text_lines(b"", big), 200)
        self.assertEqual(delivery._added_text_lines(big, big), 0)

        tpl_root = PLUGIN / "templates"
        paths = [tpl_root / n for n in ("executor.md", "reviewer.md", "reviewer-one-shot.md", "controller.md")] \
            + [tpl_root / "v2" / n for n in ("executor.md", "reviewer.md", "reviewer-one-shot.md", "controller.md")] \
            + [tpl_root / "workspace" / n for n in ("executor.md", "discovery.md")]
        for p in paths:
            text = p.read_text(encoding="utf-8")
            self.assertIn("Coverage", text, p.name)


class TestRatioPromptE2ETests(unittest.TestCase):
    def test_single_ratio_prompt_once_same_session_not_correction_round(self):
        for over in (True, False):
            with self.subTest(over=over):
                f = Fixture()
                try:
                    f.contract["task_size"] = "S"
                    f.contract["allowed_writes"] = ["result.txt", "tests/**"]
                    f.write_contract()
                    test_body = ("# extra tests\n" + "".join(f"def case_{i}(): return {i}\n" for i in range(180))) \
                        if over else ""
                    files = {"result.txt": "done\n"}
                    if over:
                        files["tests/test_extra.py"] = test_body
                    res = f.run(FAKE_EXECUTOR_FILES_JSON=json.dumps(files))
                    self.assertEqual(res.returncode, 0, res.stdout + res.stderr)
                    st = f.saved()
                    self.assertEqual(st["status"], "completed")
                    self.assertTrue(st.get("test_ratio_prompt_done"))
                    self.assertEqual(st["checkpoints"][-1].get("correction_rounds", 0), 0)
                    counts = st.get("test_line_counts") or {}
                    self.assertTrue(counts, st.keys())
                    cvals = list(counts.values())
                    self.assertGreaterEqual(cvals[0]["test_lines"], 180 if over else 0)
                    self.assertEqual(st.get("executor_turns"), 2 if over else 1, st.get("executor_turns"))
                    ev = json.loads((f.state / st["current_evidence"]).read_text(encoding="utf-8"))
                    self.assertIn("test_line_counts", ev)
                    report = (f.state / "report.md").read_text(encoding="utf-8")
                    self.assertIn("Added product and test lines", report)
                    summary_doc = json.loads((f.state / "session-summary.json").read_text(encoding="utf-8"))
                    self.assertIn("test_line_counts", summary_doc)
                    if over:
                        prompts = sorted(f.state.glob("checkpoints/*/attempt-*/executor-turn-*/prompt.txt"))
                        ratio_prompts = [p for p in prompts
                                         if "TEST CONSOLIDATION REQUEST" in p.read_text(encoding="utf-8")]
                        self.assertEqual(len(ratio_prompts), 1)
                        self.assertIn("NOT a rejection", ratio_prompts[0].read_text(encoding="utf-8"))
                        procs = sorted(f.state.glob("checkpoints/*/attempt-*/executor-turn-*/process.json"))
                        self.assertEqual(len(procs), 2)
                        argv1 = json.loads(procs[0].read_text(encoding="utf-8"))["argv"]
                        argv2 = json.loads(procs[1].read_text(encoding="utf-8"))["argv"]
                        sid = st["executor_session_id"]
                        self.assertTrue(sid)
                        self.assertNotIn("resume", argv1)
                        self.assertIn("resume", argv2)
                        self.assertEqual(argv2[argv2.index("resume") + 1], sid)
                finally:
                    f.close()


if __name__ == "__main__":
    unittest.main()
