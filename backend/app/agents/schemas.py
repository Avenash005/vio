"""Pydantic schemas for specialized agents."""

from __future__ import annotations

from pydantic import BaseModel, Field


class AgentDefinition(BaseModel):
    """Full configuration and instruction definition for a specialized agent."""

    id: str = Field(min_length=1)
    name: str = Field(min_length=1)
    role: str = Field(min_length=1)
    description: str = Field(min_length=1)
    responsibilities: list[str] = Field(default_factory=list)
    capabilities: list[str] = Field(default_factory=list)
    preferred_tier: str = "coding"
    model_profile_id: str | None = None
    allow_model_fallback: bool = True
    permissions: list[str] = Field(default_factory=list)
    approval_required_for: list[str] = Field(default_factory=list)
    input_contract: str = ""
    output_contract: str = ""
    system_prompt: str = Field(min_length=1)


class AgentListResponse(BaseModel):
    """API response schema for listing registered agents."""

    count: int = Field(ge=0)
    agents: list[AgentDefinition]
