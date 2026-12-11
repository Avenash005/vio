import { fireEvent, render, screen, waitFor } from "@testing-library/react";
import { QueryClient, QueryClientProvider } from "@tanstack/react-query";
import { afterEach, beforeEach, describe, expect, it, vi } from "vitest";
import { AuthGate } from "../components/AuthGate";
import { apiRequest, ApiError } from "../services/api";
import { useAppStore } from "../stores/appStore";

function response(payload: unknown, status = 200): Response {
  return new Response(JSON.stringify(payload), { status, headers: { "Content-Type": "application/json" } });
}

describe("dashboard authentication gate", () => {
  beforeEach(() => {
    useAppStore.setState({ authInitialized: false, authRequired: false, authenticated: false, csrfToken: null, apiBaseUrl: "" });
  });

  afterEach(() => vi.unstubAllGlobals());

  it("loads session status and signs in without persisting the credential", async () => {
    expect(useAppStore.getState().authRequired).toBe(false);
    const fetchMock = vi.fn()
      .mockResolvedValueOnce(response({ auth_required: true, authenticated: false, csrf_token: null }))
      .mockResolvedValueOnce(response({ authenticated: true, csrf_token: "csrf-synthetic", expires_in: 28800 }));
    vi.stubGlobal("fetch", fetchMock);
    const client = new QueryClient();
    render(<QueryClientProvider client={client}><AuthGate><div>Protected dashboard</div></AuthGate></QueryClientProvider>);

    expect(await screen.findByRole("heading", { name: "Violet Orchestrator" })).toBeInTheDocument();
    const input = screen.getByLabelText("Operator API credential");
    fireEvent.change(input, { target: { value: "synthetic-token" } });
    fireEvent.click(screen.getByRole("button", { name: "Sign in" }));

    expect(await screen.findByText("Protected dashboard")).toBeInTheDocument();
    expect(useAppStore.getState().csrfToken).toBe("csrf-synthetic");
    expect(localStorage.length).toBe(0);
    expect(sessionStorage.length).toBe(0);
    expect(input).toHaveValue("");
    const loginRequest = fetchMock.mock.calls[1]?.[1] as RequestInit;
    expect(loginRequest.credentials).toBe("same-origin");
    expect(loginRequest.body).toContain("synthetic-token");
  });

  it("keeps the dashboard gated after an authentication failure", async () => {
    const fetchMock = vi.fn()
      .mockResolvedValueOnce(response({ auth_required: true, authenticated: false, csrf_token: null }))
      .mockResolvedValueOnce(response({ detail: "Invalid credentials" }, 401));
    vi.stubGlobal("fetch", fetchMock);
    const client = new QueryClient();
    render(<QueryClientProvider client={client}><AuthGate><div>Protected dashboard</div></AuthGate></QueryClientProvider>);
    await screen.findByRole("heading", { name: "Violet Orchestrator" });
    fireEvent.change(screen.getByLabelText("Operator API credential"), { target: { value: "wrong" } });
    fireEvent.click(screen.getByRole("button", { name: "Sign in" }));
    expect(await screen.findByRole("alert")).toHaveTextContent("Sign-in failed");
    await waitFor(() => expect(screen.queryByText("Protected dashboard")).not.toBeInTheDocument());
  });

  it("does not allow demo mode to bypass required authentication", async () => {
    useAppStore.setState({ demoMode: true });
    vi.stubGlobal("fetch", vi.fn().mockResolvedValueOnce(response({
      auth_required: true, authenticated: false, csrf_token: null,
    })));
    const client = new QueryClient();
    render(<QueryClientProvider client={client}><AuthGate><div>Protected dashboard</div></AuthGate></QueryClientProvider>);
    expect(await screen.findByLabelText("Operator API credential")).toBeInTheDocument();
    expect(screen.queryByText("Protected dashboard")).not.toBeInTheDocument();
  });

  it("clears browser auth after 401 but preserves it after 403", async () => {
    useAppStore.setState({ authInitialized: true, authRequired: true, authenticated: true, csrfToken: "csrf" });
    vi.stubGlobal("fetch", vi.fn()
      .mockResolvedValueOnce(response({ detail: "Authentication required" }, 401))
      .mockResolvedValueOnce(response({ detail: "Forbidden" }, 403)));
    await expect(apiRequest("/api/v1/private")).rejects.toBeInstanceOf(ApiError);
    expect(useAppStore.getState().authenticated).toBe(false);
    useAppStore.setState({ authenticated: true });
    await expect(apiRequest("/api/v1/private")).rejects.toBeInstanceOf(ApiError);
    expect(useAppStore.getState().authenticated).toBe(true);
  });
});
