"""Subprocess execution, process supervision, timeouts and environment cleaning."""

import json
import os
import pwd
import re
import select
import selectors
import shutil
import signal
import subprocess
import sys
import threading
import time

from sd_engine import errors as _m_errors
from sd_engine import files as _m_files
_m_process = sys.modules[__name__]
from sd_engine import runtime as _m_runtime
from sd_engine import secret_guard as _m_secret_guard



def bounded_communicate(process, stdin_text, timeout, captured=None):
    started = time.monotonic()
    output = captured if captured is not None else {process.stdout: bytearray(), process.stderr: bytearray()}
    overflow = set()
    timed_out = False
    selector = selectors.DefaultSelector()
    for stream in output:
        os.set_blocking(stream.fileno(), False)
        selector.register(stream, selectors.EVENT_READ)

    stdin_stream = process.stdin

    def supply_input(stream=stdin_stream, text=stdin_text):
        try:
            if text is not None:
                stream.write(text.encode("utf-8"))
                stream.flush()
        except (BrokenPipeError, OSError):
            pass
        try:
            stream.close()
        except (AttributeError, OSError):
            pass

    if stdin_stream is not None and stdin_text is not None:
        writer = threading.Thread(target=supply_input, daemon=True)
        writer.start()
    else:
        if stdin_stream is not None:
            try:
                stdin_stream.close()
            except OSError:
                pass
        writer = None
    while selector.get_map() or process.poll() is None:
        remaining = timeout - (time.monotonic() - started)
        if remaining <= 0:
            timed_out = True
            _m_process.terminate_process(process)
        if overflow and process.poll() is None:
            _m_process.terminate_process(process)
        readable = selector.select(min(0.1, max(0.01, remaining))) if selector.get_map() else []
        for key, _ in readable:
            stream = key.fileobj
            try:
                chunk = os.read(stream.fileno(), 65536)
            except BlockingIOError:
                continue
            except OSError:
                chunk = b""
            if not chunk:
                selector.unregister(stream)
                continue
            target = output[stream]
            if len(target) < _m_runtime.MAX_CAPTURE_BYTES:
                target.extend(chunk[:_m_runtime.MAX_CAPTURE_BYTES - len(target)])
            if len(target) + len(chunk) > _m_runtime.MAX_CAPTURE_BYTES:
                overflow.add(stream)
        if not selector.get_map() and process.poll() is not None:
            break
    process.wait()
    if writer is not None:
        writer.join(timeout=1)
    for stream in (stdin_stream, process.stdout, process.stderr):
        if stream is not None:
            try:
                stream.close()
            except OSError:
                pass
    selector.close()
    return bytes(output[process.stdout]), bytes(output[process.stderr]), timed_out, bool(overflow)


def local_process(command, cwd=None, timeout=_m_runtime.GIT_TIMEOUT_SECONDS, check=True):
    _m_runtime.check_deadline()
    if _m_runtime.WALL_DEADLINE is not None:
        timeout = min(timeout, max(0.001, _m_runtime.WALL_DEADLINE - time.monotonic()))
    process = subprocess.Popen(command, cwd=cwd, stdin=subprocess.PIPE, stdout=subprocess.PIPE, stderr=subprocess.PIPE,
                               env=_m_process.clean_environment(), start_new_session=True)
    try:
        stdout, stderr, timed_out, overflow = _m_process.bounded_communicate(process, None, timeout)
    except BaseException:
        _m_process.terminate_process(process)
        raise
    result = subprocess.CompletedProcess(command, 124 if timed_out else process.returncode, stdout, stderr)
    result.truncated = overflow
    if timed_out:
        raise subprocess.TimeoutExpired(command, timeout, output=stdout, stderr=stderr)
    if overflow:
        raise _m_errors.DeliveryError(f"local helper output exceeded {_m_runtime.MAX_CAPTURE_BYTES} bytes: {command[0]}")
    if check and result.returncode:
        raise subprocess.CalledProcessError(result.returncode, command, output=stdout, stderr=stderr)
    return result


def clean_environment(home=None, extra_env=None):
    allowed = {"PATH", "LANG", "LC_ALL", "LC_CTYPE", "TMPDIR", "PYTHONDONTWRITEBYTECODE", "NO_COLOR"}
    environment = {key: value for key, value in os.environ.items()
                   if key in allowed or key.startswith("LC_") and not _m_secret_guard.SECRET_KEY.search(key)}
    if _m_runtime.offline_fake_enabled():
        for key, value in os.environ.items():
            if (key.startswith("FAKE_") or key.startswith("FIXTURE_")) and not _m_secret_guard.SECRET_KEY.search(key):
                environment[key] = value
        environment["SUPERVISED_DELIVERY_OFFLINE_FAKE"] = "1"
    if home is not None:
        environment["HOME"] = home
        environment["CODEX_HOME"] = home
        environment["KIMI_CODE_HOME"] = home
        environment["XDG_CONFIG_HOME"] = os.path.join(home, ".config")
        environment["XDG_STATE_HOME"] = os.path.join(home, ".state")
    else:
        environment["HOME"] = pwd.getpwuid(os.getuid()).pw_dir
    environment["GIT_CONFIG_NOSYSTEM"] = "1"
    environment["GIT_CONFIG_GLOBAL"] = os.devnull
    environment["GIT_CONFIG_SYSTEM"] = os.devnull
    environment["GIT_OPTIONAL_LOCKS"] = "0"
    if extra_env:
        for key, value in extra_env.items():
            environment[key] = value
    return environment


SUPERVISOR = r"""
import json, os, subprocess, sys, threading
control = os.fdopen(int(sys.argv[1]), 'rb')
started = os.fdopen(int(sys.argv[2]), 'wb', buffering=0)
lock_fd = int(sys.argv[3])
start_marker = sys.argv[4]
if control.read(1) != b'G':
    raise SystemExit(125)
size = int.from_bytes(control.read(4), 'big')
command = json.loads(control.read(size).decode('utf-8'))
if start_marker != '-':
    marker = os.open(start_marker, os.O_WRONLY | os.O_CREAT | os.O_TRUNC, 0o600)
    os.write(marker, b'intent\n')
    os.fsync(marker)
    os.close(marker)
try:
    child = subprocess.Popen(command, stdin=subprocess.PIPE,
                             pass_fds=(lock_fd,) if lock_fd >= 0 else ())
except OSError as exc:
    print('launcher could not start {}: {}'.format(command[0], exc), file=sys.stderr)
    raise SystemExit(127)
if start_marker != '-':
    marker = os.open(start_marker, os.O_WRONLY | os.O_CREAT | os.O_TRUNC, 0o600)
    os.write(marker, b'started\n')
    os.fsync(marker)
    os.close(marker)
started.write(b'S')
started.close()
def forward_stdin():
    # Unbuffered os.read(0) never holds <stdin>'s BufferedReader lock at interpreter shutdown.
    try:
        while True:
            data = os.read(0, 1024 * 1024)
            if not data:
                break
            child.stdin.write(data)
            child.stdin.flush()
    except OSError:
        pass
    try:
        child.stdin.close()
    except OSError:
        pass
forwarder = threading.Thread(target=forward_stdin, daemon=True)
forwarder.start()
code = child.wait()
forwarder.join(timeout=1.0)
raise SystemExit(code)
"""


WATCHDOG = r"""
import os, select, signal, sys, time
pgid = int(sys.argv[1])
deadline = time.monotonic() + float(sys.argv[2])
watch_stdin = True
while True:
    remaining = deadline - time.monotonic()
    if remaining <= 0:
        try:
            os.killpg(pgid, signal.SIGKILL)
        except ProcessLookupError:
            pass
        break
    try:
        os.killpg(pgid, 0)
    except ProcessLookupError:
        break
    readable, _, _ = select.select([sys.stdin] if watch_stdin else [], [], [], min(0.2, remaining))
    if readable:
        data = os.read(0, 1)
        if data == b'D':
            break
        if data == b'':
            try:
                os.killpg(pgid, signal.SIGTERM)
            except ProcessLookupError:
                pass
            time.sleep(0.5)
            try:
                os.killpg(pgid, signal.SIGKILL)
            except ProcessLookupError:
                pass
            break
"""


def terminate_process(process):
    try:
        os.killpg(process.pid, signal.SIGTERM)
    except ProcessLookupError:
        pass
    except PermissionError:
        try:
            process.wait(timeout=5)
            return
        except subprocess.TimeoutExpired as exc:
            raise _m_errors.DeliveryError(f"cannot terminate process group {process.pid}: permission denied") from exc
    try:
        process.wait(timeout=5)
    except subprocess.TimeoutExpired:
        pass
    try:
        os.killpg(process.pid, signal.SIGKILL)
    except ProcessLookupError:
        pass
    except PermissionError:
        try:
            process.wait(timeout=5)
        except subprocess.TimeoutExpired as exc:
            raise _m_errors.DeliveryError(f"cannot kill process group {process.pid}: permission denied") from exc
    if process.poll() is None:
        process.wait()


def finish_watchdog(watchdog):
    if watchdog is None:
        return
    try:
        watchdog.stdin.write(b"D")
        watchdog.stdin.close()
    except (BrokenPipeError, OSError):
        pass
    try:
        watchdog.wait(timeout=2)
    except subprocess.TimeoutExpired:
        watchdog.kill()
        watchdog.wait()


def save_process_output(path, data):
    try:
        text = data.decode("utf-8")
    except UnicodeDecodeError:
        _m_files.secure_write(path, "[REDACTED INVALID UTF-8]\n")
        return
    try:
        value = json.loads(text)
    except json.JSONDecodeError:
        lines = text.split("\n")
        if lines and lines[-1] == "":
            lines.pop()
        original_events = []
        parsed_lines = []
        for line in lines:
            if not line.strip():
                parsed_lines.append((line, None, False))
                continue
            try:
                event = json.loads(line)
            except json.JSONDecodeError:
                parsed_lines.append((line, None, True))
            else:
                original_events.append(event)
                parsed_lines.append((line, event, False))
        redactions = _m_secret_guard.dangerous_jsonl_redactions(original_events)
        if any(malformed for _, _, malformed in parsed_lines) \
                and (_m_secret_guard.secret_value_starts(text) and not redactions
                     or re.search(r"-----BEGIN [^-]*PRIVATE KEY-----", text)):
            _m_files.secure_write(path, "[REDACTED]\n" if redactions else _m_secret_guard.redact_malformed_text(text))
            return
        if original_events:
            output = []
            open_channels = {}
            channel_values = {}
            resume_channels = set()
            malformed_redactions = set()
            raw_resume = False
            raw_history = ""
            event_index = 0

            def continuation_spans(prefix, candidate):
                spans = _m_secret_guard.secret_spans(prefix + candidate)
                if re.match(r"(?:FAIL|PASS|ERROR|WARN|INFO|DEBUG|OK):\s", candidate):
                    spans = [(start, min(end, len(prefix)))
                             if start < len(prefix) and re.match(r"bearer\s", (prefix + candidate)[start:], re.I)
                             else (start, end) for start, end in spans]
                return spans

            def redact_previous_values(channel, spans):
                offset = 0
                for redaction_index, value_path, value in channel_values[channel]:
                    end = offset + len(value)
                    if redaction_index is not None \
                            and any(start < end and offset < span_end for start, span_end in spans):
                        redactions.setdefault(redaction_index, set()).add(value_path)
                    offset = end

            for line_index, (line, event, malformed) in enumerate(parsed_lines):
                if not line.strip():
                    continue
                if not malformed:
                    if raw_resume:
                        event_keys = [key for key in _m_secret_guard.secret_keys(event)
                                      if key not in ("role", "content", "type", "session_id", "tool_calls", "seq")]
                        if event_keys:
                            redactions.setdefault(event_index, set()).add(("__redact_nonprotocol_keys__",))
                        for key in event_keys:
                            raw_history += key
                            if not _m_secret_guard.contains_unclosed_secret(raw_history):
                                raw_resume = False
                                break
                    for channel, texts in _m_secret_guard.secret_channels(event).items():
                        for value in texts:
                            if raw_resume and channel not in (("role",), ("type",), ("session_id",)):
                                redactions.setdefault(event_index, set()).add(channel)
                                raw_history += value
                                if not _m_secret_guard.contains_unclosed_secret(raw_history):
                                    raw_resume = False
                            prefix = "".join(open_channels.get(channel, []))
                            if channel in resume_channels and prefix:
                                spans = continuation_spans(prefix, value)
                                if any(start < len(prefix) + len(value) and len(prefix) < end
                                       for start, end in spans):
                                    redactions.setdefault(event_index, set()).add(channel)
                                    redact_previous_values(channel, spans)
                            open_channels.setdefault(channel, []).append(value)
                            channel_values.setdefault(channel, []).append((event_index, channel, value))
                    event_index += 1
                    continue
                continued_channels = {}
                for channel, texts in open_channels.items():
                    prefix = "".join(texts)
                    candidates = []
                    partial_string = re.search(r':\s*"((?:\\.|[^"\\])*)$', line)
                    if partial_string:
                        candidates.append(partial_string.group(1))
                    candidates.append(line)
                    for candidate in candidates:
                        spans = continuation_spans(prefix, candidate)
                        if not any(start < len(prefix) + len(candidate) and len(prefix) < end
                                   for start, end in spans):
                            continue
                        malformed_redactions.add(line_index)
                        resume_channels.add(channel)
                        continued_channels[channel] = candidate
                        redact_previous_values(channel, spans)
                        break
                raw_candidates = []
                partial_string = re.search(r':\s*"((?:\\.|[^"\\])*)$', line)
                if raw_resume and line.lstrip().startswith(("{", "[", '"')):
                    raw_candidates.append(partial_string.group(1) if partial_string else "")
                else:
                    if partial_string:
                        raw_candidates.append(partial_string.group(1))
                    raw_candidates.append(line)
                for candidate in raw_candidates:
                    prefix = raw_history if raw_resume else ""
                    if not raw_resume and not continuation_spans("", candidate):
                        continue
                    malformed_redactions.add(line_index)
                    raw_history = prefix + candidate
                    raw_resume = _m_secret_guard.contains_unclosed_secret(raw_history) \
                        or bool(re.search(r"\b(?:b|be|bea|bear|beare|bearer)(?:\s+\S*)?$", raw_history, re.I))
                    break
                for channel, candidate in continued_channels.items():
                    open_channels[channel].append(candidate)
                    channel_values[channel].append((None, channel, candidate))
            event_index = 0
            for line_index, (line, event, malformed) in enumerate(parsed_lines):
                if not line.strip():
                    output.append(line)
                elif malformed:
                    output.append("[REDACTED]" if line_index in malformed_redactions else _m_secret_guard.redact_malformed_text(line))
                else:
                    paths = redactions.get(event_index, set())
                    output.append(json.dumps(_m_secret_guard.redact_secret_channels(_m_secret_guard.redact_value(event), paths), ensure_ascii=True))
                    event_index += 1
            _m_files.secure_write(path, "\n".join(output) + ("\n" if text.endswith(("\n", "\r")) else ""))
        else:
            _m_files.secure_write(path, _m_secret_guard.redact_malformed_text(text))
        return
    redacted = _m_secret_guard.redact_value(value)
    if "\n" not in text.rstrip("\n"):
        _m_files.secure_write(path, json.dumps(redacted, ensure_ascii=True) + "\n")
    else:
        _m_files.secure_write(path, _m_runtime.json_text(redacted))


def start_aux_output(path):
    os.mkfifo(path, 0o600)
    descriptor = os.open(path, os.O_RDWR | os.O_NONBLOCK)
    data = bytearray()
    stop = threading.Event()
    overflow = threading.Event()

    def reader():
        while not stop.is_set():
            readable, _, _ = select.select([descriptor], [], [], 0.1)
            if readable:
                try:
                    chunk = os.read(descriptor, 65536)
                except BlockingIOError:
                    continue
                if len(data) < _m_runtime.MAX_VERDICT_BYTES:
                    data.extend(chunk[:_m_runtime.MAX_VERDICT_BYTES - len(data)])
                if len(data) + len(chunk) > _m_runtime.MAX_VERDICT_BYTES:
                    overflow.set()
        while select.select([descriptor], [], [], 0)[0]:
            try:
                chunk = os.read(descriptor, 65536)
            except BlockingIOError:
                break
            if len(data) < _m_runtime.MAX_VERDICT_BYTES:
                data.extend(chunk[:_m_runtime.MAX_VERDICT_BYTES - len(data)])

    thread = threading.Thread(target=reader, daemon=True)
    thread.start()
    return descriptor, data, stop, thread, path, overflow


def finish_aux_output(aux):
    if aux is None:
        return
    descriptor, _, stop, thread, _ = aux[:5]
    stop.set()
    thread.join(timeout=2)
    os.close(descriptor)
    os.unlink(aux[4])


def run_process(command, cwd, stdout_path, stderr_path, timeout, stdin_text=None, lock_fd=None, aux_path=None, on_start=None,
                start_marker=None, home=None, extra_env=None, raw_output=False, active_processes=None):
    started = time.monotonic()
    watchdog = None
    aux = _m_process.start_aux_output(aux_path) if aux_path else None
    environment = _m_process.clean_environment(home, extra_env=extra_env)
    control_read, control_write = os.pipe()
    started_read, started_write = os.pipe()
    try:
        inherited = (lock_fd, control_read, started_write) if lock_fd is not None else (control_read, started_write)
        process = subprocess.Popen(
            [sys.executable, "-c", _m_process.SUPERVISOR, str(control_read), str(started_write),
             str(lock_fd if lock_fd is not None else -1), start_marker or "-"],
            cwd=cwd, stdin=subprocess.PIPE, env=environment, stdout=subprocess.PIPE, stderr=subprocess.PIPE,
            start_new_session=True, pass_fds=inherited)
    except OSError as exc:
        for descriptor in (control_read, control_write, started_read, started_write):
            os.close(descriptor)
        _m_process.finish_aux_output(aux)
        _m_files.secure_write(stdout_path, "")
        _m_files.secure_write(stderr_path, f"launcher could not start the local process supervisor: {exc}\n")
        result = {"exit_code": 127, "timed_out": False, "duration_seconds": time.monotonic() - started}
        if aux is not None:
            result["aux_output"] = bytes(aux[1])
        return result
    os.close(control_read)
    os.close(started_write)
    if active_processes is not None:
        active_processes.append(process)
    try:
        try:
            watchdog = subprocess.Popen([sys.executable, "-c", _m_process.WATCHDOG, str(process.pid), str(timeout)],
                                        stdin=subprocess.PIPE, stdout=subprocess.DEVNULL, stderr=subprocess.DEVNULL,
                                        start_new_session=True,
                                        pass_fds=(lock_fd,) if lock_fd is not None else ())
        except OSError:
            _m_files.secure_write(stdout_path, "")
            _m_files.secure_write(stderr_path, "launcher could not start the process watchdog\n")
            result = {"exit_code": 127, "timed_out": False, "duration_seconds": time.monotonic() - started}
            if aux is not None:
                result["aux_output"] = bytes(aux[1])
            return result
        payload = json.dumps(command).encode("utf-8")
        control = os.fdopen(control_write, "wb")
        control_write = None
        with control:
            control.write(b"G" + len(payload).to_bytes(4, "big") + payload)
            control.flush()
        started_ack = os.read(started_read, 1)
        os.close(started_read)
        started_read = None
        if started_ack == b"S" and on_start is not None:
            on_start()
        timed_out = False
        interrupted = False
        output_overflow = False
        captured = {process.stdout: bytearray(), process.stderr: bytearray()}
        try:
            _, _, timed_out, output_overflow = _m_process.bounded_communicate(process, stdin_text, timeout, captured)
            if aux is not None and aux[5].is_set():
                output_overflow = True
                _m_process.terminate_process(process)
        except KeyboardInterrupt:
            interrupted = True
            _m_process.terminate_process(process)
            _m_process.bounded_communicate(process, None, 5, captured)
        stdout_data = bytes(captured[process.stdout])
        stderr_data = bytes(captured[process.stderr])
    finally:
        if control_write is not None:
            os.close(control_write)
        if started_read is not None:
            os.close(started_read)
        _m_process.terminate_process(process)
        for stream in (process.stdin, process.stdout, process.stderr):
            if stream is not None:
                try:
                    stream.close()
                except OSError:
                    pass
        _m_process.finish_watchdog(watchdog)
        _m_process.finish_aux_output(aux)
        if active_processes is not None:
            try:
                active_processes.remove(process)
            except ValueError:
                pass
    if raw_output:
        _m_files.secure_write_bytes(stdout_path, stdout_data)
    else:
        _m_process.save_process_output(stdout_path, stdout_data)
    _m_process.save_process_output(stderr_path, stderr_data)
    output_overflow = output_overflow or aux is not None and aux[5].is_set()
    if interrupted:
        raise _m_errors.Interrupted("interrupted; the entire child process group was terminated and reaped")
    if process.returncode == -signal.SIGKILL and time.monotonic() - started >= timeout:
        timed_out = True
    code = 124 if timed_out else 125 if output_overflow else process.returncode
    result = {"exit_code": code, "timed_out": timed_out, "output_truncated": output_overflow,
              "capture_limit_bytes": _m_runtime.MAX_CAPTURE_BYTES, "duration_seconds": time.monotonic() - started}
    if aux is not None:
        result["aux_output"] = bytes(aux[1])
    return result


def executable_path(command):
    executable = command[0]
    if os.path.isabs(executable):
        return executable if os.path.isfile(executable) and os.access(executable, os.X_OK) else None
    return shutil.which(executable, path=_m_process.clean_environment().get("PATH"))
