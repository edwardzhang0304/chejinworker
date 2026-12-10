"""Read-only release readiness: keep compatible queued work, reject execution risk."""
from sqlalchemy import select, text
from app.models.worker import Worker

TERMINAL = {'completed', 'failed', 'cancelled'}
LEASE_FIELDS = ('lease_owner_worker_id', 'lease_owner_client_instance_id', 'lease_expires_at', 'lease_last_renewed_at')

def task_release_blocker(task, *, queued_reply_safe=False):
    if any(task.get(k) is not None for k in LEASE_FIELDS):
        return 'TASK_LEASE_REMAINS'
    if task.get('status') in TERMINAL:
        return None
    if task.get('task_type') == 'chat_reply' and queued_reply_safe:
        if (task.get('status') != 'pending' or task.get('block_code') is not None
                or task.get('deleted_at') is not None):
            return 'TASK_EXECUTING_OR_PAYLOAD_NOT_ACCEPTED'
        fields = ('claimed_at', 'current_step', 'original_task_id', 'completed_at',
                  'failed_at', 'cancelled_at', 'failure_step', 'result_code', 'error_code')
        if (task.get('lease_fencing_token') != 0 or any(task.get(k) is not None for k in fields)
                or task.get('has_execution_event') or task.get('has_evidence')):
            return 'TASK_EXECUTION_HISTORY'
        return None
    if task.get('task_type') != 'add_friend' or task.get('status') not in {'pending', 'blocked'}:
        return 'TASK_EXECUTING_OR_PAYLOAD_NOT_ACCEPTED'
    if task.get('status') == 'pending' and task.get('block_code') is not None:
        return 'TASK_BLOCK_REASON_NOT_ACCEPTED'
    if task.get('status') == 'blocked' and task.get('block_code') != 'SALES_WORKER_NOT_BOUND':
        return 'TASK_BLOCK_REASON_NOT_ACCEPTED'
    if task.get('claimed_at') is not None or task.get('lease_fencing_token') != 0:
        return 'TASK_EXECUTION_HISTORY'
    if any(task.get(k) is not None for k in ('current_step','reply_action_id','original_task_id','completed_at','failed_at','cancelled_at','failure_step','result_code','error_code')):
        return 'TASK_EXECUTION_HISTORY'
    if task.get('has_execution_event') or task.get('has_evidence'):
        return 'TASK_EXECUTION_HISTORY'
    if not task.get('lead_id'):
        return 'TASK_PAYLOAD_INVALID'
    return None


def _worker_stopped(w):
    return (w['run_status'] in {'paused', 'faulted'} and w['running_status'] == 'idle'
        and w['current_task'] is None and not (w['local_lock_summary'] or {}).get('locked')
        and not w['inflight_flow_state'])


def _stopped_native_binding(db, conversation_id, worker_id=None):
    from app.models.wechat import WechatSessionBinding
    bindings = list(db.scalars(select(WechatSessionBinding).where(
        WechatSessionBinding.conversation_id == conversation_id,
        WechatSessionBinding.deleted_at.is_(None)).limit(2)))
    if len(bindings) != 1:
        return False
    binding = bindings[0]
    worker = db.get(Worker, binding.worker_id)
    stopped = bool(binding.native_self_wxid and binding.native_peer_wxid
        and (worker_id is None or binding.worker_id == worker_id)
        and worker and worker.deleted_at is None
        and _worker_stopped({k: getattr(worker, k) for k in ('run_status', 'running_status',
            'current_task', 'local_lock_summary', 'inflight_flow_state')}))
    return binding if stopped else None


def queued_reply_release_safe(db, task):
    """Only a single, never-claimed native reply can survive cutover.

    This reads the original action, batch and ACK facts; it does not cancel or
    manufacture completion. Any partially sent sequence remains a blocker.
    """
    from app.models.c3 import MessageBatch, ReplyAction, SentAck
    if (task.get('task_type') != 'chat_reply' or task.get('status') != 'pending'
            or not task.get('reply_action_id') or not task.get('worker_id')):
        return False
    action = db.get(ReplyAction, task['reply_action_id'])
    if not action or action.segment_index != 1 or action.segment_count != 1:
        return False
    batch = db.get(MessageBatch, action.batch_id)
    if (not batch or batch.deleted_at is not None or batch.status != 'reply_action_created'
            or batch.conversation_id != action.conversation_id or batch.superseded_by_batch_id
            or batch.generation_no != action.generation_no
            or not _stopped_native_binding(db, action.conversation_id, task.get('worker_id'))):
        return False
    other_action = db.scalar(select(ReplyAction.id).where(
        ReplyAction.batch_id == batch.id, ReplyAction.id != action.id).limit(1))
    if (other_action or action.status != 'queued' or not action.current
            or action.deleted_at is not None or action.predecessor_reply_action_id is not None
            or any(getattr(action, k) is not None for k in ('send_token', 'claimed_by_worker_id',
                'claimed_task_id', 'sending_claimed_at', 'sent_at', 'pre_send_fact_checkpoint'))
            or (action.ai_payload or {}).get('native_send_identity')):
        return False
    return not db.scalar(select(SentAck.id).where(SentAck.reply_action_id == action.id).limit(1))



def collecting_batch_release_safe(db, batch):
    """Native generation requires client admission; preserve unstarted input."""
    from app.models.c3 import ReplyAction
    from app.services.c3_service import _new_model_query_snapshot
    binding = _stopped_native_binding(db, batch.conversation_id)
    if not binding:
        return False
    if (batch.deleted_at is not None or batch.status != 'collecting' or not batch.active
            or batch.generation_attempt_count != 0 or batch.generation_capacity_wait_count != 0
            or batch.generation_started_at is not None or batch.generated_at is not None
            or batch.superseded_by_batch_id or batch.retryable or batch.error_code
            or batch.ai_request_snapshot not in ({}, _new_model_query_snapshot(binding))
            or batch.ai_response_snapshot):
        return False
    return not db.scalar(select(ReplyAction.id).where(ReplyAction.batch_id == batch.id).limit(1))


def release_readiness(db):
    workers = db.execute(select(Worker.run_status, Worker.running_status, Worker.current_task, Worker.local_lock_summary, Worker.inflight_flow_state)).mappings().all()
    worker_blockers = sum(not _worker_stopped(w) for w in workers)
    # Ownership reconciliation can unblock never-started work without executing it.
    # Unknown/malformed transitions and all original execution evidence still block.
    tasks = db.execute(text("""select t.*, exists(select 1 from task_events e where e.task_id=t.id and e.event_type not in ('created','blocked')
      and not coalesce((e.event_type='unblocked' and e.from_status='blocked' and e.to_status='pending'
        and e.result_code is null and e.error_code is null and e.current_step is null
        and e.block_code is null), false)) as has_execution_event,
      exists(select 1 from task_evidences e where e.task_id=t.id) as has_evidence from tasks t""")).mappings().all()
    reasons = {}
    preserved = 0
    for row in tasks:
        reason = task_release_blocker(row, queued_reply_safe=queued_reply_release_safe(db, row))
        if reason: reasons[reason] = reasons.get(reason, 0) + 1
        elif row['status'] not in TERMINAL: preserved += 1
    from app.models.c3 import MessageBatch, ReplyAction
    from app.services.reply_settlement_state import unsettled_send_condition
    send_pending = bool(db.scalar(select(ReplyAction.id).where(unsettled_send_condition()).limit(1)))
    preserved_batches = 0
    batch_pending = False
    for batch in db.scalars(select(MessageBatch).where(MessageBatch.active.is_(True),
            MessageBatch.status.in_(('collecting', 'generating', 'retry_wait')))):
        if collecting_batch_release_safe(db, batch):
            preserved_batches += 1
        else:
            batch_pending = True
    pending = send_pending or batch_pending or db.scalar(text("""select exists(
        select 1 from handoff_events where notify_status in ('pending','sending'))"""))
    return {'ready': not worker_blockers and not reasons and not pending, 'worker_blockers':worker_blockers,
            'task_blockers':reasons,'pending_messages_or_send':bool(pending),
            'preserved_queued_tasks':preserved, 'preserved_collecting_batches':preserved_batches}


def assert_release_ready(db):
    result = release_readiness(db)
    if not result['ready']:
        raise RuntimeError('WORKERS_NOT_DRAINED')
    return result
