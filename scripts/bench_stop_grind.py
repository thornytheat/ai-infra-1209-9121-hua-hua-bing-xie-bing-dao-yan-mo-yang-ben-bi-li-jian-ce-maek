"""CLI wrapper for the in-package 100k-skate stop-grinding benchmark.

Usage:
    PYTHONPATH=src python3 scripts/bench_stop_grind.py --size 100000 --runs 3
"""

from __future__ import annotations

import argparse
import json
import sys
from pathlib import Path

sys.path.insert(0, str(Path(__file__).resolve().parents[1] / "src"))

from skate_blade_ab.benchmark import run_benchmark  # noqa: E402


def main(argv: list[str] | None = None) -> int:
    parser = argparse.ArgumentParser(description="100k-skate breaker adjudication benchmark")
    parser.add_argument("--size", type=int, default=100_000)
    parser.add_argument("--runs", type=int, default=3)
    parser.add_argument("--output", default=None)
    args = parser.parse_args(argv)
    report = run_benchmark(size=args.size, runs=args.runs, output=args.output)
    print(json.dumps(report, indent=2, ensure_ascii=False, sort_keys=True))
    return 0 if report["meets_all_targets"] else 2


if __name__ == "__main__":
    raise SystemExit(main())
