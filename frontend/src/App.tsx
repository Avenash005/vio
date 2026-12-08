import { lazy, Suspense, useState } from "react";
import type { ReactNode } from "react";
import { QueryClient, QueryClientProvider } from "@tanstack/react-query";
import { BrowserRouter, Navigate, Route, Routes } from "react-router-dom";
import { DashboardLayout } from "./layouts/DashboardLayout";
import { CommandSpacePage } from "./pages/CommandSpacePage";
import { AuthGate } from "./components/AuthGate";
import { LoadingPanel } from "./components/ui/StatePanels";

const AgentsPage = lazy(() => import("./pages/AgentsPage").then((module) => ({ default: module.AgentsPage })));
const GitHubPage = lazy(() => import("./pages/GitHubPage").then((module) => ({ default: module.GitHubPage })));
const ModelsPage = lazy(() => import("./pages/ModelsPage").then((module) => ({ default: module.ModelsPage })));
const OverviewPage = lazy(() => import("./pages/OverviewPage").then((module) => ({ default: module.OverviewPage })));
const SettingsPage = lazy(() => import("./pages/SettingsPage").then((module) => ({ default: module.SettingsPage })));
const TasksPage = lazy(() => import("./pages/TasksPage").then((module) => ({ default: module.TasksPage })));
const ToolsPage = lazy(() => import("./pages/ToolsPage").then((module) => ({ default: module.ToolsPage })));

function loadPage(element: ReactNode) {
  return <Suspense fallback={<LoadingPanel label="Loading dashboard page..." />}>{element}</Suspense>;
}

export function createAppQueryClient(): QueryClient {
  return new QueryClient({
    defaultOptions: {
      queries: {
        retry: 1,
        staleTime: 2000,
        refetchOnWindowFocus: false,
      },
    },
  });
}

export function AppRoutes() {
  return (
    <Routes>
      <Route element={<DashboardLayout />}>
        <Route path="/" element={<CommandSpacePage />} />
        <Route path="/overview" element={loadPage(<OverviewPage />)} />
        <Route path="/agents" element={loadPage(<AgentsPage />)} />
        <Route path="/tasks" element={loadPage(<TasksPage />)} />
        <Route path="/models" element={loadPage(<ModelsPage />)} />
        <Route path="/github" element={loadPage(<GitHubPage />)} />
        <Route path="/tools" element={loadPage(<ToolsPage />)} />
        <Route path="/settings" element={loadPage(<SettingsPage />)} />
        <Route path="*" element={<Navigate to="/" replace />} />
      </Route>
    </Routes>
  );
}

export function App() {
  const [queryClient] = useState(() => createAppQueryClient());
  return (
    <QueryClientProvider client={queryClient}>
      <BrowserRouter>
        <AuthGate><AppRoutes /></AuthGate>
      </BrowserRouter>
    </QueryClientProvider>
  );
}
