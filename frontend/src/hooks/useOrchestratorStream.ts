import { useEffect, useRef } from "react";
import { useQueryClient } from "@tanstack/react-query";
import { useAppStore } from "../stores/appStore";
import type { OrchestratorSSEEvent } from "../types/api";
import { violetApi } from "../services/api";

export function buildSseUrl(apiBaseUrl: string): string {
  const path = "/api/v1/orchestrator/stream";
  return apiBaseUrl ? `${apiBaseUrl}${path}` : path;
}

export function useOrchestratorStream(enabled = true): { reconnect: () => void } {
  const queryClient = useQueryClient();
  const apiBaseUrl = useAppStore((s) => s.apiBaseUrl);
  const demoMode = useAppStore((s) => s.demoMode);
  const authenticated = useAppStore((s) => s.authenticated);
  const authRequired = useAppStore((s) => s.authRequired);
  const setSseState = useAppStore((s) => s.setSseState);
  const recordSseEvent = useAppStore((s) => s.recordSseEvent);
  const reconnectTriggerRef = useRef<() => void>(() => {});

  useEffect(() => {
    if (!enabled || demoMode || (authRequired && !authenticated) || typeof EventSource === "undefined") {
      setSseState("disconnected");
      return;
    }

    let closed = false;
    let source: EventSource | null = null;
    let retryTimer: ReturnType<typeof setTimeout> | null = null;
    let attempt = 0;

    const connect = () => {
      if (closed) return;
      setSseState(attempt === 0 ? "connecting" : "reconnecting");
      source = new EventSource(buildSseUrl(apiBaseUrl), { withCredentials: true });

      source.onopen = () => {
        attempt = 0;
        setSseState("connected");
      };

      source.onmessage = (event: MessageEvent<string>) => {
        try {
          const parsed = JSON.parse(event.data) as OrchestratorSSEEvent;
          recordSseEvent(parsed.timestamp_utc);
          if (parsed.type !== "snapshot") {
            void queryClient.invalidateQueries({ queryKey: ["orchestrator"] });
            void queryClient.invalidateQueries({ queryKey: ["agents"] });
            void queryClient.invalidateQueries({ queryKey: ["command"] });
            void queryClient.invalidateQueries({ queryKey: ["tools"] });
            void queryClient.invalidateQueries({ queryKey: ["models"] });
          }
        } catch {
          // Ignore malformed keep-alive comments/frames
        }
      };

      source.onerror = () => {
        source?.close();
        source = null;
        if (closed) return;
        if (authRequired) {
          void violetApi.getAuthStatus().then((status) => {
            if (!status.authenticated) {
              useAppStore.getState().setAuthState({
                authRequired: status.auth_required,
                authenticated: status.authenticated,
                csrfToken: status.csrf_token,
              });
              setSseState("disconnected");
              return;
            }
            scheduleRetry();
          }).catch(scheduleRetry);
          return;
        }
        scheduleRetry();
      };

      const scheduleRetry = () => {
        if (closed) return;
        attempt += 1;
        setSseState("reconnecting");
        const delayMs = Math.min(15000, 1000 * 2 ** Math.min(attempt, 4));
        retryTimer = setTimeout(connect, delayMs);
      };
    };

    reconnectTriggerRef.current = () => {
      source?.close();
      source = null;
      if (retryTimer) clearTimeout(retryTimer);
      attempt = 0;
      connect();
    };

    connect();

    return () => {
      closed = true;
      if (retryTimer) clearTimeout(retryTimer);
      source?.close();
      setSseState("disconnected");
    };
  }, [apiBaseUrl, authRequired, authenticated, demoMode, enabled, queryClient, recordSseEvent, setSseState]);

  return { reconnect: () => reconnectTriggerRef.current() };
}
