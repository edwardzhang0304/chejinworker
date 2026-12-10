import { useAutoRefresh } from "../../shared/hooks/useAutoRefresh";
import { useCallback, useEffect, useMemo, useRef, useState } from "react";

import { ApiError, formatBusinessError } from "../../shared/api/client";
import { getLeadDetail, getLeadStats, listLeads } from "./api";
import type { LeadDetail, LeadDisplayStatus, LeadListItem, LeadListQuery, LeadStats } from "./types";

const DEFAULT_QUERY: Required<Pick<LeadListQuery, "page" | "page_size">> = {
  page: 1,
  page_size: 20,
};

function isAbortError(error: unknown) {
  return error instanceof DOMException && error.name === "AbortError";
}

export function useLeadsPage(autoRefresh = true) {
  const [keyword, setKeyword] = useState("");
  const [status, setStatus] = useState<LeadDisplayStatus | "">("");
  const [salesId, setSalesId] = useState("");
  const [page, setPage] = useState(DEFAULT_QUERY.page);
  const [pageSize, setPageSize] = useState(DEFAULT_QUERY.page_size);
  const [items, setItems] = useState<LeadListItem[]>([]);
  const [total, setTotal] = useState(0);
  const [loading, setLoading] = useState(false);
  const [error, setError] = useState<string | null>(null);
  const [stats, setStats] = useState<LeadStats | null>(null);
  const [selectedIds, setSelectedIds] = useState<Set<string>>(new Set());
  const [detailSelection, setDetailSelection] = useState<{ id: string | null; retainUntilClose: boolean }>({ id: null, retainUntilClose: false });
  const activeLeadId = detailSelection.id;
  const setActiveLeadId = useCallback((id: string | null, options?: { retainUntilClose?: boolean }) => {
    setDetailSelection({ id, retainUntilClose: id !== null && options?.retainUntilClose === true });
  }, []);
  const [detail, setDetail] = useState<LeadDetail | null>(null);
  const [detailLoading, setDetailLoading] = useState(false);
  const [detailError, setDetailError] = useState<string | null>(null);
  const listRequestIdRef = useRef(0);
  const detailRequestIdRef = useRef(0);

  const query = useMemo(
    () => ({
      keyword: keyword.trim() || undefined,
      display_status: status || undefined,
      sales_id: salesId || undefined,
      page,
      page_size: pageSize,
    }),
    [keyword, page, pageSize, salesId, status],
  );

  const loadLeads = useCallback(async (signal?: AbortSignal, background = false) => {
    const requestId = ++listRequestIdRef.current;
    if (!background) {
      setLoading(true);
      setError(null);
      setSelectedIds(new Set());
    }

    try {
      const data = await listLeads(query, signal);
      if (signal?.aborted || requestId !== listRequestIdRef.current) {
        return false;
      }
      setError(null);
      setItems(data.items);
      setTotal(data.total);
      const lastPage = Math.max(1, Math.ceil(data.total / query.page_size));
      if (query.page > lastPage) setPage(lastPage);
      if (background) {
        setSelectedIds(current => new Set([...current].filter(id => data.items.some(item => item.id === id))));
      }
      setDetailSelection((current) => (
        current.retainUntilClose || (current.id && data.items.some((item) => item.id === current.id))
          ? current : { id: null, retainUntilClose: false }
      ));
      return true;
    } catch (err) {
      if (background) return false;
      if (signal?.aborted || isAbortError(err) || requestId !== listRequestIdRef.current) {
        return false;
      }
      if (err instanceof ApiError) {
        setError(formatBusinessError(err, "线索列表加载失败，请稍后重试。"));
      } else {
        setError("线索列表加载失败，请稍后重试。");
      }
      return false;
    } finally {
      if (!signal?.aborted && requestId === listRequestIdRef.current) {
        setLoading(false);
      }
    }
  }, [query]);

  const loadStats = useCallback(async (signal?: AbortSignal, background = false) => {
    try {
      const data = await getLeadStats(signal);
      if (!signal?.aborted) {
        setStats(data);
      }
      return !signal?.aborted;
    } catch (err) {
      if (background) return false;
      if (!signal?.aborted && !isAbortError(err)) {
        setStats(null);
      }
      return false;
    }
  }, []);

  const refresh = useCallback(async () => {
    const results = await Promise.all([loadLeads(), loadStats()]);
    return results.every(Boolean);
  }, [loadLeads, loadStats]);

  useEffect(() => {
    const controller = new AbortController();
    void Promise.all([loadLeads(controller.signal), loadStats(controller.signal)]);
    return () => controller.abort();
  }, [loadLeads, loadStats]);

  const refreshDetail = useCallback(async (leadId = activeLeadId, signal?: AbortSignal, background = false) => {
    if (!leadId) {
      detailRequestIdRef.current += 1;
      setDetail(null);
      setDetailError(null);
      setDetailLoading(false);
      return true;
    }

    const requestId = ++detailRequestIdRef.current;
    if (!background) { setDetailLoading(true); setDetailError(null); }

    try {
      const data = await getLeadDetail(leadId, signal);
      if (!signal?.aborted && requestId === detailRequestIdRef.current) {
        setDetail(data);
        setDetailError(null);
      }
      return !signal?.aborted && requestId === detailRequestIdRef.current;
    } catch (err) {
      if (background) return false;
      if (!signal?.aborted && !isAbortError(err) && requestId === detailRequestIdRef.current) {
        setDetail(null);
        setDetailError(formatBusinessError(err, "线索详情加载失败，请稍后重试。"));
      }
      return false;
    } finally {
      if (!signal?.aborted && requestId === detailRequestIdRef.current) {
        setDetailLoading(false);
      }
    }
  }, [activeLeadId]);

  useEffect(() => {
    if (!activeLeadId) {
      void refreshDetail(null);
      return;
    }

    const controller = new AbortController();
    void refreshDetail(activeLeadId, controller.signal);

    return () => controller.abort();
  }, [activeLeadId, refreshDetail]);

  const refreshVisible = useCallback(async (signal: AbortSignal) => {
    await Promise.all([loadLeads(signal, true), loadStats(signal, true), refreshDetail(activeLeadId, signal, true)]);
  }, [loadLeads, loadStats, refreshDetail, activeLeadId]);
  useAutoRefresh(refreshVisible, autoRefresh && !loading && !detailLoading);

  const toggleSelected = useCallback((leadId: string) => {
    setSelectedIds((current) => {
      const next = new Set(current);
      if (next.has(leadId)) {
        next.delete(leadId);
      } else {
        next.add(leadId);
      }
      return next;
    });
  }, []);

  const toggleAllVisible = useCallback(() => {
    setSelectedIds((current) => {
      if (items.length > 0 && items.every((item) => current.has(item.id))) {
        return new Set();
      }
      return new Set(items.map((item) => item.id));
    });
  }, [items]);

  return {
    query: { keyword, status, salesId, page, page_size: pageSize },
    setKeyword,
    setStatus,
    setSalesId,
    setPage,
    setPageSize,
    items,
    total,
    loading,
    error,
    stats,
    refresh,
    selectedIds,
    toggleSelected,
    toggleAllVisible,
    activeLeadId,
    setActiveLeadId,
    detail,
    detailLoading,
    detailError,
    refreshDetail,
  };
}
