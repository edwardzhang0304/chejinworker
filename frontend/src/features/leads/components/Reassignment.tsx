import { X } from "lucide-react";
import {
  readPendingAssignment,
  storePendingAssignment,
} from "../pendingAssignment";
import { requestId } from "../../../shared/requestId";
import { Receipt, type BatchResult as Result } from "./AssignmentHistory";
import { useEffect, useRef, useState } from "react";
import {
  request,
  ApiError,
  formatBusinessError,
} from "../../../shared/api/client";
import { DialogSurface, ModalLayer } from "../../../shared/ui/ManagementLayout";
import { useLockBodyScroll } from "../../../shared/hooks/useLockBodyScroll";

type Item = {
  id: string;
  name: string;
  eligible: boolean;
  previous_task?: string | null;
  reason: string | null;
  sales: string | null;
  progress: string;
  source?: string | null;
  outcome_reason?: string | null;
};
type Preview = { items: Item[]; sales: { id: string; name: string }[] };
type Command = {
  batch_id: string;
  sales_id: string;
  lead_ids: string[];
  expected_tasks: Record<string, string | null>;
};

export function Reassignment({
  ids,
  close,
  done,
  pendingKey,
}: {
  pendingKey: string;
  ids: string[];
  close: () => void;
  done: () => void;
}) {
  useLockBodyScroll();
  const active = useRef(false);
  const [preview, setPreview] = useState<Preview | null>(null),
    [sale, setSale] = useState("");
  const [result, setResult] = useState<Result | null>(null),
    [busy, setBusy] = useState(true),
    [error, setError] = useState(""),
    [retry, reload] = useState(0);
  const [pending, setPending] = useState<Command | null>(() => {
    try {
      return JSON.parse(readPendingAssignment(pendingKey) || "null");
    } catch {
      return null;
    }
  });
  useEffect(() => {
    const ac = new AbortController();
    setBusy(true);
    setError("");
    async function load() {
      if (pending) {
        try {
          const prev = await request<Result>(
            `/assignment/batches/${pending.batch_id}`,
            { signal: ac.signal },
          );
          if (!ac.signal.aborted) setResult(prev);
          return;
        } catch (e) {
          if (!(e instanceof ApiError && e.code === "BATCH_NOT_FOUND")) throw e;
        }
      }
      const data = await request<Preview>("/assignment/preview", {
        method: "POST",
        body: { lead_ids: pending?.lead_ids ?? ids },
        signal: ac.signal,
      });
      if (!ac.signal.aborted) {
        setPreview(data);
        setSale(pending?.sales_id || "");
      }
    }
    load()
      .catch((e) => {
        if (!ac.signal.aborted)
          setError(formatBusinessError(e, "读取分配信息失败"));
      })
      .finally(() => {
        if (!ac.signal.aborted) setBusy(false);
      });
    return () => ac.abort();
  }, [ids, retry, pending, pendingKey]);
  async function confirm() {
    if (active.current) return;
    active.current = true;
    const command = pending ?? {
      batch_id: requestId(),
      lead_ids: ids,
      sales_id: sale,
      expected_tasks: Object.fromEntries(
        (preview?.items || [])
          .filter((i) => i.eligible)
          .map((i) => [i.id, i.previous_task ?? null]),
      ),
    };
    setBusy(true);
    setError("");
    try {
      storePendingAssignment(pendingKey, JSON.stringify(command));
      const value = await request<Result>("/assignment/confirm", {
        method: "POST",
        body: command,
      });
      setResult(value);
      done();
    } catch (e) {
      setPending(command);
      setError(formatBusinessError(e, "确认结果待查询，请重试"));
    } finally {
      active.current = false;
      setBusy(false);
    }
  }
  function closeDialog() {
    if (result) storePendingAssignment(pendingKey, null);
    close();
  }

  return (
    <ModalLayer className="modal-backdrop">
      <DialogSurface
        className="modal phase-modal"
        role="dialog"
        aria-modal="true"
        aria-label="重新分配"
      >
        <header className="modal-head">
          <h2>{result ? "分配结果" : "重新分配"}</h2>
          <button
            className="icon-button drawer-close-button"
            aria-label="关闭"
            disabled={busy}
            onClick={closeDialog}
          >
            <X size={18} />
          </button>
        </header>
        {busy && <p role="status">正在核对…</p>}
        {error && (
          <p role="alert">
            {error}{" "}
            <button className="text-button" disabled={busy} onClick={() => reload((r) => r + 1)}>
              重试
            </button>
          </p>
        )}
        {result ? (
          <Receipt value={result} />
        ) : (
          preview && (
            <>
              <div className="phase-counts">
                <span>已选 {preview.items.length}</span>
                <span>
                  可分配 {preview.items.filter((i) => i.eligible).length}
                </span>
                <span>
                  不可分配 {preview.items.filter((i) => !i.eligible).length}
                </span>
              </div>
              {preview.items.some((i) => i.eligible && i.progress === "好友身份待核对") && (
                <p>对于好友身份待核对的线索，确认分配后会给接手销售新建加好友任务。</p>
              )}
              <details
                open={
                  preview.items.length === 1 ||
                  !preview.items.some((i) => i.eligible)
                }
              >
                <summary>查看逐条结果</summary>
                <div className="phase-assignment-items">
                  {preview.items.map((i) => (
                    <p key={i.id}>
                      <b>{i.name}</b> · {i.sales || "未分配"} · {i.progress}{" "}
                      {i.source} {i.progress === "发送失败" && i.outcome_reason} {i.reason !== i.progress && i.reason}
                      {i.eligible && " · 可重新分配"} {i.previous_task}
                    </p>
                  ))}
                </div>
              </details>
              <label>
                接手销售{" "}
                <select
                  disabled={!!pending || busy}
                  value={sale}
                  onChange={(e) => setSale(e.target.value)}
                >
                  <option value="">请选择销售</option>
                  {preview.sales.map((s) => (
                    <option key={s.id} value={s.id}>
                      {s.name}
                    </option>
                  ))}
                </select>
              </label>
              {!preview.sales.length && <p>暂无可接手的日常模式销售</p>}

            </>
          )
        )}
        <footer className="modal-actions">
          {result ? (
            <button className="primary-button" disabled={busy} onClick={closeDialog}>完成</button>
          ) : (
            <>
              <button className="secondary-button" disabled={busy} onClick={closeDialog}>取消</button>
              {preview && (
                <button
                  className="primary-button"
                  disabled={
                    busy || !sale || !preview.items.some((i) => i.eligible)
                  }
                  onClick={() => void confirm()}
                >
                  确认分配 {preview.items.filter((i) => i.eligible).length} 条
                </button>
              )}
            </>
          )}
        </footer>
      </DialogSurface>
    </ModalLayer>
  );
}
