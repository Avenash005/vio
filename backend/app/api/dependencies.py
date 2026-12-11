"""FastAPI dependency providers backed by application state."""

from __future__ import annotations

from fastapi import Request

from app.agents.registry import AgentRegistry
from app.core.config import AppSettings
from app.github.engine import GitHubEngineeringEngine
from app.models.gateway import ModelGateway
from app.models.ollama import OllamaClient
from app.models.provider_manager import ProviderManager
from app.models.registry import ModelRegistry
from app.models.router import ModelRouter
from app.orchestrator.context import SharedContextStore
from app.orchestrator.coordinator import ChiefCoordinator
from app.orchestrator.logs import ExecutionLogStore
from app.orchestrator.messaging import MessageBus
from app.orchestrator.review_pipeline import CodeReviewPipeline
from app.orchestrator.scheduler import TaskScheduler
from app.orchestrator.worktrees import WorktreeManager
from app.storage.store import CommandSpaceStore
from app.tools.audit import ToolAuditLogStore
from app.tools.executor import ToolExecutor
from app.tools.mcp import MCPManager
from app.tools.registry import ToolRegistry


def get_app_settings(request: Request) -> AppSettings:
    return request.app.state.settings


def get_agent_registry(request: Request) -> AgentRegistry:
    return request.app.state.agent_registry


def get_model_registry(request: Request) -> ModelRegistry:
    return request.app.state.model_registry


def get_ollama_client(request: Request) -> OllamaClient:
    return request.app.state.ollama_client


def get_provider_manager(request: Request) -> ProviderManager:
    return request.app.state.provider_manager


def get_model_router(request: Request) -> ModelRouter:
    return request.app.state.model_router


def get_model_gateway(request: Request) -> ModelGateway:
    return request.app.state.model_gateway


def get_task_scheduler(request: Request) -> TaskScheduler:
    return request.app.state.task_scheduler


def get_context_store(request: Request) -> SharedContextStore:
    return request.app.state.context_store


def get_message_bus(request: Request) -> MessageBus:
    return request.app.state.message_bus


def get_log_store(request: Request) -> ExecutionLogStore:
    return request.app.state.log_store


def get_worktree_manager(request: Request) -> WorktreeManager:
    return request.app.state.worktree_manager


def get_tool_registry(request: Request) -> ToolRegistry:
    return request.app.state.tool_registry


def get_tool_executor(request: Request) -> ToolExecutor:
    return request.app.state.tool_executor


def get_tool_audit_store(request: Request) -> ToolAuditLogStore:
    return request.app.state.tool_audit_store


def get_mcp_manager(request: Request) -> MCPManager:
    return request.app.state.mcp_manager


def get_github_engine(request: Request) -> GitHubEngineeringEngine:
    return request.app.state.github_engine


def get_command_store(request: Request) -> CommandSpaceStore:
    return request.app.state.command_store


def get_coordinator(request: Request) -> ChiefCoordinator:
    return request.app.state.coordinator


def get_review_pipeline(request: Request) -> CodeReviewPipeline:
    return request.app.state.review_pipeline
