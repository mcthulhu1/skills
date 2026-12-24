"""Offline tests for WM-01, WM-02, WM-03 and WM-10 (source adapters and check env)."""
import copy
import hashlib
import json
import os
import pathlib
import stat
import sys
import tempfile
import unittest
import unittest.mock

from test_supervised_delivery import FAKE, Fixture, delivery


def workspace_contract(tmp_path):
    fixture = Fixture()
    ws = pathlib.Path(tmp_path) / "workspace-root"
    ws.mkdir(parents=True, exist_ok=True)
    contract = copy.deepcopy(fixture.contract)
    contract.pop("repository", None)
    contract["workspace_root"] = str(ws)
    contract.pop("allowed_writes", None)
    contract.pop("executor_context", None)
    contract["definition_of_done"]["artifacts"] = []
    contract["discovery"] = {
        "command": [sys.executable, str(FAKE), "discovery"], "cli": "codex",
        "model": "gpt-6.3-astra", "provider": "openai", "effort": "medium",
        "home": str(pathlib.Path(tmp_path) / "disc-home"),
        "estimated_tokens": 10, "external_call": True,
    }
    contract.pop("controller", None)
    contract["authorized_external_actions"] = [
        item for item in contract["authorized_external_actions"] if not item.startswith("controller:")
    ] + [delivery.role_action("discovery", "", contract["discovery"])]
    fixture.close()
    return contract


class SourceAdapterValidationTest(unittest.TestCase):
    def setUp(self):
        fake_mode = unittest.mock.patch.dict(os.environ, {"SUPERVISED_DELIVERY_OFFLINE_FAKE": "1"})
        fake_mode.start()
        self.addCleanup(fake_mode.stop)
        self.tmp = tempfile.TemporaryDirectory(prefix="sd-wm-a-")
        self.addCleanup(self.tmp.cleanup)
        self.root = pathlib.Path(self.tmp.name)

    def test_wm01_repository_workspace_root_exclusivity(self):
        contract = workspace_contract(self.root)
        validated = delivery.validate_contract(contract, enforce_reviewer_floor=False)
        self.assertEqual(validated["workspace_root"], os.path.realpath(str(self.root / "workspace-root")))
        self.assertEqual(validated["workspace_config"]["spec_gap_policy"], "proceed")
        self.assertEqual(validated["budgets"]["discovery_turns"], 20)

        neither = copy.deepcopy(contract)
        neither.pop("workspace_root")
        with self.assertRaises(delivery.ContractError):
            delivery.validate_contract(neither, enforce_reviewer_floor=False)

        both = copy.deepcopy(contract)
        both["repository"] = str(self.root)
        with self.assertRaises(delivery.ContractError):
            delivery.validate_contract(both, enforce_reviewer_floor=False)

        missing_ws = copy.deepcopy(contract)
        missing_ws["workspace_root"] = str(self.root / "does-not-exist")
        with self.assertRaises(delivery.ContractError):
            delivery.validate_contract(missing_ws, enforce_reviewer_floor=False)

        link_ws = self.root / "ws-link"
        os.symlink(contract["workspace_root"], str(link_ws))
        symlink_contract = copy.deepcopy(contract)
        symlink_contract["workspace_root"] = str(link_ws)
        with self.assertRaises(delivery.ContractError):
            delivery.validate_contract(symlink_contract, enforce_reviewer_floor=False)

        for bad_parallel in (0, 4, 8, "3"):
            bad = copy.deepcopy(contract)
            bad["max_parallel_executors"] = bad_parallel
            with self.subTest(bad_parallel=bad_parallel):
                with self.assertRaises(delivery.ContractError):
                    delivery.validate_contract(bad, enforce_reviewer_floor=False)
        for ok_parallel in (1, 2, 3):
            ok = copy.deepcopy(contract)
            ok["max_parallel_executors"] = ok_parallel
            delivery.validate_contract(ok, enforce_reviewer_floor=False)

    def test_wm02_local_files_ingest_caps_and_immutability(self):
        f1 = self.root / "a.txt"
        f1.write_text("alpha", encoding="utf-8")
        f2 = self.root / "b.txt"
        f2.write_text("бета", encoding="utf-8")
        state_dir = self.root / "state"
        state_dir.mkdir()
        entries = delivery.validate_sources([
            {"kind": "local_files", "paths": [str(f1), str(f2)], "max_total_bytes": 64 * 1024}
        ], str(self.root))
        specs, records = delivery.ingest_sources(entries, str(self.root), str(state_dir), [])
        self.assertEqual(len(specs), 2)
        self.assertEqual(specs[0]["content"], "alpha")
        self.assertEqual(specs[1]["content"], "бета")
        for s in specs:
            self.assertEqual(set(s), {"path", "sha256", "content"})
        self.assertEqual(records[0]["adapter_kind"], "local_files")
        self.assertEqual(records[0]["byte_size"], 5)

        f1.write_text("changed after ingestion", encoding="utf-8")
        self.assertEqual(specs[0]["content"], "alpha", "snapshot content must be immutable in memory/state")

        link = self.root / "link.txt"
        os.symlink(str(f1), str(link))
        bad_link = delivery.validate_sources([{"kind": "local_files", "paths": [str(link)]}], str(self.root))
        with self.assertRaises(delivery.ContractError):
            delivery.ingest_sources(bad_link, str(self.root), str(state_dir), [])

        dotenv = self.root / ".env"
        dotenv.write_text("X=1", encoding="utf-8")
        bad_env = delivery.validate_sources([{"kind": "local_files", "paths": [str(dotenv)]}], str(self.root))
        with self.assertRaises(delivery.ContractError):
            delivery.ingest_sources(bad_env, str(self.root), str(state_dir), [])

        capped = delivery.validate_sources([
            {"kind": "local_files", "paths": [str(f2)], "max_file_bytes": 3}
        ], str(self.root))
        with self.assertRaises(delivery.ContractError):
            delivery.ingest_sources(capped, str(self.root), str(state_dir), [])

    def test_wm02_command_source_auth_and_failure_modes_and_cached_snapshot(self):
        counter_file = self.root / "fetch-count.txt"
        script = (
            "import os,sys;"
            f"p={str(counter_file)!r};"
            "open(p,'a').write('1');"
            "sys.stdout.write('fetched spec payload\\n')"
        )
        entry = {"kind": "command", "id": "fetch-one", "command": [sys.executable, "-c", script],
                 "timeout_seconds": 10}
        raw_contract = workspace_contract(self.root)
        raw_contract["sources"] = [entry]
        with self.assertRaises(delivery.ContractError) as ctx:
            delivery.validate_contract(raw_contract, enforce_reviewer_floor=False)
        action = delivery.canonical_source_action(delivery.validate_sources([entry])[0])
        self.assertIn(action, str(ctx.exception))

        raw_contract["authorized_external_actions"].append(action)
        validated = delivery.validate_contract(raw_contract, enforce_reviewer_floor=False)
        self.assertIn(action, validated["owner_summary" if "owner_summary" in validated else "authorized_external_actions"])
        summary = delivery.owner_confirmation_summary(validated)
        self.assertEqual(summary["sources"][0]["action"], action)

        state_dir = self.root / "state-cmd"
        state_dir.mkdir()
        specs, records = delivery.ingest_sources(validated["sources"], str(self.root), str(state_dir),
                                                 validated["authorized_external_actions"])
        self.assertEqual(specs[0]["content"], "fetched spec payload\n")
        self.assertEqual(records[0]["adapter_kind"], "command")
        snap_path = pathlib.Path(specs[0]["path"])
        self.assertTrue(snap_path.is_file())
        self.assertTrue(str(snap_path).startswith(str(state_dir)))
        self.assertEqual(stat.S_IMODE(snap_path.stat().st_mode), 0o600)
        self.assertEqual(counter_file.read_text(), "1")

        failures = [
            ({"kind": "command", "id": "bad-exit", "command": [sys.executable, "-c", "import sys; sys.exit(7)"]}, "exit=7"),
            ({"kind": "command", "id": "timeout-src", "timeout_seconds": 1,
              "command": [sys.executable, "-c", "import time; time.sleep(5)"]}, None),
            ({"kind": "command", "id": "empty-src",
              "command": [sys.executable, "-c", "pass"]}, None),
            ({"kind": "command", "id": "binary-src",
              "command": [sys.executable, "-c", "import sys; sys.stdout.buffer.write(b'\\xff\\xfe')"]}, None),
            ({"kind": "command", "id": "big-src", "max_output_bytes": 10,
              "command": [sys.executable, "-c", "print('x'*200)"]}, None),
        ]
        for entry_spec, _hint in failures:
            with self.subTest(source_id=entry_spec["id"]):
                sdir = self.root / ("st-" + entry_spec["id"])
                sdir.mkdir()
                norm = delivery.validate_sources([entry_spec], str(self.root))
                with self.assertRaises(delivery.ContractError):
                    delivery.ingest_sources(norm, str(self.root), str(sdir),
                                            [delivery.canonical_source_action(norm[0])])

        os.environ["LEAK_TOKEN_TEST"] = "leak-secret-value-987654"
        try:
            leak_entry = {"kind": "command", "id": "leak-src",
                          "command": [sys.executable, "-c", "print('leak-secret-value-987654')"]}
            norm = delivery.validate_sources([leak_entry], str(self.root))
            with self.assertRaises(delivery.ContractError):
                delivery.ingest_sources(norm, str(self.root), str(state_dir),
                                        [delivery.canonical_source_action(norm[0])])
        finally:
            os.environ.pop("LEAK_TOKEN_TEST", None)

    def test_wm03_mcp_bridge_modes(self):
        payload = "пayload UTF-8 spec text".encode("utf-8")
        bridge_file = self.root / "bridge.txt"
        bridge_file.write_bytes(payload)
        digest = hashlib.sha256(payload).hexdigest()
        state_dir = self.root / "state-bridge"
        state_dir.mkdir()

        valid = delivery.validate_sources([
            {"kind": "mcp_bridge", "id": "bridge-ok", "input_file": str(bridge_file),
             "expected_sha256": digest, "source_ref": "ticket://DEMO-1"}
        ], str(self.root))
        specs, records = delivery.ingest_sources(valid, str(self.root), str(state_dir), [])
        self.assertEqual(specs[0]["content"], payload.decode("utf-8"))
        self.assertEqual(specs[0]["sha256"], digest)
        self.assertEqual(records[0]["adapter_kind"], "mcp_bridge")
        self.assertEqual(records[0]["source_ref"], "ticket://DEMO-1")
        self.assertEqual(stat.S_IMODE(pathlib.Path(specs[0]["path"]).stat().st_mode), 0o600)

        bad_cases = [
            {"kind": "mcp_bridge", "id": "miss", "input_file": str(self.root / "missing.txt")},
            {"kind": "mcp_bridge", "id": "wrong-sha", "input_file": str(bridge_file), "expected_sha256": "0" * 64},
        ]
        bad_utf8 = self.root / "bad-utf8.bin"
        bad_utf8.write_bytes(b"\xff\xfe\xfd")
        empty = self.root / "empty.txt"
        empty.write_text("", encoding="utf-8")
        bad_cases += [
            {"kind": "mcp_bridge", "id": "nonutf8", "input_file": str(bad_utf8)},
            {"kind": "mcp_bridge", "id": "empty", "input_file": str(empty)},
            {"kind": "mcp_bridge", "id": "small", "input_file": str(bridge_file), "max_output_bytes": 4},
        ]
        link_bridge = self.root / "link-bridge.txt"
        os.symlink(str(bridge_file), str(link_bridge))
        bad_cases.append({"kind": "mcp_bridge", "id": "link", "input_file": str(link_bridge)})
        for entry in bad_cases:
            with self.subTest(bridge=entry["id"]):
                norm = delivery.validate_sources([entry], str(self.root))
                with self.assertRaises(delivery.ContractError):
                    delivery.ingest_sources(norm, str(self.root), str(state_dir), [])


class CheckEnvTest(unittest.TestCase):
    def setUp(self):
        fake_mode = unittest.mock.patch.dict(os.environ, {"SUPERVISED_DELIVERY_OFFLINE_FAKE": "1"})
        fake_mode.start()
        self.addCleanup(fake_mode.stop)

    def test_wm10_canonical_action_backward_compat_and_env_auth(self):
        fixture = Fixture()
        self.addCleanup(fixture.close)
        check = fixture.contract["definition_of_done"]["checks"][0]
        legacy_action = delivery.canonical_action("check", check["id"], check["command"])
        self.assertEqual(delivery.canonical_check_action(check), legacy_action)
        validated = delivery.validate_contract(copy.deepcopy(fixture.contract))
        self.assertEqual(
            delivery.canonical_check_action(validated["definition_of_done"]["checks"][0]), legacy_action)

        env_a = {"JAVA_HOME": "/jdk/25", "JAVA_TOOL_OPTIONS": "-Duser.language=en -Duser.country=US"}
        env_b = {"JAVA_TOOL_OPTIONS": "-Duser.language=en -Duser.country=US", "JAVA_HOME": "/jdk/25"}
        c1 = copy.deepcopy(fixture.contract)
        c1["definition_of_done"]["checks"][0]["external_call"] = True
        c1["definition_of_done"]["checks"][0]["env"] = env_a
        c1["authorized_external_actions"].append(legacy_action)
        c2 = copy.deepcopy(c1)
        c2["definition_of_done"]["checks"][0]["env"] = env_b
        a1 = delivery.canonical_check_action(c1["definition_of_done"]["checks"][0])
        a2 = delivery.canonical_check_action(c2["definition_of_done"]["checks"][0])
        self.assertEqual(a1, a2)
        self.assertNotEqual(a1, legacy_action)
        with self.assertRaises(delivery.ContractError):
            delivery.validate_contract(c1)
        c1["authorized_external_actions"].append(a1)
        v1 = delivery.validate_contract(c1)
        self.assertIn(a1, v1["authorized_external_actions"])

    def test_wm10_secret_env_keys_and_values_rejected(self):
        fixture = Fixture()
        self.addCleanup(fixture.close)
        bad_envs = [
            {"API_TOKEN": "x"}, {"SECRET_PASSWORD": "x"}, {"MY_KEY": "x"}, {"KEY": "x"},
            {"lowercase": "x"}, {"1BAD": "x"}, {"GOOD": 123}, {"GOOD": "a\x00b"},
        ]
        for bad in bad_envs:
            with self.subTest(bad=bad):
                candidate = copy.deepcopy(fixture.contract)
                candidate["definition_of_done"]["checks"][0]["env"] = bad
                with self.assertRaises(delivery.ContractError):
                    delivery.validate_contract(candidate)

    def test_wm10_env_reaches_check_child_process(self):
        fixture = Fixture()
        self.addCleanup(fixture.close)
        java_home = "/opt/test-jdk-25"
        java_tool = "-Duser.language=en -Duser.country=US"
        check = fixture.contract["definition_of_done"]["checks"][0]
        check["command"] = [
            sys.executable, "-c",
            "import os,pathlib,sys;"
            f"ok = os.environ.get('JAVA_HOME') == {java_home!r} and os.environ.get('JAVA_TOOL_OPTIONS') == {java_tool!r};"
            "pathlib.Path('result.txt').write_text('done\\n' if ok else 'missing env\\n');"
            "sys.exit(0 if ok else 9)",
        ]
        check["env"] = {"JAVA_HOME": java_home, "JAVA_TOOL_OPTIONS": java_tool}
        fixture.contract["authorized_external_actions"].append(delivery.canonical_check_action(check))
        fixture.write_contract()
        result = fixture.run(FAKE_START_CORRECT="1")
        self.assertEqual(result.returncode, 0, result.stdout + result.stderr)
        self.assertEqual((fixture.repository / "result.txt").read_text(), "done\n")


if __name__ == "__main__":
    unittest.main()
