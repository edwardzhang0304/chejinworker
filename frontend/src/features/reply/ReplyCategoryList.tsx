import { Check, Folder, Pencil, X } from "lucide-react";
import { useRef, useState } from "react";
import type { Bank } from "./types";

type Props = {
  bank: Bank;
  active: string;
  initialRename: boolean;
  onPick: (name: string) => void;
  onRename: (from: string, to: string) => Promise<void>;
};

export function ReplyCategoryList({
  bank,
  active,
  initialRename,
  onPick,
  onRename,
}: Props) {
  const initial = initialRename && active !== "待分类" ? active : null;
  const [editing, setEditing] = useState<string | null>(initial);
  const [value, setValue] = useState(initial || "");
  const [error, setError] = useState("");
  const pencils = useRef(new Map<string, HTMLButtonElement>());
  function finish(name: string) {
    setEditing(null);
    setError("");
    requestAnimationFrame(() => pencils.current.get(name)?.focus());
  }
  async function save(from: string) {
    const to = value.trim();
    if (!to) return setError("请填写分类名称。");
    if (from === to) return finish(from);
    if (bank.categories.includes(to)) return setError("已有同名分类。");
    try {
      await onRename(from, to);
      finish(to);
    } catch (e) {
      setError(e instanceof Error ? e.message : "保存失败，请重试。");
    }
  }
  return (
    <div className="reply-category-list">
      {bank.categories.map((name) => (
        <div key={name} className="reply-category-item">
          {editing === name ? (
            <>
              <form
                className="reply-name-edit"
                onSubmit={(e) => {
                  e.preventDefault();
                  void save(name);
                }}
              >
                <input
                  autoFocus
                  maxLength={120}
                  aria-label="分类名称"
                  value={value}
                  aria-invalid={!!error}
                  aria-describedby={error ? "category-error" : undefined}
                  onFocus={(e) => e.target.select()}
                  onChange={(e) => {
                    setValue(e.target.value);
                    setError("");
                  }}
                  onKeyDown={(e) => {
                    if (
                      e.nativeEvent.isComposing ||
                      e.nativeEvent.keyCode === 229
                    ) {
                      if (e.key === "Enter") e.preventDefault();
                      return;
                    }
                    if (e.key === "Escape") {
                      e.stopPropagation();
                      finish(name);
                    }
                  }}
                />
                <button
                  className="reply-icon"
                  type="submit"
                  title="保存名称"
                  aria-label="保存名称"
                >
                  <Check size={15} />
                </button>
                <button
                  className="reply-icon"
                  type="button"
                  title="取消改名"
                  aria-label="取消改名"
                  onClick={() => finish(name)}
                >
                  <X size={15} />
                </button>
              </form>
              {error && (
                <small id="category-error" role="alert">
                  {error}
                </small>
              )}
            </>
          ) : (
            <>
              <button
                className={"reply-folder " + (active === name ? "chosen" : "")}
                aria-pressed={active === name}
                title={name}
                onClick={() => {
                  setEditing(null);
                  onPick(name);
                }}
              >
                <Folder size={16} />
                <span>{name}</span>
                <small>
                  {bank.questions.filter((q) => q.category === name).length}
                </small>
              </button>
              {name !== "待分类" && (
                <button
                  className="reply-icon reply-rename"
                  aria-label={"重命名分类：" + name}
                  title="重命名分类"
                  ref={(el) => {
                    if (el) pencils.current.set(name, el);
                    else pencils.current.delete(name);
                  }}
                  onClick={() => {
                    setValue(name);
                    setError("");
                    setEditing(name);
                  }}
                >
                  <Pencil size={14} />
                </button>
              )}
            </>
          )}
        </div>
      ))}
    </div>
  );
}
