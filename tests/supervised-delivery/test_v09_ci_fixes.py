"""Regression tests for CI failures: parallel runner skip policy and supervisor stdin race."""
import os
import subprocess
import sys
import unittest

from test_supervised_delivery import delivery


def run_supervisor_once(child_argv, payload_bytes, close_stdin_delay=0.0):
    cr, cw = os.pipe()
    sr, sw = os.pipe()
    proc = subprocess.Popen(
        [sys.executable, "-B", "-c", delivery.SUPERVISOR, str(cr), str(sw), "-1", "-"],
        stdin=subprocess.PIPE, stdout=subprocess.PIPE, stderr=subprocess.PIPE, pass_fds=(cr, sw))
    try:
        os.close(cr)
        cr = None
        os.close(sw)
        sw = None
        import json
        argv_json = json.dumps(child_argv).encode("utf-8")
        os.write(cw, b"G" + len(argv_json).to_bytes(4, "big") + argv_json)
        os.close(cw)
        cw = None
        ack = os.read(sr, 1)
        assert ack == b"S", ack
        if payload_bytes:
            proc.stdin.write(payload_bytes)
            proc.stdin.flush()
        if close_stdin_delay:
            import time
            time.sleep(close_stdin_delay)
        proc.stdin.close()
        out = proc.stdout.read()
        err = proc.stderr.read()
        rc = proc.wait(timeout=10)
        return rc, out, err
    finally:
        for fd in (cr, sw, cw):
            if fd is not None:
                try:
                    os.close(fd)
                except OSError:
                    pass
        for stream in (proc.stdin, proc.stdout, proc.stderr):
            try:
                stream.close()
            except OSError:
                pass


class SupervisorStdinRaceTest(unittest.TestCase):
    def test_fast_child_exit_with_open_stdin_pipe_never_aborts(self):
        for iteration in range(5):
            with self.subTest(iteration=iteration):
                rc, _out, err = run_supervisor_once(["/usr/bin/true"], b"", close_stdin_delay=0.05)
                self.assertEqual(rc, 0, err.decode("utf-8", "replace"))
                self.assertNotIn(b"_enter_buffered_busy", err)
                self.assertNotIn(b"Fatal Python error", err)

    def test_stdin_still_forwarded_and_child_exit_code_preserved(self):
        reader = [sys.executable, "-B", "-c",
                  "import sys; data = sys.stdin.read(); sys.exit(0 if data == 'hello-world' else 9)"]
        rc, _out, err = run_supervisor_once(reader, b"hello-world")
        self.assertEqual(rc, 0, err.decode("utf-8", "replace"))
        rc_fail, _out, _err = run_supervisor_once(["/usr/bin/false"], b"partial", close_stdin_delay=0.05)
        self.assertEqual(rc_fail, 1)


if __name__ == "__main__":
    unittest.main()
