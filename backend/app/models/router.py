"""Intelligent hardware- and capability-aware model routing engine."""

from __future__ import annotations

import asyncio
from collections.abc import Callable

from app.core.config import AppSettings
from app.core.system_info import GpuStatus, probe_nvidia_gpu, probe_nvidia_gpu_async
from app.models.circuit_breaker import CircuitBreakerRegistry
from app.models.errors import NoEligibleModelError
from app.models.ollama import OllamaClient
from app.models.registry import ModelRegistry
from app.models.schemas import (
    ModelStatus,
    OllamaConnectivityStatus,
    RoutingCandidateScore,
    RoutingDecision,
    RoutingRequest,
    TaskComplexity,
)

_LARGE_LOCAL_MODEL_THRESHOLD_MB = 4000
_VRAM_SAFETY_HEADROOM_MB = 512


class ModelRouter:
    """Selects optimal local or cloud models based on complexity, capabilities, cost, and VRAM."""

    def __init__(
        self,
        model_registry: ModelRegistry,
        settings: AppSettings,
        ollama_client: OllamaClient,
        *,
        gpu_probe: Callable[[], GpuStatus] = probe_nvidia_gpu,
        circuit_breakers: CircuitBreakerRegistry | None = None,
    ) -> None:
        self._model_registry = model_registry
        self._settings = settings
        self._ollama_client = ollama_client
        self._gpu_probe = gpu_probe
        self._circuit_breakers = circuit_breakers

    def set_circuit_breakers(self, circuit_breakers: CircuitBreakerRegistry | None) -> None:
        self._circuit_breakers = circuit_breakers

    async def route(
        self,
        request: RoutingRequest,
        *,
        active_local_vram_mb: int = 0,
        active_local_large_models: int = 0,
        ollama_status_override: OllamaConnectivityStatus | None = None,
        circuit_breakers_override: CircuitBreakerRegistry | None = None,
    ) -> RoutingDecision:
        """Evaluate all configured models and return the highest-scoring routing decision."""
        breakers = circuit_breakers_override or self._circuit_breakers
        if ollama_status_override is not None:
            ollama_status = ollama_status_override
        elif request.probe_ollama:
            ollama_status = await self._ollama_client.check_connectivity()
        else:
            ollama_status = OllamaConnectivityStatus(
                connected=False,
                base_url=self._ollama_client.base_url,
            )

        candidates = self._model_registry.list_models(
            configured_secrets=self._settings.configured_secrets,
            ollama_status=ollama_status,
        )

        resident_ollama_models: set[str] = set()
        if ollama_status.connected and ollama_status_override is None and request.probe_ollama:
            try:
                running = await self._ollama_client.list_running_models()
                for rm in running.models:
                    if rm.name:
                        resident_ollama_models.add(rm.name)
                    if rm.model:
                        resident_ollama_models.add(rm.model)
            except Exception:
                pass

        available_vram_mb = await self._resolve_available_vram_mb(active_local_vram_mb)
        vram_budget_mb = self._settings.hardware.target_vram_mb

        evaluations: list[RoutingCandidateScore] = []
        eligible_pairs: list[tuple[ModelStatus, float, list[str]]] = []
        circuit_blocked_models: list[str] = []

        for model in candidates:
            circuit_blocked = False
            if breakers is not None:
                routable, _, _, cb_reason = breakers.is_routable(model.provider_id, model.id)
                if not routable:
                    circuit_blocked = True
                    circuit_blocked_models.append(model.id)
                    evaluations.append(
                        RoutingCandidateScore(
                            model_id=model.id,
                            provider_id=model.provider_id,
                            eligible=False,
                            score=0.0,
                            reasons=[cb_reason or "Circuit breaker OPEN"],
                        )
                    )
                    continue

            eligible, score, reasons = self._score_candidate(
                model=model,
                request=request,
                vram_budget_mb=vram_budget_mb,
                available_vram_mb=available_vram_mb,
                active_local_large_models=active_local_large_models,
                resident_ollama_models=resident_ollama_models,
            )
            evaluations.append(
                RoutingCandidateScore(
                    model_id=model.id,
                    provider_id=model.provider_id,
                    eligible=eligible,
                    score=round(score, 2),
                    reasons=reasons,
                )
            )
            if eligible:
                eligible_pairs.append((model, score, reasons))

        if not eligible_pairs:
            summary = "; ".join(f"{e.model_id}: {e.reasons[0]}" for e in evaluations if e.reasons)
            raise NoEligibleModelError(
                f"No eligible model satisfies routing constraints ({summary or 'none configured'})"
            )

        preferred_available = True
        preferred_reason: str | None = None
        if request.preferred_model_id:
            pref_eval = next(
                (e for e in evaluations if e.model_id == request.preferred_model_id), None
            )
            if pref_eval is None:
                preferred_available = False
                preferred_reason = f"Unknown model profile '{request.preferred_model_id}'"
            elif not pref_eval.eligible:
                preferred_available = False
                preferred_reason = "; ".join(pref_eval.reasons) or "Pinned model is unavailable"
            if not preferred_available and not request.allow_fallback:
                raise NoEligibleModelError(
                    f"Pinned model '{request.preferred_model_id}' is unavailable ({preferred_reason})"
                )

        eligible_pairs.sort(key=lambda item: item[1], reverse=True)
        winner_model, winner_score, winner_reasons = eligible_pairs[0]
        fallbacks = (
            [item[0].id for item in eligible_pairs[1:]] if request.allow_fallback else []
        )
        fallback_used = bool(
            request.preferred_model_id and winner_model.id != request.preferred_model_id
        )

        return RoutingDecision(
            selected_model=winner_model,
            selected_provider_id=winner_model.provider_id,
            score=round(winner_score, 2),
            reasons=winner_reasons,
            fallback_model_ids=fallbacks,
            preferred_model_id=request.preferred_model_id,
            preferred_model_available=preferred_available,
            preferred_model_reason=preferred_reason,
            fallback_used=fallback_used,
            vram_budget_mb=vram_budget_mb,
            available_vram_mb=available_vram_mb,
            candidates_evaluated=evaluations,
            circuit_blocked_models=circuit_blocked_models,
        )

    async def _resolve_available_vram_mb(self, active_local_vram_mb: int) -> int | None:
        if self._gpu_probe is probe_nvidia_gpu:
            gpu_status = await probe_nvidia_gpu_async()
        else:
            gpu_status = await asyncio.to_thread(self._gpu_probe)
        if gpu_status.available and gpu_status.devices:
            max_free = max(dev.free_vram_mb for dev in gpu_status.devices)
            return max(0, max_free - active_local_vram_mb)
        return None

    def _score_candidate(
        self,
        *,
        model: ModelStatus,
        request: RoutingRequest,
        vram_budget_mb: int,
        available_vram_mb: int | None,
        active_local_large_models: int,
        resident_ollama_models: set[str] | None = None,
    ) -> tuple[bool, float, list[str]]:
        provider = self._model_registry.get_provider(model.provider_id)
        is_local = provider is not None and provider.kind == "local"

        if not model.available:
            return False, 0.0, [model.availability_reason]

        if not request.allow_cloud and not is_local:
            return False, 0.0, ["Cloud models disallowed by request"]

        if request.max_cost_tier == "free_local" and model.cost_tier != "free_local":
            return False, 0.0, [f"Cost tier '{model.cost_tier}' exceeds 'free_local' limit"]

        if model.context_window < request.min_context_window:
            return (
                False,
                0.0,
                [
                    f"Context window {model.context_window} < required {request.min_context_window}"
                ],
            )

        missing_caps = [
            cap for cap in request.required_capabilities if cap not in model.capabilities
        ]
        if missing_caps:
            return False, 0.0, [f"Missing capabilities: {', '.join(missing_caps)}"]

        already_loaded = bool(
            is_local and resident_ollama_models and model.model_name in resident_ollama_models
        )
        if is_local and model.estimated_vram_mb is not None and not already_loaded:
            effective_vram = (
                min(vram_budget_mb, available_vram_mb)
                if available_vram_mb is not None
                else vram_budget_mb
            )
            usable_vram = max(0, effective_vram - _VRAM_SAFETY_HEADROOM_MB)
            if model.estimated_vram_mb > usable_vram:
                return (
                    False,
                    0.0,
                    [
                        f"Estimated VRAM {model.estimated_vram_mb} MB exceeds usable GPU budget {usable_vram} MB"
                    ],
                )
            if (
                model.estimated_vram_mb >= _LARGE_LOCAL_MODEL_THRESHOLD_MB
                and active_local_large_models
                >= self._settings.hardware.max_simultaneous_local_large_models
            ):
                return (
                    False,
                    0.0,
                    [
                        f"Max simultaneous large local models ({self._settings.hardware.max_simultaneous_local_large_models}) already active"
                    ],
                )

        score = 100.0
        reasons: list[str] = []

        if request.preferred_model_id and model.id == request.preferred_model_id:
            score += 200.0
            reasons.append("Matches preferred model_id")
        if request.preferred_provider_id and model.provider_id == request.preferred_provider_id:
            score += 25.0
            reasons.append("Matches preferred provider_id")

        if request.prefer_local is True:
            if is_local:
                score += 25.0
                reasons.append("Local execution preferred by caller")
        elif request.prefer_local is False and not is_local:
            score += 20.0
            reasons.append("Cloud execution preferred by caller")

        if request.task_complexity in (TaskComplexity.HIGH, TaskComplexity.CRITICAL):
            if (
                not is_local
                and self._settings.hardware.prefer_cloud_for_heavy_reasoning
                and request.prefer_local is not True
            ):
                score += 25.0
                reasons.append("Cloud model favored for high-complexity reasoning")
            if model.tier == "reasoning":
                score += 15.0
                reasons.append("Reasoning-tier model")
        else:
            if is_local:
                score += 20.0
                reasons.append("Zero-cost local model favored for low/medium complexity")
            needs_coding = any(
                cap in ("coding", "code_editing", "testing", "debugging", "tool_calling")
                for cap in request.required_capabilities
            )
            if needs_coding and model.tier == "coding":
                score += 18.0
                reasons.append("Coding tier prioritized for code/test/tool capabilities")
            elif request.task_complexity == TaskComplexity.LOW and model.tier == "lightweight":
                score += 10.0
                reasons.append("Lightweight tier matches low complexity")
            elif request.task_complexity == TaskComplexity.MEDIUM and model.tier == "coding":
                score += 10.0
                reasons.append("Coding tier matches medium complexity")

        if model.cost_tier == "free_local":
            score += 10.0
            reasons.append("Free local inference")

        if request.prefer_low_latency:
            if model.latency_tier == "fast" or (
                is_local and model.estimated_vram_mb is not None and model.estimated_vram_mb <= 3000
            ):
                score += 15.0
                reasons.append("Low-latency profile")
            elif model.latency_tier == "balanced":
                score += 5.0

        # Small tiebreaker for larger context capacity (capped at +5.0).
        score += min(5.0, model.context_window / 200_000.0)
        if not reasons:
            reasons.append("Eligible configured model")

        return True, score, reasons
