"""Shared helpers for v0.11 workspace and single-repo tests (offline fake CLI only)."""
import copy
import hashlib
import json
import pathlib
import subprocess
import sys
import unittest

from test_supervised_delivery import FAKE, delivery
from test_v010_discovery_scope import WorkspaceFixture, make_git_repo, run_git


def matrix_row(row_id, repo, spec_ref="spec-1", expected=None):
    return {
        "id": row_id,
        "repos": [repo] if repo else [],
        "blocks": ["B1"],
        "spec_ref": spec_ref,
        "field_case": f"field case for {row_id}",
        "input_units_null": "null -> 0; units: items",
        "formula_guard": "guard applies on main branch only",
        "expected": expected or f"expected value for {row_id}",
        "test_spec": f"test {row_id} asserts expected value",
    }


class WsV011Case(unittest.TestCase):
    def setUp(self):
        self.f = WorkspaceFixture()
        self.addCleanup(self.f.close)
        # Add architect role spec by default; tests that do not run Phase 0 simply never invoke it.
        f = self.f
        f.contract["architect"] = {
            "command": [sys.executable, str(FAKE), "architect"], "cli": "kimi",
            "model": "synthetic-arch-model", "provider": "moonshot",
            "effort": "high", "home": str(f.directory / "arch-home"), "estimated_tokens": 10,
            "external_call": True, "timeout_seconds": 30,
        }
        f.contract["controller"] = {
            "command": [sys.executable, str(FAKE), "controller"], "cli": "kimi",
            "model": "synthetic-chief-model", "provider": "moonshot",
            "effort": "high", "home": str(f.directory / "chief-home"), "estimated_tokens": 10,
            "external_call": True, "timeout_seconds": 30,
        }
        f.contract["budgets"]["architect_turns"] = 20
        f.contract["budgets"]["controller_turns"] = 40
        f.contract["budgets"]["discovery_turns"] = 30
        f.write_contract()

    def add_repo(self, name, check_id, letter=None, allowed_writes=None):
        f = self.f
        repo = make_git_repo(f.workspace, name)
        check = {
            "id": check_id,
            "command": [sys.executable, "-c",
                        f"import pathlib,sys; p=pathlib.Path('src/{letter}.txt'); sys.exit(0 if p.is_file() and p.read_text()=='{letter.upper()}\\n' else 1)"],
            "timeout_seconds": 10, "external_call": False, "max_calls": 80, "repo": name,
        }
        f.contract["definition_of_done"]["checks"].append(check)
        f.write_contract()
        return repo

    def add_simple_check(self, check_id, repo, python_expr, cwd="."):
        check = {
            "id": check_id, "repo": repo, "cwd": cwd,
            "command": [sys.executable, "-c", f"import pathlib,sys; sys.exit(0 if ({python_expr}) else 1)"],
            "timeout_seconds": 10, "external_call": False, "max_calls": 100,
        }
        self.f.contract["definition_of_done"]["checks"].append(check)
        self.f.write_contract()
        return check

    def discovery_doc(self, change_specs, extra_not_required=None, matrix_rows=None, gaps=None, extra=None):
        rows = []
        for spec in change_specs:
            rel = spec["repo"]
            row = {
                "repo": rel, "disposition": "change", "reason": spec.get("reason", f"change {rel}"),
                "evidence": [{"path": "src/base.txt", "line": 1, "symbol": "base line 1"}],
                "allowed_writes": spec.get("allowed_writes") or ["src/**"],
                "expected_branch": spec.get("expected_branch") or "feature/example-task",
                "base_branch": "main", "checks": spec["checks"],
                "depends_on": spec.get("depends_on") or [],
                "commit_title": spec.get("commit_title") or f"feat: update {rel}",
            }
            for k in ("publish_after", "notes", "instruction", "baseline_may_fail"):
                if k in spec:
                    row[k] = spec[k]
            rows.append(row)
        for rel in (extra_not_required or []):
            rows.append({"repo": rel, "disposition": "not_required",
                         "reason": f"{rel} not needed for this contract",
                         "evidence": [{"path": "src/base.txt", "repo": "svc-a", "line": 1, "symbol": "base line 1"}]})
        doc = {"summary": "multi repo impact", "repos": rows}
        if matrix_rows is None:
            matrix_rows = [matrix_row(f"M-{i + 1}", r["repo"], spec_ref=f"spec-{r['repo']}")
                           for i, r in enumerate(rows) if r["disposition"] == "change"]
        if matrix_rows is not False:
            doc["contract_matrix"] = matrix_rows
        if gaps is not None:
            doc["spec_gaps"] = gaps
        if extra:
            doc.update(extra)
        return doc

    def run_phase1(self, doc, env_extra=None, expect=5):
        f = self.f
        f.write_contract()
        run1 = f.run(FAKE_DISCOVERY_SEQUENCE_JSON=json.dumps([doc]), **(env_extra or {}))
        if expect is not None:
            self.assertEqual(run1.returncode, expect, run1.stdout + run1.stderr)
        return run1

    def approve_scope(self, scope=None, scope_mutator=None, confirm=True, extra_confirm_env=None):
        f = self.f
        if scope is None:
            scope = json.loads((f.state / "suggested-scope.json").read_text(encoding="utf-8"))
        scope = copy.deepcopy(scope)
        scope["assumptions"] = scope.get("assumptions") or [
            {"question": "clarify", "answer": "Confirmed assumption body for prompts"}]
        saved = f.saved()
        if saved.get("phase0_pipeline_version") == 2:
            examples = saved.get("phase0_examples") or []
            scope.setdefault("confirmed_examples", [ex["id"] for ex in examples])
            disps = []
            for gap in saved.get("spec_gaps") or []:
                gid = gap.get("id") or gap["question"]
                disps.append({"id": gid, "disposition": "assumption", "answer": "assumed per spec",
                              "reason": "owner accepted assumption"})
            scope.setdefault("question_dispositions", disps)
            for row in scope.get("repos") or []:
                if row.get("checks"):
                    row.setdefault("baseline_may_fail", list(row["checks"]))
        if scope_mutator is not None:
            scope_mutator(scope)
        scope_path = f.directory / "approved-scope.json"
        scope_path.write_text(json.dumps(scope), encoding="utf-8")
        dry = f.approve_scope(scope_path)
        self.assertEqual(dry.returncode, 0, dry.stdout + dry.stderr)
        digest = json.loads(dry.stdout)["scope_sha256"]
        if confirm:
            applied = f.approve_scope(scope_path, confirm=digest)
            self.assertEqual(applied.returncode, 0, applied.stdout + applied.stderr)
        return scope, digest, scope_path

    def approve_from_suggested(self, doc, scope_mutator=None, env_extra=None):
        self.run_phase1(doc, env_extra=env_extra)
        return self.approve_scope(scope_mutator=scope_mutator)

    def make_branch(self, repo_path, branch="feature/example-task"):
        run_git(repo_path, "checkout", "-q", "-b", branch)

    def run_until(self, max_steps=12, env_extra=None):
        run = None
        for _ in range(max_steps):
            run = self.f.run(**(env_extra or {}))
            if run.returncode != 5:
                return run
            saved = self.f.saved()
            kind = (saved.get("pending_owner_action") or {}).get("kind")
            if kind not in ("branch_required",):
                return run
        return run

    def cli_json(self, args, env_extra=None):
        proc = subprocess.run([sys.executable, str(delivery.__file__)] + args + ["--json"],
                              capture_output=True, text=True, env=self.f.env(**(env_extra or {})), timeout=60)
        try:
            payload = json.loads(proc.stdout) if proc.stdout.strip() else {}
        except ValueError:
            payload = {"raw_stdout": proc.stdout}
        return proc, payload
