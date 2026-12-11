"""Unified model execution gateway with automatic fallback, bounded local VRAM slots, and metrics."""

from __future__ import annotations

import asyncio
import time
from collections.abc import AsyncIterator
from contextlib import asynccontextmanager
from dataclasses import dataclass
from typing import Any

from app.models.circuit_breaker import is_provider_failure_exception
from app.models.errors import (
    CircuitOpenError,
    NoEligibleModelError,
    ProviderAuthError,
    ProviderError,
    ProviderResponseError,
)
from app.models.provider_manager import ProviderManager
from app.models.providers.base import GATEWAY_RETRY_BUDGET
from app.models.registry import ModelRegistry
from app.models.router import ModelRouter
from app.models.schemas import (
    InferenceRequest,
    InferenceResponse,
    ModelProfile,
    ModelUsageEntry,
    ModelUsageResponse,
    RoutingRequest,
    StreamChunk,
    TaskComplexity,
    TokenUsage,
    UnifiedGenerateRequest,
)

_LARGE_LOCAL_MODEL_THRESHOLD_MB = 4000


@dataclass
class _UsageAccumulator:
    requests: int = 0
    failures: int = 0
    prompt_tokens: int = 0
    completion_tokens: int = 0
    total_tokens: int = 0
    total_latency_ms: float = 0.0
    ttft_sum_ms: float = 0.0
    ttft_count: int = 0
    tps_sum: float = 0.0
    tps_count: int = 0
    load_sum_ms: float = 0.0
    load_count: int = 0


class ModelGateway:
    """Unified execution interface used by agents and API endpoints.

    Providers can be switched via routing or config without changing any agent code.
    """

    def __init__(
        self,
        model_registry: ModelRegistry,
        provider_manager: ProviderManager,
        router: ModelRouter,
        *,
        usage_store: Any | None = None,
        max_retry_budget: int | None = None,
        max_attempts_per_request: int | None = None,
    ) -> None:
        self._model_registry = model_registry
        self._provider_manager = provider_manager
        self._router = router
        if self._router._circuit_breakers is None:
            self._router.set_circuit_breakers(provider_manager.circuit_breakers)
        self._usage_store = usage_store
        res_cfg = self._router._settings.resilience
        self._max_retry_budget = (
            max(0, int(max_retry_budget))
            if max_retry_budget is not None
            else res_cfg.gateway_retry_budget
        )
        self._max_attempts_per_request = (
            max(1, int(max_attempts_per_request))
            if max_attempts_per_request is not None
            else res_cfg.max_attempts_per_request
        )
        self._usage: dict[tuple[str, str], _UsageAccumulator] = {}
        self._lock = asyncio.Lock()
        self._local_cond = asyncio.Condition(self._lock)
        self._active_local_vram_mb = 0
        self._active_local_large_models = 0

    def set_usage_store(self, usage_store: Any) -> None:
        self._usage_store = usage_store

    @property
    def active_local_vram_mb(self) -> int:
        return self._active_local_vram_mb

    @property
    def active_local_large_models(self) -> int:
        return self._active_local_large_models

    @asynccontextmanager
    async def _track_local_vram(self, profile: ModelProfile) -> AsyncIterator[None]:
        provider = self._model_registry.get_provider(profile.provider_id)
        is_local = provider is not None and provider.kind == "local"
        vram = profile.estimated_vram_mb or 0
        is_large = is_local and vram >= _LARGE_LOCAL_MODEL_THRESHOLD_MB
        max_large = max(1, self._router._settings.hardware.max_simultaneous_local_large_models)
        budget_mb = max(0, self._router._settings.hardware.target_vram_mb - 512)

        if is_local:
            async with self._local_cond:
                while (
                    (is_large and self._active_local_large_models >= max_large)
                    or (
                        budget_mb > 0
                        and vram > 0
                        and self._active_local_vram_mb > 0
                        and (self._active_local_vram_mb + vram) > budget_mb
                    )
                ):
                    await self._local_cond.wait()
                self._active_local_vram_mb += vram
                if is_large:
                    self._active_local_large_models += 1
        try:
            yield
        finally:
            if is_local:
                async with self._local_cond:
                    self._active_local_vram_mb = max(0, self._active_local_vram_mb - vram)
                    if is_large:
                        self._active_local_large_models = max(
                            0, self._active_local_large_models - 1
                        )
                    self._local_cond.notify_all()

    def _record_success(
        self,
        provider_id: str,
        model: str,
        usage: TokenUsage,
        latency_ms: float,
        *,
        ttft_ms: float | None = None,
        tokens_per_second: float | None = None,
        load_duration_ms: float | None = None,
    ) -> None:
        key = (provider_id, model)
        acc = self._usage.setdefault(key, _UsageAccumulator())
        acc.requests += 1
        acc.prompt_tokens += usage.prompt_tokens or 0
        acc.completion_tokens += usage.completion_tokens or 0
        total = usage.total_tokens
        if total is None and (usage.prompt_tokens is not None or usage.completion_tokens is not None):
            total = (usage.prompt_tokens or 0) + (usage.completion_tokens or 0)
        acc.total_tokens += total or 0
        acc.total_latency_ms += latency_ms
        if ttft_ms is not None:
            acc.ttft_sum_ms += ttft_ms
            acc.ttft_count += 1
        if tokens_per_second is not None:
            acc.tps_sum += tokens_per_second
            acc.tps_count += 1
        if load_duration_ms is not None:
            acc.load_sum_ms += load_duration_ms
            acc.load_count += 1

    def _record_failure(self, provider_id: str, model: str) -> None:
        key = (provider_id, model)
        acc = self._usage.setdefault(key, _UsageAccumulator())
        acc.requests += 1
        acc.failures += 1

    async def _persist_usage(
        self,
        *,
        provider_id: str,
        model_id: str,
        model_name: str,
        usage: TokenUsage,
        latency_ms: float,
        ttft_ms: float | None = None,
        tokens_per_second: float | None = None,
        load_duration_ms: float | None = None,
        success: bool = True,
        error_category: str | None = None,
        error_message: str | None = None,
    ) -> None:
        from app.tools.audit import _redact_string

        if self._usage_store is None:
            return
        try:
            total = usage.total_tokens
            if total is None and (usage.prompt_tokens is not None or usage.completion_tokens is not None):
                total = (usage.prompt_tokens or 0) + (usage.completion_tokens or 0)
            await self._usage_store.record_model_usage(
                provider_id=provider_id,
                model_id=model_id,
                model_name=model_name,
                prompt_tokens=usage.prompt_tokens or 0,
                completion_tokens=usage.completion_tokens or 0,
                total_tokens=total or 0,
                latency_ms=latency_ms,
                ttft_ms=ttft_ms,
                tokens_per_second=tokens_per_second,
                load_duration_ms=load_duration_ms,
                success=success,
                error_category=error_category,
                error_message=_redact_string(error_message) if error_message else None,
            )
        except Exception:
            pass

    def get_usage_summary(self) -> ModelUsageResponse:
        """Return observed request and token usage counters."""
        entries: list[ModelUsageEntry] = []
        total_requests = 0
        for (provider_id, model), acc in sorted(self._usage.items()):
            total_requests += acc.requests
            successes = max(0, acc.requests - acc.failures)
            avg_lat = round(acc.total_latency_ms / successes, 2) if successes > 0 else 0.0
            failure_rate = round(acc.failures / acc.requests, 4) if acc.requests > 0 else 0.0
            entries.append(
                ModelUsageEntry(
                    provider_id=provider_id,
                    model=model,
                    requests=acc.requests,
                    failures=acc.failures,
                    failure_rate=failure_rate,
                    prompt_tokens=acc.prompt_tokens,
                    completion_tokens=acc.completion_tokens,
                    total_tokens=acc.total_tokens,
                    avg_latency_ms=avg_lat,
                    avg_ttft_ms=round(acc.ttft_sum_ms / acc.ttft_count, 2) if acc.ttft_count else None,
                    avg_tokens_per_second=round(acc.tps_sum / acc.tps_count, 2) if acc.tps_count else None,
                    avg_load_duration_ms=round(acc.load_sum_ms / acc.load_count, 2) if acc.load_count else None,
                )
            )
        return ModelUsageResponse(total_requests=total_requests, entries=entries)

    async def _resolve_candidate_chain(
        self, request: UnifiedGenerateRequest, *, streaming: bool = False
    ) -> tuple[list[ModelProfile], str | None, str | None]:
        """Resolve ordered eligible models, original requested model ID, and any pre-route fallback reason."""
        async with self._lock:
            active_vram = self._active_local_vram_mb
            active_large = self._active_local_large_models

        breakers = self._provider_manager.circuit_breakers
        effective_allow_fallback = bool(
            request.allow_fallback
            and (request.routing.allow_fallback if request.routing is not None else True)
        )

        if request.model_id is not None:
            profile = self._model_registry.get_model(request.model_id)
            if profile is None:
                raise NoEligibleModelError(f"Unknown model_id '{request.model_id}'")

            if not effective_allow_fallback:
                if request.routing is not None:
                    strict_req = request.routing.model_copy(
                        update={"preferred_model_id": profile.id, "allow_fallback": False}
                    )
                    await self._router.route(
                        strict_req,
                        active_local_vram_mb=active_vram,
                        active_local_large_models=active_large,
                        circuit_breakers_override=breakers,
                    )
                else:
                    routable, st, rem, cb_reason = breakers.is_routable(
                        profile.provider_id, profile.id
                    )
                    if not routable:
                        raise CircuitOpenError(
                            cb_reason or f"Circuit '{st}' blocked '{profile.id}'",
                            provider_id=profile.provider_id,
                            model_id=profile.id,
                            circuit_state=st,
                            cooldown_remaining_seconds=rem,
                        )
                return [profile], profile.id, None

            # Pinned model WITH allow_fallback=True (works whether routing is provided or None)
            if request.routing is not None:
                routing_req = request.routing.model_copy(
                    update={"preferred_model_id": profile.id, "allow_fallback": True}
                )
            else:
                inferred_caps: list[str] = []
                if request.tools and "tool_use" in profile.capabilities:
                    inferred_caps.append("tool_use")
                if streaming and "streaming" in profile.capabilities:
                    inferred_caps.append("streaming")
                routing_req = RoutingRequest(
                    task_complexity=(
                        TaskComplexity.HIGH if profile.tier == "reasoning" else TaskComplexity.MEDIUM
                    ),
                    required_capabilities=inferred_caps,
                    min_context_window=min(4096, profile.context_window),
                    preferred_model_id=profile.id,
                    allow_fallback=True,
                )

            decision = await self._router.route(
                routing_req,
                active_local_vram_mb=active_vram,
                active_local_large_models=active_large,
                circuit_breakers_override=breakers,
            )
            ordered: list[ModelProfile] = []
            seen: set[str] = set()
            if decision.preferred_model_available:
                ordered.append(profile)
                seen.add(profile.id)
            for mid in [decision.selected_model.id, *decision.fallback_model_ids]:
                if mid in seen:
                    continue
                prof = self._model_registry.get_model(mid)
                if prof is not None:
                    ordered.append(prof)
                    seen.add(mid)
            pre_reason = None if decision.preferred_model_available else decision.preferred_model_reason
            return ordered, profile.id, pre_reason

        routing_req = request.routing or RoutingRequest()
        if not effective_allow_fallback and routing_req.allow_fallback:
            routing_req = routing_req.model_copy(update={"allow_fallback": False})
        if streaming and "streaming" not in routing_req.required_capabilities:
            routing_req = routing_req.model_copy(
                update={"required_capabilities": [*routing_req.required_capabilities, "streaming"]}
            )

        decision = await self._router.route(
            routing_req,
            active_local_vram_mb=active_vram,
            active_local_large_models=active_large,
            circuit_breakers_override=breakers,
        )
        ordered_ids = (
            [decision.selected_model.id, *decision.fallback_model_ids]
            if effective_allow_fallback
            else [decision.selected_model.id]
        )
        profiles: list[ModelProfile] = []
        for mid in ordered_ids:
            prof = self._model_registry.get_model(mid)
            if prof is not None:
                profiles.append(prof)
        requested_id = decision.preferred_model_id or decision.selected_model.id
        pre_reason = decision.preferred_model_reason if decision.fallback_used else None
        return profiles, requested_id, pre_reason

    def _build_inference_request(
        self, request: UnifiedGenerateRequest, profile: ModelProfile
    ) -> InferenceRequest:
        timeout = request.timeout_seconds if request.timeout_seconds is not None else profile.timeout_seconds
        provider = self._model_registry.get_provider(profile.provider_id)
        is_local = provider is not None and provider.kind == "local"
        keep_alive = profile.keep_alive or (
            self._router._settings.ollama.keep_alive if is_local else None
        )
        num_ctx = profile.recommended_num_ctx or (
            min(profile.context_window, self._router._settings.ollama.default_num_ctx)
            if is_local
            else None
        )
        return InferenceRequest(
            model=profile.model_name,
            messages=request.messages,
            tools=request.tools,
            temperature=request.temperature,
            max_tokens=request.max_tokens,
            timeout_seconds=timeout,
            keep_alive=keep_alive,
            num_ctx=num_ctx,
        )

    async def generate(self, request: UnifiedGenerateRequest) -> InferenceResponse:
        """Route and execute non-streaming inference with circuit breakers and bounded retry budget."""
        chain, requested_model_id, pre_fallback_reason = await self._resolve_candidate_chain(
            request, streaming=False
        )
        effective_allow_fallback = bool(
            request.allow_fallback
            and (request.routing.allow_fallback if request.routing is not None else True)
        )
        breakers = self._provider_manager.circuit_breakers
        total_budget = min(
            self._max_attempts_per_request,
            1 + self._max_retry_budget,
        )
        attempts_used = 0
        last_error: ProviderError | None = None
        failure_notes: list[str] = []
        if pre_fallback_reason and requested_model_id:
            failure_notes.append(f"{requested_model_id}: {pre_fallback_reason}")

        for index, profile in enumerate(chain):
            if attempts_used >= total_budget:
                break
            adapter = self._provider_manager.get_provider(profile.provider_id)
            if adapter is None:
                continue

            try:
                permit = await breakers.acquire(profile.provider_id, profile.id)
            except CircuitOpenError as exc:
                from app.tools.audit import _redact_string

                last_error = exc
                failure_notes.append(_redact_string(f"{profile.id} ({profile.provider_id}): {exc}"))
                if effective_allow_fallback and index < len(chain) - 1:
                    continue
                raise

            inf_request = self._build_inference_request(request, profile)
            # Suppress nested adapter retries whenever alternative fallback candidates remain;
            # for single-candidate calls, cap inline retries to remaining gateway retry budget.
            inline_retries = 0 if len(chain) > 1 else max(0, total_budget - attempts_used - 1)
            attempts_used += 1
            budget_token = GATEWAY_RETRY_BUDGET.set(inline_retries)
            try:
                async with self._track_local_vram(profile):
                    response = await adapter.generate(inf_request)
                await breakers.record_success(profile.provider_id, profile.id, permit=permit)
                self._provider_manager.record_inference_success(
                    response.provider_id, latency_ms=response.latency_ms
                )
                fallback_used = bool(
                    (requested_model_id and profile.id != requested_model_id)
                    or pre_fallback_reason is not None
                    or index > 0
                )
                response.model_profile_id = profile.id
                response.requested_model_id = requested_model_id or profile.id
                response.selected_model_id = profile.id
                response.fallback_used = fallback_used
                response.fallback_reason = "; ".join(failure_notes) if fallback_used and failure_notes else None
                response.attempts = attempts_used
                self._record_success(
                    response.provider_id,
                    response.model,
                    response.usage,
                    response.latency_ms,
                    ttft_ms=response.ttft_ms,
                    tokens_per_second=response.tokens_per_second,
                    load_duration_ms=response.load_duration_ms,
                )
                await self._persist_usage(
                    provider_id=response.provider_id,
                    model_id=profile.id,
                    model_name=response.model,
                    usage=response.usage,
                    latency_ms=response.latency_ms,
                    ttft_ms=response.ttft_ms,
                    tokens_per_second=response.tokens_per_second,
                    load_duration_ms=response.load_duration_ms,
                    success=True,
                )
                return response
            except ProviderError as exc:
                provider_fault = is_provider_failure_exception(exc)
                await breakers.record_failure(
                    profile.provider_id, profile.id, error=exc, permit=permit
                )
                self._provider_manager.record_inference_failure(
                    profile.provider_id,
                    error_message=str(exc),
                    count_as_provider_error=provider_fault,
                )
                self._record_failure(profile.provider_id, profile.model_name)
                await self._persist_usage(
                    provider_id=profile.provider_id,
                    model_id=profile.id,
                    model_name=profile.model_name,
                    usage=TokenUsage(),
                    latency_ms=0.0,
                    success=False,
                    error_category=type(exc).__name__,
                    error_message=str(exc),
                )
                from app.tools.audit import _redact_string

                last_error = exc
                failure_notes.append(_redact_string(f"{profile.id} ({profile.provider_id}): {exc}"))
                # User input/validation errors (e.g. HTTP 400/422) never fail over silently
                if not provider_fault and not exc.retryable:
                    raise
                can_fail_over = (
                    effective_allow_fallback
                    and index < len(chain) - 1
                    and attempts_used < total_budget
                    and (exc.retryable or isinstance(exc, ProviderAuthError))
                )
                if not can_fail_over:
                    raise
            except BaseException:
                await breakers.release_probe(permit)
                raise
            finally:
                try:
                    GATEWAY_RETRY_BUDGET.reset(budget_token)
                except ValueError:
                    pass

        if last_error is not None:
            raise last_error
        raise ProviderResponseError("No provider adapter available", provider_id="gateway")

    async def stream(self, request: UnifiedGenerateRequest) -> AsyncIterator[StreamChunk]:
        """Route and execute streaming inference with circuit breakers and bounded retry budget."""
        chain, requested_model_id, pre_fallback_reason = await self._resolve_candidate_chain(
            request, streaming=True
        )
        effective_allow_fallback = bool(
            request.allow_fallback
            and (request.routing.allow_fallback if request.routing is not None else True)
        )
        breakers = self._provider_manager.circuit_breakers
        total_budget = min(self._max_attempts_per_request, 1 + self._max_retry_budget)
        attempts_used = 0
        last_error: ProviderError | None = None

        for index, profile in enumerate(chain):
            if attempts_used >= total_budget:
                break
            adapter = self._provider_manager.get_provider(profile.provider_id)
            if adapter is None:
                continue

            try:
                permit = await breakers.acquire(profile.provider_id, profile.id)
            except CircuitOpenError as exc:
                last_error = exc
                if effective_allow_fallback and index < len(chain) - 1:
                    continue
                raise

            inf_request = self._build_inference_request(request, profile)
            inline_retries = 0 if len(chain) > 1 else max(0, total_budget - attempts_used - 1)
            attempts_used += 1
            final_usage = TokenUsage()
            start = time.perf_counter()
            first_token_ms: float | None = None
            last_tps: float | None = None
            last_load_ms: float | None = None
            emitted_any = False

            budget_token = GATEWAY_RETRY_BUDGET.set(inline_retries)
            try:
                async with self._track_local_vram(profile):
                    async for chunk in adapter.stream(inf_request):
                        emitted_any = True
                        if chunk.usage is not None:
                            final_usage = chunk.usage
                        if chunk.ttft_ms is not None:
                            first_token_ms = chunk.ttft_ms
                        elif chunk.delta and first_token_ms is None:
                            first_token_ms = round((time.perf_counter() - start) * 1000.0, 2)
                        if chunk.tokens_per_second is not None:
                            last_tps = chunk.tokens_per_second
                        if chunk.load_duration_ms is not None:
                            last_load_ms = chunk.load_duration_ms
                        yield chunk

                elapsed_ms = round((time.perf_counter() - start) * 1000.0, 2)
                await breakers.record_success(profile.provider_id, profile.id, permit=permit)
                self._provider_manager.record_inference_success(
                    profile.provider_id, latency_ms=elapsed_ms
                )
                self._record_success(
                    profile.provider_id,
                    profile.model_name,
                    final_usage,
                    elapsed_ms,
                    ttft_ms=first_token_ms,
                    tokens_per_second=last_tps,
                    load_duration_ms=last_load_ms,
                )
                await self._persist_usage(
                    provider_id=profile.provider_id,
                    model_id=profile.id,
                    model_name=profile.model_name,
                    usage=final_usage,
                    latency_ms=elapsed_ms,
                    ttft_ms=first_token_ms,
                    tokens_per_second=last_tps,
                    load_duration_ms=last_load_ms,
                    success=True,
                )
                return
            except ProviderError as exc:
                provider_fault = is_provider_failure_exception(exc)
                await breakers.record_failure(
                    profile.provider_id, profile.id, error=exc, permit=permit
                )
                self._provider_manager.record_inference_failure(
                    profile.provider_id,
                    error_message=str(exc),
                    count_as_provider_error=provider_fault,
                )
                self._record_failure(profile.provider_id, profile.model_name)
                await self._persist_usage(
                    provider_id=profile.provider_id,
                    model_id=profile.id,
                    model_name=profile.model_name,
                    usage=TokenUsage(),
                    latency_ms=round((time.perf_counter() - start) * 1000.0, 2),
                    success=False,
                    error_category=type(exc).__name__,
                    error_message=str(exc),
                )
                last_error = exc
                if emitted_any or (not provider_fault and not exc.retryable):
                    raise
                can_fail_over = (
                    effective_allow_fallback
                    and index < len(chain) - 1
                    and attempts_used < total_budget
                    and (exc.retryable or isinstance(exc, ProviderAuthError))
                )
                if not can_fail_over:
                    raise
            except (asyncio.CancelledError, GeneratorExit):
                await breakers.release_probe(permit)
                self._record_failure(profile.provider_id, profile.model_name)
                raise
            finally:
                try:
                    GATEWAY_RETRY_BUDGET.reset(budget_token)
                except ValueError:
                    pass

        if last_error is not None:
            raise last_error
        raise ProviderResponseError("No provider adapter available", provider_id="gateway")
