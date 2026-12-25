"""Offline tests for deterministic base_ok rejection short-circuit and attempt cap."""
import json
import os
import sys
import unittest
import unittest.mock

from test_supervised_delivery import Fixture, delivery


def always_exit_check(code, stderr_token="CHECK_STDERR_TOKEN failure"):
    return [sys.executable, "-c",
            f"import sys; sys.stderr.write({stderr_token!r} + '\\n'); sys.exit({code})"]


class DeterministicRejectionTest(unittest.TestCase):
    def setUp(self):
        fake_mode = unittest.mock.patch.dict(os.environ, {"SUPERVISED_DELIVERY_OFFLINE_FAKE": "1"})
        fake_mode.start()
        self.addCleanup(fake_mode.stop)
        self.fixture = Fixture()
        self.addCleanup(self.fixture.close)

    def test_red_check_short_circuits_review_and_evaluate_controller(self):
        self.fixture.contract["definition_of_done"]["checks"][0]["command"] = always_exit_check(1)
        self.fixture.contract["allowed_writes"].append("extra.txt")
        result = self.fixture.run(FAKE_START_CORRECT="1", FAKE_EXECUTOR_COUNTER_FILE="extra.txt")
        self.assertNotEqual(result.returncode, 0, result.stdout + result.stderr)
        self.assertEqual(result.returncode, 5, result.stdout + result.stderr)
        state = self.fixture.saved()
        attempts = state["checkpoints"][0]["attempts"]
        self.assertEqual(len(attempts), 3)
        self.assertEqual(state["status"], "blocked_budget")
        self.assertEqual(state["phase"], "executor")
        self.assertIsNone(state["active_attempt"])
        self.assertEqual(state["pending_owner_action"]["kind"], "budget_amendment")
        self.assertEqual(state["pending_owner_action"]["budget"], "max_attempts_per_checkpoint")
        self.assertEqual(attempts[-1]["decision"], "rejected")
        self.assertEqual(attempts[-1]["decision_source"], "deterministic_checks")
        correction = attempts[0]["correction"]
        self.assertTrue(correction)
        self.assertIn("content", correction)
        self.assertIn("CHECK_STDERR_TOKEN", correction)
        evidence_path = self.fixture.state / attempts[0]["evidence"]
        self.assertEqual(delivery.sha256_file(str(evidence_path)), attempts[0]["evidence_sha256"])
        self.assertEqual(attempts[0]["tree_sha256"], state["checkpoints"][0]["attempts"][0]["tree_sha256"])
        self.assertFalse([item for item in state["intents"]
                          if item["kind"] == "reviewer" and item["binding"].get("attempt") == 1])
        self.assertFalse([item for item in state["controller_intents"]
                          if item["binding"].get("phase") == "evaluate"])
        self.assertEqual(state["reviewer_calls"], 0)

    def test_recovery_and_repair_review_after_deterministic_rejection(self):
        self.fixture.contract["definition_of_done"]["checks"][0]["command"] = [
            sys.executable, "-c",
            "import pathlib,sys; ok = pathlib.Path('result.txt').read_text() == 'done\\n'; "
            "sys.stderr.write('ASSERT_FAIL_TOKEN mismatch\\n'); sys.exit(0 if ok else 1)"]
        result = self.fixture.run()
        self.assertEqual(result.returncode, 0, result.stdout + result.stderr)
        state = self.fixture.saved()
        attempts = state["checkpoints"][0]["attempts"]
        self.assertEqual(attempts[0]["decision_source"], "deterministic_checks")
        self.assertFalse([item for item in state["intents"]
                          if item["kind"] == "reviewer" and item["binding"].get("attempt") == 1])
        self.assertFalse([item for item in state["controller_intents"]
                          if item["binding"].get("phase") == "evaluate" and item["binding"].get("attempt") == 1])
        attempt2_prompts = list(self.fixture.state.glob("checkpoints/0001/attempt-02/executor-turn-*/prompt.txt"))
        self.assertTrue(attempt2_prompts)
        self.assertIn("ASSERT_FAIL_TOKEN", attempt2_prompts[0].read_text())
        final_evidence = json.loads((self.fixture.state / state["current_evidence"]).read_text())
        self.assertIsNotNone(final_evidence["repair_review"])
        self.assertEqual(final_evidence["repair_review"]["previous_correction"], attempts[0]["correction"])

    def test_required_change_failure_with_green_check_short_circuits(self):
        self.fixture.contract["definition_of_done"]["checks"][0]["command"] = always_exit_check(0, "green")
        self.fixture.contract["allowed_writes"] = ["result.txt"]
        self.fixture.contract["definition_of_done"]["artifacts"] = ["result.txt"]
        result = self.fixture.run(FAKE_REQUIRED_CHANGES="1")
        self.assertEqual(result.returncode, 0, result.stdout + result.stderr)
        state = self.fixture.saved()
        first = state["checkpoints"][0]["attempts"][0]
        self.assertEqual(first["decision_source"], "deterministic_checks")
        self.assertTrue(first["correction"])
        self.assertIn("result.txt", first["correction"])
        self.assertFalse([item for item in state["intents"]
                          if item["kind"] == "reviewer" and item["binding"].get("attempt") == 1])

    def test_build_deterministic_correction_enumerates_all_base_ok_causes(self):
        instance = object.__new__(delivery.Delivery)
        instance.state_dir = str(self.fixture.state)
        active = {"number": 1, "executor_failure": "EXEC_FAIL_DETAIL", "checks": [],
                  "artifacts": [{"path": "missing.txt", "exists": False}],
                  "required_change_failures": ["need-me.txt: missing string"],
                  "deterministic_review_violations": ["DET_VIOLATION_DETAIL"]}
        evidence = {"rollout_identity": {"status": "unverified"}, "failures": []}
        correction = instance.build_deterministic_correction(active, evidence)
        for token in ("EXEC_FAIL_DETAIL", "unverified", "need-me.txt", "DET_VIOLATION_DETAIL", "missing.txt"):
            self.assertIn(token, correction)
        self.assertLess(len(correction.encode("utf-8")), 32 * 1024)

    def test_amend_cap_state_is_resumable_after_amend_budgets(self):
        self.fixture.contract["budgets"]["max_attempts_per_checkpoint"] = 1
        self.fixture.contract["definition_of_done"]["checks"][0]["command"] = [
            sys.executable, "-c",
            "import pathlib,sys; ok = pathlib.Path('result.txt').read_text() == 'done\\n'; "
            "sys.stderr.write('CAP_CHECK_TOKEN mismatch\\n'); sys.exit(0 if ok else 1)"]
        result = self.fixture.run()
        self.assertEqual(result.returncode, 5, result.stdout + result.stderr)
        state = self.fixture.saved()
        self.assertEqual(len(state["checkpoints"][0]["attempts"]), 1)
        self.assertEqual(state["pending_owner_action"]["budget"], "max_attempts_per_checkpoint")

        amended = json.loads(json.dumps(self.fixture.contract))
        amended["budgets"]["max_attempts_per_checkpoint"] = 2
        self.fixture.contract = amended
        self.fixture.write_contract()
        env = self.fixture.environment()
        with unittest.mock.patch.dict(os.environ, env):
            digest = delivery.sha256_file(str(self.fixture.contract_path))
            amended_result = delivery.amend_budgets(str(self.fixture.contract_path), str(self.fixture.state), digest)
            self.assertTrue(amended_result["amended"])
            self.assertEqual(amended_result["status"], "ready")
        self.assertEqual(len(self.fixture.calls("executor")), 1)
        before_checks = self.fixture.saved()["check_invocations"]
        resume = self.fixture.run()
        self.assertEqual(resume.returncode, 0, resume.stdout + resume.stderr)
        self.assertEqual(len(self.fixture.calls("executor")), 2)
        self.assertEqual(self.fixture.saved()["check_invocations"], before_checks + 1)
        state = self.fixture.saved()
        self.assertEqual(state["checkpoints"][0]["attempts"][0]["decision_source"], "deterministic_checks")


if __name__ == "__main__":
    unittest.main()
