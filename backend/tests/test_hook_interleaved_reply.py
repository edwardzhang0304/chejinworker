"""Interleaved native inputs: real HTTP/SQLite/Worker; synthetic Hook and AI text.

No external model, WeChat or Feishu. Verify routing/receipts, not model semantics.
"""
import json
import time
from datetime import datetime

import pytest
from sqlalchemy import select
from conftest import authenticated_admin_dependency
from test_hook_customer_refusal_closure import (
    case, clean, identity_client, lab, provider_success, restart_dispatch,
    HookFormalClient, ApiError,
)
from app.core.database import SessionLocal
from app.models.c3 import MessageBatch, ReplyAction, SentAck, HandoffEvent
from app.models.task import Task
from app.models.wechat import MessageEvent
from app.services import c3_service
from app.services.ai_adapter import AIEngineDecision
from chejin_worker_client.hook_inbox import NativeInbox

PARTS = ['可以先结合通勤需求挑选车辆，具体资料需要逐台核对。' * 3,
         '实际油耗和停车尺寸还需按实车核实，我们不会提前作保证。' * 3]
ANSWER = '收到您的新问题，我们会结合车辆资料继续核实并说明已知情况。'


class ControlledReply:
    parts = ['您好，可以告诉我您的购车需求。']

    def __init__(self):
        self.inputs = []

    def generate_reply_decision(self, **kwargs):
        self.inputs.append(kwargs['message_batch'])
        return AIEngineDecision(decision='send_reply', reply_text=' '.join(self.parts),
            guard_result='pass', raw_payload={'omniauto_brain_result': {
                'brain_plan': {'reply_segments': self.parts}}})


@pytest.fixture
def conversation(monkeypatch, request):
    model = ControlledReply()
    monkeypatch.setattr(c3_service, 'get_ai_engine_adapter', lambda: model)
    c = request.getfixturevalue('case')
    c.model = model
    time.sleep(1.05)
    provider_success(c)
    assert c.rt.reply_once(c.binding, c.data, history=c.history)['status'] == 'sent'
    append_customer(c, '我想买一台二手车上下班代步')
    append_customer(c, '我预算的话5~8万')
    c.history = c.rt.sync(c.binding)
    count = getattr(request, 'param', 2)
    c.model.parts = PARTS + (['还可以进一步核实使用情况，随后再确认看车安排。' * 3] if count == 3 else [])
    c.data = generate(c, c.history['message_batch']['batch_id'])
    assert c.data['reply_action']['segment_count'] == count
    assert c.rt.reply_once(c.binding, c.data, history=c.history)['status'] == 'sent'
    return c


def append_customer(c, text, *, callback=False):
    i = c.db.execute('SELECT COALESCE(MAX(localId),0)+1 FROM MSG').fetchone()[0]
    at = int(time.time())
    mid = str(9100000000000000000 + i)
    c.db.execute('INSERT INTO MSG VALUES(?,?,?,?,?,?,?,?,?,?)',
        (i, mid, 1, 0, at, at*1000+i, 1, i, c.binding['peer_wxid'], text))
    if callback:
        raw = json.dumps({'ServerPort':str(c.rt.scope.hook_api_port),
            'selfwxid':c.rt.scope.self_wxid, 'sendorrecv':'2', 'msgnumber':'1',
            'msglist':[{'msgsvrid':mid, 'msgtype':'1', 'fromtype':'1',
                'fromid':c.binding['peer_wxid'], 'toid':c.rt.scope.self_wxid,
                'msg':text, 'time':datetime.fromtimestamp(at).strftime('%Y-%m-%d %H:%M:%S')}]}).encode()
        inbox = NativeInbox(max_body_bytes=65536, max_inbox_bytes=1048576)
        inbox.persist(raw, c.rt.scope)
        inbox.persist(raw, c.rt.scope)  # repeated callback must not create new work
    return mid


def generate(c, bid):
    with SessionLocal() as db:
        c3_service.generate_for_batch(db, batch_id=bid, native_client_admitted=True)
        db.commit()
    return {**c.rt.batch_view(bid), 'batch_id':bid}


def finish_new_turn(c, questions):
    provider_success(c)
    scans = [c.rt.sync(c.binding) for _ in range(3)]
    assert all(s['history_ready'] and s['message_batch'] for s in scans), scans
    bids = {s['message_batch']['batch_id'] for s in scans}
    assert len(bids) == 1
    bid = bids.pop()
    with SessionLocal() as db:
        qids = {m.id for m in db.scalars(select(MessageEvent).where(MessageEvent.content.in_(questions)))}
        assert len(qids) == len(questions)
        batch = db.get(MessageBatch, bid)
        assert set(batch.message_event_ids) == qids
        assert len([b for b in db.scalars(select(MessageBatch)) if qids.intersection(b.message_event_ids)]) == 1
    if c.rt.active_flow_id:
        recover_original_flow(c)
    c.model.parts = [ANSWER]
    data = generate(c, bid)
    requests = [entry for entry in c.model.inputs if entry['id'] == bid]
    assert len(requests) == 1
    assert [message['content'] for message in requests[0]['messages']] == questions
    assert c.rt.reply_once(c.binding, data, history=scans[-1])['status'] == 'sent'
    for _ in range(3):
        scan = c.rt.sync(c.binding)
        assert scan['history_ready'] and scan['message_batch'] is None, scan
    assert [row[1]['msg'] for row in c.server.requests if row[0] == '/SendTextMsg'].count(ANSWER) == 1
    with SessionLocal() as db:
        actions = list(db.scalars(select(ReplyAction).where(ReplyAction.batch_id == bid)))
        assert len(actions) == 1 and actions[0].status == 'sent'
        assert db.get(Task, actions[0].claimed_task_id).status == 'completed'
        assert len(list(db.scalars(select(SentAck).where(SentAck.reply_action_id == actions[0].id)))) == 1
        assert not list(db.scalars(select(HandoffEvent).where(HandoffEvent.closed_at.is_(None))))
    assert c.rt.active_flow_id is None
    return bid


@pytest.mark.parametrize('conversation', [2, 3], indirect=True)
@pytest.mark.parametrize('questions', [
    ['帮我介绍一下那台捷豹的车况'],
    ['第二台有事故吗？'],
    ['先别推荐了，我想问能不能贷款'],
    ['预算改成四万以内'],
    ['那台捷豹哪年上牌的？', '公里数多少？'],
])
def test_inflight_old_tail_does_not_cover_new_input(conversation, questions):
    c = conversation
    history = c.rt.sync(c.binding)
    second = {**c.rt.batch_view(c.data['batch_id']), 'batch_id':c.data['batch_id']}
    original = c.server.on_request
    def provider(path):
        if path == '/SendTextMsg':
            for question in questions:
                append_customer(c, question, callback=True)
        original(path)
    c.server.on_request = provider
    assert c.rt.reply_once(c.binding, second, history=history)['status'] == 'sent'
    finish_new_turn(c, questions)
    sent = [row[1]['msg'] for row in c.server.requests if row[0] == '/SendTextMsg']
    assert sent == ['您好，可以告诉我您的购车需求。', *PARTS, ANSWER]


@pytest.mark.parametrize('placement', ['before_next_send', 'after_last_send'])
def test_adjacent_interruption_boundaries(conversation, placement):
    c = conversation
    question = '帮我介绍一下那台捷豹的车况'
    history = c.rt.sync(c.binding)
    second = {**c.rt.batch_view(c.data['batch_id']), 'batch_id':c.data['batch_id']}
    if placement == 'before_next_send':
        append_customer(c, question, callback=True)
    result = c.rt.reply_once(c.binding, second, history=history)
    assert result['status'] == ('not_triggered' if placement == 'before_next_send' else 'sent')
    if placement == 'after_last_send':
        append_customer(c, question, callback=True)
    finish_new_turn(c, [question])
    assert sum(row[0] == '/SendTextMsg' for row in c.server.requests) == (3 if placement == 'before_next_send' else 4)


@pytest.mark.parametrize('loss', ['request', 'response', 'finish'])
def test_interleaved_input_survives_send_receipt_loss_and_restart(conversation, monkeypatch, loss):
    c = conversation
    question = '帮我介绍一下那台捷豹的车况'
    history = c.rt.sync(c.binding)
    second = {**c.rt.batch_view(c.data['batch_id']), 'batch_id':c.data['batch_id']}
    original_provider = c.server.on_request
    def provider(path):
        if path == '/SendTextMsg':
            append_customer(c, question, callback=True)
        original_provider(path)
    c.server.on_request = provider
    original_call = HookFormalClient.call
    lost = False
    def call(client, credentials, method, path, body=None, **kwargs):
        nonlocal lost
        target = '/inflight-flow/finish' if loss == 'finish' else '/settle'
        fail = path.endswith(target) and not lost
        if fail and loss == 'request':
            lost = True
            raise ApiError('HOOK_BACKEND_NETWORK_FAILED', 'synthetic receipt request loss', 0)
        result = original_call(client, credentials, method, path, body, **kwargs)
        if fail:
            lost = True
            raise ApiError('HOOK_BACKEND_NETWORK_FAILED', 'synthetic receipt response loss', 0)
        return result
    with monkeypatch.context() as patch:
        patch.setattr(HookFormalClient, 'call', call)
        with pytest.raises(ApiError, match='synthetic receipt'):
            c.rt.reply_once(c.binding, second, history=history)
    assert lost
    provider_success(c)
    recover_original_flow(c)
    finish_new_turn(c, [question])
    assert [row[1]['msg'] for row in c.server.requests if row[0] == '/SendTextMsg'] == [
        '您好，可以告诉我您的购车需求。', *PARTS, ANSWER]


def recover_original_flow(c):
    restart_dispatch(c)  # formal dispatcher closes persisted original work
    # Recovery fixture models a paused UI; fresh runtime uses the unchanged
    # backend run status and persisted records for normal work admission.
    old = c.rt
    c.rt = type(old)(old.client, old.credentials, old.gateway, old.prepared,
        old.private_root, wait=lambda _:None)


def test_old_rule_loses_input_and_fix_recovers_same_saved_history(conversation, monkeypatch):
    from app.services import hook_history_service
    c = conversation
    question = '帮我介绍一下那台捷豹的车况'
    history = c.rt.sync(c.binding)
    second = {**c.rt.batch_view(c.data['batch_id']), 'batch_id':c.data['batch_id']}
    original = c.server.on_request
    def provider(path):
        if path == '/SendTextMsg':
            append_customer(c, question, callback=True)
        original(path)
    c.server.on_request = provider
    def old_rule(db, binding, rows):
        last_self = max((i for i, m in enumerate(rows) if m.sender_role == 'self'), default=-1)
        return [m for m in rows[last_self+1:] if m.sender_role == 'customer']
    with monkeypatch.context() as patch:
        patch.setattr(hook_history_service, 'pending_customer_messages', old_rule)
        assert c.rt.reply_once(c.binding, second, history=history)['status'] == 'sent'
        for _ in range(3):
            scan = c.rt.sync(c.binding)
            assert scan['history_ready'] and scan['message_batch'] is None
        with SessionLocal() as db:
            q = db.scalar(select(MessageEvent).where(MessageEvent.content == question))
            assert q is not None
            assert not any(q.id in b.message_event_ids for b in db.scalars(select(MessageBatch)))
    # No data reset or re-injection: the fixed rule admits the very same input.
    finish_new_turn(c, [question])


@pytest.mark.parametrize('handling', ['image_handoff', 'human_takeover'])
def test_interleaved_media_and_human_handling_are_preserved(conversation, handling):
    c = conversation
    question = '这张图帮我看一下' if handling == 'image_handoff' else '那台捷豹的车况怎么样'
    history = c.rt.sync(c.binding)
    second = {**c.rt.batch_view(c.data['batch_id']), 'batch_id':c.data['batch_id']}
    original = c.server.on_request
    def provider(path):
        if path == '/SendTextMsg':
            mid = append_customer(c, question)
            if handling == 'image_handoff':
                c.db.execute('UPDATE MSG SET Type=3,StrContent=? WHERE MsgSvrID=?',
                    ('<msg><img md5="synthetic"/></msg>', mid))
        original(path)
    c.server.on_request = provider
    assert c.rt.reply_once(c.binding, second, history=history)['status'] == 'sent'
    if handling == 'human_takeover':
        mid = append_customer(c, '我是销售，这个问题我来处理。')
        c.db.execute('UPDATE MSG SET IsSender=1 WHERE MsgSvrID=?', (mid,))
    for _ in range(3):
        scan = c.rt.sync(c.binding)
        assert scan['history_ready'] and scan['message_batch'] is None
    with SessionLocal() as db:
        from app.models.c3 import Conversation
        conv = db.get(Conversation, c.binding['conversation_id'])
        assert conv.reply_ownership['owner'] == 'human'
        handoffs = list(db.scalars(select(HandoffEvent)))
        assert len(handoffs) == (1 if handling == 'image_handoff' else 0)
    assert sum(row[0] == '/SendTextMsg' for row in c.server.requests) == 3
