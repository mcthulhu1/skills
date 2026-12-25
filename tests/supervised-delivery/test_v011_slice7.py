"""Slice 7 tests: deliverable_kind, documents deterministic checks and document prompts."""
import copy
import json
import pathlib
import sys
import unittest

from test_supervised_delivery import delivery, Fixture
from test_v010_discovery_scope import run_git
from v011_common import WsV011Case, matrix_row


class DeliverableKindAndRuleValidationTests(unittest.TestCase):
    def setUp(self):
        import os
        import unittest.mock
        patcher = unittest.mock.patch.dict(os.environ, {"SUPERVISED_DELIVERY_OFFLINE_FAKE": "1"})
        patcher.start()
        self.addCleanup(patcher.stop)

    def test_deliverable_kind_default_and_validation(self):
        f = Fixture()
        self.addCleanup(f.close)
        default_c = delivery.validate_contract(copy.deepcopy(f.contract), enforce_reviewer_floor=False)
        self.assertEqual(default_c["deliverable_kind"], "code")
        for bad in ("code_only", "", 1, None):
            c = copy.deepcopy(f.contract)
            c["deliverable_kind"] = bad
            with self.assertRaises(delivery.ContractError):
                delivery.validate_contract(c, enforce_reviewer_floor=False)
        for good in ("document", "mixed"):
            c = copy.deepcopy(f.contract)
            c["deliverable_kind"] = good
            self.assertEqual(delivery.validate_contract(c, enforce_reviewer_floor=False)["deliverable_kind"], good)

        c = copy.deepcopy(f.contract)
        c["deterministic_review"] = {"documents": [{"path": "result.txt", "required_headings": "bad"}]}
        with self.assertRaises(delivery.ContractError):
            delivery.validate_contract(c, enforce_reviewer_floor=False)
        c["deterministic_review"] = {"unknown_type": []}
        with self.assertRaises(delivery.ContractError):
            delivery.validate_contract(c, enforce_reviewer_floor=False)


class DocumentChecksRulesTests(unittest.TestCase):
    def setUp(self):
        f = Fixture()
        self.addCleanup(f.close)
        self.root = f.directory / "docs-root"
        (self.root / "docs").mkdir(parents=True)
        (self.root / "src").mkdir(parents=True)
        (self.root / "src" / "real.py").write_text("line one\nline two\n")
        (self.root / "docs" / "other.md").write_text("# Other Title\n\n## Details\n\nText.\n")
        self.rule = {"path": "docs/guide.md",
                     "required_headings": ["Title", "Summary"]}

    def run_check(self, text, rule=None):
        (self.root / "docs" / "guide.md").write_text(text)
        from test_supervised_delivery import delivery as d
        return d.evaluate_deterministic_review(str(self.root), {"documents": [rule or self.rule]})

    def test_good_document_passes(self):
        good = ("# Title\n\n## Summary\n\nConclusion first.\n\nSee [other](other.md#details).\n\n"
                "Ref src/real.py:1 and self link [s](#summary).\n\n```python\n# TODO inside fence is fine {{x}}\n```\n")
        self.assertEqual(self.run_check(good), [])

    def test_each_rule_fails_with_file_and_line(self):
        # missing required heading
        errs = self.run_check("# Title\n\nbody without summary\n")
        self.assertTrue(any("docs/guide.md:1:" in e and "Summary" in e for e in errs), errs)

        # placeholders outside fence fail; same inside fence pass
        errs = self.run_check("# Title\n\n## Summary\n\nTODO later and TBD or {{field}}\n")
        self.assertEqual(len([e for e in errs if "unresolved placeholder" in e]), 3, errs)
        self.assertTrue(all(":5:" in e for e in errs if "unresolved placeholder" in e))
        fenced_only = "# Title\n\n## Summary\n\n```\nTODO {{x}} TBD\n```\n"
        self.assertEqual(self.run_check(fenced_only), [])

        # broken relative link and broken anchor
        errs = self.run_check("# Title\n\n## Summary\n\n[x](missing.md) [y](#nope) [z](other.md#nope)\n")
        link_errs = [e for e in errs if "broken relative link" in e or "broken anchor" in e]
        self.assertEqual(len(link_errs), 3, link_errs)
        self.assertTrue(all("docs/guide.md:5:" in e for e in link_errs))

        # unclosed fence names opening line
        errs = self.run_check("# Title\n\n## Summary\n\n```python\nx = 1\n")
        self.assertTrue(any("docs/guide.md:5:" in e and "unclosed code fence" in e for e in errs), errs)

        # cited path:line refs missing and out of range
        errs = self.run_check("# Title\n\n## Summary\n\nSee src/nope.py:3 and src/real.py:99 and src/real.py:2\n")
        ref_errs = [e for e in errs if "cited reference" in e]
        self.assertEqual(len(ref_errs), 2, ref_errs)
        self.assertTrue(all("docs/guide.md:5:" in e for e in ref_errs))

    def test_a13_inline_hosts_anchors_and_non_utf8_targets(self):
        dc = delivery.sd_document_checks
        rule = {"path": "docs/guide.md"}

        def check(body):
            (self.root / "docs" / "guide.md").write_text(body, encoding="utf-8")
            return dc.check_document_file(str(self.root), "docs/guide.md", rule)

        cases = [
            ("hosts", "Connect db.example.com:5432 and 10.0.0.1:8080 and see src/real.py:1.",
             "See src/nope.py:3 and src/real.py:99.", "cited reference"),
            ("inline placeholders", "Use `TODO` and `{{ .Values.x }}` and `TBD` literally.",
             "Real TODO and {{ .Values.x }} here.", "unresolved placeholder"),
            ("inline links and refs", "Syntax `f[a](b)` and `[x](missing.md)` and `src/nope.py:3`.",
             "Real [x](missing.md) and src/nope.py:3.", "cited reference"),
            ("dup anchors", "## Usage\n\na\n\n## Usage\n\nb\n\n[g](#usage-1) [h](#usage)",
             "## Usage\n\na\n\n## Usage\n\nb\n\n[g](#usage-2)", "broken anchor"),
            ("html anchor", '<a id="foo"></a>\n\n[g](#foo)', '<a id="foo"></a>\n\n[g](#bar)', "broken anchor"),
            ("setext", "Usage\n-----\n\nTop\n===\n\n[g](#usage) [t](#top)",
             "Usage\n-----\n\n[g](#usage-title)", "broken anchor"),
            ("heading with link", "## Usage [guide](other.md)\n\n[g](#usage-guide)",
             "## Usage [guide](other.md)\n\n[g](#usage-guideothermd)", "broken anchor"),
            ("html and custom anchor", '<span id="htmlid"></span> [x](#htmlid) {#custom-id}',
             '<span id="htmlid"></span> [x](#missing-html)', "broken anchor"),
        ]
        for name, good, bad, token in cases:
            with self.subTest(case=name, kind="pass"):
                self.assertEqual(check(good), [])
            with self.subTest(case=name, kind="fail"):
                errs = check(bad)
                self.assertTrue(errs, f"{name} failing example must produce a violation")
                if token:
                    self.assertTrue(any(token in e for e in errs), errs)
        (self.root / "docs" / "binary.md").write_bytes(b"\xff\xfe\x00invalid")
        (self.root / "src" / "bin.py").write_bytes(b"\xff\xfe\x00invalid")
        link_errs = check("See [b](binary.md#foo).")
        self.assertTrue(any("UTF-8" in e for e in link_errs), link_errs)
        ref_errs = check("See src/bin.py:1.")
        self.assertTrue(any("UTF-8" in e and "bin.py" in e for e in ref_errs), ref_errs)


class DocumentSingleE2ETests(unittest.TestCase):
    def make_doc_fixture(self):
        f = Fixture()
        self.addCleanup(f.close)
        f.contract["task_size"] = "S"
        f.contract["deliverable_kind"] = "document"
        f.contract["allowed_writes"] = ["guide.md"]
        f.contract["definition_of_done"] = {
            "checks": [{"id": "doc-present", "command": [sys.executable, "-c",
                        "import pathlib,sys; p=pathlib.Path('guide.md'); sys.exit(0 if p.is_file() and '# Title' in p.read_text() else 1)"],
                        "timeout_seconds": 10, "external_call": False, "max_calls": 20}],
            "artifacts": ["guide.md"],
        }
        f.contract["deterministic_review"] = {"documents": [
            {"path": "guide.md", "required_headings": ["Title", "Summary"]}]}
        f.contract["budgets"]["check_invocations"] = 100
        f.write_contract()
        return f

    def test_document_only_run_passes_without_code_tests_and_style_finding_cannot_reject(self):
        f = self.make_doc_fixture()
        good_doc = "# Title\n\n## Summary\n\nConclusion first from opened source.\n"
        files_env = json.dumps({"guide.md": good_doc})
        plan = json.dumps({"action": "execute", "checkpoint": "doc", "instruction": "Write guide.md.",
                           "final": True, "checks": ["doc-present"], "artifacts": ["guide.md"]})
        res = f.run(FAKE_EXECUTOR_FILES_JSON=files_env, FAKE_PLAN_DECISION_JSON=plan,
                    FAKE_REVIEWER_SEQUENCE_JSON=json.dumps({"fresh": ["p2_only_pass"]}))
        self.assertEqual(res.returncode, 0, res.stdout + res.stderr)
        st = f.saved()
        self.assertEqual(st["status"], "completed")
        self.assertEqual(len(f.calls("reviewer")), 1)
        exec_prompts = [p.read_text(encoding="utf-8")
                        for p in f.state.glob("checkpoints/*/*/executor-turn-*/prompt.txt")]
        self.assertTrue(any("DOCUMENT DELIVERABLE RULES" in t for t in exec_prompts))
        rev_prompts = [p.read_text(encoding="utf-8") for p in f.state.glob("checkpoints/*/*/reviews/*/prompt.txt")]
        self.assertTrue(any("DOCUMENT REVIEW CRITERIA" in t and "Not blocking" in t for t in rev_prompts))

    def test_document_deterministic_failure_short_circuits_review_in_single_repo(self):
        f = self.make_doc_fixture()
        bad_doc = "# Title\n\nTODO fill summary\n"
        good_doc = "# Title\n\n## Summary\n\nDone.\n"
        files_env = json.dumps({"guide.md": [bad_doc, good_doc]})
        plan = json.dumps({"action": "execute", "checkpoint": "doc", "instruction": "Write guide.md.",
                           "final": True, "checks": ["doc-present"], "artifacts": ["guide.md"]})
        res = f.run(FAKE_EXECUTOR_FILES_JSON=files_env, FAKE_PLAN_DECISION_JSON=plan)
        self.assertEqual(res.returncode, 0, res.stdout + res.stderr)
        self.assertEqual(len(f.calls("reviewer")), 1, "bad document must not reach reviewer")
        st = f.saved()
        self.assertEqual(st["checkpoints"][0]["attempts"][0]["decision_source"], "deterministic_checks")
        self.assertIn("guide.md:", st["checkpoints"][0]["attempts"][0]["correction"])


class DocumentWorkspaceE2ETests(WsV011Case):
    def test_workspace_document_violations_reach_executor_before_review_and_mixed_paths_validate(self):
        f = self.f
        f.contract["deliverable_kind"] = "mixed"
        f.contract["deterministic_review"] = {"documents": [
            {"path": "svc-a/src/guide.md", "required_headings": ["Title", "Summary"]}]}
        f.write_contract()
        doc = self.discovery_doc([{"repo": "svc-a", "checks": ["check-a"]}],
                                 extra_not_required=["svc-b"], matrix_rows=[matrix_row("M-a", "svc-a")])
        self.approve_from_suggested(doc, scope_mutator=lambda s: [
            r.update({"document_paths": ["src/guide.md"]}) for r in s["repos"]])
        run_git(f.repo_a, "checkout", "-q", "-b", "feature/example-task")
        saved_scope_row = next(r for r in f.saved()["scope"]["repos"] if r["repo"] == "svc-a")
        self.assertEqual(saved_scope_row["document_paths"], ["src/guide.md"])

        bad_doc = "# Title\n\nTODO write summary\n"
        good_doc = "# Title\n\n## Summary\n\nVerified summary statement.\n"
        script = json.dumps({"svc-a": {"turns": [
            {"write": {"src/a.txt": "A\n", "src/guide.md": bad_doc}},
            {"write": {"src/a.txt": "A\n", "src/guide.md": good_doc}}]}})
        run = f.run(FAKE_WS_SCRIPT_JSON=script)
        self.assertEqual(run.returncode, 0, run.stdout + run.stderr)
        self.assertEqual(f.saved()["status"], "completed")
        self.assertEqual(len(f.calls("reviewer")), 2,
                         "document violation returned to executor without any reviewer calls on bad turn")
        rejected = [a for cp in f.saved()["checkpoints"] for a in cp["attempts"] if a["decision"] == "rejected"]
        self.assertEqual(len(rejected), 1)
        self.assertEqual(rejected[0]["decision_source"], "documents_deterministic")
        self.assertIn("svc-a/src/guide.md:", rejected[0]["correction"])
        exec_prompts = [p.read_text(encoding="utf-8")
                        for p in f.state.rglob("prompt.txt")
                        if "repo-" in p.parent.name and "executor" in p.parent.name]
        self.assertTrue(any("DOCUMENT DELIVERABLE RULES" in t for t in exec_prompts))

    def test_a18_mixed_document_paths_drive_rules_criteria_and_single_prompt_section(self):
        f = self.f
        f.contract["deliverable_kind"] = "mixed"
        f.contract.pop("deterministic_review", None)
        f.write_contract()
        doc = self.discovery_doc([{"repo": "svc-a", "checks": ["check-a"]}],
                                 extra_not_required=["svc-b"], matrix_rows=[matrix_row("M-a", "svc-a")])
        self.approve_from_suggested(doc, scope_mutator=lambda s: [
            r.update({"document_paths": ["src/notes.md"]}) for r in s["repos"]])
        run_git(f.repo_a, "checkout", "-q", "-b", "feature/example-task")
        bad_doc = "Notes with TODO unresolved\n"
        good_doc = "# Notes\n\nVerified conclusion from src/a.txt.\n"
        script = json.dumps({"svc-a": {"turns": [
            {"write": {"src/a.txt": "A\n", "src/notes.md": bad_doc}},
            {"write": {"src/a.txt": "A\n", "src/notes.md": good_doc}}]}})
        run = f.run(FAKE_WS_SCRIPT_JSON=script)
        self.assertEqual(run.returncode, 0, run.stdout + run.stderr)
        st = f.saved()
        self.assertEqual(st["status"], "completed")
        rejected = [a for cp in st["checkpoints"] for a in cp["attempts"] if a["decision"] == "rejected"]
        self.assertTrue(rejected and rejected[0]["decision_source"] == "documents_deterministic", rejected)
        self.assertIn("svc-a/src/notes.md:", rejected[0]["correction"])
        exec_prompts = [p.read_text(encoding="utf-8")
                        for p in f.state.rglob("prompt.txt")
                        if "repo-" in p.parent.name and "executor" in p.parent.name]
        self.assertTrue(exec_prompts)
        for text in exec_prompts:
            self.assertEqual(text.count("DOCUMENT DELIVERABLE RULES"), 1)
        bundles = sorted(f.state.rglob("review-bundle-*.json"), key=lambda p: p.stat().st_mtime)
        bundle = json.loads(bundles[-1].read_text(encoding="utf-8"))
        scope_entry = next(r for r in bundle["workspace_scope"] if r["repo"] == "svc-a")
        self.assertEqual(scope_entry.get("document_paths"), ["src/notes.md"])
        rev_prompts = [p.read_text(encoding="utf-8") for p in f.state.rglob("prompt.txt")
                       if "/reviews/" in str(p)]
        self.assertTrue(any("svc-a/src/notes.md" in t and "DOCUMENT REVIEW CRITERIA" in t for t in rev_prompts))


if __name__ == "__main__":
    unittest.main()
