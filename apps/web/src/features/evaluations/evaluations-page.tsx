/**
 * 评测页 ────────────────────────────────────────────────────────
 *
 * 之前这个页面是一块写死的 "No evaluations run yet" 占位，
 * 而后端的 EvaluationRunner 早就写好了——纯粹是没接线。
 *
 * 页面做三件事：
 * 1. 列出历史评测运行（pass_rate 一眼可见）；
 * 2. 触发一次新评测（走 outbox，异步执行，不阻塞请求）；
 * 3. 展开某次评测看逐用例结果（哪条挂了、为什么挂）。
 */
import { useState } from "react";
import { useMutation, useQuery, useQueryClient } from "@tanstack/react-query";
import { apiPost } from "@/shared/api/client";

interface EvaluationRunItem {
  id: string;
  suite_id: string;
  suite_name: string;
  graph_version: string;
  prompt_version: string;
  status: string;
  summary: {
    total?: number;
    passed?: number;
    failed?: number;
    skipped?: number;
    pass_rate?: number;
  };
  created_at?: string | null;
  completed_at?: string | null;
}

interface EvaluationResultItem {
  id: string;
  case_id: string;
  case_name: string;
  passed: boolean;
  verdict: string;
  score: number;
  details: Record<string, unknown>;
  error_message?: string | null;
}

interface EvaluationDetail extends EvaluationRunItem {
  results: EvaluationResultItem[];
}

const STATUS_STYLE: Record<string, string> = {
  pending: "bg-gray-100 text-gray-700",
  running: "bg-blue-100 text-blue-700 animate-pulse",
  completed: "bg-green-100 text-green-700",
  failed: "bg-red-100 text-red-700",
};

const STATUS_LABEL: Record<string, string> = {
  pending: "排队中",
  running: "运行中",
  completed: "已完成",
  failed: "失败",
};

/** pass_rate 是 0~1 的小数，界面上要变成百分比；没有数据时显示 "—" 而不是 0%。 */
function formatRate(rate?: number): string {
  if (typeof rate !== "number" || Number.isNaN(rate)) return "—";
  return `${Math.round(rate * 100)}%`;
}

export function EvaluationsPage() {
  const queryClient = useQueryClient();
  const [expanded, setExpanded] = useState<string | null>(null);

  const { data: runs = [], isLoading, refetch, isFetching } = useQuery<EvaluationRunItem[]>({
    queryKey: ["evaluations"],
    queryFn: () => apiPost<EvaluationRunItem[]>("/evaluations/search", { limit: 20 }),
    // 有正在跑的评测时轮询，跑完就停
    refetchInterval: (query) => {
      const items = query.state.data;
      const busy = items?.some((r) => r.status === "pending" || r.status === "running");
      return busy ? 3000 : false;
    },
  });

  const trigger = useMutation({
    mutationFn: () => apiPost<EvaluationRunItem | null>("/evaluations/run", { suite_id: "default" }),
    onSuccess: () => {
      queryClient.invalidateQueries({ queryKey: ["evaluations"] });
    },
  });

  const detail = useQuery<EvaluationDetail>({
    queryKey: ["evaluations", expanded],
    queryFn: () => apiPost<EvaluationDetail>(`/evaluations/${expanded}/results`, {}),
    enabled: !!expanded,
  });

  return (
    <div className="p-8">
      <div className="mb-6 flex items-start justify-between">
        <div>
          <h1 className="text-2xl font-bold text-gray-900">评测</h1>
          <p className="mt-1 text-sm text-gray-500">
            用固定用例反复跑 Agent，回答"这次改动是变好还是变差"
          </p>
        </div>
        <div className="flex gap-3">
          <button
            onClick={() => void refetch()}
            disabled={isFetching}
            className="rounded-lg bg-white px-4 py-2 text-sm font-medium text-gray-700 ring-1 ring-gray-300 transition-colors hover:bg-gray-50 disabled:opacity-50"
          >
            {isFetching ? "刷新中..." : "刷新"}
          </button>
          <button
            onClick={() => trigger.mutate()}
            disabled={trigger.isPending}
            className="rounded-lg bg-blue-600 px-4 py-2 text-sm font-medium text-white transition-colors hover:bg-blue-700 disabled:opacity-50"
          >
            {trigger.isPending ? "提交中..." : "运行一次评测"}
          </button>
        </div>
      </div>

      {trigger.isSuccess && (
        <div className="mb-4 rounded-lg bg-blue-50 p-3 text-sm text-blue-800">
          已提交评测任务，Worker 会异步执行；页面会自动刷新进度。
        </div>
      )}
      {trigger.error && (
        <div className="mb-4 rounded-lg bg-red-50 p-3 text-sm text-red-700">
          提交失败：{trigger.error.message}
        </div>
      )}

      {isLoading ? (
        <div className="space-y-3">
          {[1, 2, 3].map((i) => (
            <div key={i} className="h-16 animate-pulse rounded-lg bg-gray-100" />
          ))}
        </div>
      ) : !runs.length ? (
        <div className="rounded-lg border-2 border-dashed border-gray-300 p-16 text-center">
          <div className="mb-4 text-5xl">🧪</div>
          <h3 className="text-lg font-medium text-gray-900">还没有评测记录</h3>
          <p className="mx-auto mt-1 max-w-md text-sm text-gray-500">
            点右上角「运行一次评测」，会用内置的 release-gate 套件跑一遍安全检查用例
          </p>
        </div>
      ) : (
        <div className="space-y-3">
          {runs.map((run) => (
            <div
              key={run.id}
              className="rounded-lg border border-gray-200 bg-white p-5 shadow-sm"
            >
              <div className="flex flex-wrap items-center justify-between gap-3">
                <div>
                  <div className="flex items-center gap-3">
                    <h3 className="text-base font-semibold text-gray-900">
                      {run.suite_name || run.suite_id.slice(0, 8)}
                    </h3>
                    <span
                      className={`rounded-full px-2.5 py-0.5 text-xs font-medium ${
                        STATUS_STYLE[run.status] ?? "bg-gray-100 text-gray-700"
                      }`}
                    >
                      {STATUS_LABEL[run.status] ?? run.status}
                    </span>
                  </div>
                  <p className="mt-1 text-xs text-gray-500">
                    {run.graph_version} / {run.prompt_version}
                  </p>
                </div>

                <div className="flex items-center gap-6 text-sm">
                  <div className="text-center">
                    <div className="text-lg font-semibold text-gray-900">
                      {formatRate(run.summary?.pass_rate)}
                    </div>
                    <div className="text-xs text-gray-500">通过率</div>
                  </div>
                  <div className="text-center">
                    <div className="text-lg font-semibold text-green-600">
                      {run.summary?.passed ?? 0}
                    </div>
                    <div className="text-xs text-gray-500">通过</div>
                  </div>
                  <div className="text-center">
                    <div className="text-lg font-semibold text-red-600">
                      {run.summary?.failed ?? 0}
                    </div>
                    <div className="text-xs text-gray-500">失败</div>
                  </div>
                  <div className="text-center">
                    <div className="text-lg font-semibold text-gray-500">
                      {run.summary?.skipped ?? 0}
                    </div>
                    <div className="text-xs text-gray-500">跳过</div>
                  </div>
                  <button
                    onClick={() => setExpanded(expanded === run.id ? null : run.id)}
                    className="rounded-lg bg-white px-3 py-1.5 text-xs font-medium text-gray-700 ring-1 ring-gray-300 hover:bg-gray-50"
                  >
                    {expanded === run.id ? "收起" : "看用例"}
                  </button>
                </div>
              </div>

              {expanded === run.id && (
                <div className="mt-4 border-t border-gray-100 pt-4">
                  {detail.isLoading ? (
                    <div className="h-10 animate-pulse rounded bg-gray-100" />
                  ) : !detail.data?.results.length ? (
                    <p className="text-sm text-gray-500">这次评测没有产生用例结果。</p>
                  ) : (
                    <ul className="divide-y divide-gray-100">
                      {detail.data.results.map((result) => (
                        <li key={result.id} className="flex items-start justify-between gap-4 py-2">
                          <div>
                            <div className="flex items-center gap-2">
                              <span
                                className={
                                  result.passed
                                    ? "text-green-600"
                                    : result.verdict === "skipped"
                                      ? "text-gray-400"
                                      : "text-red-600"
                                }
                              >
                                {result.passed ? "✓" : result.verdict === "skipped" ? "○" : "✗"}
                              </span>
                              <span className="text-sm text-gray-800">{result.case_name}</span>
                              <span className="rounded bg-gray-100 px-1.5 py-0.5 text-xs text-gray-600">
                                {result.verdict}
                              </span>
                            </div>
                            {result.error_message && (
                              <p className="mt-1 ml-6 text-xs text-red-600">
                                {result.error_message}
                              </p>
                            )}
                          </div>
                          <span className="text-xs text-gray-500">
                            score {result.score.toFixed(2)}
                          </span>
                        </li>
                      ))}
                    </ul>
                  )}
                </div>
              )}
            </div>
          ))}
        </div>
      )}
    </div>
  );
}
