import { useEffect, useRef, useState } from "react";
import { ChevronDown, ChevronRight, Plus } from "lucide-react";
import { requestId } from "../../shared/requestId";
import { request, formatBusinessError } from "../../shared/api/client";
import {
  ListSurface,
  PageHeader,
  TableSurface,
} from "../../shared/ui/ManagementLayout";
import { ReplyCategoryList } from "./ReplyCategoryList";
import {
  ReplyEditorDialog,
  type Editor,
  type Field,
} from "./ReplyEditorDialog";
import { ReplyPreview } from "./ReplyPreview";
import { ReplyQuestionFields } from "./ReplyQuestionFields";
import { ReplySuggestionDrawer } from "./ReplySuggestionDrawer";
import type { Bank, Example, Question, Revision, Suggestion } from "./types";
import "./reply.css";

const base = "/reply-settings";
const choices = (names: string[]) =>
  names.map((value) => ({ label: value, value }));
const answerField = (initial = ""): Field => ({
  key: "text",
  label: "处理方式",
  required: true,
  multiline: true,
  maxLength: 1200,
  initial,
});

export default function ReplySettingsPage({ onKnowledgeDraft }: { onKnowledgeDraft?: (id: string) => void } = {}) {
  const [bank, setBank] = useState<Bank | null>(null);
  const [category, setCategory] = useState("");
  const [id, setId] = useState("");
  const [tab, setTab] = useState<"bank" | "suggestions">("bank");
  const [editor, setEditor] = useState<Editor | null>(null);
  const [suggestion, setSuggestion] = useState<Suggestion | null>(null);
  const [error, setError] = useState(""),
    [info, setInfo] = useState("");
  const [busy, setBusy] = useState(false),
    [reload, setReload] = useState(0);
  const [renameOnOpen, setRenameOnOpen] = useState(() => {
    const url = new URLSearchParams(window.location.search);
    return (
      url.get("module") === "reply" && url.get("scene") === "rename-category"
    );
  });
  const lock = useRef(false);
  useEffect(() => {
    const ac = new AbortController();
    setError("");
    request<Bank>(base, { signal: ac.signal })
      .then((data) => {
        if (ac.signal.aborted) return;
        setBank(data);
        setCategory(data.categories[0] || "");
        setId(
          data.questions.find((q) => q.category === data.categories[0])?.id ||
            "",
        );
      })
      .catch((e) => {
        if (!ac.signal.aborted)
          setError(formatBusinessError(e, "题库读取失败"));
      });
    return () => ac.abort();
  }, [reload]);

  async function persist(
    path: string,
    method: string,
    body: object,
    version = bank!.version,
  ) {
    if (lock.current) throw new Error("正在保存，请稍候。");
    lock.current = true;
    setBusy(true);
    setError("");
    setInfo("");
    try {
      const data = await request<Bank>(base + path, {
        method,
        ...(method !== "GET" && { body: { version, ...body } }),
      });
      setBank(data);
      return data;
    } catch (e) {
      throw new Error(formatBusinessError(e, "操作失败，请重试。"));
    } finally {
      lock.current = false;
      setBusy(false);
    }
  }
  function showError(e: unknown) {
    setError(e instanceof Error ? e.message : "操作失败，请重试。");
  }
  function selectCategory(name: string) {
    setCategory(name);
    setId(bank?.questions.find((q) => q.category === name)?.id || "");
    setInfo("");
  }
  async function store(q: Question, analysisNote?: string) {
    const data = await persist("/question", "PUT", { question: q, analysis_note: analysisNote });
    const ticket = data.pending_analysis?.[q.id];
    setInfo("已保存草稿，尚未应用。");
    if (analysisNote && ticket) await analyze(q.id, ticket.id, data.version);
    return data;
  }
  async function analyze(key: string, ticketId: string, version: number) {
    try {
      await persist(`/questions/${key}/analyze`, "POST", { pending_id: ticketId }, version);
      setInfo("草稿已保存，建议已更新。");
    } catch (e) {
      setError(
        "草稿已保存。" +
          (e instanceof Error ? e.message : "整理建议失败，请重试。"),
      );
    }
  }
  async function retryAnalysis(key: string, ticketId: string) {
    try {
      const current = await persist("", "GET", {});
      if (current.pending_analysis?.[key]?.id !== ticketId) {
        setInfo("这份待整理内容已更新，请核对当前草稿。");
        return;
      }
      await analyze(key, ticketId, current.version);
    } catch (e) {
      showError(e);
    }
  }
  const categoryField = (initial: string): Field => ({
    key: "category",
    label: "分类",
    choices: choices(bank!.categories),
    initial,
  });
  function openQuestion(q?: Question) {
    const fields: Field[] = [
      {
        key: "title",
        label: "题意",
        initial: q?.title,
        required: true,
        maxLength: 120,
      },
      categoryField(q?.category || category),
    ];
    const skip = "跳过，稍后添加",
      fromNote = "自填答法";
    if (!q) {
      fields.push(
        {
          key: "guide",
          label: "起步答法",
          choices: choices([skip, fromNote]),
          lookup: async (title) => {
            const result = await request<{ options: string[] }>(base + "/starter-options", {
              method: "POST",
              body: { title },
            });
            return result.options;
          },
        },
        { key: "note", label: "销售补充", multiline: true, maxLength: 1200 },
      );
    }
    async function save(v: Record<string, string>) {
      const note = v.note?.trim() || "";
      if (v.guide === fromNote && !note)
        throw new Error("请填写销售补充，或选择跳过。");
      const answer = note || (v.guide && v.guide !== skip ? v.guide : "");
      const next = {
        ...(q || {
          id: requestId(),
          options: answer ? [answer] : [],
          selected: answer,
          examples: [],
        }),
        title: v.title.trim(),
        category: v.category,
      };
      await store(next, note || next.title);
      setId(next.id);
      setCategory(next.category);
    }
    setEditor({
      title: q ? "编辑问题" : "新增问题",
      fields,
      action: "保存到题库",
      save,
    });
  }
  function editAnswer(q: Question, index?: number) {
    setEditor({
      title: index === undefined ? "新增答法" : "编辑答法",
      fields: [answerField(index === undefined ? "" : q.options[index])],
      action: "保存草稿",
      save: async (v) => {
        const text = v.text.trim();
        if (q.options.some((o, i) => i !== index && o === text))
          throw new Error("已有相同答法。");
        const options =
          index === undefined
            ? [...q.options, text]
            : q.options.map((o, i) => (i === index ? text : o));
        await store({
          ...q,
          options,
          selected: index !== undefined || !q.selected ? text : q.selected,
        }, text);
      },
      extra:
        index === undefined
          ? {
              label: "按销售补充整理",
              skipValidation: true,
              run: async (v) => {
                if (!v.text.trim()) throw new Error("请填写销售补充。");
                await persist(`/questions/${q.id}/analyze`, "POST", {
                  note: v.text.trim(),
                });
                setInfo("建议已更新。");
              },
            }
          : {
              skipValidation: true,
              label: "移除答法",
              run: async () => {
                await store({
                  ...q,
                  options: q.options.filter((_, i) => i !== index),
                  selected: q.selected === q.options[index] ? "" : q.selected,
                }, "根据保留的答法整理建议");
              },
            },
    });
  }
  function openExample(q: Question, index?: number, fromPreview?: Example) {
    const initial =
      fromPreview || (index === undefined ? undefined : q.examples[index]);
    const fields: Field[] = [
      ...(index === undefined
        ? [
            {
              key: "target",
              label: "归属问题",
              initial: q.id,
              choices: bank!.questions.map((item) => ({
                value: item.id,
                label: item.title,
              })),
            },
          ]
        : []),
      {
        key: "ask",
        label: "客户怎么问",
        initial: initial?.ask,
        required: true,
        maxLength: 1200,
      },
      {
        key: "reply",
        label: "销售怎么回",
        initial: initial?.reply,
        required: true,
        multiline: true,
        maxLength: 1200,
      },
    ];
    setEditor({
      title: fromPreview
        ? "将预览存为示例"
        : index === undefined
          ? "新增对话示例"
          : "编辑对话示例",
      fields,
      action: "保存示例",
      save: async (v) => {
        const target = bank!.questions.find(
          (item) => item.id === (v.target || q.id),
        );
        if (!target) throw new Error("归属问题不存在，请重新选择。");
        const example = { ask: v.ask.trim(), reply: v.reply.trim() };
        await store({
          ...target,
          examples:
            index === undefined
              ? [...target.examples, example]
              : target.examples.map((ex, i) => (i === index ? example : ex)),
        }, example.ask);
      },
      extra:
        index === undefined
          ? undefined
          : {
              skipValidation: true,
              label: "移除示例",
              run: async () => {
                await store({
                  ...q,
                  examples: q.examples.filter((_, i) => i !== index),
                }, "根据保留的示例整理建议");
              },
            },
    });
  }
  function confirmApply(q: Question, rev?: Revision) {
    const current = bank!.history[q.id]?.[0];
    const next = rev || { method: q.selected, examples: q.examples };
    setEditor({
      title: rev ? "回退此题？" : "应用此题",
      action: rev ? "确认回退" : "确认应用",
      body: (
        <div className="reply-stack">
          <b>{q.title}</b>
          <p>当前生效：{current?.method || "尚未应用"}</p>
          <p>本次应用：{next.method || "沿用原接待配置"}</p>
          <p>
            关联示例：{current?.examples.length || 0} 条 →{" "}
            {next.examples.length} 条
          </p>
          {next.examples
            .filter(
              (e) =>
                !current?.examples.some(
                  (x) => x.ask === e.ask && x.reply === e.reply,
                ),
            )
            .map((e, i) => (
              <p key={i}>
                新增：{e.ask} / {e.reply}
              </p>
            ))}
          <small>仅影响本单位后续新一轮回复。</small>
        </div>
      ),
      save: async () => {
        await persist(`/questions/${q.id}/apply`, "POST", {
          rollback: rev?.version,
        });
        setInfo(rev ? "此题已回退" : "已应用此题");
      },
    });
  }
  function showHistory(q: Question) {
    setEditor({
      title: "应用记录",
      body: (
        <div className="reply-stack">
          {bank!.history[q.id].map((v, i) => (
            <article key={v.version}>
              <b>
                版本 {v.version} · {i ? "历史版本" : "当前生效"}
              </b>
              <p>{v.method || "沿用原接待配置"}</p>
              <small>
                {v.by} · {new Date(v.at).toLocaleString("zh-CN")}
              </small>
              {i > 0 && (
                <button
                  type="button"
                  className="text-button"
                  onClick={() => confirmApply(q, v)}
                >
                  回退至此版本
                </button>
              )}
            </article>
          ))}
        </div>
      ),
    });
  }
  function changeTab(to: typeof tab) {
    setRenameOnOpen(false);
    setTab(to);
    setSuggestion(null);
    setInfo("");
    setError("");
  }
  const q = bank?.questions.find(
    (item) => item.id === id && item.category === category,
  );
  const questions =
    bank?.questions.filter((item) => item.category === category) || [];
  const section = bank?.persona_section;
  const groups =
    section?.category === category
      ? [
          {
            title: "销售顾问人设",
            items: questions.filter((item) =>
              section.question_ids.includes(item.id),
            ),
          },
          {
            title: "日常说话风格",
            items: questions.filter(
              (item) => !section.question_ids.includes(item.id),
            ),
          },
        ]
      : [{ title: "", items: questions }];
  return (
    <div className="reply-page">
      <PageHeader className="page-header">
        <h1>AI 回复设置</h1>
        {bank && tab === "bank" && (
          <button
            className="primary-button"
            disabled={busy}
            onClick={() => openQuestion()}
          >
            新增问题
          </button>
        )}
      </PageHeader>
      {error && !suggestion && (
        <p className="inline-alert error" role="alert">
          {error}{" "}
          <button
            className="text-button"
            disabled={busy}
            onClick={() => {
              setBank(null);
              setReload((n) => n + 1);
            }}
          >
            重新加载题库
          </button>
        </p>
      )}
      {!bank && !error && <p role="status">正在读取题库…</p>}
      {bank && (
        <fieldset className="reply-controls" disabled={busy}>
          <nav className="tabs reply-tabs" aria-label="AI 回复设置视图">
            {(["bank", "suggestions"] as const).map((t) => (
              <button
                key={t}
                className={tab === t ? "active" : ""}
                aria-pressed={tab === t}
                onClick={() => changeTab(t)}
              >
                {t === "bank"
                  ? "问题与答法"
                  : `待确认建议（${bank.suggestions.length}）`}
              </button>
            ))}
          </nav>
          {Object.entries(bank.pending_analysis ?? {}).map(([key, ticket]) => (
            <div key={key} className="reply-feedback">
              「{bank.questions.find((question) => question.id === key)?.title}」的草稿待整理。
              <button
                className="text-button"
                onClick={() => void retryAnalysis(key, ticket.id)}
              >
                重试整理建议
              </button>
            </div>
          ))}
          {info && (
            <div className="reply-feedback" role="status">
              {info}
            </div>
          )}
          {tab === "bank" ? (
            <ListSurface className="reply-work">
              <section className="reply-cats">
                <header>
                  <h2>问题分类</h2>
                  <button
                    className="reply-icon"
                    title="新增分类"
                    aria-label="新增分类"
                    onClick={() =>
                      setEditor({
                        title: "新增分类",
                        fields: [
                          {
                            key: "name",
                            label: "分类名称",
                            required: true,
                            maxLength: 120,
                          },
                        ],
                        action: "保存",
                        save: async (v) => {
                          const name = v.name.trim();
                          if (bank.categories.includes(name))
                            throw new Error("已有同名分类。");
                          await persist("/category", "PUT", { name });
                          setCategory(name);
                          setId("");
                          setInfo("已新增分类");
                        },
                      })
                    }
                  >
                    <Plus size={17} />
                  </button>
                </header>
                <ReplyCategoryList
                  initialRename={renameOnOpen}
                  bank={bank}
                  active={category}
                  onPick={selectCategory}
                  onRename={async (from, to) => {
                    await persist("/category", "PUT", {
                      previous: from,
                      name: to,
                    });
                    if (category === from) setCategory(to);
                    setInfo("分类名称已更新");
                  }}
                />
              </section>
              <section className="reply-questions">
                <header>
                  <h2>{category}</h2>
                </header>
                {!questions.length && (
                  <div className="reply-empty">暂无问题</div>
                )}
                {groups
                  .filter((g) => g.items.length)
                  .map((g) => (
                    <div key={g.title} className="reply-question-group">
                      {g.title && <h3>{g.title}</h3>}
                      {g.items.map((item) => (
                        <article className="reply-question" key={item.id}>
                          <button
                            className="reply-question-title"
                            aria-expanded={id === item.id}
                            onClick={() => {
                              setId(id === item.id ? "" : item.id);
                              setInfo("");
                            }}
                          >
                            {id === item.id ? (
                              <ChevronDown size={16} />
                            ) : (
                              <ChevronRight size={16} />
                            )}{" "}
                            {item.title}
                          </button>
                          {id === item.id && (
                            <ReplyQuestionFields
                              question={item}
                              current={bank.history[id]?.[0]}
                              editTitle={() => openQuestion(item)}
                              move={() =>
                                setEditor({
                                  title: "移动问题",
                                  fields: [categoryField(item.category)],
                                  action: "确认移动",
                                  save: async (v) => {
                                    await store({
                                      ...item,
                                      category: v.category,
                                    });
                                    setCategory(v.category);
                                    setInfo("问题已移动");
                                  },
                                })
                              }
                              select={(option) =>
                                void store({ ...item, selected: option }).catch(
                                  showError,
                                )
                              }
                              editAnswer={(i) => editAnswer(item, i)}
                              editExample={(i) => openExample(item, i)}
                              history={() => showHistory(item)}
                              apply={() => confirmApply(item)}
                            />
                          )}
                        </article>
                      ))}
                    </div>
                  ))}
              </section>
              <aside className="reply-compare">
                {q ? (
                  <ReplyPreview
                    key={q.id}
                    question={q}
                    revision={bank.history[q.id]?.[0]?.version}
                    open={setEditor}
                    saveExample={(ex) => openExample(q, undefined, ex)}
                  />
                ) : (
                  <>
                    <header>
                      <h2>回复效果对比</h2>
                    </header>
                    <p>暂无预览</p>
                  </>
                )}
              </aside>
            </ListSurface>
          ) : (
            <ListSurface className="reply-suggestions" aria-label="待确认建议">
              {!bank.suggestions.length ? (
                <div className="reply-empty">暂无待确认建议</div>
              ) : (
                <TableSurface>
                  <table>
                    <thead>
                      <tr>
                        {["建议事项", "类型", "建议分类", "状态"].map((h) => (
                          <th key={h}>{h}</th>
                        ))}
                      </tr>
                    </thead>
                    <tbody>
                      {bank.suggestions.map((s) => (
                        <tr
                          key={s.id}
                          onClick={() => {
                            setError("");
                            setSuggestion({ ...s });
                          }}
                        >
                          <td>
                            <button>{s.title}</button>
                          </td>
                          <td>{s.kind}</td>
                          <td>{s.category}</td>
                          <td>{s.kind === "待补充" ? "待补充" : "待确认"}</td>
                        </tr>
                      ))}
                    </tbody>
                  </table>
                </TableSurface>
              )}
            </ListSurface>
          )}
          {suggestion && (
            <ReplySuggestionDrawer
              key={suggestion.id}
              value={suggestion}
              categories={bank.categories}
              change={setSuggestion}
              busy={busy}
              error={error}
              close={() => {
                setSuggestion(null);
                setError("");
              }}
              decide={(accept) => {
                if (accept && suggestion.kind === "车型别名知识") {
                  const open = (id: string) => onKnowledgeDraft?.(id);
                  if (suggestion.knowledge_item_id) open(suggestion.knowledge_item_id);
                  else void persist(`/suggestions/${suggestion.id}/knowledge-draft`, "POST", {})
                    .then(data => {
                      const id = data.suggestions.find(s => s.id === suggestion.id)?.knowledge_item_id;
                      if (id) open(id);
                    }).catch(showError);
                  return;
                }
                void persist(`/suggestions/${suggestion.id}`, "POST", {
                  suggestion: accept ? suggestion : null,
                })
                  .then(() => {
                    setSuggestion(null);
                    setInfo(accept ? "已入题库，未应用" : "建议已忽略");
                  })
                  .catch(showError);
              }}
            />
          )}
        </fieldset>
      )}
      {editor && (
        <ReplyEditorDialog
          key={editor.title}
          editor={editor}
          close={() => setEditor(null)}
        />
      )}
    </div>
  );
}
