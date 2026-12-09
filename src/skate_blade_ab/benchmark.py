"""In-package 100k-skate stop-grinding benchmark shared by the CLI and scripts/."""

from __future__ import annotations

import gc
import json
import math
import random
import time
import tracemalloc
from pathlib import Path
from typing import Iterator

from skate_blade_ab.edgebite_breaker_gate import (
    BladeUnitObservation,
    EdgeBiteBreakerGateService,
)


def _wilson(successes: int, total: int, z: float = 1.96) -> tuple[float, float]:
    if total <= 0:
        return (0.0, 1.0)
    p_hat = successes / float(total)
    z2 = z * z
    denom = 1.0 + z2 / float(total)
    center = (p_hat + z2 / (2.0 * total)) / denom
    margin = (z * math.sqrt((p_hat * (1.0 - p_hat) + z2 / (4.0 * total)) / float(total))) / denom
    return (max(0.0, center - margin), min(1.0, center + margin))


def generate_observations(count: int, seed: int = 20261209) -> list[BladeUnitObservation]:
    """Build a deterministic mixed batch: confirmed edge-bite, thin rocker jumps, healthy."""
    rng = random.Random(seed)
    observations: list[BladeUnitObservation] = []
    for i in range(count):
        bucket = i % 10
        total_jobs = rng.randint(8, 40)
        if bucket == 0:
            bite, jump = rng.randint(3, 8), 0
        elif bucket in (1, 2):
            bite, jump = 0, rng.randint(1, 3)
        else:
            bite, jump = rng.randint(0, 1), rng.randint(0, 1)
        observations.append(
            BladeUnitObservation(
                unit_key=f"skate-{i:06d}",
                arm_id="trt_adaptive_roh",
                total_jobs=total_jobs,
                edge_bite_evidence=bite,
                rocker_jump_flags=jump,
                rework_count=bite,
                mean_edge_delta_mm=0.02 + (0.12 if bucket == 0 else 0.0),
                measurement_id=f"m-{i:06d}",
            )
        )
    return observations


def run_naive_baseline(observations: list[BladeUnitObservation], policy) -> dict[str, int]:
    """Original-style evaluation: full materialization, Wilson per unit, retain all verdicts."""
    retained: list[dict[str, object]] = []
    halted: list[str] = []
    for obs in observations:
        _wilson(obs.rework_count, obs.total_jobs)
        rate = obs.rework_count / float(obs.total_jobs) if obs.total_jobs else 0.0
        bite_rate = obs.edge_bite_evidence / float(obs.total_jobs) if obs.total_jobs else 0.0
        halt = (
            obs.total_jobs >= policy.unit_min_observations
            and (
                bite_rate >= policy.unit_confirmed_edge_bite_rate
                or obs.edge_bite_evidence >= policy.unit_strong_edge_bite_count
                or obs.mean_edge_delta_mm > policy.max_edge_levelness_mm
            )
        )
        retained.append(
            {
                "unit_key": obs.unit_key,
                "rate": rate,
                "bite_rate": bite_rate,
                "should_halt": halt,
                "detail": {"reasons": ["x"] * 4, "blob": bytes(128)},
            }
        )
        if halt:
            halted.append(obs.unit_key)
    return {"total": len(retained), "halted": len(halted)}


def run_streaming(gate: EdgeBiteBreakerGateService,
                  iterator: Iterator[BladeUnitObservation],
                  config_hash: str) -> dict[str, int]:
    """Single-pass streaming adjudication that retains only halted unit keys."""
    report = gate.adjudicate_batch_streaming(
        "exp_bench", iterator, config_hash=config_hash, keep_verdicts=False
    )
    return {"total": report.total_units, "halted": report.halted_count}


def _measure(label: str, fn, *args) -> tuple[dict[str, int], float, int]:
    gc.collect()
    tracemalloc.start()
    start = time.perf_counter()
    result = fn(*args)
    elapsed = time.perf_counter() - start
    _, peak = tracemalloc.get_traced_memory()
    tracemalloc.stop()
    return result, elapsed, peak


def run_benchmark(size: int = 100_000, runs: int = 3, output: str | None = None) -> dict[str, object]:
    """Run the benchmark and return the structured report (also printed as JSON)."""
    gate = EdgeBiteBreakerGateService()
    policy = gate.policy
    observations = generate_observations(size)

    baseline_times: list[float] = []
    streaming_times: list[float] = []
    baseline_peaks: list[int] = []
    streaming_peaks: list[int] = []
    baseline_result: dict[str, int] = {}
    streaming_result: dict[str, int] = {}

    for run_idx in range(runs):
        baseline_result, bt, bp = _measure("baseline", run_naive_baseline, observations, policy)
        baseline_times.append(bt)
        baseline_peaks.append(bp)

        def _stream_iter() -> Iterator[BladeUnitObservation]:
            for item in observations:
                yield item

        streaming_result, st, sp = _measure(
            "streaming", run_streaming, gate, _stream_iter(), f"hash-bench-{run_idx}"
        )
        streaming_times.append(st)
        streaming_peaks.append(sp)

    base_median = sorted(baseline_times)[len(baseline_times) // 2]
    stream_median = sorted(streaming_times)[len(streaming_times) // 2]
    base_peak = max(baseline_peaks)
    stream_peak = max(streaming_peaks)
    time_ratio = stream_median / base_median if base_median > 0 else 0.0
    memory_ratio = stream_peak / base_peak if base_peak > 0 else 0.0
    speedup = base_median / stream_median if stream_median > 0 else float("inf")

    meets_time = time_ratio <= 0.80
    meets_memory = memory_ratio <= 1.5
    report: dict[str, object] = {
        "batch_size": size,
        "runs": runs,
        "correctness_match": baseline_result["halted"] == streaming_result["halted"],
        "halted_count": baseline_result["halted"],
        "baseline": {
            "median_time_s": round(base_median, 6),
            "times_s": [round(t, 6) for t in baseline_times],
            "peak_alloc_bytes": base_peak,
        },
        "streaming": {
            "median_time_s": round(stream_median, 6),
            "times_s": [round(t, 6) for t in streaming_times],
            "peak_alloc_bytes": stream_peak,
        },
        "time_ratio_stream_over_base": round(time_ratio, 4),
        "speedup_x": round(speedup, 4),
        "memory_ratio_stream_over_base": round(memory_ratio, 4),
        "target_time_ratio_max": 0.80,
        "target_memory_ratio_max": 1.5,
        "meets_time_target": meets_time,
        "meets_memory_target": meets_memory,
        "meets_all_targets": meets_time and meets_memory,
    }
    if output:
        Path(output).write_text(
            json.dumps(report, indent=2, ensure_ascii=False, sort_keys=True) + "\n",
            encoding="utf-8",
        )
    return report
