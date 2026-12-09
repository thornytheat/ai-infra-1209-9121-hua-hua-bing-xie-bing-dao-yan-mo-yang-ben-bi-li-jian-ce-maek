"""Order-invariant mutex domain & orthogonal layer arbitration service with config_hash caching."""

from __future__ import annotations

import hashlib
import json
import threading
from typing import Iterable

from .contracts import (
    ConflictResolutionEntry,
    MutexArbitrationResult,
    MutexCandidateInput,
    MutexDomainPolicy,
    SUPPRESS_DUPLICATE_LAYER,
    SUPPRESS_INELIGIBLE,
    SUPPRESS_MUTEX_PREEMPTED,
    SuppressedCandidate,
)


class HollowMutexMatrixService:
    """Arbitrates ROH hollow, rocker-profile, and orthogonal bench layers deterministically."""

    def __init__(self, policies: Iterable[MutexDomainPolicy] | None = None) -> None:
        self._lock = threading.RLock()
        self._policies: dict[str, MutexDomainPolicy] = {}
        if policies:
            for policy in policies:
                policy.validate()
                self._policies[policy.mutex_domain] = policy
        self._cache: dict[tuple[str, str], MutexArbitrationResult] = {}
        self._active_config_hash: str = ""
        self._cache_hits = 0
        self._cache_misses = 0
        self._invalidation_count = 0

    def register_policy(self, policy: MutexDomainPolicy) -> None:
        """Register or replace a mutex domain policy and clear stale cache entries."""
        policy.validate()
        with self._lock:
            self._policies[policy.mutex_domain] = policy
            self._cache.clear()

    def invalidate_cache(self, new_config_hash: str = "", reason: str = "") -> int:
        """Invalidate cached arbitration plans upon experiment publish or breaker trip."""
        with self._lock:
            cleared = len(self._cache)
            self._cache.clear()
            if new_config_hash:
                self._active_config_hash = new_config_hash
            self._invalidation_count += 1
            return cleared

    def cache_stats(self) -> dict[str, int | str]:
        """Return cache efficiency and invalidation counters."""
        with self._lock:
            return {
                "active_config_hash": self._active_config_hash,
                "cached_entries": len(self._cache),
                "cache_hits": self._cache_hits,
                "cache_misses": self._cache_misses,
                "invalidations": self._invalidation_count,
            }

    def _policy_for(self, mutex_domain: str) -> MutexDomainPolicy:
        return self._policies.get(mutex_domain, MutexDomainPolicy(mutex_domain=mutex_domain))

    @staticmethod
    def _build_cache_key(
        request_id: str,
        config_hash: str,
        ordered_candidates: list[MutexCandidateInput],
    ) -> tuple[str, str]:
        signature_items = [
            {
                "exp_key": c.exp_key,
                "layer_id": c.layer_id,
                "mutex_domain": c.mutex_domain,
                "priority_rank": c.priority_rank,
                "specificity_score": c.specificity_score,
                "arm_id": c.arm_id,
                "slot": c.slot,
                "version": c.version,
                "is_matched": c.is_matched,
            }
            for c in ordered_candidates
        ]
        raw = json.dumps({"req": request_id, "cands": signature_items}, sort_keys=True, separators=(",", ":"))
        sig_hash = hashlib.sha256(raw.encode("utf-8")).hexdigest()[:24]
        return (config_hash or "default", f"{request_id}:{sig_hash}")

    @staticmethod
    def _compute_view_digest(
        config_hash: str,
        effective: tuple[MutexCandidateInput, ...],
        suppressed: tuple[SuppressedCandidate, ...],
    ) -> str:
        payload = {
            "config_hash": config_hash,
            "effective": [(e.mutex_domain, e.layer_id, e.exp_key, e.arm_id) for e in effective],
            "suppressed": [(s.mutex_domain, s.layer_id, s.exp_key, s.suppressed_by_exp) for s in suppressed],
        }
        encoded = json.dumps(payload, sort_keys=True, separators=(",", ":"))
        return hashlib.sha256(encoded.encode("utf-8")).hexdigest()

    def arbitrate(
        self,
        request_id: str,
        candidates: Iterable[MutexCandidateInput],
        config_hash: str = "",
    ) -> MutexArbitrationResult:
        """Resolve competing candidate arms into an order-invariant effective view."""
        # Canonicalize candidate order immediately so shuffled input order never affects outcome.
        canonical_candidates = sorted(
            candidates,
            key=lambda item: (item.sort_tuple(), item.slot, item.version, item.reason_code),
        )
        effective_hash = config_hash or self._active_config_hash or (
            "|".join(sorted({c.config_hash for c in canonical_candidates if c.config_hash})) or "unhashed"
        )

        cache_key = self._build_cache_key(request_id, effective_hash, canonical_candidates)
        with self._lock:
            if self._active_config_hash and effective_hash != self._active_config_hash:
                self._cache.clear()
                self._active_config_hash = effective_hash
            elif not self._active_config_hash:
                self._active_config_hash = effective_hash

            cached = self._cache.get(cache_key)
            if cached is not None:
                self._cache_hits += 1
                return MutexArbitrationResult(
                    request_id=cached.request_id,
                    config_hash=cached.config_hash,
                    effective_arms=cached.effective_arms,
                    suppressed_arms=cached.suppressed_arms,
                    conflict_entries=cached.conflict_entries,
                    cache_hit=True,
                    view_digest=cached.view_digest,
                )
            self._cache_misses += 1

        eligible: list[MutexCandidateInput] = []
        suppressed: list[SuppressedCandidate] = []
        for cand in canonical_candidates:
            if not cand.is_matched:
                suppressed.append(
                    SuppressedCandidate(
                        exp_key=cand.exp_key,
                        layer_id=cand.layer_id,
                        mutex_domain=cand.mutex_domain,
                        arm_id=cand.arm_id,
                        suppressed_by_exp="NONE",
                        reason_code=f"{SUPPRESS_INELIGIBLE}:{cand.reason_code}",
                    )
                )
            else:
                eligible.append(cand)

        # Group eligible candidates by mutex_domain and enforce per-layer + per-domain invariants.
        by_domain: dict[str, list[MutexCandidateInput]] = {}
        for cand in eligible:
            by_domain.setdefault(cand.mutex_domain, []).append(cand)

        effective: list[MutexCandidateInput] = []
        conflicts: list[ConflictResolutionEntry] = []

        for domain in sorted(by_domain):
            policy = self._policy_for(domain)
            domain_cands = sorted(by_domain[domain], key=lambda item: item.sort_tuple())
            seen_layers: dict[str, MutexCandidateInput] = {}
            domain_winners: list[MutexCandidateInput] = []

            for cand in domain_cands:
                if cand.layer_id in seen_layers:
                    prev_winner = seen_layers[cand.layer_id]
                    suppressed.append(
                        SuppressedCandidate(
                            exp_key=cand.exp_key,
                            layer_id=cand.layer_id,
                            mutex_domain=domain,
                            arm_id=cand.arm_id,
                            suppressed_by_exp=prev_winner.exp_key,
                            reason_code=SUPPRESS_DUPLICATE_LAYER,
                        )
                    )
                    continue

                if len(domain_winners) < policy.max_active_experiments:
                    seen_layers[cand.layer_id] = cand
                    domain_winners.append(cand)
                else:
                    top_winner = domain_winners[0]
                    suppressed.append(
                        SuppressedCandidate(
                            exp_key=cand.exp_key,
                            layer_id=cand.layer_id,
                            mutex_domain=domain,
                            arm_id=cand.arm_id,
                            suppressed_by_exp=top_winner.exp_key,
                            reason_code=SUPPRESS_MUTEX_PREEMPTED,
                        )
                    )

            effective.extend(domain_winners)
            if len(domain_cands) > 1 and domain_winners:
                primary = domain_winners[0]
                conflicts.append(
                    ConflictResolutionEntry(
                        mutex_domain=domain,
                        winner_exp_key=primary.exp_key,
                        winner_layer_id=primary.layer_id,
                        winner_arm_id=primary.arm_id,
                        competing_exp_keys=tuple(c.exp_key for c in domain_cands),
                        resolution_rule="SORT_PRIORITY_DESC_SPECIFICITY_DESC_KEY_ASC",
                    )
                )

        effective_tuple = tuple(sorted(effective, key=lambda item: item.sort_tuple()))
        suppressed_tuple = tuple(
            sorted(suppressed, key=lambda s: (s.mutex_domain, s.layer_id, s.exp_key, s.reason_code))
        )
        conflicts_tuple = tuple(sorted(conflicts, key=lambda c: c.mutex_domain))
        digest = self._compute_view_digest(effective_hash, effective_tuple, suppressed_tuple)

        result = MutexArbitrationResult(
            request_id=request_id,
            config_hash=effective_hash,
            effective_arms=effective_tuple,
            suppressed_arms=suppressed_tuple,
            conflict_entries=conflicts_tuple,
            cache_hit=False,
            view_digest=digest,
        )
        with self._lock:
            self._cache[cache_key] = result
        return result

    def inspect_effective_layers(self, result: MutexArbitrationResult) -> dict[str, dict[str, str | int]]:
        """Summarize winning arm per layer for downstream recommendation scoring."""
        return {
            arm.layer_id: {
                "exp_key": arm.exp_key,
                "arm_id": arm.arm_id,
                "strategy": arm.strategy,
                "mutex_domain": arm.mutex_domain,
                "priority_rank": arm.priority_rank,
                "slot": arm.slot,
            }
            for arm in result.effective_arms
        }
