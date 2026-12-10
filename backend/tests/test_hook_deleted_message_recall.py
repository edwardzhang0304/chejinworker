"""CJ00E494: deleted local message, settled human reply, simulated recall delivery."""
from datetime import timedelta, timezone
import time

import pytest
from sqlalchemy import select

from app.core.config import get_settings
from app.core.database import SessionLocal
from app.models.c3 import Conversation, HandoffEvent, MessageBatch, ReplyAction, SentAck
from app.models.task import Task
from app.models.wechat import MessageEvent, WechatSessionBinding
from app.services import wechat_service
from chejin_worker_client.hook_formal_runtime import HookFormalRuntime
from test_hook_account_client import identity_client
from test_hook_business_http import clean
from test_hook_customer_refusal_closure import case
from test_hook_formal_runtime import drive_reply
from test_hook_gateway import lab


@pytest.mark.parametrize('scenario,pending_number_sync', [
    ('later_sales', False), ('already_applied', False), ('deleted_image', False),
    ('customer_replied', False), ('earlier_sales', False),
    pytest.param('later_sales', True, id='pending-number-new-handoff'),
    pytest.param('already_applied', True, id='pending-number-existing-handoff'),
    pytest.param('customer_replied', True, id='pending-number-customer-replied'),
])
def test_deleted_app_handoff_recall(case, monkeypatch, scenario, pending_number_sync):
    rt, binding, table = case.rt, case.binding, case.db
    cid = binding['conversation_id']
    # Reproduce the span from Dec 7 17:23:27 through Dec 8 15:58:45 using
    # relative dates so the native after-send scan also uses a valid clock.
    day_one = min(1796635407, int(time.time()) - 24 * 3600)
    since = day_one - 600
    binding['history_since_create_time'] = str(since)
    with SessionLocal() as db:
        bound = db.get(WechatSessionBinding, binding['binding_id'])
        bound.native_context = {**bound.native_context, 'history_since_create_time': str(since)}
        db.commit()
    settings = get_settings()
    monkeypatch.setattr(settings, 'c3_recall_after_hours', 1)
    monkeypatch.setattr(settings, 'c3_recall_quiet_start_hour', 0)
    monkeypatch.setattr(settings, 'c3_recall_quiet_end_hour', 0)

    def add(local_id, offset, kind, sender, content, *, pending=False):
        created = day_one + offset
        numbers = {216: 830830771, 218: 830830779, 219: 830830780, 220: 830830781,
                   244: 830830838, 245: 830830839}
        table.execute('INSERT INTO MSG VALUES(?,?,?,?,?,?,?,?,?,?)',
                      (local_id, '0' if pending else str(8000000000000000000 + local_id), kind, sender, created,
                       created * 1000, 0, numbers.get(local_id, 830830555 + local_id),
                       binding['peer_wxid'], content))

    for i in range(5):
        add(211 + i, -20 + i, 1, int(i % 2 == 0), f'先前的对话 {i}')
    ordinary_image = scenario == 'deleted_image'
    add(216, 0, 3 if ordinary_image else 49, 0, '<msg><img/></msg>' if ordinary_image else '')
    original = rt.sync(binding)
    assert original['reason_code'] == (None if ordinary_image else 'HOOK_APP_CONTENT_UNCONFIRMED')
    with SessionLocal() as db:
        event = db.scalar(select(HandoffEvent).where(HandoffEvent.conversation_id == cid))
        assert event and event.closed_at is None
        assert event.handoff_reason_code == ('HOOK_CUSTOMER_IMAGE_HANDOFF' if ordinary_image
                                             else 'HOOK_APP_CONTENT_UNCONFIRMED')
        event_id = event.id
        original_evidence = list(event.evidence_refs)
    if scenario != 'earlier_sales':
        add(218, 278, 1, 1, '请问你这里近期有时间来店里看看车吗', pending=pending_number_sync)
    if pending_number_sync:
        interim = rt.sync(binding)
        assert not interim['history_ready'] and interim['message_batch'] is None
        assert interim['history_receipt_id'] != original['history_receipt_id']
        with SessionLocal() as db:
            event = db.get(HandoffEvent, event_id)
            trigger = db.get(MessageEvent, event.trigger_message_event_ids[0])
            assert event.closed_at is None
            assert trigger.raw_payload['native_app_observation']['history_receipt_id'] == interim['history_receipt_id']
        table.execute('UPDATE MSG SET MsgSvrID=? WHERE localId=218', ('8000000000000000218',))
    # A local deletion produces no revoke callback and no new semantic row.
    table.execute('DELETE FROM MSG WHERE localId=216')
    if scenario == 'earlier_sales':
        assert rt.sync(binding)['history_ready']
        with SessionLocal() as db:
            assert db.get(HandoffEvent, event_id).closed_at is None
            assert db.scalar(select(MessageBatch.id).where(MessageBatch.trigger_type == 'recall')) is None
        return

    assert rt.sync(binding)['history_ready']
    if scenario in {'later_sales', 'deleted_image'}:
        with SessionLocal() as db:
            assert db.get(HandoffEvent, event_id).status == 'sales_replied'
    add(219, 306, 1, 0, '你预算三五万，你那边有什么合适的车吗')
    add(220, 321, 1, 1, '有的，我们现有车源很多的')
    assert rt.sync(binding)['history_ready']
    case.server.catalog_entries[0]['dbhandle'] = 'reopened-database-handle'
    add(244, 81318, 1, 1, '老板，最近有空吗？有空来店里面看看车啊')
    assert rt.sync(binding)['history_ready']
    with SessionLocal() as db:
        conv = db.get(Conversation, cid)
        due = conv.next_recall_at.replace(tzinfo=timezone.utc)
        outgoing = db.get(MessageEvent, conv.reply_ownership['last_message_id'])
        assert outgoing.content == '老板，最近有空吗？有空来店里面看看车啊'
        assert due == conv.last_sales_reply_at.replace(tzinfo=timezone.utc) + timedelta(hours=1)
        if scenario in {'already_applied', 'customer_replied'}:
            # Persist the state left by the deployed version: verified sales events
            # already applied, latest due time correct, original handoff still open.
            event = db.get(HandoffEvent, event_id)
            event.closed_at = None
            event.status = 'created'
            event.evidence_refs = original_evidence
            # Old handoffs pre-date the durable receipt reference.
            legacy_payload = dict(event.ai_payload)
            legacy_payload.pop('opening_history_receipt_id', None)
            event.ai_payload = legacy_payload
            conv.status = 'waiting_sales_reply'
            conv.handoff_reason_code = event.handoff_reason_code
            db.commit()
    rt = HookFormalRuntime(rt.client, rt.credentials, rt.gateway, rt.prepared, rt.private_root)
    if scenario == 'customer_replied':
        add(245, 81350, 1, 0, '最近暂时不方便到店')
    elif scenario != 'already_applied':
        monkeypatch.setattr(wechat_service, 'utcnow', lambda: due - timedelta(milliseconds=1))
        assert rt.sync(binding)['message_batch'] is None
        with SessionLocal() as db:
            assert db.get(Conversation, cid).next_recall_at.replace(tzinfo=timezone.utc) == due
    monkeypatch.setattr(wechat_service, 'utcnow', lambda: due + timedelta(milliseconds=1))
    checked = rt.sync(binding)
    assert checked['history_ready']
    with SessionLocal() as db:
        closed = db.get(HandoffEvent, event_id)
        assert closed.closed_at is not None
        if pending_number_sync:
            assert f"native_history_receipt:{original['history_receipt_id']}" in closed.evidence_refs
            assert f"native_history_receipt:{interim['history_receipt_id']}" not in closed.evidence_refs
        if scenario == 'customer_replied':
            assert checked['message_batch'] is None
            assert db.get(Conversation, cid).next_recall_at is None
            assert db.scalar(select(MessageBatch.id).where(MessageBatch.trigger_type == 'recall')) is None
            assert not [r for r in case.server.requests if r[0] == '/SendTextMsg']
            return
    bid = checked['message_batch']['batch_id']
    sends = []

    def send(path):
        case.server.raw_override = None
        if path == '/SendTextMsg':
            text = case.server.requests[-1][1]['msg']
            sends.append(text)
            add(245, int(time.time()) - day_one, 1, 1, text)
            case.server.raw_override = b'{"SendTextMsg":"1"}'

    case.server.on_request = send
    sent = drive_reply(rt, binding, bid)
    assert len(sent['sends']) == 1 and sent['sends'][0]['local_send_observed']
    rt = HookFormalRuntime(rt.client, rt.credentials, rt.gateway, rt.prepared, rt.private_root)
    assert rt.sync(binding)['message_batch'] is None
    assert not drive_reply(rt, binding, bid)['sends']
    assert rt.sync(binding)['message_batch'] is None
    assert sum(request[0] == '/SendTextMsg' for request in case.server.requests) == 1
    with SessionLocal() as db:
        assert list(db.scalars(select(MessageBatch.id).where(MessageBatch.trigger_type == 'recall'))) == [bid]
        action = db.scalars(select(ReplyAction).where(ReplyAction.batch_id == bid)).one()
        ack = db.scalars(select(SentAck).where(SentAck.reply_action_id == action.id)).one()
        echoed = db.scalars(select(MessageEvent).where(MessageEvent.content == action.reply_text)).one()
        assert sends == [action.reply_text] and echoed.raw_payload['ai_reply_action_id'] == action.id
        assert action.status == ack.send_result == 'sent'
        assert db.get(Task, action.claimed_task_id).status == 'completed'
        assert db.get(Conversation, cid).recall_count == 1
