"""Provider adapter lifecycle, health check aggregation, and live model discovery."""

from __future__ import annotations

import asyncio
import time
from collections.abc import Callable, Mapping

import httpx

from app.core.config import AppSettings, CredentialResolver
from app.models.circuit_breaker import CircuitBreakerRegistry
from app.models.errors import ProviderAuthError, ProviderError
from app.models.providers._openai_compat import (
    execute_openai_discover,
    execute_openai_generate,
    execute_openai_health_check,
    execute_openai_stream,
)
from app.models.providers.anthropic import AnthropicProvider
from app.models.providers.base import GATEWAY_RETRY_BUDGET, BaseModelProvider, utc_now_iso
from app.models.providers.gemini import GeminiProvider
from app.models.providers.ollama import OllamaProvider
from app.models.providers.openai import OpenAIProvider
from app.models.providers.openrouter import OpenRouterProvider
from app.models.registry import ModelRegistry
from app.models.schemas import (
    DiscoveredModel,
    InferenceRequest,
    InferenceResponse,
    ModelDiscoveryResponse,
    ProviderAndModelCircuitHealthResponse,
    ProviderConfig,
    ProviderDiscoveryResult,
    ProviderHealthListResponse,
    ProviderHealthStatus,
    StreamChunk,
)


class GenericOpenAICompatProvider(BaseModelProvider):
    """Adapter for any additional configurable OpenAI-compatible API endpoint."""

    def _headers(self, api_key: str) -> dict[str, str]:
        headers = {"Content-Type": "application/json"}
        if api_key:
            headers["Authorization"] = f"Bearer {api_key}"
        return headers

    async def health_check(self) -> ProviderHealthStatus:
        if not self.config.enabled:
            return self._health_disabled()
        try:
            api_key = self._require_api_key()
        except ProviderAuthError as exc:
            return self._health_unconfigured(str(exc))
        return await execute_openai_health_check(self, self._headers(api_key), api_key)

    async def discover_models(self) -> list[DiscoveredModel]:
        self._ensure_enabled()
        api_key = self._require_api_key()
        return await execute_openai_discover(self, self._headers(api_key), api_key)

    async def generate(self, request: InferenceRequest) -> InferenceResponse:
        self._ensure_enabled()
        api_key = self._require_api_key()
        return await execute_openai_generate(self, request, self._headers(api_key), api_key)

    async def stream(self, request: InferenceRequest):
        self._ensure_enabled()
        api_key = self._require_api_key()
        async for chunk in execute_openai_stream(self, request, self._headers(api_key), api_key):
            yield chunk

_PROVIDER_CLASSES: dict[str, type[BaseModelProvider]] = {
    "ollama": OllamaProvider,
    "openai": OpenAIProvider,
    "anthropic": AnthropicProvider,
    "gemini": GeminiProvider,
    "openrouter": OpenRouterProvider,
}


class ProviderManager:
    """Instantiates and manages provider adapters for all configured AI providers."""

    def __init__(
        self,
        model_registry: ModelRegistry,
        settings: AppSettings,
        credential_resolver: CredentialResolver,
        *,
        transports: Mapping[str, httpx.AsyncBaseTransport] | None = None,
        retry_base_delay: float = 0.25,
        circuit_breakers: CircuitBreakerRegistry | None = None,
        health_cache_ttl_seconds: float | None = None,
        monitor_interval_seconds: float | None = None,
        clock: Callable[[], float] = time.monotonic,
    ) -> None:
        self._model_registry = model_registry
        self._settings = settings
        self._clock = clock
        self._providers: dict[str, BaseModelProvider] = {}
        transport_map = dict(transports or {})

        res_cfg = settings.resilience
        self._health_cache_ttl_seconds = (
            max(0.0, float(health_cache_ttl_seconds))
            if health_cache_ttl_seconds is not None
            else res_cfg.health_cache_ttl_seconds
        )
        self._monitor_interval_seconds = (
            max(0.0, float(monitor_interval_seconds))
            if monitor_interval_seconds is not None
            else res_cfg.health_monitor_interval_seconds
        )
        self._circuit_breakers = circuit_breakers or CircuitBreakerRegistry(
            failure_threshold=res_cfg.circuit_failure_threshold,
            rate_limit_threshold=res_cfg.circuit_rate_limit_threshold,
            cooldown_seconds=res_cfg.circuit_cooldown_seconds,
            clock=clock,
        )
        self._health_cache: dict[str, ProviderHealthStatus] = {}
        self._cache_checked_mono: float = 0.0
        self._last_success_at: dict[str, str] = {}
        self._last_error_at: dict[str, str] = {}
        self._last_error_msg: dict[str, str] = {}
        self._error_counts: dict[str, int] = {}
        self._health_lock = asyncio.Lock()
        self._monitor_task: asyncio.Task[None] | None = None
        self._monitor_stop_event = asyncio.Event()

        for status in model_registry.list_providers(settings.configured_secrets):
            cfg = model_registry.get_provider(status.id)
            if cfg is None:
                continue
            adapter = self._build_adapter(
                cfg=cfg,
                settings=settings,
                credential_resolver=credential_resolver,
                transport=transport_map.get(cfg.id),
                retry_base_delay=retry_base_delay,
            )
            self._providers[cfg.id] = adapter

    @property
    def circuit_breakers(self) -> CircuitBreakerRegistry:
        return self._circuit_breakers

    @property
    def monitor_running(self) -> bool:
        return self._monitor_task is not None and not self._monitor_task.done()

    @staticmethod
    def _build_adapter(
        cfg: ProviderConfig,
        settings: AppSettings,
        credential_resolver: CredentialResolver,
        transport: httpx.AsyncBaseTransport | None,
        retry_base_delay: float,
    ) -> BaseModelProvider:
        cls = _PROVIDER_CLASSES.get(cfg.id)
        if cls is None:
            if cfg.api_format in ("openai", "auto"):
                cls = GenericOpenAICompatProvider
            elif cfg.api_format == "ollama":
                cls = OllamaProvider
            elif cfg.api_format == "anthropic":
                cls = AnthropicProvider
            elif cfg.api_format == "gemini":
                cls = GeminiProvider
            else:
                raise ValueError(f"Unsupported provider id '{cfg.id}'")

        # Apply settings override for Ollama base_url / timeout if configured.
        effective_cfg = cfg
        timeout = float(settings.orchestrator.default_timeout_seconds)
        if cfg.id == "ollama" or cfg.api_format == "ollama":
            effective_cfg = cfg.model_copy(update={"base_url": settings.ollama.base_url})
            timeout = settings.ollama.timeout_seconds

        return cls(
            config=effective_cfg,
            credential_resolver=credential_resolver,
            default_timeout_seconds=timeout,
            max_retries=settings.orchestrator.max_retries,
            retry_base_delay=retry_base_delay,
            transport=transport,
        )

    async def aclose(self) -> None:
        """Stop background health monitor and close pooled HTTP connections cleanly."""
        await self.stop_health_monitor()
        await asyncio.gather(*(adapter.aclose() for adapter in self._providers.values()))

    def get_provider(self, provider_id: str) -> BaseModelProvider | None:
        return self._providers.get(provider_id)

    def list_provider_ids(self) -> list[str]:
        return list(self._providers.keys())

    def start_health_monitor(self, *, interval_seconds: float | None = None) -> None:
        """Start periodic background provider health monitoring cleanly."""
        interval = (
            max(0.0, float(interval_seconds))
            if interval_seconds is not None
            else self._monitor_interval_seconds
        )
        if interval <= 0 or self.monitor_running:
            return
        self._monitor_stop_event.clear()
        self._monitor_task = asyncio.create_task(
            self._health_monitor_loop(interval),
            name="violet-provider-health-monitor",
        )

    async def stop_health_monitor(self) -> None:
        """Stop background provider health monitoring cleanly without dangling tasks."""
        self._monitor_stop_event.set()
        task = self._monitor_task
        self._monitor_task = None
        if task is None:
            return
        if not task.done():
            task.cancel()
        try:
            await task
        except asyncio.CancelledError:
            pass

    async def _health_monitor_loop(self, interval: float) -> None:
        while not self._monitor_stop_event.is_set():
            try:
                await asyncio.wait_for(self._monitor_stop_event.wait(), timeout=interval)
                break
            except TimeoutError:
                pass
            if self._monitor_stop_event.is_set():
                break
            try:
                await self.check_all_health(force_refresh=True)
            except asyncio.CancelledError:
                raise
            except Exception:
                pass

    def _enrich_health_status(
        self, base: ProviderHealthStatus, *, cached: bool
    ) -> ProviderHealthStatus:
        _, cb_state, _, cb_reason = self._circuit_breakers.is_routable(base.provider_id)
        prov_snaps = self._circuit_breakers._providers.get(base.provider_id)
        consec = prov_snaps.consecutive_failures if prov_snaps is not None else 0
        healthy = base.healthy and cb_state != "open"
        status = base.status
        error = base.error
        if cb_state == "open":
            healthy = False
            status = "degraded" if base.healthy else base.status
            error = cb_reason or error
        return base.model_copy(
            update={
                "healthy": healthy,
                "status": status,
                "error": error,
                "circuit_state": cb_state,
                "last_success_at_utc": self._last_success_at.get(base.provider_id),
                "last_error_at_utc": self._last_error_at.get(base.provider_id),
                "error_count": self._error_counts.get(base.provider_id, 0),
                "consecutive_failures": consec,
                "cached": cached,
            }
        )

    def record_inference_success(
        self, provider_id: str, *, latency_ms: float, timestamp_utc: str | None = None
    ) -> None:
        """Update cached provider telemetry passively after a successful inference request."""
        now_utc = timestamp_utc or utc_now_iso()
        self._last_success_at[provider_id] = now_utc
        existing = self._health_cache.get(provider_id)
        if existing is not None:
            self._health_cache[provider_id] = existing.model_copy(
                update={
                    "healthy": True,
                    "status": "healthy",
                    "latency_ms": latency_ms,
                    "error": None,
                    "checked_at_utc": now_utc,
                    "last_success_at_utc": now_utc,
                }
            )
        else:
            adapter = self._providers.get(provider_id)
            if adapter is not None:
                self._health_cache[provider_id] = ProviderHealthStatus(
                    provider_id=provider_id,
                    name=adapter.config.name,
                    kind=adapter.config.kind,
                    healthy=True,
                    status="healthy",
                    latency_ms=latency_ms,
                    checked_at_utc=now_utc,
                    last_success_at_utc=now_utc,
                )

    def record_inference_failure(
        self,
        provider_id: str,
        *,
        error_message: str,
        count_as_provider_error: bool = True,
        timestamp_utc: str | None = None,
    ) -> None:
        """Update cached provider health passively when an inference call fails."""
        if not count_as_provider_error:
            return
        from app.tools.audit import _redact_string

        now_utc = timestamp_utc or utc_now_iso()
        self._last_error_at[provider_id] = now_utc
        self._last_error_msg[provider_id] = _redact_string(error_message)[:300]
        self._error_counts[provider_id] = self._error_counts.get(provider_id, 0) + 1
        existing = self._health_cache.get(provider_id)
        if existing is not None:
            self._health_cache[provider_id] = existing.model_copy(
                update={
                    "healthy": False,
                    "status": "degraded",
                    "error": self._last_error_msg[provider_id],
                    "checked_at_utc": now_utc,
                    "last_error_at_utc": now_utc,
                    "error_count": self._error_counts[provider_id],
                }
            )

    async def check_all_health(self, *, force_refresh: bool = False) -> ProviderHealthListResponse:
        """Return cached provider health within TTL, or run concurrent probes without retries."""
        async with self._health_lock:
            now_mono = self._clock()
            cache_valid = (
                not force_refresh
                and self._health_cache_ttl_seconds > 0
                and len(self._health_cache) == len(self._providers)
                and self._cache_checked_mono > 0
                and (now_mono - self._cache_checked_mono) < self._health_cache_ttl_seconds
            )
            if cache_valid:
                cached_list = [
                    self._enrich_health_status(self._health_cache[pid], cached=True)
                    for pid in self._providers
                    if pid in self._health_cache
                ]
                healthy_count = sum(1 for r in cached_list if r.healthy)
                return ProviderHealthListResponse(
                    count=len(cached_list),
                    healthy_count=healthy_count,
                    providers=cached_list,
                )

            adapters = list(self._providers.values())
            token = GATEWAY_RETRY_BUDGET.set(0)
            try:
                raw_results: list[ProviderHealthStatus] = await asyncio.gather(
                    *(adapter.health_check() for adapter in adapters)
                )
            finally:
                GATEWAY_RETRY_BUDGET.reset(token)

            results: list[ProviderHealthStatus] = []
            for item in raw_results:
                if item.healthy and item.provider_id not in self._last_success_at:
                    self._last_success_at[item.provider_id] = item.checked_at_utc
                if not item.healthy and item.error and item.status in ("unreachable", "degraded"):
                    self._last_error_at.setdefault(item.provider_id, item.checked_at_utc)
                self._health_cache[item.provider_id] = item
                results.append(self._enrich_health_status(item, cached=False))

            self._cache_checked_mono = self._clock()
            healthy_count = sum(1 for r in results if r.healthy)
            return ProviderHealthListResponse(
                count=len(results),
                healthy_count=healthy_count,
                providers=results,
            )

    async def get_circuit_health_snapshot(
        self, *, refresh: bool = False
    ) -> ProviderAndModelCircuitHealthResponse:
        """Return cached/refreshed provider health plus all provider and model circuit states."""
        health = await self.check_all_health(force_refresh=refresh)
        prov_circuits, model_circuits = await self._circuit_breakers.snapshot_all()
        return ProviderAndModelCircuitHealthResponse(
            count=health.count,
            healthy_count=health.healthy_count,
            monitor_running=self.monitor_running,
            cache_ttl_seconds=self._health_cache_ttl_seconds,
            providers=health.providers,
            provider_circuits=prov_circuits,
            model_circuits=model_circuits,
        )

    async def discover_all_models(self) -> ModelDiscoveryResponse:
        """Discover models from discovery-capable providers without failing on unconfigured ones."""
        results: list[ProviderDiscoveryResult] = await asyncio.gather(
            *(self._discover_one(adapter) for adapter in self._providers.values())
        )
        total = sum(len(item.models) for item in results)
        return ModelDiscoveryResponse(total_discovered=total, providers=results)

    async def _discover_one(self, adapter: BaseModelProvider) -> ProviderDiscoveryResult:
        if not adapter.config.enabled:
            return ProviderDiscoveryResult(
                provider_id=adapter.provider_id,
                status="skipped",
                error="Provider is disabled in configuration",
            )
        if not adapter.config.supports_discovery:
            return ProviderDiscoveryResult(
                provider_id=adapter.provider_id,
                status="skipped",
                error="Provider does not advertise model discovery",
            )
        try:
            models = await adapter.discover_models()
            return ProviderDiscoveryResult(
                provider_id=adapter.provider_id,
                status="ok",
                models=models,
            )
        except ProviderAuthError as exc:
            return ProviderDiscoveryResult(
                provider_id=adapter.provider_id,
                status="skipped",
                error=str(exc),
            )
        except ProviderError as exc:
            return ProviderDiscoveryResult(
                provider_id=adapter.provider_id,
                status="error",
                error=str(exc),
            )
