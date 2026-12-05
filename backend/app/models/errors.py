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
        super().__init__(message)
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


class NoEligibleModelError(Exception):
    """Raised by ModelRouter when no configured model satisfies routing constraints."""
