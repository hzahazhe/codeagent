import { useQuery } from "@tanstack/react-query";
import { apiGet } from "@/shared/api/client";

/**
 * Run 的类型定义必须覆盖后端 RunDetailResponse 的字段。
 * 少写字段不会在编译期报错，但运行时 `run.usage.tokens_used` 会是 undefined，
 * 所以这里显式列全（可选字段用 ? 标出）。
 */
export interface Run {
  id: string;
  task_id: string;
  status: string;
  graph_key: string;
  graph_version?: string;
  mode?: string;
  langgraph_thread_id?: string;
  budgets?: Record<string, unknown>;
  usage?: Record<string, unknown>;
  error_message?: string | null;
  created_at?: string | null;
}

export function useRuns(taskId?: string) {
  const query = taskId ? `?task_id=${taskId}` : "";
  return useQuery({
    queryKey: ["runs", { taskId }],
    queryFn: () => apiGet<{ items: Run[]; total: number }>(`/runs${query}`),
  });
}

export function useRun(id: string) {
  return useQuery({
    queryKey: ["runs", id],
    queryFn: () => apiGet<Run>(`/runs/${id}`),
    // Run 还在跑的时候要不停刷新快照，
    // 事件流负责"过程"，快照负责"状态"，两者互补
    refetchInterval: (query) => {
      const status = query.state.data?.status;
      return status === "queued" || status === "running" || status === "waiting_approval"
        ? 3000
        : false;
    },
    enabled: !!id,
  });
}

export const runKeys = {
  all: ["runs"] as const,
  detail: (id: string) => [...runKeys.all, "detail", id] as const,
  graph: (id: string) => [...runKeys.detail(id), "graph"] as const,
  artifacts: (id: string) => [...runKeys.detail(id), "artifacts"] as const,
} as const;
