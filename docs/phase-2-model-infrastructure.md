# Phase 2 — Model Infrastructure Architecture

## Overview

Phase 2 implements the unified multi-provider inference, discovery, streaming, retry/timeout, and hardware-aware model routing layer without coupling callers to any single provider.

## Components Implemented

1. **Unified Provider Interface (`backend/app/models/providers/base.py`)**
   - `BaseModelProvider` defines `health_check()`, `discover_models()`, `generate()`, and `stream()` over normalized `InferenceRequest`, `InferenceResponse`, and `StreamChunk` schemas.
   - Shared retry engine (`_execute_with_retry`) retries transient failures (`429`, `5xx`, timeouts, connection errors) with exponential backoff while failing fast on auth (`401`/`403`) and client (`400`) errors.
   - `_sanitize_text` strips credential values from any error strings before raising normalized `ProviderError` subclasses.

2. **Dedicated Provider Adapters (`backend/app/models/providers/`)**
   - `OllamaProvider` (`ollama.py`): Local `/api/chat` (non-streaming and NDJSON streaming), `/api/tags`, `/api/version`, proxy bypass on loopback addresses, and zero automatic model pulls.
   - `OpenAIProvider` (`openai.py`) & `OpenRouterProvider` (`openrouter.py`): Bearer auth, `/models` discovery, `/chat/completions` + SSE streaming via shared `_openai_compat.py` helpers.
   - `AnthropicProvider` (`anthropic.py`): `x-api-key` + `anthropic-version`, system-prompt separation, `/v1/messages` + SSE event parsing.
   - `GeminiProvider` (`gemini.py`): `x-goog-api-key` header auth (keeping secrets out of URLs), `/v1beta/models` discovery, `POST /v1beta/interactions` (defaulting to `gemini-3.8-flash` with `stream: true` SSE).

3. **RTX 4060 8GB VRAM-Aware Router (`backend/app/models/router.py`)**
   - `ModelRouter` evaluates real provider/Ollama availability, context window, required capabilities, cost limits (`free_local` vs `paid_cloud`), complexity (`low`, `medium`, `high`, `critical`), and GPU VRAM headroom (`target_vram_mb: 8188`, `512 MB` safety headroom, `max_simultaneous_local_large_models: 1`).
   - Returns an ordered `RoutingDecision` with primary selection and `fallback_model_ids`.

4. **Unified Execution Gateway (`backend/app/models/gateway.py`)**
   - `ModelGateway` executes `generate()` and `stream()` through `ModelRouter` or explicit `model_id`, enabling provider switching without changing caller code.
   - Tracks active local VRAM reservations across concurrent calls, falls back on retryable primary failures, and records real in-memory usage counters (`ModelUsageResponse`).
