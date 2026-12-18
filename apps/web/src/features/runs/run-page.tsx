/**
 * Run 工作台
 *
 * 一个页面回答四个问题：
 * 1. 现在跑到哪一步了？   → Graph 节点状态（来自 SSE 事件）
 * 2. 刚才发生了什么？     → 时间线（事件列表）
 * 3. 需要我做什么？       → 审批卡片（waiting_approval 时出现）
 * 4. 改了什么代码？       → Diff 面板（读取 patch 产物）
 *
 * 数据来源分两类，别混：
 * - **快照**（run 状态、产物列表）用 REST 拉，进入页面时拿一次；
 * - **增量**（节点开始/结束、工具调用）用 SSE 推，实时刷新。
 * 只用 SSE 会丢历史（刷新页面就空了），只用 REST 会看不到过程。
 */
import { useEffect, useMemo, useState } from "react";
import { useParams } from "react-router-dom";
import { useMutation, useQuery, useQueryClient } from "@tanstack/react-query";
import { useRun } from "./hooks";
import { useRunStreamStore } from "./run-stream-store";
import { RunStatusBar } from "./run-status-bar";
import { RunTimeline } from "./run-timeline";
import { GraphView } from "@/features/graph/graph-view";
import type { GraphNodeData } from "@/features/graph/graph-view";
import { apiGet, apiPost } from "@/shared/api/client";

// Graph 节点定义与"事件流 → 节点状态"的推导都在 node-runtime.ts 里。
// 抽出去是为了能对它单独跑单测（纯函数，不需要渲染整个页面）。
import { buildGraphNodes, deriveNodeRuntime } from "./node-runtime";

interface ApprovalPayload {
  summary?: string;
  changes?: Array<{ path?: string; description?: string; risk?: string }>;
  question?: string;
}

export function RunPage() {
  const { runId } = useParams<{ runId: string }>();
  const queryClient = useQueryClient();
  const { data: run, isLoading } = useRun(runId ?? "");
  const events = useRunStreamStore((s) => s.recentEvents);
  const connection = useRunStreamStore((s) => s.connection);
  const lastSeq = useRunStreamStore((s) => s.lastSeq);
  const connect = useRunStreamStore((s) => s.connect);
  const disconnect = useRunStreamStore((s) => s.disconnect);
  const [selectedNode, setSelectedNode] = useState<string | undefined>();

  // 进入页面连上事件流，离开时断开（避免后台一直占用连接）
  useEffect(() => {
    if (!runId) return;
    connect(runId);
    return () => disconnect();
  }, [runId, connect, disconnect]);

  // Diff 产物：可能还没生成（404），所以不重试、失败就是空
  const { data: patch } = useQuery<{ content: string }>({
    queryKey: ["runs", runId, "artifact", "patch"],
    queryFn: () => apiGet<{ content: string }>(`/runs/${runId}/artifacts/patch`),
    enabled: !!runId && (run?.status === "succeeded" || run?.status === "failed"),
    retry: false,
  });

  // 审批：批准/拒绝都走同一个接口，只是 approved 不同
  const decide = useMutation({
    mutationFn: (approved: boolean) =>
      apiPost(`/runs/${runId}/approve`, {
        approved,
        reason: approved ? "" : "用户在界面上拒绝",
      }),
    onSuccess: () => {
      queryClient.invalidateQueries({ queryKey: ["runs", runId] });
    },
  });

  const runtime = useMemo(() => deriveNodeRuntime(events), [events]);
  const graphNodes: GraphNodeData[] = useMemo(() => buildGraphNodes(runtime), [runtime]);

  const currentNode = graphNodes.find((n) => n.status === "running")?.key;
  const approvalRequest = [...events].reverse().find((e) => e.type === "approval.requested");
  const approvalPayload = (approvalRequest?.payload ?? {}) as ApprovalPayload;
  const needsApproval = run?.status === "waiting_approval";

  if (isLoading || !run) {
    return (
      <div className="p-8">
        <div className="h-8 w-48 animate-pulse rounded bg-gray-200" />
      </div>
    );
  }

  return (
    <div className="space-y-6 p-8">
      <RunStatusBar status={run.status} sseState={connection} currentNode={currentNode} />

      <div className="flex flex-wrap items-center gap-4 text-xs text-gray-500">
        <span>
          Run <code className="rounded bg-gray-100 px-1">{run.id.slice(0, 8)}</code>
        </span>
        <span>Graph: {run.graph_key}</span>
        <span>已收到事件: {events.length}</span>
        <span>游标 seq: {lastSeq}</span>
        {Object.keys(run.usage ?? {}).length > 0 && (
          <span>
            用量: {String((run.usage as Record<string, unknown>).tokens_used ?? 0)} tokens /{" "}
            {String((run.usage as Record<string, unknown>).tool_calls_made ?? 0)} 次工具调用
          </span>
        )}
      </div>

      {needsApproval && (
        <div className="rounded-lg border-2 border-amber-300 bg-amber-50 p-4">
          <h3 className="mb-1 font-semibold text-amber-900">需要你的批准</h3>
          <p className="mb-3 text-sm text-amber-800">
            {approvalPayload.question ?? "Agent 已经制定好修改计划，是否继续？"}
          </p>
          {approvalPayload.summary && (
            <p className="mb-3 text-sm text-gray-700">计划摘要：{approvalPayload.summary}</p>
          )}
          {approvalPayload.changes && approvalPayload.changes.length > 0 && (
            <ul className="mb-3 list-inside list-disc text-sm text-gray-700">
              {approvalPayload.changes.map((change, index) => (
                <li key={`${change.path}-${index}`}>
                  <code>{change.path}</code>
                  {change.risk ? ` · 风险 ${change.risk}` : ""}
                  {change.description ? ` · ${change.description}` : ""}
                </li>
              ))}
            </ul>
          )}
          <div className="flex gap-2">
            <button
              onClick={() => decide.mutate(true)}
              disabled={decide.isPending}
              className="rounded bg-green-600 px-4 py-1.5 text-sm text-white hover:bg-green-700 disabled:opacity-50"
            >
              批准并继续
            </button>
            <button
              onClick={() => decide.mutate(false)}
              disabled={decide.isPending}
              className="rounded bg-red-600 px-4 py-1.5 text-sm text-white hover:bg-red-700 disabled:opacity-50"
            >
              拒绝
            </button>
          </div>
        </div>
      )}

      {run.error_message && (
        <div className="rounded-lg border border-red-300 bg-red-50 p-4 text-sm text-red-800">
          <strong>失败原因：</strong>
          {run.error_message}
        </div>
      )}

      <div className="grid grid-cols-1 gap-6 lg:grid-cols-3">
        <div className="space-y-6 lg:col-span-2">
          <RunTimeline events={events} />

          {patch?.content && (
            <div className="rounded-lg border border-gray-200">
              <h2 className="border-b border-gray-200 px-4 py-2 text-sm font-semibold">
                代码变更（diff）
              </h2>
              <pre className="max-h-96 overflow-auto p-4 text-xs leading-relaxed text-gray-800">
                {patch.content}
              </pre>
            </div>
          )}
        </div>
        <div>
          <GraphView nodes={graphNodes} selectedNode={selectedNode} onSelectNode={setSelectedNode} />
        </div>
      </div>
    </div>
  );
}
