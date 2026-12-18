/** Graph visualization: displays AgentGraph nodes and edges. */

export interface GraphNodeData {
  key: string;
  label: string;
  agentRole?: string;
  status: "pending" | "running" | "succeeded" | "failed" | "skipped" | "waiting";
  attempt: number;
  durationMs?: number;
  tokenUsage?: number;
  hasApproval: boolean;
  errorSummary?: string;
}

const STATUS_COLORS: Record<GraphNodeData["status"], string> = {
  pending: "bg-gray-300 border-gray-400",
  running: "bg-blue-200 border-blue-500 animate-pulse",
  succeeded: "bg-green-200 border-green-500",
  failed: "bg-red-200 border-red-500",
  skipped: "bg-gray-100 border-gray-300 border-dashed",
  waiting: "bg-amber-200 border-amber-500",
};

const STATUS_LABELS: Record<GraphNodeData["status"], string> = {
  pending: "Pending",
  running: "Running",
  succeeded: "Succeeded",
  failed: "Failed",
  skipped: "Skipped",
  waiting: "Waiting Approval",
};

interface GraphNodeProps {
  node: GraphNodeData;
  isSelected?: boolean;
  onClick?: () => void;
}

export function GraphNodeCard({ node, isSelected, onClick }: GraphNodeProps) {
  return (
    <button
      onClick={onClick}
      className={`flex flex-col gap-1 rounded-lg border-2 p-4 text-left transition-shadow hover:shadow-md
        ${STATUS_COLORS[node.status]}
        ${isSelected ? "ring-2 ring-blue-500 ring-offset-2" : ""}`}
    >
      <div className="flex items-center justify-between">
        <span className="text-sm font-semibold text-gray-800">{node.label}</span>
        <span className="rounded-full bg-white/70 px-2 py-0.5 text-xs font-medium text-gray-700">
          {STATUS_LABELS[node.status]}
        </span>
      </div>
      {node.agentRole && (
        <span className="text-xs text-gray-500">Role: {node.agentRole}</span>
      )}
      <div className="flex gap-3 text-xs text-gray-500">
        <span>Attempt {node.attempt}</span>
        {node.durationMs !== undefined && <span>{node.durationMs}ms</span>}
        {node.tokenUsage !== undefined && <span>{node.tokenUsage} tokens</span>}
      </div>
      {node.errorSummary && (
        <p className="text-xs text-red-600">{node.errorSummary}</p>
      )}
    </button>
  );
}

interface GraphViewProps {
  nodes: GraphNodeData[];
  selectedNode?: string;
  onSelectNode?: (nodeKey: string) => void;
}

export function GraphView({ nodes, selectedNode, onSelectNode }: GraphViewProps) {
  return (
    <div className="space-y-4">
      <h2 className="text-lg font-bold">Agent Graph</h2>
      <div className="grid grid-cols-1 gap-3 md:grid-cols-2 lg:grid-cols-3">
        {nodes.map((node) => (
          <GraphNodeCard
            key={node.key}
            node={node}
            isSelected={selectedNode === node.key}
            onClick={() => onSelectNode?.(node.key)}
          />
        ))}
      </div>
    </div>
  );
}