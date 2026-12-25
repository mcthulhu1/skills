"""Part A tests for A3 (process-ID scan boundary) and A9 (single M/L matrix gate)."""
import copy
import json
import os
import subprocess
import sys
import unittest
import unittest.mock

from test_supervised_delivery import delivery, Fixture

RUN_ID = "20261225T120000-abcdef123456"
STATE_DIR_EXAMPLE = "/tmp/sd-state-20261225"


def matrix_row():
    return {"id": "M1", "spec_ref": "S1", "field_case": "content",
            "input_units_null": "string done", "formula_guard": "non-empty",
            "expected": "done", "test_spec": "content check passes"}


def full_plan():
    return {"action": "execute", "checkpoint": "m1", "instruction": "Write result.txt done.",
            "final": True, "checks": ["content"], "artifacts": ["result.txt"],
            "matrix_rows": ["M1"], "contract_matrix": [matrix_row()]}


def empty_matrix_plan():
    return {"action": "execute", "checkpoint": "m1", "instruction": "Write result.txt done.",
            "final": True, "checks": ["content"], "artifacts": ["result.txt"], "matrix_rows": []}


def approve_scope(f, matrix):
    mf = f.directory / "matrix-approve.json"
    mf.write_text(json.dumps({"contract_matrix": matrix}), encoding="utf-8")
    env = f.environment()
    dry = subprocess.run([sys.executable, str(delivery.__file__), "approve-scope", "--state-dir", str(f.state),
                          "--scope-file", str(mf), "--json"],
                         capture_output=True, text=True, env=env, timeout=60)
    if dry.returncode != 0:
        raise AssertionError(f"approve-scope dry failed: {dry.stdout} {dry.stderr}")
    sha = json.loads(dry.stdout)["scope_sha256"]
    app = subprocess.run([sys.executable, str(delivery.__file__), "approve-scope", "--state-dir", str(f.state),
                          "--scope-file", str(mf), "--confirm-scope-sha256", sha, "--json"],
                         capture_output=True, text=True, env=env, timeout=60)
    return app


class ProcessTraceBoundaryTests(unittest.TestCase):
    def test_short_domain_ids_never_flagged_but_unmistakable_values_blocked(self):
        b = delivery.sd_publication_boundary
        lines = [
            ("result.txt", "GRADES = {'B1': 0, 'M2': 1, 'G1': 2}"),
            ("src/code.py", "grade = 'M2'; block = 'B1'"),
            ("result.txt", f"run ref {RUN_ID}"),
            ("result.txt", f"state path {STATE_DIR_EXAMPLE}/state.json"),
            ("result.txt", "uses supervised-delivery here"),
            ("result.txt", "finding id fresh:a1:F1 reported"),
            ("result.txt", "row lane-0-M1 implemented"),
        ]
        values = [RUN_ID, STATE_DIR_EXAMPLE, "supervised-delivery", "B1", "M2", "G1"]
        found = b.find_process_traces(values, lines, [])
        joined = "\n".join(found)
        for forbidden in (RUN_ID, STATE_DIR_EXAMPLE, "supervised-delivery", "fresh:a1:F1", "lane-0-M1"):
            self.assertIn(forbidden, joined)
        for ok in ("'B1'", "'M2'", "'G1'", "grade = 'M2'"):
            self.assertNotIn(ok, joined)
        self.assertEqual(len(found), 5, found)

    def test_e2e_product_grade_values_pass_review_without_rejection(self):
        f = Fixture()
        self.addCleanup(f.close)
        f.contract["task_size"] = "S"
        f.contract["definition_of_done"]["checks"][0]["command"] = [sys.executable, "-c", "import sys; sys.exit(0)"]
        f.write_contract()
        content = "GRADES = {'B1': 0, 'M2': 2, 'G1': 3}\n"
        res = f.run(FAKE_EXECUTOR_FILES_JSON=json.dumps({"result.txt": content}),
                    FAKE_REVIEWER_EXACT="1")
        self.assertEqual(res.returncode, 0, res.stdout + res.stderr)
        self.assertEqual(f.saved()["status"], "completed")
        self.assertEqual(len(f.calls("executor")), 1)

    def test_unreadable_added_file_reported_as_violation_not_empty(self):
        import tempfile
        with tempfile.TemporaryDirectory() as tmp:
            target = __import__("pathlib").Path(tmp) / "product.py"
            target.write_text("x = 1\n", encoding="utf-8")
            inst = object.__new__(delivery.Delivery)
            inst.state_dir = "/tmp"
            inst.state = {"run_id": RUN_ID}
            inst.baseline = {}
            inst.repository = tmp
            inst.snapshot_for = lambda root=None: {"product.py": {"sha256": "x"}}
            inst._process_trace_forbidden_values = lambda: [RUN_ID]
            real_open = open

            def failing_open(file, *args, **kwargs):
                if str(file) == str(target):
                    raise OSError("simulated unreadable file")
                return real_open(file, *args, **kwargs)

            with unittest.mock.patch("builtins.open", side_effect=failing_open):
                with unittest.mock.patch("sd_engine.process.local_process") as lp:
                    lp.return_value = type("P", (), {"returncode": 1, "stdout": b""})()
                    out = inst._process_trace_violations()
            self.assertTrue(out, "unreadable file must be reported as a violation, never []")
            self.assertIn("process trace scan", out[0])


class SingleMatrixGateTests(unittest.TestCase):
    def make_m_fixture(self):
        f = Fixture()
        self.addCleanup(f.close)
        f.contract["task_size"] = "M"
        f.add_fake_architect()
        return f

    def test_validate_new_m_l_requires_architect_s_stays_optional(self):
        for size in ("M", "L", None):
            f = Fixture()
            self.addCleanup(f.close)
            if size is not None:
                f.contract["task_size"] = size
            else:
                f.contract.pop("task_size", None)
            f.write_contract()
            with unittest.mock.patch.dict(os.environ, {"SUPERVISED_DELIVERY_OFFLINE_FAKE": "1"}):
                with self.assertRaisesRegex(delivery.ContractError, "architect"):
                    delivery.validate_contract(copy.deepcopy(f.contract))
            proc = subprocess.run(
                [sys.executable, str(delivery.__file__), "validate", str(f.contract_path),
                 "--state-dir", str(f.state), "--json"],
                capture_output=True, text=True, env=f.environment(), timeout=60)
            self.assertNotEqual(proc.returncode, 0, f"validate must reject {size or 'default M'} without architect")

            run_proc = f.run_raw()
            self.assertNotEqual(run_proc.returncode, 0)
            self.assertEqual(f.calls("controller"), [], "run without architect must fail before controller")

        f = Fixture()
        self.addCleanup(f.close)
        f.contract["task_size"] = "S"
        f.write_contract()
        val = subprocess.run(
            [sys.executable, str(delivery.__file__), "validate", str(f.contract_path),
             "--state-dir", str(f.state), "--json"],
            capture_output=True, text=True, env=f.environment(), timeout=60)
        self.assertEqual(val.returncode, 0, val.stdout + val.stderr)
        f.add_fake_architect()
        f.contract["task_size"] = "L"
        f.write_contract()
        with unittest.mock.patch.dict(os.environ, {"SUPERVISED_DELIVERY_OFFLINE_FAKE": "1"}):
            validated = delivery.validate_contract(copy.deepcopy(f.contract))
        self.assertEqual(validated["task_size"], "L")

    def test_empty_matrix_goes_back_to_controller_then_reaches_owner_approval(self):
        f = self.make_m_fixture()
        seq = json.dumps([empty_matrix_plan(), full_plan()])
        res1 = f.run_raw(FAKE_PLAN_DECISION_SEQUENCE_JSON=seq)
        self.assertEqual(res1.returncode, 5, res1.stdout + res1.stderr)
        st1 = f.saved()
        self.assertEqual((st1.get("pending_owner_action") or {}).get("kind"), "matrix_approval")
        self.assertEqual(len(f.calls("controller")), 2, "controller must be called again, not replayed from intent")
        self.assertEqual(st1["contract_matrix"][0]["id"], "M1")
        self.assertEqual(f.calls("executor"), [])
        prompts = sorted((f.state / "turns").glob("controller-*/prompt.txt"))
        self.assertGreaterEqual(len(prompts), 2)
        self.assertIn("matrix_gate_feedback", prompts[1].read_text(encoding="utf-8"))

        app = approve_scope(f, st1["contract_matrix"])
        self.assertEqual(app.returncode, 0, app.stdout + app.stderr)
        res2 = f.run()
        self.assertEqual(res2.returncode, 0, res2.stdout + res2.stderr)
        self.assertEqual(f.saved()["status"], "completed")

    def test_persistent_empty_matrix_stops_recoverably_and_plain_run_resumes(self):
        f = self.make_m_fixture()
        res1 = f.run_raw(FAKE_PLAN_DECISION_JSON=json.dumps(empty_matrix_plan()))
        self.assertEqual(res1.returncode, 5, res1.stdout + res1.stderr)
        st1 = f.saved()
        self.assertNotEqual(st1["status"], "failed")
        self.assertEqual(st1["status"], "awaiting_owner")
        self.assertEqual((st1.get("pending_owner_action") or {}).get("kind"), "matrix_gate_blocked")
        self.assertFalse(st1.get("matrix_gate_done"))
        self.assertEqual(f.calls("executor"), [])
        calls_before = len(f.calls("controller"))
        self.assertGreaterEqual(calls_before, 2)

        res2 = f.run(FAKE_PLAN_DECISION_JSON=json.dumps(full_plan()))
        self.assertEqual(res2.returncode, 0, res2.stdout + res2.stderr)
        self.assertEqual(f.saved()["status"], "completed")
        self.assertGreater(len(f.calls("controller")), calls_before)

    def test_architect_garbage_protocol_retries_then_recoverable_stop_and_resume(self):
        f = self.make_m_fixture()
        seq_bad = json.dumps(["NOT JSON AT ALL", "still not json", {"decision": "maybe"}])
        res1 = f.run_raw(FAKE_PLAN_DECISION_JSON=json.dumps(full_plan()),
                         FAKE_ARCHITECT_SEQUENCE_JSON=seq_bad)
        self.assertEqual(res1.returncode, 5, res1.stdout + res1.stderr)
        st1 = f.saved()
        self.assertNotEqual(st1["status"], "failed")
        self.assertEqual(st1["status"], "awaiting_owner")
        pend = st1.get("pending_owner_action") or {}
        self.assertEqual(pend.get("kind"), "matrix_gate_blocked")
        self.assertEqual(pend.get("source"), "architect_protocol")
        self.assertEqual(len(f.calls("architect")), 3, "architect protocol retries must run (3 attempts)")
        self.assertEqual(f.calls("executor"), [])
        self.assertFalse(st1.get("matrix_gate_done"))

        arch_before = len(f.calls("architect"))
        res2 = f.run(FAKE_PLAN_DECISION_JSON=json.dumps(full_plan()),
                     FAKE_ARCHITECT_SEQUENCE_JSON=json.dumps([{"decision": "approve", "findings": [], "notes": []}]))
        self.assertEqual(res2.returncode, 0, res2.stdout + res2.stderr)
        self.assertEqual(f.saved()["status"], "completed")
        self.assertEqual(len(f.calls("architect")), arch_before + 1, "resume gets fresh protocol allowance")

    def test_architect_approve_with_findings_is_protocol_retried(self):
        f = self.make_m_fixture()
        finding = {"id": "a1", "severity": "P1", "repo": "repo", "spec_ref": "S1",
                   "problem": "p", "evidence": "e", "required_change": "c"}
        bad_approve = {"decision": "approve", "findings": [finding], "notes": []}
        good = {"decision": "approve", "findings": [], "notes": ["remark"]}
        seq = json.dumps([bad_approve, good])
        res = f.run_raw(FAKE_PLAN_DECISION_JSON=json.dumps(full_plan()),
                        FAKE_ARCHITECT_SEQUENCE_JSON=seq)
        self.assertEqual(res.returncode, 5, res.stdout + res.stderr)
        st = f.saved()
        self.assertEqual((st.get("pending_owner_action") or {}).get("kind"), "matrix_approval")
        self.assertEqual(len(f.calls("architect")), 2)


if __name__ == "__main__":
    unittest.main()
