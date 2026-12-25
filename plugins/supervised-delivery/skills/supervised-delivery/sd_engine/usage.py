"""Token usage accounting, usage profiles, buckets and path/test classifiers."""

import copy
import difflib
import json
import os
import pwd
import re
import sys

from sd_engine import errors as _m_errors
from sd_engine import files as _m_files
from sd_engine import runtime as _m_runtime
_m_usage = sys.modules[__name__]



def user_state_root(create=False):
    override = os.environ.get("XDG_STATE_HOME")
    if override:
        root = os.path.realpath(os.path.abspath(os.path.expanduser(override)))
    else:
        root = os.path.join(pwd.getpwuid(os.getuid()).pw_dir, ".local", "state")
    root = os.path.join(root, "supervised-delivery")
    if create:
        os.makedirs(root, mode=0o700, exist_ok=True)
    return root


def usage_profile_path(create=False):
    return os.path.join(_m_usage.user_state_root(create), "usage-profiles.json")


def load_usage_profiles():
    if _m_runtime.offline_fake_enabled() and not os.environ.get("XDG_STATE_HOME"):
        return {"version": 1, "roles": {}}
    path = _m_usage.usage_profile_path()
    if not os.path.isfile(path):
        return {"version": 1, "roles": {}}
    if os.path.getsize(path) > _m_runtime.MAX_EVIDENCE_BYTES:
        raise _m_errors.DeliveryError("usage profile exceeds its size limit")
    value = _m_files.load_json(path)
    if not isinstance(value, dict) or value.get("version") != 1 or not isinstance(value.get("roles"), dict):
        raise _m_errors.DeliveryError("usage profile has an invalid structure")
    return value


def record_usage_profile(run_id, intent):
    if _m_runtime.offline_fake_enabled() and not os.environ.get("XDG_STATE_HOME"):
        return
    if not intent.get("paid") or intent.get("status") not in ("completed", "failed"):
        return
    actual = intent.get("actual", {})
    if type(actual.get("total_tokens")) is not int:
        return
    action = intent.get("action")
    if not isinstance(action, str) or not action:
        return
    path = _m_usage.usage_profile_path(create=True)
    with _m_files.FileLock(path + ".lock"):
        profile = _m_usage.load_usage_profiles()
        role = profile["roles"].setdefault(action, {
            "kind": intent.get("kind"), "name": intent.get("name", ""), "samples": []})
        marker = f"{run_id}:{intent.get('intent_id')}"
        sample = {"id": marker, "recorded_at": _m_runtime.utcnow()}
        for key in ("input_tokens", "cached_input_tokens", "uncached_input_tokens",
                    "output_tokens", "total_tokens"):
            value = actual.get(key)
            sample[key] = value if type(value) is int and value >= 0 else None
        role["samples"] = [item for item in role.get("samples", [])
                           if isinstance(item, dict) and item.get("id") != marker]
        role["samples"].append(sample)
        role["samples"] = role["samples"][-_m_runtime.USAGE_PROFILE_SAMPLES:]
        _m_files.atomic_json(path, profile)


def usage_statistics(action):
    role = _m_usage.load_usage_profiles()["roles"].get(action)
    if not isinstance(role, dict):
        return None
    samples = [item for item in role.get("samples", [])
               if isinstance(item, dict) and type(item.get("total_tokens")) is int]
    if not samples:
        return None
    totals = sorted(item["total_tokens"] for item in samples)
    index = max(0, min(len(totals) - 1, (95 * len(totals) + 99) // 100 - 1))
    return {"samples": len(totals), "p95_total_tokens": totals[index],
            "max_total_tokens": totals[-1], "last_total_tokens": samples[-1]["total_tokens"]}


USAGE_BUCKET_TOKEN_KEYS = ("input_tokens", "cached_input_tokens", "uncached_input_tokens",
                           "output_tokens", "total_tokens")


def usage_bucket():
    bucket = {key: 0 for key in _m_usage.USAGE_BUCKET_TOKEN_KEYS}
    bucket.update({"model_calls": 0, "tool_calls": 0, "intents": 0, "unknown_actual": 0})
    return bucket


def accumulate_usage_bucket(bucket, intent):
    if intent.get("status") not in ("completed", "failed"):
        return
    actual = intent.get("actual") or {}
    metrics = intent.get("delegation_metrics") or {}
    bucket["intents"] += 1
    if type(actual.get("total_tokens")) is not int:
        bucket["unknown_actual"] += 1
    for key in _m_usage.USAGE_BUCKET_TOKEN_KEYS:
        value = actual.get(key)
        if type(value) is int and value >= 0:
            bucket[key] += value
    for key in ("model_calls", "tool_calls"):
        value = metrics.get(key)
        if type(value) is int and value >= 0:
            bucket[key] += value


def usage_summary(state):
    intents = []
    totals = {key: 0 for key in ("input_tokens", "cached_input_tokens", "uncached_input_tokens",
                                 "output_tokens", "total_tokens", "model_calls", "tool_calls")}
    by_role = {}
    by_executor = {}
    unknown = 0
    reconciliation_mismatches = []
    for intent in state.get("intents", []):
        if not intent.get("paid"):
            continue
        actual = intent.get("actual") or {}
        kind = intent.get("kind")
        name = intent.get("name", "")
        item = {"intent_id": intent.get("intent_id"), "kind": kind,
                "name": name, "status": intent.get("status"),
                "estimated": copy.deepcopy(intent.get("estimated")), "actual": copy.deepcopy(intent.get("actual")),
                "delegation_metrics": copy.deepcopy(intent.get("delegation_metrics"))}
        intents.append(item)
        metrics = intent.get("delegation_metrics") or {}
        for key in ("model_calls", "tool_calls"):
            if type(metrics.get(key)) is int:
                totals[key] += metrics[key]
        if metrics.get("reconciliation") == "differs":
            reconciliation_mismatches.append(intent.get("intent_id"))
        role_key = "architect" if kind == "architect" else (kind if kind in ("controller", "executor") else f"{kind}:{name}")
        role_bucket = by_role.setdefault(role_key, _m_usage.usage_bucket())
        _m_usage.accumulate_usage_bucket(role_bucket, intent)
        if kind == "executor":
            lane = (intent.get("binding") or {}).get("lane")
            exec_key = f"lane-{lane}" if lane is not None else "executor"
            exec_bucket = by_executor.setdefault(exec_key, _m_usage.usage_bucket())
            exec_bucket["lane"] = lane
            _m_usage.accumulate_usage_bucket(exec_bucket, intent)
        if intent.get("status") not in ("completed", "failed"):
            continue
        if type(actual.get("total_tokens")) is not int:
            unknown += 1
        for key in totals:
            value = actual.get(key)
            if type(value) is int and value >= 0:
                totals[key] += value
    return {"intents": intents, "actual_totals": totals, "by_role": by_role, "by_executor": by_executor,
            "unknown_actual_intents": unknown,
            "reconciliation_mismatches": reconciliation_mismatches,
            "semantics": "raw provider usage; cached input is included in input and total tokens"}


FIXTURE_DIR_NAMES = {"fixtures", "__fixtures__", "testdata", "test-data"}


TEST_DIR_NAMES = {"test", "tests", "__tests__"}


def is_fixture_path(rel):
    parts = [p.lower() for p in str(rel).replace("\\", "/").split("/")[:-1]]
    return any(p in _m_usage.FIXTURE_DIR_NAMES for p in parts)


def is_generated_file_path(rel):
    parts = [p.lower() for p in str(rel).replace("\\", "/").split("/")]
    name = parts[-1]
    return any("generated" in p for p in parts[:-1]) or ".generated." in name or name.endswith((".pb.go", ".g.dart"))


def is_test_file_path(rel):
    p = str(rel).replace("\\", "/")
    parts = p.split("/")
    base = parts[-1]
    low_dirs = [d.lower() for d in parts[:-1]]
    if _m_usage.is_fixture_path(p) or _m_usage.is_generated_file_path(p):
        return False
    if any(d in _m_usage.TEST_DIR_NAMES for d in low_dirs) or ("src" in low_dirs and "test" in low_dirs):
        return True
    return bool((base.startswith("test_") and base.endswith(".py")) or base.endswith("_test.py")
                or base.endswith("_test.go") or base.endswith(("Test.java", "Tests.java", "Test.kt"))
                or re.search(r"\.(test|spec)\.(ts|tsx|js|jsx)$", base))


def _added_text_lines(base_bytes, cur_bytes):
    try:
        b_text = base_bytes.decode("utf-8") if base_bytes else ""
        c_text = cur_bytes.decode("utf-8") if cur_bytes else ""
    except UnicodeDecodeError:
        return 0
    if "\0" in b_text or "\0" in c_text:
        return 0
    b_lines, c_lines = b_text.splitlines(), c_text.splitlines()
    sm = difflib.SequenceMatcher(None, b_lines, c_lines, autojunk=False)
    return sum(j2 - j1 for tag, i1, i2, j1, j2 in sm.get_opcodes() if tag in ("replace", "insert"))


def external_check_usage(path):
    try:
        with open(path, encoding="utf-8") as stream:
            document = json.loads(stream.read())
    except (OSError, UnicodeDecodeError, json.JSONDecodeError):
        return None
    return document.get("usage") if isinstance(document, dict) and isinstance(document.get("usage"), dict) else None
