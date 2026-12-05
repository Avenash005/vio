"""OpenRouter provider adapter."""

from __future__ import annotations

from collections.abc import AsyncIterator

from app.models.errors import ProviderAuthError
from app.models.providers._openai_compat import (
    execute_openai_discover,
    execute_openai_generate,
    execute_openai_health_check,
    execute_openai_stream,
)
from app.models.providers.base import BaseModelProvider
from app.models.schemas import (
    DiscoveredModel,
    InferenceRequest,
    InferenceResponse,
    ProviderHealthStatus,
    StreamChunk,
)


class OpenRouterProvider(BaseModelProvider):
    """Adapter for the OpenRouter unified cloud model gateway."""

    def _headers(self, api_key: str) -> dict[str, str]:
        return {
            "Authorization": f"Bearer {api_key}",
            "Content-Type": "application/json",
            "HTTP-Referer": "https://violetstar.local",
            "X-Title": "Violet Orchestrator",
        }

    async def health_check(self) -> ProviderHealthStatus:
        if not self.config.enabled:
            return self._health_disabled()
        try:
            api_key = self._require_api_key()
        except ProviderAuthError as exc:
            return self._health_unconfigured(str(exc))
        return await execute_openai_health_check(self, self._headers(api_key), api_key)

    async def discover_models(self) -> list[DiscoveredModel]:
        self._ensure_enabled()
        api_key = self._require_api_key()
        return await execute_openai_discover(self, self._headers(api_key), api_key)

    async def generate(self, request: InferenceRequest) -> InferenceResponse:
        self._ensure_enabled()
        api_key = self._require_api_key()
        return await execute_openai_generate(self, request, self._headers(api_key), api_key)

    async def stream(self, request: InferenceRequest) -> AsyncIterator[StreamChunk]:
        self._ensure_enabled()
        api_key = self._require_api_key()
        async for chunk in execute_openai_stream(self, request, self._headers(api_key), api_key):
            yield chunk
