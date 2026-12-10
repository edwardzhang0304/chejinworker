from sqlalchemy import func, select, tuple_
from sqlalchemy.orm import selectinload

from app.errors import AppError
from app.models.lead import Lead
from app.models.sales import Sales
from app.models.wechat import MessageEvent as Message, WechatSessionBinding
from app.services.message_effective_text import effective_versions


def require_sales(db, sales_id):
    sale = db.get(Sales, sales_id)
    if sale is None or sale.deleted_at:
        raise AppError("SALES_NOT_FOUND", "销售不存在", 404)


def chronology():
    return (
        func.coalesce(Message.occurred_at, Message.observed_at, Message.ingested_at),
        func.coalesce(Message.observation_order, 0),
        Message.id,
    )


def conversations(db, sales_id, page, size):
    require_sales(db, sales_id)
    stamp, order, identifier = chronology()
    recent = (
        select(
            Message.id,
            stamp.label("stamp"),
            func.row_number()
            .over(
                partition_by=Message.conversation_id,
                order_by=(stamp.desc(), order.desc(), identifier.desc()),
            )
            .label("position"),
        )
        .where(Message.sales_id == sales_id)
        .subquery()
    )
    records = db.execute(
        select(Message, recent.c.stamp, WechatSessionBinding, Lead)
        .join(recent, recent.c.id == Message.id)
        .outerjoin(
            WechatSessionBinding,
            (WechatSessionBinding.id == Message.binding_id)
            & (WechatSessionBinding.sales_id == sales_id),
        )
        .outerjoin(
            Lead,
            (Lead.id == Message.lead_id)
            & (Lead.sales_id == sales_id)
            & Lead.deleted_at.is_(None),
        )
        .options(selectinload(Lead.contacts))
        .where(recent.c.position == 1)
        .order_by(recent.c.stamp.desc(), Message.id.desc())
        .offset((page - 1) * size)
        .limit(size + 1)
    ).all()
    return {
        "has_more": len(records) > size,
        "items": [
            {
                "id": m.conversation_id,
                "name": lead.customer_name
                if lead
                else (binding.display_name if binding else "微信客户"),
                "last_at": date,
                "profile": {
                    "contacts": [c.masked_value for c in lead.contacts if c.is_primary],
                    "source": lead.source_name_snapshot,
                }
                if lead
                else None,
            }
            for m, date, binding, lead in records[:size]
        ],
    }


def messages(db, sales_id, conversation_id, before, size):
    require_sales(db, sales_id)
    query = select(Message).where(
        Message.sales_id == sales_id, Message.conversation_id == conversation_id
    )
    if not db.scalar(query.with_only_columns(Message.id).limit(1)):
        raise AppError("CONVERSATION_NOT_FOUND", "该销售没有此会话记录", 404)
    if before:
        anchor = db.scalar(query.where(Message.id == before))
        if not anchor:
            raise AppError("MESSAGE_CURSOR_INVALID", "历史消息位置已失效", 400)
        query = query.where(
            tuple_(*chronology())
            < tuple_(
                anchor.occurred_at or anchor.observed_at or anchor.ingested_at,
                anchor.observation_order or 0,
                anchor.id,
            )
        )
    rows = list(
        db.scalars(
            query.order_by(*(key.desc() for key in chronology())).limit(size + 1)
        )
    )
    content = effective_versions(db, rows[:size])
    items = []
    for m in reversed(rows[:size]):
        raw = m.raw_payload or {}
        source = raw.get("sender_source")
        outgoing = m.sender_role in {"self", "sales", "sales_candidate"}
        who = "客户" if m.sender_role == "customer" else "来源待核实"
        if outgoing:
            who = (
                "AI 回复"
                if source == "ai" and raw.get("ai_reply_action_id")
                else "销售本人"
                if source in {"human", "human_confirmed", "sales"}
                else "销售方发出"
            )
        items.append(
            {
                "id": m.id,
                "who": who,
                "outgoing": outgoing,
                "at": m.occurred_at or m.observed_at or m.ingested_at,
                "text": content[m.id]["text"]
                or {"image": "图片", "voice": "语音"}.get(
                    m.message_type, m.message_type
                ),
            }
        )
    return {"items": items, "has_more": len(rows) > size}
