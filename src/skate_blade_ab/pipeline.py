"""Top-level orchestration pipeline connecting all 8 skate_blade_ab subpackages."""

from __future__ import annotations

from dataclasses import asdict
import json
import os
from pathlib import Path
from typing import Any

from skate_blade_ab.blade_ab_ledger import (
    BladeAbLedgerService,
    LEDGER_ENTRY_ASSIGNMENT,
    LEDGER_ENTRY_BREAKER_TRIP,
    LEDGER_ENTRY_EXP_PUBLISH,
)
from skate_blade_ab.blade_calibration_sheet import BladeCalibrationSheetService
from skate_blade_ab.blade_uplift_eval import BladeUpliftEvalService, CupedObservation
from skate_blade_ab.edgebite_breaker_gate import (
    ArmReworkTelemetry,
    BladeUnitObservation,
    BreakerPolicyConfig,
    EdgeBiteBreakerGateService,
)
from skate_blade_ab.hollow_mutex_matrix import (
    HollowMutexMatrixService,
    MutexCandidateInput,
    MutexDomainPolicy,
)
from skate_blade_ab.rink_guard_eval import RinkGuardEvalService
from skate_blade_ab.rink_req_router import (
    ExperimentWindowSpec,
    RinkReqRouterService,
    RoutingRequestEnvelope,
)
from skate_blade_ab.rink_wal_store import RinkWalStore
from skate_blade_ab.rocker_srm_probe import ArmTrafficCount, RockerSrmProbeService
from skate_blade_ab.skate_exp_registry import (
    ExperimentRecord,
    SkateExpRegistryService,
)


def _default_project_root() -> Path:
    return Path(__file__).resolve().parents[2]


def _load_json(path: Path) -> dict[str, Any]:
    with path.open("r", encoding="utf-8") as handle:
        return json.load(handle)


class SkateBladeAbEngine:
    """End-to-end figure skate blade sharpening A/B routing and breaker engine."""

    def __init__(
        self,
        db_path: str | Path | None = None,
        policy_path: str | Path | None = None,
        layers_path: str | Path | None = None,
        fallback_on_error: bool = True,
    ) -> None:
        root = _default_project_root()
        resolved_policy = Path(
            policy_path or os.environ.get("SKATE_AB_POLICY_PATH") or (root / "configs" / "skate_ab_policy.json")
        )
        resolved_layers = Path(
            layers_path or os.environ.get("SKATE_AB_LAYERS_PATH") or (root / "configs" / "hollow_layers_seed.json")
        )
        resolved_db = str(
            db_path or os.environ.get("SKATE_AB_DB_PATH") or ":memory:"
        )

        self.project_root = root
        self.policy_cfg = _load_json(resolved_policy) if resolved_policy.is_file() else {}
        self.layers_cfg = _load_json(resolved_layers) if resolved_layers.is_file() else {}

        self.store = RinkWalStore(resolved_db, fallback_on_error=fallback_on_error)
        salt = str(os.environ.get("SKATE_AB_SALT") or self.policy_cfg.get("routing_salt", "rink-sharpen-2026-salt"))
        total_slots = int(self.policy_cfg.get("total_slots", 10000))

        self.router = RinkReqRouterService(routing_salt=salt, total_slots=total_slots)

        mutex_policies = [
            MutexDomainPolicy(
                mutex_domain=str(layer["mutex_domain"]),
                max_active_experiments=1,
                allow_orthogonal_coexist=True,
            )
            for layer in self.layers_cfg.get("layers", [])
        ]
        self.mutex_matrix = HollowMutexMatrixService(policies=mutex_policies)

        self.srm_probe = RockerSrmProbeService(
            srm_alpha=float(self.policy_cfg.get("srm_alpha", 0.001)),
            welford_eps=float(self.policy_cfg.get("welford_eps", 1e-9)),
        )

        breaker_cfg = BreakerPolicyConfig.from_dict(self.policy_cfg.get("breaker", {}))
        self.calibration_sheets = BladeCalibrationSheetService()
        self.breaker_gate = EdgeBiteBreakerGateService(
            policy=breaker_cfg,
            calibration_service=self.calibration_sheets,
        )

        eval_cfg = self.policy_cfg.get("eval", {})
        self.uplift_eval = BladeUpliftEvalService(
            default_temperature=float(eval_cfg.get("softmax_temperature", 1.25)),
            cuped_eps=float(eval_cfg.get("cuped_eps", 1e-9)),
        )
        self.guard_eval = RinkGuardEvalService(
            energy_threshold=float(eval_cfg.get("helmholtz_energy_threshold", -1.5)),
            temperature=float(eval_cfg.get("softmax_temperature", 1.25)),
            calibration_bins=int(eval_cfg.get("calibration_bins", 10)),
        )

        self.ledger = BladeAbLedgerService(store=self.store)
        self.registry = SkateExpRegistryService(
            store=self.store,
            mutex_service=self.mutex_matrix,
            breaker_service=self.breaker_gate,
            ledger_service=self.ledger,
        )
        for seed_exp in self.layers_cfg.get("experiments", []):
            self.registry.seed_if_absent(seed_exp)

        global_hash = self.registry.current_global_config_hash()
        self.mutex_matrix.invalidate_cache(new_config_hash=global_hash, reason="INIT_SEED")
        self.breaker_gate.invalidate_cache(new_config_hash=global_hash, reason="INIT_SEED")

    def _window_specs_from_registry(self) -> list[ExperimentWindowSpec]:
        records: list[ExperimentRecord] = self.registry.list_experiments()
        specs: list[ExperimentWindowSpec] = []
        for rec in records:
            specs.append(
                ExperimentWindowSpec.from_dict(
                    {
                        "exp_key": rec.exp_key,
                        "layer_id": rec.layer_id,
                        "mutex_domain": rec.mutex_domain,
                        "priority_rank": rec.priority_rank,
                        "specificity_score": rec.specificity_score,
                        "status": rec.status,
                        "version": rec.version,
                        "exp_start_utc": rec.exp_start_utc,
                        "exp_end_utc": rec.exp_end_utc,
                        "control_arm": rec.control_arm,
                        "arms": list(rec.arms),
                        "config_hash": rec.config_hash,
                    }
                )
            )
        return specs

    def assign_requests(
        self,
        raw_requests: list[dict[str, Any]],
        extra_experiments: list[dict[str, Any]] | None = None,
        reject_on_overlap: bool = False,
        record_ledger: bool = True,
    ) -> dict[str, Any]:
        """Route requests, arbitrate mutex/orthogonal layers, check OOD, and append ledger."""
        specs = self._window_specs_from_registry()
        if extra_experiments:
            specs.extend(ExperimentWindowSpec.from_dict(item) for item in extra_experiments)

        global_hash = self.registry.current_global_config_hash()
        envelopes = [
            RoutingRequestEnvelope(
                request_id=str(item["request_id"]),
                skater_id=str(item["skater_id"]),
                blade_serial=str(item.get("blade_serial", "")),
                discipline=str(item.get("discipline", "freestyle")),
                blade_profile=str(item.get("blade_profile", "parabolic")),
                requested_roh_mm=float(item.get("requested_roh_mm", 11.0)),
                rocker_radius_ft=float(item.get("rocker_radius_ft", 8.0)),
                ice_hardness_c=float(item.get("ice_hardness_c", -5.0)),
                request_ts_utc=str(item["request_ts_utc"]),
                unit_key_mode=str(item.get("unit_key_mode", "skater_id")),
            )
            for item in raw_requests
        ]

        batch_report = self.router.route_batch(envelopes, specs, reject_on_overlap=reject_on_overlap)
        decisions: list[dict[str, Any]] = []

        for item, env in zip(raw_requests, envelopes):
            req_id = env.request_id
            logits = item.get("logits")
            ood_res = None
            softmax_res = None
            if isinstance(logits, list) and logits:
                ood_res = self.guard_eval.evaluate_ood_sample(req_id, logits)
                softmax_res = self.uplift_eval.shifted_logsumexp_softmax(logits)

            cands = batch_report.candidates_by_request.get(req_id, ())
            mutex_inputs = [
                MutexCandidateInput(
                    request_id=c.request_id,
                    exp_key=c.exp_key,
                    layer_id=c.layer_id,
                    mutex_domain=c.mutex_domain,
                    priority_rank=c.priority_rank,
                    specificity_score=c.specificity_score,
                    arm_id=c.arm_id,
                    strategy=c.strategy,
                    slot=c.slot,
                    version=c.version,
                    config_hash=c.config_hash,
                    is_matched=c.is_matched,
                    reason_code=c.reason_code,
                )
                for c in cands
            ]
            arb = self.mutex_matrix.arbitrate(req_id, mutex_inputs, config_hash=global_hash)
            effective_view = self.mutex_matrix.inspect_effective_layers(arb)

            decision = {
                "request_id": req_id,
                "skater_id": env.skater_id,
                "config_hash": global_hash,
                "invalid_timestamp": batch_report.invalid_reasons.get(req_id),
                "effective_layers": effective_view,
                "suppressed_arms": [asdict(s) for s in arb.suppressed_arms],
                "conflicts": [asdict(c) for c in arb.conflict_entries],
                "view_digest": arb.view_digest,
                "cache_hit": arb.cache_hit,
                "ood_status": ood_res.status_code if ood_res else "NOT_SCORED",
                "is_ood": ood_res.is_ood if ood_res else False,
                "free_energy": ood_res.free_energy if ood_res else None,
                "tech_probs": list(softmax_res.probabilities) if softmax_res else [],
            }
            decisions.append(decision)
            if record_ledger:
                self.ledger.append_entry(
                    entry_type=LEDGER_ENTRY_ASSIGNMENT,
                    config_hash=global_hash,
                    payload={
                        "request_id": req_id,
                        "skater_id": env.skater_id,
                        "effective_layers": effective_view,
                        "view_digest": arb.view_digest,
                        "ood_status": decision["ood_status"],
                    },
                )

        return {
            "global_config_hash": global_hash,
            "total_requests": batch_report.total_requests,
            "matched_requests": batch_report.matched_requests,
            "rejected_requests": batch_report.rejected_requests,
            "window_conflicts": [asdict(c) for c in batch_report.conflicts],
            "decisions": decisions,
        }

    def probe_srm_and_edge(
        self,
        exp_key: str,
        arm_counts: list[dict[str, Any]],
        edge_readings_by_arm: dict[str, list[float]],
    ) -> dict[str, Any]:
        """Run SRM Chi-square check and Welford edge-levelness stability check."""
        counts = [
            ArmTrafficCount(
                arm_id=str(c["arm_id"]),
                observed_count=int(c["observed_count"]),
                expected_ratio=float(c["expected_ratio"]),
            )
            for c in arm_counts
        ]
        rep = self.srm_probe.probe_experiment(exp_key, counts, edge_readings_by_arm)
        return {
            "exp_key": rep.exp_key,
            "overall_healthy": rep.overall_healthy,
            "warnings": list(rep.warnings),
            "srm_result": asdict(rep.srm_result),
            "edge_reports": {k: asdict(v) for k, v in rep.edge_reports.items()},
        }

    def evaluate_breaker_and_trip(
        self,
        exp_key: str,
        expected_version: int,
        arm_observations: list[dict[str, Any]],
        auto_rollback: bool = True,
    ) -> dict[str, Any]:
        """Evaluate edge-bite rework telemetry, trip breaker, and roll back via optimistic lock."""
        exp_rec = self.registry.get_experiment(exp_key)
        control_arm = exp_rec.control_arm if exp_rec is not None else "ctrl_standard_roh"
        global_hash = self.registry.current_global_config_hash()

        telemetry_items: list[ArmReworkTelemetry] = []
        edge_reports: dict[str, Any] = {}
        for obs in arm_observations:
            arm_id = str(obs["arm_id"])
            readings = [float(x) for x in obs.get("edge_levelness_readings_mm", [])]
            mean_delta = 0.0
            if readings:
                edge_rep = self.srm_probe.analyze_edge_levelness(arm_id, readings)
                edge_reports[arm_id] = asdict(edge_rep)
                # Edge delta relative to baseline sensor offset if high offset is present
                mean_delta = abs(edge_rep.mean_mm - round(edge_rep.mean_mm)) if edge_rep.mean_mm > 10.0 else edge_rep.mean_mm
            else:
                mean_delta = float(obs.get("mean_edge_delta_mm", 0.0))
            telemetry_items.append(
                ArmReworkTelemetry(
                    arm_id=arm_id,
                    total_jobs=int(obs["total_jobs"]),
                    rework_count=int(obs["rework_count"]),
                    mean_edge_delta_mm=mean_delta,
                    is_control=(arm_id == control_arm),
                )
            )

        verdicts = self.breaker_gate.evaluate_experiment_arms(
            exp_key=exp_key,
            observations=telemetry_items,
            control_arm_id=control_arm,
            config_hash=global_hash,
            use_cache=True,
        )

        tripped = [v for v in verdicts if v.should_trip]
        rollback_result = None
        if tripped and auto_rollback and exp_rec is not None:
            mutation = self.registry.trip_and_rollback(exp_key, expected_version=expected_version)
            rollback_result = {
                "exp_key": mutation.experiment.exp_key,
                "new_version": mutation.experiment.version,
                "new_status": mutation.experiment.status,
                "global_config_hash": mutation.global_config_hash,
                "notified_targets": list(mutation.invalidation_event.notified_targets),
                "cleared_cache_entries": mutation.cleared_cache_entries,
            }
            for v in tripped:
                if v.certificate is not None:
                    self.ledger.append_entry(
                        entry_type=LEDGER_ENTRY_BREAKER_TRIP,
                        config_hash=mutation.global_config_hash,
                        payload=asdict(v.certificate),
                    )

        return {
            "exp_key": exp_key,
            "control_arm": control_arm,
            "tripped_count": len(tripped),
            "verdicts": [asdict(v) for v in verdicts],
            "edge_reports": edge_reports,
            "rollback_result": rollback_result,
        }

    def seal_calibration_sheet(self, sheet_payload: dict[str, Any]) -> dict[str, Any]:
        """Seal a pre-game calibration sheet bound to the active global config_hash."""
        global_hash = self.registry.current_global_config_hash()
        sheet = self.calibration_sheets.seal_sheet(
            sheet_id=str(sheet_payload["sheet_id"]),
            exp_key=str(sheet_payload["exp_key"]),
            config_hash=str(sheet_payload.get("config_hash") or global_hash),
            measurements=sheet_payload.get("measurements", []),
            source_unit=str(sheet_payload.get("source_unit", "mm")),
            gauge_zero_offset=float(sheet_payload.get("gauge_zero_offset", 0.0)),
        )
        return {
            "sheet_id": sheet.sheet_id,
            "exp_key": sheet.exp_key,
            "config_hash": sheet.config_hash,
            "status": sheet.status,
            "fingerprint": self.calibration_sheets.sheet_fingerprint(sheet),
            "measurement_count": len(sheet.measurements),
        }

    def evaluate_breaker_with_calibration(
        self,
        exp_key: str,
        sheet_id: str,
        arm_observations: list[dict[str, Any]],
        expected_version: int | None = None,
        auto_rollback: bool = False,
    ) -> dict[str, Any]:
        """Evaluate the breaker reading telemetry through a sealed calibration sheet.

        All readings are normalized to offset-free millimetres via the sheet before the
        guardrail math, guaranteeing unit/zero-point invariant verdicts. A stale sheet
        (bound to an old config_hash after a concurrent republish) is rejected and can
        never sign a rollback.
        """
        global_hash = self.registry.current_global_config_hash()
        sheet = self.calibration_sheets.require_current_sheet(sheet_id, global_hash)
        exp_rec = self.registry.get_experiment(exp_key)
        control_arm = exp_rec.control_arm if exp_rec is not None else "ctrl_standard_roh"

        telemetry_items: list[ArmReworkTelemetry] = []
        normalized_by_arm: dict[str, list[float]] = {}
        for obs in arm_observations:
            arm_id = str(obs["arm_id"])
            readings = [float(x) for x in obs.get("edge_levelness_readings_mm", [])]
            unit = str(obs.get("unit", sheet.source_unit))
            offset = float(obs.get("gauge_zero_offset", sheet.gauge_zero_offset))
            normalized = [
                self.calibration_sheets.normalize_reading(raw, unit, offset) for raw in readings
            ]
            normalized_by_arm[arm_id] = normalized
            mean_delta = sum(normalized) / len(normalized) if normalized else float(
                obs.get("mean_edge_delta_mm", 0.0)
            )
            telemetry_items.append(
                ArmReworkTelemetry(
                    arm_id=arm_id,
                    total_jobs=int(obs["total_jobs"]),
                    rework_count=int(obs["rework_count"]),
                    mean_edge_delta_mm=mean_delta,
                    is_control=(arm_id == control_arm),
                )
            )

        verdicts = []
        control = next((t for t in telemetry_items if t.arm_id == control_arm), None)
        for treatment in telemetry_items:
            if control is not None and treatment.arm_id == control.arm_id:
                continue
            # Every trip is signed through the stale-calibration guard, so only a current
            # sheet can ever produce a rollback certificate.
            verdicts.append(
                self.breaker_gate.evaluate_arm(
                    exp_key=exp_key,
                    treatment=treatment,
                    control=control,
                    config_hash=global_hash,
                    use_cache=False,
                    calibration_sheet_id=sheet_id,
                )
            )

        tripped = [v for v in verdicts if v.should_trip]
        rollback_result = None
        if tripped and auto_rollback and exp_rec is not None and expected_version is not None:
            mutation = self.registry.trip_and_rollback(exp_key, expected_version=expected_version)
            rollback_result = {
                "exp_key": mutation.experiment.exp_key,
                "new_version": mutation.experiment.version,
                "new_status": mutation.experiment.status,
                "global_config_hash": mutation.global_config_hash,
            }
            for v in tripped:
                if v.certificate is not None:
                    self.ledger.append_entry(
                        entry_type=LEDGER_ENTRY_BREAKER_TRIP,
                        config_hash=mutation.global_config_hash,
                        payload=asdict(v.certificate),
                    )

        return {
            "exp_key": exp_key,
            "sheet_id": sheet_id,
            "calibration_fingerprint": self.calibration_sheets.sheet_fingerprint(sheet),
            "config_hash": global_hash,
            "control_arm": control_arm,
            "normalized_edge_series_mm": normalized_by_arm,
            "tripped_count": len(tripped),
            "verdicts": [asdict(v) for v in verdicts],
            "rollback_result": rollback_result,
        }

    def adjudicate_mixed_batch(
        self,
        exp_key: str,
        unit_observations: list[dict[str, Any]],
        streaming: bool = False,
    ) -> dict[str, Any]:
        """Adjudicate a mixed batch of confirmed edge-bite and thin-evidence rocker jumps."""
        global_hash = self.registry.current_global_config_hash()
        observations = [
            BladeUnitObservation(
                unit_key=str(item["unit_key"]),
                arm_id=str(item["arm_id"]),
                total_jobs=int(item["total_jobs"]),
                edge_bite_evidence=int(item.get("edge_bite_evidence", 0)),
                rocker_jump_flags=int(item.get("rocker_jump_flags", 0)),
                rework_count=int(item.get("rework_count", 0)),
                mean_edge_delta_mm=float(item.get("mean_edge_delta_mm", 0.0)),
                measurement_id=str(item.get("measurement_id", "")),
            )
            for item in unit_observations
        ]
        if streaming:
            report = self.breaker_gate.adjudicate_batch_streaming(
                exp_key, iter(observations), config_hash=global_hash
            )
        else:
            report = self.breaker_gate.adjudicate_batch(exp_key, observations, config_hash=global_hash)
        return {
            "exp_key": exp_key,
            "config_hash": global_hash,
            "total_units": report.total_units,
            "halted_count": report.halted_count,
            "released_count": report.released_count,
            "inconclusive_count": report.inconclusive_count,
            "withdrawn_count": report.withdrawn_count,
            "halted_unit_keys": list(report.halted_unit_keys),
            "unit_verdicts": [asdict(v) for v in report.unit_verdicts],
        }

    def withdraw_measurement_and_readjudicate(
        self,
        exp_key: str,
        sheet_id: str,
        measurement_ids: list[str],
        reason: str,
        replacement_observations: list[dict[str, Any]] | None = None,
    ) -> dict[str, Any]:
        """Withdraw out-of-tolerance measurements and re-adjudicate affected stop-grind decisions."""
        global_hash = self.registry.current_global_config_hash()
        withdrawn_records = []
        for measurement_id in measurement_ids:
            rec = self.calibration_sheets.withdraw_measurement(sheet_id, measurement_id, reason)
            withdrawn_records.append(asdict(rec))
            self.ledger.append_entry(
                entry_type=LEDGER_ENTRY_BREAKER_TRIP,
                config_hash=global_hash,
                payload={
                    "event": "MEASUREMENT_WITHDRAWN",
                    "sheet_id": sheet_id,
                    "measurement_id": measurement_id,
                    "reason": reason,
                },
            )

        replacements = None
        if replacement_observations:
            replacements = [
                BladeUnitObservation(
                    unit_key=str(item["unit_key"]),
                    arm_id=str(item["arm_id"]),
                    total_jobs=int(item["total_jobs"]),
                    edge_bite_evidence=int(item.get("edge_bite_evidence", 0)),
                    rocker_jump_flags=int(item.get("rocker_jump_flags", 0)),
                    rework_count=int(item.get("rework_count", 0)),
                    mean_edge_delta_mm=float(item.get("mean_edge_delta_mm", 0.0)),
                    measurement_id=str(item.get("measurement_id", "")),
                )
                for item in replacement_observations
            ]

        report = self.breaker_gate.re_adjudicate_after_withdrawal(
            exp_key=exp_key,
            sheet_id=sheet_id,
            withdrawn_measurement_ids=measurement_ids,
            replacement_observations=replacements,
            config_hash=global_hash,
        )
        for verdict in report.unit_verdicts:
            self.ledger.append_entry(
                entry_type=LEDGER_ENTRY_BREAKER_TRIP,
                config_hash=global_hash,
                payload={
                    "event": "STOP_GRIND_READJUDICATED",
                    "unit_key": verdict.unit_key,
                    "decision_key": verdict.decision_key,
                    "decision_status": verdict.decision_status,
                    "should_halt": verdict.should_halt,
                    "status_code": verdict.status_code,
                },
            )
        return {
            "exp_key": exp_key,
            "sheet_id": sheet_id,
            "config_hash": global_hash,
            "withdrawn_measurements": withdrawn_records,
            "affected_unit_keys": list(report.affected_unit_keys),
            "vacated_decisions": list(report.vacated_decisions),
            "reaffirmed_decisions": list(report.reaffirmed_decisions),
            "revised_decisions": list(report.revised_decisions),
            "halted_unit_keys": list(report.halted_unit_keys),
            "released_unit_keys": list(report.released_unit_keys),
            "unit_verdicts": [asdict(v) for v in report.unit_verdicts],
        }

    def evaluate_uplift_and_guard(self, eval_payload: dict[str, Any]) -> dict[str, Any]:
        """Run shifted LogSumExp parity check, CUPED uplift, Helmholtz OOD, and safe arm eval."""
        logit_checks: list[dict[str, Any]] = []
        for sample in eval_payload.get("extreme_logit_samples", []):
            logits = [float(x) for x in sample["logits"]]
            parity = self.uplift_eval.verify_against_decimal_oracle(logits)
            scored = self.uplift_eval.shifted_logsumexp_softmax(logits)
            logit_checks.append(
                {
                    "sample_id": sample["sample_id"],
                    "status_code": scored.status_code,
                    "log_sum_exp": scored.log_sum_exp,
                    "probabilities": list(scored.probabilities),
                    "decimal_parity": asdict(parity),
                }
            )

        ood_checks: list[dict[str, Any]] = []
        for sample in eval_payload.get("ood_probe_samples", []):
            logits = [float(x) for x in sample["logits"]]
            ood = self.guard_eval.evaluate_ood_sample(str(sample["sample_id"]), logits)
            ood_checks.append(asdict(ood))

        cuped_raw = eval_payload.get("cuped_observations", {})
        ctrl_obs = [
            CupedObservation(pre_x=float(x["pre_x"]), post_y=float(x["post_y"]))
            for x in cuped_raw.get("control", [])
        ]
        trt_obs = [
            CupedObservation(pre_x=float(x["pre_x"]), post_y=float(x["post_y"]))
            for x in cuped_raw.get("treatment", [])
        ]
        cuped_report = self.uplift_eval.compute_cuped_uplift(ctrl_obs, trt_obs)

        buckets = eval_payload.get("arm_ranking_buckets", {})
        multi_eval = self.guard_eval.evaluate_all_arms(buckets)

        return {
            "extreme_logit_checks": logit_checks,
            "ood_checks": ood_checks,
            "cuped_report": asdict(cuped_report),
            "arm_evaluation": {
                "total_arms": multi_eval.total_arms,
                "valid_arms": multi_eval.valid_arms,
                "empty_arm_count": multi_eval.empty_arm_count,
                "zero_positive_arm_count": multi_eval.zero_positive_arm_count,
                "macro_f1": multi_eval.macro_f1,
                "macro_pr_auc": multi_eval.macro_pr_auc,
                "macro_ndcg": multi_eval.macro_ndcg,
                "micro_f1": multi_eval.micro_f1,
                "status_codes_by_arm": multi_eval.status_codes_by_arm,
                "arm_results": {k: asdict(v) for k, v in multi_eval.arm_results.items()},
            },
        }

    def publish_experiment(self, spec: dict[str, Any], expected_version: int) -> dict[str, Any]:
        """Publish or update experiment under optimistic lock and log to ledger."""
        res = self.registry.publish_experiment(spec, expected_version=expected_version)
        self.ledger.append_entry(
            entry_type=LEDGER_ENTRY_EXP_PUBLISH,
            config_hash=res.global_config_hash,
            payload={
                "exp_key": res.experiment.exp_key,
                "version": res.experiment.version,
                "status": res.experiment.status,
            },
        )
        return {
            "experiment": asdict(res.experiment),
            "global_config_hash": res.global_config_hash,
            "invalidation_event": asdict(res.invalidation_event),
            "cleared_cache_entries": res.cleared_cache_entries,
        }

    def rollback_experiment(self, exp_key: str, expected_version: int) -> dict[str, Any]:
        """Manually roll back an experiment under optimistic lock."""
        res = self.registry.rollback_experiment(exp_key, expected_version=expected_version)
        self.ledger.append_entry(
            entry_type=LEDGER_ENTRY_BREAKER_TRIP,
            config_hash=res.global_config_hash,
            payload={
                "exp_key": res.experiment.exp_key,
                "version": res.experiment.version,
                "reason": res.invalidation_event.trigger_reason,
            },
        )
        return {
            "experiment": asdict(res.experiment),
            "global_config_hash": res.global_config_hash,
            "invalidation_event": asdict(res.invalidation_event),
            "cleared_cache_entries": res.cleared_cache_entries,
        }

    def verify_ledger(self) -> dict[str, Any]:
        """Verify SHA-256 hash chain integrity."""
        return asdict(self.ledger.verify_chain())

    def export_ledger(self, output_path: str | Path) -> dict[str, Any]:
        """Export full ledger atomically to JSON."""
        snap = self.ledger.export_snapshot_atomic(output_path)
        return {
            "export_path": snap.export_path,
            "exported_at_utc": snap.exported_at_utc,
            "active_config_hash": snap.active_config_hash,
            "entries_exported": snap.entries_exported,
            "verification": asdict(snap.verification),
        }

    def health_summary(self) -> dict[str, Any]:
        """Return runtime status for /healthz and operational checks."""
        return {
            "status": "ok",
            "service": "skate_blade_ab",
            "global_config_hash": self.registry.current_global_config_hash(),
            "storage": self.store.status_snapshot(),
            "mutex_cache": self.mutex_matrix.cache_stats(),
            "breaker_cache": self.breaker_gate.cache_stats(),
            "ledger_cache": self.ledger.cache_stats(),
        }

    def run_demo(self) -> dict[str, Any]:
        """Run clean assignment, evaluation, and ledger verification demo."""
        assign_data = _load_json(self.project_root / "sample_data" / "blade_assign_requests.json")
        eval_data = _load_json(self.project_root / "sample_data" / "skate_ab_eval.json")
        assign_res = self.assign_requests(assign_data["requests"])
        eval_res = self.evaluate_uplift_and_guard(eval_data)
        ledger_res = self.verify_ledger()
        return {
            "mode": "demo",
            "assignment": assign_res,
            "evaluation": eval_res,
            "ledger_verification": ledger_res,
            "health": self.health_summary(),
        }

    def run_degraded_scenario(self) -> dict[str, Any]:
        """Run dirty telemetry, overlapping window, breaker trip, and OOD/empty-arm evaluation."""
        dirty_data = _load_json(self.project_root / "sample_data" / "edgebite_dirty_breaker.json")
        eval_data = _load_json(self.project_root / "sample_data" / "skate_ab_eval.json")

        overlap_specs = [
            ExperimentWindowSpec.from_dict(
                {
                    "exp_key": w["exp_key"],
                    "layer_id": w["layer_id"],
                    "mutex_domain": "blade_geometry_mutex",
                    "priority_rank": 80,
                    "specificity_score": 10,
                    "status": "ACTIVE",
                    "version": 1,
                    "exp_start_utc": w["exp_start_utc"],
                    "exp_end_utc": w["exp_end_utc"],
                    "control_arm": "ctrl",
                    "arms": [
                        {"arm_id": "ctrl", "slot_start": w["slot_start"], "slot_end": w["slot_end"], "target_ratio": 0.5}
                    ],
                }
            )
            for w in dirty_data.get("overlapping_windows", [])
        ]
        overlaps = [asdict(c) for c in self.router.detect_window_overlaps(overlap_specs)]

        breaker_res = self.evaluate_breaker_and_trip(
            exp_key=str(dirty_data["exp_key"]),
            expected_version=int(dirty_data["expected_version"]),
            arm_observations=dirty_data["arm_observations"],
            auto_rollback=True,
        )
        eval_res = self.evaluate_uplift_and_guard(eval_data)
        ledger_res = self.verify_ledger()
        return {
            "mode": "degraded",
            "detected_overlaps": overlaps,
            "breaker_and_rollback": breaker_res,
            "evaluation": eval_res,
            "ledger_verification": ledger_res,
            "health": self.health_summary(),
        }
