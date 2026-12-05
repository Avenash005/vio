"""Unified model execution gateway with automatic fallback, VRAM slot tracking, and usage stats."""

from __future__ import annotations

import asyncio
from collections.abc import AsyncIterator
from contextlib import asynccontextmanager
from dataclasses import dataclass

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


class ModelGateway:
    """Unified execution interface used by agents and API endpoints.

    Providers can be switched via routing or config without changing any agent code.
    """

    def __init__(
        self,
        model_registry: ModelRegistry,
        provider_manager: ProviderManager,
        router: ModelRouter,
    ) -> None:
        self._model_registry = model_registry
        self._provider_manager = provider_manager
        self._router = router
        self._usage: dict[tuple[str, str], _UsageAccumulator] = {}
        self._lock = asyncio.Lock()
        self._active_local_vram_mb = 0
        self._active_local_large_models = 0

    @asynccontextmanager
    async def _track_local_vram(self, profile: ModelProfile) -> AsyncIterator[None]:
        provider = self._model_registry.get_provider(profile.provider_id)
        is_local = provider is not None and provider.kind == "local"
        vram = profile.estimated_vram_mb or 0
        is_large = is_local and vram >= _LARGE_LOCAL_MODEL_THRESHOLD_MB

        if is_local:
            async with self._lock:
                self._active_local_vram_mb += vram
                if is_large:
                    self._active_local_large_models += 1
        try:
            yield
        finally:
            if is_local:
                async with self._lock:
                    self._active_local_vram_mb = max(0, self._active_local_vram_mb - vram)
                    if is_large:
                        self._active_local_large_models = max(
                            0, self._active_local_large_models - 1
                        )

    def _record_success(
        self, provider_id: str, model: str, usage: TokenUsage, latency_ms: float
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

    def _record_failure(self, provider_id: str, model: str) -> None:
        key = (provider_id, model)
        acc = self._usage.setdefault(key, _UsageAccumulator())
        acc.requests += 1
        acc.failures += 1

    def get_usage_summary(self) -> ModelUsageResponse:
        """Return observed in-memory request and token usage counters."""
        entries: list[ModelUsageEntry] = []
        total_requests = 0
        for (provider_id, model), acc in sorted(self._usage.items()):
            total_requests += acc.requests
            successes = max(0, acc.requests - acc.failures)
            avg_lat = round(acc.total_latency_ms / successes, 2) if successes > 0 else 0.0
            entries.append(
                ModelUsageEntry(
                    provider_id=provider_id,
                    model=model,
                    requests=acc.requests,
                    failures=acc.failures,
                    prompt_tokens=acc.prompt_tokens,
                    completion_tokens=acc.completion_tokens,
                    total_tokens=acc.total_tokens,
                    avg_latency_ms=avg_lat,
                )
            )
        return ModelUsageResponse(total_requests=total_requests, entries=entries)

    async def _resolve_candidate_chain(
        self, request: UnifiedGenerateRequest
    ) -> list[ModelProfile]:
        if request.model_id is not None:
            profile = self._model_registry.get_model(request.model_id)
            if profile is None:
                raise NoEligibleModelError(f"Unknown model_id '{request.model_id}'")
            if request.routing is not None and request.allow_fallback and request.routing.allow_fallback:
                try:
                    decision = await self._router.route(
                        request.routing,
                        active_local_vram_mb=self._active_local_vram_mb,
                        active_local_large_models=self._active_local_large_models,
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
            active_local_vram_mb=self._active_local_vram_mb,
            active_local_large_models=self._active_local_large_models,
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

    async def generate(self, request: UnifiedGenerateRequest) -> InferenceResponse:
        """Route and execute a non-streaming inference call with retryable fallback."""
        chain = await self._resolve_candidate_chain(request)
        last_error: ProviderError | None = None

        for index, profile in enumerate(chain):
            adapter = self._provider_manager.get_provider(profile.provider_id)
            if adapter is None:
                continue

            inf_request = InferenceRequest(
                model=profile.model_name,
                messages=request.messages,
                tools=request.tools,
                temperature=request.temperature,
                max_tokens=request.max_tokens,
                timeout_seconds=request.timeout_seconds,
            )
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
                )
                return response
            except ProviderError as exc:
                self._record_failure(profile.provider_id, profile.model_name)
                last_error = exc
                if not exc.retryable or index >= len(chain) - 1:
                    raise

        if last_error is not None:
            raise last_error
        raise ProviderResponseError("No provider adapter available", provider_id="gateway")

    async def stream(self, request: UnifiedGenerateRequest) -> AsyncIterator[StreamChunk]:
        """Route and execute a streaming inference call yielding normalized StreamChunks."""
        chain = await self._resolve_candidate_chain(request)
        profile = chain[0]
        adapter = self._provider_manager.get_provider(profile.provider_id)
        if adapter is None:
            raise ProviderResponseError(
                f"Provider adapter '{profile.provider_id}' not registered",
                provider_id=profile.provider_id,
            )

        inf_request = InferenceRequest(
            model=profile.model_name,
            messages=request.messages,
            temperature=request.temperature,
            max_tokens=request.max_tokens,
            timeout_seconds=request.timeout_seconds,
        )

        final_usage = TokenUsage()
        try:
            async with self._track_local_vram(profile):
                async for chunk in adapter.stream(inf_request):
                    if chunk.usage is not None:
                        final_usage = chunk.usage
                    yield chunk
            self._record_success(profile.provider_id, profile.model_name, final_usage, 0.0)
        except ProviderError:
            self._record_failure(profile.provider_id, profile.model_name)
            raise
