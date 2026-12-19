/**
 * Graph 节点运行时状态推导 ────────────────────────────────────────
 *
 * ## 为什么要把这段逻辑从页面里抽出来
 *
 * 后端推过来的是**扁平的、按时间排序的事件流**：
 *
 *   node.started(retrieve_context) → node.completed → node.started(plan_agent) → ...
 *
 * 而界面要画的是**每个节点当前长什么样**：
 *
 *   retrieve_context: 成功（耗时 120ms）
 *   plan_agent:       运行中
 *   coding_agent:     等待
 *
 * "事件流 → 状态表" 这一步是纯函数，跟 React 无关。
 * 放在页面组件里就只能靠手点页面来验证；抽出来之后可以直接跑单测
 * （见 node-runtime.test.ts），改坏了立刻能发现。
 *
 * 状态优先级也在这里统一处理：后发生的事件覆盖先发生的。
 */
import type { RunEvent } from "./run-stream-store";
import type { GraphNodeData } from "@/features/graph/graph-view";

/** 节点定义：顺序必须与后端 `build_software_change_graph` 的连线顺序一致。 */
export interface NodeDef {
  key: string;
  label: string;
  agentRole?: string;
  hasApproval?: boolean;
}

export const NODE_DEFS: NodeDef[] = [
  { key: "validate_input", label: "Validate Input" },
  { key: "retrieve_context", label: "Retrieve Context" },
  { key: "complexity_router", label: "Complexity Router" },
  { key: "fast_plan", label: "Fast Plan" },
  { key: "research_agent", label: "Research", agentRole: "research" },
  { key: "plan_agent", label: "Plan", agentRole: "planning" },
  { key: "plan_verifier", label: "Verify Plan" },
  { key: "approval_gate", label: "Approval", hasApproval: true },
  { key: "coding_agent", label: "Coding", agentRole: "coding" },
  { key: "test_agent", label: "Test", agentRole: "test" },
  { key: "review_agent", label: "Review", agentRole: "review" },
  { key: "result_verifier", label: "Verify Result" },
  { key: "finalize", label: "Finalize" },
];

/** 单个节点由事件推导出来的运行时状态。 */
export interface NodeRuntime {
  status: GraphNodeData["status"];
  durationMs?: number;
  tokenUsage?: number;
  error?: string;
}

/**
 * 把事件流折叠成"每个节点 → 运行时状态"的映射。
 *
 * 注意几个非直觉的点：
 * - `approval.requested` 把 approval_gate 标成 waiting，而不是 running：
 *   它确实在运行，但卡住的**是人**，界面上必须提示"等你操作"。
 * - `run.failed` 之后要清理残留的 running 节点。否则只要有一个节点
 *   没来得及发 node.failed，界面就会永远转圈。
 */
export function deriveNodeRuntime(events: RunEvent[]): Record<string, NodeRuntime> {
  const runtime: Record<string, NodeRuntime> = {};

  for (const event of events) {
    const node = typeof event.payload.node === "string" ? event.payload.node : undefined;

    if (event.type === "node.started" && node) {
      runtime[node] = { status: "running" };
    } else if (event.type === "workflow.routed") {
      // 复杂度路由完成：标记路由器成功，并将未被选中的另一条分支节点置为 skipped
      runtime.complexity_router = { status: "succeeded" };
      const executionPath =
        typeof event.payload.execution_path === "string" ? event.payload.execution_path : "";
      if (executionPath === "fast") {
        runtime.research_agent = { status: "skipped" };
        runtime.plan_agent = { status: "skipped" };
      } else if (executionPath === "full") {
        runtime.fast_plan = { status: "skipped" };
      }
    } else if (event.type === "node.completed" && node) {
      runtime[node] = {
        status: "succeeded",
        durationMs:
          typeof event.payload.duration_ms === "number" ? event.payload.duration_ms : undefined,
      };
    } else if (event.type === "node.failed" && node) {
      runtime[node] = { status: "failed", error: String(event.payload.reason ?? "") };
    } else if (event.type === "approval.requested") {
      runtime.approval_gate = { status: "waiting" };
    } else if (event.type === "approval.decided") {
      runtime.approval_gate = {
        status: event.payload.approved ? "succeeded" : "failed",
      };
    } else if (event.type === "run.failed") {
      for (const key of Object.keys(runtime)) {
        // 可选链：noUncheckedIndexedAccess 下 runtime[key] 可能是 undefined
        if (runtime[key]?.status === "running") {
          runtime[key] = { status: "failed", error: "运行中断" };
        }
      }
    }
  }

  return runtime;
}

/**
 * 把 NodeDef + 运行时状态合并成画图需要的节点数据。
 *
 * 没有运行时记录的节点一律是 pending —— 这是"还没轮到它"，不是"它失败了"。
 */
export function buildGraphNodes(runtime: Record<string, NodeRuntime>): GraphNodeData[] {
  return NODE_DEFS.map((def) => {
    const nodeRuntime = runtime[def.key];
    return {
      key: def.key,
      label: def.label,
      agentRole: def.agentRole,
      status: nodeRuntime?.status ?? "pending",
      attempt: 1,
      durationMs: nodeRuntime?.durationMs,
      tokenUsage: nodeRuntime?.tokenUsage,
      hasApproval: def.hasApproval ?? false,
      errorSummary: nodeRuntime?.error,
    };
  });
}
