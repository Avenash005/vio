"""Health check endpoints."""

from __future__ import annotations

from datetime import datetime, timezone

from fastapi import APIRouter, Depends
from pydantic import BaseModel

from app.agents.registry import AgentRegistry
from app.api.dependencies import get_agent_registry, get_app_settings, get_model_registry
from app.core.config import AppSettings
from app.models.registry import ModelRegistry

router = APIRouter(tags=["health"])


class HealthResponse(BaseModel):
    """Health check response schema."""

    status: str
    service: str
    organization: str
    version: str
    phase: int
    environment: str
    timestamp_utc: str
    agents_registered: int
    providers_registered: int
    models_configured: int


@router.get("/health", response_model=HealthResponse, summary="Service health check")
def health_check(
    settings: AppSettings = Depends(get_app_settings),
    agent_registry: AgentRegistry = Depends(get_agent_registry),
    model_registry: ModelRegistry = Depends(get_model_registry),
) -> HealthResponse:
    """Return service health and registry initialization counts."""
    return HealthResponse(
        status="ok",
        service=settings.platform.name,
        organization=settings.platform.organization,
        version=settings.platform.version,
        phase=settings.platform.phase,
        environment=settings.platform.environment,
        timestamp_utc=datetime.now(timezone.utc).isoformat(),
        agents_registered=agent_registry.count,
        providers_registered=model_registry.provider_count,
        models_configured=model_registry.model_count,
    )
