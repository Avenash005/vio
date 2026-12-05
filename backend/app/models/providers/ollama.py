"""Ollama local inference provider adapter (no automatic model pulling)."""

from __future__ import annotations

import json
import time
from collections.abc import AsyncIterator
from typing import Any

import httpx

from app.models.errors import (
    ProviderError,
    ProviderResponseError,
    ProviderTimeoutError,
    ProviderUnavailableError,
)
from app.models.ollama import OllamaClient
from app.models.providers.base import BaseModelProvider, utc_now_iso
from app.models.schemas import (
    DiscoveredModel,
    InferenceRequest,
    InferenceResponse,
    ProviderHealthStatus,
    StreamChunk,
    TokenUsage,
    ToolCallRequest,
)


def _build_ollama_chat_payload(request: InferenceRequest, *, stream: bool) -> dict[str, Any]:
    options: dict[str, Any] = {"temperature": request.temperature}
    if request.max_tokens is not None:
        options["num_predict"] = request.max_tokens
    serialized_messages: list[dict[str, Any]] = []
    for m in request.messages:
        item: dict[str, Any] = {"role": m.role, "content": m.content}
        if m.role == "assistant" and m.tool_calls:
            item["tool_calls"] = [
                {
                    "id": tc.id,
                    "type": "function",
                    "function": {"name": tc.name, "arguments": tc.arguments},
                }
                for tc in m.tool_calls
            ]
        serialized_messages.append(item)

    payload: dict[str, Any] = {
        "model": request.model,
        "messages": serialized_messages,
        "stream": stream,
        "options": options,
    }
    if request.tools:
        payload["tools"] = [
            {
                "type": "function",
                "function": {
                    "name": t.name,
                    "description": t.description,
                    "parameters": t.parameters or {"type": "object", "properties": {}},
                },
            }
            for t in request.tools
        ]
    return payload


def _parse_ollama_usage(data: dict[str, Any]) -> TokenUsage:
    prompt_eval = data.get("prompt_eval_count")
    eval_count = data.get("eval_count")
    p = prompt_eval if isinstance(prompt_eval, int) and prompt_eval >= 0 else None
    c = eval_count if isinstance(eval_count, int) and eval_count >= 0 else None
    total = (p + c) if (p is not None and c is not None) else None
    return TokenUsage(prompt_tokens=p, completion_tokens=c, total_tokens=total)


class OllamaProvider(BaseModelProvider):
    """Adapter for local Ollama REST inference and model discovery."""

    async def health_check(self) -> ProviderHealthStatus:
        if not self.config.enabled:
            return self._health_disabled()

        start = time.perf_counter()
        client = OllamaClient(
            base_url=self.config.base_url,
            timeout_seconds=min(self.default_timeout_seconds, 5.0),
            transport=self._transport,
        )
        status = await client.check_connectivity()
        if status.connected:
            return ProviderHealthStatus(
                provider_id=self.provider_id,
                name=self.config.name,
                kind=self.config.kind,
                healthy=True,
                status="healthy",
                latency_ms=self._elapsed_ms(start),
                checked_at_utc=utc_now_iso(),
            )
        return ProviderHealthStatus(
            provider_id=self.provider_id,
            name=self.config.name,
            kind=self.config.kind,
            healthy=False,
            status="unreachable",
            latency_ms=self._elapsed_ms(start),
            error=status.error,
            checked_at_utc=utc_now_iso(),
        )

    async def discover_models(self) -> list[DiscoveredModel]:
        self._ensure_enabled()
        client = OllamaClient(
            base_url=self.config.base_url,
            timeout_seconds=min(self.default_timeout_seconds, 10.0),
            transport=self._transport,
        )
        status = await client.check_connectivity()
        if not status.connected:
            raise ProviderUnavailableError(
                status.error or "Ollama server is not reachable",
                provider_id=self.provider_id,
            )
        return [
            DiscoveredModel(
                provider_id=self.provider_id,
                model_name=item.name,
                display_name=item.name,
                size_bytes=item.size_bytes,
                parameter_size=item.parameter_size,
                quantization_level=item.quantization_level,
            )
            for item in status.installed_models
        ]

    async def generate(self, request: InferenceRequest) -> InferenceResponse:
        self._ensure_enabled()
        payload = _build_ollama_chat_payload(request, stream=False)

        async def _call() -> InferenceResponse:
            start = time.perf_counter()
            async with self._build_client(request.timeout_seconds) as client:
                response = await client.post("/api/chat", json=payload)
                self._raise_for_status(response)
                try:
                    data = response.json()
                except ValueError as exc:
                    raise ProviderResponseError(
                        "Invalid JSON from Ollama", provider_id=self.provider_id
                    ) from exc

            if not isinstance(data, dict):
                raise ProviderResponseError(
                    "Unexpected Ollama payload shape", provider_id=self.provider_id
                )
            msg = data.get("message")
            content = msg.get("content") if isinstance(msg, dict) else ""
            if not isinstance(content, str):
                content = ""
            parsed_calls: list[ToolCallRequest] = []
            raw_calls = msg.get("tool_calls") if isinstance(msg, dict) else None
            if isinstance(raw_calls, list):
                for idx, tc in enumerate(raw_calls):
                    if not isinstance(tc, dict):
                        continue
                    fn = tc.get("function") if isinstance(tc.get("function"), dict) else {}
                    name = fn.get("name") or tc.get("name")
                    if not isinstance(name, str) or not name.strip():
                        continue
                    raw_args = fn.get("arguments") if fn else tc.get("arguments")
                    if isinstance(raw_args, str) and raw_args.strip():
                        try:
                            raw_args = json.loads(raw_args)
                        except ValueError:
                            raw_args = {}
                    args = raw_args if isinstance(raw_args, dict) else {}
                    call_id = tc.get("id") if isinstance(tc.get("id"), str) else f"oll_{idx + 1}"
                    parsed_calls.append(ToolCallRequest(id=call_id, name=name, arguments=args))
            finish = data.get("done_reason") or ("stop" if data.get("done") else None)
            return InferenceResponse(
                provider_id=self.provider_id,
                model=str(data.get("model") or request.model),
                content=content,
                tool_calls=parsed_calls,
                finish_reason=finish,
                usage=_parse_ollama_usage(data),
                latency_ms=self._elapsed_ms(start),
            )

        return await self._execute_with_retry(_call)

    async def stream(self, request: InferenceRequest) -> AsyncIterator[StreamChunk]:
        self._ensure_enabled()
        payload = _build_ollama_chat_payload(request, stream=True)
        try:
            async with self._build_client(request.timeout_seconds) as client:
                async with client.stream("POST", "/api/chat", json=payload) as response:
                    if response.status_code >= 400:
                        await response.aread()
                        self._raise_for_status(response)

                    async for raw_line in response.aiter_lines():
                        line = raw_line.strip()
                        if not line:
                            continue
                        try:
                            event = json.loads(line)
                        except ValueError:
                            continue
                        if not isinstance(event, dict):
                            continue
                        msg = event.get("message")
                        delta = msg.get("content", "") if isinstance(msg, dict) else ""
                        if not isinstance(delta, str):
                            delta = ""
                        done = bool(event.get("done", False))
                        usage = _parse_ollama_usage(event) if done else None
                        finish_reason = event.get("done_reason") if done else None
                        yield StreamChunk(
                            provider_id=self.provider_id,
                            model=str(event.get("model") or request.model),
                            delta=delta,
                            done=done,
                            finish_reason=finish_reason,
                            usage=usage,
                        )
        except ProviderError:
            raise
        except httpx.TimeoutException as exc:
            raise ProviderTimeoutError(
                f"Ollama stream timed out: {exc}", provider_id=self.provider_id
            ) from exc
        except httpx.RequestError as exc:
            raise ProviderUnavailableError(
                f"Ollama stream connection failed: {exc}", provider_id=self.provider_id
            ) from exc
