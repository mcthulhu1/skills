"""Part A tests for A20: standard local config layout and everyday CLI home protection."""
import copy
import json
import os
import pathlib
import stat
import subprocess
import sys
import tempfile
import unittest
import unittest.mock

from test_supervised_delivery import delivery, Fixture

KIMI_CFG = '[thinking]\neffort = "high"\n[[hooks]]\nevent = "PostToolUse"\n'


class HomeProtectionTests(unittest.TestCase):
    def setUp(self):
        self.tmp = pathlib.Path(tempfile.mkdtemp(prefix="sd-a20-"))
        self.addCleanup(lambda: __import__("shutil").rmtree(self.tmp, ignore_errors=True))
        self.fake_home = self.tmp / "user-home"
        self.fake_home.mkdir(mode=0o700)
        self.xdg = self.tmp / "xdg"
        self.xdg.mkdir(mode=0o700)
        self.kimi_home = self.fake_home / ".kimi-code"
        self.codex_home = self.fake_home / ".codex"
        self.kimi_home.mkdir(mode=0o700)
        self.codex_home.mkdir(mode=0o700)
        (self.kimi_home / "config.toml").write_text(KIMI_CFG, encoding="utf-8")
        (self.codex_home / "config.toml").write_text(KIMI_CFG, encoding="utf-8")
        self.kimi_bytes = (self.kimi_home / "config.toml").read_bytes()
        self.codex_bytes = (self.codex_home / "config.toml").read_bytes()

    def make_fixture(self):
        f = Fixture()
        self.addCleanup(f.close)
        return f

    def env(self, f, **extra):
        base = f.environment(HOME=str(self.fake_home), XDG_CONFIG_HOME=str(self.xdg))
        base.pop("SUPERVISED_DELIVERY_PROFILE", None)
        base.update(extra)
        return base

    def run_validate(self, f, contract_dict, **extra_env):
        path = f.directory / "c-home.json"
        path.write_text(json.dumps(contract_dict), encoding="utf-8")
        state_dir = f.directory / "state-home-validate"
        proc = subprocess.run(
            [sys.executable, str(delivery.__file__), "validate", str(path), "--state-dir", str(state_dir), "--json"],
            capture_output=True, text=True, env=self.env(f, **extra_env), timeout=60)
        payload = json.loads(proc.stdout) if proc.stdout.strip() else {}
        return proc, payload, state_dir

    def test_default_home_refused_in_validate_and_run_direct_and_symlink_untouched(self):
        for kind in ("direct", "symlink"):
            with self.subTest(kind=kind):
                f = self.make_fixture()
                home_target = str(self.codex_home)
                if kind == "symlink":
                    link = f.directory / f"link-{kind}"
                    link.symlink_to(self.codex_home, target_is_directory=True)
                    home_target = str(link)
                f.contract["executor"]["home"] = home_target
                f.write_contract()
                proc, payload, state_dir = self.run_validate(f, f.contract)
                self.assertEqual(proc.returncode, 2, proc.stdout + proc.stderr)
                self.assertFalse(payload.get("valid"))
                self.assertIn("homes/executor", payload.get("error", ""))
                run_proc = subprocess.run(
                    [sys.executable, str(delivery.__file__), "run", str(f.contract_path),
                     "--state-dir", str(f.state)], capture_output=True, text=True,
                    env=self.env(f, SUPERVISED_DELIVERY_OFFLINE_FAKE="1"), timeout=60)
                self.assertEqual(run_proc.returncode, 2, run_proc.stdout + run_proc.stderr)
                self.assertFalse(f.state.exists(), "fresh run must refuse default home before any state write")
                self.assertEqual((self.codex_home / "config.toml").read_bytes(), self.codex_bytes)
                self.assertEqual(f.calls("controller"), [])

        with unittest.mock.patch.dict(os.environ, {"HOME": str(self.fake_home),
                                                  "SUPERVISED_DELIVERY_OFFLINE_FAKE": "1"}):
            with self.assertRaises(delivery.ContractError):
                delivery.ensure_kimi_thinking_effort(str(self.kimi_home), "low")
            with self.assertRaises(delivery.ContractError):
                delivery.ensure_kimi_thinking_effort("~/.kimi-code/../.kimi-code", "low")
        self.assertEqual((self.kimi_home / "config.toml").read_bytes(), self.kimi_bytes)

    def test_saved_run_with_default_home_stops_recoverably_without_modifying_home(self):
        f = self.make_fixture()
        run1 = f.run(FAKE_START_CORRECT="1")
        self.assertEqual(run1.returncode, 0, run1.stdout + run1.stderr)
        sp = f.state / "state.json"
        st = json.loads(sp.read_text(encoding="utf-8"))
        st["status"] = "ready"
        st["phase"] = "executor"
        sp.write_text(json.dumps(st), encoding="utf-8")
        f.contract["executor"]["home"] = str(self.codex_home)
        f.write_contract()
        for _ in range(2):
            proc = subprocess.run(
                [sys.executable, str(delivery.__file__), "run", str(f.contract_path),
                 "--state-dir", str(f.state)], capture_output=True, text=True,
                env=self.env(f, SUPERVISED_DELIVERY_OFFLINE_FAKE="1"), timeout=60)
            self.assertEqual(proc.returncode, 5, proc.stdout + proc.stderr)
            saved = f.saved()
            self.assertEqual(saved["status"], "awaiting_owner")
            self.assertEqual(saved["pending_owner_action"]["kind"], "default_cli_home_refused")
            self.assertIn("homes/executor", json.dumps(saved["pending_owner_action"]))
            self.assertEqual((self.codex_home / "config.toml").read_bytes(), self.codex_bytes)

    def test_validate_reports_multiple_home_problems_together_with_fix_commands(self):
        f = self.make_fixture()
        c = copy.deepcopy(f.contract)
        for role in [c["controller"], c["executor"]] + c["reviewers"]:
            role["cli"] = "codex"
        missing_home = self.tmp / "missing-role-home"
        mode_home = self.tmp / "mode-home"
        mode_home.mkdir(mode=0o755)
        os.chmod(mode_home, 0o755)
        empty_dir = self.tmp / "empty-home"
        empty_dir.mkdir(mode=0o700)
        state_dir = f.directory / "planned-state"
        inside_home = state_dir / "nested-role-home"
        c["controller"]["home"] = str(missing_home)
        c["executor"]["home"] = str(mode_home)
        second = copy.deepcopy(c["reviewers"][0])
        second["id"] = "second"
        second["home"] = str(empty_dir)
        third = copy.deepcopy(c["reviewers"][0])
        third["id"] = "third"
        third["home"] = str(inside_home)
        fourth = copy.deepcopy(c["reviewers"][0])
        fourth["id"] = "fourth"
        fourth["home"] = str(self.codex_home)
        c["reviewers"] = [second, third, fourth]
        # Share executor's non-0700 home with another non-Pi role via discovery-like extra role not allowed;
        # share between second and controller? controller is missing home; add sharing via reviewers:
        second["home"] = str(mode_home)
        path = f.directory / "multi-home.json"
        path.write_text(json.dumps(c), encoding="utf-8")
        with unittest.mock.patch.dict(os.environ, {
                "HOME": str(self.fake_home), "XDG_CONFIG_HOME": str(self.xdg),
                "SUPERVISED_DELIVERY_OFFLINE_FAKE": "0", "SUPERVISED_DELIVERY_PROFILE": ""}):
            with self.assertRaises(delivery.ContractError) as ctx:
                delivery.validate_dry_run(str(path), str(state_dir))
        msg = str(ctx.exception)
        lines = [l for l in msg.splitlines() if l.strip()]
        self.assertGreaterEqual(len(lines), 5, msg)
        self.assertIn(str(missing_home), msg)
        self.assertIn("chmod 700", msg)
        self.assertIn("mkdir", msg)
        self.assertIn("codex login", msg)
        self.assertIn("CLI homes must be disjoint", msg)
        self.assertIn("share", msg.lower())
        self.assertFalse(state_dir.exists())
        self.assertEqual(f.calls("executor"), [])
        # Default home line itself carries recommended homes/ path:
        self.assertIn("homes/fourth", msg)

    def test_examples_use_standard_homes_tilde_expands_and_default_profile_found(self):
        plugin = delivery_path_plugin()
        for name in ("contract.example.json", "contract.workspace.example.json"):
            data = json.loads((plugin / name).read_text(encoding="utf-8"))
            roles = [data.get(k) for k in ("controller", "executor", "discovery", "architect")
                     if isinstance(data.get(k), dict)] + list(data.get("reviewers") or [])
            for r in roles:
                self.assertTrue(r["home"].startswith("~/.config/supervised-delivery/homes/"), r["home"])
                expanded = delivery.role_home(copy.deepcopy(r), "role")
                self.assertNotIn("~", expanded)
                self.assertTrue(expanded.endswith(os.path.relpath(r["home"], "~/.config")), (expanded, r["home"]))

        f = self.make_fixture()
        single_ex = json.loads((plugin / "contract.example.json").read_text(encoding="utf-8"))
        single_ex["repository"] = str(f.repository)
        with unittest.mock.patch.dict(os.environ, {
                "SUPERVISED_DELIVERY_OFFLINE_FAKE": "1", "XDG_CONFIG_HOME": str(self.xdg),
                "HOME": str(self.fake_home)}):
            os.environ.pop("SUPERVISED_DELIVERY_PROFILE", None)
            validated = delivery.validate_contract(single_ex, enforce_reviewer_floor=False)
        for r in [validated["controller"], validated["executor"], validated["architect"]] + validated["reviewers"]:
            self.assertNotIn("~", r["home"])
            self.assertTrue(r["home"].startswith(
                os.path.realpath(str(self.fake_home / ".config" / "supervised-delivery" / "homes"))))

        env = {"XDG_CONFIG_HOME": str(self.xdg)}
        with unittest.mock.patch.dict(os.environ, env):
            os.environ.pop("SUPERVISED_DELIVERY_PROFILE", None)
            prof_dir = self.xdg / "supervised-delivery"
            prof_dir.mkdir(mode=0o700)
            doc = {"version": 1, "reviewers_by_size": {"S": [{"model": "synthetic-r"}]}}
            (prof_dir / "profile.json").write_text(json.dumps(doc), encoding="utf-8")
            info = delivery.sd_operator_profile.load_operator_profile()
            self.assertNotEqual(info["digest"], "no profile")
            self.assertEqual(info["profile"], doc)


def delivery_path_plugin():
    return pathlib.Path(delivery.__file__).resolve().parent


if __name__ == "__main__":
    unittest.main()
