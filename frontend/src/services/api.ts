import type {
  AgentListResponse,
  AgentMessage,
  AgentMessageListResponse,
  AgentRuntimeStatus,
  AgentStatusListResponse,
  CommandTurnResponse,
  CommitProposalResponse,
  ConversationDetailResponse,
  ConversationRecord,
  GitBranchListResponse,
  GitCommitResponse,
  GitDiffSummaryResponse,
  GitHubAuthStatus,
  GitHubBrowseResponse,
  GitHubRepoAnalysisResponse,
  GitHubRepoDiscoveryResponse,
  HealthResponse,
  MCPDiscoverResponse,
  MCPServerListResponse,
  ModelDiscoveryResponse,
  ModelListResponse,
  ModelUsageResponse,
  OllamaConnectivityStatus,
  OllamaRunningStatus,
  OrchestratorStatusResponse,
  ProjectRecord,
  ProviderHealthListResponse,
  ProviderListResponse,
  PullRequestDetailResponse,
  RoutingDecision,
  RoutingRequest,
  SystemSummaryResponse,
  TaskCreateRequest,
  TaskListResponse,
  TaskRecord,
  TaskState,
  ToolAuditListResponse,
  ToolExecutionResult,
  ToolListResponse,
  WorktreeListResponse,
} from "../types/api";
import { useAppStore } from "../stores/appStore";

export class ApiError extends Error {
  public readonly status: number;
  public readonly detail: string;

  constructor(status: number, detail: string) {
    super(detail);
    this.status = status;
    this.detail = detail;
  }
}

function resolveUrl(path: string): string {
  const base = useAppStore.getState().apiBaseUrl;
  return base ? `${base}${path}` : path;
}

function extractErrorDetail(payload: unknown, fallback: string): string {
  if (typeof payload === "object" && payload !== null && "detail" in payload) {
    const detail = (payload as { detail: unknown }).detail;
    if (typeof detail === "string") return detail;
    if (typeof detail === "object" && detail !== null && "message" in detail) {
      return String((detail as { message: unknown }).message);
    }
    return JSON.stringify(detail);
  }
  return fallback;
}

export async function apiRequest<T>(path: string, init?: RequestInit): Promise<T> {
  const headers = new Headers(init?.headers);
  const method = (init?.method ?? "GET").toUpperCase();
  const csrf = useAppStore.getState().csrfToken;
  if (!["GET", "HEAD", "OPTIONS"].includes(method) && csrf) {
    headers.set("X-Violet-CSRF", csrf);
  }
  if (init?.body && !headers.has("Content-Type")) {
    headers.set("Content-Type", "application/json");
  }
  const response = await fetch(resolveUrl(path), {
    ...init,
    headers,
    credentials: "same-origin",
  });
  const text = await response.text();
  let parsed: unknown = null;
  if (text) {
    try {
      parsed = JSON.parse(text) as unknown;
    } catch {
      parsed = text;
    }
  }
  if (!response.ok) {
    if (response.status === 401 && !path.startsWith("/api/v1/auth/")) {
      useAppStore.getState().clearAuth();
    }
    throw new ApiError(
      response.status,
      extractErrorDetail(parsed, `HTTP ${response.status} ${response.statusText}`)
    );
  }
  return parsed as T;
}

export const violetApi = {
  getAuthStatus: () => apiRequest<{ auth_required: boolean; authenticated: boolean; csrf_token: string | null }>("/api/v1/auth/status"),
  login: (token: string) => apiRequest<{ authenticated: boolean; csrf_token: string; expires_in: number }>("/api/v1/auth/login", {
    method: "POST", body: JSON.stringify({ token }),
  }),
  logout: () => apiRequest<{ authenticated: false }>("/api/v1/auth/logout", { method: "POST" }),
  getHealth: () => apiRequest<HealthResponse>("/api/v1/health"),
  getSystem: () => apiRequest<SystemSummaryResponse>("/api/v1/system"),

  // Agents
  listAgents: () => apiRequest<AgentListResponse>("/api/v1/agents"),
  getAgentsStatus: () => apiRequest<AgentStatusListResponse>("/api/v1/agents/status"),
  assignAgentModel: (
    agentId: string,
    modelProfileId: string | null,
    allowModelFallback = true
  ) =>
    apiRequest<AgentRuntimeStatus>(
      `/api/v1/agents/${encodeURIComponent(agentId)}/model`,
      {
        method: "PUT",
        body: JSON.stringify({
          model_profile_id: modelProfileId,
          allow_model_fallback: allowModelFallback,
        }),
      }
    ),

  // Command Space (Projects, Conversations, Chief AI Coordinator)
  listProjects: () =>
    apiRequest<{ count: number; projects: ProjectRecord[] }>("/api/v1/command/projects"),
  createProject: (payload: { name: string; description?: string; repo_path?: string }) =>
    apiRequest<ProjectRecord>("/api/v1/command/projects", {
      method: "POST",
      body: JSON.stringify(payload),
    }),
  listConversations: (projectId?: string) => {
    const qs = projectId ? `?project_id=${encodeURIComponent(projectId)}` : "";
    return apiRequest<{ count: number; conversations: ConversationRecord[] }>(
      `/api/v1/command/conversations${qs}`
    );
  },
  createConversation: (projectId: string, title: string) =>
    apiRequest<ConversationRecord>("/api/v1/command/conversations", {
      method: "POST",
      body: JSON.stringify({ project_id: projectId, title }),
    }),
  getConversationDetail: (conversationId: string) =>
    apiRequest<ConversationDetailResponse>(
      `/api/v1/command/conversations/${encodeURIComponent(conversationId)}`
    ),
  sendCommandMessage: (
    conversationId: string,
    payload: { content: string; target_agent_id?: string; create_tasks?: boolean }
  ) =>
    apiRequest<CommandTurnResponse>(
      `/api/v1/command/conversations/${encodeURIComponent(conversationId)}/messages`,
      {
        method: "POST",
        body: JSON.stringify(payload),
      }
    ),

  // Orchestrator & Tasks
  getOrchestratorStatus: () => apiRequest<OrchestratorStatusResponse>("/api/v1/orchestrator/status"),
  listTasks: (state?: TaskState) => {
    const query = state ? `?state=${encodeURIComponent(state)}` : "";
    return apiRequest<TaskListResponse>(`/api/v1/orchestrator/tasks${query}`);
  },
  submitTask: (payload: TaskCreateRequest) =>
    apiRequest<TaskRecord>("/api/v1/orchestrator/tasks", {
      method: "POST",
      body: JSON.stringify(payload),
    }),
  cancelTask: (taskId: string) =>
    apiRequest<TaskRecord>(`/api/v1/orchestrator/tasks/${encodeURIComponent(taskId)}/cancel`, {
      method: "POST",
    }),
  pauseTask: (taskId: string) =>
    apiRequest<TaskRecord>(`/api/v1/orchestrator/tasks/${encodeURIComponent(taskId)}/pause`, {
      method: "POST",
    }),
  resumeTask: (taskId: string) =>
    apiRequest<TaskRecord>(`/api/v1/orchestrator/tasks/${encodeURIComponent(taskId)}/resume`, {
      method: "POST",
    }),
  reassignTask: (taskId: string, assignedAgentId: string, preferredModelId?: string | null) =>
    apiRequest<TaskRecord>(`/api/v1/orchestrator/tasks/${encodeURIComponent(taskId)}/reassign`, {
      method: "POST",
      body: JSON.stringify({
        assigned_agent_id: assignedAgentId,
        preferred_model_id: preferredModelId ?? null,
      }),
    }),
  approveTask: (taskId: string, approve: boolean, approvedBy: string, reason?: string) =>
    apiRequest<TaskRecord>(`/api/v1/orchestrator/tasks/${encodeURIComponent(taskId)}/approve`, {
      method: "POST",
      body: JSON.stringify({ approve, approved_by: approvedBy, reason }),
    }),
  getTaskLogs: (taskId: string) =>
    apiRequest<ExecutionLogListResponse>(
      `/api/v1/orchestrator/tasks/${encodeURIComponent(taskId)}/logs`
    ),
  listOrchestratorLogs: (limit = 50, agentId?: string) => {
    const params = new URLSearchParams({ limit: String(limit) });
    if (agentId) params.set("agent_id", agentId);
    return apiRequest<ExecutionLogListResponse>(`/api/v1/orchestrator/logs?${params.toString()}`);
  },
  listMessages: (toAgentId?: string) => {
    const params = toAgentId ? `?to_agent_id=${encodeURIComponent(toAgentId)}` : "";
    return apiRequest<AgentMessageListResponse>(`/api/v1/orchestrator/messages${params}`);
  },
  sendMessage: (payload: {
    from_agent_id: string;
    to_agent_id: string;
    message_type: "handoff" | "question" | "review" | "status" | "alert";
    content: string;
    task_id?: string;
  }) =>
    apiRequest<AgentMessage>("/api/v1/orchestrator/messages", {
      method: "POST",
      body: JSON.stringify(payload),
    }),
  listWorktrees: () => apiRequest<WorktreeListResponse>("/api/v1/orchestrator/worktrees"),

  // Models & Providers
  listModels: (probeOllama = true) =>
    apiRequest<ModelListResponse>(`/api/v1/models?probe_ollama=${probeOllama}`),
  listProviders: () => apiRequest<ProviderListResponse>("/api/v1/models/providers"),
  checkProvidersHealth: () =>
    apiRequest<ProviderHealthListResponse>("/api/v1/models/providers/health"),
  discoverModels: () => apiRequest<ModelDiscoveryResponse>("/api/v1/models/discover"),
  getOllamaStatus: () => apiRequest<OllamaConnectivityStatus>("/api/v1/models/ollama/status"),
  getOllamaRunning: () => apiRequest<OllamaRunningStatus>("/api/v1/models/ollama/running"),
  loadOllamaModel: (model: string, keepAlive = "5m") =>
    apiRequest<{ status: string; model: string }>("/api/v1/models/ollama/load", {
      method: "POST",
      body: JSON.stringify({ model, keep_alive: keepAlive }),
    }),
  unloadOllamaModel: (model: string) =>
    apiRequest<{ status: string; model: string }>("/api/v1/models/ollama/unload", {
      method: "POST",
      body: JSON.stringify({ model, keep_alive: 0 }),
    }),
  listQaResults: (taskId?: string) => {
    const qs = taskId ? `?task_id=${encodeURIComponent(taskId)}` : "";
    return apiRequest<{ count: number; results: Record<string, unknown>[] }>(
      `/api/v1/orchestrator/qa/results${qs}`
    );
  },
  listApprovals: () =>
    apiRequest<{ count: number; approvals: Record<string, unknown>[] }>(
      "/api/v1/orchestrator/approvals"
    ),
  listGitHubPublications: () =>
    apiRequest<{ count: number; publications: Record<string, unknown>[] }>(
      "/api/v1/github/publications"
    ),
  routeModel: (payload: RoutingRequest) =>
    apiRequest<RoutingDecision>("/api/v1/models/route", {
      method: "POST",
      body: JSON.stringify(payload),
    }),
  getModelUsage: () => apiRequest<ModelUsageResponse>("/api/v1/models/usage"),

  // Tools & MCP
  listTools: (agentId?: string, category?: string) => {
    const params = new URLSearchParams();
    if (agentId) params.set("agent_id", agentId);
    if (category) params.set("category", category);
    const qs = params.toString();
    return apiRequest<ToolListResponse>(`/api/v1/tools${qs ? `?${qs}` : ""}`);
  },
  executeTool: (
    toolId: string,
    payload: {
      agent_id: string;
      arguments: Record<string, unknown>;
      approved_actions?: string[];
    }
  ) =>
    apiRequest<ToolExecutionResult>(`/api/v1/tools/${encodeURIComponent(toolId)}/execute`, {
      method: "POST",
      body: JSON.stringify(payload),
    }),
  listToolAuditLogs: (limit = 100, statusFilter?: string) => {
    const params = new URLSearchParams({ limit: String(limit) });
    if (statusFilter) params.set("status", statusFilter);
    return apiRequest<ToolAuditListResponse>(`/api/v1/tools/audit/logs?${params.toString()}`);
  },
  listMcpServers: () => apiRequest<MCPServerListResponse>("/api/v1/mcp/servers"),
  discoverMcpServer: (serverId: string) =>
    apiRequest<MCPDiscoverResponse>(
      `/api/v1/mcp/servers/${encodeURIComponent(serverId)}/discover`,
      { method: "POST" }
    ),

  // GitHub Engineering
  getGitHubAuthStatus: () => apiRequest<GitHubAuthStatus>("/api/v1/github/auth/status"),
  discoverGitHubRepos: (org?: string) => {
    const qs = org ? `?org=${encodeURIComponent(org)}` : "";
    return apiRequest<GitHubRepoDiscoveryResponse>(`/api/v1/github/repos${qs}`);
  },
  analyzeGitHubRepo: (owner: string, repo: string) =>
    apiRequest<GitHubRepoAnalysisResponse>(
      `/api/v1/github/repos/${encodeURIComponent(owner)}/${encodeURIComponent(repo)}/analyze`
    ),
  browseGitHubContents: (owner: string, repo: string, path = "") => {
    const qs = path ? `?path=${encodeURIComponent(path)}` : "";
    return apiRequest<GitHubBrowseResponse>(
      `/api/v1/github/repos/${encodeURIComponent(owner)}/${encodeURIComponent(repo)}/contents${qs}`
    );
  },
  listLocalBranches: () => apiRequest<GitBranchListResponse>("/api/v1/github/git/branches"),
  createLocalBranch: (branchName: string, startPoint = "HEAD") =>
    apiRequest<{ branch_name: string; created: boolean }>("/api/v1/github/git/branches", {
      method: "POST",
      body: JSON.stringify({ branch_name: branchName, start_point: startPoint }),
    }),
  inspectLocalDiff: () => apiRequest<GitDiffSummaryResponse>("/api/v1/github/git/diff"),
  proposeCommitMessage: (taskTitle?: string) =>
    apiRequest<CommitProposalResponse>("/api/v1/github/git/commit/propose", {
      method: "POST",
      body: JSON.stringify({ task_title: taskTitle || null }),
    }),
  commitLocalChanges: (message: string, approvedBy: string) =>
    apiRequest<GitCommitResponse>("/api/v1/github/git/commit", {
      method: "POST",
      body: JSON.stringify({ message, approved: true, approved_by: approvedBy }),
    }),
  listPullRequests: (owner: string, repo: string) =>
    apiRequest<{ count: number; pull_requests: Record<string, unknown>[] }>(
      `/api/v1/github/repos/${encodeURIComponent(owner)}/${encodeURIComponent(repo)}/pulls`
    ),
  getPullRequestDetail: (owner: string, repo: string, pullNumber: number) =>
    apiRequest<PullRequestDetailResponse>(
      `/api/v1/github/repos/${encodeURIComponent(owner)}/${encodeURIComponent(repo)}/pulls/${pullNumber}`
    ),
  listIssues: (owner: string, repo: string) =>
    apiRequest<{ count: number; issues: Record<string, unknown>[] }>(
      `/api/v1/github/repos/${encodeURIComponent(owner)}/${encodeURIComponent(repo)}/issues`
    ),
};

import type { ExecutionLogListResponse } from "../types/api";
