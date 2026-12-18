/** Approvals page: lists all pending and resolved approvals. */
import { ApprovalList } from "@/features/approvals/approval-panel";
import type { Approval } from "@/features/approvals/approval-panel";
import { apiPost } from "@/shared/api/client";
import { useQuery, useMutation, useQueryClient } from "@tanstack/react-query";

export function ApprovalsPage() {
  const queryClient = useQueryClient();

  const { data: approvals = [], isLoading } = useQuery<Approval[]>({
    queryKey: ["approvals"],
    queryFn: () => apiPost<Approval[]>("/approvals/search", {}),
  });

  // apiPost<void>：这两个接口的响应体前端用不到，
  // 声明成 void 才能和 ApprovalList 的 onApprove/onReject 签名
  // （返回 Promise<void>）对上。否则 apiPost 默认返回 unknown，
  // Promise<unknown> 不能赋给 Promise<void>。
  const approveMutation = useMutation({
    mutationFn: (id: string) =>
      apiPost<void>(`/approvals/${id}/decision`, { decision: "approve" }),
    onSuccess: () => queryClient.invalidateQueries({ queryKey: ["approvals"] }),
  });

  const rejectMutation = useMutation({
    mutationFn: ({ id, reason }: { id: string; reason?: string }) =>
      apiPost<void>(`/approvals/${id}/decision`, { decision: "reject", reason }),
    onSuccess: () => queryClient.invalidateQueries({ queryKey: ["approvals"] }),
  });

  if (isLoading) {
    return (
      <div className="p-8">
        <div className="h-6 w-32 animate-pulse rounded bg-gray-200" />
      </div>
    );
  }

  return (
    <div className="max-w-3xl p-8">
      <ApprovalList
        approvals={approvals}
        onApprove={(id) => approveMutation.mutateAsync(id)}
        onReject={(id, reason) => rejectMutation.mutateAsync({ id, reason })}
      />
    </div>
  );
}