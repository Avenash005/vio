import { beforeEach, describe, expect, it, vi } from "vitest";
import { ApiError, violetApi } from "../services/api";
import { useAppStore } from "../stores/appStore";

describe("Zustand appStore", () => {
  beforeEach(() => {
    useAppStore.setState({
      sidebarOpen: false,
      apiBaseUrl: "",
      demoMode: false,
      sseState: "connecting",
      lastSseEventAt: null,
      selectedAgentFilter: null,
      selectedRepoFullName: null,
      pollIntervalMs: 5000,
    });
  });

  it("updates apiBaseUrl, demoMode, and sidebar state cleanly", () => {
    const store = useAppStore.getState();
    store.setApiBaseUrl("http://127.0.0.1:8000/");
    store.setDemoMode(true);
    store.toggleSidebar();
    store.setSseState("connected");

    const updated = useAppStore.getState();
    expect(updated.apiBaseUrl).toBe("http://127.0.0.1:8000");
    expect(updated.demoMode).toBe(true);
    expect(updated.sidebarOpen).toBe(true);
    expect(updated.sseState).toBe("connected");
  });
});

describe("violetApi client integration", () => {
  beforeEach(() => {
    useAppStore.setState({ apiBaseUrl: "http://127.0.0.1:8000" });
    vi.restoreAllMocks();
  });

  it("calls backend health and task endpoints with expected JSON payloads", async () => {
    const fetchMock = vi.fn(async (input: RequestInfo | URL, init?: RequestInit) => {
      const url = String(input);
      if (url.endsWith("/api/v1/health")) {
        return new Response(
          JSON.stringify({
            status: "ok",
            service: "Violet Orchestrator",
            organization: "Violet Star",
            version: "0.5.0",
            phase: 5,
            environment: "development",
            timestamp_utc: "2026-12-05T00:00:00Z",
            agents_registered: 9,
            providers_registered: 5,
            models_configured: 6,
          }),
          { status: 200 }
        );
      }
      if (url.endsWith("/api/v1/orchestrator/tasks") && init?.method === "POST") {
        return new Response(JSON.stringify({ id: "task-123", state: "ASSIGNED" }), { status: 201 });
      }
      return new Response(JSON.stringify({ detail: "Not found" }), { status: 404 });
    });

    vi.stubGlobal("fetch", fetchMock);

    const health = await violetApi.getHealth();
    expect(health.agents_registered).toBe(9);

    const created = await violetApi.submitTask({
      title: "Build dashboard",
      description: "Implement UI",
      assigned_agent_id: "frontend_engineer",
      priority: 80,
      complexity: "medium",
    });
    expect(created.id).toBe("task-123");

    await expect(violetApi.getSystem()).rejects.toBeInstanceOf(ApiError);
  });
});
