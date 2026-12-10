import { useEffect, useLayoutEffect, useRef, useState } from "react";
import { X, ArrowLeft } from "lucide-react";
import { request, formatBusinessError } from "../../../shared/api/client";
import {
  PageHeader,
  ListSurface,
  DetailDrawer,
  DrawerHeader,
  DrawerContent,
  TableSurface,
} from "../../../shared/ui/ManagementLayout";
import type { SalesItem } from "../types";
import "./phase.css";

type Contact = {
  id: string;
  name: string;
  last_at: string;
  profile: { contacts: string[]; source: string } | null;
};
type Message = {
  id: string;
  who: string;
  outgoing: boolean;
  text: string;
  at: string;
};
type Page<T> = { items: T[]; has_more: boolean };
function date(value: string) {
  return new Date(value).toLocaleString("zh-CN", { hour12: false });
}

function Conversation({
  sale,
  contact,
  close,
}: {
  sale: SalesItem;
  contact: Contact;
  close: () => void;
}) {
  const [messages, setMessages] = useState<Message[]>([]);
  const [before, setBefore] = useState(""),
    [retry, setRetry] = useState(0);
  const [more, setMore] = useState(false),
    [busy, setBusy] = useState(true),
    [error, setError] = useState("");
  const list = useRef<HTMLDivElement>(null),
    previousHeight = useRef(0);
  useEffect(() => {
    const ac = new AbortController();
    setBusy(true);
    setError("");
    request<Page<Message>>(`/sales/${sale.id}/chats/${contact.id}`, {
      signal: ac.signal,
      query: { before: before || undefined },
    })
      .then((page) => {
        if (!ac.signal.aborted) {
          setMessages((previous) =>
            before ? [...page.items, ...previous] : page.items,
          );
          setMore(page.has_more);
        }
      })
      .catch((e) => {
        if (!ac.signal.aborted)
          setError(formatBusinessError(e, "对话读取失败"));
      })
      .finally(() => {
        if (!ac.signal.aborted) setBusy(false);
      });
    return () => ac.abort();
  }, [sale.id, contact.id, before, retry]);
  useLayoutEffect(() => {
    if (list.current)
      list.current.scrollTop =
        list.current.scrollHeight - previousHeight.current;
  }, [messages]);
  return (
    <DetailDrawer
      className="panel management-drawer phase-chat-drawer"
      aria-label="客户对话"
    >
      <DrawerHeader className="drawer-head">
        <h2>
          {sale.sales_name} / {contact.name}
        </h2>
        <button
          autoFocus
          aria-label="关闭对话"
          className="icon-button drawer-close-button"
          onClick={close}
        >
          <X size={18} />
        </button>
      </DrawerHeader>
      <DrawerContent className="phase-conversation">
        <div ref={list} className="phase-messages">
          {busy ? (
            <p role="status">正在读取消息…</p>
          ) : error ? (
            <p role="alert">
              {error}{" "}
              <button className="text-button" onClick={() => setRetry((x) => x + 1)}>重试</button>
            </p>
          ) : (
            more && (
              <button
                className="text-button"
                onClick={() => {
                  previousHeight.current = list.current?.scrollHeight || 0;
                  setBefore(messages[0].id);
                }}
              >
                查看更早消息
              </button>
            )
          )}
          {messages.map((m) => (
            <div
              key={m.id}
              className={"phase-bubble " + (m.outgoing ? "out" : "")}
            >
              <small>
                {m.who} · {date(m.at)}
              </small>
              <p>{m.text}</p>
            </div>
          ))}
        </div>
        <section className="phase-profile">
          <h3>客户资料</h3>
          {contact.profile ? (
            <>
              <p>{contact.name}</p>
              <p>{contact.profile.contacts.join(" · ")}</p>
              <p>{contact.profile.source}</p>
              <p>所属销售：{sale.sales_name}</p>
            </>
          ) : (
            <p>暂无关联资料</p>
          )}
        </section>
      </DrawerContent>
    </DetailDrawer>
  );
}
export function SalesChats({
  sale,
  back,
}: {
  sale: SalesItem;
  back: () => void;
}) {
  const [contact, select] = useState<Contact | null>(null),
    [page, setPage] = useState(1),
    [retry, setRetry] = useState(0);
  const [entries, setEntries] = useState<Page<Contact>>({
      items: [],
      has_more: false,
    }),
    [busy, setBusy] = useState(true),
    [error, setError] = useState("");
  const opener = useRef<HTMLButtonElement | null>(null);
  useEffect(() => {
    const ac = new AbortController();
    setBusy(true);
    setError("");
    request<Page<Contact>>(`/sales/${sale.id}/chats`, {
      query: { page },
      signal: ac.signal,
    })
      .then((data) => {
        if (!ac.signal.aborted) setEntries(data);
      })
      .catch((e) => {
        if (!ac.signal.aborted)
          setError(formatBusinessError(e, "会话读取失败"));
      })
      .finally(() => {
        if (!ac.signal.aborted) setBusy(false);
      });
    return () => ac.abort();
  }, [sale.id, page, retry]);
  function close() {
    select(null);
    opener.current?.focus();
  }
  return (
    <div
      className="phase-chats"
      onKeyDown={(e) => {
        if (e.key === "Escape" && contact) close();
      }}
    >
      <PageHeader className="page-header">
        <h1>{sale.sales_name}的客户会话</h1>
        <button className="secondary-button" onClick={back}>
          <ArrowLeft size={15} /> 返回销售管理
        </button>
      </PageHeader>
      <ListSurface>
        {busy ? (
          <p role="status">正在读取会话…</p>
        ) : error ? (
          <p role="alert">
            {error} <button className="text-button" onClick={() => setRetry((x) => x + 1)}>重试</button>
          </p>
        ) : !entries.items.length ? (
          <div className="state-box">暂无已同步聊天记录</div>
        ) : (
          <TableSurface>
            <table>
              <thead>
                <tr>
                  <th>客户</th>
                  <th>最近聊天时间</th>
                  <th>操作</th>
                </tr>
              </thead>
              <tbody>
                {entries.items.map((c) => (
                  <tr key={c.id}>
                    <td>{c.name}</td>
                    <td>{date(c.last_at)}</td>
                    <td>
                      <button
                        className="text-button"
                        onClick={(e) => {
                          opener.current = e.currentTarget;
                          select(c);
                        }}
                      >
                        查看对话
                      </button>
                    </td>
                  </tr>
                ))}
              </tbody>
            </table>
          </TableSurface>
        )}
        {(page > 1 || entries.has_more) && (
          <div className="pagination-row">
            <nav aria-label="会话分页">
              <button
                disabled={busy || page === 1}
                onClick={() => setPage((p) => p - 1)}
              >
                上一页
              </button>{" "}
              {page}{" "}
              <button
                disabled={busy || !entries.has_more}
                onClick={() => setPage((p) => p + 1)}
              >
                下一页
              </button>
            </nav>
          </div>
        )}
      </ListSurface>
      {contact && (
        <Conversation
          key={contact.id}
          sale={sale}
          contact={contact}
          close={close}
        />
      )}
    </div>
  );
}
