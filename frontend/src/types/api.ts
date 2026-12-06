export interface HealthResponse {
  status: string;
  service: string;
  organization: string;
  version: string;
  phase: number;
  environment: string;
  timestamp_utc: string;
  agents_registered: number;
  providers_registered: number;
  models_configured: number;
}

export interface GpuDeviceInfo {
  name: string;
  total_vram_mb: number;
  free_vram_mb: number;
}

export interface GpuStatus {
  available: boolean;
  probe_method: string;
  devices: GpuDeviceInfo[];
  error: string | null;
}

export interface SystemSummaryResponse {
  host: {
    os_name: string;
    os_release: string;
    os_version: string;
    python_version: string;
    cpu: {
      physical_cores: number | null;
      logical_cores: number | null;
      architecture: string;
      processor: string;
    };
    memory: {
      total_mb: number;
      available_mb: number;
      used_percent: number;
    };
    gpu: GpuStatus;
    git_available: boolean;
    ollama_cli_available: boolean;
    deployment_mode: string;
  };
  orchestrator: {
    max_concurrent_slots: number;
    active_slots: number;
    runtime_engine_status: string;
  };
  hardware_budget: {
    target_vram_mb: number;
    max_simultaneous_local_large_models: number;
    prefer_cloud_for_heavy_reasoning: boolean;
  };
  security_policy: {
    github_write_enabled: boolean;
    require_approval_for: string[];
  };
}

export interface AgentDefinition {
  id: string;
  name: string;
  role: string;
  description: string;
  responsibilities: string[];
  capabilities: string[];
  preferred_tier: string;
  model_profile_id: string | null;
  permissions: string[];
  approval_required_for: string[];
  system_prompt: string;
}

export interface AgentListResponse {
  count: number;
  agents: AgentDefinition[];
}

export type AgentState = "idle" | "running" | "waiting_for_approval" | "error";

export interface AgentRuntimeStatus {
  agent_id: string;
  name: string;
  role: string;
  state: AgentState;
  current_task_id: string | null;
  assigned_model_id: string | null;
  assigned_provider_id: string | null;
  tasks_completed: number;
  tasks_failed: number;
  last_activity_utc: string | null;
}

export interface AgentStatusListResponse {
  count: number;
  active_slots: number;
  max_concurrent_slots: number;
  agents: AgentRuntimeStatus[];
}

export type TaskState =
  | "RECEIVED"
  | "PENDING"
  | "PLANNED"
  | "QUEUED"
  | "ASSIGNED"
  | "RUNNING"
  | "REVIEW"
  | "TESTING"
  | "APPROVAL"
  | "WAITING_FOR_APPROVAL"
  | "PUBLISHING"
  | "COMPLETED"
  | "FAILED"
  | "CANCELLED"
  | "BLOCKED"
  | "PAUSED"
  | "RETRYING";

export type TaskComplexity = "low" | "medium" | "high" | "critical";

export interface TaskToolCall {
  tool_id: string;
  arguments: Record<string, unknown>;
}

export interface TaskRecord {
  id: string;
  title: string;
  description: string;
  assigned_agent_id: string;
  priority: number;
  complexity: TaskComplexity;
  required_capabilities: string[];
  requested_actions: string[];
  approved_actions: string[];
  target_paths: string[];
  dependencies: string[];
  tool_calls: TaskToolCall[];
  context_id: string;
  require_worktree: boolean;
  timeout_seconds: number;
  max_retries: number;
  retry_count: number;
  prefer_local: boolean | null;
  allow_cloud: boolean;
  preferred_model_id: string | null;
  post_completion_state: string;
  conversation_id?: string | null;
  project_id?: string | null;
  allow_model_fallback?: boolean | null;
  model_fallback_used?: boolean;
  model_selection_note?: string | null;
  qa_passed?: boolean | null;
  qa_report?: Record<string, unknown> | null;
  failure_category?: string | null;
  queue_wait_ms?: number | null;
  execution_duration_ms?: number | null;
  qa_duration_ms?: number | null;
  acceptance_verified?: boolean | null;
  state: TaskState;
  assigned_model_id: string | null;
  assigned_provider_id: string | null;
  slot_id: string | null;
  worktree_path: string | null;
  worktree_branch: string | null;
  result: string | null;
  error: string | null;
  approval_reason: string | null;
  created_at_utc: string;
  updated_at_utc: string;
  started_at_utc: string | null;
  completed_at_utc: string | null;
}

export interface TaskCreateRequest {
  title: string;
  description: string;
  assigned_agent_id: string;
  priority: number;
  complexity: TaskComplexity;
  required_capabilities?: string[];
  requested_actions?: string[];
  target_paths?: string[];
  dependencies?: string[];
  require_worktree?: boolean;
}

export interface TaskListResponse {
  count: number;
  tasks: TaskRecord[];
}

export interface SlotSnapshot {
  slot_id: string;
  busy: boolean;
  task_id: string | null;
  agent_id: string | null;
  started_at_utc: string | null;
}

export interface OrchestratorStatusResponse {
  engine_running: boolean;
  slots: {
    max_concurrent_slots: number;
    active_slots: number;
    runtime_engine_status: string;
  };
  slot_details: SlotSnapshot[];
  task_counts_by_state: Record<string, number>;
  total_tasks: number;
  active_worktrees: number;
}

export interface ExecutionLogEntry {
  id: string;
  timestamp_utc: string;
  task_id: string;
  agent_id: string;
  slot_id: string | null;
  level: "DEBUG" | "INFO" | "WARNING" | "ERROR";
  event: string;
  detail: string;
}

export interface ExecutionLogListResponse {
  count: number;
  logs: ExecutionLogEntry[];
}

export interface AgentMessage {
  id: string;
  from_agent_id: string;
  to_agent_id: string;
  task_id: string | null;
  message_type: "handoff" | "question" | "review" | "status" | "alert";
  content: string;
  metadata: Record<string, unknown>;
  read: boolean;
  created_at_utc: string;
}

export interface AgentMessageListResponse {
  count: number;
  messages: AgentMessage[];
}

export interface WorktreeInfo {
  task_id: string;
  agent_id: string;
  project_id?: string | null;
  persistent?: boolean;
  path: string;
  branch: string | null;
  mode: "git_worktree" | "isolated_dir";
  locked_paths: string[];
  created_at_utc: string;
}

export interface WorktreeListResponse {
  count: number;
  worktrees: WorktreeInfo[];
}

export interface ProviderStatus {
  id: string;
  name: string;
  kind: "local" | "cloud";
  base_url: string;
  enabled: boolean;
  requires_api_key: boolean;
  api_key_env: string | null;
  api_key_configured: boolean;
  supports_discovery: boolean;
  supports_streaming: boolean;
}

export interface ProviderListResponse {
  count: number;
  providers: ProviderStatus[];
}

export interface ProviderHealthStatus {
  provider_id: string;
  name: string;
  kind: "local" | "cloud";
  healthy: boolean;
  status: "healthy" | "degraded" | "unconfigured" | "disabled" | "unreachable";
  latency_ms: number | null;
  error: string | null;
  checked_at_utc: string;
}

export interface ProviderHealthListResponse {
  count: number;
  healthy_count: number;
  providers: ProviderHealthStatus[];
}

export interface ModelStatus {
  id: string;
  provider_id: string;
  model_name: string;
  display_name: string;
  tier: string;
  capabilities: string[];
  context_window: number;
  estimated_vram_mb: number | null;
  cost_tier: string;
  latency_tier: "fast" | "balanced" | "slow";
  enabled: boolean;
  available: boolean;
  availability_reason: string;
}

export interface OllamaInstalledModel {
  name: string;
  model: string | null;
  size_bytes: number | null;
  parameter_size: string | null;
  quantization_level: string | null;
}

export interface OllamaConnectivityStatus {
  connected: boolean;
  base_url: string;
  version: string | null;
  installed_models: OllamaInstalledModel[];
  installed_count: number;
  error: string | null;
}

export interface ModelListResponse {
  count: number;
  models: ModelStatus[];
  ollama_connected: boolean;
  discovered_ollama_models: OllamaInstalledModel[];
}

export interface DiscoveredModel {
  provider_id: string;
  model_name: string;
  display_name: string | null;
  context_window: number | null;
  size_bytes: number | null;
  parameter_size: string | null;
  quantization_level: string | null;
}

export interface ModelDiscoveryResponse {
  total_discovered: number;
  providers: {
    provider_id: string;
    status: "ok" | "skipped" | "error";
    models: DiscoveredModel[];
    error: string | null;
  }[];
}

export interface RoutingRequest {
  task_complexity: TaskComplexity;
  required_capabilities: string[];
  min_context_window: number;
  prefer_local: boolean | null;
  allow_cloud: boolean;
  max_cost_tier: "free_local" | "paid_cloud";
  prefer_low_latency: boolean;
}

export interface RoutingDecision {
  selected_model: ModelStatus;
  selected_provider_id: string;
  score: number;
  reasons: string[];
  fallback_model_ids: string[];
  preferred_model_id?: string | null;
  preferred_model_available?: boolean;
  preferred_model_reason?: string | null;
  fallback_used?: boolean;
  vram_budget_mb: number;
  available_vram_mb: number | null;
  candidates_evaluated: {
    model_id: string;
    provider_id: string;
    eligible: boolean;
    score: number;
    reasons: string[];
  }[];
}

export interface ModelUsageEntry {
  provider_id: string;
  model: string;
  requests: number;
  failures: number;
  failure_rate?: number;
  prompt_tokens: number;
  completion_tokens: number;
  total_tokens: number;
  avg_latency_ms: number;
  avg_ttft_ms?: number | null;
  avg_tokens_per_second?: number | null;
  avg_load_duration_ms?: number | null;
}

export interface OllamaRunningStatus {
  connected: boolean;
  models: {
    name: string;
    model: string | null;
    size_bytes: number | null;
    size_vram_bytes: number | null;
    expires_at: string | null;
  }[];
  total_vram_mb: number;
  error: string | null;
}

export interface ModelUsageResponse {
  total_requests: number;
  entries: ModelUsageEntry[];
}

export interface ToolMetadata {
  id: string;
  name: string;
  category: "filesystem" | "terminal" | "browser" | "git" | "github" | "mcp" | "qa";
  description: string;
  input_schema: Record<string, unknown>;
  output_schema: Record<string, unknown>;
  required_permissions: string[];
  allowed_agent_ids: string[] | null;
  destructive: boolean;
  requires_approval: boolean;
  approval_action: string | null;
  timeout_seconds: number;
  source: string;
}

export interface ToolListResponse {
  count: number;
  tools: ToolMetadata[];
}

export interface ToolExecutionResult {
  tool_id: string;
  agent_id: string;
  task_id: string | null;
  success: boolean;
  output: Record<string, unknown>;
  duration_ms: number;
  audit_id: string;
}

export interface ToolAuditEntry {
  id: string;
  timestamp_utc: string;
  tool_id: string;
  agent_id: string;
  task_id: string | null;
  status: "succeeded" | "denied" | "approval_required" | "timeout" | "failed";
  duration_ms: number;
  arguments: Record<string, unknown>;
  error: string | null;
}

export interface ToolAuditListResponse {
  count: number;
  logs: ToolAuditEntry[];
}

export interface MCPServerStatus {
  id: string;
  name: string;
  transport: "stdio" | "http" | "in_memory";
  enabled: boolean;
  read_only: boolean;
  requires_approval: boolean;
  connected: boolean;
  discovered_tools: string[];
  missing_env: string[];
  error: string | null;
}

export interface MCPServerListResponse {
  count: number;
  servers: MCPServerStatus[];
}

export interface MCPDiscoverResponse {
  server_id: string;
  connected: boolean;
  registered_tool_ids: string[];
  error: string | null;
}

export interface GitHubAuthStatus {
  token_configured: boolean;
  authenticated: boolean;
  username: string | null;
  scopes: string[];
  github_write_enabled: boolean;
  error: string | null;
}

export interface GitHubRepoSummary {
  full_name: string;
  name: string;
  owner: string;
  description: string | null;
  default_branch: string;
  private: boolean;
  language: string | null;
  stargazers_count: number;
  open_issues_count: number;
  html_url: string;
}

export interface GitHubRepoDiscoveryResponse {
  count: number;
  repositories: GitHubRepoSummary[];
}

export interface GitHubContentItem {
  name: string;
  path: string;
  type: string;
  size: number | null;
  sha?: string | null;
}

export interface GitHubBrowseResponse {
  owner: string;
  repo: string;
  path: string;
  ref: string | null;
  kind: "dir" | "file";
  entries: GitHubContentItem[];
  content: string | null;
}

export interface GitHubRepoAnalysisResponse {
  repository: GitHubRepoSummary;
  branches: string[];
  recent_commits: { sha: string; message: string; author: string | null }[];
  open_pull_requests: { number: number; title: string; head: string | null; base: string | null }[];
  open_issues: { number: number; title: string; state: string }[];
  root_entries: { name: string; path: string; type: string; size: number | null }[];
}

export interface GitBranchListResponse {
  current_branch: string | null;
  branches: string[];
}

export interface GitDiffSummaryResponse {
  target_path: string;
  branch: string | null;
  staged_files: string[];
  unstaged_files: string[];
  untracked_files: string[];
  diff_stat: string;
  diff_text: string;
}

export interface CommitProposalResponse {
  proposed_message: string;
  changed_files: string[];
  diff_stat: string;
}

export interface GitCommitResponse {
  committed: boolean;
  commit_sha: string;
  branch: string | null;
  message: string;
  files_committed: string[];
}

export interface PullRequestDetailResponse {
  number: number;
  title: string;
  state: string;
  draft: boolean;
  head_branch: string;
  base_branch: string;
  html_url: string;
  mergeable: boolean | null;
  reviews: { id: number; state: string; user: string | null; body: string | null }[];
  status_state: string | null;
  changed_files: string[];
}

export interface OrchestratorSSEEvent {
  type: string;
  timestamp_utc?: string;
  task_id?: string;
  task_ids?: string[];
  state?: string;
  status?: OrchestratorStatusResponse;
  message?: CommandMessageRecord;
}

export type CommandMessageKind =
  | "instruction"
  | "plan"
  | "task_accepted"
  | "work_started"
  | "progress"
  | "files_modified"
  | "tool_execution"
  | "test_result"
  | "question"
  | "blocker"
  | "completion"
  | "handoff"
  | "error"
  | "approval_request"
  | "user_reply";

export interface ProjectRecord {
  id: string;
  name: string;
  description: string;
  repo_path: string;
  context_id: string;
  created_at_utc: string;
  updated_at_utc: string;
}

export interface ConversationRecord {
  id: string;
  project_id: string;
  title: string;
  created_at_utc: string;
  updated_at_utc: string;
}

export interface CommandMessageRecord {
  id: string;
  conversation_id: string;
  project_id: string;
  sender_type: "user" | "coordinator" | "agent" | "system";
  sender_id: string;
  sender_name: string;
  model_id: string | null;
  provider_id: string | null;
  message_kind: CommandMessageKind;
  content: string;
  task_id: string | null;
  metadata: Record<string, unknown>;
  created_at_utc: string;
}

export interface ConversationDetailResponse {
  project: ProjectRecord;
  conversation: ConversationRecord;
  messages: CommandMessageRecord[];
  tasks: TaskRecord[];
}

export interface CommandTurnResponse {
  user_message: CommandMessageRecord;
  coordinator_message: CommandMessageRecord | null;
  created_tasks: TaskRecord[];
}
