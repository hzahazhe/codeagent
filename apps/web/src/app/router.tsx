import { Routes, Route, Navigate, NavLink } from "react-router-dom";
import { ErrorBoundary } from "./error-boundary";
import { RunPage } from "@/features/runs/run-page";
import { RunsPage } from "@/features/runs/runs-page";
import { ApprovalsPage } from "@/features/approvals/approvals-page";
import { lazy, Suspense } from "react";
import type { ReactNode } from "react";

// Lazy-loaded pages for code splitting
const RepositoriesPage = lazy(() =>
  import("@/features/repositories/repositories-page").then((m) => ({ default: m.RepositoriesPage })),
);
const TasksPage = lazy(() =>
  import("@/features/tasks/tasks-page").then((m) => ({ default: m.TasksPage })),
);
const EvaluationsPage = lazy(() =>
  import("@/features/evaluations/evaluations-page").then((m) => ({ default: m.EvaluationsPage })),
);
const SettingsPage = lazy(() =>
  import("@/features/settings/settings-page").then((m) => ({ default: m.SettingsPage })),
);

function PageLoader() {
  return (
    <div className="flex items-center justify-center p-12">
      <div className="h-8 w-8 animate-spin rounded-full border-4 border-blue-500 border-t-transparent" />
    </div>
  );
}

/**
 * 导航项。
 *
 * 这里用 `<NavLink>` 而不是 `<a href>`，很重要：
 * `<a>` 会触发浏览器整页刷新——SPA 的 React 状态、事件流连接、
 * React Query 缓存全部丢掉，用户每次点导航都像重开了一次应用。
 * NavLink 只是前端路由跳转，页面状态可以保留。
 */
const NAV_ITEMS: Array<{ to: string; label: string }> = [
  { to: "/repositories", label: "Repositories" },
  { to: "/tasks", label: "Tasks" },
  { to: "/runs", label: "Runs" },
  { to: "/approvals", label: "Approvals" },
  { to: "/evaluations", label: "Evaluations" },
  { to: "/settings", label: "Settings" },
];

function Layout({ children }: { children: ReactNode }) {
  return (
    <div className="flex min-h-screen flex-col bg-gray-50">
      <nav className="border-b bg-white px-6 py-3 shadow-sm">
        <div className="flex items-center gap-6">
          <NavLink to="/repositories" className="text-lg font-bold text-blue-700">
            RepoForge
          </NavLink>
          {NAV_ITEMS.map((item) => (
            <NavLink
              key={item.to}
              to={item.to}
              className={({ isActive }) =>
                `text-sm ${isActive ? "font-medium text-blue-700" : "text-gray-600 hover:text-gray-900"}`
              }
            >
              {item.label}
            </NavLink>
          ))}
        </div>
      </nav>
      <main className="flex-1">{children}</main>
    </div>
  );
}

export function App() {
  return (
    <ErrorBoundary>
      <Layout>
        <Suspense fallback={<PageLoader />}>
          <Routes>
            <Route path="/" element={<Navigate to="/repositories" replace />} />
            <Route path="/repositories" element={<RepositoriesPage />} />
            <Route path="/repositories/:repositoryId" element={<RepositoriesPage />} />
            <Route path="/tasks" element={<TasksPage />} />
            <Route path="/tasks/:taskId" element={<TasksPage />} />
            <Route path="/runs" element={<RunsPage />} />
            <Route path="/runs/:runId" element={<RunPage />} />
            <Route path="/approvals" element={<ApprovalsPage />} />
            <Route path="/evaluations" element={<EvaluationsPage />} />
            <Route path="/settings" element={<SettingsPage />} />
          </Routes>
        </Suspense>
      </Layout>
    </ErrorBoundary>
  );
}