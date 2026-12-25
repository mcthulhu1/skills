"""Regression tests for Part A lane/Phase-0 findings A2, A7, A8, A14 and A15 (exact fake role output)."""
import copy
import json
import os
import pathlib
import subprocess
import sys
import unittest

from test_supervised_delivery import FAKE, delivery
from test_v011_slice3b import lane_prompt_texts
from v011_common import WsV011Case, matrix_row

BLOCKS = ("B1", "B2", "B3")


def make_examples(row_id, tag, count):
    return [{"inputs": {"tag": f"{tag}-{i}"}, "expected": f"{tag}-expected-{i}",
             "reasoning": f"spec rule applied to {tag}-{i}", "spec_block": "B1", "matrix_row": row_id}
            for i in range(count)]


def exact_lane(lane_id, repo_rel, check_id, row_id, disposition="change", n_examples=3,
               dispositions=None, examples=None, gaps=None):
    if disposition == "change":
        repo_row = {"repo": repo_rel, "disposition": "change", "reason": f"change {repo_rel}",
                    "evidence": [{"path": "src/base.txt", "line": 1, "symbol": "base line 1"}],
                    "allowed_writes": ["src/**"], "expected_branch": "feature/example-task",
                    "base_branch": "main", "checks": [check_id], "depends_on": []}
        mrow = matrix_row(row_id, repo_rel, spec_ref="B1")
        matrix = [mrow]
        if dispositions is None:
            dispositions = [{"block_id": b, "disposition": "matrix", "row_ids": [row_id]} for b in BLOCKS]
    else:
        repo_row = {"repo": repo_rel, "disposition": "not_required", "reason": f"{repo_rel} unchanged",
                    "evidence": [{"path": "src/base.txt", "line": 1, "symbol": "base line 1"}]}
        matrix = []
        if dispositions is None:
            dispositions = [{"block_id": b, "disposition": "not_applicable",
                             "reason": f"{lane_id} share does not own rule {b}"} for b in BLOCKS]
    if examples is None:
        examples = make_examples(row_id, row_id, n_examples)
    return {"summary": f"exact {lane_id} summary", "repos": [repo_row], "spec_gaps": list(gaps or []),
            "contract_matrix": matrix, "spec_block_dispositions": copy.deepcopy(dispositions),
            "examples": copy.deepcopy(examples), "cross_lane_notes": []}


class LaneExamplesAndDispositionsTests(WsV011Case):
    def setUp(self):
        super().setUp()
        self.f.contract["workspace_config"]["discovery_lane_split"] = [["svc-a"], ["svc-b"]]
        self.f.write_contract()

    def test_a2_excess_examples_selected_round_robin_without_model_calls_and_unselected_recorded(self):
        f = self.f
        ex0 = make_examples("R0", "prio0", 4)
        ex1 = make_examples("R1", "prio1", 4)
        lane0 = exact_lane("lane-0", "svc-a", "check-a", "R0", examples=ex0)
        lane1 = exact_lane("lane-1", "svc-b", "check-b", "R1", examples=ex1)
        run = f.run(FAKE_DISCOVERY_BY_LANE_JSON=json.dumps({"lane-0": [lane0], "lane-1": [lane1]}))
        self.assertEqual(run.returncode, 5, run.stdout + run.stderr)
        st = f.saved()
        self.assertEqual(st["pending_owner_action"]["kind"], "scope_approval", st["pending_owner_action"])
        self.assertEqual(len(f.calls("discovery")), 2, "excess examples must not trigger lane model calls")
        tags = [ex["inputs"]["tag"] for ex in st["phase0_examples"]]
        self.assertEqual(tags, ["prio0-0", "prio1-0", "prio0-1", "prio1-1", "prio0-2", "prio1-2", "prio0-3"])
        self.assertEqual([ex["id"] for ex in st["phase0_examples"]], [f"EX-{i}" for i in range(1, 8)])
        unselected = st.get("unselected_examples") or []
        self.assertEqual([u["inputs"]["tag"] for u in unselected], ["prio1-3"],
                         "unselected examples are recorded on state")
        prompts = lane_prompt_texts(f, "lane-0")
        self.assertIn("ordered by importance", prompts[0])

    def test_a2_discovery_blocked_resume_resets_merge_counter_and_makes_real_new_attempt(self):
        f = self.f
        f.contract["workspace_config"]["max_discovery_protocol_retries"] = 1
        f.write_contract()
        bad0 = exact_lane("lane-0", "svc-a", "check-a", "R0", n_examples=0, examples=[])
        bad0["contract_matrix"] = []
        bad0["spec_block_dispositions"] = [{"block_id": b, "disposition": "not_applicable",
                                            "reason": "no row yet"} for b in BLOCKS]
        good0 = exact_lane("lane-0", "svc-a", "check-a", "R0", n_examples=3)
        lane1 = exact_lane("lane-1", "svc-b", "check-b", "R1", n_examples=3)
        run1 = f.run(FAKE_DISCOVERY_BY_LANE_JSON=json.dumps(
            {"lane-0": [bad0, bad0, good0], "lane-1": [lane1]}))
        self.assertEqual(run1.returncode, 5, run1.stdout + run1.stderr)
        st1 = f.saved()
        self.assertEqual(st1["pending_owner_action"]["kind"], "discovery_blocked", st1["pending_owner_action"])
        self.assertTrue(st1.get("analyst_merge_protocol_failures"))
        lane0_calls_before = len(lane_prompt_texts(f, "lane-0"))
        self.assertEqual(lane0_calls_before, 2)

        run2 = f.run()
        self.assertEqual(run2.returncode, 5, run2.stdout + run2.stderr)
        st2 = f.saved()
        self.assertEqual(st2["pending_owner_action"]["kind"], "scope_approval",
                         f"expected fresh merge attempt to reach scope_approval: {st2['pending_owner_action']}")
        self.assertEqual(st2.get("analyst_merge_protocol_failures"), {})
        self.assertEqual(len(lane_prompt_texts(f, "lane-0")), 3,
                         "resumed discovery_blocked must really call lane again, not reuse skipped cache")

    def test_a2_too_few_examples_feedback_only_to_lanes_owning_change_rows(self):
        f = self.f
        lane0_first = exact_lane("lane-0", "svc-a", "check-a", "R0", examples=make_examples("R0", "one", 1))
        lane0_second = exact_lane("lane-0", "svc-a", "check-a", "R0", examples=make_examples("R0", "fix", 3))
        lane1 = exact_lane("lane-1", "svc-b", "check-b", "R1", disposition="not_required", n_examples=0,
                           examples=[])
        run = f.run(FAKE_DISCOVERY_BY_LANE_JSON=json.dumps(
            {"lane-0": [lane0_first, lane0_second], "lane-1": [lane1]}))
        self.assertEqual(run.returncode, 5, run.stdout + run.stderr)
        self.assertEqual(f.saved()["pending_owner_action"]["kind"], "scope_approval")
        self.assertEqual(len(lane_prompt_texts(f, "lane-0")), 2)
        self.assertEqual(len(lane_prompt_texts(f, "lane-1")), 1,
                         "lane without change rows must not be re-run for too few examples")

    def test_a7_lane_missing_dispositions_returned_to_that_lane_only(self):
        f = self.f
        lane0 = exact_lane("lane-0", "svc-a", "check-a", "R0")
        lane1_bad = exact_lane("lane-1", "svc-b", "check-b", "R1", dispositions=[])
        lane1_good = exact_lane("lane-1", "svc-b", "check-b", "R1")
        run = f.run(FAKE_DISCOVERY_BY_LANE_JSON=json.dumps(
            {"lane-0": [lane0], "lane-1": [lane1_bad, lane1_good]}))
        self.assertEqual(run.returncode, 5, run.stdout + run.stderr)
        self.assertEqual(f.saved()["pending_owner_action"]["kind"], "scope_approval")
        self.assertEqual(len(lane_prompt_texts(f, "lane-0")), 1,
                         "lane-0 already covered every block and must not be re-run")
        lane1_prompts = lane_prompt_texts(f, "lane-1")
        self.assertEqual(len(lane1_prompts), 2)
        self.assertIn("spec block B2 has no disposition", lane1_prompts[1])
        self.assertIn("spec block B3 has no disposition", lane1_prompts[1])
        self.assertNotIn("from at least one lane", lane1_prompts[0])


class LaneQuestionsAndRetryTests(WsV011Case):
    def setUp(self):
        super().setUp()
        self.f.contract["workspace_config"]["discovery_lane_split"] = [["svc-a"], ["svc-b"]]
        self.f.write_contract()

    def _validate(self, candidate, internal_ids=None):
        st_blocks = [{"id": "B1", "source": "spec.md", "lines": [1, 1], "text": "# Title"},
                     {"id": "B2", "source": "spec.md", "lines": [2, 3],
                      "text": "## Rounding\nUse HALF_UP for fractional amounts."}]
        return delivery.validate_analyst_lane_output(
            candidate, "lane-0", ["svc-a"], str(self.f.workspace), self._inventory(), 
            self.f.contract["workspace_config"], {"check-a", "check-b"}, st_blocks,
            internal_ids=internal_ids)

    def _inventory(self):
        run = self.f.run(FAKE_DISCOVERY_BY_LANE_JSON=json.dumps({
            "lane-0": [exact_lane("lane-0", "svc-a", "check-a", "R0")],
            "lane-1": [exact_lane("lane-1", "svc-b", "check-b", "R1")]}))
        self.assertEqual(run.returncode, 5, run.stdout + run.stderr)
        return self.f.saved()["inventory"]

    def test_a8_question_spec_ref_must_be_block_id_and_quotes_exact_block(self):
        inv = self._inventory()
        st_blocks = [{"id": "B1", "source": "spec.md", "lines": [1, 1], "text": "# Title"},
                     {"id": "B2", "source": "spec.md", "lines": [2, 3],
                      "text": "## Rounding\nUse HALF_UP for fractional amounts."},
                     {"id": "B3", "source": "spec.md", "lines": [4, 4], "text": "Other rule."}]
        bad = exact_lane("lane-0", "svc-a", "check-a", "R0", gaps=[
            {"id": "gq-1", "question": "Rounding mode for fractional amounts?", "spec_ref": "section Rounding",
             "options": ["UP", "DOWN"], "why_it_matters": "Rounding changes stored amounts"}])
        with self.assertRaises(delivery.ContractError) as ctx:
            delivery.validate_analyst_lane_output(
                bad, "lane-0", ["svc-a"], str(self.f.workspace), inv,
                self.f.contract["workspace_config"], {"check-a", "check-b"}, st_blocks)
        self.assertIn("spec_ref", str(ctx.exception))

        no_ref = copy.deepcopy(bad)
        no_ref["spec_gaps"][0].pop("spec_ref")
        with self.assertRaises(delivery.ContractError):
            delivery.validate_analyst_lane_output(
                no_ref, "lane-0", ["svc-a"], str(self.f.workspace), inv,
                self.f.contract["workspace_config"], {"check-a", "check-b"}, st_blocks)

        good = copy.deepcopy(bad)
        good["spec_gaps"][0]["spec_ref"] = "B2"
        norm = delivery.validate_analyst_lane_output(
            good, "lane-0", ["svc-a"], str(self.f.workspace), inv,
            self.f.contract["workspace_config"], {"check-a", "check-b"}, st_blocks)
        md, mapping = delivery.analyst_questions_markdown(
            [dict(norm["spec_gaps"][0], affects_rows=[])], st_blocks)
        self.assertIn("Use HALF_UP for fractional amounts.", md)
        self.assertNotIn("> # Title", md, "must quote the referenced block B2, never first block B1")

        old_md, _ = delivery.analyst_questions_markdown(
            [{"id": "old-q", "question": "## Title rounding question with exact snippet?",
              "spec_ref": "section Rounding"}], st_blocks)
        self.assertIn("not specified", old_md.lower())
        self.assertNotIn("> # Title", old_md)

    def test_a8_question_text_options_and_reasons_reject_internal_ids(self):
        inv = self._inventory()
        st_blocks = [{"id": "B1", "source": "spec.md", "lines": [1, 1], "text": "# Title"},
                     {"id": "B2", "source": "spec.md", "lines": [2, 2], "text": "Rule two."},
                     {"id": "B3", "source": "spec.md", "lines": [3, 3], "text": "Rule three."}]
        run_id = "20261225T010101-abcdef123456"
        base_gap = {"id": "gap-secret-id-77", "question": "Which rounding applies?", "spec_ref": "B1",
                    "options": ["A", "B"], "why_it_matters": "Affects total"}
        for field, value in (("question", f"Should {run_id} rounding apply?"),
                             ("question", "Is lane-0 allowed to decide rounding?"),
                             ("options", ["Option lane-0 decides", "Other"]),
                             ("why_it_matters", "Reason mentions gap-secret-id-77 internally")):
            cand = exact_lane("lane-0", "svc-a", "check-a", "R0")
            cand["spec_gaps"] = [copy.deepcopy(base_gap)]
            cand["spec_gaps"][0][field] = value
            with self.subTest(field=field, value=value):
                with self.assertRaises(delivery.ContractError):
                    delivery.validate_analyst_lane_output(
                        cand, "lane-0", ["svc-a"], str(self.f.workspace), inv,
                        self.f.contract["workspace_config"], {"check-a", "check-b"}, st_blocks,
                        internal_ids=[run_id, "lane-0", "lane-1"])
        ok = exact_lane("lane-0", "svc-a", "check-a", "R0", gaps=[base_gap])
        norm = delivery.validate_analyst_lane_output(
            ok, "lane-0", ["svc-a"], str(self.f.workspace), inv,
            self.f.contract["workspace_config"], {"check-a", "check-b"}, st_blocks,
            internal_ids=[run_id, "lane-0", "lane-1"])
        self.assertEqual(norm["spec_gaps"][0]["spec_ref"], "B1")

    def _use_kimi_discovery(self):
        f = self.f
        f.contract["discovery"] = {
            "command": [sys.executable, str(FAKE), "discovery"], "cli": "kimi",
            "model": "synthetic-disc-model", "provider": "moonshot", "effort": "high",
            "home": str(f.directory / "disc-kimi-home"), "estimated_tokens": 10,
            "external_call": True, "timeout_seconds": 30,
        }
        f.write_contract()

    def test_a14_invalid_lane_resumes_verified_session_and_returns_all_errors_at_once(self):
        f = self.f
        self._use_kimi_discovery()
        lane0_bad = exact_lane("lane-0", "svc-a", "check-a", "R0")
        lane0_bad["bogus_top"] = True
        lane0_bad["contract_matrix"] = [m for m in lane0_bad["contract_matrix"]]
        lane0_bad["contract_matrix"][0].pop("blocks")
        lane0_bad["examples"] = [{"inputs": {"x": 1}, "expected": "y",
                                 "spec_block": "B1", "matrix_row": "R0"}]
        lane0_good = exact_lane("lane-0", "svc-a", "check-a", "R0")
        lane1 = exact_lane("lane-1", "svc-b", "check-b", "R1")
        run = f.run(FAKE_DISCOVERY_BY_LANE_JSON=json.dumps(
            {"lane-0": [lane0_bad, lane0_good], "lane-1": [lane1]}))
        self.assertEqual(run.returncode, 5, run.stdout + run.stderr)
        self.assertEqual(f.saved()["pending_owner_action"]["kind"], "scope_approval")
        lane0_dirs = sorted(p for p in f.state.glob("discovery/turn-*-lane-0") if (p / "process.json").is_file())
        self.assertEqual(len(lane0_dirs), 2)
        argv1 = json.loads((lane0_dirs[0] / "process.json").read_text())["argv"]
        argv2 = json.loads((lane0_dirs[1] / "process.json").read_text())["argv"]
        self.assertNotIn("-S", argv1)
        self.assertIn("-S", argv2, "lane protocol retry must resume verified kimi session via -S")
        p2 = (lane0_dirs[1] / "prompt.txt").read_text(encoding="utf-8")
        for needle in ("unsupported keys", "no source", "reasoning"):
            self.assertIn(needle, p2, f"all validation errors must reach lane retry feedback; missing {needle}")
        self.assertEqual(argv2[argv2.index("-S") + 1], f.saved()["analyst_sessions"]["lane-0"])

    def test_a14_unresumable_session_starts_fresh_and_includes_previous_output(self):
        f = self.f
        self._use_kimi_discovery()
        wrapper = f.directory / "disc-wrapper.py"
        wrapper.write_text(
            "import os, sys\n"
            f"fake = {str(FAKE)!r}\n"
            "args = sys.argv[1:]\n"
            "if '-S' in args:\n"
            "    sys.stderr.write('session cannot be resumed\\n')\n"
            "    sys.exit(1)\n"
            f"os.execv(sys.executable, [sys.executable, fake] + args)\n",
            encoding="utf-8")
        f.contract["discovery"]["command"] = [sys.executable, str(wrapper), "discovery"]
        # Wrapper receives role argv after 'discovery' token when exec'ing fake.
        wrapper.write_text(
            "import os, sys\n"
            f"fake = {str(FAKE)!r}\n"
            "args = sys.argv[1:]\n"
            "if '-S' in args:\n"
            "    sys.stderr.write('session cannot be resumed\\n')\n"
            "    sys.exit(1)\n"
            "if args and args[0] == 'discovery':\n"
            "    args = args[1:]\n"
            f"os.execv(sys.executable, [sys.executable, fake, 'discovery'] + args)\n",
            encoding="utf-8")
        f.write_contract()
        sentinel = "PREV_SESSION_OUTPUT_SENTINEL_991"
        lane0_bad = exact_lane("lane-0", "svc-a", "check-a", "R0")
        lane0_bad["summary"] = sentinel
        lane0_bad["contract_matrix"][0].pop("blocks")
        lane0_good = exact_lane("lane-0", "svc-a", "check-a", "R0")
        lane1 = exact_lane("lane-1", "svc-b", "check-b", "R1")
        run = f.run(FAKE_DISCOVERY_BY_LANE_JSON=json.dumps(
            {"lane-0": [lane0_bad, lane0_good], "lane-1": [lane1]}))
        self.assertEqual(run.returncode, 5, run.stdout + run.stderr)
        self.assertEqual(f.saved()["pending_owner_action"]["kind"], "scope_approval")
        lane0_dirs = sorted(p for p in f.state.glob("discovery/turn-*-lane-0") if (p / "process.json").is_file())
        self.assertEqual(len(lane0_dirs), 3)
        argv3 = json.loads((lane0_dirs[2] / "process.json").read_text())["argv"]
        self.assertNotIn("-S", argv3, "unresumable session must not be passed to -S again")
        p3 = (lane0_dirs[2] / "prompt.txt").read_text(encoding="utf-8")
        self.assertIn(sentinel, p3, "previous lane output must be included when session cannot be resumed")


class LaneIntentReconciliationTests(WsV011Case):
    def setUp(self):
        super().setUp()
        self.f.contract["workspace_config"]["discovery_lane_split"] = [["svc-a"], ["svc-b"]]
        self.f.write_contract()

    def test_a15_crashed_started_lane_intent_usage_unknown_reservation_kept_retry_allowed(self):
        f = self.f
        lane0 = exact_lane("lane-0", "svc-a", "check-a", "R0")
        lane1 = exact_lane("lane-1", "svc-b", "check-b", "R1")
        env = {"FAKE_DISCOVERY_BY_LANE_JSON": json.dumps({"lane-0": [lane0], "lane-1": [lane1]})}
        run1 = f.run(**env)
        self.assertEqual(run1.returncode, 5, run1.stdout + run1.stderr)

        st = f.saved()
        idir_rel = os.path.join("discovery", "crashed-lane-wave")
        idir = f.state / idir_rel
        idir.mkdir(parents=True)
        (idir / "started").write_text("started\n", encoding="utf-8")
        fake_intent = {
            "intent_id": st["next_intent_id"], "kind": "discovery", "name": "", "directory": idir_rel,
            "argv": [sys.executable, str(FAKE), "discovery"], "binding": {"lane": "lane-1", "wave": 99},
            "action": "discovery:fake", "external": True, "paid": True, "status": "started",
            "created_at": "2026-12-25T00:00:00+00:00",
            "estimated": {"estimated_tokens": 77, "estimated_cost_usd": None},
            "reserved": {"estimated_tokens": 77, "estimated_cost_usd": None},
            "actual": {"availability": "pending", "input_tokens": None, "output_tokens": None,
                       "total_tokens": None, "cost_usd": None},
        }
        st["intents"].append(fake_intent)
        st["next_intent_id"] += 1
        st.update({"phase": "discover", "phase0_step": "analysts", "status": "ready",
                   "pending_owner_action": None})
        (f.state / "state.json").write_text(json.dumps(st), encoding="utf-8")

        run2 = f.run(**env)
        self.assertEqual(run2.returncode, 5, run2.stdout + run2.stderr)
        st2 = f.saved()
        self.assertEqual(st2["pending_owner_action"]["kind"], "scope_approval", st2["pending_owner_action"])
        rec = next(i for i in st2["intents"] if i["intent_id"] == fake_intent["intent_id"])
        self.assertEqual(rec["status"], "reconciled")
        self.assertEqual(rec["reconciliation"]["decision"], "allow_retry")
        self.assertNotEqual(rec["reconciliation"].get("observed_outcome"), "not_started",
                            "call with a started marker must not be recorded as never started")
        self.assertEqual(rec["actual"].get("availability"), "unknown")
        self.assertEqual(rec["reserved"].get("estimated_tokens"), 77,
                         "reservation must stay in budget when usage is unknown")
        probe = object.__new__(delivery.Delivery)
        probe.state = {"intents": [rec]}
        total, unknown = delivery.Delivery.usage_total(probe, "total_tokens")
        self.assertEqual(total, 77)
        self.assertFalse(unknown, "kept reservation counts toward budget without blocking read-only retry")


if __name__ == "__main__":
    unittest.main()
