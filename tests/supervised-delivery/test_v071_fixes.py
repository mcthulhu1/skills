"""Regression tests for v0.7.1 review fixes (P1/P2 from SD-Review)."""
import builtins
import copy
import inspect
import json
import os
import pathlib
import subprocess
import sys
import unittest
import unittest.mock

from test_multimodel import configure_pi, refresh_actions
from test_supervised_delivery import LAUNCHER, PLUGIN, Fixture, delivery
import test_v07_hygiene as hygiene


MATRIX_M1 = {"id": "M1", "spec_ref": "S1", "field_case": "amount", "input_units_null": "null rejected",
             "formula_guard": "amount >= 1000", "expected": "rate 0.05", "test_spec": "999 -> E"}
MATRIX_M2 = {"id": "M2", "spec_ref": "S2", "field_case": "flag", "input_units_null": "missing -> false",
             "formula_guard": "none when false", "expected": "pass-through", "test_spec": "missing -> ok"}


class PatchVerdictRedactionTest(unittest.TestCase):
    def setUp(self):
        fake_mode = unittest.mock.patch.dict(os.environ, {"SUPERVISED_DELIVERY_OFFLINE_FAKE": "1"})
        fake_mode.start()
        self.addCleanup(fake_mode.stop)

    def test_codex_insufficient_secret_redacted_in_state_report_and_process(self):
        fixture = Fixture()
        self.addCleanup(fixture.close)
        marker = "sk-liveCanaryCred9876543210XYZ"
        seq = json.dumps(["insufficient_secret", "insufficient_secret", "insufficient_secret"])
        result = fixture.run(FAKE_START_CORRECT="1", FAKE_REVIEWER_SEQUENCE_JSON=seq)
        self.assertEqual(result.returncode, 5, result.stdout + result.stderr)
        state = fixture.saved()
        self.assertEqual(state["status"], "awaiting_owner")
        self.assertEqual(state["pending_owner_action"]["kind"], "reviewer_evidence_blocked")
        self.assertEqual(state["reviewer_calls"], 3)
        state_text = (fixture.state / "state.json").read_text()
        report_path = fixture.state / "report.md"
        report_text = report_path.read_text() if report_path.exists() else ""
        self.assertNotIn(marker, state_text)
        self.assertNotIn(marker, report_text)
        self.assertIn("insufficient_evidence: need credential [REDACTED]", state_text)
        procs = list(fixture.state.glob("checkpoints/*/*/reviews/*/process.json"))
        self.assertEqual(len(procs), 3)
        for path in procs:
            self.assertNotIn(marker, path.read_text(), str(path))
            proc = json.loads(path.read_text())
            self.assertEqual(proc["verdict"]["summary"], "insufficient_evidence: need credential [REDACTED]")


class PatchPiOneShotPromptTest(unittest.TestCase):
    def setUp(self):
        fake_mode = unittest.mock.patch.dict(os.environ, {"SUPERVISED_DELIVERY_OFFLINE_FAKE": "1"})
        fake_mode.start()
        self.addCleanup(fake_mode.stop)

    def test_pi_oneshot_large_prompt_delivered_via_stdin_not_file_stub(self):
        fixture = Fixture()
        self.addCleanup(fixture.close)
        spec_file = fixture.directory / "spec-large.md"
        spec_file.write_text("Rule S1: result.txt must contain done.\n" + ("Spec detail row.\n" * 2000))
        self.assertGreater(spec_file.stat().st_size, 32 * 1024)
        fixture.contract["spec_paths"] = [str(spec_file)]
        reviewer = fixture.contract["reviewers"][0]
        configure_pi(fixture, reviewer, "reviewer", "pi-reviewer-home", "max")
        reviewer["review_mode"] = "one_shot"
        refresh_actions(fixture)
        result = fixture.run(FAKE_START_CORRECT="1")
        self.assertEqual(result.returncode, 0, result.stdout + result.stderr)
        self.assertEqual(fixture.saved()["reviewer_calls"], 1)
        proc_path = next(fixture.state.glob("checkpoints/*/*/reviews/*/process.json"))
        proc = json.loads(proc_path.read_text())
        argv = proc["argv"]
        self.assertIn("--no-tools", argv)
        self.assertNotIn("--", argv)
        self.assertFalse(argv[-1].startswith("Read the complete"), argv[-1][:120])


class PatchOneShotObservationRefsTest(unittest.TestCase):
    def setUp(self):
        fake_mode = unittest.mock.patch.dict(os.environ, {"SUPERVISED_DELIVERY_OFFLINE_FAKE": "1"})
        fake_mode.start()
        self.addCleanup(fake_mode.stop)

    def test_oneshot_prompt_and_validator_accept_included_context_source_ref(self):
        fixture = Fixture()
        self.addCleanup(fixture.close)
        fixture.contract["review_context"] = {"paths": ["existing.txt"]}
        reviewer = fixture.contract["reviewers"][0]
        configure_pi(fixture, reviewer, "reviewer", "pi-reviewer-home", "max")
        reviewer["review_mode"] = "one_shot"
        refresh_actions(fixture)
        result = fixture.run(FAKE_START_CORRECT="1", FAKE_REVIEWER_FORCE_REF="file:existing.txt")
        self.assertEqual(result.returncode, 0, result.stdout + result.stderr)
        state = fixture.saved()
        self.assertEqual(state["status"], "completed")
        self.assertEqual(state["reviewer_calls"], 1)
        prompt_text = next(fixture.state.glob("checkpoints/*/*/reviews/*/prompt.txt")).read_text()
        self.assertIn("file:existing.txt", prompt_text.split("ALLOWED OBSERVATION REFERENCES", 1)[1])
        ev = json.loads((fixture.state / state["current_evidence"]).read_text())
        refs = ev["reviews"][0]["verdict"]["observations"]
        self.assertEqual(refs[0]["reference"], "file:existing.txt")


class PatchDeterministicCorrectionByteBoundTest(unittest.TestCase):
    def test_multibyte_logs_stay_under_32kib_and_keep_all_cause_ids(self):
        instance = object.__new__(delivery.Delivery)
        import tempfile
        with tempfile.TemporaryDirectory(prefix="sd-corr-bytes-") as td:
            instance.state_dir = td
            active = {"number": 1, "executor_failure": None, "artifacts": [], "required_change_failures": [],
                      "checks": []}
            for i in range(4):
                (pathlib.Path(td) / f"out{i}.log").write_text("CAUSE_MARKER_" + str(i) + "\n" + "é" * 4000 + "\n",
                                                             encoding="utf-8")
                active["checks"].append({"id": f"check-{i}", "exit_code": 1,
                                         "stdout": f"out{i}.log", "stderr": f"out{i}.log"})
            corr = instance.build_deterministic_correction(active, {"rollout_identity": {"status": "verified"}})
        raw = corr.encode("utf-8")
        self.assertLess(len(raw), 32 * 1024)
        for i in range(4):
            self.assertIn(f"check-{i}", corr)


class PatchResolveReviewBlockTest(unittest.TestCase):
    def test_resolve_review_block_on_string_owner_action_fails_cleanly(self):
        fixture = Fixture()
        self.addCleanup(fixture.close)
        with unittest.mock.patch.dict(os.environ, {"SUPERVISED_DELIVERY_OFFLINE_FAKE": "1"}):
            result = fixture.run(FAKE_PLAN_DECISION_JSON=json.dumps(
                {"action": "needs_authorization", "required_action": "deploy something"}))
            self.assertEqual(result.returncode, 5, result.stdout + result.stderr)
            env = fixture.environment()
        cli = subprocess.run(
            [sys.executable, "-B", str(LAUNCHER), "resolve-review-block",
             "--state-dir", str(fixture.state), "--json"],
            env=env, capture_output=True, text=True, timeout=60)
        self.assertEqual(cli.returncode, 2, cli.stdout + cli.stderr)
        self.assertNotIn("Traceback", cli.stderr)
        self.assertIn("no reviewer protocol or evidence block awaits owner resolution", cli.stderr)
        state = json.loads((fixture.state / "state.json").read_text())
        self.assertEqual(state["phase"], "awaiting_owner")
        self.assertEqual(state["pending_owner_action"], "deploy something")


class PatchMatrixAndHygieneAndVersionTest(unittest.TestCase):
    def test_matrix_rows_union_with_stored_and_merge_preserves_rows(self):
        fixture = None
        with unittest.mock.patch.dict(os.environ, {"SUPERVISED_DELIVERY_OFFLINE_FAKE": "1"}):
            fixture = Fixture()
            try:
                contract = delivery.validate_contract(copy.deepcopy(fixture.contract))
            finally:
                fixture.close()
        instance = object.__new__(delivery.Delivery)
        instance.contract = contract
        instance.baseline = {}
        instance.state = {"policies": {"verdict_format": 2}, "contract_matrix": [copy.deepcopy(MATRIX_M1)]}
        decision = {"action": "execute", "checkpoint": "m2", "instruction": "implement M2", "final": True,
                    "checks": ["content"], "artifacts": ["result.txt"],
                    "matrix_rows": ["M1", "M2"], "contract_matrix": [copy.deepcopy(MATRIX_M2)]}
        candidate = copy.deepcopy(decision)
        instance.validate_controller_response(candidate, "plan")
        self.assertEqual(candidate["matrix_rows"], ["M1", "M2"])

        existing = [copy.deepcopy(MATRIX_M1)]
        incoming = [dict(MATRIX_M2), dict(MATRIX_M1, expected="must not overwrite immutable stored row")]
        merged = delivery.merge_contract_matrix(existing, incoming)
        self.assertEqual([row["id"] for row in merged], ["M1", "M2"])
        self.assertEqual(merged[0], MATRIX_M1)
        self.assertEqual(existing, [MATRIX_M1])
        self.assertEqual(incoming[1]["expected"], "must not overwrite immutable stored row")
        self.assertEqual(delivery.merge_contract_matrix(merged, None), merged)
        self.assertIsNot(delivery.merge_contract_matrix(merged, None), merged)

    def test_hygiene_toml_fallback_probes_candidates_without_hardcoded_homebrew(self):
        source = inspect.getsource(hygiene.parse_toml_checked)
        self.assertNotIn("/opt/homebrew", source)

        real_import = builtins.__import__
        def no_tomllib(name, *args, **kwargs):
            if name == "tomllib":
                raise ImportError("simulated Python <3.11")
            return real_import(name, *args, **kwargs)

        which_map = {"python3.13": "/toolcache/py313", "python3.12": None, "python3.11": None,
                     "python3": "/usr/bin/python3"}
        calls = []

        def fake_run(argv, *args, **kwargs):
            calls.append(list(argv))
            if argv[0] == "/toolcache/py313":
                raise subprocess.CalledProcessError(1, argv, stderr=b"No module named tomllib")
            if argv[0] == "/usr/bin/python3":
                return subprocess.CompletedProcess(argv, 0, stdout=b'{"thinking": {"effort": "max"}}', stderr=b"")
            raise AssertionError(f"unexpected candidate {argv[0]}")

        with unittest.mock.patch("builtins.__import__", side_effect=no_tomllib), \
                unittest.mock.patch.object(hygiene.shutil, "which", side_effect=lambda name: which_map.get(name)), \
                unittest.mock.patch.object(hygiene.subprocess, "run", side_effect=fake_run):
            parsed = hygiene.parse_toml_checked('[thinking]\neffort = "max"\n')
        self.assertEqual(parsed, {"thinking": {"effort": "max"}})
        self.assertEqual([c[0] for c in calls], ["/toolcache/py313", "/usr/bin/python3"])

    def test_version_bumped_to_0_7_1_everywhere(self):
        self.assertEqual(delivery.VERSION, "0.7.1")
        plugin_json = json.loads((PLUGIN.parent.parent / ".claude-plugin" / "plugin.json").read_text())
        self.assertEqual(plugin_json["version"], "0.7.1")
        skill_text = (PLUGIN / "SKILL.md").read_text()
        self.assertIn('  version: "0.7.1"', skill_text)
        changelog = (PLUGIN.parent.parent / "CHANGELOG.md").read_text()
        self.assertRegex(changelog, r"(?m)^## \[0\.7\.1\] - \d{4}-\d{2}-\d{2}$")
        identity = delivery.build_identity()
        self.assertTrue(identity["manifest_matches"], identity)


if __name__ == "__main__":
    unittest.main()
