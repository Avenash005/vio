import { act, renderHook } from "@testing-library/react";
import { QueryClient, QueryClientProvider } from "@tanstack/react-query";
import type { ReactNode } from "react";
import { afterEach, beforeEach, describe, expect, it, vi } from "vitest";
import { useOrchestratorStream } from "../hooks/useOrchestratorStream";
import { useAppStore } from "../stores/appStore";

class MockEventSource {
  static instances: MockEventSource[] = [];
  public url: string;
  public onopen: (() => void) | null = null;
  public onmessage: ((ev: MessageEvent<string>) => void) | null = null;
  public onerror: (() => void) | null = null;
  public closed = false;

  constructor(url: string) {
    this.url = url;
    MockEventSource.instances.push(this);
  }

  close() {
    this.closed = true;
  }
}

describe("useOrchestratorStream SSE connection", () => {
  beforeEach(() => {
    MockEventSource.instances = [];
    useAppStore.setState({ apiBaseUrl: "", demoMode: false, sseState: "connecting" });
    vi.stubGlobal("EventSource", MockEventSource);
    vi.useFakeTimers();
  });

  afterEach(() => {
    vi.useRealTimers();
    vi.unstubAllGlobals();
  });

  it("connects, processes events, reconnects on error, and closes on unmount", () => {
    const qc = new QueryClient();
    const invalidateSpy = vi.spyOn(qc, "invalidateQueries");
    const wrapper = ({ children }: { children: ReactNode }) => (
      <QueryClientProvider client={qc}>{children}</QueryClientProvider>
    );

    const { unmount } = renderHook(() => useOrchestratorStream(true), { wrapper });

    expect(MockEventSource.instances).toHaveLength(1);
    const first = MockEventSource.instances[0]!;
    expect(first.url).toBe("/api/v1/orchestrator/stream");

    act(() => {
      first.onopen?.();
    });
    expect(useAppStore.getState().sseState).toBe("connected");

    act(() => {
      first.onmessage?.(
        new MessageEvent("message", {
          data: JSON.stringify({ type: "task_completed", task_id: "t1", timestamp_utc: "2026-12-05T10:00:00Z" }),
        })
      );
    });
    expect(useAppStore.getState().lastSseEventAt).toBe("2026-12-05T10:00:00Z");
    expect(invalidateSpy).not.toHaveBeenCalled();
    act(() => vi.advanceTimersByTime(50));
    expect(invalidateSpy).toHaveBeenCalledTimes(5);

    // Simulate stream error -> reconnecting -> new EventSource created after backoff
    act(() => {
      first.onerror?.();
    });
    expect(first.closed).toBe(true);
    expect(useAppStore.getState().sseState).toBe("reconnecting");

    act(() => {
      vi.advanceTimersByTime(2500);
    });
    expect(MockEventSource.instances).toHaveLength(2);

    unmount();
    expect(MockEventSource.instances[1]!.closed).toBe(true);
    expect(useAppStore.getState().sseState).toBe("disconnected");
  });

  it("coalesces event bursts and clears pending invalidation on unmount", () => {
    const qc = new QueryClient();
    const invalidateSpy = vi.spyOn(qc, "invalidateQueries");
    const wrapper = ({ children }: { children: ReactNode }) => (
      <QueryClientProvider client={qc}>{children}</QueryClientProvider>
    );
    const { unmount } = renderHook(() => useOrchestratorStream(true), { wrapper });
    const source = MockEventSource.instances[0]!;
    act(() => {
      for (let index = 0; index < 30; index += 1) {
        source.onmessage?.(new MessageEvent("message", {
          data: JSON.stringify({ type: "task_updated", task_id: "task-" + index }),
        }));
      }
    });
    act(() => vi.advanceTimersByTime(49));
    expect(invalidateSpy).not.toHaveBeenCalled();
    act(() => vi.advanceTimersByTime(1));
    expect(invalidateSpy).toHaveBeenCalledTimes(5);

    act(() => {
      source.onmessage?.(new MessageEvent("message", {
        data: JSON.stringify({ type: "task_completed", task_id: "pending" }),
      }));
    });
    unmount();
    act(() => vi.advanceTimersByTime(100));
    expect(invalidateSpy).toHaveBeenCalledTimes(5);
  });

  it("stops reconnecting and clears auth after the session expires", async () => {
    useAppStore.setState({ authInitialized: true, authRequired: true, authenticated: true });
    vi.stubGlobal("fetch", vi.fn().mockResolvedValue(new Response(JSON.stringify({
      auth_required: true, authenticated: false, csrf_token: null,
    }), { status: 200, headers: { "Content-Type": "application/json" } })));
    const qc = new QueryClient();
    const wrapper = ({ children }: { children: ReactNode }) => (
      <QueryClientProvider client={qc}>{children}</QueryClientProvider>
    );
    const { unmount } = renderHook(() => useOrchestratorStream(true), { wrapper });
    const source = MockEventSource.instances[0]!;
    await act(async () => {
      source.onerror?.();
      await Promise.resolve();
      await Promise.resolve();
    });
    expect(source.closed).toBe(true);
    expect(useAppStore.getState().authenticated).toBe(false);
    act(() => vi.advanceTimersByTime(30000));
    expect(MockEventSource.instances).toHaveLength(1);
    unmount();
  });
});
