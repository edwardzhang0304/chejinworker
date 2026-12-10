"""Server receipt clocks for Hook business timers, separate from native order.

Raw receipts, native CreateTime and send acknowledgements remain immutable.
Only derived conversation summaries are rebuilt during compatibility recovery.
"""
from datetime import datetime, timezone, timedelta
from sqlalchemy import func, select
from sqlalchemy.orm import load_only
from app.models.hook_native import HookNativeReceipt, HookHistoryReceipt
from app.models.wechat import MessageEvent, WechatSessionBinding
from app.models.c3 import Conversation, ReplyAction, SentAck, HumanReplyReminder


CLOCK_PAGE_SIZE = 64


def aware(value):
    if isinstance(value, str):
        value = datetime.fromisoformat(value)
    return value.replace(tzinfo=timezone.utc) if value and value.tzinfo is None else value


def received_at(message):
    raw = message.raw_payload or {}
    return aware(raw.get('server_received_at') or message.ingested_at)


def stamp_receipt(message, receipt):
    return _stamp_time(message, receipt.created_at)


def _stamp_time(message, created_at):
    at = min(received_at(message), aware(created_at))
    raw = message.raw_payload or {}
    if raw.get('server_received_at') != at.isoformat() or raw.get('business_clock_source') != 'server_receipt_v1':
        message.raw_payload = {**raw, 'server_received_at': at.isoformat(),
                               'business_clock_source': 'server_receipt_v1'}
    return at


def _restore_history_times(db, binding_id):
    # One server-side cursor also gives the receipt scan a single snapshot.
    stmt = select(HookHistoryReceipt.created_at, HookHistoryReceipt.result_json['message_event_ids']).where(
        HookHistoryReceipt.binding_id == binding_id).execution_options(yield_per=CLOCK_PAGE_SIZE)
    with db.execute(stmt) as rows:
        for page in rows.partitions(CLOCK_PAGE_SIZE):
            first = {}
            for created_at, ids in page:
                for mid in ids or ():
                    first[mid] = min(first.get(mid, created_at), created_at)
            mids = list(first)
            for offset in range(0, len(mids), CLOCK_PAGE_SIZE):
                chunk = mids[offset:offset + CLOCK_PAGE_SIZE]
                for message in db.scalars(select(MessageEvent).options(load_only(
                        MessageEvent.raw_payload, MessageEvent.ingested_at)).where(
                        MessageEvent.binding_id == binding_id, MessageEvent.id.in_(chunk))):
                    _stamp_time(message, first[message.id])
                db.flush()


def _message_times(db, binding, applied):
    from app.services.hook_history_review import needs_review
    projections = dict.fromkeys(('last_inbound_at', 'last_sales_reply_at',
                                 'sales_first_reply_at', 'last_outbound_at'))
    stmt = select(MessageEvent).options(load_only(MessageEvent.ingested_at, MessageEvent.raw_payload,
        MessageEvent.sender_role, MessageEvent.evidence)).where(MessageEvent.binding_id == binding.id)
    with db.scalars(stmt.execution_options(yield_per=CLOCK_PAGE_SIZE)) as rows:
        for page in rows.partitions(CLOCK_PAGE_SIZE):
            native_ids = {(m.evidence or {}).get('native_receipt_id') for m in page} - {None}
            times = dict(db.execute(select(HookNativeReceipt.id, HookNativeReceipt.created_at).where(
                HookNativeReceipt.binding_id == binding.id, HookNativeReceipt.id.in_(native_ids))).all()) if native_ids else {}
            for message in page:
                native = times.get((message.evidence or {}).get('native_receipt_id'))
                at = _stamp_time(message, native) if native else received_at(message)
                if message.id not in applied or needs_review(message):
                    continue
                if message.sender_role == 'customer':
                    projections['last_inbound_at'] = max(projections['last_inbound_at'] or at, at)
                if (message.raw_payload or {}).get('sender_source') in {'human','human_confirmed','sales'}:
                    projections['last_sales_reply_at'] = max(projections['last_sales_reply_at'] or at, at)
                    projections['sales_first_reply_at'] = min(projections['sales_first_reply_at'] or at, at)
                if message.sender_role in {'self','sales','sales_candidate'}:
                    projections['last_outbound_at'] = max(projections['last_outbound_at'] or at, at)
            db.flush()
    return projections


def restore_business_clock(db, binding, conversation, ctx=None):
    """One-time projection repair from original server facts, never replay actions."""
    ctx = dict(binding.native_context or {}) if ctx is None else ctx
    if not binding.native_self_wxid or (ctx.get('business_clock_version') == 1
            and not ctx.get('business_clock_missing_sources')):
        return
    # Callers may have pending evidence in this transaction (autoflush is off).
    db.flush()
    _restore_history_times(db, binding.id)
    old = {key: aware(getattr(conversation, key)).isoformat() if getattr(conversation, key) else None
           for key in ('last_inbound_at','last_outbound_at','last_sales_reply_at','last_ai_reply_at','sales_first_reply_at','next_recall_at')}
    projections = _message_times(db, binding, set(ctx.get('actor_applied_message_ids', ())))
    ai = aware(db.scalar(select(func.max(SentAck.created_at)).select_from(ReplyAction)
        .join(SentAck, SentAck.reply_action_id == ReplyAction.id)
        .where(ReplyAction.conversation_id == binding.conversation_id, SentAck.send_result == 'sent')))
    projections['last_ai_reply_at'] = ai
    if ai:
        projections['last_outbound_at'] = max(ai, projections['last_outbound_at'] or ai)
    # Retain unsupported old summaries as evidence, but never use them to run
    # a timer. Later verified history may supply the missing source facts.
    prior = ctx.get('previous_business_clock_summary', old)
    missing = [key for key, facts in projections.items() if prior.get(key) and not facts]
    for key, value in projections.items():
        setattr(conversation, key, value)
    # Preserve the round identity, sent notifications, retry attempts and owner.
    reminder = db.scalar(select(HumanReplyReminder).where(HumanReplyReminder.conversation_id == binding.conversation_id,
        HumanReplyReminder.closed_at.is_(None)))
    if reminder:
        first = db.scalar(select(MessageEvent).options(load_only(MessageEvent.raw_payload, MessageEvent.ingested_at))
            .where(MessageEvent.binding_id == binding.id, MessageEvent.id == reminder.first_message_id))
        if first is None:
            missing.append('reminder_first_message')
        elif reminder.status in {'pending','failed'}:
            start = received_at(first)
            reminder.started_at = start
            due = start + timedelta(hours=1)
            reminder.next_attempt_at = max(due, aware(reminder.next_attempt_at)) if reminder.attempt_count else due
    if conversation.next_recall_at is not None:
        from app.core.config import get_settings
        last = max(filter(None, (projections['last_sales_reply_at'], ai)), default=None)
        conversation.next_recall_at = last + timedelta(hours=get_settings().c3_recall_after_hours) if last else None
    ctx['business_clock_version'] = 1
    ctx.setdefault('previous_business_clock_summary', old)
    ctx['business_clock_missing_sources'] = missing
    binding.native_context = dict(ctx)


def timers_ready(binding):
    ctx = binding.native_context or {}
    return not binding.native_self_wxid or (ctx.get('business_clock_version') == 1
        and not ctx.get('business_clock_missing_sources'))


def _locked_clock_binding(db, binding_id, evidence):
    from app.services.followup_eligibility import lock_leads
    hint = db.get(WechatSessionBinding, binding_id, populate_existing=True)
    if hint is None:
        return None
    evidence.update(conversation_id=hint.conversation_id)
    lock_leads(db, [hint.lead_id] if hint.lead_id else [])
    return db.scalar(select(WechatSessionBinding).where(WechatSessionBinding.id == binding_id)
        .with_for_update(skip_locked=True).execution_options(populate_existing=True))


def _restore_binding_clock(item, evidence):
    binding_id, expected_claim = item
    import uuid
    from app.core.database import SessionLocal
    from app.models.base import utcnow
    with SessionLocal() as db:
        binding = _locked_clock_binding(db, binding_id, evidence)
        if (binding is None or (binding.native_context or {}).get('business_clock_version') == 1
                or (binding.native_context or {}).get('business_clock_repair_claim') != expected_claim):
            return False
        claim = str(uuid.uuid4())
        # Persist only scheduling metadata before repairing. A rollback/crash must
        # not let the same failing prefix monopolize every bounded recovery pass.
        binding.native_context = {**(binding.native_context or {}),
            'business_clock_repair_checked_at': utcnow().isoformat(),
            'business_clock_repair_claim': claim}
        db.commit()
        binding = _locked_clock_binding(db, binding_id, evidence)
        if (binding is None or (binding.native_context or {}).get('business_clock_version') == 1
                or (binding.native_context or {}).get('business_clock_repair_claim') != claim):
            return False
        conv = db.scalar(select(Conversation).where(
            Conversation.conversation_id == binding.conversation_id).with_for_update())
        if conv is None:
            return False
        restore_business_clock(db, binding, conv)
        db.commit()
        return timers_ready(binding)


def restore_pending_clocks(*, limit=20):
    """Bounded discovery; each binding owns an isolated recovery transaction."""
    import logging
    from app.core.database import SessionLocal
    from app.services.recovery_logging import recover_items
    with SessionLocal() as db:
        items = list(db.execute(select(WechatSessionBinding.id,
            WechatSessionBinding.native_context['business_clock_repair_claim'].as_string()).where(
            WechatSessionBinding.native_self_wxid.is_not(None),
            WechatSessionBinding.native_context['business_clock_version'].as_integer().is_distinct_from(1))
            .order_by(WechatSessionBinding.native_context['business_clock_repair_checked_at'].as_string().asc().nullsfirst(),
                      WechatSessionBinding.id).limit(limit)))
    results, errors = recover_items(items, _restore_binding_clock,
        logger=logging.getLogger(__name__), stage='hook_business_clock_repair',
        identity=lambda item: {'binding_id': item[0]})
    return {'examined': len(items), 'recovered': sum(results), 'failed': errors}
