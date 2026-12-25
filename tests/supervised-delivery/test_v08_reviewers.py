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
            "architect": {
                "command": ["kimi"], "cli": "kimi", "model": "synthetic-arch-model",
                "provider": "synthetic-provider", "effort": "high", "home": str(base / "synth-architect"),
                "estimated_tokens": 1000, "access_mode": "subscription", "external_call": True,
            },
            "reviewers": reviewers,
            "budgets": {"controller_turns": 5, "executor_turns": 5, "reviewer_calls": 20,
                        "check_invocations": 50, "wall_seconds": 600, "architect_turns": 5},
        }
        contract["authorized_external_actions"] = self.actions(contract)
        return contract

    @staticmethod
    def actions(contract):
        items = [
            delivery.role_action("controller", "", contract["controller"]),
            delivery.role_action("executor", "", contract["executor"]),
        ] + [delivery.role_action("reviewer", r["id"], r) for r in contract["reviewers"]]
        if isinstance(contract.get("architect"), dict):
            items.append(delivery.role_action("architect", "", contract["architect"]))
        return items

    @staticmethod
    def validate_real(contract):
        with unittest.mock.patch.dict(os.environ, {"SUPERVISED_DELIVERY_OFFLINE_FAKE": "0"}):
            return delivery.validate_contract(contract)

    def test_cm05_task_size_validation_and_propagation(self):
        fixture = self.make_fixture()
        fixture.add_fake_architect()
        fixture.contract.pop("task_size", None)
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

    def synthetic_reviewers(self, fixture, count):
        return [{"id": f"rev-{i}", "command": ["pi"], "cli": "pi",
                 "model": f"synthetic-rev-model-{i}", "provider": "synthetic-provider",
                 "effort": "high", "home": str(fixture.directory / f"real-homes/synth-rev-{i}"),
                 "estimated_tokens": 1000, "access_mode": "subscription", "external_call": True,
                 "requirements": REQUIREMENTS, "required": True} for i in range(count)]

    def test_cm06_base_reviewer_floor_real_contracts(self):
        fixture = self.make_fixture()
        for size, need in (("S", 1), ("M", 2), ("L", 3)):
            for count in (need, need + 1):
                candidate = self.real_contract(fixture)
                candidate["reviewers"] = self.synthetic_reviewers(fixture, count)
                candidate["task_size"] = size
                candidate["authorized_external_actions"] = self.actions(candidate)
                validated = self.validate_real(candidate)
                self.assertEqual(len(validated["reviewers"]), count)
                self.assertEqual(validated["task_size"], size)
            short = self.real_contract(fixture)
            short["reviewers"] = self.synthetic_reviewers(fixture, need - 1)
            short["task_size"] = size
            short["authorized_external_actions"] = self.actions(short)
            pattern = "at least one" if need - 1 == 0 else f"at least {need} reviewers"
            with self.assertRaisesRegex(delivery.ContractError, pattern):
                self.validate_real(short)

        default_size = self.real_contract(fixture)
        default_size["reviewers"] = self.synthetic_reviewers(fixture, 2)
        default_size.pop("task_size", None)
        default_size["authorized_external_actions"] = self.actions(default_size)
        self.assertEqual(self.validate_real(default_size)["task_size"], "M")
        self.assertEqual(len(self.validate_real(default_size)["reviewers"]), 2)

        empty = self.real_contract(fixture)
        empty["reviewers"] = []
        empty["authorized_external_actions"] = self.actions(empty)
        with self.assertRaisesRegex(delivery.ContractError, "at least one"):
            self.validate_real(empty)

    def test_cm07_profile_floor_enforces_exact_models_and_muse_command(self):
        fixture = self.make_fixture()
        reviewers = self.synthetic_reviewers(fixture, 3)
        muse = dict(reviewers[2])
        muse.update(command=["pi-muse"], model="synthetic-muse-model")
        prof = {
            "version": 1,
            "reviewers_by_size": {
                "S": [{"model": "synthetic-rev-model-0"}],
                "L": [{"model": "synthetic-rev-model-0"},
                      {"command": ["pi-muse"], "model": "synthetic-muse-model"}],
            },
        }
        prof_path = fixture.directory / "floor-profile.json"
        prof_path.write_text(json.dumps(prof))

        def l_validate(rev_list, pattern=None):
            candidate = self.real_contract(fixture)
            candidate["task_size"] = "L"
            candidate["reviewers"] = rev_list
            candidate["authorized_external_actions"] = self.actions(candidate)
            with unittest.mock.patch.dict(os.environ, {"SUPERVISED_DELIVERY_OFFLINE_FAKE": "0",
                                                      "SUPERVISED_DELIVERY_PROFILE": str(prof_path)}):
                if pattern is None:
                    return delivery.validate_contract(candidate)
                with self.assertRaisesRegex(delivery.ContractError, pattern):
                    delivery.validate_contract(candidate)

        l_validate(reviewers, "profile floor")
        l_validate(reviewers[:1], "at least 3 reviewers")
        bad_muse = dict(muse)
        bad_muse["command"] = ["pi"]
        l_validate(reviewers[:2] + [bad_muse], "profile floor")
        self.assertEqual(len(l_validate(reviewers[:2] + [muse])["reviewers"]), 3)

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
        self.assertEqual([r["id"] for r in example["reviewers"]], ["rev-kimi", "rev-pi", "rev-muse"])
        for size, need in (("S", 1), ("M", 2), ("L", 3)):
            self.assertEqual(delivery.required_reviewer_gaps(example["reviewers"], size), [])
            self.assertEqual(delivery.required_reviewer_gaps(example["reviewers"][:need], size), [])
            self.assertEqual(len(delivery.required_reviewer_gaps(example["reviewers"][:need - 1], size)), 1)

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
