"""Publication boundary helpers: state_dir placement, public remotes and process-trace scan (stdlib only)."""

import difflib
import os
import re
import subprocess


PUBLIC_HOSTS = ("github.com", "gitlab.com", "bitbucket.org")


PUBLIC_HOST_RE = re.compile(
    r"(?:^|@|[/.])(github\.com|gitlab\.com|bitbucket\.org)(?::|/|$)", re.I)


SKILL_NAME_MARKER = "supervised-delivery"


RUN_ID_FULL_RE = re.compile(r"^\d{8}T\d{6}-[0-9a-f]{6,}$")


TRACKING_ID_FULL_RE = re.compile(r"^[^\s:]+:a\d+:.+$")


LANE_ROW_FULL_RE = re.compile(r"^lane-\d+-.+$")


TRACKING_INLINE_RE = re.compile(r"(?<![A-Za-z0-9_])[A-Za-z0-9_.-]+:a\d+:[A-Za-z0-9_.-]+")


LANE_ROW_INLINE_RE = re.compile(r"(?<![A-Za-z0-9_])lane-\d+-[A-Za-z0-9_.-]+")


def is_unmistakable_trace_value(value):
    if not isinstance(value, str) or not value.strip():
        return False
    value = value.strip()
    if value == SKILL_NAME_MARKER or "/" in value:
        return True
    return bool(RUN_ID_FULL_RE.match(value) or TRACKING_ID_FULL_RE.match(value)
                or LANE_ROW_FULL_RE.match(value))


def _clean_git_env():
    env = dict(os.environ)
    env.pop("GIT_DIR", None)
    env.pop("GIT_WORK_TREE", None)
    return env


def ensure_outside_git_worktree(state_dir):
    resolved = os.path.realpath(os.path.abspath(os.path.expanduser(state_dir)))
    current = resolved
    while not os.path.exists(current):
        parent = os.path.dirname(current)
        if parent == current:
            break
        current = parent
    try:
        proc = subprocess.run(
            ["git", "-C", current, "rev-parse", "--is-inside-work-tree"],
            capture_output=True, timeout=10, env=_clean_git_env())
    except (OSError, subprocess.TimeoutExpired) as exc:
        raise ValueError(f"cannot verify state directory is outside Git worktrees: {resolved}") from exc
    if proc.returncode == 0 and proc.stdout.decode("utf-8", "replace").strip() == "true":
        raise ValueError(f"state directory must be outside any Git worktree: {resolved} "
                         f"(nearest existing parent {current} is inside a Git worktree)")
    return resolved


def public_remote_hosts(repo_path):
    try:
        proc = subprocess.run(["git", "-C", repo_path, "remote", "-v"],
                              capture_output=True, timeout=10, env=_clean_git_env())
    except (OSError, subprocess.TimeoutExpired) as exc:
        raise ValueError(f"cannot inspect git remotes for {repo_path}: {exc}") from exc
    if proc.returncode != 0:
        raise ValueError(f"git remote -v failed for {repo_path} (exit {proc.returncode})")
    text = proc.stdout.decode("utf-8", "replace")
    return sorted({m.group(1).lower() for m in PUBLIC_HOST_RE.finditer(text)})


def check_public_remote_allowed(repo_path, allow_public_repo=False):
    hosts = public_remote_hosts(repo_path)
    if hosts and allow_public_repo is not True:
        raise ValueError(
            f"repository {repo_path} has a public remote ({', '.join(hosts)}); "
            "refusing scope row unless allow_public_repo: true is set for it")
    return hosts


def added_lines(before_text, after_text):
    before = (before_text or "").splitlines()
    after = (after_text or "").splitlines()
    matcher = difflib.SequenceMatcher(None, before, after, autojunk=False)
    out = []
    for tag, _i1, _i2, j1, j2 in matcher.get_opcodes():
        if tag in ("insert", "replace"):
            out.extend(after[j1:j2])
    return out


def _is_binary(raw):
    return b"\x00" in raw[:8192]


def decode_text_bytes(raw):
    if raw is None or _is_binary(raw):
        return None
    try:
        return raw.decode("utf-8")
    except UnicodeDecodeError:
        return None


def _value_matcher(value):
    if len(value) < 12:
        return re.compile(r"(?<![A-Za-z0-9_])" + re.escape(value) + r"(?![A-Za-z0-9_])")
    return None


def find_process_traces(forbidden_values, line_items, commit_items):
    values = sorted({v.strip() for v in (forbidden_values or [])
                     if isinstance(v, str) and is_unmistakable_trace_value(v)})
    if SKILL_NAME_MARKER not in values:
        values.append(SKILL_NAME_MARKER)
    exact_substrings = [v for v in values if len(v) >= 12]
    bounded = [(v, _value_matcher(v)) for v in values if len(v) < 12]
    violations = []
    for source, line in line_items or []:
        if not line or not line.strip():
            continue
        for value in exact_substrings:
            if value in line:
                violations.append(f"{source}: process trace {value!r} in added line: {line.strip()[:120]}")
        for value, pattern in bounded:
            if pattern.search(line):
                violations.append(f"{source}: process trace {value!r} in added line: {line.strip()[:120]}")
        for pattern in (TRACKING_INLINE_RE, LANE_ROW_INLINE_RE):
            for m in pattern.finditer(line):
                tok = m.group(0)
                violations.append(f"{source}: process trace {tok!r} in added line: {line.strip()[:120]}")
    for source, title in commit_items or []:
        if not isinstance(title, str) or not title.strip():
            continue
        for value in exact_substrings:
            if value in title:
                violations.append(f"{source} commit title: process trace {value!r}: {title[:120]}")
        for value, pattern in bounded:
            if pattern.search(title):
                violations.append(f"{source} commit title: process trace {value!r}: {title[:120]}")
        for pattern in (TRACKING_INLINE_RE, LANE_ROW_INLINE_RE):
            for m in pattern.finditer(title):
                tok = m.group(0)
                violations.append(f"{source} commit title: process trace {tok!r}: {title[:120]}")
    return list(dict.fromkeys(violations))