/**
 * Run 列表页 ────────────────────────────────────────────────────
 *
 * 导航栏里的 "Runs" 之前直接跳到 /repositories，属于"点了但没反应"的死链。
 * 这个页面补上它应有的内容：所有 Run 的当前状态，点进去看工作台。
 *
 * 只做三件事，保持简单：
 * - 列出 run（状态 / 图名 / 创建时间）
 * - 状态徽章用颜色区分（运行中要能一眼看出来）
 * - 点一行进 /runs/:runId
 */
import { Link } from "react-router-dom";
import { useRuns } from "./hooks";

const STATUS_STYLE: Record<string, string> = {
  queued: "bg-gray-100 text-gray-700",
  running: "bg-blue-100 text-blue-700 animate-pulse",
  waiting_approval: "bg-amber-100 text-amber-800",
  succeeded: "bg-green-100 text-green-700",
  failed: "bg-red-100 text-red-700",
  cancelled: "bg-gray-100 text-gray-500",
};

const STATUS_LABEL: Record<string, string> = {
  queued: "排队中",
  running: "运行中",
  waiting_approval: "等待审批",
  succeeded: "已完成",
  failed: "失败",
  cancelled: "已取消",
};

function formatTime(value?: string | null): string {
  if (!value) return "—";
  const date = new Date(value);
  if (Number.isNaN(date.getTime())) return "—";
  return date.toLocaleString("zh-CN", { hour12: false });
}

export function RunsPage() {
  const { data, isLoading, refetch, isFetching } = useRuns();

  return (
    <div className="p-8">
      <div className="mb-6 flex items-center justify-between">
        <div>
          <h1 className="text-2xl font-bold text-gray-900">运行记录</h1>
          <p className="mt-1 text-sm text-gray-500">
            每次 Agent 执行都是一条 Run，点进去看实时过程与产物
          </p>
        </div>
        <button
          onClick={() => void refetch()}
          disabled={isFetching}
          className="rounded-lg bg-white px-4 py-2 text-sm font-medium text-gray-700 ring-1 ring-gray-300 transition-colors hover:bg-gray-50 disabled:opacity-50"
        >
          {isFetching ? "刷新中..." : "刷新"}
        </button>
      </div>

      {isLoading ? (
        <div className="space-y-3">
          {[1, 2, 3].map((i) => (
            <div key={i} className="h-16 animate-pulse rounded-lg bg-gray-100" />
          ))}
        </div>
      ) : !data?.items.length ? (
        <div className="rounded-lg border-2 border-dashed border-gray-300 p-16 text-center">
          <div className="mb-4 text-5xl">🛠️</div>
          <h3 className="text-lg font-medium text-gray-900">还没有运行记录</h3>
          <p className="mx-auto mt-1 max-w-md text-sm text-gray-500">
            去「任务」页面建一个任务并启动 Run，这里就会出现执行记录
          </p>
          <Link
            to="/tasks"
            className="mt-6 inline-block rounded-lg bg-blue-600 px-6 py-2.5 text-sm font-medium text-white transition-colors hover:bg-blue-700"
          >
            去创建任务
          </Link>
        </div>
      ) : (
        <div className="overflow-hidden rounded-lg border border-gray-200 bg-white shadow-sm">
          <table className="min-w-full divide-y divide-gray-200 text-sm">
            <thead className="bg-gray-50">
              <tr>
                <th className="px-4 py-3 text-left font-medium text-gray-500">Run ID</th>
                <th className="px-4 py-3 text-left font-medium text-gray-500">状态</th>
                <th className="px-4 py-3 text-left font-medium text-gray-500">流程图</th>
                <th className="px-4 py-3 text-left font-medium text-gray-500">创建时间</th>
              </tr>
            </thead>
            <tbody className="divide-y divide-gray-100">
              {data.items.map((run) => (
                <tr key={run.id} className="transition-colors hover:bg-gray-50">
                  <td className="px-4 py-3">
                    <Link
                      to={`/runs/${run.id}`}
                      className="font-mono text-xs text-blue-700 hover:underline"
                    >
                      {run.id.slice(0, 8)}…
                    </Link>
                  </td>
                  <td className="px-4 py-3">
                    <span
                      className={`rounded-full px-2.5 py-0.5 text-xs font-medium ${
                        STATUS_STYLE[run.status] ?? "bg-gray-100 text-gray-700"
                      }`}
                    >
                      {STATUS_LABEL[run.status] ?? run.status}
                    </span>
                  </td>
                  <td className="px-4 py-3 text-gray-700">{run.graph_key}</td>
                  <td className="px-4 py-3 text-gray-500">{formatTime(run.created_at)}</td>
                </tr>
              ))}
            </tbody>
          </table>
        </div>
      )}
    </div>
  );
}
