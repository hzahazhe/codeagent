/** Run status bar: shows current run state and budgets. */
interface RunStatusBarProps {
  status: string;
  duration?: string;
  sseState?: string;
  currentNode?: string;
  tokensUsed?: number;
  toolCalls?: number;
  pendingApprovals?: number;
  onCancel?: () => void;
  onResume?: () => void;
}

const STATUS_VARIANTS: Record<string, string> = {
  queued: "bg-gray-100 text-gray-700",
  running: "bg-blue-100 text-blue-700",
  waiting_approval: "bg-amber-100 text-amber-700",
  paused: "bg-purple-100 text-purple-700",
  succeeded: "bg-green-100 text-green-700",
  failed: "bg-red-100 text-red-700",
  cancelled: "bg-gray-200 text-gray-500",
};

export function RunStatusBar({
  status,
  duration,
  sseState,
  currentNode,
  tokensUsed,
  toolCalls,
  pendingApprovals,
  onCancel,
  onResume,
}: RunStatusBarProps) {
  return (
    <div className="flex flex-wrap items-center gap-4 rounded-lg border border-gray-200 bg-white p-4 shadow-sm">
      <span
        className={`rounded-full px-3 py-1 text-sm font-semibold ${STATUS_VARIANTS[status] ?? "bg-gray-100 text-gray-700"}`}
      >
        {status.replace(/_/g, " ")}
      </span>

      {duration && <span className="text-sm text-gray-500">{duration}</span>}

      {sseState && sseState !== "open" && (
        <span className="text-xs text-amber-600">SSE: {sseState}</span>
      )}

      {currentNode && (
        <span className="text-sm text-gray-600">
          Node: <span className="font-mono text-xs">{currentNode}</span>
        </span>
      )}

      <div className="flex-1" />

      <div className="flex items-center gap-4 text-sm text-gray-500">
        {tokensUsed !== undefined && <span>{tokensUsed.toLocaleString()} tokens</span>}
        {toolCalls !== undefined && <span>{toolCalls} tool calls</span>}
        {pendingApprovals !== undefined && pendingApprovals > 0 && (
          <span className="font-medium text-amber-600">{pendingApprovals} pending approvals</span>
        )}
      </div>

      <div className="flex gap-2">
        {status === "running" && onCancel && (
          <button
            onClick={onCancel}
            className="rounded bg-red-600 px-3 py-1 text-xs text-white hover:bg-red-700"
          >
            Cancel
          </button>
        )}
        {status === "paused" && onResume && (
          <button
            onClick={onResume}
            className="rounded bg-blue-600 px-3 py-1 text-xs text-white hover:bg-blue-700"
          >
            Resume
          </button>
        )}
      </div>
    </div>
  );
}