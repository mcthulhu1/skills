"""Built-in and profile-overridden check templates for workspace repositories (stdlib only)."""

import copy
import hashlib
import json
import os
import re

from sd_engine.errors import ProfileError as ProfileError


FORBIDDEN_ARGV_TOKENS = {"publish", "deploy", "push", "install", "installDist", "release", "upload", "uploadArchives"}


FORBIDDEN_LOWER = {t.lower() for t in FORBIDDEN_ARGV_TOKENS}


FORBIDDEN_SEGMENT_PREFIXES = ("publish", "upload", "deploy")


SHELL_EXECUTABLES = {"sh", "bash", "zsh", "dash", "ksh", "mksh", "csh", "tcsh", "fish",
                     "cmd", "cmd.exe", "powershell", "powershell.exe", "pwsh", "pwsh.exe"}


SHELL_INLINE_FLAGS = {"-c", "-lc", "-ic", "-command", "--command", "-encodedcommand", "/c", "/k"}


MODULE_PARAM_RE = re.compile(r"^:?[A-Za-z0-9_][A-Za-z0-9_:-]{0,80}$")


GRADLE_SEGMENT_RE = re.compile(r"^[A-Za-z0-9][A-Za-z0-9_.-]*$")


TEMPLATE_NAME_RE = re.compile(r"^[a-z0-9][a-z0-9-]{0,39}$")


TEMPLATE_ALLOWED_KEYS = {"argv", "module_argv", "cwd", "env", "timeout_seconds", "max_calls", "build_files",
                         "external_call"}


def builtin_check_templates():
    return {
        "gradle": {
            "argv": ["./gradlew", "test"],
            "module_argv": ["./gradlew", ":{module}:test"],
            "cwd": ".", "timeout_seconds": 900, "max_calls": 60, "external_call": False,
            "build_files": ["gradlew", "build.gradle", "build.gradle.kts"],
        },
        "maven": {
            "argv": ["./mvnw", "-q", "test"],
            "module_argv": ["./mvnw", "-q", "-pl", "{module}", "-am", "test"],
            "cwd": ".", "timeout_seconds": 900, "max_calls": 60, "external_call": False,
            "build_files": ["mvnw", "pom.xml"],
        },
        "go": {
            "argv": ["go", "test", "./..."],
            "cwd": ".", "timeout_seconds": 600, "max_calls": 60, "external_call": False,
            "build_files": ["go.mod"],
        },
        "cargo": {
            "argv": ["cargo", "test"],
            "cwd": ".", "timeout_seconds": 600, "max_calls": 60, "external_call": False,
            "build_files": ["Cargo.toml"],
        },
        "npm": {
            "argv": ["npm", "test"],
            "cwd": ".", "timeout_seconds": 600, "max_calls": 60, "external_call": False,
            "build_files": ["package.json"],
        },
        "python_pytest": {
            "argv": ["python3", "-m", "pytest"],
            "cwd": ".", "timeout_seconds": 600, "max_calls": 60, "external_call": False,
        },
        "python": {
            "argv": ["python3", "-m", "unittest", "discover"],
            "cwd": ".", "timeout_seconds": 600, "max_calls": 60, "external_call": False,
        },
    }


def forbidden_argv(argv):
    tokens = [str(a) for a in argv]
    for i, raw in enumerate(tokens):
        base = os.path.basename(raw.strip()).lower()
        if base in SHELL_EXECUTABLES and any(
                a.strip().lower() in SHELL_INLINE_FLAGS for a in tokens[i + 1:]):
            return True
    for token in tokens:
        for seg in re.split(r"[\s:]+", token.strip().lower()):
            if not seg:
                continue
            if seg in FORBIDDEN_LOWER or seg.startswith(FORBIDDEN_SEGMENT_PREFIXES) \
                    or any(seg.startswith(p + "_") for p in FORBIDDEN_LOWER):
                return True
    return False


def validate_check_template_spec(spec, label="check_template"):
    if not isinstance(spec, dict) or set(spec) - TEMPLATE_ALLOWED_KEYS:
        raise ProfileError(f"{label} keys must be within {sorted(TEMPLATE_ALLOWED_KEYS)}")
    for field in ("argv", "module_argv"):
        if field == "argv" and field not in spec:
            raise ProfileError(f"{label}.argv is required")
        if field in spec:
            argv = spec[field]
            if not isinstance(argv, list) or not argv or any(not isinstance(a, str) or not a.strip() for a in argv):
                raise ProfileError(f"{label}.{field} must be a non-empty argv array of strings")
            if forbidden_argv(argv):
                raise ProfileError(f"{label}.{field} may not publish, deploy, push or install")
    cwd = spec.get("cwd", ".")
    if not isinstance(cwd, str) or not cwd.strip() or os.path.isabs(cwd) \
            or os.path.normpath(cwd).startswith(".."):
        raise ProfileError(f"{label}.cwd must be a relative directory inside the repository")
    env = spec.get("env", {})
    if not isinstance(env, dict) or any(not isinstance(k, str) or not k or not isinstance(v, str)
                                      for k, v in env.items()):
        raise ProfileError(f"{label}.env must map strings to strings")
    for key, default in (("timeout_seconds", 600), ("max_calls", 60)):
        if key in spec and (type(spec[key]) is not int or not 1 <= spec[key] <= 86400):
            raise ProfileError(f"{label}.{key} must be a positive integer")
    if "build_files" in spec and (not isinstance(spec["build_files"], list) or not spec["build_files"]
                                  or any(not isinstance(b, str) or not b.strip() for b in spec["build_files"])):
        raise ProfileError(f"{label}.build_files must be a non-empty string array")
    if "external_call" in spec and spec["external_call"] is not False:
        raise ProfileError(f"{label}.external_call must be false for local check templates")


def merged_check_templates(profile=None):
    merged = builtin_check_templates()
    overrides = (profile or {}).get("check_templates") if isinstance(profile, dict) else None
    if isinstance(overrides, dict):
        for name, spec in overrides.items():
            merged[name] = copy.deepcopy(spec)
    return merged


def _is_file(repo_abs, rel):
    p = os.path.join(repo_abs, rel)
    return os.path.isfile(p) and not os.path.islink(p)


def _npm_has_test_script(repo_abs):
    try:
        with open(os.path.join(repo_abs, "package.json"), encoding="utf-8") as stream:
            doc = json.load(stream)
        return isinstance(doc, dict) and isinstance(doc.get("scripts"), dict) \
            and bool(str(doc["scripts"].get("test") or "").strip())
    except (OSError, ValueError):
        return False


PYTEST_REF_RE = re.compile(r"(?<![A-Za-z0-9_])pytest(?![A-Za-z0-9_])", re.I)


REQUIREMENT_PYTEST_RE = re.compile(r"(?mi)^\s*pytest(?:[<>=!~\[\s#]|$)")


def _read_text_file(path):
    try:
        with open(path, encoding="utf-8", errors="replace") as fh:
            return fh.read()
    except OSError:
        return ""


def _python_has_pytest(repo_abs):
    if _is_file(repo_abs, "pytest.ini"):
        return True
    for rel in ("pyproject.toml", "setup.cfg"):
        if _is_file(repo_abs, rel) and PYTEST_REF_RE.search(_read_text_file(os.path.join(repo_abs, rel))):
            return True
    if _is_file(repo_abs, "tox.ini") and re.search(r"(?m)^\s*\[pytest\]\s*$",
                                                  _read_text_file(os.path.join(repo_abs, "tox.ini"))):
        return True
    try:
        names = sorted(os.listdir(repo_abs))
    except OSError:
        return False
    for fn in names:
        if fn.startswith("requirements") and fn.endswith(".txt") and _is_file(repo_abs, fn):
            if REQUIREMENT_PYTEST_RE.search(_read_text_file(os.path.join(repo_abs, fn))):
                return True
    return False


def _is_test_py_name(fn):
    return fn.endswith(".py") and (fn.startswith("test") or fn.endswith("_test.py"))


def _dir_has_test_py(path):
    try:
        return any(_is_test_py_name(fn) and os.path.isfile(os.path.join(path, fn))
                   and not os.path.islink(os.path.join(path, fn)) for fn in os.listdir(path))
    except OSError:
        return False


def _python_has_test_files(repo_abs):
    if _dir_has_test_py(repo_abs):
        return True
    for sub in ("tests", "test"):
        sub_abs = os.path.join(repo_abs, sub)
        if os.path.isdir(sub_abs) and not os.path.islink(sub_abs):
            if _dir_has_test_py(sub_abs):
                return True
            try:
                entries = sorted(os.listdir(sub_abs))
            except OSError:
                entries = []
            for fn in entries:
                subdir = os.path.join(sub_abs, fn)
                if os.path.isdir(subdir) and not os.path.islink(subdir) and _dir_has_test_py(subdir):
                    return True
    return False


def template_matches_repo(name, spec, repo_abs):
    if name == "python_pytest":
        return _python_has_pytest(repo_abs)
    if name == "python":
        return _python_has_test_files(repo_abs)
    build_files = spec.get("build_files")
    if build_files:
        if name == "npm":
            return _npm_has_test_script(repo_abs)
        return any(_is_file(repo_abs, b) for b in build_files)
    if name == "gradle":
        return any(_is_file(repo_abs, b) for b in ("gradlew", "build.gradle", "build.gradle.kts"))
    if name == "maven":
        return any(_is_file(repo_abs, b) for b in ("mvnw", "pom.xml"))
    if name == "npm":
        return _npm_has_test_script(repo_abs)
    return False


def _norm_gradle_path(raw):
    cleaned = raw.strip().replace("/", ":").strip(":")
    segs = [s for s in cleaned.split(":") if s]
    if not segs or any(not GRADLE_SEGMENT_RE.match(s) for s in segs):
        return None
    return ":" + ":".join(segs)


SETTINGS_EVENT_RE = re.compile(
    r"\binclude\s*(?:\(([^)]*)\)|([^\n;]+))"
    r"|\bproject\s*\(\s*['\"]([^'\"]+)['\"]\s*\)\s*(?:\.\s*name\s*=|\{\s*name\s*=)\s*([^;\n}]+)")


def _gradle_module_names(repo_abs):
    nodes = [{"name": "", "parent": None}]
    index = {}
    certain = True

    def path_of(nid):
        parts = []
        cur = nid
        while cur and cur != 0:
            parts.append(nodes[cur]["name"])
            cur = nodes[cur]["parent"]
        return ":" + ":".join(reversed(parts))

    def ensure_child(parent_id, seg):
        nonlocal certain
        nid = index.get((parent_id, seg))
        if nid is not None:
            return nid
        new_id = len(nodes)
        nodes.append({"name": seg, "parent": parent_id})
        index[(parent_id, seg)] = new_id
        return new_id

    texts = []
    for sname in ("settings.gradle", "settings.gradle.kts"):
        if _is_file(repo_abs, sname):
            texts.append(_read_text_file(os.path.join(repo_abs, sname)))
    for text in texts:
        for m in SETTINGS_EVENT_RE.finditer(text):
            if m.group(1) is not None or m.group(2) is not None:
                args = m.group(1) if m.group(1) is not None else m.group(2)
                quoted = re.findall(r"['\"]([^'\"]+)['\"]", args)
                rest = re.sub(r"['\"][^'\"]*['\"]", "", args)
                if not quoted or rest.strip(" \t\r\n,"):
                    certain = False
                    continue
                for q in quoted:
                    norm = _norm_gradle_path(q)
                    if norm is None:
                        certain = False
                        continue
                    parent = 0
                    for seg in norm.strip(":").split(":"):
                        parent = ensure_child(parent, seg)
            else:
                target = _norm_gradle_path(m.group(3))
                qm = re.fullmatch(r"['\"]([^'\"]+)['\"]", m.group(4).strip())
                if target is None or qm is None or not GRADLE_SEGMENT_RE.match(qm.group(1)):
                    certain = False
                    continue
                new_name = qm.group(1)
                matches = [nid for nid in range(1, len(nodes)) if path_of(nid) == target]
                if len(matches) != 1:
                    certain = False
                    continue
                nid = matches[0]
                parent = nodes[nid]["parent"]
                old_name = nodes[nid]["name"]
                existing = index.get((parent, new_name))
                if existing is not None and existing != nid:
                    certain = False
                    continue
                index.pop((parent, old_name), None)
                nodes[nid]["name"] = new_name
                index[(parent, new_name)] = nid

    names = {path_of(nid).lstrip(":") for nid in range(1, len(nodes))}
    return names, certain


def valid_module_param(repo_abs, template_name, raw_params):
    params = raw_params if isinstance(raw_params, dict) else {}
    raw_module = params.get("module")
    if raw_module is None:
        return None, True
    if not isinstance(raw_module, str) or not MODULE_PARAM_RE.match(raw_module.strip()):
        return None, False
    module = raw_module.strip().strip(":")
    if not module or module.startswith(".") or ".." in module:
        return None, False
    if template_name == "gradle":
        if not (_is_file(repo_abs, "settings.gradle") or _is_file(repo_abs, "settings.gradle.kts")):
            return None, False
        known, certain = _gradle_module_names(repo_abs)
        canonical = module.replace("/", ":")
        if not certain or canonical not in known:
            return None, False
        return canonical, True
    return module, True


def choose_template_for_repo(repo_abs, templates, model_template=None, model_params=None):
    ci_text = ""
    for rel in (".gitlab-ci.yml", ".github/workflows/ci.yml", ".github/workflows/build.yml",
                "AGENTS.md", "Makefile"):
        p = os.path.join(repo_abs, rel)
        if os.path.isfile(p) and not os.path.islink(p):
            try:
                with open(p, encoding="utf-8") as fh:
                    ci_text += "\n" + fh.read()[:200000]
            except OSError:
                pass
    wf_dir = os.path.join(repo_abs, ".github", "workflows")
    if os.path.isdir(wf_dir):
        for fn in sorted(os.listdir(wf_dir))[:10]:
            if fn.endswith((".yml", ".yaml")):
                full = os.path.join(wf_dir, fn)
                if not os.path.isfile(full) or os.path.islink(full):
                    continue
                try:
                    with open(full, encoding="utf-8") as fh:
                        ci_text += "\n" + fh.read()[:200000]
                except OSError:
                    pass
    markers = {"gradle": ("gradlew", "gradle"), "maven": ("mvnw", "mvn "), "go": ("go test",),
               "cargo": ("cargo test", "cargo "), "npm": ("npm test", "npm run test"),
               "python_pytest": ("pytest",), "python": ("unittest", "python -m unittest")}

    def scored(name):
        score = 1
        for marker in markers.get(name, ()):
            if marker in ci_text:
                score += 4
                break
        return score

    candidates = [name for name, spec in templates.items()
                  if template_matches_repo(name, spec, repo_abs)]
    if model_template and model_template in candidates:
        return model_template
    if not candidates:
        return None
    order = ["gradle", "maven", "go", "cargo", "npm", "python_pytest", "python"]
    candidates.sort(key=lambda n: (-scored(n), order.index(n) if n in order else len(order), n))
    return candidates[0]


def render_template_check(repo_rel, name, spec, params, repo_abs):
    if forbidden_argv(spec.get("argv") or []):
        return None
    argv = list(spec["argv"])
    module, module_ok = valid_module_param(repo_abs, name, params)
    if module and module_ok and spec.get("module_argv"):
        module_argv = spec["module_argv"]
        if not forbidden_argv(module_argv):
            argv = [part.replace("{module}", module) for part in module_argv]
    if argv and argv[0] == "./gradlew" and not _is_file(repo_abs, "gradlew"):
        argv[0] = "gradle"
    if argv and argv[0] == "./mvnw" and not _is_file(repo_abs, "mvnw"):
        argv[0] = "mvn"
    if forbidden_argv(argv) or any("{module}" in part for part in argv):
        return None
    cwd = spec.get("cwd", ".")
    if os.path.isabs(cwd) or os.path.normpath(cwd).startswith(".."):
        return None
    safe_repo = re.sub(r"[^A-Za-z0-9]+", "-", repo_rel).strip("-")[:18] or "repo"
    safe_name = re.sub(r"[^a-z0-9]+", "-", name.lower()).strip("-")[:14]
    digest = hashlib.sha256(f"{repo_rel}|{name}|{module or ''}".encode("utf-8")).hexdigest()[:8]
    check_id = f"gen-{safe_repo}-{safe_name}-{digest}"[:64]
    check = {"id": check_id, "command": argv, "repo": repo_rel, "cwd": cwd,
             "timeout_seconds": int(spec.get("timeout_seconds", 600)),
             "max_calls": int(spec.get("max_calls", 60)),
             "external_call": False, "generated": True, "check_template": name}
    if spec.get("env"):
        check["env"] = copy.deepcopy(spec["env"])
    return check


WORKSPACE_CHECK_REPO_VALUES = (None, "", "<workspace>", ".")


CHECK_PARAM_FORBIDDEN_KEYS = {"command", "argv", "cmd", "script", "exec", "shell"}