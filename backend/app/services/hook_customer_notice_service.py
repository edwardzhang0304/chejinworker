"""Verified customer system notices reuse C3 handoff, never the Worker fault gate."""
from app.contracts.shared_rules import shared_adapter
from sqlalchemy import select
from app.models.c3 import Conversation
from app.models.wechat import MessageEvent
from app.models.base import utcnow
from app.services import c3_service
from app.services.followup_eligibility import followup_block_reason

REASON = 'HOOK_FRIEND_VERIFICATION_REQUIRED'


def apply_unresolved_outgoing_notice(db, binding, checked, receipt, ctx):
    """Keep this customer's incomplete local send outside automatic service."""
    conversation = db.get(Conversation, binding.conversation_id)
    if (conversation is None or conversation.status in {'closed', 'rejected'}
            or not conversation.ai_enabled or followup_block_reason(db, binding.lead_id)):
        return
    applied = set(ctx.get('unresolved_outgoing_notice_keys', []))
    current = {notice_key(row, ctx) for row in checked['unresolved_outgoing_rows']}
    if current <= applied:
        return
    ctx['unresolved_outgoing_notice_keys'] = sorted(applied | current)
    binding.native_context = {**binding.native_context, **ctx, 'active_history_receipt_id': receipt.id}
    reason = shared_adapter('hook_history_rules').OUTGOING_ID_PENDING
    event, _ = c3_service._create_or_reuse_open_handoff(
        db, conversation=conversation, batch_id=None, handoff_reason_code=reason,
        reason_detail='本机存在服务器编号未确认的发出记录，暂停该客户自动回复，请人工核实；不自动补发。',
        trigger_message_event_ids=[], risk_flags=['unresolved_local_send'],
        evidence_refs=['native_history_receipt:' + receipt.id],
        ai_payload={'source': 'hook_customer_notice', 'history_receipt_id': receipt.id,
                    'automatic_resend_allowed': False})
    conversation.status = 'waiting_sales_reply'
    conversation.handoff_reason_code = event.handoff_reason_code
    conversation.handoff_at = event.created_at or utcnow()
    conversation.recall_origin_status = conversation.recall_cycle_id = conversation.next_recall_at = None
    c3_service.cancel_active_batches_for_conversation_change(db, binding.conversation_id, reason=reason)


def apply_callback_gap_notice(db, binding, checked, receipt, ctx):
    """Close a bounded read failure through the existing customer handoff.

    Missing callbacks are never exclusions or successful-send evidence. Reuse
    an open handoff idempotently; a previously closed handoff cannot own a new
    occurrence of the gap.
    """
    missing = set(checked['missing_callback_ids'])
    if not missing:
        return False
    conversation = db.get(Conversation, binding.conversation_id)
    if conversation is None or conversation.status in {'closed', 'rejected'}:
        return False
    applied = set(ctx.get('callback_gap_handoff_ids', []))
    open_events = c3_service.open_handoff_events_for_conversation(db, binding.conversation_id)
    if missing <= applied and any(missing <= set((event.ai_payload or {}).get(
            'callback_gap_boundary_ids', [])) for event in open_events):
        return True
    reason = shared_adapter('hook_history_rules').CALLBACK_PENDING
    event, _ = c3_service._create_or_reuse_open_handoff(
        db, conversation=conversation, batch_id=None, handoff_reason_code=reason,
        reason_detail='收到过消息通知，但有限核对后仍找不到对应记录，已暂停此客户自动回复，请销售处理；其他客户不受影响，原记录保留且不自动补发。',
        trigger_message_event_ids=[], risk_flags=['history_callback_gap'],
        evidence_refs=['native_history_receipt:' + receipt.id],
        ai_payload={'source': 'hook_history_callback_gap', 'history_receipt_id': receipt.id,
                    'missing_native_ids': sorted(missing), 'automatic_resend_allowed': False})
    # Preserve boundaries even when the unified entry reuses an older handoff.
    # A later human reply may close it only after every gap is proven and after
    # all messages already visible when the restriction was raised.
    payload = event.ai_payload or {}
    event.ai_payload = {**payload, 'callback_gap_boundary_ids': sorted(
        set(payload.get('callback_gap_boundary_ids', [])) | missing |
        {r['MsgSvrID'] for r in checked['semantic_rows']})}
    ctx['callback_gap_handoff_ids'] = sorted(applied | missing)
    binding.native_context = dict(ctx)
    conversation.status = 'waiting_sales_reply'
    conversation.handoff_reason_code = event.handoff_reason_code
    conversation.handoff_at = event.created_at or utcnow()
    conversation.recall_origin_status = conversation.recall_cycle_id = conversation.next_recall_at = None
    c3_service.cancel_active_batches_for_conversation_change(db, binding.conversation_id, reason=reason)
    return True


def notice_key(row, ctx):
    identity = (['native', row['MsgSvrID']] if int(row['MsgSvrID']) else
                ['local', row['database'], row['localId'], row['CreateTime'], row['StrContent']])
    return shared_adapter('hook_contract_rules').digest([ctx.get('account_epoch'), identity])


def _order_agrees_with_notice(notice, other, checked, history):
    if (other['database'], other['database_generation']) != (notice['database'], notice['database_generation']):
        return False
    delta = int(other['Sequence']) - int(notice['Sequence'])
    time_delta = int(other['CreateTime']) - int(notice['CreateTime'])
    if history.unnumbered_outgoing(other):
        return checked['ready'] and delta * time_delta > 0
    message_delta = int(other['MsgSequence']) - int(notice['MsgSequence'])
    return delta * message_delta > 0 and delta * time_delta >= 0


def notice_sequence(row, checked):
    """Prove the notice's position against all semantic rows in this scan."""
    sequence = int(row['Sequence'])
    if sequence <= 0 or int(row['MsgSequence']) <= 0:
        return None
    history = shared_adapter('hook_history_rules')
    if all(_order_agrees_with_notice(row, other, checked, history) for other in checked['semantic_rows']):
        return sequence
    return None


def handoff_history_orders(db, binding, checked, ctx):
    """Order evidence only from this validated complete scan, never wall time."""
    history = shared_adapter('hook_history_rules')
    positions = {notice_key(row, ctx): notice_sequence(row, checked) for row in checked['rows']
                 if history.is_friend_verification_required_notice(row)}
    native_positions = {r['MsgSvrID']: int(r['Sequence']) for r in checked['semantic_rows']}
    # A reliable revoke resolves the gap at the revoke's native position, not
    # at zero or at the missing message's guessed timestamp. Earlier human
    # replies must not close a restriction that was resolved only afterwards.
    event_rules = shared_adapter('hook_event_rules')
    for row in checked['rows']:
        body = row['StrContent']
        if row['Type'] in {'10000', '10002'} and isinstance(body, str) and body.lstrip().startswith('<'):
            target = event_rules.revoked(body)
            if target in checked['revoked_native_ids']:
                order = notice_sequence(row, checked)
                previous = native_positions.get(target, 0)
                native_positions[target] = (max(previous, order)
                    if previous is not None and order is not None else None)
    boundaries = {}
    for event in c3_service.open_handoff_events_for_conversation(db, binding.conversation_id):
        if 'contact_identity_unconfirmed' in (event.risk_flags or []):
            # A chat reply cannot establish a new managed identity.
            boundaries[event.id] = None
            continue
        payload = event.ai_payload or {}
        restrictions = []
        if 'callback_gap_boundary_ids' in payload:
            excluded = set(checked['excluded_native_ids'])
            keys = set(payload['callback_gap_boundary_ids']) - excluded
            restrictions.append(max((native_positions[key] for key in keys), default=0)
                if checked['ready'] and all(native_positions.get(key) is not None for key in keys) else None)
        if 'native_friend_verification_notice_keys' in payload:
            keys = payload.get('native_friend_verification_notice_keys') or []
            restrictions.append(max(positions[key] for key in keys)
                if keys and all(positions.get(key) is not None for key in keys) else None)
        if restrictions:
            boundaries[event.id] = max(restrictions) if all(r is not None for r in restrictions) else None
    return boundaries


def apply_friend_verification_notice(db, binding, checked, receipt, ctx):
    notices = checked['friend_verification_notices']
    if not notices:
        return
    conversation = db.get(Conversation, binding.conversation_id)
    if (conversation is None or conversation.status in {'closed', 'rejected'}
            or not conversation.ai_enabled or followup_block_reason(db, binding.lead_id)):
        return
    # Native IDs can be zero on system rows. Use a stable local fallback then;
    # database handles/process generations change on restart, message identity does not.
    applied = set(ctx.get('friend_verification_notice_keys', []))
    # A later verified acceptance or already applied human reply can resolve an
    # old restriction. Re-reading its immutable history must not reopen it.
    history = shared_adapter('hook_history_rules')
    human_ids = {(m.raw_payload or {}).get('native_msg_id') for m in db.scalars(
        select(MessageEvent).where(MessageEvent.binding_id == binding.id,
            MessageEvent.id.in_(ctx.get('actor_applied_message_ids', []))))
        if (m.raw_payload or {}).get('sender_source') == 'human'}
    resolved_rows = [r for r in checked['rows'] if history.is_friend_acceptance_notice(r)]
    resolved_rows.extend(r for r in checked['semantic_rows']
                         if r['Type'] == '1' and r['IsSender'] == '1' and r['MsgSvrID'] in human_ids)
    new = []
    for row in notices:
        key = notice_key(row, ctx)
        if key not in applied:
            applied.add(key)
            sequence = notice_sequence(row, checked)
            if sequence is None or not any(int(r['Sequence']) > sequence
                    and _order_agrees_with_notice(row, r, checked, history) for r in resolved_rows):
                new.append(key)
    ctx['friend_verification_notice_keys'] = sorted(applied)
    binding.native_context = {**binding.native_context, **ctx, 'active_history_receipt_id': receipt.id}
    if not new:
        return
    event, _ = c3_service._create_or_reuse_open_handoff(
        db, conversation=conversation, batch_id=None,
        handoff_reason_code=REASON,
        reason_detail='微信提示需要好友验证，已暂停该客户自动回复；请销售确认好友关系并人工处理。原发送不自动重发。',
        trigger_message_event_ids=[], risk_flags=['friend_verification_required'],
        evidence_refs=['native_history_receipt:' + receipt.id],
        ai_payload={'source': 'hook_customer_notice',
                    'history_receipt_id': receipt.id, 'automatic_resend_allowed': False},
    )
    # The unique open handoff may already represent image/timeout handling.
    # Keep its reason, evidence and notification; add this newer restriction to
    # that same event so an older human reply cannot clear it accidentally.
    event.ai_payload = {**(event.ai_payload or {}),
        'native_friend_verification_notice_keys': list(dict.fromkeys(
            list((event.ai_payload or {}).get('native_friend_verification_notice_keys', [])) + new))}
    event.evidence_refs = list(dict.fromkeys(list(event.evidence_refs or []) + ['native_history_receipt:' + receipt.id]))
    event.risk_flags = list(dict.fromkeys(list(event.risk_flags or []) + ['friend_verification_required']))
    conversation.status = 'waiting_sales_reply'
    conversation.handoff_reason_code = event.handoff_reason_code
    conversation.handoff_at = event.created_at or utcnow()
    conversation.recall_origin_status = conversation.recall_cycle_id = conversation.next_recall_at = None
    # Existing cancellation skips physical sends already in progress. Their
    # original permits/journals and receipt settlement stay fully responsible.
    c3_service.cancel_active_batches_for_conversation_change(db, binding.conversation_id, reason=REASON)
