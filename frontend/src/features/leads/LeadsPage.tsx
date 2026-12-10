import { readPendingAssignment } from "./pendingAssignment";
import { AssignmentHistory } from "./components/AssignmentHistory";
import { Reassignment } from "./components/Reassignment";
import { PageHeader, MetricStrip, ListSurface, ListHeader, FilterBar } from '../../shared/ui/ManagementLayout';
import { useEffect, useState } from "react";

import { ApiError, formatBusinessError } from "../../shared/api/client";
import { Pagination } from "../../shared/ui/Pagination";
import { postMutationMessage, runPostMutationRefresh } from "../../shared/utils/postMutation";
import { batchMarkInvalid, createLead, exportLeads, markLeadInvalid, restoreLead as restoreLeadApi, revealContact } from "./api";
import { CreateLeadModal } from "./components/CreateLeadModal";
import { InvalidLeadModal } from "./components/InvalidLeadModal";
import { LeadDetailDrawer } from "./components/LeadDetailDrawer";
import { LeadsTable } from "./components/LeadsTable";
import { leadStatusLabels } from "./components/LeadStatusBadge";
import { RestoreLeadModal } from "./components/RestoreLeadModal";
import { useLeadsPage } from "./useLeadsPage";
import type { DuplicateLeadErrorData, InvalidLeadPayload, LeadCreatePayload, LeadDisplayStatus } from "./types";
import { listSales } from "../sales/api";
import type { SalesItem } from "../sales/types";

const statusOptions: LeadDisplayStatus[] = ["assigned", "reassignable", "invalid"];

const pageSizeOptions = [20, 50, 100];

function statValue(value: number | undefined) {
  return value === undefined ? "-" : value.toLocaleString("zh-CN");
}

export function LeadsPage({operatorId="local"}:{operatorId?:string}={}) {
  const pendingKey="chejin.pendingManualAssignment."+operatorId;
  const [showBatches,setShowBatches]=useState(false);
  const [assignmentIds, setAssignmentIds] = useState<string[]|null>(null);
  const [createOpen, setCreateOpen] = useState(false);
  const [transferReviewLeadId, setTransferReviewLeadId] = useState<string | null>(null);
  const [duplicateData, setDuplicateData] = useState<DuplicateLeadErrorData | null>(null);
  const [createError, setCreateError] = useState<string | null>(null);
  const [submitting, setSubmitting] = useState(false);
  const [invalidLeadIds, setInvalidLeadIds] = useState<string[] | null>(null);
  const [invalidError, setInvalidError] = useState<string | null>(null);
  const [actionMessage, setActionMessage] = useState<string | null>(null);
  const [actionError, setActionError] = useState<string | null>(null);
  const [actionBusy, setActionBusy] = useState<string | null>(null);
  const [restoreLeadId, setRestoreLeadId] = useState<string | null>(null);
  const [restoreError, setRestoreError] = useState<string | null>(null);
  const [salesOptions, setSalesOptions] = useState<SalesItem[]>([]);
  const [revealedPhones, setRevealedPhones] = useState<Record<string, string>>({});
  const leads = useLeadsPage(!createOpen && !submitting && !actionBusy && !invalidLeadIds && !restoreLeadId && !transferReviewLeadId);

  useEffect(() => {
    const controller = new AbortController();
    void listSales(controller.signal)
      .then((data) => setSalesOptions(data.items))
      .catch(() => setSalesOptions([]));
    return () => controller.abort();
  }, []);

  async function handleCreate(payload: LeadCreatePayload, options?: { continueAdding?: boolean }) {
    setSubmitting(true);
    setCreateError(null);
    setDuplicateData(null);

    let created: Awaited<ReturnType<typeof createLead>>;
    try {
      created = await createLead(payload);
    } catch (err) {
      if (err instanceof ApiError && err.code === "LEAD_PHONE_DUPLICATED") {
        setDuplicateData(err.data as DuplicateLeadErrorData);
        setCreateError(formatBusinessError(err, "新增客户失败，请稍后重试。"));
      } else if (err instanceof ApiError) {
        setCreateError(formatBusinessError(err, "新增客户失败，请稍后重试。"));
      } else {
        setCreateError("新增客户失败，请稍后重试。");
      }
      setSubmitting(false);
      return false;
    }

    if (created.next_action === "review_wechat_transfer") {
      // The saved customer's next action must not depend on a list/stat refresh.
      setCreateOpen(false);
      setTransferReviewLeadId(created.id);
      leads.setActiveLeadId(created.id, { retainUntilClose: true });
      setActionMessage("客户档案已保存。检测到旧微信绑定，请先确认微信归属；确认前不会重复邀请。");
      setSubmitting(false);
      return true;
    }
    if (!options?.continueAdding) setCreateOpen(false);
    const refreshed = await runPostMutationRefresh(() => leads.refresh());
    const successMessage = options?.continueAdding ? "已保存，可继续新增客户。" : "已新增客户。";
    setActionMessage(postMutationMessage(successMessage, refreshed));
    setSubmitting(false);
    return true;
  }

  function selectedLeadIds() {
    return [...leads.selectedIds];
  }

  function openBatchInvalid() {
    const leadIds = selectedLeadIds();
    if (leadIds.length === 0) {
      setActionError("请先选择要标记无效的线索。");
      return;
    }
    setInvalidError(null);
    setInvalidLeadIds(leadIds);
  }

  async function handleInvalid(payload: InvalidLeadPayload) {
    if (!invalidLeadIds?.length) {
      return;
    }

    const leadIds = invalidLeadIds;
    setActionBusy("invalid");
    setInvalidError(null);
    try {
      if (leadIds.length === 1) {
        await markLeadInvalid(leadIds[0], payload);
      } else {
        await batchMarkInvalid(leadIds, payload);
      }
    } catch (err) {
      setInvalidError(formatBusinessError(err, "标记无效失败，请稍后重试。"));
      setActionBusy(null);
      return;
    }

    setInvalidLeadIds(null);
    const listRefreshed = await runPostMutationRefresh(() => leads.refresh());
    const detailRefreshed = !leads.activeLeadId || !leadIds.includes(leads.activeLeadId)
      ? true
      : await runPostMutationRefresh(() => leads.refreshDetail(leads.activeLeadId));
    const successMessage = `已标记 ${leadIds.length} 条线索为无效。`;
    setActionMessage(postMutationMessage(successMessage, listRefreshed && detailRefreshed));
    setActionBusy(null);
  }

  async function handleRestore(leadId: string) {
    setActionBusy(`restore:${leadId}`);
    setActionError(null);
    setRestoreError(null);
    try {
      await restoreLeadApi(leadId);
    } catch (err) {
      setRestoreError(formatBusinessError(err, "恢复有效失败，请稍后重试。"));
      setActionBusy(null);
      return;
    }

    setRestoreLeadId(null);
    const [listRefreshed, detailRefreshed] = await Promise.all([
      runPostMutationRefresh(() => leads.refresh()),
      runPostMutationRefresh(() => leads.refreshDetail(leadId)),
    ]);
    setActionMessage(postMutationMessage("已恢复为有效线索。", listRefreshed && detailRefreshed));
    setActionBusy(null);
  }

  async function handleExportSelected() {
    const leadIds = selectedLeadIds();
    if (leadIds.length === 0) {
      setActionError("请先选择要导出的线索。");
      return;
    }

    setActionBusy("export");
    setActionError(null);
    try {
      const blob = await exportLeads(leadIds);
      const url = URL.createObjectURL(blob);
      const link = document.createElement("a");
      link.href = url;
      link.download = `leads_export_${Date.now()}.csv`;
      link.click();
      URL.revokeObjectURL(url);
      setActionMessage(`已导出 ${leadIds.length} 条线索。`);
    } catch (err) {
      setActionError(formatBusinessError(err, err instanceof Error ? err.message : "导出失败，请稍后重试。"));
    } finally {
      setActionBusy(null);
    }
  }

  async function handleRevealPhone(contactId: string) {
    if (!leads.activeLeadId) {
      return;
    }
    const reason = window.prompt("请输入查看手机号明文的原因", "电话确认到店时间");
    if (!reason?.trim()) {
      return;
    }

    setActionBusy(`reveal:${contactId}`);
    setActionError(null);
    try {
      const revealed = await revealContact(leads.activeLeadId, contactId, reason.trim());
      setRevealedPhones((current) => ({ ...current, [revealed.contact_id]: revealed.value }));
      setActionMessage(`手机号明文：${revealed.value}。本次查看已写入审计日志。`);
    } catch (err) {
      setActionError(formatBusinessError(err, "手机号明文查看失败，请稍后重试。"));
    } finally {
      setActionBusy(null);
    }
  }

  const selectedCount = leads.selectedIds.size;
  const showingUnassigned = leads.query.status === "unassigned";
  const totalPages = Math.max(1, Math.ceil(leads.total / leads.query.page_size));
  const restoreLeadItem = restoreLeadId
    ? leads.items.find((item) => item.id === restoreLeadId) || (leads.detail?.id === restoreLeadId ? leads.detail : null)
    : null;

  return (
    <div className="leads-page">
      <PageHeader as="header" className="page-header">
        <div>
          <h1>线索管理</h1>
        </div>
        <button type="button" className="primary-button" onClick={() => setCreateOpen(true)}>
          新增客户
        </button>
      </PageHeader>

      <MetricStrip as="section" className="metric-grid" aria-label="线索指标">
        <article>
          <span>今日新增</span>
          <strong>{statValue(leads.stats?.today_new_count)}</strong>
        </article>
        <article>
          <span>已分配</span>
          <strong>{statValue(leads.stats?.assigned_count)}</strong>
        </article>
        <article>
          <button
            type="button"
            className="unassigned-metric-button"
            aria-label="筛选未分配线索"
            aria-pressed={showingUnassigned}
            title={showingUnassigned ? "清除未分配筛选" : "查看未分配线索"}
            onClick={() => {
              leads.setStatus(showingUnassigned ? "" : "unassigned");
              leads.setPage(1);
            }}
          >
            <span>未分配</span>
            <strong className="warning-text">{statValue(leads.stats?.unassigned_count)}</strong>
          </button>
        </article>
        <article>
          <span>重复录入</span>
          <strong>{statValue(leads.stats?.duplicate_event_count)}</strong>
        </article>
      </MetricStrip>

      {readPendingAssignment(pendingKey)&&!assignmentIds&&<button className="text-button" onClick={()=>setAssignmentIds([])}>核对上次提交结果</button>}
      {showBatches&&<AssignmentHistory close={()=>setShowBatches(false)}/>}
      {assignmentIds && <Reassignment pendingKey={pendingKey} ids={assignmentIds} close={()=>setAssignmentIds(null)} done={()=>{void leads.refresh(); if(leads.activeLeadId)void leads.refreshDetail(leads.activeLeadId);}}/>}
      {actionMessage ? <div className="inline-alert success">{actionMessage}</div> : null}
      {actionError ? <div className="inline-alert error">{actionError}</div> : null}

      <div className="content-grid">
        <ListSurface as="section" className="list-region" aria-label="线索列表">
          <ListHeader as="div" className="panel-header">
            <div>
              <h2>线索列表</h2>

            </div>
            <button
              className="text-button icon-text-button"
              type="button"
              aria-label="重新分配线索"
              disabled={Boolean(actionBusy) || !selectedCount}
              onClick={() => setAssignmentIds(selectedLeadIds())}
            >
              <svg viewBox="0 0 16 16" aria-hidden="true">
                <path d="M13.2 6.5a5.3 5.3 0 0 0-9.7-2.1L2.2 6M2.2 3v3h3M2.8 9.5a5.3 5.3 0 0 0 9.7 2.1l1.3-1.6M13.8 13v-3h-3" />
              </svg>
              <span>重新分配线索</span>
            </button>
            <button className="text-button" onClick={()=>setShowBatches(true)}>查看分配结果</button>
          </ListHeader>

          <FilterBar as="section" className="filter-card" aria-label="线索筛选">
            <label className="search-field">
              <span>搜索</span>
              <input
                value={leads.query.keyword}
                onChange={(event) => {
                  leads.setKeyword(event.target.value);
                  leads.setPage(1);
                }}
                placeholder="客户名称、手机号后四位、微信、备注"
              />
            </label>

            <label className="select-field">
              <span>状态</span>
              <select
                value={leads.query.status}
                onChange={(event) => {
                  leads.setStatus(event.target.value as LeadDisplayStatus | "");
                  leads.setPage(1);
                }}
              >
                <option value="">全部状态</option>
                {showingUnassigned && <option value="unassigned">{leadStatusLabels.unassigned}</option>}
                {statusOptions.map((status) => (
                  <option key={status} value={status}>
                    {leadStatusLabels[status]}
                  </option>
                ))}
              </select>
            </label>

            <label className="select-field">
              <span>销售</span>
              <select
                aria-label="筛选销售"
                value={leads.query.salesId}
                onChange={(event) => {
                  leads.setSalesId(event.target.value);
                  leads.setPage(1);
                }}
              >
                <option value="">全部销售</option>
                {salesOptions.map((sales) => (
                  <option key={sales.id} value={sales.id}>
                    {sales.sales_name}
                  </option>
                ))}
              </select>
            </label>
          </FilterBar>

          <div className="bulk-row">
            <span>已选 {selectedCount} 条</span>
            <div>
              <button type="button" className="ghost-button" disabled={selectedCount === 0 || Boolean(actionBusy)} onClick={openBatchInvalid}>
                标记无效
              </button>
              <button
                type="button"
                className="ghost-button"
                disabled={selectedCount === 0 || Boolean(actionBusy)}
                onClick={() => void handleExportSelected()}
              >
                导出
              </button>
            </div>
          </div>

          <LeadsTable
            items={leads.items}
            reassignableOnly={leads.query.status === "reassignable"}
            loading={leads.loading}
            error={leads.error}
            selectedIds={leads.selectedIds}
            activeLeadId={leads.activeLeadId}
            onRetry={() => void leads.refresh()}
            onToggleSelected={leads.toggleSelected}
            onToggleAllVisible={leads.toggleAllVisible}
            onOpenDetail={leads.setActiveLeadId}
          />

          <Pagination
            ariaLabel="线索分页"
            currentPage={leads.query.page}
            pageSize={leads.query.page_size}
            pageSizeAriaLabel="每页条数"
            pageSizeOptions={pageSizeOptions}
            total={leads.total}
            totalPages={totalPages}
            totalUnit="条"
            onPageChange={leads.setPage}
            onPageSizeChange={(value) => {
              leads.setPageSize(value);
              leads.setPage(1);
            }}
          />
        </ListSurface>

        {leads.activeLeadId ? <LeadDetailDrawer
          detail={leads.detail}
          loading={leads.detailLoading}
          error={leads.detailError}
          promptTransfer={leads.activeLeadId === transferReviewLeadId && leads.detail?.id === transferReviewLeadId}
          onClose={() => {
            leads.setActiveLeadId(null);
            if (transferReviewLeadId) {
              setTransferReviewLeadId(null);
              void leads.refresh();
            }
          }}
          onRetry={() => void leads.refreshDetail()}
          onMarkInvalid={(leadId) => {
            setInvalidError(null);
            setInvalidLeadIds([leadId]);
          }}
          onRestore={(leadId) => {
            setRestoreError(null);
            setRestoreLeadId(leadId);
          }}
          revealedPhones={revealedPhones}
          onRevealPhone={(contactId) => void handleRevealPhone(contactId)}
        /> : null}
      </div>

      {createOpen ? (
        <CreateLeadModal
          submitting={submitting}
          error={createError}
          duplicateData={duplicateData}
          onClose={() => setCreateOpen(false)}
          onOpenDuplicateLead={(leadId) => {
            setCreateOpen(false);
            leads.setActiveLeadId(leadId);
          }}
          onSubmit={handleCreate}
        />
      ) : null}

      {invalidLeadIds ? (
        <InvalidLeadModal
          count={invalidLeadIds.length}
          submitting={actionBusy === "invalid"}
          error={invalidError}
          onClose={() => setInvalidLeadIds(null)}
          onSubmit={(payload) => void handleInvalid(payload)}
        />
      ) : null}

      {restoreLeadId ? (
        <RestoreLeadModal
          lead={restoreLeadItem}
          submitting={actionBusy === `restore:${restoreLeadId}`}
          error={restoreError}
          onClose={() => {
            setRestoreError(null);
            setRestoreLeadId(null);
          }}
          onConfirm={() => void handleRestore(restoreLeadId)}
        />
      ) : null}
    </div>
  );
}
