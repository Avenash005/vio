"""Unified model execution gateway with automatic fallback, bounded local VRAM slots, and metrics."""

from __future__ import annotations

import asyncio
import time
from collections.abc import AsyncIterator
from contextlib import asynccontextmanager
from dataclasses import dataclass
from typing import Any

from app.models.errors import NoEligibleModelError, ProviderError, ProviderResponseError
from app.models.provider_manager import ProviderManager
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
    ) -> None:
        self._model_registry = model_registry
        self._provider_manager = provider_manager
        self._router = router
        self._usage_store = usage_store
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
                error_message=error_message,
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
        self, request: UnifiedGenerateRequest
    ) -> list[ModelProfile]:
        async with self._lock:
            active_vram = self._active_local_vram_mb
            active_large = self._active_local_large_models

        if request.model_id is not None:
            profile = self._model_registry.get_model(request.model_id)
            if profile is None:
                raise NoEligibleModelError(f"Unknown model_id '{request.model_id}'")
            if request.routing is not None and request.allow_fallback and request.routing.allow_fallback:
                try:
                    decision = await self._router.route(
                        request.routing,
                        active_local_vram_mb=active_vram,
                        active_local_large_models=active_large,
                    )
                    ordered = [profile]
                    seen = {profile.id}
                    for mid in [decision.selected_model.id, *decision.fallback_model_ids]:
                        if mid in seen:
                            continue
                        prof = self._model_registry.get_model(mid)
                        if prof is not None:
                            ordered.append(prof)
                            seen.add(mid)
                    return ordered
                except NoEligibleModelError:
                    return [profile]
            return [profile]

        routing_req = request.routing or RoutingRequest()
        if not request.allow_fallback and routing_req.allow_fallback:
            routing_req = routing_req.model_copy(update={"allow_fallback": False})
        decision = await self._router.route(
            routing_req,
            active_local_vram_mb=active_vram,
            active_local_large_models=active_large,
        )
        ordered_ids = (
            [decision.selected_model.id, *decision.fallback_model_ids]
            if routing_req.allow_fallback and request.allow_fallback
            else [decision.selected_model.id]
        )
        profiles: list[ModelProfile] = []
        for mid in ordered_ids:
            prof = self._model_registry.get_model(mid)
            if prof is not None:
                profiles.append(prof)
        return profiles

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
        """Route and execute a non-streaming inference call with retryable fallback."""
        chain = await self._resolve_candidate_chain(request)
        last_error: ProviderError | None = None

        for index, profile in enumerate(chain):
            adapter = self._provider_manager.get_provider(profile.provider_id)
            if adapter is None:
                continue

            inf_request = self._build_inference_request(request, profile)
            try:
                async with self._track_local_vram(profile):
                    response = await adapter.generate(inf_request)
                response.model_profile_id = profile.id
                response.fallback_used = index > 0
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
                last_error = exc
                if not exc.retryable or index >= len(chain) - 1:
                    raise

        if last_error is not None:
            raise last_error
        raise ProviderResponseError("No provider adapter available", provider_id="gateway")

    async def stream(self, request: UnifiedGenerateRequest) -> AsyncIterator[StreamChunk]:
        """Route and execute a streaming inference call yielding normalized StreamChunks with fallback."""
        chain = await self._resolve_candidate_chain(request)
        last_error: ProviderError | None = None

        for index, profile in enumerate(chain):
            adapter = self._provider_manager.get_provider(profile.provider_id)
            if adapter is None:
                continue

            inf_request = self._build_inference_request(request, profile)
            final_usage = TokenUsage()
            start = time.perf_counter()
            first_token_ms: float | None = None
            last_tps: float | None = None
            last_load_ms: float | None = None
            emitted_any = False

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
                if emitted_any or not exc.retryable or index >= len(chain) - 1:
                    raise
            except (asyncio.CancelledError, GeneratorExit):
                self._record_failure(profile.provider_id, profile.model_name)
                raise

        if last_error is not None:
            raise last_error
        raise ProviderResponseError("No provider adapter available", provider_id="gateway")
