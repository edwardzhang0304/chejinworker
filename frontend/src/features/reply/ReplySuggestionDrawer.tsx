import { X } from "lucide-react";
import { useEffect, useState } from "react";
import {
  DetailDrawer,
  DrawerContent,
  DrawerFooter,
  DrawerHeader,
} from "../../shared/ui/ManagementLayout";
import type { Suggestion } from "./types";

type Props = {
  value: Suggestion;
  categories: string[];
  busy: boolean;
  error: string;
  change: (s: Suggestion) => void;
  close: () => void;
  decide: (accept: boolean) => void;
};
export function ReplySuggestionDrawer({
  value: s,
  categories,
  change,
  close,
  busy,
  error,
  decide,
}: Props) {
  const [newCategory, setNewCategory] = useState(false);
  useEffect(() => {
    const key = (e: KeyboardEvent) => {
      if (!busy && e.key === "Escape" && !e.isComposing) close();
    };
    document.addEventListener("keydown", key);
    return () => document.removeEventListener("keydown", key);
  }, [busy, close]);
  const field = (key: "title" | "text" | "second", label: string) => (
    <label className="reply-field">
      <span>{label}</span>
      <textarea
        value={s[key]}
        onChange={(e) => change({ ...s, [key]: e.target.value })}
      />
    </label>
  );
  return (
    <DetailDrawer
      aria-label="建议详情"
      className="panel management-drawer standard-management-drawer reply-drawer"
    >
      <DrawerHeader className="drawer-head standard-management-drawer-head">
        <div>
          <p>
            {s.kind} · {s.kind === "待补充" ? "待补充" : "待确认"}
          </p>
          <h2>{s.title}</h2>
        </div>
        <button
          autoFocus
          className="icon-button drawer-close-button"
          aria-label="关闭窗口"
          onClick={close}
        >
          <X size={18} />
        </button>
      </DrawerHeader>
      <DrawerContent className="management-drawer-scroll">
        <div className="reply-stack">
          <article>
            <b>依据</b>
            <p>{s.basis}</p>
            <b>建议理由</b>
            <p>{s.reason}</p>
          </article>
          {s.original && (
            <article>
              <b>原文</b>
              <p>{s.original}</p>
            </article>
          )}
          {(s.kind === "新增问题" ||
            s.kind === "建议拆题" ||
            s.kind === "对话示例") &&
            field("title", "建议题目")}
          {s.kind !== "车型别名知识" && field(
            "text",
            s.kind === "待补充"
              ? "请填写销售补充的答法"
              : s.kind === "新增问题"
                ? "备选答法一"
                : "拟改内容",
          )}
          {(s.second || s.kind === "建议拆题" || s.kind === "新增问题") &&
            field(
              "second",
              s.kind === "建议拆题" ? "拆出的问题" : "备选答法二",
            )}
          {s.kind !== "车型别名知识" && <label className="reply-field">
            <span>归属分类</span>
            <select
              value={newCategory ? "" : s.category}
              onChange={(e) => {
                setNewCategory(!e.target.value);
                change({ ...s, category: e.target.value });
              }}
            >
              {[
                ...new Set([
                  ...categories,
                  ...(!newCategory && s.category ? [s.category] : []),
                ]),
              ].map((c) => (
                <option key={c}>{c}</option>
              ))}
              <option value="">新建分类…</option>
            </select>
          </label>}
          {newCategory && (
            <label className="reply-field">
              <span>新分类名称</span>
              <input
                autoFocus
                value={s.category}
                maxLength={120}
                onChange={(e) => change({ ...s, category: e.target.value })}
              />
            </label>
          )}
          {error && (
            <p role="alert" className="knowledge-form-error">
              {error}
            </p>
          )}
        </div>
      </DrawerContent>
      <DrawerFooter className="management-drawer-actions">
        <div className="drawer-actions">
          <button disabled={busy} onClick={() => decide(false)}>
            忽略
          </button>
          <button
            className="primary-button"
            disabled={
              busy ||
              !s.category.trim() ||
              (s.kind !== "同义旧题" && !s.text.trim())
            }
            onClick={() => decide(true)}
          >
            {s.kind === "车型别名知识" ? "前往知识草稿" : "接受到题库"}
          </button>
        </div>
      </DrawerFooter>
    </DetailDrawer>
  );
}
