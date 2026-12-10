import { ModalLayer, DrawerHeader, DrawerFooter, DrawerContent } from '../../shared/ui/ManagementLayout';
import { DialogSurface, PageHeader, MetricStrip, ListSurface, ListHeader, FilterBar, TableSurface, DetailDrawer } from '../../shared/ui/ManagementLayout';
import { useAutoRefresh } from "../../shared/hooks/useAutoRefresh";
import { FormEvent, useCallback, useEffect, useMemo, useState } from "react";

import { formatBusinessError } from "../../shared/api/client";
import { useLockBodyScroll } from "../../shared/hooks/useLockBodyScroll";
import { CopyButton } from "../../shared/ui/CopyButton";
import { CloseIcon } from "../../shared/ui/Icons";
import { displayValue as display, formatRelativeHeartbeat as formatHeartbeat, optionalText } from "../../shared/utils/display";
import { postMutationMessage, runPostMutationRefresh } from "../../shared/utils/postMutation";
import { createWorker, getWorker, listWorkers, resetWorkerBinding, updateWorker, type ResetMode } from "./api";
import { workerStatus as currentStatus, hookConnectionLabel, workerIsBusy } from "./status";
import type { WorkerCreatePayload, WorkerItem, WorkerUpdatePayload } from "./types";

type WorkerFilter = {
  keyword: string;
  status: "all" | "enabled" | "disabled";
  binding: "all" | "bound" | "unbound";
};

type WorkerEditForm = {
  worker_name: string;
  device_name: string;
  enabled: boolean;
  remark: string;
};

type WorkerOpenIntent = {
  workerId: string;
  nonce: number;
};

const initialFilter: WorkerFilter = {
  keyword: "",
  status: "all",
  binding: "all",
};

function statusClass(active: boolean) {
  return active ? "assigned" : "invalid";
}


function bindingMeta(worker: WorkerItem) {
  if (worker.client_binding_state === "reset_required") return { label: "待重绑", className: "unassigned" };
  if (worker.client_binding_state === "bound") return { label: "已绑定", className: "assigned" };
  return { label: "未绑定", className: "unassigned" };
}

function toEditForm(worker: WorkerItem): WorkerEditForm {
  return {
    worker_name: worker.worker_name,
    device_name: worker.device_name ?? "",
    enabled: worker.enabled,
    remark: worker.remark ?? "",
  };
}

function CreateWorkerModal({
  submitting,
  error,
  onClose,
  onSubmit,
}: {
  submitting: boolean;
  error: string | null;
  onClose: () => void;
  onSubmit: (payload: WorkerCreatePayload) => Promise<boolean>;
}) {
  useLockBodyScroll();

  const [workerName, setWorkerName] = useState("");
  const [enabled, setEnabled] = useState(true);

  async function handleSubmit(event: FormEvent<HTMLFormElement>) {
    event.preventDefault();
    const saved = await onSubmit({
      worker_name: workerName.trim(),
      platform: "windows",
      enabled,
      device_name: null,
      remark: null,
    });
    if (saved) onClose();
  }

  return (
    <ModalLayer className="modal-backdrop" role="presentation">
      <DialogSurface as="form" className="modal worker-modal" aria-label="新增 Worker" onSubmit={(event) => void handleSubmit(event)}>
        <header>
          <h2>新增 Worker</h2>
        </header>
        <div className="form-stack">
          {error ? <div className="inline-alert error">{error}</div> : null}
          <section className="form-section">
            <div className="drawer-form">
              <label>
                <span>Worker 名称 <b>*</b></span>
                <input value={workerName} onChange={(event) => setWorkerName(event.target.value)} placeholder="请输入 Worker 名称" required />
              </label>
              <label>
                <span>状态</span>
                <select value={enabled ? "enabled" : "disabled"} onChange={(event) => setEnabled(event.target.value === "enabled")}>
                  <option value="enabled">启用</option>
                  <option value="disabled">停用</option>
                </select>
              </label>
            </div>
            <div className="generated-note">
              <strong>保存后系统生成</strong>
              <span>Worker ID</span>
              <span>Worker Token</span>
            </div>
          </section>
        </div>
        <footer>
          <button type="button" onClick={onClose} disabled={submitting}>取消</button>
          <button className="primary-button" type="submit" disabled={submitting || !workerName.trim()}>{submitting ? "保存中..." : "保存"}</button>
        </footer>
      </DialogSurface>
    </ModalLayer>
  );
}

export function WorkersPage({ openIntent }: { openIntent?: WorkerOpenIntent | null }) {
  const [items, setItems] = useState<WorkerItem[]>([]);
  const [selectedId, setSelectedId] = useState<string | null>(null);
  const [detail, setDetail] = useState<WorkerItem | null>(null);
  const [drawerOpen, setDrawerOpen] = useState(false);
  const [filter, setFilter] = useState<WorkerFilter>(initialFilter);
  const [loading, setLoading] = useState(false);
  const [detailLoading, setDetailLoading] = useState(false);
  const [error, setError] = useState<string | null>(null);
  const [message, setMessage] = useState<string | null>(null);
  const [createOpen, setCreateOpen] = useState(false);
  const [createError, setCreateError] = useState<string | null>(null);
  const [resetMode, setResetMode] = useState<ResetMode>("same_account");
  const [resetTarget, setResetTarget] = useState<WorkerItem | null>(null);
  const resetOpen = resetTarget !== null;
  const [submitting, setSubmitting] = useState(false);
  const [editing, setEditing] = useState(false);
  const [editForm, setEditForm] = useState<WorkerEditForm | null>(null);
  const [saveError, setSaveError] = useState<string | null>(null);

  useLockBodyScroll(resetOpen);

  const refresh = useCallback(async (signal?: AbortSignal, background = false) => {
    if (!background) setLoading(true);
    if (!background) setError(null);
    try {
      const data = await listWorkers(signal);
      if (signal?.aborted) return false;
      setError(null);
      setItems(data.items);
      setSelectedId((current) => {
        if (current && data.items.some((item) => item.id === current)) return current;
        return null;
      });
      return true;
    } catch (err) {
      if (background) return false;
      if (!signal?.aborted) setError(formatBusinessError(err, "Worker 列表加载失败，请稍后重试。"));
      return false;
    } finally {
      if (!signal?.aborted) setLoading(false);
    }
  }, []);

  useEffect(() => {
    const controller = new AbortController();
    void refresh(controller.signal);
    return () => controller.abort();
  }, [refresh]);

  useEffect(() => {
    if (!openIntent) return;
    setSelectedId(openIntent.workerId);
    setDrawerOpen(true);
  }, [openIntent]);

  useEffect(() => {
    if (!selectedId) {
      setDetail(null);
      return;
    }
    const controller = new AbortController();
    setDetailLoading(true);
    setSaveError(null);
    void getWorker(selectedId, controller.signal)
      .then((data) => {
        if (controller.signal.aborted) return;
        setDetail(data);
        setEditForm(toEditForm(data));
        setEditing(false);
      })
      .catch((err) => {
        if (!controller.signal.aborted) setSaveError(formatBusinessError(err, "Worker 详情加载失败，请稍后重试。"));
      })
      .finally(() => {
        if (!controller.signal.aborted) setDetailLoading(false);
      });
    return () => controller.abort();
  }, [selectedId]);

  const refreshVisible = useCallback(async (signal: AbortSignal) => {
    await refresh(signal, true);
    if (signal.aborted) return;
    if (selectedId && drawerOpen) {
      const data = await getWorker(selectedId, signal);
      if (!signal.aborted) { setDetail(data); setEditForm(toEditForm(data)); }
    }
  }, [refresh, selectedId, drawerOpen]);
  useAutoRefresh(refreshVisible, !loading && !detailLoading && !editing && !submitting && !createOpen && !resetOpen);

  const filteredItems = useMemo(() => {
    const keyword = filter.keyword.trim().toLowerCase();
    return items.filter((item) => {
      const matchesKeyword =
        !keyword ||
        [item.worker_name, item.id, item.device_name, item.bound_sales_name]
          .filter(Boolean)
          .some((value) => String(value).toLowerCase().includes(keyword));
      const matchesStatus = filter.status === "all" || (filter.status === "enabled" ? item.enabled : !item.enabled);
      const isBound = bindingMeta(item).label !== "未绑定";
      const matchesBinding = filter.binding === "all" || (filter.binding === "bound" ? isBound : !isBound);
      return matchesKeyword && matchesStatus && matchesBinding;
    });
  }, [filter, items]);

  const metrics = useMemo(() => {
    const enabledCount = items.filter((item) => item.enabled).length;
    const boundCount = items.filter((item) => bindingMeta(item).label !== "未绑定").length;
    const onlineCount = items.filter((item) => item.online_status === "online").length;
    const busyCount = items.filter(workerIsBusy).length;
    return { enabledCount, boundCount, onlineCount, busyCount };
  }, [items]);

  function selectRow(item: WorkerItem) {
    if (submitting) return;
    setSelectedId(item.id);
    setDrawerOpen(true);
  }

  async function handleCreateWorker(payload: WorkerCreatePayload) {
    setSubmitting(true);
    setCreateError(null);
    setMessage(null);
    let created: WorkerItem;
    try {
      created = await createWorker(payload);
    } catch (err) {
      setCreateError(formatBusinessError(err, "新增 Worker 失败，请稍后重试。"));
      setSubmitting(false);
      return false;
    }

    setSelectedId(created.id);
    setDetail(created);
    setEditForm(toEditForm(created));
    setDrawerOpen(true);
    const refreshed = await runPostMutationRefresh(() => refresh());
    setMessage(postMutationMessage(`${created.worker_name} 已新增，Worker Token 已在详情抽屉展示。`, refreshed));
    setSubmitting(false);
    return true;
  }

  async function handleSave(event: FormEvent<HTMLFormElement>) {
    event.preventDefault();
    if (!detail || !editForm) return;
    const payload: WorkerUpdatePayload = {
      worker_name: editForm.worker_name.trim(),
      device_name: optionalText(editForm.device_name),
      enabled: editForm.enabled,
      remark: optionalText(editForm.remark),
    };

    setSubmitting(true);
    setSaveError(null);
    setMessage(null);
    let updated: WorkerItem;
    try {
      updated = await updateWorker(detail.id, payload);
    } catch (err) {
      setSaveError(formatBusinessError(err, "Worker 保存失败，请稍后重试。"));
      setSubmitting(false);
      return;
    }

    setDetail(updated);
    setEditForm(toEditForm(updated));
    setEditing(false);
    const refreshed = await runPostMutationRefresh(() => refresh());
    setMessage(postMutationMessage(`${updated.worker_name} 已保存。`, refreshed));
    setSubmitting(false);
  }

  async function handleResetBinding() {
    if (!resetTarget) return;
    setSubmitting(true);
    setSaveError(null);
    setMessage(null);
    let result: Awaited<ReturnType<typeof resetWorkerBinding>>;
    try {
      if (resetTarget.hook_context && !resetTarget.binding_revision) {
        setSaveError("无法核对当前绑定，请刷新页面后重试。");
        setSubmitting(false);
        return;
      }
      result = await resetWorkerBinding(resetTarget.id, resetMode, resetTarget.binding_revision);
    } catch (err) {
      setSaveError(formatBusinessError(err, "重置绑定失败，请稍后重试。"));
      setSubmitting(false);
      return;
    }

    setDetail(result);
    setEditForm(toEditForm(result));
    setResetTarget(null);
    const refreshed = await runPostMutationRefresh(() => refresh());
    const successMessage = result.warning || "已重置客户端绑定，新的 Worker Token 已生成。";
    setMessage(postMutationMessage(successMessage, refreshed));
    setSubmitting(false);
  }

  return (
    <div className="workers-page screen-workers">
      <PageHeader as="header" className="page-header">
        <div>
          <h1>Worker 管理</h1>
        </div>
        <button type="button" className="primary-button" onClick={() => setCreateOpen(true)}>
          新增 Worker
        </button>
      </PageHeader>

      <MetricStrip as="section" className="metric-grid management-metrics" aria-label="Worker 管理指标">
        <article>
          <span>Worker 总数</span>
          <strong>{items.length}</strong>
        </article>
        <article>
          <span>客户端已绑定</span>
          <strong>{metrics.boundCount}</strong>
        </article>
        <article>
          <span>在线</span>
          <strong>{metrics.onlineCount}</strong>
        </article>
        <article>
          <span>忙碌</span>
          <strong className="warning-text">{metrics.busyCount}</strong>
        </article>
      </MetricStrip>

      {message ? <div className="inline-alert success">{message}</div> : null}
      {error ? <div className="inline-alert error">{error}</div> : null}

      <div className="management-grid">
        <ListSurface as="section" className="panel management-list-panel">
          <ListHeader as="div" className="panel-header">
            <div>
              <h2>Worker 列表</h2>
            </div>
          </ListHeader>

          <FilterBar as="div" className="management-filter-card">
            <label>
              <span>搜索</span>
              <input
                type="search"
                value={filter.keyword}
                onChange={(event) => setFilter((current) => ({ ...current, keyword: event.target.value }))}
                aria-label="搜索 Worker 名称或 ID"
                placeholder="Worker 名称或 ID"
              />
            </label>
            <label>
              <span>状态</span>
              <select value={filter.status} onChange={(event) => setFilter((current) => ({ ...current, status: event.target.value as WorkerFilter["status"] }))} aria-label="筛选 Worker 状态">
                <option value="all">全部状态</option>
                <option value="enabled">启用</option>
                <option value="disabled">停用</option>
              </select>
            </label>
            <label>
              <span>绑定状态</span>
              <select value={filter.binding} onChange={(event) => setFilter((current) => ({ ...current, binding: event.target.value as WorkerFilter["binding"] }))} aria-label="筛选客户端绑定状态">
                <option value="all">全部</option>
                <option value="bound">已绑定</option>
                <option value="unbound">未绑定</option>
              </select>
            </label>
          </FilterBar>

          <TableSurface as="div" className="management-table-card">
            <table className="management-table worker-table">
              <thead>
                <tr>
                  <th>Worker 名称</th>
                  <th>Worker ID</th>
                  <th>启用状态</th>
                  <th>客户端绑定</th>
                  <th>当前状态</th>
                  <th>当前销售</th>
                  <th>最近心跳</th>
                </tr>
              </thead>
              <tbody>
                {loading ? (
                  <tr><td colSpan={7}>正在加载 Worker 列表...</td></tr>
                ) : filteredItems.length === 0 ? (
                  <tr><td colSpan={7}>暂无 Worker，调整筛选条件后重试。</td></tr>
                ) : (
                  filteredItems.map((item) => {
                    const binding = bindingMeta(item);
                    const current = currentStatus(item);
                    return (
                      <tr
                        key={item.id}
                        className={selectedId === item.id && drawerOpen ? "selected" : undefined}
                        tabIndex={0}
                        onClick={() => selectRow(item)}
                        onKeyDown={(event) => {
                          if (event.key === "Enter" || event.key === " ") selectRow(item);
                        }}
                      >
                        <td className="lead-cell"><strong>{item.worker_name}</strong></td>
                        <td><div className="copy-value"><span title={item.id}>{item.id}</span><CopyButton label="Worker ID" value={item.id} /></div></td>
                        <td className="status-cell"><span className={`status ${statusClass(item.enabled)}`}>{item.enabled ? "启用" : "停用"}</span></td>
                        <td className="status-cell"><span className={`status ${binding.className}`}>{binding.label}</span></td>
                        <td className="status-cell"><span title={current.label} className={`status ${current.className}`}>{current.label}</span></td>
                        <td>{display(item.bound_sales_name, "未绑定")}</td>
                        <td>{formatHeartbeat(item.last_heartbeat_at)}</td>
                      </tr>
                    );
                  })
                )}
              </tbody>
            </table>
          </TableSurface>
        </ListSurface>

        <DetailDrawer as="aside" className={`panel management-drawer worker-detail-drawer ${editing ? "is-editing" : ""} ${drawerOpen ? "" : "closed"}`}>
          {!drawerOpen ? (
            <div className="state-box">点击 Worker 行查看详情。</div>
          ) : detailLoading || !detail || !editForm ? (
            <div className="state-box">正在加载 Worker 详情...</div>
          ) : (
            <form className="drawer-mode is-active" onSubmit={(event) => void handleSave(event)}>
              <DrawerHeader as="div" className="drawer-head">
                <div>
                  <p><span className="read-value">Worker 详情</span><span className="edit-value">Worker 详情 · 编辑中</span></p>
                  <h2>{detail.worker_name}</h2>
                </div>
                <button className="icon-button drawer-close-button" type="button" onClick={() => setDrawerOpen(false)} disabled={submitting} aria-label="关闭 Worker 详情"><CloseIcon /></button>
              </DrawerHeader>

              {saveError ? <div className="inline-alert error">{saveError}</div> : null}

              <DrawerContent>
              <section className="drawer-section">
                <h3>基础信息</h3>
                <dl className="drawer-dl">
                  <div>
                    <dt>Worker 名称</dt>
                    <dd><span className="read-value">{detail.worker_name}</span><input className="edit-value" value={editForm.worker_name} onChange={(event) => setEditForm({ ...editForm, worker_name: event.target.value })} required /></dd>
                  </div>
                  <div><dt>Worker ID</dt><dd className="copy-value"><span>{detail.id}</span><CopyButton label="Worker ID" value={detail.id} /></dd></div>
                  <div><dt>Worker Token</dt><dd className="copy-value token-text"><span>{display(detail.worker_token, "本次查看未提供")}</span><CopyButton label="Worker Token" value={detail.worker_token} /></dd></div>
                  <div>
                    <dt>状态</dt>
                    <dd>
                      <span className={`read-value status ${statusClass(detail.enabled)}`}>{detail.enabled ? "启用" : "停用"}</span>
                      <select className="edit-value" value={editForm.enabled ? "enabled" : "disabled"} onChange={(event) => setEditForm({ ...editForm, enabled: event.target.value === "enabled" })}>
                        <option value="enabled">启用</option>
                        <option value="disabled">停用</option>
                      </select>
                    </dd>
                  </div>
                </dl>
              </section>

              <section className="drawer-section">
                <h3>客户端绑定</h3>
                <dl className="drawer-dl">
                  <div><dt>绑定状态</dt><dd>{bindingMeta(detail).label}</dd></div>
                  <div>
                    <dt>客户端实例</dt>
                    <dd><span className="read-value">{display(detail.device_name, "暂无")}</span><input className="edit-value" value={editForm.device_name} onChange={(event) => setEditForm({ ...editForm, device_name: event.target.value })} /></dd>
                  </div>
                  <div><dt>最近心跳</dt><dd>{formatHeartbeat(detail.last_heartbeat_at)}</dd></div>
                  <div><dt>当前状态</dt><dd>{currentStatus(detail).label}</dd></div>
                </dl>
              </section>

              {detail.hook_context ? <section className="drawer-section" aria-label="微信连接检查">
                <h3>微信连接检查</h3>
                <dl className="drawer-dl">
                  <div><dt>消息接入方式</dt><dd>Hook</dd></div>
                  <div><dt>工作微信账号</dt><dd>{display(detail.hook_context.self_wxid, "尚未确认")}</dd></div>
                  <div><dt>检查结果</dt><dd>{hookConnectionLabel(detail.hook_context)}</dd></div>
                  {detail.run_status === "faulted" && detail.fault_recovery?.reason ? <div><dt>恢复条件</dt><dd>{detail.fault_recovery.reason}</dd></div> : null}
                </dl>
              </section> : null}

              <section className="drawer-section">
                <h3>绑定销售</h3>
                <dl className="drawer-dl">
                  <div><dt>当前销售</dt><dd>{display(detail.bound_sales_name, "未绑定")}</dd></div>
                </dl>

              </section>

              </DrawerContent>
              <DrawerFooter as="section" className="drawer-action-section">
                <h3>操作</h3>
                <div className="drawer-actions">
                  <button className="read-value" type="button" onClick={() => setEditing(true)}>编辑 Worker</button>
                  <button className="read-value" type="button" onClick={() => { setResetMode("same_account"); setResetTarget(detail); }}>重置绑定</button>
                  <button className="edit-value" type="button" disabled={submitting} onClick={() => { setEditForm(toEditForm(detail)); setEditing(false); setSaveError(null); }}>取消</button>
                  <button className="primary-button edit-value" type="submit" disabled={submitting || !editForm.worker_name.trim()}>{submitting ? "保存中..." : "保存"}</button>
                </div>
              </DrawerFooter>
            </form>
          )}
        </DetailDrawer>
      </div>

      {createOpen ? (
        <CreateWorkerModal
          submitting={submitting}
          error={createError}
          onClose={() => {
            setCreateOpen(false);
            setCreateError(null);
          }}
          onSubmit={handleCreateWorker}
        />
      ) : null}

      {resetTarget ? (
        <ModalLayer className="modal-backdrop" role="presentation">
          <DialogSurface as="section" className="modal small-modal" aria-label="重置客户端绑定">
            <header>
              <h2>重置客户端绑定</h2>
            </header>
            <div className="form-stack">
              {resetTarget.hook_context && (
                <div className="drawer-form">
                  <div><span className="field-label" id="reset-purpose">本次操作</span></div>
                  <div className="segmented binding-mode-options" role="group" aria-labelledby="reset-purpose">
                    {([["same_account", "延用微信"], ["switch_account", "换绑微信"]] as const).map(([mode, label]) => (
                      <button key={mode} type="button" aria-pressed={resetMode === mode}
                        className={resetMode === mode ? "active" : ""} onClick={() => setResetMode(mode)}>{label}</button>
                    ))}
                  </div>
                </div>
              )}
              <p className="modal-copy">
                {resetTarget.hook_context ? (resetMode === "same_account"
                  ? "如销售电脑提示「已绑定其他客户端」，确认后使用后台当前的 Worker ID 和 Token 重新绑定。登录原微信，核验通过后手动开始接单。"
                  : "请正常退出 Worker 和工作微信，运行“准备新微信”。登录新微信后，使用新的绑定凭证重新绑定。")
                  : "重置后将生成新的 Worker Token，旧 Token 立即失效。若该 Worker 有进行中任务，客户端需要重新绑定后才能继续上报。"}
              </p>
              {saveError && <div className="inline-alert error" role="alert">{saveError}</div>}
            </div>
            <footer>
              <button type="button" onClick={() => setResetTarget(null)}>取消</button>
              <button className="danger-button" type="button" onClick={() => void handleResetBinding()} disabled={submitting}>
                {submitting ? "处理中..." : resetTarget.hook_context ? (resetMode === "same_account" ? "确认延用微信" : "确认换绑微信") : "确认重置绑定"}
              </button>
            </footer>
          </DialogSurface>
        </ModalLayer>
      ) : null}
    </div>
  );
}
