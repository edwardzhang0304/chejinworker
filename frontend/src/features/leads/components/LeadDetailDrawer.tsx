import { ContactSearchSteps } from "../../../shared/ui/ContactSearchSteps";
import { DrawerHeader, DrawerContent, DrawerFooter } from '../../../shared/ui/ManagementLayout';
import { DetailDrawer } from '../../../shared/ui/ManagementLayout';
import { useEffect, useState } from "react";

import { CloseIcon } from "../../../shared/ui/Icons";
import { HistoryReviewPanel } from "./HistoryReviewPanel";
import { HookReinviteAction } from "./HookReinviteAction";
import { LeadStatusBadge } from "./LeadStatusBadge";
import type { LeadDetail } from "../types";

type Props = {
  promptTransfer?: boolean;
  detail: LeadDetail | null;
  loading: boolean;
  error: string | null;
  onClose: () => void;
  onRetry: () => void;
  onMarkInvalid: (leadId: string) => void;
  onRestore: (leadId: string) => void;
  revealedPhones: Record<string, string>;
  onRevealPhone: (contactId: string) => void;
};

const contactText: Record<string, string> = {
  phone: "手机",
  wechat: "微信",
  email: "邮箱",
};

type DetailTab = "overview" | "records" | "history";

const detailTabs: Array<{ key: DetailTab; label: string }> = [
  { key: "overview", label: "概览" },
  { key: "records", label: "线索记录" },
  { key: "history", label: "历史核对" },
];

export function LeadDetailDrawer({ promptTransfer = false, detail, loading, error, onClose, onRetry, onMarkInvalid, onRestore, revealedPhones, onRevealPhone }: Props) {
  const [activeTab, setActiveTab] = useState<DetailTab>("overview");

  useEffect(() => {
    setActiveTab("overview");
  }, [detail?.id]);

  if (error && !loading) {
    return (
      <DetailDrawer as="aside" className="detail-drawer empty" aria-label="线索详情">
        <div className="state-box error">
          <button type="button" className="icon-button drawer-close-button" onClick={onClose} aria-label="关闭详情"><CloseIcon /></button>
          <span>{error}</span>
          <button type="button" className="secondary-button" onClick={onRetry}>
            重试
          </button>
        </div>
      </DetailDrawer>
    );
  }

  if (!detail && !loading) {
    return (
      <DetailDrawer as="aside" className="detail-drawer empty" aria-label="线索详情">
        <p>选择一条线索查看详情</p>
      </DetailDrawer>
    );
  }

  return (
    <DetailDrawer as="aside" className="detail-drawer" aria-label="线索详情">
      <DrawerHeader as="div" className="drawer-head">
        <div>
          <h2 title={loading ? undefined : detail?.customer_name}>{loading ? "加载中" : detail?.customer_name}</h2>
        </div>
        <button type="button" className="icon-button drawer-close-button" onClick={onClose} aria-label="关闭详情">
          <CloseIcon />
        </button>
      </DrawerHeader>

      {loading || !detail ? (
        <div className="state-box">正在加载详情...</div>
      ) : (
        <div className="drawer-body">
          <section className="identity-card">
            <LeadStatusBadge lead={detail} className="status-badge" />
            <dl>
              <div>
                <dt>主手机号</dt>
                <dd title={detail.primary_phone_masked || "未填写"}>{detail.primary_phone_masked || "未填写"}</dd>
              </div>
              <div>
                <dt>当前销售</dt>
                <dd title={detail.sales_name || "暂无"}>{detail.sales_name || "暂无"}</dd>
              </div>
              <div>
                <dt>分配方式</dt>
                <dd title={detail.assign_status === "assigned" ? (detail.assignments?.[0]?.assignment_type==="manual"?"指定销售":"轮询自动分配") : "待分配"}>
                  {detail.assign_status === "assigned" ? (detail.assignments?.[0]?.assignment_type==="manual"?"指定销售":"轮询自动分配") : "待分配"}
                </dd>
              </div>
              <div>
                <dt>创建时间</dt>
                <dd title={new Date(detail.created_at).toLocaleString("zh-CN")}>
                  {new Date(detail.created_at).toLocaleString("zh-CN")}
                </dd>
              </div>
            </dl>
          </section>

          {detail.followup_block_reason === "LEAD_INVALID" ? (
            <p role="status" className="drawer-hint">已停止跟进：线索无效</p>
          ) : null}

          <div className="tabs" role="tablist" aria-label="线索详情标签">
            {detailTabs.map((tab) => (
              <button
                className={activeTab === tab.key ? "active" : undefined}
                type="button"
                role="tab"
                aria-selected={activeTab === tab.key}
                key={tab.key}
                onClick={() => setActiveTab(tab.key)}
              >
                {tab.label}
              </button>
            ))}
          </div>

          <DrawerContent as="div" className="drawer-scroll-area">
            {activeTab === "overview" ? (
              <>
              <section className="detail-block contact-block">
                <h3>联系方式</h3>
                {detail.contacts.map((contact) => (
                  <p key={contact.id} className="contact-row">
                    <span>{contactText[contact.contact_type] || contact.contact_type}</span>
                    <strong>{revealedPhones[contact.id] || contact.masked_value}</strong>
                    {contact.contact_type === "phone" ? (
                      <button type="button" className="secondary-button contact-action-button" onClick={() => onRevealPhone(contact.id)}>
                        {revealedPhones[contact.id] ? "已查看" : "查看完整"}
                      </button>
                    ) : contact.contact_type === "wechat" ? (
                      <button
                        type="button"
                        className="secondary-button contact-action-button"
                        onClick={() => void navigator.clipboard?.writeText(contact.masked_value)}
                      >
                        复制
                      </button>
                    ) : null}
                  </p>
                ))}
              </section>

              {detail.invitation && <section><h3>加好友进度</h3><p>{detail.invitation.progress} {detail.invitation.source && " · "+detail.invitation.source}</p>{detail.invitation.history.map(a=><article key={a.task_id}><b>{a.progress}</b><p>任务 {a.task_id} · {a.sales_wechat||"销售微信待核实"}</p>{a.sent_at&&<p>发送确认于 {new Date(a.sent_at).toLocaleString("zh-CN")}。满 7 天后，仍未记录通过时可手动改派。</p>}<ContactSearchSteps steps={a.steps} observationBasis={a.observation_basis} />{a.reason&&<p>{a.reason}</p>}</article>)}</section>}
              <HookReinviteAction key={detail.id} leadId={detail.id} promptTransfer={promptTransfer} />
              <section className="detail-block task-flow-block">
                <h3>任务链路</h3>
                <ol className="flow-list">
                  {detail.task_nodes.map((node) => (
                    <li key={node.key}>
                      <strong>{node.label}</strong>
                      <span>{node.time ? new Date(node.time).toLocaleString("zh-CN") : "等待处理"}</span>
                    </li>
                  ))}
                </ol>
              </section>
              </>
            ) : null}

            {activeTab === "history" ? <HistoryReviewPanel key={detail.id} leadId={detail.id} /> : null}

            {activeTab === "records" ? (
              <>
                {detail.notes.length > 0 ? (
                  <section className="detail-block">
                    <h3>备注</h3>
                    <ol className="record-list">
                      {detail.notes.map((note) => (
                        <li key={note.id}>
                          <strong>{note.note_type}</strong>
                          <p>{note.content}</p>
                          <span>{new Date(note.created_at).toLocaleString("zh-CN")}</span>
                        </li>
                      ))}
                    </ol>
                  </section>
                ) : null}
                {detail.assignments?.length ? (
                  <section className="detail-block">
                    <h3>分配记录</h3>
                    <ol className="record-list">
                      {detail.assignments.map((assignment) => (
                        <li key={assignment.id}>
                          <strong>{assignment.sales_name || "暂无销售"}</strong>
                          <p>{assignment.assignment_status === "succeeded" ? "分配成功" : assignment.failure_reason || "分配失败"}</p>
                          <span>{new Date(assignment.created_at).toLocaleString("zh-CN")}</span>
                        </li>
                      ))}
                    </ol>
                  </section>
                ) : null}
                {detail.duplicate_events.length > 0 ? (
                  <section className="detail-block">
                    <h3>重复记录</h3>
                    <ol className="record-list">
                      {detail.duplicate_events.map((event) => (
                        <li key={event.id}>
                          <strong>{event.submitted_customer_name || "重复录入"}</strong>
                          <p>{event.submitted_phone_masked || "未记录手机号"}</p>
                          <span>{new Date(event.created_at).toLocaleString("zh-CN")}</span>
                        </li>
                      ))}
                    </ol>
                  </section>
                ) : null}
                {!detail.notes.length && !detail.duplicate_events.length && !detail.assignments?.length ? (
                  <p className="drawer-hint">暂无线索记录</p>
                ) : null}
              </>
            ) : null}
          </DrawerContent>

          {activeTab === "overview" ? (
            <DrawerFooter as="section" className="drawer-action-section detail-actions" aria-label="线索操作">
              <h3>操作</h3>
              <div className="drawer-actions">
                {detail.status === "invalid" ? (
                  <button type="button" className="secondary-button" onClick={() => onRestore(detail.id)}>恢复有效</button>
                ) : (
                  <button type="button" className="secondary-button" onClick={() => onMarkInvalid(detail.id)}>标记无效</button>
                )}
              </div>
            </DrawerFooter>
          ) : null}
        </div>
      )}
    </DetailDrawer>
  );
}
