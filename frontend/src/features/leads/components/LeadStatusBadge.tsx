import type { LeadDisplayStatus, LeadListItem } from "../types";

export const leadStatusLabels: Record<LeadDisplayStatus, string> = {
  assigned: "已分配",
  reassignable: "可重新分配",
  invalid: "无效",
  unassigned: "未分配",
};

type Props = {
  lead: Pick<LeadListItem, "status" | "display_status" | "can_reassign"> & {
    invitation?: { can_reassign?: boolean };
  };
  className: "status" | "status-badge";
};

export function LeadStatusBadge({ lead, className }: Props) {
  const canReassign = lead.can_reassign ?? lead.invitation?.can_reassign;
  const status = lead.display_status ?? (canReassign ? "reassignable" : lead.status);
  return <span className={`${className} ${status === "reassignable" ? "assigned" : status}`}>{leadStatusLabels[status]}</span>;
}
