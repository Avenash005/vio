"""FastAPI application factory for Violet Orchestrator."""

from __future__ import annotations

from collections.abc import AsyncIterator
from contextlib import asynccontextmanager
import hmac

from fastapi import FastAPI, Request
from fastapi.middleware.cors import CORSMiddleware
from fastapi.responses import JSONResponse

from app.agents.registry import AgentRegistry
from app.api.router import api_v1_router
from app.api.routes.health import router as health_router
from app.core.config import AppSettings, CredentialResolver, EnvSettings, get_settings
from app.core.logging import configure_logging
from app.core.sessions import OperatorSessionStore
from app.github.client import GitHubApiClient
from app.github.engine import GitHubEngineeringEngine
from app.github.git_ops import GitEngine
from app.github.tools import register_github_engine_tools
from app.models.gateway import ModelGateway
from app.models.ollama import OllamaClient
from app.models.provider_manager import ProviderManager
from app.models.registry import ModelRegistry
from app.models.router import ModelRouter
from app.orchestrator.context import SharedContextStore
from app.orchestrator.coordinator import ChiefCoordinator
from app.orchestrator.logs import ExecutionLogStore
from app.orchestrator.messaging import MessageBus
from app.orchestrator.permissions import PermissionEnforcer
from app.orchestrator.runtime import AgentRuntime
from app.orchestrator.scheduler import TaskScheduler
from app.orchestrator.worktrees import WorktreeManager
from app.storage.store import CommandSpaceStore
from app.tools.audit import ToolAuditLogStore
from app.tools.bootstrap import build_default_mcp_manager, build_default_tool_registry
from app.tools.executor import ToolExecutor
from app.tools.mcp import MCPManager
from app.tools.registry import ToolRegistry


def create_app(
    settings: AppSettings | None = None,
    agent_registry: AgentRegistry | None = None,
    model_registry: ModelRegistry | None = None,
    ollama_client: OllamaClient | None = None,
    credential_resolver: CredentialResolver | None = None,
    provider_manager: ProviderManager | None = None,
    model_router: ModelRouter | None = None,
    model_gateway: ModelGateway | None = None,
    task_scheduler: TaskScheduler | None = None,
    tool_registry: ToolRegistry | None = None,
    tool_audit_store: ToolAuditLogStore | None = None,
    tool_executor: ToolExecutor | None = None,
    mcp_manager: MCPManager | None = None,
    github_engine: GitHubEngineeringEngine | None = None,
    command_store: CommandSpaceStore | None = None,
    coordinator: ChiefCoordinator | None = None,
) -> FastAPI:
    """Create and configure the Violet Orchestrator FastAPI application."""
    resolved_settings = settings or get_settings()
    logger = configure_logging(
        log_level=resolved_settings.log_level,
        log_dir=resolved_settings.log_dir,
    )

    resolved_agents = agent_registry or AgentRegistry.from_yaml(
        resolved_settings.agents_config_path
    )
    resolved_models = model_registry or ModelRegistry.from_yaml(
        resolved_settings.models_config_path
    )
    resolved_ollama = ollama_client or OllamaClient(
        base_url=resolved_settings.ollama.base_url,
        timeout_seconds=resolved_settings.ollama.health_timeout_seconds,
    )
    resolved_credentials = credential_resolver or CredentialResolver(EnvSettings())
    resolved_provider_manager = provider_manager or ProviderManager(
        model_registry=resolved_models,
        settings=resolved_settings,
        credential_resolver=resolved_credentials,
    )
    resolved_router = model_router or ModelRouter(
        model_registry=resolved_models,
        settings=resolved_settings,
        ollama_client=resolved_ollama,
        circuit_breakers=resolved_provider_manager.circuit_breakers,
    )
    if resolved_router._circuit_breakers is None:
        resolved_router.set_circuit_breakers(resolved_provider_manager.circuit_breakers)
    resolved_command_store = command_store or CommandSpaceStore(resolved_settings.db_path)
    resolved_gateway = model_gateway or ModelGateway(
        model_registry=resolved_models,
        provider_manager=resolved_provider_manager,
        router=resolved_router,
        usage_store=resolved_command_store,
    )
    resolved_gateway.set_usage_store(resolved_command_store)

    resolved_tool_registry = tool_registry or build_default_tool_registry(
        resolved_settings, resolved_credentials
    )
    resolved_audit_store = tool_audit_store or ToolAuditLogStore(command_store=resolved_command_store)
    resolved_audit_store.set_command_store(resolved_command_store)
    resolved_tool_executor = tool_executor or ToolExecutor(
        settings=resolved_settings,
        agent_registry=resolved_agents,
        tool_registry=resolved_tool_registry,
        audit_store=resolved_audit_store,
    )
    resolved_mcp_manager = mcp_manager or build_default_mcp_manager(
        resolved_settings, resolved_tool_registry, resolved_credentials
    )

    context_store = SharedContextStore(command_store=resolved_command_store)
    message_bus = MessageBus(
        agent_registry=resolved_agents,
        command_store=resolved_command_store,
    )
    log_store = ExecutionLogStore(command_store=resolved_command_store)
    worktree_manager = WorktreeManager(
        repo_root=resolved_settings.project_root,
        workspace_dir=resolved_settings.workspace_dir,
    )
    resolved_github_engine = github_engine or GitHubEngineeringEngine(
        settings=resolved_settings,
        api_client=GitHubApiClient(credential_resolver=resolved_credentials),
        git_engine=GitEngine(),
        worktree_manager=worktree_manager,
        audit_store=resolved_audit_store,
        command_store=resolved_command_store,
    )
    resolved_github_engine.set_command_store(resolved_command_store)
    register_github_engine_tools(resolved_tool_registry, resolved_github_engine)
    permission_enforcer = PermissionEnforcer(resolved_settings.security)
    agent_runtime = AgentRuntime(
        agent_registry=resolved_agents,
        model_gateway=resolved_gateway,
        model_router=resolved_router,
        context_store=context_store,
        message_bus=message_bus,
        log_store=log_store,
        tool_registry=resolved_tool_registry,
        tool_executor=resolved_tool_executor,
        command_store=resolved_command_store,
        workspace_dir=resolved_settings.workspace_dir,
    )
    resolved_scheduler = task_scheduler or TaskScheduler(
        settings=resolved_settings,
        agent_registry=resolved_agents,
        runtime=agent_runtime,
        permission_enforcer=permission_enforcer,
        worktree_manager=worktree_manager,
        log_store=log_store,
        message_bus=message_bus,
        context_store=context_store,
        command_store=resolved_command_store,
    )
    resolved_coordinator = coordinator or ChiefCoordinator(
        agent_registry=resolved_agents,
        model_router=resolved_router,
        model_gateway=resolved_gateway,
        scheduler=resolved_scheduler,
        message_bus=message_bus,
        context_store=context_store,
        command_store=resolved_command_store,
    )

    @asynccontextmanager
    async def lifespan(app: FastAPI) -> AsyncIterator[None]:
        logger.info(
            "Starting %s v%s (phase=%s, agents=%d, providers=%d, models=%d, tools=%d)",
            resolved_settings.platform.name,
            resolved_settings.platform.version,
            resolved_settings.platform.phase,
            resolved_agents.count,
            resolved_models.provider_count,
            resolved_models.model_count,
            resolved_tool_registry.count,
        )
        await resolved_mcp_manager.discover_server("violet_builtin")
        await resolved_scheduler.start()
        resolved_provider_manager.start_health_monitor()
        try:
            yield
        finally:
            await resolved_provider_manager.stop_health_monitor()
            await resolved_scheduler.stop()
            await resolved_provider_manager.aclose()
            await resolved_command_store.aclose()
            logger.info("Shutting down %s", resolved_settings.platform.name)

    app = FastAPI(
        title=resolved_settings.platform.name,
        version=resolved_settings.platform.version,
        description="Multi-model, multi-agent AI engineering platform by Violet Star.",
        lifespan=lifespan,
        docs_url=None if resolved_settings.platform.environment.strip().lower() == "production" else "/docs",
        redoc_url=None if resolved_settings.platform.environment.strip().lower() == "production" else "/redoc",
        openapi_url=None if resolved_settings.platform.environment.strip().lower() == "production" else "/openapi.json",
    )
    _MAX_HTTP_BODY_BYTES = 4 * 1024 * 1024  # 4 MiB request payload limit
    operator_token = resolved_credentials.get_secret("VIOLET_API_TOKEN")
    auth_required = bool(
        resolved_settings.api_auth_required
        or resolved_settings.security.require_api_auth
        or resolved_settings.host.strip().lower() not in {"127.0.0.1", "localhost", "::1"}
        or resolved_settings.platform.environment.strip().lower() == "production"
        or operator_token is not None
    )
    local_origins = {
        "http://127.0.0.1:5173", "http://localhost:5173",
        "http://127.0.0.1:4173", "http://localhost:4173",
    }
    allowed_origins = {resolved_settings.public_origin} if resolved_settings.public_origin else local_origins
    app.state.operator_sessions = OperatorSessionStore()
    app.state.operator_token = operator_token
    app.state.auth_required = auth_required
    app.state.secure_cookies = resolved_settings.platform.environment.strip().lower() == "production" or bool(resolved_settings.public_origin)
    app.state.allowed_origins = allowed_origins

    @app.middleware("http")
    async def request_size_limit_middleware(request: Request, call_next):  # type: ignore[no-untyped-def]
        content_len = request.headers.get("content-length")
        if content_len:
            try:
                if int(content_len) > _MAX_HTTP_BODY_BYTES:
                    return JSONResponse(
                        status_code=413,
                        content={"detail": "Request payload exceeds maximum allowed size (4 MiB)"},
                    )
            except ValueError:
                return JSONResponse(status_code=400, content={"detail": "Invalid Content-Length header"})
        if request.method in ("POST", "PUT", "PATCH"):
            body = await request.body()
            if len(body) > _MAX_HTTP_BODY_BYTES:
                return JSONResponse(
                    status_code=413,
                    content={"detail": "Request payload exceeds maximum allowed size (4 MiB)"},
                )
        return await call_next(request)

    @app.middleware("http")
    async def api_token_auth_middleware(request: Request, call_next):  # type: ignore[no-untyped-def]
        expected_token = operator_token
        is_auth_route = request.url.path in {"/api/v1/auth/status", "/api/v1/auth/login", "/api/v1/auth/logout"}
        if (
            auth_required
            and request.method != "OPTIONS"
            and request.url.path.startswith("/api/v1")
            and request.url.path != "/api/v1/health"
            and not is_auth_route
        ):
            if not expected_token:
                return JSONResponse(
                    status_code=401,
                    content={"detail": "Authentication required"},
                )
            auth_hdr = request.headers.get("authorization", "")
            bearer = auth_hdr[7:].strip() if auth_hdr.lower().startswith("bearer ") else ""
            alt_hdr = request.headers.get("x-violet-token", "").strip()
            candidate = bearer or alt_hdr
            if candidate and expected_token and hmac.compare_digest(candidate, expected_token):
                return await call_next(request)
            session = app.state.operator_sessions.get(request.cookies.get("violet_session"))
            if session is None:
                return JSONResponse(
                    status_code=401,
                    content={"detail": "Authentication required"},
                )
            if request.method not in {"GET", "HEAD", "OPTIONS"}:
                origin = request.headers.get("origin", "").rstrip("/")
                csrf = request.headers.get("x-violet-csrf", "")
                if origin not in allowed_origins or not hmac.compare_digest(csrf, session.csrf_token):
                    return JSONResponse(status_code=403, content={"detail": "Request rejected"})
        return await call_next(request)

    # Register CORSMiddleware AFTER HTTP middlewares so it runs outermost (handling OPTIONS preflight and 401/413 headers).
    app.add_middleware(
        CORSMiddleware,
        allow_origins=sorted(allowed_origins),
        allow_credentials=True,
        allow_methods=["GET", "POST", "PUT", "PATCH", "DELETE", "OPTIONS"],
        allow_headers=["Authorization", "Content-Type", "X-Violet-Token", "X-Violet-CSRF"],
    )

    app.state.settings = resolved_settings
    app.state.agent_registry = resolved_agents
    app.state.model_registry = resolved_models
    app.state.ollama_client = resolved_ollama
    app.state.provider_manager = resolved_provider_manager
    app.state.model_router = resolved_router
    app.state.model_gateway = resolved_gateway
    app.state.tool_registry = resolved_tool_registry
    app.state.tool_audit_store = resolved_audit_store
    app.state.tool_executor = resolved_tool_executor
    app.state.mcp_manager = resolved_mcp_manager
    app.state.github_engine = resolved_github_engine
    app.state.context_store = context_store
    app.state.message_bus = message_bus
    app.state.log_store = log_store
    app.state.worktree_manager = worktree_manager
    app.state.task_scheduler = resolved_scheduler
    app.state.command_store = resolved_command_store
    app.state.coordinator = resolved_coordinator
    app.state.review_pipeline = agent_runtime.review_pipeline

    app.include_router(health_router)
    app.include_router(api_v1_router)

    return app


app = create_app()
