"""Regression tests for Part A findings A1, A4, A10 and A17 (exact role output, no fixture auto-help)."""
import copy
import json
import os
import pathlib
import subprocess
import sys
import unittest
import unittest.mock

from test_supervised_delivery import delivery
from test_v010_discovery_scope import run_git
from sd_engine import files as sd_files
from sd_engine import process as sd_process
from sd_engine import read_only as sd_read_only
from v011_common import WsV011Case, matrix_row
from test_v011_part_a_lanes import exact_lane


def arch_t1(repos):
    return {"expected_change_repos": list(repos), "consumers": [], "dependency_order": list(repos),
            "key_rules": ["key rule"]}


ARCH_FINDING = {"id": "F-arch-1", "severity": "P1", "repo": "svc-a", "spec_ref": "B1",
                "problem": "unresolved blocking rule problem", "evidence": "spec block requires rule",
                "required_change": "fix impact row"}


class Phase0BlockedTests(WsV011Case):
    def _reject_to_blocked(self, findings=None):
        findings = findings or [
            dict(ARCH_FINDING, id="F-a"),
            dict(ARCH_FINDING, id="F-b", problem="second unresolved defect")]
        rej = {"decision": "reject", "findings": findings, "notes": []}
        t1 = arch_t1(["svc-a", "svc-b"])
        run = self.f.run(FAKE_ARCHITECT_SEQUENCE_JSON=json.dumps([t1, rej]))
        self.assertEqual(run.returncode, 5, run.stdout + run.stderr)
        st = self.f.saved()
        self.assertEqual(st["pending_owner_action"]["kind"], "phase0_blocked")
        return st

    def test_a1_reject_stop_writes_artifacts_first_run_stays_and_return_phase0_recovers(self):
        f = self.f
        st = self._reject_to_blocked()
        brief_path = pathlib.Path(st["pending_owner_action"]["brief_path"])
        questions_path = pathlib.Path(st["pending_owner_action"]["analyst_questions_path"])
        suggested_path = pathlib.Path(st["pending_owner_action"]["suggested_scope_path"])
        for p in (brief_path, questions_path, suggested_path):
            self.assertTrue(p.is_file(), f"missing stop artifact {p}")
        brief = brief_path.read_text(encoding="utf-8")
        self.assertIn("unresolved blocking rule problem", brief)
        self.assertLess(brief.index("## Decisions needed from the owner"),
                        brief.index("F-a"), "decisions section precedes findings")
        self.assertLess(brief.index("F-a"), brief.index("## Repositories in and out of scope"),
                        "unresolved findings appear in decisions before repo tables")
        self.assertIn("F-b", json.loads(suggested_path.read_text()).get("notes") or "" or brief)

        arch_before = len(f.calls("architect"))
        run_again = f.run()
        self.assertEqual(run_again.returncode, 5)
        self.assertEqual(f.saved()["pending_owner_action"]["kind"], "phase0_blocked")
        self.assertEqual(len(f.calls("architect")), arch_before, "plain run does not spin on reject stop")

        notes_file = f.directory / "blocked-return.json"
        notes_file.write_text(json.dumps({"comments": "Owner decision on rejected phase 0 map"}))
        dry = self.cli_json(["return-phase0", "--state-dir", str(f.state), "--file", str(notes_file), "--dry-run"])[1]
        self.assertIn("return_sha256", dry)
        app_proc, app = self.cli_json(["return-phase0", "--state-dir", str(f.state), "--file", str(notes_file),
                                   "--confirm-return-sha256", dry["return_sha256"]])
        self.assertEqual(app_proc.returncode, 0, app_proc.stdout + app_proc.stderr)
        self.assertEqual(f.saved()["phase0_correction_rounds"], 0)

        chief_no_change = {"decision": "no_change", "reasons": "chief tries to keep rejected map"}
        chief_accept = {"decision": "accept", "digest": "$DIGEST", "reasons": "chief accepts after architect"}
        app_arch = {"decision": "approve", "findings": [], "notes": ["approved after return"], "repo_resolutions": []}
        run3 = f.run(FAKE_CHIEF_SEQUENCE_JSON=json.dumps([chief_no_change, chief_accept]),
                     FAKE_ARCHITECT_SEQUENCE_JSON=json.dumps([arch_t1(["svc-a", "svc-b"]), app_arch]))
        self.assertEqual(run3.returncode, 5, run3.stdout + run3.stderr)
        st3 = f.saved()
        self.assertEqual(st3["pending_owner_action"]["kind"], "scope_approval",
                         f"return from blocked must recover to scope_approval: {st3['pending_owner_action']}")
        self.assertGreater(len(f.calls("architect")), arch_before,
                           "architect must review again after return from phase0_blocked before chief accepts")
        self.assertIsNotNone(st3.get("chief_acceptance"))

    def test_a1_approve_scope_from_blocked_requires_all_findings_binds_digest_and_shows_roles(self):
        f = self.f
        self._reject_to_blocked()
        raw_scope = json.loads((f.state / "suggested-scope.json").read_text())
        raw_scope["confirmed_examples"] = True
        raw_scope["question_dispositions"] = []
        for row in raw_scope["repos"]:
            row["baseline_may_fail"] = list(row["checks"])

        sp = f.directory / "p0-blocked-scope.json"
        sp.write_text(json.dumps(raw_scope))
        no_af = f.approve_scope(sp)
        self.assertEqual(no_af.returncode, 2, "approve-scope without accepted_findings must be refused")

        partial = dict(raw_scope, accepted_findings=[{"id": "F-a", "reason": "owner accepts F-a"}])
        sp.write_text(json.dumps(partial))
        part_res = f.approve_scope(sp)
        self.assertEqual(part_res.returncode, 2, "partial accepted_findings must be refused")
        self.assertIn("F-b", part_res.stderr)

        full = dict(raw_scope, accepted_findings=[
            {"id": "F-a", "reason": "owner accepts F-a reason"}, {"id": "F-b", "reason": "owner accepts F-b"}])
        sp.write_text(json.dumps(full))
        dry1 = f.approve_scope(sp)
        self.assertEqual(dry1.returncode, 0, dry1.stdout + dry1.stderr)
        sha1 = json.loads(dry1.stdout)["scope_sha256"]

        full2 = copy.deepcopy(full)
        full2["accepted_findings"][0]["reason"] = "different owner reason"
        sp2 = f.directory / "p0-blocked-scope2.json"
        sp2.write_text(json.dumps(full2))
        sha2 = json.loads(f.approve_scope(sp2).stdout)["scope_sha256"]
        self.assertNotEqual(sha1, sha2, "accepted_findings must be bound into scope digest")

        sp.write_text(json.dumps(full))
        app = f.approve_scope(sp, confirm=sha1)
        self.assertEqual(app.returncode, 0, app.stdout + app.stderr)
        self.assertEqual(len(f.saved()["accepted_phase0_findings"]), 2)

        for row in f.saved()["scope"]["repos"]:
            run_git(f.workspace / row["repo"], "checkout", "-q", "-b", row["expected_branch"])
        script = json.dumps({"svc-a": {"turns": [{"write": {"src/a.txt": "A\n"}}]},
                             "svc-b": {"turns": [{"write": {"src/b.txt": "B\n"}}]}})
        run2 = f.run(FAKE_WS_SCRIPT_JSON=script)
        self.assertEqual(run2.returncode, 0, run2.stdout + run2.stderr)
        self.assertEqual(f.saved()["status"], "completed")
        exec_prompts = [p.read_text(encoding="utf-8") for p in f.state.rglob("prompt.txt")
                        if "repo-" in p.parent.name and "executor" in p.parent.name]
        rev_prompts = [p.read_text(encoding="utf-8") for p in f.state.rglob("prompt.txt")
                       if "reviews" in p.parts]
        self.assertTrue(any("owner accepts F-a reason" in t for t in exec_prompts),
                        "executor sees accepted Phase 0 findings as owner decision")
        self.assertTrue(any("owner accepts F-a reason" in t for t in rev_prompts),
                        "reviewers see accepted Phase 0 findings as owner decision")

    def test_a1_invalid_architect_output_plain_run_retries_fresh_and_keeps_accepted_lanes(self):
        f = self.f
        t1 = arch_t1(["svc-a"])
        lane_doc = self.discovery_doc([{"repo": "svc-a", "checks": ["check-a"]}], extra_not_required=["svc-b"],
                                      matrix_rows=[matrix_row("M-a", "svc-a")])
        bad_arch = {"decision": "approve", "findings": [dict(ARCH_FINDING, id="bad-p0")], "notes": []}
        good_arch = {"decision": "approve", "findings": [], "notes": [], "repo_resolutions": []}
        arch_seq = [t1, bad_arch, bad_arch, bad_arch, bad_arch, good_arch]
        run1 = f.run(FAKE_DISCOVERY_BY_LANE_JSON=json.dumps({
            "lane-0": [self._lane0(lane_doc)], "lane-1": [self._lane1(lane_doc)]}),
            FAKE_ARCHITECT_SEQUENCE_JSON=json.dumps(arch_seq))
        self.assertEqual(run1.returncode, 5, run1.stdout + run1.stderr)
        st1 = f.saved()
        self.assertEqual(st1["pending_owner_action"]["kind"], "phase0_blocked")
        self.assertEqual(st1["pending_owner_action"]["source"], "architect_protocol")
        disc_before = len(f.calls("discovery"))
        arch_before = len(f.calls("architect"))

        run2 = f.run(FAKE_DISCOVERY_BY_LANE_JSON=json.dumps({
            "lane-0": [self._lane0(lane_doc)], "lane-1": [self._lane1(lane_doc)]}),
            FAKE_ARCHITECT_SEQUENCE_JSON=json.dumps(arch_seq))
        self.assertEqual(run2.returncode, 5, run2.stdout + run2.stderr)
        st2 = f.saved()
        self.assertEqual(st2["pending_owner_action"]["kind"], "scope_approval",
                         f"plain run must retry invalid role with fresh allowance: {st2['pending_owner_action']}")
        self.assertEqual(len(f.calls("discovery")), disc_before,
                         "already accepted lane results are kept, not re-run")
        self.assertGreater(len(f.calls("architect")), arch_before)

    def _lane0(self, doc):
        lane = exact_lane("lane-0", "svc-a", "check-a", "M-1")
        return lane

    def _lane1(self, doc):
        return exact_lane("lane-1", "svc-b", "check-b", "M-2", disposition="not_required", n_examples=0,
                          examples=[])

    def test_a1_approval_not_offered_when_no_valid_map_exists(self):
        f = self.f
        self._reject_to_blocked()
        st_path = f.state / "state.json"
        st = json.loads(st_path.read_text())
        st["impact_map"] = None
        st_path.write_text(json.dumps(st))
        scope = {"repos": [{"repo": "svc-a", "checks": ["check-a"]}], "accepted_findings": []}
        sp = f.directory / "no-map-scope.json"
        sp.write_text(json.dumps(scope))
        dry = f.approve_scope(sp)
        self.assertEqual(dry.returncode, 2, "approval must not be offered when no valid map exists")


class CommitTitleAndArchitectTests(WsV011Case):
    def test_a4_approve_scope_and_phase0_output_refuse_forbidden_titles(self):
        f = self.f
        self.run_phase1(self.discovery_doc([{"repo": "svc-a", "checks": ["check-a"]}], extra_not_required=["svc-b"]))
        base = json.loads((f.state / "suggested-scope.json").read_text())
        st = f.saved()
        matrix_id = st["contract_matrix"][0]["id"]
        bad_titles = [
            "feat: managed by supervised-delivery update",
            f"feat: {matrix_id} update svc-a",
            f"feat: run {st['run_id']} update",
        ]
        for title in bad_titles:
            with self.subTest(title=title):
                doc = copy.deepcopy(base)
                doc["repos"][0]["commit_title"] = title
                sp = f.directory / "bad-title.json"
                sp.write_text(json.dumps(doc))
                dry = f.approve_scope(sp)
                self.assertEqual(dry.returncode, 2, f"approve-scope accepted bad title {title}: {dry.stderr}")

        lane = exact_lane("lane-0", "svc-a", "check-a", "R0")
        lane["repos"][0]["commit_title"] = "feat: use supervised-delivery here"
        with self.assertRaises(delivery.ContractError):
            delivery.validate_analyst_lane_output(
                lane, "lane-0", ["svc-a"], str(f.workspace), st["inventory"],
                f.contract["workspace_config"], {"check-a", "check-b"},
                st.get("spec_blocks") or [{"id": "B1"}])

    def test_a4_old_run_bad_title_stops_owner_with_command_never_executor_correction(self):
        f = self.f
        self.run_phase1(self.discovery_doc([{"repo": "svc-a", "checks": ["check-a"]}], extra_not_required=["svc-b"]))
        self.approve_scope(scope_mutator=lambda s: s["repos"][0].update(
            commit_title="feat: clean initial title", baseline_may_fail=list(s["repos"][0]["checks"])))
        matrix_id = f.saved()["contract_matrix"][0]["id"]
        st_path = f.state / "state.json"
        st = json.loads(st_path.read_text())
        st["scope"]["repos"][0]["commit_title"] = f"feat: {matrix_id} legacy title"
        st_path.write_text(json.dumps(st))

        run_git(f.repo_a, "checkout", "-q", "-b", "feature/example-task")
        run1 = f.run()
        self.assertEqual(run1.returncode, 5, run1.stdout + run1.stderr)
        st1 = f.saved()
        self.assertEqual(st1["pending_owner_action"]["kind"], "scope_commit_title_invalid")
        cmd = st1["pending_owner_action"].get("command") or ""
        self.assertIn("approve-scope", cmd)
        self.assertIn(str(f.state), cmd)
        self.assertEqual(len(f.calls("executor")), 0, "title problem must never spend executor turns")

        corrected = json.loads((f.state / "suggested-scope.json").read_text())
        corrected["confirmed_examples"] = True
        corrected["question_dispositions"] = []
        corrected["repos"][0]["commit_title"] = "feat: clean owner fixed title"
        corrected["repos"][0]["baseline_may_fail"] = list(corrected["repos"][0]["checks"])
        sp = f.directory / "fixed-title-scope.json"
        sp.write_text(json.dumps(corrected))
        dry = f.approve_scope(sp)
        self.assertEqual(dry.returncode, 0, dry.stdout + dry.stderr)
        app = f.approve_scope(sp, confirm=json.loads(dry.stdout)["scope_sha256"])
        self.assertEqual(app.returncode, 0, app.stdout + app.stderr)
        run2 = f.run(FAKE_WS_SCRIPT_JSON=json.dumps({"svc-a": {"turns": [{"write": {"src/a.txt": "A\n"}}]}}))
        self.assertEqual(run2.returncode, 0, run2.stdout + run2.stderr)
        rejected = [a for cp in f.saved()["checkpoints"] for a in cp["attempts"]
                    if a.get("decision") == "rejected"]
        self.assertFalse(any("commit title" in (a.get("correction") or "") for a in rejected),
                         "no executor correction is ever created for a commit title")


class ArchitectApproveFindingsTests(WsV011Case):
    def test_a10_validate_architect_review_approve_with_findings_is_error(self):
        finding = dict(ARCH_FINDING)
        self.assertIsNotNone(delivery.validate_architect_review(
            {"decision": "approve", "findings": [finding], "notes": []}))
        self.assertIsNone(delivery.validate_architect_review(
            {"decision": "approve", "findings": [], "notes": ["non-blocking remark"]}))
        self.assertIsNone(delivery.validate_architect_review(
            {"decision": "reject", "findings": [finding], "notes": []}))
        self.assertIsNotNone(delivery.validate_architect_turn2(
            {"decision": "approve", "findings": [finding], "notes": [], "repo_resolutions": []}, []))

    def test_a10_phase0_approve_with_findings_retries_protocol_then_accepts_clean(self):
        f = self.f
        bad = {"decision": "approve", "findings": [dict(ARCH_FINDING)], "notes": [], "repo_resolutions": []}
        good = {"decision": "approve", "findings": [], "notes": ["remark in notes"], "repo_resolutions": []}
        seq = [arch_t1(["svc-a", "svc-b"]), bad, good]
        run = f.run(FAKE_ARCHITECT_SEQUENCE_JSON=json.dumps(seq))
        self.assertEqual(run.returncode, 5, run.stdout + run.stderr)
        self.assertEqual(f.saved()["pending_owner_action"]["kind"], "scope_approval")
        prompts = sorted(f.state.glob("architect/turn-*/prompt.txt"))
        self.assertGreaterEqual(len(prompts), 3)
        retry_prompt = prompts[-1].read_text(encoding="utf-8")
        self.assertIn("PROTOCOL", retry_prompt)
        self.assertIn("approve", retry_prompt)


class ExampleCorrectionsReturnTests(WsV011Case):
    def _to_scope_approval(self):
        lane0 = exact_lane("lane-0", "svc-a", "check-a", "R0",
                           examples=[{"inputs": {"n": i}, "expected": f"OLD-EXPECTED-{i}",
                                      "reasoning": "spec step", "spec_block": "B1", "matrix_row": "R0"}
                                     for i in range(1, 4)])
        lane1 = exact_lane("lane-1", "svc-b", "check-b", "R1", disposition="not_required", n_examples=0,
                           examples=[])
        run = self.f.run(FAKE_DISCOVERY_BY_LANE_JSON=json.dumps({"lane-0": [lane0], "lane-1": [lane1]}))
        self.assertEqual(run.returncode, 5, run.stdout + run.stderr)
        self.assertEqual(self.f.saved()["pending_owner_action"]["kind"], "scope_approval")
        ex1_id = self.f.saved()["phase0_examples"][0]["id"]
        return ex1_id, {"lane-0": [lane0], "lane-1": [lane1]}

    def _return(self, doc):
        f = self.f
        nf = f.directory / "example-return.json"
        nf.write_text(json.dumps(doc), encoding="utf-8")
        proc, dry = self.cli_json(["return-phase0", "--state-dir", str(f.state), "--file", str(nf), "--dry-run"])
        self.assertEqual(proc.returncode, 0, proc.stdout + proc.stderr)
        proc2, applied = self.cli_json(["return-phase0", "--state-dir", str(f.state), "--file", str(nf),
                                    "--confirm-return-sha256", dry["return_sha256"]])
        self.assertEqual(proc2.returncode, 0, proc2.stdout + proc2.stderr)
        self.assertTrue(applied["applied"])

    def test_a17_example_correction_cannot_be_ignored_by_no_change_and_stays_unconfirmed(self):
        f = self.f
        ex_id, _ = self._to_scope_approval()
        self._return({"example_corrections": [{"id": ex_id, "expected": "NEW-OWNER-EXPECTED-99"}]})
        seq = [
            {"decision": "accept", "digest": "$DIGEST", "reasons": "initial"},
            {"decision": "no_change", "reasons": "chief tries to ignore example correction"},
            {"decision": "accept", "digest": "$DIGEST", "reasons": "accepts owner example correction"},
        ]
        run = f.run(FAKE_CHIEF_SEQUENCE_JSON=json.dumps(seq))
        self.assertEqual(run.returncode, 5, run.stdout + run.stderr)
        st = f.saved()
        self.assertEqual(st["pending_owner_action"]["kind"], "scope_approval", st["pending_owner_action"])
        ex = next(e for e in st["phase0_examples"] if e["id"] == ex_id)
        self.assertEqual(ex["expected"], "NEW-OWNER-EXPECTED-99")
        self.assertFalse(ex["confirmed"], "corrected example stays unconfirmed until owner confirms scope")
        chief_prompts = [p.read_text(encoding="utf-8") for p in sorted(f.state.glob("chief/turn-*/prompt.txt"))]
        self.assertTrue(any("NEW-OWNER-EXPECTED-99" in p for p in chief_prompts))

    def test_a17_chief_disagreement_shows_correction_and_reason_first_and_unconfirmed(self):
        f = self.f
        ex_id, by_lane = self._to_scope_approval()
        self._return({"example_corrections": [{"id": ex_id, "expected": "DISPUTED-EXPECTED-55"}]})
        seq = [
            {"decision": "accept", "digest": "$DIGEST", "reasons": "initial"},
            {"decision": "reject", "correction": "Keep map but note disagreement",
             "reasons": "CHIEF_DISAGREES_REASON_SENTINEL: owner expected contradicts rule",
             "lanes": ["lane-0"]},
            {"decision": "accept", "digest": "$DIGEST", "reasons": "final chief decision"},
        ]
        run = f.run(FAKE_CHIEF_SEQUENCE_JSON=json.dumps(seq),
                    FAKE_DISCOVERY_BY_LANE_JSON=json.dumps(by_lane))
        self.assertEqual(run.returncode, 5, run.stdout + run.stderr)
        st = f.saved()
        self.assertEqual(st["pending_owner_action"]["kind"], "scope_approval", st["pending_owner_action"])
        brief = pathlib.Path(st["pending_owner_action"]["brief_path"]).read_text(encoding="utf-8")
        self.assertIn("DISPUTED-EXPECTED-55", brief)
        self.assertIn("CHIEF_DISAGREES_REASON_SENTINEL", brief)
        self.assertLess(brief.index("CHIEF_DISAGREES_REASON_SENTINEL"),
                        brief.index("## Repositories in and out of scope"),
                        "correction and chief disagreement reason appear in decisions before tables")
        ex = next(e for e in st["phase0_examples"] if e["id"] == ex_id)
        self.assertEqual(ex["expected"], "DISPUTED-EXPECTED-55", "example stays changed by owner correction")
        self.assertFalse(ex["confirmed"])


if __name__ == "__main__":
    unittest.main()


class BriefA23Tests(unittest.TestCase):
    def test_a23_readable_sections_order_no_json_and_escaped_cells(self):
        info = {
            "task": "Deliver rule X\nacross services",
            "impact_map": {"repos": [
                {"repo": "svc-a", "disposition": "change", "reason": "uses | pipe\nand newline",
                 "checks": ["gen-svc-a-go-12345678"], "depends_on": []},
                {"repo": "svc-b", "disposition": "change", "reason": "second repo",
                 "checks": [], "depends_on": ["svc-a"]}],
                "unmatched_check_repos": ["svc-b"]},
            "matrix": [{"id": "M1", "field_case": "limit | boundary", "formula_guard": "cap at 100",
                        "expected": "100 items", "spec_ref": "B1"}],
            "examples": [{"id": "EX-1", "confirmed": True, "inputs": {"count": 5, "mode": "fast"},
                          "expected": {"value": 10}, "reasoning": "5 times 2"}],
            "not_implemented_blocks": [{"block_id": "B9", "source": "spec.md", "lines": [10, 12],
                                        "text": "Future mode stays out"}],
            "gaps_detail": [{"id": "G1", "question": "Which rounding?", "options": ["floor", "ceil"]}],
            "checks_map": {"gen-svc-a-go-12345678": {"id": "gen-svc-a-go-12345678",
                                                     "command": ["go", "test", "./..."], "generated": True}},
            "chief_conclusion": "Ready after answers", "architect_history": [
                {"round": 1, "kind": "map_review", "decision": "reject",
                 "findings": [{"severity": "P1", "repo": "svc-a", "problem": "Missing case",
                               "evidence": "src/a.py:1", "required_change": "Add rule"}],
                 "repo_resolutions": []}],
        }
        text = delivery.render_phase0_brief(info)
        self.assertNotIn("```json", text)
        self.assertNotIn('{"', text)
        heads = ["## Summary", "## Decisions needed from the owner",
                 "## Repositories in and out of scope", "## Contract matrix rules",
                 "## Worked examples", "## What will not be implemented",
                 "## Architect findings and their resolution", "## Linked JSON files"]
        positions = [text.index(h) for h in heads]
        self.assertEqual(positions, sorted(positions), heads)
        summary_block = text.split("## Summary\n", 1)[1].split("## Decisions needed", 1)[0].strip().splitlines()
        self.assertLessEqual(len(summary_block), 10)
        self.assertIn("uses \\| pipe and newline", text)
        self.assertIn("limit \\| boundary", text)
        self.assertIn("go test ./...", text)
        self.assertIn("gen-svc-a-go-12345678", text)
        self.assertIn("svc-b: no declared check", text)
        self.assertIn("count=5", text)
        self.assertIn("value=10", text)
        self.assertIn("Future mode stays out", text)
        self.assertIn("[impact-map.json](impact-map.json)", text)


class ReadOnlyProcessResultTests(WsV011Case):
    def test_oserror_after_process_keeps_real_result_for_ws_roles_and_codex_lane(self):
        f = self.f
        cases = [("ws_architect", "ws", "architect"),
                 ("ws_chief", "ws", "chief"),
                 ("codex_lane", "lane", None)]
        for label, owner_kind, role in cases:
            with self.subTest(case=label), unittest.mock.patch.dict(os.environ, f.env()):
                state_dir = str(f.directory / f"state-{label}")
                owner = delivery.WorkspaceDelivery(str(f.contract_path), state_dir)
                owner.confirmed_sha256 = owner.contract_sha256
                owner.initialize()
                expected = {}

                def capture_run(command, cwd, stdout_path, stderr_path, timeout, **kwargs):
                    expected["argv"] = list(command)
                    out = {"exit_code": 7, "duration_seconds": 12.5, "timed_out": False}
                    if kwargs.get("aux_path"):
                        out["aux_output"] = b"{}"
                    return out

                real_secure_write = sd_files.secure_write

                def fail_last_message_write(path, text):
                    if os.path.basename(path) == "last-message.txt":
                        raise OSError("simulated last-message write failure")
                    return real_secure_write(path, text)

                with unittest.mock.patch.object(sd_process, "run_process", side_effect=capture_run), \
                        unittest.mock.patch.object(sd_files, "secure_write", side_effect=fail_last_message_write):
                    if owner_kind == "lane":
                        lane_spec = owner.contract["discovery"]
                        self.assertEqual(lane_spec.get("cli"), "codex")
                        directory = os.path.join(owner.state_dir, "discovery", "turn-0001-lane-0")
                        plan = sd_read_only.prepare_read_only_call(
                            lane_spec, "codex", directory, os.path.relpath(directory, owner.state_dir),
                            owner.state_dir, owner.workspace_root, "lane prompt", "discovery",
                            None, None, None, 3600, owner.remaining_seconds, compute_timeout_now=True)
                        _plan, recorded, _sid, _text, _err = owner._run_one_analyst_lane(plan)
                        intent = None
                    else:
                        if role == "architect":
                            result, error = owner.architect_turn("architect prompt")
                        else:
                            owner.contract["controller"] = dict(owner.contract["controller"], cli="codex")
                            result, error = owner.chief_phase0_turn("chief prompt")
                        self.assertIsNone(result)
                        self.assertIsNotNone(error)
                        turn_dir = pathlib.Path(owner.state_dir) / role / "turn-0001"
                        recorded = json.loads((turn_dir / "process.json").read_text(encoding="utf-8"))
                        rel_turn = os.path.relpath(str(turn_dir), owner.state_dir)
                        intent = next(i for i in owner.state["intents"] if i["directory"] == rel_turn)

                self.assertEqual(recorded["exit_code"], 7)
                self.assertEqual(recorded["duration_seconds"], 12.5)
                self.assertEqual(recorded["argv"], expected["argv"])
                if intent is not None:
                    self.assertEqual(intent["exit_code"], 7)
                    self.assertEqual(intent["argv"], expected["argv"])
