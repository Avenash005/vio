import { useEffect, useState, type FormEvent } from "react";
import { useMutation, useQuery, useQueryClient } from "@tanstack/react-query";
import { Check, MessageSquare, Plus, StopCircle, X } from "lucide-react";
import { useSearchParams } from "react-router-dom";
import { Badge, statusToTone } from "../components/ui/Badge";
import { Button } from "../components/ui/Button";
import { Card } from "../components/ui/Card";
import { ConfirmModal } from "../components/ui/ConfirmModal";
import { EmptyState, ErrorBanner, LoadingPanel } from "../components/ui/StatePanels";
import { useAgentsQuery, useTasksQuery } from "../hooks/useVioletQueries";
import { violetApi } from "../services/api";
import { useAppStore } from "../stores/appStore";
import type { TaskComplexity, TaskRecord, TaskState } from "../types/api";
import { formatRelativeTime } from "../utils/format";

const TASK_STATES: (TaskState | "ALL")[] = [
  "ALL",
  "RECEIVED",
  "PLANNED",
  "QUEUED",
  "ASSIGNED",
  "RUNNING",
  "TESTING",
  "REVIEW",
  "APPROVAL",
  "WAITING_FOR_APPROVAL",
  "PUBLISHING",
  "RETRYING",
  "PAUSED",
  "COMPLETED",
  "FAILED",
  "BLOCKED",
  "CANCELLED",
];

export function TasksPage() {
  const [searchParams] = useSearchParams();
  const queryClient = useQueryClient();
  const demoMode = useAppStore((s) => s.demoMode);

  const [stateFilter, setStateFilter] = useState<TaskState | "ALL">("ALL");
  const [selectedTaskId, setSelectedTaskId] = useState<string | null>(null);

  // Task submission state
  const [title, setTitle] = useState("");
  const [description, setDescription] = useState("");
  const [assignedAgentId, setAssignedAgentId] = useState("chief_architect");
  const [priority, setPriority] = useState(60);
  const [complexity, setComplexity] = useState<TaskComplexity>("medium");
  const [targetPathsRaw, setTargetPathsRaw] = useState("");
  const [dependencies, setDependencies] = useState<string[]>([]);
  const [requireWorktree, setRequireWorktree] = useState(false);

  // Inter-agent message state
  const [msgFrom, setMsgFrom] = useState("chief_architect");
  const [msgTo, setMsgTo] = useState("backend_engineer");
  const [msgContent, setMsgContent] = useState("");

  // Approval / Cancel modal state
  const [modalAction, setModalAction] = useState<{
    kind: "approve" | "reject" | "cancel";
    task: TaskRecord;
  } | null>(null);

  useEffect(() => {
    const paramAgent = searchParams.get("agent");
    if (paramAgent) setAssignedAgentId(paramAgent);
  }, [searchParams]);

  const agentsQuery = useAgentsQuery();
  const tasksQuery = useTasksQuery(stateFilter === "ALL" ? undefined : stateFilter);
  const messagesQuery = useQuery({
    queryKey: ["orchestrator", "messages", demoMode],
    queryFn: () =>
      demoMode ? Promise.resolve({ count: 0, messages: [] }) : violetApi.listMessages(),
    refetchInterval: demoMode ? false : 5000,
  });

  const activeTask =
    (tasksQuery.data?.tasks ?? []).find((t) => t.id === selectedTaskId) ??
    tasksQuery.data?.tasks[0] ??
    null;

  const taskLogsQuery = useQuery({
    queryKey: ["orchestrator", "task-logs", activeTask?.id, demoMode],
    queryFn: () =>
      demoMode || !activeTask
        ? Promise.resolve({ count: 0, logs: [] })
        : violetApi.getTaskLogs(activeTask.id),
    enabled: Boolean(activeTask?.id) && !demoMode,
  });

  const submitMutation = useMutation({
    mutationFn: () =>
      violetApi.submitTask({
        title: title.trim(),
        description: description.trim(),
        assigned_agent_id: assignedAgentId,
        priority,
        complexity,
        target_paths: targetPathsRaw
          .split(",")
          .map((s) => s.trim())
          .filter(Boolean),
        dependencies,
        require_worktree: requireWorktree,
      }),
    onSuccess: (created) => {
      setTitle("");
      setDescription("");
      setTargetPathsRaw("");
      setDependencies([]);
      setSelectedTaskId(created.id);
      void queryClient.invalidateQueries({ queryKey: ["orchestrator"] });
      void queryClient.invalidateQueries({ queryKey: ["agents"] });
    },
  });

  const approveMutation = useMutation({
    mutationFn: (vars: { taskId: string; approve: boolean; approvedBy: string }) =>
      violetApi.approveTask(vars.taskId, vars.approve, vars.approvedBy),
    onSuccess: () => {
      setModalAction(null);
      void queryClient.invalidateQueries({ queryKey: ["orchestrator"] });
      void queryClient.invalidateQueries({ queryKey: ["agents"] });
    },
  });

  const cancelMutation = useMutation({
    mutationFn: (taskId: string) => violetApi.cancelTask(taskId),
    onSuccess: () => {
      setModalAction(null);
      void queryClient.invalidateQueries({ queryKey: ["orchestrator"] });
      void queryClient.invalidateQueries({ queryKey: ["agents"] });
    },
  });

  const messageMutation = useMutation({
    mutationFn: () =>
      violetApi.sendMessage({
        from_agent_id: msgFrom,
        to_agent_id: msgTo,
        message_type: "handoff",
        content: msgContent.trim(),
        task_id: activeTask?.id,
      }),
    onSuccess: () => {
      setMsgContent("");
      void queryClient.invalidateQueries({ queryKey: ["orchestrator", "messages"] });
    },
  });

  const handleSubmitTask = (e: FormEvent) => {
    e.preventDefault();
    if (!title.trim() || !description.trim() || demoMode) return;
    submitMutation.mutate();
  };

  const actionError =
    submitMutation.error ?? approveMutation.error ?? cancelMutation.error ?? messageMutation.error;

  return (
    <div className="space-y-6">
      <div>
        <h1 className="text-xl font-semibold tracking-tight text-slate-100">Task Orchestrator</h1>
        <p className="mt-1 text-sm text-slate-400">
          Submit multi-agent tasks, monitor dependencies and lifecycles, and enforce approvals.
        </p>
      </div>

      {actionError && <ErrorBanner message={actionError.message} />}

      <div className="grid grid-cols-1 gap-6 xl:grid-cols-3">
        <Card title="Submit New Task" subtitle="Dispatched across 5 concurrent execution slots">
          <form onSubmit={handleSubmitTask} className="space-y-3 text-xs">
            <label className="block text-slate-300">
              Task Title
              <input
                type="text"
                required
                value={title}
                onChange={(e) => setTitle(e.target.value)}
                placeholder="e.g. Review API authentication middleware"
                className="mt-1 w-full rounded-lg border border-charcoal-700 bg-charcoal-950 px-3 py-2 text-sm text-slate-100 focus:border-violetstar-500 focus:outline-none"
              />
            </label>

            <label className="block text-slate-300">
              Description
              <textarea
                required
                rows={3}
                value={description}
                onChange={(e) => setDescription(e.target.value)}
                placeholder="Clear requirements and acceptance criteria..."
                className="mt-1 w-full rounded-lg border border-charcoal-700 bg-charcoal-950 px-3 py-2 text-sm text-slate-100 focus:border-violetstar-500 focus:outline-none"
              />
            </label>

            <div className="grid grid-cols-2 gap-3">
              <label className="block text-slate-300">
                Assigned Agent
                <select
                  value={assignedAgentId}
                  onChange={(e) => setAssignedAgentId(e.target.value)}
                  className="mt-1 w-full rounded-lg border border-charcoal-700 bg-charcoal-950 px-2.5 py-2 text-xs text-slate-100 focus:border-violetstar-500 focus:outline-none"
                >
                  {(agentsQuery.data?.agents ?? []).map((a) => (
                    <option key={a.id} value={a.id}>
                      {a.name}
                    </option>
                  ))}
                </select>
              </label>

              <label className="block text-slate-300">
                Complexity
                <select
                  value={complexity}
                  onChange={(e) => setComplexity(e.target.value as TaskComplexity)}
                  className="mt-1 w-full rounded-lg border border-charcoal-700 bg-charcoal-950 px-2.5 py-2 text-xs text-slate-100 focus:border-violetstar-500 focus:outline-none"
                >
                  <option value="low">low</option>
                  <option value="medium">medium</option>
                  <option value="high">high</option>
                  <option value="critical">critical</option>
                </select>
              </label>
            </div>

            <div className="grid grid-cols-2 gap-3">
              <label className="block text-slate-300">
                Priority (1–100)
                <input
                  type="number"
                  min={1}
                  max={100}
                  value={priority}
                  onChange={(e) => setPriority(Number(e.target.value) || 50)}
                  className="mt-1 w-full rounded-lg border border-charcoal-700 bg-charcoal-950 px-3 py-2 text-xs text-slate-100 focus:border-violetstar-500 focus:outline-none"
                />
              </label>

              <label className="block text-slate-300">
                Target Paths (comma-sep)
                <input
                  type="text"
                  value={targetPathsRaw}
                  onChange={(e) => setTargetPathsRaw(e.target.value)}
                  placeholder="backend/app/main.py"
                  className="mt-1 w-full rounded-lg border border-charcoal-700 bg-charcoal-950 px-3 py-2 text-xs text-slate-100 focus:border-violetstar-500 focus:outline-none"
                />
              </label>
            </div>

            {(tasksQuery.data?.tasks ?? []).length > 0 && (
              <div>
                <p className="mb-1 text-slate-300">Dependencies (optional)</p>
                <div className="flex max-h-24 flex-wrap gap-1.5 overflow-y-auto rounded-lg border border-charcoal-700 bg-charcoal-950 p-2">
                  {(tasksQuery.data?.tasks ?? []).map((t) => {
                    const checked = dependencies.includes(t.id);
                    return (
                      <button
                        key={t.id}
                        type="button"
                        onClick={() =>
                          setDependencies((prev) =>
                            checked ? prev.filter((id) => id !== t.id) : [...prev, t.id]
                          )
                        }
                        className={`rounded px-2 py-0.5 text-[11px] border ${
                          checked
                            ? "border-violetstar-500 bg-violetstar-600/20 text-violetstar-400"
                            : "border-charcoal-700 text-slate-400"
                        }`}
                      >
                        {t.title.slice(0, 24)}
                      </button>
                    );
                  })}
                </div>
              </div>
            )}

            <label className="flex items-center gap-2 pt-1 text-slate-300">
              <input
                type="checkbox"
                checked={requireWorktree}
                onChange={(e) => setRequireWorktree(e.target.checked)}
                className="rounded border-charcoal-700 bg-charcoal-950 text-violetstar-600"
              />
              Isolate in dedicated Git worktree
            </label>

            <Button
              type="submit"
              variant="primary"
              className="w-full"
              disabled={submitMutation.isPending || demoMode}
            >
              <Plus className="h-4 w-4" />
              {submitMutation.isPending ? "Submitting..." : "Submit Task"}
            </Button>
          </form>
        </Card>

        <Card
          title="Task Queue & Lifecycle"
          subtitle="Filter tasks, inspect dependencies, and manage approvals"
          className="xl:col-span-2"
          action={
            <select
              aria-label="Filter tasks by state"
              value={stateFilter}
              onChange={(e) => setStateFilter(e.target.value as TaskState | "ALL")}
              className="rounded-lg border border-charcoal-700 bg-charcoal-950 px-2.5 py-1.5 text-xs text-slate-200"
            >
              {TASK_STATES.map((st) => (
                <option key={st} value={st}>
                  {st}
                </option>
              ))}
            </select>
          }
        >
          {tasksQuery.isLoading ? (
            <LoadingPanel label="Loading task queue..." />
          ) : tasksQuery.data && tasksQuery.data.tasks.length > 0 ? (
            <div className="space-y-2.5">
              {tasksQuery.data.tasks.map((task) => (
                <div
                  key={task.id}
                  onClick={() => setSelectedTaskId(task.id)}
                  className={`cursor-pointer rounded-lg border p-3.5 transition-colors ${
                    activeTask?.id === task.id
                      ? "border-violetstar-500 bg-charcoal-850"
                      : "border-charcoal-700 bg-charcoal-950/60 hover:border-charcoal-600"
                  }`}
                >
                  <div className="flex flex-wrap items-center justify-between gap-2">
                    <div>
                      <p className="text-sm font-medium text-slate-100">{task.title}</p>
                      <p className="mt-0.5 font-mono text-[11px] text-slate-400">
                        {task.id} • {task.assigned_agent_id} • P{task.priority} • {task.complexity}
                      </p>
                    </div>
                    <div className="flex flex-wrap items-center gap-2">
                      <Badge tone={statusToTone(task.state)}>{task.state}</Badge>
                      {task.state === "WAITING_FOR_APPROVAL" && (
                        <>
                          <Button
                            size="sm"
                            variant="primary"
                            onClick={(e) => {
                              e.stopPropagation();
                              setModalAction({ kind: "approve", task });
                            }}
                          >
                            <Check className="h-3.5 w-3.5" />
                            Approve
                          </Button>
                          <Button
                            size="sm"
                            variant="danger"
                            onClick={(e) => {
                              e.stopPropagation();
                              setModalAction({ kind: "reject", task });
                            }}
                          >
                            <X className="h-3.5 w-3.5" />
                            Reject
                          </Button>
                        </>
                      )}
                      {["RECEIVED", "PLANNED", "QUEUED", "ASSIGNED", "RUNNING", "TESTING", "REVIEW", "PAUSED", "RETRYING", "BLOCKED", "APPROVAL", "WAITING_FOR_APPROVAL"].includes(
                        task.state
                      ) && (
                        <Button
                          size="sm"
                          variant="danger"
                          onClick={(e) => {
                            e.stopPropagation();
                            setModalAction({ kind: "cancel", task });
                          }}
                        >
                          <StopCircle className="h-3.5 w-3.5" />
                          Cancel
                        </Button>
                      )}
                    </div>
                  </div>
                  {task.dependencies.length > 0 && (
                    <p className="mt-2 font-mono text-[11px] text-slate-400">
                      Depends on: {task.dependencies.join(", ")}
                    </p>
                  )}
                  {task.approval_reason && (
                    <p className="mt-1.5 text-xs text-amber-300">{task.approval_reason}</p>
                  )}
                  {task.error && (
                    <p className="mt-1.5 text-xs text-rose-300">
                      {task.failure_category ? `[${task.failure_category}] ` : ""}
                      {task.error}
                    </p>
                  )}
                  {(task.queue_wait_ms != null || task.execution_duration_ms != null || task.qa_duration_ms != null) && (
                    <p className="mt-1 font-mono text-[11px] text-slate-400">
                      Queue: {task.queue_wait_ms ?? "—"}ms • Exec: {task.execution_duration_ms ?? "—"}ms • QA: {task.qa_duration_ms ?? "—"}ms
                    </p>
                  )}
                </div>
              ))}
            </div>
          ) : (
            <EmptyState
              title="No tasks in queue"
              description="Submit a task on the left to watch the 5-slot multi-agent orchestrator run."
            />
          )}
        </Card>
      </div>

      <div className="grid grid-cols-1 gap-6 lg:grid-cols-2">
        <Card
          title={activeTask ? `Task Logs — ${activeTask.title}` : "Task Logs"}
          subtitle={activeTask ? `Model: ${activeTask.assigned_model_id ?? "pending"}` : "Select a task"}
        >
          {activeTask?.result && (
            <div className="mb-3 rounded-lg border border-emerald-500/20 bg-emerald-500/5 p-3 text-xs text-slate-200">
              <p className="mb-1 font-medium text-emerald-300">Execution Result</p>
              <p className="whitespace-pre-wrap">{activeTask.result}</p>
            </div>
          )}
          {activeTask?.qa_report && (
            <div className="mb-3 rounded-lg border border-violetstar-500/30 bg-violetstar-600/10 p-3 text-xs text-slate-200">
              <div className="mb-1 flex items-center justify-between">
                <span className="font-medium text-violetstar-200">Independent QA Report</span>
                <Badge tone={activeTask.qa_passed ? "success" : "danger"}>
                  {activeTask.qa_passed ? "PASSED" : "FAILED"}
                </Badge>
              </div>
              <pre className="max-h-40 overflow-auto whitespace-pre-wrap font-mono text-[11px] text-slate-300">
                {JSON.stringify(activeTask.qa_report, null, 2)}
              </pre>
            </div>
          )}
          {taskLogsQuery.data?.logs && taskLogsQuery.data.logs.length > 0 ? (
            <div className="max-h-64 space-y-2 overflow-y-auto pr-1">
              {taskLogsQuery.data.logs.map((log) => (
                <div
                  key={log.id}
                  className="rounded-lg border border-charcoal-700 bg-charcoal-950/60 px-3 py-2 text-xs"
                >
                  <div className="flex items-center justify-between">
                    <Badge tone={statusToTone(log.level)}>{log.event}</Badge>
                    <span className="font-mono text-[11px] text-slate-500">
                      {formatRelativeTime(log.timestamp_utc)}
                    </span>
                  </div>
                  <p className="mt-1 text-slate-300">{log.detail}</p>
                </div>
              ))}
            </div>
          ) : (
            <EmptyState
              title="No logs for selected task"
              description="Select a submitted or completed task to view its step-by-step audit trail."
            />
          )}
        </Card>

        <Card
          title="Agent-to-Agent Messaging"
          subtitle="Send handoff notes or inspect inter-agent communication"
          action={<MessageSquare className="h-4 w-4 text-violetstar-400" />}
        >
          <form
            onSubmit={(e) => {
              e.preventDefault();
              if (!msgContent.trim() || demoMode) return;
              messageMutation.mutate();
            }}
            className="mb-4 space-y-2 text-xs"
          >
            <div className="grid grid-cols-2 gap-2">
              <select
                aria-label="From agent"
                value={msgFrom}
                onChange={(e) => setMsgFrom(e.target.value)}
                className="rounded-lg border border-charcoal-700 bg-charcoal-950 px-2.5 py-1.5 text-slate-200"
              >
                {(agentsQuery.data?.agents ?? []).map((a) => (
                  <option key={a.id} value={a.id}>
                    From: {a.name}
                  </option>
                ))}
              </select>
              <select
                aria-label="To agent"
                value={msgTo}
                onChange={(e) => setMsgTo(e.target.value)}
                className="rounded-lg border border-charcoal-700 bg-charcoal-950 px-2.5 py-1.5 text-slate-200"
              >
                {(agentsQuery.data?.agents ?? []).map((a) => (
                  <option key={a.id} value={a.id}>
                    To: {a.name}
                  </option>
                ))}
              </select>
            </div>
            <div className="flex gap-2">
              <input
                type="text"
                value={msgContent}
                onChange={(e) => setMsgContent(e.target.value)}
                placeholder="Send handoff context between agents..."
                className="flex-1 rounded-lg border border-charcoal-700 bg-charcoal-950 px-3 py-1.5 text-slate-100 focus:border-violetstar-500 focus:outline-none"
              />
              <Button
                type="submit"
                size="sm"
                variant="primary"
                disabled={messageMutation.isPending || demoMode}
              >
                Send
              </Button>
            </div>
          </form>

          {messagesQuery.data && messagesQuery.data.messages.length > 0 ? (
            <div className="max-h-48 space-y-2 overflow-y-auto pr-1">
              {[...messagesQuery.data.messages].reverse().map((m) => (
                <div
                  key={m.id}
                  className="rounded-lg border border-charcoal-700 bg-charcoal-950/60 px-3 py-2 text-xs"
                >
                  <div className="flex items-center justify-between text-[11px] text-slate-400">
                    <span className="font-mono text-violetstar-400">
                      {m.from_agent_id} → {m.to_agent_id}
                    </span>
                    <span>{formatRelativeTime(m.created_at_utc)}</span>
                  </div>
                  <p className="mt-1 text-slate-200">{m.content}</p>
                </div>
              ))}
            </div>
          ) : (
            <EmptyState
              title="No inter-agent messages yet"
              description="Messages exchanged during task handoffs will appear here."
            />
          )}
        </Card>
      </div>

      <ConfirmModal
        open={modalAction !== null}
        title={
          modalAction?.kind === "approve"
            ? "Approve Task Action"
            : modalAction?.kind === "reject"
            ? "Reject Task Action"
            : "Cancel Task"
        }
        description={
          modalAction?.kind === "approve"
            ? `Approve '${modalAction.task.title}' to proceed? (${modalAction.task.approval_reason ?? "approval required"})`
            : modalAction?.kind === "reject"
            ? `Rejecting '${modalAction.task.title}' will cancel its pending execution.`
            : `Cancel '${modalAction?.task.title ?? ""}' immediately?`
        }
        confirmLabel={
          modalAction?.kind === "approve"
            ? "Approve & Resume"
            : modalAction?.kind === "reject"
            ? "Reject Task"
            : "Cancel Task"
        }
        danger={modalAction?.kind !== "approve"}
        requireApproverInput={modalAction?.kind !== "cancel"}
        onCancel={() => setModalAction(null)}
        onConfirm={(approver) => {
          if (!modalAction) return;
          if (modalAction.kind === "cancel") {
            cancelMutation.mutate(modalAction.task.id);
          } else {
            approveMutation.mutate({
              taskId: modalAction.task.id,
              approve: modalAction.kind === "approve",
              approvedBy: approver,
            });
          }
        }}
      />
    </div>
  );
}
