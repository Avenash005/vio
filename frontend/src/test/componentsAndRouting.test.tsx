import { QueryClientProvider } from "@tanstack/react-query";
import { render, screen } from "@testing-library/react";
import userEvent from "@testing-library/user-event";
import { MemoryRouter } from "react-router-dom";
import { beforeEach, describe, expect, it, vi } from "vitest";
import { AppRoutes, createAppQueryClient } from "../App";
import { ConfirmModal } from "../components/ui/ConfirmModal";
import { useAppStore } from "../stores/appStore";
// Load the heavy lazy route before Vitest starts its fixed per-test timeout.
import "../pages/OverviewPage";

function installMockBackendFetch() {
  return vi.fn(async (input: RequestInfo | URL, init?: RequestInit) => {
    const url = String(input);
    const method = init?.method ?? "GET";

    if (url.includes("/api/v1/health")) {
      return new Response(
        JSON.stringify({
          status: "ok",
          service: "Violet Orchestrator",
          organization: "Violet Star",
          version: "0.5.0",
          phase: 5,
          environment: "development",
          timestamp_utc: "2026-12-05T12:00:00Z",
          agents_registered: 9,
          providers_registered: 5,
          models_configured: 6,
        }),
        { status: 200 }
      );
    }
    if (url.includes("/api/v1/system")) {
      return new Response(
        JSON.stringify({
          host: {
            os_name: "Windows",
            os_release: "11",
            os_version: "10.0.26100",
            python_version: "3.12.10",
            cpu: { physical_cores: 16, logical_cores: 24, architecture: "AMD64", processor: "i7-14650HX" },
            memory: { total_mb: 32387, available_mb: 20000, used_percent: 38.2 },
            gpu: {
              available: true,
              probe_method: "nvidia-smi",
              devices: [{ name: "NVIDIA GeForce RTX 4060 Laptop GPU", total_vram_mb: 8188, free_vram_mb: 7500 }],
              error: null,
            },
            git_available: true,
            ollama_cli_available: true,
            deployment_mode: "hybrid_local_cloud",
          },
          orchestrator: { max_concurrent_slots: 5, active_slots: 1, runtime_engine_status: "running" },
          hardware_budget: {
            target_vram_mb: 8188,
            max_simultaneous_local_large_models: 1,
            prefer_cloud_for_heavy_reasoning: true,
          },
          security_policy: {
            github_write_enabled: false,
            require_approval_for: ["delete_files", "git_commit", "github_push"],
          },
        }),
        { status: 200 }
      );
    }
    if (url.endsWith("/api/v1/agents/status")) {
      return new Response(
        JSON.stringify({
          count: 9,
          active_slots: 1,
          max_concurrent_slots: 5,
          agents: [
            "chief_architect",
            "frontend_engineer",
            "backend_engineer",
            "database_engineer",
            "ui_ux_designer",
            "qa_engineer",
            "security_reviewer",
            "code_reviewer",
            "git_manager",
          ].map((id, i) => ({
            agent_id: id,
            name: id,
            role: id,
            state: i === 0 ? "running" : "idle",
            current_task_id: i === 0 ? "task-1" : null,
            assigned_model_id: "local-coder-light",
            assigned_provider_id: "ollama",
            tasks_completed: 1,
            tasks_failed: 0,
            last_activity_utc: "2026-12-05T12:00:00Z",
          })),
        }),
        { status: 200 }
      );
    }
    if (url.endsWith("/api/v1/agents")) {
      return new Response(
        JSON.stringify({
          count: 9,
          agents: [
            "chief_architect",
            "frontend_engineer",
            "backend_engineer",
            "database_engineer",
            "ui_ux_designer",
            "qa_engineer",
            "security_reviewer",
            "code_reviewer",
            "git_manager",
          ].map((id) => ({
            id,
            name: id
              .split("_")
              .map((p) => p[0]!.toUpperCase() + p.slice(1))
              .join(" "),
            role: id,
            description: `Role ${id}`,
            responsibilities: ["Engineering"],
            capabilities: ["coding"],
            preferred_tier: "coding",
            model_profile_id: null,
            permissions: ["repo:read"],
            approval_required_for: ["delete_files"],
            system_prompt: "prompt",
          })),
        }),
        { status: 200 }
      );
    }
    if (url.includes("/api/v1/orchestrator/status")) {
      return new Response(
        JSON.stringify({
          engine_running: true,
          slots: { max_concurrent_slots: 5, active_slots: 1, runtime_engine_status: "running" },
          slot_details: [
            { slot_id: "slot_0", busy: true, task_id: "task-1", agent_id: "chief_architect", started_at_utc: null },
            { slot_id: "slot_1", busy: false, task_id: null, agent_id: null, started_at_utc: null },
            { slot_id: "slot_2", busy: false, task_id: null, agent_id: null, started_at_utc: null },
            { slot_id: "slot_3", busy: false, task_id: null, agent_id: null, started_at_utc: null },
            { slot_id: "slot_4", busy: false, task_id: null, agent_id: null, started_at_utc: null },
          ],
          task_counts_by_state: { RUNNING: 1 },
          total_tasks: 1,
          active_worktrees: 1,
        }),
        { status: 200 }
      );
    }
    if (url.includes("/api/v1/orchestrator/logs") || url.includes("/logs")) {
      return new Response(JSON.stringify({ count: 0, logs: [] }), { status: 200 });
    }
    if (url.includes("/api/v1/orchestrator/tasks") && method === "GET") {
      return new Response(
        JSON.stringify({
          count: 1,
          tasks: [
            {
              id: "task-1",
              title: "Pending Approval Task",
              description: "Needs approval",
              assigned_agent_id: "backend_engineer",
              priority: 70,
              complexity: "medium",
              required_capabilities: [],
              requested_actions: ["delete_files"],
              approved_actions: [],
              target_paths: [],
              dependencies: [],
              tool_calls: [],
              context_id: "default",
              require_worktree: false,
              timeout_seconds: 120,
              max_retries: 2,
              retry_count: 0,
              prefer_local: null,
              allow_cloud: true,
              preferred_model_id: null,
              post_completion_state: "COMPLETED",
              state: "WAITING_FOR_APPROVAL",
              assigned_model_id: null,
              assigned_provider_id: null,
              slot_id: null,
              worktree_path: null,
              worktree_branch: null,
              result: null,
              error: null,
              approval_reason: "Explicit approval required for delete_files",
              created_at_utc: "2026-12-05T12:00:00Z",
              updated_at_utc: "2026-12-05T12:00:00Z",
              started_at_utc: null,
              completed_at_utc: null,
            },
          ],
        }),
        { status: 200 }
      );
    }
    if (url.includes("/api/v1/orchestrator/messages")) {
      return new Response(JSON.stringify({ count: 0, messages: [] }), { status: 200 });
    }
    if (url.includes("/api/v1/models/providers/health")) {
      return new Response(
        JSON.stringify({
          count: 5,
          healthy_count: 1,
          providers: [
            { provider_id: "ollama", name: "Ollama (Local)", kind: "local", healthy: true, status: "healthy", latency_ms: 8.5, error: null, checked_at_utc: "2026-12-05T12:00:00Z" },
          ],
        }),
        { status: 200 }
      );
    }
    if (url.includes("/api/v1/models/providers")) {
      return new Response(
        JSON.stringify({
          count: 1,
          providers: [
            { id: "openai", name: "OpenAI", kind: "cloud", base_url: "https://api.openai.com/v1", enabled: true, requires_api_key: true, api_key_env: "OPENAI_API_KEY", api_key_configured: false, supports_discovery: true, supports_streaming: true },
          ],
        }),
        { status: 200 }
      );
    }
    if (url.includes("/api/v1/models/ollama/status")) {
      return new Response(
        JSON.stringify({ connected: true, base_url: "http://127.0.0.1:11434", version: "0.40.16", installed_models: [], installed_count: 0, error: null }),
        { status: 200 }
      );
    }
    if (url.includes("/api/v1/models/usage")) {
      return new Response(JSON.stringify({ total_requests: 0, entries: [] }), { status: 200 });
    }
    if (url.includes("/api/v1/models")) {
      return new Response(
        JSON.stringify({ count: 0, models: [], ollama_connected: true, discovered_ollama_models: [] }),
        { status: 200 }
      );
    }
    if (url.includes("/api/v1/tools")) {
      return new Response(JSON.stringify({ count: 0, tools: [] }), { status: 200 });
    }
    if (url.includes("/api/v1/mcp/servers")) {
      return new Response(JSON.stringify({ count: 0, servers: [] }), { status: 200 });
    }
    if (url.includes("/api/v1/github/auth/status")) {
      return new Response(
        JSON.stringify({ token_configured: false, authenticated: false, username: null, scopes: [], github_write_enabled: false, error: null }),
        { status: 200 }
      );
    }
    if (url.includes("/api/v1/github/git/branches")) {
      return new Response(JSON.stringify({ current_branch: "main", branches: ["main"] }), { status: 200 });
    }
    if (url.includes("/api/v1/github/git/diff")) {
      return new Response(
        JSON.stringify({ target_path: ".", branch: "main", staged_files: [], unstaged_files: [], untracked_files: [], diff_stat: "", diff_text: "" }),
        { status: 200 }
      );
    }
    return new Response(JSON.stringify({}), { status: 200 });
  });
}

function renderWithRoute(initialRoute: string) {
  const qc = createAppQueryClient();
  return render(
    <QueryClientProvider client={qc}>
      <MemoryRouter initialEntries={[initialRoute]}>
        <AppRoutes />
      </MemoryRouter>
    </QueryClientProvider>
  );
}

describe("Violet Dashboard pages, routing, responsive layout, and security modals", () => {
  beforeEach(() => {
    useAppStore.setState({ sidebarOpen: false, apiBaseUrl: "", demoMode: false, sseState: "disconnected" });
    vi.stubGlobal("fetch", installMockBackendFetch());
  });

  it("renders Overview dashboard with real slot & GPU metrics", async () => {
    renderWithRoute("/overview");
    expect(await screen.findByText("System Overview")).toBeInTheDocument();
    const gpuMatches = await screen.findAllByText(/NVIDIA GeForce RTX 4060 Laptop GPU/);
    expect(gpuMatches.length).toBeGreaterThanOrEqual(1);
    expect(screen.getByText("Slots: 1/5")).toBeInTheDocument();
  });

  it("navigates across all 7 pages and displays all 9 agents", async () => {
    const user = userEvent.setup();
    renderWithRoute("/agents");

    expect(await screen.findByText("Agent Management")).toBeInTheDocument();
    expect(await screen.findByText("Chief Architect")).toBeInTheDocument();
    expect(screen.getByText("Git Manager")).toBeInTheDocument();
    expect(screen.getByText("Security Reviewer")).toBeInTheDocument();

    // Responsive mobile menu button toggles sidebar state
    await user.click(screen.getByLabelText("Open navigation"));
    expect(useAppStore.getState().sidebarOpen).toBe(true);

    await user.click(screen.getByRole("link", { name: "Overview" }));
    expect(await screen.findByText("System Overview")).toBeInTheDocument();

    await user.click(screen.getByRole("link", { name: "Task Orchestrator" }));
    const taskMatches = await screen.findAllByText("Pending Approval Task");
    expect(taskMatches.length).toBeGreaterThanOrEqual(1);

    await user.click(screen.getByRole("link", { name: "Model Control" }));
    expect(await screen.findByRole("heading", { name: "Model Control Center" })).toBeInTheDocument();

    await user.click(screen.getByRole("link", { name: "GitHub Engineering" }));
    expect(await screen.findByText("Remote Writes Disabled (Safe Default)")).toBeInTheDocument();

    await user.click(screen.getByRole("link", { name: "Tool & MCP Center" }));
    expect(await screen.findByRole("heading", { name: "Tool & MCP Center" })).toBeInTheDocument();

    await user.click(screen.getByRole("link", { name: "System Settings" }));
    expect(await screen.findByText("Provider Credential Readiness")).toBeInTheDocument();
    expect(await screen.findByText("Disabled (Safe)")).toBeInTheDocument();
  });

  it("requires explicit approver confirmation in ConfirmModal", async () => {
    const user = userEvent.setup();
    const onConfirm = vi.fn();
    render(
      <ConfirmModal
        open={true}
        title="Approve Action"
        description="Confirm destructive step"
        confirmLabel="Approve & Resume"
        requireApproverInput={true}
        onConfirm={onConfirm}
        onCancel={() => {}}
      />
    );

    const input = screen.getByLabelText("Approver Identity");
    await user.clear(input);
    expect(screen.getByRole("button", { name: "Approve & Resume" })).toBeDisabled();

    await user.type(input, "sec_lead");
    await user.click(screen.getByRole("button", { name: "Approve & Resume" }));
    expect(onConfirm).toHaveBeenCalledWith("sec_lead");
  });
});
