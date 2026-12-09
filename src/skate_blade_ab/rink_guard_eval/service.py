"""Helmholtz free-energy OOD gate, temperature calibration ECE, and empty-arm safe evaluator."""

from __future__ import annotations

import math
from typing import Mapping, Sequence

from .contracts import (
    ArmRankingBucketResult,
    CalibrationSummary,
    EVAL_STATUS_EMPTY_ARM,
    EVAL_STATUS_NO_PRED_POS,
    EVAL_STATUS_OK,
    EVAL_STATUS_ZERO_POSITIVES,
    MultiArmEvaluationReport,
    OOD_STATUS_EMPTY,
    OOD_STATUS_IN_DIST,
    OOD_STATUS_REJECTED,
    OodDetectionResult,
)


class RinkGuardEvalService:
    """Guards technician recommendation against OOD requests and zero-denominator eval traps."""

    def __init__(
        self,
        energy_threshold: float = -1.5,
        temperature: float = 1.25,
        calibration_bins: int = 10,
    ) -> None:
        if temperature <= 0.0 or not math.isfinite(temperature):
            raise ValueError("temperature must be finite and > 0")
        if calibration_bins < 2:
            raise ValueError("calibration_bins must be >= 2")
        self.energy_threshold = float(energy_threshold)
        self.temperature = float(temperature)
        self.calibration_bins = int(calibration_bins)

    @staticmethod
    def _shifted_lse_and_probs(logits: Sequence[float], temperature: float) -> tuple[float, tuple[float, ...]]:
        scaled = [float(x) / temperature for x in logits]
        m = max(scaled)
        exps = [math.exp(s - m) for s in scaled]
        sum_exp = math.fsum(exps)
        lse = m + math.log(sum_exp)
        probs = tuple(math.exp(s - lse) for s in scaled)
        return lse, probs

    def evaluate_ood_sample(
        self,
        sample_id: str,
        logits: Sequence[float],
        energy_threshold_override: float | None = None,
        temperature_override: float | None = None,
    ) -> OodDetectionResult:
        """Compute Helmholtz free energy F(z) = -T * LogSumExp(z/T) and reject OOD inputs."""
        threshold = self.energy_threshold if energy_threshold_override is None else float(energy_threshold_override)
        temp = self.temperature if temperature_override is None else float(temperature_override)
        if temp <= 0.0 or not math.isfinite(temp):
            raise ValueError("temperature must be finite and > 0")

        finite_logits = [float(x) for x in logits if math.isfinite(x)]
        if not finite_logits:
            return OodDetectionResult(
                sample_id=sample_id,
                free_energy=0.0,
                energy_threshold=threshold,
                temperature=temp,
                top_confidence=0.0,
                probabilities=(),
                is_ood=True,
                status_code=OOD_STATUS_EMPTY,
                rejection_reason="NO_FINITE_LOGITS",
            )

        lse_scaled, probs = self._shifted_lse_and_probs(finite_logits, temp)
        free_energy = -temp * lse_scaled
        top_conf = max(probs)
        is_ood = free_energy > threshold
        return OodDetectionResult(
            sample_id=sample_id,
            free_energy=free_energy,
            energy_threshold=threshold,
            temperature=temp,
            top_confidence=top_conf,
            probabilities=probs,
            is_ood=is_ood,
            status_code=OOD_STATUS_REJECTED if is_ood else OOD_STATUS_IN_DIST,
            rejection_reason="HELMHOLTZ_ENERGY_EXCEEDED" if is_ood else "",
        )

    def compute_ece(
        self,
        logits_batch: Sequence[Sequence[float]],
        labels: Sequence[int],
        temperature: float = 1.0,
        num_bins: int | None = None,
    ) -> float:
        """Compute Expected Calibration Error across confidence bins."""
        bins = self.calibration_bins if num_bins is None else int(num_bins)
        n = min(len(logits_batch), len(labels))
        if n == 0:
            return 0.0

        bin_totals = [0] * bins
        bin_conf_sum = [0.0] * bins
        bin_acc_sum = [0.0] * bins

        for logits, label in zip(logits_batch, labels):
            if not logits:
                continue
            _, probs = self._shifted_lse_and_probs(logits, temperature)
            pred_idx = max(range(len(probs)), key=lambda idx: probs[idx])
            conf = probs[pred_idx]
            acc = 1.0 if pred_idx == int(label) else 0.0
            bin_idx = min(bins - 1, max(0, int(conf * bins)))
            bin_totals[bin_idx] += 1
            bin_conf_sum[bin_idx] += conf
            bin_acc_sum[bin_idx] += acc

        ece = 0.0
        for count, c_sum, a_sum in zip(bin_totals, bin_conf_sum, bin_acc_sum):
            if count > 0:
                avg_conf = c_sum / float(count)
                avg_acc = a_sum / float(count)
                ece += (count / float(n)) * abs(avg_acc - avg_conf)
        return ece

    def calibrate_temperature(
        self,
        logits_batch: Sequence[Sequence[float]],
        labels: Sequence[int],
        candidate_temperatures: Sequence[float] = (0.75, 1.0, 1.25, 1.5, 2.0, 2.5, 3.0),
    ) -> CalibrationSummary:
        """Select temperature minimizing ECE and verify calibration improvement over T=1.0."""
        n = min(len(logits_batch), len(labels))
        if n == 0:
            return CalibrationSummary(
                sample_count=0,
                num_bins=self.calibration_bins,
                raw_ece=0.0,
                calibrated_ece=0.0,
                temperature=1.0,
                ece_improved=False,
            )
        raw_ece = self.compute_ece(logits_batch, labels, temperature=1.0)
        best_temp = 1.0
        best_ece = raw_ece
        for cand_t in candidate_temperatures:
            if cand_t <= 0.0:
                continue
            cand_ece = self.compute_ece(logits_batch, labels, temperature=float(cand_t))
            if cand_ece < best_ece:
                best_ece = cand_ece
                best_temp = float(cand_t)
        return CalibrationSummary(
            sample_count=n,
            num_bins=self.calibration_bins,
            raw_ece=raw_ece,
            calibrated_ece=best_ece,
            temperature=best_temp,
            ece_improved=best_ece < raw_ece,
        )

    @staticmethod
    def _compute_pr_auc(y_true: Sequence[int], y_score: Sequence[float]) -> float:
        total_pos = sum(1 for y in y_true if y > 0)
        if total_pos == 0:
            return 0.0
        paired = sorted(zip(y_score, y_true), key=lambda item: (-item[0], -item[1]))
        tp = 0
        fp = 0
        prev_recall = 0.0
        area = 0.0
        for _, label in paired:
            if label > 0:
                tp += 1
            else:
                fp += 1
            recall = tp / float(total_pos)
            precision = tp / float(tp + fp)
            area += (recall - prev_recall) * precision
            prev_recall = recall
        return area

    @staticmethod
    def _compute_ndcg_at_k(y_true: Sequence[int], y_score: Sequence[float], k: int) -> float:
        if not y_true or k <= 0:
            return 0.0
        ranked = [y for _, y in sorted(zip(y_score, y_true), key=lambda item: (-item[0], -item[1]))[:k]]
        ideal = sorted(y_true, reverse=True)[:k]
        dcg = math.fsum((1.0 if rel > 0 else 0.0) / math.log2(idx + 2.0) for idx, rel in enumerate(ranked))
        idcg = math.fsum((1.0 if rel > 0 else 0.0) / math.log2(idx + 2.0) for idx, rel in enumerate(ideal))
        if idcg <= 0.0:
            return 0.0
        return dcg / idcg

    def evaluate_arm_bucket(
        self,
        arm_id: str,
        y_true: Sequence[int],
        y_score: Sequence[float],
        k: int = 3,
        score_threshold: float = 0.5,
    ) -> ArmRankingBucketResult:
        """Safely compute Precision@K, Recall@K, F1, PR-AUC, and NDCG@K without 0/0 crashes."""
        n = min(len(y_true), len(y_score))
        if n == 0:
            return ArmRankingBucketResult(
                arm_id=arm_id,
                sample_count=0,
                positive_count=0,
                predicted_positive_count=0,
                precision_at_k=0.0,
                recall_at_k=0.0,
                f1_score=0.0,
                pr_auc=0.0,
                ndcg_at_k=0.0,
                status_code=EVAL_STATUS_EMPTY_ARM,
            )

        yt = [1 if int(v) > 0 else 0 for v in y_true[:n]]
        ys = [float(s) if math.isfinite(s) else 0.0 for s in y_score[:n]]
        pos_count = sum(yt)
        preds = [1 if s >= score_threshold else 0 for s in ys]
        pred_pos_count = sum(preds)

        if pos_count == 0:
            return ArmRankingBucketResult(
                arm_id=arm_id,
                sample_count=n,
                positive_count=0,
                predicted_positive_count=pred_pos_count,
                precision_at_k=0.0,
                recall_at_k=0.0,
                f1_score=0.0,
                pr_auc=0.0,
                ndcg_at_k=0.0,
                status_code=EVAL_STATUS_ZERO_POSITIVES,
            )

        eff_k = max(1, min(k, n))
        top_k_labels = [y for _, y in sorted(zip(ys, yt), key=lambda item: (-item[0], -item[1]))[:eff_k]]
        hits_k = sum(top_k_labels)
        precision_k = hits_k / float(eff_k)
        recall_k = hits_k / float(pos_count)

        tp = sum(1 for y, p in zip(yt, preds) if y == 1 and p == 1)
        precision_cls = (tp / float(pred_pos_count)) if pred_pos_count > 0 else 0.0
        recall_cls = tp / float(pos_count)
        f1 = (2.0 * precision_cls * recall_cls / (precision_cls + recall_cls)) if (precision_cls + recall_cls) > 0.0 else 0.0

        pr_auc = self._compute_pr_auc(yt, ys)
        ndcg = self._compute_ndcg_at_k(yt, ys, eff_k)
        status = EVAL_STATUS_NO_PRED_POS if pred_pos_count == 0 else EVAL_STATUS_OK

        return ArmRankingBucketResult(
            arm_id=arm_id,
            sample_count=n,
            positive_count=pos_count,
            predicted_positive_count=pred_pos_count,
            precision_at_k=precision_k,
            recall_at_k=recall_k,
            f1_score=f1,
            pr_auc=pr_auc,
            ndcg_at_k=ndcg,
            status_code=status,
        )

    def evaluate_all_arms(
        self,
        buckets: Mapping[str, Mapping[str, Sequence[float] | Sequence[int]]],
        k: int = 3,
        score_threshold: float = 0.5,
    ) -> MultiArmEvaluationReport:
        """Evaluate multiple arm buckets and aggregate macro/micro metrics safely."""
        arm_results: dict[str, ArmRankingBucketResult] = {}
        status_codes: dict[str, str] = {}
        empty_arms = 0
        zero_pos_arms = 0
        valid_items: list[ArmRankingBucketResult] = []

        all_yt: list[int] = []
        all_pred: list[int] = []

        for arm_id in sorted(buckets):
            bucket = buckets[arm_id]
            yt_raw = bucket.get("y_true", ())
            ys_raw = bucket.get("y_score", ())
            res = self.evaluate_arm_bucket(arm_id, yt_raw, ys_raw, k=k, score_threshold=score_threshold)
            arm_results[arm_id] = res
            status_codes[arm_id] = res.status_code
            if res.status_code == EVAL_STATUS_EMPTY_ARM:
                empty_arms += 1
            elif res.status_code == EVAL_STATUS_ZERO_POSITIVES:
                zero_pos_arms += 1
            else:
                valid_items.append(res)

            n = min(len(yt_raw), len(ys_raw))
            for y_val, s_val in zip(yt_raw[:n], ys_raw[:n]):
                all_yt.append(1 if int(y_val) > 0 else 0)
                all_pred.append(1 if (math.isfinite(s_val) and float(s_val) >= score_threshold) else 0)

        if valid_items:
            macro_f1 = math.fsum(r.f1_score for r in valid_items) / float(len(valid_items))
            macro_pr_auc = math.fsum(r.pr_auc for r in valid_items) / float(len(valid_items))
            macro_ndcg = math.fsum(r.ndcg_at_k for r in valid_items) / float(len(valid_items))
        else:
            macro_f1 = 0.0
            macro_pr_auc = 0.0
            macro_ndcg = 0.0

        micro_tp = sum(1 for y, p in zip(all_yt, all_pred) if y == 1 and p == 1)
        micro_fp = sum(1 for y, p in zip(all_yt, all_pred) if y == 0 and p == 1)
        micro_fn = sum(1 for y, p in zip(all_yt, all_pred) if y == 1 and p == 0)
        denom = (2 * micro_tp + micro_fp + micro_fn)
        micro_f1 = (2.0 * micro_tp / float(denom)) if denom > 0 else 0.0

        return MultiArmEvaluationReport(
            total_arms=len(arm_results),
            valid_arms=len(valid_items),
            empty_arm_count=empty_arms,
            zero_positive_arm_count=zero_pos_arms,
            macro_f1=macro_f1,
            macro_pr_auc=macro_pr_auc,
            macro_ndcg=macro_ndcg,
            micro_f1=micro_f1,
            arm_results=arm_results,
            status_codes_by_arm=status_codes,
        )
