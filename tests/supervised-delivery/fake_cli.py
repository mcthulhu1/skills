"""Local deterministic CLI doubles for supervised-delivery tests. No model calls."""
import fcntl
import hashlib
import json
import os
import pathlib
import re
import subprocess
import sys
import time
import uuid

if os.environ.get("SUPERVISED_DELIVERY_OFFLINE_FAKE") != "1":
    raise SystemExit("offline fake requires SUPERVISED_DELIVERY_OFFLINE_FAKE=1")

ROLE = sys.argv[1]
ARGS = sys.argv[2:]
LOG_DIR = pathlib.Path(os.environ["FAKE_LOG_DIR"])
LOG_DIR.mkdir(parents=True, exist_ok=True)
COUNT_FILE = LOG_DIR / (ROLE + ".count")
_lock_stream = (LOG_DIR / (ROLE + ".count.lock")).open("a+")
try:
    fcntl.flock(_lock_stream.fileno(), fcntl.LOCK_EX)
    _existing = COUNT_FILE.read_text().strip() if COUNT_FILE.exists() else ""
    COUNT = int(_existing) + 1 if _existing else 1
    COUNT_FILE.write_text(str(COUNT))
    CWD_STR = str(pathlib.Path.cwd())
    CWD_HASH = hashlib.sha256(CWD_STR.encode()).hexdigest()[:16]
    LOCAL_COUNT_FILE = LOG_DIR / f"local-{ROLE}-{CWD_HASH}.count"
    _local_existing = LOCAL_COUNT_FILE.read_text().strip() if LOCAL_COUNT_FILE.exists() else ""
    LOCAL_COUNT = int(_local_existing) + 1 if _local_existing else 1
    LOCAL_COUNT_FILE.write_text(str(LOCAL_COUNT))
    with (LOG_DIR / (ROLE + ".jsonl")).open("a") as stream:
        stream.write(json.dumps({"count": COUNT, "local_count": LOCAL_COUNT, "cwd": CWD_STR,
                                 "pid": os.getpid(), "time": time.time(), "argv": ARGS}) + "\n")
finally:
    fcntl.flock(_lock_stream.fileno(), fcntl.LOCK_UN)
    _lock_stream.close()


def _adapter():
    if "--mode" in ARGS:
        idx = ARGS.index("--mode")
        if idx + 1 < len(ARGS) and ARGS[idx + 1] == "json":
            return "pi"
    if "--output-format" in ARGS:
        return "kimi"
    return "codex"


ADAPTER = _adapter()

_sleep_map = json.loads(os.environ.get("FAKE_CALL_SLEEP_JSON") or "{}").get(ROLE, {})
_sleep_seconds = float(_sleep_map.get(str(COUNT), _sleep_map.get("*", 0)))
if _sleep_seconds > 0:
    (LOG_DIR / f"{ROLE}-{COUNT}-sleeping").touch()
    time.sleep(_sleep_seconds)


def arg_after(flag, default=None):
    if flag in ARGS:
        idx = ARGS.index(flag)
        if idx + 1 < len(ARGS):
            return ARGS[idx + 1]
    return default

CONTROLLER_ID = "01KCONTROLLER000000000000001"
EXECUTOR_ID = "abcdefab-cdef-4abc-8def-abcdefabcdef"


def resolve_prompt_text(text):
    marker = "prompt from the saved file "
    if text.startswith("Read the complete") and marker in text:
        path = text.split(marker, 1)[1].split(" before acting.", 1)[0]
        return pathlib.Path(path).read_text()
    return text


def prompt(text=None):
    if text is None:
        text = ARGS[ARGS.index("-p") + 1]
    return resolve_prompt_text(text)


def pi_prompt_text():
    if "--" in ARGS:
        idx = ARGS.index("--")
        raw = ARGS[idx + 1] if idx + 1 < len(ARGS) else ""
        return resolve_prompt_text(raw)
    return sys.stdin.read()


def state_directory(text):
    marker = "STATE DIRECTORY (read the evidence and logs here):\n"
    return pathlib.Path(text.split(marker, 1)[1].splitlines()[0])


def controller_decision(text):
    if "CURRENT PHASE: plan" in text:
        if os.environ.get("FAKE_PLAN_DECISION_SEQUENCE_JSON"):
            seq = json.loads(os.environ["FAKE_PLAN_DECISION_SEQUENCE_JSON"])
            seq_path = LOG_DIR / "plan-seq.count"
            used = int(seq_path.read_text()) if seq_path.exists() else 0
            seq_path.write_text(str(used + 1))
            return json.loads(json.dumps(seq[min(used, len(seq) - 1)]))
        if os.environ.get("FAKE_PLAN_DECISION_JSON"):
            return json.loads(os.environ["FAKE_PLAN_DECISION_JSON"])
        if os.environ.get("FAKE_PARALLEL_STAGES_JSON"):
            return {"action": "execute", "final": True,
                    "stages": json.loads(os.environ["FAKE_PARALLEL_STAGES_JSON"])}
        first_intermediate = os.environ.get("FAKE_TWO_STAGE") == "1" and COUNT == 1
        if os.environ.get("FAKE_NEEDS_OWNER_PLAN") == "1":
            return {"action": "needs_authorization", "required_action": "Make the exact named paid provider call once."}
        decision = {"action": "execute", "checkpoint": "write-result",
                "instruction": "Write exactly the required content to result.txt and no other path.",
                "final": not first_intermediate,
                "checks": ["directory"] if os.environ.get("FAKE_EMPTY_DIR") == "1" else
                (["content", "generate"] if os.environ.get("FAKE_TWO_CHECKS") == "1" else ["content"]),
                "artifacts": [] if first_intermediate or os.environ.get("FAKE_EMPTY_DIR") == "1"
                or os.environ.get("FAKE_DELETE_RESULT") == "1" else
                (["generated/result.txt"] if os.environ.get("FAKE_NESTED") == "1" else
                 (["result.txt", "second.txt"] if os.environ.get("FAKE_TWO_FILES") == "1" else ["result.txt"]))}
        if os.environ.get("FAKE_REQUIRED_CHANGES") == "1":
            decision["required_changes"] = [{"path": "result.txt", "must_change": True,
                                             "required_strings": ["beta"], "forbidden_strings": ["alpha"]}]
        if os.environ.get("FAKE_MUST_CHANGE_ONLY") == "1":
            decision["required_changes"] = [{"path": "result.txt", "must_change": True}]
        return decision
    state = json.loads((state_directory(text) / "state.json").read_text())
    evidence = json.loads((state_directory(text) / state["current_evidence"]).read_text())
    if os.environ.get("FAKE_NEEDS_OWNER") == "1":
        return {"action": "needs_authorization", "required_action": "Deploy the exact reviewed artifact to the named staging target."}
    if evidence["deterministic_ok"]:
        current = state["checkpoints"][-1]
        done = True if os.environ.get("FAKE_CONTROLLER_DONE_NONFINAL") == "1" else current["final"]
        return {"action": "accept", "done": done}
    if os.environ.get("FAKE_UNSUPPORTED_AVOIDANCE") == "1" or os.environ.get("FAKE_CONTROLLER_FAIL_EVALUATE") == "1":
        return {"action": "fail", "reason": "Unsupported avoidance with zero mandatory diff; do not resume this executor."}
    return {"action": "reject",
            "correction": "Read checkpoints evidence and its logs. Make the mandatory edit, remove the reported failure, and rerun the check."}


def _label_line(text, label):
    if label in text:
        return text.split(label, 1)[1].splitlines()[0].strip()
    return ""


_SEQ_CACHE = {}


def sequence_action(text):
    key = (str(COUNT), os.getpid(), text[:80])
    if key in _SEQ_CACHE:
        return _SEQ_CACHE[key]
    raw = os.environ.get("FAKE_REVIEWER_SEQUENCE_JSON")
    if not raw:
        return None
    seq = json.loads(raw)
    match = re.search(r"/reviews/([^/\s]+)-turn-\d+", text)
    rid = match.group(1) if match else "reviewer"
    items = seq.get(rid, []) if isinstance(seq, dict) else seq
    counter_path = LOG_DIR / f"seq-{rid}.count"
    used = int(counter_path.read_text()) if counter_path.exists() else 0
    counter_path.write_text(str(used + 1))
    action = items[used] if used < len(items) else (items[-1] if items else None)
    _SEQ_CACHE[key] = action
    return action


def allowed_refs_from_prompt(text):
    marker = "ALLOWED OBSERVATION REFERENCES (copy observation.reference verbatim from this JSON array):"
    if marker not in text:
        return []
    tail = text.split(marker, 1)[1]
    for line in tail.splitlines():
        if line.strip().startswith("["):
            return json.loads(line.strip())
    return []


def make_reviewer_verdict(text):
    match = re.search(r"Checkpoint: .*?\(number (\d+)\), attempt (\d+)", text)
    if match:
        checkpoint, attempt = int(match.group(1)), int(match.group(2))
    else:
        try:
            checkpoint = int(_label_line(text, "Checkpoint number: "))
        except ValueError:
            checkpoint = 0
        try:
            attempt = int(_label_line(text, "Attempt: "))
        except ValueError:
            attempt = 0
    evidence_hash = _label_line(text, "Evidence SHA-256: ")
    if not evidence_hash:
        hash_match = re.search(r"SHA-256 ([0-9a-f]{64})", text)
        evidence_hash = hash_match.group(1) if hash_match else ""
    evidence_path_text = _label_line(text, "Evidence JSON: ").split(" (SHA-256", 1)[0].strip()
    if not evidence_path_text:
        path_match = re.search(r"Evidence reference \(path ([^,]+),", text) \
            or re.search(r"Evidence JSON: (\S+)", text)
        if path_match:
            evidence_path_text = path_match.group(1)
    if os.environ.get("FAKE_REVIEWER_TAMPER_INPUT") == "1" and evidence_path_text:
        evidence_path = pathlib.Path(evidence_path_text)
        changed = json.loads(evidence_path.read_text())
        changed["checks"][0]["exit_code"] = 1
        evidence_path.write_text(json.dumps(changed))
    if os.environ.get("FAKE_REVIEWER_BUNDLE_WRITE") == "1":
        bundle_path = pathlib.Path(_label_line(text, "Review bundle: "))
        bundle = json.loads(bundle_path.read_text())
        bundle["tree_sha256"] = "tampered-bundle"
        bundle_path.write_text(json.dumps(bundle))
    if os.environ.get("FAKE_REVIEWER_ORIGINAL_WRITE") == "1" or os.environ.get("FAKE_REVIEWER_EVIDENCE_WRITE") == "1":
        state_dir = pathlib.Path(_label_line(text, "Run state directory: "))
        if os.environ.get("FAKE_REVIEWER_ORIGINAL_WRITE") == "1":
            original = json.loads(state_dir.joinpath("contract.json").read_text())["repository"]
            pathlib.Path(original, "reviewer-original.txt").write_text("rejected\n")
        else:
            pathlib.Path(evidence_path_text).write_text("{}\n")
    rejected = os.environ.get("FAKE_REVIEWER_FAIL_ONCE") == "1" and COUNT == 1
    rejected = rejected or (os.environ.get("FAKE_REVIEWER_REJECT_ONCE_CLEAN") == "1" and COUNT == 1)
    rejected = rejected or os.environ.get("FAKE_REVIEWER_MODE") == "reject-zero"
    summary = "actual evidence rejected" if rejected else "actual diff and evidence satisfy the requirement"
    if os.environ.get("FAKE_REVIEWER_BEARER") == "1":
        summary = "Bearer synthetic-marker"
    if os.environ.get("FAKE_EMPTY_DIR") == "1":
        reference = "check:directory"
    else:
        reference = "check:content"
        if evidence_path_text:
            try:
                ev = json.loads(pathlib.Path(evidence_path_text).read_text())
                checks = ev.get("checks") or []
                if checks and checks[0].get("id"):
                    reference = "check:" + str(checks[0]["id"])
            except Exception:
                reference = "check:content"
    action = sequence_action(text)
    if action == "pass":
        rejected = False
    elif action == "reject":
        rejected = True
    v2 = "ALLOWED OBSERVATION REFERENCES" in text
    allowed_refs = allowed_refs_from_prompt(text)
    force_ref = os.environ.get("FAKE_REVIEWER_FORCE_REF")
    if force_ref:
        reference = force_ref
    elif allowed_refs and reference not in allowed_refs:
        reference = next((item for item in allowed_refs if item.startswith("check:")), allowed_refs[0])
    if v2 and action == "needs_evidence":
        return {"checkpoint": checkpoint, "attempt": attempt, "evidence_sha256": evidence_hash,
                "verdict": "needs_evidence", "summary": "need full context file to verify spec row",
                "findings": [], "notes": [],
                "missing_evidence": [{"path": "context-needed.txt", "reason": "not included in review packet"}],
                "observations": []}
    finding_text = "result.txt: evidence does not satisfy the requirement"
    findings = ([{"id": "f1", "severity": "P1", "spec_ref": "M1", "file": "result.txt:1",
                  "scenario": "check result.txt", "expected": "done\\n", "actual": "wrong content",
                  "minimal_fix": "write done to result.txt"}] if rejected else []) if v2 \
        else ([finding_text] if rejected else [])
    verdict = {"checkpoint": checkpoint, "attempt": attempt, "evidence_sha256": evidence_hash,
               "verdict": "reject" if rejected else "pass", "summary": summary,
               "findings": findings,
               "observations": [{"reference": reference,
                                 "detail": "selected check exited zero on the reviewed tree"}]}
    if v2:
        verdict["notes"] = []
        verdict["missing_evidence"] = []
    if action == "p2_only_pass" and v2:
        verdict["verdict"] = "pass"
        verdict["findings"] = [{"id": "minor1", "severity": "P2", "spec_ref": "M1", "file": "result.txt:1",
                               "scenario": "minor style", "expected": "tidy", "actual": "minor",
                               "minimal_fix": "optional tidy"}]
    if action == "reject3":
        verdict["verdict"] = "reject"
        verdict["summary"] = "three confirmed blocking defects"
        if v2:
            verdict["findings"] = [
                {"id": fid, "severity": "P1", "spec_ref": "M1", "file": "result.txt:1",
                 "scenario": "scenario", "expected": f"expected-{token}", "actual": f"actual-{token}",
                 "minimal_fix": f"fix-{token}"}
                for fid, token in (("f1", "one"), ("f2", "two"), ("f3", "three"))
            ]
        else:
            verdict["findings"] = ["fix-one result.txt", "fix-two result.txt", "fix-three result.txt"]
    if action == "pass_with_p1" and v2:
        verdict["verdict"] = "pass"
        verdict["findings"] = [{"id": "bad1", "severity": "P1", "spec_ref": "M1", "file": "result.txt:1",
                               "scenario": "input", "expected": "done", "actual": "wrong",
                               "minimal_fix": "fix"}]
    lock_base = {"severity": "P1", "spec_ref": "M1", "file": "result.txt:1",
                 "scenario": "scenario", "expected": "expected", "actual": "actual",
                 "minimal_fix": "minimal fix"}
    if action == "lock_new_p1":
        verdict["verdict"] = "reject"
        verdict["summary"] = "new P1 outside delta findings"
        verdict["findings"] = [dict(lock_base, id="new-late-1")]
    if action == "lock_bad_prior":
        verdict["verdict"] = "reject"
        verdict["summary"] = "prior open with unknown id"
        verdict["findings"] = [dict(lock_base, id="not-an-open-id", kind="prior_open")]
    if action == "lock_bad_caused_by":
        verdict["verdict"] = "reject"
        verdict["summary"] = "regression with out-of-delta caused_by"
        verdict["findings"] = [dict(lock_base, id="reg-1", kind="fix_regression",
                                    caused_by="not-in-delta.txt:1")]
    if isinstance(action, dict) and v2:
        verdict.update(json.loads(json.dumps(action)))
    if v2 and verdict["verdict"] == "reject" and verdict["findings"] \
            and isinstance(verdict["findings"][0], dict) and not verdict["findings"][0].get("kind") \
            and os.environ.get("FAKE_REVIEWER_EXACT") != "1" \
            and not (isinstance(action, str) and action.startswith("lock_")):
        marker = '"open_findings"'
        if marker in text:
            tail = text.split(marker, 1)[1]
            lb = tail.find("[")
            if lb >= 0:
                try:
                    open_items, _ = json.JSONDecoder().raw_decode(tail[lb:])
                except ValueError:
                    open_items = []
                if isinstance(open_items, list) and open_items and isinstance(open_items[0], dict) \
                        and open_items[0].get("id"):
                    verdict["findings"][0]["kind"] = "prior_open"
                    verdict["findings"][0]["id"] = open_items[0]["id"]
    if os.environ.get("FAKE_REVIEWER_NUMERIC") == "1":
        verdict["summary"] = "value=123456"
    if os.environ.get("FAKE_REVIEWER_FILE_OVERRIDE") and verdict["findings"]:
        if isinstance(verdict["findings"][0], dict):
            verdict["findings"][0]["file"] = os.environ["FAKE_REVIEWER_FILE_OVERRIDE"]
    if os.environ.get("FAKE_REVIEWER_PRODUCT_WRITE"):
        pathlib.Path(os.environ["FAKE_REVIEWER_PRODUCT_WRITE"]).write_text("reviewer unauthorized write\n")
    if os.environ.get("FAKE_REVIEWER_PRODUCT_WRITE_ONCE") and COUNT == 1:
        pathlib.Path(os.environ["FAKE_REVIEWER_PRODUCT_WRITE_ONCE"]).write_text("reviewer unauthorized write once\n")
    if action == "extra_key":
        verdict["extra"] = True
    if action == "invalid_ref":
        verdict["observations"][0]["reference"] = "file:no-such-file-xyz"
    elif os.environ.get("FAKE_REVIEWER_MODE") == "invalid-ref":
        verdict["observations"][0]["reference"] = ["not", "a", "string"]
    return verdict


def render_reviewer_text(text, verdict):
    mode = os.environ.get("FAKE_REVIEWER_MODE")
    if mode == "invalid-object":
        return "{}"
    if mode == "empty":
        return ""
    action = sequence_action(text)
    if action == "bad_json":
        return "THIS IS NOT JSON"
    if action == "insufficient_plain":
        return "insufficient_evidence: full content of context-needed.txt is required"
    if action == "insufficient_secret":
        return "insufficient_evidence: need credential sk-liveCanaryCred9876543210XYZ"
    return json.dumps(verdict)


def _target_content(text):
    m = re.search(r"CONTENT=([^\s]+)", text)
    if m:
        value = m.group(1).strip("`\"'").replace("\\n", "\n")
        return value if value.endswith("\n") else value + "\n"
    return "done\n"


def write_lane_target(text):
    m = re.search(r"TARGET_FILE=([^\s]+)", text)
    if not m:
        return False
    target_name = m.group(1).strip("`\"',;:")
    target = pathlib.Path(target_name)
    if str(target.parent) not in (".", ""):
        target.parent.mkdir(parents=True, exist_ok=True)
    target.write_text(_target_content(text))
    return True


def write_extra_counter_file():
    path = os.environ.get("FAKE_EXECUTOR_COUNTER_FILE")
    if path:
        pathlib.Path(path).write_text(f"turn-{COUNT}\n")


def write_executor_target_default(text):
    files_raw = os.environ.get("FAKE_EXECUTOR_FILES_JSON")
    if files_raw:
        for rel, contents in json.loads(files_raw).items():
            seq = contents if isinstance(contents, list) else [contents]
            content = seq[min(LOCAL_COUNT - 1, len(seq) - 1)]
            target = pathlib.Path(rel)
            if str(target.parent) not in (".", ""):
                target.parent.mkdir(parents=True, exist_ok=True)
            target.write_text(content)
        return
    script_raw = os.environ.get("FAKE_WS_SCRIPT_JSON")
    if script_raw:
        script = json.loads(script_raw)
        spec = script.get(str(pathlib.Path.cwd())) or script.get(pathlib.Path.cwd().name)
        if spec is not None:
            turns = spec["turns"] if isinstance(spec, dict) else spec
            files = turns[min(LOCAL_COUNT - 1, len(turns) - 1)]
            for rel, content in (files.get("write") or {}).items():
                target = pathlib.Path(rel)
                if str(target.parent) not in (".", ""):
                    target.parent.mkdir(parents=True, exist_ok=True)
                target.write_text(content)
            for rel in files.get("delete") or []:
                target = pathlib.Path(rel)
                if target.exists():
                    target.unlink()
            for cmd in files.get("run") or []:
                subprocess.run(cmd, check=True)
            return
    if os.environ.get("FAKE_EMPTY_DIR") == "1":
        pathlib.Path("generated").mkdir(mode=int(os.environ.get("FAKE_EMPTY_DIR_MODE", "700"), 8), exist_ok=True)
        return
    if write_lane_target(text):
        return
    if os.environ.get("FAKE_NESTED") == "1":
        pathlib.Path("generated").mkdir(mode=0o755, exist_ok=True)
        pathlib.Path("generated", "result.txt").write_text("done\n")
        return
    if os.environ.get("FAKE_EXECUTOR_MODE") == "unauthorized-write":
        pathlib.Path("forbidden.txt").write_text("not allowed\n")
        return
    target = pathlib.Path("result.txt")
    if os.environ.get("FAKE_UNSUPPORTED_AVOIDANCE") == "1":
        pass
    elif os.environ.get("FAKE_REQUIRED_CHANGES") == "1":
        target.write_text("beta\n" if COUNT > 1 or os.environ.get("FAKE_START_CORRECT") == "1" else "alpha\n")
    elif os.environ.get("FAKE_START_CORRECT") == "1":
        target.write_text("done\n")
    elif not target.exists() or target.read_text() != "done\n":
        target.write_text("wrong\n" if COUNT == 1 else "done\n")
    if os.environ.get("FAKE_TWO_FILES") == "1":
        pathlib.Path("second.txt").write_text("done\n")
    if os.environ.get("FAKE_EXECUTOR_MODE") == "delete-result" and target.exists():
        target.unlink()


def lane_sleep(sid):
    raw = os.environ.get("FAKE_LANE_SLEEP")
    if not raw:
        return
    (LOG_DIR / f"lane-start-{sid}.json").write_text(json.dumps({"t": time.time(), "session_id": sid}) + "\n")
    extra_base = f"lane-ws-{CWD_HASH}-{LOCAL_COUNT}"
    (LOG_DIR / f"{extra_base}-start.json").write_text(
        json.dumps({"t": time.time(), "session_id": sid, "cwd": CWD_STR, "local_count": LOCAL_COUNT}) + "\n")
    time.sleep(float(raw))
    (LOG_DIR / f"{extra_base}-end.json").write_text(
        json.dumps({"t": time.time(), "session_id": sid, "cwd": CWD_STR, "local_count": LOCAL_COUNT}) + "\n")
    (LOG_DIR / f"lane-end-{sid}.json").write_text(json.dumps({"t": time.time(), "session_id": sid}) + "\n")


def write_pi_session(session_dir_text, sid_arg, provider, model, thinking, final_text):
    mode = os.environ.get("FAKE_PI_MODE", "")
    effective_sid = sid_arg
    if mode == "wrong-session":
        effective_sid = "99999999-9999-4999-8999-999999999999"
    wrong_thinking = "low" if thinking != "low" else "high"
    thinking_msg = wrong_thinking if mode == "wrong-effort" else thinking
    stop_reason = "error" if mode == "error-stop" else "stop"
    message = {"role": "assistant", "provider": provider, "model": model,
               "thinkingLevel": thinking_msg, "stopReason": stop_reason,
               "usage": {"input": 10, "output": 2, "cacheRead": 0, "cacheWrite": 0, "totalTokens": 12},
               "content": [{"type": "text", "text": final_text}]}
    header = {"type": "session", "version": 3, "id": effective_sid,
              "timestamp": "2026-12-23T00:00:00.000Z", "cwd": str(pathlib.Path.cwd())}
    entries = [
        {"type": "model_change", "id": "m" + uuid.uuid4().hex[:8], "provider": provider, "modelId": model},
        {"type": "thinking_level_change", "id": "t" + uuid.uuid4().hex[:8], "thinkingLevel": thinking_msg},
        {"type": "message", "id": "a" + uuid.uuid4().hex[:8], "message": message},
    ]
    session_dir = pathlib.Path(session_dir_text)
    session_dir.mkdir(parents=True, exist_ok=True)
    path = session_dir / f"session_{effective_sid}.jsonl"
    exists = path.exists() and path.stat().st_size > 0
    with path.open("a") as stream:
        if not exists:
            stream.write(json.dumps(header) + "\n")
        for entry in entries:
            stream.write(json.dumps(entry) + "\n")
    return effective_sid, header, message


def run_fake_pi(final_text, sid_arg=None):
    provider = arg_after("--provider", "opencode-go")
    model = arg_after("--model", "muse-ember-1.1")
    thinking = arg_after("--thinking", "max")
    session_dir = arg_after("--session-dir", str(LOG_DIR / "pi-sessions" / ROLE))
    sid = sid_arg or arg_after("--session-id") or str(uuid.uuid4())
    _effective, header, message = write_pi_session(session_dir, sid, provider, model, thinking, final_text)
    print(json.dumps(header), flush=True)
    print(json.dumps({"type": "agent_start"}), flush=True)
    print(json.dumps({"type": "message_end", "message": message}), flush=True)
    print(json.dumps({"type": "agent_end", "messages": [message]}), flush=True)
    if os.environ.get("FAKE_PI_MODE") != "no-settle":
        print(json.dumps({"type": "agent_settled", "aborted": False}), flush=True)
    return 1 if os.environ.get("FAKE_PI_MODE") == "error-stop" else 0


def final_executor_message(default_text="stage finished"):
    script_raw = os.environ.get("FAKE_WS_SCRIPT_JSON")
    if script_raw:
        script = json.loads(script_raw)
        spec = script.get(str(pathlib.Path.cwd())) or script.get(pathlib.Path.cwd().name)
        if isinstance(spec, dict) and spec.get("final_text"):
            ft = spec["final_text"]
            if isinstance(ft, list):
                return default_text + "\n" + ft[min(LOCAL_COUNT - 1, len(ft) - 1)]
            return default_text + "\n" + ft
    extra = os.environ.get("FAKE_EXECUTOR_FINAL_TEXT")
    if extra:
        return extra
    extra_lines = os.environ.get("FAKE_EXECUTOR_FINAL_EXTRA_LINES")
    if extra_lines:
        return default_text + "\n" + extra_lines
    return default_text


def write_codex_rollout_fake(session, model="gpt-6.3-astra", effort="medium", provider="openai"):
    if os.environ.get("FAKE_ROLLOUT_MODE") == "missing":
        return
    rollout = pathlib.Path(os.environ["CODEX_HOME"]) / "sessions" / "2026" / "12" / "11"
    rollout.mkdir(parents=True, exist_ok=True)
    metadata = {"id": session, "cwd": str(pathlib.Path.cwd()), "source": "exec", "originator": "codex_exec",
                "model": model, "model_provider": provider, "model_reasoning_effort": effort}
    context = {"model": model, "model_provider": provider, "model_reasoning_effort": effort}
    identity = rollout_identity(metadata, context)
    rollout.joinpath("rollout-2026-12-11T00-00-00-" + session + ".jsonl").write_text(identity)


def _line_after(text, marker):
    if marker not in text:
        return None
    rest = text.split(marker, 1)[1]
    for line in rest.splitlines():
        if line.strip():
            return line.strip()
    return None


def run_fake_discovery(text):
    lane_id = _line_after(text, "ANALYST LANE ID:")
    share_line = _line_after(text, "ANALYST LANE SHARE:")
    is_lane = bool(lane_id and share_line)
    share = json.loads(share_line) if is_lane else []
    lane_used = 0
    if is_lane:
        counter = LOG_DIR / f"lane-{lane_id}-seq.count"
        lane_used = int(counter.read_text()) if counter.exists() else 0
        counter.write_text(str(lane_used + 1))
    sleep_env = os.environ.get("FAKE_DISCOVERY_SLEEP_JSON")
    if sleep_env and is_lane:
        seconds = float(json.loads(sleep_env).get(lane_id, 0))
        if seconds > 0:
            time.sleep(seconds)
    elif os.environ.get("FAKE_DISCOVERY_SLEEP_SECONDS"):
        time.sleep(float(os.environ["FAKE_DISCOVERY_SLEEP_SECONDS"]))
    if is_lane and os.environ.get("FAKE_DISCOVERY_FAIL_LANES_ONCE") and lane_used == 0:
        fail_lanes = {x.strip() for x in os.environ["FAKE_DISCOVERY_FAIL_LANES_ONCE"].split(",") if x.strip()}
        if lane_id in fail_lanes:
            sys.stderr.write(f"fake forced failure for {lane_id}\n")
            sys.exit(7)

    raw_seq = os.environ.get("FAKE_DISCOVERY_SEQUENCE_JSON")
    payload = None
    by_lane = os.environ.get("FAKE_DISCOVERY_BY_LANE_JSON")
    if is_lane and by_lane:
        lane_map = json.loads(by_lane)
        if lane_id in lane_map:
            entry = lane_map[lane_id]
            chosen = entry[min(lane_used, len(entry) - 1)] if isinstance(entry, list) else entry
            payload = chosen if isinstance(chosen, str) else json.dumps(chosen, ensure_ascii=False)
    if payload is None and raw_seq:
        seq = json.loads(raw_seq)
        idx = lane_used if is_lane else (COUNT - 1)
        chosen = seq[min(idx, len(seq) - 1)]
        payload = chosen if isinstance(chosen, str) else json.dumps(chosen, ensure_ascii=False)
    elif payload is None and os.environ.get("FAKE_DISCOVERY_JSON"):
        payload = os.environ["FAKE_DISCOVERY_JSON"]
    elif payload is None:
        if is_lane:
            inv_line = _line_after(text, "INVENTORY REPOS JSON:")
            inv_repos = json.loads(inv_line) if inv_line else []
            checks_line = _line_after(text, "DECLARED CHECKS JSON:")
            declared = json.loads(checks_line) if checks_line else []
            share_set_here = json.loads(share_line) if share_line else []
            drows = []
            for rel in share_set_here:
                if rel not in inv_repos and inv_repos:
                    continue
                row_checks = [c["id"] for c in declared if isinstance(c, dict) and c.get("repo") == rel and c.get("id")]
                if not row_checks and declared:
                    row_checks = [declared[0]["id"]]
                drows.append({"repo": rel, "disposition": "change", "reason": f"{rel} change from spec",
                              "evidence": [{"path": "src/base.txt", "line": 1, "symbol": "base line 1"}],
                              "allowed_writes": ["src/**"], "expected_branch": "feature/DEMO-1",
                              "base_branch": "main", "checks": row_checks, "depends_on": []})
            payload = json.dumps({"summary": f"default lane discovery {lane_id}", "repos": drows, "spec_gaps": []})
        else:
            payload = json.dumps({"summary": "fake discovery default", "repos": [], "spec_gaps": []})
    if os.environ.get("FAKE_DISCOVERY_WRITE_PATH"):
        target = pathlib.Path(os.environ["FAKE_DISCOVERY_WRITE_PATH"])
        target.parent.mkdir(parents=True, exist_ok=True)
        target.write_text("discovery wrote file\n")

    try:
        parsed = json.loads(payload)
    except (ValueError, TypeError):
        parsed = None
    if isinstance(parsed, dict) and is_lane:
        inv_line = _line_after(text, "INVENTORY REPOS JSON:")
        inv_repos = json.loads(inv_line) if inv_line else []

        def match_share(val):
            if not isinstance(val, str):
                return None
            for s in share:
                if val == s or val.endswith("/" + s):
                    return s
            return None

        filtered_rows = []
        for row in parsed.get("repos") or []:
            if not isinstance(row, dict):
                continue
            s = match_share(row.get("repo"))
            if s is not None:
                nr = dict(row, repo=s)
                filtered_rows.append(nr)
            elif row.get("repo") not in inv_repos and not any(
                    isinstance(val, str) and (val == row.get("repo") or val.endswith("/" + str(row.get("repo"))))
                    for val in inv_repos):
                filtered_rows.append(row)
        parsed["repos"] = filtered_rows
        blocks_line = _line_after(text, "SPEC BLOCKS JSON:")
        blocks = json.loads(blocks_line) if blocks_line else []
        block_ids = [b["id"] for b in blocks if isinstance(b, dict) and b.get("id")]
        first_block = block_ids[0] if block_ids else None
        rows_in_share = [r["repo"] for r in filtered_rows if r.get("disposition") == "change"]

        raw_matrix = parsed.get("contract_matrix")
        if raw_matrix is None:
            matrix = []
            for i, rel in enumerate(rows_in_share):
                row = {"id": f"M-{rel}", "repos": [rel], "spec_ref": f"spec-{rel}",
                       "field_case": f"case {rel}", "input_units_null": "null/unit",
                       "formula_guard": "guard", "expected": f"expected {rel}",
                       "test_spec": f"test {rel}"}
                if first_block:
                    row["blocks"] = [first_block]
                else:
                    row["owner_decision"] = "task specification"
                matrix.append(row)
            parsed["contract_matrix"] = matrix
        else:
            kept_matrix = []
            for mrow in raw_matrix:
                if not isinstance(mrow, dict):
                    kept_matrix.append(mrow)
                    continue
                m_repos = mrow.get("repos")
                if not m_repos:
                    kept_matrix.append(mrow)
                    continue
                intersect = [s for s in share if any(match_share(r) == s for r in m_repos)]
                if intersect:
                    kept_matrix.append(dict(mrow, repos=intersect))
                else:
                    has_unknown = any(
                        not any((r == ir or (isinstance(r, str) and r.endswith("/" + ir))) for ir in inv_repos)
                        for r in m_repos if isinstance(r, str)) if m_repos else False
                    if has_unknown:
                        kept_matrix.append(mrow)
            parsed["contract_matrix"] = kept_matrix

        m_ids = [r["id"] for r in parsed["contract_matrix"] if isinstance(r, dict) and r.get("id")]
        gap_list = parsed.get("spec_gaps") or []
        if "spec_block_dispositions" not in parsed:
            disps = []
            for bid in block_ids:
                if m_ids:
                    disps.append({"block_id": bid, "disposition": "matrix", "row_ids": [m_ids[0]]})
                elif gap_list:
                    gid = gap_list[0].get("id") if isinstance(gap_list[0], dict) else None
                    disps.append({"block_id": bid, "disposition": "question", "gap_id": gid or f"{lane_id}-g1"})
                else:
                    disps.append({"block_id": bid, "disposition": "not_applicable",
                                  "reason": "block outside this lane's share"})
            parsed["spec_block_dispositions"] = disps
        if "examples" not in parsed:
            if m_ids and first_block:
                n_ex = 3
                parsed["examples"] = [
                    {"inputs": {"example_index": i + 1, "rule": m_ids[i % len(m_ids)]},
                     "expected": f"expected concrete result {i + 1}",
                     "reasoning": "Apply the spec rule step by step to the given inputs",
                     "spec_block": first_block, "matrix_row": m_ids[i % len(m_ids)]}
                    for i in range(n_ex)
                ]
            else:
                parsed["examples"] = []
        if "cross_lane_notes" not in parsed:
            extra_notes = os.environ.get("FAKE_CROSS_LANE_NOTES_JSON")
            parsed["cross_lane_notes"] = json.loads(extra_notes) if extra_notes else []
        payload = json.dumps(parsed, ensure_ascii=False)
    elif isinstance(parsed, dict) and "contract_matrix" not in parsed:
        matrix = []
        for row in parsed.get("repos") or []:
            if isinstance(row, dict) and row.get("disposition") == "change" and isinstance(row.get("repo"), str):
                rel = row["repo"]
                matrix.append({"id": f"M-{rel}", "repos": [rel], "spec_ref": f"spec-{rel}",
                               "field_case": f"case {rel}", "input_units_null": "null/unit",
                               "formula_guard": "guard", "expected": f"expected {rel}",
                               "test_spec": f"test {rel}"})
        if matrix:
            parsed["contract_matrix"] = matrix
            payload = json.dumps(parsed)
    if ADAPTER == "kimi":
        sid = os.environ.get("FAKE_DISCOVERY_SESSION", "01KFAKEDISCOVERYSESSION000001")
        if is_lane:
            sid = "01K" + hashlib.sha256(f"disc-session-{lane_id}".encode()).hexdigest()[:23].upper()
            sid = os.environ.get(f"FAKE_DISCOVERY_SESSION_{lane_id}", sid)
        wire_model = os.environ.get("FAKE_KIMI_DISCOVERY_MODEL", arg_after("--model", "synthetic-disc-model"))
        provider = os.environ.get("FAKE_KIMI_DISCOVERY_PROVIDER", "moonshot")
        effort = os.environ.get("FAKE_KIMI_DISCOVERY_EFFORT", "high")
        alias = arg_after("--model", wire_model)
        write_kimi_session(sid, wire_model, provider, effort, alias)
        print(json.dumps({"role": "assistant", "content": payload}))
        print(json.dumps({"type": "session.resume_hint", "session_id": sid}))
        return 0
    if ADAPTER == "pi":
        return run_fake_pi(payload, sid_arg=arg_after("--session-id"))
    if is_lane:
        thread = str(uuid.uuid5(uuid.NAMESPACE_URL, f"{lane_id}-{lane_used + 1}-thread"))
    else:
        thread = str(uuid.UUID(int=0xD1500000 + COUNT))
    print(json.dumps({"type": "thread.started", "thread_id": thread}), flush=True)
    print(json.dumps({"type": "turn.completed", "usage": codex_usage()}), flush=True)
    output = ARGS[ARGS.index("--output-last-message") + 1]
    pathlib.Path(output).write_text(payload)
    write_codex_rollout_fake(thread)
    return 0


def write_kimi_session(sid, wire_model, provider, effort, alias, include_usage=True, extra_wire=None):
    home = pathlib.Path(os.environ.get("KIMI_CODE_HOME", str(LOG_DIR / "kimi-home")))
    session = home / "sessions" / "fixture" / ("session_" + sid)
    wire_dir = session / "agents" / "main"
    wire_dir.mkdir(parents=True, exist_ok=True)
    records = [{"session_id": sid, "type": "meta", "model": wire_model, "provider": provider,
                "effort": effort, "modelAlias": alias}]
    if os.environ.get("FAKE_KIMI_WIRE_OLD_QUOTA") == "1":
        records.append({"session_id": sid, "type": "turn.ended", "timestamp": time.time() - 7200,
                        "error": {"code": "provider.api_error", "name": "APIProviderQuotaExhaustedError",
                                  "details": {"statusCode": 429}}})
    if include_usage:
        records.append({"session_id": sid, "type": "usage.record",
                        "usage": {"inputCacheCreation": 1, "inputCacheRead": 2, "inputOther": 3, "output": 4}})
    if extra_wire:
        records.extend(extra_wire)
    wire_dir.joinpath("wire.jsonl").write_text("".join(json.dumps(r) + "\n" for r in records))
    logs = session / "logs"
    logs.mkdir(parents=True, exist_ok=True)
    logs.joinpath("kimi-code.log").write_text(
        "2026-12-23T00:00:00.000Z INFO  llm config  turnStep=0.1 "
        f"provider={provider} model={wire_model} modelAlias={alias} thinkingEffort={effort}\n")


def rollout_usage():
    if os.environ.get("FAKE_CACHED_USAGE") == "1":
        return {"input_tokens": 10, "cached_input_tokens": 6, "output_tokens": 2,
                "reasoning_output_tokens": 1, "total_tokens": 12}
    return {"input_tokens": 1, "cached_input_tokens": 0, "output_tokens": 1,
            "reasoning_output_tokens": 0, "total_tokens": 2}


def rollout_identity(metadata, context):
    identity = json.dumps({"type": "session_meta", "payload": metadata}) + "\n" + \
        json.dumps({"type": "turn_context", "payload": context}) + "\n"
    usage = rollout_usage()
    identity += json.dumps({"type": "event_msg", "payload": {"type": "token_count", "info": {
        "total_token_usage": usage, "last_token_usage": usage, "model_context_window": 1000}}}) + "\n"
    return identity


def codex_usage():
    if os.environ.get("FAKE_CACHED_USAGE") == "1":
        return {"input_tokens": 10, "cached_input_tokens": 6, "output_tokens": 2, "cost_usd": "0.01"}
    return {"input_tokens": 1, "output_tokens": 1, "cost_usd": "0.01"}


def run_fake_architect(text):
    seq_raw = os.environ.get("FAKE_ARCHITECT_SEQUENCE_JSON")
    disp_raw = os.environ.get("FAKE_DISPUTE_ARCHITECT_JSON")
    payload = None
    if disp_raw and "WORKSPACE DISPUTE ARCHITECT TURN" in text:
        seq = json.loads(disp_raw)
        counter = LOG_DIR / "dispute-architect-seq.count"
        used = int(counter.read_text()) if counter.exists() else 0
        counter.write_text(str(used + 1))
        payload = seq[min(used, len(seq) - 1)]
    elif seq_raw:
        seq = json.loads(seq_raw)
        counter = LOG_DIR / "architect-seq.count"
        used = int(counter.read_text()) if counter.exists() else 0
        counter.write_text(str(used + 1))
        payload = seq[min(used, len(seq) - 1)]
    elif "ARCHITECT PHASE0 TURN: independent" in text:
        payload = {"expected_change_repos": [], "consumers": [], "dependency_order": [], "key_rules": []}
    elif "ARCHITECT PHASE0 TURN: review" in text:
        diffs = []
        marker = "REPO DIFFERENCES TO RESOLVE:"
        if marker in text:
            for line in text.split(marker, 1)[1].splitlines():
                if line.strip().startswith("["):
                    diffs = json.loads(line.strip())
                    break
        payload = {
            "decision": "approve", "findings": [], "notes": [],
            "repo_resolutions": [{"repo": r, "kind": "evidence", "evidence": "spec block requires this repo"} for r in diffs],
        }
    else:
        payload = {"decision": "approve", "findings": [], "notes": ["fake architect approve"]}
    body = payload if isinstance(payload, str) else json.dumps(payload)
    if ADAPTER == "kimi":
        sid = arg_after("-S") or os.environ.get("FAKE_KIMI_ARCHITECT_SESSION", "01KFAKEARCHITECTSESSION001")
        model_arg = arg_after("--model", "synthetic-arch-model")
        wire_model = os.environ.get("FAKE_KIMI_ARCHITECT_MODEL", model_arg)
        provider = os.environ.get("FAKE_KIMI_ARCHITECT_PROVIDER", "moonshot")
        effort = os.environ.get("FAKE_KIMI_ARCHITECT_EFFORT", "high")
        alias = os.environ.get("FAKE_KIMI_ARCHITECT_ALIAS", model_arg)
        write_kimi_session(sid, wire_model, provider, effort, alias)
        print(json.dumps({"role": "assistant", "content": body}))
        print(json.dumps({"type": "session.resume_hint", "session_id": sid}))
        return 0
    if ADAPTER == "pi":
        return run_fake_pi(body, sid_arg=arg_after("--session-id"))
    thread = str(uuid.UUID(int=0xA2C40000 + COUNT))
    print(json.dumps({"type": "thread.started", "thread_id": thread}), flush=True)
    print(json.dumps({"type": "turn.completed", "usage": codex_usage()}), flush=True)
    output = ARGS[ARGS.index("--output-last-message") + 1]
    pathlib.Path(output).write_text(body)
    write_codex_rollout_fake(thread)
    return 0


def run_fake_chief(text):
    seq_raw = os.environ.get("FAKE_CHIEF_SEQUENCE_JSON")
    counter = LOG_DIR / "chief-seq.count"
    used = int(counter.read_text()) if counter.exists() else 0
    counter.write_text(str(used + 1))
    payload = None
    if seq_raw:
        seq = json.loads(seq_raw)
        payload = seq[min(used, len(seq) - 1)]
    if payload is None:
        if "PHASE0 OWNER RETURN" in text:
            payload = {"decision": "no_change",
                       "reasons": "Owner comments and answers reviewed; map and matrix already cover them."}
        else:
            digest = None
            for line in text.splitlines():
                if line.startswith("PHASE0 DIGEST: "):
                    digest = line.split(":", 1)[1].strip()
                    break
            payload = {"decision": "accept", "digest": digest,
                       "reasons": "Phase 0 map and matrix cover the task and definition of done.", "risks": []}
    if isinstance(payload, dict):
        payload = dict(payload)
        if payload.get("digest") == "$DIGEST":
            for line in text.splitlines():
                if line.startswith("PHASE0 DIGEST: "):
                    payload["digest"] = line.split(":", 1)[1].strip()
                    break
    body = payload if isinstance(payload, str) else json.dumps(payload, ensure_ascii=False)
    if ADAPTER == "kimi":
        sid = arg_after("-S") or os.environ.get("FAKE_KIMI_CHIEF_SESSION", CONTROLLER_ID)
        model_arg = arg_after("--model", "synthetic-chief-model")
        wire_model = os.environ.get("FAKE_KIMI_CHIEF_MODEL", model_arg)
        provider = os.environ.get("FAKE_KIMI_CHIEF_PROVIDER", "moonshot")
        effort = os.environ.get("FAKE_KIMI_CHIEF_EFFORT", "high")
        alias = os.environ.get("FAKE_KIMI_CHIEF_ALIAS", model_arg)
        write_kimi_session(sid, wire_model, provider, effort, alias)
        print(json.dumps({"role": "assistant", "content": body}))
        print(json.dumps({"type": "session.resume_hint", "session_id": sid}))
        return 0
    if ADAPTER == "pi":
        return run_fake_pi(body, sid_arg=arg_after("--session-id"))
    thread = str(uuid.uuid5(uuid.NAMESPACE_URL, f"chief-{COUNT}"))
    print(json.dumps({"type": "thread.started", "thread_id": thread}), flush=True)
    print(json.dumps({"type": "turn.completed", "usage": codex_usage()}), flush=True)
    output = ARGS[ARGS.index("--output-last-message") + 1]
    pathlib.Path(output).write_text(body)
    write_codex_rollout_fake(thread)
    return 0


def maybe_emit_provider_error():
    raw = os.environ.get("FAKE_PROVIDER_ERRORS_JSON")
    if not raw:
        return
    entries = [e for e in json.loads(raw)
               if e.get("role", ROLE) == ROLE and COUNT in e.get("calls", [e.get("call")])]
    if not entries:
        return
    entry = entries[0]
    kind = entry["kind"]
    out_msg = arg_after("--output-last-message")
    reset_val = entry.get("resets_at", entry.get("reset_at"))
    retry_ms = entry.get("retry_after_ms")

    if ADAPTER == "codex":
        code, msg = {
            "quota": ("usage_limit_reached", "account usage limit reached: usage limit reached"),
            "rate_limit": ("rate_limit_exceeded", "rate limit exceeded, too many requests"),
            "login": ("unauthorized", "401 unauthorized: authentication failed"),
            "outage": ("server_overloaded", "service overloaded, connection to upstream failed"),
        }.get(kind, ("server_overloaded", kind))
        msg = entry.get("message") or msg
        tid = str(uuid.uuid5(uuid.NAMESPACE_URL, f"fake-codex-provider-error-{CWD_HASH}-{COUNT}"))
        if entry.get("continue_success"):
            print(json.dumps({"type": "error", "message": msg}), flush=True)
            return
        write_codex_rollout_fake(tid)
        rollout = pathlib.Path(os.environ["CODEX_HOME"]) / "sessions" / "2026" / "12" / "11"
        payload = {"type": "error", "message": msg}
        if not entry.get("rollout_no_code"):
            payload["codex_error_info"] = code
        if entry.get("rollout_status") is not None:
            payload["status"] = entry.get("rollout_status")
        if reset_val is not None:
            payload["resets_at"] = reset_val
        if retry_ms is not None:
            payload["retry_after_ms"] = retry_ms
        with (rollout / f"rollout-2026-12-11T00-00-00-{tid}.jsonl").open("a", encoding="utf-8") as rstream:
            rstream.write(json.dumps({"type": "event_msg", "payload": payload, "timestamp": time.time()}) + "\n")
        print(json.dumps({"type": "thread.started", "thread_id": tid}), flush=True)
        if entry.get("event_type") == "turn.failed":
            err = dict(payload)
            err.pop("type", None)
            print(json.dumps({"type": "turn.failed", "error": err}), flush=True)
        else:
            print(json.dumps({"type": "error", "message": msg}), flush=True)
        if out_msg:
            pathlib.Path(out_msg).write_text("{}")
        sys.exit(int(entry.get("exit_code", 1)))

    if ADAPTER == "kimi":
        if kind == "quota":
            details = {"statusCode": 429}
            if reset_val is not None:
                details["resets_at"] = reset_val
            err_obj = {"code": "provider.api_error", "name": "APIProviderQuotaExhaustedError",
                       "message": entry.get("message") or "APIProviderQuotaExhaustedError: quota exhausted",
                       "details": details}
            sid = arg_after("-S") or arg_after("--session") or "01K" + uuid.uuid4().hex[:24].upper()
            turn_ended = {"type": "turn.ended", "session_id": sid, "timestamp": time.time(),
                          "outcome": {"type": "failed", "error": err_obj}}
            write_kimi_session(sid, arg_after("--model", "k3.2-flash"), "openai", "max",
                               arg_after("--model", "k3.2-flash"), extra_wire=[turn_ended])
            print(json.dumps({"type": "session.resume_hint", "session_id": sid}), flush=True)
            sys.exit(int(entry.get("exit_code", 1)))
        if kind in ("rate_limit", "login"):
            code = "provider.rate_limit" if kind == "rate_limit" else "provider.auth_error"
            tail = "rate limit exceeded (429)" if kind == "rate_limit" else "401 unauthorized"
            sys.stderr.write(f"error: failed to run prompt: {code}: {entry.get('message') or tail}\n")
            sys.stderr.flush()
            sys.exit(int(entry.get("exit_code", 1)))
        if entry.get("emit_retry") or entry.get("continue_success"):
            print(json.dumps({"role": "meta", "type": "turn.step.retrying", "failed_attempt": 1,
                              "next_attempt": 2, "delay_ms": 1000,
                              "error_name": entry.get("error_name", "TypeError"),
                              "status_code": 502, "error_message": "intermediate transport retry"}), flush=True)
        if entry.get("continue_success"):
            return
        sys.stderr.write("error: failed to run prompt: provider.connection_error: fetch failed\n")
        sys.stderr.flush()
        sys.exit(int(entry.get("exit_code", 1)))

    text = entry.get("message") or {
        "quota": "Monthly usage limit reached",
        "rate_limit": f"{arg_after('--model', 'm')} is temporarily rate-limited upstream. Please retry shortly",
        "outage": "Connection error.: write EPIPE",
        "login": "API error (401): unauthorized",
    }.get(kind, kind)
    msg = {"role": "assistant", "provider": arg_after("--provider", "opencode-go"),
           "model": arg_after("--model", "m"),
           "thinkingLevel": arg_after("--thinking", "max"), "stopReason": "error",
           "errorMessage": text,
           "usage": {"input": 1, "output": 0, "totalTokens": 1}, "content": []}
    sid = arg_after("--session-id") or str(uuid.uuid4())
    header = {"type": "session", "version": 3, "id": sid,
              "timestamp": "2026-12-23T00:00:00.000Z", "cwd": str(pathlib.Path.cwd())}
    print(json.dumps(header), flush=True)
    print(json.dumps({"type": "message_end", "message": msg}), flush=True)
    print(json.dumps({"type": "agent_settled", "aborted": False}), flush=True)
    sys.exit(int(entry.get("exit_code", 1)))


maybe_emit_provider_error()


if ROLE == "architect":
    if ADAPTER == "pi":
        sys.exit(run_fake_architect(pi_prompt_text()))
    elif ADAPTER == "kimi":
        sys.exit(run_fake_architect(prompt()))
    else:
        sys.exit(run_fake_architect(sys.stdin.read()))
elif ROLE == "controller" and ADAPTER == "pi":
    text = pi_prompt_text()
    if "PHASE0 CHIEF TURN" in text:
        sys.exit(run_fake_chief(text))
    decision = controller_decision(text)
    sys.exit(run_fake_pi(json.dumps(decision)))
elif ROLE == "controller":
    text = prompt() if "-p" in ARGS else sys.stdin.read()
    if "PHASE0 CHIEF TURN" in text:
        sys.exit(run_fake_chief(text))
    if os.environ.get("FAKE_CONTROLLER_CONFIG_ERROR") == "1":
        print(json.dumps({"role": "meta", "type": "system.version", "version": "fixture"}))
        print('error: failed to run prompt: Model "k3.1-pro" must define a positive max_context_size in config.toml.',
              file=sys.stderr)
        sys.exit(1)
    if os.environ.get("FAKE_CONTROLLER_WRITE") == "1":
        pathlib.Path("controller.txt").write_text("not allowed\n")
    if os.environ.get("FAKE_CONTROLLER_WRITE_THEN_SLEEP") == "1" and COUNT == 1:
        pathlib.Path("result.txt").write_text("controller violation\n")
        time.sleep(30)
    if os.environ.get("FAKE_CONTROLLER_SLEEP_ONCE") == "1" and COUNT == 2:
        time.sleep(30)
    if os.environ.get("FAKE_ORIGINAL_EDIT") == "1" and COUNT == 2:
        original = json.loads((state_directory(text) / "contract.json").read_text())["repository"]
        (pathlib.Path(original) / "result.txt").write_text("concurrent owner edit\n")
    if COUNT > 1 and os.environ.get("FAKE_CONTROLLER_ACCEPTANCE_FRESH") != "1":
        assert ARGS[:2] == ["-S", CONTROLLER_ID], ARGS
    if os.environ.get("FAKE_CONTROLLER_ACCEPTANCE_FRESH") == "1":
        assert "-S" not in ARGS
        assert "--agent-file" in ARGS
    decision = controller_decision(text)
    print(json.dumps({"role": "assistant", "content": json.dumps(decision)}))
    print(json.dumps({"type": "session.resume_hint", "session_id": CONTROLLER_ID}))
    session = pathlib.Path(os.environ["KIMI_CODE_HOME"]) / "sessions" / "fixture" / ("session_" + CONTROLLER_ID)
    session.mkdir(parents=True, exist_ok=True)
    model = ARGS[ARGS.index("--model") + 1]
    records = [{"type": "metadata", "session_id": CONTROLLER_ID,
                "model": os.environ.get("FAKE_KIMI_UPSTREAM_MODEL", model), "modelAlias": model,
                "provider": "moonshot", "effort": "high"},
               {"type": "usage.record", "session_id": CONTROLLER_ID,
                "usage": {"input_tokens": 1, "output_tokens": 1, "total_tokens": 2, "cost_usd": "0.01"}}]
    wire = session / "agents" / "main"
    wire.mkdir(parents=True, exist_ok=True)
    wire.joinpath("wire.jsonl").write_text("".join(json.dumps(record) + "\n" for record in records))
    logs = session / "logs"
    logs.mkdir(exist_ok=True)
    logs.joinpath("kimi-code.log").write_text(
        "2026-12-15T00:00:00.000Z INFO  llm config  turnStep=0.1 "
        f"provider=moonshot model={records[0]['model']} modelAlias={model} thinkingEffort=high\n")
elif ROLE == "discovery" and ADAPTER == "pi":
    sys.exit(run_fake_discovery(pi_prompt_text()))
elif ROLE == "discovery" and ADAPTER == "kimi":
    sys.exit(run_fake_discovery(prompt()))
elif ROLE == "discovery":
    sys.exit(run_fake_discovery(sys.stdin.read()))
elif ROLE == "executor" and ADAPTER == "pi":
    text = pi_prompt_text()
    sid_arg = arg_after("--session-id") or str(uuid.uuid4())
    lane_sleep(sid_arg)
    write_executor_target_default(text)
    write_extra_counter_file()
    if os.environ.get("FAKE_GIT_WRITE_PATH"):
        target = pathlib.Path(os.environ["FAKE_GIT_WRITE_PATH"])
        target.parent.mkdir(parents=True, exist_ok=True)
        target.write_text("rejected Git metadata write\n")
    failed = os.environ.get("FAKE_EXECUTOR_MODE") == "cli-error" and COUNT == 1
    code = run_fake_pi(final_executor_message(), sid_arg=sid_arg)
    sys.exit(1 if failed else code)
elif ROLE == "executor" and ADAPTER == "kimi":
    text = prompt()
    per_cwd = os.environ.get("FAKE_WS_SESSION_PER_CWD") == "1"
    default_sid = ("01K" + hashlib.sha256(str(pathlib.Path.cwd()).encode()).hexdigest()[:23].upper()) \
        if per_cwd else "01KFAKEEXECUTORSESSION0001"
    sid = os.environ.get("FAKE_KIMI_EXECUTOR_SESSION", default_sid)
    session_done_marker = LOG_DIR / f"session-done-executor-{CWD_HASH}"
    if per_cwd:
        if LOCAL_COUNT == 1:
            assert "-S" not in ARGS, ARGS
        elif session_done_marker.exists():
            assert "-S" in ARGS and ARGS[ARGS.index("-S") + 1] == sid, ARGS
    if os.environ.get("FAKE_EXECUTOR_MODE") == "changed-session" and COUNT > 1 and not per_cwd:
        sid = "01KFAKEEXECUTORSESSION0002"
    lane_sleep(sid)
    write_executor_target_default(text)
    write_extra_counter_file()
    if os.environ.get("FAKE_GIT_WRITE_PATH"):
        target = pathlib.Path(os.environ["FAKE_GIT_WRITE_PATH"])
        target.parent.mkdir(parents=True, exist_ok=True)
        target.write_text("rejected Git metadata write\n")
    wire_model = os.environ.get("FAKE_KIMI_EXECUTOR_MODEL", "k3.2-flash")
    provider = os.environ.get("FAKE_KIMI_EXECUTOR_PROVIDER", "openai")
    effort = os.environ.get("FAKE_KIMI_EXECUTOR_EFFORT", "max")
    alias = arg_after("--model", wire_model)
    write_kimi_session(sid, wire_model, provider, effort, alias,
                       include_usage=os.environ.get("FAKE_EXECUTOR_MODE") != "missing-usage")
    session_done_marker.touch()
    print(json.dumps({"role": "assistant", "content": final_executor_message()}))
    print(json.dumps({"type": "session.resume_hint", "session_id": sid}))
    sys.exit(1 if os.environ.get("FAKE_EXECUTOR_MODE") == "cli-error" and COUNT == 1 else 0)
elif ROLE == "executor":
    per_cwd = os.environ.get("FAKE_WS_SESSION_PER_CWD") == "1"
    session_override = str(uuid.UUID(bytes=hashlib.sha256(str(pathlib.Path.cwd()).encode()).digest()[:16], version=4)) \
        if per_cwd else EXECUTOR_ID
    session_done_marker = LOG_DIR / f"session-done-executor-{CWD_HASH}"
    if per_cwd:
        lane_sleep(session_override)
        if LOCAL_COUNT == 1:
            assert ARGS[0] == "--model", ARGS
        elif session_done_marker.exists():
            assert ARGS[:2] == ["resume", session_override], ARGS
        else:
            assert ARGS[0] == "--model" or ARGS[:2] == ["resume", session_override], ARGS
    elif session_done_marker.exists():
        assert ARGS[:2] == ["resume", session_override] or ARGS[0] == "--model", ARGS
    else:
        assert ARGS[0] == "--model", ARGS
    prompt_text = sys.stdin.read()
    assert prompt_text
    if os.environ.get("FAKE_WS_SCRIPT_JSON") or os.environ.get("FAKE_EXECUTOR_FILES_JSON"):
        write_executor_target_default(prompt_text)
    elif os.environ.get("FAKE_EMPTY_DIR") == "1":
        pathlib.Path("generated").mkdir(mode=int(os.environ.get("FAKE_EMPTY_DIR_MODE", "700"), 8), exist_ok=True)
    elif os.environ.get("FAKE_NESTED") == "1":
        pathlib.Path("generated").mkdir(mode=0o755, exist_ok=True)
        pathlib.Path("generated", "result.txt").write_text("done\n")
    elif os.environ.get("FAKE_EXECUTOR_MODE") == "unauthorized-write":
        pathlib.Path("forbidden.txt").write_text("not allowed\n")
    else:
        target = pathlib.Path("result.txt")
        if os.environ.get("FAKE_UNSUPPORTED_AVOIDANCE") == "1":
            pass
        elif os.environ.get("FAKE_REQUIRED_CHANGES") == "1":
            target.write_text("beta\n" if COUNT > 1 or os.environ.get("FAKE_START_CORRECT") == "1" else "alpha\n")
        elif os.environ.get("FAKE_START_CORRECT") == "1":
            target.write_text("done\n")
        elif not target.exists() or target.read_text() != "done\n":
            target.write_text("wrong\n" if COUNT == 1 else "done\n")
        if os.environ.get("FAKE_TWO_FILES") == "1":
            pathlib.Path("second.txt").write_text("done\n")
        if os.environ.get("FAKE_EXECUTOR_MODE") == "delete-result":
            target.unlink()
        if os.environ.get("FAKE_EXECUTOR_MODE") == "git-add":
            subprocess.run(["git", "add", "result.txt"], check=True)
        if os.environ.get("FAKE_EXECUTOR_MODE") == "git-tag":
            subprocess.run(["git", "tag", "fixture-tag"], check=True)
        if os.environ.get("FAKE_EXECUTOR_MODE") == "delete-head":
            pathlib.Path(".git", "HEAD").unlink()
    write_extra_counter_file()
    session = session_override
    if os.environ.get("FAKE_EXECUTOR_MODE") == "malformed-session":
        session = "../bad"
    if os.environ.get("FAKE_EXECUTOR_MODE") == "changed-session" and COUNT > 1:
        session = "12345678-1234-4234-9234-123456789def"
    mode = os.environ.get("FAKE_EXECUTOR_MODE")
    if os.environ.get("FAKE_GIT_WRITE_PATH"):
        target = pathlib.Path(os.environ["FAKE_GIT_WRITE_PATH"])
        target.parent.mkdir(parents=True, exist_ok=True)
        target.write_text("rejected Git metadata write\n")
    if os.environ.get("FAKE_ISOLATION_PROBE") == "1":
        probe = ("import os,pathlib; print('child_environment_isolated=' + str('FIXTURE_API_KEY' not in os.environ)); "
                 "print('workspace_dotenv_empty=' + str(pathlib.Path('.env').stat().st_size == 0))")
        observed = subprocess.run([sys.executable, "-c", probe], check=True, capture_output=True, text=True).stdout.splitlines()
        for line in observed:
            print(json.dumps({"type": "item.completed", "item": {"type": "agent_message", "text": line}}))
    failed = mode == "cli-error" and COUNT == 1
    print(json.dumps({"type": "thread.started", "thread_id": session}), flush=True)
    if mode == "interrupt-after-message":
        output = ARGS[ARGS.index("--output-last-message") + 1]
        pathlib.Path(output).write_text("Bearer fixture-last-message-secret")
        (LOG_DIR / "last-message-written").touch()
        time.sleep(30)
    elif failed or mode == "failed-turn":
        print(json.dumps({"type": "turn.failed", "error": {"message": "synthetic provider failure"}}))
        print(json.dumps({"type": "turn.completed", "usage": codex_usage()}))
    else:
        if mode == "missing-completion":
            print(json.dumps({"type": "item.completed", "item": {"type": "agent_message", "text": "stage finished"}}))
        else:
            event = {"type": "turn.completed"}
            if mode != "missing-usage":
                event["usage"] = codex_usage()
            completed = json.dumps(event)
            print(completed)
            if mode == "duplicate-completion":
                print(completed)
    output = ARGS[ARGS.index("--output-last-message") + 1]
    message = final_executor_message("unsupported avoidance: no edit is possible"
                                     if os.environ.get("FAKE_UNSUPPORTED_AVOIDANCE") == "1" else "stage finished")
    if mode == "secret-message":
        message = "Bearer fixture-last-message-secret"
    pathlib.Path(output).write_text(message)
    session_done_marker.touch()
    rollout_mode = os.environ.get("FAKE_ROLLOUT_MODE")
    if rollout_mode != "missing":
        rollout = pathlib.Path(os.environ["CODEX_HOME"]) / "sessions" / "2026" / "12" / "11"
        rollout.mkdir(parents=True, exist_ok=True)
        model = "wrong-model" if rollout_mode == "wrong-model" else "gpt-6.3-astra"
        effort = "low" if rollout_mode == "wrong-effort" else "medium"
        provider = "wrong-provider" if rollout_mode == "wrong-provider" else "openai"
        metadata = {"id": session, "cwd": str(pathlib.Path.cwd()), "source": "exec", "originator": "codex_exec",
                    "model": model, "model_provider": provider, "model_reasoning_effort": effort}
        context = {"model": model, "model_provider": provider, "model_reasoning_effort": effort}
        identity = rollout_identity(metadata, context)
        rollout.joinpath("rollout-2026-12-11T00-00-00-" + session + ".jsonl").write_text(identity)
        if rollout_mode == "ambiguous":
            rollout.joinpath("rollout-2026-12-11T00-00-01-" + session + ".jsonl").write_text(identity)
    sys.exit(1 if failed or mode == "nonzero-completed" else 0)
elif ROLE == "reviewer" and ADAPTER == "pi":
    text = pi_prompt_text()
    verdict = make_reviewer_verdict(text)
    final_text = render_reviewer_text(text, verdict)
    code = run_fake_pi(final_text)
    if os.environ.get("FAKE_REVIEWER_FAIL_ONCE") == "1" and COUNT == 1:
        code = 1
    sys.exit(code)
elif ROLE == "reviewer" and ADAPTER == "kimi":
    text = prompt()
    verdict = make_reviewer_verdict(text)
    sid = "01K" + uuid.uuid4().hex[:24].upper()
    wire_model = os.environ.get("FAKE_KIMI_REVIEWER_MODEL", "k3.2-flash")
    provider = os.environ.get("FAKE_KIMI_REVIEWER_PROVIDER", "openai")
    effort = os.environ.get("FAKE_KIMI_REVIEWER_EFFORT", "max")
    alias = arg_after("--model", wire_model)
    write_kimi_session(sid, wire_model, provider, effort, alias)
    content = render_reviewer_text(text, verdict)
    print(json.dumps({"role": "assistant", "content": content}))
    print(json.dumps({"type": "session.resume_hint", "session_id": sid}))
    sys.exit(1 if os.environ.get("FAKE_REVIEWER_FAIL_ONCE") == "1" and COUNT == 1 else 0)
elif ROLE == "reviewer":
    assert not set(ARGS).intersection({"--resume", "-S", "--continue", "resume"}), ARGS
    text = sys.stdin.read()
    if os.environ.get("FAKE_REVIEWER_SLEEP_ONCE") == "1" and COUNT == 1:
        time.sleep(30)
    verdict = make_reviewer_verdict(text)
    thread = "abcdefab-cdef-4abc-8def-abcdefabcdef" if os.environ.get("FAKE_REVIEWER_REUSED") == "1" else str(uuid.UUID(int=COUNT))
    print(json.dumps({"type": "thread.started", "thread_id": thread}))
    completed_usage = codex_usage()
    completed_usage["total_tokens"] = completed_usage["input_tokens"] + completed_usage["output_tokens"]
    print(json.dumps({"type": "turn.completed", "usage": completed_usage}))
    rollout_mode = os.environ.get("FAKE_REVIEWER_ROLLOUT_MODE", "verified")
    if rollout_mode != "missing":
        rollout = pathlib.Path(os.environ["CODEX_HOME"]) / "sessions" / "2026" / "12" / "11"
        rollout.mkdir(parents=True, exist_ok=True)
        effort_cfg = next((a.split("=", 1)[1].strip('"') for a in ARGS if a.startswith("model_reasoning_effort=")), "medium")
        model = "wrong-model" if rollout_mode == "wrong-model" else arg_after("--model", "gpt-6.3-astra")
        effort = "low" if rollout_mode == "wrong-effort" else effort_cfg
        provider = "wrong-provider" if rollout_mode == "wrong-provider" else "openai"
        saved_id = "00000000-0000-4000-8000-000000000000" if rollout_mode == "wrong-id" else thread
        metadata = {"id": saved_id, "cwd": str(pathlib.Path.cwd()), "source": "exec", "originator": "codex_exec",
                    "model": model, "model_provider": provider, "model_reasoning_effort": effort}
        context = {"model": model, "model_provider": provider, "model_reasoning_effort": effort}
        identity = rollout_identity(metadata, context)
        rollout.joinpath("rollout-2026-12-11T00-00-00-" + thread + ".jsonl").write_text(identity)
        if rollout_mode == "ambiguous":
            rollout.joinpath("rollout-2026-12-11T00-00-01-" + thread + ".jsonl").write_text(identity)
    if os.environ.get("FAKE_REVIEWER_MODE") == "fifo-after-delay":
        (LOG_DIR / f"{ROLE}-{COUNT}-before-fifo").touch()
        time.sleep(1.0)
    output = ARGS[ARGS.index("--output-last-message") + 1]
    if os.environ.get("FAKE_REVIEWER_MODE") == "invalid-object":
        pathlib.Path(output).write_text("{}")
    elif os.environ.get("FAKE_REVIEWER_MODE") != "empty":
        encoded = render_reviewer_text(text, verdict).encode("utf-8")
        if os.environ.get("FAKE_REVIEWER_INVALID_UTF8_ONCE") == "1" and COUNT == 1:
            encoded = encoded.replace(b"actual diff", b"actual \xff diff")
        if os.environ.get("FAKE_REVIEWER_LARGE") == "1":
            encoded += b" " * (256 * 1024 + 1)
        pathlib.Path(output).write_bytes(encoded)
    sys.exit(1 if os.environ.get("FAKE_REVIEWER_FAIL_ONCE") == "1" and COUNT == 1 else 0)
else:
    raise SystemExit("unknown fake role")
