"""Performance gate test: streaming adjudication is faster and bounded in memory."""

from __future__ import annotations

import unittest

from skate_blade_ab.benchmark import run_benchmark


class TestStopGrindPerformanceGate(unittest.TestCase):
    def test_streaming_meets_time_and_memory_targets(self) -> None:
        # 20k units keeps the test fast while preserving the workload shape.
        report = run_benchmark(size=20_000, runs=3)
        self.assertTrue(report["correctness_match"])
        self.assertTrue(
            report["meets_time_target"],
            f"time ratio {report['time_ratio_stream_over_base']} exceeds 0.8",
        )
        self.assertTrue(
            report["meets_memory_target"],
            f"memory ratio {report['memory_ratio_stream_over_base']} exceeds 1.5",
        )
        self.assertLessEqual(report["time_ratio_stream_over_base"], 0.80)
        self.assertLessEqual(report["memory_ratio_stream_over_base"], 1.5)


if __name__ == "__main__":
    unittest.main()
