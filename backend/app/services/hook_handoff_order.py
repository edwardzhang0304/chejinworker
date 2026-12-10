"""Prove an absent customer-media handoff predates an observed human reply."""

from sqlalchemy import select

from app.contracts.shared_rules import shared_adapter
from app.models.hook_native import HookHistoryReceipt
from app.models.wechat import MessageEvent
from app.services.hook_business_time import received_at
from app.services.hook_history_review import needs_review


def _validated_opening(receipt, binding, trigger, reason, history):
    if not receipt or receipt.binding_id != binding.id or receipt.worker_id != binding.worker_id:
        return None
    ctx = binding.native_context or {}
    payload, result = receipt.payload_json, receipt.result_json
    coverage = payload.get('coverage', {})
    if (payload.get('reconciliation') or payload.get('self_wxid') != binding.native_self_wxid
            or payload.get('account_epoch') != ctx.get('account_epoch')
            or payload.get('binding_revision') != binding.authorization_revision
            or coverage.get('native_invite_boundary') != ctx.get('native_invite_boundary')
            or trigger.id not in result.get('message_event_ids', [])):
        return None
    if reason == history.APP_CONTENT_PENDING:
        if result.get('reason_code') != reason or not result.get('content_isolated'):
            return None
    elif result.get('history_ready') is not True:
        return None
    try:
        checked = history.validate_coverage(coverage, binding.native_peer_wxid, int(ctx['history_since_create_time']))
    except (ValueError, TypeError, KeyError):
        return None
    expected_error = reason if reason == history.APP_CONTENT_PENDING else None
    if (checked['reason_code'] != expected_error or checked['missing_callback_ids']
            or checked['unresolved_outgoing_rows']):
        return None
    native_id = trigger.raw_payload['native_msg_id']
    before = next((row for row in checked['semantic_rows'] if row['MsgSvrID'] == native_id), None)
    if not before or before['IsSender'] != '0':
        return None
    if reason == history.APP_CONTENT_PENDING:
        if before['Type'] != '49' or checked['app_messages'].get(native_id, {}).get('kind') != 'unconfirmed':
            return None
    elif before['Type'] != '3':
        return None
    return receipt.id, checked, before


def _retained_history(db, binding, event, trigger, history):
    reason = event.handoff_reason_code
    raw = trigger.raw_payload or {}
    if reason == history.APP_CONTENT_PENDING and (raw.get('native_app_observation') or {}).get('kind') != 'unconfirmed':
        return None
    pinned = event.ai_payload.get('opening_history_receipt_id')
    if pinned:
        return _validated_opening(db.get(HookHistoryReceipt, pinned), binding, trigger, reason, history)

    # History-first imports keep their create capture even when subsequent syncs
    # replace the message's latest observation. Callback-first imports keep a
    # callback UUID instead, so their historical receipts need a scoped lookup.
    scope = (HookHistoryReceipt.worker_id == binding.worker_id, HookHistoryReceipt.binding_id == binding.id)
    first = db.scalar(select(HookHistoryReceipt).where(*scope, HookHistoryReceipt.capture_id == trigger.read_run_id))
    proof = _validated_opening(first, binding, trigger, reason, history)
    if proof is None:
        result = HookHistoryReceipt.result_json
        stmt = select(HookHistoryReceipt.id, result['message_event_ids']).where(*scope)
        if reason == history.APP_CONTENT_PENDING:
            stmt = stmt.where(result['reason_code'].as_string() == reason, result['content_isolated'].as_boolean().is_(True))
        else:
            stmt = stmt.where(result['history_ready'].as_boolean().is_(True))
        # The business clock is the earliest server receipt, including a
        # history capture flushed just before its MessageEvent was inserted.
        if raw.get('business_clock_source') == 'server_receipt_v1' and raw.get('server_received_at'):
            stmt = stmt.where(HookHistoryReceipt.created_at >= received_at(trigger))
        stmt = stmt.order_by(HookHistoryReceipt.created_at, HookHistoryReceipt.id)
        with db.execute(stmt.execution_options(yield_per=32)) as candidates:
            for receipt_id, message_ids in candidates:
                if trigger.id in (message_ids or ()):
                    proof = _validated_opening(db.get(HookHistoryReceipt, receipt_id), binding, trigger, reason, history)
                    if proof:
                        break
    if proof:
        event.ai_payload = {**event.ai_payload, 'opening_history_receipt_id': proof[0]}
    return proof


def _same_history(old_rows, current_rows):
    """A shared numbered message must survive intact, even across restarted handles."""
    numbered = {row['MsgSvrID']: row for row in old_rows if int(row['MsgSequence']) > 0}
    shared = False
    for row in current_rows:
        original = numbered.get(row['MsgSvrID'])
        if original is None:
            continue
        if any(row[key] != value for key, value in original.items() if key != 'database_generation'):
            return False
        shared = True
    return shared


def find_missing_media_sales_proof(db, binding, event, rows, checked):
    """Return (confirmed human sales message, old receipt ID) or no proof.

    The current rows come from the authorized, ordered, actor-checked business
    history. Both receipts must independently prove native message order.
    """
    history = shared_adapter('hook_history_rules')
    reason = event.handoff_reason_code
    media_type = {history.APP_CONTENT_PENDING: 'app_message', 'HOOK_CUSTOMER_IMAGE_HANDOFF': 'image'}.get(reason)
    triggers = event.trigger_message_event_ids or []
    if (not checked['ready'] or event.closed_at or event.batch_id or not media_type
            or event.conversation_id != binding.conversation_id or len(triggers) != 1
            or event.risk_flags != [reason.lower()] or (event.ai_payload or {}).get('source') != 'hook_native_media'
            or event.ai_payload.get('parent_message_event_id') != triggers[0]):
        return None
    applied = set((binding.native_context or {}).get('actor_applied_message_ids', []))
    sales = [message for message in rows if message.id in applied and message.sender_role == 'self'
             and (message.raw_payload or {}).get('sender_source') == 'human']
    if not sales:
        return None
    trigger = db.get(MessageEvent, triggers[0])
    if (not trigger or trigger.binding_id != binding.id or trigger.conversation_id != binding.conversation_id
            or trigger.sender_role != 'customer' or trigger.message_type != media_type or needs_review(trigger)):
        return None
    raw = trigger.raw_payload or {}
    native_id = raw.get('native_msg_id')
    if (raw.get('native_withdrawn') or not native_id or native_id in checked['revoked_native_ids']
            or native_id in checked['excluded_native_ids']
            or any(row['MsgSvrID'] == native_id for row in checked['rows'])):
        return None
    opening = _retained_history(db, binding, event, trigger, history)
    if opening is None:
        return None
    receipt_id, old, before = opening
    if not _same_history(old['semantic_rows'], checked['semantic_rows']):
        return None

    current = {row['MsgSvrID']: row for row in checked['semantic_rows']}
    for message in reversed(sales):
        after = current.get(message.raw_payload['native_msg_id'])
        if not after or after['database'] != before['database'] or after['IsSender'] != '1':
            continue
        if int(after['Sequence']) <= int(before['Sequence']):
            continue
        time_delta = int(after['CreateTime']) - int(before['CreateTime'])
        if history.unnumbered_outgoing(after):
            if time_delta <= 0:
                continue
        elif time_delta < 0 or int(after['MsgSequence']) <= int(before['MsgSequence']):
            continue
        return message, receipt_id
    return None
