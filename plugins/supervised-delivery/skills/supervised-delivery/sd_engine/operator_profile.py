"""Operator profile loading, strict validation and floor matching (stdlib only)."""

import copy
import hashlib
import json
import os
import re

from sd_engine import check_templates as sd_check_templates
from sd_engine.errors import ProfileError as ProfileError


SECRET_KEY_RE = re.compile(r"(?:password|passwd|secret|token|api[_-]?key|credential|private[_-]?key)", re.I)


SECRET_VALUE_RE = re.compile(r"(?:sk-[A-Za-z0-9_-]{12,}|bearer\s+\S+)", re.I)


ROLE_ALIASES = {"analyst": "analyst", "discovery": "analyst",
                "architect": "architect",
                "chief": "chief", "controller": "chief",
                "executor": "executor"}


ROLE_KEYS = {"cli", "command", "model", "provider", "effort", "home", "model_alias",
             "service_type", "service_vendor", "service_endpoint", "controller_acceptance_mode"}


REVIEWER_MATCH_KEYS = ROLE_KEYS | {"review_mode"}


KNOWN_CLIS = ("kimi", "codex", "pi")


def profile_path_from_env():
    explicit = os.environ.get("SUPERVISED_DELIVERY_PROFILE")
    if isinstance(explicit, str) and explicit.strip():
        return os.path.realpath(os.path.abspath(os.path.expanduser(explicit))), True
    xdg = os.environ.get("XDG_CONFIG_HOME")
    base = xdg if isinstance(xdg, str) and xdg.strip() else os.path.join("~", ".config")
    return os.path.realpath(os.path.abspath(os.path.expanduser(
        os.path.join(base, "supervised-delivery", "profile.json")))), False


def _check_no_secrets(obj, where="profile"):
    if isinstance(obj, dict):
        for key, value in obj.items():
            if SECRET_KEY_RE.search(str(key)):
                raise ProfileError(f"{where} contains secret-like key: {key}")
            _check_no_secrets(value, where)
    elif isinstance(obj, list):
        for item in obj:
            _check_no_secrets(item, where)
    elif isinstance(obj, str) and SECRET_VALUE_RE.search(obj):
        raise ProfileError(f"{where} contains secret-like value")


def _validate_spec_dict(spec, allowed_keys, label):
    if not isinstance(spec, dict) or set(spec) - allowed_keys:
        raise ProfileError(f"{label} has unsupported keys: "
                           f"{sorted(set(spec) - allowed_keys) if isinstance(spec, dict) else type(spec).__name__}")
    if not (spec.get("model") or spec.get("command") or spec.get("cli")):
        raise ProfileError(f"{label} must specify at least one of model, command or cli")
    if "cli" in spec and spec["cli"] not in KNOWN_CLIS:
        raise ProfileError(f"{label}.cli must be kimi, codex or pi")
    if "command" in spec and (not isinstance(spec["command"], list) or not spec["command"]
                              or any(not isinstance(x, str) or not x.strip() for x in spec["command"])):
        raise ProfileError(f"{label}.command must be a non-empty array of non-empty strings")
    for key in ("model", "provider", "effort", "home", "model_alias"):
        if key in spec and (not isinstance(spec[key], str) or not spec[key].strip()):
            raise ProfileError(f"{label}.{key} must be a non-empty string")


def validate_operator_profile(doc):
    if not isinstance(doc, dict):
        raise ProfileError("operator profile root must be a JSON object")
    if set(doc) - {"version", "roles", "reviewers_by_size", "check_templates"}:
        raise ProfileError(f"operator profile unsupported top-level keys: {sorted(set(doc) - {'version', 'roles', 'reviewers_by_size', 'check_templates'})}")
    if "version" in doc and (type(doc["version"]) is not int or doc["version"] != 1):
        raise ProfileError("operator profile version must be 1 when present")
    roles = doc.get("roles")
    rbs = doc.get("reviewers_by_size")
    cts = doc.get("check_templates")
    if roles is None and rbs is None and cts is None:
        raise ProfileError("operator profile must contain roles, reviewers_by_size and/or check_templates")
    if cts is not None:
        if not isinstance(cts, dict) or not cts:
            raise ProfileError("check_templates must be a non-empty object keyed by template name")
        for name, spec in cts.items():
            if not isinstance(name, str) or not sd_check_templates.TEMPLATE_NAME_RE.match(name):
                raise ProfileError(f"invalid check_templates name: {name!r}")
            sd_check_templates.validate_check_template_spec(spec, f"check_templates.{name}")
    _check_no_secrets(doc)
    if roles is not None:
        if not isinstance(roles, dict) or not roles or set(roles) - set(ROLE_ALIASES):
            raise ProfileError(f"operator profile roles keys must be within {sorted(set(ROLE_ALIASES))}")
        normalized_roles = {}
        for raw_key, spec in roles.items():
            canon = ROLE_ALIASES[raw_key]
            _validate_spec_dict(spec, ROLE_KEYS, f"roles.{raw_key}")
            if canon in normalized_roles and normalized_roles[canon] != spec:
                raise ProfileError(f"conflicting alias entries for role {canon}")
            normalized_roles[canon] = copy.deepcopy(spec)
    if rbs is not None:
        if not isinstance(rbs, dict) or not rbs or set(rbs) - {"S", "M", "L"}:
            raise ProfileError("reviewers_by_size must be an object with keys S, M and/or L")
        for size, items in rbs.items():
            if not isinstance(items, list) or not items:
                raise ProfileError(f"reviewers_by_size.{size} must be a non-empty array")
            for idx, spec in enumerate(items):
                _validate_spec_dict(spec, REVIEWER_MATCH_KEYS, f"reviewers_by_size.{size}[{idx}]")
                if "review_mode" in spec and spec["review_mode"] not in ("interactive", "one_shot"):
                    raise ProfileError(f"reviewers_by_size.{size}[{idx}].review_mode invalid")


def load_operator_profile():
    path, explicit = profile_path_from_env()
    if not os.path.exists(path):
        if explicit:
            raise ProfileError(f"SUPERVISED_DELIVERY_PROFILE file does not exist: {path}")
        return {"path": path, "digest": "no profile", "profile": None, "display": "no profile"}
    if os.path.islink(path) or not os.path.isfile(path):
        raise ProfileError(f"operator profile must be a regular non-symlink file: {path}")
    try:
        with open(path, "rb") as stream:
            raw = stream.read()
    except OSError as exc:
        raise ProfileError(f"operator profile is unreadable: {path}: {exc}") from exc
    try:
        doc = json.loads(raw.decode("utf-8"))
    except (UnicodeDecodeError, ValueError) as exc:
        raise ProfileError(f"operator profile is not valid UTF-8 JSON: {path}") from exc
    try:
        validate_operator_profile(doc)
    except ProfileError as exc:
        raise ProfileError(f"invalid operator profile {path}: {exc}") from exc
    digest = hashlib.sha256(raw).hexdigest()
    return {"path": path, "digest": digest, "profile": doc,
            "display": f"{path} sha256={digest}"}


def profile_summary_info():
    try:
        info = load_operator_profile()
        return {"path": info["path"], "digest": info["digest"], "display": info["display"]}
    except ProfileError as exc:
        path, _ = profile_path_from_env()
        return {"path": path, "digest": "invalid", "display": f"invalid profile: {exc}"}


def cli_of(spec):
    if not isinstance(spec, dict):
        return None
    cli = spec.get("cli")
    if isinstance(cli, str) and cli:
        return cli
    command = spec.get("command") or []
    base = os.path.basename(command[0]) if command else ""
    if base in ("kimi", "codex"):
        return base
    if base in ("pi", "pi-muse"):
        return "pi"
    return None


def _bare_model(spec):
    model = spec.get("model")
    provider = spec.get("provider")
    if isinstance(model, str) and isinstance(provider, str) and provider and model.startswith(provider + "/"):
        return model[len(provider) + 1:]
    return model


def role_matches(spec, matcher):
    if not isinstance(spec, dict) or not isinstance(matcher, dict):
        return False
    for key, want in matcher.items():
        if key == "cli":
            if cli_of(spec) != want:
                return False
        elif key == "command":
            if list(spec.get("command") or []) != list(want):
                return False
        elif key == "model":
            if spec.get("model") != want and _bare_model(spec) != _bare_model({"model": want, "provider": matcher.get("provider")}):
                return False
        elif key == "home":
            have_home = spec.get("home")
            if not isinstance(have_home, str) \
                    or os.path.realpath(os.path.expanduser(have_home)) != os.path.realpath(os.path.expanduser(want)):
                return False
        else:
            if spec.get(key) != want:
                return False
    return True


def reviewer_profile_gaps(reviewers, task_size, profile):
    gaps = []
    table = (profile or {}).get("reviewers_by_size") or {}
    for matcher in table.get(task_size) or []:
        if not any(role_matches(r, matcher) for r in (reviewers or [])):
            gaps.append(f"missing reviewer for {task_size} profile floor matching {json.dumps(matcher, sort_keys=True)}")
    return gaps


ROLE_CONTRACT_MAP = (("analyst", "discovery"), ("architect", "architect"),
                     ("chief", "controller"), ("executor", "executor"))


def role_floor_gaps(contract, profile):
    gaps = []
    roles = (profile or {}).get("roles") or {}
    normalized = {}
    for raw_key, spec in roles.items():
        normalized[ROLE_ALIASES[raw_key]] = spec
    for prof_key, contract_key in ROLE_CONTRACT_MAP:
        if prof_key not in normalized:
            continue
        c_spec = contract.get(contract_key)
        matcher = {k: v for k, v in normalized[prof_key].items() if k in ROLE_KEYS}
        if c_spec is None:
            if prof_key == "analyst" and not contract.get("workspace_root"):
                continue
            if prof_key == "architect" and not contract.get("workspace_root"):
                continue
            gaps.append(f"operator profile requires role {prof_key} but contract has no {contract_key}")
            continue
        if not role_matches(c_spec, matcher):
            gaps.append(f"role {contract_key} does not match operator profile {prof_key} floor "
                        f"{json.dumps(matcher, sort_keys=True)}")
    return gaps


def reviewer_model_warnings(reviewers, executor_spec):
    exec_model = (executor_spec or {}).get("model")
    exec_provider = (executor_spec or {}).get("provider")
    out = []
    for r in reviewers or []:
        if not isinstance(r, dict):
            continue
        if exec_model and r.get("model") == exec_model and (not r.get("provider") or not exec_provider
                                                            or r.get("provider") == exec_provider):
            out.append(f"reviewer {r.get('id')} shares the executor model {r.get('model')} "
                       "(same-model reviewer pass is not cross-model evidence)")
    return out