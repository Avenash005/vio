"""Agent registry and real-time agent status endpoints."""

from __future__ import annotations

from fastapi import APIRouter, Depends, HTTPException, Query, status

from app.agents.registry import AgentRegistry
from app.agents.schemas import AgentDefinition, AgentListResponse
from app.api.dependencies import get_agent_registry, get_model_registry, get_task_scheduler
from app.models.registry import ModelRegistry
from app.orchestrator.scheduler import TaskScheduler
from app.orchestrator.schemas import (
    AgentModelAssignmentRequest,
    AgentRuntimeStatus,
    AgentStatusListResponse,
)

router = APIRouter(prefix="/agents", tags=["agents"])


@router.get("", response_model=AgentListResponse, summary="List registered specialized agents")
def list_agents(
    capability: str | None = Query(default=None, description="Optional capability filter"),
    registry: AgentRegistry = Depends(get_agent_registry),
) -> AgentListResponse:
    """List all registered specialized agents, optionally filtered by capability."""
    agents = (
        registry.find_by_capability(capability)
        if capability is not None
        else registry.list_agents()
    )
    return AgentListResponse(count=len(agents), agents=agents)


@router.get(
    "/status",
    response_model=AgentStatusListResponse,
    summary="Get real-time execution status of all 9 registered agents",
)
async def get_agents_status(
    scheduler: TaskScheduler = Depends(get_task_scheduler),
) -> AgentStatusListResponse:
    """Return live state, active task, assigned model, and counters for every agent."""
    return await scheduler.get_agent_statuses()


@router.get("/{agent_id}", response_model=AgentDefinition, summary="Get agent details by id")
def get_agent(
    agent_id: str,
    registry: AgentRegistry = Depends(get_agent_registry),
) -> AgentDefinition:
    """Retrieve a single agent definition by its unique identifier."""
    agent = registry.get_agent(agent_id)
    if agent is None:
        raise HTTPException(
            status_code=status.HTTP_404_NOT_FOUND,
            detail=f"Agent '{agent_id}' not found",
        )
    return agent


@router.put(
    "/{agent_id}/model",
    response_model=AgentRuntimeStatus,
    summary="Assign a model profile to an agent at runtime without restart",
)
async def assign_agent_model(
    agent_id: str,
    request: AgentModelAssignmentRequest,
    agent_registry: AgentRegistry = Depends(get_agent_registry),
    model_registry: ModelRegistry = Depends(get_model_registry),
    scheduler: TaskScheduler = Depends(get_task_scheduler),
) -> AgentRuntimeStatus:
    """Persist and apply a live model profile assignment for a specialized agent."""
    if agent_registry.get_agent(agent_id) is None:
        raise HTTPException(
            status_code=status.HTTP_404_NOT_FOUND,
            detail=f"Agent '{agent_id}' not found",
        )
    provider_id: str | None = None
    if request.model_profile_id is not None:
        profile = model_registry.get_model(request.model_profile_id)
        if profile is None:
            raise HTTPException(
                status_code=status.HTTP_422_UNPROCESSABLE_CONTENT,
                detail=f"Unknown model_profile_id '{request.model_profile_id}'",
            )
        provider_id = profile.provider_id

    return await scheduler.update_agent_model_assignment(
        agent_id,
        request.model_profile_id,
        provider_id,
        allow_model_fallback=request.allow_model_fallback,
    )
