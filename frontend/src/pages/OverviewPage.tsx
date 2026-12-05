import { useQuery } from "@tanstack/react-query";
import { Activity, Bot, Cpu, HardDrive, Layers, Server } from "lucide-react";
import {
  Bar,
  BarChart,
  CartesianGrid,
  ResponsiveContainer,
  Tooltip,
  XAxis,
  YAxis,
} from "recharts";
import { Badge, statusToTone } from "../components/ui/Badge";
import { Card } from "../components/ui/Card";
import { EmptyState, ErrorBanner, LoadingPanel } from "../components/ui/StatePanels";
import { StatCard } from "../components/ui/StatCard";
import {
  useAgentsStatusQuery,
  useHealthQuery,
  useModelUsageQuery,
  useOrchestratorStatusQuery,
  useProvidersHealthQuery,
  useSystemQuery,
} from "../hooks/useVioletQueries";
import { violetApi } from "../services/api";
import { useAppStore } from "../stores/appStore";
import { formatBytesToGb, formatRelativeTime } from "../utils/format";

export function OverviewPage() {
  const demoMode = useAppStore((s) => s.demoMode);
  const pollInterval = useAppStore((s) => s.pollIntervalMs);

  const health = useHealthQuery();
  const system = useSystemQuery();
  const orch = useOrchestratorStatusQuery();
  const agentStatuses = useAgentsStatusQuery();
  const providersHealth = useProvidersHealthQuery();
  const usage = useModelUsageQuery();

  const logsQuery = useQuery({
    queryKey: ["orchestrator", "logs", "recent", demoMode],
    queryFn: () =>
      demoMode
        ? Promise.resolve({ count: 0, logs: [] })
        : violetApi.listOrchestratorLogs(12),
    refetchInterval: demoMode ? false : pollInterval,
  });

  if (health.isLoading && system.isLoading) {
    return <LoadingPanel label="Loading Violet Orchestrator telemetry..." />;
  }

  const firstError = health.error ?? system.error ?? orch.error;
  const activeAgents =
    agentStatuses.data?.agents.filter((a) => a.state === "running").length ?? 0;
  const runningTasks = orch.data?.task_counts_by_state["RUNNING"] ?? 0;
  const gpuDevice = system.data?.host.gpu.devices[0];
  const healthyProviders = providersHealth.data?.healthy_count ?? 0;
  const totalProviders = providersHealth.data?.count ?? 5;

  return (
    <div className="space-y-6">
      <div>
        <h1 className="text-xl font-semibold tracking-tight text-slate-100">System Overview</h1>
        <p className="mt-1 text-sm text-slate-400">
          Real-time telemetry across the multi-agent scheduler, model providers, and host GPU.
        </p>
      </div>

      {firstError && (
        <ErrorBanner
          title="Unable to reach backend endpoints"
          message={firstError.message}
          onRetry={() => {
            void health.refetch();
            void system.refetch();
            void orch.refetch();
          }}
        />
      )}

      <div className="grid grid-cols-1 gap-4 sm:grid-cols-2 xl:grid-cols-4">
        <StatCard
          label="Backend Status"
          value={health.data ? health.data.status.toUpperCase() : "OFFLINE"}
          hint={
            health.data
              ? `Phase ${health.data.phase} • v${health.data.version}`
              : "Awaiting backend connection"
          }
          icon={<Server className="h-4 w-4" />}
        />
        <StatCard
          label="Active Agents"
          value={`${activeAgents} / ${agentStatuses.data?.count ?? 9}`}
          hint={`${runningTasks} running task(s) • ${orch.data?.total_tasks ?? 0} total`}
          icon={<Bot className="h-4 w-4" />}
        />
        <StatCard
          label="Execution Slots"
          value={`${orch.data?.slots.active_slots ?? 0} / ${orch.data?.slots.max_concurrent_slots ?? 5}`}
          hint={`Engine: ${orch.data?.slots.runtime_engine_status ?? "unknown"}`}
          icon={<Layers className="h-4 w-4" />}
        />
        <StatCard
          label="Providers Healthy"
          value={`${healthyProviders} / ${totalProviders}`}
          hint={
            gpuDevice
              ? `${gpuDevice.name} (${formatBytesToGb(gpuDevice.free_vram_mb)} free)`
              : "GPU telemetry unavailable"
          }
          icon={<Cpu className="h-4 w-4" />}
        />
      </div>

      <div className="grid grid-cols-1 gap-6 lg:grid-cols-3">
        <Card
          title="Concurrent Execution Slots (5)"
          subtitle="Live task assignments across isolated worker slots"
          className="lg:col-span-2"
        >
          <div className="grid grid-cols-1 gap-3 sm:grid-cols-5">
            {(orch.data?.slot_details ?? []).map((slot) => (
              <div
                key={slot.slot_id}
                className={`rounded-lg border p-3 ${
                  slot.busy
                    ? "border-violetstar-500/40 bg-violetstar-600/10"
                    : "border-charcoal-700 bg-charcoal-950/60"
                }`}
              >
                <div className="flex items-center justify-between">
                  <span className="font-mono text-xs text-slate-300">{slot.slot_id}</span>
                  <Badge tone={slot.busy ? "violet" : "neutral"}>
                    {slot.busy ? "Busy" : "Idle"}
                  </Badge>
                </div>
                <p className="mt-2 truncate text-xs font-medium text-slate-200">
                  {slot.agent_id ?? "Unassigned"}
                </p>
                <p className="mt-0.5 truncate font-mono text-[11px] text-slate-400">
                  {slot.task_id ?? "—"}
                </p>
              </div>
            ))}
          </div>
          {!orch.data?.slot_details?.length && (
            <EmptyState
              title="No slot telemetry yet"
              description="Connect to the backend to observe the 5 concurrent execution slots."
            />
          )}
        </Card>

        <Card title="Provider Availability" subtitle="Local Ollama and cloud adapters">
          <div className="space-y-2.5">
            {(providersHealth.data?.providers ?? []).map((p) => (
              <div
                key={p.provider_id}
                className="flex items-center justify-between rounded-lg border border-charcoal-700 bg-charcoal-950/60 px-3 py-2"
              >
                <div>
                  <p className="text-xs font-medium text-slate-200">{p.name}</p>
                  <p className="text-[11px] text-slate-400">
                    {p.kind}
                    {p.latency_ms !== null ? ` • ${p.latency_ms} ms` : ""}
                  </p>
                </div>
                <Badge tone={statusToTone(p.status)}>{p.status}</Badge>
              </div>
            ))}
          </div>
        </Card>
      </div>

      <div className="grid grid-cols-1 gap-6 lg:grid-cols-2">
        <Card
          title="Model Usage & Token Throughput"
          subtitle={`Total observed requests: ${usage.data?.total_requests ?? 0}`}
        >
          {usage.data && usage.data.entries.length > 0 ? (
            <div className="h-64 w-full">
              <ResponsiveContainer width="100%" height="100%">
                <BarChart data={usage.data.entries}>
                  <CartesianGrid strokeDasharray="3 3" stroke="#26283b" />
                  <XAxis dataKey="model" stroke="#94a3b8" fontSize={11} />
                  <YAxis stroke="#94a3b8" fontSize={11} />
                  <Tooltip
                    contentStyle={{
                      backgroundColor: "#101118",
                      borderColor: "#26283b",
                      color: "#f1f5f9",
                      fontSize: "12px",
                    }}
                  />
                  <Bar dataKey="total_tokens" fill="#7c3aed" radius={[4, 4, 0, 0]} />
                </BarChart>
              </ResponsiveContainer>
            </div>
          ) : (
            <EmptyState
              title="No model inference recorded yet"
              description="Submit a task or run model generation to observe real token throughput."
            />
          )}
        </Card>

        <Card
          title="Recent Execution Activity"
          subtitle="Latest scheduler and agent runtime events"
          action={<Activity className="h-4 w-4 text-violetstar-400" />}
        >
          {logsQuery.data && logsQuery.data.logs.length > 0 ? (
            <div className="max-h-64 space-y-2 overflow-y-auto pr-1">
              {[...logsQuery.data.logs].reverse().map((log) => (
                <div
                  key={log.id}
                  className="rounded-lg border border-charcoal-700 bg-charcoal-950/60 px-3 py-2 text-xs"
                >
                  <div className="flex items-center justify-between gap-2">
                    <span className="font-mono text-violetstar-400">{log.agent_id}</span>
                    <div className="flex items-center gap-2">
                      <Badge tone={statusToTone(log.level)}>{log.event}</Badge>
                      <span className="font-mono text-[11px] text-slate-500">
                        {formatRelativeTime(log.timestamp_utc)}
                      </span>
                    </div>
                  </div>
                  <p className="mt-1 text-slate-300">{log.detail}</p>
                </div>
              ))}
            </div>
          ) : (
            <EmptyState
              title="No execution events yet"
              description="Agent task dispatches, tool runs, and completions will appear here in real time."
            />
          )}
        </Card>
      </div>

      {system.data && (
        <Card
          title="Host Hardware Telemetry"
          subtitle={`${system.data.host.os_name} ${system.data.host.os_release} • Python ${system.data.host.python_version}`}
          action={<HardDrive className="h-4 w-4 text-slate-400" />}
        >
          <div className="grid grid-cols-1 gap-4 text-xs sm:grid-cols-3">
            <div className="rounded-lg border border-charcoal-700 bg-charcoal-950/50 p-3">
              <p className="text-slate-400">Processor</p>
              <p className="mt-1 font-medium text-slate-100">{system.data.host.cpu.processor}</p>
              <p className="mt-0.5 text-slate-400">
                {system.data.host.cpu.physical_cores ?? "?"} physical /{" "}
                {system.data.host.cpu.logical_cores ?? "?"} logical cores
              </p>
            </div>
            <div className="rounded-lg border border-charcoal-700 bg-charcoal-950/50 p-3">
              <p className="text-slate-400">System Memory</p>
              <p className="mt-1 font-medium text-slate-100">
                {formatBytesToGb(system.data.host.memory.available_mb)} free of{" "}
                {formatBytesToGb(system.data.host.memory.total_mb)}
              </p>
              <p className="mt-0.5 text-slate-400">
                Utilization: {system.data.host.memory.used_percent.toFixed(1)}%
              </p>
            </div>
            <div className="rounded-lg border border-charcoal-700 bg-charcoal-950/50 p-3">
              <p className="text-slate-400">GPU VRAM Budget</p>
              <p className="mt-1 font-medium text-slate-100">
                {gpuDevice ? gpuDevice.name : "No NVIDIA GPU detected"}
              </p>
              <p className="mt-0.5 text-slate-400">
                Target budget: {formatBytesToGb(system.data.hardware_budget.target_vram_mb)} • Max
                large local: {system.data.hardware_budget.max_simultaneous_local_large_models}
              </p>
            </div>
          </div>
        </Card>
      )}
    </div>
  );
}
