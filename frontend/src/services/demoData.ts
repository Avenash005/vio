import type {
  AgentListResponse,
  AgentStatusListResponse,
  HealthResponse,
  ModelListResponse,
  ModelUsageResponse,
  OrchestratorStatusResponse,
  ProviderHealthListResponse,
  SystemSummaryResponse,
  TaskListResponse,
} from "../types/api";

// Explicitly labeled fallback fixtures used ONLY when the user toggles Demo Mode.
export const DEMO_HEALTH: HealthResponse = {
  status: "ok",
  service: "Violet Orchestrator (Demo Mode)",
  organization: "Violet Star",
  version: "0.7.1",
  phase: 12,
  environment: "demo",
  timestamp_utc: "2026-12-05T18:00:00Z",
  agents_registered: 9,
  providers_registered: 5,
  models_configured: 6,
};

export const DEMO_SYSTEM: SystemSummaryResponse = {
  host: {
    os_name: "Windows",
    os_release: "11",
    os_version: "10.0.26100",
    python_version: "3.12.10",
    cpu: {
      physical_cores: 16,
      logical_cores: 24,
      architecture: "AMD64",
      processor: "Intel Core i7-14650HX",
    },
    memory: { total_mb: 32387, available_mb: 18400, used_percent: 43.2 },
    gpu: {
      available: true,
      probe_method: "demo",
      devices: [
        { name: "NVIDIA GeForce RTX 4060 Laptop GPU", total_vram_mb: 8188, free_vram_mb: 7500 },
      ],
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
    require_approval_for: ["delete_files", "git_commit", "github_push", "merge_pull_request"],
  },
};

export const DEMO_AGENTS: AgentListResponse = {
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
      .map((s) => s[0]!.toUpperCase() + s.slice(1))
      .join(" "),
    role: id,
    description: `Demo definition for ${id}`,
    responsibilities: ["Demo mode placeholder"],
    capabilities: ["demo"],
    preferred_tier: "coding",
    model_profile_id: null,
    permissions: ["repo:read"],
    approval_required_for: ["delete_files"],
    system_prompt: "Demo system prompt",
  })),
};

export const DEMO_AGENT_STATUS: AgentStatusListResponse = {
  count: 9,
  active_slots: 1,
  max_concurrent_slots: 5,
  agents: DEMO_AGENTS.agents.map((a, idx) => ({
    agent_id: a.id,
    name: a.name,
    role: a.role,
    state: idx === 2 ? "running" : "idle",
    current_task_id: idx === 2 ? "demo-task-1" : null,
    assigned_model_id: idx === 2 ? "local-coder-light" : null,
    assigned_provider_id: idx === 2 ? "ollama" : null,
    tasks_completed: idx === 0 ? 2 : 0,
    tasks_failed: 0,
    last_activity_utc: "2026-12-05T18:00:00Z",
  })),
};

export const DEMO_ORCH_STATUS: OrchestratorStatusResponse = {
  engine_running: true,
  slots: { max_concurrent_slots: 5, active_slots: 1, runtime_engine_status: "running" },
  slot_details: [
    {
      slot_id: "slot_0",
      busy: true,
      task_id: "demo-task-1",
      agent_id: "backend_engineer",
      started_at_utc: "2026-12-05T18:00:00Z",
    },
    { slot_id: "slot_1", busy: false, task_id: null, agent_id: null, started_at_utc: null },
    { slot_id: "slot_2", busy: false, task_id: null, agent_id: null, started_at_utc: null },
    { slot_id: "slot_3", busy: false, task_id: null, agent_id: null, started_at_utc: null },
    { slot_id: "slot_4", busy: false, task_id: null, agent_id: null, started_at_utc: null },
  ],
  task_counts_by_state: { RUNNING: 1, COMPLETED: 2 },
  total_tasks: 3,
  active_worktrees: 1,
};

export const DEMO_TASKS: TaskListResponse = {
  count: 1,
  tasks: [
    {
      id: "demo-task-1",
      title: "Demo: Inspect FastAPI Routes",
      description: "Sample task shown only while Demo Mode is enabled.",
      assigned_agent_id: "backend_engineer",
      priority: 80,
      complexity: "medium",
      required_capabilities: ["fastapi"],
      requested_actions: [],
      approved_actions: [],
      target_paths: ["backend/app/main.py"],
      dependencies: [],
      tool_calls: [],
      context_id: "default",
      require_worktree: true,
      timeout_seconds: 120,
      max_retries: 2,
      retry_count: 0,
      prefer_local: true,
      allow_cloud: true,
      preferred_model_id: null,
      post_completion_state: "COMPLETED",
      state: "RUNNING",
      assigned_model_id: "local-coder-light",
      assigned_provider_id: "ollama",
      slot_id: "slot_0",
      worktree_path: "workspace/wt-demo-task-1",
      worktree_branch: "violet/demo-task-1",
      result: null,
      error: null,
      approval_reason: null,
      created_at_utc: "2026-12-05T18:00:00Z",
      updated_at_utc: "2026-12-05T18:00:00Z",
      started_at_utc: "2026-12-05T18:00:00Z",
      completed_at_utc: null,
    },
  ],
};

export const DEMO_PROVIDERS_HEALTH: ProviderHealthListResponse = {
  count: 5,
  healthy_count: 1,
  providers: [
    {
      provider_id: "ollama",
      name: "Ollama (Local)",
      kind: "local",
      healthy: true,
      status: "healthy",
      latency_ms: 12.4,
      error: null,
      checked_at_utc: "2026-12-05T18:00:00Z",
    },
    {
      provider_id: "openai",
      name: "OpenAI",
      kind: "cloud",
      healthy: false,
      status: "unconfigured",
      latency_ms: null,
      error: "Missing OPENAI_API_KEY",
      checked_at_utc: "2026-12-05T18:00:00Z",
    },
  ],
};

export const DEMO_MODELS: ModelListResponse = {
  count: 1,
  ollama_connected: true,
  discovered_ollama_models: [],
  models: [
    {
      id: "local-coder-light",
      provider_id: "ollama",
      model_name: "qwen2.5-coder:7b",
      display_name: "Qwen 2.5 Coder 7B (Demo)",
      tier: "coding",
      capabilities: ["coding", "streaming"],
      context_window: 32768,
      estimated_vram_mb: 5200,
      cost_tier: "free_local",
      latency_tier: "balanced",
      enabled: true,
      available: true,
      availability_reason: "Demo mode",
    },
  ],
};

export const DEMO_USAGE: ModelUsageResponse = {
  total_requests: 4,
  entries: [
    {
      provider_id: "ollama",
      model: "qwen2.5-coder:7b",
      requests: 4,
      failures: 0,
      prompt_tokens: 420,
      completion_tokens: 180,
      total_tokens: 600,
      avg_latency_ms: 215.5,
    },
  ],
};
