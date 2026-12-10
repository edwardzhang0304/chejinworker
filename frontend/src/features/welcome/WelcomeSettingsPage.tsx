import { useEffect, useState } from "react";
import { UserRound } from "lucide-react";
import { PageHeader } from "../../shared/ui/ManagementLayout";
import { ApiError, formatBusinessError, runtimeConfig } from "../../shared/api/client";
import { applyWelcome, draftWelcome, readWelcome, type WelcomeMode, type WelcomeSettings } from "./api";
import "./welcome.css";

const labels = { ai: "默认 AI 欢迎语", custom: "自定义欢迎语" };
const example = "您好，您最近在看哪款车？";

export default function WelcomeSettingsPage() {
  const [saved, setSaved] = useState<WelcomeSettings | null>(null);
  const [mode, setMode] = useState<WelcomeMode>("ai");
  const [body, setBody] = useState("");
  const [loadError, setLoadError] = useState("");
  const [attempt, setAttempt] = useState(0);
  const [busy, setBusy] = useState<"apply" | "draft" | null>(null);
  const [notice, setNotice] = useState("");
  const [conflict, setConflict] = useState(false);
  const [refresh, setRefresh] = useState(0);
  useEffect(() => {
    const controller = new AbortController();
    setLoadError("");
    readWelcome(controller.signal).then(setting => {
      if (controller.signal.aborted) return;
      setSaved(setting);
      if (!refresh) {
        setMode(setting.mode);
        setBody(setting.body);
      } else {
        setConflict(false);
        setNotice(setting.mode === "custom"
          ? "当前生效原文：" + setting.body + "。请核对草稿后再应用。"
          : "当前生效的是默认 AI 欢迎语。请核对草稿后再应用。");
      }
    }).catch(error => {
      if (!controller.signal.aborted) setLoadError(formatBusinessError(error, "读取欢迎语失败，请重试。"));
    });
    return () => controller.abort();
  }, [attempt, refresh]);

  const locked = !!busy || runtimeConfig.readOnly;
  const blank = mode === "custom" && !body.trim();
  const dirty = saved && (mode !== saved.mode || (mode === "custom" && body !== saved.body));

  async function apply() {
    if (!saved || !dirty || locked || blank || conflict) return;
    setBusy("apply");
    setNotice("");
    try {
      setSaved(await applyWelcome(mode, mode === "custom" ? body : "", saved.version));
      setNotice("已应用，仅对本单位后续符合条件的新好友生效。");
    } catch (error) {
      if (error instanceof ApiError && error.code === "WELCOME_VERSION_CHANGED") setConflict(true);
      setNotice(formatBusinessError(error, "暂未确认应用结果，请重试。"));
    } finally {
      setBusy(null);
    }
  }
  async function generate() {
    if (locked) return;
    setBusy("draft");
    setNotice("");
    try {
      setBody((await draftWelcome()).body);
    } catch (error) {
      setNotice(formatBusinessError(error, "暂时无法生成欢迎语，请重试或直接填写。"));
    } finally {
      setBusy(null);
    }
  }
  return <div className="welcome-page">
    <PageHeader as="header" className="page-header"><h1>欢迎语设置</h1>
      <button className="primary-button" disabled={locked || blank || !dirty || conflict} onClick={apply}>
        {busy === "apply" ? "应用中…" : "应用"}
      </button>
    </PageHeader>
    {!saved ? <div className="state-box" role="status">{loadError || "正在读取欢迎语设置…"}
      {loadError && <button className="secondary-button" onClick={() => setAttempt(value => value + 1)}>重试</button>}
    </div> : <section className="welcome-surface" aria-label="欢迎语配置">
      <div className="welcome-live"><span>当前生效</span><strong>{labels[saved.mode]}</strong></div>
      <div className="welcome-content">
        <div className="welcome-compose">
          <fieldset disabled={locked}><legend>欢迎语方式</legend>
            <div className="welcome-options">{(Object.keys(labels) as WelcomeMode[]).map(key =>
              <label key={key}><input type="radio" name="welcome-mode" checked={key === mode}
                onChange={() => { setMode(key); setNotice(""); }} />{labels[key]}</label>
            )}</div>
          </fieldset>
          {mode === "custom" && <div className="welcome-editor">
            <div className="welcome-row"><label htmlFor="greeting-body">欢迎语正文</label>
              <button className="secondary-button" disabled={locked} onClick={generate}>
                {busy === "draft" ? "正在拟稿…" : "让 AI 帮我拟"}
              </button>
            </div>
            <textarea id="greeting-body" disabled={locked} placeholder="请输入发给新好友的欢迎语"
              value={body} aria-invalid={blank} onChange={e => { setBody(e.target.value); setNotice(""); }} />
          </div>}
        </div>
        <section className="welcome-preview" aria-labelledby="preview-label">
          <h2 id="preview-label">{mode === "ai" ? "AI 开场示例" : "客户收到的消息 · 预览"}</h2>
          <div className="welcome-phone"><div className="welcome-contact">销售顾问</div>
            <div className="welcome-chat">{blank ? <span>填写正文后可预览</span> : <>
              <UserRound size={28} aria-hidden="true"/><p>{mode === "custom" ? body : example}</p></>}</div>
          </div>
        </section>
      </div>
    </section>}
    <p className="welcome-notice" role="status">{conflict && loadError ? loadError : notice}</p>
    {conflict && <button className="secondary-button" onClick={() => setRefresh(value => value + 1)}>重新读取当前设置</button>}
  </div>;
}
