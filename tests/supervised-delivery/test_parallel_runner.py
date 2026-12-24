"""Unit tests for the parallel test runner's pure scheduling helpers."""
import unittest

import run_parallel


class ParallelRunnerUnitTest(unittest.TestCase):
    def test_atomic_claim_is_exclusive(self):
        with __import__("tempfile").TemporaryDirectory() as directory:
            self.assertTrue(run_parallel.try_claim(directory, 0, 1234))
            self.assertFalse(run_parallel.try_claim(directory, 0, 5678))
            self.assertTrue(run_parallel.try_claim(directory, 1, 5678))

    def test_read_results_and_discovery(self):
        import json
        import os
        import tempfile
        with tempfile.TemporaryDirectory() as directory:
            run_parallel.atomic_write_json(os.path.join(directory, "0.json"), {"index": 0})
            run_parallel.atomic_write_json(os.path.join(directory, "2.json"), {"index": 2})
            results, missing = run_parallel.read_results(directory, 3)
            self.assertEqual(set(results), {0, 2})
            self.assertEqual(missing, [1])
            json.dumps(results)

        ids = run_parallel.discover_ids("test_parallel_runner.py")
        self.assertEqual(len(ids), 3)
        self.assertEqual(len(set(ids)), 3)

    def test_count_results_ok_allows_platform_skips_not_missing_or_duplicate(self):
        def result(index, rid, tests_run=1, skipped=0):
            return {"index": index, "id": rid, "testsRun": tests_run, "skipped": skipped}

        all_ids = ["t.a", "t.b"]
        cases = [
            ("all pass", [result(0, "t.a"), result(1, "t.b")], True),
            ("case-sensitive skip on Linux", [result(0, "t.a"), result(1, "t.b", skipped=1)], True),
            ("zero tests run for result", [result(0, "t.a"), result(1, "t.b", tests_run=0)], False),
            ("missing result", [result(0, "t.a")], False),
            ("duplicate index", [result(0, "t.a"), result(0, "t.b")], False),
            ("wrong id set", [result(0, "t.a"), result(1, "other")], False),
        ]
        for label, results, expected_ok in cases:
            with self.subTest(label=label):
                self.assertEqual(run_parallel.count_results_ok(results, 2, all_ids), expected_ok)


if __name__ == "__main__":
    unittest.main()
