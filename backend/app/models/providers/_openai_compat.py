"""Shared wire-format helpers for OpenAI-compatible chat completion APIs."""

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


def _decode_tool_arguments(raw_args: Any) -> dict[str, Any]:
    if raw_args is None or raw_args == "":
        return {}
    if isinstance(raw_args, dict):
        return raw_args
    if isinstance(raw_args, str):
        stripped = raw_args.strip()
        if not stripped:
            return {}
        try:
            parsed = json.loads(stripped)
            if isinstance(parsed, dict):
                return parsed
            return {"__malformed_arguments_error__": "Tool call arguments JSON must be an object"}
        except ValueError:
            return {"__malformed_arguments_error__": "Tool call arguments must be valid JSON"}
    return {"__malformed_arguments_error__": f"Unsupported tool argument type: {type(raw_args).__name__}"}


def build_openai_chat_payload(
    request: InferenceRequest,
    *,
    stream: bool,
    include_stream_usage: bool = True,
) -> dict[str, Any]:
    """Convert an InferenceRequest into an OpenAI-compatible /chat/completions payload."""
    serialized_messages: list[dict[str, Any]] = []
    for m in request.messages:
        item: dict[str, Any] = {"role": m.role, "content": m.content}
        if m.role == "assistant" and m.tool_calls:
            item["tool_calls"] = [
                {
                    "id": tc.id,
                    "type": "function",
                    "function": {"name": tc.name, "arguments": json.dumps(tc.arguments)},
                }
                for tc in m.tool_calls
            ]
        if m.role == "tool" and m.tool_call_id:
            item["tool_call_id"] = m.tool_call_id
        serialized_messages.append(item)

    payload: dict[str, Any] = {
        "model": request.model,
        "messages": serialized_messages,
        "temperature": request.temperature,
        "stream": stream,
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
    if request.max_tokens is not None:
        payload["max_tokens"] = request.max_tokens
    if stream and include_stream_usage:
        payload["stream_options"] = {"include_usage": True}
    return payload


def _safe_nonneg_int(val: Any) -> int | None:
    return val if isinstance(val, int) and not isinstance(val, bool) and val >= 0 else None


def parse_openai_usage(raw_usage: Any) -> TokenUsage:
    """Extract normalized TokenUsage from an OpenAI-style usage dict."""
    if not isinstance(raw_usage, dict):
        return TokenUsage()
    p = _safe_nonneg_int(raw_usage.get("prompt_tokens"))
    c = _safe_nonneg_int(raw_usage.get("completion_tokens"))
    t = _safe_nonneg_int(raw_usage.get("total_tokens"))
    if t is None and p is not None and c is not None:
        t = p + c
    return TokenUsage(prompt_tokens=p, completion_tokens=c, total_tokens=t)


def parse_openai_chat_response(
    provider_id: str,
    requested_model: str,
    data: Any,
    latency_ms: float,
) -> InferenceResponse:
    """Parse an OpenAI-compatible non-streaming /chat/completions JSON response."""
    if not isinstance(data, dict):
        raise ProviderResponseError("Expected JSON object response", provider_id=provider_id)
    choices = data.get("choices")
    if not isinstance(choices, list) or not choices:
        raise ProviderResponseError("Missing choices in response", provider_id=provider_id)

    first = choices[0]
    message = first.get("message") if isinstance(first, dict) else None
    content = message.get("content") if isinstance(message, dict) else None
    if not isinstance(content, str):
        content = ""

    parsed_calls: list[ToolCallRequest] = []
    raw_calls = message.get("tool_calls") if isinstance(message, dict) else None
    if isinstance(raw_calls, list):
        for idx, tc in enumerate(raw_calls):
            if not isinstance(tc, dict):
                continue
            fn = tc.get("function") if isinstance(tc.get("function"), dict) else {}
            name = fn.get("name") or tc.get("name")
            if not isinstance(name, str) or not name.strip():
                continue
            call_id = tc.get("id")
            if not isinstance(call_id, str) or not call_id.strip():
                call_id = f"call_{idx + 1}"
            args = _decode_tool_arguments(fn.get("arguments") if fn else tc.get("arguments"))
            parsed_calls.append(ToolCallRequest(id=call_id, name=name, arguments=args))

    return InferenceResponse(
        provider_id=provider_id,
        model=str(data.get("model") or requested_model),
        content=content,
        tool_calls=parsed_calls,
        finish_reason=first.get("finish_reason") if isinstance(first, dict) else None,
        usage=parse_openai_usage(data.get("usage")),
        latency_ms=latency_ms,
    )


def parse_openai_models_list(provider_id: str, data: Any) -> list[DiscoveredModel]:
    """Parse an OpenAI-compatible GET /models payload."""
    if not isinstance(data, dict):
        return []
    raw_items = data.get("data", [])
    if not isinstance(raw_items, list):
        return []
    discovered: list[DiscoveredModel] = []
    for item in raw_items:
        if not isinstance(item, dict):
            continue
        model_id = item.get("id")
        if not isinstance(model_id, str) or not model_id.strip():
            continue
        ctx = item.get("context_length")
        discovered.append(
            DiscoveredModel(
                provider_id=provider_id,
                model_name=model_id,
                display_name=item.get("name") if isinstance(item.get("name"), str) else model_id,
                context_window=ctx if isinstance(ctx, int) and ctx > 0 else None,
            )
        )
    return discovered


async def execute_openai_health_check(
    provider: BaseModelProvider,
    headers: dict[str, str],
    secret: str,
) -> ProviderHealthStatus:
    """Probe an OpenAI-compatible GET /models endpoint for health."""
    start = time.perf_counter()
    try:
        async def _probe() -> None:
            async with provider._acquire_client(timeout_seconds=5.0) as client:
                response = await client.get("/models", headers=headers)
                provider._raise_for_status(response, secret=secret)

        await provider._execute_with_retry(_probe, secret=secret)
        return ProviderHealthStatus(
            provider_id=provider.provider_id,
            name=provider.config.name,
            kind=provider.config.kind,
            healthy=True,
            status="healthy",
            latency_ms=provider._elapsed_ms(start),
            checked_at_utc=utc_now_iso(),
        )
    except ProviderError as exc:
        status = "unconfigured" if isinstance(exc, ProviderAuthError) else "unreachable"
        return ProviderHealthStatus(
            provider_id=provider.provider_id,
            name=provider.config.name,
            kind=provider.config.kind,
            healthy=False,
            status=status,
            latency_ms=provider._elapsed_ms(start),
            error=str(exc),
            checked_at_utc=utc_now_iso(),
        )


async def execute_openai_discover(
    provider: BaseModelProvider,
    headers: dict[str, str],
    secret: str,
) -> list[DiscoveredModel]:
    """Fetch available models from an OpenAI-compatible GET /models endpoint."""
    async def _list() -> list[DiscoveredModel]:
        async with provider._acquire_client(timeout_seconds=10.0) as client:
            response = await client.get("/models", headers=headers)
            provider._raise_for_status(response, secret=secret)
            try:
                data = response.json()
            except ValueError as exc:
                raise ProviderResponseError(
                    "Invalid JSON from provider model discovery",
                    provider_id=provider.provider_id,
                ) from exc
            return parse_openai_models_list(provider.provider_id, data)

    return await provider._execute_with_retry(_list, secret=secret)


async def execute_openai_generate(
    provider: BaseModelProvider,
    request: InferenceRequest,
    headers: dict[str, str],
    secret: str,
) -> InferenceResponse:
    """Execute a retried non-streaming OpenAI-compatible chat completion call."""
    payload = build_openai_chat_payload(request, stream=False)

    async def _call() -> InferenceResponse:
        start = time.perf_counter()
        async with provider._acquire_client(request.timeout_seconds) as client:
            response = await client.post("/chat/completions", json=payload, headers=headers)
            provider._raise_for_status(response, secret=secret)
            try:
                data = response.json()
            except ValueError as exc:
                raise ProviderResponseError(
                    "Invalid JSON from provider",
                    provider_id=provider.provider_id,
                ) from exc
        return parse_openai_chat_response(
            provider.provider_id,
            request.model,
            data,
            provider._elapsed_ms(start),
        )

    return await provider._execute_with_retry(_call, secret=secret)


async def execute_openai_stream(
    provider: BaseModelProvider,
    request: InferenceRequest,
    headers: dict[str, str],
    secret: str,
) -> AsyncIterator[StreamChunk]:
    """Execute a streaming OpenAI-compatible SSE chat completion call."""
    payload = build_openai_chat_payload(request, stream=True)
    start = time.perf_counter()
    first_token_ms: float | None = None
    emitted_done = False
    last_usage: TokenUsage | None = None
    tool_buffers: dict[int, dict[str, str]] = {}
    try:
        async with provider._acquire_client(request.timeout_seconds) as client:
            async with client.stream(
                "POST", "/chat/completions", json=payload, headers=headers
            ) as response:
                if response.status_code >= 400:
                    await response.aread()
                    provider._raise_for_status(response, secret=secret)

                async for raw_line in response.aiter_lines():
                    line = raw_line.strip()
                    if not line or not line.startswith("data:"):
                        continue
                    data_part = line[5:].strip()
                    if data_part == "[DONE]":
                        final_calls: list[ToolCallRequest] = []
                        for idx in sorted(tool_buffers):
                            buf = tool_buffers[idx]
                            if buf.get("name"):
                                final_calls.append(
                                    ToolCallRequest(
                                        id=buf.get("id") or f"call_{idx + 1}",
                                        name=buf["name"],
                                        arguments=_decode_tool_arguments(buf.get("arguments", "")),
                                    )
                                )
                        emitted_done = True
                        yield StreamChunk(
                            provider_id=provider.provider_id,
                            model=request.model,
                            delta="",
                            done=True,
                            usage=last_usage,
                            tool_calls=final_calls,
                            ttft_ms=first_token_ms,
                        )
                        return
                    try:
                        event = json.loads(data_part)
                    except ValueError:
                        continue
                    if not isinstance(event, dict):
                        continue

                    usage = parse_openai_usage(event.get("usage")) if event.get("usage") else None
                    if usage is not None:
                        last_usage = usage
                    choices = event.get("choices") or []
                    delta_text = ""
                    finish_reason: str | None = None
                    if choices and isinstance(choices[0], dict):
                        delta_obj = choices[0].get("delta") or {}
                        if isinstance(delta_obj, dict):
                            if isinstance(delta_obj.get("content"), str):
                                delta_text = delta_obj["content"]
                            raw_tc_deltas = delta_obj.get("tool_calls")
                            if isinstance(raw_tc_deltas, list):
                                for tc_delta in raw_tc_deltas:
                                    if not isinstance(tc_delta, dict):
                                        continue
                                    tc_idx = tc_delta.get("index") if isinstance(tc_delta.get("index"), int) else 0
                                    buf = tool_buffers.setdefault(tc_idx, {"id": "", "name": "", "arguments": ""})
                                    if isinstance(tc_delta.get("id"), str):
                                        buf["id"] = tc_delta["id"]
                                    fn = tc_delta.get("function")
                                    if isinstance(fn, dict):
                                        if isinstance(fn.get("name"), str):
                                            buf["name"] += fn["name"]
                                        if isinstance(fn.get("arguments"), str):
                                            buf["arguments"] += fn["arguments"]
                        finish_reason = choices[0].get("finish_reason")

                    if delta_text and first_token_ms is None:
                        first_token_ms = provider._elapsed_ms(start)

                    if delta_text or finish_reason is not None or usage is not None:
                        yield StreamChunk(
                            provider_id=provider.provider_id,
                            model=str(event.get("model") or request.model),
                            delta=delta_text,
                            done=False,
                            finish_reason=finish_reason,
                            usage=usage,
                        )
                if not emitted_done:
                    yield StreamChunk(
                        provider_id=provider.provider_id,
                        model=request.model,
                        delta="",
                        done=True,
                        usage=last_usage,
                        ttft_ms=first_token_ms,
                    )
    except ProviderError:
        raise
    except httpx.TimeoutException as exc:
        raise ProviderTimeoutError(
            provider._sanitize_text(f"Stream timed out: {exc}", secret=secret),
            provider_id=provider.provider_id,
        ) from exc
    except httpx.RequestError as exc:
        raise ProviderUnavailableError(
            provider._sanitize_text(f"Stream connection failed: {exc}", secret=secret),
            provider_id=provider.provider_id,
        ) from exc
