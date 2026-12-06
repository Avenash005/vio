import { useState, type FormEvent } from "react";
import { useMutation, useQuery } from "@tanstack/react-query";
import { Cpu, RefreshCw, Route, Search } from "lucide-react";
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
import { Button } from "../components/ui/Button";
import { Card } from "../components/ui/Card";
import { EmptyState, ErrorBanner, LoadingPanel } from "../components/ui/StatePanels";
import {
  useModelsQuery,
  useModelUsageQuery,
  useProvidersHealthQuery,
} from "../hooks/useVioletQueries";
import { violetApi } from "../services/api";
import { useAppStore } from "../stores/appStore";
import type { RoutingDecision, TaskComplexity } from "../types/api";
import { formatBytesToGb, formatFileBytes } from "../utils/format";

export function ModelsPage() {
  const demoMode = useAppStore((s) => s.demoMode);

  const providersConfigQuery = useQuery({
    queryKey: ["models", "providers", demoMode],
    queryFn: () =>
      demoMode ? Promise.resolve({ count: 0, providers: [] }) : violetApi.listProviders(),
  });
  const providersHealthQuery = useProvidersHealthQuery();
  const modelsQuery = useModelsQuery();
  const ollamaQuery = useQuery({
    queryKey: ["models", "ollama-status", demoMode],
    queryFn: () =>
      demoMode
        ? Promise.resolve({
            connected: true,
            base_url: "http://127.0.0.1:11434",
            version: "demo",
            installed_models: [],
            installed_count: 0,
            error: null,
          })
        : violetApi.getOllamaStatus(),
  });
  const ollamaRunningQuery = useQuery({
    queryKey: ["models", "ollama-running", demoMode],
    queryFn: () =>
      demoMode
        ? Promise.resolve({ connected: true, models: [], total_vram_mb: 0, error: null })
        : violetApi.getOllamaRunning(),
    refetchInterval: demoMode ? false : 10000,
  });
  const loadModelMutation = useMutation({
    mutationFn: (model: string) => violetApi.loadOllamaModel(model, "5m"),
    onSuccess: () => void ollamaRunningQuery.refetch(),
  });
  const unloadModelMutation = useMutation({
    mutationFn: (model: string) => violetApi.unloadOllamaModel(model),
    onSuccess: () => void ollamaRunningQuery.refetch(),
  });
  const usageQuery = useModelUsageQuery();

  const discoverMutation = useMutation({
    mutationFn: () => violetApi.discoverModels(),
  });

  // Router tester state
  const [complexity, setComplexity] = useState<TaskComplexity>("medium");
  const [capabilitiesRaw, setCapabilitiesRaw] = useState("coding");
  const [minContext, setMinContext] = useState(4096);
  const [allowCloud, setAllowCloud] = useState(true);
  const [preferLowLatency, setPreferLowLatency] = useState(false);
  const [routingResult, setRoutingResult] = useState<RoutingDecision | null>(null);

  const routeMutation = useMutation({
    mutationFn: () =>
      violetApi.routeModel({
        task_complexity: complexity,
        required_capabilities: capabilitiesRaw
          .split(",")
          .map((s) => s.trim())
          .filter(Boolean),
        min_context_window: minContext,
        prefer_local: null,
        allow_cloud: allowCloud,
        max_cost_tier: allowCloud ? "paid_cloud" : "free_local",
        prefer_low_latency: preferLowLatency,
      }),
    onSuccess: (decision) => setRoutingResult(decision),
  });

  const handleTestRoute = (e: FormEvent) => {
    e.preventDefault();
    if (demoMode) return;
    routeMutation.mutate();
  };

  if (modelsQuery.isLoading && providersHealthQuery.isLoading) {
    return <LoadingPanel label="Inspecting model providers and Ollama status..." />;
  }

  const healthMap = new Map(
    (providersHealthQuery.data?.providers ?? []).map((p) => [p.provider_id, p])
  );

  return (
    <div className="space-y-6">
      <div className="flex flex-wrap items-center justify-between gap-3">
        <div>
          <h1 className="text-xl font-semibold tracking-tight text-slate-100">
            Model Control Center
          </h1>
          <p className="mt-1 text-sm text-slate-400">
            Provider health, Ollama local discovery, RTX 4060 VRAM routing, and observed usage.
          </p>
        </div>
        <div className="flex gap-2">
          <Button
            size="sm"
            variant="secondary"
            disabled={demoMode}
            onClick={() => {
              void providersHealthQuery.refetch();
              void ollamaQuery.refetch();
              void modelsQuery.refetch();
            }}
          >
            <RefreshCw className="h-3.5 w-3.5" />
            Refresh Health
          </Button>
          <Button
            size="sm"
            variant="primary"
            disabled={discoverMutation.isPending || demoMode}
            onClick={() => discoverMutation.mutate()}
          >
            <Search className="h-3.5 w-3.5" />
            {discoverMutation.isPending ? "Discovering..." : "Discover Live Models"}
          </Button>
        </div>
      </div>

      {(providersHealthQuery.error || modelsQuery.error || routeMutation.error) && (
        <ErrorBanner
          message={
            (providersHealthQuery.error ?? modelsQuery.error ?? routeMutation.error)?.message ??
            "Model control error"
          }
        />
      )}

      <div className="grid grid-cols-1 gap-4 md:grid-cols-2 xl:grid-cols-5">
        {(providersConfigQuery.data?.providers ?? []).map((provider) => {
          const health = healthMap.get(provider.id);
          return (
            <div
              key={provider.id}
              className="rounded-xl border border-charcoal-700 bg-charcoal-900/90 p-4"
            >
              <div className="flex items-center justify-between gap-2">
                <h2 className="text-sm font-semibold text-slate-100">{provider.name}</h2>
                <Badge tone={statusToTone(health?.status ?? "neutral")}>
                  {health?.status ?? "unknown"}
                </Badge>
              </div>
              <p className="mt-1 font-mono text-[11px] text-slate-400">
                {provider.kind} • {provider.id}
              </p>
              <div className="mt-3 space-y-1 text-xs text-slate-300">
                <div className="flex justify-between">
                  <span className="text-slate-400">Credential</span>
                  <span>
                    {provider.requires_api_key
                      ? provider.api_key_configured
                        ? `Configured (${provider.api_key_env})`
                        : `Missing (${provider.api_key_env})`
                      : "Local (No key)"}
                  </span>
                </div>
                <div className="flex justify-between">
                  <span className="text-slate-400">Latency</span>
                  <span className="font-mono">
                    {health?.latency_ms !== null && health?.latency_ms !== undefined
                      ? `${health.latency_ms} ms`
                      : "—"}
                  </span>
                </div>
              </div>
              {health?.error && (
                <p className="mt-2 truncate text-[11px] text-amber-300/90" title={health.error}>
                  {health.error}
                </p>
              )}
            </div>
          );
        })}
      </div>

      <div className="grid grid-cols-1 gap-6 lg:grid-cols-2">
        <Card
          title="Ollama Local Inference"
          subtitle={ollamaQuery.data?.base_url ?? "http://127.0.0.1:11434"}
          action={
            <Badge tone={ollamaQuery.data?.connected ? "success" : "warning"}>
              {ollamaQuery.data?.connected
                ? `Connected (v${ollamaQuery.data.version ?? "?"})`
                : "Offline"}
            </Badge>
          }
        >
          {ollamaQuery.data?.installed_models && ollamaQuery.data.installed_models.length > 0 ? (
            <div className="space-y-2">
              {ollamaRunningQuery.data?.models && ollamaRunningQuery.data.models.length > 0 && (
                <div className="rounded-lg border border-violetstar-500/30 bg-violetstar-600/10 p-2.5 text-xs">
                  <p className="font-medium text-violetstar-200">
                    Loaded in VRAM ({ollamaRunningQuery.data.total_vram_mb} MB)
                  </p>
                  <div className="mt-1 flex flex-wrap gap-2">
                    {ollamaRunningQuery.data.models.map((rm) => (
                      <span key={rm.name} className="font-mono text-[11px] text-slate-200">
                        {rm.name} ({formatFileBytes(rm.size_vram_bytes)})
                      </span>
                    ))}
                  </div>
                </div>
              )}
              {ollamaQuery.data.installed_models.map((m) => {
                const isLoaded = (ollamaRunningQuery.data?.models ?? []).some((rm) => rm.name === m.name);
                return (
                  <div
                    key={m.name}
                    className="flex items-center justify-between gap-2 rounded-lg border border-charcoal-700 bg-charcoal-950/60 px-3 py-2 text-xs"
                  >
                    <div>
                      <p className="font-mono font-medium text-slate-100">{m.name}</p>
                      <p className="text-[11px] text-slate-400">
                        {m.parameter_size ?? "—"} • {m.quantization_level ?? "—"} • {formatFileBytes(m.size_bytes)}
                      </p>
                    </div>
                    {!demoMode && (
                      <div className="flex items-center gap-1.5">
                        {isLoaded ? (
                          <Button
                            size="sm"
                            variant="danger"
                            disabled={unloadModelMutation.isPending}
                            onClick={() => unloadModelMutation.mutate(m.name)}
                          >
                            Unload
                          </Button>
                        ) : (
                          <Button
                            size="sm"
                            variant="secondary"
                            disabled={loadModelMutation.isPending}
                            onClick={() => loadModelMutation.mutate(m.name)}
                          >
                            Warmup
                          </Button>
                        )}
                      </div>
                    )}
                  </div>
                );
              })}
            </div>
          ) : (
            <EmptyState
              title={
                ollamaQuery.data?.connected
                  ? "No local models installed in Ollama"
                  : "Ollama server is not reachable"
              }
              description={
                ollamaQuery.data?.error ??
                "Models are never downloaded automatically without explicit approval."
              }
            />
          )}
        </Card>

        <Card
          title="Intelligent Model Router Evaluator"
          subtitle="Simulate routing decisions with VRAM, complexity, and fallback scoring"
          action={<Route className="h-4 w-4 text-violetstar-400" />}
        >
          <form onSubmit={handleTestRoute} className="space-y-3 text-xs">
            <div className="grid grid-cols-2 gap-3">
              <label className="text-slate-300">
                Task Complexity
                <select
                  value={complexity}
                  onChange={(e) => setComplexity(e.target.value as TaskComplexity)}
                  className="mt-1 w-full rounded-lg border border-charcoal-700 bg-charcoal-950 px-2.5 py-2 text-slate-100"
                >
                  <option value="low">low</option>
                  <option value="medium">medium</option>
                  <option value="high">high</option>
                  <option value="critical">critical</option>
                </select>
              </label>
              <label className="text-slate-300">
                Min Context Window
                <input
                  type="number"
                  min={1024}
                  value={minContext}
                  onChange={(e) => setMinContext(Number(e.target.value) || 4096)}
                  className="mt-1 w-full rounded-lg border border-charcoal-700 bg-charcoal-950 px-3 py-2 text-slate-100"
                />
              </label>
            </div>
            <label className="block text-slate-300">
              Required Capabilities (comma-separated)
              <input
                type="text"
                value={capabilitiesRaw}
                onChange={(e) => setCapabilitiesRaw(e.target.value)}
                className="mt-1 w-full rounded-lg border border-charcoal-700 bg-charcoal-950 px-3 py-2 text-slate-100"
              />
            </label>
            <div className="flex flex-wrap gap-4 text-slate-300">
              <label className="flex items-center gap-2">
                <input
                  type="checkbox"
                  checked={allowCloud}
                  onChange={(e) => setAllowCloud(e.target.checked)}
                />
                Allow cloud models
              </label>
              <label className="flex items-center gap-2">
                <input
                  type="checkbox"
                  checked={preferLowLatency}
                  onChange={(e) => setPreferLowLatency(e.target.checked)}
                />
                Prefer low latency
              </label>
            </div>
            <Button type="submit" variant="primary" size="sm" disabled={routeMutation.isPending || demoMode}>
              Evaluate Route
            </Button>
          </form>

          {routingResult && (
            <div className="mt-4 rounded-lg border border-violetstar-500/30 bg-violetstar-600/10 p-3 text-xs">
              <div className="flex items-center justify-between">
                <span className="font-semibold text-slate-100">
                  Selected: {routingResult.selected_model.display_name}
                </span>
                <Badge tone="violet">Score {routingResult.score}</Badge>
              </div>
              <p className="mt-1 text-slate-300">
                Reasons: {routingResult.reasons.join(" • ")}
              </p>
              <p className="mt-1 font-mono text-[11px] text-slate-400">
                Fallbacks:{" "}
                {routingResult.fallback_model_ids.length > 0
                  ? routingResult.fallback_model_ids.join(" → ")
                  : "None available"}
              </p>
              <p className="mt-0.5 font-mono text-[11px] text-slate-400">
                VRAM Budget: {formatBytesToGb(routingResult.vram_budget_mb)} • Free GPU:{" "}
                {formatBytesToGb(routingResult.available_vram_mb)}
              </p>
            </div>
          )}
        </Card>
      </div>

      {discoverMutation.data && (
        <Card
          title="Live Discovered Models"
          subtitle={`Discovered ${discoverMutation.data.total_discovered} model(s) across enabled providers`}
        >
          <div className="grid grid-cols-1 gap-3 sm:grid-cols-2 lg:grid-cols-3">
            {discoverMutation.data.providers.map((p) => (
              <div
                key={p.provider_id}
                className="rounded-lg border border-charcoal-700 bg-charcoal-950/60 p-3 text-xs"
              >
                <div className="flex items-center justify-between">
                  <span className="font-mono font-semibold text-slate-100">{p.provider_id}</span>
                  <Badge tone={statusToTone(p.status === "ok" ? "healthy" : p.status)}>
                    {p.status}
                  </Badge>
                </div>
                <p className="mt-1 text-slate-400">
                  {p.models.length > 0
                    ? `${p.models.length} model(s): ${p.models
                        .slice(0, 4)
                        .map((m) => m.model_name)
                        .join(", ")}`
                    : p.error ?? "No models returned"}
                </p>
              </div>
            ))}
          </div>
        </Card>
      )}

      <div className="grid grid-cols-1 gap-6 lg:grid-cols-2">
        <Card
          title="Configured Model Profiles"
          subtitle="Loaded from config/models.yaml with real runtime availability"
          action={<Cpu className="h-4 w-4 text-violetstar-400" />}
        >
          <div className="overflow-x-auto">
            <table className="w-full text-left text-xs">
              <thead>
                <tr className="border-b border-charcoal-700 text-slate-400">
                  <th className="py-2 pr-3">Profile</th>
                  <th className="py-2 pr-3">Provider</th>
                  <th className="py-2 pr-3">Context</th>
                  <th className="py-2 pr-3">VRAM</th>
                  <th className="py-2">Status</th>
                </tr>
              </thead>
              <tbody className="divide-y divide-charcoal-800">
                {(modelsQuery.data?.models ?? []).map((m) => (
                  <tr key={m.id}>
                    <td className="py-2.5 pr-3">
                      <p className="font-medium text-slate-100">{m.display_name}</p>
                      <p className="font-mono text-[11px] text-slate-500">{m.model_name}</p>
                    </td>
                    <td className="py-2.5 pr-3 font-mono text-slate-300">{m.provider_id}</td>
                    <td className="py-2.5 pr-3 font-mono text-slate-300">
                      {m.context_window.toLocaleString()}
                    </td>
                    <td className="py-2.5 pr-3 font-mono text-slate-300">
                      {formatBytesToGb(m.estimated_vram_mb)}
                    </td>
                    <td className="py-2.5">
                      <Badge tone={m.available ? "success" : "neutral"}>
                        {m.available ? "Available" : "Unavailable"}
                      </Badge>
                    </td>
                  </tr>
                ))}
              </tbody>
            </table>
          </div>
        </Card>

        <Card
          title="Model Latency & Usage Analytics"
          subtitle="Average observed response latency (ms) per model"
        >
          {usageQuery.data && usageQuery.data.entries.length > 0 ? (
            <div className="space-y-3">
              <div className="h-56 w-full">
                <ResponsiveContainer width="100%" height="100%">
                  <BarChart data={usageQuery.data.entries}>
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
                    <Bar dataKey="avg_latency_ms" fill="#a78bfa" radius={[4, 4, 0, 0]} />
                  </BarChart>
                </ResponsiveContainer>
              </div>
              <div className="space-y-1.5 text-[11px]">
                {usageQuery.data.entries.map((e) => (
                  <div
                    key={`${e.provider_id}:${e.model}`}
                    className="flex flex-wrap items-center justify-between rounded border border-charcoal-800 bg-charcoal-950/50 px-2.5 py-1.5 font-mono text-slate-300"
                  >
                    <span>{e.provider_id}/{e.model}</span>
                    <span>
                      TTFT: {e.avg_ttft_ms ?? "—"}ms • TPS: {e.avg_tokens_per_second ?? "—"} • Fail:{" "}
                      {((e.failure_rate ?? 0) * 100).toFixed(1)}%
                    </span>
                  </div>
                ))}
              </div>
            </div>
          ) : (
            <EmptyState
              title="No model latency samples yet"
              description="Execute agent tasks or inference requests to collect real latency and token usage."
            />
          )}
        </Card>
      </div>
    </div>
  );
}
