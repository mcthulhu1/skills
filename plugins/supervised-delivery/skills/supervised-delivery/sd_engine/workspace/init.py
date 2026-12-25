"""WorkspaceDelivery mixin for initialization and workspace home setup."""

import copy
import hashlib
import json
import os
import threading
import time

from sd_engine.adapters import common as _m_adapters_common
from sd_engine.adapters import kimi as _m_adapters_kimi
from sd_engine import contract as _m_contract
from sd_engine import errors as _m_errors
from sd_engine import files as _m_files
from sd_engine import gitrepo as _m_gitrepo
from sd_engine import runtime as _m_runtime
from sd_engine import scope as _m_scope
from sd_engine import secret_guard as _m_secret_guard
from sd_engine import snapshots as _m_snapshots
from sd_engine import sources as _m_sources
from sd_engine import publication_boundary as sd_publication_boundary



class WorkspaceInitMixin:
    def __init__(self, contract_path, state_dir, confirmed_sha256=None):

        self.contract_path = os.path.realpath(os.path.abspath(contract_path))
        self.confirmed_sha256 = confirmed_sha256
        short_secrets = sorted(key for key, value in os.environ.items()
                               if _m_secret_guard.SECRET_KEY.search(key) and 0 < len(value) < 4)
        if short_secrets:
            raise _m_errors.ContractError("unset short secret-looking environment values before running; affected variable names: "
                                + ", ".join(short_secrets))
        try:
            with open(self.contract_path, "rb") as stream:
                self.contract_bytes = stream.read()
            source = json.loads(self.contract_bytes.decode("utf-8"))
        except (OSError, UnicodeDecodeError, json.JSONDecodeError) as exc:
            raise _m_errors.ContractError(f"cannot read a valid JSON contract: {self.contract_path}") from exc
        self.contract_sha256 = hashlib.sha256(self.contract_bytes).hexdigest()
        requested_wall = source.get("budgets", {}).get("wall_seconds", 14400) if isinstance(source, dict) else 14400
        if type(requested_wall) is not int or requested_wall <= 0:
            requested_wall = 14400
        _m_runtime.WALL_DEADLINE = time.monotonic() + requested_wall
        resolved_state_dir = os.path.realpath(os.path.abspath(os.path.expanduser(state_dir)))
        floor = None if not os.path.exists(os.path.join(resolved_state_dir, "state.json")) else False
        contract_base_dir = os.path.dirname(self.contract_path)
        saved_state_file = os.path.join(resolved_state_dir, "state.json")
        if os.path.isfile(saved_state_file):
            saved_orig = _m_files.load_json(saved_state_file).get("contract_path")
            if isinstance(saved_orig, str) and os.path.isabs(saved_orig):
                contract_base_dir = os.path.dirname(os.path.realpath(saved_orig))
        _m_contract._load_operator_profile_checked()
        self.contract = _m_contract.validate_contract(source, contract_base_dir,
                                          enforce_reviewer_floor=floor)
        if not self.contract.get("workspace_root"):
            raise _m_errors.ContractError("WorkspaceDelivery requires workspace_root contract")
        self.workspace_root = self.contract["workspace_root"]
        self.source_repository = self.workspace_root
        self.repository = self.workspace_root
        self.state_dir = resolved_state_dir
        if _m_files.same_or_inside(self.state_dir, self.workspace_root):
            raise _m_errors.ContractError("state directory must be outside workspace_root")
        try:
            sd_publication_boundary.ensure_outside_git_worktree(self.state_dir)
        except ValueError as exc:
            raise _m_errors.ContractError(str(exc)) from exc
        if os.path.islink(os.path.abspath(os.path.expanduser(state_dir))):
            raise _m_errors.ContractError("state directory must not be a symlink")
        if os.path.isdir(self.state_dir) and not os.path.exists(os.path.join(self.state_dir, "state.json")):
            existing = set(os.listdir(self.state_dir)) - _m_sources.allowed_initial_state_names(self.contract)
            if existing:
                raise _m_errors.ContractError("a new run needs an empty dedicated state directory")
        os.makedirs(self.state_dir, mode=0o700, exist_ok=True)
        os.chmod(self.state_dir, 0o700)
        self.state_path = os.path.join(self.state_dir, "state.json")
        self.events_path = os.path.join(self.state_dir, "events.jsonl")
        self.baseline_path = os.path.join(self.state_dir, "baseline.json")
        self.state = None
        self.baseline = {}
        self.run_lock = None
        self.repository_lock = None
        self._state_lock = threading.RLock()
        self._repo_exclusions_cache = {}
        labeled_specs = []
        if self.contract.get("controller") is not None:
            labeled_specs.append(("controller", self.contract["controller"]))
        labeled_specs += [("executor", self.contract["executor"]), ("discovery", self.contract["discovery"])]
        labeled_specs += [(f"reviewer {r['id']}", r) for r in self.contract["reviewers"]]
        if self.contract.get("architect"):
            labeled_specs.append(("architect", self.contract["architect"]))
        _m_adapters_common.validate_home_boundaries([s["home"] for _l, s in labeled_specs], self.workspace_root, self.state_dir)

    def prepare_homes(self):
        dh = _m_adapters_common.default_cli_home_problems(self.contract)
        if dh:
            raise _m_errors.ContractError("\n".join(dh))
        specs = []
        labels = []
        if self.contract.get("controller") is not None:
            specs.append(self.contract["controller"])
            labels.append("controller")
        specs += [self.contract["executor"], self.contract["discovery"]]
        labels += ["executor", "discovery"]
        if self.contract.get("architect"):
            specs.append(self.contract["architect"])
            labels.append("architect")
        for reviewer in self.contract["reviewers"]:
            specs.append(reviewer)
            labels.append(f"reviewer {reviewer['id']}")
        for spec in specs:
            if _m_runtime.offline_fake_enabled():
                os.makedirs(spec["home"], mode=0o700, exist_ok=True)
        _m_adapters_common.validate_distinct_homes([spec["home"] for spec, label in zip(specs, labels)
                                 if _m_adapters_common.role_cli(spec, label) != "pi"])
        for spec, label in zip(specs, labels):
            home = spec["home"]
            if not os.path.isdir(home) or os.path.islink(home):
                raise _m_errors.ContractError(f"isolated CLI home is missing or is a symlink: {home}")
            mode = os.stat(home, follow_symlinks=False).st_mode & 0o777
            if mode != 0o700:
                raise _m_errors.ContractError(f"isolated CLI home must have mode 0700: {home}")
            if not _m_runtime.offline_fake_enabled() and not os.listdir(home):
                raise _m_errors.ContractError(f"real CLI home must contain owner-prepared native authentication/configuration: {home}")
        for spec, label in zip(specs, labels):
            if _m_adapters_common.role_cli(spec, label) == "kimi":
                config = os.path.join(spec["home"], "config.toml")
                if os.path.isfile(config) and not os.path.islink(config):
                    with open(config, encoding="utf-8") as stream:
                        text = stream.read()
                    cleaned = _m_adapters_kimi.strip_kimi_hooks(text)
                    if cleaned != text:
                        _m_adapters_kimi.write_kimi_config_atomic(config, cleaned)
        if not _m_runtime.offline_fake_enabled():
            for spec, label in zip(specs, labels):
                if _m_adapters_common.role_cli(spec, label) == "kimi" and spec.get("service_type") is not None:
                    _m_adapters_kimi.verify_kimi_service(spec)

    def workspace_template(self, name):
        path = os.path.join(_m_runtime.SKILL_DIR, "templates", "workspace", name)
        with open(path, encoding="utf-8") as stream:
            return stream.read()

    def role_contract(self, kind, repo_rel=None):
        base = {"schema_version": _m_runtime.SCHEMA_VERSION, "task": self.contract["task"],
                "definition_of_done": copy.deepcopy(self.contract["definition_of_done"]),
                "allowed_actions": copy.deepcopy(self.contract["allowed_actions"]),
                "forbidden_actions": copy.deepcopy(self.contract["forbidden_actions"]),
                "declared_evidence_gaps": copy.deepcopy(self.contract.get("declared_evidence_gaps") or []),
                "workspace_root": self.workspace_root, "repository": self.workspace_root,
                "assumptions": copy.deepcopy(self.state.get("assumptions") or []) if self.state else [],
                "spec_gaps": copy.deepcopy(self.state.get("spec_gaps") or []) if self.state else [],
                "owner_accepted_phase0_findings": copy.deepcopy(
                    (self.state or {}).get("accepted_phase0_findings") or [])}
        if kind == "reviewer":
            base["spec_sources"] = copy.deepcopy(self.state.get("spec_sources") or []) if self.state else []
            base["review_context"] = copy.deepcopy(self.contract["review_context"])
            base["authorized_external_actions"] = []
            base["note"] = ("Work is in real repositories on owner branches under workspace_root; Git is read-only. "
                            "Changes are already in worktrees; review the provided baseline diff and actual files.")
            if self.state and self.state.get("scope"):
                base["scope"] = copy.deepcopy(self.state["scope"])
            base["contract_matrix"] = copy.deepcopy((self.state or {}).get("contract_matrix") or [])
            base["confirmed_examples"] = copy.deepcopy((self.state or {}).get("confirmed_examples") or [])
            base["deferred_row_ids"] = copy.deepcopy((self.state or {}).get("deferred_row_ids") or [])
            base["baseline_checks"] = {k: {"exit_code": v.get("exit_code"), "argv": v.get("argv"),
                                           "cwd": v.get("cwd"), "baseline_may_fail": v.get("baseline_may_fail")}
                                       for k, v in ((self.state or {}).get("baseline_checks") or {}).items()}
        elif kind == "executor":
            scope_repo = next((r for r in (self.state.get("scope") or {}).get("repos") or []
                               if r["repo"] == repo_rel), None)
            if scope_repo is None:
                raise _m_errors.DeliveryError(f"executor requested for repo outside approved scope: {repo_rel}")
            repo_abs = os.path.realpath(os.path.join(self.workspace_root, repo_rel))
            base["repository"] = repo_abs
            base["repo"] = repo_rel
            base["allowed_writes"] = copy.deepcopy(scope_repo["allowed_writes"])
            base["document_paths"] = copy.deepcopy(scope_repo.get("document_paths") or [])
            own_and_dep = {repo_rel} | set(scope_repo.get("depends_on") or [])
            matrix_rows = [r for r in ((self.state or {}).get("contract_matrix") or [])
                           if own_and_dep & set(r.get("repos") or [repo_rel])]
            base["contract_matrix"] = copy.deepcopy(matrix_rows)
            base["confirmed_examples"] = copy.deepcopy((self.state or {}).get("confirmed_examples") or [])
            base["deferred_row_ids"] = copy.deepcopy((self.state or {}).get("deferred_row_ids") or [])
            allowed_check_ids = set(scope_repo["checks"])
            base["definition_of_done"] = {
                "checks": [copy.deepcopy(c) for c in self.effective_checks()
                           if c["id"] in allowed_check_ids],
                "artifacts": [],
            }
            base["authorized_external_actions"] = [_m_adapters_common.role_action("executor", "", self.contract["executor"])]
            base["note"] = ("Edit ONLY inside this repository path and allowed_writes. Git is read-only: never run "
                            "git add/commit/checkout/branch/reset/stash. Never touch pre-existing changes outside scope.")
        else:
            raise _m_errors.DeliveryError(f"unsupported workspace role contract projection: {kind}")
        return base

    def effective_checks(self):
        base = list((self.contract.get("definition_of_done") or {}).get("checks") or [])
        out = {c["id"]: copy.deepcopy(c) for c in base if isinstance(c, dict) and c.get("id")}
        sources = [self.state.get("generated_checks") or [],
                   (self.state.get("impact_map") or {}).get("generated_checks") or [],
                   (self.state.get("scope") or {}).get("generated_checks") or []]
        for gen_list in sources:
            for gc in gen_list:
                if isinstance(gc, dict) and gc.get("id"):
                    out.setdefault(gc["id"], copy.deepcopy(gc))
        return [out[k] for k in sorted(out)]

    def check_ids_list(self):
        return {c["id"] for c in self.effective_checks()}

    def finish_initialization(self):
        contract_copy = os.path.join(self.state_dir, "contract.json")
        if not os.path.exists(contract_copy):
            _m_files.atomic_write(contract_copy, self.contract_bytes.decode("utf-8"))
        ws_cfg = self.contract["workspace_config"]
        base_dir = os.path.dirname(self.contract_path)
        adapter_specs, adapter_records = _m_sources.ingest_sources(
            self.contract.get("sources") or [], base_dir, self.state_dir,
            self.contract["authorized_external_actions"], timeout_fn=self.remaining_seconds)
        legacy_specs = _m_sources.load_spec_sources(self.contract.get("spec_paths") or [], base_dir)
        legacy_records = _m_sources.legacy_spec_records(legacy_specs)
        rule_sources = _m_sources.ingest_rule_sources(ws_cfg["rule_files"], self.workspace_root)
        inventory = _m_scope.scan_workspace_inventory(self.workspace_root, ws_cfg["repo_scan_depth"], ws_cfg)
        for required in ws_cfg["required_coverage_repos"]:
            if _m_runtime.resolve_repo_name(required, inventory) is None:
                raise _m_errors.ContractError(f"required_coverage_repos entry not found in workspace inventory: {required}")
        self.state["spec_sources"] = legacy_specs + adapter_specs
        self.state["spec_source_records"] = legacy_records + adapter_records
        self.state["spec_version"] = 1
        self.state["rule_sources"] = rule_sources
        self.state["inventory"] = inventory
        self.state["assumptions"] = []
        self.state["spec_gaps"] = []
        self.state["spec_item_coverage"] = []
        self.state["coverage_notes"] = {}
        self.state["coverage_table"] = []
        self.state["coverage_ok"] = False
        self.state["external_status_deltas"] = {}
        self.state["review_bases"] = {}
        self.state["publish_passes"] = {}
        self.state["publish_queue"] = []
        self.state["published_versions"] = {}
        self.state["discovery_turns"] = 0
        self.state["discovery_protocol_failures"] = 0
        self.state["discovery_correction"] = None
        self.state["repo_git_baselines"] = {}
        self.state["repo_secret_ledgers"] = {}
        self.state["repo_baselines_meta"] = {}
        self.state["repo_executor_sessions"] = {}
        self.state["repo_executor_started"] = {}
        self.state["repo_progress"] = {}
        self.state["executor_lane_sessions"] = {}
        self.baseline = {}
        _m_files.atomic_json(self.baseline_path, {})
        _m_files.atomic_json(os.path.join(self.state_dir, "preflight.json"),
                    {"workspace_root": self.workspace_root, "captured_at": _m_runtime.utcnow(),
                     "inventory_count": len(inventory)})
        self.state["workspace_initialized"] = True
        self.state["workspace_root"] = self.workspace_root
        if self.policy("phase0_flow") == "pipeline":
            self.state["phase0_pipeline_version"] = 2
            self.state["phase0_step"] = "analysts"
            self.state["phase0_correction_rounds"] = 0
            self.state["analyst_lanes"] = {}
            self.state["analyst_sessions"] = {}
            self.state["analyst_lane_generations"] = {}
            self.state["analyst_lane_protocol_failures"] = {}
            self.state["analyst_lane_feedback"] = {}
        self.state["phase"] = "discover"
        self.state["status"] = "ready"
        self.save()
        self.event("workspace_phase0_complete", inventory_count=len(inventory),
                   spec_sources=len(self.state["spec_sources"]), rule_files=len(rule_sources))

    def _excluded_dirs_for_repo(self, repo_rel):
        scope_entry = next((r for r in (self.state.get("scope") or {}).get("repos") or []
                            if r["repo"] == repo_rel), None)
        patterns = scope_entry["allowed_writes"] if scope_entry else ["*"]
        cache_key = (repo_rel, tuple(sorted(patterns)))
        if cache_key not in self._repo_exclusions_cache:
            repo_abs = os.path.realpath(os.path.join(self.workspace_root, repo_rel))
            self._repo_exclusions_cache[cache_key] = _m_gitrepo.git_snapshot_exclusions(
                {"repository": repo_abs, "allowed_writes": patterns})
        return self._repo_exclusions_cache[cache_key]

    def _repo_snapshot(self, repo_rel, tolerate_missing=False):
        ex = self._excluded_dirs_for_repo(repo_rel)
        repo_abs = os.path.realpath(os.path.join(self.workspace_root, repo_rel))
        snap = _m_snapshots.snapshot_tree(repo_abs, ex["skip_dirs"], ex["skip_files"], tolerate_missing=tolerate_missing)
        return {inner: record for inner, record in snap.items() if inner != "."}

    def _snapshot_scope_repo_with_retry(self, repo_rel, attempts=4):
        last_exc = None
        for attempt in range(attempts):
            try:
                return self._repo_snapshot(repo_rel)
            except OSError as exc:
                last_exc = exc
                if attempt + 1 < attempts:
                    time.sleep(0.05)
        resume_phase = self.state.get("phase")
        self.state.update({"status": "awaiting_owner", "phase": "awaiting_owner",
                           "pending_owner_action": {
                               "kind": "scope_snapshot_unreadable", "repo": repo_rel,
                               "resume_phase": resume_phase,
                               "detail": (f"Scope repository {repo_rel} snapshot failed after {attempts} attempts: "
                                          f"{last_exc}. Resume with run after checking the workspace filesystem."),
                               "command": f"run --state-dir {getattr(self, 'state_dir', '')}"}})
        self.save()
        raise _m_errors.ScopeOwnerStop(f"scope repository snapshot unreadable for {repo_rel}: {last_exc}")

    def snapshot_for(self, root=None):
        scope = (self.state or {}).get("scope") or {}
        combined = {}
        for entry in scope.get("repos") or []:
            repo_rel = entry["repo"]
            for inner, record in self._snapshot_scope_repo_with_retry(repo_rel).items():
                combined[f"{repo_rel}/{inner}"] = record
        return combined

    def _effective_workspace_document_rules(self):
        rules = copy.deepcopy((self.contract.get("deterministic_review") or {}).get("documents") or [])
        if self.contract.get("deliverable_kind") != "mixed":
            return rules
        covered = set()
        for rule in rules:
            if isinstance(rule, dict):
                for p in ([rule.get("path")] if rule.get("path") else []) + list(rule.get("paths") or []):
                    if isinstance(p, str) and p:
                        covered.add(p)
        for row in ((self.state or {}).get("scope") or {}).get("repos") or []:
            repo = row.get("repo") or ""
            for doc_p in row.get("document_paths") or []:
                full = doc_p if (repo and doc_p.startswith(repo + "/")) else (f"{repo}/{doc_p}" if repo else doc_p)
                if full not in covered and doc_p not in covered:
                    rules.append({"path": full})
                    covered.add(full)
        return rules

    def protected_state_hashes(self):
        paths = ["contract.json", "baseline.json", "impact-map.json"]
        if self.state and self.state.get("current_evidence"):
            paths.append(self.state["current_evidence"])
        return {p: _m_files.optional_sha256_file(os.path.join(self.state_dir, p)) for p in paths
                if os.path.isfile(os.path.join(self.state_dir, p))}

    def guard_git(self):
        expected = (self.state or {}).get("repo_git_baselines") or {}
        for repo_rel, expected_git in expected.items():
            repo_abs = os.path.realpath(os.path.join(self.workspace_root, repo_rel))
            current = _m_gitrepo.git_state(repo_abs)
            if current != expected_git:
                if self.check_scope_drift_or_stop():
                    raise _m_errors.ScopeOwnerStop(f"Branch or HEAD drift in repository {repo_rel}; stopping with exit 5")
                raise _m_errors.DeliveryError(f"Git state changed in repository {repo_rel}: expected {expected_git}, got {current}")

    def guard_secret_file(self, label, actor):
        return None

    def guard_secret_files(self, actor):
        ledgers = (self.state or {}).get("repo_secret_ledgers") or {}
        for repo_rel, ledger_rel in ledgers.items():
            ledger_path = os.path.join(self.state_dir, ledger_rel)
            expected_hash = (self.state.get("secret_ledger_sha256") or {}).get(repo_rel)
            if _m_files.optional_sha256_file(ledger_path) != expected_hash:
                raise _m_errors.DeliveryError(f"{actor} changed secret metadata ledger for {repo_rel}")
            ex = self._excluded_dirs_for_repo(repo_rel)
            repo_abs = os.path.realpath(os.path.join(self.workspace_root, repo_rel))
            if _m_snapshots.secret_metadata(repo_abs, skip_dirs=ex["skip_dirs"]) != _m_files.load_json(ledger_path):
                raise _m_errors.DeliveryError(f"{actor} changed secret-file metadata in {repo_rel}; result is not accepted")

    def _discovery_guard_files(self):
        combined = {}
        for entry in (self.state or {}).get("inventory") or []:
            rel = entry["path"]
            for inner, record in self._repo_snapshot(rel, tolerate_missing=True).items():
                combined[f"{rel}/{inner}"] = record
        repo_rels = {e["path"] for e in (self.state or {}).get("inventory") or []}
        try:
            with os.scandir(self.workspace_root) as it:
                items = list(it)
        except OSError:
            return combined
        for item in items:
            try:
                if item.name == ".git" or _m_secret_guard.secret_file_path(item.name):
                    continue
                if item.is_file(follow_symlinks=False):
                    combined[item.name] = {"type": "file", "mode": item.stat(follow_symlinks=False).st_mode & 0o7777,
                                           "sha256": _m_files.sha256_file(item.path)}
                elif item.is_dir(follow_symlinks=False):
                    tree = _m_snapshots.snapshot_tree(item.path, tolerate_missing=True)
                    for inner, record in tree.items():
                        if inner == ".":
                            continue
                        key = f"{item.name}/{inner}"
                        if not any(key == r or key.startswith(r + "/") for r in repo_rels):
                            combined[key] = record
            except OSError:
                continue
        return combined

    def _workspace_guard_snapshot(self, strict_all=True):
        inventory = (self.state or {}).get("inventory") or []
        status = {e["path"]: _m_gitrepo.repo_status_porcelain(os.path.realpath(os.path.join(self.workspace_root, e["path"])))
                  for e in inventory}
        in_discover = (self.state or {}).get("phase") == "discover"
        return {"files": self._discovery_guard_files() if in_discover else self.snapshot_for(),
                "status": status, "strict_all": strict_all, "guard_all": in_discover,
                "protected_state": self.protected_state_hashes()}

    def _workspace_root_non_repo_files(self):
        combined = {}
        repo_rels = {e["path"] for e in (self.state or {}).get("inventory") or []}
        root_repo_names = {r.split("/", 1)[0] for r in repo_rels}
        try:
            items = list(os.scandir(self.workspace_root))
        except OSError:
            return combined
        for item in items:
            try:
                if item.name == ".git" or _m_secret_guard.secret_file_path(item.name):
                    continue
                if item.is_file(follow_symlinks=False):
                    combined[item.name] = {"type": "file", "mode": item.stat(follow_symlinks=False).st_mode & 0o7777,
                                           "sha256": _m_files.sha256_file(item.path)}
                elif item.is_dir(follow_symlinks=False):
                    if item.name in root_repo_names:
                        continue
                    tree = _m_snapshots.snapshot_tree(item.path, tolerate_missing=True)
                    for inner, record in tree.items():
                        if inner != ".":
                            combined[f"{item.name}/{inner}"] = record
            except OSError:
                continue
        return combined

    def guard_unchanged(self, before, actor):
        self.guard_git()
        self.guard_secret_files(actor)
        new_guard = bool(self.policy("external_guard_v2"))
        if isinstance(before, dict) and {"files", "status"} <= set(before):
            wrapper = before
        else:
            saved_path = os.path.join(self.state_dir, "read-only-before.json")
            if os.path.isfile(saved_path):
                wrapper = _m_files.load_json(saved_path)
                if "guard_all" not in wrapper:
                    wrapper["files"] = before
            else:
                wrapper = {"files": before, "status": {}, "strict_all": False, "guard_all": False,
                           "protected_state": self.protected_state_hashes()}
        actor_is_discovery = str(actor).startswith("discovery") or str(actor).startswith("analyst")
        current_files = self._discovery_guard_files() if wrapper.get("guard_all") else self.snapshot_for()
        changed = _m_snapshots.changed_paths(wrapper["files"], current_files)
        root_before = wrapper.get("root_files")
        root_changed = []
        if new_guard and root_before is not None:
            root_changed = _m_snapshots.changed_paths(root_before, self._workspace_root_non_repo_files())

        scope_set = {r["repo"] for r in ((self.state or {}).get("scope") or {}).get("repos") or []}
        inventory = (self.state or {}).get("inventory") or []
        deltas = []
        ext_store = self.state.setdefault("external_status_deltas", {})
        for entry in inventory:
            rel = entry["path"]
            current_status = _m_gitrepo.repo_status_porcelain(os.path.realpath(os.path.join(self.workspace_root, rel)))
            prior_status = (wrapper.get("status") or {}).get(rel)
            if prior_status is not None and current_status != prior_status:
                if (wrapper.get("strict_all") or rel in scope_set) and not new_guard:
                    deltas.append(rel)
                else:
                    ext_store[rel] = {"observed_by": actor, "observed_at": _m_runtime.utcnow(),
                                      "before": prior_status, "after": current_status}

        turn = self.state.get("read_only_turn") or {}
        expected_protected = turn.get("protected_state", wrapper.get("protected_state"))
        if expected_protected and self.protected_state_hashes() != expected_protected:
            raise _m_errors.DeliveryError(f"{actor} changed protected state files during read-only turn")

        if not new_guard:
            if changed:
                raise _m_errors.DeliveryError(f"{actor} modified repository or workspace files during read-only turn: "
                                    + ", ".join(changed[:20]))
            if deltas:
                raise _m_errors.DeliveryError(f"{actor} modified repository status during read-only turn: "
                                    + ", ".join(deltas[:20]))
            return current_files

        root_current = self._workspace_root_non_repo_files() if (new_guard and root_before is not None) else {}
        for p in root_changed:
            ext_store[p] = {"observed_by": actor, "observed_at": _m_runtime.utcnow(),
                            "before": root_before.get(p), "after": root_current.get(p)}

        if actor_is_discovery:
            for p in changed:
                ext_store[p] = {"observed_by": actor, "observed_at": _m_runtime.utcnow(),
                                "before": wrapper["files"].get(p), "after": current_files.get(p)}
            if changed or root_changed or deltas:
                self.state["last_discovery_external_changes"] = sorted(set(changed) | set(root_changed))
            return current_files

        scope_changed = [p for p in changed if p in scope_set
                         or any(p.startswith(r + "/") for r in scope_set)]
        if scope_changed:
            self.state.update({"status": "awaiting_owner", "phase": "awaiting_owner", "read_only_turn": None,
                               "pending_owner_action": {
                                   "kind": "scope_tree_changed_in_review",
                                   "files": list(scope_changed)[:200], "actor": actor,
                                   "detail": f"{actor} or an external writer changed scope files during a "
                                             "read-only turn; verdict discarded and not accepted. Resume with "
                                             "run to rerun checks and review on the current tree."}})
            self.end_read_only()
            raise _m_errors.ScopeOwnerStop(f"{actor} scope files changed during read-only turn (verdict discarded): "
                                 + ", ".join(scope_changed[:20]))
        return current_files

    def begin_read_only(self, actor, before):
        new_guard = bool(self.policy("external_guard_v2"))
        is_discovery = str(actor).startswith("discovery") or str(actor).startswith("analyst")
        if not (isinstance(before, dict) and {"files", "status"} <= set(before)):
            status = {e["path"]: _m_gitrepo.repo_status_porcelain(os.path.realpath(os.path.join(self.workspace_root, e["path"])))
                      for e in (self.state.get("inventory") or [])}
            if new_guard:
                strict_all = False
                guard_all = is_discovery
                files_snap = self._discovery_guard_files() if is_discovery else before
            else:
                strict_all = str(actor).startswith("reviewer")
                guard_all = strict_all
                files_snap = self._discovery_guard_files() if strict_all else before
            before = {"files": files_snap, "status": status, "strict_all": strict_all,
                      "guard_all": guard_all, "protected_state": self.protected_state_hashes()}
            if new_guard:
                before["root_files"] = self._workspace_root_non_repo_files()
        elif new_guard and "root_files" not in before:
            before = dict(before)
            before["root_files"] = self._workspace_root_non_repo_files()
        self.state["read_only_turn"] = {"actor": actor, "protected_state": before.get("protected_state"),
                                        "strict_all": before.get("strict_all", True)}
        _m_files.atomic_json(os.path.join(self.state_dir, "read-only-before.json"), before)
        self.save()

    def end_read_only(self):
        self.state["read_only_turn"] = None
        self.save()

    def verify_interrupted_read_only(self, end_turn=True):
        if self.state.get("read_only_turn") is None:
            return
        path = os.path.join(self.state_dir, "read-only-before.json")
        if not os.path.isfile(path):
            raise _m_errors.DeliveryError("interrupted read-only turn has no saved before snapshot")
        before = _m_files.load_json(path)
        actor = self.state["read_only_turn"]["actor"]
        self.guard_unchanged(before, actor)
        if end_turn:
            self.end_read_only()
