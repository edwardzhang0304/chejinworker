"""Resume old conversations only after an authenticated, same-account reinstall."""
from datetime import timezone

from sqlalchemy import select

from app.contracts.shared_rules import shared_adapter
from app.errors import AppError
from app.models.audit import OperationLog
from app.models.hook_installation import HookRdvReset
from app.models.hook_native import HookHistoryReceipt, HookNativeReceipt
from app.models.wechat import WechatSessionBinding
from app.services import c3_service


def _utc(value):
    return value if value.tzinfo else value.replace(tzinfo=timezone.utc)


def history_challenge(db, worker, bindings):
    # record_reset preserves the old installation, including resets before this
    # feature shipped. A process restart alone must never replace a bookmark.
    reset = db.get(HookRdvReset, worker.id)
    if (not reset or reset.old_self_wxid != worker.hook_self_wxid
            or reset.client_instance_id == worker.client_instance_id
            or not worker.bound_at or _utc(worker.bound_at) < _utc(reset.created_at)):
        return None
    candidates = []
    for binding in bindings:
        ctx = binding.native_context or {}
        if (binding.sales_id == worker.hook_sales_id and ctx.get('business_enabled')
                and ctx.get('account_epoch') == worker.hook_account_epoch
                and _utc(binding.created_at) < _utc(reset.created_at)
                and ctx.get('reinstall_checked') != reset.application_id):
            candidates.append(binding)
    if not candidates or worker.run_status != 'running':
        return None
    decision = db.scalar(select(OperationLog).where(
        OperationLog.target_id == worker.id, OperationLog.target_type == 'worker',
        OperationLog.event_type.in_(['worker_binding_reset', 'worker_binding_recovery_selected'])
    ).order_by(OperationLog.created_at.desc()).limit(1))
    if not decision or (decision.extra_metadata or {}).get('mode') != 'same_account':
        return None
    cutoff = str(int(_utc(reset.created_at).timestamp()))
    return {'reset_id': reset.application_id, 'since': cutoff,
            'binding_ids': [binding.id for binding in candidates]}


def preserve_verified_callbacks(db, binding, ctx, reset_at):
    from app.services.hook_history_service import covered_callback_ids

    # A successful regular capture covered every callback accepted at that point.
    # An incomplete later capture must not displace that proof.
    proof = db.scalar(select(HookHistoryReceipt).where(
        HookHistoryReceipt.worker_id == binding.worker_id,
        HookHistoryReceipt.binding_id == binding.id,
        HookHistoryReceipt.created_at < reset_at,
        HookHistoryReceipt.payload_json['account_epoch'].as_string() == ctx['account_epoch'],
        HookHistoryReceipt.payload_json['self_wxid'].as_string() == binding.native_self_wxid,
        HookHistoryReceipt.payload_json['reconciliation']['reply_action_id'].as_string().is_(None),
        HookHistoryReceipt.result_json['history_ready'].as_boolean().is_(True),
    ).order_by(HookHistoryReceipt.created_at.desc(), HookHistoryReceipt.id.desc()).limit(1))
    if proof is None:
        return
    try:
        checked = shared_adapter('hook_history_rules').validate_coverage(
            proof.payload_json['coverage'], binding.native_peer_wxid, int(ctx['history_since_create_time']))
    except (KeyError, TypeError, ValueError):
        return  # Unverifiable prior records remain in the normal reconciliation path.
    if not checked['ready']:
        return
    verified_ids = covered_callback_ids(checked)
    archived = dict(ctx.get('reinstall_verified_callbacks', {}))
    for native in db.scalars(select(HookNativeReceipt).where(
            HookNativeReceipt.binding_id == binding.id, HookNativeReceipt.worker_id == binding.worker_id,
            HookNativeReceipt.account_epoch == ctx['account_epoch'], HookNativeReceipt.self_wxid == binding.native_self_wxid,
            HookNativeReceipt.created_at < reset_at, HookNativeReceipt.dispatch_status == 'facts_stored')):
        matched = {item['native_msg_id'] for item in native.payload_json['messages']} & verified_ids
        if matched:
            archived[native.event_uuid] = sorted(matched.union(archived.get(native.event_uuid, ())))
    if archived:
        ctx['reinstall_verified_callbacks'] = archived


def finish_history_check(db, authenticated, instance, report):
    from app.schemas.hook_business import HookWorkRequest
    from app.services.hook_work_service import inventory
    # Same account, origin and listening authorization as normal dispatch. Its
    # Worker row lock also serializes reset selection and duplicate reports.
    request = HookWorkRequest(**report.model_dump(include={'self_wxid','account_epoch','process_generation'}))
    challenge = inventory(db, authenticated, instance, request).get('reinstall_history_check')
    if not challenge:
        return  # Already applied, or the original installation no longer owns this work.
    if report.reset_id != challenge['reset_id'] or report.since != challenge['since']:
        raise AppError('HOOK_REINSTALL_CHECK_STALE', '重装记录已变化，请重新核对', 409)
    first, second = report.samples
    if first != second or set(first) != set(challenge['binding_ids']):
        raise AppError('HOOK_REINSTALL_CHECK_UNCONFIRMED', '两次读取的微信记录不一致', 409)
    bindings = db.scalars(select(WechatSessionBinding).where(WechatSessionBinding.id.in_(first))
                          .order_by(WechatSessionBinding.id).with_for_update().execution_options(populate_existing=True))
    reset_at = db.get(HookRdvReset, authenticated.id).created_at
    for binding in bindings:
        ctx = dict(binding.native_context)
        ctx['reinstall_checked'] = report.reset_id
        state = first[binding.id]
        ctx['reinstall_history_partial'] = state == 'partial'
        if state == 'partial':
            ctx.update(history_ready=False, actors_ready=False)
        if state == 'missing':
            # Keep the immutable invitation and original send/settlement receipts.
            preserve_verified_callbacks(db, binding, ctx, reset_at)
            ctx.pop('native_invite_boundary', None)
            ctx.update(reinstalled_history_since=report.since, history_since_create_time=report.since,
                       history_ready=False, actors_ready=False, active_history_receipt_id=None,
                       actor_history_receipt_id=None, history_state_digest=None, history_message_event_ids=[],
                       previous_history_message_ids=[], actor_applied_message_ids=[])
            c3_service.cancel_active_batches_for_conversation_change(
                db, binding.conversation_id, reason='重装后从新收到的客户消息继续接待')
        binding.native_context = ctx
    db.flush()
