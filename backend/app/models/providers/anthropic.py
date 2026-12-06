"""Anthropic Messages API provider adapter."""

from __future__ import annotations

import json
import time
from collections.abc import AsyncIterator
from typing import Any

import httpx

from app.models.errors import (
    ProviderAuthError,
    ProviderError,
    ProviderResponseError,
    ProviderTimeoutError,
    ProviderUnavailableError,
)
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

_ANTHROPIC_VERSION = "2023-06-01"


def _build_anthropic_payload(request: InferenceRequest, *, stream: bool) -> dict[str, Any]:
    system_parts: list[str] = []
    messages: list[dict[str, Any]] = []
    for msg in request.messages:
        if msg.role == "system":
            system_parts.append(msg.content)
        elif msg.role == "assistant" and msg.tool_calls:
            blocks: list[dict[str, Any]] = []
            if msg.content:
                blocks.append({"type": "text", "text": msg.content})
            for tc in msg.tool_calls:
                blocks.append(
                    {"type": "tool_use", "id": tc.id, "name": tc.name, "input": tc.arguments}
                )
            messages.append({"role": "assistant", "content": blocks})
        elif msg.role == "tool":
            tool_block = {
                "type": "tool_result",
                "tool_use_id": msg.tool_call_id or "tool_call",
                "content": msg.content,
            }
            if messages and messages[-1].get("role") == "user" and isinstance(messages[-1].get("content"), list):
                messages[-1]["content"].append(tool_block)
            else:
                messages.append({"role": "user", "content": [tool_block]})
        else:
            messages.append({"role": msg.role, "content": msg.content})

    if not messages:
        messages = [{"role": "user", "content": "\n".join(system_parts)}]
        system_parts = []

    payload: dict[str, Any] = {
        "model": request.model,
        "messages": messages,
        "max_tokens": request.max_tokens or 4096,
        "temperature": request.temperature,
        "stream": stream,
    }
    if request.tools:
        payload["tools"] = [
            {
                "name": t.name,
                "description": t.description,
                "input_schema": t.parameters or {"type": "object", "properties": {}},
            }
            for t in request.tools
        ]
    if system_parts:
        payload["system"] = "\n\n".join(system_parts)
    return payload


def _parse_anthropic_usage(raw_usage: Any) -> TokenUsage:
    if not isinstance(raw_usage, dict):
        return TokenUsage()
    inp = raw_usage.get("input_tokens")
    out = raw_usage.get("output_tokens")
    p = inp if isinstance(inp, int) and inp >= 0 else None
    c = out if isinstance(out, int) and out >= 0 else None
    total = (p + c) if (p is not None and c is not None) else None
    return TokenUsage(prompt_tokens=p, completion_tokens=c, total_tokens=total)


class AnthropicProvider(BaseModelProvider):
    """Adapter for the Anthropic Messages API."""

    def _headers(self, api_key: str) -> dict[str, str]:
        return {
            "x-api-key": api_key,
            "anthropic-version": _ANTHROPIC_VERSION,
            "content-type": "application/json",
        }

    async def health_check(self) -> ProviderHealthStatus:
        if not self.config.enabled:
            return self._health_disabled()
        try:
            api_key = self._require_api_key()
        except ProviderAuthError as exc:
            return self._health_unconfigured(str(exc))

        start = time.perf_counter()
        try:
            async def _probe() -> None:
                async with self._acquire_client(timeout_seconds=5.0) as client:
                    response = await client.get("/v1/models", headers=self._headers(api_key))
                    self._raise_for_status(response, secret=api_key)

            await self._execute_with_retry(_probe, secret=api_key)
            return ProviderHealthStatus(
                provider_id=self.provider_id,
                name=self.config.name,
                kind=self.config.kind,
                healthy=True,
                status="healthy",
                latency_ms=self._elapsed_ms(start),
                checked_at_utc=utc_now_iso(),
            )
        except ProviderError as exc:
            status = "unconfigured" if isinstance(exc, ProviderAuthError) else "unreachable"
            return ProviderHealthStatus(
                provider_id=self.provider_id,
                name=self.config.name,
                kind=self.config.kind,
                healthy=False,
                status=status,
                latency_ms=self._elapsed_ms(start),
                error=str(exc),
                checked_at_utc=utc_now_iso(),
            )

    async def discover_models(self) -> list[DiscoveredModel]:
        self._ensure_enabled()
        if not self.config.supports_discovery:
            return []
        api_key = self._require_api_key()

        async def _list() -> list[DiscoveredModel]:
            async with self._acquire_client(timeout_seconds=10.0) as client:
                response = await client.get("/v1/models", headers=self._headers(api_key))
                self._raise_for_status(response, secret=api_key)
                try:
                    data = response.json()
                except ValueError as exc:
                    raise ProviderResponseError(
                        "Invalid JSON from Anthropic model discovery",
                        provider_id=self.provider_id,
                    ) from exc
                raw_items = data.get("data", []) if isinstance(data, dict) else []
                return [
                    DiscoveredModel(
                        provider_id=self.provider_id,
                        model_name=str(item["id"]),
                        display_name=item.get("display_name") or str(item["id"]),
                    )
                    for item in raw_items
                    if isinstance(item, dict) and isinstance(item.get("id"), str)
                ]

        return await self._execute_with_retry(_list, secret=api_key)

    async def generate(self, request: InferenceRequest) -> InferenceResponse:
        self._ensure_enabled()
        api_key = self._require_api_key()
        payload = _build_anthropic_payload(request, stream=False)

        async def _call() -> InferenceResponse:
            start = time.perf_counter()
            async with self._acquire_client(request.timeout_seconds) as client:
                response = await client.post(
                    "/v1/messages", json=payload, headers=self._headers(api_key)
                )
                self._raise_for_status(response, secret=api_key)
                try:
                    data = response.json()
                except ValueError as exc:
                    raise ProviderResponseError(
                        "Invalid JSON from Anthropic", provider_id=self.provider_id
                    ) from exc

            if not isinstance(data, dict):
                raise ProviderResponseError(
                    "Unexpected Anthropic payload shape", provider_id=self.provider_id
                )
            blocks = data.get("content", [])
            texts: list[str] = []
            tool_calls: list[ToolCallRequest] = []
            for idx, block in enumerate(blocks if isinstance(blocks, list) else []):
                if not isinstance(block, dict):
                    continue
                btype = block.get("type")
                if btype == "text" and isinstance(block.get("text"), str):
                    texts.append(block["text"])
                elif btype == "tool_use" and isinstance(block.get("name"), str):
                    raw_input = block.get("input")
                    args = raw_input if isinstance(raw_input, dict) else {}
                    call_id = block.get("id") if isinstance(block.get("id"), str) else f"anth_{idx + 1}"
                    tool_calls.append(
                        ToolCallRequest(id=call_id, name=block["name"], arguments=args)
                    )
            return InferenceResponse(
                provider_id=self.provider_id,
                model=str(data.get("model") or request.model),
                content="".join(texts),
                tool_calls=tool_calls,
                finish_reason=data.get("stop_reason"),
                usage=_parse_anthropic_usage(data.get("usage")),
                latency_ms=self._elapsed_ms(start),
            )

        return await self._execute_with_retry(_call, secret=api_key)

    async def stream(self, request: InferenceRequest) -> AsyncIterator[StreamChunk]:
        self._ensure_enabled()
        api_key = self._require_api_key()
        payload = _build_anthropic_payload(request, stream=True)

        input_tokens: int | None = None
        output_tokens: int | None = None
        stop_reason: str | None = None
        emitted_done = False

        try:
            async with self._acquire_client(request.timeout_seconds) as client:
                async with client.stream(
                    "POST", "/v1/messages", json=payload, headers=self._headers(api_key)
                ) as response:
                    if response.status_code >= 400:
                        await response.aread()
                        self._raise_for_status(response, secret=api_key)

                    async for raw_line in response.aiter_lines():
                        line = raw_line.strip()
                        if not line or not line.startswith("data:"):
                            continue
                        data_part = line[5:].strip()
                        try:
                            event = json.loads(data_part)
                        except ValueError:
                            continue
                        if not isinstance(event, dict):
                            continue

                        event_type = event.get("type")
                        if event_type == "error":
                            err = event.get("error") or {}
                            msg_err = err.get("message") if isinstance(err, dict) else str(err)
                            raise ProviderResponseError(
                                self._sanitize_text(f"Anthropic stream error: {msg_err}", secret=api_key),
                                provider_id=self.provider_id,
                            )
                        if event_type == "message_start":
                            msg = event.get("message")
                            if isinstance(msg, dict) and isinstance(msg.get("usage"), dict):
                                raw_in = msg["usage"].get("input_tokens")
                                if isinstance(raw_in, int):
                                    input_tokens = raw_in
                        elif event_type == "content_block_delta":
                            delta_obj = event.get("delta") or {}
                            if isinstance(delta_obj, dict) and delta_obj.get("type") == "text_delta":
                                text = delta_obj.get("text", "")
                                if isinstance(text, str) and text:
                                    yield StreamChunk(
                                        provider_id=self.provider_id,
                                        model=request.model,
                                        delta=text,
                                        done=False,
                                    )
                        elif event_type == "message_delta":
                            delta_obj = event.get("delta") or {}
                            if isinstance(delta_obj, dict):
                                stop_reason = delta_obj.get("stop_reason") or stop_reason
                            if isinstance(event.get("usage"), dict):
                                raw_out = event["usage"].get("output_tokens")
                                if isinstance(raw_out, int):
                                    output_tokens = raw_out
                        elif event_type == "message_stop":
                            total = (
                                input_tokens + output_tokens
                                if (input_tokens is not None and output_tokens is not None)
                                else None
                            )
                            emitted_done = True
                            yield StreamChunk(
                                provider_id=self.provider_id,
                                model=request.model,
                                delta="",
                                done=True,
                                finish_reason=stop_reason,
                                usage=TokenUsage(
                                    prompt_tokens=input_tokens,
                                    completion_tokens=output_tokens,
                                    total_tokens=total,
                                ),
                            )
                            return
                    if not emitted_done:
                        yield StreamChunk(
                            provider_id=self.provider_id,
                            model=request.model,
                            delta="",
                            done=True,
                            finish_reason=stop_reason,
                        )
        except ProviderError:
            raise
        except httpx.TimeoutException as exc:
            raise ProviderTimeoutError(
                self._sanitize_text(f"Anthropic stream timed out: {exc}", secret=api_key),
                provider_id=self.provider_id,
            ) from exc
        except httpx.RequestError as exc:
            raise ProviderUnavailableError(
                self._sanitize_text(f"Anthropic stream connection failed: {exc}", secret=api_key),
                provider_id=self.provider_id,
            ) from exc
