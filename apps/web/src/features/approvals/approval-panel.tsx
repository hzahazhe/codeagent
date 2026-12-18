/** Approval panel: displays pending approvals with approve/reject actions. */
import { useState } from "react";

export interface Approval {
  id: string;
  run_id: string;
  action: string;
  files: string[];
  risk_level: "low" | "medium" | "high";
  reason: string;
  status: "pending" | "approved" | "rejected";
}

interface ApprovalCardProps {
  approval: Approval;
  onApprove?: (id: string) => Promise<void>;
  onReject?: (id: string, reason?: string) => Promise<void>;
}

const RISK_COLORS: Record<Approval["risk_level"], string> = {
  low: "border-green-300 bg-green-50",
  medium: "border-amber-300 bg-amber-50",
  high: "border-red-300 bg-red-50",
};

export function ApprovalCard({ approval, onApprove, onReject }: ApprovalCardProps) {
  const [rejectReason, setRejectReason] = useState("");
  const [isSubmitting, setIsSubmitting] = useState(false);
  const isResolved = approval.status !== "pending";

  const handleApprove = async () => {
    setIsSubmitting(true);
    try {
      await onApprove?.(approval.id);
    } finally {
      setIsSubmitting(false);
    }
  };

  const handleReject = async () => {
    setIsSubmitting(true);
    try {
      await onReject?.(approval.id, rejectReason || undefined);
    } finally {
      setIsSubmitting(false);
    }
  };

  return (
    <div className={`rounded-lg border-2 p-4 ${RISK_COLORS[approval.risk_level]}`}>
      <div className="mb-2 flex items-center justify-between">
        <h3 className="font-semibold">{approval.action}</h3>
        <span
          className={`rounded-full px-2 py-0.5 text-xs font-medium uppercase
            ${approval.risk_level === "high" ? "bg-red-200 text-red-800" : ""}
            ${approval.risk_level === "medium" ? "bg-amber-200 text-amber-800" : ""}
            ${approval.risk_level === "low" ? "bg-green-200 text-green-800" : ""}`}
        >
          {approval.risk_level}
        </span>
      </div>
      <p className="mb-2 text-sm text-gray-600">{approval.reason}</p>
      {approval.files.length > 0 && (
        <div className="mb-3">
          <span className="text-xs font-medium text-gray-500">Files affected:</span>
          <ul className="mt-1 list-inside list-disc text-sm text-gray-700">
            {approval.files.map((f) => (
              <li key={f}>{f}</li>
            ))}
          </ul>
        </div>
      )}

      {isResolved ? (
        <p
          className={`text-sm font-medium
            ${approval.status === "approved" ? "text-green-700" : "text-red-700"}`}
        >
          {approval.status === "approved" ? "Approved" : "Rejected"}
        </p>
      ) : (
        <div className="flex flex-col gap-2">
          <div className="flex gap-2">
            <button
              onClick={handleApprove}
              disabled={isSubmitting}
              className="rounded bg-green-600 px-4 py-1.5 text-sm text-white hover:bg-green-700 disabled:opacity-50"
            >
              Approve
            </button>
            <button
              onClick={handleReject}
              disabled={isSubmitting}
              className="rounded bg-red-600 px-4 py-1.5 text-sm text-white hover:bg-red-700 disabled:opacity-50"
            >
              Reject
            </button>
          </div>
          <input
            type="text"
            value={rejectReason}
            onChange={(e) => setRejectReason(e.target.value)}
            placeholder="Optional: reason for rejection"
            className="rounded border px-2 py-1 text-sm"
          />
        </div>
      )}
    </div>
  );
}

interface ApprovalListProps {
  approvals: Approval[];
  onApprove?: (id: string) => Promise<void>;
  onReject?: (id: string, reason?: string) => Promise<void>;
}

export function ApprovalList({ approvals, onApprove, onReject }: ApprovalListProps) {
  const pending = approvals.filter((a) => a.status === "pending");
  const resolved = approvals.filter((a) => a.status !== "pending");

  return (
    <div className="space-y-4">
      <h2 className="text-lg font-bold">
        Approvals
        {pending.length > 0 && (
          <span className="ml-2 rounded-full bg-amber-500 px-2 py-0.5 text-sm text-white">
            {pending.length} pending
          </span>
        )}
      </h2>

      {pending.length === 0 && <p className="text-gray-500">No pending approvals.</p>}

      {pending.map((a) => (
        <ApprovalCard key={a.id} approval={a} onApprove={onApprove} onReject={onReject} />
      ))}

      {resolved.length > 0 && (
        <>
          <h3 className="text-md font-semibold text-gray-500">Resolved</h3>
          {resolved.map((a) => (
            <ApprovalCard key={a.id} approval={a} />
          ))}
        </>
      )}
    </div>
  );
}