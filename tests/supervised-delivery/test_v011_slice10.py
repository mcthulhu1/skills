"""Slice 10 tests: reviewer count floor, profile floor, repair rounds, carried passes and same-model stats."""
import copy
import json
import os
import pathlib
import subprocess
import sys
import unittest
import unittest.mock

from test_supervised_delivery import delivery, Fixture, FAKE


def make_reviewer(rid, model, command=None, cli="codex", home=None):
    cmd = command or [sys.executable, str(FAKE), "reviewer"]
    spec = {"id": rid, "cli": cli, "command": cmd, "model": model, "provider": "openai",
            "effort": "medium", "home": home or f"/tmp/{rid}-home", "estimated_tokens": 10,
            "requirements": "Verify Contract Matrix and spec rows.", "required": True,
            "external_call": True, "max_calls": 20, "timeout_seconds": 30, "review_mode": "interactive"}
    return spec


class ReviewerFloorTests(unittest.TestCase):
    def test_public_count_floor_by_size_and_extra_allowed(self):
        r = [make_reviewer(f"r{i}", f"synthetic-m{i}") for i in range(5)]
        self.assertEqual(delivery.required_reviewer_gaps(r[:1], "S"), [])
        self.assertTrue(delivery.required_reviewer_gaps([], "S"))
        self.assertEqual(delivery.required_reviewer_gaps(r[:2], "M"), [])
        self.assertTrue(delivery.required_reviewer_gaps(r[:1], "M"))
        self.assertEqual(delivery.required_reviewer_gaps(r[:3], "L"), [])
        self.assertTrue(delivery.required_reviewer_gaps(r[:2], "L"))
        self.assertEqual(delivery.required_reviewer_gaps(r, "S"), [])
        self.assertEqual(delivery.required_reviewer_gaps(r, "L"), [])

    def test_profile_matcher_floor_requires_third_matcher_on_l_and_exact_roles(self):
        prof = {
            "version": 1,
            "roles": {
                "executor": {"model": "synthetic-exec-model", "cli": "codex"},
                "chief": {"model": "synthetic-chief-model"},
            },
            "reviewers_by_size": {
                "S": [{"model": "synthetic-rev-a"}],
                "M": [{"model": "synthetic-rev-a"}, {"model": "synthetic-rev-b"}],
                "L": [{"model": "synthetic-rev-a"}, {"model": "synthetic-rev-b"},
                      {"model": "synthetic-rev-c", "cli": "codex"}],
            },
        }
        f = Fixture()
        self.addCleanup(f.close)
        reviewers = [
            dict(make_reviewer("r-a", "synthetic-rev-a"), cli="kimi", command=["kimi"], effort="max"),
            dict(make_reviewer("r-b", "synthetic-rev-b"), cli="pi", command=["pi"], effort="max"),
        ]
        gaps_l = delivery.required_reviewer_gaps(reviewers, "L", profile=prof)
        self.assertTrue(gaps_l, "L without third matcher must be refused by profile floor")
        third_rev = make_reviewer("r-c", "synthetic-rev-c")
        reviewers_with_muse = reviewers + [third_rev]
        self.assertEqual(delivery.required_reviewer_gaps(reviewers_with_muse, "L", profile=prof), [])
        self.assertEqual(delivery.required_reviewer_gaps(reviewers, "M", profile=prof), [])
        self.assertTrue(delivery.required_reviewer_gaps([reviewers[0]], "M", profile=prof))

        with tempfile_profile(prof) as ppath, \
                unittest.mock.patch.dict(os.environ, {"SUPERVISED_DELIVERY_PROFILE": ppath,
                                                      "SUPERVISED_DELIVERY_OFFLINE_FAKE": "1"}):
            f.add_fake_architect()
            c = copy.deepcopy(f.contract)
            c["task_size"] = "L"
            c["executor"]["model"] = "synthetic-exec-model"
            c["controller"]["model"] = "synthetic-chief-model"
            c["reviewers"] = reviewers
            c["authorized_external_actions"] = [
                delivery.role_action("controller", "", c["controller"]),
                delivery.role_action("executor", "", c["executor"]),
                delivery.role_action("architect", "", c["architect"])] + [
                delivery.role_action("reviewer", r["id"], r) for r in reviewers]
            with self.assertRaises(delivery.ContractError):
                delivery.validate_contract(c, enforce_reviewer_floor=True)
            c2 = copy.deepcopy(c)
            c2["reviewers"] = reviewers_with_muse
            c2["authorized_external_actions"] = [
                delivery.role_action("controller", "", c2["controller"]),
                delivery.role_action("executor", "", c2["executor"]),
                delivery.role_action("architect", "", c2["architect"])] + [
                delivery.role_action("reviewer", r["id"], r) for r in reviewers_with_muse]
            validated = delivery.validate_contract(c2, enforce_reviewer_floor=True)
            self.assertEqual(len(validated["reviewers"]), 3)
            c2["executor"]["model"] = "wrong-exec-model"
            c2["authorized_external_actions"][1] = delivery.role_action("executor", "", c2["executor"])
            with self.assertRaises(delivery.ContractError) as ctx:
                delivery.validate_contract(c2, enforce_reviewer_floor=True)
            self.assertIn("profile", str(ctx.exception))

    def test_same_model_warning_in_validate(self):
        f = Fixture()
        self.addCleanup(f.close)
        c = copy.deepcopy(f.contract)
        c["reviewers"][0]["model"] = c["executor"]["model"]
        c["reviewers"][0]["provider"] = c["executor"]["provider"]
        c["authorized_external_actions"] = [
            delivery.role_action("controller", "", c["controller"]),
            delivery.role_action("executor", "", c["executor"]),
            delivery.role_action("reviewer", c["reviewers"][0]["id"], c["reviewers"][0])]
        c["task_size"] = "S"
        with unittest.mock.patch.dict(os.environ, {"SUPERVISED_DELIVERY_OFFLINE_FAKE": "1"}):
            os.environ.pop("SUPERVISED_DELIVERY_PROFILE", None)
            validated = delivery.validate_contract(c, enforce_reviewer_floor=True)
        warnings = delivery.sd_operator_profile.reviewer_model_warnings(validated["reviewers"], validated["executor"])
        self.assertTrue(warnings)


import contextlib
import tempfile


@contextlib.contextmanager
def tempfile_profile(doc):
    with tempfile.TemporaryDirectory(prefix="sd-prof-") as tmp:
        p = pathlib.Path(tmp) / "profile.json"
        p.write_text(json.dumps(doc), encoding="utf-8")
        yield str(p)


def model_call_counts(calls):
    counts = {}
    for call in calls:
        argv = call.get("argv") or []
        model = argv[argv.index("--model") + 1] if "--model" in argv else "unknown"
        counts[model] = counts.get(model, 0) + 1
    return counts


class RepairRoundCarryTests(unittest.TestCase):
    def make_fixture(self):
        f = Fixture()
        self.addCleanup(f.close)
        exec_model = f.contract["executor"]["model"]
        reviewers = [
            make_reviewer("r1", "synthetic-model-a", home=str(f.directory / "r1-home")),
            make_reviewer("r2", exec_model, home=str(f.directory / "r2-home")),
            make_reviewer("r3", "synthetic-model-c", home=str(f.directory / "r3-home")),
        ]
        f.contract["reviewers"] = reviewers
        f.contract["task_size"] = "S"
        f.contract["allowed_writes"] = list(set(f.contract["allowed_writes"]) | {"extra.txt"})
        f.contract["budgets"].update({"reviewer_calls": 50, "executor_turns": 20,
                                      "max_attempts_per_checkpoint": 6})
        f.contract["authorized_external_actions"] = [
            delivery.role_action("controller", "", f.contract["controller"]),
            delivery.role_action("executor", "", f.contract["executor"]),
        ] + [delivery.role_action("reviewer", r["id"], r) for r in reviewers]
        f.write_contract()
        return f, exec_model

    def run_rounds(self, f, seq):
        return f.run(FAKE_START_CORRECT="1", FAKE_EXECUTOR_COUNTER_FILE="extra.txt",
                     FAKE_REVIEWER_SEQUENCE_JSON=json.dumps(seq))

    def test_one_rejection_runs_rejector_and_one_non_exec_passer_and_carries_other(self):
        f, exec_model = self.make_fixture()
        seq = {"r1": ["reject", "pass", "pass"], "r2": ["pass", "pass"], "r3": ["pass", "pass"]}
        res = self.run_rounds(f, seq)
        self.assertEqual(res.returncode, 0, res.stdout + res.stderr)
        counts = model_call_counts(f.calls("reviewer"))
        self.assertEqual(counts["synthetic-model-a"], 2)
        self.assertEqual(counts["synthetic-model-c"], 2,
                         "non-executor-model passer r3 is chosen to run; same-model r2 pass is carried")
        self.assertEqual(counts[exec_model], 1, "executor-model passer r2 is carried on repair round")

        st = f.saved()
        accepted = [a for a in st["checkpoints"][0]["attempts"] if a["decision"] == "accepted"][-1]
        ev = json.loads((f.state / accepted["evidence"]).read_text(encoding="utf-8"))
        carried = [r for r in ev["reviews"] if r.get("carried")]
        self.assertEqual([r["id"] for r in carried], ["r2"])
        self.assertEqual(carried[0]["verdict"]["evidence_sha256"], carried[0]["carried_from_evidence_sha256"])
        fresh = [r for r in ev["reviews"] if not r.get("carried")]
        self.assertEqual(len(fresh), 2)
        self.assertTrue(all(r["verdict"]["evidence_sha256"] != carried[0]["verdict"]["evidence_sha256"]
                            for r in fresh))
        summary = json.loads((f.state / "session-summary.json").read_text(encoding="utf-8"))
        self.assertTrue(summary["reviewers"]["r2"]["same_model_as_executor"])
        self.assertEqual(summary["reviewers"]["r2"]["cross_model_pass_count"], 0)
        self.assertFalse(summary["reviewers"]["r1"]["same_model_as_executor"])
        self.assertGreaterEqual(summary["reviewers"]["r1"]["cross_model_pass_count"], 1)
        self.assertIn("Carried passes", (f.state / "report.md").read_text(encoding="utf-8"))

    def test_two_rejections_run_rejectors_plus_one_passer(self):
        f, exec_model = self.make_fixture()
        # Two reviewers reject (r1 and r3); r2 passes on round 1 but r2 shares executor model so on round 2 all rejectors + chosen passer run.
        seq = {"r1": ["reject", "pass"], "r2": ["pass", "pass"], "r3": ["reject", "pass"]}
        res = self.run_rounds(f, seq)
        self.assertEqual(res.returncode, 0, res.stdout + res.stderr)
        counts = model_call_counts(f.calls("reviewer"))
        self.assertEqual(counts["synthetic-model-a"], 2)
        self.assertEqual(counts["synthetic-model-c"], 2)
        self.assertEqual(counts[exec_model], 2, "single passer r2 selected to run alongside 2 rejectors")
        st = f.saved()
        accepted = [a for a in st["checkpoints"][0]["attempts"] if a["decision"] == "accepted"][-1]
        ev = json.loads((f.state / accepted["evidence"]).read_text(encoding="utf-8"))
        self.assertFalse(any(r.get("carried") for r in ev["reviews"]))

    def test_two_rejections_with_three_passers_unavailable_carries_remaining_passer(self):
        f, exec_model = self.make_fixture()
        # 4 reviewers: r1 rejects, r2(exec-model) passes, r3 passes, r4 passes -> r1 + one passer run, other two carried
        r4 = make_reviewer("r4", "synthetic-model-d", home=str(f.directory / "r4-home"))
        f.contract["reviewers"].append(r4)
        f.contract["authorized_external_actions"].append(
            delivery.role_action("reviewer", r4["id"], r4))
        f.write_contract()
        seq = {"r1": ["reject", "pass"], "r2": ["pass"], "r3": ["pass"], "r4": ["pass"]}
        res = self.run_rounds(f, seq)
        self.assertEqual(res.returncode, 0, res.stdout + res.stderr)
        counts = model_call_counts(f.calls("reviewer"))
        self.assertEqual(counts["synthetic-model-a"], 2)
        self.assertEqual(counts["synthetic-model-c"] + counts["synthetic-model-d"], 3)
        accepted = [a for a in f.saved()["checkpoints"][0]["attempts"] if a["decision"] == "accepted"][-1]
        ev = json.loads((f.state / accepted["evidence"]).read_text(encoding="utf-8"))
        self.assertEqual(len([r for r in ev["reviews"] if r.get("carried")]), 2)

    def test_all_rejections_runs_all_reviewers_next_round(self):
        f, exec_model = self.make_fixture()
        seq = {"r1": ["reject", "pass"], "r2": ["reject", "pass"], "r3": ["reject", "pass"]}
        res = self.run_rounds(f, seq)
        self.assertEqual(res.returncode, 0, res.stdout + res.stderr)
        counts = model_call_counts(f.calls("reviewer"))
        self.assertEqual(counts["synthetic-model-a"], 2)
        self.assertEqual(counts["synthetic-model-c"], 2)
        self.assertEqual(counts[exec_model], 2)
        accepted = [a for a in f.saved()["checkpoints"][0]["attempts"] if a["decision"] == "accepted"][-1]
        ev = json.loads((f.state / accepted["evidence"]).read_text(encoding="utf-8"))
        self.assertFalse(any(r.get("carried") for r in ev["reviews"]))

    def test_passing_third_reviewer_is_carried_like_other_non_selected_passers(self):
        d = object.__new__(delivery.Delivery)
        reviewers = [
            make_reviewer("r1", "synthetic-model-a"),
            make_reviewer("r2", "synthetic-model-b"),
            make_reviewer("r3", "synthetic-exec-model"),
        ]
        d.contract = {"executor": {"model": "synthetic-exec-model"}, "reviewers": reviewers}
        d.state = {"policies": {"reviewers_by_size": True}}
        d.event = lambda *args, **kwargs: None
        d.save = lambda: None
        checkpoint = {"last_review_round": {
            "evidence_sha256": "ev-1", "tree_sha256": "tree-1",
            "verdicts": {"r1": "reject", "r2": "pass", "r3": "pass"},
            "pass_reviews": {
                "r2": {"id": "r2", "exit_code": 0, "verdict": {"verdict": "pass", "evidence_sha256": "ev-1"}},
                "r3": {"id": "r3", "exit_code": 0, "verdict": {"verdict": "pass", "evidence_sha256": "ev-1"}},
            },
        }}
        active = {"evidence_sha256": "ev-2", "reviews": []}
        d._select_reviewers_for_round(checkpoint, active)
        carried = {r["id"]: r for r in active["reviews"] if r.get("carried")}
        self.assertEqual(set(carried), {"r3"}, "extra passer is not re-run on top of rejector + chosen passer")
        self.assertEqual(carried["r3"]["carried_from_evidence_sha256"], "ev-1")
        self.assertTrue(d._reviewers_acceptance_ok(active) is False)

    def test_pi_same_model_stats_and_fresh_sessions_on_pi_adapter(self):
        f, _ = self.make_fixture()
        pi_rev = make_reviewer("r3", "pi-executor-shared-model",
                               command=[sys.executable, str(FAKE), "reviewer"], cli="pi",
                               home=str(f.directory / "r3-pi-home"))
        pi_rev["provider"] = "synthetic-pi-provider"
        pi_rev["effort"] = "high"
        f.contract["reviewers"][2] = pi_rev
        f.contract["executor"]["cli"] = "pi"
        f.contract["executor"]["command"] = [sys.executable, str(FAKE), "executor"]
        f.contract["executor"]["model"] = "pi-executor-shared-model"
        f.contract["executor"]["provider"] = "synthetic-pi-provider"
        f.contract["executor"]["home"] = str(f.directory / "exec-pi-home")
        f.contract["executor"]["effort"] = "high"
        f.contract["budgets"].update({"reviewer_calls": 50, "executor_turns": 20,
                                      "max_attempts_per_checkpoint": 6})
        for key in ("service_type", "service_vendor", "service_endpoint"):
            f.contract["executor"].pop(key, None)
        f.contract["authorized_external_actions"] = [
            delivery.role_action("controller", "", f.contract["controller"]),
            delivery.role_action("executor", "", f.contract["executor"]),
        ] + [delivery.role_action("reviewer", r["id"], r) for r in f.contract["reviewers"]]
        f.write_contract()
        seq = {"r1": ["pass"], "r2": ["pass"], "r3": ["reject", "pass"]}
        res = f.run(FAKE_START_CORRECT="1", FAKE_EXECUTOR_COUNTER_FILE="extra.txt",
                    FAKE_REVIEWER_SEQUENCE_JSON=json.dumps(seq))
        self.assertEqual(res.returncode, 0, res.stdout + res.stderr)
        st = f.saved()
        summary = json.loads((f.state / "session-summary.json").read_text(encoding="utf-8"))
        self.assertTrue(summary["reviewers"]["r3"]["same_model_as_executor"])
        self.assertEqual(summary["reviewers"]["r3"]["cross_model_pass_count"], 0)
        r3_threads = []
        for attempt in st["checkpoints"][0]["attempts"]:
            ev_path = attempt.get("evidence")
            if ev_path and (f.state / ev_path).exists():
                ev = json.loads((f.state / ev_path).read_text(encoding="utf-8"))
                r3_threads += [r["thread_id"] for r in ev.get("reviews", [])
                               if r.get("id") == "r3" and r.get("thread_id") and not r.get("carried")]
        self.assertEqual(len(r3_threads), 2, f"r3 must run fresh in both rounds: {r3_threads}")
        self.assertEqual(len(set(r3_threads)), 2, "pi reviewer sessions must be fresh per round")
        self.assertNotIn(st["executor_session_id"], r3_threads)


if __name__ == "__main__":
    unittest.main()
