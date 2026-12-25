"""Structural and patching guarantees for the sd_engine package."""
import ast
import json
import os
import pathlib
import subprocess
import sys
import tempfile
import time
import unittest
import unittest.mock

from test_supervised_delivery import PLUGIN, delivery

ENGINE_DIR = PLUGIN / "sd_engine"
ENTRY_POINT = PLUGIN / "supervised_delivery.py"

EXPECTED_OVERRIDES = {
    "__init__", "architect_turn", "base_ok", "begin_read_only", "effective_checks", "end_read_only",
    "finish_initialization", "guard_git", "guard_secret_file", "guard_secret_files", "guard_unchanged",
    "prepare_homes", "protected_state_hashes", "report", "review_bundle_payload", "review_turn",
    "role_contract", "run_state_machine", "snapshot_for", "verify_acceptance_identities",
    "verify_budget_amendment_safety", "verify_evidence_logs", "verify_interrupted_read_only",
    "write_evidence", "write_review_bundle",
}

ALLOWED_OVER_200 = {
    "cli:main": "longer than 200 lines, to be shortened",
    "commands/phase0:resolve_findings_action": "longer than 200 lines, to be shortened",
    "contract:validate_contract": "longer than 200 lines, to be shortened",
    "matrix:validate_impact_map": "longer than 200 lines, to be shortened",
    "phase0/lanes:validate_analyst_lane_output": "longer than 200 lines, to be shortened",
    "phase0/lanes:merge_analyst_lane_results": "longer than 200 lines, to be shortened",
    "phase0/ws_chief:Phase0WsChiefMixin.phase_discover_phase0": "longer than 200 lines, to be shortened",
    "scope:build_normalized_scope": "longer than 200 lines, to be shortened",
    "single/apply:SingleApplyMixin.apply_path": "longer than 200 lines, to be shortened",
    "single/controller:SingleControllerMixin.validate_controller_response": "longer than 200 lines, to be shortened",
    "single/review:SingleReviewMixin.review_turn": "longer than 200 lines, to be shortened",
    "single/run:SingleRunMixin.run_state_machine": "longer than 200 lines, to be shortened",
    "workspace/executor:WorkspaceExecutorMixin.phase_executor_run": "longer than 200 lines, to be shortened",
}


def _module_name_for_path(path):
    rel = path.relative_to(ENGINE_DIR).with_suffix("")
    parts = list(rel.parts)
    if parts[-1] == "__init__":
        parts = parts[:-1]
    return ".".join(["sd_engine"] + parts)


def _known_module_names():
    return {_module_name_for_path(p) for p in ENGINE_DIR.rglob("*.py")}


class EngineSplitStructureTests(unittest.TestCase):
    def test_imports_top_level_star_free_and_acyclic(self):
        known = _known_module_names()
        edges = {m: set() for m in known}
        for path in sorted(ENGINE_DIR.rglob("*.py")):
            mod = _module_name_for_path(path)
            tree = ast.parse(path.read_text(encoding="utf-8"))
            top_imports = [n for n in tree.body if isinstance(n, (ast.Import, ast.ImportFrom))]
            for node in ast.walk(tree):
                if isinstance(node, (ast.Import, ast.ImportFrom)):
                    self.assertIn(node, top_imports, f"{mod}: non-top-level import at line {node.lineno}")
                    for alias in node.names:
                        self.assertNotEqual(alias.name, "*", f"{mod}: star import")
            for node in top_imports:
                targets = []
                if isinstance(node, ast.Import):
                    targets = [a.name for a in node.names]
                elif node.module and (node.module == "sd_engine" or node.module.startswith("sd_engine.")):
                    for a in node.names:
                        candidate = f"{node.module}.{a.name}"
                        targets.append(candidate if candidate in known else node.module)
                for target in targets:
                    if target in known and target != mod:
                        self.assertNotEqual(target, "sd_engine.cli", f"{mod} imports CLI upwards")
                        edges[mod].add(target)

        indegree = {m: 0 for m in known}
        for targets in edges.values():
            for t in targets:
                indegree[t] += 1
        queue = sorted(m for m, d in indegree.items() if d == 0)
        ordered = []
        while queue:
            cur = queue.pop(0)
            ordered.append(cur)
            for nxt in sorted(edges[cur]):
                indegree[nxt] -= 1
                if indegree[nxt] == 0:
                    queue.append(nxt)
        self.assertEqual(len(ordered), len(known), f"import cycle among: {sorted(set(known) - set(ordered))}")

    def test_module_and_function_line_limits(self):
        over_200 = {}
        for path in sorted(ENGINE_DIR.rglob("*.py")):
            rel = str(path.relative_to(ENGINE_DIR))[:-3]
            src = path.read_text(encoding="utf-8")
            self.assertLessEqual(len(src.splitlines()), 1500, f"{rel} exceeds 1500 lines")
            tree = ast.parse(src)
            for node in ast.walk(tree):
                if isinstance(node, (ast.FunctionDef, ast.AsyncFunctionDef)):
                    self.assertEqual(node.body[0].col_offset, node.col_offset + 4,
                                     f"{rel}:{node.lineno} body must be indented by 4 spaces from def")
                if isinstance(node, ast.FunctionDef):
                    lines = node.end_lineno - node.lineno + 1
                    if lines > 200:
                        cls = next((c.name for c in tree.body if isinstance(c, ast.ClassDef) and node in c.body), None)
                        q = f"{rel}:{(cls + '.') if cls else ''}{node.name}"
                        over_200[q] = lines
        self.assertEqual(set(over_200), set(ALLOWED_OVER_200), f"unexpected >200 line functions: {over_200}")

    def test_wall_deadline_single_owner_module(self):
        from sd_engine import runtime as sd_runtime

        runtime_assigns = 0
        self.assertFalse(hasattr(delivery, "WALL_DEADLINE"),
                         "entry point must not re-export a WALL_DEADLINE copy")
        for path in sorted(ENGINE_DIR.rglob("*.py")) + [ENTRY_POINT]:
            tree = ast.parse(path.read_text(encoding="utf-8"))
            for node in ast.walk(tree):
                if isinstance(node, ast.Global):
                    self.assertNotIn("WALL_DEADLINE", node.names, f"{path}: global WALL_DEADLINE")
                if isinstance(node, ast.ImportFrom):
                    self.assertNotIn("WALL_DEADLINE", [a.name for a in node.names],
                                     f"{path}: from-import copies WALL_DEADLINE")
                if isinstance(node, ast.Name) and node.id == "WALL_DEADLINE":
                    if isinstance(node.ctx, ast.Load):
                        self.fail(f"{path}:{node.lineno} reads bare WALL_DEADLINE instead of module attribute")
                    if isinstance(node.ctx, ast.Store):
                        self.assertEqual(path.name, "runtime.py", f"{path}: WALL_DEADLINE assigned outside runtime")
                        runtime_assigns += 1
        self.assertGreaterEqual(runtime_assigns, 1)
        with unittest.mock.patch.object(sd_runtime, "WALL_DEADLINE", time.monotonic() - 1):
            with self.assertRaises(delivery.BudgetExhausted):
                sd_runtime.check_deadline()
        self.assertIsNone(sd_runtime.WALL_DEADLINE)

    def test_class_mro_overrides_and_super_chain(self):
        self.assertTrue(issubclass(delivery.WorkspaceDelivery, delivery.Delivery))
        mro = delivery.WorkspaceDelivery.__mro__
        delivery_pos = mro.index(delivery.Delivery)
        for name in EXPECTED_OVERRIDES:
            owner = next(c for c in mro if name in c.__dict__)
            self.assertLess(mro.index(owner), delivery_pos,
                            f"WorkspaceDelivery.{name} must win over Delivery and its mixins")
            self.assertIsNot(getattr(delivery.WorkspaceDelivery, name), getattr(delivery.Delivery, name))

        for method_name in ("review_turn", "report"):
            owner = next(c for c in mro if method_name in c.__dict__)
            start = mro.index(owner) + 1
            nxt = next(c for c in mro[start:] if method_name in c.__dict__)
            self.assertIs(getattr(nxt, method_name), getattr(delivery.Delivery, method_name))

    def test_patching_defining_modules_intercepts_real_calls(self):
        from sd_engine import files, gitrepo, history, process

        with tempfile.TemporaryDirectory() as tmp:
            target = pathlib.Path(tmp) / "state.json"
            with unittest.mock.patch("sd_engine.files.atomic_write", wraps=files.atomic_write) as wrapped:
                files.atomic_json(str(target), {"value": 7})
                self.assertEqual(wrapped.call_count, 1)
            self.assertEqual(json.loads(target.read_text()), {"value": 7})

        fake_proc = subprocess.CompletedProcess(["git"], 0, stdout=b"branch-out", stderr=b"")
        with unittest.mock.patch("sd_engine.process.local_process", return_value=fake_proc) as mocked_local:
            self.assertEqual(gitrepo.git_output("/nonexistent-repo", ["branch"]), "branch-out")
            self.assertEqual(mocked_local.call_count, 1)

        with unittest.mock.patch.dict(os.environ, {"XDG_STATE_HOME": ""}), \
                unittest.mock.patch("sd_engine.runtime.offline_fake_enabled", return_value=True) as mocked_fake:
            self.assertFalse(history.persistent_memory_enabled())
            self.assertTrue(mocked_fake.called)
        with unittest.mock.patch("sd_engine.process.clean_environment", wraps=process.clean_environment) as env_spy:
            self.assertTrue(process.executable_path(["python3"]))
            self.assertTrue(env_spy.called)

    def test_thin_facade_and_symlink_entry_point(self):
        from sd_engine import cli

        self.assertIs(delivery.main, cli.main)
        self.assertEqual(pathlib.Path(delivery.__file__).name, "supervised_delivery.py")
        identity = delivery.build_identity()
        self.assertTrue(identity["manifest_matches"], identity)
        self.assertEqual(identity["launcher_path"], str(pathlib.Path(delivery.__file__).resolve()))

        with tempfile.TemporaryDirectory() as tmp:
            link = pathlib.Path(tmp) / "launcher-link.py"
            link.symlink_to(delivery.__file__)
            proc = subprocess.run([sys.executable, "-B", str(link), "--version"],
                                  cwd=tmp, capture_output=True, text=True, timeout=30)
            self.assertEqual(proc.returncode, 0, proc.stdout + proc.stderr)
            self.assertIn("0.11.1", proc.stdout + proc.stderr)


if __name__ == "__main__":
    unittest.main()
