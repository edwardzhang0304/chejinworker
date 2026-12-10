from __future__ import annotations

import logging
import re
import time
import uuid
from datetime import datetime
from typing import Any
from zoneinfo import ZoneInfo

from sqlalchemy import func, select, update
from sqlalchemy.orm import Session

from app.core.database import SessionLocal
from app.models.base import utcnow
from app.models.c3 import Conversation, HandoffEvent
from app.models.lead import Lead, LeadContact
from app.models.sales import Sales
from app.models.wechat import WechatSessionBinding
from app.services.audit_service import write_system_log
from app.services.recovery_logging import recovery_failure, recover_items
from app.services.notification_recovery import notification_cutoff
from app.services.feishu_adapter import FeishuAdapter, FeishuAdapterError, get_feishu_adapter


logger = logging.getLogger(__name__)
POST_COMMIT_SALES_SYNCS = "post_commit_sales_feishu_syncs"
POST_COMMIT_HANDOFF_NOTIFICATIONS = "post_commit_handoff_notifications"
NOTIFY_PENDING = "pending"
NOTIFY_SENDING = "sending"
NOTIFY_SUCCEEDED = "succeeded"
NOTIFY_FAILED = "failed"


HANDOFF_REASON_LABELS = {
    "HOOK_CONTACT_REMARK_CHANGED": "客户备注识别信息已变化，请人工核对后在后台重新邀请",
    "HOOK_FRIEND_VERIFICATION_REQUIRED": "微信提示需要好友验证，请销售确认好友关系后人工处理",
    "HOOK_CUSTOMER_FILE_HANDOFF": "客户发来文件，需要销售人工处理",
    "HOOK_CUSTOMER_APP_HANDOFF": "客户发来暂不支持的富内容消息，需要销售人工处理",
    "HOOK_APP_CONTENT_UNCONFIRMED": "该客户的微信消息内容不完整，需要人工核对",
    "HOOK_CUSTOMER_IMAGE_HANDOFF": "客户发来图片，需要销售人工处理",
    "CUSTOMER_HIGH_INTENT": "客户表达了明确购车意向",
    "HANDOFF_REQUIRED": "当前咨询需要销售人工处理",
    "AI_ENGINE_RETRY_EXHAUSTED": "系统未能完成自动回复，请销售接管（非客户业务转人工）",
    "AI_ENGINE_PAUSED_FOR_MANUAL_REVIEW": "自动回复已暂停，需要人工复核",
    "C2_IMAGE_UNDERSTANDING_FAILED": "客户图片暂时无法安全理解",
    "C2_MESSAGE_HISTORY_GAP": "会话消息上下文不完整",
    "C2_REPLY_CONTEXT_RECOVERY_FAILED": "回复前会话复核失败",
    "SEND_ACK_TIMEOUT": "微信回复发送结果未确认",
    "SEND_RESULT_UNKNOWN": "微信回复发送结果未知",
}


def enqueue_sales_open_id_sync(db: Session, *, sales_id: str, normalized_phone: str) -> None:
    pending = db.info.setdefault(POST_COMMIT_SALES_SYNCS, {})
    pending[str(sales_id)] = str(normalized_phone)


def enqueue_handoff_notification(db: Session, *, handoff_event_id: str) -> None:
    pending = db.info.setdefault(POST_COMMIT_HANDOFF_NOTIFICATIONS, set())
    pending.add(str(handoff_event_id))


def clear_post_commit_effects(db: Session) -> None:
    db.info.pop(POST_COMMIT_SALES_SYNCS, None)
    db.info.pop(POST_COMMIT_HANDOFF_NOTIFICATIONS, None)
    from app.services.friend_task_notification import POST_COMMIT_KEY
    db.info.pop(POST_COMMIT_KEY, None)


def run_post_commit_effects(db: Session) -> None:
    from app.services.friend_task_notification import POST_COMMIT_KEY, dispatch
    task_events = sorted(db.info.pop(POST_COMMIT_KEY, set()) or set())
    recover_items(task_events, lambda eid, ev: dispatch(eid, evidence=ev),
        logger=logger, stage="friend_task_notifications", identity=lambda eid: {"task_event_id": eid})
    sales_syncs = dict(db.info.pop(POST_COMMIT_SALES_SYNCS, {}) or {})
    handoff_ids = sorted(db.info.pop(POST_COMMIT_HANDOFF_NOTIFICATIONS, set()) or set())
    for sales_id, normalized_phone in sales_syncs.items():
        try:
            sync_sales_open_id(sales_id, normalized_phone)
        except Exception as exc:
            recovery_failure(logger, "sales_feishu_sync", exc, sales_id=sales_id)
    recover_items(handoff_ids,
        lambda event_id, evidence: dispatch_handoff_notification(event_id, evidence=evidence),
        logger=logger, stage="handoff_notifications",
        identity=lambda event_id: {"handoff_event_id": event_id})


def _safe_error_summary(value: str | None) -> str:
    summary = str(value or "provider_error").replace("\r", " ").replace("\n", " ")
    summary = re.sub(r"(?i)bearer\s+[^\s]+", "Bearer ***", summary)
    summary = re.sub(r"(?i)(app_secret|tenant_access_token|token)=?[^\s,;]*", r"\1=***", summary)
    summary = re.sub(r"\b1[3-9]\d{9}\b", "1**********", summary)
    summary = re.sub(r"\bou_[A-Za-z0-9_-]+\b", "ou_***", summary)
    return summary[:512]


def sync_sales_open_id(
    sales_id: str,
    expected_phone: str,
    *,
    adapter: FeishuAdapter | None = None,
) -> str:
    with SessionLocal() as db:
        sales = db.get(Sales, sales_id)
        if (
            not sales
            or sales.deleted_at is not None
            or str(sales.phone or "") != expected_phone
        ):
            return "stale"

    try:
        open_id = (adapter or get_feishu_adapter()).lookup_open_id(expected_phone)
    except FeishuAdapterError as exc:
        with SessionLocal() as db:
            current = db.get(Sales, sales_id)
            if (
                current
                and current.deleted_at is None
                and str(current.phone or "") == expected_phone
            ):
                current.feishu_user_id = None
                write_system_log(
                    db,
                    event_type="sales_feishu_open_id_sync_failed",
                    module="sales",
                    target_type="sales",
                    target_id=sales_id,
                    metadata={"error_code": exc.code},
                )
                db.commit()
        logger.warning("sales Feishu sync failed sales_id=%s error_code=%s", sales_id, exc.code)
        return exc.code

    with SessionLocal() as db:
        result = db.execute(
            update(Sales)
            .where(
                Sales.id == sales_id,
                Sales.phone == expected_phone,
                Sales.deleted_at.is_(None),
            )
            .values(feishu_user_id=open_id)
        )
        if result.rowcount != 1:
            write_system_log(
                db,
                event_type="sales_feishu_open_id_stale_discarded",
                module="sales",
                target_type="sales",
                target_id=sales_id,
                metadata={"result": "stale_phone_or_sales"},
            )
            db.commit()
            return "stale"
        write_system_log(
            db,
            event_type="sales_feishu_open_id_matched",
            module="sales",
            target_type="sales",
            target_id=sales_id,
            metadata={"result": "matched"},
        )
        db.commit()
    return "matched"


def backfill_sales_open_ids(*, adapter: FeishuAdapter | None = None) -> dict[str, int]:
    with SessionLocal() as db:
        rows = list(
            db.execute(
                select(Sales.id, Sales.phone).where(Sales.deleted_at.is_(None))
            ).all()
        )
        db.execute(
            update(Sales)
            .where(Sales.deleted_at.is_(None))
            .values(feishu_user_id=None)
        )
        db.commit()

    counts = {"matched": 0, "failed": 0, "stale": 0}
    for sales_id, phone in rows:
        result = sync_sales_open_id(str(sales_id), str(phone or ""), adapter=adapter)
        if result == "matched":
            counts["matched"] += 1
        elif result == "stale":
            counts["stale"] += 1
        else:
            counts["failed"] += 1
    return counts


def _settle_notification(
    handoff_event_id: str,
    *,
    db: Session,
    attempted_at: datetime,
    status: str,
    error_code: str | None,
    error_summary: str | None,
    duration_ms: int,
) -> None:
    event = db.scalar(
        select(HandoffEvent)
        .where(HandoffEvent.id == handoff_event_id,
               HandoffEvent.notify_attempted_at == attempted_at)
        .with_for_update()
    )
    if not event or event.notify_status != NOTIFY_SENDING:
        return
    event.notify_status = status
    event.notify_completed_at = utcnow()
    event.notify_error_code = error_code
    event.notify_error_summary = _safe_error_summary(error_summary) if error_summary else None
    # Do not let the telemetry savepoint implicitly flush a failed business
    # update and log SQL exception text. Let the item boundary handle it safely.
    db.flush()
    from app.services.observability_service import (
        process_run_id_for_handoff_event,
        record_server_stage_best_effort,
    )

    record_server_stage_best_effort(
        db,
        process_run_id=process_run_id_for_handoff_event(db, event),
        conversation_id=event.conversation_id,
        stage_name="handoff.feishu_notify",
        component="backend",
        duration_ms=duration_ms,
        status=(
            "succeeded"
            if status == NOTIFY_SUCCEEDED
            else "failed"
        ),
        error_code=error_code,
        trace_id=str(uuid.uuid4()),
        stable_key=event.id,
    )
    write_system_log(
        db,
        event_type=(
            "handoff_feishu_notify_succeeded"
            if status == NOTIFY_SUCCEEDED
            else "handoff_feishu_notify_failed"
        ),
        module="c3",
        target_type="handoff_event",
        target_id=event.id,
        lead_id=(
            db.scalar(
                select(Conversation.lead_id).where(
                    Conversation.conversation_id == event.conversation_id
                )
            )
        ),
        metadata={
            "notify_status": status,
            "error_code": error_code,
        },
    )
    db.commit()


def _claim_notification(handoff_event_id: str) -> datetime | None:
    attempted_at = utcnow()
    with SessionLocal() as db:
        result = db.execute(
            update(HandoffEvent)
            .where(
                HandoffEvent.id == handoff_event_id,
                HandoffEvent.notify_status == NOTIFY_PENDING,
                HandoffEvent.notify_attempted_at.is_(None),
                HandoffEvent.closed_at.is_(None),
                HandoffEvent.deleted_at.is_(None),
            )
            .values(
                notify_status=NOTIFY_SENDING,
                notify_attempted_at=attempted_at,
                notify_completed_at=None,
                notify_error_code=None,
                notify_error_summary=None,
            )
        )
        db.commit()
        return attempted_at if result.rowcount == 1 else None


def _notification_context(handoff_event_id: str) -> tuple[str, str]:
    with SessionLocal() as db:
        event = db.get(HandoffEvent, handoff_event_id)
        if not event:
            raise FeishuAdapterError("FEISHU_MESSAGE_SEND_FAILED", "handoff_event_missing")
        conversation = db.get(Conversation, event.conversation_id)
        if not conversation or not conversation.sales_id:
            raise FeishuAdapterError("HANDOFF_SALES_ID_MISSING", "conversation_sales_id_missing")
        sales = db.get(Sales, conversation.sales_id)
        if not sales or sales.deleted_at is not None:
            raise FeishuAdapterError("HANDOFF_SALES_NOT_FOUND", "conversation_sales_not_found")
        open_id = str(sales.feishu_user_id or "").strip()
        if not open_id:
            raise FeishuAdapterError("FEISHU_OPEN_ID_MISSING", "sales_open_id_missing")

        binding = db.scalar(
            select(WechatSessionBinding).where(
                WechatSessionBinding.conversation_id == conversation.conversation_id,
                WechatSessionBinding.bind_status == "bound",
                WechatSessionBinding.deleted_at.is_(None),
                WechatSessionBinding.remark_code.is_not(None),
                WechatSessionBinding.remark_code != "",
            )
        )
        customer_code = str(binding.remark_code if binding else "").strip()
        if not customer_code:
            raise FeishuAdapterError(
                "FEISHU_MESSAGE_SEND_FAILED",
                "conversation_remark_code_missing",
            )

        lead = db.get(Lead, conversation.lead_id) if conversation.lead_id else None
        phone_masked = "未提供"
        if lead:
            phone_masked = str(
                db.scalar(
                    select(LeadContact.masked_value)
                    .where(
                        LeadContact.lead_id == lead.id,
                        LeadContact.contact_type == "phone",
                    )
                    .order_by(LeadContact.is_primary.desc(), LeadContact.created_at.asc())
                )
                or "未提供"
            )
        reason = HANDOFF_REASON_LABELS.get(
            str(event.handoff_reason_code or ""),
            "当前咨询需要销售人工处理",
        )
        occurred_at = event.created_at or utcnow()
        time_text = occurred_at.astimezone(ZoneInfo("Asia/Shanghai")).strftime(
            "%Y-%m-%d %H:%M:%S"
        )
        message = "\n".join(
            [
                "客户已转人工，请及时处理。",
                f"客户短码：{customer_code}",
                f"手机号：{phone_masked}",
                f"原因：{reason}",
                f"转人工时间：{time_text}",
                "请前往微信处理。",
            ]
        )
        return open_id, message


def dispatch_handoff_notification(
    handoff_event_id: str,
    *,
    adapter: FeishuAdapter | None = None,
    evidence: dict | None = None,
) -> str:
    attempted_at = _claim_notification(handoff_event_id)
    if attempted_at is None:
        return "not_claimed"
    if evidence is None:
        evidence = {}
    evidence.update(attempt=1, attempted_at=attempted_at.isoformat())
    # Keep the original attempt locked from the last check through the provider
    # call and settlement. Another instance's recovery skips it even if a slow
    # socket/token lock exceeds the age horizon. If the process dies, DB releases
    # the lock and the durable sending claim can be closed as unknown.
    with SessionLocal() as db:
        event = db.scalar(select(HandoffEvent).where(
            HandoffEvent.id == handoff_event_id,
            HandoffEvent.notify_status == NOTIFY_SENDING,
            HandoffEvent.notify_attempted_at == attempted_at).with_for_update())
        if event is None:
            return "not_claimed"
        evidence['conversation_id'] = event.conversation_id
        evidence['lead_id'] = db.scalar(select(Conversation.lead_id).where(
            Conversation.conversation_id == event.conversation_id))
        started_at = time.perf_counter()
        status, error_code, summary = NOTIFY_SUCCEEDED, None, None
        try:
            open_id, message = _notification_context(handoff_event_id)
            try:
                (adapter or get_feishu_adapter()).send_text_message(open_id, message)
            except FeishuAdapterError:
                raise
            except Exception as exc:
                # Only an external-call failure has uncertain delivery here.
                # Database/context failures must reach the per-item boundary.
                raise FeishuAdapterError("FEISHU_NOTIFY_RESULT_UNKNOWN",
                    f"unexpected_exception={type(exc).__name__}", result_unknown=True) from exc
        except FeishuAdapterError as exc:
            status = NOTIFY_FAILED
            error_code = "FEISHU_NOTIFY_RESULT_UNKNOWN" if exc.result_unknown else exc.code
            summary = exc.summary
        _settle_notification(handoff_event_id, db=db, attempted_at=attempted_at,
            status=status, error_code=error_code, error_summary=summary,
            duration_ms=int(round((time.perf_counter() - started_at) * 1000)))
        return error_code or status


def _stale_notification_clause(cutoff):
    # Older releases could leave sending without attempted_at. Use the persisted
    # creation time in that case, never treat a fresh legacy row as dead.
    return (HandoffEvent.notify_status == NOTIFY_SENDING) & (
        func.coalesce(HandoffEvent.notify_attempted_at, HandoffEvent.created_at) < cutoff)


def _recover_handoff_attempt(event_id, evidence, *, cutoff):
    with SessionLocal() as db:
        event = db.scalar(select(HandoffEvent).where(HandoffEvent.id == event_id,
            _stale_notification_clause(cutoff)).with_for_update(skip_locked=True))
        if event is None:
            return False
        evidence.update(conversation_id=event.conversation_id, attempt=1,
                        attempted_at=event.notify_attempted_at)
        event.notify_status = NOTIFY_FAILED
        event.notify_completed_at = utcnow()
        event.notify_error_code = "FEISHU_NOTIFY_RESULT_UNKNOWN"
        event.notify_error_summary = "send_claim_expired_without_completion"
        db.commit()
        return True


def recover_handoff_notifications(*, adapter: FeishuAdapter | None = None) -> dict[str, int]:
    # Startup and periodic recovery share the same live-attempt protection.
    result = recover_pending_handoff_notifications_once(adapter=adapter)
    return {"unknown_settled": result["recovered"],
            "pending_attempted": result["attempted"], "failed": result["failed"]}


def recover_pending_handoff_notifications_once(
    *, adapter: FeishuAdapter | None = None, limit: int = 20,
) -> dict[str, int]:
    """Bounded discovery; each claimed or expired item owns its transaction."""
    cutoff = notification_cutoff(utcnow())
    limit = max(1, int(limit))
    with SessionLocal() as db:
        stale_ids = list(db.scalars(select(HandoffEvent.id).where(
            _stale_notification_clause(cutoff)).order_by(
                HandoffEvent.notify_attempted_at, HandoffEvent.id).limit(limit)))
        pending_ids = list(db.scalars(select(HandoffEvent.id).where(
            HandoffEvent.notify_status == NOTIFY_PENDING,
            HandoffEvent.notify_attempted_at.is_(None),
            HandoffEvent.closed_at.is_(None), HandoffEvent.deleted_at.is_(None))
            .order_by(HandoffEvent.created_at, HandoffEvent.id).limit(limit)))
    identity = lambda event_id: {"handoff_event_id": event_id}
    recovered, recovery_errors = recover_items(stale_ids,
        lambda event_id, evidence: _recover_handoff_attempt(event_id, evidence, cutoff=cutoff),
        logger=logger, stage="handoff_attempt_recovery", identity=identity)
    results, send_errors = recover_items(pending_ids,
        lambda event_id, evidence: dispatch_handoff_notification(event_id, adapter=adapter, evidence=evidence),
        logger=logger, stage="handoff_notifications", identity=identity)
    return {"examined": len(pending_ids), "attempted": sum(r != "not_claimed" for r in results),
            "recovered": sum(recovered), "failed": recovery_errors + send_errors}
