import { create } from "zustand";

export type SSEConnectionState = "connecting" | "connected" | "reconnecting" | "disconnected";

export interface AppStoreState {
  sidebarOpen: boolean;
  apiBaseUrl: string;
  demoMode: boolean;
  authInitialized: boolean;
  authRequired: boolean;
  authenticated: boolean;
  csrfToken: string | null;
  sseState: SSEConnectionState;
  lastSseEventAt: string | null;
  selectedAgentFilter: string | null;
  selectedRepoFullName: string | null;
  activeProjectId: string;
  activeConversationId: string;
  pollIntervalMs: number;
  setSidebarOpen: (open: boolean) => void;
  toggleSidebar: () => void;
  setApiBaseUrl: (url: string) => void;
  setDemoMode: (enabled: boolean) => void;
  setAuthState: (state: { authRequired: boolean; authenticated: boolean; csrfToken?: string | null }) => void;
  clearAuth: () => void;
  setSseState: (state: SSEConnectionState) => void;
  recordSseEvent: (timestamp?: string) => void;
  setSelectedAgentFilter: (agentId: string | null) => void;
  setSelectedRepoFullName: (fullName: string | null) => void;
  setActiveProjectId: (projectId: string) => void;
  setActiveConversationId: (conversationId: string) => void;
  setPollIntervalMs: (ms: number) => void;
}

const defaultApiBase = (import.meta.env.VITE_API_BASE_URL as string | undefined)?.trim() || "";

export const useAppStore = create<AppStoreState>((set) => ({
  sidebarOpen: false,
  apiBaseUrl: defaultApiBase,
  demoMode: false,
  authInitialized: false,
  authRequired: false,
  authenticated: false,
  csrfToken: null,
  sseState: "connecting",
  lastSseEventAt: null,
  selectedAgentFilter: null,
  selectedRepoFullName: null,
  activeProjectId: "proj-default",
  activeConversationId: "conv-default",
  pollIntervalMs: 5000,
  setSidebarOpen: (open) => set({ sidebarOpen: open }),
  toggleSidebar: () => set((s) => ({ sidebarOpen: !s.sidebarOpen })),
  setApiBaseUrl: (url) => set({ apiBaseUrl: url.trim().replace(/\/+$/, "") }),
  setDemoMode: (enabled) => set({ demoMode: enabled }),
  setAuthState: (state) => set({
    authInitialized: true,
    authRequired: state.authRequired,
    authenticated: state.authenticated,
    csrfToken: state.csrfToken ?? null,
  }),
  clearAuth: () => set({ authenticated: false, csrfToken: null }),
  setSseState: (sseState) => set({ sseState }),
  recordSseEvent: (timestamp) =>
    set({ lastSseEventAt: timestamp ?? new Date().toISOString() }),
  setSelectedAgentFilter: (selectedAgentFilter) => set({ selectedAgentFilter }),
  setSelectedRepoFullName: (selectedRepoFullName) => set({ selectedRepoFullName }),
  setActiveProjectId: (activeProjectId) => set({ activeProjectId }),
  setActiveConversationId: (activeConversationId) => set({ activeConversationId }),
  setPollIntervalMs: (pollIntervalMs) => set({ pollIntervalMs }),
}));
