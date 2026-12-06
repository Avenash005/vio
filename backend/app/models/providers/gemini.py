"""Google Gemini API provider adapter."""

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


DEFAULT_GEMINI_MODEL = "gemini-3-flash-preview"
INTERACTIONS_ENDPOINT = "/v1beta/interactions"


def _first_int(mapping: dict[str, Any], keys: tuple[str, ...]) -> int | None:
    for key in keys:
        value = mapping.get(key)
        if isinstance(value, int) and not isinstance(value, bool):
            return value
    return None


def _build_gemini_interactions_payload(
    request: InferenceRequest,
    *,
    stream: bool = False,
) -> dict[str, Any]:
    system_messages: list[str] = []
    steps_input: list[dict[str, Any]] = []
    unsigned_call_ids: set[str] = set()
    for msg in request.messages:
        if msg.role == "system":
            if msg.content:
                system_messages.append(msg.content)
        elif msg.role == "tool":
            if msg.tool_call_id and msg.tool_call_id in unsigned_call_ids:
                steps_input.append(
                    {
                        "type": "text",
                        "text": f"[Tool `{msg.tool_name or 'tool'}` result]: {msg.content}",
                    }
                )
            else:
                steps_input.append(
                    {
                        "type": "function_result",
                        "call_id": msg.tool_call_id or "tool_call",
                        "name": msg.tool_name or "tool",
                        "result": msg.content,
                    }
                )
        elif msg.role == "assistant" and msg.tool_calls:
            if any((not tc.thought_signature and tc.source_provider != "gemini") for tc in msg.tool_calls):
                summary_parts: list[str] = []
                if msg.content:
                    summary_parts.append(msg.content)
                for tc in msg.tool_calls:
                    unsigned_call_ids.add(tc.id)
                    summary_parts.append(
                        f"[Tool call `{tc.name}` args={json.dumps(tc.arguments)}]"
                    )
                steps_input.append(
                    {
                        "type": "model_output",
                        "content": [{"type": "text", "text": "\n".join(summary_parts)}],
                    }
                )
            else:
                if msg.content:
                    steps_input.append(
                        {
                            "type": "model_output",
                            "content": [{"type": "text", "text": msg.content}],
                        }
                    )
                for tc in msg.tool_calls:
                    steps_input.append(
                        {"type": "thought", "signature": tc.thought_signature}
                    )
                    steps_input.append(
                        {
                            "type": "function_call",
                            "id": tc.id,
                            "name": tc.name,
                            "arguments": tc.arguments,
                        }
                    )
        elif msg.role == "assistant":
            if msg.content:
                steps_input.append(
                    {
                        "type": "model_output",
                        "content": [{"type": "text", "text": msg.content}],
                    }
                )
        else:
            if msg.content:
                steps_input.append({"type": "text", "text": msg.content})

    if not steps_input and system_messages:
        input_value: str | list[dict[str, Any]] = "\n\n".join(system_messages)
        system_messages = []
    elif (
        len(steps_input) == 1
        and steps_input[0].get("type") == "text"
        and isinstance(steps_input[0].get("text"), str)
    ):
        input_value = steps_input[0]["text"]
    else:
        input_value = steps_input

    gen_config: dict[str, Any] = {"temperature": request.temperature}
    if request.max_tokens is not None:
        gen_config["max_output_tokens"] = request.max_tokens

    payload: dict[str, Any] = {
        "model": request.model or DEFAULT_GEMINI_MODEL,
        "input": input_value,
        "generation_config": gen_config,
    }
    if request.tools:
        payload["tools"] = [
            {
                "type": "function",
                "name": t.name,
                "description": t.description,
                "parameters": t.parameters or {"type": "object", "properties": {}},
            }
            for t in request.tools
        ]
    if system_messages:
        payload["system_instruction"] = "\n\n".join(system_messages)
    if stream:
        payload["stream"] = True
    return payload


def _parse_gemini_usage(raw_usage: Any) -> TokenUsage:
    if not isinstance(raw_usage, dict):
        return TokenUsage()
    prompt_tokens = _first_int(raw_usage, ("total_input_tokens", "input_tokens"))
    completion_tokens = _first_int(raw_usage, ("total_output_tokens", "output_tokens"))
    total_tokens = _first_int(raw_usage, ("total_tokens",))
    if total_tokens is None and prompt_tokens is not None and completion_tokens is not None:
        total_tokens = prompt_tokens + completion_tokens
    return TokenUsage(
        prompt_tokens=prompt_tokens,
        completion_tokens=completion_tokens,
        total_tokens=total_tokens,
    )


def _extract_error_message(payload: dict[str, Any]) -> str | None:
    err = payload.get("error")
    if isinstance(err, dict):
        msg = err.get("message") or err.get("status")
        if isinstance(msg, str) and msg:
            return msg
    elif isinstance(err, str) and err:
        return err
    return None


def _extract_interactions_output_text(outputs: Any) -> str:
    if not isinstance(outputs, list):
        return ""
    fragments: list[str] = []
    for item in outputs:
        if not isinstance(item, dict):
            continue
        if item.get("type") == "thought":
            continue
        text = item.get("text")
        if isinstance(text, str):
            fragments.append(text)
            continue
        content = item.get("content")
        if isinstance(content, str):
            fragments.append(content)
        elif isinstance(content, list):
            for part in content:
                if not isinstance(part, dict) or part.get("type") == "thought":
                    continue
                part_text = part.get("text")
                if isinstance(part_text, str):
                    fragments.append(part_text)
    return "".join(fragments)


def _extract_interactions_tool_calls(outputs: Any) -> list[ToolCallRequest]:
    if not isinstance(outputs, list):
        return []
    calls: list[ToolCallRequest] = []
    pending_signature: str | None = None

    def _parse_call(item: dict[str, Any], idx: int, sig: str | None) -> ToolCallRequest | None:
        if item.get("type") in {"function_call", "tool_call"} and isinstance(item.get("name"), str):
            raw_args = item.get("arguments")
            if isinstance(raw_args, str) and raw_args.strip():
                try:
                    raw_args = json.loads(raw_args)
                except ValueError:
                    raw_args = {}
            args = raw_args if isinstance(raw_args, dict) else {}
            call_id = item.get("id") or item.get("call_id") or f"gem_{idx + 1}"
            item_sig = item.get("thought_signature") or item.get("signature") or sig
            return ToolCallRequest(
                id=str(call_id),
                name=item["name"],
                arguments=args,
                thought_signature=str(item_sig) if isinstance(item_sig, str) and item_sig else None,
                source_provider="gemini",
            )
        return None

    for idx, item in enumerate(outputs):
        if not isinstance(item, dict):
            continue
        if item.get("type") == "thought":
            sig = item.get("signature")
            if isinstance(sig, str) and sig:
                pending_signature = sig
            continue
        parsed = _parse_call(item, idx, pending_signature)
        if parsed is not None:
            calls.append(parsed)
            pending_signature = None
            continue
        content = item.get("content")
        if isinstance(content, list):
            for p_idx, part in enumerate(content):
                if isinstance(part, dict):
                    nested = _parse_call(part, idx * 100 + p_idx, pending_signature)
                    if nested is not None:
                        calls.append(nested)
                        pending_signature = None
    return calls


def _extract_interactions_result(
    data: Any,
) -> tuple[str, str | None, TokenUsage, list[ToolCallRequest]]:
    if not isinstance(data, dict):
        return "", None, TokenUsage(), []
    outputs = data.get("outputs")
    items = outputs if isinstance(outputs, list) and outputs else data.get("steps")
    text = _extract_interactions_output_text(items)
    if not text and isinstance(data.get("output_text"), str):
        text = data["output_text"]
    tool_calls = _extract_interactions_tool_calls(items)
    status = data.get("status")
    finish_reason = (
        status
        if isinstance(status, str)
        else (data.get("finish_reason") if isinstance(data.get("finish_reason"), str) else None)
    )
    usage = _parse_gemini_usage(data.get("usage"))
    return text, finish_reason, usage, tool_calls


class GeminiProvider(BaseModelProvider):
    """Adapter for the Google Gemini Interactions and Models APIs."""

    def _headers(self, api_key: str) -> dict[str, str]:
        return {
            "x-goog-api-key": api_key,
            "Content-Type": "application/json",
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
                    response = await client.get(
                        "/v1beta/models", headers=self._headers(api_key)
                    )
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
        api_key = self._require_api_key()

        async def _list() -> list[DiscoveredModel]:
            async with self._acquire_client(timeout_seconds=10.0) as client:
                response = await client.get("/v1beta/models", headers=self._headers(api_key))
                self._raise_for_status(response, secret=api_key)
                try:
                    data = response.json()
                except ValueError as exc:
                    raise ProviderResponseError(
                        "Invalid JSON from Gemini model discovery",
                        provider_id=self.provider_id,
                    ) from exc
                raw_models = data.get("models", []) if isinstance(data, dict) else []
                discovered: list[DiscoveredModel] = []
                for item in raw_models:
                    if not isinstance(item, dict):
                        continue
                    raw_name = item.get("name")
                    if not isinstance(raw_name, str) or not raw_name.strip():
                        continue
                    model_name = raw_name.removeprefix("models/")
                    ctx = item.get("inputTokenLimit")
                    discovered.append(
                        DiscoveredModel(
                            provider_id=self.provider_id,
                            model_name=model_name,
                            display_name=(
                                item.get("displayName")
                                if isinstance(item.get("displayName"), str)
                                else model_name
                            ),
                            context_window=ctx if isinstance(ctx, int) and ctx > 0 else None,
                        )
                    )
                return discovered

        return await self._execute_with_retry(_list, secret=api_key)

    async def generate(self, request: InferenceRequest) -> InferenceResponse:
        self._ensure_enabled()
        api_key = self._require_api_key()
        model_name = request.model or DEFAULT_GEMINI_MODEL
        payload = _build_gemini_interactions_payload(request, stream=False)

        async def _call() -> InferenceResponse:
            start = time.perf_counter()
            async with self._acquire_client(request.timeout_seconds) as client:
                response = await client.post(
                    INTERACTIONS_ENDPOINT, json=payload, headers=self._headers(api_key)
                )
                self._raise_for_status(response, secret=api_key)
                try:
                    data = response.json()
                except ValueError as exc:
                    raise ProviderResponseError(
                        "Invalid JSON from Gemini Interactions API",
                        provider_id=self.provider_id,
                    ) from exc

            if not isinstance(data, dict):
                raise ProviderResponseError(
                    "Unexpected response format from Gemini Interactions API",
                    provider_id=self.provider_id,
                )

            error_msg = _extract_error_message(data)
            if error_msg or data.get("status") == "failed":
                detail = error_msg or "Gemini interaction failed"
                raise ProviderResponseError(
                    self._sanitize_text(detail, secret=api_key),
                    provider_id=self.provider_id,
                )

            text, finish_reason, usage, tool_calls = _extract_interactions_result(data)
            return InferenceResponse(
                provider_id=self.provider_id,
                model=model_name,
                content=text,
                tool_calls=tool_calls,
                finish_reason=finish_reason,
                usage=usage,
                latency_ms=self._elapsed_ms(start),
            )

        return await self._execute_with_retry(_call, secret=api_key)

    async def stream(self, request: InferenceRequest) -> AsyncIterator[StreamChunk]:
        self._ensure_enabled()
        api_key = self._require_api_key()
        model_name = request.model or DEFAULT_GEMINI_MODEL
        payload = _build_gemini_interactions_payload(request, stream=True)
        emitted_done = False
        current_sse_event: str | None = None

        try:
            async with self._acquire_client(request.timeout_seconds) as client:
                async with client.stream(
                    "POST", INTERACTIONS_ENDPOINT, json=payload, headers=self._headers(api_key)
                ) as response:
                    if response.status_code >= 400:
                        await response.aread()
                        self._raise_for_status(response, secret=api_key)

                    async for raw_line in response.aiter_lines():
                        line = raw_line.strip()
                        if not line:
                            current_sse_event = None
                            continue
                        if line.startswith("event:"):
                            current_sse_event = line[6:].strip()
                            continue
                        if not line.startswith("data:"):
                            continue

                        data_part = line[5:].strip()
                        if data_part == "[DONE]":
                            if not emitted_done:
                                emitted_done = True
                                yield StreamChunk(
                                    provider_id=self.provider_id,
                                    model=model_name,
                                    delta="",
                                    done=True,
                                )
                            break

                        try:
                            event = json.loads(data_part)
                        except ValueError:
                            continue
                        if not isinstance(event, dict):
                            continue

                        event_type = event.get("event_type") or current_sse_event or ""
                        error_msg = _extract_error_message(event)
                        if event_type == "error" or error_msg:
                            detail = error_msg or "Gemini interaction stream error"
                            raise ProviderResponseError(
                                self._sanitize_text(detail, secret=api_key),
                                provider_id=self.provider_id,
                            )

                        if event_type in {"content.delta", "step.delta"} or isinstance(
                            event.get("delta"), dict
                        ):
                            delta_obj = event.get("delta")
                            if isinstance(delta_obj, dict):
                                delta_type = delta_obj.get("type")
                                delta_text = delta_obj.get("text")
                                if delta_type in (None, "text") and isinstance(delta_text, str) and delta_text:
                                    yield StreamChunk(
                                        provider_id=self.provider_id,
                                        model=model_name,
                                        delta=delta_text,
                                        done=False,
                                    )
                            continue

                        if event_type in {"interaction.complete", "interaction.completed"}:
                            interaction = (
                                event.get("interaction")
                                if isinstance(event.get("interaction"), dict)
                                else event
                            )
                            if interaction.get("status") == "failed":
                                detail = (
                                    _extract_error_message(interaction)
                                    or "Gemini interaction failed"
                                )
                                raise ProviderResponseError(
                                    self._sanitize_text(detail, secret=api_key),
                                    provider_id=self.provider_id,
                                )
                            raw_usage = interaction.get("usage") or event.get("usage")
                            usage = (
                                _parse_gemini_usage(raw_usage)
                                if isinstance(raw_usage, dict)
                                else None
                            )
                            status = interaction.get("status")
                            finish_reason = (
                                status if isinstance(status, str) else "completed"
                            )
                            emitted_done = True
                            yield StreamChunk(
                                provider_id=self.provider_id,
                                model=model_name,
                                delta="",
                                done=True,
                                finish_reason=finish_reason,
                                usage=usage,
                            )
            if not emitted_done:
                yield StreamChunk(
                    provider_id=self.provider_id,
                    model=model_name,
                    delta="",
                    done=True,
                )
        except ProviderError:
            raise
        except httpx.TimeoutException as exc:
            raise ProviderTimeoutError(
                self._sanitize_text(f"Gemini stream timed out: {exc}", secret=api_key),
                provider_id=self.provider_id,
            ) from exc
        except httpx.RequestError as exc:
            raise ProviderUnavailableError(
                self._sanitize_text(f"Gemini stream connection failed: {exc}", secret=api_key),
                provider_id=self.provider_id,
            ) from exc
