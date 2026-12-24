"""Offline tests for v0.8 task_size and mandatory reviewer floor (CM-05..CM-09)."""
import copy
import hashlib
import json
import os
import unittest
import unittest.mock

from test_supervised_delivery import PLUGIN, ROOT, Fixture, delivery

REQUIREMENTS = "Audit diff against spec and Contract Matrix rows; report confirmed P0/P1 with minimal_fix."


def reviewer_specs():
    kimi = {"id": "kimi", "command": ["kimi"], "cli": "kimi", "model": "k3.2-flash",
            "model_alias": "kimi-code/k3.2-flash", "provider": "openai", "effort": "max",
            "service_type": "kimi", "service_vendor": "moonshot",
            "service_endpoint": "https://api.kimi.ai/coding/v1",
            "estimated_tokens": 1000, "access_mode": "subscription", "external_call": True,
            "requirements": REQUIREMENTS, "required": True}
    muse = {"id": "pi-muse", "command": ["pi-muse"], "cli": "pi", "model": "muse-ember-1.1",
            "provider": "opencode-go", "effort": "max",
            "estimated_tokens": 1000, "access_mode": "subscription", "external_call": True,
            "requirements": REQUIREMENTS, "required": True}
    return kimi, muse


def deepseek_spec():
    return {"id": "pi-deepseek", "command": ["pi"], "cli": "pi", "model": "deepseek-v4.1-flash",
            "provider": "opencode-go", "effort": "max",
            "estimated_tokens": 1000, "access_mode": "subscription", "external_call": True,
            "requirements": REQUIREMENTS, "required": True}


class ReviewerFloorTest(unittest.TestCase):
    def setUp(self):
        fake_mode = unittest.mock.patch.dict(os.environ, {"SUPERVISED_DELIVERY_OFFLINE_FAKE": "1"})
        fake_mode.start()
        self.addCleanup(fake_mode.stop)

    def make_fixture(self):
        fixture = Fixture()
        self.addCleanup(fixture.close)
        return fixture

    def real_contract(self, fixture, with_deepseek=True):
        base = fixture.directory / "real-homes"
        kimi, muse = reviewer_specs()
        kimi["home"] = str(base / "kimi-reviewer")
        muse["home"] = str(base / "pi-muse-home")
        reviewers = [kimi, muse]
        if with_deepseek:
            third = deepseek_spec()
            third["home"] = str(base / "pi-deepseek")
            reviewers.append(third)
        contract = {
            "schema_version": 2,
            "repository": str(fixture.repository),
            "task": "Write result.txt.",
            "definition_of_done": {
                "checks": [{"id": "content", "command": ["python3", "-c", "print('ok')"],
                            "external_call": False, "max_calls": 10}],
                "artifacts": [],
            },
            "allowed_writes": ["result.txt"],
            "allowed_actions": ["Edit result.txt."],
            "forbidden_actions": ["No git mutations."],
            "controller": {
                "command": ["kimi"], "cli": "kimi", "model": "k3.2-flash",
                "model_alias": "kimi-code/k3.2-flash", "provider": "openai", "effort": "high",
                "service_type": "kimi", "service_vendor": "moonshot",
                "service_endpoint": "https://api.kimi.ai/coding/v1",
                "home": str(base / "kimi-controller"), "estimated_tokens": 1000,
                "access_mode": "subscription", "external_call": True,
            },
            "executor": {
                "command": ["pi-muse"], "cli": "pi", "model": "muse-ember-1.1",
                "provider": "opencode-go", "effort": "max", "home": str(base / "pi-muse-exec"),
                "estimated_tokens": 1000, "access_mode": "subscription", "external_call": True,
            },
            "reviewers": reviewers,
            "budgets": {"controller_turns": 5, "executor_turns": 5, "reviewer_calls": 20,
                        "check_invocations": 50, "wall_seconds": 600},
        }
        contract["authorized_external_actions"] = self.actions(contract)
        return contract

    @staticmethod
    def actions(contract):
        return [
            delivery.role_action("controller", "", contract["controller"]),
            delivery.role_action("executor", "", contract["executor"]),
        ] + [delivery.role_action("reviewer", r["id"], r) for r in contract["reviewers"]]

    @staticmethod
    def validate_real(contract):
        with unittest.mock.patch.dict(os.environ, {"SUPERVISED_DELIVERY_OFFLINE_FAKE": "0"}):
            return delivery.validate_contract(contract)

    def test_cm05_task_size_validation_and_propagation(self):
        fixture = self.make_fixture()
        omitted = delivery.validate_contract(copy.deepcopy(fixture.contract))
        self.assertEqual(omitted["task_size"], "M")
        self.assertEqual(delivery.owner_confirmation_summary(omitted)["task_size"], "M")
        for size in ("S", "M", "L"):
            candidate = copy.deepcopy(fixture.contract)
            candidate["task_size"] = size
            self.assertEqual(delivery.validate_contract(candidate)["task_size"], size)
        for bad in (None, "", "l", "m", "L ", "XL", True, 1):
            with self.subTest(bad=bad):
                candidate = copy.deepcopy(fixture.contract)
                candidate["task_size"] = bad
                with self.assertRaises(delivery.ContractError):
                    delivery.validate_contract(candidate)

        fixture.contract["task_size"] = "L"
        fixture.write_contract()
        confirmation = hashlib.sha256(fixture.contract_path.read_bytes()).hexdigest()
        with unittest.mock.patch.dict(os.environ, fixture.environment()):
            instance = delivery.Delivery(str(fixture.contract_path), str(fixture.state), confirmation)
            instance.initialize()
            self.assertEqual(instance.role_contract("controller")["task_size"], "L")
        self.assertEqual(fixture.saved()["task_size"], "L")

    def test_cm06_base_reviewer_floor_real_contracts(self):
        fixture = self.make_fixture()
        for size in ("S", "M"):
            candidate = self.real_contract(fixture)
            candidate["task_size"] = size
            validated = self.validate_real(candidate)
            self.assertEqual(len(validated["reviewers"]), 3)
            self.assertEqual(validated["task_size"], size)
        default_size = self.real_contract(fixture)
        default_size.pop("task_size", None)
        self.assertEqual(self.validate_real(default_size)["task_size"], "M")
        self.assertEqual(len(self.validate_real(default_size)["reviewers"]), 3)

        def rejected(mutator, pattern, size=None):
            candidate = self.real_contract(fixture)
            if size is not None:
                candidate["task_size"] = size
            mutator(candidate)
            candidate["authorized_external_actions"] = self.actions(candidate)
            with self.assertRaisesRegex(delivery.ContractError, pattern):
                self.validate_real(candidate)

        rejected(lambda c: c["reviewers"].pop(0), "k3\\.2-flash")
        rejected(lambda c: c["reviewers"].pop(1), "muse-ember-1\\.1")
        rejected(lambda c: c["reviewers"].pop(2), "deepseek-v4\\.1-flash")
        rejected(lambda c: c["reviewers"].pop(2), "deepseek-v4\\.1-flash", size="S")
        rejected(lambda c: c["reviewers"][2].update(command=["pi-muse"]), "deepseek-v4\\.1-flash", size="M")
        rejected(lambda c: c["reviewers"][2].update(effort="high"), "deepseek-v4\\.1-flash", size="S")
        rejected(lambda c: c["reviewers"][0].update(effort="high"), "k3\\.2-flash")
        rejected(lambda c: c["reviewers"][0].update(model="k3.1"), "k3\\.2-flash")
        rejected(lambda c: c["reviewers"][1].update(command=["pi"], cli="pi"), "muse-ember-1\\.1")
        rejected(lambda c: c["reviewers"][1].update(model="other-model"), "muse-ember-1\\.1")
        rejected(lambda c: c["reviewers"][1].update(effort="high"), "muse-ember-1\\.1")
        rejected(lambda c: c.update(reviewers=[]), "at least one")

        extra = self.real_contract(fixture)
        codex = {"id": "codex-extra", "command": ["codex", "exec"], "cli": "codex",
                 "model": "gpt-6.3-astra", "provider": "openai", "effort": "max",
                 "home": str(fixture.directory / "real-homes/codex-reviewer"),
                 "estimated_tokens": 1000, "access_mode": "subscription", "external_call": True,
                 "requirements": REQUIREMENTS, "required": True}
        extra["reviewers"].append(codex)
        extra["authorized_external_actions"] = self.actions(extra)
        self.assertEqual(len(self.validate_real(extra)["reviewers"]), 4)

    def test_cm07_all_task_sizes_require_plain_pi_deepseek_max(self):
        fixture = self.make_fixture()
        for size in ("S", "M", "L"):
            only_two = self.real_contract(fixture, with_deepseek=False)
            only_two["task_size"] = size
            with unittest.mock.patch.dict(os.environ, {"SUPERVISED_DELIVERY_OFFLINE_FAKE": "0"}):
                with self.assertRaisesRegex(delivery.ContractError, "deepseek-v4\\.1-flash"):
                    delivery.validate_contract(only_two)

        def l_with_third(mutator, pattern=None):
            candidate = self.real_contract(fixture, with_deepseek=False)
            candidate["task_size"] = "L"
            third = deepseek_spec()
            third["home"] = str(fixture.directory / "real-homes/pi-deepseek")
            mutator(third)
            candidate["reviewers"].append(third)
            candidate["authorized_external_actions"] = self.actions(candidate)
            if pattern is None:
                return self.validate_real(candidate)
            with unittest.mock.patch.dict(os.environ, {"SUPERVISED_DELIVERY_OFFLINE_FAKE": "0"}):
                with self.assertRaisesRegex(delivery.ContractError, pattern):
                    delivery.validate_contract(candidate)

        l_with_third(lambda r: None)
        l_with_third(lambda r: r.update(command=["pi-muse"]), "deepseek-v4\\.1-flash")
        l_with_third(lambda r: r.update(effort="high"), "deepseek-v4\\.1-flash")
        l_with_third(lambda r: r.update(model="deepseek-v4.1-flash-fast"), "deepseek-v4\\.1-flash")

        m_with_three = self.real_contract(fixture, with_deepseek=False)
        m_with_three["task_size"] = "M"
        third = deepseek_spec()
        third["home"] = str(fixture.directory / "real-homes/pi-deepseek-m")
        m_with_three["reviewers"].append(third)
        m_with_three["authorized_external_actions"] = self.actions(m_with_three)
        self.assertEqual(len(self.validate_real(m_with_three)["reviewers"]), 3)

    def test_cm08_resume_bypasses_floor_and_amend_compare_stable(self):
        fixture = self.make_fixture()
        legacy = self.real_contract(fixture)
        legacy["reviewers"] = [legacy["reviewers"][0]]
        legacy["authorized_external_actions"] = self.actions(legacy)
        legacy_path = fixture.directory / "legacy-real.json"
        legacy_path.write_text(json.dumps(legacy))
        digest = hashlib.sha256(legacy_path.read_bytes()).hexdigest()

        fresh_state = fixture.directory / "fresh-state"
        fresh_state.mkdir()
        with unittest.mock.patch.dict(os.environ, {"SUPERVISED_DELIVERY_OFFLINE_FAKE": "0"}):
            with self.assertRaisesRegex(delivery.ContractError, "mandatory reviewers"):
                delivery.Delivery(str(legacy_path), str(fresh_state), digest)

            saved_state = fixture.directory / "saved-state"
            saved_state.mkdir()
            (saved_state / "state.json").write_text("{}")
            resumed = delivery.Delivery(str(legacy_path), str(saved_state), digest)
            self.assertEqual(len(resumed.contract["reviewers"]), 1)

            old_validated = delivery.validate_contract(copy.deepcopy(legacy), enforce_reviewer_floor=False)
            newer = copy.deepcopy(legacy)
            newer["task_size"] = "M"
            newer["budgets"]["executor_turns"] = 10
            new_validated = delivery.validate_contract(newer, enforce_reviewer_floor=False)
            changes = delivery.compare_amended_budgets(old_validated, new_validated)
            self.assertIn("executor_turns", changes)

    def test_cm09_example_contract_floor_and_readme_actions(self):
        fixture = self.make_fixture()
        example = json.loads((PLUGIN / "contract.example.json").read_text())
        self.assertEqual(example["task_size"], "M")
        self.assertEqual([r["id"] for r in example["reviewers"]], ["kimi", "pi-muse", "pi-deepseek"])
        for size in ("S", "M", "L"):
            self.assertEqual(delivery.required_reviewer_gaps(example["reviewers"], size), [])
            for drop in range(3):
                subset = [r for i, r in enumerate(example["reviewers"]) if i != drop]
                self.assertEqual(len(delivery.required_reviewer_gaps(subset, size)), 1)

        candidate = copy.deepcopy(example)
        candidate["repository"] = str(fixture.repository)
        candidate["controller"]["home"] = str(fixture.directory / "ex-homes/kimi-ctrl")
        candidate["reviewers"][0]["home"] = str(fixture.directory / "ex-homes/kimi-rev")
        with unittest.mock.patch.dict(os.environ, {"SUPERVISED_DELIVERY_OFFLINE_FAKE": "0"}):
            validated = delivery.validate_contract(candidate)
        self.assertEqual(len(validated["reviewers"]), 3)

        readme = (ROOT / "plugins/supervised-delivery/README.md").read_text()
        self.assertNotIn("opencode", readme.lower())
        for reviewer in example["reviewers"]:
            self.assertIn(delivery.role_action("reviewer", reviewer["id"], reviewer),
                          example["authorized_external_actions"])
        first = example["reviewers"][0]
        line = next(line for line in readme.splitlines() if line.startswith(f"reviewer:{first['id']}:"))
        self.assertEqual(line, delivery.role_action("reviewer", first["id"], first))


if __name__ == "__main__":
    unittest.main()
