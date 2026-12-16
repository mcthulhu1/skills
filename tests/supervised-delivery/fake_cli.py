"""Local deterministic CLI doubles for supervised-delivery tests. No model calls."""
import json
import os
import pathlib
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
COUNT = int(COUNT_FILE.read_text()) + 1 if COUNT_FILE.exists() else 1
COUNT_FILE.write_text(str(COUNT))
with (LOG_DIR / (ROLE + ".jsonl")).open("a") as stream:
    stream.write(json.dumps({"count": COUNT, "pid": os.getpid(), "argv": ARGS}) + "\n")

CONTROLLER_ID = "01KCONTROLLER000000000000001"
EXECUTOR_ID = "abcdefab-cdef-4abc-8def-abcdefabcdef"


def prompt():
    text = ARGS[ARGS.index("-p") + 1]
    marker = "prompt from the saved file "
    if text.startswith("Read the complete") and marker in text:
        path = text.split(marker, 1)[1].split(" before acting.", 1)[0]
        return pathlib.Path(path).read_text()
    return text


def state_directory(text):
    marker = "STATE DIRECTORY (read the evidence and logs here):\n"
    return pathlib.Path(text.split(marker, 1)[1].splitlines()[0])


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


if ROLE == "controller":
    text = prompt()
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
    if "CURRENT PHASE: plan" in text:
        first_intermediate = os.environ.get("FAKE_TWO_STAGE") == "1" and COUNT == 1
        if os.environ.get("FAKE_NEEDS_OWNER_PLAN") == "1":
            decision = {"action": "needs_authorization", "required_action": "Make the exact named paid provider call once."}
        else:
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
    else:
        state = json.loads((state_directory(text) / "state.json").read_text())
        evidence = json.loads((state_directory(text) / state["current_evidence"]).read_text())
        if os.environ.get("FAKE_NEEDS_OWNER") == "1":
            decision = {"action": "needs_authorization", "required_action": "Deploy the exact reviewed artifact to the named staging target."}
        elif evidence["deterministic_ok"]:
            current = state["checkpoints"][-1]
            done = True if os.environ.get("FAKE_CONTROLLER_DONE_NONFINAL") == "1" else current["final"]
            decision = {"action": "accept", "done": done}
        elif os.environ.get("FAKE_UNSUPPORTED_AVOIDANCE") == "1":
            decision = {"action": "fail", "reason": "Unsupported avoidance with zero mandatory diff; do not resume this executor."}
        else:
            decision = {"action": "reject",
                        "correction": "Read checkpoints evidence and its logs. Make the mandatory edit, remove the reported failure, and rerun the check."}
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
elif ROLE == "executor":
    resumed = COUNT > 1
    if resumed:
        assert ARGS[:2] == ["resume", EXECUTOR_ID], ARGS
    else:
        assert ARGS[0] == "--model", ARGS
    prompt_text = sys.stdin.read()
    assert prompt_text
    if os.environ.get("FAKE_EMPTY_DIR") == "1":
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
    session = EXECUTOR_ID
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
    message = "unsupported avoidance: no edit is possible" if os.environ.get("FAKE_UNSUPPORTED_AVOIDANCE") == "1" else "stage finished"
    if mode == "secret-message":
        message = "Bearer fixture-last-message-secret"
    pathlib.Path(output).write_text(message)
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
elif ROLE == "reviewer":
    assert not set(ARGS).intersection({"--resume", "-S", "--continue", "resume"}), ARGS
    text = sys.stdin.read()
    if os.environ.get("FAKE_REVIEWER_SLEEP_ONCE") == "1" and COUNT == 1:
        time.sleep(30)
    checkpoint = int(text.split("Checkpoint number: ", 1)[1].splitlines()[0])
    attempt = int(text.split("Attempt: ", 1)[1].splitlines()[0])
    evidence_hash = text.split("Evidence SHA-256: ", 1)[1].splitlines()[0]
    if os.environ.get("FAKE_REVIEWER_TAMPER_INPUT") == "1":
        evidence_path = pathlib.Path(text.split("Evidence JSON: ", 1)[1].splitlines()[0])
        changed = json.loads(evidence_path.read_text())
        changed["checks"][0]["exit_code"] = 1
        evidence_path.write_text(json.dumps(changed))
    if os.environ.get("FAKE_REVIEWER_BUNDLE_WRITE") == "1":
        bundle_path = pathlib.Path(text.split("Review bundle: ", 1)[1].splitlines()[0])
        bundle = json.loads(bundle_path.read_text())
        bundle["tree_sha256"] = "tampered-bundle"
        bundle_path.write_text(json.dumps(bundle))
    if os.environ.get("FAKE_REVIEWER_ORIGINAL_WRITE") == "1" or os.environ.get("FAKE_REVIEWER_EVIDENCE_WRITE") == "1":
        state_dir = pathlib.Path(text.split("Run state directory: ", 1)[1].splitlines()[0])
        if os.environ.get("FAKE_REVIEWER_ORIGINAL_WRITE") == "1":
            original = json.loads(state_dir.joinpath("contract.json").read_text())["repository"]
            pathlib.Path(original, "reviewer-original.txt").write_text("rejected\n")
        else:
            evidence_path = pathlib.Path(text.split("Evidence JSON: ", 1)[1].splitlines()[0])
            evidence_path.write_text("{}\n")
    rejected = os.environ.get("FAKE_REVIEWER_FAIL_ONCE") == "1" and COUNT == 1
    rejected = rejected or os.environ.get("FAKE_REVIEWER_MODE") == "reject-zero"
    summary = "actual evidence rejected" if rejected else "actual diff and evidence satisfy the requirement"
    if os.environ.get("FAKE_REVIEWER_BEARER") == "1":
        summary = "Bearer synthetic-marker"
    verdict = {"checkpoint": checkpoint, "attempt": attempt, "evidence_sha256": evidence_hash,
               "verdict": "reject" if rejected else "pass", "summary": summary,
               "findings": ["result.txt: evidence does not satisfy the requirement"] if rejected else [],
               "observations": [{"reference": "check:directory" if os.environ.get("FAKE_EMPTY_DIR") == "1" else "check:content",
                                 "detail": "selected check exited zero on the reviewed tree"}]}
    if os.environ.get("FAKE_REVIEWER_NUMERIC") == "1":
        verdict["diagnostic"] = 123456
    if os.environ.get("FAKE_REVIEWER_MODE") == "invalid-ref":
        verdict["observations"][0]["reference"] = ["not", "a", "string"]
    thread = "abcdefab-cdef-4abc-8def-abcdefabcdef" if os.environ.get("FAKE_REVIEWER_REUSED") == "1" else str(uuid.UUID(int=COUNT))
    print(json.dumps({"type": "thread.started", "thread_id": thread}))
    completed_usage = codex_usage()
    completed_usage["total_tokens"] = completed_usage["input_tokens"] + completed_usage["output_tokens"]
    print(json.dumps({"type": "turn.completed", "usage": completed_usage}))
    rollout_mode = os.environ.get("FAKE_REVIEWER_ROLLOUT_MODE", "verified")
    if rollout_mode != "missing":
        rollout = pathlib.Path(os.environ["CODEX_HOME"]) / "sessions" / "2026" / "12" / "11"
        rollout.mkdir(parents=True, exist_ok=True)
        model = "wrong-model" if rollout_mode == "wrong-model" else "gpt-6.3-astra"
        effort = "low" if rollout_mode == "wrong-effort" else "medium"
        provider = "wrong-provider" if rollout_mode == "wrong-provider" else "openai"
        saved_id = "00000000-0000-4000-8000-000000000000" if rollout_mode == "wrong-id" else thread
        metadata = {"id": saved_id, "cwd": str(pathlib.Path.cwd()), "source": "exec", "originator": "codex_exec",
                    "model": model, "model_provider": provider, "model_reasoning_effort": effort}
        context = {"model": model, "model_provider": provider, "model_reasoning_effort": effort}
        identity = rollout_identity(metadata, context)
        rollout.joinpath("rollout-2026-12-11T00-00-00-" + thread + ".jsonl").write_text(identity)
        if rollout_mode == "ambiguous":
            rollout.joinpath("rollout-2026-12-11T00-00-01-" + thread + ".jsonl").write_text(identity)
    output = ARGS[ARGS.index("--output-last-message") + 1]
    if os.environ.get("FAKE_REVIEWER_MODE") == "invalid-object":
        pathlib.Path(output).write_text("{}")
    elif os.environ.get("FAKE_REVIEWER_MODE") != "empty":
        encoded = json.dumps(verdict).encode()
        if os.environ.get("FAKE_REVIEWER_INVALID_UTF8_ONCE") == "1" and COUNT == 1:
            encoded = encoded.replace(b"actual diff", b"actual \xff diff")
        if os.environ.get("FAKE_REVIEWER_LARGE") == "1":
            encoded += b" " * (256 * 1024 + 1)
        pathlib.Path(output).write_bytes(encoded)
    sys.exit(1 if os.environ.get("FAKE_REVIEWER_FAIL_ONCE") == "1" and COUNT == 1 else 0)
else:
    raise SystemExit("unknown fake role")
