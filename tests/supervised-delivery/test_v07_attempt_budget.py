"""Offline tests for max_attempts_per_checkpoint compare-amend and owner summary."""
import copy
import json
import os
import unittest
import unittest.mock

from test_supervised_delivery import Fixture, delivery


class AttemptBudgetTest(unittest.TestCase):
    def setUp(self):
        fake_mode = unittest.mock.patch.dict(os.environ, {"SUPERVISED_DELIVERY_OFFLINE_FAKE": "1"})
        fake_mode.start()
        self.addCleanup(fake_mode.stop)

    def make_fixture(self):
        fixture = Fixture()
        self.addCleanup(fixture.close)
        return fixture

    def test_compare_amended_budgets_missing_key_default_three(self):
        fixture = self.make_fixture()
        old = delivery.validate_contract(copy.deepcopy(fixture.contract))
        self.assertNotIn("max_attempts_per_checkpoint", old["budgets"])
        amended = copy.deepcopy(fixture.contract)
        amended["budgets"]["max_attempts_per_checkpoint"] = 5
        new = delivery.validate_contract(amended)
        changes = delivery.compare_amended_budgets(old, new)
        self.assertEqual(changes["max_attempts_per_checkpoint"], {"before": 3, "after": 5})

        lowered = copy.deepcopy(fixture.contract)
        lowered["budgets"]["max_attempts_per_checkpoint"] = 2
        with self.assertRaises(delivery.ContractError):
            delivery.compare_amended_budgets(old, delivery.validate_contract(lowered))
        same = copy.deepcopy(fixture.contract)
        same["budgets"]["max_attempts_per_checkpoint"] = 3
        with self.assertRaises(delivery.ContractError):
            delivery.compare_amended_budgets(old, delivery.validate_contract(same))
        other_removed = copy.deepcopy(amended)
        other_removed["budgets"].pop("max_total_tokens")
        with self.assertRaises(delivery.ContractError):
            delivery.compare_amended_budgets(old, delivery.validate_contract(other_removed))

    def test_owner_summary_effective_cap_without_mutating_budgets(self):
        fixture = self.make_fixture()
        validated = delivery.validate_contract(copy.deepcopy(fixture.contract))
        summary = delivery.owner_confirmation_summary(validated)
        self.assertEqual(summary["budgets"]["max_attempts_per_checkpoint"], 3)
        self.assertNotIn("max_attempts_per_checkpoint", validated["budgets"])
        validated["budgets"]["max_attempts_per_checkpoint"] = 7
        summary7 = delivery.owner_confirmation_summary(validated)
        self.assertEqual(summary7["budgets"]["max_attempts_per_checkpoint"], 7)

    def test_aggregate_reject_default_cap_stop_and_legacy_amend_to_five_resumes(self):
        fixture = self.make_fixture()
        fixture.contract["allowed_writes"].append("extra.txt")
        seq = json.dumps(["reject", "reject", "reject", "pass"])
        result = fixture.run(FAKE_START_CORRECT="1", FAKE_REVIEWER_SEQUENCE_JSON=seq,
                             FAKE_EXECUTOR_COUNTER_FILE="extra.txt")
        self.assertEqual(result.returncode, 5, result.stdout + result.stderr)
        state = fixture.saved()
        self.assertEqual(state["status"], "blocked_budget")
        self.assertEqual(state["phase"], "executor")
        self.assertEqual(state["pending_owner_action"]["budget"], "max_attempts_per_checkpoint")
        self.assertEqual(len(state["checkpoints"][0]["attempts"]), 3)
        self.assertEqual(state["reviewer_calls"], 3)
        self.assertEqual(state["controller_turns"], 1)
        correction_at_stop = state["pending_correction"]
        self.assertTrue(correction_at_stop)

        amended = copy.deepcopy(fixture.contract)
        self.assertNotIn("max_attempts_per_checkpoint", amended["budgets"])
        amended["budgets"]["max_attempts_per_checkpoint"] = 5
        fixture.contract = amended
        fixture.write_contract()
        with unittest.mock.patch.dict(os.environ, fixture.environment()):
            digest = delivery.sha256_file(str(fixture.contract_path))
            first = delivery.amend_budgets(str(fixture.contract_path), str(fixture.state), digest)
            second = delivery.amend_budgets(str(fixture.contract_path), str(fixture.state), digest)
        self.assertTrue(first["amended"])
        self.assertTrue(second["idempotent"])
        amended_state = fixture.saved()
        self.assertEqual(amended_state["status"], "ready")
        self.assertEqual(amended_state["phase"], "executor")
        self.assertEqual(amended_state["pending_correction"], correction_at_stop)
        self.assertIsNone(amended_state["active_attempt"])

        executor_calls = len(fixture.calls("executor"))
        check_count = amended_state["check_invocations"]
        resumed = fixture.run(FAKE_START_CORRECT="1", FAKE_REVIEWER_SEQUENCE_JSON=seq,
                              FAKE_EXECUTOR_COUNTER_FILE="extra.txt")
        self.assertEqual(resumed.returncode, 0, resumed.stdout + resumed.stderr)
        final_state = fixture.saved()
        self.assertEqual(final_state["status"], "completed")
        self.assertEqual(len(fixture.calls("executor")), executor_calls + 1)
        self.assertEqual(final_state["check_invocations"], check_count + 1)
        self.assertEqual(len(final_state["checkpoints"][0]["attempts"]), 4)
        self.assertEqual(final_state["checkpoints"][0]["attempts"][-1]["decision"], "accepted")

    def test_budget_validation_range(self):
        fixture = self.make_fixture()
        for bad in (0, 101, 2.5, True, "3"):
            contract = copy.deepcopy(fixture.contract)
            contract["budgets"]["max_attempts_per_checkpoint"] = bad
            with self.subTest(bad=bad):
                with self.assertRaises(delivery.ContractError):
                    delivery.validate_contract(contract)


if __name__ == "__main__":
    unittest.main()
