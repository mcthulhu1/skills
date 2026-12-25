"""Offline tests for v0.9 universal gitignore-aware workspace and dependency copy-in."""
import copy
import json
import os
import pathlib
import subprocess
import sys
import tempfile
import unittest
import unittest.mock

from test_supervised_delivery import Fixture, delivery

ENV_IGNORE_TEXT = "deps/\nlogs/\nmixed/\nbuild-gen.txt\n.env\n.claude-skills/\nlink-dir\nnode_modules/\noutput/\ngen-cache.txt\n"


def git(repo, *args):
    return subprocess.run(["git", "-C", str(repo), *args], check=True, capture_output=True, text=True).stdout


class GitRepoCase(unittest.TestCase):
    def setUp(self):
        fake_mode = unittest.mock.patch.dict(os.environ, {"SUPERVISED_DELIVERY_OFFLINE_FAKE": "1"})
        fake_mode.start()
        self.addCleanup(fake_mode.stop)

    def make_repo(self):
        tmp = tempfile.TemporaryDirectory(prefix="sd-v09-repo-")
        self.addCleanup(tmp.cleanup)
        root = pathlib.Path(tmp.name) / "repo"
        root.mkdir()
        subprocess.run(["git", "init", "-q", "-b", "main", str(root)], check=True)
        git(root, "config", "--local", "gc.auto", "0")
        git(root, "config", "--local", "maintenance.auto", "false")
        git(root, "config", "user.name", "fixture")
        git(root, "config", "user.email", "fixture@example.invalid")
        (root / ".gitignore").write_text(ENV_IGNORE_TEXT, encoding="utf-8")
        (root / "src").mkdir()
        (root / "src/keep.txt").write_text("keep\n", encoding="utf-8")
        git(root, "add", ".gitignore", "src/keep.txt")
        git(root, "-c", "core.hooksPath=/dev/null", "commit", "-q", "-m", "base")
        (root / "deps").mkdir()
        (root / "deps/pkg.txt").write_text("dep-v1", encoding="utf-8")
        os.symlink("../pkg.txt", str(root / "deps/bin-link"))
        (root / "logs").mkdir()
        (root / "logs/existing.txt").write_text("orig-log", encoding="utf-8")
        (root / "mixed").mkdir()
        (root / "mixed/tracked.txt").write_text("tracked-mixed", encoding="utf-8")
        (root / "mixed/local.log").write_text("local-mixed", encoding="utf-8")
        git(root, "add", "-f", "mixed/tracked.txt")
        git(root, "-c", "core.hooksPath=/dev/null", "commit", "-q", "-m", "force tracked in mixed")
        (root / "build-gen.txt").write_text("orig-gen", encoding="utf-8")
        (root / ".env").write_text("TOKEN=x\n", encoding="utf-8")
        (root / "deps/.env").write_text("TOKEN=y\n", encoding="utf-8")
        (root / ".claude-skills").mkdir()
        os.symlink("src/keep.txt", str(root / ".claude-skills/link"))
        return root

    @staticmethod
    def mini_contract(root):
        return {"repository": str(root), "allowed_writes": ["src/**"], "workspace_copy_ignored": []}


class SnapshotExclusionTest(GitRepoCase):
    def test_v901_workspace_copy_ignored_validation_and_canonical_action(self):
        fixture = Fixture()
        self.addCleanup(fixture.close)
        base = copy.deepcopy(fixture.contract)
        validated = delivery.validate_contract(copy.deepcopy(base))
        self.assertEqual(validated["workspace_copy_ignored"], [])
        self.assertEqual(delivery.owner_confirmation_summary(validated)["workspace_copy_ignored"], [])

        explicit = copy.deepcopy(base)
        explicit["workspace_copy_ignored"] = ["deps/", "logs/x", "deps"]
        validated2 = delivery.validate_contract(explicit)
        self.assertEqual(validated2["workspace_copy_ignored"], ["deps", "logs/x"])
        self.assertEqual(delivery.role_action("executor", "", validated2["executor"]),
                         delivery.role_action("executor", "", validated["executor"]))

        bad_values = ["deps", "", ["."], ["/abs"], ["../x"], ["a/.git/x"], [".env"], [1], [None], ["ok", ""],
                      [f"p{i}" for i in range(33)]]
        for bad in bad_values:
            with self.subTest(bad=bad):
                candidate = copy.deepcopy(base)
                candidate["workspace_copy_ignored"] = bad
                with self.assertRaises(delivery.ContractError):
                    delivery.validate_contract(candidate)

    def test_v902_git_snapshot_exclusions_exact_sets(self):
        root = self.make_repo()
        ex = delivery.git_snapshot_exclusions(self.mini_contract(root))
        self.assertIn("deps", ex["skip_dirs"])
        self.assertIn("logs", ex["skip_dirs"])
        self.assertIn(".claude-skills", ex["skip_dirs"])
        self.assertNotIn("mixed", ex["skip_dirs"])
        self.assertNotIn(".git", ex["skip_dirs"])
        self.assertIn("build-gen.txt", ex["skip_files"])
        self.assertIn("mixed/local.log", ex["skip_files"])
        self.assertNotIn("mixed/tracked.txt", ex["skip_files"])
        self.assertNotIn(".env", ex["skip_files"])
        self.assertNotIn("deps/.env", ex["skip_files"])

    def test_v903_symlink_checks_ignore_only_gitignored_symlinks(self):
        root = self.make_repo()
        baseline, _record = delivery.inspect_repository(self.mini_contract(root))
        self.assertNotIn("deps/pkg.txt", baseline)
        self.assertNotIn("logs/existing.txt", baseline)
        self.assertIn("src/keep.txt", baseline)
        self.assertEqual(baseline[".env"]["type"], "secret")

        os.symlink("src/keep.txt", str(root / "bad-link"))
        with self.assertRaisesRegex(delivery.ContractError, "symlinks"):
            delivery.inspect_repository(self.mini_contract(root))
        (root / "bad-link").unlink()

        os.symlink("src/keep.txt", str(root / "tracked-link"))
        git(root, "add", "tracked-link")
        git(root, "-c", "core.hooksPath=/dev/null", "commit", "-q", "-m", "tracked link")
        with self.assertRaisesRegex(delivery.ContractError, "symlinks"):
            delivery.inspect_repository(self.mini_contract(root))

    def test_v904_allowed_writes_overlap_ignored_still_rejected(self):
        root = self.make_repo()
        contract = {"repository": str(root), "allowed_writes": ["deps/pkg.txt"], "workspace_copy_ignored": []}
        with self.assertRaisesRegex(delivery.ContractError, "untracked or ignored"):
            delivery.inspect_repository(contract)

    def test_v907_exclusions_frozen_in_preflight_and_legacy_fallback(self):
        root = self.make_repo()
        state_dir = root.parent / "state"
        state_dir.mkdir(mode=0o700)
        contract = self.mini_contract(root)
        baseline = delivery.preflight(contract, str(state_dir))
        self.assertEqual(baseline.get(".gitignore", {}).get("type"), "file")
        saved = json.loads((state_dir / "preflight.json").read_text())
        self.assertEqual(saved["snapshot_exclusions"], delivery.git_snapshot_exclusions(contract))

        with (root / ".gitignore").open("a", encoding="utf-8") as stream:
            stream.write("src/\n")
        instance = object.__new__(delivery.Delivery)
        instance.state_dir = str(state_dir)
        instance._exclusions_cache = None
        self.assertEqual(instance._snapshot_exclusions(), saved["snapshot_exclusions"])
        snap = instance.snapshot_for(str(root))
        self.assertIn("src/keep.txt", snap)

        saved.pop("snapshot_exclusions")
        (state_dir / "preflight.json").write_text(json.dumps(saved))
        instance._exclusions_cache = None
        self.assertEqual(instance._snapshot_exclusions(), {"skip_dirs": [], "skip_files": []})

    def test_v908_secret_walk_skips_dirs_but_keeps_root_env(self):
        root = self.make_repo()
        ex = delivery.git_snapshot_exclusions(self.mini_contract(root))
        meta = delivery.secret_metadata(str(root), skip_dirs=ex["skip_dirs"])
        self.assertIn(".env", meta)
        self.assertNotIn("deps/.env", meta)


class WorkspaceCopyIgnoredE2ETest(GitRepoCase):
    def make_fixture_with_ignored(self):
        fixture = Fixture()
        self.addCleanup(fixture.close)
        (fixture.repository / ".gitignore").write_text(
            "node_modules/\noutput/\ngen-cache.txt\n", encoding="utf-8")
        git(fixture.repository, "add", ".gitignore")
        git(fixture.repository, "-c", "user.name=fixture", "-c", "user.email=fixture@example.invalid",
            "-c", "core.hooksPath=/dev/null", "commit", "-q", "-m", "ignore deps and outputs")
        (fixture.repository / "node_modules/pkg").mkdir(parents=True)
        (fixture.repository / "node_modules/pkg/tool.txt").write_text("dep-ready", encoding="utf-8")
        os.symlink("../pkg/tool.txt", str(fixture.repository / "node_modules/link-tool"))
        (fixture.repository / "output").mkdir()
        (fixture.repository / "output/orig.txt").write_text("keep-me", encoding="utf-8")
        return fixture

    def test_v905_e2e_copy_ignored_deps_and_ignored_outputs_not_published(self):
        fixture = self.make_fixture_with_ignored()
        fixture.contract["workspace_copy_ignored"] = ["node_modules"]
        check_cmd = [
            sys.executable, "-B", "-c",
            "import pathlib,sys;"
            "p=pathlib.Path('node_modules/pkg/tool.txt');"
            "sys.exit(9) if (not p.is_file() or p.read_text()!='dep-ready') else None;"
            "sys.exit(10) if pathlib.Path('output/orig.txt').exists() else None;"
            "pathlib.Path('output').mkdir(exist_ok=True);"
            "pathlib.Path('output/from-workspace.txt').write_text('new');"
            "pathlib.Path('gen-cache.txt').write_text('cache');",
        ]
        fixture.contract["definition_of_done"]["checks"].append({
            "id": "generate", "command": check_cmd, "timeout_seconds": 10,
            "external_call": False, "max_calls": 20,
        })
        fixture.write_contract()
        result = fixture.run(FAKE_START_CORRECT="1", FAKE_TWO_CHECKS="1")
        self.assertEqual(result.returncode, 0, result.stdout + result.stderr)
        self.assertEqual((fixture.repository / "result.txt").read_text(), "done\n")
        self.assertFalse((fixture.repository / "output/from-workspace.txt").exists())
        self.assertEqual((fixture.repository / "output/orig.txt").read_text(), "keep-me")
        self.assertFalse((fixture.repository / "gen-cache.txt").exists())
        self.assertEqual((fixture.repository / "node_modules/pkg/tool.txt").read_text(), "dep-ready")
        self.assertTrue((fixture.state / "workspace/node_modules/pkg/tool.txt").is_file())

    def test_v906_invalid_copy_ignored_preflight_rejected_without_roles(self):
        fixture = self.make_fixture_with_ignored()
        (fixture.repository / "plain-dir").mkdir()
        (fixture.repository / "plain-dir/file.txt").write_text("x", encoding="utf-8")
        os.symlink("plain-dir", str(fixture.repository / "link-dir"))

        for target in ("plain-dir", "missing-dir", "link-dir"):
            with self.subTest(target=target):
                candidate = copy.deepcopy(fixture.contract)
                candidate["workspace_copy_ignored"] = [target]
                validated = delivery.validate_contract(candidate)
                with self.assertRaises(delivery.ContractError):
                    delivery.inspect_repository(validated)

        fixture.contract["workspace_copy_ignored"] = ["plain-dir"]
        result = fixture.run(FAKE_START_CORRECT="1")
        self.assertEqual(result.returncode, 2, result.stdout + result.stderr)
        self.assertEqual(len(fixture.calls("executor")), 0)
        self.assertEqual(len(fixture.calls("controller")), 0)

    def test_v909_engine_is_domain_free_and_version_matches(self):
        entry = pathlib.Path(delivery.__file__)
        source = "\n".join([entry.read_text(encoding="utf-8")] + [
            path.read_text(encoding="utf-8")
            for path in sorted((entry.parent / "sd_engine").rglob("*.py"))])
        self.assertNotIn("/Users/", source)
        self.assertNotIn("node_modules", source)
        self.assertEqual(delivery.VERSION, "0.11.1")


if __name__ == "__main__":
    unittest.main()
