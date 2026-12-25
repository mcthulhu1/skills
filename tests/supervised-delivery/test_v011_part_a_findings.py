"""Part A tests for A5 (finding identity/disputes/dismissals) and A6 (deleted ranges/reverted)."""
import copy
import json
import os
import subprocess
import sys
import unittest

from test_supervised_delivery import delivery, Fixture


def v2_finding(fid, **extra):
    item = {"id": fid, "severity": "P1", "spec_ref": "M1", "file": "result.txt:1",
            "scenario": "scenario", "expected": "expected", "actual": "actual",
            "minimal_fix": "minimal fix"}
    item.update(extra)
    return item


def make_single_fixture(case):
    f = Fixture()
    case.addCleanup(f.close)
    f.contract["task_size"] = "S"
    f.contract["allowed_writes"] = sorted(set(f.contract["allowed_writes"]) | {"extra.txt"})
    f.contract["definition_of_done"]["checks"][0]["command"] = [sys.executable, "-c", "import sys; sys.exit(0)"]
    f.write_contract()
    return f


def add_second_reviewer(f):
    second = copy.deepcopy(f.contract["reviewers"][0])
    second["id"] = "second"
    second["home"] = str(f.directory / "reviewer-second-home")
    f.contract["reviewers"].append(second)
    f.contract["authorized_external_actions"].append(
        delivery.role_action("reviewer", "second", second))
    return second


def run_cli(f, args):
    proc = subprocess.run([sys.executable, str(delivery.__file__)] + args + ["--json"],
                          capture_output=True, text=True, env=f.environment(), timeout=60)
    payload = json.loads(proc.stdout) if proc.stdout.strip() else {}
    return proc, payload


def resolve_findings(f, resolutions):
    res_file = f.directory / "resolutions.json"
    res_file.write_text(json.dumps({"resolutions": resolutions}), encoding="utf-8")
    dry, dry_json = run_cli(f, ["resolve-findings", "--state-dir", str(f.state), "--file", str(res_file)])
    if dry.returncode != 0:
        raise AssertionError(f"dry-run failed: {dry.stdout} {dry.stderr}")
    app, app_json = run_cli(f, ["resolve-findings", "--state-dir", str(f.state), "--file", str(res_file),
                                "--confirm-resolution-sha256", dry_json["resolution_sha256"]])
    return app, app_json


def dispute_text(fid):
    return "FINDING_DISPUTE: " + json.dumps([
        {"id": fid, "reason": "spec permits this", "spec_ref": "M1",
         "evidence": [{"path": "result.txt", "line": 1}]}])


def parse_repair_review_from_prompt(prompt):
    marker = "`open_findings` carries prior tracking IDs in each item's `id` and provenance in `from_reviewer`):"
    if marker not in prompt:
        return None
    tail = prompt.split(marker, 1)[1].lstrip("\n")
    obj, _ = json.JSONDecoder().raw_decode(tail)
    return obj


class FindingIdentityAndDisputeTests(unittest.TestCase):
    def test_stable_tracking_id_origin_id_and_executor_sees_them(self):
        f = make_single_fixture(self)
        rej = {"verdict": "reject", "summary": "f1 wrong",
               "findings": [v2_finding("F1")]}
        seq = {"fresh": [rej, "pass"]}
        res = f.run(FAKE_START_CORRECT="1", FAKE_EXECUTOR_COUNTER_FILE="extra.txt",
                    FAKE_REVIEWER_EXACT="1", FAKE_REVIEWER_SEQUENCE_JSON=json.dumps(seq))
        self.assertEqual(res.returncode, 0, res.stdout + res.stderr)
        st = f.saved()
        last = st.get("last_rejected_findings") or []
        self.assertTrue(last, "rejection must record structured findings")
        self.assertEqual(last[0]["id"], "fresh:a1:F1")
        self.assertEqual(last[0].get("origin_id"), "F1")
        prompts = sorted(f.state.glob("checkpoints/*/*/executor-turn-*/prompt.txt"))
        corr = prompts[-1].read_text(encoding="utf-8")
        self.assertIn('"id": "fresh:a1:F1"', corr)
        self.assertIn('"origin_id": "F1"', corr)

    def test_two_reviewers_same_raw_id_no_merge_and_ambiguous_raw_dispute_rejected(self):
        f = make_single_fixture(self)
        add_second_reviewer(f)
        rej = {"verdict": "reject", "summary": "F1 wrong",
               "findings": [v2_finding("F1")]}
        seq = {"fresh": [rej], "second": [rej]}
        dispute = dispute_text("F1")
        res = f.run(FAKE_START_CORRECT="1",
                    FAKE_REVIEWER_EXACT="1", FAKE_REVIEWER_SEQUENCE_JSON=json.dumps(seq),
                    FAKE_EXECUTOR_FINAL_TEXT="disagree\n" + dispute)
        self.assertEqual(res.returncode, 5, res.stdout + res.stderr)
        st = f.saved()
        last = st.get("last_rejected_findings") or []
        ids = sorted(item["id"] for item in last)
        self.assertEqual(ids, ["fresh:a1:F1", "second:a1:F1"])
        self.assertEqual({item.get("origin_id") for item in last}, {"F1"})
        self.assertNotEqual((st.get("pending_owner_action") or {}).get("kind"), "finding_dispute")
        malformed = st.get("malformed_dispute_markers") or []
        self.assertTrue(malformed, f"ambiguous raw dispute must be recorded malformed: {st.get('pending_owner_action')}")
        self.assertTrue(any("ambiguous" in str(m.get("reason", "")).lower() for m in malformed), malformed)

    def test_unambiguous_tracking_id_dispute_accepted(self):
        f = make_single_fixture(self)
        add_second_reviewer(f)
        rej = {"verdict": "reject", "summary": "F1 wrong",
               "findings": [v2_finding("F1")]}
        seq = {"fresh": [rej, "pass"], "second": [rej, "pass"]}
        dispute = dispute_text("second:a1:F1")
        res = f.run(FAKE_START_CORRECT="1", FAKE_EXECUTOR_COUNTER_FILE="extra.txt",
                    FAKE_REVIEWER_EXACT="1", FAKE_REVIEWER_SEQUENCE_JSON=json.dumps(seq),
                    FAKE_EXECUTOR_FINAL_TEXT=dispute)
        self.assertEqual(res.returncode, 5, res.stdout + res.stderr)
        pend = f.saved()["pending_owner_action"]
        self.assertEqual(pend["kind"], "finding_dispute")
        self.assertEqual([d["id"] for d in pend["disputes"]], ["second:a1:F1"])
        self.assertEqual(pend["disputes"][0]["origin_id"], "F1")
        self.assertEqual(pend["undisputed_ids"], ["fresh:a1:F1"])

    def test_dismissed_removed_from_open_and_repeats_nonblocking(self):
        for repeat_kind in ("tracking_id", "origin_id"):
            with self.subTest(repeat_kind=repeat_kind):
                f = make_single_fixture(self)
                rej = {"verdict": "reject", "summary": "F1 wrong",
                       "findings": [v2_finding("F1")]}
                run1 = f.run(FAKE_START_CORRECT="1", FAKE_EXECUTOR_COUNTER_FILE="extra.txt",
                             FAKE_REVIEWER_EXACT="1", FAKE_REVIEWER_SEQUENCE_JSON=json.dumps({"fresh": [rej]}),
                             FAKE_EXECUTOR_FINAL_TEXT=dispute_text("fresh:a1:F1"))
                self.assertEqual(run1.returncode, 5, run1.stdout + run1.stderr)
                self.assertEqual(f.saved()["pending_owner_action"]["kind"], "finding_dispute")
                app, _ = resolve_findings(f, [{"id": "F1", "decision": "dismiss", "reason": "accepted"}])
                self.assertEqual(app.returncode, 0, app.stdout + app.stderr)
                st1 = f.saved()
                self.assertEqual(st1["dismissed_findings"][0]["id"], "fresh:a1:F1")
                self.assertEqual(st1["dismissed_findings"][0].get("origin_id"), "F1")

                finding = (v2_finding("fresh:a1:F1", kind="prior_open", origin_id="F1")
                           if repeat_kind == "tracking_id" else v2_finding("F1"))
                repeat = {"verdict": "reject", "summary": "still f1", "findings": [finding], "observations": []}
                reviewers_before = len(f.calls("reviewer"))
                run2 = f.run(FAKE_START_CORRECT="1", FAKE_EXECUTOR_COUNTER_FILE="extra.txt",
                             FAKE_REVIEWER_EXACT="1", FAKE_REVIEWER_SEQUENCE_JSON=json.dumps({"fresh": [repeat]}))
                self.assertEqual(run2.returncode, 0, run2.stdout + run2.stderr)
                self.assertEqual(len(f.calls("reviewer")) - reviewers_before, 1,
                                 "dismissed repeat must not trigger retries")
                st2 = f.saved()
                self.assertEqual(st2["status"], "completed")
                self.assertEqual(len(f.calls("reviewer")), 2)
                ev = json.loads((f.state / st2["current_evidence"]).read_text(encoding="utf-8"))
                review = ev["reviews"][-1]
                self.assertEqual(review["verdict"]["verdict"], "pass")
                self.assertEqual(review["verdict"]["findings"], [])
                self.assertTrue(review.get("dismissed_repeats"), review)
                self.assertTrue(any("fresh:a1:F1" in n or "F1" in n for n in review["verdict"]["notes"]))
                rev_prompts = list(f.state.glob("checkpoints/*/*/reviews/fresh-turn-*/prompt.txt"))
                last_prompt = max(rev_prompts, key=lambda p: p.stat().st_mtime).read_text(encoding="utf-8")
                rr = parse_repair_review_from_prompt(last_prompt)
                self.assertIsNotNone(rr)
                self.assertEqual(rr["open_findings"], [])
                if rr.get("previous_verdict"):
                    self.assertEqual(rr["previous_verdict"]["findings"], [])
                self.assertIn("OWNER DISMISSED FINDINGS", last_prompt)

    def test_uphold_cannot_redispute_aliases_and_preserves_other_unfixed(self):
        tmp = Fixture()
        self.addCleanup(tmp.close)
        state_dir = tmp.state
        state_dir.mkdir(parents=True, exist_ok=True)
        (tmp.repository / "result.txt").write_text("ok\n", encoding="utf-8")
        d1 = {"id": "fresh:a1:F1", "origin_id": "F1",
              "finding": v2_finding("fresh:a1:F1", origin_id="F1", scenario="s1"),
              "dispute": {"id": "fresh:a1:F1", "reason": "r1"}}
        d2 = {"id": "second:a1:F1", "origin_id": "F1",
              "finding": v2_finding("second:a1:F1", origin_id="F1", scenario="s2"),
              "dispute": {"id": "second:a1:F1", "reason": "r2"}}
        d3 = {"id": "fresh:a1:F9", "origin_id": "F9",
              "finding": v2_finding("fresh:a1:F9", origin_id="F9", scenario="s9"),
              "dispute": {"id": "fresh:a1:F9", "reason": "r9"}}
        other = {"id": "other:a1:F20", "origin_id": "F20", "scenario": "other repo unfixed",
                 "location": "svc-b/src.py:1"}
        state = {
            "run_id": "run-unit", "status": "awaiting_owner", "phase": "awaiting_owner",
            "policies": {"review_convergence": True},
            "pending_owner_action": {"kind": "finding_dispute", "disputes": [d1, d2, d3], "undisputed_ids": []},
            "pending_findings_structured": [copy.deepcopy(x["finding"]) for x in (d1, d2, d3)] + [other],
            "last_rejected_findings": [copy.deepcopy(x["finding"]) for x in (d1, d2, d3)] + [other],
            "last_rejected_tree_sha256": "old-tree",
        }
        (state_dir / "state.json").write_text(json.dumps(state), encoding="utf-8")
        res_file = tmp.directory / "amb.json"
        res_file.write_text(json.dumps({"resolutions": [
            {"id": "F1", "decision": "dismiss", "reason": "ambig"},
            {"id": "second:a1:F1", "decision": "dismiss", "reason": "x"},
            {"id": "F9", "decision": "uphold", "reason": "y"}]}))
        with self.assertRaises(delivery.ContractError):
            delivery.resolve_findings_action(str(state_dir), str(res_file), dry_run=True)

        res_file.write_text(json.dumps({"resolutions": [
            {"id": "fresh:a1:F1", "decision": "dismiss", "reason": "owner dismiss d1"},
            {"id": "second:a1:F1", "decision": "dismiss", "reason": "owner dismiss d2"},
            {"id": "F9", "decision": "uphold", "reason": "owner uphold F9"}]}))
        dry = delivery.resolve_findings_action(str(state_dir), str(res_file), dry_run=True)
        self.assertTrue(dry["dry_run"])
        self.assertEqual({r["id"] for r in dry["resolutions"]},
                         {"fresh:a1:F1", "second:a1:F1", "fresh:a1:F9"})
        applied = delivery.resolve_findings_action(
            str(state_dir), str(res_file), confirm_sha256=dry["resolution_sha256"])
        self.assertTrue(applied["applied"])

        saved = json.loads((state_dir / "state.json").read_text(encoding="utf-8"))
        struct_ids = {item["id"] for item in saved["pending_findings_structured"]}
        self.assertEqual(struct_ids, {"fresh:a1:F9", "other:a1:F20"})
        upheld_entry = next(i for i in saved["pending_findings_structured"] if i["id"] == "fresh:a1:F9")
        self.assertEqual(upheld_entry.get("owner_uphold_reason"), "owner uphold F9")
        self.assertIn("fresh:a1:F9", saved["upheld_disputed_ids"])
        self.assertEqual(saved["dismissed_findings"][0]["id"], "fresh:a1:F1")
        self.assertEqual({d["id"] for d in saved["dismissed_findings"]}, {"fresh:a1:F1", "second:a1:F1"})

        inst = object.__new__(delivery.Delivery)
        inst.state = saved
        inst.state_dir = str(state_dir)
        inst.policy = lambda name: name == "review_convergence"
        inst.save = lambda: None
        inst.event = lambda *a, **k: None
        inst._convergence_tree_hash = lambda root: "new-tree"
        root = str(tmp.repository)
        for bad_id in ("fresh:a1:F9", "F9"):
            inst.state["pending_owner_action"] = None
            inst.state["status"] = "ready"
            inst.state["phase"] = "executor"
            stopped = inst._dispute_and_unchanged_check(root, dispute_text(bad_id), True, None)
            self.assertFalse(stopped, f"upheld alias {bad_id} must not create a new dispute stop")
            self.assertNotEqual((inst.state.get("pending_owner_action") or {}).get("kind"), "finding_dispute")

        inst.state["pending_owner_action"] = None
        inst.state["status"] = "ready"
        inst.state["phase"] = "executor"
        inst.state["last_rejected_findings"] = copy.deepcopy(saved["last_rejected_findings"])
        stopped = inst._dispute_and_unchanged_check(root, dispute_text("fresh:a1:F1"), True, None)
        self.assertFalse(stopped, "dismissed id must not be disputable as an open rejected finding")
        self.assertTrue(any(m.get("raw") == "fresh:a1:F1"
                            for m in inst.state.get("malformed_dispute_markers") or []))


class DeltaDeletedAndRevertedTests(unittest.TestCase):
    def test_hunk_ranges_records_deleted_old_and_new_position(self):
        before = "".join(f"l{i}\n" for i in range(1, 13))
        after_lines = [f"l{i}" for i in range(1, 13) if i not in (4, 5)]
        after_lines.insert(9, "added-tail")
        after = "\n".join(after_lines) + "\n"
        prev = {"changed_files": [{"path": "src/a.py", "content": before, "content_status": "included"}],
                "required_artifacts": []}
        cur = {"changed_files": [{"path": "src/a.py", "content": after, "content_status": "included"}],
               "required_artifacts": []}
        out = delivery.sd_delta_lock.compute_repair_delta(prev, cur)
        ranges = out["delta_files"]["src/a.py"]
        deleted = [r for r in ranges if r.get("deleted")]
        self.assertTrue(deleted, ranges)
        self.assertEqual(deleted[0]["old_start"], 4)
        self.assertEqual(deleted[0]["old_end"], 5)
        self.assertIn("new_position", deleted[0])
        self.assertTrue(any(set(r) == {"start", "end"} for r in ranges), ranges)

    def test_delta_lock_accepts_deleted_ranges_and_three_line_window_with_feedback_ranges(self):
        norm_base = {"checkpoint": 1, "attempt": 2, "evidence_sha256": "a" * 64, "summary": "s",
                     "verdict": "reject", "notes": [], "missing_evidence": [],
                     "observations": [{"reference": "check:content", "detail": "ok"}]}
        repair = {"full_review_required": False, "open_findings": [],
                  "delta_files": {"src/a.py": [
                      {"start": 10, "end": 11},
                      {"deleted": True, "old_start": 20, "old_end": 21, "new_position": 10},
                  ]}}
        for caused in ("src/a.py:20", "src/a.py:21", "src/a.py:17", "src/a.py:24",
                       "src/a.py:10", "src/a.py:7", "src/a.py:14", "src/a.py:20-21"):
            reg = {"id": "reg1", "kind": "fix_regression", "caused_by": caused, "severity": "P1"}
            out, _ = delivery.sd_delta_lock.apply_delta_lock(
                dict(norm_base, findings=[reg]), repair, ["check:content"])
            self.assertEqual(out["verdict"], "reject", caused)

        for bad in ("src/a.py:16", "src/a.py:27", "src/a.py:3"):
            reg = {"id": "reg1", "kind": "fix_regression", "caused_by": bad, "severity": "P1"}
            with self.assertRaises(delivery.sd_delta_lock.DeltaLockError) as ctx:
                delivery.sd_delta_lock.apply_delta_lock(dict(norm_base, findings=[reg]), repair, [])
            msg = str(ctx.exception)
            self.assertIn("line is outside changed delta lines", msg)
            self.assertIn("path:line", msg)
            self.assertIn("old_start", msg)

        reg_bad_num = {"id": "reg1", "kind": "fix_regression", "caused_by": "src/a.py:abc", "severity": "P1"}
        with self.assertRaises(delivery.sd_delta_lock.DeltaLockError) as ctx2:
            delivery.sd_delta_lock.apply_delta_lock(dict(norm_base, findings=[reg_bad_num]), repair, [])
        self.assertIn("invalid line number", str(ctx2.exception))

    def test_reverted_file_label_and_content_in_repair_context(self):
        tmp = Fixture()
        self.addCleanup(tmp.close)
        state_dir = tmp.state
        state_dir.mkdir(parents=True, exist_ok=True)
        work = tmp.directory / "work"
        (work / "src").mkdir(parents=True)
        reverted_text = "original line 1\noriginal line 2\n"
        (work / "src/x.py").write_text(reverted_text, encoding="utf-8")
        prev_doc = {
            "tree_sha256": "prev-tree",
            "reviews": [{"id": "r1", "verdict": {
                "verdict": "reject", "summary": "no",
                "findings": [v2_finding("fresh:a1:f1", origin_id="f1")]}}],
            "review_bundle": {"path": "bundle-prev.json", "version": 2},
        }
        prev_path = state_dir / "prev.json"
        prev_path.write_text(json.dumps(prev_doc), encoding="utf-8")
        instance = object.__new__(delivery.Delivery)
        instance.state_dir = str(state_dir)
        instance.repository = str(work)
        instance.state = {"review_bundle_payloads": {
            "bundle-prev.json": {"version": 2, "required_artifacts": [], "review_requirements": ["M1"],
                                 "changed_files": [{"path": "src/x.py", "content": "temp edit\noriginal line 2\n",
                                                    "content_status": "included"}]},
            "bundle-cur.json": {"version": 2, "required_artifacts": [], "review_requirements": ["M1"],
                                "changed_files": []}}}
        instance.contract = {}
        checkpoint = {"number": 1, "attempts": [{
            "number": 1, "evidence": "prev.json",
            "evidence_sha256": delivery.sha256_file(str(prev_path)), "correction": "revert"}]}
        ctx = instance.repair_review_context(checkpoint, {
            "tree_sha256": "cur-tree", "review_bundle": {"path": "bundle-cur.json", "version": 2}})
        self.assertEqual(ctx["delta"]["src/x.py"]["status"], "reverted")
        self.assertEqual(ctx["delta"]["src/x.py"]["content"], reverted_text)

    def test_e2e_fix_regression_at_deleted_line_accepted_without_protocol_retries(self):
        f = make_single_fixture(self)
        c1 = "".join(f"l{i}\n" for i in range(1, 11))
        c2_lines = [f"l{i}" for i in range(1, 11) if i != 4]
        c2_lines[-1] = "l10-fixed"
        c2 = "\n".join(c2_lines) + "\n"
        c3 = c2 + "extra tail line\n"
        seq = {"fresh": ["reject",
                         {"verdict": "reject", "summary": "guard deletion regression",
                          "findings": [v2_finding("reg-del", kind="fix_regression", caused_by="result.txt:4",
                                                file="result.txt:1")]},
                         "pass"]}
        res = f.run(FAKE_EXECUTOR_FILES_JSON=json.dumps({"result.txt": [c1, c2, c3]}),
                    FAKE_REVIEWER_EXACT="1", FAKE_REVIEWER_SEQUENCE_JSON=json.dumps(seq))
        self.assertEqual(res.returncode, 0, res.stdout + res.stderr)
        st = f.saved()
        self.assertEqual(st["status"], "completed")
        self.assertEqual(len(f.calls("reviewer")), 3, "fix_regression at deletion must not spend protocol retries")
        turn2 = json.loads(next(f.state.glob("checkpoints/*/*/reviews/fresh-turn-02/process.json")).read_text())
        self.assertIsNone(turn2.get("verdict_error"))
        self.assertEqual(turn2["verdict"]["verdict"], "reject")
        self.assertEqual(turn2["verdict"]["findings"][0]["kind"], "fix_regression")
        self.assertEqual([a["number"] for a in st["checkpoints"][0]["attempts"]], [1, 2, 3])


if __name__ == "__main__":
    unittest.main()
