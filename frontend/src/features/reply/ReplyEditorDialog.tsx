import { Fragment, useEffect, useRef, useState, type ReactNode } from "react";
import { X } from "lucide-react";
import { DialogSurface, ModalLayer } from "../../shared/ui/ManagementLayout";

export type Field = {
  key: string;
  label: string;
  initial?: string;
  choices?: { value: string; label: string }[];
  multiline?: boolean;
  required?: boolean;
  lookup?: (title: string) => Promise<string[]>;
  maxLength?: number;
};
export type Editor = {
  title: string;
  fields?: Field[];
  body?: ReactNode;
  action?: string;
  save?: (values: Record<string, string>) => Promise<void>;
  extra?: {
    skipValidation?: boolean;
    label: string;
    run: (values: Record<string, string>) => Promise<void>;
  };
};

export function ReplyEditorDialog({
  editor,
  close,
}: {
  editor: Editor;
  close: () => void;
}) {
  const [values, setValues] = useState<Record<string, string>>(() =>
    Object.fromEntries(
      (editor.fields || []).map((f) => [
        f.key,
        f.initial ?? f.choices?.[0]?.value ?? "",
      ]),
    ),
  );
  const [error, setError] = useState("");
  const [found, setFound] = useState<string[] | null>(null);
  const [busy, setBusy] = useState(false);
  const locked = useRef(false);
  const panel = useRef<HTMLElement>(null);

  async function findOptions(field: Field) {
    if (!field.lookup || locked.current || !values.title?.trim()) return;
    locked.current = true;
    setBusy(true);
    setError("");
    try {
      setFound(await field.lookup(values.title.trim()));
    } catch (e) {
      setError(e instanceof Error ? e.message : "暂时无法查找，可自填或跳过。");
    } finally {
      setBusy(false);
      locked.current = false;
    }
  }

  useEffect(() => {
    const opener = document.activeElement;
    (
      panel.current?.querySelector<HTMLElement>("input, select, textarea") ??
      panel.current?.querySelector<HTMLElement>("button")
    )?.focus();
    return () => {
      if (opener instanceof HTMLElement && opener.isConnected) opener.focus();
    };
  }, []);
  async function submit(action = editor.save, validate = true) {
    if (locked.current) return;
    const missing =
      validate &&
      editor.fields?.find((f) => f.required && !values[f.key]?.trim());
    if (missing) return setError("请填写" + missing.label + "。");
    locked.current = true;
    setBusy(true);
    try {
      await action?.(values);
      close();
    } catch (e) {
      setError(e instanceof Error ? e.message : "保存失败，请重试。");
    } finally {
      locked.current = false;
      setBusy(false);
    }
  }
  return (
    <ModalLayer className="modal-backdrop">
      <DialogSurface
        role="dialog"
        aria-modal="true"
        aria-label={editor.title}
        className="modal reply-modal"
        onKeyDown={(e) => {
          if (e.key === "Escape" && !busy && !e.nativeEvent.isComposing)
            close();
        }}
      >
        <form
          ref={(el) => {
            panel.current = el;
          }}
          noValidate
          onSubmit={(e) => {
            e.preventDefault();
            void submit();
          }}
        >
          <fieldset disabled={busy}>
            <header className="modal-head">
              <h2>{editor.title}</h2>
              <button
                className="icon-button drawer-close-button"
                type="button"
                aria-label="关闭窗口"
                onClick={close}
              >
                <X size={18} />
              </button>
            </header>
            {editor.body}
            {editor.fields?.map((f) => {
              const props = {
                value: values[f.key],
                required: f.required,
                "aria-label": f.label,
                onChange: (
                  e: React.ChangeEvent<
                    HTMLInputElement | HTMLSelectElement | HTMLTextAreaElement
                  >,
                ) => {
                  if (f.key === "title" && found !== null) {
                    setFound(null);
                    const guide = editor.fields?.find((field) => field.lookup);
                    setValues({
                      ...values,
                      [f.key]: e.target.value,
                      ...(guide && found.includes(values[guide.key])
                        ? { [guide.key]: guide.choices?.[0]?.value ?? "" }
                        : {}),
                    });
                  } else setValues({ ...values, [f.key]: e.target.value });
                  setError("");
                },
              };
              return (
                <Fragment key={f.key}>
                  <label className="reply-field">
                    <span>
                      {f.label}
                      {f.required && <i> *</i>}
                    </span>
                    {f.choices ? (
                      <select {...props}>
                        {f.lookup && found?.map(text => <option key={text} value={text}>{text}</option>)}
                        {f.choices.map((o) => (
                          <option key={o.value} value={o.value}>
                            {o.label}
                          </option>
                        ))}
                      </select>
                    ) : f.multiline ? (
                      <textarea {...props} maxLength={f.maxLength} />
                    ) : (
                      <input {...props} maxLength={f.maxLength} />
                    )}
                  </label>
                  {f.lookup && (
                    <button
                      type="button"
                      className="text-button"
                      disabled={!values.title?.trim()}
                      onClick={() => void findOptions(f)}
                    >
                      按题意查找已有答法
                    </button>
                  )}
                  {f.lookup && found?.length === 0 && (
                    <small role="status">暂无适用答法，可自填或跳过。</small>
                  )}
                </Fragment>
              );
            })}
            {error && (
              <p className="knowledge-form-error" role="alert">
                {error}
              </p>
            )}
            <footer className="modal-actions">
              {editor.extra && (
                <button
                  type="button"
                  className="text-button"
                  onClick={() => void submit(editor.extra!.run, !editor.extra!.skipValidation)}
                >
                  {editor.extra.label}
                </button>
              )}
              {editor.save && (
                <button type="button" onClick={close}>
                  取消
                </button>
              )}
              <button className="primary-button" type="submit">
                {editor.action || "关闭"}
              </button>
            </footer>
          </fieldset>
        </form>
      </DialogSurface>
    </ModalLayer>
  );
}
