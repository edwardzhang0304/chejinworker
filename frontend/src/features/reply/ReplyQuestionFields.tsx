import { Clock3, Pencil } from "lucide-react";
import { useState } from "react";
import type { Question, Revision } from "./types";

type Props = {
  question: Question;
  current?: Revision;
  editTitle: () => void;
  move: () => void;
  editAnswer: (index?: number) => void;
  select: (option: string) => void;
  editExample: (index?: number) => void;
  history: () => void;
  apply: () => void;
};

export function ReplyQuestionFields({
  question: q,
  current,
  editTitle,
  move,
  editAnswer,
  select,
  editExample,
  history,
  apply,
}: Props) {
  const [examples, setExamples] = useState(false);
  const changed =
    q.selected !== current?.method ||
    q.title !== current?.title ||
    JSON.stringify(q.examples) !== JSON.stringify(current?.examples ?? []);
  return (
    <div className="reply-details">
      <div className="reply-links">
        <button onClick={editTitle}>编辑题意</button>
        <button onClick={move}>移动分类</button>
      </div>
      {!q.options.includes(current?.method ?? "") && (
        <p className="reply-live">
          {current?.method ? "当前生效：" + current.method : "尚未应用"}
        </p>
      )}
      <header>
        <h3>处理方式</h3>
        <button className="text-button" onClick={() => editAnswer()}>
          新增答法
        </button>
      </header>
      {q.options.map((opt, i) => (
        <div key={opt} className="reply-option">
          <label>
            <input
              type="radio"
              name={"answer-" + q.id}
              checked={q.selected === opt}
              onChange={() => select(opt)}
            />
            <span>
              {opt}
              {opt === current?.method ? (
                <small>当前生效</small>
              ) : (
                opt === q.selected && <small>正在试选</small>
              )}
            </span>
          </label>
          <button
            className="reply-icon"
            aria-label={`编辑答法 ${i + 1}`}
            title="编辑答法"
            onClick={() => editAnswer(i)}
          >
            <Pencil size={14} />
          </button>
        </div>
      ))}
      <div className="reply-line">
        <button
          className="text-button"
          aria-expanded={examples}
          onClick={() => setExamples(!examples)}
        >
          关联示例（{q.examples.length}）
        </button>
        <button className="text-button" onClick={() => editExample()}>
          新增示例
        </button>
      </div>
      {examples && (
        <div className="reply-stack">
          {q.examples.length ? (
            q.examples.map((e, i) => (
              <article key={i}>
                <small>客户怎么问</small>
                <p>{e.ask}</p>
                <small>销售怎么回</small>
                <p>{e.reply}</p>
                <button className="text-button" onClick={() => editExample(i)}>
                  编辑示例
                </button>
              </article>
            ))
          ) : (
            <p>暂无关联示例</p>
          )}
        </div>
      )}
      <div className="reply-line">
        <button
          className="secondary-button"
          disabled={!current}
          onClick={history}
        >
          <Clock3 size={14} /> 应用记录
        </button>
        <button
          className="primary-button"
          disabled={!q.selected || !changed}
          onClick={apply}
        >
          应用此题
        </button>
      </div>
    </div>
  );
}
