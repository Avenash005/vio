"""Agent registry backed by config/agents.yaml."""

from __future__ import annotations

from pathlib import Path

from pydantic import BaseModel, Field

from app.agents.schemas import AgentDefinition
from app.core.config import load_yaml_file


class _AgentsYamlPayload(BaseModel):
    agents: list[AgentDefinition] = Field(default_factory=list)


class AgentRegistry:
    """In-memory registry of specialized Violet Orchestrator agents."""

    def __init__(self, agents: list[AgentDefinition] | None = None) -> None:
        self._agents: dict[str, AgentDefinition] = {}
        for agent in agents or []:
            self.register(agent)

    @classmethod
    def from_yaml(cls, path: Path) -> AgentRegistry:
        """Load and validate agent definitions from a YAML file."""
        raw = load_yaml_file(path)
        payload = _AgentsYamlPayload.model_validate(raw)
        return cls(payload.agents)

    def register(self, agent: AgentDefinition) -> None:
        """Register an agent definition, rejecting duplicate identifiers."""
        if agent.id in self._agents:
            raise ValueError(f"Duplicate agent id '{agent.id}' in registry")
        self._agents[agent.id] = agent

    def list_agents(self) -> list[AgentDefinition]:
        """Return all registered agents in definition order."""
        return list(self._agents.values())

    def get_agent(self, agent_id: str) -> AgentDefinition | None:
        """Look up a registered agent by its unique id."""
        return self._agents.get(agent_id)

    def find_by_capability(self, capability: str) -> list[AgentDefinition]:
        """Return all registered agents declaring the given capability."""
        return [agent for agent in self._agents.values() if capability in agent.capabilities]

    def set_model_assignment(
        self,
        agent_id: str,
        model_profile_id: str | None,
        *,
        allow_model_fallback: bool | None = None,
    ) -> AgentDefinition:
        """Update an agent's preferred model profile at runtime without restart."""
        agent = self._agents.get(agent_id)
        if agent is None:
            raise KeyError(f"Unknown agent '{agent_id}'")
        updates: dict[str, object] = {"model_profile_id": model_profile_id}
        if allow_model_fallback is not None:
            updates["allow_model_fallback"] = allow_model_fallback
        updated = agent.model_copy(update=updates)
        self._agents[agent_id] = updated
        return updated

    @property
    def count(self) -> int:
        return len(self._agents)
