"""Discriminating offline regressions for supervised-delivery SD-01 through SD-10."""
import copy
import datetime
import hashlib
import json
import os
import pathlib
import stat
import struct
import subprocess
import sys
import tempfile
import time
import unittest
import unittest.mock

from test_supervised_delivery import FAKE, LAUNCHER, PLUGIN, ROOT, Fixture, delivery
from sd_engine import runtime as sd_runtime


class ReadinessFixtureTest(unittest.TestCase):
    def setUp(self):
        fake_mode = unittest.mock.patch.dict(os.environ, {"SUPERVISED_DELIVERY_OFFLINE_FAKE": "1"})
        fake_mode.start()
        self.addCleanup(fake_mode.stop)
        self.fixture = Fixture()
        self.addCleanup(lambda: self.fixture.close())

    def fresh(self):
        self.fixture.close()
        self.fixture = Fixture()
        return self.fixture

    def legacy_contract(self):
        contract = copy.deepcopy(self.fixture.contract)
        contract["schema_version"] = 1
        for role in ("controller", "executor"):
            for key in ("model", "provider", "home", "estimated_tokens"):
                contract[role].pop(key, None)
        for reviewer in contract["reviewers"]:
            for key in ("model", "provider", "home", "estimated_tokens", "effort", "max_calls"):
                reviewer.pop(key, None)
        contract["budgets"].pop("check_invocations", None)
        for check in contract["definition_of_done"]["checks"]:
            check.pop("max_calls", None)
        return contract

    def real_contract(self):
        contract = copy.deepcopy(self.fixture.contract)
        contract["controller"]["command"] = ["kimi"]
        contract["controller"].update({
            "service_type": "kimi", "service_vendor": "moonshot",
            "service_endpoint": "https://api.kimi.ai/coding/v1",
            "model_alias": "kimi-code/kimi-for-coding",
        })
        contract["executor"]["command"] = ["codex", "exec"]
        for reviewer in contract["reviewers"]:
            reviewer["command"] = ["codex", "exec"]
        contract["authorized_external_actions"] = [
            delivery.role_action("controller", "", contract["controller"]),
            delivery.role_action("executor", "", contract["executor"]),
            delivery.role_action("reviewer", "fresh", contract["reviewers"][0]),
        ]
        return contract

    def convert_saved_run_to_v1(self):
        state = self.fixture.saved()
        contract = self.legacy_contract()
        contract_bytes = delivery.json_text(contract).encode("utf-8")
        state.update({"schema_version": 1, "plugin_version": "0.1.0",
                      "contract_sha256": hashlib.sha256(contract_bytes).hexdigest()})
        for key in ("wall_deadline_at", "intents", "next_intent_id", "check_usage", "reviewer_thread_ids",
                    "secret_ledger_sha256"):
            state.pop(key, None)
        for saved in state.get("controller_intents", []) + state.get("reviewer_intents", []) \
                + state.get("external_check_intents", []):
            saved.pop("intent_id", None)
        for name in ("original-secrets.json", "workspace-secrets.json"):
            self.fixture.state.joinpath(name).unlink(missing_ok=True)
        for process_path in self.fixture.state.glob("turns/*/process.json"):
            process = json.loads(process_path.read_text())
            for key in ("usage", "controller_identity", "rollout_identity"):
                process.pop(key, None)
            process_path.write_text(delivery.json_text(process))
        for process_path in self.fixture.state.glob("checkpoints/*/*/*/*/process.json"):
            process = json.loads(process_path.read_text())
            for key in ("usage", "controller_identity", "rollout_identity"):
                process.pop(key, None)
            process_path.write_text(delivery.json_text(process))
        (self.fixture.state / "contract.json").write_bytes(contract_bytes)
        (self.fixture.state / "state.json").write_text(delivery.json_text(state))
        identity = hashlib.sha256(os.path.realpath(self.fixture.repository).encode("utf-8", "surrogateescape")).hexdigest()
        index = pathlib.Path.home() / ".local" / "state" / "supervised-delivery" / "locks" / (identity + "-intents.json")
        if index.exists():
            index.unlink()
        self.fixture.write_contract()
        return state

    def interrupt_before_executor(self):
        real_run_process = delivery.run_process

        def interrupt(command, *args, **kwargs):
            if "executor" in command:
                raise KeyboardInterrupt()
            return real_run_process(command, *args, **kwargs)

        with unittest.mock.patch("sd_engine.process.run_process", side_effect=interrupt):
            with self.assertRaises(delivery.Interrupted):
                self.fixture.run_in_process(FAKE_START_CORRECT="1")
        return self.convert_saved_run_to_v1()

    def interrupt_before_external_check(self):
        check = self.fixture.contract["definition_of_done"]["checks"][0]
        check["external_call"] = True
        self.fixture.contract["authorized_external_actions"].append(
            delivery.canonical_action("check", check["id"], check["command"]))
        real_run_process = delivery.run_process

        def interrupt(command, *args, **kwargs):
            if command == check["command"]:
                raise KeyboardInterrupt()
            return real_run_process(command, *args, **kwargs)

        with unittest.mock.patch("sd_engine.process.run_process", side_effect=interrupt):
            with self.assertRaises(delivery.Interrupted):
                self.fixture.run_in_process(FAKE_START_CORRECT="1")
        return self.convert_saved_run_to_v1()

    def migrate(self):
        digest = hashlib.sha256(self.fixture.contract_path.read_bytes()).hexdigest()
        return delivery.migrate_state(str(self.fixture.contract_path), str(self.fixture.state), digest)

    def budget_blocked(self, legacy=False):
        self.fixture.contract["budgets"]["max_total_tokens"] = 4
        for spec in [self.fixture.contract["controller"], self.fixture.contract["executor"]] \
                + self.fixture.contract["reviewers"]:
            spec["estimated_tokens"] = 2
        result = self.fixture.run(FAKE_START_CORRECT="1")
        self.assertEqual(result.returncode, 5, result.stdout + result.stderr)
        self.assertEqual(self.fixture.saved()["status"], "blocked_budget")
        if legacy:
            state = self.fixture.saved()
            state["status"] = "failed"
            self.fixture.state.joinpath("state.json").write_text(delivery.json_text(state))
        before = {role: len(self.fixture.calls(role)) for role in ("controller", "executor", "reviewer")}
        self.fixture.contract["budgets"]["max_total_tokens"] = 10000
        self.fixture.write_contract()
        return before

    def amend(self):
        digest = hashlib.sha256(self.fixture.contract_path.read_bytes()).hexdigest()
        with unittest.mock.patch.dict(os.environ, self.fixture.environment()):
            return delivery.amend_budgets(str(self.fixture.contract_path), str(self.fixture.state), digest)

    def test_budget_amendment_resumes_without_repeating_executor(self):
        self.fixture.contract["controller_review_policy"] = "llm_evaluate"
        before = self.budget_blocked()
        result = self.amend()
        self.assertTrue(result["amended"])
        self.assertFalse(result["idempotent"])
        self.assertEqual(self.fixture.saved()["status"], "ready")
        self.assertEqual({role: len(self.fixture.calls(role)) for role in before}, before)
        self.assertTrue(self.amend()["idempotent"])
        completed = self.fixture.run()
        self.assertEqual(completed.returncode, 0, completed.stdout + completed.stderr)
        self.assertEqual(self.fixture.repository.joinpath("result.txt").read_text(), "done\n")
        self.assertEqual(len(self.fixture.calls("controller")), before["controller"] + 1)
        self.assertEqual(len(self.fixture.calls("executor")), before["executor"])
        self.assertEqual(len(self.fixture.calls("reviewer")), before["reviewer"] + 1)

    def test_legacy_budget_failure_can_be_amended(self):
        before = self.budget_blocked(legacy=True)
        result = self.amend()
        self.assertEqual(result["status"], "ready")
        self.assertEqual({role: len(self.fixture.calls(role)) for role in before}, before)

    def test_budget_amendment_rejects_decrease_and_nonbudget_change(self):
        for mode in ("decrease", "nonbudget"):
            with self.subTest(mode=mode):
                self.fresh()
                before = self.budget_blocked()
                if mode == "decrease":
                    self.fixture.contract["budgets"]["max_total_tokens"] = 3
                else:
                    self.fixture.contract["task"] = "unauthorized task change"
                self.fixture.write_contract()
                with self.assertRaises(delivery.ContractError):
                    self.amend()
                self.assertEqual({role: len(self.fixture.calls(role)) for role in before}, before)
                self.assertFalse(self.fixture.repository.joinpath("result.txt").exists())

    def test_budget_amendment_rechecks_state_after_locking(self):
        self.budget_blocked()
        real_verify = delivery.Delivery.verify_budget_amendment_safety
        changed = [False]

        def mutate_between_checks(instance, state):
            real_verify(instance, state)
            if not changed[0]:
                changed[0] = True
                state["status"] = "ready"
                self.fixture.state.joinpath("state.json").write_text(delivery.json_text(state))

        with unittest.mock.patch.object(delivery.Delivery, "verify_budget_amendment_safety",
                                        side_effect=mutate_between_checks, autospec=True):
            with self.assertRaisesRegex(delivery.DeliveryError, "changed during budget amendment"):
                self.amend()
        self.assertTrue(changed[0])
        self.assertFalse(self.fixture.state.joinpath("budget-amendments").exists())

    def test_budget_amendment_recovers_prepared_journal(self):
        before = self.budget_blocked()
        real_write = delivery.atomic_write
        contract_path = self.fixture.state / "contract.json"

        def interrupt(path, text):
            if os.path.realpath(path) == os.path.realpath(contract_path):
                raise OSError("synthetic interruption after new state write")
            return real_write(path, text)

        with unittest.mock.patch.dict(os.environ, self.fixture.environment()), \
                unittest.mock.patch("sd_engine.files.atomic_write", side_effect=interrupt):
            with self.assertRaises(OSError):
                self.amend()
        self.assertEqual(self.fixture.saved()["status"], "ready")
        journal = self.fixture.state / "budget-amendments" / hashlib.sha256(
            self.fixture.contract_path.read_bytes()).hexdigest() / "journal.json"
        self.assertEqual(json.loads(journal.read_text())["status"], "prepared")
        result = self.amend()
        self.assertFalse(result["idempotent"])
        self.assertEqual(json.loads(journal.read_text())["status"], "completed")
        self.assertTrue(self.amend()["idempotent"])
        self.assertEqual({role: len(self.fixture.calls(role)) for role in before}, before)

    def test_validate_warns_on_low_estimated_and_historical_forecast_caps(self):
        self.fixture.contract["budgets"]["max_total_tokens"] = 20
        self.fixture.write_contract()
        with unittest.mock.patch.dict(os.environ, self.fixture.environment()):
            result = delivery.validate_dry_run(str(self.fixture.contract_path), str(self.fixture.state))
        self.assertIs(result["valid"], True)
        self.assertIs(result["owner_summary"]["budget_analysis"]["estimate_cap_exceeded"], True)
        self.assertTrue(result["owner_summary"]["budget_analysis"]["warnings"])
        self.assertEqual(result["spawned_roles"], 0)
        self.assertEqual(self.fixture.calls("controller"), [])
        self.fresh()
        with unittest.mock.patch.dict(os.environ, self.fixture.environment()):
            for kind, name, spec, total in (
                    ("controller", "", self.fixture.contract["controller"], 2),
                    ("executor", "", self.fixture.contract["executor"], 2),
                    ("reviewer", "fresh", self.fixture.contract["reviewers"][0], 20000)):
                intent = {"intent_id": 99, "kind": kind, "name": name,
                          "action": delivery.role_action(kind, name, spec), "paid": True, "status": "completed",
                          "actual": {"total_tokens": total, "input_tokens": total - 1, "output_tokens": 1}}
                delivery.record_usage_profile("manual-forecast-" + kind, intent)
            self.fixture.contract["budgets"]["max_total_tokens"] = 20
            self.fixture.write_contract()
            result = delivery.validate_dry_run(str(self.fixture.contract_path), str(self.fixture.state))
        self.assertIs(result["valid"], True)
        self.assertIs(result["owner_summary"]["budget_analysis"]["historical_cap_exceeded"], True)
        self.assertTrue(result["owner_summary"]["budget_analysis"]["warnings"])
        self.assertEqual(result["spawned_roles"], 0)
        self.assertEqual(self.fixture.calls("controller"), [])

    def test_budget_amendment_adds_bundle_to_unreviewed_legacy_evidence(self):
        self.fixture.contract["controller_review_policy"] = "llm_evaluate"
        before = self.budget_blocked()
        state = self.fixture.saved()
        evidence_path = self.fixture.state / state["current_evidence"]
        evidence = json.loads(evidence_path.read_text())
        evidence.pop("review_bundle")
        evidence_path.write_text(delivery.json_text(evidence))
        digest = hashlib.sha256(evidence_path.read_bytes()).hexdigest()
        state["active_attempt"]["evidence_sha256"] = digest
        self.fixture.state.joinpath("state.json").write_text(delivery.json_text(state))
        self.amend()
        completed = self.fixture.run()
        self.assertEqual(completed.returncode, 0, completed.stdout + completed.stderr)
        self.assertEqual(len(self.fixture.calls("controller")), before["controller"] + 1)
        self.assertEqual(len(self.fixture.calls("executor")), before["executor"])
        self.assertEqual(len(self.fixture.calls("reviewer")), before["reviewer"] + 1)
        final_state = self.fixture.saved()
        final_evidence = json.loads(self.fixture.state.joinpath(final_state["current_evidence"]).read_text())
        self.assertIn("review_bundle", final_evidence)
        self.assertGreater(final_evidence["attempt"], 0)

    def test_budget_amendment_extends_expired_wall_deadline(self):
        before = self.budget_blocked()
        state = self.fixture.saved()
        state["wall_deadline_at"] = "2000-01-01T00:00:00+00:00"
        self.fixture.state.joinpath("state.json").write_text(delivery.json_text(state))
        self.fixture.contract["budgets"]["wall_seconds"] = 120
        self.fixture.write_contract()
        self.amend()
        deadline = datetime.datetime.fromisoformat(self.fixture.saved()["wall_deadline_at"])
        self.assertGreater(deadline, datetime.datetime.now(datetime.timezone.utc))
        self.assertEqual({role: len(self.fixture.calls(role)) for role in before}, before)

    def test_exact_total_token_ceiling_stops_the_next_paid_call(self):
        self.fixture.contract["budgets"]["max_total_tokens"] = 4
        for spec in [self.fixture.contract["controller"], self.fixture.contract["executor"]] + self.fixture.contract["reviewers"]:
            spec["estimated_tokens"] = 2
        result = self.fixture.run(FAKE_START_CORRECT="1")
        self.assertEqual(result.returncode, 5, result.stdout + result.stderr)
        self.assertIn("budget exhausted before paid call: max_total_tokens", result.stderr)
        self.assertEqual(len(self.fixture.calls("controller")), 1)
        self.assertEqual(len(self.fixture.calls("executor")), 1)
        self.assertEqual(self.fixture.calls("reviewer"), [])
        self.assertFalse((self.fixture.repository / "result.txt").exists())

    def test_exact_cost_ceiling_stops_the_next_paid_call(self):
        self.fixture.contract["budgets"]["max_cost_usd"] = "0.02"
        for spec in [self.fixture.contract["controller"], self.fixture.contract["executor"]] + self.fixture.contract["reviewers"]:
            spec["estimated_cost_usd"] = "0.01"
        result = self.fixture.run(FAKE_START_CORRECT="1")
        self.assertEqual(result.returncode, 5, result.stdout + result.stderr)
        self.assertIn("budget exhausted before paid call: max_cost_usd", result.stderr)
        self.assertEqual(self.fixture.calls("reviewer"), [])
        intents = self.fixture.saved()["intents"]
        self.assertTrue(all(item["actual"]["cost_usd"] == "0.01" for item in intents if item["paid"]))

    def test_unknown_actual_usage_blocks_the_next_paid_call(self):
        result = self.fixture.run(FAKE_START_CORRECT="1", FAKE_EXECUTOR_MODE="missing-usage")
        self.assertEqual(result.returncode, 3, result.stdout + result.stderr)
        self.assertIn("actual usage is unreconciled", result.stderr)
        self.assertEqual(len(self.fixture.calls("controller")), 1)
        self.assertEqual(self.fixture.calls("reviewer"), [])
        executor = next(item for item in self.fixture.saved()["intents"] if item["kind"] == "executor")
        self.assertEqual(executor["actual"]["availability"], "unknown")
        self.assertIsNone(executor["actual"]["total_tokens"])

    def test_cached_usage_is_split_and_profiled_without_double_counting(self):
        self.fixture.contract["controller_review_policy"] = "llm_evaluate"
        result = self.fixture.run(FAKE_START_CORRECT="1", FAKE_CACHED_USAGE="1")
        self.assertEqual(result.returncode, 0, result.stdout + result.stderr)
        state = self.fixture.saved()
        executor = next(item for item in state["intents"] if item["kind"] == "executor")
        self.assertEqual(executor["actual"]["total_tokens"], 12)
        self.assertEqual(executor["actual"]["cached_input_tokens"], 6)
        self.assertEqual(executor["actual"]["uncached_input_tokens"], 4)
        summary = delivery.usage_summary(state)
        self.assertEqual(summary["actual_totals"]["total_tokens"], 28)
        self.assertEqual(summary["actual_totals"]["cached_input_tokens"], 12)
        self.assertEqual(summary["actual_totals"]["uncached_input_tokens"], 8)
        with unittest.mock.patch.dict(os.environ, self.fixture.environment()):
            statistics = delivery.usage_statistics(delivery.role_action(
                "reviewer", "fresh", self.fixture.contract["reviewers"][0]))
        self.assertEqual(statistics["samples"], 1)
        self.assertEqual(statistics["p95_total_tokens"], 12)
        report = self.fixture.state.joinpath("report.md").read_text()
        self.assertIn("Actual total: 28", report)
        self.assertIn("cached: 12", report)

    def test_offline_fake_without_xdg_does_not_touch_user_usage_profile(self):
        intent = {"intent_id": 1, "kind": "executor", "name": "", "action": "executor:{}",
                  "paid": True, "status": "completed", "actual": {"total_tokens": 2}}
        environment = {"SUPERVISED_DELIVERY_OFFLINE_FAKE": "1"}
        with unittest.mock.patch.dict(os.environ, environment):
            os.environ.pop("XDG_STATE_HOME", None)
            with unittest.mock.patch("sd_engine.usage.usage_profile_path",
                                            side_effect=AssertionError("production profile must not be touched")):
                delivery.record_usage_profile("offline-only", intent)
                self.assertEqual(delivery.load_usage_profiles(), {"version": 1, "roles": {}})

    def enable_one_shot(self, context_paths=None):
        reviewer = self.fixture.contract["reviewers"][0]
        reviewer["review_mode"] = "one_shot"
        self.fixture.contract["authorized_external_actions"][-1] = delivery.role_action(
            "reviewer", reviewer["id"], reviewer)
        if context_paths is not None:
            self.fixture.contract["review_context"] = {"paths": context_paths}

    def test_one_shot_reviewer_gets_inline_packet_schema_and_no_shell(self):
        external = self.fixture.directory / "review-rules.txt"
        external.write_text("Require exact done content.\n")
        self.enable_one_shot(["existing.txt", str(external)])
        result = self.fixture.run(FAKE_START_CORRECT="1")
        self.assertEqual(result.returncode, 0, result.stdout + result.stderr)
        reviewer_call = self.fixture.calls("reviewer")[0]
        argv = reviewer_call["argv"]
        self.assertIn("--disable", argv)
        self.assertEqual(argv[argv.index("--disable") + 1], "shell_tool")
        schema_path = pathlib.Path(argv[argv.index("--output-schema") + 1])
        schema = json.loads(schema_path.read_text())
        self.assertFalse(schema["additionalProperties"])
        self.assertIn("evidence_sha256", schema["required"])
        prompt_path = schema_path.parent / "prompt.txt"
        prompt = prompt_path.read_text()
        self.assertIn("COMPLETE EVIDENCE PACKET:", prompt)
        self.assertIn("no shell or other tool access", prompt)
        self.assertIn("pre-existing edit", prompt)
        self.assertIn("Require exact done content.", prompt)
        state = self.fixture.saved()
        evidence = json.loads(self.fixture.state.joinpath(state["current_evidence"]).read_text())
        self.assertEqual(evidence["review_bundle"]["version"], 2)
        bundle = json.loads(self.fixture.state.joinpath(evidence["review_bundle"]["path"]).read_text())
        artifact = next(item for item in bundle["required_artifacts"] if item["path"] == "result.txt")
        self.assertEqual(artifact["content"], "done\n")
        unchanged = json.loads(self.fixture.state.joinpath(evidence["review_bundle"]["path"]).read_text())
        instance = object.__new__(delivery.Delivery)
        instance.repository = str(self.fixture.state / "workspace")
        instance.state_dir = str(self.fixture.state)
        instance.contract = delivery.validate_contract(self.fixture.contract)
        payload = instance.review_bundle_payload({"checkpoint": 1, "attempt": 1, "task": "x",
                                                  "tree_sha256": unchanged["tree_sha256"],
                                                  "changed_paths": [], "checks": [],
                                                  "required_changes": [], "artifacts": [],
                                                  "git_status": [], "git_state": {},
                                                  "executor_failure": None, "rollout_identity": None})
        self.assertEqual(payload["required_artifacts"][0]["content"], "done\n")
        self.assertEqual(payload["changed_files"], [])
        summary = delivery.owner_confirmation_summary(instance.contract)
        self.assertEqual(summary["roles"][-1]["review_mode"], "one_shot")
        self.assertEqual(summary["review_context"]["paths"], ["existing.txt", os.path.realpath(str(external))])

    def test_review_mode_and_context_validation(self):
        reviewer = self.fixture.contract["reviewers"][0]
        interactive_action = delivery.role_action("reviewer", reviewer["id"], reviewer)
        self.assertNotIn("review_mode", interactive_action)
        reviewer["review_mode"] = "one_shot"
        one_shot_action = delivery.role_action("reviewer", reviewer["id"], reviewer)
        self.assertIn('"review_mode":"one_shot"', one_shot_action)
        self.assertNotEqual(interactive_action, one_shot_action)
        delivery.validate_role(reviewer, "reviewer codex", reviewer=True)
        self.assertEqual(reviewer["review_mode"], "one_shot")
        reviewer["review_mode"] = "invalid"
        with self.assertRaises(delivery.ContractError):
            delivery.validate_role(reviewer, "reviewer codex", reviewer=True)
        controller = copy.deepcopy(self.fixture.contract["controller"])
        controller["review_mode"] = "one_shot"
        with self.assertRaises(delivery.ContractError):
            delivery.validate_role(controller, "controller")
        self.fixture.repository.joinpath(".env").write_text("placeholder\n")
        for path in (".env", "missing.txt", str(self.fixture.directory / "also-missing.txt")):
            with self.subTest(path=path):
                contract = copy.deepcopy(self.fixture.contract)
                contract["review_context"] = {"paths": [path]}
                with self.assertRaises(delivery.ContractError):
                    delivery.validate_contract(contract)
        contract = copy.deepcopy(self.fixture.contract)
        contract["review_context"] = {"paths": ["existing.txt"], "max_file_bytes": 1}
        with self.assertRaises(delivery.ContractError):
            delivery.validate_contract(contract)

    def test_repair_review_basis_delta_refs_and_metrics(self):
        self.fixture.contract["controller_review_policy"] = "llm_evaluate"
        self.fixture.contract["declared_evidence_gaps"] = ["external literature not fetched"]
        self.fixture.contract["allowed_writes"].append("extra.txt")
        result = self.fixture.run(FAKE_START_CORRECT="1", FAKE_REVIEWER_REJECT_ONCE_CLEAN="1",
                                  FAKE_EXECUTOR_COUNTER_FILE="extra.txt")
        self.assertEqual(result.returncode, 0, result.stdout + result.stderr)
        state = self.fixture.saved()
        evidence = json.loads(self.fixture.state.joinpath(state["current_evidence"]).read_text())
        repair = evidence["repair_review"]
        self.assertFalse(repair["full_review_required"])
        self.assertEqual(repair["source_evidence"], "checkpoints/0001/attempt-01/evidence-03.json")
        self.assertTrue(repair["previous_verdict"]["findings"])
        self.assertNotIn("result.txt", repair["delta"], "unchanged result.txt is excluded from delta")
        self.assertIn("extra.txt", repair["delta"])
        self.assertEqual(evidence["artifact_refs"][0]["path"], "result.txt")
        self.assertEqual(evidence["artifact_refs"][0]["bytes"], 5)
        self.assertIn("external literature not fetched", evidence["evidence_gaps"])
        summary = delivery.usage_summary(state)
        self.assertEqual(summary["actual_totals"]["model_calls"], 7)
        self.assertEqual(summary["reconciliation_mismatches"], [])
        previous_bundle_path = self.fixture.state / "checkpoints/0001/attempt-01/review-bundle-03.json"
        current_bundle_path = self.fixture.state / evidence["review_bundle"]["path"]
        previous_bundle = json.loads(previous_bundle_path.read_text())
        current_bundle = json.loads(current_bundle_path.read_text())
        previous_bundle["required_artifacts"][0]["content"] = "wrong\n" + "same\n" * 99
        current_bundle["required_artifacts"][0]["content"] = "done\n" + "same\n" * 99
        previous_bundle_path.write_text(delivery.prompt_json_text(previous_bundle))
        current_bundle_path.write_text(delivery.prompt_json_text(current_bundle))
        instance = object.__new__(delivery.Delivery)
        instance.state_dir = str(self.fixture.state)
        instance.repository = str(self.fixture.state / "workspace")
        instance.state = state
        instance.state["review_bundle_payloads"][str(previous_bundle_path.relative_to(self.fixture.state))] = previous_bundle
        instance.state["review_bundle_payloads"][str(current_bundle_path.relative_to(self.fixture.state))] = current_bundle
        instance.contract = delivery.validate_contract(self.fixture.contract)
        repaired = instance.repair_review_context({**state["checkpoints"][0],
                                                   "attempts": state["checkpoints"][0]["attempts"][:-1]}, evidence)
        self.assertEqual(repaired["delta"]["result.txt"]["status"], "delta")
        self.assertIn("wrong", repaired["delta"]["result.txt"]["content"])
        self.assertIn("done", repaired["delta"]["result.txt"]["content"])

    def test_deterministic_tsv_unique_keys_and_links(self):
        claims = self.fixture.repository / "claims.tsv"
        sources = self.fixture.repository / "sources.tsv"
        claims.write_text("claim_id\tsource_id\nC1\tS1\nC1\tS1\nC3\tS9\n")
        sources.write_text("source_id\ttitle\nS1\tOne\n")
        rules = {"tsv": [{"path": "claims.tsv", "columns": 2, "unique_key": "claim_id"},
                         {"path": "sources.tsv", "columns": 2, "unique_key": "source_id"}],
                 "links": [{"from": "claims.tsv:source_id", "to": "sources.tsv:source_id"}]}
        violations = delivery.evaluate_deterministic_review(str(self.fixture.repository), rules)
        self.assertTrue(any("duplicates unique key" in item for item in violations))
        self.assertTrue(any("dangling link" in item for item in violations))
        claims.write_text("claim_id\tsource_id\nC1\tS1\nC2\tS1\nC3\tS1\n")
        self.assertEqual(delivery.evaluate_deterministic_review(str(self.fixture.repository), rules), [])
        claims.write_text("claim_id\tsource_id\nC1\tS2\nC2\tS1\nC3\tS1\n")
        self.assertTrue(any("duplicates unique key" in item for item in violations))
        sources.write_text("source_id\ttitle\nS1\tOne\nS2\tTwo\n")
        self.assertEqual(delivery.evaluate_deterministic_review(str(self.fixture.repository), rules), [])

    def test_deterministic_review_failure_blocks_reviewer(self):
        self.fixture.contract["deterministic_review"] = {
            "required_strings": [{"path": "result.txt", "values": ["done\n"]}],
            "forbidden_strings": [{"path": "result.txt", "values": ["wrong\n"]}]}
        self.fixture.contract["budgets"]["max_attempts_per_checkpoint"] = 1
        result = self.fixture.run(FAKE_UNSUPPORTED_AVOIDANCE="1")
        self.assertEqual(result.returncode, 5, result.stdout + result.stderr)
        self.assertEqual(self.fixture.saved()["status"], "blocked_budget")
        self.assertEqual(self.fixture.calls("reviewer"), [])
        state = self.fixture.saved()
        self.assertEqual(state["controller_turns"], 1)
        self.assertEqual(state["checkpoints"][0]["attempts"][0]["decision_source"], "deterministic_checks")
        evidence = json.loads(self.fixture.state.joinpath(state["current_evidence"]).read_text())
        self.assertTrue(evidence["deterministic_review"]["violations"])
        self.assertFalse(evidence["deterministic_ok"])

    def test_fresh_acceptance_uses_new_session_and_action(self):
        self.fixture.contract["controller_review_policy"] = "llm_evaluate"
        controller = self.fixture.contract["controller"]
        controller["controller_acceptance_mode"] = "fresh"
        self.fixture.contract["authorized_external_actions"][0] = delivery.role_action(
            "controller", "", controller)
        result = self.fixture.run(FAKE_START_CORRECT="1", FAKE_CONTROLLER_ACCEPTANCE_FRESH="1")
        self.assertEqual(result.returncode, 0, result.stdout + result.stderr)
        calls = self.fixture.calls("controller")
        self.assertEqual(len(calls), 2)
        self.assertNotIn("-S", calls[1]["argv"])
        self.assertIn("--agent-file", calls[1]["argv"])
        self.assertIn('"acceptance_mode":"fresh"',
                      delivery.role_action("controller", "", controller))
        self.assertTrue(self.fixture.saved()["controller_session_ids"])

    def test_doctor_and_build_transition(self):
        result = self.fixture.run(FAKE_START_CORRECT="1")
        self.assertEqual(result.returncode, 0, result.stdout + result.stderr)
        report = delivery.doctor_report(str(self.fixture.state))
        self.assertEqual(report["status"], "unchanged")
        self.assertEqual(report["product_writes"], 0)
        self.assertEqual(report["spawned_roles"], 0)
        self.assertEqual(report["spawned_checks"], 0)
        self.assertEqual(report["current_build"]["plugin_version"], delivery.VERSION)
        self.assertTrue(report["roles"])
        saved = copy.deepcopy(report["saved_build"])
        saved["git"]["head"] = "different-head"
        with self.assertRaises(delivery.ContractError):
            delivery.build_transition(saved, report["current_build"])
        saved["plugin_version"] = "older"
        transition = delivery.build_transition(saved, report["current_build"])
        self.assertEqual(transition["status"], "version_transition")

    def test_invalid_controller_decision_retry_has_no_new_calls(self):
        self.fixture.contract["controller_review_policy"] = "llm_evaluate"
        result = self.fixture.run(FAKE_START_CORRECT="1", FAKE_TWO_STAGE="1", FAKE_CONTROLLER_DONE_NONFINAL="1")
        self.assertEqual(result.returncode, 5, result.stdout + result.stderr)
        state = self.fixture.saved()
        self.assertEqual(state["status"], "needs_input")
        self.assertEqual(state["pending_owner_action"]["kind"], "invalid_controller_decision")
        intent_id = state["pending_owner_action"]["intent_id"]
        before = {role: len(self.fixture.calls(role)) for role in ("controller", "executor", "reviewer")}
        with unittest.mock.patch.dict(os.environ, self.fixture.environment()):
            retried = delivery.retry_controller_decision(str(self.fixture.state), intent_id)
            self.assertTrue(retried["retried"])
            repeated = delivery.retry_controller_decision(str(self.fixture.state), intent_id)
            self.assertTrue(repeated["idempotent"])
        self.assertEqual({role: len(self.fixture.calls(role)) for role in before}, before)
        self.assertEqual(self.fixture.saved()["status"], "ready")
        self.assertIsNone(self.fixture.saved()["pending_controller_decision"])
        self.assertFalse(self.fixture.repository.joinpath("result.txt").exists())

    def test_review_bundle_contains_new_file_and_raw_checks_and_scopes_prompts(self):
        self.fixture.contract["controller_review_policy"] = "llm_evaluate"
        self.fixture.contract["executor_context"] = {"paths": ["existing.txt"]}
        self.fixture.contract["executor_check_policy"] = "launcher_only"
        result = self.fixture.run(FAKE_START_CORRECT="1")
        self.assertEqual(result.returncode, 0, result.stdout + result.stderr)
        state = self.fixture.saved()
        evidence = json.loads(self.fixture.state.joinpath(state["current_evidence"]).read_text())
        bundle_metadata = evidence["review_bundle"]
        bundle_path = self.fixture.state / bundle_metadata["path"]
        self.assertEqual(delivery.sha256_file(str(bundle_path)), bundle_metadata["sha256"])
        bundle = json.loads(bundle_path.read_text())
        changed = next(item for item in bundle["changed_files"] if item["path"] == "result.txt")
        self.assertEqual(changed["content"], "done\n")
        self.assertEqual(changed["content_status"], "included")
        self.assertEqual(bundle["checks"][0]["stdout"]["content"], "")
        self.assertEqual(bundle["checks"][0]["stderr"]["content"], "")
        self.assertEqual(bundle["tree_sha256"], evidence["tree_sha256"])
        executor_prompt = next(self.fixture.state.glob("checkpoints/*/*/executor-turn-*/prompt.txt")).read_text()
        self.assertIn("pre-existing edit", executor_prompt)
        self.assertIn("launcher_only", executor_prompt)
        self.assertNotIn(str(self.fixture.directory / "kimi-home"), executor_prompt)
        self.assertNotIn(str(self.fixture.directory / "reviewer-codex-home"), executor_prompt)
        reviewer_prompt = next(self.fixture.state.glob("checkpoints/*/*/reviews/*/prompt.txt")).read_text()
        self.assertIn("Review bundle:", reviewer_prompt)
        self.assertNotIn(str(self.fixture.directory / "codex-home"), reviewer_prompt)
        resume_prompt = self.fixture.state.joinpath("turns/controller-0002/prompt.txt").read_text()
        self.assertIn("Contract SHA-256:", resume_prompt)
        self.assertNotIn("CONTRACT:", resume_prompt)
        self.assertLess(resume_prompt.count("executor-turn"), 2)
        self.assertIn("отчет", delivery.prompt_json_text({"path": "отчет"}))

    def test_review_bundle_tampering_blocks_acceptance(self):
        result = self.fixture.run(FAKE_START_CORRECT="1", FAKE_REVIEWER_BUNDLE_WRITE="1")
        self.assertEqual(result.returncode, 3, result.stdout + result.stderr)
        self.assertIn("review bundle content changed", result.stderr)
        self.assertFalse(self.fixture.repository.joinpath("result.txt").exists())

    def test_executor_context_validation_rejects_secret_missing_and_oversized_paths(self):
        self.fixture.repository.joinpath(".env").write_text("synthetic placeholder\n")
        scenarios = (".env", "missing.txt", "existing.txt")
        for path in scenarios:
            with self.subTest(path=path):
                context = {"paths": [path]}
                if path == "existing.txt":
                    context["max_file_bytes"] = 1
                contract = copy.deepcopy(self.fixture.contract)
                contract["executor_context"] = context
                with self.assertRaises(delivery.ContractError):
                    delivery.validate_contract(contract)

    def test_role_and_total_call_ceilings_stop_the_next_attempt(self):
        for role in ("controller", "executor", "reviewer", "check"):
            with self.subTest(role=role):
                fixture = self.fresh()
                fixture.contract["controller_review_policy"] = "llm_evaluate"
                if role == "controller":
                    fixture.contract["budgets"]["controller_turns"] = 1
                    extra = {"FAKE_START_CORRECT": "1"}
                    expected = "budget exhausted: controller_turns"
                elif role == "executor":
                    fixture.contract["budgets"]["executor_turns"] = 1
                    extra = {}
                    expected = "budget exhausted: executor_turns"
                elif role == "reviewer":
                    fixture.contract["reviewers"][0]["max_calls"] = 1
                    fixture.contract["allowed_writes"].append("extra.txt")
                    extra = {"FAKE_START_CORRECT": "1", "FAKE_REVIEWER_MODE": "reject-zero",
                             "FAKE_EXECUTOR_COUNTER_FILE": "extra.txt"}
                    expected = "reviewer budget exhausted: fresh"
                else:
                    fixture.contract["budgets"]["check_invocations"] = 1
                    extra = {}
                    expected = "budget exhausted: check_invocations"
                result = fixture.run(**extra)
                self.assertEqual(result.returncode, 5, result.stdout + result.stderr)
                self.assertIn(expected, result.stderr)
                attempts = fixture.saved()["checkpoints"][0]["attempts"]
                if attempts:
                    self.assertEqual(attempts[-1]["decision"], "rejected")
                self.assertFalse((fixture.repository / "result.txt").exists())
                if role != "check":
                    self.assertEqual(len(fixture.calls(role)), 1)
                else:
                    self.assertEqual(fixture.saved()["check_invocations"], 1)

    def test_second_attempt_external_check_stops_at_its_exact_ceiling(self):
        marker = self.fixture.directory / "external-check-count"
        check = self.fixture.contract["definition_of_done"]["checks"][0]
        check["external_call"] = True
        check["max_calls"] = 1
        check["command"] = [sys.executable, "-c",
                            "import pathlib,sys; pathlib.Path(sys.argv[1]).open('a').write('x\\n'); "
                            "sys.exit(pathlib.Path('result.txt').read_text() != 'done\\n')", str(marker)]
        self.fixture.contract["authorized_external_actions"].append(
            delivery.canonical_action("check", check["id"], check["command"]))
        result = self.fixture.run()
        self.assertEqual(result.returncode, 5, result.stdout + result.stderr)
        self.assertIn("check budget exhausted: content", result.stderr)
        self.assertEqual(marker.read_text(), "x\n")
        self.assertEqual(len(self.fixture.calls("executor")), 2)
        self.assertEqual(self.fixture.saved()["check_invocations"], 1)
        self.assertFalse((self.fixture.repository / "result.txt").exists())

    def test_reviewer_identity_mismatches_are_never_accepted(self):
        modes = ("wrong-model", "wrong-effort", "wrong-provider", "wrong-id", "ambiguous", "missing")
        for mode in modes:
            with self.subTest(mode=mode):
                fixture = self.fresh()
                fixture.contract["budgets"]["executor_turns"] = 1
                result = fixture.run(FAKE_START_CORRECT="1", FAKE_REVIEWER_ROLLOUT_MODE=mode)
                self.assertEqual(result.returncode, 3, result.stdout + result.stderr)
                self.assertEqual(len(fixture.calls("reviewer")), 1)
                state = fixture.saved()
                self.assertTrue(all(attempt["decision"] == "rejected" for attempt in state["checkpoints"][0]["attempts"]))
                review = state["active_attempt"]["reviews"][0] if state.get("active_attempt") else None
                if review is None:
                    evidence = json.loads((fixture.state / state["checkpoints"][0]["attempts"][-1]["evidence"]).read_text())
                    review = evidence["reviews"][0]
                self.assertIsNone(review["verdict"])
                self.assertIn("rollout", review["verdict_error"].lower())
                self.assertFalse((fixture.repository / "result.txt").exists())

    def test_reused_reviewer_thread_is_rejected(self):
        result = self.fixture.run(FAKE_START_CORRECT="1", FAKE_REVIEWER_REUSED="1")
        self.assertEqual(result.returncode, 3, result.stdout + result.stderr)
        self.assertEqual(len(self.fixture.calls("reviewer")), 1)
        state = self.fixture.saved()
        self.assertEqual(state["status"], "failed")
        self.assertEqual(state["checkpoints"][0]["attempts"], [])
        review = state["active_attempt"]["reviews"][0]
        self.assertIsNone(review["verdict"])
        self.assertIn("reused", review["verdict_error"])
        self.assertFalse((self.fixture.repository / "result.txt").exists())
        self.assertFalse((self.fixture.repository / "result.txt").exists())

    def test_reviewer_identity_change_between_review_and_acceptance_is_rejected(self):
        self.fixture.contract["budgets"]["executor_turns"] = 1
        real_validate = delivery.Delivery.validate_reviewer_verdict
        changed = [False]

        def mutate_identity(instance, candidate, *args, **kwargs):
            validated = real_validate(instance, candidate, *args, **kwargs)
            if not changed[0]:
                changed[0] = True
                rollout = next(pathlib.Path(self.fixture.contract["reviewers"][0]["home"]).rglob("rollout-*.jsonl"))
                events = [json.loads(line) for line in rollout.read_text().splitlines()]
                for event in reversed(events):
                    if event["type"] in ("session_meta", "turn_context"):
                        event["payload"]["model"] = "changed-after-review"
                        break
                rollout.write_text("".join(json.dumps(event) + "\n" for event in events))
            return validated

        with unittest.mock.patch.object(delivery.Delivery, "validate_reviewer_verdict", side_effect=mutate_identity, autospec=True):
            with self.assertRaisesRegex(delivery.DeliveryError, "saved rollout model, effort or provider differs"):
                self.fixture.run_in_process(FAKE_START_CORRECT="1")
        self.assertTrue(changed[0])
        state = self.fixture.saved()
        if state.get("active_attempt"):
            review = state["active_attempt"]["reviews"][0]
        else:
            evidence = json.loads((self.fixture.state / state["checkpoints"][0]["attempts"][-1]["evidence"]).read_text())
            review = evidence["reviews"][0]
        self.assertIn("identity changed between review and acceptance", review["verdict_error"])

    def test_forbidden_role_flags_fail_before_spawn(self):
        forbidden = ("--danger-full-access", "--dangerously-bypass-approvals-and-sandbox", "--trust", "--cloud",
                     "--remote", "--sandbox", "--agent-file", "--permission-mode", "workspace-write")
        for role, reviewer in (("controller", False), ("executor", False), ("reviewer fresh", True)):
            for flag in forbidden:
                with self.subTest(role=role, flag=flag), unittest.mock.patch.object(
                        subprocess, "Popen", side_effect=AssertionError("unexpected role spawn")):
                    command = [sys.executable, str(FAKE), "reviewer" if reviewer else role, flag]
                    with self.assertRaises(delivery.ContractError):
                        delivery.validate_command(command, role, reviewer=reviewer)

    def test_reviewer_original_and_state_writes_are_not_accepted(self):
        for variable, expected in (("FAKE_REVIEWER_ORIGINAL_WRITE", "changed the original repository"),
                                   ("FAKE_REVIEWER_EVIDENCE_WRITE", "evidence input changed")):
            with self.subTest(variable=variable):
                fixture = self.fresh()
                fixture.contract["budgets"]["executor_turns"] = 1
                result = fixture.run(FAKE_START_CORRECT="1", **{variable: "1"})
                self.assertEqual(result.returncode, 3, result.stdout + result.stderr)
                self.assertIn(expected, result.stderr)
                self.assertNotEqual(fixture.saved()["phase"], "completed")

    def test_synthetic_secret_is_isolated_from_children_and_persistence(self):
        marker = "synthetic-offline-secret-marker"
        (self.fixture.repository / ".env").write_text(marker + "\n")
        for spec in [self.fixture.contract["controller"], self.fixture.contract["executor"]] + self.fixture.contract["reviewers"]:
            home = pathlib.Path(spec["home"])
            home.mkdir(mode=0o700)
            (home / "auth.json").write_text(marker + "\n")
        with unittest.mock.patch.dict(os.environ, {"FIXTURE_API_KEY": marker}):
            result = self.fixture.run(FAKE_START_CORRECT="1", FAKE_ISOLATION_PROBE="1")
        self.assertEqual(result.returncode, 0, result.stdout + result.stderr)
        self.assertEqual((self.fixture.state / "workspace" / ".env").read_bytes(), b"")
        executor_log = next(self.fixture.state.glob("checkpoints/*/*/executor-turn-*/stdout.json")).read_text()
        self.assertIn("child_environment_isolated=True", executor_log)
        self.assertIn("workspace_dotenv_empty=True", executor_log)
        for path in self.fixture.state.rglob("*"):
            if path.is_file() and not stat.S_ISFIFO(path.lstat().st_mode):
                self.assertNotIn(marker.encode(), path.read_bytes(), str(path))
        self.assertEqual(self.fixture.state.stat().st_mode & 0o077, 0)

    def test_complete_offline_smoke_with_rejection_reconciliation_and_status_handoff(self):
        self.fixture.write_contract()
        with unittest.mock.patch("sd_engine.process.run_process", side_effect=AssertionError("dry-run spawned a process")):
            plan = delivery.validate_dry_run(str(self.fixture.contract_path), str(self.fixture.state))
        self.assertTrue(plan["valid"])
        self.assertEqual((plan["spawned_roles"], plan["spawned_checks"]), (0, 0))
        self.assertFalse(self.fixture.state.exists())

        marker = self.fixture.directory / "smoke-external-effects"
        check = self.fixture.contract["definition_of_done"]["checks"][0]
        check["external_call"] = True
        check["command"] = [sys.executable, "-c",
                            "import pathlib,sys; pathlib.Path(sys.argv[1]).open('a').write('x\\n'); "
                            "sys.exit(pathlib.Path('result.txt').read_text() != 'done\\n')", str(marker)]
        self.fixture.contract["authorized_external_actions"].append(
            delivery.canonical_action("check", check["id"], check["command"]))
        real_atomic = delivery.atomic_json
        captured = []
        check_results = [0]

        def before_second_process(path, value):
            if str(path).endswith("process.json") and "/checks/" in str(path):
                check_results[0] += 1
                if check_results[0] == 2:
                    captured.append(copy.deepcopy(value))
                    raise KeyboardInterrupt()
            real_atomic(path, value)

        with unittest.mock.patch("sd_engine.files.atomic_json", side_effect=before_second_process):
            with self.assertRaises(delivery.Interrupted):
                self.fixture.run_in_process()
        self.assertEqual(marker.read_text(), "x\nx\n")
        executors = self.fixture.calls("executor")
        self.assertEqual(len(executors), 2)
        self.assertEqual(executors[1]["argv"][:2], ["resume", "abcdefab-cdef-4abc-8def-abcdefabcdef"])
        intent_id = self.fixture.saved()["intents"][-1]["intent_id"]
        self.fixture.reconcile(intent_id, "completed", "accept_result", captured[0])
        self.assertEqual(self.fixture.run_in_process(), 0)
        self.assertEqual(marker.read_text(), "x\nx\n")
        self.assertEqual(len(self.fixture.calls("executor")), 2)
        self.assertEqual(len(self.fixture.calls("reviewer")), 1)
        attempts = self.fixture.saved()["checkpoints"][0]["attempts"]
        self.assertEqual([attempt["decision"] for attempt in attempts], ["rejected", "accepted"])
        self.assertEqual((self.fixture.repository / "result.txt").read_text(), "done\n")
        self.assertEqual((self.fixture.repository / "existing.txt").read_text(), "pre-existing edit\n")
        self.assertEqual((self.fixture.repository / "untracked.txt").read_text(), "preserve me\n")
        calls_before_status = {role: len(self.fixture.calls(role)) for role in ("controller", "executor", "reviewer")}
        status = subprocess.run([sys.executable, str(LAUNCHER), "status", "--state-dir", str(self.fixture.state),
                                 "--json"], capture_output=True, text=True, env=self.fixture.environment(), timeout=15)
        self.assertEqual(status.returncode, 0, status.stdout + status.stderr)
        self.assertEqual(json.loads(status.stdout)["phase"], "completed")
        self.assertEqual({role: len(self.fixture.calls(role)) for role in calls_before_status}, calls_before_status)

    def test_reconciled_external_check_recovers_without_duplicate_and_is_idempotent(self):
        check = self.fixture.contract["definition_of_done"]["checks"][0]
        check["external_call"] = True
        self.fixture.contract["authorized_external_actions"].append(
            delivery.canonical_action("check", check["id"], check["command"]))
        real_atomic = delivery.atomic_json
        captured = []
        stopped = [False]

        def before_process(path, value):
            if str(path).endswith("process.json") and "/checks/" in str(path) and not stopped[0]:
                stopped[0] = True
                captured.append(copy.deepcopy(value))
                raise KeyboardInterrupt()
            real_atomic(path, value)

        with unittest.mock.patch("sd_engine.files.atomic_json", side_effect=before_process):
            with self.assertRaises(delivery.Interrupted):
                self.fixture.run_in_process(FAKE_START_CORRECT="1")
        intent_id = self.fixture.saved()["intents"][-1]["intent_id"]
        invocations = self.fixture.saved()["check_invocations"]
        reconciled = self.fixture.reconcile(intent_id, "completed", "accept_result", captured[0])
        self.assertFalse(reconciled["idempotent"])
        repeated = self.fixture.reconcile(intent_id, "completed", "accept_result", captured[0])
        self.assertTrue(repeated["idempotent"])
        with self.assertRaisesRegex(delivery.DeliveryError, "conflicting reconciliation"):
            self.fixture.reconcile(intent_id, "ambiguous", "keep_stopped")
        self.assertEqual(self.fixture.run_in_process(FAKE_START_CORRECT="1"), 0)
        self.assertEqual(self.fixture.saved()["check_invocations"], invocations)

    def test_rejected_and_ambiguous_reconciliation_stays_stopped_across_new_runs(self):
        marker = self.fixture.directory / "one-external-effect"
        check = self.fixture.contract["definition_of_done"]["checks"][0]
        check["external_call"] = True
        check["command"] = [sys.executable, "-c",
                            "import pathlib,sys; pathlib.Path(sys.argv[1]).write_text('called'); sys.exit(0)", str(marker)]
        self.fixture.contract["authorized_external_actions"].append(
            delivery.canonical_action("check", check["id"], check["command"]))
        real_atomic = delivery.atomic_json
        stopped = [False]

        def before_process(path, value):
            if str(path).endswith("process.json") and "/checks/" in str(path) and not stopped[0]:
                stopped[0] = True
                raise KeyboardInterrupt()
            real_atomic(path, value)

        with unittest.mock.patch("sd_engine.files.atomic_json", side_effect=before_process):
            with self.assertRaises(delivery.Interrupted):
                self.fixture.run_in_process(FAKE_START_CORRECT="1")
        intent_id = self.fixture.saved()["intents"][-1]["intent_id"]
        invalid = {"argv": []}
        with self.assertRaises(delivery.DeliveryError):
            self.fixture.reconcile(intent_id, "completed", "accept_result", invalid)
        self.fixture.reconcile(intent_id, "ambiguous", "keep_stopped")
        self.assertTrue(self.fixture.reconcile(intent_id, "ambiguous", "keep_stopped")["idempotent"])
        with self.assertRaisesRegex(delivery.DeliveryError, "remains stopped"):
            self.fixture.run_in_process(FAKE_START_CORRECT="1")
        other_state = self.fixture.directory / "other-state"
        other = delivery.Delivery(str(self.fixture.contract_path), str(other_state))
        with self.assertRaisesRegex(delivery.DeliveryError, "equivalent external action is unresolved"):
            other.guard_cross_run_intent("check", check["id"], check["command"])
        dry_state = self.fixture.directory / "dry-run-state"
        with self.assertRaisesRegex(delivery.DeliveryError, "equivalent external action is unresolved"):
            delivery.validate_dry_run(str(self.fixture.contract_path), str(dry_state))
        self.assertFalse(dry_state.exists())
        self.assertEqual(marker.read_text(), "called")

    def test_interrupted_reconciliation_replays_its_journal_without_a_call(self):
        real_run_process = delivery.run_process
        stopped = [False]

        def before_executor(command, *args, **kwargs):
            if "executor" in command and not stopped[0]:
                stopped[0] = True
                raise KeyboardInterrupt()
            return real_run_process(command, *args, **kwargs)

        with unittest.mock.patch("sd_engine.process.run_process", side_effect=before_executor):
            with self.assertRaises(delivery.Interrupted):
                self.fixture.run_in_process(FAKE_START_CORRECT="1")
        intent_id = self.fixture.saved()["intents"][-1]["intent_id"]
        real_event = delivery.Delivery.event
        interrupted = [False]

        def interrupt_event(instance, kind, **details):
            if kind == "intent_reconciled" and not interrupted[0]:
                interrupted[0] = True
                raise KeyboardInterrupt()
            return real_event(instance, kind, **details)

        with unittest.mock.patch.object(delivery.Delivery, "event", side_effect=interrupt_event, autospec=True):
            with self.assertRaises(KeyboardInterrupt), unittest.mock.patch("sd_engine.process.run_process", side_effect=AssertionError("reconciliation spawned a process")):
                self.fixture.reconcile(intent_id, "not_started", "allow_retry")
        self.assertTrue(interrupted[0])
        repeated = self.fixture.reconcile(intent_id, "not_started", "allow_retry")
        self.assertFalse(repeated["idempotent"])
        self.assertEqual(self.fixture.run_in_process(FAKE_START_CORRECT="1"), 0)
        self.assertEqual(len(self.fixture.calls("executor")), 1)

    def test_dry_run_has_zero_role_or_check_spawns_and_no_writes(self):
        self.fixture.contract["repository"] = "repository"
        self.fixture.write_contract()
        before = delivery.snapshot_tree(str(self.fixture.repository))
        real_popen = subprocess.Popen

        def guarded_popen(command, *args, **kwargs):
            rendered = [str(item) for item in command]
            if str(FAKE) in rendered or any("unittest.defaultTestLoader" in item for item in rendered):
                raise AssertionError("dry-run spawned a role or check")
            return real_popen(command, *args, **kwargs)

        with unittest.mock.patch("sd_engine.process.run_process", side_effect=AssertionError("dry-run run_process")), \
                unittest.mock.patch.object(delivery.subprocess, "Popen", side_effect=guarded_popen):
            result = delivery.validate_dry_run(str(self.fixture.contract_path), str(self.fixture.state))
        self.assertTrue(result["valid"])
        self.assertEqual(result["spawned_roles"], 0)
        self.assertEqual(result["spawned_checks"], 0)
        self.assertEqual(result["repository"], os.path.realpath(self.fixture.repository))
        self.assertEqual(len(result["planned_calls"]), 4)
        self.assertFalse(self.fixture.state.exists())
        self.assertEqual(delivery.snapshot_tree(str(self.fixture.repository)), before)
        completed = subprocess.run([sys.executable, str(LAUNCHER), "validate", str(self.fixture.contract_path),
                                    "--state-dir", str(self.fixture.state), "--json"],
                                   capture_output=True, text=True, env=self.fixture.environment(), timeout=15)
        self.assertEqual(completed.returncode, 0, completed.stdout + completed.stderr)
        self.assertEqual(json.loads(completed.stdout)["contract_sha256"], result["contract_sha256"])
        self.assertEqual(self.fixture.calls("controller"), [])

    def test_unconfirmed_new_run_stops_before_a_role(self):
        self.fixture.write_contract()
        result = subprocess.run([sys.executable, str(LAUNCHER), "run", str(self.fixture.contract_path),
                                 "--state-dir", str(self.fixture.state)], capture_output=True, text=True,
                                env=self.fixture.environment(), timeout=15)
        self.assertEqual(result.returncode, 2)
        self.assertIn("confirm-contract-sha256", result.stderr)
        self.assertEqual(self.fixture.calls("controller"), [])

    def test_oversized_verdict_never_becomes_accepted_evidence(self):
        result = self.fixture.run(FAKE_START_CORRECT="1", FAKE_REVIEWER_LARGE="1")
        self.assertEqual(result.returncode, 5, result.stdout + result.stderr)
        state = self.fixture.saved()
        self.assertEqual(state["status"], "awaiting_owner")
        self.assertEqual(state["pending_owner_action"]["kind"], "reviewer_protocol_failed")
        self.assertEqual(state["checkpoints"][0]["attempts"], [])
        self.assertEqual(state["reviewer_calls"], 3)
        processes = sorted(self.fixture.state.glob("checkpoints/0001/attempt-01/reviews/fresh-turn-*/process.json"))
        self.assertEqual(len(processes), 3)
        for path in processes:
            process = json.loads(path.read_text())
            self.assertIsNone(process["verdict"])
            self.assertTrue(process["verdict_error"])
        self.assertFalse((self.fixture.repository / "result.txt").exists())

    def test_initialization_deadline_stops_before_roles_or_original_writes(self):
        self.addCleanup(setattr, sd_runtime, "WALL_DEADLINE", sd_runtime.WALL_DEADLINE)
        real_copy = delivery.copy_repository_tree

        def expire_after_copy(*args, **kwargs):
            result = real_copy(*args, **kwargs)
            sd_runtime.WALL_DEADLINE = time.monotonic() - 1
            return result

        with unittest.mock.patch("sd_engine.snapshots.copy_repository_tree", side_effect=expire_after_copy):
            with self.assertRaisesRegex(delivery.DeliveryError, "wall-clock budget"):
                self.fixture.run_in_process(FAKE_START_CORRECT="1")
        self.assertEqual(self.fixture.calls("controller"), [])
        self.assertFalse((self.fixture.repository / "result.txt").exists())

    def test_nested_case_variant_git_write_is_rejected_under_a_broad_glob(self):
        self.fixture.contract["allowed_writes"] = ["src", "src/**", "result.txt"]
        result = self.fixture.run(FAKE_GIT_WRITE_PATH="src/.GiT/config")
        self.assertEqual(result.returncode, 3, result.stdout + result.stderr)
        self.assertIn("Git metadata", result.stderr)
        self.assertFalse((self.fixture.repository / "src").exists())

    def test_schema1_validate_reports_candidate_without_writes(self):
        self.fixture.contract_path.write_text(delivery.json_text(self.legacy_contract()))
        result = delivery.validate_dry_run(str(self.fixture.contract_path), str(self.fixture.state))
        self.assertFalse(result["valid"])
        self.assertTrue(result["migration_required"])
        self.assertIn("controller.home", result["missing_fields"])
        self.assertIn("budgets.check_invocations", result["missing_fields"])
        self.assertEqual(result["candidate"]["schema_version"], 2)
        self.assertEqual((result["spawned_roles"], result["spawned_checks"], result["state_writes"]), (0, 0, 0))
        self.assertFalse(self.fixture.state.exists())

    def test_owner_confirmed_migration_resumes_and_repeated_migrate_is_idempotent(self):
        self.fixture.contract["controller_review_policy"] = "llm_evaluate"
        self.interrupt_before_executor()
        legacy_process = json.loads(next(self.fixture.state.glob("turns/controller-*/process.json")).read_text())
        self.assertNotIn("usage", legacy_process)
        self.assertFalse((self.fixture.state / "original-secrets.json").exists())
        self.assertFalse((self.fixture.state / "workspace-secrets.json").exists())
        controller_calls = len(self.fixture.calls("controller"))
        validation_state = self.fixture.directory / "migration-validation-state"
        validation = delivery.validate_dry_run(str(self.fixture.contract_path), str(validation_state))
        self.assertTrue(validation["valid"])
        self.assertFalse(validation_state.exists())
        digest = validation["contract_sha256"]
        completed = subprocess.run([sys.executable, str(LAUNCHER), "migrate", str(self.fixture.contract_path),
                                    "--state-dir", str(self.fixture.state), "--confirm-contract-sha256", digest,
                                    "--json"], capture_output=True, text=True, env=self.fixture.environment(), timeout=15)
        self.assertEqual(completed.returncode, 0, completed.stdout + completed.stderr)
        result = json.loads(completed.stdout)
        self.assertTrue(result["migrated"])
        self.assertGreaterEqual(result["intents_preserved"], 1)
        self.assertTrue((self.fixture.state / "migration" / "state-v1.json").is_file())
        migrated_state = self.fixture.saved()
        legacy_controller = next(item for item in migrated_state["intents"] if item["kind"] == "controller")
        self.assertEqual(legacy_controller["actual"]["availability"], "known")
        self.assertEqual(legacy_controller["actual"]["total_tokens"], 2)
        for label in ("original", "workspace"):
            ledger = self.fixture.state / f"{label}-secrets.json"
            self.assertTrue(ledger.is_file())
            self.assertEqual(migrated_state["secret_ledger_sha256"][label], delivery.sha256_file(str(ledger)))
        repeated = self.migrate()
        self.assertEqual(repeated, {"migrated": False, "idempotent": True, "schema_version": 2})
        self.assertEqual(self.fixture.run_in_process(FAKE_START_CORRECT="1"), 0)
        calls = self.fixture.calls("controller")
        self.assertGreater(len(calls), controller_calls)
        self.assertEqual(sum(any("CURRENT PHASE: plan\n" in argument for argument in call["argv"])
                             for call in calls), 1)
        self.assertEqual((self.fixture.repository / "result.txt").read_text(), "done\n")

    def test_migration_rejects_wrong_digest_and_repository(self):
        legacy = self.interrupt_before_executor()
        with self.assertRaisesRegex(delivery.ContractError, "confirm-contract-sha256"):
            delivery.migrate_state(str(self.fixture.contract_path), str(self.fixture.state), "0" * 64)
        legacy["repository"] = str(self.fixture.directory / "different-repository")
        (self.fixture.state / "state.json").write_text(delivery.json_text(legacy))
        with self.assertRaisesRegex(delivery.ContractError, "repository differs"):
            self.migrate()
        self.assertEqual(self.fixture.saved()["schema_version"], 1)

    def test_interrupted_migration_replays_backup_and_completes_journal(self):
        self.interrupt_before_executor()
        real_atomic = delivery.atomic_json
        interrupted = [False]

        def interrupt_completion(path, value):
            if str(path).endswith("migration/journal.json") and value.get("status") == "completed" \
                    and not interrupted[0]:
                interrupted[0] = True
                raise KeyboardInterrupt()
            return real_atomic(path, value)

        with unittest.mock.patch("sd_engine.files.atomic_json", side_effect=interrupt_completion):
            with self.assertRaises(KeyboardInterrupt):
                self.migrate()
        self.assertTrue(interrupted[0])
        self.assertEqual(self.fixture.saved()["schema_version"], 2)
        self.assertEqual((self.fixture.state / "migration" / "journal.json").read_text() and
                         json.loads((self.fixture.state / "migration" / "journal.json").read_text())["status"],
                         "prepared")
        repeated = self.migrate()
        self.assertTrue(repeated["idempotent"])
        journal = json.loads((self.fixture.state / "migration" / "journal.json").read_text())
        self.assertEqual(journal["status"], "completed")

    def test_legacy_unresolved_external_action_blocks_duplicate_across_runs(self):
        self.interrupt_before_external_check()
        migrated = self.migrate()
        self.assertEqual(migrated["unresolved_intents"], 1)
        intent = next(item for item in self.fixture.saved()["intents"] if item["status"] == "started")
        other = delivery.Delivery(str(self.fixture.contract_path), str(self.fixture.directory / "other-state"))
        with self.assertRaisesRegex(delivery.DeliveryError, "equivalent external action is unresolved"):
            other.guard_cross_run_intent("check", intent["name"], intent["argv"])
        with self.assertRaisesRegex(delivery.DeliveryError, "no saved result|requires owner reconciliation"):
            self.fixture.run_in_process(FAKE_START_CORRECT="1")
        self.assertEqual(self.fixture.saved()["check_invocations"], 1)

    def test_legacy_not_started_action_can_resume_only_after_allow_retry(self):
        self.interrupt_before_external_check()
        self.migrate()
        legacy_executor = next(item for item in self.fixture.saved()["intents"] if item["kind"] == "executor")
        self.assertEqual(legacy_executor["actual"]["availability"], "known")
        self.assertEqual(legacy_executor["actual"]["total_tokens"], 2)
        intent = next(item for item in self.fixture.saved()["intents"] if item["status"] == "started")
        self.fixture.reconcile(intent["intent_id"], "not_started", "allow_retry")
        self.assertEqual(self.fixture.run_in_process(FAKE_START_CORRECT="1"), 0)
        self.assertEqual(self.fixture.saved()["check_invocations"], 2)
        self.assertEqual((self.fixture.repository / "result.txt").read_text(), "done\n")

    def test_completed_schema1_status_is_readable_without_migration(self):
        self.assertEqual(self.fixture.run_in_process(FAKE_START_CORRECT="1"), 0)
        self.convert_saved_run_to_v1()
        completed = subprocess.run([sys.executable, str(LAUNCHER), "status", "--state-dir", str(self.fixture.state),
                                    "--json"], capture_output=True, text=True, env=self.fixture.environment(), timeout=15)
        self.assertEqual(completed.returncode, 0, completed.stdout + completed.stderr)
        self.assertEqual(json.loads(completed.stdout)["schema_version"], 1)
        with self.assertRaisesRegex(delivery.ContractError, "needs no migration"):
            self.migrate()


    def test_codex_resume_argv_omits_the_initial_only_color_flag(self):
        result = self.fixture.run()
        self.assertEqual(result.returncode, 0, result.stdout + result.stderr)
        calls = self.fixture.calls("executor")
        self.assertEqual(len(calls), 2)
        self.assertIn("--color", calls[0]["argv"])
        self.assertNotIn("resume", calls[0]["argv"])
        self.assertEqual(calls[1]["argv"][0], "resume")
        self.assertNotIn("--color", calls[1]["argv"])

    def test_cross_run_role_identity_is_stable_and_legacy_entries_fail_closed(self):
        real_run_process = delivery.run_process

        def interrupt(command, *args, **kwargs):
            if "executor" in command:
                raise KeyboardInterrupt()
            return real_run_process(command, *args, **kwargs)

        with unittest.mock.patch("sd_engine.process.run_process", side_effect=interrupt):
            with self.assertRaises(delivery.Interrupted):
                self.fixture.run_in_process(FAKE_START_CORRECT="1")
        other = delivery.Delivery(str(self.fixture.contract_path), str(self.fixture.directory / "other-state"))
        executor = self.fixture.contract["executor"]
        with self.assertRaisesRegex(delivery.DeliveryError, "equivalent external action is unresolved"):
            other.guard_cross_run_intent("executor", "", ["generated", "resume", "argv"], executor)
        with self.assertRaisesRegex(delivery.DeliveryError, "equivalent external action is unresolved"):
            delivery.validate_dry_run(str(self.fixture.contract_path), str(self.fixture.directory / "dry-state"))
        changed = copy.deepcopy(executor)
        changed["model"] = "different-model"
        other.guard_cross_run_intent("executor", "", ["another", "generated", "argv"], changed)
        index_path = pathlib.Path(other.intent_index_path())
        index = json.loads(index_path.read_text())
        for record in index["intents"]:
            if record["kind"] == "executor":
                record.pop("action")
                record["action_sha256"] = "0" * 64
        index_path.write_text(delivery.json_text(index))
        with self.assertRaisesRegex(delivery.DeliveryError, "equivalent external action is unresolved"):
            other.guard_cross_run_intent("executor", "", ["another", "generated", "argv"], changed)

    def test_secret_file_writes_are_rejected_before_acceptance(self):
        for target in ("original", "workspace"):
            with self.subTest(target=target):
                fixture = self.fresh()
                (fixture.repository / ".env").write_text("synthetic-fixture-value\n")
                real_run_process = delivery.run_process

                def mutate_after_reviewer(command, *args, **kwargs):
                    result = real_run_process(command, *args, **kwargs)
                    if "reviewer" in command:
                        root = fixture.repository if target == "original" else fixture.state / "workspace"
                        with root.joinpath(".env").open("a") as stream:
                            stream.write("changed\n")
                    return result

                with unittest.mock.patch("sd_engine.process.run_process", side_effect=mutate_after_reviewer):
                    with self.assertRaisesRegex(delivery.DeliveryError, "changed .* secret-file metadata"):
                        fixture.run_in_process(FAKE_START_CORRECT="1")
                self.assertNotEqual(fixture.saved()["phase"], "completed")

    def test_secret_ledger_replacement_cannot_hide_secret_writes(self):
        for target in ("original", "workspace"):
            with self.subTest(target=target):
                fixture = self.fresh()
                (fixture.repository / ".env").write_text("synthetic-fixture-value\n")
                real_run_process = delivery.run_process

                def mutate_secret_and_ledger(command, *args, **kwargs):
                    result = real_run_process(command, *args, **kwargs)
                    if "reviewer" in command:
                        root = fixture.repository if target == "original" else fixture.state / "workspace"
                        with root.joinpath(".env").open("a") as stream:
                            stream.write("changed\n")
                        ledger = fixture.state / f"{target}-secrets.json"
                        delivery.atomic_json(str(ledger), delivery.secret_metadata(str(root)))
                    return result

                with unittest.mock.patch("sd_engine.process.run_process", side_effect=mutate_secret_and_ledger):
                    with self.assertRaisesRegex(delivery.DeliveryError, "changed or removed .* secret metadata ledger"):
                        fixture.run_in_process(FAKE_START_CORRECT="1")
                self.assertNotEqual(fixture.saved()["phase"], "completed")

    def test_interrupted_initialization_does_not_trust_a_reconstructed_secret_ledger(self):
        (self.fixture.repository / ".env").write_text("synthetic-fixture-value\n")

        def interrupt_before_original_ledger(contract, state_dir):
            baseline, record = delivery.inspect_repository(contract)
            delivery.atomic_json(os.path.join(state_dir, "preflight.json"), record)
            delivery.atomic_json(os.path.join(state_dir, "baseline.json"), baseline)
            raise KeyboardInterrupt()

        with unittest.mock.patch("sd_engine.gitrepo.preflight", side_effect=interrupt_before_original_ledger):
            with self.assertRaises(delivery.Interrupted):
                self.fixture.run_in_process(FAKE_START_CORRECT="1")
        self.assertTrue((self.fixture.state / "baseline.json").is_file())
        self.assertFalse((self.fixture.state / "original-secrets.json").exists())
        with (self.fixture.repository / ".env").open("a") as stream:
            stream.write("post-interruption-change\n")
        with self.assertRaisesRegex(delivery.DeliveryError, "trusted original secret metadata is missing"):
            self.fixture.run_in_process(FAKE_START_CORRECT="1")
        self.assertEqual(self.fixture.calls("controller"), [])

    def test_validate_rejects_cli_homes_overlapping_repository_or_state(self):
        for scenario in ("home-inside-repository", "state-inside-home", "repository-inside-home"):
            with self.subTest(scenario=scenario):
                fixture = self.fresh()
                state = fixture.state
                if scenario == "home-inside-repository":
                    fixture.contract["controller"]["home"] = str(fixture.repository / "kimi-home")
                elif scenario == "state-inside-home":
                    home = fixture.directory / "controller-home"
                    fixture.contract["controller"]["home"] = str(home)
                    state = home / "state"
                else:
                    fixture.contract["controller"]["home"] = str(fixture.directory)
                fixture.write_contract()
                with self.assertRaisesRegex(delivery.ContractError, "CLI homes must be disjoint"):
                    delivery.validate_dry_run(str(fixture.contract_path), str(state))
                self.assertFalse(state.exists())
                self.assertEqual(fixture.calls("controller"), [])

    def test_metered_check_usage_is_persisted_and_admits_the_next_paid_role(self):
        check = self.fixture.contract["definition_of_done"]["checks"][0]
        usage = {"input_tokens": 1, "output_tokens": 0, "total_tokens": 1, "cost_usd": "0.01"}
        check.update({"external_call": True, "estimated_tokens": 1,
                      "command": [sys.executable, "-c", "import sys; sys.stdout.write(sys.argv[1])",
                                  json.dumps({"usage": usage})]})
        self.fixture.contract["authorized_external_actions"].append(
            delivery.canonical_action("check", check["id"], check["command"]))
        result = self.fixture.run(FAKE_START_CORRECT="1")
        self.assertEqual(result.returncode, 0, result.stdout + result.stderr)
        self.assertEqual(len(self.fixture.calls("reviewer")), 1)
        process = json.loads(next(self.fixture.state.glob("checkpoints/*/*/checks/*/process.json")).read_text())
        self.assertEqual(process["usage"], usage)
        intent = next(item for item in self.fixture.saved()["intents"] if item["kind"] == "check")
        self.assertEqual(intent["actual"]["availability"], "known")
        self.assertEqual(intent["actual"]["total_tokens"], 1)

    def test_metered_check_without_valid_usage_blocks_the_next_paid_role(self):
        for output in ("not-json", json.dumps({"result": "ok"}), json.dumps({"usage": "unknown"})):
            with self.subTest(output=output):
                fixture = self.fresh()
                fixture.contract["budgets"].pop("max_total_tokens", None)
                check = fixture.contract["definition_of_done"]["checks"][0]
                check.update({"external_call": True, "estimated_tokens": 1,
                              "command": [sys.executable, "-c", "import sys; sys.stdout.write(sys.argv[1])", output]})
                fixture.contract["authorized_external_actions"].append(
                    delivery.canonical_action("check", check["id"], check["command"]))
                result = fixture.run(FAKE_START_CORRECT="1")
                self.assertEqual(result.returncode, 3, result.stdout + result.stderr)
                self.assertIn("actual usage is unreconciled", result.stderr)
                self.assertEqual(fixture.calls("reviewer"), [])
                process = json.loads(next(fixture.state.glob("checkpoints/*/*/checks/*/process.json")).read_text())
                self.assertIn("usage", process)
                self.assertIsNone(process["usage"])

    def test_nonpositive_or_nonfinite_estimates_fail_contract_validation(self):
        invalid_estimates = (-100, 0, True, "1", 1.5)
        for value in invalid_estimates:
            with self.subTest(field="check.estimated_tokens", value=value):
                contract = copy.deepcopy(self.fixture.contract)
                contract["definition_of_done"]["checks"][0]["estimated_tokens"] = value
                with self.assertRaisesRegex(delivery.ContractError, "estimated_tokens must be a positive integer"):
                    delivery.validate_contract(contract)
        for value in ("-1", "0", "NaN", "Infinity", 1, None):
            with self.subTest(field="role.estimated_cost_usd", value=value):
                contract = copy.deepcopy(self.fixture.contract)
                contract["executor"]["estimated_cost_usd"] = value
                with self.assertRaisesRegex(delivery.ContractError, "positive finite decimal"):
                    delivery.validate_contract(contract)
            with self.subTest(field="budget.max_cost_usd", value=value):
                contract = copy.deepcopy(self.fixture.contract)
                contract["budgets"]["max_cost_usd"] = value
                with self.assertRaisesRegex(delivery.ContractError, "positive finite decimal"):
                    delivery.validate_contract(contract)
        contract = self.real_contract()
        for spec in [contract["controller"], contract["executor"]] + contract["reviewers"]:
            spec["provider_spend_limit"] = {
                "provider": spec.get("service_vendor", spec["provider"]), "cap": "1.00",
                "currency": "USD", "confirmed_at": "2026-12-12T00:00:00Z"}
        contract["executor"]["provider_spend_limit"]["cap"] = "Infinity"
        with unittest.mock.patch("sd_engine.runtime.offline_fake_enabled", return_value=False):
            with self.assertRaisesRegex(delivery.ContractError, "provider_spend_limit.cap.*positive finite"):
                delivery.validate_contract(contract)

    def test_subscription_access_needs_no_spend_attestation(self):
        contract = self.real_contract()
        specs = [contract["controller"], contract["executor"]] + contract["reviewers"]
        for spec in specs:
            spec["access_mode"] = "subscription"
        with unittest.mock.patch("sd_engine.runtime.offline_fake_enabled", return_value=False):
            validated = delivery.validate_contract(contract, enforce_reviewer_floor=False)
        validated_specs = [validated["controller"], validated["executor"]] + validated["reviewers"]
        self.assertTrue(all(spec["access_mode"] == "subscription" for spec in validated_specs))
        self.assertTrue(all("provider_spend_limit" not in spec for spec in validated_specs))
        self.assertTrue(all("access_mode" not in action
                            for action in validated["authorized_external_actions"]))

    def test_metered_api_attestation_is_optional_and_legacy_contracts_remain_valid(self):
        explicit = self.real_contract()
        specs = [explicit["controller"], explicit["executor"]] + explicit["reviewers"]
        for spec in specs:
            spec["access_mode"] = "metered_api"
        with unittest.mock.patch("sd_engine.runtime.offline_fake_enabled", return_value=False):
            validated = delivery.validate_contract(explicit, enforce_reviewer_floor=False)
        self.assertTrue(all(spec["access_mode"] == "metered_api" for spec in
                            [validated["controller"], validated["executor"]] + validated["reviewers"]))

        legacy = self.real_contract()
        for spec in [legacy["controller"], legacy["executor"]] + legacy["reviewers"]:
            spec["provider_spend_limit"] = {
                "provider": spec.get("service_vendor", spec["provider"]), "cap": "1.00",
                "currency": "USD", "confirmed_at": "2026-12-15T00:00:00Z"}
        with unittest.mock.patch("sd_engine.runtime.offline_fake_enabled", return_value=False):
            validated = delivery.validate_contract(legacy, enforce_reviewer_floor=False)
        self.assertTrue(all(spec["access_mode"] == "metered_api" for spec in
                            [validated["controller"], validated["executor"]] + validated["reviewers"]))

        for scenario in ("missing", "invalid", "subscription-attestation"):
            contract = self.real_contract()
            specs = [contract["controller"], contract["executor"]] + contract["reviewers"]
            if scenario == "invalid":
                for spec in specs:
                    spec["access_mode"] = "unspecified"
            elif scenario == "subscription-attestation":
                for spec in specs:
                    spec["access_mode"] = "subscription"
                    spec["provider_spend_limit"] = {
                        "provider": spec.get("service_vendor", spec["provider"]), "cap": "1.00",
                        "currency": "USD", "confirmed_at": "2026-12-15T00:00:00Z"}
            expected = "access_mode" if scenario != "subscription-attestation" else "not applicable"
            with self.subTest(scenario=scenario), \
                    unittest.mock.patch("sd_engine.runtime.offline_fake_enabled", return_value=False), \
                    self.assertRaisesRegex(delivery.ContractError, expected):
                delivery.validate_contract(contract)

    def test_validate_emits_a_human_reviewable_owner_summary_without_writes(self):
        for spec in [self.fixture.contract["controller"], self.fixture.contract["executor"]] \
                + self.fixture.contract["reviewers"]:
            spec["access_mode"] = "subscription"
        self.fixture.write_contract()
        before = delivery.snapshot_tree(str(self.fixture.repository))
        result = delivery.validate_dry_run(str(self.fixture.contract_path), str(self.fixture.state))
        summary = result["owner_summary"]
        self.assertEqual(summary["confirmation_question"], "Run this exact contract?")
        self.assertEqual(summary["task"], self.fixture.contract["task"])
        self.assertEqual(summary["allowed_writes"], ["result.txt"])
        self.assertEqual(summary["artifacts"], ["result.txt"])
        self.assertEqual(summary["state_dir"], os.path.realpath(self.fixture.state))
        expected_summary_budgets = dict(self.fixture.contract["budgets"], max_attempts_per_checkpoint=3)
        self.assertEqual(summary["budgets"], expected_summary_budgets)
        self.assertEqual(summary["budget_analysis"]["enforcement"], "admission_only")
        self.assertEqual(summary["budget_analysis"]["minimum_estimated_total_tokens"], 40)
        self.assertEqual(summary["executor_check_policy"], "launcher_only")
        self.assertEqual(summary["executor_context"]["paths"], [])
        self.assertEqual(summary["authorized_external_actions"],
                         self.fixture.contract["authorized_external_actions"])
        self.assertEqual(len(summary["roles"]), 3)
        self.assertTrue(all(role["access_mode"] == "subscription" for role in summary["roles"]))
        self.assertTrue(all("provider_spend_limit" not in role for role in summary["roles"]))
        self.assertEqual(summary["checks"][0]["external_call"], False)
        self.assertEqual(delivery.snapshot_tree(str(self.fixture.repository)), before)
        self.assertFalse(self.fixture.state.exists())
        self.assertEqual(self.fixture.calls("controller"), [])

    def test_initial_controller_process_recovers_identity_usage_and_decision(self):
        real_atomic = delivery.atomic_json
        interrupted = [False]

        def interrupt_initial_process(path, value):
            real_atomic(path, value)
            if str(path).endswith("controller-0001/process.json") \
                    and "controller_identity" not in value and "usage" not in value and not interrupted[0]:
                interrupted[0] = True
                raise KeyboardInterrupt()

        with unittest.mock.patch("sd_engine.files.atomic_json", side_effect=interrupt_initial_process):
            with self.assertRaises(delivery.Interrupted):
                self.fixture.run_in_process(FAKE_START_CORRECT="1")
        self.assertTrue(interrupted[0])
        self.assertEqual(self.fixture.run_in_process(FAKE_START_CORRECT="1"), 0)
        calls = self.fixture.calls("controller")
        self.assertEqual(sum(any("CURRENT PHASE: plan\n" in argument for argument in call["argv"])
                             for call in calls), 1)
        intent = next(item for item in self.fixture.saved()["intents"] if item["kind"] == "controller")
        self.assertEqual(intent["status"], "completed")
        self.assertEqual(intent["actual"]["availability"], "known")
        process = json.loads(self.fixture.state.joinpath("turns", "controller-0001", "process.json").read_text())
        self.assertIn("controller_identity", process)
        self.assertIn("usage", process)

    def test_reconcile_enriches_exact_legacy_controller_process_without_a_new_call(self):
        real_atomic = delivery.atomic_json
        interrupted = [False]

        def interrupt_initial_process(path, value):
            real_atomic(path, value)
            if str(path).endswith("controller-0001/process.json") \
                    and "controller_identity" not in value and "usage" not in value and not interrupted[0]:
                interrupted[0] = True
                raise KeyboardInterrupt()

        with unittest.mock.patch("sd_engine.files.atomic_json", side_effect=interrupt_initial_process):
            with self.assertRaises(delivery.Interrupted):
                self.fixture.run_in_process(FAKE_START_CORRECT="1")
        self.assertTrue(interrupted[0])
        process_path = self.fixture.state / "turns" / "controller-0001" / "process.json"
        process = json.loads(process_path.read_text())
        self.assertNotIn("controller_identity", process)
        intent_id = self.fixture.saved()["intents"][0]["intent_id"]
        result = self.fixture.reconcile(intent_id, "completed", "accept_result", process)
        self.assertEqual(result["status"], "ready")
        enriched = json.loads(process_path.read_text())
        self.assertIn("controller_identity", enriched)
        self.assertIn("usage", enriched)
        self.assertEqual(self.fixture.run_in_process(FAKE_START_CORRECT="1"), 0)
        calls = self.fixture.calls("controller")
        self.assertEqual(sum(any("CURRENT PHASE: plan\n" in argument for argument in call["argv"])
                             for call in calls), 1)
        self.assertEqual((self.fixture.repository / "result.txt").read_text(), "done\n")

    def test_reconcile_enriches_exact_legacy_executor_process_without_a_new_call(self):
        real_atomic = delivery.atomic_json
        interrupted = [False]

        def interrupt_executor_process(path, value):
            real_atomic(path, value)
            if "executor-turn-0001/process.json" in str(path) \
                    and "rollout_identity" not in value and "usage" not in value and not interrupted[0]:
                interrupted[0] = True
                raise KeyboardInterrupt()

        with unittest.mock.patch("sd_engine.files.atomic_json", side_effect=interrupt_executor_process):
            with self.assertRaises(delivery.Interrupted):
                self.fixture.run_in_process(FAKE_START_CORRECT="1")
        self.assertTrue(interrupted[0])
        process_path = next(self.fixture.state.glob("checkpoints/*/*/executor-turn-0001/process.json"))
        process = json.loads(process_path.read_text())
        self.assertNotIn("rollout_identity", process)
        intent_id = self.fixture.saved()["intents"][-1]["intent_id"]
        result = self.fixture.reconcile(intent_id, "completed", "accept_result", process)
        self.assertEqual(result["status"], "ready")
        enriched = json.loads(process_path.read_text())
        self.assertIn("rollout_identity", enriched)
        self.assertIn("usage", enriched)
        self.assertEqual(self.fixture.run_in_process(FAKE_START_CORRECT="1"), 0)
        self.assertEqual(len(self.fixture.calls("executor")), 1)
        self.assertEqual((self.fixture.repository / "result.txt").read_text(), "done\n")

    def test_validate_uses_the_complete_repository_preflight(self):
        cases = ("symlink", "untracked", "assume-unchanged", "skip-worktree")
        for case in cases:
            with self.subTest(case=case):
                fixture = self.fresh()
                if case == "symlink":
                    os.symlink("existing.txt", fixture.repository / "linked.txt")
                elif case == "untracked":
                    fixture.contract["allowed_writes"] = ["new.txt"]
                    fixture.contract["definition_of_done"]["artifacts"] = []
                    (fixture.repository / "new.txt").write_text("untracked\n")
                else:
                    (fixture.repository / "existing.txt").write_text("committed\n")
                    fixture.contract["allowed_writes"] = ["existing.txt"]
                    fixture.contract["definition_of_done"]["artifacts"] = []
                    flag = "--assume-unchanged" if case == "assume-unchanged" else "--skip-worktree"
                    subprocess.run(["git", "-C", str(fixture.repository), "update-index", flag, "existing.txt"],
                                   check=True)
                fixture.write_contract()
                with self.assertRaises(delivery.ContractError) as validated:
                    delivery.validate_dry_run(str(fixture.contract_path), str(fixture.state))
                with self.assertRaises(delivery.ContractError) as initialized:
                    delivery.inspect_repository(fixture.contract)
                self.assertEqual(str(validated.exception), str(initialized.exception))
                self.assertFalse(fixture.state.exists())

    def test_case_variant_cli_home_alias_is_rejected(self):
        first = self.fixture.directory / "case-home"
        second = self.fixture.directory / "CASE-HOME"
        first.mkdir(mode=0o700)
        second.mkdir(mode=0o700, exist_ok=True)
        if not os.path.samefile(first, second):
            self.skipTest("filesystem is case-sensitive")
        self.fixture.contract["controller"]["home"] = str(first)
        self.fixture.contract["executor"]["home"] = str(second)
        with self.assertRaisesRegex(delivery.ContractError, "resolve to distinct directories"):
            delivery.validate_contract(self.fixture.contract)


class ReadinessLogicTest(unittest.TestCase):
    def test_wall_seconds_72h_active_max_and_owner_summary_stopping_limits(self):
        fx = Fixture()
        self.addCleanup(fx.close)
        c = copy.deepcopy(fx.contract)
        c["budgets"]["wall_seconds"] = 72 * 3600
        c["budgets"]["controller_turns"] = 2
        env = dict(fx.environment(), XDG_CONFIG_HOME=str(fx.directory / "xdg-config"))
        env.pop("SUPERVISED_DELIVERY_PROFILE", None)
        with unittest.mock.patch.dict(os.environ, env, clear=False):
            os.environ.pop("SUPERVISED_DELIVERY_PROFILE", None)
            validated = delivery.validate_contract(copy.deepcopy(c))
            self.assertEqual(validated["budgets"]["wall_seconds"], 72 * 3600)
            fx.contract = copy.deepcopy(c)
            fx.write_contract()
            result = delivery.validate_dry_run(str(fx.contract_path), str(fx.state))
            c_default = copy.deepcopy(c)
            c_default["budgets"].pop("wall_seconds")
            self.assertEqual(delivery.validate_contract(copy.deepcopy(c_default))["budgets"]["wall_seconds"], 14400)
            c_bad = copy.deepcopy(c)
            c_bad["budgets"]["wall_seconds"] = 72 * 3600 + 1
            with self.assertRaises(delivery.ContractError):
                delivery.validate_contract(c_bad)
        self.assertTrue(result["valid"])
        summary = result["owner_summary"]
        lines = summary.get("lines")
        self.assertIsInstance(lines, list)
        self.assertTrue(lines and all(isinstance(ln, str) and ln.strip() for ln in lines))
        self.assertIsInstance(summary.get("stopping_limits"), list)
        self.assertEqual(summary["stopping_limits"][0]["key"], "controller_turns")
        self.assertIn("controller_turns", lines[0])
        wall_lines = [ln for ln in lines if "wall_seconds" in ln]
        self.assertEqual(len(wall_lines), 1)
        self.assertIn("72", wall_lines[0])
        self.assertIn("active", wall_lines[0].lower())

    def test_bounded_output_and_process_group_reaping(self):
        with tempfile.TemporaryDirectory() as directory:
            command = [sys.executable, "-c", "import sys; sys.stdout.write('x' * %d)" % (delivery.MAX_CAPTURE_BYTES + 100)]
            started = time.monotonic()
            result = delivery.run_process(command, directory, os.path.join(directory, "out"),
                                          os.path.join(directory, "err"), 5)
            self.assertEqual(result["exit_code"], 125)
            self.assertTrue(result["output_truncated"])
            self.assertLessEqual(os.path.getsize(os.path.join(directory, "out")), delivery.MAX_CAPTURE_BYTES)
            self.assertLess(time.monotonic() - started, 20)
            child_script = ("import subprocess,sys,time; child=subprocess.Popen([sys.executable,'-c',"
                            "'import time; time.sleep(30)']); print(child.pid, flush=True); time.sleep(30)")
            result = delivery.run_process([sys.executable, "-c", child_script], directory,
                                          os.path.join(directory, "child-out"), os.path.join(directory, "child-err"), 1.5)
            self.assertEqual(result["exit_code"], 124)
            pid = int(pathlib.Path(directory, "child-out").read_text().splitlines()[0])
            deadline = time.monotonic() + 15
            while time.monotonic() < deadline:
                try:
                    os.kill(pid, 0)
                except ProcessLookupError:
                    break
                time.sleep(0.05)
            else:
                self.fail(f"child process {pid} survived process-group termination")

    def test_blocked_git_helper_is_bounded_and_spawns_no_role(self):
        fixture = Fixture()
        self.addCleanup(fixture.close)
        fixture.write_contract()
        with unittest.mock.patch.dict(os.environ, {"SUPERVISED_DELIVERY_OFFLINE_FAKE": "1"}), \
                unittest.mock.patch("sd_engine.process.local_process", side_effect=subprocess.TimeoutExpired("git", 30)), \
                unittest.mock.patch("sd_engine.process.run_process", side_effect=AssertionError("role spawned")):
            with self.assertRaises(subprocess.TimeoutExpired):
                delivery.validate_dry_run(str(fixture.contract_path), str(fixture.state))
        self.assertFalse(fixture.state.exists())
        self.assertEqual(fixture.calls("controller"), [])

    def test_git_path_validator_positive_and_nested_negative_cases(self):
        for path in (".github/workflows/ci.yml", ".gitignore", "src/.github/config"):
            self.assertEqual(delivery.validate_repository_path(path, "test path"), path)
        for path in (".git/config", ".GIT/config", "src/.git/config", "src/nested/.GiT/HEAD", ".git"):
            for label in ("allowed_writes", "artifact", "required_changes", "actual change"):
                with self.subTest(path=path, label=label), self.assertRaises(delivery.ContractError):
                    delivery.validate_repository_path(path, label)

    def test_cli_validation_checks_initial_and_resume_capabilities(self):
        with tempfile.TemporaryDirectory() as directory:
            home = pathlib.Path(directory, "codex-home")
            home.mkdir(mode=0o700)
            home.joinpath("config.toml").write_text("fixture = true\n")
            calls = []

            def local(command, **kwargs):
                calls.append(command)
                if command[-1] == "--version":
                    return subprocess.CompletedProcess(command, 0, b"codex-cli fixture\n", b"")
                initial = "--sandbox read-only workspace-write --ignore-user-config --ignore-rules --json --output-last-message"
                resumed = "--model --strict-config --ignore-user-config --ignore-rules --json --output-last-message"
                text = initial if command[1:] == ["exec", "--help"] else resumed
                return subprocess.CompletedProcess(command, 0, text.encode(), b"")

            with unittest.mock.patch("sd_engine.runtime.offline_fake_enabled", return_value=False), \
                    unittest.mock.patch("sd_engine.process.executable_path", return_value="/fixture/codex"), \
                    unittest.mock.patch("sd_engine.process.local_process", side_effect=local):
                result = delivery.validate_cli({"command": ["codex", "exec"], "home": str(home)}, "executor")
            self.assertIn(["/fixture/codex", "exec", "--help"], calls)
            self.assertIn(["/fixture/codex", "exec", "resume", "--help"], calls)
            self.assertTrue(any(item.startswith("resume:") for item in result["capabilities"]))

            def missing_resume_json(command, **kwargs):
                completed = local(command, **kwargs)
                if command[1:] == ["exec", "resume", "--help"]:
                    completed.stdout = completed.stdout.replace(b" --json", b"")
                return completed

            with unittest.mock.patch("sd_engine.runtime.offline_fake_enabled", return_value=False), \
                    unittest.mock.patch("sd_engine.process.executable_path", return_value="/fixture/codex"), \
                    unittest.mock.patch("sd_engine.process.local_process", side_effect=missing_resume_json):
                with self.assertRaisesRegex(delivery.ContractError, "resume lacks required capabilities: --json"):
                    delivery.validate_cli({"command": ["codex", "exec"], "home": str(home)}, "executor")

    def test_one_shot_cli_capability_validation(self):
        with tempfile.TemporaryDirectory() as directory:
            home = pathlib.Path(directory, "codex-home")
            home.mkdir(mode=0o700)
            home.joinpath("config.toml").write_text("fixture = true\n")
            calls = []

            def local(command, **kwargs):
                calls.append(command)
                if command[-1] == "--version":
                    return subprocess.CompletedProcess(command, 0, b"codex-cli fixture\n", b"")
                if command[1:] == ["features", "list"]:
                    return subprocess.CompletedProcess(command, 0, b"shell_tool stable true\n", b"")
                initial = ("--sandbox read-only workspace-write --ignore-user-config --ignore-rules "
                           "--json --output-last-message --disable --output-schema")
                resumed = "--model --strict-config --ignore-user-config --ignore-rules --json --output-last-message"
                text = initial if command[1:] == ["exec", "--help"] else resumed
                return subprocess.CompletedProcess(command, 0, text.encode(), b"")

            spec = {"command": ["codex", "exec"], "home": str(home), "review_mode": "one_shot"}
            with unittest.mock.patch("sd_engine.runtime.offline_fake_enabled", return_value=False), \
                    unittest.mock.patch("sd_engine.process.executable_path", return_value="/fixture/codex"), \
                    unittest.mock.patch("sd_engine.process.local_process", side_effect=local):
                result = delivery.validate_cli(spec, "reviewer")
            self.assertIn(["/fixture/codex", "features", "list"], calls)
            self.assertIn("--output-schema", result["capabilities"])
            self.assertIn("feature:shell_tool", result["capabilities"])

            def missing_feature(command, **kwargs):
                completed = local(command, **kwargs)
                if command[1:] == ["features", "list"]:
                    completed.stdout = b"shell_tool stable false\n"
                return completed

            with unittest.mock.patch("sd_engine.runtime.offline_fake_enabled", return_value=False), \
                    unittest.mock.patch("sd_engine.process.executable_path", return_value="/fixture/codex"), \
                    unittest.mock.patch("sd_engine.process.local_process", side_effect=missing_feature):
                with self.assertRaisesRegex(delivery.ContractError, "requires stable enabled shell_tool"):
                    delivery.validate_cli(spec, "reviewer")

    def test_kimi_preflight_requires_positive_selected_model_context(self):
        spec = self.kimi_service_fixture()
        config = pathlib.Path(spec["home"]) / "config.toml"
        original = config.read_text()

        def local(command, **kwargs):
            if command[-1] == "--version":
                return subprocess.CompletedProcess(command, 0, b"kimi fixture\n", b"")
            return subprocess.CompletedProcess(
                command, 0, b"--prompt --session --agent-file stream-json\n", b"")

        with unittest.mock.patch("sd_engine.runtime.offline_fake_enabled", return_value=False), \
                unittest.mock.patch("sd_engine.process.executable_path", return_value="/fixture/kimi"), \
                unittest.mock.patch("sd_engine.process.local_process", side_effect=local):
            result = delivery.validate_cli(spec, "controller")
            self.assertEqual(result["version"], "kimi fixture")

        replacements = ("", "max_context_size = 0\n", "max_context_size = -1\n",
                        "max_context_size = \"1048576\"\n")
        for replacement in replacements:
            config.write_text(original.replace("max_context_size = 1048576\n", replacement, 1))
            with self.subTest(replacement=replacement), \
                    unittest.mock.patch("sd_engine.runtime.offline_fake_enabled", return_value=False), \
                    unittest.mock.patch("sd_engine.process.executable_path", return_value="/fixture/kimi"), \
                    unittest.mock.patch("sd_engine.process.local_process", side_effect=local), \
                    self.assertRaisesRegex(delivery.DeliveryError, "positive max_context_size"):
                delivery.validate_cli(spec, "controller")
        config.write_text(original)

    def kimi_service_fixture(self, endpoint="https://api.kimi.ai/coding/v1"):
        if not hasattr(self, "fixture"):
            self.fixture = Fixture()
            self.addCleanup(self.fixture.close)
        home = self.fixture.directory / "kimi-identity-home"
        session = home / "sessions" / "fixture" / "session-service"
        session.mkdir(parents=True, exist_ok=True)
        home.chmod(0o700)
        home.joinpath("config.toml").write_text(
            '[models."kimi-code/k3.1-pro"]\nprovider = "managed:kimi-code"\nmodel = "k3.1-pro"\n'
            'max_context_size = 1048576\n\n'
            '[providers."managed:kimi-code"]\ntype = "kimi"\n'
            f'base_url = "{endpoint}"\napi_key = "not-read-by-the-identity-check"\n')
        wire = session / "agents" / "main"
        wire.mkdir(parents=True, exist_ok=True)
        wire.joinpath("wire.jsonl").write_text(json.dumps({
            "type": "usage.record", "model": "kimi-code/k3.1-pro",
            "usage": {"inputCacheCreation": 1, "inputCacheRead": 2, "inputOther": 3, "output": 4}}) + "\n")
        logs = session / "logs"
        logs.mkdir(exist_ok=True)
        logs.joinpath("kimi-code.log").write_text(
            "2026-12-15T00:00:00.000Z INFO  llm config  turnStep=0.1 "
            "provider=openai model=k3.1-pro modelAlias=kimi-code/k3.1-pro thinkingEffort=high\n")
        return {"command": ["kimi"], "home": str(home), "model": "k3.1-pro", "provider": "openai", "effort": "high",
                "model_alias": "kimi-code/k3.1-pro", "service_type": "kimi", "service_vendor": "moonshot",
                "service_endpoint": endpoint}

    def test_kimi_wire_provider_is_separate_from_verified_service_identity(self):
        spec = self.kimi_service_fixture()
        evidence, usage = delivery.verify_kimi_session("service", spec)
        self.assertEqual(evidence["provider"], "openai")
        self.assertEqual(evidence["service"], {"type": "kimi", "vendor": "moonshot",
                                               "endpoint": "https://api.kimi.ai/coding/v1",
                                               "model_alias": "kimi-code/k3.1-pro"})
        self.assertEqual(evidence["effort"], "high")
        self.assertEqual(usage, {"input_tokens": 6, "output_tokens": 4, "total_tokens": 10, "cost_usd": None})

    def test_kimi_service_endpoint_alias_and_thinking_effort_fail_closed(self):
        spec = self.kimi_service_fixture()
        config = pathlib.Path(spec["home"]) / "config.toml"
        config.write_text(config.read_text().replace("https://api.kimi.ai/coding/v1", "https://example.invalid/v1"))
        with self.assertRaisesRegex(delivery.DeliveryError, "service endpoint differs"):
            delivery.verify_kimi_session("service", spec)
        spec = self.kimi_service_fixture()
        log = pathlib.Path(spec["home"]) / "sessions" / "fixture" / "session-service" / "logs" / "kimi-code.log"
        original = log.read_text()
        for key, value in (("modelAlias", "other-alias"), ("thinkingEffort", "low")):
            previous = "kimi-code/k3.1-pro" if key == "modelAlias" else "high"
            log.write_text(original.replace(f"{key}={previous}", f"{key}={value}"))
            with self.subTest(key=key), self.assertRaises(delivery.DeliveryError):
                delivery.verify_kimi_session("service", spec)
        log.write_text(original)

    def test_service_identity_changes_require_new_exact_authorization(self):
        spec = self.kimi_service_fixture()
        original = delivery.role_action("controller", "", spec)
        spec["service_endpoint"] = "https://example.invalid/v1"
        self.assertNotEqual(original, delivery.role_action("controller", "", spec))
        self.assertIn("service_endpoint", original)

    def test_real_kimi_requires_service_identity_and_codex_accepts_max_effort(self):
        self.fixture = Fixture()
        self.addCleanup(self.fixture.close)
        spec = copy.deepcopy(self.fixture.contract["controller"])
        spec["command"] = ["kimi"]
        with unittest.mock.patch("sd_engine.runtime.offline_fake_enabled", return_value=False), \
                self.assertRaisesRegex(delivery.ContractError, "wire provider alone is not vendor evidence"):
            delivery.validate_role(spec, "controller")
        codex = copy.deepcopy(self.fixture.contract["executor"])
        codex["command"] = ["codex", "exec"]
        codex["effort"] = "max"
        delivery.validate_role(codex, "executor")

    def test_codex_rollout_accepts_legacy_and_current_origins_and_effort_keys(self):
        for source, originator, effort_key in (("cli", "codex_cli_rs", "model_reasoning_effort"),
                                               ("exec", "codex_exec", "effort")):
            with self.subTest(source=source), tempfile.TemporaryDirectory() as directory:
                home = pathlib.Path(directory)
                sessions = home / "sessions" / "2026" / "12" / "15"
                sessions.mkdir(parents=True)
                thread = "01a27939-eea6-7420-9b9f-6abdff0ce16e"
                metadata = {"id": thread, "cwd": directory, "source": source, "originator": originator,
                            "model_provider": "openai"}
                context = {"cwd": directory, "model": "gpt-6.2-sol", effort_key: "max"}
                sessions.joinpath(f"rollout-2026-12-15T00-00-00-{thread}.jsonl").write_text(
                    json.dumps({"type": "session_meta", "payload": metadata}) + "\n" +
                    json.dumps({"type": "turn_context", "payload": context}) + "\n")
                result = delivery.verify_codex_rollout(
                    thread, {"home": str(home), "model": "gpt-6.2-sol", "provider": "openai", "effort": "max"},
                    directory)
                self.assertEqual(result["status"], "verified")
                self.assertEqual(result["effort"], "max")

    def test_icon_and_version_metadata(self):
        manifest = json.loads((ROOT / "plugins" / "supervised-delivery" / ".claude-plugin" / "plugin.json").read_text())
        icon = ROOT / "plugins" / "supervised-delivery" / manifest["icon"]
        data = icon.read_bytes()
        self.assertEqual(data[:8], b"\x89PNG\r\n\x1a\n")
        width, height = struct.unpack(">II", data[16:24])
        self.assertEqual((width, height), (512, 512))
        self.assertLess(len(data), 2 * 1024 * 1024)
        self.assertEqual(manifest["version"], delivery.VERSION)
        self.assertIn(f'version: "{delivery.VERSION}"', (PLUGIN / "SKILL.md").read_text())

    def test_manifest_privacy_anchor_exists(self):
        manifest = json.loads((ROOT / "plugins" / "supervised-delivery" / ".claude-plugin" / "plugin.json").read_text())
        fragment = manifest["privacyPolicyUrl"].rsplit("#", 1)[1]
        self.assertEqual(fragment, "what-it-runs-and-sends")
        self.assertIn("## What it runs and sends",
                      (ROOT / "plugins" / "supervised-delivery" / "README.md").read_text())

    def test_only_approved_discovery_targets_are_claimed(self):
        readme = (ROOT / "plugins" / "supervised-delivery" / "README.md").read_text()
        for target in ("copilot plugin", "gemini skills", "opencode", "codex plugin marketplace"):
            self.assertNotIn(target, readme.lower())
        self.assertIn("Kimi Code", readme)
        self.assertIn("Claude Code", readme)


if __name__ == "__main__":
    unittest.main()
