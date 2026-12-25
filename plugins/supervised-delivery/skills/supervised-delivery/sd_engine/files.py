"""Atomic file writes, JSON persistence, file locks, hashing and path helpers."""

import ctypes
import fcntl
import hashlib
import json
import os
import shutil
import sys
import tempfile
import time

from sd_engine import errors as _m_errors
_m_files = sys.modules[__name__]
from sd_engine import runtime as _m_runtime
from sd_engine import secret_guard as _m_secret_guard



def secure_write(path, text):
    fd = os.open(path, os.O_WRONLY | os.O_CREAT | os.O_TRUNC | getattr(os, "O_NOFOLLOW", 0), 0o600)
    with os.fdopen(fd, "w", encoding="utf-8") as stream:
        stream.write(text)
        stream.flush()
        os.fsync(stream.fileno())


def secure_copy_stream(src, dst):
    fd = os.open(dst, os.O_WRONLY | os.O_CREAT | os.O_TRUNC | getattr(os, "O_NOFOLLOW", 0), 0o600)
    with os.fdopen(fd, "wb") as out:
        with open(src, "rb") as inp:
            shutil.copyfileobj(inp, out, length=1024 * 1024)
        out.flush()
        os.fsync(out.fileno())


def secure_write_bytes(path, data):
    fd = os.open(path, os.O_WRONLY | os.O_CREAT | os.O_TRUNC | getattr(os, "O_NOFOLLOW", 0), 0o600)
    with os.fdopen(fd, "wb") as stream:
        stream.write(data)
        stream.flush()
        os.fsync(stream.fileno())


def atomic_write(path, text):
    directory = os.path.dirname(path)
    fd, temporary = tempfile.mkstemp(prefix=".state-", dir=directory)
    try:
        with os.fdopen(fd, "w", encoding="utf-8") as stream:
            stream.write(text)
            stream.flush()
            os.fsync(stream.fileno())
        os.replace(temporary, path)
    finally:
        if os.path.exists(temporary):
            os.unlink(temporary)


def atomic_write_noreplace(path, text):
    directory = os.path.dirname(path)
    fd, temporary = tempfile.mkstemp(prefix=".state-", dir=directory)
    data = text.encode("utf-8")
    try:
        with os.fdopen(fd, "w", encoding="utf-8") as stream:
            stream.write(text)
            stream.flush()
            os.fsync(stream.fileno())
        try:
            _m_files.rename_noreplace(temporary, path)
        except FileExistsError:
            with open(path, "rb") as stream:
                existing = stream.read()
            if existing != data:
                raise _m_errors.DeliveryError(f"refusing to overwrite a different published evidence revision: {path}")
    finally:
        if os.path.exists(temporary):
            os.unlink(temporary)


def atomic_json(path, value):
    _m_files.atomic_write(path, _m_runtime.json_text(value))


def append_json(path, value):
    fd = os.open(path, os.O_WRONLY | os.O_CREAT | os.O_APPEND | getattr(os, "O_NOFOLLOW", 0), 0o600)
    with os.fdopen(fd, "w", encoding="utf-8") as stream:
        stream.write(json.dumps(value, ensure_ascii=True, sort_keys=True) + "\n")
        stream.flush()
        os.fsync(stream.fileno())


def load_json(path):
    try:
        with open(path, encoding="utf-8") as stream:
            return json.load(stream)
    except (json.JSONDecodeError, UnicodeDecodeError) as exc:
        raise _m_errors.DeliveryError(f"invalid JSON document: {path}") from exc


def relative_path(path, root):
    return os.path.relpath(path, root)


def ensure_inside(path, root, label):
    if os.path.commonpath([os.path.realpath(path), os.path.realpath(root)]) != os.path.realpath(root):
        raise _m_errors.ContractError(f"{label} must be inside {root}: {path}")


def same_or_inside(path, root):
    if os.path.commonpath([path, root]) == root:
        return True
    probe = path
    while True:
        try:
            if os.path.samefile(probe, root):
                return True
        except (FileNotFoundError, NotADirectoryError):
            pass
        parent = os.path.dirname(probe)
        if parent == probe:
            return False
        probe = parent


class FileLock:
    def __init__(self, path):
        self.path = path
        self.stream = None

    def __enter__(self):
        fd = os.open(self.path, os.O_RDWR | os.O_CREAT | getattr(os, "O_NOFOLLOW", 0), 0o600)
        self.stream = os.fdopen(fd, "r+", encoding="utf-8")
        try:
            fcntl.flock(self.stream.fileno(), fcntl.LOCK_EX | fcntl.LOCK_NB)
        except BlockingIOError as exc:
            self.stream.close()
            self.stream = None
            raise _m_errors.LockBusy(f"another launcher holds {self.path}") from exc
        self.stream.seek(0)
        self.stream.truncate()
        self.stream.write(json.dumps({"pid": os.getpid(), "hostname": os.uname().nodename, "acquired_at": _m_runtime.utcnow()}))
        self.stream.flush()
        return self

    def __exit__(self, exc_type, exc, traceback):
        if self.stream is not None:
            fcntl.flock(self.stream.fileno(), fcntl.LOCK_UN)
            self.stream.close()
            self.stream = None


class BoundedFileLocks:
    def __init__(self, paths, wait_seconds=5.0, poll_seconds=0.1):
        self.paths = list(paths)
        self.wait_seconds = float(wait_seconds)
        self.poll_seconds = float(poll_seconds)
        self.locks = []

    def __enter__(self):
        deadline = time.monotonic() + max(0.0, self.wait_seconds)
        while True:
            acquired = []
            try:
                for path in self.paths:
                    lock = FileLock(path)
                    lock.__enter__()
                    acquired.append(lock)
                self.locks = acquired
                return self.locks
            except _m_errors.LockBusy:
                for lock in reversed(acquired):
                    lock.__exit__(None, None, None)
                remaining = deadline - time.monotonic()
                if remaining <= 0:
                    raise
                time.sleep(min(self.poll_seconds, remaining))

    def __exit__(self, exc_type, exc, traceback):
        for lock in reversed(self.locks):
            lock.__exit__(exc_type, exc, traceback)
        self.locks = []


def sha256_file(path, dir_fd=None):
    if _m_secret_guard.secret_file_path(path):
        raise _m_errors.DeliveryError(f"refusing to read a common secret file: {path}")
    digest = hashlib.sha256()
    descriptor = os.open(path, os.O_RDONLY | getattr(os, "O_NOFOLLOW", 0), dir_fd=dir_fd)
    with os.fdopen(descriptor, "rb") as stream:
        while True:
            _m_runtime.check_deadline()
            block = stream.read(1024 * 1024)
            if not block:
                break
            digest.update(block)
    return digest.hexdigest()


def optional_sha256_file(path):
    return _m_files.sha256_file(path) if os.path.isfile(path) else None


def rename_noreplace(source, destination, source_dir_fd=None, destination_dir_fd=None):
    libc = ctypes.CDLL(None, use_errno=True)
    source_fd = -100 if source_dir_fd is None else source_dir_fd
    destination_fd = -100 if destination_dir_fd is None else destination_dir_fd
    if sys.platform == "darwin":
        function = libc.renameatx_np
        arguments = (source_fd, os.fsencode(source), destination_fd, os.fsencode(destination), 0x00000004)
    else:
        try:
            function = libc.renameat2
        except AttributeError as exc:
            raise _m_errors.DeliveryError("safe no-overwrite rename is unavailable on this system") from exc
        arguments = (source_fd, os.fsencode(source), destination_fd, os.fsencode(destination), 1)
    if function(*arguments) != 0:
        error = ctypes.get_errno()
        raise OSError(error, os.strerror(error), destination)


def rename_exchange(first, second, first_dir_fd=None, second_dir_fd=None):
    libc = ctypes.CDLL(None, use_errno=True)
    first_fd = -100 if first_dir_fd is None else first_dir_fd
    second_fd = -100 if second_dir_fd is None else second_dir_fd
    if sys.platform == "darwin":
        function = libc.renameatx_np
        arguments = (first_fd, os.fsencode(first), second_fd, os.fsencode(second), 0x00000002)
    else:
        try:
            function = libc.renameat2
        except AttributeError as exc:
            raise _m_errors.DeliveryError("safe atomic exchange is unavailable on this system") from exc
        arguments = (first_fd, os.fsencode(first), second_fd, os.fsencode(second), 2)
    if function(*arguments) != 0:
        error = ctypes.get_errno()
        raise OSError(error, os.strerror(error), second)


def canonical_digest(payload):
    data = json.dumps(payload, ensure_ascii=False, sort_keys=True, separators=(",", ":")).encode("utf-8")
    return hashlib.sha256(data).hexdigest()
