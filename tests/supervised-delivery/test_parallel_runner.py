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
        self.assertEqual(len(ids), 2)
        self.assertEqual(len(set(ids)), 2)


if __name__ == "__main__":
    unittest.main()
