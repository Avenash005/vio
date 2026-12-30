import { useEffect, useState, type FormEvent } from "react";
import { useMutation, useQuery, useQueryClient } from "@tanstack/react-query";
import {
  Bot,
  Check,
  ChevronDown,
  ChevronUp,
  Cpu,
  FolderPlus,
  MessageSquarePlus,
  Pause,
  Play,
  Send,
  ShieldAlert,
  Sparkles,
  StopCircle,
  Terminal,
  User,
  X,
} from "lucide-react";
import { Badge, statusToTone } from "../components/ui/Badge";
import { Button } from "../components/ui/Button";
import { ConfirmModal } from "../components/ui/ConfirmModal";
import { EmptyState, ErrorBanner, LoadingPanel } from "../components/ui/StatePanels";
import {
  useAgentsQuery,
  useAgentsStatusQuery,
  useModelsQuery,
  useProvidersHealthQuery,
} from "../hooks/useVioletQueries";
import { violetApi } from "../services/api";
import { useAppStore } from "../stores/appStore";
import type { TaskRecord } from "../types/api";
import { formatRelativeTime } from "../utils/format";

export function CommandSpacePage() {
  const queryClient = useQueryClient();
  const demoMode = useAppStore((s) => s.demoMode);
  const pollInterval = useAppStore((s) => s.pollIntervalMs);
  const activeProjectId = useAppStore((s) => s.activeProjectId);
  const setActiveProjectId = useAppStore((s) => s.setActiveProjectId);
  const activeConversationId = useAppStore((s) => s.activeConversationId);
  const setActiveConversationId = useAppStore((s) => s.setActiveConversationId);

  const [showNewProject, setShowNewProject] = useState(false);
  const [newProjectName, setNewProjectName] = useState("");
  const [showNewConv, setShowNewConv] = useState(false);
  const [newConvTitle, setNewConvTitle] = useState("");

  const [targetAgent, setTargetAgent] = useState("coordinator");
  const [composerText, setComposerText] = useState("");
  const [showTasksDrawer, setShowTasksDrawer] = useState(true);
  const [expandedLogTaskId, setExpandedLogTaskId] = useState<string | null>(null);
  const [approvalModal, setApprovalModal] = useState<{
    kind: "approve" | "reject";
    task: TaskRecord;
  } | null>(null);

  const projectsQuery = useQuery({
    queryKey: ["command", "projects", demoMode],
    queryFn: () =>
      demoMode
        ? Promise.resolve({ count: 0, projects: [] })
        : violetApi.listProjects(),
  });

  const conversationsQuery = useQuery({
    queryKey: ["command", "conversations", activeProjectId, demoMode],
    queryFn: () =>
      demoMode
        ? Promise.resolve({ count: 0, conversations: [] })
        : violetApi.listConversations(activeProjectId),
    enabled: Boolean(activeProjectId) && !demoMode,
  });

  useEffect(() => {
    const convs = conversationsQuery.data?.conversations ?? [];
    if (convs.length > 0 && !convs.some((c) => c.id === activeConversationId)) {
      setActiveConversationId(convs[0]!.id);
    }
  }, [conversationsQuery.data, activeConversationId, setActiveConversationId]);

  const detailQuery = useQuery({
    queryKey: ["command", "conversation-detail", activeConversationId, demoMode],
    queryFn: () => violetApi.getConversationDetail(activeConversationId),
    enabled: Boolean(activeConversationId) && !demoMode,
    refetchInterval: demoMode ? false : pollInterval,
  });

  const agentsQuery = useAgentsQuery();
  const agentStatusesQuery = useAgentsStatusQuery();
  const modelsQuery = useModelsQuery();
  const providersHealthQuery = useProvidersHealthQuery();

  const expandedLogsQuery = useQuery({
    queryKey: ["orchestrator", "task-logs", expandedLogTaskId, demoMode],
    queryFn: () => violetApi.getTaskLogs(expandedLogTaskId!),
    enabled: Boolean(expandedLogTaskId) && !demoMode,
    refetchInterval: demoMode ? false : pollInterval,
  });

  const createProjectMutation = useMutation({
    mutationFn: () => violetApi.createProject({ name: newProjectName.trim() }),
    onSuccess: (created) => {
      setNewProjectName("");
      setShowNewProject(false);
      setActiveProjectId(created.id);
      void queryClient.invalidateQueries({ queryKey: ["command"] });
    },
  });

  const createConvMutation = useMutation({
    mutationFn: () => violetApi.createConversation(activeProjectId, newConvTitle.trim()),
    onSuccess: (created) => {
      setNewConvTitle("");
      setShowNewConv(false);
      setActiveConversationId(created.id);
      void queryClient.invalidateQueries({ queryKey: ["command", "conversations"] });
    },
  });

  const sendMessageMutation = useMutation({
    mutationFn: () =>
      violetApi.sendCommandMessage(activeConversationId, {
        content: composerText.trim(),
        target_agent_id: targetAgent,
        create_tasks: true,
      }),
    onSuccess: () => {
      setComposerText("");
      void queryClient.invalidateQueries({ queryKey: ["command"] });
      void queryClient.invalidateQueries({ queryKey: ["orchestrator"] });
      void queryClient.invalidateQueries({ queryKey: ["agents"] });
    },
  });

  const assignModelMutation = useMutation({
    mutationFn: (vars: { agentId: string; modelProfileId: string | null }) =>
      violetApi.assignAgentModel(vars.agentId, vars.modelProfileId),
    onSuccess: () => {
      void queryClient.invalidateQueries({ queryKey: ["agents"] });
    },
  });

  const pauseMutation = useMutation({
    mutationFn: (taskId: string) => violetApi.pauseTask(taskId),
    onSuccess: () => {
      void queryClient.invalidateQueries({ queryKey: ["command"] });
      void queryClient.invalidateQueries({ queryKey: ["orchestrator"] });
    },
  });

  const resumeMutation = useMutation({
    mutationFn: (taskId: string) => violetApi.resumeTask(taskId),
    onSuccess: () => {
      void queryClient.invalidateQueries({ queryKey: ["command"] });
      void queryClient.invalidateQueries({ queryKey: ["orchestrator"] });
    },
  });

  const cancelMutation = useMutation({
    mutationFn: (taskId: string) => violetApi.cancelTask(taskId),
    onSuccess: () => {
      void queryClient.invalidateQueries({ queryKey: ["command"] });
      void queryClient.invalidateQueries({ queryKey: ["orchestrator"] });
    },
  });

  const reassignMutation = useMutation({
    mutationFn: (vars: { taskId: string; agentId: string }) =>
      violetApi.reassignTask(vars.taskId, vars.agentId),
    onSuccess: () => {
      void queryClient.invalidateQueries({ queryKey: ["command"] });
      void queryClient.invalidateQueries({ queryKey: ["orchestrator"] });
    },
  });

  const approveMutation = useMutation({
    mutationFn: (vars: { taskId: string; approve: boolean; approvedBy: string }) =>
      violetApi.approveTask(vars.taskId, vars.approve, vars.approvedBy),
    onSuccess: () => {
      setApprovalModal(null);
      void queryClient.invalidateQueries({ queryKey: ["command"] });
      void queryClient.invalidateQueries({ queryKey: ["orchestrator"] });
    },
  });

  const handleSend = (e: FormEvent) => {
    e.preventDefault();
    if (!composerText.trim() || !activeConversationId || demoMode) return;
    sendMessageMutation.mutate();
  };

  const statusMap = new Map(
    (agentStatusesQuery.data?.agents ?? []).map((s) => [s.agent_id, s])
  );
  const providerHealthMap = new Map(
    (providersHealthQuery.data?.providers ?? []).map((p) => [p.provider_id, p])
  );
  const models = modelsQuery.data?.models ?? [];
  const messages = detailQuery.data?.messages ?? [];
  const tasks = detailQuery.data?.tasks ?? [];
  const pendingApprovalTasks = tasks.filter((t) => t.state === "WAITING_FOR_APPROVAL");

  const anyError =
    projectsQuery.error ??
    detailQuery.error ??
    sendMessageMutation.error ??
    assignModelMutation.error ??
    pauseMutation.error ??
    resumeMutation.error ??
    cancelMutation.error ??
    reassignMutation.error ??
    approveMutation.error;

  return (
    <div className="space-y-4">
      <div className="flex flex-wrap items-center justify-between gap-2">
        <div>
          <h1 className="text-xl font-semibold tracking-tight text-slate-100">
            Multi-AI Command Space
          </h1>
          <p className="text-xs text-slate-400">
            Shared workspace for the Chief AI Coordinator and all 9 specialized engineering agents.
          </p>
        </div>
        <Button
          size="sm"
          variant="secondary"
          onClick={() => setShowTasksDrawer((v) => !v)}
        >
          <Terminal className="h-3.5 w-3.5 text-violetstar-400" />
          Tasks & Logs ({tasks.length})
          {showTasksDrawer ? (
            <ChevronUp className="h-3.5 w-3.5" />
          ) : (
            <ChevronDown className="h-3.5 w-3.5" />
          )}
        </Button>
      </div>

      {anyError && <ErrorBanner message={anyError.message} />}

      <div className="grid min-w-0 grid-cols-1 items-start gap-4 xl:grid-cols-12">
        {/* Left Sidebar: Projects & Conversations */}
        <aside className="space-y-4 rounded-xl border border-charcoal-700 bg-charcoal-900/90 p-4 xl:col-span-3">
          <div>
            <div className="mb-2 flex items-center justify-between">
              <h2 className="text-xs font-semibold uppercase tracking-wider text-slate-400">
                Projects
              </h2>
              <button
                type="button"
                aria-label="New project"
                onClick={() => setShowNewProject((v) => !v)}
                className="rounded p-1 text-slate-400 hover:bg-charcoal-800 hover:text-violetstar-400"
              >
                <FolderPlus className="h-4 w-4" />
              </button>
            </div>
            {showNewProject && (
              <form
                onSubmit={(e) => {
                  e.preventDefault();
                  if (!newProjectName.trim() || demoMode) return;
                  createProjectMutation.mutate();
                }}
                className="mb-2 flex gap-1.5"
              >
                <input
                  type="text"
                  value={newProjectName}
                  onChange={(e) => setNewProjectName(e.target.value)}
                  placeholder="Project name..."
                  className="min-w-0 flex-1 rounded border border-charcoal-700 bg-charcoal-950 px-2 py-1 text-xs text-slate-100"
                />
                <Button size="sm" type="submit" variant="primary" disabled={demoMode}>
                  Add
                </Button>
              </form>
            )}
            <div className="space-y-1">
              {(projectsQuery.data?.projects ?? []).map((proj) => (
                <button
                  key={proj.id}
                  type="button"
                  onClick={() => setActiveProjectId(proj.id)}
                  className={`w-full rounded-lg border px-2.5 py-2 text-left text-xs transition-colors ${
                    activeProjectId === proj.id
                      ? "border-violetstar-500/40 bg-violetstar-600/15 text-slate-100"
                      : "border-transparent text-slate-300 hover:bg-charcoal-800"
                  }`}
                >
                  <p className="truncate font-medium">{proj.name}</p>
                  <p className="truncate font-mono text-[10px] text-slate-500">{proj.id}</p>
                </button>
              ))}
            </div>
          </div>

          <div className="border-t border-charcoal-700 pt-3">
            <div className="mb-2 flex items-center justify-between">
              <h2 className="text-xs font-semibold uppercase tracking-wider text-slate-400">
                Conversations
              </h2>
              <button
                type="button"
                aria-label="New conversation"
                onClick={() => setShowNewConv((v) => !v)}
                className="rounded p-1 text-slate-400 hover:bg-charcoal-800 hover:text-violetstar-400"
              >
                <MessageSquarePlus className="h-4 w-4" />
              </button>
            </div>
            {showNewConv && (
              <form
                onSubmit={(e) => {
                  e.preventDefault();
                  if (!newConvTitle.trim() || demoMode) return;
                  createConvMutation.mutate();
                }}
                className="mb-2 flex gap-1.5"
              >
                <input
                  type="text"
                  value={newConvTitle}
                  onChange={(e) => setNewConvTitle(e.target.value)}
                  placeholder="Conversation title..."
                  className="min-w-0 flex-1 rounded border border-charcoal-700 bg-charcoal-950 px-2 py-1 text-xs text-slate-100"
                />
                <Button size="sm" type="submit" variant="primary" disabled={demoMode}>
                  Add
                </Button>
              </form>
            )}
            <div className="space-y-1">
              {(conversationsQuery.data?.conversations ?? []).map((conv) => (
                <button
                  key={conv.id}
                  type="button"
                  onClick={() => setActiveConversationId(conv.id)}
                  className={`w-full rounded-lg border px-2.5 py-2 text-left text-xs transition-colors ${
                    activeConversationId === conv.id
                      ? "border-violetstar-500/40 bg-charcoal-850 text-violetstar-400"
                      : "border-transparent text-slate-300 hover:bg-charcoal-800"
                  }`}
                >
                  <p className="truncate font-medium">{conv.title}</p>
                  <p className="truncate font-mono text-[10px] text-slate-500">
                    {formatRelativeTime(conv.updated_at_utc)}
                  </p>
                </button>
              ))}
            </div>
          </div>
        </aside>

        {/* Main Panel: Shared AI Conversation + Task Details + Composer */}
        <section className="flex h-[min(760px,calc(100dvh-180px))] min-h-[420px] min-w-0 flex-col overflow-hidden rounded-xl border border-charcoal-700 bg-charcoal-900/90 xl:col-span-6">
          <div className="flex flex-wrap items-center justify-between gap-2 border-b border-charcoal-700 px-4 py-3">
            <div>
              <h2 className="text-sm font-semibold text-slate-100">
                {detailQuery.data?.conversation.title ?? "Main Command Space"}
              </h2>
              <p className="text-[11px] text-slate-400">
                Project: {detailQuery.data?.project.name ?? activeProjectId}
              </p>
            </div>
            <Badge tone="violet">
              <Sparkles className="h-3 w-3" />
              Chief AI Coordinator Active
            </Badge>
          </div>

          {pendingApprovalTasks.length > 0 && (
            <div className="border-b border-amber-500/30 bg-amber-500/10 px-4 py-2.5 text-xs">
              {pendingApprovalTasks.map((t) => (
                <div key={t.id} className="flex flex-wrap items-center justify-between gap-2 py-1">
                  <div className="flex items-center gap-2 text-amber-200">
                    <ShieldAlert className="h-4 w-4 shrink-0 text-amber-400" />
                    <span>
                      <strong>{t.assigned_agent_id}</strong> awaits approval for{" "}
                      <span className="font-mono">{t.title}</span>:{" "}
                      {t.approval_reason ?? "sensitive action"}
                    </span>
                  </div>
                  <div className="flex gap-1.5">
                    <Button
                      size="sm"
                      variant="primary"
                      onClick={() => setApprovalModal({ kind: "approve", task: t })}
                    >
                      <Check className="h-3 w-3" />
                      Approve
                    </Button>
                    <Button
                      size="sm"
                      variant="danger"
                      onClick={() => setApprovalModal({ kind: "reject", task: t })}
                    >
                      <X className="h-3 w-3" />
                      Reject
                    </Button>
                  </div>
                </div>
              ))}
            </div>
          )}

          {showTasksDrawer && tasks.length > 0 && (
            <div className="max-h-56 overflow-y-auto border-b border-charcoal-700 bg-charcoal-950/60 p-3">
              <p className="mb-2 text-[11px] font-semibold uppercase tracking-wider text-slate-400">
                Active & Recent Tasks
              </p>
              <div className="space-y-2">
                {tasks.map((task) => (
                  <div
                    key={task.id}
                    className="rounded-lg border border-charcoal-700 bg-charcoal-900 p-2.5 text-xs"
                  >
                    <div className="flex flex-wrap items-center justify-between gap-2">
                      <div>
                        <span className="font-medium text-slate-100">{task.title}</span>
                        <span className="ml-2 font-mono text-[11px] text-slate-400">
                          {task.assigned_agent_id} • {task.assigned_model_id ?? "auto"}
                        </span>
                      </div>
                      <div className="flex flex-wrap items-center gap-1.5">
                        <Badge tone={statusToTone(task.state)}>{task.state}</Badge>
                        {(task.state === "RUNNING" || task.state === "ASSIGNED") && (
                          <Button
                            size="sm"
                            variant="secondary"
                            aria-label={`Pause ${task.id}`}
                            onClick={() => pauseMutation.mutate(task.id)}
                          >
                            <Pause className="h-3 w-3" />
                          </Button>
                        )}
                        {task.state === "PAUSED" && (
                          <Button
                            size="sm"
                            variant="primary"
                            aria-label={`Resume ${task.id}`}
                            onClick={() => resumeMutation.mutate(task.id)}
                          >
                            <Play className="h-3 w-3" />
                          </Button>
                        )}
                        {!["COMPLETED", "CANCELLED", "RUNNING"].includes(task.state) && (
                          <select
                            aria-label={`Reassign ${task.id}`}
                            value={task.assigned_agent_id}
                            onChange={(e) =>
                              reassignMutation.mutate({
                                taskId: task.id,
                                agentId: e.target.value,
                              })
                            }
                            className="rounded border border-charcoal-700 bg-charcoal-950 px-1.5 py-1 text-[11px] text-slate-200"
                          >
                            {(agentsQuery.data?.agents ?? []).map((a) => (
                              <option key={a.id} value={a.id}>
                                {a.name}
                              </option>
                            ))}
                          </select>
                        )}
                        {!["COMPLETED", "CANCELLED"].includes(task.state) && (
                          <Button
                            size="sm"
                            variant="danger"
                            aria-label={`Cancel ${task.id}`}
                            onClick={() => cancelMutation.mutate(task.id)}
                          >
                            <StopCircle className="h-3 w-3" />
                          </Button>
                        )}
                        <Button
                          size="sm"
                          variant="ghost"
                          onClick={() =>
                            setExpandedLogTaskId((cur) => (cur === task.id ? null : task.id))
                          }
                        >
                          Logs
                        </Button>
                      </div>
                    </div>
                    {expandedLogTaskId === task.id && (
                      <div className="mt-2 space-y-1 border-t border-charcoal-700 pt-2 font-mono text-[11px] text-slate-300">
                        {(expandedLogsQuery.data?.logs ?? []).map((l) => (
                          <div key={l.id}>
                            [{formatRelativeTime(l.timestamp_utc)}] {l.event}: {l.detail}
                          </div>
                        ))}
                        {(expandedLogsQuery.data?.logs ?? []).length === 0 && (
                          <div className="text-slate-500">No execution logs yet.</div>
                        )}
                      </div>
                    )}
                  </div>
                ))}
              </div>
            </div>
          )}

          {/* Shared Conversation Timeline */}
          <div className="min-h-0 min-w-0 flex-1 space-y-3 overflow-x-hidden overflow-y-auto overscroll-contain p-4" role="log" aria-label="Conversation messages">
            {detailQuery.isLoading ? (
              <LoadingPanel label="Loading conversation history..." />
            ) : messages.length > 0 ? (
              messages.map((msg) => {
                const isUser = msg.sender_type === "user";
                return (
                  <div
                    key={msg.id}
                    className={`min-w-0 rounded-xl border p-3.5 text-xs ${
                      isUser
                        ? "ml-6 border-violetstar-500/40 bg-violetstar-600/15"
                        : msg.sender_type === "coordinator"
                        ? "border-violetstar-600/30 bg-charcoal-850"
                        : "border-charcoal-700 bg-charcoal-950/70"
                    }`}
                  >
                    <div className="mb-1.5 flex flex-wrap items-center justify-between gap-2">
                      <div className="flex flex-wrap items-center gap-2">
                        <span className="inline-flex items-center gap-1 font-semibold text-slate-100">
                          {isUser ? (
                            <User className="h-3.5 w-3.5 text-violetstar-400" />
                          ) : (
                            <Bot className="h-3.5 w-3.5 text-violetstar-400" />
                          )}
                          {msg.sender_name}
                        </span>
                        <Badge tone={statusToTone(msg.message_kind)}>{msg.message_kind}</Badge>
                        {msg.model_id && (
                          <Badge tone="neutral">
                            <Cpu className="h-3 w-3 text-violetstar-400" />
                            {msg.model_id}
                            {msg.provider_id ? ` (${msg.provider_id})` : ""}
                          </Badge>
                        )}
                      </div>
                      <span className="font-mono text-[11px] text-slate-500">
                        {formatRelativeTime(msg.created_at_utc)}
                      </span>
                    </div>
                    <p className="whitespace-pre-wrap break-words [overflow-wrap:anywhere] leading-relaxed text-slate-200">
                      {msg.content}
                    </p>
                  </div>
                );
              })
            ) : (
              <EmptyState
                title="Command Space Ready"
                description="Send an engineering instruction to the Chief AI Coordinator or address any specialized agent directly."
              />
            )}
          </div>

          {/* Bottom Message Composer */}
          <form
            onSubmit={handleSend}
            className="shrink-0 border-t border-charcoal-700 bg-charcoal-950/60 p-3"
          >
            <div className="mb-2 flex flex-wrap items-center gap-2 text-xs">
              <label className="text-slate-400" htmlFor="command-target-select">
                Recipient:
              </label>
              <select
                id="command-target-select"
                value={targetAgent}
                onChange={(e) => setTargetAgent(e.target.value)}
                className="rounded-lg border border-charcoal-700 bg-charcoal-900 px-2.5 py-1 text-xs text-slate-100"
              >
                <option value="coordinator">Chief AI Coordinator (Auto-Plan & Delegate)</option>
                {(agentsQuery.data?.agents ?? []).map((a) => (
                  <option key={a.id} value={a.id}>
                    Direct: {a.name}
                  </option>
                ))}
              </select>
            </div>
            <div className="flex gap-2">
              <textarea
                rows={2}
                value={composerText}
                onChange={(e) => setComposerText(e.target.value)}
                placeholder="Instruct Chief AI Coordinator or a specific agent..."
                className="min-w-0 flex-1 resize-none rounded-lg border border-charcoal-700 bg-charcoal-900 px-3 py-2 text-sm text-slate-100 focus:border-violetstar-500 focus:outline-none"
              />
              <Button
                type="submit"
                variant="primary"
                disabled={!composerText.trim() || sendMessageMutation.isPending || demoMode}
              >
                <Send className="h-4 w-4" />
                {sendMessageMutation.isPending ? "Sending..." : "Send"}
              </Button>
            </div>
          </form>
        </section>

        {/* Right Sidebar: Agents, Live Status & Editable Model Assignments */}
        <aside className="space-y-3 rounded-xl border border-charcoal-700 bg-charcoal-900/90 p-4 xl:col-span-3">
          <div>
            <h2 className="text-xs font-semibold uppercase tracking-wider text-slate-400">
              Agent & Model Assignments
            </h2>
            <p className="mt-0.5 text-[11px] text-slate-500">
              Live editable without restarting Violet
            </p>
          </div>

          <div className="max-h-[560px] space-y-2.5 overflow-y-auto pr-1">
            {(agentsQuery.data?.agents ?? []).map((agent) => {
              const live = statusMap.get(agent.id);
              const currentModelId = live?.assigned_model_id ?? agent.model_profile_id ?? "";
              const currentModelObj = models.find((m) => m.id === currentModelId);
              const provHealth = currentModelObj
                ? providerHealthMap.get(currentModelObj.provider_id)
                : undefined;

              return (
                <div
                  key={agent.id}
                  className="rounded-lg border border-charcoal-700 bg-charcoal-950/60 p-2.5 text-xs"
                >
                  <div className="flex items-center justify-between gap-2">
                    <span className="font-semibold text-slate-100">{agent.name}</span>
                    <Badge tone={statusToTone(live?.state ?? "idle")}>
                      {live?.state ?? "idle"}
                    </Badge>
                  </div>
                  <p className="mt-0.5 font-mono text-[10px] text-slate-500">
                    Done: {live?.tasks_completed ?? 0} • Task: {live?.current_task_id ?? "—"}
                  </p>
                  <label className="mt-2 block text-[11px] text-slate-400">
                    Assigned Model
                    <select
                      aria-label={`Model for ${agent.name}`}
                      value={currentModelId}
                      disabled={assignModelMutation.isPending || demoMode}
                      onChange={(e) =>
                        assignModelMutation.mutate({
                          agentId: agent.id,
                          modelProfileId: e.target.value || null,
                        })
                      }
                      className="mt-1 w-full rounded border border-charcoal-700 bg-charcoal-900 px-2 py-1 text-xs text-slate-100"
                    >
                      <option value="">Auto (ModelRouter)</option>
                      {models.map((m) => (
                        <option key={m.id} value={m.id}>
                          {m.display_name} ({m.provider_id} • {Math.round(m.context_window / 1000)}k
                          {m.available ? "" : " • unconfigured"})
                        </option>
                      ))}
                    </select>
                  </label>
                  {currentModelObj && (
                    <div className="mt-1.5 flex flex-wrap items-center gap-1 text-[10px] text-slate-400">
                      <Badge tone={provHealth?.healthy ? "success" : "warning"}>
                        {currentModelObj.provider_id}: {provHealth?.status ?? "unknown"}
                      </Badge>
                      <span>{currentModelObj.capabilities.join(", ")}</span>
                    </div>
                  )}
                </div>
              );
            })}
          </div>
        </aside>
      </div>

      <ConfirmModal
        open={approvalModal !== null}
        title={approvalModal?.kind === "approve" ? "Approve Sensitive Operation" : "Reject Operation"}
        description={
          approvalModal
            ? `${approvalModal.kind === "approve" ? "Approve" : "Reject"} task '${approvalModal.task.title}' (${approvalModal.task.approval_reason ?? "approval required"})?`
            : ""
        }
        confirmLabel={approvalModal?.kind === "approve" ? "Approve & Resume" : "Reject"}
        danger={approvalModal?.kind === "reject"}
        requireApproverInput={true}
        onCancel={() => setApprovalModal(null)}
        onConfirm={(approver) => {
          if (!approvalModal) return;
          approveMutation.mutate({
            taskId: approvalModal.task.id,
            approve: approvalModal.kind === "approve",
            approvedBy: approver,
          });
        }}
      />
    </div>
  );
}
