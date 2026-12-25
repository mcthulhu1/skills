"""Offline tests for v2 templates/docs and lessons/metrics (SD-08, SD-09)."""
import copy
import hashlib
import json
import os
import pathlib
import re
import subprocess
import sys
import tempfile
import unittest
import unittest.mock

from test_multimodel import configure_pi, content_check, refresh_actions
from test_supervised_delivery import LAUNCHER, PLUGIN, ROOT, Fixture, delivery

TEMPLATES = PLUGIN / "templates"
EXPECTED_PLACEHOLDERS = {
    "controller.md": {"contract", "state_dir", "phase", "context"},
    "controller-resume.md": {"contract_sha256", "state_dir", "phase", "context"},
    "controller-acceptance.md": {"contract", "state_dir", "phase", "context"},
    "executor.md": {"role_label", "contract", "checkpoint", "stage_name", "instruction",
                    "correction", "required_changes", "executor_context"},
    "reviewer.md": {"contract", "requirements", "checkpoint", "instruction", "checkpoint_number",
                    "attempt", "evidence_path", "evidence_hash", "review_bundle", "repair_review", "state_dir"},
    "reviewer-one-shot.md": {"requirements", "checkpoint", "instruction", "checkpoint_number", "attempt",
                             "evidence_path", "evidence_hash", "review_bundle", "state_dir", "packet"},
}


def check_json_schema(value, schema):
    if "enum" in schema and value not in schema["enum"]:
        raise AssertionError(f"enum mismatch: {value!r} not in {schema['enum']}")
    kind = schema.get("type")
    if kind == "object":
        if not isinstance(value, dict):
            raise AssertionError(f"expected object, got {type(value)}")
        for key in schema.get("required", []):
            if key not in value:
                raise AssertionError(f"missing required key {key}")
        props = schema.get("properties", {})
        if schema.get("additionalProperties") is False and not set(value) <= set(props):
            raise AssertionError(f"extra object keys: {set(value) - set(props)}")
        for key, sub in props.items():
            if key in value:
                check_json_schema(value[key], sub)
    elif kind == "array":
        if not isinstance(value, list):
            raise AssertionError("expected array")
        if "items" in schema:
            for item in value:
                check_json_schema(item, schema["items"])
    elif kind == "string":
        if not isinstance(value, str):
            raise AssertionError("expected string")
        if len(value) < schema.get("minLength", 0):
            raise AssertionError("string shorter than minLength")
        if "pattern" in schema and not re.search(schema["pattern"], value):
            raise AssertionError(f"pattern mismatch: {value}")
    elif kind == "integer":
        if type(value) is not int:
            raise AssertionError("expected integer")
        if "minimum" in schema and value < schema["minimum"]:
            raise AssertionError("integer below minimum")


class V2TemplateTest(unittest.TestCase):
    def setUp(self):
        fake_mode = unittest.mock.patch.dict(os.environ, {"SUPERVISED_DELIVERY_OFFLINE_FAKE": "1"})
        fake_mode.start()
        self.addCleanup(fake_mode.stop)

    def test_root_v1_templates_byte_identical_and_v2_placeholder_sets(self):
        expected_v1_sha256 = {
            "controller-acceptance.md": "3050255127cada2756589686d684c5410228f94235f9e154ebbfc020b90f73c8",
            "controller-resume.md": "33338f759820b30c75d5d0054181eb805b15bc1e5783ddb1eece8d290f730e82",
            "controller.md": "cc547b25343b58e95ef5ca53c0c6a7859ad442ae2167493e4c42f0bf91b14437",
            "executor.md": "4400ca60f92f3e24c89ef2701c848304f70e54c0156bcfd6a845db00bd2d8ac0",
            "reviewer-one-shot.md": "8acd0cf6cb6d588939aaccc07d90c7962c422d9cf417d198bd836a45c3493f97",
            "reviewer.md": "889e49abf9fc5102fc4d8fa873f282a7d3568c05b549e4d0912c15f47f102ae0",
        }
        self.assertEqual({p.name for p in TEMPLATES.glob("*.md")}, set(expected_v1_sha256))
        for name, sha in expected_v1_sha256.items():
            actual = hashlib.sha256((TEMPLATES / name).read_bytes()).hexdigest()
            self.assertEqual(actual, sha, name)
        for name, expected in EXPECTED_PLACEHOLDERS.items():
            text = (TEMPLATES / "v2" / name).read_text()
            found = set(re.findall(r"\{\{([A-Za-z0-9_]+)\}\}", text))
            self.assertEqual(found, expected, name)
            self.assertIn("Language: all inter-role free text", text)
            self.assertIn("is in English; only verbatim spec quotes", text)
            dummy = {key: "1" for key in expected}
            dummy["evidence_hash"] = "a" * 64
            rendered = delivery.render(text, dummy)
            self.assertNotIn("{{", rendered, name)

    def test_no_prompt_owner_wording_in_skill_and_templates(self):
        owner_phrase = "we are not test " + "generators"
        skill = (PLUGIN / "SKILL.md").read_text(encoding="utf-8")
        self.assertIn("few, precise tests", skill)
        self.assertNotIn(owner_phrase, skill)
        for md in sorted(TEMPLATES.rglob("*.md")):
            self.assertNotIn(owner_phrase, md.read_text(encoding="utf-8"), str(md))

    def test_v2_reviewer_and_controller_json_examples_pass_real_validators(self):
        fixture = Fixture()
        self.addCleanup(fixture.close)
        workspace = fixture.directory / "ws"
        workspace.mkdir()
        (workspace / "result.txt").write_text("done\n")
        contract = copy.deepcopy(fixture.contract)
        contract["definition_of_done"] = {
            "checks": [content_check(cid, "result.txt") for cid in ("unit-tests", "unit-a", "unit-b")],
            "artifacts": []}
        contract["allowed_writes"] = ["src/a/**", "src/b/**", "src/**", "result.txt"]
        validated = delivery.validate_contract(contract)
        instance = object.__new__(delivery.Delivery)
        instance.repository = str(workspace)
        instance.state_dir = str(fixture.state)
        instance.baseline = {}
        instance.contract = validated
        instance.state = {"policies": {"verdict_format": 2}, "contract_matrix": [],
                          "review_bundle_payloads": {}}
        evidence = {"checks": [{"id": "unit-tests"}], "artifacts": [{"path": "result.txt"}],
                    "changed_paths": [{"path": "src/main/Foo.java"}],
                    "review_bundle": {"path": "b.json"}}
        instance.state["review_bundle_payloads"]["b.json"] = {
            "changed_files": [{"path": "src/main/Foo.java", "content_status": "included"}],
            "required_artifacts": [{"path": "result.txt", "content_status": "included"}],
            "context_sources": []}
        digest = hashlib.sha256(b"reviewer-evidence").hexdigest()
        schema = delivery.reviewer_verdict_schema(2)
        allowed_ref = instance.observation_reference_set(evidence, "one_shot")[0]

        for name, mode in (("reviewer.md", "interactive"), ("reviewer-one-shot.md", "one_shot")):
            text = instance.template(name)
            values = {key: "dummy" for key in EXPECTED_PLACEHOLDERS[name]}
            values.update({"checkpoint_number": "1", "attempt": "1", "evidence_hash": digest, "packet": "{}"})
            rendered = delivery.render(text, values)
            self.assertNotIn("{{", rendered)
            json_lines = [line.strip() for line in rendered.splitlines() if line.strip().startswith('{"checkpoint":')]
            self.assertEqual(len(json_lines), 3, name)
            for line in json_lines:
                parsed = json.loads(line)
                check_json_schema(parsed, schema)
                if isinstance(parsed["observations"], list):
                    for obs in parsed["observations"]:
                        if obs["reference"] == "PICK_ONE_FROM_ALLOWED_LIST":
                            obs["reference"] = allowed_ref
                normalized = instance.validate_reviewer_verdict(parsed, evidence, {"number": 1}, 1, digest, mode)
                self.assertEqual(normalized["verdict"], parsed["verdict"])
            item_lines = [line.strip() for line in rendered.splitlines() if line.strip().startswith('{"id":')]
            for line in item_lines:
                check_json_schema(json.loads(line), schema["properties"]["findings"]["items"])
        one_shot_rendered = delivery.render(
            (TEMPLATES / "v2" / "reviewer-one-shot.md").read_text(),
            {**{k: "x" for k in EXPECTED_PLACEHOLDERS["reviewer-one-shot.md"]},
             "checkpoint_number": "1", "attempt": "1", "evidence_hash": digest})
        self.assertIn("packet.repair_review", one_shot_rendered)
        self.assertIn("caused_by", (TEMPLATES / "v2" / "reviewer.md").read_text())
        self.assertIn("caused_by", (TEMPLATES / "v2" / "reviewer-one-shot.md").read_text())

        ctrl_template = instance.template("controller.md")
        ctrl_values = {key: "{}" for key in EXPECTED_PLACEHOLDERS["controller.md"]}
        ctrl_rendered = delivery.render(ctrl_template, ctrl_values)
        self.assertIn("every", ctrl_rendered)
        self.assertIn("disjoint", ctrl_rendered.lower())
        action_lines = [line.strip() for line in ctrl_rendered.splitlines() if line.strip().startswith('{"action":')]
        self.assertGreaterEqual(len(action_lines), 5)
        saw_matrix = False
        for line in action_lines:
            obj = json.loads(line)
            phase = "plan" if obj["action"] in ("execute", "needs_authorization") else "evaluate"
            instance.validate_controller_response(obj, phase)
            if obj.get("contract_matrix"):
                saw_matrix = True
                instance.state["contract_matrix"] = copy.deepcopy(obj["contract_matrix"])
        self.assertTrue(saw_matrix)

    def test_real_delivery_renders_v1_and_v2_prompts_without_unfilled_placeholders(self):
        fixture = Fixture()
        self.addCleanup(fixture.close)
        r1 = fixture.contract["reviewers"][0]
        r2 = copy.deepcopy(r1)
        r2["id"] = "oneshot"
        r2["review_mode"] = "one_shot"
        r2["home"] = str(fixture.directory / "reviewer-oneshot-home")
        fixture.contract["reviewers"] = [r1, r2]
        refresh_actions(fixture)
        result = fixture.run(FAKE_START_CORRECT="1")
        self.assertEqual(result.returncode, 0, result.stdout + result.stderr)
        prompts = [p.read_text() for p in fixture.state.glob("**/*.txt") if p.name == "prompt.txt"]
        self.assertGreaterEqual(len(prompts), 4)
        for text in prompts:
            self.assertNotIn("{{", text)

        legacy = Fixture()
        self.addCleanup(legacy.close)
        legacy.contract["verdict_format"] = 1
        legacy.contract["controller_review_policy"] = "llm_evaluate"
        legacy.contract["executor_check_policy"] = "launcher_only"
        legacy_result = legacy.run(FAKE_START_CORRECT="1")
        self.assertEqual(legacy_result.returncode, 0, legacy_result.stdout + legacy_result.stderr)
        legacy_prompts = [p.read_text() for p in legacy.state.glob("**/prompt.txt")]
        self.assertTrue(legacy_prompts)
        for text in legacy_prompts:
            self.assertNotIn("{{", text)
        executor_prompt = next(t for t in legacy_prompts if "executor_check_policy" in t)
        self.assertIn("launcher_only", executor_prompt)

        fresh = Fixture()
        self.addCleanup(fresh.close)
        fresh.contract["controller_review_policy"] = "llm_evaluate"
        fresh.contract["controller"]["controller_acceptance_mode"] = "fresh"
        fresh.contract["authorized_external_actions"][0] = delivery.role_action(
            "controller", "", fresh.contract["controller"])
        fresh_result = fresh.run(FAKE_START_CORRECT="1", FAKE_CONTROLLER_ACCEPTANCE_FRESH="1")
        self.assertEqual(fresh_result.returncode, 0, fresh_result.stdout + fresh_result.stderr)
        fresh_prompts = [p.read_text() for p in fresh.state.glob("turns/**/prompt.txt")]
        self.assertTrue(any("CONTRACT PROJECTION:" in t and "{{" not in t for t in fresh_prompts))

        resume = Fixture()
        self.addCleanup(resume.close)
        resume.contract["controller_review_policy"] = "llm_evaluate"
        resume.contract["allowed_writes"].append("extra.txt")
        resume_result = resume.run(FAKE_START_CORRECT="1", FAKE_REVIEWER_REJECT_ONCE_CLEAN="1",
                                   FAKE_EXECUTOR_COUNTER_FILE="extra.txt")
        self.assertEqual(resume_result.returncode, 0, resume_result.stdout + resume_result.stderr)
        resume_prompts = [p.read_text() for p in resume.state.glob("turns/**/prompt.txt")]
        self.assertTrue(any("Contract SHA-256:" in t and "{{" not in t for t in resume_prompts))

        parallel = Fixture()
        self.addCleanup(parallel.close)
        parallel.contract["max_parallel_executors"] = 2
        parallel.contract["allowed_writes"] = ["lane-a.txt", "lane-b.txt"]
        parallel.contract["definition_of_done"] = {
            "checks": [content_check("content", "lane-a.txt"), content_check("content-b", "lane-b.txt")],
            "artifacts": ["lane-a.txt", "lane-b.txt"]}
        configure_pi(parallel, parallel.contract["executor"], "executor", "pi-executor-home", "max")
        refresh_actions(parallel)
        stages = [
            {"checkpoint": "lane-a", "instruction": "Write TARGET_FILE=lane-a.txt now.",
             "writes": ["lane-a.txt"], "checks": ["content"], "artifacts": ["lane-a.txt"], "matrix_rows": ["M1"]},
            {"checkpoint": "lane-b", "instruction": "Write TARGET_FILE=lane-b.txt now.",
             "writes": ["lane-b.txt"], "checks": ["content-b"], "artifacts": ["lane-b.txt"], "matrix_rows": ["M1"]},
        ]
        plan_decision = {"action": "execute", "final": True, "stages": stages, "matrix_rows": ["M1"],
                         "contract_matrix": [{"id": "M1", "spec_ref": "s", "field_case": "f", "input_units_null": "u",
                                              "formula_guard": "g", "expected": "e", "test_spec": "t"}]}
        parallel.add_fake_architect()
        par_result = parallel.run(FAKE_PLAN_DECISION_JSON=json.dumps(plan_decision), FAKE_START_CORRECT="1")
        self.assertEqual(par_result.returncode, 0, par_result.stdout + par_result.stderr)
        lane_prompts = [p.read_text() for p in parallel.state.glob("**/*prompt.txt")
                        if "executor" in str(p) and p.name == "prompt.txt"]
        lane_prompts = [t for t in lane_prompts if "TARGET_FILE=" in t or "Write exactly" in t]
        self.assertTrue(lane_prompts)
        for text in lane_prompts:
            self.assertNotIn("{{", text)

        example_text = (TEMPLATES / "v2" / "executor.md").read_text()
        self.assertIn("MUST run", example_text)
        self.assertIn("launcher_only", example_text)
        example_contract = json.loads((PLUGIN / "contract.example.json").read_text())
        self.assertEqual(example_contract["verdict_format"], 2)
        self.assertEqual(example_contract["review_policy"], "final_only")
        self.assertEqual(example_contract["executor_check_policy"], "executor_must_test")
        self.assertNotIn("Max 5", example_contract["reviewers"][0]["requirements"])
        self.assertIn("Contract Matrix", example_contract["reviewers"][0]["requirements"])


class LessonsAndMetricsV2Test(unittest.TestCase):
    def setUp(self):
        self.tmp = tempfile.TemporaryDirectory(prefix="sd-lessons-v2-")
        self.addCleanup(self.tmp.cleanup)
        env_patcher = unittest.mock.patch.dict(os.environ, {
            "XDG_STATE_HOME": self.tmp.name, "SUPERVISED_DELIVERY_OFFLINE_FAKE": "1"})
        env_patcher.start()
        self.addCleanup(env_patcher.stop)

    def test_relevance_top3_char_budget_and_general_rule(self):
        items = [
            {"text": "java lesson one", "tags": ["java", "jackson"]},
            {"text": "rust vpn lesson unrelated", "tags": ["rust", "vpn"]},
            {"text": "general workflow lesson", "tags": ["general"]},
            {"text": "java second lesson", "tags": ["java"]},
        ]
        for item in items:
            delivery.add_lessons([item], source_run_id="run-1")
        java_prompt = delivery.lessons_for_prompt(tags=["java"], repo="demo-java-svc")
        texts = [x["text"] for x in java_prompt]
        self.assertIn("java lesson one", texts)
        self.assertIn("java second lesson", texts)
        self.assertNotIn("rust vpn lesson unrelated", texts)
        self.assertNotIn("general workflow lesson", texts)

        general_only = delivery.lessons_for_prompt(tags=[], repo="x")
        self.assertEqual([x["text"] for x in general_only], ["general workflow lesson"])

        store = {"version": 1, "lessons": [
            {"id": "l1", "text": "a" * 590, "tags": ["java"], "confirmations": 4, "created_at": "2026-01-01"},
            {"id": "l2", "text": "b" * 590, "tags": ["java"], "confirmations": 3, "created_at": "2026-01-02"},
            {"id": "l3", "text": "c" * 600, "tags": ["java"], "confirmations": 2, "created_at": "2026-01-03"},
            {"id": "l4", "text": "d" * 20, "tags": ["java"], "confirmations": 1, "created_at": "2026-01-04"},
        ]}
        pathlib.Path(delivery.lessons_path()).parent.mkdir(parents=True, exist_ok=True)
        pathlib.Path(delivery.lessons_path()).write_text(json.dumps(store))
        capped = delivery.lessons_for_prompt(limit=3, max_chars=1200, tags=["java"])
        self.assertEqual([x["id"] for x in capped], ["l1", "l2", "l4"])
        self.assertLessEqual(sum(len(x["text"]) for x in capped), 1200)

    def test_provenance_confirmations_legacy_and_eviction(self):
        delivery.add_lessons([{"text": "Keep units pinned in rows", "tags": ["units"]}], source_run_id="run-A")
        legacy_path = pathlib.Path(delivery.lessons_path())
        data = json.loads(legacy_path.read_text())
        data["lessons"].append({"id": "legacy1", "text": "Legacy only source", "tags": [],
                                "source_run_id": "legacy-run", "created_at": "2026-01-01"})
        legacy_path.write_text(json.dumps(data))
        added = delivery.add_lessons([
            {"text": "keep UNITS pinned in rows", "tags": ["formula"]},
            "Legacy only source"], source_run_id="run-B")
        store = delivery.load_lessons()["lessons"]
        first = next(item for item in store if item["id"] == added[0]["id"])
        self.assertEqual(first["source_run_ids"], ["run-A", "run-B"])
        self.assertEqual(first["source_run_id"], "run-A")
        self.assertEqual(first["confirmations"], 2)
        self.assertEqual(set(first["tags"]), {"units", "formula"})
        legacy = next(item for item in store if item["id"] == "legacy1")
        self.assertEqual(legacy["source_run_ids"], ["legacy-run", "run-B"])
        self.assertEqual(legacy["confirmations"], 2)

        with unittest.mock.patch("sd_engine.runtime.LESSONS_LIMIT", 3):
            delivery.add_lessons(["high confirmation anchor"], source_run_id="h0")
            for run in ("h1", "h2"):
                delivery.add_lessons(["high confirmation anchor"], source_run_id=run)
            for i in range(5):
                delivery.add_lessons([f"one off lesson {i}"], source_run_id=f"o{i}")
        final_store = delivery.load_lessons()["lessons"]
        self.assertLessEqual(len(final_store), 3)
        self.assertTrue(any(item["text"] == "high confirmation anchor" for item in final_store))

    def test_summary_metrics_and_history_row(self):
        state = {
            "run_id": "metrics-run", "status": "completed", "phase": "completed",
            "created_at": "2026-12-23T10:00:00+00:00", "updated_at": "2026-12-23T10:02:00+00:00",
            "reviewer_calls": 7, "intents": [],
            "checkpoints": [
                {"number": 1, "external_review": True, "review_rounds": 2, "first_review_pass": False,
                 "correction_rounds": 1,
                 "attempts": [{"number": 1, "decision": "rejected"},
                              {"number": 2, "decision": "accepted"}]},
                {"number": 2, "external_review": True, "review_rounds": 1, "first_review_pass": True,
                 "correction_rounds": 0,
                 "attempts": [{"number": 1, "decision": "accepted"}]},
            ],
        }
        summary = delivery.session_summary(state, task="T")
        quality = summary["quality"]
        self.assertNotIn("rework_ratio", quality)
        self.assertAlmostEqual(quality["attempt_rejection_rate"], round(1 / 3, 4))
        self.assertEqual(quality["first_pass_accept_rate"], 0.5)
        self.assertFalse(quality["first_review_pass"])
        self.assertEqual(quality["review_rounds"], 3)
        self.assertEqual(quality["correction_rounds"], 1)
        self.assertEqual(quality["disputes"], 0)
        self.assertEqual(quality["reviewer_calls_total"], 7)
        self.assertEqual(summary["wall_seconds"], 120.0)
        self.assertIn("owner waits", summary["wall_time_note"])
        summary["stack_tag"] = "java"
        self.assertTrue(delivery.record_run_history(summary, "/tmp/repo"))
        self.assertFalse(delivery.record_run_history(summary, "/tmp/repo"))
        runs = json.loads(pathlib.Path(delivery.run_history_path()).read_text())["runs"]
        self.assertEqual(len(runs), 1)
        self.assertEqual(runs[0]["checkpoints_total"], 2)
        self.assertEqual(runs[0]["stack_tag"], "java")
        self.assertIn("attempt_rejection_rate", runs[0])
        self.assertNotIn("rework_ratio", runs[0])

    def test_lessons_snapshot_plan_only_and_identical_on_crash_retry(self):
        fixture = Fixture()
        self.addCleanup(fixture.close)
        fixture.contract["tags"] = ["java"]
        fixture.contract["controller_review_policy"] = "llm_evaluate"
        env = fixture.environment(FAKE_CONTROLLER_ACCEPTANCE_FRESH="1")
        with unittest.mock.patch.dict(os.environ, env):
            delivery.add_lessons([{"text": "Check Java null guards per branch", "tags": ["java"]}],
                                 source_run_id="seed-run")
            fixture.write_contract()
            confirmation = delivery.sha256_file(str(fixture.contract_path))
            instance = delivery.Delivery(str(fixture.contract_path), str(fixture.state), confirmation)
            instance.initialize()
            snapshot = instance.state.get("lessons_snapshot")
            self.assertEqual(len(snapshot), 1)

            real_parse = delivery.Delivery._controller_adapter_parse
            calls = [0]

            def fail_first_parse(self_obj, *args, **kwargs):
                calls[0] += 1
                if calls[0] == 1:
                    raise delivery.DeliveryError("simulated controller parse crash")
                return real_parse(self_obj, *args, **kwargs)

            with delivery.FileLock(instance.shared_lock_path()) as repo_lock:
                instance.repository_lock = repo_lock
                with unittest.mock.patch.object(delivery.Delivery, "_controller_adapter_parse",
                                                side_effect=fail_first_parse, autospec=True):
                    with self.assertRaises(delivery.DeliveryError):
                        instance.controller_turn("plan")
            first_prompt = (fixture.state / "turns" / "controller-0001" / "prompt.txt").read_bytes()
            intent_id = instance.state["controller_intents"][-1]["intent_id"] \
                if instance.state.get("controller_intents") else 1
            fixture.reconcile(intent_id, "not_started", "allow_retry")
            store_path = pathlib.Path(delivery.lessons_path())
            store = json.loads(store_path.read_text())
            store["lessons"].append({"id": "new-later", "text": "Later lesson that must not appear",
                                     "tags": ["java"], "confirmations": 1})
            store_path.write_text(json.dumps(store))

            instance2 = delivery.Delivery(str(fixture.contract_path), str(fixture.state), confirmation)
            instance2.initialize()
            with delivery.FileLock(instance2.shared_lock_path()) as repo_lock:
                instance2.repository_lock = repo_lock
                with unittest.mock.patch.object(delivery.Delivery, "_controller_adapter_parse",
                                                side_effect=fail_first_parse, autospec=True):
                    instance2.controller_turn("plan")
            second_prompt = (fixture.state / "turns" / "controller-0002" / "prompt.txt").read_bytes()
            self.assertEqual(first_prompt, second_prompt)
            self.assertIn(b"Check Java null guards per branch", second_prompt)
            self.assertNotIn(b"Later lesson", second_prompt)

            captured = []
            real_render = delivery.render

            def spy_render(template, values):
                if "context" in values:
                    captured.append((template, json.loads(values["context"])))
                return real_render(template, values)

            with delivery.FileLock(instance2.shared_lock_path()) as repo_lock:
                instance2.repository_lock = repo_lock
                instance2.state["current_evidence"] = "checkpoints/0001/attempt-01/evidence-01.json"
                with unittest.mock.patch("sd_engine.verdicts.render", side_effect=spy_render), \
                        unittest.mock.patch("sd_engine.process.run_process",
                                                  side_effect=RuntimeError("stop after render")):
                    with self.assertRaises(RuntimeError):
                        instance2.controller_turn("evaluate", evidence={"x": 1},
                                                  evidence_sha256=hashlib.sha256(b"x").hexdigest())
            self.assertTrue(captured)
            self.assertTrue(all("lessons" not in ctx for _, ctx in captured), captured)


if __name__ == "__main__":
    unittest.main()
