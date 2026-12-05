import { useState } from "react";
import { useQuery } from "@tanstack/react-query";
import { Bot, ArrowRight, ShieldCheck, Wrench } from "lucide-react";
import { useNavigate } from "react-router-dom";
import { Badge, statusToTone } from "../components/ui/Badge";
import { Button } from "../components/ui/Button";
import { Card } from "../components/ui/Card";
import { EmptyState, ErrorBanner, LoadingPanel } from "../components/ui/StatePanels";
import { useAgentsQuery, useAgentsStatusQuery } from "../hooks/useVioletQueries";
import { violetApi } from "../services/api";
import { useAppStore } from "../stores/appStore";
import { formatRelativeTime } from "../utils/format";

export function AgentsPage() {
  const navigate = useNavigate();
  const demoMode = useAppStore((s) => s.demoMode);
  const [selectedAgentId, setSelectedAgentId] = useState<string>("chief_architect");

  const definitionsQuery = useAgentsQuery();
  const statusQuery = useAgentsStatusQuery();

  const agentLogsQuery = useQuery({
    queryKey: ["orchestrator", "logs", "agent", selectedAgentId, demoMode],
    queryFn: () =>
      demoMode
        ? Promise.resolve({ count: 0, logs: [] })
        : violetApi.listOrchestratorLogs(30, selectedAgentId),
    enabled: Boolean(selectedAgentId),
  });

  const agentToolsQuery = useQuery({
    queryKey: ["tools", "agent", selectedAgentId, demoMode],
    queryFn: () =>
      demoMode
        ? Promise.resolve({ count: 0, tools: [] })
        : violetApi.listTools(selectedAgentId),
    enabled: Boolean(selectedAgentId),
  });

  if (definitionsQuery.isLoading) {
    return <LoadingPanel label="Loading specialized agent team..." />;
  }

  const definitions = definitionsQuery.data?.agents ?? [];
  const statusMap = new Map(
    (statusQuery.data?.agents ?? []).map((item) => [item.agent_id, item])
  );
  const selectedDef =
    definitions.find((a) => a.id === selectedAgentId) ?? definitions[0] ?? null;
  const selectedStatus = selectedDef ? statusMap.get(selectedDef.id) : undefined;

  return (
    <div className="space-y-6">
      <div className="flex flex-wrap items-center justify-between gap-3">
        <div>
          <h1 className="text-xl font-semibold tracking-tight text-slate-100">Agent Management</h1>
          <p className="mt-1 text-sm text-slate-400">
            All {definitions.length} specialized Violet Star agents, live execution states, and least-privilege policies.
          </p>
        </div>
      </div>

      {(definitionsQuery.error || statusQuery.error) && (
        <ErrorBanner
          message={(definitionsQuery.error ?? statusQuery.error)?.message ?? "Error loading agents"}
          onRetry={() => {
            void definitionsQuery.refetch();
            void statusQuery.refetch();
          }}
        />
      )}

      <div className="grid grid-cols-1 gap-4 md:grid-cols-2 xl:grid-cols-3">
        {definitions.map((agent) => {
          const live = statusMap.get(agent.id);
          const isSelected = selectedDef?.id === agent.id;
          return (
            <div
              key={agent.id}
              onClick={() => setSelectedAgentId(agent.id)}
              role="button"
              tabIndex={0}
              onKeyDown={(e) => {
                if (e.key === "Enter" || e.key === " ") setSelectedAgentId(agent.id);
              }}
              className={`cursor-pointer rounded-xl border p-4 transition-colors ${
                isSelected
                  ? "border-violetstar-500 bg-charcoal-850"
                  : "border-charcoal-700 bg-charcoal-900/90 hover:border-charcoal-600"
              }`}
            >
              <div className="flex items-start justify-between gap-2">
                <div className="flex items-center gap-2.5">
                  <div className="rounded-lg bg-violetstar-600/15 p-2 text-violetstar-400">
                    <Bot className="h-4 w-4" />
                  </div>
                  <div>
                    <h2 className="text-sm font-semibold text-slate-100">{agent.name}</h2>
                    <p className="font-mono text-[11px] text-slate-400">{agent.id}</p>
                  </div>
                </div>
                <Badge tone={statusToTone(live?.state ?? "idle")}>
                  {live?.state ?? "idle"}
                </Badge>
              </div>

              <p className="mt-3 line-clamp-2 text-xs text-slate-300">{agent.description}</p>

              <div className="mt-3 grid grid-cols-2 gap-2 rounded-lg bg-charcoal-950/60 p-2.5 text-[11px]">
                <div>
                  <span className="text-slate-500">Assigned Model</span>
                  <p className="truncate font-mono text-slate-200">
                    {live?.assigned_model_id ?? `auto (${agent.preferred_tier})`}
                  </p>
                </div>
                <div>
                  <span className="text-slate-500">Provider</span>
                  <p className="truncate font-mono text-slate-200">
                    {live?.assigned_provider_id ?? "router"}
                  </p>
                </div>
                <div>
                  <span className="text-slate-500">Current Task</span>
                  <p className="truncate font-mono text-violetstar-400">
                    {live?.current_task_id ?? "—"}
                  </p>
                </div>
                <div>
                  <span className="text-slate-500">Completed / Failed</span>
                  <p className="font-mono text-slate-200">
                    {live?.tasks_completed ?? 0} / {live?.tasks_failed ?? 0}
                  </p>
                </div>
              </div>

              <div className="mt-3 flex items-center justify-between">
                <span className="text-[11px] text-slate-500">
                  Last active: {formatRelativeTime(live?.last_activity_utc)}
                </span>
                <Button
                  size="sm"
                  variant="secondary"
                  onClick={(e) => {
                    e.stopPropagation();
                    navigate(`/tasks?agent=${encodeURIComponent(agent.id)}`);
                  }}
                >
                  Assign Task
                  <ArrowRight className="h-3 w-3" />
                </Button>
              </div>
            </div>
          );
        })}
      </div>

      {selectedDef && (
        <div className="grid grid-cols-1 gap-6 lg:grid-cols-2">
          <Card
            title={`${selectedDef.name} — Permissions & Capabilities`}
            subtitle={`Role: ${selectedDef.role} • Preferred tier: ${selectedDef.preferred_tier}`}
            action={<ShieldCheck className="h-4 w-4 text-violetstar-400" />}
          >
            <div className="space-y-4 text-xs">
              <div>
                <p className="mb-1.5 font-medium text-slate-300">Responsibilities</p>
                <ul className="list-disc space-y-1 pl-4 text-slate-400">
                  {selectedDef.responsibilities.map((item) => (
                    <li key={item}>{item}</li>
                  ))}
                </ul>
              </div>
              <div className="flex flex-wrap gap-1.5">
                <span className="mr-1 font-medium text-slate-300">Permissions:</span>
                {selectedDef.permissions.map((perm) => (
                  <Badge key={perm} tone="violet">
                    {perm}
                  </Badge>
                ))}
              </div>
              {selectedDef.approval_required_for.length > 0 && (
                <div className="flex flex-wrap gap-1.5">
                  <span className="mr-1 font-medium text-slate-300">Approval Gates:</span>
                  {selectedDef.approval_required_for.map((gate) => (
                    <Badge key={gate} tone="warning">
                      {gate}
                    </Badge>
                  ))}
                </div>
              )}
              <div>
                <p className="mb-1.5 flex items-center gap-1.5 font-medium text-slate-300">
                  <Wrench className="h-3.5 w-3.5 text-violetstar-400" />
                  Permitted Tools ({agentToolsQuery.data?.count ?? 0})
                </p>
                <div className="flex flex-wrap gap-1.5">
                  {(agentToolsQuery.data?.tools ?? []).map((t) => (
                    <Badge key={t.id} tone="neutral">
                      {t.id}
                    </Badge>
                  ))}
                </div>
              </div>
            </div>
          </Card>

          <Card
            title={`${selectedDef.name} — Execution History`}
            subtitle={`State: ${selectedStatus?.state ?? "idle"}`}
          >
            {agentLogsQuery.data && agentLogsQuery.data.logs.length > 0 ? (
              <div className="max-h-72 space-y-2 overflow-y-auto pr-1">
                {[...agentLogsQuery.data.logs].reverse().map((log) => (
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
                title="No agent execution logs yet"
                description={`Submit a task for ${selectedDef.name} in Task Orchestrator to view execution history.`}
              />
            )}
          </Card>
        </div>
      )}
    </div>
  );
}
