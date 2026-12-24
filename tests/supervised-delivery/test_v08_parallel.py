"""Offline tests for v0.8 up-to-3 parallel executor lanes (CM-01..CM-04)."""
import copy
import json
import os
import sys
import unittest
import unittest.mock

from test_supervised_delivery import Fixture, delivery
from test_multimodel import configure_pi, content_check, refresh_actions


def three_lane_stages():
    return [
        {"checkpoint": "lane-a", "instruction": "Write TARGET_FILE=lane-a.txt now.",
         "writes": ["lane-a.txt"], "checks": ["content"], "artifacts": ["lane-a.txt"]},
        {"checkpoint": "lane-b", "instruction": "Write TARGET_FILE=lane-b.txt now.",
         "writes": ["lane-b.txt"], "checks": ["content-b"], "artifacts": ["lane-b.txt"]},
        {"checkpoint": "lane-c", "instruction": "Write TARGET_FILE=lane-c.txt now.",
         "writes": ["lane-c.txt"], "checks": ["content-c"], "artifacts": ["lane-c.txt"]},
    ]


class ParallelThreeLaneTest(unittest.TestCase):
    def setUp(self):
        fake_mode = unittest.mock.patch.dict(os.environ, {"SUPERVISED_DELIVERY_OFFLINE_FAKE": "1"})
        fake_mode.start()
        self.addCleanup(fake_mode.stop)

    def make_fixture(self):
        fixture = Fixture()
        self.addCleanup(fixture.close)
        return fixture

    def test_cm01_max_parallel_executors_domain_and_default(self):
        fixture = self.make_fixture()
        omitted = copy.deepcopy(fixture.contract)
        self.assertEqual(delivery.validate_contract(omitted)["max_parallel_executors"], 2)
        for good in (1, 2, 3):
            with self.subTest(good=good):
                candidate = copy.deepcopy(fixture.contract)
                candidate["max_parallel_executors"] = good
                self.assertEqual(delivery.validate_contract(candidate)["max_parallel_executors"], good)
        for bad in (0, 4, -1, True, "3", None, 1.0):
            with self.subTest(bad=bad):
                candidate = copy.deepcopy(fixture.contract)
                candidate["max_parallel_executors"] = bad
                with self.assertRaises(delivery.ContractError):
                    delivery.validate_contract(candidate)

    def test_cm02_plan_validation_three_disjoint_stages_and_rejections(self):
        instance = object.__new__(delivery.Delivery)
        instance.contract = {
            "definition_of_done": {"checks": [{"id": "content"}, {"id": "content-b"}, {"id": "content-c"}],
                                   "artifacts": ["lane-a.txt", "lane-b.txt", "lane-c.txt"]},
            "allowed_writes": ["lane-a.txt", "lane-b.txt", "lane-c.txt"],
            "max_parallel_executors": 3,
        }
        instance.baseline = {}
        instance.state = {}
        def three_plan(final=True):
            return {"action": "execute", "final": final, "stages": three_lane_stages()}

        three = three_plan()
        instance.validate_controller_response(three, "plan")
        self.assertEqual(len(three["stages"]), 3)
        self.assertTrue(three["final"])

        four_stages = three_plan(final=False)
        fourth = copy.deepcopy(three_lane_stages()[0])
        fourth["checkpoint"] = "lane-d"
        fourth["writes"] = ["lane-d.txt"]
        fourth["checks"] = ["content"]
        fourth["artifacts"] = []
        instance.contract["allowed_writes"].append("lane-d.txt")
        four_stages["stages"].append(fourth)
        with self.assertRaisesRegex(delivery.DeliveryError, "exceed max_parallel_executors"):
            instance.validate_controller_response(four_stages, "plan")

        instance.contract["max_parallel_executors"] = 2
        with self.assertRaisesRegex(delivery.DeliveryError, "exceed max_parallel_executors"):
            instance.validate_controller_response(three_plan(final=False), "plan")

        instance.contract["max_parallel_executors"] = 3
        overlapping = three_plan(final=False)
        overlapping["stages"][2]["writes"] = ["lane-a.txt"]
        overlapping["stages"][2]["artifacts"] = []
        overlapping["stages"][2]["required_changes"] = [
            {"path": "lane-a.txt", "must_change": True}]
        with self.assertRaisesRegex(delivery.DeliveryError, "overlap"):
            instance.validate_controller_response(overlapping, "plan")

        cross_required = three_plan(final=False)
        cross_required["stages"][2]["required_changes"] = [{"path": "lane-b.txt", "must_change": True}]
        with self.assertRaisesRegex(delivery.DeliveryError, "overlap|outside"):
            instance.validate_controller_response(cross_required, "plan")

        incomplete_final = three_plan()
        incomplete_final["stages"][2]["checks"] = ["content"]
        with self.assertRaisesRegex(delivery.DeliveryError, "definition-of-done"):
            instance.validate_controller_response(incomplete_final, "plan")

    def test_cm03_parallel_executor_turn_stage_bounds(self):
        instance = object.__new__(delivery.Delivery)
        instance.contract = {"max_parallel_executors": 3}
        for count in (1, 4):
            checkpoint = {"stages": [{"checkpoint": f"s{i}"} for i in range(count)]}
            instance.state = {"active_attempt": None}
            with self.assertRaises(delivery.DeliveryError):
                instance.parallel_executor_turn(checkpoint)

    def test_cm03_e2e_three_lane_wave_overlaps_and_reviews_once(self):
        fixture = self.make_fixture()
        fixture.contract["max_parallel_executors"] = 3
        fixture.contract["allowed_writes"] = ["lane-a.txt", "lane-b.txt", "lane-c.txt"]
        fixture.contract["definition_of_done"] = {
            "checks": [content_check("content", "lane-a.txt"), content_check("content-b", "lane-b.txt"),
                       content_check("content-c", "lane-c.txt")],
            "artifacts": ["lane-a.txt", "lane-b.txt", "lane-c.txt"],
        }
        configure_pi(fixture, fixture.contract["executor"], "executor", "pi-executor-home", "max")
        refresh_actions(fixture)
        result = fixture.run(FAKE_PARALLEL_STAGES_JSON=json.dumps(three_lane_stages()),
                             FAKE_LANE_SLEEP="0.4", FAKE_START_CORRECT="1")
        self.assertEqual(result.returncode, 0, result.stdout + result.stderr)
        for name in ("lane-a.txt", "lane-b.txt", "lane-c.txt"):
            self.assertEqual((fixture.repository / name).read_text(), "done\n")
        self.assertEqual(len(fixture.calls("reviewer")), 1)

        executor_calls = fixture.calls("executor")
        self.assertEqual(len(executor_calls), 3)
        session_ids = []
        intervals = []
        for call in executor_calls:
            argv = call["argv"]
            sid = argv[argv.index("--session-id") + 1]
            session_ids.append(sid)
            start = json.loads((fixture.logs / f"lane-start-{sid}.json").read_text())["t"]
            end = json.loads((fixture.logs / f"lane-end-{sid}.json").read_text())["t"]
            intervals.append((start, end))
        self.assertEqual(len(set(session_ids)), 3)
        self.assertLess(max(start for start, _end in intervals),
                        min(end for _start, end in intervals))

        summary = json.loads((fixture.state / "session-summary.json").read_text())
        by_executor = summary["tokens"]["by_executor"]
        for key in ("lane-0", "lane-1", "lane-2"):
            self.assertIn(key, by_executor)
            self.assertGreater(by_executor[key]["total_tokens"], 0)
        self.assertEqual(sum(by_executor[key]["total_tokens"] for key in ("lane-0", "lane-1", "lane-2")),
                         summary["tokens"]["by_role"]["executor"]["total_tokens"])

    def test_cm04_base_ok_parallel_lane_counts_and_identity(self):
        instance = object.__new__(delivery.Delivery)
        instance.contract = {"max_parallel_executors": 3}

        def active_with(lanes):
            return {"parallel": True, "lanes": lanes, "executor_process": {"rollout_identity": {"status": "verified"}},
                    "executor_failure": None, "required_change_failures": [], "deterministic_review_violations": [],
                    "checks": [], "artifacts": []}

        def lane(index, status="verified"):
            return {"lane_index": index, "rollout_identity": {"status": status}}

        self.assertFalse(instance.base_ok(active_with([lane(0)])))
        self.assertTrue(instance.base_ok(active_with([lane(0), lane(1)])))
        self.assertTrue(instance.base_ok(active_with([lane(0), lane(1), lane(2)])))
        self.assertFalse(instance.base_ok(active_with([lane(0), lane(1), lane(2), lane(3)])))
        self.assertFalse(instance.base_ok(active_with([lane(0), lane(1), lane(2, "unverified")])))
        instance.contract["max_parallel_executors"] = 2
        self.assertFalse(instance.base_ok(active_with([lane(0), lane(1), lane(2)])))


if __name__ == "__main__":
    unittest.main()
