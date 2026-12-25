"""Slice 3B tests: Phase 0 analyst lanes, architect, chief, brief, return-phase0 and baseline checks."""
import copy
import hashlib
import json
import os
import pathlib
import subprocess
import sys
import time
import unittest
import unittest.mock

from test_supervised_delivery import delivery
from test_v010_discovery_scope import WorkspaceFixture, run_git
from v011_common import WsV011Case, matrix_row


def lane_prompt_texts(f, lane_id):
    return [p.read_text(encoding="utf-8")
            for p in sorted(f.state.glob(f"discovery/turn-*-{lane_id}/prompt.txt"))]


def arch_turn_prompt(f, number):
    return (f.state / "architect" / f"turn-{number:04d}" / "prompt.txt").read_text(encoding="utf-8")


class Phase0PipelineTests(WsV011Case):
    def raw_approve(self, scope_doc, label="raw-scope"):
        sp = self.f.directory / f"{label}.json"
        sp.write_text(json.dumps(scope_doc), encoding="utf-8")
        proc = subprocess.run(
            [sys.executable, str(delivery.__file__), "approve-scope", "--state-dir", str(self.f.state),
             "--scope-file", str(sp), "--json"],
            capture_output=True, text=True, env=self.f.env(), timeout=30)
        return proc

    def approved_scope_payload(self):
        scope = json.loads((self.f.state / "suggested-scope.json").read_text(encoding="utf-8"))
        saved = self.f.saved()
        scope["confirmed_examples"] = [ex["id"] for ex in saved.get("phase0_examples") or []]
        scope["question_dispositions"] = [
            {"id": g.get("id") or g["question"], "disposition": "assumption",
             "answer": "Owner confirmed assumption", "reason": "confirmed"}
            for g in saved.get("spec_gaps") or []]
        return scope

    def test_two_lanes_overlap_in_time(self):
        f = self.f
        doc = self.discovery_doc([{"repo": "svc-a", "checks": ["check-a"]},
                                  {"repo": "svc-b", "checks": ["check-b"]}])
        run = f.run(FAKE_DISCOVERY_SEQUENCE_JSON=json.dumps([doc]), FAKE_DISCOVERY_SLEEP_SECONDS="0.6")
        self.assertEqual(run.returncode, 5, run.stdout + run.stderr)
        self.assertEqual(f.saved()["pending_owner_action"]["kind"], "scope_approval")
        intervals = {}
        for lid in ("lane-0", "lane-1"):
            pdirs = [p for p in f.state.glob(f"discovery/turn-*-{lid}") if (p / "process.json").exists()]
            self.assertEqual(len(pdirs), 1)
            rec = json.loads((pdirs[0] / "process.json").read_text())
            dur = rec["duration_seconds"]
            end_t = os.path.getmtime(pdirs[0] / "stdout.json")
            intervals[lid] = (end_t - dur, end_t, dur)
        s0, e0, d0 = intervals["lane-0"]
        s1, e1, d1 = intervals["lane-1"]
        overlap = min(e0, e1) - max(s0, s1)
        self.assertGreater(overlap, 0.15, f"lanes must overlap in time: {intervals}")

    def test_owner_summary_phase0_cost_and_default_path_5_calls_and_brief_questions_hygiene(self):
        f = self.f
        doc = self.discovery_doc([{"repo": "svc-a", "checks": ["check-a"]},
                                  {"repo": "svc-b", "checks": ["check-b"]}],
                                 gaps=[{"id": "gap-internal-xyz-99",
                                        "question": "Which rounding mode applies to fractional amounts?",
                                        "spec_ref": "B1", "options": ["HALF_UP", "HALF_EVEN"],
                                        "why_it_matters": "Rounding changes the final stored amount"}])
        vj = json.loads(f.validate().stdout)
        self.assertTrue(vj["valid"])
        self.assertIn("phase0_model_calls", vj["owner_summary"])
        self.run_phase1(doc)
        st = f.saved()
        self.assertEqual(st["pending_owner_action"]["kind"], "scope_approval")
        self.assertEqual(len(f.calls("discovery")), 2)
        self.assertEqual(len(f.calls("architect")), 2)
        self.assertEqual(len(f.calls("controller")), 1, "chief runs once and is the only controller call")
        self.assertEqual(len(f.calls("executor")), 0)
        with unittest.mock.patch.dict(os.environ, {"SUPERVISED_DELIVERY_OFFLINE_FAKE": "1"}):
            validated = delivery.validate_contract(f.contract)
        summary = delivery.workspace_owner_confirmation_summary(validated)
        self.assertEqual(summary["phase0_model_calls"]["max_without_corrections"], 5)
        self.assertLessEqual(summary["phase0_model_calls"]["expected_without_corrections"], 5)

        act = st["pending_owner_action"]
        brief = pathlib.Path(act["phase0_brief_path"]).read_text(encoding="utf-8")
        self.assertTrue(brief.startswith("# Phase 0 delivery brief"))
        self.assertLess(brief.index("What the owner must judge personally"), brief.index("Chief conclusion"),
                        "owner personal judgement block comes first in the brief")
        for needle in ("Repositories in and out of scope", "Worked examples", "Assumptions", "Publication order",
                       "Spec blocks not implemented by this delivery", "Architect findings", "Open questions"):
            self.assertIn(needle, brief)

        qtext = pathlib.Path(act["analyst_questions_path"]).read_text(encoding="utf-8")
        self.assertIn("Which rounding mode applies to fractional amounts?", qtext)
        self.assertIn("Spec passage:", qtext)
        self.assertIn("Why it matters:", qtext)
        self.assertIn("Options:", qtext)
        self.assertIn("HALF_UP", qtext)
        for forbidden in ("gap-internal-xyz-99", "lane-0", "lane-1", "analyst", "architect", "chief",
                          "controller", "discovery", "synthetic-"):
            self.assertNotIn(forbidden, qtext.lower(), f"forbidden marker {forbidden} leaked into questions file")
        qmap = st["analyst_questions_map"]
        self.assertEqual(len(qmap), 1)
        self.assertEqual(qmap[0]["gap_id"], "gap-internal-xyz-99")
        self.assertIn("matrix_rows", qmap[0])

    def test_first_architect_prompt_has_neither_map_nor_matrix_and_later_turns_review_kind(self):
        f = self.f
        self.run_phase1(self.discovery_doc([{"repo": "svc-a", "checks": ["check-a"]}], extra_not_required=["svc-b"]))
        p1 = arch_turn_prompt(f, 1)
        self.assertIn("ARCHITECT PHASE0 TURN: independent", p1)
        self.assertIn(self.f.contract["task"], p1)
        self.assertIn("Verbatim spec requirement line 1.", p1)
        self.assertNotIn("matrix", p1.lower())
        self.assertNotIn("MERGED IMPACT MAP", p1)
        self.assertNotIn("impact_map", p1)
        self.assertNotIn("CONTRACT MATRIX", p1)
        self.assertNotIn("WORKED EXAMPLES", p1)
        p2 = arch_turn_prompt(f, 2)
        self.assertIn("ARCHITECT PHASE0 TURN: review", p2)
        self.assertIn("MERGED IMPACT MAP JSON:", p2)
        self.assertIn("CONTRACT MATRIX JSON:", p2)

    def test_repo_missed_by_one_lane_found_by_architect_and_corrected_by_owning_lane_only(self):
        f = self.f
        f.contract["workspace_config"]["required_coverage_repos"] = ["svc-a"]
        f.write_contract()
        good_a = self.discovery_doc([{"repo": "svc-a", "checks": ["check-a"]}], extra_not_required=["svc-b"],
                                    gaps=[], matrix_rows=[matrix_row("M-a", "svc-a")])
        good_a["spec_block_dispositions"] = [{"block_id": b, "disposition": "matrix", "row_ids": ["M-a"]}
                                             for b in ("B1", "B2", "B3")]
        lane1_bad = {"summary": "lane 1 missed svc-b", "repos": [
            {"repo": "svc-b", "disposition": "not_required", "reason": "lane 1 guessed not needed",
             "evidence": [{"path": "src/base.txt", "line": 1, "symbol": "base line 1"}]}],
            "spec_gaps": [], "spec_item_coverage": [], "contract_matrix": [],
            "spec_block_dispositions": [{"block_id": b, "disposition": "not_applicable", "reason": "lane 1 skipped"}
                                        for b in ("B1", "B2", "B3")],
            "examples": [], "cross_lane_notes": []}
        lane1_good = self.discovery_doc([{"repo": "svc-b", "checks": ["check-b"]}], extra_not_required=None,
                                        gaps=[], matrix_rows=[matrix_row("M-b", "svc-b")])
        lane1_good["spec_block_dispositions"] = [{"block_id": b, "disposition": "matrix", "row_ids": ["M-b"]}
                                                 for b in ("B1", "B2", "B3")]
        by_lane = json.dumps({"lane-0": [good_a], "lane-1": [lane1_bad, lane1_good]})
        t1 = {"expected_change_repos": ["svc-a", "svc-b"], "consumers": ["svc-a"], "dependency_order": ["svc-a", "svc-b"],
              "key_rules": ["rule"]}
        t2_rej = {"decision": "reject", "notes": [], "findings": [
            {"id": "F-arch-missed", "severity": "P1", "repo": "svc-b", "spec_ref": "spec-b",
             "problem": "svc-b was wrongly classified not_required", "evidence": "spec requires svc-b write",
             "required_change": "Add svc-b change row and matrix row"}]}
        t2_app = {"decision": "approve", "findings": [], "notes": [], "repo_resolutions": []}
        run = f.run(FAKE_DISCOVERY_BY_LANE_JSON=by_lane,
                    FAKE_ARCHITECT_SEQUENCE_JSON=json.dumps([t1, t2_rej, t2_app]))
        self.assertEqual(run.returncode, 5, run.stdout + run.stderr)
        st = f.saved()
        self.assertEqual(st["pending_owner_action"]["kind"], "scope_approval", st.get("pending_owner_action"))
        self.assertEqual(len(lane_prompt_texts(f, "lane-0")), 1,
                         "lane-0 owning unaffected repo must not be called again (not paid twice)")
        self.assertEqual(len(lane_prompt_texts(f, "lane-1")), 2)
        self.assertIn("F-arch-missed", lane_prompt_texts(f, "lane-1")[1])
        self.assertEqual([h["decision"] for h in st["phase0_architect_history"]], ["reject", "approve"])
        self.assertEqual(st["phase0_correction_rounds"], 1)

    def test_chief_cannot_accept_after_architect_reject(self):
        f = self.f
        t1 = {"expected_change_repos": ["svc-a", "svc-b"], "consumers": [], "dependency_order": [],
              "key_rules": []}
        rej = {"decision": "reject", "notes": [], "findings": [
            {"id": "F-1", "severity": "P1", "repo": "svc-a", "spec_ref": "B1", "problem": "wrong repo rule",
             "evidence": "spec line", "required_change": "fix row"}]}
        app = {"decision": "approve", "findings": [], "notes": [], "repo_resolutions": []}
        chief_try_accept = {"decision": "accept", "digest": "$DIGEST", "reasons": "chief ready"}
        run = f.run(FAKE_ARCHITECT_SEQUENCE_JSON=json.dumps([t1, rej, app]),
                    FAKE_CHIEF_SEQUENCE_JSON=json.dumps([chief_try_accept]))
        self.assertEqual(run.returncode, 5, run.stdout + run.stderr)
        st = f.saved()
        self.assertEqual(st["pending_owner_action"]["kind"], "scope_approval")
        self.assertEqual([h["decision"] for h in st["phase0_architect_history"]], ["reject", "approve"])
        self.assertEqual(len(f.calls("controller")), 1,
                         "chief runs only once, after architect approve; never right after reject")
        self.assertEqual(len(st["phase0_chief_decisions"]), 1)
        self.assertEqual(st["phase0_chief_decisions"][0]["decision"], "accept")
        self.assertIn("ARCHITECT PHASE0 TURN: review", arch_turn_prompt(f, 3))

    def test_shared_correction_round_limit_architect_and_chief(self):
        f = self.f
        t1 = {"expected_change_repos": [], "consumers": [], "dependency_order": [], "key_rules": []}
        rej = {"decision": "reject", "notes": [], "findings": [
            {"id": "F-repeat", "severity": "P1", "repo": "svc-a", "spec_ref": "B1", "problem": "persistent defect",
             "evidence": "e", "required_change": "c"}]}
        run = f.run(FAKE_ARCHITECT_SEQUENCE_JSON=json.dumps([t1, rej]))
        self.assertEqual(run.returncode, 5, run.stdout + run.stderr)
        st = f.saved()
        self.assertEqual(st["pending_owner_action"]["kind"], "phase0_blocked")
        self.assertEqual(st["pending_owner_action"]["rounds"], 2)
        self.assertTrue(st["pending_owner_action"]["findings"])
        self.assertEqual(st["phase0_correction_rounds"], 2)
        self.assertEqual(len(f.calls("architect")), 4, "1 turn-1 + 3 turn-2 reviews (initial + 2 correction rounds)")
        self.assertEqual(len(f.calls("controller")), 0)

        f2 = WorkspaceFixture()
        self.addCleanup(f2.close)
        c_rej = {"decision": "reject", "correction": "unify lane disagreement", "reasons": "contradiction", "lanes": ["lane-0"]}
        run2 = f2.run(FAKE_CHIEF_SEQUENCE_JSON=json.dumps([c_rej]))
        self.assertEqual(run2.returncode, 5, run2.stdout + run2.stderr)
        st2 = f2.saved()
        self.assertEqual(st2["pending_owner_action"]["kind"], "phase0_blocked")
        self.assertEqual(st2["pending_owner_action"]["source"], "chief")
        self.assertEqual(st2["pending_owner_action"]["rounds"], 2)
        self.assertEqual(len(f2.calls("controller")), 3, "chief called initial + 2 correction rounds")

    def test_lane_failure_and_crash_with_one_lane_finished_not_paid_twice(self):
        f = self.f
        doc = self.discovery_doc([{"repo": "svc-a", "checks": ["check-a"]}], extra_not_required=["svc-b"])
        run = f.run(FAKE_DISCOVERY_SEQUENCE_JSON=json.dumps([doc]),
                    FAKE_DISCOVERY_FAIL_LANES_ONCE="lane-1",
                    FAKE_DISCOVERY_SLEEP_JSON=json.dumps({"lane-0": 0.4, "lane-1": 0.05}))
        self.assertEqual(run.returncode, 5, run.stdout + run.stderr)
        self.assertEqual(f.saved()["pending_owner_action"]["kind"], "scope_approval")
        self.assertEqual(len(lane_prompt_texts(f, "lane-0")), 1,
                         "lane-0 finished while lane-1 failed and was not re-run")

        f2 = WorkspaceFixture()
        self.addCleanup(f2.close)
        f2.write_contract()
        run1_env = dict(f2.env(), FAKE_DISCOVERY_SEQUENCE_JSON=json.dumps([doc]),
                        FAKE_DISCOVERY_SLEEP_JSON=json.dumps({"lane-0": 0.05, "lane-1": 2.5}))
        argv = [sys.executable, str(delivery.__file__), "run", str(f2.contract_path),
                "--state-dir", str(f2.state), "--confirm-contract-sha256",
                hashlib.sha256(f2.contract_path.read_bytes()).hexdigest()]
        proc = subprocess.Popen(argv, env=run1_env, stdout=subprocess.PIPE, stderr=subprocess.PIPE, text=True)
        deadline = time.monotonic() + 20
        saw_lane0_done = False
        while time.monotonic() < deadline:
            st_file = f2.state / "state.json"
            if st_file.exists():
                try:
                    snap = json.loads(st_file.read_text())
                    if (snap.get("analyst_lanes") or {}).get("lane-0", {}).get("status") == "completed":
                        saw_lane0_done = True
                        break
                except (ValueError, OSError):
                    pass
            time.sleep(0.05)
        self.assertTrue(saw_lane0_done, "lane-0 completed state must be persisted while lane-1 still running")
        lane0_prompts_before = len(lane_prompt_texts(f2, "lane-0"))
        proc.kill()
        proc.wait(timeout=10)
        time.sleep(2.8)

        resume = f2.run(FAKE_DISCOVERY_SEQUENCE_JSON=json.dumps([doc]))
        self.assertEqual(resume.returncode, 5, resume.stdout + resume.stderr)
        self.assertEqual(f2.saved()["pending_owner_action"]["kind"], "scope_approval")
        self.assertEqual(len(lane_prompt_texts(f2, "lane-0")), lane0_prompts_before,
                         "after crash resume lane-0 finished candidate reused without a paid call")

    def test_s_size_uses_one_lane_and_max_parallel_discovery_validated(self):
        f = self.f
        f.contract["task_size"] = "S"
        f.contract["workspace_config"]["max_parallel_discovery"] = 2
        f.write_contract()
        run = f.run()
        self.assertEqual(run.returncode, 5, run.stdout + run.stderr)
        self.assertEqual(list(f.saved()["analyst_lane_shares"].keys()), ["lane-0"])
        self.assertEqual(len(f.calls("discovery")), 1)
        self.assertEqual(len(f.saved()["phase0_examples"]), 3)
        with unittest.mock.patch.dict(os.environ, {"SUPERVISED_DELIVERY_OFFLINE_FAKE": "1"}):
            validated = delivery.validate_contract(f.contract)
        summary = delivery.workspace_owner_confirmation_summary(validated)
        self.assertEqual(summary["phase0_model_calls"]["expected_without_corrections"], 4)

        bad = copy.deepcopy(f.contract)
        bad["workspace_config"]["max_parallel_discovery"] = 3
        with unittest.mock.patch.dict(os.environ, {"SUPERVISED_DELIVERY_OFFLINE_FAKE": "1"}):
            with self.assertRaises(delivery.ContractError):
                delivery.validate_contract(bad, enforce_reviewer_floor=False)

    def test_no_executor_starts_after_chief_accept_without_owner_approval(self):
        f = self.f
        self.run_phase1(self.discovery_doc([{"repo": "svc-a", "checks": ["check-a"]}], extra_not_required=["svc-b"]))
        st = f.saved()
        self.assertIsNotNone(st.get("chief_acceptance"))
        self.assertEqual(len(f.calls("executor")), 0)
        self.assertFalse((f.repo_a / "src/a.txt").exists())
        calls_before = (len(f.calls("discovery")), len(f.calls("architect")), len(f.calls("controller")))
        run_again = f.run()
        self.assertEqual(run_again.returncode, 5)
        self.assertEqual(len(f.calls("executor")), 0)
        self.assertEqual((len(f.calls("discovery")), len(f.calls("architect")), len(f.calls("controller"))),
                         calls_before, "sitting at owner stop costs zero further model calls")
        self.assertIsNone(st.get("scope"))

    def test_matrix_changed_after_acceptance_refused_and_owner_corrections_bound_without_chief_turn(self):
        f = self.f
        self.run_phase1(self.discovery_doc([{"repo": "svc-a", "checks": ["check-a"]}], extra_not_required=["svc-b"],
                                           gaps=[{"id": "gq-1", "question": "Open priority question?",
                                                  "spec_ref": "B1"}]))
        mfile = f.state / "contract-matrix.json"
        orig_bytes = mfile.read_bytes()
        tampered = copy.deepcopy(json.loads(orig_bytes))
        tampered[0]["expected"] = "tampered on disk after chief"
        mfile.write_text(json.dumps(tampered), encoding="utf-8")
        scope = self.approved_scope_payload()
        dry_bad = self.raw_approve(scope, "after-tamper-disk")
        self.assertEqual(dry_bad.returncode, 2, dry_bad.stdout + dry_bad.stderr)
        self.assertIn("changed after chief acceptance", dry_bad.stderr)

        mfile.write_bytes(orig_bytes)
        st_path = f.state / "state.json"
        saved = json.loads(st_path.read_text())
        saved["contract_matrix"][0]["expected"] = "tampered in state"
        st_path.write_text(json.dumps(saved))
        dry_bad2 = self.raw_approve(scope, "after-tamper-state")
        self.assertEqual(dry_bad2.returncode, 2)
        self.assertIn("chief acceptance", dry_bad2.stderr)
        saved["contract_matrix"] = copy.deepcopy(saved["chief_acceptance"]["accepted_matrix"])
        st_path.write_text(json.dumps(saved))

        corrected = copy.deepcopy(scope["contract_matrix"])
        corrected[0]["expected"] = "owner adjusted expected rule"
        scope["contract_matrix"] = corrected
        chief_calls_before = len(f.calls("controller"))
        sp_corr = f.directory / "owner-correction.json"
        sp_corr.write_text(json.dumps(scope))
        dry = subprocess.run([sys.executable, str(delivery.__file__), "approve-scope", "--state-dir", str(f.state),
                              "--scope-file", str(sp_corr), "--json"],
                             capture_output=True, text=True, env=f.env(), timeout=30)
        self.assertEqual(dry.returncode, 0, dry.stdout + dry.stderr)
        scope_sha = json.loads(dry.stdout)["scope_sha256"]
        app = subprocess.run([sys.executable, str(delivery.__file__), "approve-scope", "--state-dir", str(f.state),
                              "--scope-file", str(sp_corr), "--confirm-scope-sha256", scope_sha, "--json"],
                             capture_output=True, text=True, env=f.env(), timeout=30)
        self.assertEqual(app.returncode, 0, app.stdout + app.stderr)
        self.assertEqual(len(f.calls("controller")), chief_calls_before, "owner scope corrections need no chief turn")
        st2 = f.saved()
        self.assertTrue(any(d.get("change") == "modified" and d.get("after", {}).get("expected") == "owner adjusted expected rule"
                            for d in st2["owner_matrix_diff"]))
        expected_owner_digest = delivery.canonical_digest({
            "scope_sha256": scope_sha, "owner_matrix_diff": st2["owner_matrix_diff"], "assumptions": st2["assumptions"]})
        self.assertEqual(st2["owner_approval_digest"], expected_owner_digest)

    def test_owner_two_returns_partial_then_full_and_no_change_return_skips_analysts_architect(self):
        f = self.f
        self.run_phase1(self.discovery_doc([{"repo": "svc-a", "checks": ["check-a"]}], extra_not_required=["svc-b"],
                                           gaps=[{"id": "gq-1", "question": "Priority rule?", "spec_ref": "B1"}]))
        calls_d0 = len(f.calls("discovery"))
        calls_a0 = len(f.calls("architect"))

        notes1 = {"comments": "PARTIAL-COMMENT-ALPHA", "partial": True,
                  "answers": [{"question": "Priority rule?", "answer": "PARTIAL-ANSWER-BRANCH-A"}]}
        p1 = f.directory / "ret1.json"
        p1.write_text(json.dumps(notes1))
        dry1 = self.cli_json(["return-phase0", "--state-dir", str(f.state), "--file", str(p1)])
        self.assertEqual(dry1[0].returncode, 0, dry1[0].stdout + dry1[0].stderr)
        self.assertFalse(dry1[1]["applied"])
        app1 = self.cli_json(["return-phase0", "--state-dir", str(f.state), "--file", str(p1),
                              "--confirm-return-sha256", dry1[1]["return_sha256"]])
        self.assertEqual(app1[0].returncode, 0, app1[0].stdout + app1[0].stderr)
        self.assertTrue(app1[1]["applied"])
        r1 = f.run()
        self.assertEqual(r1.returncode, 5, r1.stdout + r1.stderr)
        self.assertEqual(f.saved()["pending_owner_action"]["kind"], "scope_approval")
        self.assertEqual(len(f.calls("discovery")), calls_d0, "no_change owner return skips analysts")
        self.assertEqual(len(f.calls("architect")), calls_a0, "no_change owner return skips architect")
        self.assertIn("PARTIAL-COMMENT-ALPHA", (f.state / "phase0-brief.md").read_text(encoding="utf-8"))

        notes2 = {"comments": "FULL-COMMENT-OMEGA", "partial": False,
                  "answers": [{"question": "Priority rule?", "answer": "FULL-ANSWER-PRIORITY-FIVE"}]}
        p2 = f.directory / "ret2.json"
        p2.write_text(json.dumps(notes2))
        seq_chief = [
            {"decision": "accept", "digest": "$DIGEST", "reasons": "init"},
            {"decision": "no_change", "reasons": "already used"},
            {"decision": "reject", "correction": "Apply full priority answer to rows", "lanes": ["lane-0"]},
            {"decision": "accept", "digest": "$DIGEST", "reasons": "Accepted after applying full answer"},
        ]
        dry2 = self.cli_json(["return-phase0", "--state-dir", str(f.state), "--file", str(p2)])
        app2 = self.cli_json(["return-phase0", "--state-dir", str(f.state), "--file", str(p2),
                              "--confirm-return-sha256", dry2[1]["return_sha256"]])
        self.assertEqual(app2[0].returncode, 0)
        r2 = f.run(FAKE_CHIEF_SEQUENCE_JSON=json.dumps(seq_chief))
        self.assertEqual(r2.returncode, 5, r2.stdout + r2.stderr)
        st = f.saved()
        self.assertEqual(st["pending_owner_action"]["kind"], "scope_approval")
        self.assertEqual(len(st["phase0_owner_returns"]), 2)
        self.assertEqual(st["phase0_owner_returns"][0]["notes"]["answers"][0]["answer"], "PARTIAL-ANSWER-BRANCH-A")
        self.assertEqual(st["phase0_owner_returns"][1]["notes"]["answers"][0]["answer"], "FULL-ANSWER-PRIORITY-FIVE")
        self.assertTrue((f.state / "phase0-history" / "0001" / "phase0-brief.md").is_file())
        self.assertTrue((f.state / "phase0-history" / "0002" / "phase0-brief.md").is_file())
        self.assertEqual(st["phase0_correction_rounds"], 0, "each owner return starts a fresh 2-round allowance")
        chief_prompts = [p.read_text(encoding="utf-8") for p in sorted(f.state.glob("chief/turn-*/prompt.txt"))]
        self.assertTrue(any("FULL-ANSWER-PRIORITY-FIVE" in t for t in chief_prompts))
        lane0_prompts = lane_prompt_texts(f, "lane-0")
        self.assertTrue(any("Apply full priority answer to rows" in t and "FULL-ANSWER-PRIORITY-FIVE" in t
                            for t in lane0_prompts))

    def test_approval_refused_without_question_disposition_and_deferred_rows_recorded(self):
        f = self.f
        self.run_phase1(self.discovery_doc([{"repo": "svc-a", "checks": ["check-a"]}], extra_not_required=["svc-b"],
                                           gaps=[{"id": "q-rounding-mode", "question": "Rounding mode for fractions?",
                                                  "spec_ref": "B1"}],
                                           matrix_rows=[matrix_row("M-a", "svc-a")]))
        base = self.approved_scope_payload()
        without_qd = {k: v for k, v in base.items() if k != "question_dispositions"}
        r1 = self.raw_approve(without_qd, "no-qd")
        self.assertEqual(r1.returncode, 2)
        self.assertIn("question_dispositions", r1.stderr)
        partial_qd = dict(base, question_dispositions=[])
        r2 = self.raw_approve(partial_qd, "empty-qd")
        self.assertEqual(r2.returncode, 2)
        self.assertIn("q-rounding-mode", r2.stderr)
        row_id = f.saved()["contract_matrix"][0]["id"]
        deferred_bad = dict(base, question_dispositions=[
            {"id": "q-rounding-mode", "disposition": "deferred", "reason": "need analyst ruling"}])
        r3 = self.raw_approve(deferred_bad, "defer-no-rows")
        self.assertEqual(r3.returncode, 2)
        self.assertIn("affects_rows", r3.stderr)
        deferred_ok = dict(base, question_dispositions=[
            {"id": "q-rounding-mode", "disposition": "deferred", "reason": "owner deferred ruling",
             "affects_rows": [row_id]}])
        sp = f.directory / "defer-ok.json"
        sp.write_text(json.dumps(deferred_ok))
        dry = self.raw_approve(deferred_ok, "defer-ok")
        self.assertEqual(dry.returncode, 0, dry.stdout + dry.stderr)
        digest = json.loads(dry.stdout)["scope_sha256"]
        app = subprocess.run([sys.executable, str(delivery.__file__), "approve-scope", "--state-dir", str(f.state),
                              "--scope-file", str(sp), "--confirm-scope-sha256", digest, "--json"],
                             capture_output=True, text=True, env=f.env(), timeout=30)
        self.assertEqual(app.returncode, 0, app.stdout + app.stderr)
        st = f.saved()
        self.assertEqual(st["deferred_row_ids"], [row_id])
        self.assertEqual(st["question_dispositions"][0]["disposition"], "deferred")

    def test_spec_block_without_disposition_and_matrix_row_without_source_rejected(self):
        f = self.f
        base_doc = self.discovery_doc([{"repo": "svc-a", "checks": ["check-a"]}], extra_not_required=["svc-b"])
        bad0 = copy.deepcopy(base_doc)
        bad1 = copy.deepcopy(base_doc)
        bad0["spec_block_dispositions"] = [
            {"block_id": "B1", "disposition": "matrix", "row_ids": ["M-1"]},
            {"block_id": "B2", "disposition": "matrix", "row_ids": ["M-1"]}]
        bad1["spec_block_dispositions"] = [
            {"block_id": "B1", "disposition": "not_applicable", "reason": "other lane owns"},
            {"block_id": "B2", "disposition": "not_applicable", "reason": "other lane owns"}]
        run1 = self.run_phase1(base_doc, env_extra={"FAKE_DISCOVERY_BY_LANE_JSON": json.dumps({
            "lane-0": [bad0, base_doc], "lane-1": [bad1, base_doc]})})
        self.assertEqual(run1.returncode, 5)
        self.assertEqual(f.saved()["pending_owner_action"]["kind"], "scope_approval")
        all_lane_prompts = " ".join(lane_prompt_texts(f, "lane-0") + lane_prompt_texts(f, "lane-1"))
        self.assertIn("spec block B3 has no disposition", all_lane_prompts)

        f2 = WorkspaceFixture()
        self.addCleanup(f2.close)
        row_no_source = matrix_row("M-x", "svc-a")
        row_no_source.pop("blocks", None)
        doc_no_source = {"summary": "lane 0 uncited row", "repos": [base_doc["repos"][0]],
                         "contract_matrix": [row_no_source], "spec_gaps": []}
        good_doc = self.discovery_doc([{"repo": "svc-a", "checks": ["check-a"]}], extra_not_required=["svc-b"])
        run2 = f2.run(FAKE_DISCOVERY_BY_LANE_JSON=json.dumps({
            "lane-0": [doc_no_source, good_doc], "lane-1": [good_doc]}))
        self.assertEqual(run2.returncode, 5, run2.stdout + run2.stderr)
        self.assertEqual(f2.saved()["pending_owner_action"]["kind"], "scope_approval")
        self.assertEqual(len(lane_prompt_texts(f2, "lane-0")), 2, "uncited row rejected only in its producing lane")
        self.assertEqual(len(lane_prompt_texts(f2, "lane-1")), 1, "other lane not re-run for lane-0 citation error")
        self.assertTrue(any("no source" in t and "invented" in t for t in lane_prompt_texts(f2, "lane-0")))

    def test_unresolved_repo_difference_blocks_architect_approval(self):
        f = self.f
        t1 = {"expected_change_repos": [], "consumers": [], "dependency_order": [], "key_rules": []}
        bad_app = {"decision": "approve", "findings": [], "notes": [], "repo_resolutions": []}
        run1 = f.run(FAKE_ARCHITECT_SEQUENCE_JSON=json.dumps([t1, bad_app]))
        self.assertEqual(run1.returncode, 5, run1.stdout + run1.stderr)
        st1 = f.saved()
        self.assertEqual(st1["pending_owner_action"]["kind"], "phase0_blocked")
        self.assertEqual(st1["pending_owner_action"].get("source"), "architect_protocol")
        self.assertEqual(len(f.calls("controller")), 0, "unresolved repo differences never reach chief")
        self.assertEqual(len(f.calls("architect")), 5, "1 turn-1 + 4 rejected turn-2 protocol attempts (cap 3 retries)")

        f2 = WorkspaceFixture()
        self.addCleanup(f2.close)
        good_app = {"decision": "approve", "findings": [], "notes": [], "repo_resolutions": [
            {"repo": "svc-a", "kind": "evidence", "evidence": "code shows svc-a touched"},
            {"repo": "svc-b", "kind": "evidence", "evidence": "code shows svc-b touched"}]}
        run2 = f2.run(FAKE_ARCHITECT_SEQUENCE_JSON=json.dumps([t1, bad_app, good_app]))
        self.assertEqual(run2.returncode, 5, run2.stdout + run2.stderr)
        self.assertEqual(f2.saved()["pending_owner_action"]["kind"], "scope_approval")
        self.assertIn("left repo difference", arch_turn_prompt(f2, 3))
        self.assertEqual(len(f2.calls("controller")), 1)

    def test_approval_refused_with_unconfirmed_example_and_confirmed_examples_flow_to_prompts(self):
        f = self.f
        self.run_phase1(self.discovery_doc([{"repo": "svc-a", "checks": ["check-a"]}], extra_not_required=["svc-b"]))
        base = json.loads((f.state / "suggested-scope.json").read_text())
        no_conf = self.raw_approve(base, "no-conf")
        self.assertEqual(no_conf.returncode, 2)
        self.assertIn("unconfirmed", no_conf.stderr)
        partial = dict(base, confirmed_examples=[f.saved()["phase0_examples"][0]["id"]])
        part_res = self.raw_approve(partial, "partial-conf")
        self.assertEqual(part_res.returncode, 2)
        self.assertIn("unconfirmed", part_res.stderr)

        f2 = WorkspaceFixture()
        self.addCleanup(f2.close)
        sentinel_expected = "SYNTHETIC_EXPECTED_VALUE_7_25_PERCENT"
        sentinel_inputs = {"principal": "SYNTHETIC_PRINCIPAL_4321"}
        m_a = matrix_row("M-a", "svc-a")
        custom_examples = [{"inputs": dict(sentinel_inputs, item=i), "expected": f"{sentinel_expected}-{i}",
                            "reasoning": "Spec formula step 1 times rate", "spec_block": "B1", "matrix_row": "M-a"}
                           for i in range(3)]
        lane0_doc = {"summary": "l0", "repos": [
            {"repo": "svc-a", "disposition": "change", "reason": "need a",
             "evidence": [{"path": "src/base.txt", "line": 1, "symbol": "base line 1"}],
             "allowed_writes": ["src/**"], "expected_branch": "feature/example-task", "checks": ["check-a"]}],
            "contract_matrix": [m_a], "spec_gaps": [], "examples": custom_examples}
        lane1_doc = {"summary": "l1", "repos": [
            {"repo": "svc-b", "disposition": "not_required", "reason": "not needed",
             "evidence": [{"path": "src/base.txt", "line": 1, "symbol": "base line 1"}]}],
            "contract_matrix": [], "spec_gaps": [], "examples": []}
        run_p = f2.run(FAKE_DISCOVERY_BY_LANE_JSON=json.dumps({"lane-0": [lane0_doc], "lane-1": [lane1_doc]}))
        self.assertEqual(run_p.returncode, 5, run_p.stdout + run_p.stderr)
        scope2 = json.loads((f2.state / "suggested-scope.json").read_text())
        scope2["confirmed_examples"] = True
        scope2["question_dispositions"] = []
        for row in scope2["repos"]:
            row["baseline_may_fail"] = row["checks"]
        sp2 = f2.directory / "scope2.json"
        sp2.write_text(json.dumps(scope2))
        dry2 = f2.approve_scope(sp2, raw=True)
        self.assertEqual(dry2.returncode, 0, dry2.stdout + dry2.stderr)
        app2 = f2.approve_scope(sp2, confirm=json.loads(dry2.stdout)["scope_sha256"], raw=True)
        self.assertEqual(app2.returncode, 0, app2.stdout + app2.stderr)
        run_git(f2.repo_a, "checkout", "-q", "-b", "feature/example-task")
        run2 = f2.run(FAKE_WS_SCRIPT_JSON=json.dumps({"svc-a": {"turns": [{"write": {"src/a.txt": "A\n"}}]}}))
        self.assertEqual(run2.returncode, 0, run2.stdout + run2.stderr)
        exec_prompts = [p.read_text(encoding="utf-8") for p in f2.state.rglob("prompt.txt")
                        if "repo-" in p.parent.name and "executor" in p.parent.name]
        rev_prompts = [p.read_text(encoding="utf-8") for p in f2.state.rglob("prompt.txt")
                       if "reviews" in p.parts]
        self.assertTrue(any(sentinel_expected in t and sentinel_inputs["principal"] in t and
                            "never alter confirmed values" in t for t in exec_prompts))
        self.assertTrue(any(sentinel_expected in t and sentinel_inputs["principal"] in t for t in rev_prompts))
        self.assertTrue(all(ex["confirmed"] for ex in f2.saved()["confirmed_examples"]))

    def test_red_baseline_check_stop_and_may_fail_completion_gate(self):
        f = WorkspaceFixture()
        self.addCleanup(f.close)
        f.write_contract()
        row_a = {"repo": "svc-a", "disposition": "change", "reason": "need a",
                 "evidence": [{"path": "src/base.txt", "line": 1, "symbol": "base line 1"}],
                 "allowed_writes": ["src/**"], "expected_branch": "feature/example-task", "checks": ["check-a"]}
        row_b = {"repo": "svc-b", "disposition": "not_required", "reason": "no b",
                 "evidence": [{"path": "src/base.txt", "line": 1, "symbol": "base line 1"}]}
        doc0 = {"summary": "lane0 a", "repos": [row_a], "contract_matrix": [matrix_row("M-a", "svc-a")]}
        doc1 = {"summary": "lane1 b", "repos": [row_b], "contract_matrix": []}
        r1 = f.run(FAKE_DISCOVERY_BY_LANE_JSON=json.dumps({"lane-0": [doc0], "lane-1": [doc1]}))
        self.assertEqual(r1.returncode, 5, r1.stdout + r1.stderr)
        scope = json.loads((f.state / "suggested-scope.json").read_text())
        scope["confirmed_examples"] = [ex["id"] for ex in f.saved()["phase0_examples"]]
        scope["question_dispositions"] = []
        sp = f.directory / "scope-base.json"
        sp.write_text(json.dumps(scope))
        dry = f.approve_scope(sp, raw=True)
        self.assertEqual(dry.returncode, 0, dry.stdout + dry.stderr)
        app = f.approve_scope(sp, confirm=json.loads(dry.stdout)["scope_sha256"], raw=True)
        self.assertEqual(app.returncode, 0, app.stdout + app.stderr)
        run_git(f.repo_a, "checkout", "-q", "-b", "feature/example-task")
        run_before = f.run(FAKE_WS_SCRIPT_JSON=json.dumps({"svc-a": {"turns": [{"write": {"src/a.txt": "A\n"}}]}}))
        self.assertEqual(run_before.returncode, 5, run_before.stdout + run_before.stderr)
        st = f.saved()
        act = st["pending_owner_action"]
        self.assertEqual(act["kind"], "baseline_checks_red", act)
        self.assertEqual(act["checks"][0]["id"], "check-a")
        self.assertEqual(act["checks"][0]["exit_code"], 1)
        self.assertIn("command", act["checks"][0])
        self.assertEqual(len(f.calls("executor")), 0, "no executor call on red baseline checks")
        self.assertEqual(st["checkpoints"], [], "no product attempt consumed on red baseline checks")

        scope["repos"][0]["baseline_may_fail"] = ["check-a"]
        sp2 = f.directory / "scope-bmf.json"
        sp2.write_text(json.dumps(scope))
        dry2 = f.approve_scope(sp2, raw=True)
        self.assertEqual(dry2.returncode, 0, dry2.stdout + dry2.stderr)
        app2 = f.approve_scope(sp2, confirm=json.loads(dry2.stdout)["scope_sha256"], raw=True)
        self.assertEqual(app2.returncode, 0, app2.stdout + app2.stderr)
        run_after = f.run(FAKE_WS_SCRIPT_JSON=json.dumps({"svc-a": {"turns": [{"write": {"src/a.txt": "wrong\n"}}]}}))
        self.assertGreaterEqual(len(f.calls("executor")), 1, "baseline_may_fail lets run reach executor")
        self.assertNotEqual(f.saved()["status"], "completed",
                            "baseline_may_fail check still red must prevent completion")
        self.assertIn("check-a", f.saved()["baseline_checks"])
        self.assertTrue(f.saved()["baseline_checks"]["check-a"]["baseline_may_fail"])


    def test_pi_analyst_lanes_persist_sessions_and_verify_identity_across_retry(self):
        f = self.f
        from test_supervised_delivery import FAKE
        f.contract["discovery"] = {
            "command": [sys.executable, str(FAKE), "discovery"], "cli": "pi",
            "model": "synthetic-pi-analyst", "provider": "synthetic-pi-provider", "effort": "max",
            "home": str(f.directory / "disc-pi-home"), "estimated_tokens": 10,
            "external_call": True, "timeout_seconds": 30}
        f.write_contract()
        t1 = {"expected_change_repos": ["svc-a", "svc-b"], "consumers": [], "dependency_order": [], "key_rules": []}
        rej = {"decision": "reject", "notes": [], "findings": [
            {"id": "F-pi-1", "severity": "P1", "repo": "svc-a", "spec_ref": "B1", "problem": "adjust svc-a",
             "evidence": "spec", "required_change": "fix svc-a row"}]}
        app = {"decision": "approve", "findings": [], "notes": [], "repo_resolutions": []}
        run = f.run(FAKE_ARCHITECT_SEQUENCE_JSON=json.dumps([t1, rej, app]))
        self.assertEqual(run.returncode, 5, run.stdout + run.stderr)
        self.assertEqual(f.saved()["pending_owner_action"]["kind"], "scope_approval")
        dcalls = f.calls("discovery")
        self.assertGreaterEqual(len(dcalls), 3)
        sids_by_lane = {}
        for c in dcalls:
            argv = c["argv"]
            sid = argv[argv.index("--session-id") + 1]
            prompt_idx = argv.index("--")
            # Read prompt file from lane turn dir via prompt argument (may be file-read wrapper).
            sids_by_lane.setdefault(sid, 0)
            sids_by_lane[sid] += 1
        self.assertEqual(len(sids_by_lane), 2, "two lanes have distinct pi session ids")
        self.assertTrue(any(v == 2 for v in sids_by_lane.values()),
                        "retried lane-0 pi session id reused across both calls")
        sessions = f.saved()["analyst_sessions"]
        self.assertEqual(set(sessions.keys()), {"lane-0", "lane-1"})
        self.assertNotEqual(sessions["lane-0"], sessions["lane-1"])


if __name__ == "__main__":
    unittest.main()
