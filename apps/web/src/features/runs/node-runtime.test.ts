/**
 * 节点状态推导测试 ─────────────────────────────────────────────
 *
 * 这段逻辑之前埋在页面组件里，只能靠手点页面验证；现在抽成纯函数，
 * 下面每个用例都对应一个"线上真的会出错"的场景。
 */
import { describe, expect, it } from "vitest";
import { buildGraphNodes, deriveNodeRuntime, NODE_DEFS } from "./node-runtime";
import type { RunEvent } from "./run-stream-store";

let seq = 0;

function event(type: string, payload: Record<string, unknown> = {}): RunEvent {
  seq += 1;
  return { id: String(seq), seq, type, payload };
}

describe("deriveNodeRuntime", () => {
  it("node.started 让节点变成 running", () => {
    const runtime = deriveNodeRuntime([event("node.started", { node: "plan_agent" })]);
    expect(runtime.plan_agent?.status).toBe("running");
  });

  it("node.completed 记下成功与耗时", () => {
    const runtime = deriveNodeRuntime([
      event("node.started", { node: "research_agent" }),
      event("node.completed", { node: "research_agent", duration_ms: 1234 }),
    ]);
    expect(runtime.research_agent).toEqual({ status: "succeeded", durationMs: 1234 });
  });

  it("node.failed 带上失败原因", () => {
    const runtime = deriveNodeRuntime([
      event("node.failed", { node: "test_agent", reason: "退出码 1" }),
    ]);
    expect(runtime.test_agent?.status).toBe("failed");
    expect(runtime.test_agent?.error).toBe("退出码 1");
  });

  it("审批请求把 approval_gate 标成 waiting 而不是 running", () => {
    // waiting 的语义是"在等人"，界面上必须显示成可操作状态，
    // 如果标成 running，用户会以为系统还在自己干活。
    const runtime = deriveNodeRuntime([event("approval.requested")]);
    expect(runtime.approval_gate?.status).toBe("waiting");
  });

  it("审批同意 / 拒绝分别映射成 succeeded / failed", () => {
    expect(deriveNodeRuntime([event("approval.decided", { approved: true })]).approval_gate?.status)
      .toBe("succeeded");
    expect(deriveNodeRuntime([event("approval.decided", { approved: false })]).approval_gate?.status)
      .toBe("failed");
  });

  it("run.failed 会清掉残留的 running 节点", () => {
    // 真实场景：进程被 kill，node.failed 没来得及发出来。
    // 如果不清掉，界面会永远停在一个转圈的节点上。
    const runtime = deriveNodeRuntime([
      event("node.started", { node: "coding_agent" }),
      event("run.failed"),
    ]);
    expect(runtime.coding_agent?.status).toBe("failed");
  });

  it("workflow.routed 根据 Fast Path / Full Path 自动将未走分支标为 skipped", () => {
    const fastRuntime = deriveNodeRuntime([
      event("workflow.routed", { node: "complexity_router", execution_path: "fast" }),
    ]);
    expect(fastRuntime.complexity_router?.status).toBe("succeeded");
    expect(fastRuntime.research_agent?.status).toBe("skipped");
    expect(fastRuntime.plan_agent?.status).toBe("skipped");

    const fullRuntime = deriveNodeRuntime([
      event("workflow.routed", { node: "complexity_router", execution_path: "full" }),
    ]);
    expect(fullRuntime.complexity_router?.status).toBe("succeeded");
    expect(fullRuntime.fast_plan?.status).toBe("skipped");
  });

  it("没有 node 字段的事件不会污染状态表", () => {
    const runtime = deriveNodeRuntime([event("node.started")]);
    expect(Object.keys(runtime)).toHaveLength(0);
  });
});

describe("buildGraphNodes", () => {
  it("没有运行时记录的节点是 pending，不是失败", () => {
    const nodes = buildGraphNodes({});
    expect(nodes).toHaveLength(NODE_DEFS.length);
    expect(nodes.every((n) => n.status === "pending")).toBe(true);
  });

  it("节点顺序与后端图的顺序保持一致", () => {
    // 顺序错了界面会画出一条"倒着走"的流程线
    expect(NODE_DEFS.map((n) => n.key)).toEqual([
      "validate_input",
      "retrieve_context",
      "complexity_router",
      "fast_plan",
      "research_agent",
      "plan_agent",
      "plan_verifier",
      "approval_gate",
      "coding_agent",
      "test_agent",
      "review_agent",
      "result_verifier",
      "finalize",
    ]);
  });

  it("只有审批门带 hasApproval 标记", () => {
    const withApproval = buildGraphNodes({}).filter((n) => n.hasApproval);
    expect(withApproval.map((n) => n.key)).toEqual(["approval_gate"]);
  });
});
