import {
  Activity,
  Bot,
  Cpu,
  GitBranch,
  LayoutDashboard,
  ListChecks,
  Menu,
  MessageSquareCode,
  RefreshCw,
  Settings,
  Wrench,
  X,
} from "lucide-react";
import { NavLink, Outlet } from "react-router-dom";
import { Badge, statusToTone } from "../components/ui/Badge";
import { Button } from "../components/ui/Button";
import { useOrchestratorStream } from "../hooks/useOrchestratorStream";
import { useHealthQuery, useOrchestratorStatusQuery } from "../hooks/useVioletQueries";
import { useAppStore } from "../stores/appStore";
import { violetApi } from "../services/api";
import { useQueryClient } from "@tanstack/react-query";

const NAV_ITEMS = [
  { to: "/", label: "Command Space", icon: MessageSquareCode, end: true },
  { to: "/overview", label: "Overview", icon: LayoutDashboard, end: false },
  { to: "/agents", label: "Agents", icon: Bot, end: false },
  { to: "/tasks", label: "Task Orchestrator", icon: ListChecks, end: false },
  { to: "/models", label: "Model Control", icon: Cpu, end: false },
  { to: "/github", label: "GitHub Engineering", icon: GitBranch, end: false },
  { to: "/tools", label: "Tool & MCP Center", icon: Wrench, end: false },
  { to: "/settings", label: "System Settings", icon: Settings, end: false },
] as const;

export function DashboardLayout() {
  const queryClient = useQueryClient();
  const sidebarOpen = useAppStore((s) => s.sidebarOpen);
  const setSidebarOpen = useAppStore((s) => s.setSidebarOpen);
  const demoMode = useAppStore((s) => s.demoMode);
  const sseState = useAppStore((s) => s.sseState);
  const authRequired = useAppStore((s) => s.authRequired);
  const clearAuth = useAppStore((s) => s.clearAuth);

  const { reconnect } = useOrchestratorStream(true);
  const healthQuery = useHealthQuery();
  const orchQuery = useOrchestratorStatusQuery();

  const backendOnline = healthQuery.isSuccess && !healthQuery.isError;
  const activeSlots = orchQuery.data?.slots.active_slots ?? 0;
  const maxSlots = orchQuery.data?.slots.max_concurrent_slots ?? 5;

  return (
    <div className="flex min-h-screen bg-charcoal-950 text-slate-100">
      {sidebarOpen && (
        <div
          onClick={() => setSidebarOpen(false)}
          className="fixed inset-0 z-30 bg-black/60 lg:hidden"
        />
      )}

      <aside
        className={`fixed inset-y-0 left-0 z-40 flex w-64 flex-col border-r border-charcoal-700 bg-charcoal-900 transition-transform duration-200 lg:static lg:translate-x-0 ${
          sidebarOpen ? "translate-x-0" : "-translate-x-full"
        }`}
      >
        <div className="flex h-16 items-center justify-between border-b border-charcoal-700 px-5">
          <div className="flex items-center gap-2.5">
            <div className="flex h-8 w-8 items-center justify-center rounded-lg bg-violetstar-600 text-sm font-bold text-white">
              V
            </div>
            <div>
              <p className="text-sm font-semibold tracking-tight text-slate-100">
                Violet Orchestrator
              </p>
              <p className="text-[11px] text-violetstar-400">Violet Star Platform</p>
            </div>
          </div>
          <button
            type="button"
            aria-label="Close navigation"
            onClick={() => setSidebarOpen(false)}
            className="rounded p-1 text-slate-400 hover:bg-charcoal-800 lg:hidden"
          >
            <X className="h-4 w-4" />
          </button>
        </div>

        <nav aria-label="Main navigation" className="flex-1 space-y-1 p-3">
          {NAV_ITEMS.map(({ to, label, icon: Icon, end }) => (
            <NavLink
              key={to}
              to={to}
              end={end}
              onClick={() => setSidebarOpen(false)}
              className={({ isActive }) =>
                `flex items-center gap-3 rounded-lg px-3 py-2 text-sm font-medium transition-colors ${
                  isActive
                    ? "bg-violetstar-600/20 text-violetstar-400 border border-violetstar-600/30"
                    : "text-slate-300 hover:bg-charcoal-800 hover:text-slate-100 border border-transparent"
                }`
              }
            >
              <Icon className="h-4 w-4 shrink-0" />
              <span>{label}</span>
            </NavLink>
          ))}
        </nav>

        <div className="border-t border-charcoal-700 p-4 text-xs text-slate-400">
          <div className="flex items-center justify-between">
            <span>Version</span>
            <span className="font-mono text-slate-200">
              v{healthQuery.data?.version ?? "0.7.0"}
            </span>
          </div>
          <div className="mt-1.5 flex items-center justify-between">
            <span>Phase</span>
            <span className="font-mono text-violetstar-400">
              {healthQuery.data?.phase ?? "—"}
            </span>
          </div>
        </div>
      </aside>

      <div className="flex min-w-0 flex-1 flex-col">
        <header className="sticky top-0 z-20 flex h-16 items-center justify-between gap-3 border-b border-charcoal-700 bg-charcoal-950/95 px-4 backdrop-blur sm:px-6">
          <div className="flex items-center gap-3">
            <button
              type="button"
              aria-label="Open navigation"
              onClick={() => setSidebarOpen(true)}
              className="rounded-lg border border-charcoal-700 bg-charcoal-900 p-2 text-slate-300 hover:bg-charcoal-800 lg:hidden"
            >
              <Menu className="h-4 w-4" />
            </button>
            <div className="hidden items-center gap-2 sm:flex">
              <Activity className="h-4 w-4 text-violetstar-400" />
              <span className="text-xs font-medium text-slate-400">
                Multi-Model Multi-Agent Control Plane
              </span>
            </div>
          </div>

          <div className="flex flex-wrap items-center gap-2">
            {demoMode && <Badge tone="warning">Demo Mode Active</Badge>}
            {!demoMode && authRequired && <Badge tone="success">Authenticated Live Mode</Badge>}
            {authRequired && <Button size="sm" variant="ghost" onClick={() => {
              void violetApi.logout().catch(() => undefined).finally(() => {
                clearAuth();
                queryClient.clear();
              });
            }}>Log out</Button>}
            <Badge tone={backendOnline ? "success" : "danger"}>
              Backend: {backendOnline ? "Connected" : "Offline"}
            </Badge>
            <Badge tone={statusToTone(sseState)}>SSE: {sseState}</Badge>
            <Badge tone="violet">
              Slots: {activeSlots}/{maxSlots}
            </Badge>
            {sseState !== "connected" && !demoMode && (
              <Button size="sm" variant="ghost" onClick={reconnect} aria-label="Reconnect SSE">
                <RefreshCw className="h-3.5 w-3.5" />
              </Button>
            )}
          </div>
        </header>

        <main className="mx-auto w-full max-w-7xl flex-1 p-4 sm:p-6">
          <Outlet />
        </main>
      </div>
    </div>
  );
}
