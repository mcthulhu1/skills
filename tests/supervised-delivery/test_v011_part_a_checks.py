"""Part A A21 tests: generated check templates for discovered repositories."""
import json
import os
import pathlib
import sys
import unittest

from test_supervised_delivery import delivery
from test_v010_discovery_scope import WorkspaceFixture, run_git
from test_v011_part_a_workspace import approve, run_phase1, ws_doc

sd_check_templates = __import__("sd_check_templates")


class CheckTemplateTests(unittest.TestCase):
    def test_templates_detection_params_and_profile_overrides(self):
        import tempfile
        with tempfile.TemporaryDirectory(prefix="sd-check-tpl-") as tmp:
            root = pathlib.Path(tmp)
            cases = [
                ("gradle", ["gradlew", "build.gradle"], "gradle"),
                ("maven", ["mvnw", "pom.xml"], "maven"),
                ("go", ["go.mod"], "go"),
                ("cargo", ["Cargo.toml"], "cargo"),
                ("npm", ["package.json"], "npm"),
                ("npm-no-script", ["package.json"], None),
                ("python", ["pyproject.toml"], "python"),
            ]
            templates = sd_check_templates.builtin_check_templates()
            for label, names, expected in cases:
                with self.subTest(case=label):
                    repo = root / label
                    repo.mkdir()
                    mapping = {name: "" for name in names}
                    if label == "npm":
                        mapping["package.json"] = '{"scripts": {"test": "jest"}}'
                    if label == "npm-no-script":
                        mapping["package.json"] = '{"scripts": {}}'
                    for rel, content in mapping.items():
                        (repo / rel).write_text(content, encoding="utf-8")
                    if expected:
                        spec = templates[expected]
                        self.assertTrue(sd_check_templates.template_matches_repo(expected, spec, str(repo)))
                        self.assertEqual(sd_check_templates.choose_template_for_repo(str(repo), templates),
                                         expected)
                    else:
                        for name, spec in templates.items():
                            self.assertFalse(sd_check_templates.template_matches_repo(name, spec, str(repo)),
                                             name)

            gradle_repo = root / "gradle"
            (gradle_repo / "settings.gradle").write_text("include ':app', ':lib:core'\n", encoding="utf-8")
            chosen = sd_check_templates.choose_template_for_repo(str(gradle_repo), templates, "gradle")
            self.assertEqual(chosen, "gradle")
            mod_check = sd_check_templates.render_template_check(
                "svc-b", "gradle", templates["gradle"], {"module": ":app"}, str(gradle_repo))
            self.assertEqual(mod_check["command"], ["./gradlew", ":app:test"])
            self.assertRegex(mod_check["id"], r"^[A-Za-z0-9][A-Za-z0-9._-]{0,63}$")
            again = sd_check_templates.render_template_check(
                "svc-b", "gradle", templates["gradle"], {"module": "app"}, str(gradle_repo))
            self.assertEqual(mod_check["id"], again["id"], "module id must be stable across spellings")
            for bad_module in ("evil; rm -rf", "--init-script=x", ":missing-module"):
                bad = sd_check_templates.render_template_check(
                    "svc-b", "gradle", templates["gradle"], {"module": bad_module}, str(gradle_repo))
                self.assertEqual(bad["command"], ["./gradlew", "test"], bad_module)

            custom_profile = {"check_templates": {
                "go": {"argv": ["go", "test", "-short", "./..."], "cwd": ".", "timeout_seconds": 30,
                       "max_calls": 5, "build_files": ["go.mod"]}}}
            merged = sd_check_templates.merged_check_templates(custom_profile)
            self.assertEqual(merged["go"]["argv"], ["go", "test", "-short", "./..."])
            self.assertEqual(merged["gradle"]["argv"], templates["gradle"]["argv"])
            delivery.sd_operator_profile.validate_operator_profile(custom_profile)
            for bad_argv in (["mvn", "deploy"], ["npm", "publish"], ["git", "push"], ["./gradlew", "install"]):
                with self.assertRaises(delivery.sd_operator_profile.ProfileError):
                    delivery.sd_operator_profile.validate_operator_profile({
                        "check_templates": {"custom": {"argv": bad_argv}}})


class GeneratedChecksWorkspaceTests(unittest.TestCase):
    def test_missing_repo_check_generated_proven_and_never_foreign(self):
        f = WorkspaceFixture()
        try:
            f.contract["definition_of_done"]["checks"] = [
                c for c in f.contract["definition_of_done"]["checks"] if c["id"] != "check-b"]
            gradlew = f.repo_b / "gradlew"
            gradlew.write_text("#!/bin/sh\nexit 0\n", encoding="utf-8")
            gradlew.chmod(0o755)
            run_git(f.repo_b, "add", "gradlew")
            run_git(f.repo_b, "-c", "user.name=fixture", "-c", "user.email=fixture@example.invalid",
                    "-c", "commit.gpgsign=false", "-c", "core.hooksPath=/dev/null",
                    "commit", "-q", "-m", "add gradle wrapper")
            f.write_contract()
            doc = ws_doc([{"repo": "svc-a", "checks": ["check-a"]},
                          {"repo": "svc-b", "checks": ["check-a"]}])
            run_phase1(self, f, doc)
            for rp in (f.repo_a, f.repo_b):
                run_git(rp, "checkout", "-q", "-b", "feature/example-task")
            st0 = f.saved()
            svc_b_map = next(r for r in st0["impact_map"]["repos"] if r["repo"] == "svc-b")
            self.assertNotIn("check-a", svc_b_map["checks"])
            self.assertTrue(svc_b_map["checks"])
            approve(f)
            st1 = f.saved()
            svc_b_row = next(r for r in st1["scope"]["repos"] if r["repo"] == "svc-b")
            gen_ids = [c for c in svc_b_row["checks"] if c.startswith("gen-")]
            self.assertTrue(gen_ids, svc_b_row)
            self.assertNotIn("check-a", svc_b_row["checks"])
            gen_checks = st1["generated_checks"]
            self.assertTrue(any(c["id"] in gen_ids and c["command"] == ["./gradlew", "test"]
                                and c["repo"] == "svc-b" for c in gen_checks), gen_checks)
            script = {"svc-a": {"turns": [{"write": {"src/a.txt": "A\n"}}]},
                      "svc-b": {"turns": [{"write": {"src/b.txt": "B\n"}}]}}
            res = f.run(FAKE_WS_SCRIPT_JSON=json.dumps(script),
                        FAKE_REVIEWER_SEQUENCE_JSON=json.dumps({"rev-one": ["pass"], "rev-two": ["pass"]}))
            self.assertEqual(res.returncode, 0, res.stdout + res.stderr)
            fin = f.saved()
            self.assertEqual(fin["status"], "completed")
            bcheck = fin.get("baseline_checks") or {}
            self.assertTrue(any(gid in bcheck and bcheck[gid]["exit_code"] == 0 for gid in gen_ids), bcheck.keys())
        finally:
            f.close()

    def test_unmatched_repo_becomes_phase0_question_and_bad_approvals_refused(self):
        f = WorkspaceFixture()
        try:
            f.contract["definition_of_done"]["checks"] = [
                c for c in f.contract["definition_of_done"]["checks"] if c["id"] != "check-b"]
            f.write_contract()
            doc = ws_doc([{"repo": "svc-a", "checks": ["check-a"]},
                          {"repo": "svc-b", "checks": None}])
            run_phase1(self, f, doc)
            st = f.saved()
            self.assertIn("svc-b", st["impact_map"].get("unmatched_check_repos") or [])
            q_text = (f.state / "analyst-questions.md").read_text(encoding="utf-8")
            self.assertIn("svc-b", q_text)
            pend = st["pending_owner_action"]
            self.assertIn("svc-b", pend.get("unmatched_check_repos") or [])

            bad_scope = f.directory / "scope-foreign.json"
            foreign = json.loads((f.state / "suggested-scope.json").read_text(encoding="utf-8"))
            next(r for r in foreign["repos"] if r["repo"] == "svc-b")["checks"] = ["check-a"]
            bad_scope.write_text(json.dumps(foreign), encoding="utf-8")
            r_foreign = f.approve_scope(bad_scope, raw=True)
            self.assertEqual(r_foreign.returncode, 2, r_foreign.stdout + r_foreign.stderr)
            self.assertIn("svc-a", r_foreign.stdout + r_foreign.stderr)

            empty_scope = f.directory / "scope-unmatched.json"
            unmatched = json.loads((f.state / "suggested-scope.json").read_text(encoding="utf-8"))
            unmatched["confirmed_examples"] = [e["id"] for e in st.get("phase0_examples") or []]
            unmatched["question_dispositions"] = []
            next(r for r in unmatched["repos"] if r["repo"] == "svc-b")["checks"] = []
            empty_scope.write_text(json.dumps(unmatched), encoding="utf-8")
            r_empty = f.approve_scope(empty_scope, raw=True)
            self.assertEqual(r_empty.returncode, 2, r_empty.stdout + r_empty.stderr)
            self.assertEqual(f.saved()["status"], "awaiting_owner")
        finally:
            f.close()


if __name__ == "__main__":
    unittest.main()
