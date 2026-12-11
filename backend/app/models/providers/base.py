"""Unified AI provider interface with timeout, retry, and credential safety."""

from __future__ import annotations

import asyncio
import contextvars
import random
import time
from abc import ABC, abstractmethod
from collections.abc import AsyncIterator, Awaitable, Callable
from contextlib import asynccontextmanager
from datetime import datetime, timezone
from typing import Any, TypeVar
from urllib.parse import urlparse

import httpx

from app.core.config import CredentialResolver
from app.models.errors import (
    ProviderAuthError,
    ProviderError,
    ProviderRateLimitError,
    ProviderResponseError,
    ProviderTimeoutError,
    ProviderUnavailableError,
)
from app.models.schemas import (
    DiscoveredModel,
    InferenceRequest,
    InferenceResponse,
    ProviderConfig,
    ProviderHealthStatus,
    StreamChunk,
)

T = TypeVar("T")

GATEWAY_RETRY_BUDGET: contextvars.ContextVar[int | None] = contextvars.ContextVar(
    "violet_gateway_retry_budget", default=None
)


def is_loopback_url(url: str) -> bool:
    """Return True if URL targets a local loopback host."""
    hostname = urlparse(url).hostname or ""
    return hostname.lower() in {"127.0.0.1", "localhost", "::1"}


def utc_now_iso() -> str:
    """Return current UTC timestamp in ISO-8601 format."""
    return datetime.now(timezone.utc).isoformat()


class BaseModelProvider(ABC):
    """Abstract base class for all local and cloud AI model providers."""

    def __init__(
        self,
        config: ProviderConfig,
        credential_resolver: CredentialResolver,
        *,
        default_timeout_seconds: float = 60.0,
        max_retries: int = 2,
        retry_base_delay: float = 0.25,
        transport: httpx.AsyncBaseTransport | None = None,
    ) -> None:
        self.config = config
        self.credential_resolver = credential_resolver
        self.default_timeout_seconds = default_timeout_seconds
        self.max_retries = max_retries
        self.retry_base_delay = retry_base_delay
        self._transport = transport
        self._pooled_clients: dict[float, httpx.AsyncClient] = {}

    @property
    def provider_id(self) -> str:
        return self.config.id

    def _build_client(self, timeout_seconds: float | None = None) -> httpx.AsyncClient:
        timeout = timeout_seconds if timeout_seconds is not None else self.default_timeout_seconds
        kwargs: dict[str, Any] = {
            "base_url": self.config.base_url.rstrip("/"),
            "timeout": timeout,
            "trust_env": not is_loopback_url(self.config.base_url),
        }
        if self._transport is not None:
            kwargs["transport"] = self._transport
        return httpx.AsyncClient(**kwargs)

    @asynccontextmanager
    async def _acquire_client(self, timeout_seconds: float | None = None) -> AsyncIterator[httpx.AsyncClient]:
        """Reuse pooled AsyncClient for live network calls; use ephemeral client for injected mock transports."""
        if self._transport is not None:
            async with self._build_client(timeout_seconds) as client:
                yield client
            return
        timeout = float(timeout_seconds if timeout_seconds is not None else self.default_timeout_seconds)
        client = self._pooled_clients.get(timeout)
        if client is None or client.is_closed:
            client = self._build_client(timeout)
            self._pooled_clients[timeout] = client
        yield client

    async def aclose(self) -> None:
        """Close all pooled HTTP clients owned by this provider."""
        for client in list(self._pooled_clients.values()):
            if not client.is_closed:
                await client.aclose()
        self._pooled_clients.clear()

    def _require_api_key(self) -> str:
        """Resolve provider API key at call time without caching plaintext on config."""
        if not self.config.requires_api_key:
            return ""
        key = self.credential_resolver.get_secret(self.config.api_key_env)
        if not key:
            raise ProviderAuthError(
                f"Missing credential in environment variable {self.config.api_key_env}",
                provider_id=self.provider_id,
            )
        return key

    def _ensure_enabled(self) -> None:
        if not self.config.enabled:
            raise ProviderUnavailableError(
                f"Provider '{self.provider_id}' is disabled in configuration",
                provider_id=self.provider_id,
            )

    @staticmethod
    def _sanitize_text(text: str, secret: str | None = None) -> str:
        from app.tools.audit import _redact_string

        sanitized = text
        if secret:
            sanitized = sanitized.replace(secret, "[REDACTED]")
        return _redact_string(sanitized)

    def _raise_for_status(self, response: httpx.Response, secret: str | None = None) -> None:
        status = response.status_code
        if 200 <= status < 300:
            return
        detail = self._sanitize_text(response.text[:300].strip(), secret=secret)
        message = f"Provider '{self.provider_id}' HTTP {status}: {detail or 'request failed'}"
        if status in (401, 403):
            raise ProviderAuthError(message, provider_id=self.provider_id, status_code=status)
        if status == 429:
            raise ProviderRateLimitError(message, provider_id=self.provider_id)
        if status >= 500:
            raise ProviderUnavailableError(
                message, provider_id=self.provider_id, status_code=status
            )
        raise ProviderResponseError(message, provider_id=self.provider_id, status_code=status)

    async def _execute_with_retry(
        self,
        fn: Callable[[], Awaitable[T]],
        *,
        secret: str | None = None,
    ) -> T:
        """Run an async provider operation with exponential backoff on transient failures."""
        budget_override = GATEWAY_RETRY_BUDGET.get()
        effective_retries = (
            max(0, min(self.max_retries, budget_override))
            if budget_override is not None
            else max(0, self.max_retries)
        )
        attempts = 1 + effective_retries
        last_error: ProviderError | None = None

        for attempt in range(attempts):
            try:
                return await fn()
            except ProviderError as exc:
                last_error = exc
                if not exc.retryable or attempt >= attempts - 1:
                    raise
            except httpx.TimeoutException as exc:
                last_error = ProviderTimeoutError(
                    self._sanitize_text(f"Request timed out: {exc}", secret=secret),
                    provider_id=self.provider_id,
                )
                if attempt >= attempts - 1:
                    raise last_error from exc
            except httpx.RequestError as exc:
                last_error = ProviderUnavailableError(
                    self._sanitize_text(f"Connection failed: {exc}", secret=secret),
                    provider_id=self.provider_id,
                )
                if attempt >= attempts - 1:
                    raise last_error from exc

            if self.retry_base_delay > 0:
                delay = self.retry_base_delay * (2**attempt) * random.uniform(0.85, 1.15)
                await asyncio.sleep(delay)

        assert last_error is not None
        raise last_error

    def _health_unconfigured(self, reason: str) -> ProviderHealthStatus:
        return ProviderHealthStatus(
            provider_id=self.provider_id,
            name=self.config.name,
            kind=self.config.kind,
            healthy=False,
            status="unconfigured",
            error=reason,
            checked_at_utc=utc_now_iso(),
        )

    def _health_disabled(self) -> ProviderHealthStatus:
        return ProviderHealthStatus(
            provider_id=self.provider_id,
            name=self.config.name,
            kind=self.config.kind,
            healthy=False,
            status="disabled",
            error="Provider is disabled in configuration",
            checked_at_utc=utc_now_iso(),
        )

    @staticmethod
    def _elapsed_ms(start_perf: float) -> float:
        return round((time.perf_counter() - start_perf) * 1000.0, 2)

    @abstractmethod
    async def health_check(self) -> ProviderHealthStatus:
        """Check whether the provider is enabled, configured, and reachable."""

    @abstractmethod
    async def discover_models(self) -> list[DiscoveredModel]:
        """Discover models exposed by the provider API."""

    @abstractmethod
    async def generate(self, request: InferenceRequest) -> InferenceResponse:
        """Execute a non-streaming inference request."""

    @abstractmethod
    def stream(self, request: InferenceRequest) -> AsyncIterator[StreamChunk]:
        """Execute a streaming inference request yielding normalized text deltas."""
