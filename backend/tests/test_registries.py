"""Tests for AgentRegistry and ModelRegistry."""

from __future__ import annotations

import pytest

from app.agents.registry import AgentRegistry
from app.agents.schemas import AgentDefinition
from app.models.registry import ModelRegistry
from app.models.schemas import (
    ModelProfile,
    OllamaConnectivityStatus,
    OllamaInstalledModel,
    ProviderConfig,
)


EXPECTED_AGENT_IDS = {
    "chief_coordinator",
    "chief_architect",
    "planner",
    "frontend_engineer",
    "backend_engineer",
    "database_engineer",
    "ui_ux_designer",
    "qa_engineer",
    "security_reviewer",
    "code_reviewer",
    "devops_engineer",
    "git_manager",
    "research_agent",
}

EXPECTED_PROVIDER_IDS = {"ollama", "openai", "anthropic", "gemini", "openrouter"}


def test_agent_registry_loads_all_nine_agents(agent_registry: AgentRegistry) -> None:
    assert agent_registry.count == 13
    agents = agent_registry.list_agents()
    assert {agent.id for agent in agents} == EXPECTED_AGENT_IDS

    git_manager = agent_registry.get_agent("git_manager")
    assert git_manager is not None
    assert "push_protected_branch" in git_manager.approval_required_for
    assert "merge_pull_request" in git_manager.approval_required_for

    fastapi_agents = agent_registry.find_by_capability("fastapi")
    assert [agent.id for agent in fastapi_agents] == ["backend_engineer"]


def test_agent_registry_rejects_duplicate_ids() -> None:
    agent = AgentDefinition(
        id="dup",
        name="Dup",
        role="test",
        description="desc",
        system_prompt="prompt",
    )
    registry = AgentRegistry([agent])
    with pytest.raises(ValueError, match="Duplicate agent id"):
        registry.register(agent)


def test_model_registry_loads_providers_and_evaluates_availability(
    model_registry: ModelRegistry,
) -> None:
    providers = model_registry.list_providers({"OPENAI_API_KEY": True})
    assert {provider.id for provider in providers} == EXPECTED_PROVIDER_IDS

    provider_map = {provider.id: provider for provider in providers}
    assert provider_map["ollama"].api_key_configured is True
    assert provider_map["openai"].api_key_configured is True
    assert provider_map["anthropic"].api_key_configured is False

    ollama_online = OllamaConnectivityStatus(
        connected=True,
        base_url="http://127.0.0.1:11434",
        installed_models=[OllamaInstalledModel(name="qwen2.5-coder:7b")],
        installed_count=1,
    )
    models = model_registry.list_models(
        configured_secrets={"OPENAI_API_KEY": True},
        ollama_status=ollama_online,
    )
    model_map = {model.id: model for model in models}

    assert model_map["local-coder-light"].available is True
    assert model_map["local-reasoning-light"].available is False
    assert model_map["cloud-openai-reasoning"].available is True
    assert model_map["cloud-anthropic-coding"].available is False


def test_model_registry_validates_provider_reference() -> None:
    provider = ProviderConfig(
        id="ollama",
        name="Ollama",
        kind="local",
        base_url="http://127.0.0.1:11434",
    )
    bad_model = ModelProfile(
        id="bad-model",
        provider_id="unknown_provider",
        model_name="foo",
        display_name="Foo",
    )
    registry = ModelRegistry(providers=[provider])
    with pytest.raises(ValueError, match="unknown provider"):
        registry.register_model(bad_model)
