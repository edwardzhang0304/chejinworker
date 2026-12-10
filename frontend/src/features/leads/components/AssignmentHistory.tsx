import { X } from "lucide-react";
import { useEffect, useState } from "react";
import { request, formatBusinessError } from "../../../shared/api/client";
import { ModalLayer, DialogSurface } from "../../../shared/ui/ManagementLayout";
import { useLockBodyScroll } from "../../../shared/hooks/useLockBodyScroll";
export type BatchResult = {
  batch_id: string;
  sales_name?: string;
  succeeded: number;
  skipped: number;
  failed: number;
  items: {
    id: string;
    name: string;
    status: string;
    reason?: string;
    task_id?: string;
  }[];
};
export function Receipt({ value }: { value: BatchResult }) {
  return (
    <>
      <p>接手销售　{value.sales_name || "待核对"}</p>
      <div className="phase-counts">
        <span>
          已分配 <b>{value.succeeded}</b>
        </span>
        <span>
          跳过 <b>{value.skipped}</b>
        </span>
        <span>
          失败 <b>{value.failed}</b>
        </span>
      </div>
      {value.items.map((i) => (
        <div className="phase-result" key={i.id}>
          <b>{i.name}</b>
          <span>
            {i.status === "succeeded"
              ? "已分配"
              : i.status === "failed"
                ? "失败"
                : "跳过"}
          </span>
          <small>{i.reason || i.task_id}</small>
        </div>
      ))}
    </>
  );
}
export function AssignmentHistory({ close }: { close: () => void }) {
  useLockBodyScroll();
  const [items, setItems] = useState<
      { id: string; at: string; count: number; sales: string }[]
    >([]),
    [more, setMore] = useState(false);
  const [selected, select] = useState(""),
    [result, setResult] = useState<BatchResult | null>(null);
  const [page, setPage] = useState(1),
    [retry, setRetry] = useState(0),
    [busy, setBusy] = useState(true),
    [error, setError] = useState("");
  useEffect(() => {
    const ac = new AbortController();
    setBusy(true);
    setError("");
    const load = async () => {
      if (selected) {
        const item = await request<BatchResult>(
          "/assignment/batches/" + selected,
          { signal: ac.signal },
        );
        if (!ac.signal.aborted) setResult(item);
      } else {
        const data = await request<{ items: typeof items; has_more: boolean }>(
          "/assignment/batches",
          { query: { page }, signal: ac.signal },
        );
        if (!ac.signal.aborted) {
          setItems(data.items);
          setMore(data.has_more);
        }
      }
    };
    load()
      .catch((e) => {
        if (!ac.signal.aborted)
          setError(formatBusinessError(e, "分配记录读取失败"));
      })
      .finally(() => {
        if (!ac.signal.aborted) setBusy(false);
      });
    return () => ac.abort();
  }, [page, retry, selected]);
  return (
    <ModalLayer className="modal-backdrop">
      <DialogSurface
        className="modal phase-modal"
        role="dialog"
        aria-label="分配结果"
        aria-modal="true"
      >
        <header className="modal-head">
          <h2>分配结果</h2>
          <button className="icon-button drawer-close-button" aria-label="关闭" onClick={close}><X size={18} /></button>
        </header>
        <div className="modal-body">
          {busy ? (
            <p role="status">正在读取…</p>
          ) : error ? (
            <p role="alert">
              {error}{" "}
              <button className="text-button" onClick={() => setRetry((x) => x + 1)}>重试</button>
            </p>
          ) : selected && result ? (
            <>
              <Receipt value={result} />
              <button className="secondary-button" onClick={() => select("")}>返回批次列表</button>
            </>
          ) : (
            <>
              {!items.length && <p>暂无分配记录</p>}
              {items.map((i) => (
                <button className="text-button" key={i.id} onClick={() => select(i.id)}>
                  {new Date(i.at).toLocaleString("zh-CN")} · {i.sales} ·{" "}
                  {i.count} 条
                </button>
              ))}
              {(more || page > 1) && (
                <div className="pagination-row">
                  <nav aria-label="分配记录分页">
                    <button
                      disabled={page === 1}
                      onClick={() => setPage((p) => p - 1)}
                    >
                      上一页
                    </button>
                    <button
                      disabled={!more}
                      onClick={() => setPage((p) => p + 1)}
                    >
                      下一页
                    </button>
                  </nav>
                </div>
              )}
            </>
          )}
        </div>
      </DialogSurface>
    </ModalLayer>
  );
}
