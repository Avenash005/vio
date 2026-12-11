import { QueryClientProvider } from "@tanstack/react-query";
import { render, screen } from "@testing-library/react";
import userEvent from "@testing-library/user-event";
import { MemoryRouter } from "react-router-dom";
import { beforeEach, describe, expect, it, vi } from "vitest";
import { AppRoutes, createAppQueryClient } from "../App";
import { useAppStore } from "../stores/appStore";

describe("Multi-AI Command Space UI", () => {
  beforeEach(() => {
    useAppStore.setState({
      sidebarOpen: false,
      apiBaseUrl: "",
      demoMode: false,
      sseState: "connected",
      activeProjectId: "proj-default",
      activeConversationId: "conv-default",
    });
  });

  it("renders shared chat, projects/conversations, live model assignment, and sends instructions", async () => {
    const user = userEvent.setup();
    const fetchMock = vi.fn(async (input: RequestInfo | URL, init?: RequestInit) => {
      const url = String(input);
      const method = init?.method ?? "GET";

      if (url.includes("/api/v1/command/projects")) {
        return new Response(
          JSON.stringify({
            count: 1,
            projects: [
              {
                id: "proj-default",
                name: "Violet Workspace",
                description: "Primary workspace",
                repo_path: ".",
                context_id: "ctx-proj-default",
                created_at_utc: "2026-12-05T12:00:00Z",
                updated_at_utc: "2026-12-05T12:00:00Z",
              },
            ],
          }),
          { status: 200 }
        );
      }
      if (url.endsWith("/api/v1/command/conversations?project_id=proj-default")) {
        return new Response(
          JSON.stringify({
            count: 1,
            conversations: [
              {
                id: "conv-default",
                project_id: "proj-default",
                title: "Main Command Space",
                created_at_utc: "2026-12-05T12:00:00Z",
                updated_at_utc: "2026-12-05T12:00:00Z",
              },
            ],
          }),
          { status: 200 }
        );
      }
      if (url.endsWith("/api/v1/command/conversations/conv-default/messages") && method === "POST") {
        return new Response(
          JSON.stringify({
            user_message: {
              id: "cmsg-2",
              conversation_id: "conv-default",
              project_id: "proj-default",
              sender_type: "user",
              sender_id: "user",
              sender_name: "User",
              model_id: null,
              provider_id: null,
              message_kind: "instruction",
              content: "Build auth API",
              task_id: null,
              metadata: {},
              created_at_utc: "2026-12-05T12:01:00Z",
            },
            coordinator_message: null,
            created_tasks: [],
          }),
          { status: 201 }
        );
      }
      if (url.endsWith("/api/v1/command/conversations/conv-default")) {
        return new Response(
          JSON.stringify({
            project: {
              id: "proj-default",
              name: "Violet Workspace",
              description: "",
              repo_path: ".",
              context_id: "ctx-proj-default",
              created_at_utc: "2026-12-05T12:00:00Z",
              updated_at_utc: "2026-12-05T12:00:00Z",
            },
            conversation: {
              id: "conv-default",
              project_id: "proj-default",
              title: "Main Command Space",
              created_at_utc: "2026-12-05T12:00:00Z",
              updated_at_utc: "2026-12-05T12:00:00Z",
            },
            messages: [
              {
                id: "cmsg-1",
                conversation_id: "conv-default",
                project_id: "proj-default",
                sender_type: "coordinator",
                sender_id: "chief_architect",
                sender_name: "Chief AI Coordinator",
                model_id: "cloud-openai-reasoning",
                provider_id: "openai",
                message_kind: "plan",
                content: "Decomposed task for Backend Engineer.",
                task_id: null,
                metadata: {},
                created_at_utc: "2026-12-05T12:00:00Z",
              },
            ],
            tasks: [],
          }),
          { status: 200 }
        );
      }
      if (url.endsWith("/api/v1/agents/backend_engineer/model") && method === "PUT") {
        return new Response(
          JSON.stringify({
            agent_id: "backend_engineer",
            name: "Backend Engineer",
            role: "backend_development",
            state: "idle",
            current_task_id: null,
            assigned_model_id: "cloud-anthropic-coding",
            assigned_provider_id: "anthropic",
            tasks_completed: 0,
            tasks_failed: 0,
            last_activity_utc: "2026-12-05T12:02:00Z",
          }),
          { status: 200 }
        );
      }
      if (url.endsWith("/api/v1/agents")) {
        return new Response(
          JSON.stringify({
            count: 2,
            agents: [
              {
                id: "chief_architect",
                name: "Chief Architect",
                role: "architecture_and_planning",
                description: "Plans",
                responsibilities: [],
                capabilities: ["reasoning"],
                preferred_tier: "reasoning",
                model_profile_id: null,
                permissions: ["repo:read"],
                approval_required_for: [],
                system_prompt: "prompt",
              },
              {
                id: "backend_engineer",
                name: "Backend Engineer",
                role: "backend_development",
                description: "APIs",
                responsibilities: [],
                capabilities: ["coding"],
                preferred_tier: "coding",
                model_profile_id: null,
                permissions: ["repo:read"],
                approval_required_for: [],
                system_prompt: "prompt",
              },
            ],
          }),
          { status: 200 }
        );
      }
      if (url.endsWith("/api/v1/agents/status")) {
        return new Response(
          JSON.stringify({
            count: 2,
            active_slots: 0,
            max_concurrent_slots: 5,
            agents: [
              {
                agent_id: "chief_architect",
                name: "Chief Architect",
                role: "architecture_and_planning",
                state: "idle",
                current_task_id: null,
                assigned_model_id: null,
                assigned_provider_id: null,
                tasks_completed: 0,
                tasks_failed: 0,
                last_activity_utc: null,
              },
              {
                agent_id: "backend_engineer",
                name: "Backend Engineer",
                role: "backend_development",
                state: "idle",
                current_task_id: null,
                assigned_model_id: null,
                assigned_provider_id: null,
                tasks_completed: 0,
                tasks_failed: 0,
                last_activity_utc: null,
              },
            ],
          }),
          { status: 200 }
        );
      }
      if (url.includes("/api/v1/models/providers/health")) {
        return new Response(
          JSON.stringify({
            count: 1,
            healthy_count: 1,
            providers: [
              {
                provider_id: "anthropic",
                name: "Anthropic",
                kind: "cloud",
                healthy: true,
                status: "healthy",
                latency_ms: 42,
                error: null,
                checked_at_utc: "2026-12-05T12:00:00Z",
              },
            ],
          }),
          { status: 200 }
        );
      }
      if (url.includes("/api/v1/models?probe_ollama")) {
        return new Response(
          JSON.stringify({
            count: 1,
            ollama_connected: false,
            discovered_ollama_models: [],
            models: [
              {
                id: "cloud-anthropic-coding",
                provider_id: "anthropic",
                model_name: "claude-sonnet-4-5",
                display_name: "Claude Sonnet 4.5",
                tier: "reasoning",
                capabilities: ["coding", "reasoning"],
                context_window: 200000,
                estimated_vram_mb: null,
                cost_tier: "paid_cloud",
                latency_tier: "balanced",
                enabled: true,
                available: true,
                availability_reason: "Configured",
              },
            ],
          }),
          { status: 200 }
        );
      }
      if (url.includes("/api/v1/health")) {
        return new Response(
          JSON.stringify({
            status: "ok",
            service: "Violet Orchestrator",
            organization: "Violet Star",
            version: "0.7.0",
            phase: 12,
            environment: "development",
            timestamp_utc: "2026-12-05T12:00:00Z",
            agents_registered: 9,
            providers_registered: 5,
            models_configured: 6,
          }),
          { status: 200 }
        );
      }
      if (url.includes("/api/v1/orchestrator/status")) {
        return new Response(
          JSON.stringify({
            engine_running: true,
            slots: { max_concurrent_slots: 5, active_slots: 0, runtime_engine_status: "running" },
            slot_details: [],
            task_counts_by_state: {},
            total_tasks: 0,
            active_worktrees: 0,
          }),
          { status: 200 }
        );
      }
      return new Response(JSON.stringify({}), { status: 200 });
    });

    vi.stubGlobal("fetch", fetchMock);

    const qc = createAppQueryClient();
    render(
      <QueryClientProvider client={qc}>
        <MemoryRouter initialEntries={["/"]}>
          <AppRoutes />
        </MemoryRouter>
      </QueryClientProvider>
    );

    expect(await screen.findByRole("heading", { name: "Multi-AI Command Space" })).toBeInTheDocument();
    expect(await screen.findByText("Decomposed task for Backend Engineer.")).toBeInTheDocument();
    expect(screen.getByText(/cloud-openai-reasoning/)).toBeInTheDocument();

    // Change Backend Engineer's model assignment live without restart
    const modelSelect = await screen.findByLabelText("Model for Backend Engineer");
    await user.selectOptions(modelSelect, "cloud-anthropic-coding");
    expect(fetchMock).toHaveBeenCalledWith(
      "/api/v1/agents/backend_engineer/model",
      expect.objectContaining({ method: "PUT" })
    );

    // Send instruction to Chief AI Coordinator
    const composer = screen.getByPlaceholderText("Instruct Chief AI Coordinator or a specific agent...");
    await user.type(composer, "Build auth API");
    await user.click(screen.getByRole("button", { name: "Send" }));

    expect(fetchMock).toHaveBeenCalledWith(
      "/api/v1/command/conversations/conv-default/messages",
      expect.objectContaining({ method: "POST" })
    );
  });
});
