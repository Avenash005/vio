"""Read-only async client for checking local Ollama connectivity and installed models."""

from __future__ import annotations

from typing import Any
from urllib.parse import urlparse

import httpx

from app.models.schemas import (
    OllamaConnectivityStatus,
    OllamaInstalledModel,
    OllamaRunningModel,
    OllamaRunningStatus,
)


def _is_loopback_url(url: str) -> bool:
    """Return True if URL targets a local loopback host."""
    hostname = urlparse(url).hostname or ""
    return hostname.lower() in {"127.0.0.1", "localhost", "::1"}


class OllamaClient:
    """Lightweight async client for Ollama health and model discovery."""

    def __init__(
        self,
        base_url: str = "http://127.0.0.1:11434",
        timeout_seconds: float = 5.0,
        transport: httpx.AsyncBaseTransport | None = None,
    ) -> None:
        self.base_url = base_url.rstrip("/")
        self.timeout_seconds = timeout_seconds
        self._transport = transport

    async def check_connectivity(self) -> OllamaConnectivityStatus:
        """Probe Ollama /api/tags and /api/version without modifying or pulling models."""
        client_kwargs: dict[str, Any] = {
            "base_url": self.base_url,
            "timeout": self.timeout_seconds,
            # Bypass system HTTP_PROXY/HTTPS_PROXY when probing local loopback Ollama.
            "trust_env": not _is_loopback_url(self.base_url),
        }
        if self._transport is not None:
            client_kwargs["transport"] = self._transport

        try:
            async with httpx.AsyncClient(**client_kwargs) as client:
                tags_response = await client.get("/api/tags")
                tags_response.raise_for_status()
                tags_payload = tags_response.json()

                version_str: str | None = None
                try:
                    version_response = await client.get("/api/version")
                    if version_response.status_code == 200:
                        version_data = version_response.json()
                        if isinstance(version_data, dict):
                            raw_ver = version_data.get("version")
                            if isinstance(raw_ver, str):
                                version_str = raw_ver
                except (httpx.HTTPError, ValueError):
                    version_str = None

            installed = self._parse_tags_payload(tags_payload)
            return OllamaConnectivityStatus(
                connected=True,
                base_url=self.base_url,
                version=version_str,
                installed_models=installed,
                installed_count=len(installed),
            )
        except httpx.TimeoutException:
            from app.tools.audit import _redact_string

            return OllamaConnectivityStatus(
                connected=False,
                base_url=_redact_string(self.base_url),
                error=_redact_string(
                    f"Timed out connecting to Ollama at {self.base_url} after {self.timeout_seconds}s"
                ),
            )
        except httpx.RequestError as exc:
            from app.tools.audit import _redact_string

            return OllamaConnectivityStatus(
                connected=False,
                base_url=_redact_string(self.base_url),
                error=_redact_string(f"Could not connect to Ollama at {self.base_url}: {exc}"),
            )
        except (httpx.HTTPStatusError, ValueError) as exc:
            from app.tools.audit import _redact_string

            return OllamaConnectivityStatus(
                connected=False,
                base_url=_redact_string(self.base_url),
                error=_redact_string(f"Unexpected Ollama response from {self.base_url}: {exc}"),
            )

    async def list_running_models(self) -> OllamaRunningStatus:
        """Inspect currently VRAM-resident models via GET /api/ps."""
        client_kwargs: dict[str, Any] = {
            "base_url": self.base_url,
            "timeout": min(self.timeout_seconds, 5.0),
            "trust_env": not _is_loopback_url(self.base_url),
        }
        if self._transport is not None:
            client_kwargs["transport"] = self._transport
        try:
            async with httpx.AsyncClient(**client_kwargs) as client:
                resp = await client.get("/api/ps")
                resp.raise_for_status()
                payload = resp.json()
        except (httpx.HTTPError, ValueError) as exc:
            from app.tools.audit import _redact_string

            return OllamaRunningStatus(connected=False, error=_redact_string(str(exc)))

        raw_models = payload.get("models", []) if isinstance(payload, dict) else []
        running: list[OllamaRunningModel] = []
        total_vram_bytes = 0
        for item in raw_models if isinstance(raw_models, list) else []:
            if not isinstance(item, dict) or not isinstance(item.get("name"), str):
                continue
            sv = item.get("size_vram")
            sb = item.get("size")
            if isinstance(sv, int) and sv >= 0:
                total_vram_bytes += sv
            running.append(
                OllamaRunningModel(
                    name=item["name"],
                    model=item.get("model") if isinstance(item.get("model"), str) else None,
                    size_bytes=sb if isinstance(sb, int) and sb >= 0 else None,
                    size_vram_bytes=sv if isinstance(sv, int) and sv >= 0 else None,
                    expires_at=item.get("expires_at") if isinstance(item.get("expires_at"), str) else None,
                )
            )
        return OllamaRunningStatus(
            connected=True,
            models=running,
            total_vram_mb=int(total_vram_bytes // (1024 * 1024)),
        )

    async def set_model_keep_alive(self, model: str, keep_alive: str | int = "5m") -> dict[str, Any]:
        """Preload a model (keep_alive='5m') or unload it immediately (keep_alive=0)."""
        client_kwargs: dict[str, Any] = {
            "base_url": self.base_url,
            "timeout": max(self.timeout_seconds, 60.0),
            "trust_env": not _is_loopback_url(self.base_url),
        }
        if self._transport is not None:
            client_kwargs["transport"] = self._transport
        async with httpx.AsyncClient(**client_kwargs) as client:
            resp = await client.post(
                "/api/generate",
                json={"model": model, "prompt": "", "stream": False, "keep_alive": keep_alive},
            )
            resp.raise_for_status()
            data = resp.json()
            return data if isinstance(data, dict) else {}

    @staticmethod
    def _parse_tags_payload(payload: Any) -> list[OllamaInstalledModel]:
        if not isinstance(payload, dict):
            return []
        raw_models = payload.get("models", [])
        if not isinstance(raw_models, list):
            return []

        parsed: list[OllamaInstalledModel] = []
        for item in raw_models:
            if not isinstance(item, dict):
                continue
            name = item.get("name")
            if not isinstance(name, str) or not name.strip():
                continue
            details = item.get("details")
            param_size: str | None = None
            quant_level: str | None = None
            if isinstance(details, dict):
                if isinstance(details.get("parameter_size"), str):
                    param_size = details["parameter_size"]
                if isinstance(details.get("quantization_level"), str):
                    quant_level = details["quantization_level"]
            size_val = item.get("size")
            parsed.append(
                OllamaInstalledModel(
                    name=name,
                    model=item.get("model") if isinstance(item.get("model"), str) else None,
                    size_bytes=size_val if isinstance(size_val, int) and size_val >= 0 else None,
                    digest=item.get("digest") if isinstance(item.get("digest"), str) else None,
                    modified_at=(
                        item.get("modified_at")
                        if isinstance(item.get("modified_at"), str)
                        else None
                    ),
                    parameter_size=param_size,
                    quantization_level=quant_level,
                )
            )
        return parsed
