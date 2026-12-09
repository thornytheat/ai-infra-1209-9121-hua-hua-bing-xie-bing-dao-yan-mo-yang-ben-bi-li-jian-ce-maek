"""Command-line interface for the skate_blade_ab routing and circuit-breaker engine."""

from __future__ import annotations

import argparse
import json
from pathlib import Path
import sys
from typing import Any, Sequence

from skate_blade_ab.pipeline import SkateBladeAbEngine
from skate_blade_ab.blade_calibration_sheet import StaleCalibrationConflictError
from skate_blade_ab.skate_exp_registry import StaleVersionConflictError


def _print_json(payload: Any) -> None:
    print(json.dumps(payload, indent=2, ensure_ascii=False, sort_keys=True))


def _load_json_file(path: str) -> dict[str, Any]:
    with Path(path).open("r", encoding="utf-8") as handle:
        return json.load(handle)


def build_parser() -> argparse.ArgumentParser:
    """Construct CLI argument parser with domain subcommands."""
    parser = argparse.ArgumentParser(
        prog="skate_blade_ab",
        description="Figure skate blade sharpening A/B mutex router and edge-bite rework breaker CLI",
    )
    parser.add_argument("--db-path", default=":memory:", help="SQLite WAL file path or :memory:")
    parser.add_argument("--policy-path", default=None, help="Override skate_ab_policy.json path")
    parser.add_argument("--layers-path", default=None, help="Override hollow_layers_seed.json path")

    sub = parser.add_subparsers(dest="command", required=True)

    sub.add_parser("demo", help="Run clean end-to-end routing, evaluation, and ledger verification")
    sub.add_parser("degraded", help="Run dirty breaker telemetry, overlap conflict, and OOD/empty-arm scenario")

    p_assign = sub.add_parser("assign", help="Assign a JSON batch of sharpening requests")
    p_assign.add_argument("--input", required=True, help="Path to request batch JSON")
    p_assign.add_argument("--reject-overlap", action="store_true", help="Quarantine overlapped experiments")

    p_breaker = sub.add_parser("breaker", help="Evaluate rework guardrail telemetry and auto-trip if breached")
    p_breaker.add_argument("--input", required=True, help="Path to breaker telemetry JSON")
    p_breaker.add_argument("--no-rollback", action="store_true", help="Evaluate without modifying registry")

    p_calib = sub.add_parser("calibrate", help="Seal a pre-game calibration sheet (unit/zero-point bound)")
    p_calib.add_argument("--input", required=True, help="Path to calibration sheet JSON")

    p_cal_breaker = sub.add_parser(
        "calibrated-breaker",
        help="Evaluate the breaker through a sealed calibration sheet with stale-version guard",
    )
    p_cal_breaker.add_argument("--input", required=True, help="Path to calibrated breaker request JSON")
    p_cal_breaker.add_argument("--no-rollback", action="store_true", help="Evaluate without modifying registry")

    p_batch = sub.add_parser("adjudicate", help="Per-skate stop-grinding adjudication for a mixed batch")
    p_batch.add_argument("--input", required=True, help="Path to mixed-batch unit observations JSON")
    p_batch.add_argument("--streaming", action="store_true", help="Use bounded-memory streaming path")

    p_withdraw = sub.add_parser(
        "withdraw", help="Withdraw out-of-tolerance measurements and re-adjudicate stop-grind decisions"
    )
    p_withdraw.add_argument("--input", required=True, help="Path to withdrawal request JSON")

    p_bench = sub.add_parser("bench", help="Run the 100k-skate stop-grinding performance benchmark")
    p_bench.add_argument("--size", type=int, default=100_000)
    p_bench.add_argument("--runs", type=int, default=3)
    p_bench.add_argument("--output", default=None, help="Optional JSON report output path")

    p_uplift = sub.add_parser("uplift", help="Run LogSumExp parity, CUPED uplift, OOD, and arm ranking eval")
    p_uplift.add_argument("--input", required=True, help="Path to eval JSON payload")

    p_reg = sub.add_parser("registry", help="Inspect, publish, or roll back experiments")
    reg_sub = p_reg.add_subparsers(dest="reg_action", required=True)
    reg_sub.add_parser("list", help="List all experiments in WAL registry")

    p_pub = reg_sub.add_parser("publish", help="Publish experiment JSON with expected_version lock")
    p_pub.add_argument("--spec", required=True, help="Path to experiment spec JSON")
    p_pub.add_argument("--expected-version", type=int, required=True, help="Optimistic lock expected_version")

    p_rb = reg_sub.add_parser("rollback", help="Roll back an experiment to its control arm")
    p_rb.add_argument("--exp-key", required=True, help="Experiment key")
    p_rb.add_argument("--expected-version", type=int, required=True, help="Optimistic lock expected_version")

    p_led = sub.add_parser("ledger", help="Verify or atomically export the SHA-256 ledger")
    led_sub = p_led.add_subparsers(dest="led_action", required=True)
    led_sub.add_parser("verify", help="Verify full SHA-256 hash chain")
    p_exp = led_sub.add_parser("export", help="Atomically export ledger JSON snapshot")
    p_exp.add_argument("--output", required=True, help="Destination JSON file path")

    return parser


def main(argv: Sequence[str] | None = None) -> int:
    """CLI entrypoint returning exit code 0 on success."""
    parser = build_parser()
    args = parser.parse_args(argv)
    engine = SkateBladeAbEngine(
        db_path=args.db_path,
        policy_path=args.policy_path,
        layers_path=args.layers_path,
    )

    try:
        if args.command == "demo":
            _print_json(engine.run_demo())
            return 0
        if args.command == "degraded":
            _print_json(engine.run_degraded_scenario())
            return 0
        if args.command == "assign":
            payload = _load_json_file(args.input)
            reqs = payload.get("requests", payload if isinstance(payload, list) else [])
            _print_json(engine.assign_requests(reqs, reject_on_overlap=args.reject_overlap))
            return 0
        if args.command == "breaker":
            payload = _load_json_file(args.input)
            _print_json(
                engine.evaluate_breaker_and_trip(
                    exp_key=str(payload["exp_key"]),
                    expected_version=int(payload["expected_version"]),
                    arm_observations=payload["arm_observations"],
                    auto_rollback=not args.no_rollback,
                )
            )
            return 0
        if args.command == "calibrate":
            payload = _load_json_file(args.input)
            _print_json(engine.seal_calibration_sheet(payload))
            return 0
        if args.command == "calibrated-breaker":
            payload = _load_json_file(args.input)
            _print_json(
                engine.evaluate_breaker_with_calibration(
                    exp_key=str(payload["exp_key"]),
                    sheet_id=str(payload["sheet_id"]),
                    arm_observations=payload["arm_observations"],
                    expected_version=payload.get("expected_version"),
                    auto_rollback=not args.no_rollback,
                )
            )
            return 0
        if args.command == "adjudicate":
            payload = _load_json_file(args.input)
            _print_json(
                engine.adjudicate_mixed_batch(
                    exp_key=str(payload["exp_key"]),
                    unit_observations=payload["unit_observations"],
                    streaming=bool(args.streaming),
                )
            )
            return 0
        if args.command == "withdraw":
            payload = _load_json_file(args.input)
            _print_json(
                engine.withdraw_measurement_and_readjudicate(
                    exp_key=str(payload["exp_key"]),
                    sheet_id=str(payload["sheet_id"]),
                    measurement_ids=list(payload["measurement_ids"]),
                    reason=str(payload.get("reason", "out-of-tolerance")),
                    replacement_observations=payload.get("replacement_observations"),
                )
            )
            return 0
        if args.command == "bench":
            from skate_blade_ab.benchmark import run_benchmark
            report = run_benchmark(size=args.size, runs=args.runs, output=args.output)
            _print_json(report)
            return 0 if report["meets_all_targets"] else 2
        if args.command == "uplift":
            payload = _load_json_file(args.input)
            _print_json(engine.evaluate_uplift_and_guard(payload))
            return 0
        if args.command == "registry":
            if args.reg_action == "list":
                exps = engine.registry.list_experiments()
                _print_json(
                    {
                        "global_config_hash": engine.registry.current_global_config_hash(),
                        "experiments": [
                            {
                                "exp_key": e.exp_key,
                                "layer_id": e.layer_id,
                                "status": e.status,
                                "version": e.version,
                                "config_hash": e.config_hash,
                            }
                            for e in exps
                        ],
                    }
                )
                return 0
            if args.reg_action == "publish":
                spec = _load_json_file(args.spec)
                _print_json(engine.publish_experiment(spec, expected_version=args.expected_version))
                return 0
            if args.reg_action == "rollback":
                _print_json(engine.rollback_experiment(args.exp_key, expected_version=args.expected_version))
                return 0
        if args.command == "ledger":
            if args.led_action == "verify":
                _print_json(engine.verify_ledger())
                return 0
            if args.led_action == "export":
                _print_json(engine.export_ledger(args.output))
                return 0
    except StaleVersionConflictError as exc:
        _print_json(
            {
                "error": "STALE_VERSION_CONFLICT",
                "exp_key": exc.exp_key,
                "expected_version": exc.expected_version,
                "actual_version": exc.actual_version,
            }
        )
        return 2
    except StaleCalibrationConflictError as exc:
        _print_json(
            {
                "error": "STALE_CALIBRATION_CONFLICT",
                "sheet_id": exc.sheet_id,
                "sheet_config_hash": exc.sheet_config_hash,
                "active_config_hash": exc.active_config_hash,
            }
        )
        return 2
    except Exception as exc:
        _print_json({"error": type(exc).__name__, "detail": str(exc)})
        return 1
    finally:
        engine.store.close()
    return 0


if __name__ == "__main__":
    sys.exit(main())
