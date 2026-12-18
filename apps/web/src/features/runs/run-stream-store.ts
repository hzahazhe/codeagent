/**
 * Run 实时流状态（Zustand）
 *
 * 这个 store 负责一件事：把 SSE 收到的事件变成界面能用的状态。
 *
 * 关键设计：
 * - `lastSeq` 是断线重连的锚点：重连时把它作为 last_event_id 传回去，
 *   服务端只会补发它之后的事件，所以刷新页面也不会重复/丢事件。
 * - `recentEvents` 保留最近 500 条：够看，又不会让浏览器内存无限涨。
 * - 连接状态单独存（connecting/open/retrying/closed），
 *   因为"事件流断了"和"任务失败了"是两件事，界面必须能区分。
 */
import { create } from "zustand";
import { RunEventSource } from "@/shared/api/sse";

export type ConnectionState = "idle" | "connecting" | "open" | "retrying" | "closed";

export interface RunEvent {
  id: string;
  seq: number;
  type: string;
  payload: Record<string, unknown>;
}

export interface RunStreamState {
  runId: string | null;
  connection: ConnectionState;
  lastSeq: number;
  provisionalTextByNode: Record<string, string>;
  recentEvents: RunEvent[];
  retryCount: number;
  connect: (runId: string, after?: number) => void;
  disconnect: () => void;
  addEvent: (event: RunEvent) => void;
  setConnection: (state: ConnectionState) => void;
}

// EventSource 实例放在模块作用域：一个页面同一时间只连一个 Run
let activeSource: RunEventSource | null = null;

export const useRunStreamStore = create<RunStreamState>((set, get) => ({
  runId: null,
  connection: "idle",
  lastSeq: 0,
  provisionalTextByNode: {},
  recentEvents: [],
  retryCount: 0,

  connect: (runId: string, after = 0) => {
    // 切换 Run 时先断旧连接，避免两个流同时往一个 store 里写
    activeSource?.disconnect();

    const source = new RunEventSource();
    activeSource = source;

    set({
      runId,
      connection: "connecting",
      lastSeq: after,
      recentEvents: [],
      provisionalTextByNode: {},
    });

    source.on("*", (raw) => {
      // 服务端发的是信封格式：{seq, type, payload}
      const envelope = raw as {
        seq?: number;
        type?: string;
        payload?: Record<string, unknown>;
      };
      if (typeof envelope?.seq !== "number" || !envelope.type) return;

      get().addEvent({
        id: `${envelope.seq}-${envelope.type}`,
        seq: envelope.seq,
        type: envelope.type,
        payload: envelope.payload ?? {},
      });

      // 收到任何事件就说明流是通的
      if (get().connection !== "open") get().setConnection("open");

      // 服务端在 Run 进入终态时发 run.closed，主动收尾
      if (envelope.type === "run.closed" || envelope.type === "run.missing") {
        get().disconnect();
      }
    });

    source.connect(runId, after > 0 ? after : undefined);

    // EventSource 的自动重连不会通知我们，这里用一个轻量探测：
    // 5 秒内没收到任何事件就标记为 retrying（不影响界面展示历史事件）
    window.setTimeout(() => {
      if (get().connection === "connecting" && get().runId === runId) {
        set((s) => ({
          connection: "retrying",
          retryCount: s.retryCount + 1,
        }));
      }
    }, 5000);
  },

  disconnect: () => {
    activeSource?.disconnect();
    activeSource = null;
    set({ connection: "closed" });
  },

  addEvent: (event: RunEvent) => {
    const state = get();
    // 乱序/重复事件直接丢弃：seq 是权威顺序
    if (event.seq <= state.lastSeq) return;

    set({
      lastSeq: event.seq,
      recentEvents: [...state.recentEvents.slice(-499), event],
    });
  },

  setConnection: (connection: ConnectionState) => {
    set({ connection });
  },
}));
