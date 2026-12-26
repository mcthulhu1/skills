"""Offline tests for v0.7 policy freeze, contract matrix and spec sources."""
import copy
import json
import os
import pathlib
import sys
import unittest
import unittest.mock

from test_supervised_delivery import Fixture, delivery


MATRIX_ROWS = [
    {"id": "M1", "spec_ref": "S1 «точность»", "field_case": "amount | RUB × PL",
     "input_units_null": "рубли decimal, null отклоняется", "formula_guard": "amount >= 1000 иначе E",
     "expected": "rate 0.05 или E", "test_spec": "belowMin: 999 -> E"},
    {"id": "M2", "spec_ref": "S2", "field_case": "flag × default",
     "input_units_null": "flag missing -> false", "formula_guard": "no guard when flag false",
     "expected": "pass-through", "test_spec": "flagOff: missing -> ok"},
]


def plan_with_matrix(rows=None, selected=None, final=True):
    rows = MATRIX_ROWS if rows is None else rows
    decision = {
        "action": "execute", "checkpoint": "final-delivery",
        "instruction": "Slice 1 (M1): implement mapping and run focused test. "
                       "Slice 2 (M2): implement flag branch and run focused test. "
                       "Slice 3 (M1+M2): run full declared checks.",
        "final": final, "checks": ["content"], "artifacts": ["result.txt"],
        "matrix_rows": ["M1"] if selected is None else selected,
    }
    if rows is not None:
        decision["contract_matrix"] = copy.deepcopy(rows)
    return decision


class PolicyFreezeTest(unittest.TestCase):
    def setUp(self):
        self.fixture = Fixture()
        self.addCleanup(self.fixture.close)
        self.fake = unittest.mock.patch.dict(os.environ, {"SUPERVISED_DELIVERY_OFFLINE_FAKE": "1"})
        self.fake.start()
        self.addCleanup(self.fake.stop)

    def test_validate_contract_does_not_materialize_optional_policies(self):
        contract = copy.deepcopy(self.fixture.contract)
        validated = delivery.validate_contract(contract)
        self.assertNotIn("executor_check_policy", validated)
        self.assertNotIn("review_policy", validated)
        self.assertNotIn("controller_review_policy", validated)
        self.assertNotIn("verdict_format", validated)
        for key, bad in (("review_policy", "sometimes"), ("executor_check_policy", "never"),
                         ("controller_review_policy", "controller_always"), ("verdict_format", 3),
                         ("verdict_format", True)):
            with self.subTest(key=key, value=bad):
                broken = copy.deepcopy(self.fixture.contract)
                broken[key] = bad
                with self.assertRaises(delivery.ContractError):
                    delivery.validate_contract(broken)
        for key, good in (("review_policy", "final_only"), ("executor_check_policy", "executor_must_test"),
                          ("controller_review_policy", "aggregate"), ("verdict_format", 2)):
            explicit = copy.deepcopy(self.fixture.contract)
            explicit[key] = good
            self.assertEqual(delivery.validate_contract(explicit)[key], good)
        explicit_policy = copy.deepcopy(self.fixture.contract)
        explicit_policy["executor_check_policy"] = "launcher_only"
        self.assertEqual(delivery.validate_contract(explicit_policy)["executor_check_policy"], "launcher_only")

    def test_new_run_freezes_default_policies_and_legacy_saved_state_backfills(self):
        confirmation = None
        self.fixture.add_fake_architect()
        self.fixture.contract["task_size"] = "M"
        self.fixture.write_contract()
        confirmation = delivery.sha256_file(str(self.fixture.contract_path))
        with unittest.mock.patch.dict(os.environ, self.fixture.environment()):
            instance = delivery.Delivery(str(self.fixture.contract_path), str(self.fixture.state), confirmation)
            instance.initialize()
        state = self.fixture.saved()
        self.assertEqual(state["policies"], {
            "verdict_format": 2, "review_policy": "final_only",
            "executor_check_policy": "executor_must_test", "controller_review_policy": "aggregate",
            "external_guard_v2": True, "active_wall_clock": True,
            "matrix_binding": True, "matrix_gate": True, "phase0_flow": "single_discovery",
            "spec_gap_stop": True, "delta_lock": True,
            "review_convergence": True, "correction_cap": True, "reviewers_by_size": True,
            "read_only_auto_repeat": True, "provider_wait": True,
            "preapproval_baseline": True, "independent_blockers": True,
            "architect_dispute_decision": True})
        self.assertEqual(state["spec_sources"], [])

        state_path = self.fixture.state / "state.json"
        state.pop("policies")
        state.pop("spec_sources", None)
        state_path.write_text(json.dumps(state))
        with unittest.mock.patch.dict(os.environ, self.fixture.environment()):
            resumed = delivery.Delivery(str(self.fixture.contract_path), str(self.fixture.state), confirmation)
            resumed.initialize()
            policies = resumed.policy("verdict_format"), resumed.policy("review_policy")
            executor_role = resumed.role_contract("executor")
        self.assertEqual(policies, (1, "every_stage"))
        reloaded = self.fixture.saved()["policies"]
        self.assertEqual(reloaded, {
            "verdict_format": 1, "review_policy": "every_stage",
            "executor_check_policy": "launcher_only", "controller_review_policy": "llm_evaluate",
            "external_guard_v2": False, "active_wall_clock": False,
            "matrix_binding": False, "matrix_gate": False, "phase0_flow": "single_discovery",
            "spec_gap_stop": False, "delta_lock": False,
            "review_convergence": False, "correction_cap": False, "reviewers_by_size": False,
            "read_only_auto_repeat": False, "provider_wait": False,
            "preapproval_baseline": False, "independent_blockers": False,
            "architect_dispute_decision": False})
        self.assertEqual(executor_role["executor_check_policy"], "launcher_only")
        self.assertNotIn("contract_matrix", executor_role)
        self.assertNotIn("spec_sources", executor_role)
        self.assertNotIn("review_policy", executor_role)


class SpecAndMatrixPropagationTest(unittest.TestCase):
    def setUp(self):
        fake_mode = unittest.mock.patch.dict(os.environ, {"SUPERVISED_DELIVERY_OFFLINE_FAKE": "1"})
        fake_mode.start()
        self.addCleanup(fake_mode.stop)
        self.fixture = Fixture()
        self.addCleanup(self.fixture.close)

    def test_external_spec_and_matrix_rows_reach_executor_and_both_reviewers(self):
        spec_dir = self.fixture.directory / "shared-specs" / "spec"
        spec_dir.mkdir(parents=True)
        spec_text = "# Спецификация S1\nСтрока с pipe `a | b` и кириллицей «точность».\nПравило: null -> ошибка E.\n"
        (spec_dir / "SPEC-1.md").write_text(spec_text, encoding="utf-8")
        self.fixture.contract["spec_paths"] = ["shared-specs/spec/SPEC-1.md"]
        self.fixture.contract["executor_context"] = {"paths": []}
        self.fixture.contract["review_context"] = {"paths": []}
        reviewer2 = copy.deepcopy(self.fixture.contract["reviewers"][0])
        reviewer2["id"] = "packet"
        reviewer2["review_mode"] = "one_shot"
        reviewer2["home"] = str(self.fixture.directory / "reviewer-packet-home")
        self.fixture.contract["reviewers"] = [self.fixture.contract["reviewers"][0], reviewer2]
        self.fixture.contract["authorized_external_actions"] = [
            delivery.role_action("controller", "", self.fixture.contract["controller"]),
            delivery.role_action("executor", "", self.fixture.contract["executor"]),
            delivery.role_action("reviewer", "fresh", self.fixture.contract["reviewers"][0]),
            delivery.role_action("reviewer", "packet", reviewer2),
        ]
        self.fixture.add_fake_architect()
        decision = plan_with_matrix()
        result = self.fixture.run(FAKE_PLAN_DECISION_JSON=json.dumps(decision, ensure_ascii=False),
                                  FAKE_START_CORRECT="1")
        self.assertEqual(result.returncode, 0, result.stdout + result.stderr)
        state = self.fixture.saved()
        self.assertEqual(len(state["checkpoints"]), 1)
        checkpoint = state["checkpoints"][0]
        self.assertEqual(checkpoint["matrix_rows"], ["M1"])
        self.assertEqual(state["contract_matrix"], MATRIX_ROWS)
        spec_sha = delivery.hashlib.sha256(spec_text.encode("utf-8")).hexdigest()
        self.assertEqual(state["spec_sources"], [{
            "path": "shared-specs/spec/SPEC-1.md", "sha256": spec_sha, "content": spec_text}])
        executor_prompt = next(self.fixture.state.glob("checkpoints/*/*/executor-turn-*/prompt.txt")).read_text()
        self.assertIn(spec_text, executor_prompt)
        self.assertIn("M1", executor_prompt)
        self.assertIn("рубли decimal, null отклоняется", executor_prompt)
        self.assertIn("executor_must_test", executor_prompt)
        reviewer_prompts = sorted(self.fixture.state.glob("checkpoints/*/*/reviews/*/prompt.txt"))
        self.assertEqual(len(reviewer_prompts), 2)
        for path in reviewer_prompts:
            text = path.read_text()
            self.assertIn(spec_text, text, str(path))
            self.assertIn("S1 «точность»", text, str(path))

        (spec_dir / "SPEC-1.md").unlink()
        self.fixture.write_contract()
        confirmation = delivery.sha256_file(str(self.fixture.contract_path))
        with unittest.mock.patch.dict(os.environ, self.fixture.environment()):
            resumed = delivery.Delivery(str(self.fixture.contract_path), str(self.fixture.state), confirmation)
            resumed.initialize()
            self.assertEqual(resumed.state["spec_sources"][0]["content"], spec_text)

    def test_executor_context_text_projects_selected_matrix_rows_when_paths_empty(self):
        instance = object.__new__(delivery.Delivery)
        instance.repository = str(self.fixture.state / "workspace")
        instance.contract = {"executor_context": {"paths": [], "max_file_bytes": 1024, "max_total_bytes": 4096}}
        instance.state = {"policies": {"verdict_format": 2}, "spec_sources": [], "contract_matrix": MATRIX_ROWS,
                          "checkpoints": [{"matrix_rows": ["M2"]}]}
        text = instance.executor_context_text()
        self.assertIn("M2", text)
        self.assertIn("flag × default", text)
        self.assertNotIn("S1 «точность»", text)

    def test_matrix_validation_rejects_unknown_duplicate_and_malformed_ids(self):
        instance = object.__new__(delivery.Delivery)
        instance.contract = delivery.validate_contract(copy.deepcopy(self.fixture.contract))
        instance.baseline = {}
        instance.state = {"contract_matrix": []}
        good = plan_with_matrix()
        instance.validate_controller_response(copy.deepcopy(good), "plan")
        unknown = plan_with_matrix()
        unknown["matrix_rows"] = ["M99"]
        with self.assertRaises(delivery.DeliveryError):
            instance.validate_controller_response(unknown, "plan")
        duplicate = plan_with_matrix(rows=[MATRIX_ROWS[0], dict(MATRIX_ROWS[0])])
        with self.assertRaises(delivery.DeliveryError):
            instance.validate_controller_response(duplicate, "plan")
        incomplete = plan_with_matrix(rows=[{"id": "M1", "spec_ref": "S1"}])
        with self.assertRaises(delivery.DeliveryError):
            instance.validate_controller_response(incomplete, "plan")
        stage_unknown = {
            "action": "execute", "final": True,
            "stages": [{"checkpoint": "a", "instruction": "do a", "writes": ["result.txt"],
                        "checks": ["content"], "artifacts": ["result.txt"], "matrix_rows": ["M99"]}],
        }
        instance.state["contract_matrix"] = MATRIX_ROWS
        with self.assertRaises(delivery.DeliveryError):
            instance.validate_controller_response(stage_unknown, "plan")

    def test_spec_paths_symlink_missing_oversize_rejected_preflight_before_calls(self):
        outside = self.fixture.directory / "outside-spec.md"
        outside.write_text("spec body\n")
        link = self.fixture.directory / "link-spec.md"
        link.symlink_to(outside)
        oversize = self.fixture.directory / "oversize-spec.md"
        oversize.write_text("x" * (256 * 1024 + 1))
        missing = self.fixture.directory / "missing-spec.md"
        for bad in (str(link), str(missing), str(oversize), 123):
            with self.subTest(bad=bad):
                self.fixture.contract["spec_paths"] = [bad] if isinstance(bad, str) else bad
                self.fixture.write_contract()
                state_dir = self.fixture.directory / ("state-" + str(abs(hash(str(bad)))))
                with unittest.mock.patch.dict(os.environ, self.fixture.environment()):
                    with self.assertRaises(delivery.ContractError):
                        delivery.validate_dry_run(str(self.fixture.contract_path), str(state_dir))
                self.assertEqual(self.fixture.calls("controller"), [])

        self.fixture.contract["spec_paths"] = [str(link)]
        self.fixture.write_contract()
        confirmation = delivery.sha256_file(str(self.fixture.contract_path))
        with unittest.mock.patch.dict(os.environ, self.fixture.environment()):
            instance = delivery.Delivery(str(self.fixture.contract_path), str(self.fixture.state), confirmation)
            with self.assertRaises(delivery.ContractError):
                instance.initialize()
        self.assertEqual(self.fixture.calls("controller"), [])

    def test_final_only_default_runs_one_final_checkpoint_with_single_review(self):
        self.fixture.add_fake_architect()
        result = self.fixture.run(FAKE_PLAN_DECISION_JSON=json.dumps(plan_with_matrix(rows=None)),
                                  FAKE_START_CORRECT="1")
        self.assertEqual(result.returncode, 0, result.stdout + result.stderr)
        state = self.fixture.saved()
        self.assertEqual(state["status"], "completed")
        self.assertEqual(len(state["checkpoints"]), 1)
        self.assertTrue(state["checkpoints"][0]["final"])
        self.assertEqual(state["reviewer_calls"], 1)


if __name__ == "__main__":
    unittest.main()
