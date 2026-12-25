"""Slice 3 tests: approved Contract Matrix across roles, digest binding, matrix_approval gate."""
import copy
import hashlib
import json
import pathlib
import subprocess
import sys
import unittest

from test_supervised_delivery import Fixture, FAKE, delivery
from v011_common import WsV011Case, matrix_row, run_git


class Slice3WorkspaceMatrixTests(WsV011Case):
    def test_d2_matrix_reaches_executor_reviewer_prompts_and_bundle(self):
        f = self.f
        m_a = matrix_row("M-a", "svc-a", "spec-a", expected="rowA-sentinel-111")
        m_b = matrix_row("M-b", "svc-b", "spec-b", expected="rowB-sentinel-222")
        m_c = matrix_row("M-cross", "svc-a", "spec-x", expected="rowCross-sentinel-333")
        m_c["repos"] = ["svc-a", "svc-b"]
        doc = self.discovery_doc(
            [{"repo": "svc-a", "checks": ["check-a"]},
             {"repo": "svc-b", "checks": ["check-b"], "depends_on": ["svc-a"]}],
            matrix_rows=[m_a, m_b, m_c])
        run_p1 = self.run_phase1(doc)
        act = f.saved()["pending_owner_action"]
        self.assertEqual(act["kind"], "scope_approval")
        self.assertTrue(act.get("matrix_path"), "scope_approval action names contract-matrix.json path")
        mfile = pathlib.Path(act["matrix_path"])
        self.assertTrue(mfile.is_file())
        self.assertEqual(delivery.canonical_digest(json.loads(mfile.read_text())), act["contract_matrix_sha256"])

        self.approve_scope()
        self.make_branch(f.repo_a)
        self.make_branch(f.repo_b)
        script = {"svc-a": {"turns": [{"write": {"src/a.txt": "A\n"}}]},
                  "svc-b": {"turns": [{"write": {"src/b.txt": "B\n"}}]}}
        run = f.run(FAKE_WS_SCRIPT_JSON=json.dumps(script))
        self.assertEqual(run.returncode, 0, run.stdout + run.stderr)

        import os
        marker_a = f'"repository": "{os.path.realpath(str(f.repo_a))}"'
        marker_b = f'"repository": "{os.path.realpath(str(f.repo_b))}"'
        a_prompts, b_prompts = [], []
        for p in f.state.rglob("prompt.txt"):
            if "executor" in p.parent.name and p.parent.name.startswith("repo-"):
                txt = p.read_text(encoding="utf-8")
                if marker_a in txt:
                    a_prompts.append(txt)
                elif marker_b in txt:
                    b_prompts.append(txt)
        self.assertTrue(a_prompts and b_prompts)
        self.assertIn("rowA-sentinel-111", a_prompts[-1])
        self.assertIn("rowCross-sentinel-333", a_prompts[-1])
        self.assertNotIn("rowB-sentinel-222", a_prompts[-1], "executor gets own repo + direct dependency rows only")
        self.assertIn("rowA-sentinel-111", b_prompts[-1], "dependant executor gets direct dependency rows")
        self.assertIn("rowB-sentinel-222", b_prompts[-1])

        r_prompts = [p.read_text(encoding="utf-8") for p in f.state.rglob("prompt.txt")
                     if p.parent.parent.name == "reviews" or "/reviews/" in str(p)]
        self.assertTrue(r_prompts)
        self.assertTrue(any(all(s in t for s in ("rowA-sentinel-111", "rowB-sentinel-222", "rowCross-sentinel-333"))
                            for t in r_prompts), "reviewer prompt contract projection carries all approved rows")
        bundles = sorted(f.state.rglob("review-bundle-*.json"), key=lambda p: p.stat().st_mtime)
        final_bundle = json.loads(bundles[-1].read_text(encoding="utf-8"))
        bundle_ids = {r["id"] for r in final_bundle.get("contract_matrix") or []}
        self.assertTrue(any(rid.endswith("-M-a") for rid in bundle_ids), bundle_ids)
        self.assertTrue(any(rid.endswith("-M-b") for rid in bundle_ids), bundle_ids)
        self.assertEqual(bundle_ids, {r["id"] for r in f.saved()["contract_matrix"]})

    def test_matrix_validation_errors_return_exact_feedback_to_discovery(self):
        cases = []
        bad_unknown = self.discovery_doc([{"repo": "svc-a", "checks": ["check-a"]},
                                          {"repo": "svc-b", "checks": ["check-b"]}])
        bad_unknown["contract_matrix"] = [dict(matrix_row("M1", "svc-a"), repos=["ghost-repo"])]
        cases.append((bad_unknown, "ghost-repo"))

        bad_dup = self.discovery_doc([{"repo": "svc-a", "checks": ["check-a"]},
                                      {"repo": "svc-b", "checks": ["check-b"]}],
                                     matrix_rows=[matrix_row("M1", "svc-a"), matrix_row("M1", "svc-a")])
        cases.append((bad_dup, "duplicate"))

        bad_empty = self.discovery_doc([{"repo": "svc-a", "checks": ["check-a"]},
                                        {"repo": "svc-b", "checks": ["check-b"]}])
        bad_empty["contract_matrix"][0]["expected"] = "   "
        cases.append((bad_empty, "expected"))

        missing_repo_row = self.discovery_doc([{"repo": "svc-a", "checks": ["check-a"]},
                                               {"repo": "svc-b", "checks": ["check-b"]}],
                                              matrix_rows=[matrix_row("M1", "svc-a")])
        cases.append((missing_repo_row, "svc-b"))

        uncovered_item = self.discovery_doc(
            [{"repo": "svc-a", "checks": ["check-a"]}], extra_not_required=["svc-b"],
            matrix_rows=[matrix_row("M1", "svc-a", spec_ref="other-item")],
            extra={"spec_item_coverage": [{"item": "item-X", "disposition": "covered",
                                           "reason": "covered in code", "repos": ["svc-a"]}]})
        self.f.contract["workspace_config"]["required_coverage_spec_items"] = ["item-X"]
        self.f.write_contract()
        cases.append((uncovered_item, "item-X"))

        good = self.discovery_doc([{"repo": "svc-a", "checks": ["check-a"]},
                                   {"repo": "svc-b", "checks": ["check-b"]}])
        good_item = self.discovery_doc(
            [{"repo": "svc-a", "checks": ["check-a"]},
             {"repo": "svc-b", "checks": ["check-b"]}],
            matrix_rows=[matrix_row("M1", "svc-a", spec_ref="item-X"),
                         matrix_row("M2", "svc-b", spec_ref="spec-b")],
            extra={"spec_item_coverage": [{"item": "item-X", "disposition": "covered",
                                           "reason": "covered by M1", "repos": ["svc-a"]}]})
        for idx, (bad, needle) in enumerate(cases):
            with self.subTest(case=idx):
                f2 = type(self.f)()
                self.addCleanup(f2.close)
                f2.contract["workspace_config"]["required_coverage_spec_items"] = \
                    ["item-X"] if needle == "item-X" else []
                f2.write_contract()
                run = f2.run(FAKE_DISCOVERY_SEQUENCE_JSON=json.dumps(
                    [bad, good_item if needle == "item-X" else good]))
                self.assertEqual(run.returncode, 5, run.stdout + run.stderr)
                self.assertEqual(f2.saved()["pending_owner_action"]["kind"], "scope_approval")
                prompts = sorted(f2.state.glob("discovery/turn-*/prompt.txt"))
                self.assertGreaterEqual(len(prompts), 3)
                retry_prompts = [p.read_text(encoding="utf-8") for p in prompts[2:]]
                self.assertTrue(any(needle in txt for txt in retry_prompts),
                                f"lane retry prompt carries exact validation feedback for {needle}")

    def test_scope_sha256_binds_matrix_owner_correction_and_expansion_rules(self):
        f = self.f
        doc = self.discovery_doc([{"repo": "svc-a", "checks": ["check-a"]}], extra_not_required=["svc-b"])
        self.run_phase1(doc)
        raw_scope = json.loads((f.state / "suggested-scope.json").read_text())
        raw_scope["repos"] = [r for r in raw_scope["repos"] if r["repo"] == "svc-a"]

        s_orig = f.directory / "s-orig.json"
        s_orig.write_text(json.dumps(raw_scope))
        dry1 = f.approve_scope(s_orig)
        self.assertEqual(dry1.returncode, 0, dry1.stdout + dry1.stderr)

        corrected_rows = copy.deepcopy(f.saved()["contract_matrix"])
        corrected_rows[0]["expected"] = "owner-corrected-expected-999"
        s_corr = dict(raw_scope, contract_matrix=corrected_rows)
        s_corr_path = f.directory / "s-corr.json"
        s_corr_path.write_text(json.dumps(s_corr))
        dry2 = f.approve_scope(s_corr_path)
        self.assertEqual(dry2.returncode, 0, dry2.stdout + dry2.stderr)
        self.assertNotEqual(json.loads(dry1.stdout)["scope_sha256"], json.loads(dry2.stdout)["scope_sha256"],
                            "scope_sha256 must bind approved matrix digest")
        app = f.approve_scope(s_corr_path, confirm=json.loads(dry2.stdout)["scope_sha256"])
        self.assertEqual(app.returncode, 0)
        self.assertEqual(f.saved()["contract_matrix"][0]["expected"], "owner-corrected-expected-999")
        self.assertEqual(json.loads((f.state / "contract-matrix.json").read_text())[0]["expected"],
                         "owner-corrected-expected-999")

        self.make_branch(f.repo_a)
        run = f.run(FAKE_WS_SCRIPT_JSON=json.dumps({"svc-a": {"turns": [{"write": {"src/a.txt": "A\n"}}]}}))
        self.assertEqual(run.returncode, 0, run.stdout + run.stderr)
        exec_prompts = [p.read_text(encoding="utf-8") for p in f.state.rglob("prompt.txt")
                        if "executor" in p.parent.name and "repo-" in p.parent.name]
        self.assertTrue(any("owner-corrected-expected-999" in p for p in exec_prompts))

        # Unit-level scope expansion: adding rows allowed, changing existing silently rejected.
        st = f.saved()
        st["policies"]["matrix_binding"] = True
        inv = st["inventory"]
        ws_cfg = f.contract["workspace_config"]
        ids = {c["id"] for c in f.contract["definition_of_done"]["checks"]}
        base_scope_doc = {"repos": st["scope"]["repos"], "contract_matrix": st["contract_matrix"]}
        added_doc = dict(base_scope_doc,
                         contract_matrix=st["contract_matrix"] + [matrix_row("M-new", "svc-a")])
        built_add = delivery.build_normalized_scope(added_doc, st, inv, ws_cfg, ids, expansion=True)
        self.assertEqual({r["id"] for r in built_add["contract_matrix"]}, {st["contract_matrix"][0]["id"], "M-new"})
        changed_doc = dict(base_scope_doc)
        ch_rows = copy.deepcopy(st["contract_matrix"])
        ch_rows[0]["expected"] = "silently changed"
        changed_doc["contract_matrix"] = ch_rows
        with self.assertRaisesRegex(delivery.ContractError, "existing|expansion|change"):
            delivery.build_normalized_scope(changed_doc, st, inv, ws_cfg, ids, expansion=True)


class Slice3SingleRepoMatrixGateTests(unittest.TestCase):
    def test_matrix_approval_gate_for_M_and_S_bypass(self):
        for size, expect_gate in (("M", True), ("S", False)):
            with self.subTest(size=size):
                fixture = Fixture()
                self.addCleanup(fixture.close)
                fixture.contract["task_size"] = size
                fixture.contract["architect"] = {
                    "command": [sys.executable, str(FAKE), "architect"],
                    "cli": "kimi", "model": "synthetic-arch-model",
                    "provider": "moonshot", "effort": "high",
                    "home": str(fixture.directory / "arch-home"), "estimated_tokens": 10, "external_call": True}
                fixture.contract["authorized_external_actions"].append(
                    delivery.role_action("architect", "", fixture.contract["architect"]))
                fixture.contract["budgets"]["architect_turns"] = 10
                fixture.write_contract()

                plan = {"action": "execute", "checkpoint": "m1", "instruction": "Write result.txt done.",
                        "final": True, "checks": ["content"], "artifacts": ["result.txt"],
                        "matrix_rows": ["M1"],
                        "contract_matrix": [{"id": "M1", "spec_ref": "S1", "field_case": "f",
                                             "input_units_null": "u", "formula_guard": "g",
                                             "expected": "done", "test_spec": "t"}]}
                # Run validate+run raw so matrix_approval stop is observed directly.
                val = subprocess.run([sys.executable, str(delivery.__file__), "validate", str(fixture.contract_path),
                                      "--state-dir", str(fixture.state), "--json"],
                                     capture_output=True, text=True, env=fixture.environment())
                self.assertEqual(val.returncode, 0, val.stdout + val.stderr)
                digest = json.loads(val.stdout)["contract_sha256"]
                run1 = subprocess.run([sys.executable, str(delivery.__file__), "run", str(fixture.contract_path),
                                       "--state-dir", str(fixture.state), "--confirm-contract-sha256", digest],
                                      capture_output=True, text=True, env=fixture.environment(
                                          FAKE_PLAN_DECISION_JSON=json.dumps(plan)))
                if not expect_gate:
                    self.assertEqual(run1.returncode, 0, run1.stdout + run1.stderr)
                    self.assertEqual(fixture.calls("architect"), [])
                    self.assertNotEqual(fixture.saved()["status"], "awaiting_owner")
                    continue

                self.assertEqual(run1.returncode, 5, run1.stdout + run1.stderr)
                st1 = fixture.saved()
                self.assertEqual(st1["pending_owner_action"]["kind"], "matrix_approval")
                self.assertEqual(len(fixture.calls("executor")), 0, "no executor before matrix_approval")
                self.assertGreaterEqual(len(fixture.calls("architect")), 1)
                mfile = fixture.state / "contract-matrix.json"
                self.assertTrue(mfile.is_file())

                owner_matrix = copy.deepcopy(st1["contract_matrix"])
                owner_matrix[0]["expected"] = "done"  # approved unchanged or corrected
                mf = fixture.directory / "matrix-approve.json"
                mf.write_text(json.dumps({"contract_matrix": owner_matrix}))
                dry = subprocess.run([sys.executable, str(delivery.__file__), "approve-scope", "--state-dir",
                                      str(fixture.state), "--scope-file", str(mf), "--json"],
                                     capture_output=True, text=True, env=fixture.environment())
                self.assertEqual(dry.returncode, 0, dry.stdout + dry.stderr)
                scope_sha = json.loads(dry.stdout)["scope_sha256"]
                bad = subprocess.run([sys.executable, str(delivery.__file__), "approve-scope", "--state-dir",
                                      str(fixture.state), "--scope-file", str(mf),
                                      "--confirm-scope-sha256", "0" * 64, "--json"],
                                     capture_output=True, text=True, env=fixture.environment())
                self.assertEqual(bad.returncode, 2)
                app = subprocess.run([sys.executable, str(delivery.__file__), "approve-scope", "--state-dir",
                                      str(fixture.state), "--scope-file", str(mf),
                                      "--confirm-scope-sha256", scope_sha, "--json"],
                                     capture_output=True, text=True, env=fixture.environment())
                self.assertEqual(app.returncode, 0, app.stdout + app.stderr)
                run2 = fixture.run()
                self.assertEqual(run2.returncode, 0, run2.stdout + run2.stderr)
                st2 = fixture.saved()
                self.assertEqual(st2["status"], "completed")
                self.assertEqual(len(st2.get("matrix_approval_history", [])), 1)
                self.assertEqual(st2.get("matrix_gate_done"), True)


if __name__ == "__main__":
    unittest.main()
