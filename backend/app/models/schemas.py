"""Pydantic schemas for model providers, configured model profiles, inference, and routing."""

from __future__ import annotations

from enum import StrEnum
from typing import Literal

from pydantic import BaseModel, Field


class ProviderConfig(BaseModel):
    """Configured AI model provider entry from config/models.yaml."""

    id: str = Field(min_length=1)
    name: str = Field(min_length=1)
    kind: Literal["local", "cloud"]
    base_url: str = Field(min_length=1)
    requires_api_key: bool = False
    api_key_env: str | None = None
    enabled: bool = True
    supports_discovery: bool = False
    supports_streaming: bool = True
    api_format: Literal["auto", "openai", "ollama", "anthropic", "gemini"] = "auto"


class ProviderStatus(BaseModel):
    """Safe provider status view that never exposes credential values."""

    id: str
    name: str
    kind: Literal["local", "cloud"]
    base_url: str
    enabled: bool
    requires_api_key: bool
    api_key_env: str | None = None
    api_key_configured: bool
    supports_discovery: bool
    supports_streaming: bool


class ModelProfile(BaseModel):
    """Configurable model profile entry from config/models.yaml."""

    id: str = Field(min_length=1)
    provider_id: str = Field(min_length=1)
    model_name: str = Field(min_length=1)
    display_name: str = Field(min_length=1)
    tier: str = "coding"
    capabilities: list[str] = Field(default_factory=list)
    context_window: int = Field(default=8192, ge=1)
    estimated_vram_mb: int | None = Field(default=None, ge=0)
    cost_tier: str = "free_local"
    latency_tier: Literal["fast", "balanced", "slow"] = "balanced"
    timeout_seconds: float | None = Field(default=None, gt=0.1, le=600.0)
    keep_alive: str | None = None
    recommended_num_ctx: int | None = Field(default=None, ge=512, le=131072)
    enabled: bool = True


class ModelStatus(BaseModel):
    """Runtime-enriched view of a configured model profile."""

    id: str
    provider_id: str
    model_name: str
    display_name: str
    tier: str
    capabilities: list[str]
    context_window: int
    estimated_vram_mb: int | None = None
    cost_tier: str
    latency_tier: Literal["fast", "balanced", "slow"] = "balanced"
    timeout_seconds: float | None = None
    keep_alive: str | None = None
    recommended_num_ctx: int | None = None
    enabled: bool
    available: bool
    availability_reason: str


class OllamaInstalledModel(BaseModel):
    """Model metadata reported by local Ollama /api/tags."""

    name: str
    model: str | None = None
    size_bytes: int | None = Field(default=None, ge=0)
    digest: str | None = None
    modified_at: str | None = None
    parameter_size: str | None = None
    quantization_level: str | None = None


class OllamaConnectivityStatus(BaseModel):
    """Result of probing the local Ollama daemon."""

    connected: bool
    base_url: str
    version: str | None = None
    installed_models: list[OllamaInstalledModel] = Field(default_factory=list)
    installed_count: int = Field(default=0, ge=0)
    error: str | None = None


class OllamaRunningModel(BaseModel):
    """Currently loaded Ollama model reported by /api/ps."""

    name: str
    model: str | None = None
    size_bytes: int | None = Field(default=None, ge=0)
    size_vram_bytes: int | None = Field(default=None, ge=0)
    expires_at: str | None = None


class OllamaRunningStatus(BaseModel):
    """Result of inspecting loaded models in Ollama (/api/ps)."""

    connected: bool
    models: list[OllamaRunningModel] = Field(default_factory=list)
    total_vram_mb: int = Field(default=0, ge=0)
    error: str | None = None


class OllamaLoadRequest(BaseModel):
    """Request to preload or unload a local Ollama model."""

    model: str = Field(min_length=1)
    keep_alive: str | int = "5m"


class ProviderListResponse(BaseModel):
    """API response schema for model providers."""

    count: int = Field(ge=0)
    providers: list[ProviderStatus]


class ModelListResponse(BaseModel):
    """API response schema for configured models and Ollama discovery."""

    count: int = Field(ge=0)
    models: list[ModelStatus]
    ollama_connected: bool
    discovered_ollama_models: list[OllamaInstalledModel] = Field(default_factory=list)


# --- Phase 2: Unified Provider, Inference, Discovery, and Routing Schemas ---


class ToolDefinitionSpec(BaseModel):
    """JSON-schema tool specification forwarded to tool-capable providers."""

    name: str = Field(min_length=1)
    description: str = ""
    parameters: dict[str, object] = Field(default_factory=dict)


class ToolCallRequest(BaseModel):
    """Structured tool invocation requested by an AI model."""

    id: str = Field(min_length=1)
    name: str = Field(min_length=1)
    arguments: dict[str, object] = Field(default_factory=dict)
    thought_signature: str | None = None
    source_provider: str | None = None


class ChatMessage(BaseModel):
    """Unified chat message passed to any provider adapter."""

    role: Literal["system", "user", "assistant", "tool"]
    content: str = ""
    tool_call_id: str | None = None
    tool_name: str | None = None
    tool_calls: list[ToolCallRequest] = Field(default_factory=list)


class TokenUsage(BaseModel):
    """Normalized token usage metrics across providers."""

    prompt_tokens: int | None = Field(default=None, ge=0)
    completion_tokens: int | None = Field(default=None, ge=0)
    total_tokens: int | None = Field(default=None, ge=0)


class InferenceRequest(BaseModel):
    """Unified non-streaming or streaming inference request."""

    model: str = Field(min_length=1)
    messages: list[ChatMessage] = Field(min_length=1)
    tools: list[ToolDefinitionSpec] = Field(default_factory=list)
    temperature: float = Field(default=0.2, ge=0.0, le=2.0)
    max_tokens: int | None = Field(default=None, ge=1, le=131072)
    timeout_seconds: float | None = Field(default=None, gt=0.1, le=600.0)
    keep_alive: str | int | None = None
    num_ctx: int | None = Field(default=None, ge=512, le=131072)


class InferenceResponse(BaseModel):
    """Unified response returned by any model provider."""

    provider_id: str
    model: str
    model_profile_id: str | None = None
    requested_model_id: str | None = None
    selected_model_id: str | None = None
    content: str
    tool_calls: list[ToolCallRequest] = Field(default_factory=list)
    finish_reason: str | None = None
    usage: TokenUsage = Field(default_factory=TokenUsage)
    latency_ms: float = Field(ge=0.0)
    ttft_ms: float | None = Field(default=None, ge=0.0)
    tokens_per_second: float | None = Field(default=None, ge=0.0)
    load_duration_ms: float | None = Field(default=None, ge=0.0)
    fallback_used: bool = False
    fallback_reason: str | None = None
    attempts: int = 1


class StreamChunk(BaseModel):
    """Unified streaming text delta chunk."""

    provider_id: str
    model: str
    delta: str = ""
    done: bool = False
    finish_reason: str | None = None
    usage: TokenUsage | None = None
    tool_calls: list[ToolCallRequest] = Field(default_factory=list)
    ttft_ms: float | None = Field(default=None, ge=0.0)
    tokens_per_second: float | None = Field(default=None, ge=0.0)
    load_duration_ms: float | None = Field(default=None, ge=0.0)


class ProviderHealthStatus(BaseModel):
    """Health check result for a single AI provider."""

    provider_id: str
    name: str
    kind: Literal["local", "cloud"]
    healthy: bool
    status: Literal["healthy", "degraded", "unconfigured", "disabled", "unreachable"]
    latency_ms: float | None = Field(default=None, ge=0.0)
    error: str | None = None
    checked_at_utc: str
    circuit_state: Literal["closed", "open", "half_open"] = "closed"
    last_success_at_utc: str | None = None
    last_error_at_utc: str | None = None
    error_count: int = Field(default=0, ge=0)
    consecutive_failures: int = Field(default=0, ge=0)
    cached: bool = False


class CircuitBreakerStatusSnapshot(BaseModel):
    """Point-in-time circuit breaker state for a provider or model."""

    scope: Literal["provider", "model"]
    target_id: str
    provider_id: str
    model_id: str | None = None
    state: Literal["closed", "open", "half_open"]
    consecutive_failures: int = Field(default=0, ge=0)
    failure_count: int = Field(default=0, ge=0)
    rate_limit_count: int = Field(default=0, ge=0)
    cooldown_seconds: float = Field(default=30.0, ge=0.0)
    cooldown_remaining_seconds: float = Field(default=0.0, ge=0.0)
    probe_in_flight: bool = False
    last_failure_reason: str | None = None
    opened_at_utc: str | None = None
    last_failure_at_utc: str | None = None
    last_success_at_utc: str | None = None


class ProviderAndModelCircuitHealthResponse(BaseModel):
    """Combined cached provider health and circuit-breaker telemetry snapshot."""

    count: int = Field(ge=0)
    healthy_count: int = Field(ge=0)
    monitor_running: bool = False
    cache_ttl_seconds: float = Field(default=15.0, ge=0.0)
    providers: list[ProviderHealthStatus]
    provider_circuits: list[CircuitBreakerStatusSnapshot] = Field(default_factory=list)
    model_circuits: list[CircuitBreakerStatusSnapshot] = Field(default_factory=list)


class ProviderHealthListResponse(BaseModel):
    """Health check summary across all registered providers."""

    count: int = Field(ge=0)
    healthy_count: int = Field(ge=0)
    providers: list[ProviderHealthStatus]


class DiscoveredModel(BaseModel):
    """Live model discovered from a provider API."""

    provider_id: str
    model_name: str
    display_name: str | None = None
    context_window: int | None = Field(default=None, ge=1)
    size_bytes: int | None = Field(default=None, ge=0)
    parameter_size: str | None = None
    quantization_level: str | None = None


class ProviderDiscoveryResult(BaseModel):
    """Discovery result for a single provider."""

    provider_id: str
    status: Literal["ok", "skipped", "error"]
    models: list[DiscoveredModel] = Field(default_factory=list)
    error: str | None = None


class ModelDiscoveryResponse(BaseModel):
    """Aggregated live model discovery response."""

    total_discovered: int = Field(ge=0)
    providers: list[ProviderDiscoveryResult]


class TaskComplexity(StrEnum):
    """Task complexity tiers used by the model router."""

    LOW = "low"
    MEDIUM = "medium"
    HIGH = "high"
    CRITICAL = "critical"


class RoutingRequest(BaseModel):
    """Criteria supplied to the intelligent model router."""

    task_complexity: TaskComplexity = TaskComplexity.MEDIUM
    required_capabilities: list[str] = Field(default_factory=list)
    min_context_window: int = Field(default=4096, ge=1)
    preferred_provider_id: str | None = None
    preferred_model_id: str | None = None
    allow_fallback: bool = True
    prefer_local: bool | None = None
    allow_cloud: bool = True
    max_cost_tier: Literal["free_local", "paid_cloud"] = "paid_cloud"
    prefer_low_latency: bool = False
    probe_ollama: bool = True


class RoutingCandidateScore(BaseModel):
    """Diagnostic score breakdown for a candidate model during routing."""

    model_id: str
    provider_id: str
    eligible: bool
    score: float
    reasons: list[str] = Field(default_factory=list)


class RoutingDecision(BaseModel):
    """Result of selecting the optimal model and fallback chain."""

    selected_model: ModelStatus
    selected_provider_id: str
    score: float
    reasons: list[str]
    fallback_model_ids: list[str] = Field(default_factory=list)
    preferred_model_id: str | None = None
    preferred_model_available: bool = True
    preferred_model_reason: str | None = None
    fallback_used: bool = False
    vram_budget_mb: int = Field(ge=0)
    available_vram_mb: int | None = Field(default=None, ge=0)
    candidates_evaluated: list[RoutingCandidateScore] = Field(default_factory=list)
    circuit_blocked_models: list[str] = Field(default_factory=list)


class UnifiedGenerateRequest(BaseModel):
    """API request for unified generation using explicit model_id or intelligent routing."""

    messages: list[ChatMessage] = Field(min_length=1)
    tools: list[ToolDefinitionSpec] = Field(default_factory=list)
    model_id: str | None = None
    routing: RoutingRequest | None = None
    allow_fallback: bool = True
    temperature: float = Field(default=0.2, ge=0.0, le=2.0)
    max_tokens: int | None = Field(default=None, ge=1, le=131072)
    timeout_seconds: float | None = Field(default=None, gt=0.1, le=600.0)


class ModelUsageEntry(BaseModel):
    """Real observed request and token usage counters for a provider/model pair."""

    provider_id: str
    model: str
    requests: int = Field(ge=0)
    failures: int = Field(ge=0)
    failure_rate: float = Field(default=0.0, ge=0.0, le=1.0)
    prompt_tokens: int = Field(ge=0)
    completion_tokens: int = Field(ge=0)
    total_tokens: int = Field(ge=0)
    avg_latency_ms: float = Field(ge=0.0)
    avg_ttft_ms: float | None = Field(default=None, ge=0.0)
    avg_tokens_per_second: float | None = Field(default=None, ge=0.0)
    avg_load_duration_ms: float | None = Field(default=None, ge=0.0)


class ModelUsageResponse(BaseModel):
    """Aggregated in-memory usage statistics."""

    total_requests: int = Field(ge=0)
    entries: list[ModelUsageEntry]
