"""WorkspaceDelivery mixin for scope guards and drift detection."""

import os
import shutil
import time
import uuid

from sd_engine import errors as _m_errors
from sd_engine import gitrepo as _m_gitrepo
from sd_engine import process as _m_process
from sd_engine import runtime as _m_runtime
from sd_engine import scope as _m_scope
from sd_engine import snapshots as _m_snapshots
from sd_engine import verdicts as _m_verdicts
from sd_engine import publication_boundary as sd_publication_boundary



class WorkspaceScopeGuardMixin:
    def enforce_scope_and_quarantine(self, actor, turn_guard=None):
        ordinary_reports = []
        quarantine_root = os.path.join(self.state_dir, "quarantine", time.strftime("%Y%m%dT%H%M%S"),
                                       uuid.uuid4().hex[:6])
        for entry in (self.state.get("scope") or {}).get("repos") or []:
            repo_rel = entry["repo"]
            repo_abs = os.path.realpath(os.path.join(self.workspace_root, repo_rel))
            ex = self._excluded_dirs_for_repo(repo_rel)
            baseline_snap = self._baseline_snapshot_for(repo_rel)
            current_snap = _m_snapshots.snapshot_tree(repo_abs, ex["skip_dirs"], ex["skip_files"])
            current_snap.pop(".", None)
            q_sub = f"{self._repo_slug(repo_rel)}-{uuid.uuid4().hex[:4]}"
            qbase = os.path.join(quarantine_root, q_sub)
            if turn_guard is not None and repo_rel not in set(turn_guard["turn_repos"]):
                pre_snap = turn_guard["pre_snaps"].get(repo_rel, {})
                nonturn_ordinary, nonturn_hard = _m_scope.find_scope_violations(pre_snap, current_snap, [])
                if nonturn_hard:
                    self.guard_git()
                    self.guard_secret_files(actor)
                    raise _m_errors.DeliveryError(f"{actor} touched protected Git/secret/symlink paths in non-target {repo_rel}: "
                                        f"{nonturn_hard[:10]}")
                if nonturn_ordinary:
                    restore_inner = [p for p, rec in pre_snap.items()
                                     if rec.get("type") == "file" and current_snap.get(p) != rec]
                    new_roots = []
                    for p in sorted((x for x in nonturn_ordinary if x not in pre_snap),
                                    key=lambda x: (x.count("/"), x)):
                        if not any(p == r or p.startswith(r + "/") for r in new_roots):
                            new_roots.append(p)
                    moved = []
                    for p in new_roots:
                        target = os.path.join(repo_abs, p)
                        if os.path.lexists(target):
                            qdest = os.path.join(qbase, "new-files", p)
                            os.makedirs(os.path.dirname(qdest), mode=0o700, exist_ok=True)
                            shutil.move(target, qdest)
                            moved.append(p)
                    self._restore_repo_baseline_paths(repo_rel, restore_inner, quarantine_root,
                                                      byte_map=turn_guard["backups"].get(repo_rel, {}),
                                                      snap_override=pre_snap, repo_label=f"{repo_rel}-{q_sub}")
                    self._prune_new_empty_dirs(repo_abs, pre_snap, qbase, "empty-dirs")
                    roots = []
                    for p in sorted(nonturn_ordinary, key=lambda x: (x.count("/"), x)):
                        if not any(p.startswith(r + "/") for r in roots):
                            roots.append(p)
                    for p in roots:
                        ordinary_reports.append({"repo": repo_rel, "path": f"{repo_rel}/{p}",
                                                 "cross_repo_write": True})
                continue

            ordinary, hard = _m_scope.find_scope_violations(baseline_snap, current_snap, entry["allowed_writes"])
            if hard:
                self.guard_git()
                self.guard_secret_files(actor)
                raise _m_errors.DeliveryError(f"{actor} violated protected Git/secret/symlink paths in {repo_rel}: {hard[:10]}")
            if not ordinary:
                continue
            to_restore = sorted(p for p, rec in baseline_snap.items()
                                if rec.get("type") == "file" and not _m_snapshots.allowed(p, entry["allowed_writes"])
                                and current_snap.get(p) != rec)
            new_roots = []
            for p in sorted((x for x in ordinary if x not in baseline_snap), key=lambda x: (x.count("/"), x)):
                if not any(p == r or p.startswith(r + "/") for r in new_roots):
                    new_roots.append(p)
            extra_quar = [p for p in ordinary
                          if p in baseline_snap and baseline_snap[p].get("type") == "dir"
                          and os.path.lexists(os.path.join(repo_abs, p))
                          and not os.path.isdir(os.path.join(repo_abs, p))]
            moved = []
            for p in sorted(set(new_roots + extra_quar), key=lambda p: (p.count("/"), p)):
                target = os.path.join(repo_abs, p)
                if os.path.lexists(target):
                    if any(p == m or p.startswith(m + "/") for m in moved):
                        continue
                    qdest = os.path.join(qbase, "new-files", p)
                    os.makedirs(os.path.dirname(qdest), mode=0o700, exist_ok=True)
                    shutil.move(target, qdest)
                    moved.append(p)
            self._restore_repo_baseline_paths(repo_rel, to_restore, quarantine_root, repo_label=f"{repo_rel}-{q_sub}")
            for d_name, d_rec in sorted(baseline_snap.items()):
                if d_rec.get("type") == "dir" and d_name != ".":
                    dp_abs = os.path.join(repo_abs, d_name)
                    if os.path.isdir(dp_abs) and not os.path.islink(dp_abs):
                        os.chmod(dp_abs, (d_rec.get("mode") or 0o755) & 0o7777)
            self._prune_new_empty_dirs(repo_abs, baseline_snap, qbase, "empty-dirs")
            after_snap = _m_snapshots.snapshot_tree(repo_abs, ex["skip_dirs"], ex["skip_files"])
            after_snap.pop(".", None)
            remaining, hard_after = _m_scope.find_scope_violations(baseline_snap, after_snap, entry["allowed_writes"])
            if remaining or hard_after:
                raise _m_errors.DeliveryError(f"{actor} left unrestorable out-of-scope changes in {repo_rel}: "
                                    f"{(remaining + hard_after)[:10]}")
            roots = []
            for p in sorted(ordinary, key=lambda x: (x.count("/"), x)):
                if not any(p.startswith(r + "/") for r in roots):
                    roots.append(p)
            for p in roots:
                ordinary_reports.append({"repo": repo_rel, "path": f"{repo_rel}/{p}"})
        if ordinary_reports:
            self.state.setdefault("scope_violations_history", []).append(
                {"actor": actor, "at": _m_runtime.utcnow(), "paths": [r["path"] for r in ordinary_reports]})
        return ordinary_reports

    def check_scope_drift_or_stop(self):
        branch_issues = []
        head_issues = []
        for entry in (self.state.get("scope") or {}).get("repos") or []:
            repo_rel = entry["repo"]
            repo_abs = os.path.realpath(os.path.join(self.workspace_root, repo_rel))
            branch = _m_gitrepo.repo_branch_name(repo_abs)
            expected_branch = entry.get("expected_branch")
            branch_bad = branch in ("", "HEAD") or bool(expected_branch and branch != expected_branch)
            if branch_bad:
                template = self.contract["workspace_config"]["branch_required_template"]
                shown_branch = expected_branch or branch or "non-detached"
                branch_issues.append({"service": repo_rel, "repo": repo_rel,
                                      "expected_branch": shown_branch, "current_branch": branch or None,
                                      "base_branch": entry["base_branch"],
                                      "owner_line": _m_verdicts.render(template, {"service": repo_rel,
                                                                    "expected_branch": shown_branch,
                                                                    "base_branch": entry["base_branch"]})})
                continue
            meta = (self.state.get("repo_baselines_meta") or {}).get(repo_rel)
            if meta and not self.state.get("rebaseline_requested"):
                head = _m_gitrepo.repo_head_commit(repo_abs)
                if head != meta["head_sha"]:
                    head_issues.append({"repo": repo_rel, "expected_head": meta["head_sha"], "actual_head": head})
        if branch_issues:
            self.state.update({"status": "awaiting_owner", "read_only_turn": None,
                               "pending_owner_action": {"kind": "branch_required", "repos": branch_issues,
                                                        "owner_line": branch_issues[0]["owner_line"]}})
            self.save()
            return True
        if head_issues:
            self.state.update({"status": "awaiting_owner", "read_only_turn": None,
                               "pending_owner_action": {"kind": "head_drift", "repos": head_issues}})
            self.save()
            return True
        return False

    def phase_preflight_scope(self):
        repos = (self.state.get("scope") or {}).get("repos") or []
        if not repos:
            raise _m_errors.ContractError("approved scope has no repositories")
        rebaseline_req = bool(self.state.get("rebaseline_requested"))
        refresh_entries = []
        missing_meta = []
        for entry in repos:
            repo_rel = entry["repo"]
            repo_abs = os.path.realpath(os.path.join(self.workspace_root, repo_rel))
            try:
                sd_publication_boundary.check_public_remote_allowed(
                    repo_abs, entry.get("allow_public_repo", False))
            except ValueError as exc:
                raise _m_errors.ContractError(str(exc)) from exc
            meta = (self.state.get("repo_baselines_meta") or {}).get(repo_rel)
            if meta is None:
                missing_meta.append(entry)
                refresh_entries.append(entry)
            elif rebaseline_req:
                cur_head = _m_gitrepo.repo_head_commit(repo_abs)
                cur_branch = _m_gitrepo.repo_branch_name(repo_abs)
                old_branch = meta.get("branch")
                if cur_head != meta.get("head_sha") or cur_branch != old_branch:
                    refresh_entries.append(entry)
        branch_mismatches = []
        for entry in repos:
            repo_rel = entry["repo"]
            repo_abs = os.path.realpath(os.path.join(self.workspace_root, repo_rel))
            git_marker = os.path.join(repo_abs, ".git")
            if os.path.islink(git_marker) or not (os.path.isdir(git_marker) or os.path.isfile(git_marker)):
                raise _m_errors.DeliveryError(f"scope repo lacks a local .git directory or gitfile: {repo_rel}")
            top = _m_process.local_process(["git", "-C", repo_abs, "rev-parse", "--show-toplevel"], check=False)
            if top.returncode != 0 or os.path.realpath(top.stdout.decode("utf-8", "replace").strip()) != repo_abs:
                raise _m_errors.DeliveryError(f"scope repo is not its own git worktree root: {repo_rel}")
            branch = _m_gitrepo.repo_branch_name(repo_abs)
            expected_branch = entry.get("expected_branch")
            if branch in ("", "HEAD") or (expected_branch and branch != expected_branch):
                template = self.contract["workspace_config"]["branch_required_template"]
                shown_branch = expected_branch or branch or "non-detached"
                branch_mismatches.append({"service": repo_rel, "repo": repo_rel,
                                          "expected_branch": shown_branch, "current_branch": branch or None,
                                          "base_branch": entry["base_branch"],
                                          "owner_line": _m_verdicts.render(template, {"service": repo_rel,
                                                                        "expected_branch": shown_branch,
                                                                        "base_branch": entry["base_branch"]})})
        if branch_mismatches:
            self.state.update({"status": "awaiting_owner",
                               "pending_owner_action": {"kind": "branch_required", "repos": branch_mismatches,
                                                        "owner_line": branch_mismatches[0]["owner_line"]}})
            self.save()
            return 5
        if self.check_scope_drift_or_stop():
            return 5
        for entry in refresh_entries:
            self._baseline_repo(entry)
        if self.state.get("rebaseline_requested"):
            self.state["rebaseline_requested"] = False
        for entry in repos:
            self._freeze_review_base(entry)
        self._review_snap_cache = {}
        self.guard_git()
        self.guard_secret_files("preflight_scope")
        scope_set = {r["repo"] for r in repos}
        self.state["non_scope_status_baseline"] = {
            e["path"]: _m_gitrepo.repo_status_porcelain(os.path.realpath(os.path.join(self.workspace_root, e["path"])))
            for e in self.state.get("inventory") or [] if e["path"] not in scope_set}
        has_red_blocker = any(b.get("kind") == "baseline_checks_red"
                              for b in self.state.get("open_blockers") or [])
        need_baseline = (not self.state.get("baseline_checks_done")) or has_red_blocker \
            or self.policy("preapproval_baseline")
        if self.state.get("phase0_pipeline_version") == 2 \
                and (self.state.get("chief_acceptance") or self.state.get("owner_phase0_override")) \
                and need_baseline and (not self.state.get("checkpoints") or has_red_blocker):
            code = self.run_baseline_checks(force_rerun_red=has_red_blocker)
            if code is not None:
                return code
        self.state.update({"phase": "plan", "status": "ready"})
        self.save()
        self.event("workspace_scope_preflight_done", scope_version=self.state.get("scope_version"))
        return None
