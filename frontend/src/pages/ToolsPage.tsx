import { useState, type FormEvent } from "react";
import { useMutation, useQuery, useQueryClient } from "@tanstack/react-query";
import { Play, Plug, ShieldAlert, Wrench } from "lucide-react";
import { Badge, statusToTone } from "../components/ui/Badge";
import { Button } from "../components/ui/Button";
import { Card } from "../components/ui/Card";
import { ConfirmModal } from "../components/ui/ConfirmModal";
import { EmptyState, ErrorBanner } from "../components/ui/StatePanels";
import { useAgentsQuery } from "../hooks/useVioletQueries";
import { violetApi } from "../services/api";
import { useAppStore } from "../stores/appStore";
import { formatRelativeTime } from "../utils/format";

export function ToolsPage() {
  const queryClient = useQueryClient();
  const demoMode = useAppStore((s) => s.demoMode);

  const [agentFilter, setAgentFilter] = useState<string>("");
  const [selectedToolId, setSelectedToolId] = useState<string>("fs.list_dir");
  const [execAgentId, setExecAgentId] = useState<string>("chief_architect");
  const [argsJson, setArgsJson] = useState<string>('{"path": "."}');
  const [auditStatusFilter, setAuditStatusFilter] = useState<string>("");
  const [jsonError, setJsonError] = useState<string | null>(null);
  const [confirmExecOpen, setConfirmExecOpen] = useState(false);

  const agentsQuery = useAgentsQuery();
  const toolsQuery = useQuery({
    queryKey: ["tools", "list", agentFilter, demoMode],
    queryFn: () =>
      demoMode
        ? Promise.resolve({ count: 0, tools: [] })
        : violetApi.listTools(agentFilter || undefined),
  });
  const mcpQuery = useQuery({
    queryKey: ["mcp", "servers", demoMode],
    queryFn: () =>
      demoMode ? Promise.resolve({ count: 0, servers: [] }) : violetApi.listMcpServers(),
  });
  const auditQuery = useQuery({
    queryKey: ["tools", "audit", auditStatusFilter, demoMode],
    queryFn: () =>
      demoMode
        ? Promise.resolve({ count: 0, logs: [] })
        : violetApi.listToolAuditLogs(50, auditStatusFilter || undefined),
  });

  const executeMutation = useMutation({
    mutationFn: (approvedActions: string[]) => {
      const parsed = JSON.parse(argsJson) as Record<string, unknown>;
      return violetApi.executeTool(selectedToolId, {
        agent_id: execAgentId,
        arguments: parsed,
        approved_actions: approvedActions,
      });
    },
    onSuccess: () => {
      setConfirmExecOpen(false);
      void queryClient.invalidateQueries({ queryKey: ["tools", "audit"] });
    },
    onError: () => {
      setConfirmExecOpen(false);
      void queryClient.invalidateQueries({ queryKey: ["tools", "audit"] });
    },
  });

  const discoverMcpMutation = useMutation({
    mutationFn: (serverId: string) => violetApi.discoverMcpServer(serverId),
    onSuccess: () => {
      void queryClient.invalidateQueries({ queryKey: ["mcp", "servers"] });
      void queryClient.invalidateQueries({ queryKey: ["tools", "list"] });
    },
  });

  const selectedTool = (toolsQuery.data?.tools ?? []).find((t) => t.id === selectedToolId);

  const handleRunSubmit = (e: FormEvent) => {
    e.preventDefault();
    setJsonError(null);
    try {
      JSON.parse(argsJson);
    } catch {
      setJsonError("Arguments must be valid JSON object syntax.");
      return;
    }
    if (selectedTool?.requires_approval || selectedTool?.destructive) {
      setConfirmExecOpen(true);
    } else {
      executeMutation.mutate([]);
    }
  };

  return (
    <div className="space-y-6">
      <div>
        <h1 className="text-xl font-semibold tracking-tight text-slate-100">
          Tool & MCP Center
        </h1>
        <p className="mt-1 text-sm text-slate-400">
          Extensible tool registry, least-privilege permissions, MCP servers, and audit trail.
        </p>
      </div>

      {(executeMutation.error || discoverMcpMutation.error || jsonError) && (
        <ErrorBanner
          message={
            jsonError ??
            executeMutation.error?.message ??
            discoverMcpMutation.error?.message ??
            "Tool error"
          }
        />
      )}

      <div className="grid grid-cols-1 gap-6 xl:grid-cols-3">
        <Card
          title={`Registered Tools (${toolsQuery.data?.count ?? 0})`}
          subtitle="Filter by agent role to inspect least-privilege boundaries"
          className="xl:col-span-2"
          action={
            <select
              aria-label="Filter tools by agent"
              value={agentFilter}
              onChange={(e) => setAgentFilter(e.target.value)}
              className="rounded-lg border border-charcoal-700 bg-charcoal-950 px-2.5 py-1.5 text-xs text-slate-200"
            >
              <option value="">All Agents</option>
              {(agentsQuery.data?.agents ?? []).map((a) => (
                <option key={a.id} value={a.id}>
                  {a.name}
                </option>
              ))}
            </select>
          }
        >
          {toolsQuery.data && toolsQuery.data.tools.length > 0 ? (
            <div className="grid max-h-96 grid-cols-1 gap-2.5 overflow-y-auto pr-1 sm:grid-cols-2">
              {toolsQuery.data.tools.map((tool) => (
                <button
                  key={tool.id}
                  type="button"
                  onClick={() => setSelectedToolId(tool.id)}
                  className={`rounded-lg border p-3 text-left text-xs transition-colors ${
                    selectedToolId === tool.id
                      ? "border-violetstar-500 bg-charcoal-850"
                      : "border-charcoal-700 bg-charcoal-950/60 hover:border-charcoal-600"
                  }`}
                >
                  <div className="flex items-center justify-between gap-2">
                    <span className="font-mono font-semibold text-slate-100">{tool.id}</span>
                    <div className="flex gap-1">
                      <Badge tone="neutral">{tool.category}</Badge>
                      {(tool.destructive || tool.requires_approval) && (
                        <Badge tone="warning">approval</Badge>
                      )}
                    </div>
                  </div>
                  <p className="mt-1 line-clamp-2 text-slate-400">{tool.description}</p>
                  <p className="mt-2 font-mono text-[11px] text-violetstar-400">
                    Perms: {tool.required_permissions.join(", ") || "none"}
                  </p>
                </button>
              ))}
            </div>
          ) : (
            <EmptyState
              title="No matching tools"
              description="Adjust the agent filter or connect to the backend."
            />
          )}
        </Card>

        <Card
          title="Execute Tool"
          subtitle="Runs through ToolExecutor with permission checks & auditing"
          action={<Wrench className="h-4 w-4 text-violetstar-400" />}
        >
          <form onSubmit={handleRunSubmit} className="space-y-3 text-xs">
            <label className="block text-slate-300">
              Selected Tool
              <input
                type="text"
                readOnly
                value={selectedToolId}
                className="mt-1 w-full rounded-lg border border-charcoal-700 bg-charcoal-950 px-3 py-2 font-mono text-slate-100"
              />
            </label>
            <label className="block text-slate-300">
              Execute As Agent
              <select
                value={execAgentId}
                onChange={(e) => setExecAgentId(e.target.value)}
                className="mt-1 w-full rounded-lg border border-charcoal-700 bg-charcoal-950 px-2.5 py-2 text-slate-100"
              >
                {(agentsQuery.data?.agents ?? []).map((a) => (
                  <option key={a.id} value={a.id}>
                    {a.name}
                  </option>
                ))}
              </select>
            </label>
            <label className="block text-slate-300">
              Arguments (JSON)
              <textarea
                rows={4}
                value={argsJson}
                onChange={(e) => setArgsJson(e.target.value)}
                className="mt-1 w-full rounded-lg border border-charcoal-700 bg-charcoal-950 px-3 py-2 font-mono text-slate-100"
              />
            </label>
            <Button
              type="submit"
              variant="primary"
              className="w-full"
              disabled={executeMutation.isPending || demoMode}
            >
              <Play className="h-3.5 w-3.5" />
              {executeMutation.isPending ? "Executing..." : "Run Tool"}
            </Button>
          </form>

          {executeMutation.data && (
            <pre className="mt-3 max-h-40 overflow-auto rounded-lg border border-emerald-500/30 bg-charcoal-950 p-2.5 font-mono text-[11px] text-emerald-200">
              {JSON.stringify(executeMutation.data.output, null, 2)}
            </pre>
          )}
        </Card>
      </div>

      <div className="grid grid-cols-1 gap-6 lg:grid-cols-2">
        <Card
          title="MCP Server Integrations"
          subtitle="Configured Model Context Protocol servers (config/mcp.yaml)"
          action={<Plug className="h-4 w-4 text-violetstar-400" />}
        >
          <div className="space-y-2.5">
            {(mcpQuery.data?.servers ?? []).map((srv) => (
              <div
                key={srv.id}
                className="flex flex-wrap items-center justify-between gap-2 rounded-lg border border-charcoal-700 bg-charcoal-950/60 p-3 text-xs"
              >
                <div>
                  <div className="flex items-center gap-2">
                    <span className="font-semibold text-slate-100">{srv.name}</span>
                    <Badge tone={srv.connected ? "success" : srv.enabled ? "neutral" : "warning"}>
                      {srv.connected ? "connected" : srv.enabled ? srv.transport : "disabled"}
                    </Badge>
                  </div>
                  <p className="mt-1 font-mono text-[11px] text-slate-400">
                    Tools: {srv.discovered_tools.length}
                    {srv.missing_env.length > 0
                      ? ` • Missing env: ${srv.missing_env.join(", ")}`
                      : ""}
                  </p>
                </div>
                <Button
                  size="sm"
                  variant="secondary"
                  disabled={!srv.enabled || discoverMcpMutation.isPending || demoMode}
                  onClick={() => discoverMcpMutation.mutate(srv.id)}
                >
                  Discover Tools
                </Button>
              </div>
            ))}
          </div>
        </Card>

        <Card
          title="Tool Execution Audit Logs"
          subtitle="Secret-redacted compliance trail for every tool attempt"
          action={
            <select
              aria-label="Filter audit logs by status"
              value={auditStatusFilter}
              onChange={(e) => setAuditStatusFilter(e.target.value)}
              className="rounded-lg border border-charcoal-700 bg-charcoal-950 px-2.5 py-1 text-xs text-slate-200"
            >
              <option value="">All Statuses</option>
              <option value="succeeded">succeeded</option>
              <option value="denied">denied</option>
              <option value="approval_required">approval_required</option>
              <option value="timeout">timeout</option>
              <option value="failed">failed</option>
            </select>
          }
        >
          {auditQuery.data && auditQuery.data.logs.length > 0 ? (
            <div className="max-h-72 space-y-2 overflow-y-auto pr-1">
              {[...auditQuery.data.logs].reverse().map((log) => (
                <div
                  key={log.id}
                  className="rounded-lg border border-charcoal-700 bg-charcoal-950/60 px-3 py-2 text-xs"
                >
                  <div className="flex items-center justify-between gap-2">
                    <span className="font-mono text-slate-100">
                      {log.tool_id} <span className="text-slate-500">by {log.agent_id}</span>
                    </span>
                    <div className="flex items-center gap-2">
                      <Badge tone={statusToTone(log.status)}>{log.status}</Badge>
                      <span className="font-mono text-[11px] text-slate-500">
                        {formatRelativeTime(log.timestamp_utc)}
                      </span>
                    </div>
                  </div>
                  {log.error && <p className="mt-1 text-rose-300">{log.error}</p>}
                </div>
              ))}
            </div>
          ) : (
            <EmptyState
              title="No audit events recorded"
              description="Tool invocations, denials, and approval gates will be logged here."
            />
          )}
        </Card>
      </div>

      <ConfirmModal
        open={confirmExecOpen}
        title="Approval Required for Tool Execution"
        description={`Tool '${selectedToolId}' requires explicit approval (${selectedTool?.approval_action ?? "destructive"}). Proceed?`}
        confirmLabel="Approve & Execute"
        danger={Boolean(selectedTool?.destructive)}
        onCancel={() => setConfirmExecOpen(false)}
        onConfirm={() => {
          const gate = selectedTool?.approval_action ?? "delete_files";
          executeMutation.mutate([gate]);
        }}
      >
        <div className="flex items-center gap-2 rounded border border-amber-500/30 bg-amber-500/10 p-2 text-xs text-amber-200">
          <ShieldAlert className="h-4 w-4 shrink-0" />
          <span>Action will be recorded in the tool audit log.</span>
        </div>
      </ConfirmModal>
    </div>
  );
}
