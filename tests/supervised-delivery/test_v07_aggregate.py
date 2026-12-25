"""Offline tests for repair_review union/delta lock and aggregate controller evaluation."""
import copy
import json
import os
import unittest
import unittest.mock

from test_v07_policies import MATRIX_ROWS
from test_supervised_delivery import Fixture, delivery


class RepairReviewUnionTest(unittest.TestCase):
    def setUp(self):
        fake_mode = unittest.mock.patch.dict(os.environ, {"SUPERVISED_DELIVERY_OFFLINE_FAKE": "1"})
        fake_mode.start()
        self.addCleanup(fake_mode.stop)
        self.fixture = Fixture()
        self.addCleanup(self.fixture.close)

    def test_open_findings_union_ids_provenance_and_unique_duplicates(self):
        state_dir = self.fixture.state
        os.makedirs(state_dir, exist_ok=True)
        f_a = {"id": "fA", "severity": "P1", "spec_ref": "M1", "file": "result.txt:1",
               "scenario": "s", "expected": "e", "actual": "a", "minimal_fix": "fix a"}
        prev_doc = {
            "reviews": [
                {"id": "r1", "verdict_error": None, "verdict": {
                    "verdict": "reject", "summary": "r1 found issues",
                    "findings": [f_a, dict(f_a, id="fB"), dict(f_a, id="fB")]}},
                {"id": "r2", "verdict_error": None, "verdict": {
                    "verdict": "reject", "summary": "r2 also rejects",
                    "findings": ["legacy string defect"]}},
                {"id": "r3", "verdict_error": None, "verdict": {
                    "verdict": "pass", "summary": "r3 passes", "findings": []}},
            ],
            "review_bundle": {"path": "bundle-prev.json", "version": 2},
            "failures": ["reviewer r1 rejected: r1 found issues"],
        }
        prev_path = state_dir / "prev.json"
        prev_path.write_text(json.dumps(prev_doc))
        (state_dir / "bundle-prev.json").write_text(json.dumps({"required_artifacts": []}))
        instance = object.__new__(delivery.Delivery)
        instance.state_dir = str(state_dir)
        instance.state = {"review_bundle_payloads": {"bundle-prev.json": {
            "version": 2, "required_artifacts": [], "review_requirements": [{"id": "r1", "requirements": "R"}]}}}
        instance.contract = delivery.validate_contract(copy.deepcopy(self.fixture.contract))
        checkpoint = {"number": 1, "attempts": [{
            "number": 1, "evidence": "prev.json",
            "evidence_sha256": delivery.sha256_file(str(prev_path)),
            "correction": "fix everything together"}]}
        current_evidence = {
            "review_bundle": {"path": "bundle-cur.json", "version": 2},
            "repair_review": None,
        }
        instance.state["review_bundle_payloads"]["bundle-cur.json"] = {
            "version": 2, "required_artifacts": [], "review_requirements": [{"id": "r1", "requirements": "R"}]}

        repair = instance.repair_review_context(checkpoint, current_evidence)
        self.assertIsNotNone(repair)
        self.assertFalse(repair["full_review_required"])
        ids = [item["id"] for item in repair["open_findings"]]
        self.assertEqual(len(ids), len(set(ids)), ids)
        self.assertIn("r1:a1:fA", ids)
        self.assertTrue(any(item["id"].startswith("r2:a1:") for item in repair["open_findings"]))
        by_reviewer = {}
        for item in repair["open_findings"]:
            by_reviewer.setdefault(item["from_reviewer"], []).append(item)
        self.assertEqual(set(by_reviewer), {"r1", "r2"})
        self.assertEqual(by_reviewer["r1"][0]["origin_id"], "fA")
        self.assertTrue(any(item.get("text") == "legacy string defect" or item.get("actual") == "legacy string defect"
                            for item in by_reviewer["r2"]))
        self.assertEqual(repair["previous_correction"], "fix everything together")
        self.assertTrue(repair["previous_failures"])

    def test_multi_reviewer_union_reaches_interactive_and_one_shot_attempt2_prompts(self):
        fixture = self.fixture
        r1 = fixture.contract["reviewers"][0]
        r1["id"] = "r1"
        r2 = copy.deepcopy(r1)
        r2["id"] = "r2"
        r2["review_mode"] = "one_shot"
        r2["home"] = str(fixture.directory / "reviewer-r2-home")
        fixture.contract["reviewers"] = [r1, r2]
        fixture.contract["authorized_external_actions"] = [
            delivery.role_action("controller", "", fixture.contract["controller"]),
            delivery.role_action("executor", "", fixture.contract["executor"]),
            delivery.role_action("reviewer", "r1", r1),
            delivery.role_action("reviewer", "r2", r2),
        ]
        fixture.contract["allowed_writes"].append("extra.txt")
        fixture.write_contract()
        seq = json.dumps({"r1": ["reject", "pass"], "r2": ["pass", "pass"]})
        result = fixture.run(FAKE_EXECUTOR_COUNTER_FILE="extra.txt", FAKE_PLAN_DECISION_JSON=json.dumps({
            "action": "execute", "checkpoint": "final-delivery", "instruction": "Write done.",
            "final": True, "checks": ["content"], "artifacts": ["result.txt"]}),
            FAKE_START_CORRECT="1", FAKE_REVIEWER_SEQUENCE_JSON=seq)
        self.assertEqual(result.returncode, 0, result.stdout + result.stderr)
        state = fixture.saved()
        self.assertEqual(state["controller_turns"], 1)
        self.assertEqual([a["decision"] for a in state["checkpoints"][0]["attempts"]],
                         ["rejected", "accepted"])
        attempt2 = state["checkpoints"][0]["attempts"][1]
        evidence2 = json.loads((fixture.state / attempt2["evidence"]).read_text())
        repair = evidence2["repair_review"]
        self.assertIsNotNone(repair)
        self.assertFalse(repair["full_review_required"])
        self.assertTrue(any(item["from_reviewer"] == "r1" for item in repair["open_findings"]))
        tracking_id = next(item["id"] for item in repair["open_findings"] if item["from_reviewer"] == "r1")
        prompts = {}
        for path in fixture.state.glob("checkpoints/0001/attempt-02/reviews/*/prompt.txt"):
            prompts[path.parent.name] = path.read_text()
        r1_prompt = next(text for name, text in prompts.items() if name.startswith("r1-"))
        r2_prompt = next(text for name, text in prompts.items() if name.startswith("r2-"))
        self.assertIn(tracking_id, r1_prompt)
        self.assertIn(tracking_id, r2_prompt)
        self.assertIn("open_findings", r1_prompt)
        self.assertIn("open_findings", r2_prompt)


class AggregateEvaluateTest(unittest.TestCase):
    def setUp(self):
        fake_mode = unittest.mock.patch.dict(os.environ, {"SUPERVISED_DELIVERY_OFFLINE_FAKE": "1"})
        fake_mode.start()
        self.addCleanup(fake_mode.stop)

    def make_fixture(self):
        fixture = Fixture()
        self.addCleanup(fixture.close)
        return fixture

    def test_aggregate_accepts_final_without_controller_evaluate(self):
        fixture = self.make_fixture()
        result = fixture.run(FAKE_START_CORRECT="1")
        self.assertEqual(result.returncode, 0, result.stdout + result.stderr)
        state = fixture.saved()
        self.assertEqual(state["status"], "completed")
        self.assertEqual(state["controller_turns"], 1)
        self.assertEqual(len(fixture.calls("controller")), 1)
        attempt = state["checkpoints"][0]["attempts"][-1]
        self.assertEqual(attempt["decision"], "accepted")
        self.assertEqual(attempt.get("decision_source"), "gate_aggregate")
        self.assertEqual((fixture.repository / "result.txt").read_text(), "done\n")

    def test_aggregate_nonfinal_milestone_applies_and_plans_next(self):
        fixture = self.make_fixture()
        fixture.contract["review_policy"] = "milestones"
        result = fixture.run(FAKE_TWO_STAGE="1", FAKE_START_CORRECT="1")
        self.assertEqual(result.returncode, 0, result.stdout + result.stderr)
        state = fixture.saved()
        self.assertEqual(state["status"], "completed")
        self.assertEqual(len(state["checkpoints"]), 2)
        self.assertFalse(state["checkpoints"][0]["final"])
        self.assertEqual(state["checkpoints"][0]["attempts"][-1]["decision_source"], "gate_aggregate")
        self.assertEqual(state["checkpoints"][1]["attempts"][-1]["decision_source"], "gate_aggregate")
        phases = [item["binding"]["phase"] for item in state["intents"] if item["kind"] == "controller"]
        self.assertEqual(phases, ["plan", "plan"])

    def test_aggregate_batched_reject_three_findings_zero_controller_turns(self):
        fixture = self.make_fixture()
        fixture.contract["allowed_writes"].append("extra.txt")
        fixture.write_contract()
        seq = json.dumps(["reject3", "pass"])
        result = fixture.run(FAKE_START_CORRECT="1", FAKE_REVIEWER_SEQUENCE_JSON=seq,
                             FAKE_EXECUTOR_COUNTER_FILE="extra.txt")
        self.assertEqual(result.returncode, 0, result.stdout + result.stderr)
        state = fixture.saved()
        self.assertEqual(state["controller_turns"], 1)
        self.assertEqual(len(fixture.calls("controller")), 1)
        self.assertEqual([a["decision"] for a in state["checkpoints"][0]["attempts"]],
                         ["rejected", "accepted"])
        first = state["checkpoints"][0]["attempts"][0]
        self.assertEqual(first.get("decision_source"), "reviewer_reject_aggregate")
        for token in ("f1", "f2", "f3", "fix-one", "fix-two", "fix-three"):
            self.assertIn(token, first["correction"])

    def test_aggregate_applying_hash_guard_still_blocks_tamper(self):
        fixture = self.make_fixture()
        real_recover = delivery.Delivery.recover_apply_journal
        tampered = [False]

        def tamper_workspace(instance, applied):
            result = real_recover(instance, applied)
            if instance.state.get("phase") == "applying" and not tampered[0]:
                tampered[0] = True
                (fixture.state / "workspace" / "result.txt").write_text("tampered after accept\n")
            return result

        with unittest.mock.patch.object(delivery.Delivery, "recover_apply_journal", side_effect=tamper_workspace,
                                        autospec=True):
            with self.assertRaises(delivery.DeliveryError):
                fixture.run_in_process(FAKE_START_CORRECT="1")
        self.assertTrue(tampered[0])
        self.assertFalse((fixture.repository / "result.txt").exists())

    def test_explicit_llm_evaluate_calls_controller_and_uses_shared_rejection_cap(self):
        fixture = self.make_fixture()
        fixture.contract["controller_review_policy"] = "llm_evaluate"
        result = fixture.run(FAKE_START_CORRECT="1")
        self.assertEqual(result.returncode, 0, result.stdout + result.stderr)
        phases = [item["binding"]["phase"] for item in fixture.saved()["intents"] if item["kind"] == "controller"]
        self.assertEqual(phases, ["plan", "evaluate"])

        fixture2 = self.make_fixture()
        fixture2.contract["controller_review_policy"] = "llm_evaluate"
        fixture2.contract["budgets"]["max_attempts_per_checkpoint"] = 2
        fixture2.contract["allowed_writes"].append("extra.txt")
        fixture2.write_contract()
        result2 = fixture2.run(FAKE_START_CORRECT="1", FAKE_REVIEWER_MODE="reject-zero",
                               FAKE_EXECUTOR_COUNTER_FILE="extra.txt")
        self.assertEqual(result2.returncode, 5, result2.stdout + result2.stderr)
        state2 = fixture2.saved()
        self.assertEqual(state2["status"], "blocked_budget")
        self.assertEqual(state2["pending_owner_action"]["budget"], "max_attempts_per_checkpoint")
        self.assertEqual(len(state2["checkpoints"][0]["attempts"]), 2)


if __name__ == "__main__":
    unittest.main()
