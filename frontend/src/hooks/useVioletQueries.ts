import { useQuery } from "@tanstack/react-query";
import { violetApi } from "../services/api";
import {
  DEMO_AGENTS,
  DEMO_AGENT_STATUS,
  DEMO_HEALTH,
  DEMO_MODELS,
  DEMO_ORCH_STATUS,
  DEMO_PROVIDERS_HEALTH,
  DEMO_SYSTEM,
  DEMO_TASKS,
  DEMO_USAGE,
} from "../services/demoData";
import { useAppStore } from "../stores/appStore";
import type { TaskState } from "../types/api";

export function useHealthQuery() {
  const demo = useAppStore((s) => s.demoMode);
  const poll = useAppStore((s) => s.pollIntervalMs);
  return useQuery({
    queryKey: ["health", demo],
    queryFn: () => (demo ? Promise.resolve(DEMO_HEALTH) : violetApi.getHealth()),
    refetchInterval: demo ? false : poll * 2,
  });
}

export function useSystemQuery() {
  const demo = useAppStore((s) => s.demoMode);
  const poll = useAppStore((s) => s.pollIntervalMs);
  return useQuery({
    queryKey: ["system", demo],
    queryFn: () => (demo ? Promise.resolve(DEMO_SYSTEM) : violetApi.getSystem()),
    refetchInterval: demo ? false : poll * 2,
  });
}

export function useAgentsQuery() {
  const demo = useAppStore((s) => s.demoMode);
  return useQuery({
    queryKey: ["agents", "definitions", demo],
    queryFn: () => (demo ? Promise.resolve(DEMO_AGENTS) : violetApi.listAgents()),
  });
}

export function useAgentsStatusQuery() {
  const demo = useAppStore((s) => s.demoMode);
  const poll = useAppStore((s) => s.pollIntervalMs);
  return useQuery({
    queryKey: ["agents", "status", demo],
    queryFn: () => (demo ? Promise.resolve(DEMO_AGENT_STATUS) : violetApi.getAgentsStatus()),
    refetchInterval: demo ? false : poll,
  });
}

export function useOrchestratorStatusQuery() {
  const demo = useAppStore((s) => s.demoMode);
  const poll = useAppStore((s) => s.pollIntervalMs);
  return useQuery({
    queryKey: ["orchestrator", "status", demo],
    queryFn: () => (demo ? Promise.resolve(DEMO_ORCH_STATUS) : violetApi.getOrchestratorStatus()),
    refetchInterval: demo ? false : poll,
  });
}

export function useTasksQuery(state?: TaskState) {
  const demo = useAppStore((s) => s.demoMode);
  const poll = useAppStore((s) => s.pollIntervalMs);
  return useQuery({
    queryKey: ["orchestrator", "tasks", state ?? "ALL", demo],
    queryFn: () => (demo ? Promise.resolve(DEMO_TASKS) : violetApi.listTasks(state)),
    refetchInterval: demo ? false : poll,
  });
}

export function useProvidersHealthQuery() {
  const demo = useAppStore((s) => s.demoMode);
  return useQuery({
    queryKey: ["models", "providers-health", demo],
    queryFn: () =>
      demo ? Promise.resolve(DEMO_PROVIDERS_HEALTH) : violetApi.checkProvidersHealth(),
  });
}

export function useModelsQuery() {
  const demo = useAppStore((s) => s.demoMode);
  return useQuery({
    queryKey: ["models", "list", demo],
    queryFn: () => (demo ? Promise.resolve(DEMO_MODELS) : violetApi.listModels(true)),
  });
}

export function useModelUsageQuery() {
  const demo = useAppStore((s) => s.demoMode);
  const poll = useAppStore((s) => s.pollIntervalMs);
  return useQuery({
    queryKey: ["models", "usage", demo],
    queryFn: () => (demo ? Promise.resolve(DEMO_USAGE) : violetApi.getModelUsage()),
    refetchInterval: demo ? false : poll * 2,
  });
}
