"""Model registry, provider health, discovery, routing, and unified inference endpoints."""

from __future__ import annotations

import json
from collections.abc import AsyncIterator

from fastapi import APIRouter, Depends, HTTPException, Query, status
from fastapi.responses import StreamingResponse

from app.api.dependencies import (
    get_app_settings,
    get_command_store,
    get_model_gateway,
    get_model_registry,
    get_model_router,
    get_ollama_client,
    get_provider_manager,
)
from app.core.config import AppSettings
from app.storage.store import CommandSpaceStore
from app.models.errors import (
    NoEligibleModelError,
    ProviderAuthError,
    ProviderError,
    ProviderRateLimitError,
    ProviderTimeoutError,
    ProviderUnavailableError,
)
from app.models.gateway import ModelGateway
from app.models.ollama import OllamaClient
from app.models.provider_manager import ProviderManager
from app.models.registry import ModelRegistry
from app.models.router import ModelRouter
from app.models.schemas import (
    InferenceResponse,
    ModelDiscoveryResponse,
    ModelListResponse,
    ModelUsageResponse,
    OllamaConnectivityStatus,
    OllamaLoadRequest,
    OllamaRunningStatus,
    ProviderAndModelCircuitHealthResponse,
    ProviderHealthListResponse,
    ProviderListResponse,
    RoutingDecision,
    RoutingRequest,
    UnifiedGenerateRequest,
)

from app.tools.audit import _redact_string

router = APIRouter(prefix="/models", tags=["models"])


def _map_provider_error(exc: ProviderError) -> HTTPException:
    detail = _redact_string(str(exc))
    if isinstance(exc, ProviderAuthError):
        return HTTPException(status_code=status.HTTP_502_BAD_GATEWAY, detail=detail)
    if isinstance(exc, ProviderTimeoutError):
        return HTTPException(status_code=status.HTTP_504_GATEWAY_TIMEOUT, detail=detail)
    if isinstance(exc, ProviderRateLimitError):
        return HTTPException(status_code=status.HTTP_429_TOO_MANY_REQUESTS, detail=detail)
    if isinstance(exc, ProviderUnavailableError):
        return HTTPException(status_code=status.HTTP_503_SERVICE_UNAVAILABLE, detail=detail)
    return HTTPException(status_code=status.HTTP_502_BAD_GATEWAY, detail=detail)


@router.get("", response_model=ModelListResponse, summary="List configured models and runtime availability")
async def list_models(
    probe_ollama: bool = Query(
        default=True,
        description="When true, query local Ollama to verify installed local models",
    ),
    settings: AppSettings = Depends(get_app_settings),
    registry: ModelRegistry = Depends(get_model_registry),
    ollama_client: OllamaClient = Depends(get_ollama_client),
) -> ModelListResponse:
    """List configured model profiles enriched with real provider/Ollama availability."""
    ollama_status = (
        await ollama_client.check_connectivity()
        if probe_ollama
        else OllamaConnectivityStatus(connected=False, base_url=ollama_client.base_url)
    )
    models = registry.list_models(
        configured_secrets=settings.configured_secrets,
        ollama_status=ollama_status,
    )
    return ModelListResponse(
        count=len(models),
        models=models,
        ollama_connected=ollama_status.connected,
        discovered_ollama_models=ollama_status.installed_models,
    )


@router.get("/providers", response_model=ProviderListResponse, summary="List configured model providers")
def list_providers(
    settings: AppSettings = Depends(get_app_settings),
    registry: ModelRegistry = Depends(get_model_registry),
) -> ProviderListResponse:
    """List registered AI providers with credential readiness flags (never raw keys)."""
    providers = registry.list_providers(configured_secrets=settings.configured_secrets)
    return ProviderListResponse(count=len(providers), providers=providers)


@router.get(
    "/providers/health",
    response_model=ProviderHealthListResponse,
    summary="Check live or cached health across all registered model providers",
)
async def check_providers_health(
    refresh: bool = Query(
        default=False,
        description="When true, bypass health cache TTL and run fresh probes immediately",
    ),
    provider_manager: ProviderManager = Depends(get_provider_manager),
) -> ProviderHealthListResponse:
    """Return cached provider health within TTL, or run concurrent probes without retries."""
    return await provider_manager.check_all_health(force_refresh=refresh)


@router.get(
    "/health/circuits",
    response_model=ProviderAndModelCircuitHealthResponse,
    summary="Inspect cached provider health and per-provider/per-model circuit breaker states",
)
async def get_health_and_circuits(
    refresh: bool = Query(
        default=False,
        description="When true, refresh provider health probes before returning snapshot",
    ),
    provider_manager: ProviderManager = Depends(get_provider_manager),
) -> ProviderAndModelCircuitHealthResponse:
    """Return cached health telemetry, circuit states, cooldown timers, and monitor status."""
    return await provider_manager.get_circuit_health_snapshot(refresh=refresh)


@router.get(
    "/discover",
    response_model=ModelDiscoveryResponse,
    summary="Discover live models across discovery-capable providers",
)
async def discover_models(
    provider_manager: ProviderManager = Depends(get_provider_manager),
) -> ModelDiscoveryResponse:
    """Query discovery-enabled providers for available models without failing on unconfigured keys."""
    return await provider_manager.discover_all_models()


@router.get(
    "/ollama/status",
    response_model=OllamaConnectivityStatus,
    summary="Check local Ollama connectivity and installed models",
)
async def get_ollama_status(
    ollama_client: OllamaClient = Depends(get_ollama_client),
) -> OllamaConnectivityStatus:
    """Check whether the local Ollama server is reachable and list installed models."""
    return await ollama_client.check_connectivity()


@router.get(
    "/ollama/running",
    response_model=OllamaRunningStatus,
    summary="Inspect currently VRAM-loaded Ollama models (/api/ps)",
)
async def get_ollama_running(
    ollama_client: OllamaClient = Depends(get_ollama_client),
) -> OllamaRunningStatus:
    """List models currently loaded in Ollama GPU/RAM memory."""
    return await ollama_client.list_running_models()


@router.post(
    "/ollama/load",
    summary="Preload a local Ollama model with configurable keep_alive",
)
async def load_ollama_model(
    request: OllamaLoadRequest,
    ollama_client: OllamaClient = Depends(get_ollama_client),
) -> dict[str, object]:
    """Warm up an Ollama model into VRAM with keep_alive."""
    try:
        result = await ollama_client.set_model_keep_alive(request.model, keep_alive=request.keep_alive)
        return {"status": "loaded", "model": request.model, "keep_alive": request.keep_alive, "detail": result}
    except Exception as exc:
        raise HTTPException(
            status_code=status.HTTP_502_BAD_GATEWAY,
            detail=_redact_string(f"Failed to load Ollama model '{request.model}': {exc}"),
        ) from exc


@router.post(
    "/ollama/unload",
    summary="Unload a local Ollama model from VRAM (keep_alive=0)",
)
async def unload_ollama_model(
    request: OllamaLoadRequest,
    ollama_client: OllamaClient = Depends(get_ollama_client),
) -> dict[str, object]:
    """Immediately release VRAM held by an Ollama model."""
    try:
        result = await ollama_client.set_model_keep_alive(request.model, keep_alive=0)
        return {"status": "unloaded", "model": request.model, "detail": result}
    except Exception as exc:
        raise HTTPException(
            status_code=status.HTTP_502_BAD_GATEWAY,
            detail=_redact_string(f"Failed to unload Ollama model '{request.model}': {exc}"),
        ) from exc


@router.post(
    "/route",
    response_model=RoutingDecision,
    summary="Select optimal model based on complexity, capabilities, cost, and GPU VRAM",
)
async def route_model(
    request: RoutingRequest,
    model_router: ModelRouter = Depends(get_model_router),
    gateway: ModelGateway = Depends(get_model_gateway),
) -> RoutingDecision:
    """Evaluate configured models and return the winning routing decision and fallbacks."""
    try:
        return await model_router.route(
            request,
            active_local_vram_mb=gateway.active_local_vram_mb,
            active_local_large_models=gateway.active_local_large_models,
        )
    except NoEligibleModelError as exc:
        raise HTTPException(
            status_code=status.HTTP_422_UNPROCESSABLE_CONTENT,
            detail=str(exc),
        ) from exc


@router.post(
    "/generate",
    response_model=InferenceResponse,
    summary="Execute a unified non-streaming inference request",
)
async def generate_completion(
    request: UnifiedGenerateRequest,
    gateway: ModelGateway = Depends(get_model_gateway),
) -> InferenceResponse:
    """Route and execute inference across any local or cloud provider."""
    try:
        return await gateway.generate(request)
    except NoEligibleModelError as exc:
        raise HTTPException(
            status_code=status.HTTP_422_UNPROCESSABLE_CONTENT,
            detail=str(exc),
        ) from exc
    except ProviderError as exc:
        raise _map_provider_error(exc) from exc


@router.post(
    "/stream",
    summary="Execute a unified streaming inference request via Server-Sent Events",
)
async def stream_completion(
    request: UnifiedGenerateRequest,
    gateway: ModelGateway = Depends(get_model_gateway),
) -> StreamingResponse:
    """Stream normalized StreamChunk JSON payloads as Server-Sent Events."""
    try:
        stream_iter = gateway.stream(request)
        first_chunk = await anext(stream_iter, None)
    except NoEligibleModelError as exc:
        raise HTTPException(
            status_code=status.HTTP_422_UNPROCESSABLE_CONTENT,
            detail=str(exc),
        ) from exc
    except ProviderError as exc:
        raise _map_provider_error(exc) from exc

    async def event_generator() -> AsyncIterator[str]:
        try:
            if first_chunk is not None:
                yield f"data: {first_chunk.model_dump_json()}\n\n"
            async for chunk in stream_iter:
                yield f"data: {chunk.model_dump_json()}\n\n"
        except ProviderError as exc:
            error_payload = json.dumps({"error": str(exc), "provider_id": exc.provider_id})
            yield f"event: error\ndata: {error_payload}\n\n"

    return StreamingResponse(event_generator(), media_type="text/event-stream")


@router.get(
    "/usage",
    response_model=ModelUsageResponse,
    summary="Inspect observed per-provider and per-model usage counters",
)
def get_model_usage(
    gateway: ModelGateway = Depends(get_model_gateway),
) -> ModelUsageResponse:
    """Return real in-memory request, failure, token, TTFT, TPS, and latency statistics."""
    return gateway.get_usage_summary()


@router.get(
    "/usage/history",
    summary="Inspect persisted model inference usage logs from SQLite",
)
async def get_model_usage_history(
    limit: int = Query(default=100, ge=1, le=1000),
    command_store: CommandSpaceStore = Depends(get_command_store),
) -> dict[str, object]:
    """Return persisted model usage telemetry including TTFT, TPS, and failure diagnostics."""
    logs = await command_store.list_model_usage_logs(limit=limit)
    return {"count": len(logs), "logs": logs}
