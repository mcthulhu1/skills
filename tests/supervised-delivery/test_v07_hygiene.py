"""Offline tests for Kimi role-home hook hygiene, Pi ID check and CLI metadata."""
import json
import os
import pathlib
import shutil
import stat
import subprocess
import sys
import unittest
import unittest.mock
import uuid

from test_supervised_delivery import LAUNCHER, Fixture, delivery

CONFIG_WITH_HOOKS = '''default_model = "kimi-code/k3.2-flash"

[thinking]
effort = "max"

[[hooks]]
event = "Stop"
command = "python3 /global/hook.py"
timeout = 30

[[hooks]]
event = "PostToolUse"
matcher = "Edit"
command = "python3 /global/post.py"

[models."kimi-code/k3.2-flash"]
provider = "managed:kimi-code"
model = "k3.2-flash"
max_context_size = 1048576
'''


TOML_PARSE_SCRIPT = "import json,sys,tomllib; print(json.dumps(tomllib.loads(sys.stdin.read())))"


def parse_toml_checked(text):
    try:
        import tomllib  # type: ignore
    except ImportError:
        candidates = []
        for name in ("python3.13", "python3.12", "python3.11", "python3"):
            candidate = shutil.which(name)
            if candidate and candidate not in candidates:
                candidates.append(candidate)
        for extra in ("/usr/bin/python3", os.path.join(os.sep, "opt", "homebrew", "bin", "python3")):
            if extra not in candidates:
                candidates.append(extra)
        payload = text.encode("utf-8")
        for candidate in candidates:
            try:
                completed = subprocess.run(
                    [candidate, "-c", TOML_PARSE_SCRIPT],
                    input=payload, capture_output=True, timeout=20, check=True)
            except (OSError, subprocess.SubprocessError):
                continue
            raw = completed.stdout
            return json.loads(raw.decode("utf-8") if isinstance(raw, bytes) else raw)
        raise AssertionError("no Python >=3.11 with tomllib interpreter found for TOML parse check")
    return tomllib.loads(text)


class HygieneAndMetadataTest(unittest.TestCase):
    def setUp(self):
        fake_mode = unittest.mock.patch.dict(os.environ, {"SUPERVISED_DELIVERY_OFFLINE_FAKE": "1"})
        fake_mode.start()
        self.addCleanup(fake_mode.stop)
        self.fixture = Fixture()
        self.addCleanup(self.fixture.close)

    def test_prepare_homes_strips_hooks_and_preserves_thinking_and_models(self):
        spec = self.fixture.contract["controller"]
        spec["cli"] = "kimi"
        spec["command"] = [sys.executable, str(pathlib.Path(__file__).with_name("fake_cli.py")), "controller"]
        home = pathlib.Path(spec["home"])
        home.mkdir(mode=0o700, parents=True, exist_ok=True)
        os.chmod(home, 0o700)
        config = home / "config.toml"
        config.write_text(CONFIG_WITH_HOOKS)
        before_mode = stat.S_IMODE(config.stat().st_mode)
        instance = object.__new__(delivery.Delivery)
        instance.contract = {"controller": spec, "executor": {
            "command": [sys.executable, "fake"], "home": str(self.fixture.directory / "other-home")},
            "reviewers": []}
        os.makedirs(instance.contract["executor"]["home"], mode=0o700, exist_ok=True)
        instance.prepare_homes()
        stripped = config.read_text()
        parsed = parse_toml_checked(stripped)
        self.assertNotIn("hooks", parsed)
        self.assertNotIn("[[hooks]]", stripped)
        self.assertEqual(parsed["thinking"]["effort"], "max")
        self.assertEqual(parsed["models"]["kimi-code/k3.2-flash"]["max_context_size"], 1048576)
        self.assertEqual(stat.S_IMODE(config.stat().st_mode), before_mode)

    def test_ensure_kimi_thinking_effort_also_strips_hooks_when_effort_already_set(self):
        home = self.fixture.directory / "effort-home"
        home.mkdir(mode=0o700)
        config = home / "config.toml"
        config.write_text(CONFIG_WITH_HOOKS)
        with unittest.mock.patch("sd_engine.runtime.offline_fake_enabled", return_value=False):
            delivery.ensure_kimi_thinking_effort(str(home), "max")
        parsed = parse_toml_checked(config.read_text())
        self.assertNotIn("hooks", parsed)
        self.assertEqual(parsed["thinking"]["effort"], "max")

    def test_pi_valid_id_explicit_uuid_branch(self):
        self.assertTrue(delivery.valid_id(str(uuid.uuid4()), "pi"))
        self.assertFalse(delivery.valid_id("01KNOTAUUID", "pi"))
        self.assertFalse(delivery.valid_id("abc-def", "pi"))

    def test_main_help_description_is_cli_neutral(self):
        result = subprocess.run([sys.executable, str(LAUNCHER), "--help"], capture_output=True, text=True, timeout=30)
        self.assertEqual(result.returncode, 0, result.stderr)
        self.assertIn("Kimi, Codex and Pi", result.stdout)
        self.assertNotIn("Fresh Kimi controller, resumable Codex CLI executor", result.stdout)


if __name__ == "__main__":
    unittest.main()
