"""Repository tree snapshots, path fingerprints and allowed-write enforcement."""

import fnmatch
import os
import shutil
import stat
import sys

from sd_engine import errors as _m_errors
from sd_engine import files as _m_files
from sd_engine import runtime as _m_runtime
from sd_engine import secret_guard as _m_secret_guard
_m_snapshots = sys.modules[__name__]



def contains_git_segment(path):
    return any(segment.casefold() == ".git" for segment in path.replace("\\", "/").split("/"))


def validate_repository_path(path, label, glob=False):
    if not isinstance(path, str) or not path or path.startswith("/") or path.startswith("\\") \
            or os.path.normpath(path) != path or any(segment in (".", "..") for segment in path.split("/")):
        raise _m_errors.ContractError(f"{label} must be a normalized relative path")
    if _m_snapshots.contains_git_segment(path):
        raise _m_errors.ContractError(f"{label} must never include Git metadata at any depth")
    if not glob and any(character in path for character in "*?["):
        raise _m_errors.ContractError(f"{label} must not be a glob")
    return path


def _relative_workspace_entry(value, label, allow_secret=False):
    if not isinstance(value, str) or not value.strip():
        raise _m_errors.ContractError(f"{label} entries must be non-empty strings")
    cleaned = value.strip().replace("\\", "/").rstrip("/")
    _m_snapshots.validate_repository_path(cleaned, label, glob=False)
    if cleaned in ("", ".") or cleaned.startswith("/") or _m_snapshots.contains_git_segment(cleaned):
        raise _m_errors.ContractError(f"{label} entry is not a valid relative path: {value}")
    if not allow_secret and _m_secret_guard.secret_file_path(cleaned):
        raise _m_errors.ContractError(f"{label} entry must not be a secret file: {value}")
    return cleaned


def path_lexists(path, dir_fd=None):
    try:
        os.stat(path, dir_fd=dir_fd, follow_symlinks=False)
        return True
    except (FileNotFoundError, NotADirectoryError):
        return False


def path_record(path, dir_fd=None):
    try:
        metadata = os.stat(path, dir_fd=dir_fd, follow_symlinks=False)
    except (FileNotFoundError, NotADirectoryError):
        return None
    if stat.S_ISLNK(metadata.st_mode):
        return {"type": "link", "target": os.readlink(path, dir_fd=dir_fd)}
    if stat.S_ISREG(metadata.st_mode):
        if _m_secret_guard.secret_file_path(path):
            return {"type": "secret", "mode": metadata.st_mode & 0o7777}
        return {"type": "file", "mode": metadata.st_mode & 0o7777, "sha256": _m_files.sha256_file(path, dir_fd)}
    if stat.S_ISDIR(metadata.st_mode):
        return {"type": "dir", "mode": metadata.st_mode & 0o7777}
    return {"type": "other", "mode": metadata.st_mode & 0o7777}


def path_identity(path, dir_fd=None):
    try:
        metadata = os.stat(path, dir_fd=dir_fd, follow_symlinks=False)
    except (FileNotFoundError, NotADirectoryError):
        return None
    return [metadata.st_dev, metadata.st_ino]


def path_fingerprint(path, dir_fd=None):
    try:
        metadata = os.stat(path, dir_fd=dir_fd, follow_symlinks=False)
    except (FileNotFoundError, NotADirectoryError):
        return None
    return [metadata.st_dev, metadata.st_ino, metadata.st_ctime_ns]


def open_parent(root, path):
    absolute_root = os.path.realpath(root)
    absolute_path = os.path.abspath(path)
    if os.path.commonpath([absolute_root, absolute_path]) != absolute_root or absolute_path == absolute_root:
        raise _m_errors.DeliveryError(f"apply path is outside the repository: {path}")
    relative = os.path.relpath(absolute_path, absolute_root)
    if _m_snapshots.contains_git_segment(relative):
        raise _m_errors.DeliveryError(f"apply path must never include Git metadata: {relative}")
    parts = relative.split(os.sep)
    descriptor = os.open(absolute_root, os.O_RDONLY | os.O_DIRECTORY | getattr(os, "O_NOFOLLOW", 0))
    try:
        for part in parts[:-1]:
            following = os.open(part, os.O_RDONLY | os.O_DIRECTORY | getattr(os, "O_NOFOLLOW", 0), dir_fd=descriptor)
            os.close(descriptor)
            descriptor = following
        return descriptor, parts[-1]
    except BaseException:
        os.close(descriptor)
        raise


def reject_git_symlinks(repository):
    git_directory = os.path.join(repository, ".git")
    if not os.path.lexists(git_directory):
        return
    if stat.S_ISLNK(os.lstat(git_directory).st_mode):
        raise _m_errors.ContractError("repositories with symlinks are not accepted because their targets cannot be isolated safely: .git")
    if not os.path.isdir(git_directory):
        return
    links = []
    for directory, dirs, files in os.walk(git_directory, followlinks=False, onerror=_m_snapshots.raise_walk_error):
        for name in dirs + files:
            absolute = os.path.join(directory, name)
            if stat.S_ISLNK(os.lstat(absolute).st_mode):
                links.append(os.path.relpath(absolute, repository))
    if links:
        raise _m_errors.ContractError("repositories with symlinks are not accepted because their targets cannot be isolated safely: "
                            + ", ".join(sorted(links)))


def parent_is_current(root, path, descriptor):
    parent = os.path.dirname(os.path.abspath(path))
    try:
        current = os.stat(parent, follow_symlinks=False)
        opened = os.stat(".", dir_fd=descriptor)
    except (FileNotFoundError, NotADirectoryError):
        return False
    return stat.S_ISDIR(current.st_mode) and (current.st_dev, current.st_ino) == (opened.st_dev, opened.st_ino)


def raise_walk_error(error):
    raise error


def snapshot_tree(root, skip_dirs=None, skip_files=None, tolerate_missing=False):
    skip_dir_set = set(skip_dirs or ())
    skip_file_set = set(skip_files or ())
    result = {}

    def walk_onerror(exc):
        if not tolerate_missing:
            _m_snapshots.raise_walk_error(exc)

    for directory, dirs, files in os.walk(root, topdown=True, followlinks=False, onerror=walk_onerror):
        try:
            relative_dir = os.path.relpath(directory, root)
            if relative_dir == ".":
                result["."] = {"type": "dir", "mode": os.lstat(directory).st_mode & 0o7777}
                relative_dir = ""
            elif relative_dir:
                relative_dir = relative_dir.replace(os.sep, "/")
                result[relative_dir] = {"type": "dir", "mode": os.lstat(directory).st_mode & 0o7777}
        except OSError:
            if not tolerate_missing:
                raise
            continue
        dirs[:] = sorted(d for d in dirs if not (not relative_dir and d == ".git")
                         and ((f"{relative_dir}/{d}" if relative_dir else d)) not in skip_dir_set)
        for name in list(dirs):
            absolute = os.path.join(directory, name)
            try:
                if os.path.islink(absolute):
                    relative = os.path.join(relative_dir, name) if relative_dir else name
                    result[relative] = {"type": "dirlink", "target": os.readlink(absolute)}
                    dirs.remove(name)
            except OSError:
                if not tolerate_missing:
                    raise
                dirs[:] = [d for d in dirs if d != name]
        for name in sorted(files):
            if not relative_dir and name == ".git":
                continue
            _m_runtime.check_deadline()
            relative = f"{relative_dir}/{name}" if relative_dir else name
            if relative in skip_file_set and not _m_secret_guard.secret_file_path(relative):
                continue
            absolute = os.path.join(directory, name)
            try:
                metadata = os.lstat(absolute)
                if os.path.islink(absolute):
                    result[relative] = {"type": "link", "target": os.readlink(absolute)}
                elif os.path.isfile(absolute) and _m_secret_guard.secret_file_path(relative):
                    result[relative] = {"type": "secret", "mode": metadata.st_mode & 0o7777}
                elif os.path.isfile(absolute):
                    result[relative] = {"type": "file", "mode": metadata.st_mode & 0o7777,
                                        "sha256": _m_files.sha256_file(absolute)}
                else:
                    result[relative] = {"type": "other", "mode": metadata.st_mode & 0o7777}
            except OSError:
                if not tolerate_missing:
                    raise
                result.pop(relative, None)
    return result


def secret_metadata(root, skip_dirs=None):
    skip_dir_set = set(skip_dirs or ())
    result = {}
    for directory, dirs, files in os.walk(root, topdown=True, followlinks=False, onerror=_m_snapshots.raise_walk_error):
        relative_dir = os.path.relpath(directory, root)
        if relative_dir == ".":
            relative_dir = ""
            candidates = [d for d in dirs if d != ".git"]
        else:
            relative_dir = relative_dir.replace(os.sep, "/")
            candidates = list(dirs)
        dirs[:] = sorted(d for d in candidates
                         if ((f"{relative_dir}/{d}" if relative_dir else d)) not in skip_dir_set)
        for name in sorted(files):
            _m_runtime.check_deadline()
            relative = os.path.join(relative_dir, name) if relative_dir else name
            if not _m_secret_guard.secret_file_path(relative):
                continue
            absolute = os.path.join(directory, name)
            metadata = os.lstat(absolute)
            if stat.S_ISREG(metadata.st_mode):
                result[relative] = {"size": metadata.st_size, "mtime_ns": metadata.st_mtime_ns,
                                    "ctime_ns": metadata.st_ctime_ns, "device": metadata.st_dev,
                                    "inode": metadata.st_ino}
    return result


def changed_paths(before, after):
    return sorted(path for path in set(before) | set(after) if before.get(path) != after.get(path))


def allowed(path, patterns):
    normalized = path.replace(os.sep, "/")
    return any(fnmatch.fnmatchcase(normalized, pattern) for pattern in patterns)


def enforce_allowed(repository, baseline, patterns, snapshot=None):
    current = (snapshot or _m_snapshots.snapshot_tree)(repository)
    changes = _m_snapshots.changed_paths(baseline, current)

    def scope_violation(path):
        if _m_snapshots.contains_git_segment(path):
            return True
        entry = current.get(path) or {}
        if entry.get("type") == "dir" and baseline.get(path) is None:
            if _m_snapshots.allowed(path, patterns):
                return False
            prefix = path + "/"
            return not any(child.startswith(prefix) and (current.get(child) or {}).get("type") != "dir"
                           for child in changes)
        return not _m_snapshots.allowed(path, patterns)

    violations = [path for path in changes if scope_violation(path)]
    if violations:
        raise _m_errors.DeliveryError("writes outside allowed_writes or into Git metadata: " + ", ".join(violations))
    secret_changes = [path for path in changes if _m_secret_guard.secret_file_path(path)]
    if secret_changes:
        raise _m_errors.DeliveryError("common secret files cannot be changed or accepted as evidence: " + ", ".join(secret_changes))
    linked = [path for path in changes if current.get(path, {}).get("type") in ("link", "dirlink")]
    if linked:
        raise _m_errors.DeliveryError("allowed writes cannot create or change symlinks: " + ", ".join(linked))
    return current, changes


def copy_file_checked(source, destination):
    with open(source, "rb") as input_stream, open(destination, "wb") as output_stream:
        while True:
            _m_runtime.check_deadline()
            block = input_stream.read(1024 * 1024)
            if not block:
                break
            output_stream.write(block)
    shutil.copystat(source, destination)
    return destination


def copy_repository_tree(source, destination, baseline, skip_dirs=None, skip_files=None, copy_ignored=()):
    skip_dir_set = set(skip_dirs or ())
    skip_file_set = set(skip_files or ())

    def ignore(directory, names):
        rel_dir = os.path.relpath(directory, source)
        rel_dir = "" if rel_dir == "." else rel_dir.replace(os.sep, "/")
        ignored = []
        for name in names:
            rel = f"{rel_dir}/{name}" if rel_dir else name
            if _m_secret_guard.secret_file_path(name) or rel in skip_dir_set or rel in skip_file_set:
                ignored.append(name)
        return ignored

    shutil.copytree(source, destination, symlinks=True, ignore=ignore, copy_function=_m_snapshots.copy_file_checked)
    for path, record in baseline.items():
        if record.get("type") != "secret":
            continue
        _m_runtime.check_deadline()
        target = os.path.join(destination, path)
        os.makedirs(os.path.dirname(target), mode=0o700, exist_ok=True)
        with open(target, "wb"):
            pass
        os.chmod(target, record["mode"])
    for entry in copy_ignored or ():
        _m_runtime.check_deadline()
        src = os.path.join(source, entry)
        dst = os.path.join(destination, entry)
        _m_files.ensure_inside(src, source, "workspace_copy_ignored source")
        _m_files.ensure_inside(dst, destination, "workspace_copy_ignored destination")
        if os.path.isdir(src) and not os.path.islink(src):
            shutil.copytree(src, dst, symlinks=True, dirs_exist_ok=True,
                            ignore=lambda _directory, names: [n for n in names if _m_secret_guard.secret_file_path(n)],
                            copy_function=_m_snapshots.copy_file_checked)
        else:
            os.makedirs(os.path.dirname(dst), mode=0o700, exist_ok=True)
            _m_snapshots.copy_file_checked(src, dst)


def validate_allowed_write_patterns(patterns, label):
    if not isinstance(patterns, list) or not patterns:
        raise _m_errors.ContractError(f"{label} must be a non-empty array of glob strings")
    normalized = []
    for pattern in patterns:
        if not isinstance(pattern, str) or not pattern.strip():
            raise _m_errors.ContractError(f"{label} entries must be non-empty strings")
        _m_snapshots.validate_repository_path(pattern, label, glob=True)
        first_segment = pattern.split("/", 1)[0]
        if any(ch in first_segment for ch in "*?["):
            raise _m_errors.ContractError(f"{label} must use a literal first path segment: {pattern}")
        if _m_secret_guard.secret_file_path(pattern) or pattern.startswith("~"):
            raise _m_errors.ContractError(f"{label} must not include secret or home paths: {pattern}")
        if pattern not in normalized:
            normalized.append(pattern)
    return normalized
