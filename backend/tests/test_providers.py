"""Unit tests for all five AI provider adapters, streaming, retries, and secret redaction."""

from __future__ import annotations

import json
from collections.abc import Callable

import httpx
import pytest

from app.core.config import CredentialResolver, EnvSettings
from app.models.errors import (
    ProviderAuthError,
    ProviderResponseError,
    ProviderTimeoutError,
    ProviderUnavailableError,
)
from app.models.providers import (
    AnthropicProvider,
    GeminiProvider,
    OllamaProvider,
    OpenAIProvider,
    OpenRouterProvider,
)
from app.models.schemas import ChatMessage, InferenceRequest, ProviderConfig


def _resolver_with_keys(**kwargs: str) -> CredentialResolver:
    env = EnvSettings(_env_file=None, **kwargs)
    return CredentialResolver(env)


def _sample_request(model: str) -> InferenceRequest:
    return InferenceRequest(
        model=model,
        messages=[
            ChatMessage(role="system", content="You are concise."),
            ChatMessage(role="user", content="Say hello."),
        ],
        temperature=0.1,
        max_tokens=128,
    )


async def test_ollama_provider_health_discover_generate_and_stream() -> None:
    def handler(request: httpx.Request) -> httpx.Response:
        if request.url.path == "/api/tags":
            return httpx.Response(
                200,
                json={
                    "models": [
                        {
                            "name": "qwen2.5-coder:7b",
                            "size": 4_500_000_000,
                            "details": {"parameter_size": "7.6B", "quantization_level": "Q4_K_M"},
                        }
                    ]
                },
            )
        if request.url.path == "/api/version":
            return httpx.Response(200, json={"version": "0.40.16"})
        if request.url.path == "/api/chat":
            body = json.loads(request.content.decode("utf-8"))
            if body.get("stream"):
                ndjson = "\n".join(
                    [
                        json.dumps({"model": "qwen2.5-coder:7b", "message": {"content": "Hello "}, "done": False}),
                        json.dumps(
                            {
                                "model": "qwen2.5-coder:7b",
                                "message": {"content": "world"},
                                "done": True,
                                "done_reason": "stop",
                                "prompt_eval_count": 10,
                                "eval_count": 5,
                            }
                        ),
                    ]
                )
                return httpx.Response(200, text=ndjson)
            return httpx.Response(
                200,
                json={
                    "model": "qwen2.5-coder:7b",
                    "message": {"role": "assistant", "content": "Hello from Ollama"},
                    "done": True,
                    "done_reason": "stop",
                    "prompt_eval_count": 12,
                    "eval_count": 6,
                },
            )
        return httpx.Response(404)

    provider = OllamaProvider(
        config=ProviderConfig(
            id="ollama",
            name="Ollama",
            kind="local",
            base_url="http://127.0.0.1:11434",
            supports_discovery=True,
        ),
        credential_resolver=_resolver_with_keys(),
        retry_base_delay=0.0,
        transport=httpx.MockTransport(handler),
    )

    health = await provider.health_check()
    assert health.healthy is True
    assert health.status == "healthy"

    discovered = await provider.discover_models()
    assert len(discovered) == 1
    assert discovered[0].model_name == "qwen2.5-coder:7b"

    resp = await provider.generate(_sample_request("qwen2.5-coder:7b"))
    assert resp.provider_id == "ollama"
    assert resp.content == "Hello from Ollama"
    assert resp.usage.total_tokens == 18

    chunks = [c async for c in provider.stream(_sample_request("qwen2.5-coder:7b"))]
    assert "".join(c.delta for c in chunks) == "Hello world"
    assert chunks[-1].done is True
    assert chunks[-1].usage is not None
    assert chunks[-1].usage.total_tokens == 15


async def test_openai_and_openrouter_providers() -> None:
    def make_handler(expected_prefix: str) -> Callable[[httpx.Request], httpx.Response]:
        def handler(request: httpx.Request) -> httpx.Response:
            assert request.headers["authorization"] == f"Bearer {expected_prefix}"
            if request.url.path.endswith("/models"):
                return httpx.Response(200, json={"data": [{"id": "gpt-4o", "context_length": 128000}]})
            if request.url.path.endswith("/chat/completions"):
                body = json.loads(request.content.decode("utf-8"))
                if body.get("stream"):
                    sse = "\n\n".join(
                        [
                            'data: {"model":"gpt-4o","choices":[{"delta":{"content":"Hi "},"finish_reason":null}]}',
                            'data: {"model":"gpt-4o","choices":[{"delta":{"content":"there"},"finish_reason":"stop"}],"usage":{"prompt_tokens":8,"completion_tokens":2,"total_tokens":10}}',
                            "data: [DONE]",
                        ]
                    )
                    return httpx.Response(200, text=sse)
                return httpx.Response(
                    200,
                    json={
                        "model": body["model"],
                        "choices": [{"message": {"content": "OpenAI reply"}, "finish_reason": "stop"}],
                        "usage": {"prompt_tokens": 9, "completion_tokens": 4, "total_tokens": 13},
                    },
                )
            return httpx.Response(404)

        return handler

    openai_provider = OpenAIProvider(
        config=ProviderConfig(
            id="openai",
            name="OpenAI",
            kind="cloud",
            base_url="https://api.openai.com/v1",
            requires_api_key=True,
            api_key_env="OPENAI_API_KEY",
            supports_discovery=True,
        ),
        credential_resolver=_resolver_with_keys(openai_api_key="sk-openai-secret-123"),
        retry_base_delay=0.0,
        transport=httpx.MockTransport(make_handler("sk-openai-secret-123")),
    )
    assert (await openai_provider.health_check()).healthy is True
    assert (await openai_provider.discover_models())[0].model_name == "gpt-4o"
    gen = await openai_provider.generate(_sample_request("gpt-4o"))
    assert gen.content == "OpenAI reply"
    assert gen.usage.total_tokens == 13
    stream_chunks = [c async for c in openai_provider.stream(_sample_request("gpt-4o"))]
    assert "".join(c.delta for c in stream_chunks) == "Hi there"
    assert stream_chunks[-1].done is True

    openrouter_provider = OpenRouterProvider(
        config=ProviderConfig(
            id="openrouter",
            name="OpenRouter",
            kind="cloud",
            base_url="https://openrouter.ai/api/v1",
            requires_api_key=True,
            api_key_env="OPENROUTER_API_KEY",
            supports_discovery=True,
        ),
        credential_resolver=_resolver_with_keys(openrouter_api_key="sk-or-secret-456"),
        retry_base_delay=0.0,
        transport=httpx.MockTransport(make_handler("sk-or-secret-456")),
    )
    or_gen = await openrouter_provider.generate(_sample_request("openrouter/auto"))
    assert or_gen.provider_id == "openrouter"
    assert or_gen.content == "OpenAI reply"


async def test_anthropic_provider_generate_and_stream() -> None:
    def handler(request: httpx.Request) -> httpx.Response:
        assert request.headers["x-api-key"] == "sk-ant-secret-789"
        if request.url.path == "/v1/models":
            return httpx.Response(200, json={"data": [{"id": "claude-sonnet-4-5"}]})
        if request.url.path == "/v1/messages":
            body = json.loads(request.content.decode("utf-8"))
            assert body["system"] == "You are concise."
            if body.get("stream"):
                sse = "\n\n".join(
                    [
                        'data: {"type":"message_start","message":{"usage":{"input_tokens":11}}}',
                        'data: {"type":"content_block_delta","delta":{"type":"text_delta","text":"Claude "}}',
                        'data: {"type":"content_block_delta","delta":{"type":"text_delta","text":"streams"}}',
                        'data: {"type":"message_delta","delta":{"stop_reason":"end_turn"},"usage":{"output_tokens":3}}',
                        'data: {"type":"message_stop"}',
                    ]
                )
                return httpx.Response(200, text=sse)
            return httpx.Response(
                200,
                json={
                    "model": "claude-sonnet-4-5",
                    "content": [{"type": "text", "text": "Anthropic reply"}],
                    "stop_reason": "end_turn",
                    "usage": {"input_tokens": 14, "output_tokens": 6},
                },
            )
        return httpx.Response(404)

    provider = AnthropicProvider(
        config=ProviderConfig(
            id="anthropic",
            name="Anthropic",
            kind="cloud",
            base_url="https://api.anthropic.com",
            requires_api_key=True,
            api_key_env="ANTHROPIC_API_KEY",
            supports_discovery=False,
        ),
        credential_resolver=_resolver_with_keys(anthropic_api_key="sk-ant-secret-789"),
        retry_base_delay=0.0,
        transport=httpx.MockTransport(handler),
    )

    assert (await provider.health_check()).healthy is True
    assert await provider.discover_models() == []
    resp = await provider.generate(_sample_request("claude-sonnet-4-5"))
    assert resp.content == "Anthropic reply"
    assert resp.usage.total_tokens == 20

    chunks = [c async for c in provider.stream(_sample_request("claude-sonnet-4-5"))]
    assert "".join(c.delta for c in chunks) == "Claude streams"
    assert chunks[-1].done is True
    assert chunks[-1].usage is not None
    assert chunks[-1].usage.total_tokens == 14


async def test_gemini_provider_discover_generate_and_stream() -> None:
    captured_requests: list[dict[str, object]] = []

    def handler(request: httpx.Request) -> httpx.Response:
        assert request.headers["x-goog-api-key"] == "AIza-gemini-secret-key"
        assert "AIza-gemini-secret-key" not in str(request.url)
        if request.url.path == "/v1beta/models":
            return httpx.Response(
                200,
                json={
                    "models": [
                        {
                            "name": "models/gemini-3.8-flash",
                            "displayName": "Gemini 3.8 Flash",
                            "inputTokenLimit": 1000000,
                        }
                    ]
                },
            )
        if request.url.path == "/v1beta/interactions":
            body = json.loads(request.content.decode("utf-8"))
            captured_requests.append(body)
            if body.get("stream") is True:
                sse = "\n\n".join(
                    [
                        'event: interaction.created\ndata: {"event_type":"interaction.created","interaction":{"id":"int_1","status":"in_progress"}}',
                        'event: content.delta\ndata: {"event_type":"content.delta","delta":{"type":"thought","text":"hidden"}}',
                        'event: content.delta\ndata: {"event_type":"content.delta","delta":{"type":"text","text":"Gem "}}',
                        'event: step.delta\ndata: {"event_type":"step.delta","delta":{"type":"text","text":"SSE"}}',
                        'event: interaction.complete\ndata: {"event_type":"interaction.complete","interaction":{"id":"int_1","status":"completed","usage":{"total_input_tokens":5,"total_output_tokens":2,"total_tokens":7}}}',
                    ]
                )
                return httpx.Response(200, text=sse)
            return httpx.Response(
                200,
                json={
                    "id": "int_1",
                    "status": "completed",
                    "outputs": [
                        {"type": "thought", "text": "internal thought"},
                        {"type": "text", "text": "Gemini reply"},
                    ],
                    "usage": {
                        "total_input_tokens": 7,
                        "total_output_tokens": 3,
                        "total_tokens": 10,
                    },
                },
            )
        return httpx.Response(404)

    provider = GeminiProvider(
        config=ProviderConfig(
            id="gemini",
            name="Google Gemini",
            kind="cloud",
            base_url="https://generativelanguage.googleapis.com",
            requires_api_key=True,
            api_key_env="GEMINI_API_KEY",
            supports_discovery=True,
        ),
        credential_resolver=_resolver_with_keys(gemini_api_key="AIza-gemini-secret-key"),
        retry_base_delay=0.0,
        transport=httpx.MockTransport(handler),
    )

    assert (await provider.health_check()).healthy is True
    models = await provider.discover_models()
    assert models[0].model_name == "gemini-3.8-flash"
    assert models[0].context_window == 1000000

    resp = await provider.generate(_sample_request("gemini-3.8-flash"))
    assert resp.content == "Gemini reply"
    assert resp.finish_reason == "completed"
    assert resp.usage.prompt_tokens == 7
    assert resp.usage.completion_tokens == 3
    assert resp.usage.total_tokens == 10
    assert captured_requests[0]["model"] == "gemini-3.8-flash"
    assert captured_requests[0]["input"] == "Say hello."
    assert captured_requests[0]["system_instruction"] == "You are concise."
    assert "stream" not in captured_requests[0]

    chunks = [c async for c in provider.stream(_sample_request("gemini-3.8-flash"))]
    assert "".join(c.delta for c in chunks) == "Gem SSE"
    assert chunks[-1].done is True
    assert chunks[-1].finish_reason == "completed"
    assert chunks[-1].usage is not None
    assert chunks[-1].usage.prompt_tokens == 5
    assert chunks[-1].usage.completion_tokens == 2
    assert chunks[-1].usage.total_tokens == 7
    assert captured_requests[1]["stream"] is True


async def test_gemini_interactions_multiturn_auth_and_http_errors() -> None:
    gemini_config = ProviderConfig(
        id="gemini",
        name="Google Gemini",
        kind="cloud",
        base_url="https://generativelanguage.googleapis.com",
        requires_api_key=True,
        api_key_env="GEMINI_API_KEY",
        supports_discovery=True,
    )

    # Multi-turn payload normalization
    seen_payloads: list[dict[str, object]] = []

    def multiturn_handler(request: httpx.Request) -> httpx.Response:
        assert request.url.path == "/v1beta/interactions"
        body = json.loads(request.content.decode("utf-8"))
        seen_payloads.append(body)
        return httpx.Response(
            200,
            json={
                "status": "completed",
                "outputs": [{"type": "text", "text": "Follow-up reply"}],
                "usage": {"total_input_tokens": 11, "total_output_tokens": 4, "total_tokens": 15},
            },
        )

    mt_provider = GeminiProvider(
        config=gemini_config,
        credential_resolver=_resolver_with_keys(gemini_api_key="AIza-secret"),
        retry_base_delay=0.0,
        transport=httpx.MockTransport(multiturn_handler),
    )
    mt_resp = await mt_provider.generate(
        InferenceRequest(
            model="gemini-3.8-flash",
            messages=[
                ChatMessage(role="system", content="Be precise."),
                ChatMessage(role="user", content="Hi"),
                ChatMessage(role="assistant", content="Hello"),
                ChatMessage(role="user", content="Status?"),
            ],
        )
    )
    assert mt_resp.content == "Follow-up reply"
    assert seen_payloads[0]["input"] == [
        {"type": "text", "text": "Hi"},
        {"type": "model_output", "content": [{"type": "text", "text": "Hello"}]},
        {"type": "text", "text": "Status?"},
    ]
    assert seen_payloads[0]["system_instruction"] == "Be precise."

    # Missing GEMINI_API_KEY
    unconfigured = GeminiProvider(
        config=gemini_config,
        credential_resolver=_resolver_with_keys(),
        retry_base_delay=0.0,
    )
    health = await unconfigured.health_check()
    assert health.healthy is False
    assert health.status == "unconfigured"
    with pytest.raises(ProviderAuthError):
        await unconfigured.generate(_sample_request("gemini-3.8-flash"))
    with pytest.raises(ProviderAuthError):
        async for _ in unconfigured.stream(_sample_request("gemini-3.8-flash")):
            pass

    # HTTP 401 auth failure is not retried and redacts API key
    auth_calls = 0

    def auth_fail_handler(request: httpx.Request) -> httpx.Response:
        nonlocal auth_calls
        auth_calls += 1
        return httpx.Response(401, text="Invalid key AIza-do-not-leak")

    auth_provider = GeminiProvider(
        config=gemini_config,
        credential_resolver=_resolver_with_keys(gemini_api_key="AIza-do-not-leak"),
        max_retries=2,
        retry_base_delay=0.0,
        transport=httpx.MockTransport(auth_fail_handler),
    )
    with pytest.raises(ProviderAuthError) as auth_exc:
        await auth_provider.generate(_sample_request("gemini-3.8-flash"))
    assert auth_calls == 1
    assert "AIza-do-not-leak" not in str(auth_exc.value)

    # HTTP 404 model/endpoint error raises ProviderResponseError without retry
    not_found_calls = 0

    def not_found_handler(request: httpx.Request) -> httpx.Response:
        nonlocal not_found_calls
        not_found_calls += 1
        return httpx.Response(404, json={"error": {"message": "Model not found"}})

    not_found_provider = GeminiProvider(
        config=gemini_config,
        credential_resolver=_resolver_with_keys(gemini_api_key="AIza-test"),
        max_retries=2,
        retry_base_delay=0.0,
        transport=httpx.MockTransport(not_found_handler),
    )
    with pytest.raises(ProviderResponseError):
        await not_found_provider.generate(_sample_request("gemini-3.8-flash"))
    assert not_found_calls == 1

    # Transient 503 retries and recovers
    retry_calls = 0

    def flaky_handler(request: httpx.Request) -> httpx.Response:
        nonlocal retry_calls
        retry_calls += 1
        if retry_calls < 2:
            return httpx.Response(503, text="backend busy")
        return httpx.Response(
            200,
            json={"status": "completed", "outputs": [{"type": "text", "text": "Recovered"}]},
        )

    flaky_provider = GeminiProvider(
        config=gemini_config,
        credential_resolver=_resolver_with_keys(gemini_api_key="AIza-test"),
        max_retries=2,
        retry_base_delay=0.0,
        transport=httpx.MockTransport(flaky_handler),
    )
    recovered = await flaky_provider.generate(_sample_request("gemini-3.8-flash"))
    assert retry_calls == 2
    assert recovered.content == "Recovered"

    # Stream HTTP error and SSE error event raise normalized errors without exposing secret
    def stream_http_err(request: httpx.Request) -> httpx.Response:
        return httpx.Response(403, text="Forbidden AIza-stream-secret")

    stream_auth_provider = GeminiProvider(
        config=gemini_config,
        credential_resolver=_resolver_with_keys(gemini_api_key="AIza-stream-secret"),
        retry_base_delay=0.0,
        transport=httpx.MockTransport(stream_http_err),
    )
    with pytest.raises(ProviderAuthError) as stream_auth_exc:
        async for _ in stream_auth_provider.stream(_sample_request("gemini-3.8-flash")):
            pass
    assert "AIza-stream-secret" not in str(stream_auth_exc.value)

    def stream_sse_err(request: httpx.Request) -> httpx.Response:
        return httpx.Response(
            200,
            text='event: error\ndata: {"event_type":"error","error":{"message":"Quota fail AIza-stream-secret"}}',
        )

    stream_err_provider = GeminiProvider(
        config=gemini_config,
        credential_resolver=_resolver_with_keys(gemini_api_key="AIza-stream-secret"),
        retry_base_delay=0.0,
        transport=httpx.MockTransport(stream_sse_err),
    )
    with pytest.raises(ProviderResponseError) as sse_exc:
        async for _ in stream_err_provider.stream(_sample_request("gemini-3.8-flash")):
            pass
    assert "AIza-stream-secret" not in str(sse_exc.value)

    # Stream timeout raises ProviderTimeoutError
    def stream_timeout(request: httpx.Request) -> httpx.Response:
        raise httpx.ReadTimeout("stream timed out", request=request)

    timeout_provider = GeminiProvider(
        config=gemini_config,
        credential_resolver=_resolver_with_keys(gemini_api_key="AIza-test"),
        retry_base_delay=0.0,
        transport=httpx.MockTransport(stream_timeout),
    )
    with pytest.raises(ProviderTimeoutError):
        async for _ in timeout_provider.stream(_sample_request("gemini-3.8-flash")):
            pass


async def test_retry_timeout_and_secret_redaction_behavior() -> None:
    calls = 0

    def transient_handler(request: httpx.Request) -> httpx.Response:
        nonlocal calls
        calls += 1
        if calls < 3:
            return httpx.Response(503, text="temporary overload")
        return httpx.Response(
            200,
            json={"choices": [{"message": {"content": "recovered"}, "finish_reason": "stop"}]},
        )

    provider = OpenAIProvider(
        config=ProviderConfig(
            id="openai",
            name="OpenAI",
            kind="cloud",
            base_url="https://api.openai.com/v1",
            requires_api_key=True,
            api_key_env="OPENAI_API_KEY",
        ),
        credential_resolver=_resolver_with_keys(openai_api_key="sk-never-leak-this-secret"),
        max_retries=2,
        retry_base_delay=0.0,
        transport=httpx.MockTransport(transient_handler),
    )

    resp = await provider.generate(_sample_request("gpt-4o"))
    assert calls == 3
    assert resp.content == "recovered"

    # Non-retryable 401 must fail immediately and never leak secret key
    auth_calls = 0

    def auth_fail_handler(request: httpx.Request) -> httpx.Response:
        nonlocal auth_calls
        auth_calls += 1
        return httpx.Response(401, text="Invalid key sk-never-leak-this-secret")

    auth_provider = OpenAIProvider(
        config=provider.config,
        credential_resolver=_resolver_with_keys(openai_api_key="sk-never-leak-this-secret"),
        max_retries=2,
        retry_base_delay=0.0,
        transport=httpx.MockTransport(auth_fail_handler),
    )
    with pytest.raises(ProviderAuthError) as exc_info:
        await auth_provider.generate(_sample_request("gpt-4o"))
    assert auth_calls == 1
    assert "sk-never-leak-this-secret" not in str(exc_info.value)

    # Timeout raises ProviderTimeoutError after retries
    def timeout_handler(request: httpx.Request) -> httpx.Response:
        raise httpx.ReadTimeout("simulated timeout", request=request)

    timeout_provider = OpenAIProvider(
        config=provider.config,
        credential_resolver=_resolver_with_keys(openai_api_key="sk-never-leak-this-secret"),
        max_retries=1,
        retry_base_delay=0.0,
        transport=httpx.MockTransport(timeout_handler),
    )
    with pytest.raises(ProviderTimeoutError):
        await timeout_provider.generate(_sample_request("gpt-4o"))

    # Missing key returns unconfigured health status and raises ProviderAuthError on generate
    unconfigured = OpenAIProvider(
        config=provider.config,
        credential_resolver=_resolver_with_keys(),
        retry_base_delay=0.0,
    )
    health = await unconfigured.health_check()
    assert health.healthy is False
    assert health.status == "unconfigured"

    # 400 Bad Request is not retried
    bad_calls = 0

    def bad_handler(request: httpx.Request) -> httpx.Response:
        nonlocal bad_calls
        bad_calls += 1
        return httpx.Response(400, text="bad payload")

    bad_provider = OpenAIProvider(
        config=provider.config,
        credential_resolver=_resolver_with_keys(openai_api_key="sk-test"),
        max_retries=2,
        retry_base_delay=0.0,
        transport=httpx.MockTransport(bad_handler),
    )
    with pytest.raises(ProviderResponseError):
        await bad_provider.generate(_sample_request("gpt-4o"))
    assert bad_calls == 1

    # Always-failing 503 exhausts retries and raises ProviderUnavailableError
    def down_handler(request: httpx.Request) -> httpx.Response:
        return httpx.Response(503, text="down")

    down_provider = OpenAIProvider(
        config=provider.config,
        credential_resolver=_resolver_with_keys(openai_api_key="sk-test"),
        max_retries=1,
        retry_base_delay=0.0,
        transport=httpx.MockTransport(down_handler),
    )
    with pytest.raises(ProviderUnavailableError):
        await down_provider.generate(_sample_request("gpt-4o"))
