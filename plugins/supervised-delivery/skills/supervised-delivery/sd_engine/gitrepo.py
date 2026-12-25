"""Read-only Git state, status and diff helpers, repository preflight and build identity."""

import functools
import hashlib
import os
import re
import subprocess
import sys

from sd_engine import errors as _m_errors
from sd_engine import files as _m_files
_m_gitrepo = sys.modules[__name__]
from sd_engine import process as _m_process
from sd_engine import runtime as _m_runtime
from sd_engine import secret_guard as _m_secret_guard
from sd_engine import snapshots as _m_snapshots



GIT_STATE_KEYS = ("head", "branch", "index_sha256", "config_sha256", "metadata_sha256")


def git_output(repository, args):
    completed = _m_process.local_process(["git", "-C", repository, "-c", "diff.autoRefreshIndex=false",
                               "-c", f"core.worktree={repository}"] + args)
    return completed.stdout.decode("utf-8", "surrogateescape")


@functools.lru_cache(maxsize=2048)
def git_path(repository, name):
    path = _m_gitrepo.git_output(repository, ["rev-parse", "--git-path", name]).strip()
    return path if os.path.isabs(path) else os.path.join(repository, path)


def _git_head_fields(repository):
    try:
        head_path = _m_gitrepo.git_path(repository, "HEAD")
        with open(head_path, encoding="utf-8", errors="surrogateescape") as stream:
            head_text = stream.read().strip()
    except (OSError, _m_errors.DeliveryError):
        return None
    if head_text.startswith("ref:"):
        refname = head_text[4:].strip()
        if not refname.startswith("refs/heads/") or ".." in refname.split("/"):
            return None
        branch = refname[len("refs/heads/"):]
        loose_path = os.path.join(os.path.dirname(head_path), *refname.split("/"))
        sha = None
        try:
            if os.path.isfile(loose_path):
                with open(loose_path, encoding="ascii", errors="ignore") as stream:
                    parts = stream.read().strip().split()
                sha = parts[0] if parts else None
            else:
                packed_path = _m_gitrepo.git_path(repository, "packed-refs")
                if os.path.isfile(packed_path):
                    with open(packed_path, encoding="ascii", errors="ignore") as stream:
                        for line in stream:
                            if line.startswith(("#", "^")):
                                continue
                            fields = line.strip().split(None, 1)
                            if len(fields) == 2 and fields[1] == refname:
                                sha = fields[0]
                                break
        except OSError:
            return None
        if sha and re.fullmatch(r"[0-9a-fA-F]{40}(?:[0-9a-fA-F]{24})?", sha):
            return sha.lower(), branch
        return None
    if re.fullmatch(r"[0-9a-fA-F]{40}(?:[0-9a-fA-F]{24})?", head_text):
        return head_text.lower(), "DETACHED"
    return None


def git_state(repository):
    resolved = _m_gitrepo._git_head_fields(repository)
    if resolved is not None:
        head, branch = resolved
    else:
        branch = _m_process.local_process(["git", "-C", repository, "-c", f"core.worktree={repository}",
                                "symbolic-ref", "--short", "-q", "HEAD"], check=False).stdout.decode(
                                    "utf-8", "surrogateescape").strip() or "DETACHED"
        head = _m_gitrepo.git_output(repository, ["rev-parse", "HEAD"]).strip()
    state = {"head": head, "branch": branch}
    for name in ("index", "config"):
        path = _m_gitrepo.git_path(repository, name)
        state[name + "_sha256"] = _m_files.sha256_file(path) if os.path.isfile(path) else None
    git_directory = os.path.join(repository, ".git")
    if os.path.isfile(git_directory) and not os.path.islink(git_directory):
        wt_git_dir = os.path.realpath(os.path.dirname(_m_gitrepo.git_path(repository, "HEAD")))
        common_raw = _m_gitrepo.git_output(repository, ["rev-parse", "--git-common-dir"]).strip()
        common_dir = common_raw if os.path.isabs(common_raw) else os.path.join(repository, common_raw)
        common_dir = os.path.realpath(common_dir)
        metadata = {".": _m_snapshots.path_record(wt_git_dir), **_m_snapshots.snapshot_tree(wt_git_dir),
                    "gitfile": _m_snapshots.path_record(git_directory)}
        for inner, rec in _m_snapshots.snapshot_tree(common_dir).items():
            if inner == "objects" or inner.startswith("objects/") \
                    or inner == "worktrees" or inner.startswith("worktrees/"):
                continue
            metadata["common/" + inner if inner != "." else "common"] = rec
    else:
        metadata = {".": _m_snapshots.path_record(git_directory), **_m_snapshots.snapshot_tree(git_directory)}
    state["metadata_sha256"] = hashlib.sha256(_m_runtime.json_text(metadata).encode("utf-8")).hexdigest()
    return state


def git_status(repository):
    raw = _m_gitrepo.git_output(repository, ["status", "--porcelain=v1", "-z", "--untracked-files=all"])
    fields = raw.split("\0")
    entries = []
    paths = set()
    index = 0
    while index < len(fields):
        entry = fields[index]
        index += 1
        if not entry:
            continue
        path = entry[3:]
        entries.append({"status": entry[:2], "path": path})
        paths.add(path)
        if entry[0] in "RC" or entry[1] in "RC":
            if index < len(fields):
                paths.add(fields[index])
                entries[-1]["old_path"] = fields[index]
                index += 1
    return entries, paths


def git_ignored_paths(repository, paths):
    if not paths:
        return set()
    payload = "\0".join(paths).encode("utf-8") + b"\0"
    proc = subprocess.run(["git", "-C", repository, "check-ignore", "-z", "--stdin"],
                          input=payload, capture_output=True, timeout=_m_runtime.GIT_TIMEOUT_SECONDS)
    if proc.returncode not in (0, 1):
        raise _m_errors.DeliveryError(f"git check-ignore failed: {proc.stderr.decode('utf-8', 'replace')[:300]}")
    return {item for item in proc.stdout.decode("utf-8", "replace").split("\0") if item}


def git_snapshot_exclusions(contract):
    repository = contract["repository"]
    patterns = contract["allowed_writes"]
    first_segments = {pattern.split("/", 1)[0] for pattern in patterns}
    raw = [item for item in _m_gitrepo.git_output(
        repository, ["ls-files", "-z", "--others", "--ignored", "--exclude-standard", "--directory"]).split("\0") if item]
    skip_dirs = set()
    skip_files = set()

    def add_file(rel):
        if _m_secret_guard.secret_file_path(rel) or _m_snapshots.allowed(rel, patterns):
            return
        skip_files.add(rel)

    for item in raw:
        rel = item.rstrip("/")
        if not rel or rel == ".git" or _m_snapshots.contains_git_segment(rel):
            continue
        if item.endswith("/"):
            rel_first = rel.split("/", 1)[0]
            tracked_inside = [x for x in _m_gitrepo.git_output(repository, ["ls-files", "-z", "--", rel]).split("\0") if x]
            if not tracked_inside and rel_first not in first_segments:
                skip_dirs.add(rel)
            else:
                for sub in _m_gitrepo.git_output(repository, [
                        "ls-files", "-z", "--others", "--ignored", "--exclude-standard", "--", rel]).split("\0"):
                    if sub:
                        add_file(sub)
        else:
            add_file(rel)
    exclusions = {"skip_dirs": sorted(skip_dirs), "skip_files": sorted(skip_files)}

    for entry in contract.get("workspace_copy_ignored") or []:
        covered_dir = any(entry == d or entry.startswith(d + "/") for d in skip_dirs)
        if not (covered_dir or entry in skip_files):
            raise _m_errors.ContractError(f"workspace_copy_ignored entry is not a skipped git-ignored path: {entry}")
        full = os.path.join(repository, entry)
        if not os.path.lexists(full):
            raise _m_errors.ContractError(f"workspace_copy_ignored path does not exist: {entry}")
        if os.path.islink(full):
            raise _m_errors.ContractError(f"workspace_copy_ignored entry must not be a symlink: {entry}")
    return exclusions


def inspect_repository(contract):
    repository = contract["repository"]
    _m_snapshots.reject_git_symlinks(repository)
    exclusions = _m_gitrepo.git_snapshot_exclusions(contract)
    status, dirty_paths = _m_gitrepo.git_status(repository)
    conflicts = sorted(path for path in dirty_paths if _m_snapshots.allowed(path, contract["allowed_writes"]))
    if conflicts:
        raise _m_errors.ContractError("allowed_writes overlap pre-existing changes; clean or preserve them first: " + ", ".join(conflicts))
    baseline = _m_snapshots.snapshot_tree(repository, exclusions["skip_dirs"], exclusions["skip_files"])
    links = sorted(path for path, record in baseline.items() if record["type"] in ("link", "dirlink"))
    if links:
        raise _m_errors.ContractError("repositories with symlinks are not accepted because their targets cannot be isolated safely: " + ", ".join(links))
    flagged = set()
    for mode_args in (["ls-files", "-v", "-z"], ["ls-files", "-t", "-z"]):
        for entry in _m_gitrepo.git_output(repository, mode_args).split("\0"):
            if entry and (entry[0].islower() or entry[0] == "S"):
                flagged.add(entry[2:])
    hidden = sorted(path for path in flagged if _m_snapshots.allowed(path, contract["allowed_writes"]))
    if hidden:
        raise _m_errors.ContractError("allowed_writes cannot include assume-unchanged or skip-worktree paths: " + ", ".join(hidden))
    tracked = set(_m_gitrepo.git_output(repository, ["ls-files", "-z"]).split("\0"))
    untracked = sorted(path for path, record in baseline.items()
                       if record["type"] != "dir" and _m_snapshots.allowed(path, contract["allowed_writes"]) and path not in tracked)
    if untracked:
        raise _m_errors.ContractError("allowed_writes include an existing untracked or ignored file: " + ", ".join(untracked))
    linked = sorted(path for path in baseline if _m_snapshots.allowed(path, contract["allowed_writes"]) and
                    any(baseline.get("/".join(path.split("/")[:index]), {}).get("type") == "link"
                        for index in range(1, len(path.split("/")) + 1)))
    if linked:
        raise _m_errors.ContractError("allowed_writes cannot traverse or replace a pre-existing symlink: " + ", ".join(linked))
    record = {
        "captured_at": _m_runtime.utcnow(),
        **_m_gitrepo.git_state(repository),
        "status": status,
        "preexisting_paths": sorted(dirty_paths),
        "snapshot_exclusions": exclusions,
        "baseline_sha256": hashlib.sha256(_m_runtime.json_text(baseline).encode("utf-8")).hexdigest(),
    }
    return baseline, record


def preflight(contract, state_dir):
    baseline, record = _m_gitrepo.inspect_repository(contract)
    exclusions = record["snapshot_exclusions"]
    _m_files.atomic_json(os.path.join(state_dir, "preflight.json"), record)
    _m_files.atomic_json(os.path.join(state_dir, "baseline.json"), baseline)
    _m_files.atomic_json(os.path.join(state_dir, "original-secrets.json"),
                _m_snapshots.secret_metadata(contract["repository"], skip_dirs=exclusions["skip_dirs"]))
    return baseline


def light_git_state(repo_path):
    def file_hash(p):
        return _m_files.sha256_file(p) if os.path.isfile(p) else None

    return {
        "branch": _m_gitrepo.repo_branch_name(repo_path),
        "head_sha": _m_gitrepo.repo_head_commit(repo_path),
        "index_sha256": file_hash(_m_gitrepo.git_path(repo_path, "index")),
        "config_sha256": file_hash(_m_gitrepo.git_path(repo_path, "config")),
        "packed_refs_sha256": file_hash(_m_gitrepo.git_path(repo_path, "packed-refs")),
    }


def repo_branch_name(repo_path):
    result = _m_process.local_process(["git", "-C", repo_path, "rev-parse", "--abbrev-ref", "HEAD"], check=False)
    if result.returncode != 0:
        return ""
    return result.stdout.decode("utf-8", "surrogateescape").strip()


def repo_head_commit(repo_path):
    result = _m_process.local_process(["git", "-C", repo_path, "rev-parse", "--verify", "HEAD"], check=False)
    if result.returncode != 0:
        return None
    return result.stdout.decode("ascii", "replace").strip() or None


def repo_status_porcelain(repo_path):
    result = _m_process.local_process(["git", "-C", repo_path, "status", "--porcelain=v1", "-z", "--untracked-files=all"],
                           check=False)
    if result.returncode != 0:
        raise _m_errors.DeliveryError(f"git status failed for repository {repo_path}")
    return result.stdout.decode("utf-8", "surrogateescape")


def porcelain_paths(z_text):
    parts = [p for p in z_text.split("\0") if p]
    paths = []
    skip_next = False
    for part in parts:
        if skip_next:
            skip_next = False
            continue
        if len(part) > 3:
            xy = part[:2]
            if "R" in xy or "C" in xy:
                skip_next = True
            paths.append(part[3:].replace("\\", "/"))
    return sorted(set(paths))


def build_identity():
    launcher_path = _m_runtime.LAUNCHER_PATH
    plugin_root = os.path.realpath(os.path.join(os.path.dirname(launcher_path), "..", ".."))
    manifest_path = os.path.join(plugin_root, ".claude-plugin", "plugin.json")
    manifest_version = None
    if os.path.isfile(manifest_path):
        manifest_version = _m_files.load_json(manifest_path).get("version")
    result = {"plugin_version": _m_runtime.VERSION, "launcher_path": launcher_path,
              "manifest_version": manifest_version, "manifest_matches": manifest_version == _m_runtime.VERSION,
              "git": None}
    completed = _m_process.local_process(["git", "-C", plugin_root, "rev-parse", "--show-toplevel"], check=False)
    if completed.returncode == 0:
        root = completed.stdout.decode("utf-8", "replace").strip()
        head = _m_process.local_process(["git", "-C", root, "rev-parse", "HEAD"]).stdout.decode("ascii", "replace").strip()
        branch = _m_process.local_process(["git", "-C", root, "branch", "--show-current"]).stdout.decode("utf-8", "replace").strip()
        status, dirty = _m_gitrepo.git_status(root)
        result["git"] = {"root": root, "head": head, "branch": branch,
                         "dirty": bool(dirty), "status": sorted(status, key=lambda item: item["path"])}
    return result


def build_transition(saved, current):
    if not isinstance(saved, dict):
        return {"status": "unrecorded", "changed": True}
    if saved.get("plugin_version") != current["plugin_version"]:
        return {"status": "version_transition", "changed": True,
                "from": saved.get("plugin_version"), "to": current["plugin_version"]}
    differences = []
    for key in ("launcher_path", "manifest_version", "manifest_matches"):
        if saved.get(key) != current.get(key):
            differences.append(key)
    saved_git = saved.get("git") or {}
    current_git = current.get("git") or {}
    for key in ("root", "head", "branch", "dirty"):
        if saved_git.get(key) != current_git.get(key):
            differences.append("git." + key)
    if differences:
        raise _m_errors.ContractError("launcher build changed without a version transition: " + ", ".join(differences))
    return {"status": "unchanged", "changed": False}
