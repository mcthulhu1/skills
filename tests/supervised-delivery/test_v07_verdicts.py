"""Offline tests for v2 reviewer verdict contract, protocol retries and owner stop."""
import copy
import hashlib
import json
import os
import subprocess
import sys
import unittest
import unittest.mock

from test_multimodel import configure_kimi_reviewer, configure_pi, refresh_actions
from test_supervised_delivery import LAUNCHER, Fixture, delivery


def v2_finding(fid="f1", severity="P1", kind=None, caused_by=None):
    item = {"id": fid, "severity": severity, "spec_ref": "M1", "file": "result.txt:1",
            "scenario": "input", "expected": "expected", "actual": "actual",
            "minimal_fix": "minimal fix"}
    if kind is not None:
        item["kind"] = kind
    if caused_by is not None:
        item["caused_by"] = caused_by
    return item


def v2_verdict(checkpoint=1, attempt=1, digest="a" * 64, verdict="pass", findings=None,
               notes=None, missing=None, observations=None):
    return {"checkpoint": checkpoint, "attempt": attempt, "evidence_sha256": digest,
            "verdict": verdict, "summary": "verdict summary", "findings": findings or [],
            "notes": notes if notes is not None else [],
            "missing_evidence": missing if missing is not None else [],
            "observations": observations if observations is not None else
            [{"reference": "check:content", "detail": "checked content"}]}


class VerdictV2NormalizerTest(unittest.TestCase):
    def test_schema_and_normalizer_rules(self):
        schema = delivery.reviewer_verdict_schema(2)
        self.assertEqual(schema["additionalProperties"], False)
        self.assertEqual(len(schema["required"]), 9)
        self.assertEqual(set(schema["properties"]["verdict"]["enum"]), {"pass", "reject", "needs_evidence"})
        legacy_schema = delivery.reviewer_verdict_schema()
        self.assertEqual(legacy_schema["required"], ["checkpoint", "attempt", "evidence_sha256", "verdict",
                                                     "summary", "findings", "observations"])
        refs = ["check:content", "artifact:result.txt", "file:result.txt"]
        digest = "a" * 64

        demoted = delivery.normalize_v2_verdict(
            v2_verdict(digest=digest, findings=[v2_finding("p2a", "P2")], notes=["existing"]), 1, 1, digest, refs)
        self.assertEqual(demoted["findings"], [])
        self.assertEqual(demoted["notes"], ["existing", "p2a (M1): minimal fix [result.txt:1]"])
        self.assertEqual(demoted["verdict"], "pass")

        with self.assertRaises(delivery.DeliveryError):
            delivery.normalize_v2_verdict(v2_verdict(digest=digest, findings=[v2_finding(severity="P1")]),
                                          1, 1, digest, refs)
        many = delivery.normalize_v2_verdict(
            v2_verdict(digest=digest, verdict="reject",
                       findings=[v2_finding(f"f{i}") for i in range(8)], observations=[]),
            1, 1, digest, refs)
        self.assertEqual(len(many["findings"]), 8)
        with self.assertRaises(delivery.DeliveryError):
            delivery.normalize_v2_verdict(v2_verdict(digest=digest, observations=[]), 1, 1, digest, refs)
        bad_extra = v2_verdict(digest=digest)
        bad_extra["extra"] = 1
        with self.assertRaises(delivery.DeliveryError):
            delivery.normalize_v2_verdict(bad_extra, 1, 1, digest, refs)
        with self.assertRaises(delivery.DeliveryError):
            delivery.normalize_v2_verdict(v2_verdict(digest=digest, findings=[v2_finding(severity="P1")]),
                                          2, 1, digest, refs)
        bad_ref = v2_verdict(digest=digest, observations=[{"reference": "file:nope.py", "detail": "x"}])
        with self.assertRaises(delivery.DeliveryError):
            delivery.normalize_v2_verdict(bad_ref, 1, 1, digest, refs)

        with self.assertRaises(delivery.DeliveryError):
            delivery.normalize_v2_verdict(
                v2_verdict(digest=digest, verdict="reject",
                           findings=[v2_finding(kind="fix_regression")]), 1, 1, digest, refs)
        ok_reg = delivery.normalize_v2_verdict(
            v2_verdict(digest=digest, verdict="reject",
                       findings=[v2_finding(kind="fix_regression", caused_by="src/a.py:10")]),
            1, 1, digest, refs)
        self.assertEqual(ok_reg["findings"][0]["caused_by"], "src/a.py:10")
        p2_reg = delivery.normalize_v2_verdict(
            v2_verdict(digest=digest, findings=[v2_finding("p2r", "P2", kind="fix_regression")]),
            1, 1, digest, refs)
        self.assertEqual(p2_reg["findings"], [])

        missing_ok = delivery.normalize_v2_verdict(
            v2_verdict(digest=digest, verdict="needs_evidence",
                       missing=[{"path": "a.py", "reason": "need full body"}], observations=[]),
            1, 1, digest, refs)
        self.assertEqual(missing_ok["verdict"], "needs_evidence")
        with self.assertRaises(delivery.DeliveryError):
            delivery.normalize_v2_verdict(
                v2_verdict(digest=digest, verdict="needs_evidence", missing=[]), 1, 1, digest, refs)

    def test_validator_v1_branch_unchanged_and_observation_reference_sets(self):
        with unittest.mock.patch.dict(os.environ, {"SUPERVISED_DELIVERY_OFFLINE_FAKE": "1"}):
            fixture = Fixture()
            try:
                os.makedirs(fixture.state / "workspace", exist_ok=True)
                (fixture.state / "workspace" / "existing.txt").write_text("unchanged\n")
                (fixture.state / "workspace" / "result.txt").write_text("done\n")
                link = fixture.state / "workspace" / "link.txt"
                link.symlink_to(fixture.state / "workspace" / "existing.txt")
                instance = object.__new__(delivery.Delivery)
                instance.repository = str(fixture.state / "workspace")
                instance.state_dir = str(fixture.state)
                instance.state = {"policies": {"verdict_format": 2}}
                evidence = {"checks": [{"id": "content"}], "artifacts": [{"path": "result.txt"}],
                            "changed_paths": [{"path": "result.txt"}],
                            "review_bundle": {"path": "bundle.json"}}
                instance.state["review_bundle_payloads"] = {"bundle.json": {
                    "changed_files": [{"path": "result.txt", "content_status": "included"}],
                    "required_artifacts": [{"path": "result.txt", "content_status": "included"}],
                    "context_sources": [{"path": "spec.txt", "content_status": "oversized"},
                                        {"path": "ctx.txt", "content_status": "included"}],
                }}
                interactive_refs = instance.observation_reference_set(evidence, "interactive")
                one_shot_refs = instance.observation_reference_set(evidence, "one_shot")
                self.assertEqual(interactive_refs, sorted(interactive_refs))
                self.assertIn("file:existing.txt", interactive_refs)
                self.assertNotIn("file:link.txt", interactive_refs)
                self.assertNotIn("file:existing.txt", one_shot_refs)
                self.assertIn("file:result.txt", one_shot_refs)
                self.assertIn("file:ctx.txt", one_shot_refs)
                self.assertNotIn("file:spec.txt", one_shot_refs)
                for mode, refs in (("interactive", interactive_refs), ("one_shot", one_shot_refs)):
                    for ref in refs:
                        instance.validate_reviewer_verdict(
                            v2_verdict(observations=[{"reference": ref, "detail": "ok"}]),
                            evidence, {"number": 1}, 1, "a" * 64, mode)

                instance.state["policies"]["verdict_format"] = 1
                v1_candidate = {"checkpoint": 1, "attempt": 1, "evidence_sha256": "a" * 64,
                                "verdict": "pass", "summary": "ok", "findings": [],
                                "observations": [{"reference": "check:content", "detail": "ok"}]}
                instance.validate_reviewer_verdict(v1_candidate, evidence, {"number": 1}, 1, "a" * 64)
                with self.assertRaises(delivery.DeliveryError):
                    instance.validate_reviewer_verdict(
                        dict(v1_candidate, observations=[{"reference": "file:existing.txt", "detail": "x"}]),
                        evidence, {"number": 1}, 1, "a" * 64)
            finally:
                fixture.close()


class ProtocolRetryEngineTest(unittest.TestCase):
    def setUp(self):
        fake_mode = unittest.mock.patch.dict(os.environ, {"SUPERVISED_DELIVERY_OFFLINE_FAKE": "1"})
        fake_mode.start()
        self.addCleanup(fake_mode.stop)

    def make_fixture(self):
        fixture = Fixture()
        self.addCleanup(fixture.close)
        return fixture

    def test_invalid_ref_retries_fresh_process_and_never_resumes_executor(self):
        fixture = self.make_fixture()
        result = fixture.run(FAKE_START_CORRECT="1",
                             FAKE_REVIEWER_SEQUENCE_JSON=json.dumps(["invalid_ref", "pass"]))
        self.assertEqual(result.returncode, 0, result.stdout + result.stderr)
        self.assertEqual(len(fixture.calls("reviewer")), 2)
        self.assertEqual(len(fixture.calls("executor")), 1)
        state = fixture.saved()
        self.assertEqual(state["status"], "completed")
        self.assertTrue(all(a["decision"] == "accepted" for a in state["checkpoints"][0]["attempts"]))
        reviews_dirs = sorted((fixture.state / "checkpoints" / "0001" / "attempt-01" / "reviews").glob("fresh-turn-*"))
        self.assertEqual(len(reviews_dirs), 2)
        self.assertIn("PROTOCOL RETRY FEEDBACK", (reviews_dirs[1] / "prompt.txt").read_text())
        self.assertIn("ALLOWED OBSERVATION REFERENCES", (reviews_dirs[0] / "prompt.txt").read_text())
        thread_ids = [d.joinpath("process.json").read_text() for d in reviews_dirs]
        self.assertNotEqual(json.loads(thread_ids[0])["thread_id"], json.loads(thread_ids[1])["thread_id"])

    def test_all_three_adapters_share_v2_rules_and_legacy_insufficient_text(self):
        for adapter in ("codex", "kimi", "pi"):
            for seq in (["bad_json", "pass"], ["insufficient_plain", "pass"], ["needs_evidence", "pass"]):
                fixture = self.make_fixture()
                reviewer = fixture.contract["reviewers"][0]
                if adapter == "kimi":
                    configure_kimi_reviewer(fixture)
                elif adapter == "pi":
                    configure_pi(fixture, reviewer, "reviewer", "pi-reviewer-home", "max")
                refresh_actions(fixture)
                result = fixture.run(FAKE_START_CORRECT="1", FAKE_REVIEWER_SEQUENCE_JSON=json.dumps(seq))
                self.assertEqual(result.returncode, 0, adapter + result.stdout + result.stderr)
                self.assertEqual(len(fixture.calls("reviewer")), 2, adapter + str(seq))
                self.assertEqual(len(fixture.calls("executor")), 1, adapter + str(seq))

    def test_persistent_invalid_max_calls_2_protocol_owner_stop_and_resolve_cli_resume(self):
        fixture = self.make_fixture()
        fixture.contract["reviewers"][0]["max_calls"] = 2
        seq = ["bad_json", "pass_with_p1", "extra_key", "pass"]
        result = fixture.run(FAKE_START_CORRECT="1", FAKE_REVIEWER_SEQUENCE_JSON=json.dumps(seq))
        self.assertEqual(result.returncode, 5, result.stdout + result.stderr)
        state = fixture.saved()
        self.assertEqual(state["status"], "awaiting_owner")
        self.assertEqual(state["phase"], "awaiting_owner")
        self.assertEqual(state["pending_owner_action"]["kind"], "reviewer_protocol_failed")
        self.assertEqual(state["reviewer_calls"], 3)
        self.assertEqual(len(fixture.calls("reviewer")), 3)
        self.assertEqual(len(fixture.calls("executor")), 1)
        self.assertEqual(state["checkpoints"][0]["attempts"], [])
        self.assertNotEqual(state["status"], "blocked_budget")

        resolved = subprocess.run(
            [sys.executable, str(LAUNCHER), "resolve-review-block", "--state-dir", str(fixture.state), "--json"],
            env=fixture.environment(), capture_output=True, text=True, timeout=60)
        self.assertEqual(resolved.returncode, 0, resolved.stdout + resolved.stderr)
        self.assertEqual(json.loads(resolved.stdout)["status"], "ready")
        resumed = fixture.run(FAKE_START_CORRECT="1", FAKE_REVIEWER_SEQUENCE_JSON=json.dumps(seq))
        self.assertEqual(resumed.returncode, 0, resumed.stdout + resumed.stderr)
        self.assertEqual(fixture.saved()["status"], "completed")

    def test_needs_evidence_one_shot_escalates_to_interactive_and_keeps_other_reviewer_hash(self):
        fixture = self.make_fixture()
        first = fixture.contract["reviewers"][0]
        first["id"] = "r1"
        first["review_mode"] = "one_shot"
        second = copy.deepcopy(first)
        second["id"] = "r2"
        second["home"] = str(fixture.directory / "reviewer-r2-home")
        fixture.contract["reviewers"] = [first, second]
        refresh_actions(fixture)
        seq = {"r1": ["pass"], "r2": ["needs_evidence", "pass"]}
        result = fixture.run(FAKE_START_CORRECT="1", FAKE_REVIEWER_SEQUENCE_JSON=json.dumps(seq))
        self.assertEqual(result.returncode, 0, result.stdout + result.stderr)
        self.assertEqual(len(fixture.calls("executor")), 1)
        state = fixture.saved()
        self.assertEqual(state["reviewer_calls"], 3)
        r2_dirs = sorted((fixture.state / "checkpoints" / "0001" / "attempt-01" / "reviews").glob("r2-turn-*"))
        self.assertEqual(len(r2_dirs), 2)
        first_process = json.loads((r2_dirs[0] / "process.json").read_text())
        second_process = json.loads((r2_dirs[1] / "process.json").read_text())
        self.assertIn("--disable", first_process["argv"])
        self.assertNotIn("--disable", second_process["argv"])
        final_evidence = json.loads((fixture.state / state["current_evidence"]).read_text())
        self.assertEqual([r["verdict"]["verdict"] for r in final_evidence["reviews"]], ["pass", "pass"])
        self.assertEqual(final_evidence["reviews"][0]["verdict"]["evidence_sha256"],
                         final_evidence["reviews"][1]["verdict"]["evidence_sha256"])

    def test_interactive_needs_evidence_exhaustion_stops_evidence_blocked(self):
        fixture = self.make_fixture()
        result = fixture.run(
            FAKE_START_CORRECT="1",
            FAKE_REVIEWER_SEQUENCE_JSON=json.dumps(["needs_evidence", "needs_evidence", "needs_evidence"]))
        self.assertEqual(result.returncode, 5, result.stdout + result.stderr)
        state = fixture.saved()
        self.assertEqual(state["pending_owner_action"]["kind"], "reviewer_evidence_blocked")
        self.assertTrue(state["pending_owner_action"]["missing_evidence"])
        self.assertEqual(state["reviewer_calls"], 3)
        self.assertEqual(state["checkpoints"][0]["attempts"], [])
        self.assertEqual(len(fixture.calls("executor")), 1)

    def test_crash_after_failed_review_before_retry_never_duplicates_paid_call(self):
        fixture = self.make_fixture()
        real_review_turn = delivery.Delivery.review_turn
        crashed = [False]

        def crash_on_first_retry(instance, reviewer, checkpoint, attempt, evidence_path, **kwargs):
            if kwargs.get("force_new") and not crashed[0]:
                crashed[0] = True
                raise KeyboardInterrupt()
            return real_review_turn(instance, reviewer, checkpoint, attempt, evidence_path, **kwargs)

        seq = json.dumps(["bad_json", "pass"])
        with unittest.mock.patch.dict(os.environ, fixture.environment(
                FAKE_START_CORRECT="1", FAKE_REVIEWER_SEQUENCE_JSON=seq)):
            with unittest.mock.patch.object(delivery.Delivery, "review_turn",
                                            side_effect=crash_on_first_retry, autospec=True):
                with self.assertRaises(delivery.Interrupted):
                    fixture.run_in_process(FAKE_START_CORRECT="1", FAKE_REVIEWER_SEQUENCE_JSON=seq)
        self.assertTrue(crashed[0])
        self.assertEqual(len(fixture.calls("reviewer")), 1)
        self.assertEqual(fixture.saved()["active_attempt"]["protocol_retries"]["fresh"], 1)

        resumed = fixture.run(FAKE_START_CORRECT="1", FAKE_REVIEWER_SEQUENCE_JSON=seq)
        self.assertEqual(resumed.returncode, 0, resumed.stdout + resumed.stderr)
        self.assertEqual(len(fixture.calls("reviewer")), 2)
        self.assertEqual(fixture.saved()["status"], "completed")

    def test_v1_policy_keeps_legacy_review_loop_without_protocol_retries(self):
        fixture = self.make_fixture()
        fixture.contract["verdict_format"] = 1
        fixture.contract["budgets"]["reviewer_calls"] = 1
        result = fixture.run(FAKE_START_CORRECT="1", FAKE_REVIEWER_MODE="invalid-ref")
        self.assertEqual(result.returncode, 5, result.stdout + result.stderr)
        state = fixture.saved()
        self.assertEqual(state["policies"]["verdict_format"], 1)
        self.assertEqual(state["reviewer_calls"], 1)
        self.assertEqual(len(fixture.calls("reviewer")), 1)
        self.assertEqual(state["checkpoints"][0]["attempts"][0]["decision"], "rejected")


if __name__ == "__main__":
    unittest.main()
