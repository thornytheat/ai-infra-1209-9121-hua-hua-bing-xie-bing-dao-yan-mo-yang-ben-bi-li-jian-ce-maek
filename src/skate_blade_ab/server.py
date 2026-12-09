"""Standard library ThreadingHTTPServer JSON API for skate_blade_ab."""

from __future__ import annotations

import argparse
from dataclasses import asdict
from http import HTTPStatus
from http.server import BaseHTTPRequestHandler, ThreadingHTTPServer
import json
import os
from typing import Any, Sequence

from skate_blade_ab.pipeline import SkateBladeAbEngine
from skate_blade_ab.blade_calibration_sheet import StaleCalibrationConflictError
from skate_blade_ab.skate_exp_registry import StaleVersionConflictError


ROUTE_MANIFEST = [
    {"method": "GET", "path": "/healthz", "description": "Service health, storage mode, and config_hash"},
    {"method": "GET", "path": "/routes", "description": "Available JSON API route inventory"},
    {"method": "GET", "path": "/api/experiments", "description": "List active and rolled-back experiments"},
    {"method": "POST", "path": "/api/experiments/publish", "description": "Publish experiment with expected_version lock"},
    {"method": "POST", "path": "/api/experiments/rollback", "description": "Roll back experiment to control arm"},
    {"method": "POST", "path": "/api/assign", "description": "Route requests and resolve mutex/orthogonal layers"},
    {"method": "POST", "path": "/api/srm/probe", "description": "Run Chi-square SRM and Welford edge-levelness probe"},
    {"method": "POST", "path": "/api/breaker/evaluate", "description": "Evaluate edge-bite rework guardrail and auto-trip"},
    {"method": "POST", "path": "/api/calibration/seal", "description": "Seal a pre-game calibration sheet bound to config_hash"},
    {"method": "POST", "path": "/api/breaker/calibrated-evaluate", "description": "Evaluate breaker through a sealed calibration sheet with stale guard"},
    {"method": "POST", "path": "/api/breaker/adjudicate", "description": "Per-skate stop-grinding adjudication for mixed batches"},
    {"method": "POST", "path": "/api/breaker/withdraw", "description": "Withdraw measurements and re-adjudicate stop-grind decisions"},
    {"method": "POST", "path": "/api/eval/uplift", "description": "Run LogSumExp, CUPED uplift, OOD, and arm eval"},
    {"method": "GET", "path": "/api/ledger/verify", "description": "Verify SHA-256 hash-chain ledger integrity"},
    {"method": "POST", "path": "/api/ledger/export", "description": "Atomically export ledger JSON snapshot"},
]


class SkateBladeAbHttpServer(ThreadingHTTPServer):
    """ThreadingHTTPServer holding a shared SkateBladeAbEngine instance."""

    daemon_threads = True

    def __init__(self, server_address: tuple[str, int], engine: SkateBladeAbEngine) -> None:
        self.engine = engine
        super().__init__(server_address, SkateBladeAbRequestHandler)


class SkateBladeAbRequestHandler(BaseHTTPRequestHandler):
    """JSON HTTP request handler dispatching to SkateBladeAbEngine."""

    server_version = "SkateBladeAbHTTP/0.1"

    def log_message(self, format: str, *args: Any) -> None:
        return

    def _send_json(self, status: int, payload: Any) -> None:
        raw = json.dumps(payload, ensure_ascii=False, sort_keys=True).encode("utf-8")
        self.send_response(status)
        self.send_header("Content-Type", "application/json; charset=utf-8")
        self.send_header("Content-Length", str(len(raw)))
        self.end_headers()
        self.wfile.write(raw)

    def _read_json_body(self) -> dict[str, Any]:
        length = int(self.headers.get("Content-Length", "0"))
        if length <= 0:
            return {}
        raw = self.rfile.read(length)
        data = json.loads(raw.decode("utf-8"))
        if not isinstance(data, dict):
            raise ValueError("JSON body must be an object")
        return data

    def do_GET(self) -> None:
        engine: SkateBladeAbEngine = self.server.engine  # type: ignore[attr-defined]
        path = self.path.split("?", 1)[0]
        try:
            if path == "/healthz":
                self._send_json(HTTPStatus.OK, engine.health_summary())
                return
            if path == "/routes":
                self._send_json(HTTPStatus.OK, {"routes": ROUTE_MANIFEST})
                return
            if path == "/api/experiments":
                exps = engine.registry.list_experiments()
                self._send_json(
                    HTTPStatus.OK,
                    {
                        "global_config_hash": engine.registry.current_global_config_hash(),
                        "experiments": [asdict(e) for e in exps],
                    },
                )
                return
            if path == "/api/ledger/verify":
                self._send_json(HTTPStatus.OK, engine.verify_ledger())
                return
            self._send_json(HTTPStatus.NOT_FOUND, {"error": "NOT_FOUND", "path": path})
        except Exception as exc:
            self._send_json(HTTPStatus.INTERNAL_SERVER_ERROR, {"error": type(exc).__name__, "detail": str(exc)})

    def do_POST(self) -> None:
        engine: SkateBladeAbEngine = self.server.engine  # type: ignore[attr-defined]
        path = self.path.split("?", 1)[0]
        try:
            body = self._read_json_body()
            if path == "/api/experiments/publish":
                spec = body.get("spec", body)
                expected_version = int(body["expected_version"])
                res = engine.publish_experiment(spec, expected_version=expected_version)
                self._send_json(HTTPStatus.OK, res)
                return
            if path == "/api/experiments/rollback":
                exp_key = str(body["exp_key"])
                expected_version = int(body["expected_version"])
                res = engine.rollback_experiment(exp_key, expected_version=expected_version)
                self._send_json(HTTPStatus.OK, res)
                return
            if path == "/api/assign":
                reqs = body.get("requests", [])
                extra = body.get("extra_experiments")
                reject_overlap = bool(body.get("reject_on_overlap", False))
                res = engine.assign_requests(reqs, extra_experiments=extra, reject_on_overlap=reject_overlap)
                self._send_json(HTTPStatus.OK, res)
                return
            if path == "/api/srm/probe":
                res = engine.probe_srm_and_edge(
                    exp_key=str(body["exp_key"]),
                    arm_counts=body.get("arm_counts", []),
                    edge_readings_by_arm=body.get("edge_readings_by_arm", {}),
                )
                self._send_json(HTTPStatus.OK, res)
                return
            if path == "/api/breaker/evaluate":
                res = engine.evaluate_breaker_and_trip(
                    exp_key=str(body["exp_key"]),
                    expected_version=int(body.get("expected_version", 1)),
                    arm_observations=body.get("arm_observations", []),
                    auto_rollback=bool(body.get("auto_rollback", True)),
                )
                self._send_json(HTTPStatus.OK, res)
                return
            if path == "/api/calibration/seal":
                res = engine.seal_calibration_sheet(body)
                self._send_json(HTTPStatus.OK, res)
                return
            if path == "/api/breaker/calibrated-evaluate":
                res = engine.evaluate_breaker_with_calibration(
                    exp_key=str(body["exp_key"]),
                    sheet_id=str(body["sheet_id"]),
                    arm_observations=body.get("arm_observations", []),
                    expected_version=body.get("expected_version"),
                    auto_rollback=bool(body.get("auto_rollback", False)),
                )
                self._send_json(HTTPStatus.OK, res)
                return
            if path == "/api/breaker/adjudicate":
                res = engine.adjudicate_mixed_batch(
                    exp_key=str(body["exp_key"]),
                    unit_observations=body.get("unit_observations", []),
                    streaming=bool(body.get("streaming", False)),
                )
                self._send_json(HTTPStatus.OK, res)
                return
            if path == "/api/breaker/withdraw":
                res = engine.withdraw_measurement_and_readjudicate(
                    exp_key=str(body["exp_key"]),
                    sheet_id=str(body["sheet_id"]),
                    measurement_ids=list(body.get("measurement_ids", [])),
                    reason=str(body.get("reason", "out-of-tolerance")),
                    replacement_observations=body.get("replacement_observations"),
                )
                self._send_json(HTTPStatus.OK, res)
                return
            if path == "/api/eval/uplift":
                res = engine.evaluate_uplift_and_guard(body)
                self._send_json(HTTPStatus.OK, res)
                return
            if path == "/api/ledger/export":
                output_path = str(body.get("output_path") or (engine.project_root / "runtime_data" / "ledger_snapshot.json"))
                res = engine.export_ledger(output_path)
                self._send_json(HTTPStatus.OK, res)
                return
            self._send_json(HTTPStatus.NOT_FOUND, {"error": "NOT_FOUND", "path": path})
        except StaleVersionConflictError as exc:
            self._send_json(
                HTTPStatus.CONFLICT,
                {
                    "error": "STALE_VERSION_CONFLICT",
                    "exp_key": exc.exp_key,
                    "expected_version": exc.expected_version,
                    "actual_version": exc.actual_version,
                },
            )
        except StaleCalibrationConflictError as exc:
            self._send_json(
                HTTPStatus.CONFLICT,
                {
                    "error": "STALE_CALIBRATION_CONFLICT",
                    "sheet_id": exc.sheet_id,
                    "sheet_config_hash": exc.sheet_config_hash,
                    "active_config_hash": exc.active_config_hash,
                },
            )
        except (KeyError, ValueError, json.JSONDecodeError) as exc:
            self._send_json(HTTPStatus.BAD_REQUEST, {"error": "BAD_REQUEST", "detail": str(exc)})
        except Exception as exc:
            self._send_json(HTTPStatus.INTERNAL_SERVER_ERROR, {"error": type(exc).__name__, "detail": str(exc)})


def create_server(
    host: str = "127.0.0.1",
    port: int = 8000,
    db_path: str | None = None,
) -> SkateBladeAbHttpServer:
    """Create configured ThreadingHTTPServer bound to host:port."""
    engine = SkateBladeAbEngine(db_path=db_path or os.environ.get("SKATE_AB_DB_PATH") or ":memory:")
    return SkateBladeAbHttpServer((host, port), engine)


def main(argv: Sequence[str] | None = None) -> int:
    """CLI entrypoint to launch the HTTP JSON API server."""
    parser = argparse.ArgumentParser(description="Start skate_blade_ab HTTP JSON server")
    parser.add_argument("--host", default=os.environ.get("SKATE_AB_HOST", "0.0.0.0"))
    parser.add_argument("--port", type=int, default=int(os.environ.get("SKATE_AB_PORT", "8000")))
    parser.add_argument("--db-path", default=os.environ.get("SKATE_AB_DB_PATH"))
    args = parser.parse_args(argv)

    httpd = create_server(host=args.host, port=args.port, db_path=args.db_path)
    try:
        httpd.serve_forever()
    except KeyboardInterrupt:
        pass
    finally:
        httpd.server_close()
        httpd.engine.store.close()
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
