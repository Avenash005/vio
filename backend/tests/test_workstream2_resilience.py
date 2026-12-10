"""Comprehensive tests for Phase 12 Workstream 2: Model Routing, Fallback & Circuit Breakers."""

from __future__ import annotations

import asyncio
import json
import os
import socket
import subprocess
import sys
import time
from pathlib import Path

import httpx
import pytest
from fastapi.testclient import TestClient

from app.agents.registry import AgentRegistry
from app.core.config import CredentialResolver, EnvSettings, build_app_settings
from app.core.system_info import GpuDeviceInfo, GpuStatus
from app.main import create_app
from app.models.circuit_breaker import CircuitBreakerRegistry
from app.models.errors import (
    CircuitOpenError,
    NoEligibleModelError,
    ProviderRateLimitError,
    ProviderResponseError,
    ProviderTimeoutError,
    ProviderUnavailableError,
)
from app.models.gateway import ModelGateway
from app.models.provider_manager import ProviderManager
from app.models.registry import ModelRegistry
from app.models.router import ModelRouter
from app.models.schemas import (
    ChatMessage,
    RoutingRequest,
    TaskComplexity,
    ToolDefinitionSpec,
    UnifiedGenerateRequest,
)
from tests.conftest import make_mock_ollama_client


def _gpu_ok(free_mb: int = 7500) -> GpuStatus:
    return GpuStatus(
        available=True,
        probe_method="mock",
        devices=[
            GpuDeviceInfo(
                name="NVIDIA GeForce RTX 4060 Laptop GPU",
                total_vram_mb=8188,
                free_vram_mb=free_mb,
            )
        ],
    )


def _setup_gateway(
    project_root: Path,
    tmp_path: Path,
    *,
    transports: dict[str, httpx.AsyncBaseTransport],
    ollama_connected: bool = True,
    installed_ollama: list[str] | None = None,
    openai_key: str | None = "sk-test-openai",
    anthropic_key: str | None = None,
    gemini_key: str | None = None,
    openrouter_key: str | None = None,
    max_retries: int = 2,
    failure_threshold: int = 2,
    rate_limit_threshold: int = 2,
    cooldown_seconds: float = 30.0,
    health_cache_ttl: float = 15.0,
    monitor_interval: float = 0.0,
    gateway_retry_budget: int = 3,
    max_attempts_per_request: int = 4,
    clock=None,
) -> tuple[ModelGateway, ProviderManager, ModelRouter, ModelRegistry, EnvSettings, object]:
    env = EnvSettings(
        _env_file=None,
        violet_log_dir=tmp_path / "logs",
        violet_workspace_dir=tmp_path / "ws",
        openai_api_key=openai_key,
        anthropic_api_key=anthropic_key,
        gemini_api_key=gemini_key,
        openrouter_api_key=openrouter_key,
    )
    settings = build_app_settings(project_root=project_root, env_settings=env)
    settings.orchestrator.max_retries = max_retries
    settings.resilience.circuit_failure_threshold = failure_threshold
    settings.resilience.circuit_rate_limit_threshold = rate_limit_threshold
    settings.resilience.circuit_cooldown_seconds = cooldown_seconds
    settings.resilience.health_cache_ttl_seconds = health_cache_ttl
    settings.resilience.health_monitor_interval_seconds = monitor_interval
    settings.resilience.gateway_retry_budget = gateway_retry_budget
    settings.resilience.max_attempts_per_request = max_attempts_per_request

    registry = ModelRegistry.from_yaml(settings.models_config_path)
    resolver = CredentialResolver(env)
    ollama_client = make_mock_ollama_client(
        connected=ollama_connected,
        installed_names=installed_ollama if installed_ollama is not None else ["qwen2.5-coder:7b"],
    )
    breakers = CircuitBreakerRegistry(
        failure_threshold=failure_threshold,
        rate_limit_threshold=rate_limit_threshold,
        cooldown_seconds=cooldown_seconds,
        clock=clock or time.monotonic,
    )
    manager = ProviderManager(
        model_registry=registry,
        settings=settings,
        credential_resolver=resolver,
        transports=transports,
        retry_base_delay=0.0,
        circuit_breakers=breakers,
        health_cache_ttl_seconds=health_cache_ttl,
        monitor_interval_seconds=monitor_interval,
        clock=clock or time.monotonic,
    )
    router = ModelRouter(
        model_registry=registry,
        settings=settings,
        ollama_client=ollama_client,
        gpu_probe=lambda: _gpu_ok(),
        circuit_breakers=breakers,
    )
    gateway = ModelGateway(
        model_registry=registry,
        provider_manager=manager,
        router=router,
        max_retry_budget=gateway_retry_budget,
        max_attempts_per_request=max_attempts_per_request,
    )
    return gateway, manager, router, registry, env, settings


async def test_pinned_model_with_routing_none_and_allow_fallback_true_and_false(
    project_root: Path, tmp_path: Path
) -> None:
    ollama_calls = 0
    openai_calls = 0

    def ollama_handler(request: httpx.Request) -> httpx.Response:
        nonlocal ollama_calls
        if request.url.path == "/api/chat":
            ollama_calls += 1
            return httpx.Response(503, text="ollama crashed")
        return httpx.Response(200, json={"models": [{"name": "qwen2.5-coder:7b"}]})

    def openai_handler(request: httpx.Request) -> httpx.Response:
        nonlocal openai_calls
        if request.url.path.endswith("/chat/completions"):
            openai_calls += 1
            body = json.loads(request.content.decode("utf-8"))
            if body.get("stream"):
                return httpx.Response(
                    200,
                    text=(
                        f"data: {json.dumps({'choices': [{'delta': {'content': 'stream-ok'}}]})}\n\n"
                        "data: [DONE]\n\n"
                    ),
                )
            return httpx.Response(
                200,
                json={
                    "model": "gpt-4o",
                    "choices": [{"message": {"content": "cloud fallback ok"}, "finish_reason": "stop"}],
                    "usage": {"prompt_tokens": 10, "completion_tokens": 5, "total_tokens": 15},
                },
            )
        return httpx.Response(404)

    gateway, manager, _, _, _, _ = _setup_gateway(
        project_root,
        tmp_path,
        transports={
            "ollama": httpx.MockTransport(ollama_handler),
            "openai": httpx.MockTransport(openai_handler),
        },
        max_retries=2,
    )
    try:
        # 1. allow_fallback=False with routing=None -> NEVER silently falls back to cloud
        with pytest.raises(ProviderUnavailableError):
            await gateway.generate(
                UnifiedGenerateRequest(
                    model_id="local-coder-light",
                    routing=None,
                    allow_fallback=False,
                    messages=[ChatMessage(role="user", content="Write code")],
                )
            )
        assert openai_calls == 0

        # Reset circuit cleanly for the allow_fallback=True test
        await manager.circuit_breakers.reset()
        ollama_calls_before = ollama_calls

        # 2. Pinned model with routing=None and allow_fallback=True -> builds fallback chain and succeeds on OpenAI
        resp = await gateway.generate(
            UnifiedGenerateRequest(
                model_id="local-coder-light",
                routing=None,
                allow_fallback=True,
                messages=[ChatMessage(role="user", content="Write code")],
            )
        )
        assert resp.content == "cloud fallback ok"
        assert resp.requested_model_id == "local-coder-light"
        assert resp.selected_model_id == "cloud-openai-reasoning"
        assert resp.model_profile_id == "cloud-openai-reasoning"
        assert resp.fallback_used is True
        assert resp.fallback_reason is not None and "local-coder-light" in resp.fallback_reason
        # Nested retries suppressed: ollama attempted once (not 1+2=3) before failing over cleanly
        assert ollama_calls - ollama_calls_before == 1
        assert openai_calls == 1

        # 3. Streaming with pinned model + routing=None + allow_fallback=True also works
        await manager.circuit_breakers.reset()
        chunks = [
            c
            async for c in gateway.stream(
                UnifiedGenerateRequest(
                    model_id="local-coder-light",
                    routing=None,
                    allow_fallback=True,
                    messages=[ChatMessage(role="user", content="Stream code")],
                )
            )
        ]
        assert any(c.delta == "stream-ok" for c in chunks)
        assert chunks[-1].provider_id == "openai"
    finally:
        await manager.aclose()


async def test_local_ollama_outage_falls_back_to_cloud_automatically(
    project_root: Path, tmp_path: Path
) -> None:
    def dead_ollama_handler(request: httpx.Request) -> httpx.Response:
        raise httpx.ConnectError("Connection refused", request=request)

    def anthropic_handler(request: httpx.Request) -> httpx.Response:
        if request.url.path.endswith("/v1/messages"):
            return httpx.Response(
                200,
                json={
                    "id": "msg_1",
                    "model": "claude-sonnet-4-5",
                    "content": [{"type": "text", "text": "anthropic cloud backup"}],
                    "stop_reason": "end_turn",
                    "usage": {"input_tokens": 9, "output_tokens": 4},
                },
            )
        return httpx.Response(404)

    gateway, manager, _, _, _, _ = _setup_gateway(
        project_root,
        tmp_path,
        transports={
            "ollama": httpx.MockTransport(dead_ollama_handler),
            "anthropic": httpx.MockTransport(anthropic_handler),
        },
        ollama_connected=False,
        installed_ollama=[],
        openai_key=None,
        anthropic_key="sk-ant-test",
    )
    try:
        resp = await gateway.generate(
            UnifiedGenerateRequest(
                model_id="local-coder-light",
                routing=None,
                allow_fallback=True,
                messages=[ChatMessage(role="user", content="Build endpoint")],
            )
        )
        assert resp.provider_id == "anthropic"
        assert resp.requested_model_id == "local-coder-light"
        assert resp.selected_model_id == "cloud-anthropic-coding"
        assert resp.fallback_used is True
        assert resp.fallback_reason is not None
    finally:
        await manager.aclose()


async def test_rate_limit_opens_circuit_while_user_validation_errors_never_trip(
    project_root: Path, tmp_path: Path
) -> None:
    openai_calls = 0
    anthropic_calls = 0

    def openai_429_handler(request: httpx.Request) -> httpx.Response:
        nonlocal openai_calls
        openai_calls += 1
        return httpx.Response(429, text="Rate limit exceeded")

    def anthropic_handler(request: httpx.Request) -> httpx.Response:
        nonlocal anthropic_calls
        anthropic_calls += 1
        if request.url.path.endswith("/v1/messages"):
            return httpx.Response(
                200,
                json={
                    "model": "claude-sonnet-4-5",
                    "content": [{"type": "text", "text": "recovered via anthropic"}],
                    "stop_reason": "end_turn",
                    "usage": {"input_tokens": 5, "output_tokens": 3},
                },
            )
        return httpx.Response(404)

    now = [100.0]
    gateway, manager, router, _, _, _ = _setup_gateway(
        project_root,
        tmp_path,
        transports={
            "openai": httpx.MockTransport(openai_429_handler),
            "anthropic": httpx.MockTransport(anthropic_handler),
        },
        ollama_connected=False,
        installed_ollama=[],
        openai_key="sk-test-openai",
        anthropic_key="sk-test-ant",
        rate_limit_threshold=2,
        failure_threshold=3,
        cooldown_seconds=30.0,
        clock=lambda: now[0],
    )
    try:
        breakers = manager.circuit_breakers
        # User 400 validation errors must NOT count as provider failures
        for _ in range(5):
            opened = await breakers.record_failure(
                "openai",
                "cloud-openai-reasoning",
                error=ProviderResponseError("Invalid schema", provider_id="openai", status_code=400),
            )
            assert opened is False
        p_snaps, m_snaps = await breakers.snapshot_all()
        assert p_snaps == [] or p_snaps[0].failure_count == 0

        # 1st 429 fails over to anthropic cleanly
        r1 = await gateway.generate(
            UnifiedGenerateRequest(
                model_id="cloud-openai-reasoning",
                allow_fallback=True,
                messages=[ChatMessage(role="user", content="hi 1")],
            )
        )
        assert r1.provider_id == "anthropic"
        assert openai_calls == 1

        # 2nd 429 hits rate_limit_threshold=2 -> opens openai circuit and falls back again
        r2 = await gateway.generate(
            UnifiedGenerateRequest(
                model_id="cloud-openai-reasoning",
                allow_fallback=True,
                messages=[ChatMessage(role="user", content="hi 2")],
            )
        )
        assert r2.provider_id == "anthropic"
        assert openai_calls == 2

        # Verify router now excludes OpenAI while circuit is OPEN; zero further OpenAI calls
        decision = await router.route(RoutingRequest(required_capabilities=["coding"]))
        assert "cloud-openai-reasoning" in decision.circuit_blocked_models

        r3 = await gateway.generate(
            UnifiedGenerateRequest(
                model_id="cloud-openai-reasoning",
                allow_fallback=True,
                messages=[ChatMessage(role="user", content="hi 3")],
            )
        )
        assert r3.provider_id == "anthropic"
        assert openai_calls == 2  # Never touched OpenAI while OPEN!
        assert anthropic_calls == 3
    finally:
        await manager.aclose()


async def test_timeout_recovery_half_open_probes_and_concurrent_probe_guard(
    project_root: Path, tmp_path: Path
) -> None:
    mode = {"behavior": "timeout"}
    calls = 0
    probe_entered = asyncio.Event()
    release_probe = asyncio.Event()

    async def slow_handler(request: httpx.Request) -> httpx.Response:
        nonlocal calls
        calls += 1
        b = mode["behavior"]
        if b == "timeout":
            raise httpx.ReadTimeout("Simulated read timeout", request=request)
        if b == "barrier_ok":
            probe_entered.set()
            await release_probe.wait()
        return httpx.Response(
            200,
            json={
                "model": "gpt-4o",
                "choices": [{"message": {"content": "probe succeeded"}, "finish_reason": "stop"}],
                "usage": {"prompt_tokens": 5, "completion_tokens": 3, "total_tokens": 8},
            },
        )

    now = [1000.0]
    gateway, manager, _, _, _, _ = _setup_gateway(
        project_root,
        tmp_path,
        transports={"openai": httpx.MockTransport(slow_handler)},
        ollama_connected=False,
        installed_ollama=[],
        openai_key="sk-test-openai",
        failure_threshold=2,
        cooldown_seconds=20.0,
        max_retries=0,
        clock=lambda: now[0],
    )
    try:
        req = UnifiedGenerateRequest(
            model_id="cloud-openai-reasoning",
            allow_fallback=False,
            messages=[ChatMessage(role="user", content="ping")],
        )
        # 2 timeouts trip OPEN
        for _ in range(2):
            with pytest.raises(ProviderTimeoutError):
                await gateway.generate(req)

        # Still within cooldown -> rejects immediately without HTTP call
        calls_open = calls
        with pytest.raises(CircuitOpenError):
            await gateway.generate(req)
        assert calls == calls_open

        # Cooldown expires -> HALF_OPEN unsuccessful probe re-opens immediately
        now[0] += 21.0
        with pytest.raises(ProviderTimeoutError):
            await gateway.generate(req)
        calls_reopened = calls
        with pytest.raises(CircuitOpenError):
            await gateway.generate(req)
        assert calls == calls_reopened

        # Cooldown expires again -> test single-flight concurrent probe guard in HALF_OPEN
        now[0] += 21.0
        mode["behavior"] = "barrier_ok"
        probe_task = asyncio.create_task(gateway.generate(req))
        await probe_entered.wait()

        # Concurrent requests while HALF_OPEN probe is in-flight MUST be rejected without hitting provider!
        concurrent_errors: list[Exception] = []
        for _ in range(3):
            try:
                await gateway.generate(req)
            except CircuitOpenError as exc:
                concurrent_errors.append(exc)
        assert len(concurrent_errors) == 3
        assert calls == calls_reopened + 1  # Strictly 1 probe in flight!

        release_probe.set()
        probe_res = await probe_task
        assert probe_res.content == "probe succeeded"

        # Now CLOSED -> subsequent call works cleanly
        mode["behavior"] = "ok"
        after = await gateway.generate(req)
        assert after.content == "probe succeeded"
        p_snaps, _ = await manager.circuit_breakers.snapshot_all()
        assert p_snaps[0].state == "closed"
        assert p_snaps[0].consecutive_failures == 0
    finally:
        release_probe.set()
        await manager.aclose()


async def test_capability_context_cost_and_local_restrictions_during_fallback(
    project_root: Path, tmp_path: Path
) -> None:
    def failing_ollama(request: httpx.Request) -> httpx.Response:
        return httpx.Response(503, text="ollama busy")

    def openrouter_ok(request: httpx.Request) -> httpx.Response:
        if request.url.path.endswith("/chat/completions"):
            return httpx.Response(
                200,
                json={
                    "model": "openrouter/auto",
                    "choices": [{"message": {"content": "or ok"}, "finish_reason": "stop"}],
                    "usage": {"prompt_tokens": 5, "completion_tokens": 2, "total_tokens": 7},
                },
            )
        return httpx.Response(404)

    def openai_ok(request: httpx.Request) -> httpx.Response:
        if request.url.path.endswith("/chat/completions"):
            return httpx.Response(
                200,
                json={
                    "model": "gpt-4o",
                    "choices": [{"message": {"content": "openai ok"}, "finish_reason": "stop"}],
                    "usage": {"prompt_tokens": 5, "completion_tokens": 2, "total_tokens": 7},
                },
            )
        return httpx.Response(404)

    gateway, manager, _, _, _, _ = _setup_gateway(
        project_root,
        tmp_path,
        transports={
            "ollama": httpx.MockTransport(failing_ollama),
            "openrouter": httpx.MockTransport(openrouter_ok),
            "openai": httpx.MockTransport(openai_ok),
        },
        ollama_connected=True,
        installed_ollama=["qwen2.5-coder:7b"],
        openai_key="sk-openai",
        openrouter_key="sk-openrouter",
    )
    try:
        # 1. allow_cloud=False blocks paid cloud fallback even when allow_fallback=True
        with pytest.raises(ProviderUnavailableError):
            await gateway.generate(
                UnifiedGenerateRequest(
                    model_id="local-coder-light",
                    allow_fallback=True,
                    routing=RoutingRequest(allow_cloud=False),
                    messages=[ChatMessage(role="user", content="code")],
                )
            )

        # 2. max_cost_tier="free_local" blocks paid cloud fallback
        await manager.circuit_breakers.reset()
        with pytest.raises(ProviderUnavailableError):
            await gateway.generate(
                UnifiedGenerateRequest(
                    model_id="local-coder-light",
                    allow_fallback=True,
                    routing=RoutingRequest(max_cost_tier="free_local"),
                    messages=[ChatMessage(role="user", content="code")],
                )
            )

        # 3. tool_use + 100K context excludes local-coder-light (32K) and openrouter (no tool_use), routes to openai (128K + tool_use)
        await manager.circuit_breakers.reset()
        resp = await gateway.generate(
            UnifiedGenerateRequest(
                model_id="local-coder-light",
                allow_fallback=True,
                tools=[ToolDefinitionSpec(name="read", description="read file", parameters={})],
                routing=RoutingRequest(
                    required_capabilities=["coding", "tool_use"],
                    min_context_window=100_000,
                    preferred_provider_id="openrouter",
                ),
                messages=[ChatMessage(role="user", content="big ctx")],
            )
        )
        assert resp.provider_id == "openai"
        assert resp.requested_model_id == "local-coder-light"
        assert resp.selected_model_id == "cloud-openai-reasoning"
        assert resp.fallback_used is True
    finally:
        await manager.aclose()


async def test_retry_budget_exhaustion_prevents_nested_retry_amplification(
    project_root: Path, tmp_path: Path
) -> None:
    counts = {"ollama": 0, "openai": 0, "anthropic": 0, "openrouter": 0}

    def _err_503(key: str):
        def _h(req: httpx.Request) -> httpx.Response:
            counts[key] += 1
            return httpx.Response(503, text=f"{key} down")

        return _h

    gateway, manager, _, _, _, _ = _setup_gateway(
        project_root,
        tmp_path,
        transports={
            "ollama": httpx.MockTransport(_err_503("ollama")),
            "openai": httpx.MockTransport(_err_503("openai")),
            "anthropic": httpx.MockTransport(_err_503("anthropic")),
            "openrouter": httpx.MockTransport(_err_503("openrouter")),
        },
        ollama_connected=True,
        installed_ollama=["qwen2.5-coder:7b"],
        openai_key="sk-oa",
        anthropic_key="sk-ant",
        openrouter_key="sk-or",
        # Adapter-level max_retries=3 would previously trigger 4 * 4 = 16 calls!
        # Gateway budget caps total attempts strictly at 3.
        max_retries=3,
        gateway_retry_budget=2,
        max_attempts_per_request=3,
    )
    try:
        with pytest.raises(ProviderUnavailableError):
            await gateway.generate(
                UnifiedGenerateRequest(
                    model_id="local-coder-light",
                    allow_fallback=True,
                    messages=[ChatMessage(role="user", content="help")],
                )
            )
        total_attempts = sum(counts.values())
        assert total_attempts == 3
        assert all(c <= 1 for c in counts.values())

        # Single-candidate call also honors bounded budget cleanly (3 attempts, not 4!)
        await manager.circuit_breakers.reset()
        counts["openai"] = 0
        with pytest.raises(ProviderUnavailableError):
            await gateway.generate(
                UnifiedGenerateRequest(
                    model_id="cloud-openai-reasoning",
                    allow_fallback=False,
                    messages=[ChatMessage(role="user", content="help")],
                )
            )
        assert counts["openai"] == 3
    finally:
        await manager.aclose()


async def test_health_cache_circuit_api_and_background_monitor_lifecycle(
    project_root: Path, tmp_path: Path
) -> None:
    probe_count = 0

    def ollama_health(request: httpx.Request) -> httpx.Response:
        nonlocal probe_count
        if request.url.path == "/api/tags":
            probe_count += 1
            return httpx.Response(200, json={"models": [{"name": "qwen2.5-coder:7b"}]})
        if request.url.path == "/api/chat":
            return httpx.Response(503, text="overloaded")
        return httpx.Response(404)

    now = [500.0]
    gateway, manager, router, registry, env, settings = _setup_gateway(
        project_root,
        tmp_path,
        transports={"ollama": httpx.MockTransport(ollama_health)},
        ollama_connected=True,
        installed_ollama=["qwen2.5-coder:7b"],
        failure_threshold=2,
        health_cache_ttl=15.0,
        monitor_interval=0.05,
        clock=lambda: now[0],
    )
    resolver = CredentialResolver(env)
    app = create_app(
        settings=settings,
        model_registry=registry,
        ollama_client=router._ollama_client,
        credential_resolver=resolver,
        provider_manager=manager,
        model_router=router,
        model_gateway=gateway,
    )

    with TestClient(app) as client:
        assert manager.monitor_running is True

        # First API call populates cache (1 probe)
        r1 = client.get("/api/v1/models/health/circuits")
        assert r1.status_code == 200
        d1 = r1.json()
        assert d1["monitor_running"] is True
        assert probe_count >= 1
        count_after_first = probe_count

        # Second call within TTL uses cache -> zero unnecessary HTTP probes!
        r2 = client.get("/api/v1/models/health/circuits")
        assert r2.status_code == 200
        d2 = r2.json()
        assert probe_count == count_after_first
        by_id = {p["provider_id"]: p for p in d2["providers"]}
        assert by_id["ollama"]["cached"] is True

        # Trip Ollama circuit via failures and inspect health/circuits endpoint
        await manager.circuit_breakers.record_failure(
            "ollama", "local-coder-light", error=ProviderUnavailableError("down", provider_id="ollama")
        )
        await manager.circuit_breakers.record_failure(
            "ollama", "local-coder-light", error=ProviderUnavailableError("down", provider_id="ollama")
        )
        r3 = client.get("/api/v1/models/health/circuits")
        d3 = r3.json()
        by_id_3 = {p["provider_id"]: p for p in d3["providers"]}
        assert by_id_3["ollama"]["circuit_state"] == "open"
        assert any(
            c["provider_id"] == "ollama" and c["state"] == "open"
            for c in d3["provider_circuits"]
        )
        assert any(
            c["model_id"] == "local-coder-light" and c["state"] == "open"
            for c in d3["model_circuits"]
        )

    # After FastAPI lifespan exit, background monitor must be stopped cleanly
    assert manager.monitor_running is False


def _free_port() -> int:
    with socket.socket(socket.AF_INET, socket.SOCK_STREAM) as s:
        s.bind(("127.0.0.1", 0))
        return int(s.getsockname()[1])


def test_live_uvicorn_restart_health_circuits_and_clean_shutdown(
    project_root: Path, tmp_path: Path
) -> None:
    ws_dir = tmp_path / "ws"
    log_dir = tmp_path / "logs"
    ws_dir.mkdir(parents=True, exist_ok=True)
    log_dir.mkdir(parents=True, exist_ok=True)
    port = str(_free_port())
    base = f"http://127.0.0.1:{port}"

    env = os.environ.copy()
    env["VIOLET_PORT"] = port
    env["VIOLET_DB_PATH"] = str(ws_dir / "ws2_live.db")
    env["VIOLET_WORKSPACE_DIR"] = str(ws_dir)
    env["VIOLET_LOG_DIR"] = str(log_dir)
    env["VIOLET_OLLAMA_BASE_URL"] = "http://127.0.0.1:19999"
    env["PYTHONPATH"] = os.pathsep.join(
        [str(project_root / "backend"), str(project_root / "backend" / "tests"), env.get("PYTHONPATH", "")]
    ).rstrip(os.pathsep)

    cmd = [
        sys.executable,
        "-m",
        "uvicorn",
        "isolated_server:app",
        "--app-dir",
        str(project_root / "backend" / "tests"),
        "--host",
        "127.0.0.1",
        "--port",
        port,
    ]
    def _run_instance_and_check() -> None:
        proc = subprocess.Popen(
            cmd,
            cwd=str(project_root),
            env=env,
            stdout=subprocess.PIPE,
            stderr=subprocess.STDOUT,
            text=True,
        )
        try:
            deadline = time.monotonic() + 20.0
            while time.monotonic() < deadline:
                if proc.poll() is not None:
                    out, _ = proc.communicate()
                    raise RuntimeError(f"uvicorn exited prematurely: {out}")
                try:
                    if httpx.get(f"{base}/health", trust_env=False, timeout=1.5).status_code == 200:
                        break
                except Exception:
                    pass
                time.sleep(0.25)

            with httpx.Client(base_url=base, trust_env=False, timeout=10.0) as c:
                r_hc = c.get("/api/v1/models/health/circuits")
                assert r_hc.status_code == 200
                body = r_hc.json()
                assert body["count"] >= 5
                assert body["monitor_running"] is True
                assert body["cache_ttl_seconds"] > 0
        finally:
            if proc.poll() is None:
                proc.terminate()
                proc.wait(timeout=10)

    # Boot, verify monitor & circuit health API, terminate, then restart cleanly on same state/port
    _run_instance_and_check()
    _run_instance_and_check()
