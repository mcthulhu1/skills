"""WorkspaceDelivery mixin for baseline checks and repository snapshots."""

import copy
import hashlib
import os
import re
import shutil
import time
import uuid

from sd_engine import errors as _m_errors
from sd_engine import files as _m_files
from sd_engine import gitrepo as _m_gitrepo
from sd_engine import process as _m_process
from sd_engine import runtime as _m_runtime
from sd_engine import secret_guard as _m_secret_guard
from sd_engine import snapshots as _m_snapshots



class WorkspaceBaselineMixin:
    def _repo_slug(self, repo_rel):
        safe = re.sub(r"[^A-Za-z0-9._-]+", "_", repo_rel)[:60]
        return f"{safe}-{hashlib.sha256(repo_rel.encode('utf-8')).hexdigest()[:10]}"

    def _baseline_snapshot_for(self, repo_rel):
        meta = (self.state.get("repo_baselines_meta") or {}).get(repo_rel)
        if not meta:
            return {}
        return _m_files.load_json(os.path.join(self.state_dir, meta["snapshot_rel"]))

    def _read_commit_file_bytes(self, repo_abs, sha, inner_rel):
        rev = f"{sha}:{inner_rel}" if sha else f"HEAD:{inner_rel}"
        completed = _m_process.local_process(["git", "-C", repo_abs, "show", rev], check=False)
        if completed.returncode != 0:
            return None
        return completed.stdout

    def _read_head_file_bytes(self, repo_abs, inner_rel):
        return self._read_commit_file_bytes(repo_abs, "HEAD", inner_rel)

    def _baseline_bytes_for(self, repo_rel, inner_rel):
        meta = (self.state.get("repo_baselines_meta") or {}).get(repo_rel) or {}
        blob_rel = f"baseline-blobs/{self._repo_slug(repo_rel)}/{inner_rel}"
        blob_abs = os.path.join(self.state_dir, blob_rel)
        if inner_rel in (meta.get("backed_up_paths") or []) and os.path.isfile(blob_abs):
            with open(blob_abs, "rb") as stream:
                return stream.read()
        if inner_rel in (meta.get("pre_dirty_paths") or []):
            raise _m_errors.DeliveryError(f"baseline backup missing for pre-dirty file {repo_rel}:{inner_rel}; refusing HEAD overwrite")
        repo_abs = os.path.realpath(os.path.join(self.workspace_root, repo_rel))
        return self._read_commit_file_bytes(repo_abs, meta.get("head_sha") or "HEAD", inner_rel)

    def _review_base_meta(self, repo_rel):
        return (self.state.get("review_bases") or {}).get(repo_rel) or {}

    def _review_base_snapshot(self, repo_rel):
        meta = self._review_base_meta(repo_rel)
        rel = meta.get("snapshot_rel")
        if not rel:
            return {}
        cache = getattr(self, "_review_snap_cache", None)
        if cache is None:
            cache = self._review_snap_cache = {}
        key = (repo_rel, rel, meta.get("tree_sha256"))
        if key not in cache:
            path = os.path.join(self.state_dir, rel)
            cache[key] = _m_files.load_json(path) if os.path.isfile(path) else {}
        return cache[key]

    def _review_base_bytes_for(self, repo_rel, inner_rel):
        meta = self._review_base_meta(repo_rel)
        slug = self._repo_slug(repo_rel)
        blob_abs = os.path.join(self.state_dir, "review-base-blobs", slug, inner_rel)
        if inner_rel in (meta.get("backed_up_paths") or []) and os.path.isfile(blob_abs):
            with open(blob_abs, "rb") as stream:
                return stream.read()
        if inner_rel in (meta.get("pre_dirty_paths") or []) and inner_rel in (meta.get("backed_up_paths") or []):
            raise _m_errors.DeliveryError(f"review_base blob missing for pre-dirty file {repo_rel}:{inner_rel}")
        repo_abs = os.path.realpath(os.path.join(self.workspace_root, repo_rel))
        return self._read_commit_file_bytes(repo_abs, meta.get("head_sha"), inner_rel)

    def _review_base_combined_snapshot(self):
        combined = {}
        for entry in (self.state.get("scope") or {}).get("repos") or []:
            repo_rel = entry["repo"]
            for inner, record in self._review_base_snapshot(repo_rel).items():
                combined[f"{repo_rel}/{inner}"] = record
        return combined

    def _changed_inner_for_review_base(self, repo_rel):
        base_snap = self._review_base_snapshot(repo_rel)
        current_snap = self._snapshot_scope_repo_with_retry(repo_rel)
        return sorted(
            inner for inner in set(base_snap) | set(current_snap)
            if base_snap.get(inner) != current_snap.get(inner)
            and (current_snap.get(inner) or base_snap.get(inner) or {}).get("type") != "dir"
            and not _m_secret_guard.secret_file_path(inner) and not _m_snapshots.contains_git_segment(inner))

    def _ensure_review_bases_from_saved_baseline(self):
        scope_repos = ((self.state or {}).get("scope") or {}).get("repos") or []
        review_bases = self.state.setdefault("review_bases", {})
        meta_all = self.state.get("repo_baselines_meta") or {}
        restored_any = False
        for entry in scope_repos:
            repo_rel = entry["repo"]
            existing = review_bases.get(repo_rel)
            if isinstance(existing, dict) and existing.get("snapshot_rel") and existing.get("head_sha") \
                    and os.path.isfile(os.path.join(self.state_dir, existing["snapshot_rel"])):
                continue
            meta = meta_all.get(repo_rel)
            if not meta:
                continue
            head_sha = meta.get("head_sha")
            pre_dirty = list(meta.get("pre_dirty_paths") or [])
            backed_up = list(meta.get("backed_up_paths") or [])
            snap = None
            snap_rel = meta.get("snapshot_rel")
            if snap_rel:
                snap_abs = os.path.join(self.state_dir, snap_rel)
                if os.path.isfile(snap_abs):
                    try:
                        snap = _m_files.load_json(snap_abs)
                    except (OSError, ValueError):
                        snap = None
            if snap is None and self.baseline:
                prefix = f"{repo_rel}/"
                extracted = {k[len(prefix):]: copy.deepcopy(v) for k, v in self.baseline.items()
                             if isinstance(k, str) and k.startswith(prefix)}
                if extracted:
                    snap = extracted
            slug = self._repo_slug(repo_rel)
            missing_reason = None
            if not head_sha:
                missing_reason = f"saved baseline for {repo_rel} has no HEAD SHA (repo_baselines_meta incomplete)"
            elif snap is None:
                missing_reason = f"saved baseline snapshot for {repo_rel} is missing ({snap_rel or 'no snapshot_rel'})"
            else:
                for inner in backed_up:
                    bpath = os.path.join(self.state_dir, "baseline-blobs", slug, inner)
                    if not os.path.isfile(bpath):
                        missing_reason = f"saved baseline blob missing for {repo_rel}:{inner}"
                        break
            if missing_reason:
                resume_phase = self.state.get("phase")
                self.state.update({"status": "awaiting_owner", "phase": "awaiting_owner",
                                   "pending_owner_action": {
                                       "kind": "review_base_evidence_missing", "repo": repo_rel,
                                       "resume_phase": resume_phase, "detail": (
                                           missing_reason + ". Review base is never rebuilt from the current "
                                           "worktree; restore the 0.10.2 baseline files and resume with run."),
                                       "command": f"run --state-dir {self.state_dir}"}})
                self.save()
                return False
            os.makedirs(os.path.join(self.state_dir, "review-base-blobs", slug), mode=0o700, exist_ok=True)
            for inner in backed_up:
                src = os.path.join(self.state_dir, "baseline-blobs", slug, inner)
                dst = os.path.join(self.state_dir, "review-base-blobs", slug, inner)
                os.makedirs(os.path.dirname(dst), mode=0o700, exist_ok=True)
                _m_files.secure_copy_stream(src, dst)
                os.chmod(dst, 0o600)
            os.makedirs(os.path.join(self.state_dir, "review-bases"), mode=0o700, exist_ok=True)
            new_snap_rel = os.path.join("review-bases", slug + ".json")
            _m_files.atomic_write(os.path.join(self.state_dir, new_snap_rel), _m_runtime.json_text(snap))
            review_bases[repo_rel] = {
                "snapshot_rel": new_snap_rel, "head_sha": head_sha,
                "branch": meta.get("branch"),
                "pre_dirty_paths": pre_dirty, "backed_up_paths": backed_up,
                "tree_sha256": meta.get("tree_sha256") or hashlib.sha256(_m_runtime.json_text(snap).encode("utf-8")).hexdigest(),
                "restored_from_saved_baseline": True,
            }
            restored_any = True
            self.event("review_base_restored_from_baseline", repo=repo_rel, head_sha=head_sha)
        if restored_any:
            self._review_snap_cache = {}
            self.save()
        return True

    def _freeze_review_base(self, entry):
        repo_rel = entry["repo"]
        review_bases = self.state.setdefault("review_bases", {})
        if repo_rel in review_bases:
            return
        repo_abs = os.path.realpath(os.path.join(self.workspace_root, repo_rel))
        ex = self._excluded_dirs_for_repo(repo_rel)
        snap = _m_snapshots.snapshot_tree(repo_abs, ex["skip_dirs"], ex["skip_files"])
        snap.pop(".", None)
        tracked = set(x for x in _m_gitrepo.git_output(repo_abs, ["ls-files", "-z"]).split("\0") if x)
        dirty = set(_m_gitrepo.porcelain_paths(_m_gitrepo.repo_status_porcelain(repo_abs)))
        slug = self._repo_slug(repo_rel)
        backed_up = []
        for inner, rec in sorted(snap.items()):
            if rec.get("type") != "file" or _m_secret_guard.secret_file_path(inner) or rec.get("mode", 0) is None:
                continue
            if inner in tracked and inner not in dirty:
                continue
            full = os.path.join(repo_abs, inner)
            if os.path.islink(full) or not os.path.isfile(full):
                continue
            blob_abs = os.path.join(self.state_dir, "review-base-blobs", slug, inner)
            os.makedirs(os.path.dirname(blob_abs), mode=0o700, exist_ok=True)
            _m_files.secure_copy_stream(full, blob_abs)
            os.chmod(blob_abs, 0o600)
            backed_up.append(inner)
        os.makedirs(os.path.join(self.state_dir, "review-bases"), mode=0o700, exist_ok=True)
        snap_rel = os.path.join("review-bases", slug + ".json")
        _m_files.atomic_write(os.path.join(self.state_dir, snap_rel), _m_runtime.json_text(snap))
        review_bases[repo_rel] = {
            "snapshot_rel": snap_rel, "head_sha": _m_gitrepo.repo_head_commit(repo_abs),
            "branch": _m_gitrepo.repo_branch_name(repo_abs),
            "pre_dirty_paths": sorted(dirty), "backed_up_paths": sorted(backed_up),
            "tree_sha256": hashlib.sha256(_m_runtime.json_text(snap).encode("utf-8")).hexdigest(),
        }
        self.event("review_base_frozen", repo=repo_rel, head_sha=review_bases[repo_rel]["head_sha"])

    def _baseline_repo(self, entry):
        repo_rel = entry["repo"]
        repo_abs = os.path.realpath(os.path.join(self.workspace_root, repo_rel))
        ex = self._excluded_dirs_for_repo(repo_rel)
        snap = _m_snapshots.snapshot_tree(repo_abs, ex["skip_dirs"], ex["skip_files"])
        snap.pop(".", None)
        tracked = set(x for x in _m_gitrepo.git_output(repo_abs, ["ls-files", "-z"]).split("\0") if x)
        dirty = set(_m_gitrepo.porcelain_paths(_m_gitrepo.repo_status_porcelain(repo_abs)))
        slug = self._repo_slug(repo_rel)
        backed_up = []
        for inner, rec in sorted(snap.items()):
            if rec.get("type") != "file" or _m_secret_guard.secret_file_path(inner) or rec.get("mode", 0) is None:
                continue
            if inner in tracked and inner not in dirty:
                continue
            full = os.path.join(repo_abs, inner)
            if os.path.islink(full) or not os.path.isfile(full):
                continue
            blob_abs = os.path.join(self.state_dir, "baseline-blobs", slug, inner)
            os.makedirs(os.path.dirname(blob_abs), mode=0o700, exist_ok=True)
            _m_files.secure_copy_stream(full, blob_abs)
            os.chmod(blob_abs, 0o600)
            backed_up.append(inner)
        os.makedirs(os.path.join(self.state_dir, "baselines"), mode=0o700, exist_ok=True)
        snap_rel = os.path.join("baselines", slug + ".json")
        _m_files.atomic_json(os.path.join(self.state_dir, snap_rel), snap)
        ledger_rel = os.path.join("secrets", slug + ".json")
        ledger_abs = os.path.join(self.state_dir, ledger_rel)
        os.makedirs(os.path.dirname(ledger_abs), mode=0o700, exist_ok=True)
        _m_files.atomic_json(ledger_abs, _m_snapshots.secret_metadata(repo_abs, skip_dirs=ex["skip_dirs"]))
        self.state.setdefault("repo_secret_ledgers", {})[repo_rel] = _m_files.relative_path(ledger_abs, self.state_dir)
        self.state.setdefault("secret_ledger_sha256", {})[repo_rel] = _m_files.sha256_file(ledger_abs)
        self.state.setdefault("repo_git_baselines", {})[repo_rel] = _m_gitrepo.git_state(repo_abs)
        self.state.setdefault("repo_baselines_meta", {})[repo_rel] = {
            "snapshot_rel": snap_rel, "head_sha": _m_gitrepo.repo_head_commit(repo_abs),
            "branch": _m_gitrepo.repo_branch_name(repo_abs), "base_branch": entry["base_branch"],
            "pre_dirty_paths": sorted(dirty), "backed_up_paths": sorted(backed_up),
            "tree_sha256": hashlib.sha256(_m_runtime.json_text(snap).encode("utf-8")).hexdigest(),
        }
        for inner, record in snap.items():
            self.baseline[f"{repo_rel}/{inner}"] = record
        _m_files.atomic_json(self.baseline_path, self.baseline)
        self.state.setdefault("repo_progress", {})[repo_rel] = self.state["repo_progress"].get(repo_rel) \
            or {"status": "pending"}
        self._freeze_review_base(entry)

    def _prepare_turn_isolation_guard(self, turn_repos):
        turn_set = set(turn_repos or [])
        pre_snaps = {}
        backups = {}
        guard_root = os.path.join(self.state_dir, "turn-isolation-backups",
                                  time.strftime("%Y%m%dT%H%M%S") + "-" + uuid.uuid4().hex[:6])
        for entry in (self.state.get("scope") or {}).get("repos") or []:
            repo_rel = entry["repo"]
            if repo_rel in turn_set:
                continue
            snap = self._repo_snapshot(repo_rel)
            pre_snaps[repo_rel] = snap
            base_snap = self._baseline_snapshot_for(repo_rel)
            repo_backups = {}
            repo_abs = os.path.realpath(os.path.join(self.workspace_root, repo_rel))
            for inner, rec in sorted(snap.items()):
                if rec.get("type") != "file" or base_snap.get(inner) == rec:
                    continue
                full = os.path.join(repo_abs, inner)
                if os.path.islink(full) or not os.path.isfile(full):
                    continue
                blob_abs = os.path.join(guard_root, self._repo_slug(repo_rel), inner)
                os.makedirs(os.path.dirname(blob_abs), mode=0o700, exist_ok=True)
                _m_files.secure_copy_stream(full, blob_abs)
                os.chmod(blob_abs, 0o600)
                repo_backups[inner] = blob_abs
            backups[repo_rel] = repo_backups
        return {"turn_repos": sorted(turn_set), "pre_snaps": pre_snaps, "backups": backups}

    def _prune_new_empty_dirs(self, repo_abs, keep_snap, quarantine_root, label):
        after = _m_snapshots.snapshot_tree(repo_abs)
        dirs = sorted((d for d, r in after.items() if r.get("type") == "dir" and d != "." and d not in keep_snap),
                      key=lambda d: (-d.count("/"), d))
        moved = []
        for d in dirs:
            full = os.path.join(repo_abs, d)
            if not os.path.isdir(full) or os.path.islink(full):
                continue
            try:
                if os.listdir(full):
                    continue
            except OSError:
                continue
            qdest = os.path.join(quarantine_root, label, d)
            if os.path.lexists(qdest):
                qdest = qdest + "." + uuid.uuid4().hex[:6]
            os.makedirs(os.path.dirname(qdest), mode=0o700, exist_ok=True)
            shutil.move(full, qdest)
            moved.append(d)
        return moved

    def _restore_repo_baseline_paths(self, repo_rel, inner_rels, quarantine_root, byte_map=None, snap_override=None,
                                         repo_label=None):
        repo_abs = os.path.realpath(os.path.join(self.workspace_root, repo_rel))
        snap_base = snap_override if snap_override is not None else self._baseline_snapshot_for(repo_rel)
        qrepo = os.path.join(quarantine_root, repo_label or repo_rel)
        for inner in sorted(set(inner_rels)):
            target = os.path.join(repo_abs, inner)
            parts = inner.split("/")[:-1]
            prefix = ""
            for part in parts:
                prefix = f"{prefix}/{part}" if prefix else part
                pabs = os.path.join(repo_abs, prefix)
                if os.path.lexists(pabs) and not os.path.isdir(pabs):
                    qdest = os.path.join(qrepo, "parent-blockers", prefix)
                    os.makedirs(os.path.dirname(qdest), mode=0o700, exist_ok=True)
                    if os.path.lexists(qdest):
                        qdest = qdest + "." + uuid.uuid4().hex[:6]
                    shutil.move(pabs, qdest)
            parent = os.path.dirname(target)
            os.makedirs(parent, mode=0o700, exist_ok=True)
            if os.path.islink(target):
                qdest = os.path.join(qrepo, inner + ".symlink")
                os.makedirs(os.path.dirname(qdest), mode=0o700, exist_ok=True)
                shutil.move(target, qdest)
            elif os.path.lexists(target) and (not os.path.isfile(target) or os.path.isdir(target)):
                qdest = os.path.join(qrepo, inner + ".dir-or-other")
                os.makedirs(os.path.dirname(qdest), mode=0o700, exist_ok=True)
                if os.path.isdir(target):
                    qdest = os.path.join(qrepo, inner + ".replaced-dir")
                if os.path.lexists(qdest):
                    qdest = qdest + "." + uuid.uuid4().hex[:6]
                shutil.move(target, qdest)
            if byte_map is not None and inner in byte_map:
                with open(byte_map[inner], "rb") as stream:
                    data = stream.read()
            else:
                data = self._baseline_bytes_for(repo_rel, inner)
            if data is None:
                raise _m_errors.DeliveryError(f"cannot restore baseline bytes for {repo_rel}:{inner}")
            baseline_rec = snap_base.get(inner) or {}
            _m_files.secure_write_bytes(target, data)
            os.chmod(target, (baseline_rec.get("mode") or 0o644) & 0o7777)
