import { useEffect, useState } from "react";
import { formatBusinessError, request } from "../../shared/api/client";
import type { Example, Question } from "./types";
import type { Editor } from "./ReplyEditorDialog";

type Result = { current: string; trial: string };
type Props = {
  question: Question;
  revision?: number;
  open: (editor: Editor) => void;
  saveExample: (example: Example) => void;
};

export function ReplyPreview({ question, revision, open, saveExample }: Props) {
  const [customer, setCustomer] = useState(
    question.examples[0]?.ask || question.title,
  );
  const [refresh, setRefresh] = useState(0);
  const [result, setResult] = useState<Result | null>(null);
  const [error, setError] = useState("");
  // Bank writes also return fresh copies of unrelated questions.
  const body = JSON.stringify({ question, customer });
  useEffect(() => {
    const ac = new AbortController();
    setResult(null);
    setError("");
    if (question.selected) {
      void request<Result>("/reply-settings/preview", {
        method: "POST",
        body: JSON.parse(body),
        signal: ac.signal,
      })
        .then((data) => {
          if (!ac.signal.aborted) setResult(data);
        })
        .catch((e) => {
          if (!ac.signal.aborted)
            setError(formatBusinessError(e, "预览失败，请重试。"));
        });
    }
    return () => ac.abort();
  }, [body, question.selected, refresh, revision]);
  const retry = () => setRefresh((n) => n + 1);
  return (
    <>
      <header>
        <h2>回复效果对比</h2>
        <button
          className="text-button"
          disabled={!question.selected}
          onClick={retry}
        >
          刷新预览
        </button>
      </header>
      <small>
        {question.category} · {question.title}
      </small>
      <div className="reply-dialogue">
        <h3>客户</h3>
        <p>
          <button
            className="reply-customer-text"
            title="编辑模拟客户原话"
            aria-label={`编辑模拟客户原话：${customer}`}
            onClick={() =>
              open({
                title: "模拟客户原话",
                fields: [
                  {
                    key: "ask",
                    label: "客户怎么问",
                    initial: customer,
                    required: true,
                    multiline: true,
                    maxLength: 1200,
                  },
                ],
                action: "生成预览",
                save: async (v) => {
                  setCustomer(v.ask.trim());
                  retry();
                },
              })
            }
          >
            {customer}
          </button>
        </p>
      </div>
      {error ? (
        <p role="alert">
          {error}{" "}
          <button className="text-button" onClick={retry}>
            重新预览
          </button>
        </p>
      ) : !question.selected ? (
        <p>请先添加并试选答法</p>
      ) : !result ? (
        <p role="status">生成中…</p>
      ) : (
        <>
          <div className="reply-dialogue">
            <h3>当前回复</h3>
            <p>{result.current}</p>
          </div>
          <div className="reply-dialogue proposed">
            <h3>拟改回复</h3>
            <p>{result.trial}</p>
          </div>
          <button
            className="secondary-button"
            onClick={() => saveExample({ ask: customer, reply: result.trial })}
          >
            存为对话示例
          </button>
        </>
      )}
    </>
  );
}
