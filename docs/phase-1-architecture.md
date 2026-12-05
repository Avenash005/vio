# Phase 1 — Foundation Architecture

## Overview

Phase 1 establishes the backend foundation, declarative YAML configuration layer, specialized agent registry, model/provider registry, read-only Ollama connectivity probe, host hardware telemetry, and automated test suite.

## Architectural Decisions

1. **Configuration Separation (`config/*.yaml` + `backend/app/core/config.py`)**
   - Platform defaults, orchestrator slot limits, hardware budgets, and security approval gates live in `config/settings.yaml`.
   - The 9 specialized agent roles, capabilities, least-privilege permissions, and system prompts live in `config/agents.yaml`.
   - Model providers and model profiles live in `config/models.yaml`—no model names are hardcoded in orchestrator code.
   - Environment overrides and credentials are validated via `pydantic-settings` (`EnvSettings`), using `SecretStr` so secrets are never serialized into API responses or logs.

2. **Hardware-Aware Local Inference Policy**
   - Configured for an 8GB VRAM laptop GPU (`target_vram_mb: 8188`, `max_simultaneous_local_large_models: 1`).
   - Host telemetry (`backend/app/core/system_info.py`) uses `psutil` and `nvidia-smi` to report real CPU, RAM, and GPU VRAM availability with safe fallbacks.

3. **Dependency Injection & Testability (`backend/app/main.py`)**
   - `create_app(...)` constructs and stores `AppSettings`, `AgentRegistry`, `ModelRegistry`, and `OllamaClient` on `app.state`.
   - API routes resolve dependencies from `app.state`, allowing unit and integration tests to inject isolated settings and `httpx.MockTransport` clients without touching external networks.

4. **Security & Approval Boundaries in Phase 1**
   - `SecretRedactionFilter` scrubs common token patterns from application logs.
   - Provider status endpoints only report `api_key_configured: bool`, never secret strings.
   - GitHub write operations are disabled (`github_write_enabled: false`), and Ollama model pulls are gated behind approval (`require_approval_for_pull: true`) and unimplemented in Phase 1.

## Phase Roadmap Status

- **Phase 1 (Foundation):** Implemented & tested.
- **Phase 2 (Model Infrastructure):** Planned — provider adapters, dynamic model router, streaming inference.
- **Phase 3 (Agent Engine):** Planned — execution runtime, 5-slot concurrent scheduler, git worktree isolation, inter-agent messaging.
- **Phases 4–8:** Planned (Tools/MCP, GitHub engine, React dashboard, Autonomous engineering, Hardening).
