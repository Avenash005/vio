import { useState, type FormEvent } from "react";
import { useQuery, useQueryClient } from "@tanstack/react-query";
import { KeyRound, Server, Shield, Sliders } from "lucide-react";
import { Badge } from "../components/ui/Badge";
import { Button } from "../components/ui/Button";
import { Card } from "../components/ui/Card";
import { ErrorBanner } from "../components/ui/StatePanels";
import { useHealthQuery, useSystemQuery } from "../hooks/useVioletQueries";
import { violetApi } from "../services/api";
import { useAppStore } from "../stores/appStore";
import { formatBytesToGb } from "../utils/format";

export function SettingsPage() {
  const queryClient = useQueryClient();
  const apiBaseUrl = useAppStore((s) => s.apiBaseUrl);
  const setApiBaseUrl = useAppStore((s) => s.setApiBaseUrl);
  const demoMode = useAppStore((s) => s.demoMode);
  const setDemoMode = useAppStore((s) => s.setDemoMode);
  const pollIntervalMs = useAppStore((s) => s.pollIntervalMs);
  const setPollIntervalMs = useAppStore((s) => s.setPollIntervalMs);

  const [urlInput, setUrlInput] = useState(apiBaseUrl);

  const healthQuery = useHealthQuery();
  const systemQuery = useSystemQuery();
  const providersQuery = useQuery({
    queryKey: ["models", "providers", demoMode],
    queryFn: () =>
      demoMode ? Promise.resolve({ count: 0, providers: [] }) : violetApi.listProviders(),
  });

  const handleSaveConnection = (e: FormEvent) => {
    e.preventDefault();
    setApiBaseUrl(urlInput);
    void queryClient.invalidateQueries();
  };

  return (
    <div className="space-y-6">
      <div>
        <h1 className="text-xl font-semibold tracking-tight text-slate-100">System Settings</h1>
        <p className="mt-1 text-sm text-slate-400">
          Backend connection preferences, concurrency limits, credential readiness, and security policies.
        </p>
      </div>

      {healthQuery.error && <ErrorBanner message={healthQuery.error.message} />}

      <div className="grid grid-cols-1 gap-6 lg:grid-cols-2">
        <Card
          title="Backend Connection & UI Preferences"
          subtitle="Configure REST/SSE endpoint target and polling cadence"
          action={<Server className="h-4 w-4 text-violetstar-400" />}
        >
          <form onSubmit={handleSaveConnection} className="space-y-4 text-xs">
            <label className="block text-slate-300">
              Backend Base URL (leave empty to use Vite /api proxy)
              <input
                type="text"
                value={urlInput}
                onChange={(e) => setUrlInput(e.target.value)}
                placeholder="http://127.0.0.1:8000"
                className="mt-1 w-full rounded-lg border border-charcoal-700 bg-charcoal-950 px-3 py-2 font-mono text-slate-100"
              />
            </label>

            <label className="block text-slate-300">
              Fallback Polling Interval (ms)
              <select
                value={pollIntervalMs}
                onChange={(e) => setPollIntervalMs(Number(e.target.value))}
                className="mt-1 w-full rounded-lg border border-charcoal-700 bg-charcoal-950 px-3 py-2 text-slate-100"
              >
                <option value={3000}>3000 ms</option>
                <option value={5000}>5000 ms (Default)</option>
                <option value={10000}>10000 ms</option>
                <option value={30000}>30000 ms</option>
              </select>
            </label>

            <div className="flex items-center justify-between rounded-lg border border-charcoal-700 bg-charcoal-950/60 p-3">
              <div>
                <p className="font-medium text-slate-200">Explicit Demo Mode</p>
                <p className="text-[11px] text-slate-400">
                  Preview UI with labeled static fixtures when backend is offline.
                </p>
              </div>
              <input
                type="checkbox"
                aria-label="Toggle Demo Mode"
                checked={demoMode}
                onChange={(e) => setDemoMode(e.target.checked)}
                className="h-4 w-4 rounded border-charcoal-700 bg-charcoal-950 text-violetstar-600"
              />
            </div>

            <div className="flex items-center justify-between">
              <Badge tone={healthQuery.isSuccess ? "success" : "danger"}>
                {healthQuery.isSuccess
                  ? `Connected (${healthQuery.data.service} v${healthQuery.data.version})`
                  : "Disconnected"}
              </Badge>
              <Button type="submit" variant="primary" size="sm">
                Apply Connection
              </Button>
            </div>
          </form>
        </Card>

        <Card
          title="Provider Credential Readiness"
          subtitle="Secret values are never exposed or transmitted to the frontend"
          action={<KeyRound className="h-4 w-4 text-violetstar-400" />}
        >
          <div className="space-y-2.5 text-xs">
            {(providersQuery.data?.providers ?? []).map((p) => (
              <div
                key={p.id}
                className="flex items-center justify-between rounded-lg border border-charcoal-700 bg-charcoal-950/60 px-3 py-2.5"
              >
                <div>
                  <p className="font-medium text-slate-100">{p.name}</p>
                  <p className="font-mono text-[11px] text-slate-400">
                    {p.api_key_env ?? "Local daemon"}
                  </p>
                </div>
                <Badge tone={p.api_key_configured ? "success" : "warning"}>
                  {p.requires_api_key
                    ? p.api_key_configured
                      ? "Env Var Set"
                      : "Not Configured"
                    : "No Key Required"}
                </Badge>
              </div>
            ))}
          </div>
        </Card>
      </div>

      {systemQuery.data && (
        <div className="grid grid-cols-1 gap-6 lg:grid-cols-2">
          <Card
            title="Agent Concurrency & Hardware Limits"
            subtitle="Read-only configuration enforced by backend settings.yaml"
            action={<Sliders className="h-4 w-4 text-violetstar-400" />}
          >
            <div className="space-y-2 text-xs">
              <div className="flex justify-between rounded-lg bg-charcoal-950/60 px-3 py-2">
                <span className="text-slate-400">Concurrent Execution Slots</span>
                <span className="font-mono text-slate-100">
                  {systemQuery.data.orchestrator.max_concurrent_slots}
                </span>
              </div>
              <div className="flex justify-between rounded-lg bg-charcoal-950/60 px-3 py-2">
                <span className="text-slate-400">Target Local VRAM Budget</span>
                <span className="font-mono text-slate-100">
                  {formatBytesToGb(systemQuery.data.hardware_budget.target_vram_mb)}
                </span>
              </div>
              <div className="flex justify-between rounded-lg bg-charcoal-950/60 px-3 py-2">
                <span className="text-slate-400">Max Simultaneous Large Local Models</span>
                <span className="font-mono text-slate-100">
                  {systemQuery.data.hardware_budget.max_simultaneous_local_large_models}
                </span>
              </div>
              <div className="flex justify-between rounded-lg bg-charcoal-950/60 px-3 py-2">
                <span className="text-slate-400">Heavy Reasoning Cloud Preference</span>
                <span className="font-mono text-slate-100">
                  {String(systemQuery.data.hardware_budget.prefer_cloud_for_heavy_reasoning)}
                </span>
              </div>
            </div>
          </Card>

          <Card
            title="Security & Approval Policy"
            subtitle="Immutable backend safety boundaries"
            action={<Shield className="h-4 w-4 text-violetstar-400" />}
          >
            <div className="space-y-3 text-xs">
              <div className="flex items-center justify-between rounded-lg bg-charcoal-950/60 px-3 py-2">
                <span className="text-slate-400">GitHub Remote Writes</span>
                <Badge tone={systemQuery.data.security_policy.github_write_enabled ? "warning" : "success"}>
                  {systemQuery.data.security_policy.github_write_enabled ? "Enabled" : "Disabled (Safe)"}
                </Badge>
              </div>
              <div>
                <p className="mb-2 text-slate-400">Operations Requiring Explicit Approval</p>
                <div className="flex flex-wrap gap-1.5">
                  {systemQuery.data.security_policy.require_approval_for.map((gate) => (
                    <Badge key={gate} tone="warning">
                      {gate}
                    </Badge>
                  ))}
                </div>
              </div>
            </div>
          </Card>
        </div>
      )}
    </div>
  );
}
