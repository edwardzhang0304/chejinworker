"""Sales notification for a task-local unresolved friend result; never creates a chat binding.

The original failed TaskEvent is the outbox. Its task settlement is already
idempotent. One durable send claim, then no automatic resend of an unknown call.
"""
import logging
from datetime import timezone
from zoneinfo import ZoneInfo
from sqlalchemy import select, update
from app.core.database import SessionLocal
from app.models.base import utcnow
from app.models.task import Task, TaskEvent
from app.models.lead import Lead, LeadContact
from app.models.sales import Sales
from app.services.feishu_adapter import FeishuAdapterError
from app.services.notification_recovery import notification_cutoff
from app.services.recovery_logging import recover_items

ERROR_CODE = 'FRIEND_ADDED_WITHOUT_VERIFICATION'
REMARK_ERRORS = {'INVITE_REMARK_UNCONFIRMED', 'INVITE_REMARK_CLEANUP_FAILED'}
ERROR_CODES = frozenset({ERROR_CODE, 'EXISTING_FRIEND_IDENTITY_UNCONFIRMED', *REMARK_ERRORS})
POST_COMMIT_KEY = 'post_commit_friend_task_notifications'
logger = logging.getLogger(__name__)


def enqueue(db, event):
    event.extra_metadata = {**(event.extra_metadata or {}), 'notify_status': 'pending'}
    db.flush()
    db.info.setdefault(POST_COMMIT_KEY, set()).add(event.id)


def _context(db, event):
    task = db.get(Task, event.task_id)
    sales = db.get(Sales, task.sales_id) if task and task.sales_id else None
    if not sales or sales.deleted_at is not None:
        raise FeishuAdapterError('HANDOFF_SALES_NOT_FOUND', 'task_sales_missing')
    if not sales.feishu_user_id:
        raise FeishuAdapterError('FEISHU_OPEN_ID_MISSING', 'sales_open_id_missing')
    lead = db.get(Lead, task.lead_id) if task.lead_id else None
    phone = db.scalar(select(LeadContact.masked_value).where(
        LeadContact.lead_id == task.lead_id, LeadContact.contact_type == 'phone')
        .order_by(LeadContact.is_primary.desc(), LeadContact.created_at.asc())) or '未提供'
    occurred = event.created_at
    if occurred.tzinfo is None:
        occurred = occurred.replace(tzinfo=timezone.utc)
    if event.error_code in REMARK_ERRORS:
        details = ['备注串码或提交按钮未核对通过，本次好友申请未提交，请核对客户后重新安排。']
        if event.error_code == 'INVITE_REMARK_CLEANUP_FAILED':
            details.append('微信窗口未能安全复原，Worker 已停止接单，请检查窗口后恢复。')
    elif event.error_code == 'EXISTING_FRIEND_IDENTITY_UNCONFIRMED':
        details = ['已是好友，但客户身份未核对通过，请核对当前微信联系人与客户档案。',
                   '本次任务已结束，未改备注、未新增自动回复托管，原有绑定不变，请核对并跟进。']
    else:
        details = ['点击添加后未出现验证页面，无法确认之前的好友关系，请人工核对添加结果。',
                   '本次任务已记失败，未备注短码、未启用自动回复，请在微信核对并跟进。']
    return sales.feishu_user_id, '\n'.join([
        '加好友任务需要您人工处理。',
        f'客户：{lead.customer_name if lead else "未提供"}', f'手机号：{phone}',
        *details,
        f'发生时间：{occurred.astimezone(ZoneInfo("Asia/Shanghai")):%Y-%m-%d %H:%M:%S}',
        f'任务编号：{task.id}',
    ])


def dispatch(event_id, *, adapter=None, evidence=None):
    from app.services.feishu_service import get_feishu_adapter, _safe_error_summary
    with SessionLocal() as db:
        event = db.get(TaskEvent, event_id)
        if not event or event.event_type != 'failed' or event.error_code not in ERROR_CODES:
            return 'not_claimed'
        saved = dict(event.extra_metadata or {})
        if saved.get('notify_status') != 'pending':
            return 'not_claimed'
        attempted = utcnow().isoformat()
        claim = {**saved, 'notify_status': 'sending', 'notify_attempted_at': attempted}
        claimed = db.execute(update(TaskEvent).where(TaskEvent.id == event_id,
            TaskEvent.extra_metadata['notify_status'].as_string() == 'pending')
            .values(extra_metadata=claim))
        db.commit()
        if claimed.rowcount != 1:
            return 'not_claimed'
    # Match the existing Feishu queue: hold the claimed row across delivery,
    # recovery skips live locks; a dead sender becomes unknown, never resent.
    with SessionLocal() as db:
        event = db.scalar(select(TaskEvent).where(TaskEvent.id == event_id).with_for_update())
        saved = dict(event.extra_metadata or {})
        if saved.get('notify_status') != 'sending' or saved.get('notify_attempted_at') != attempted:
            return 'not_claimed'
        status, code, summary = 'succeeded', None, None
        try:
            recipient, message = _context(db, event)
            try:
                (adapter or get_feishu_adapter()).send_text_message(recipient, message)
            except FeishuAdapterError:
                raise
            except Exception as exc:
                raise FeishuAdapterError('FEISHU_NOTIFY_RESULT_UNKNOWN', type(exc).__name__, result_unknown=True) from exc
        except FeishuAdapterError as exc:
            status = 'failed'
            code = 'FEISHU_NOTIFY_RESULT_UNKNOWN' if exc.result_unknown else exc.code
            summary = _safe_error_summary(exc.summary)
        event.extra_metadata = {**saved, 'notify_status': status, 'notify_error_code': code,
            'notify_error_summary': summary, 'notify_completed_at': utcnow().isoformat()}
        db.commit()
        return code or status


def _recover_attempt(event_id, evidence, *, cutoff):
    with SessionLocal() as db:
        event = db.scalar(select(TaskEvent).where(TaskEvent.id == event_id,
            TaskEvent.extra_metadata['notify_status'].as_string() == 'sending',
            TaskEvent.extra_metadata['notify_attempted_at'].as_string() < cutoff)
            .with_for_update(skip_locked=True))
        if event is None:
            return False
        event.extra_metadata = {**event.extra_metadata, 'notify_status': 'failed',
            'notify_error_code': 'FEISHU_NOTIFY_RESULT_UNKNOWN', 'notify_completed_at': utcnow().isoformat()}
        db.commit()
        return True


def recover_once(*, adapter=None, limit=20):
    cutoff = notification_cutoff(utcnow()).isoformat()
    with SessionLocal() as db:
        base = select(TaskEvent.id).where(TaskEvent.event_type == 'failed', TaskEvent.error_code.in_(ERROR_CODES))
        pending = list(db.scalars(base.where(TaskEvent.extra_metadata['notify_status'].as_string() == 'pending')
            .order_by(TaskEvent.created_at, TaskEvent.id).limit(max(1, limit))))
        stale = list(db.scalars(base.where(TaskEvent.extra_metadata['notify_status'].as_string() == 'sending',
            TaskEvent.extra_metadata['notify_attempted_at'].as_string() < cutoff)
            .order_by(TaskEvent.created_at, TaskEvent.id).limit(max(1, limit))))
    identity = lambda event_id: {'task_event_id': event_id}
    recovered, errors = recover_items(stale, lambda eid, ev: _recover_attempt(eid, ev, cutoff=cutoff),
        logger=logger, stage='friend_task_notification_recovery', identity=identity)
    results, send_errors = recover_items(pending, lambda eid, ev: dispatch(eid, adapter=adapter, evidence=ev),
        logger=logger, stage='friend_task_notifications', identity=identity)
    return {'recovered': sum(recovered), 'attempted': sum(r != 'not_claimed' for r in results), 'failed': errors+send_errors}
