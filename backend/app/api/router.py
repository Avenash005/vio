"""Versioned API router aggregation."""

from __future__ import annotations

from fastapi import APIRouter

from app.api.routes import agents, auth, command, github, health, models, orchestrator, system, tools

api_v1_router = APIRouter(prefix="/api/v1")
api_v1_router.include_router(health.router)
api_v1_router.include_router(auth.router)
api_v1_router.include_router(system.router)
api_v1_router.include_router(agents.router)
api_v1_router.include_router(models.router)
api_v1_router.include_router(orchestrator.router)
api_v1_router.include_router(command.router)
api_v1_router.include_router(tools.router)
api_v1_router.include_router(tools.mcp_router)
api_v1_router.include_router(github.router)
