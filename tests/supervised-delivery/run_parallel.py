#!/usr/bin/env python3
"""Parallel stdlib test runner for supervised-delivery.

Short-lived worker processes steal single test methods via atomic O_EXCL claim
files and publish JSON result files. No Pool threads, task IPC pipes or shared
monkeypatch state across workers; per-worker logs go to regular files.
"""
import argparse
import json
import os
import shutil
import subprocess
import sys
import tempfile
import time
import unittest

HERE = os.path.dirname(os.path.realpath(__file__))


def flatten_suite(suite):
    ids = []
    for item in suite:
        if isinstance(item, unittest.TestSuite):
            ids.extend(flatten_suite(item))
        else:
            ids.append(item.id())
    return ids


def discover_ids(pattern="test_*.py"):
    if HERE not in sys.path:
        sys.path.insert(0, HERE)
    suite = unittest.TestLoader().discover(HERE, pattern=pattern, top_level_dir=HERE)
    return flatten_suite(suite)


def make_chunks(ids, chunk_size):
    chunks = []
    for start in range(0, len(ids), chunk_size):
        chunk = ids[start:start + chunk_size]
        if chunk:
            chunks.append(chunk)
    return chunks


def try_claim(claims_dir, index, pid):
    path = os.path.join(claims_dir, f"{index}.json")
    try:
        fd = os.open(path, os.O_WRONLY | os.O_CREAT | os.O_EXCL, 0o600)
    except FileExistsError:
        return False
    with os.fdopen(fd, "w", encoding="utf-8") as stream:
        stream.write(json.dumps({"pid": pid, "claimed_at": time.time()}))
    return True


def read_results(results_dir, total):
    results = {}
    for name in os.listdir(results_dir):
        if not name.endswith(".json"):
            continue
        try:
            index = int(name[:-5])
        except ValueError:
            continue
        if 0 <= index < total:
            with open(os.path.join(results_dir, name), encoding="utf-8") as stream:
                results[index] = json.load(stream)
    missing = [i for i in range(total) if i not in results]
    return results, missing


class RecordingResult(unittest.TestResult):
    def __init__(self):
        super().__init__()
        self._started = None
        self.last_duration = 0.0

    def startTest(self, test):
        self._started = time.monotonic()
        super().startTest(test)

    def stopTest(self, test):
        if self._started is not None:
            self.last_duration = round(time.monotonic() - self._started, 4)
        super().stopTest(test)


def atomic_write_json(path, value):
    temporary = path + f".tmp.{os.getpid()}"
    with open(temporary, "w", encoding="utf-8") as stream:
        stream.write(json.dumps(value))
    os.replace(temporary, path)


def run_worker(work_dir, total):
    if HERE not in sys.path:
        sys.path.insert(0, HERE)
    tempfile.tempdir = None
    loader = unittest.TestLoader()
    with open(os.path.join(work_dir, "tasks.json"), encoding="utf-8") as stream:
        ids = json.load(stream)
    claims_dir = os.path.join(work_dir, "claims")
    results_dir = os.path.join(work_dir, "results")
    stop_path = os.path.join(work_dir, "stop")
    pid = os.getpid()

    while not os.path.exists(stop_path):
        claimed_any = False
        for index in range(total):
            if os.path.exists(stop_path):
                break
            result_path = os.path.join(results_dir, f"{index}.json")
            if os.path.exists(result_path):
                continue
            if not try_claim(claims_dir, index, pid):
                continue
            claimed_any = True
            test_id = ids[index]
            result = RecordingResult()
            started = time.monotonic()
            unexpected = None
            delivery_module = sys.modules.get("supervised_delivery")
            if delivery_module is not None and hasattr(delivery_module, "WALL_DEADLINE"):
                delivery_module.WALL_DEADLINE = None
            try:
                suite = unittest.TestSuite([loader.loadTestsFromName(test_id)])
                suite.run(result)
            except BaseException as exc:
                import traceback
                unexpected = traceback.format_exc() + "\n" + repr(exc)
            payload = {
                "index": index, "id": test_id, "testsRun": result.testsRun,
                "errors": [(t.id(), tb) for t, tb in result.errors],
                "failures": [(t.id(), tb) for t, tb in result.failures],
                "skipped": len(result.skipped),
                "unexpected": unexpected, "duration": round(time.monotonic() - started, 4),
            }
            atomic_write_json(result_path, payload)
            break
        if not claimed_any:
            _, missing = read_results(results_dir, total)
            if not missing:
                break
            time.sleep(0.05)
    sys.stdout.flush()
    sys.stderr.flush()
    os._exit(0)


def count_results_ok(results, expected, all_ids):
    # unittest counts skipped tests in testsRun; platform-conditional skips are valid results.
    tests_run = sum(r["testsRun"] for r in results)
    seen_ids = sorted(r["id"] for r in results)
    return (tests_run == expected and seen_ids == sorted(all_ids)
            and len(results) == expected and len({r["index"] for r in results}) == expected)


def main(argv=None):
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("--worker", action="store_true", help=argparse.SUPPRESS)
    parser.add_argument("--work-dir", help=argparse.SUPPRESS)
    parser.add_argument("--total", type=int, help=argparse.SUPPRESS)
    parser.add_argument("--workers", type=int, default=None,
                        help="parallel worker processes (default min(8, cpu_count))")
    parser.add_argument("--pattern", default="test_*.py", help="discovery pattern (default test_*.py)")
    parser.add_argument("--durations", help="optional JSON path to write per-test durations")
    parser.add_argument("-v", "--verbose", action="store_true")
    args = parser.parse_args(argv)

    if args.worker:
        run_worker(args.work_dir, args.total)
        return 0

    if args.workers is not None and args.workers < 1:
        parser.error("--workers must be >= 1")
    all_ids = discover_ids(args.pattern)
    expected = len(all_ids)
    workers = args.workers or min(8, max(1, os.cpu_count() or 4))
    script_path = os.path.join(HERE, "run_parallel.py")
    started = time.monotonic()

    work_dir = tempfile.mkdtemp(prefix="sd-parallel-work-")
    temp_root = os.path.join(work_dir, "tmp")
    claims_dir = os.path.join(work_dir, "claims")
    results_dir = os.path.join(work_dir, "results")
    os.makedirs(temp_root)
    os.makedirs(claims_dir)
    os.makedirs(results_dir)
    with open(os.path.join(temp_root, ".metadata_never_index"), "w"):
        pass
    with open(os.path.join(work_dir, "tasks.json"), "w", encoding="utf-8") as stream:
        json.dump(all_ids, stream)
    stop_path = os.path.join(work_dir, "stop")

    procs = []
    logs = []
    attempts = [0] * expected
    last_report = started
    respawns = 0
    last_done = 0
    last_progress_at = started
    try:
        for wid in range(workers):
            env = os.environ.copy()
            env["TMPDIR"] = temp_root
            log_stream = open(os.path.join(work_dir, f"worker-{wid}.log"), "w")
            logs.append(log_stream)
            proc = subprocess.Popen(
                [sys.executable, script_path, "--worker", "--work-dir", work_dir, "--total", str(expected)],
                stdout=log_stream, stderr=subprocess.STDOUT, env=env, start_new_session=True)
            procs.append(proc)

        while True:
            results, missing = read_results(results_dir, expected)
            if not missing:
                break
            now = time.monotonic()
            if len(results) != last_done:
                last_done = len(results)
                last_progress_at = now
            elif now - last_progress_at > 900:
                break
            # Requeue claims whose owning worker PID has died without writing a result.
            for index in list(missing):
                claim_path = os.path.join(claims_dir, f"{index}.json")
                if not os.path.isfile(claim_path):
                    continue
                try:
                    with open(claim_path, encoding="utf-8") as stream:
                        owner_pid = json.load(stream).get("pid")
                    os.kill(owner_pid, 0)
                except ProcessLookupError:
                    attempts[index] += 1
                    if attempts[index] <= 2:
                        try:
                            os.unlink(claim_path)
                        except FileNotFoundError:
                            pass
                except (OSError, ValueError):
                    pass

            live = [p for p in procs if p.poll() is None]
            if not live and missing:
                if respawns >= 3:
                    break
                respawns += 1
                for _ in range(min(len(missing), workers)):
                    env = os.environ.copy()
                    env["TMPDIR"] = temp_root
                    log_stream = open(os.path.join(work_dir, f"worker-re-{time.time():.0f}.log"), "w")
                    logs.append(log_stream)
                    proc = subprocess.Popen(
                        [sys.executable, script_path, "--worker",
                         "--work-dir", work_dir, "--total", str(expected)],
                        stdout=log_stream, stderr=subprocess.STDOUT, env=env, start_new_session=True)
                    procs.append(proc)
            if args.verbose and now - last_report >= 5:
                last_report = now
                print(f"[{expected - len(missing)}/{expected}] elapsed {now - started:.1f}s", flush=True)
            time.sleep(0.05)

        with open(stop_path, "w"):
            pass
        results, missing = read_results(results_dir, expected)
        deadline = time.monotonic() + 15
        for proc in procs:
            if proc.poll() is None:
                try:
                    proc.wait(timeout=max(0.1, deadline - time.monotonic()))
                except subprocess.TimeoutExpired:
                    proc.kill()
        for proc in procs:
            try:
                proc.wait(timeout=5)
            except subprocess.TimeoutExpired:
                pass
    finally:
        with open(stop_path, "w") as stream:
            stream.write("stop\n")
        for proc in procs:
            if proc.poll() is None:
                try:
                    proc.kill()
                except OSError:
                    pass
        for stream in logs:
            try:
                stream.close()
            except OSError:
                pass

    results, missing = read_results(results_dir, expected)
    for index in missing:
        results[index] = {"index": index, "id": all_ids[index], "testsRun": 0, "errors": [],
                          "failures": [], "skipped": 0, "duration": 0.0,
                          "unexpected": "test produced no result (worker crash or runner stall)"}
    shutil.rmtree(work_dir, ignore_errors=True)

    elapsed = time.monotonic() - started
    results = sorted(results.values(), key=lambda item: item["index"])
    tests_run = sum(r["testsRun"] for r in results)
    errors = [pair for r in results for pair in r["errors"]]
    failures = [pair for r in results for pair in r["failures"]]
    skipped = sum(r["skipped"] for r in results)
    unexpected = [r["unexpected"] for r in results if r["unexpected"]]
    seen_ids = sorted(r["id"] for r in results)

    for name, items in (("ERROR", errors), ("FAIL", failures)):
        for test_id, tb in sorted(items):
            print(f"\n=== {name}: {test_id} ===\n{tb}", file=sys.stderr)
    for text in unexpected:
        print(f"\n=== WORKER EXCEPTION ===\n{text}", file=sys.stderr)

    count_ok = count_results_ok(results, expected, all_ids)
    if not count_ok:
        print(f"\nParallel run verification mismatch: expected={expected}, testsRun={tests_run}, "
              f"results={len(results)}, skipped={skipped}", file=sys.stderr)

    print(f"\nRan {tests_run} tests in {elapsed:.3f}s (parallel workers={workers}, atomic test claims)")
    ok = not (errors or failures or unexpected) and count_ok
    print("OK" if ok else "FAILED (errors=%d, failures=%d)" % (len(errors) + len(unexpected), len(failures)))

    if args.durations:
        merged = sorted(((r["id"], r["duration"]) for r in results), key=lambda pair: -pair[1])
        with open(args.durations, "w", encoding="utf-8") as stream:
            json.dump(merged, stream, indent=2)
        print("Top 10 slowest tests:")
        for test_id, sec in merged[:10]:
            print(f"  {sec:6.2f}s  {test_id}")
    return 0 if ok else 1


if __name__ == "__main__":
    sys.exit(main())
