"""System information and hardware capability endpoints."""

from __future__ import annotations

from fastapi import APIRouter, Depends
from pydantic import BaseModel

from app.api.dependencies import get_app_settings, get_task_scheduler
from app.core.config import AppSettings, HardwareProfileConfig, SecurityPolicyConfig
from app.core.system_info import SystemInfo, collect_system_info
from app.orchestrator.scheduler import TaskScheduler
from app.orchestrator.state import OrchestratorSlotStatus

router = APIRouter(prefix="/system", tags=["system"])


class SystemSummaryResponse(BaseModel):
    """Combined host telemetry, orchestrator limits, and security policy snapshot."""

    host: SystemInfo
    orchestrator: OrchestratorSlotStatus
    hardware_budget: HardwareProfileConfig
    security_policy: SecurityPolicyConfig


@router.get("", response_model=SystemSummaryResponse, summary="Get host and platform system info")
async def get_system_information(
    settings: AppSettings = Depends(get_app_settings),
    scheduler: TaskScheduler = Depends(get_task_scheduler),
) -> SystemSummaryResponse:
    """Return live host OS/CPU/RAM/GPU telemetry alongside live orchestrator slot status."""
    orch_status = await scheduler.get_status()
    return SystemSummaryResponse(
        host=collect_system_info(),
        orchestrator=orch_status.slots,
        hardware_budget=settings.hardware,
        security_policy=settings.security,
    )
