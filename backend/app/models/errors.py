"""Normalized exception hierarchy for model providers and routing."""

from __future__ import annotations


class ProviderError(Exception):
    """Base error raised by model provider adapters."""

    def __init__(
        self,
        message: str,
        *,
        provider_id: str,
        status_code: int | None = None,
        retryable: bool = False,
    ) -> None:
        from app.tools.audit import _redact_string

        super().__init__(_redact_string(message))
        self.provider_id = provider_id
        self.status_code = status_code
        self.retryable = retryable


class ProviderAuthError(ProviderError):
    """Raised when provider credentials are missing or rejected (401/403)."""

    def __init__(self, message: str, *, provider_id: str, status_code: int | None = None) -> None:
        super().__init__(message, provider_id=provider_id, status_code=status_code, retryable=False)


class ProviderTimeoutError(ProviderError):
    """Raised when a provider request exceeds its timeout budget."""

    def __init__(self, message: str, *, provider_id: str) -> None:
        super().__init__(message, provider_id=provider_id, status_code=None, retryable=True)


class ProviderRateLimitError(ProviderError):
    """Raised when a provider returns HTTP 429 rate-limiting."""

    def __init__(self, message: str, *, provider_id: str) -> None:
        super().__init__(message, provider_id=provider_id, status_code=429, retryable=True)


class ProviderUnavailableError(ProviderError):
    """Raised when a provider is disabled, unreachable, or returns 5xx."""

    def __init__(self, message: str, *, provider_id: str, status_code: int | None = None) -> None:
        super().__init__(message, provider_id=provider_id, status_code=status_code, retryable=True)


class ProviderResponseError(ProviderError):
    """Raised when a provider returns a malformed or 4xx client error payload."""

    def __init__(self, message: str, *, provider_id: str, status_code: int | None = None) -> None:
        super().__init__(message, provider_id=provider_id, status_code=status_code, retryable=False)


class CircuitOpenError(ProviderUnavailableError):
    """Raised when a provider or model circuit breaker rejects a call while OPEN or probing."""

    def __init__(
        self,
        message: str,
        *,
        provider_id: str,
        model_id: str | None = None,
        circuit_state: str = "open",
        cooldown_remaining_seconds: float = 0.0,
    ) -> None:
        super().__init__(message, provider_id=provider_id, status_code=503)
        self.model_id = model_id
        self.circuit_state = circuit_state
        self.cooldown_remaining_seconds = cooldown_remaining_seconds


class NoEligibleModelError(Exception):
    """Raised by ModelRouter when no configured model satisfies routing constraints."""
