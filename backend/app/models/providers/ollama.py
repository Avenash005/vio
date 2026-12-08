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
    if request.num_ctx is not None:
        options["num_ctx"] = request.num_ctx
    serialized_messages: list[dict[str, Any]] = []
    for m in request.messages:
        item: dict[str, Any] = {"role": m.role, "content": m.content}
        if m.role == "tool" and m.tool_name:
            item["tool_name"] = m.tool_name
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
    if request.keep_alive is not None:
        payload["keep_alive"] = request.keep_alive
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
    p = prompt_eval if isinstance(prompt_eval, int) and not isinstance(prompt_eval, bool) and prompt_eval >= 0 else None
    c = eval_count if isinstance(eval_count, int) and not isinstance(eval_count, bool) and eval_count >= 0 else None
    total = (p + c) if (p is not None and c is not None) else None
    return TokenUsage(prompt_tokens=p, completion_tokens=c, total_tokens=total)


def _parse_ollama_timings(data: dict[str, Any]) -> tuple[float | None, float | None, float | None]:
    """Return (load_duration_ms, ttft_ms, tokens_per_second) from Ollama nanosecond fields."""
    load_ns = data.get("load_duration")
    prompt_ns = data.get("prompt_eval_duration")
    eval_ns = data.get("eval_duration")
    eval_count = data.get("eval_count")

    load_ms = round(load_ns / 1_000_000.0, 2) if isinstance(load_ns, (int, float)) and load_ns >= 0 else None
    ttft_ms: float | None = None
    if isinstance(load_ns, (int, float)) and isinstance(prompt_ns, (int, float)):
        ttft_ms = round((load_ns + prompt_ns) / 1_000_000.0, 2)
    elif isinstance(prompt_ns, (int, float)):
        ttft_ms = round(prompt_ns / 1_000_000.0, 2)

    tps: float | None = None
    if (
        isinstance(eval_count, int)
        and not isinstance(eval_count, bool)
        and eval_count >= 2
        and isinstance(eval_ns, (int, float))
        and eval_ns >= 10_000_000
    ):
        tps = round(eval_count / (eval_ns / 1_000_000_000.0), 2)
    return load_ms, ttft_ms, tps


def _parse_ollama_tool_calls(raw_calls: Any) -> list[ToolCallRequest]:
    parsed_calls: list[ToolCallRequest] = []
    if not isinstance(raw_calls, list):
        return parsed_calls
    for idx, tc in enumerate(raw_calls):
        if not isinstance(tc, dict):
            continue
        fn = tc.get("function") if isinstance(tc.get("function"), dict) else {}
        name = fn.get("name") or tc.get("name")
        if not isinstance(name, str) or not name.strip():
            continue
        raw_args = fn.get("arguments") if fn else tc.get("arguments")
        if raw_args is None or raw_args == "":
            args: dict[str, Any] = {}
        elif isinstance(raw_args, dict):
            args = raw_args
        elif isinstance(raw_args, str):
            stripped = raw_args.strip()
            if not stripped:
                args = {}
            else:
                try:
                    decoded = json.loads(stripped)
                    args = (
                        decoded
                        if isinstance(decoded, dict)
                        else {"__malformed_arguments_error__": "Tool arguments JSON must be an object"}
                    )
                except ValueError:
                    args = {"__malformed_arguments_error__": "Tool arguments must be valid JSON"}
        else:
            args = {"__malformed_arguments_error__": "Unsupported tool arguments type"}
        call_id = tc.get("id") if isinstance(tc.get("id"), str) else f"oll_{idx + 1}"
        parsed_calls.append(ToolCallRequest(id=call_id, name=name, arguments=args))
    return parsed_calls


def _extract_inline_ollama_tool_calls(
    content: str,
    allowed_names: set[str],
) -> list[ToolCallRequest]:
    """Extract JSON tool-call objects emitted inline by models like qwen2.5-coder."""
    if not content or not allowed_names:
        return []
    alias_lookup: dict[str, str] = {}
    for allowed in allowed_names:
        alias_lookup[allowed] = allowed
        alias_lookup[allowed.replace("__", ".")] = allowed
    stripped = content.strip()
    candidates: list[str] = []
    if stripped.startswith("```"):
        lines = stripped.splitlines()
        if len(lines) >= 2:
            inner = "\n".join(lines[1:-1] if lines[-1].strip().startswith("```") else lines[1:]).strip()
            if inner:
                candidates.append(inner)
    candidates.append(stripped)

    decoder = json.JSONDecoder()
    raw_items: list[dict[str, Any]] = []
    for text in candidates:
        idx = 0
        matched = False
        while idx < len(text):
            brace = text.find("{", idx)
            bracket = text.find("[", idx)
            starts = [pos for pos in (brace, bracket) if pos != -1]
            if not starts:
                break
            pos = min(starts)
            try:
                obj, end = decoder.raw_decode(text, pos)
            except ValueError:
                idx = pos + 1
                continue
            if isinstance(obj, dict):
                raw_items.append(obj)
                matched = True
            elif isinstance(obj, list):
                raw_items.extend(el for el in obj if isinstance(el, dict))
                matched = True
            idx = end
        if matched:
            break

    parsed: list[ToolCallRequest] = []
    for idx, item in enumerate(raw_items):
        raw_name = item.get("name")
        if not isinstance(raw_name, str):
            continue
        resolved_name = alias_lookup.get(raw_name.strip())
        if resolved_name is None:
            continue
        raw_args = item.get("arguments")
        if raw_args is None and isinstance(item.get("parameters"), dict):
            raw_args = item.get("parameters")
        if raw_args is None or raw_args == "":
            args = {}
        elif isinstance(raw_args, dict):
            args = raw_args
        elif isinstance(raw_args, str):
            stripped = raw_args.strip()
            if not stripped:
                args = {}
            else:
                try:
                    decoded = json.loads(stripped)
                    args = (
                        decoded
                        if isinstance(decoded, dict)
                        else {"__malformed_arguments_error__": "Inline tool arguments JSON must be an object"}
                    )
                except ValueError:
                    args = {"__malformed_arguments_error__": "Inline tool arguments must be valid JSON"}
        else:
            args = {"__malformed_arguments_error__": "Unsupported inline tool arguments type"}
        parsed.append(ToolCallRequest(id=f"oll_text_{idx + 1}", name=resolved_name, arguments=args))
    return parsed


def _raise_if_ollama_error(provider_id: str, data: dict[str, Any]) -> None:
    err = data.get("error")
    if isinstance(err, str) and err.strip():
        lowered = err.lower()
        if any(tok in lowered for tok in ("out of memory", "cuda", "vram", "loading", "busy")):
            raise ProviderUnavailableError(f"Ollama runtime error: {err}", provider_id=provider_id)
        raise ProviderResponseError(f"Ollama error: {err}", provider_id=provider_id)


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
            async with self._acquire_client(request.timeout_seconds) as client:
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
            _raise_if_ollama_error(self.provider_id, data)
            msg = data.get("message")
            content = msg.get("content") if isinstance(msg, dict) else ""
            if not isinstance(content, str):
                content = ""
            parsed_calls = _parse_ollama_tool_calls(msg.get("tool_calls") if isinstance(msg, dict) else None)
            if not parsed_calls and request.tools and content.strip():
                allowed_names = {t.name for t in request.tools}
                inline_calls = _extract_inline_ollama_tool_calls(content, allowed_names)
                if inline_calls:
                    parsed_calls = inline_calls
                    content = ""
            finish = data.get("done_reason") or ("stop" if data.get("done") else None)
            load_ms, ttft_ms, tps = _parse_ollama_timings(data)
            return InferenceResponse(
                provider_id=self.provider_id,
                model=str(data.get("model") or request.model),
                content=content,
                tool_calls=parsed_calls,
                finish_reason=finish,
                usage=_parse_ollama_usage(data),
                latency_ms=self._elapsed_ms(start),
                ttft_ms=ttft_ms,
                tokens_per_second=tps,
                load_duration_ms=load_ms,
            )

        return await self._execute_with_retry(_call)

    async def stream(self, request: InferenceRequest) -> AsyncIterator[StreamChunk]:
        self._ensure_enabled()
        payload = _build_ollama_chat_payload(request, stream=True)
        start = time.perf_counter()
        first_token_ms: float | None = None
        emitted_done = False
        try:
            async with self._acquire_client(request.timeout_seconds) as client:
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
                        _raise_if_ollama_error(self.provider_id, event)
                        msg = event.get("message")
                        delta = msg.get("content", "") if isinstance(msg, dict) else ""
                        if not isinstance(delta, str):
                            delta = ""
                        chunk_calls = _parse_ollama_tool_calls(
                            msg.get("tool_calls") if isinstance(msg, dict) else None
                        )
                        if (delta or chunk_calls) and first_token_ms is None:
                            first_token_ms = self._elapsed_ms(start)
                        done = bool(event.get("done", False))
                        usage = _parse_ollama_usage(event) if done else None
                        finish_reason = event.get("done_reason") if done else None
                        load_ms: float | None = None
                        ttft_ms: float | None = None
                        tps: float | None = None
                        if done:
                            emitted_done = True
                            load_ms, calc_ttft, tps = _parse_ollama_timings(event)
                            ttft_ms = first_token_ms if first_token_ms is not None else calc_ttft
                            if tps is None and usage and usage.completion_tokens:
                                gen_s = max(0.001, (time.perf_counter() - start))
                                tps = round(usage.completion_tokens / gen_s, 2)
                        yield StreamChunk(
                            provider_id=self.provider_id,
                            model=str(event.get("model") or request.model),
                            delta=delta,
                            done=done,
                            finish_reason=finish_reason,
                            usage=usage,
                            tool_calls=chunk_calls,
                            ttft_ms=ttft_ms,
                            tokens_per_second=tps,
                            load_duration_ms=load_ms,
                        )
                    if not emitted_done:
                        yield StreamChunk(
                            provider_id=self.provider_id,
                            model=request.model,
                            delta="",
                            done=True,
                            ttft_ms=first_token_ms,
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
