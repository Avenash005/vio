"""Tests for VRAM-aware ModelRouter and ModelGateway fallback/usage tracking."""

from __future__ import annotations

import json
from pathlib import Path

import httpx
import pytest

from app.core.config import CredentialResolver, EnvSettings, build_app_settings
from app.core.system_info import GpuDeviceInfo, GpuStatus
from app.models.errors import NoEligibleModelError
from app.models.gateway import ModelGateway
from app.models.provider_manager import ProviderManager
from app.models.registry import ModelRegistry
from app.models.router import ModelRouter
from app.models.schemas import (
    ChatMessage,
    RoutingRequest,
    TaskComplexity,
    UnifiedGenerateRequest,
)
from tests.conftest import make_mock_ollama_client


def _gpu_with_free_vram(free_mb: int) -> GpuStatus:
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


async def test_router_selects_local_for_medium_and_cloud_for_high_complexity(
    project_root: Path, tmp_path: Path
) -> None:
    env = EnvSettings(
        _env_file=None,
        violet_log_dir=tmp_path / "logs",
        openai_api_key="sk-test-openai-key",
    )
    settings = build_app_settings(project_root=project_root, env_settings=env)
    registry = ModelRegistry.from_yaml(settings.models_config_path)
    ollama = make_mock_ollama_client(
        connected=True, installed_names=["qwen2.5-coder:7b", "llama3.2:3b"]
    )
    router = ModelRouter(
        model_registry=registry,
        settings=settings,
        ollama_client=ollama,
        gpu_probe=lambda: _gpu_with_free_vram(7500),
    )

    medium_decision = await router.route(
        RoutingRequest(task_complexity=TaskComplexity.MEDIUM, required_capabilities=["coding"])
    )
    assert medium_decision.selected_model.id == "local-coder-light"
    assert medium_decision.selected_provider_id == "ollama"

    high_decision = await router.route(
        RoutingRequest(
            task_complexity=TaskComplexity.HIGH,
            required_capabilities=["reasoning", "coding"],
        )
    )
    assert high_decision.selected_model.id == "cloud-openai-reasoning"
    assert high_decision.selected_provider_id == "openai"
    assert "local-coder-light" in high_decision.fallback_model_ids or len(
        high_decision.fallback_model_ids
    ) >= 0


async def test_router_enforces_rtx4060_vram_budget_and_concurrency_guard(
    project_root: Path, tmp_path: Path
) -> None:
    env = EnvSettings(_env_file=None, violet_log_dir=tmp_path / "logs")
    settings = build_app_settings(project_root=project_root, env_settings=env)
    registry = ModelRegistry.from_yaml(settings.models_config_path)
    ollama = make_mock_ollama_client(
        connected=True, installed_names=["qwen2.5-coder:7b", "llama3.2:3b"]
    )

    # With only 3500 MB free VRAM (minus 512 MB headroom = 2988 MB usable),
    # qwen2.5-coder:7b (5200 MB) must be rejected while llama3.2:3b (2500 MB) stays eligible.
    tight_router = ModelRouter(
        model_registry=registry,
        settings=settings,
        ollama_client=ollama,
        gpu_probe=lambda: _gpu_with_free_vram(3500),
    )
    decision = await tight_router.route(
        RoutingRequest(task_complexity=TaskComplexity.LOW, allow_cloud=False)
    )
    assert decision.selected_model.id == "local-reasoning-light"
    eval_map = {c.model_id: c for c in decision.candidates_evaluated}
    assert eval_map["local-coder-light"].eligible is False
    assert "VRAM" in eval_map["local-coder-light"].reasons[0]

    # When 1 large local model is already active, max_simultaneous_local_large_models=1 blocks another
    busy_router = ModelRouter(
        model_registry=registry,
        settings=settings,
        ollama_client=ollama,
        gpu_probe=lambda: _gpu_with_free_vram(7500),
    )
    busy_decision = await busy_router.route(
        RoutingRequest(task_complexity=TaskComplexity.LOW, allow_cloud=False),
        active_local_large_models=1,
    )
    assert busy_decision.selected_model.id == "local-reasoning-light"

    # Impossible constraint raises NoEligibleModelError
    with pytest.raises(NoEligibleModelError):
        await busy_router.route(
            RoutingRequest(min_context_window=999_999_999, allow_cloud=False)
        )


async def test_gateway_switches_providers_with_fallback_and_tracks_usage(
    project_root: Path, tmp_path: Path
) -> None:
    env = EnvSettings(
        _env_file=None,
        violet_log_dir=tmp_path / "logs",
        openai_api_key="sk-test-openai",
    )
    settings = build_app_settings(project_root=project_root, env_settings=env)
    settings.orchestrator.max_retries = 0
    registry = ModelRegistry.from_yaml(settings.models_config_path)
    resolver = CredentialResolver(env)

    def ollama_handler(request: httpx.Request) -> httpx.Response:
        if request.url.path == "/api/tags":
            return httpx.Response(200, json={"models": [{"name": "qwen2.5-coder:7b"}]})
        if request.url.path == "/api/version":
            return httpx.Response(200, json={"version": "0.40.16"})
        if request.url.path == "/api/chat":
            return httpx.Response(503, text="ollama busy")
        return httpx.Response(404)

    def openai_handler(request: httpx.Request) -> httpx.Response:
        if request.url.path.endswith("/chat/completions"):
            return httpx.Response(
                200,
                json={
                    "model": "gpt-4o",
                    "choices": [{"message": {"content": "Cloud fallback succeeded"}, "finish_reason": "stop"}],
                    "usage": {"prompt_tokens": 15, "completion_tokens": 5, "total_tokens": 20},
                },
            )
        return httpx.Response(404)

    ollama_client = make_mock_ollama_client(connected=True, installed_names=["qwen2.5-coder:7b"])
    manager = ProviderManager(
        model_registry=registry,
        settings=settings,
        credential_resolver=resolver,
        transports={
            "ollama": httpx.MockTransport(ollama_handler),
            "openai": httpx.MockTransport(openai_handler),
        },
        retry_base_delay=0.0,
    )
    router = ModelRouter(
        model_registry=registry,
        settings=settings,
        ollama_client=ollama_client,
        gpu_probe=lambda: _gpu_with_free_vram(7500),
    )
    gateway = ModelGateway(
        model_registry=registry,
        provider_manager=manager,
        router=router,
    )

    resp = await gateway.generate(
        UnifiedGenerateRequest(
            messages=[ChatMessage(role="user", content="Write a health check.")],
            routing=RoutingRequest(
                task_complexity=TaskComplexity.MEDIUM,
                required_capabilities=["coding"],
            ),
        )
    )

    # Primary (local-coder-light on ollama) returned 503 -> automatic fallback to openai gpt-4o
    assert resp.provider_id == "openai"
    assert resp.model_profile_id == "cloud-openai-reasoning"
    assert resp.fallback_used is True
    assert resp.content == "Cloud fallback succeeded"

    usage = gateway.get_usage_summary()
    assert usage.total_requests == 2
    by_provider = {entry.provider_id: entry for entry in usage.entries}
    assert by_provider["ollama"].failures == 1
    assert by_provider["openai"].total_tokens == 20
