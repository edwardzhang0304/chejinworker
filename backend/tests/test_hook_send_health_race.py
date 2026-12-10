"""Send/health concurrency through backend, history, receipt and next reply.

Real loopback HTTP/SQLite and Worker runtime; synthetic model and Hook only.
"""
from concurrent.futures import ThreadPoolExecutor
from threading import Event
import time

import pytest
from sqlalchemy import select
from conftest import authenticated_admin_dependency
from test_hook_customer_refusal_closure import case, clean, identity_client, lab, provider_success, HookFormalClient, ApiError
from test_hook_interleaved_reply import ControlledReply, append_customer, finish_new_turn, recover_original_flow, ANSWER
from app.core.database import SessionLocal
from app.models.c3 import SentAck, ReplyAction
from app.models.task import Task
from app.models.worker import Worker
from app.services import c3_service
from chejin_worker_client import hook_sender, ui_lock
from chejin_worker_client.hook_active_calls import unresolved


@pytest.fixture
def scenario(monkeypatch, request):
    model = ControlledReply()
    monkeypatch.setattr(c3_service, 'get_ai_engine_adapter', lambda: model)
    c = request.getfixturevalue('case')
    c.model = model
    time.sleep(1.05)
    provider_success(c)
    return c


@pytest.mark.parametrize('question', ['好，你帮我确认', '麻烦核实一下车况，再告诉我', '这台现在还能看车吗？'])
@pytest.mark.parametrize('loss', [None, 'receipt_response'])
def test_send_health_race_keeps_next_input_and_exactly_once_receipts(scenario, monkeypatch, question, loss):
    c = scenario
    entered, release = Event(), Event()
    original_finish, original_call = hook_sender.finish, HookFormalClient.call
    action_id = c.data['reply_action']['id']
    lost = False
    def complete(generation, action, completed):
        if action == action_id:
            entered.set()
            assert release.wait(10)
        return original_finish(generation, action, completed)
    def call(client, credentials, method, path, body=None, **kwargs):
        nonlocal lost
        result = original_call(client, credentials, method, path, body, **kwargs)
        if loss and path.endswith('/settle') and not lost:
            lost = True
            raise ApiError('HOOK_BACKEND_NETWORK_FAILED', 'synthetic receipt response loss', 0)
        return result
    with monkeypatch.context() as patch:
        patch.setattr(hook_sender, 'finish', complete)
        patch.setattr(HookFormalClient, 'call', call)
        with ThreadPoolExecutor(max_workers=1) as pool:
            sending = pool.submit(c.rt.reply_once, c.binding, c.data, history=c.history)
            try:
                assert entered.wait(10)
                assert unresolved(c.rt.process.generation)
                # A concurrent health check waits for the owner, never mistakes
                # its still-persisting call for an abandoned operation.
                with pytest.raises(ui_lock.UiLockError) as caught:
                    c.rt.gateway.login_status(c.rt.process)
                assert caught.value.code in {ui_lock.UI_LOCK_BUSY, ui_lock.UI_LOCK_ACQUIRE_TIMEOUT}
            finally:
                release.set()
            if loss:
                with pytest.raises(ApiError, match='synthetic receipt'):
                    sending.result(timeout=15)
            else:
                assert sending.result(timeout=15)['status'] == 'sent'
    assert not unresolved(c.rt.process.generation)
    assert c.rt.gateway.login_status(c.rt.process).self_wxid == c.rt.scope.self_wxid
    append_customer(c, question, callback=True)  # helper persists duplicate callbacks
    if loss:
        assert lost
        recover_original_flow(c)  # recreate runtime + original formal dispatcher
    finish_new_turn(c, [question])
    assert [r[1]['msg'] for r in c.server.requests if r[0] == '/SendTextMsg'] == [
        '您好，可以告诉我您的购车需求。', ANSWER]
    with SessionLocal() as db:
        assert db.get(Worker, c.w['id']).run_status == 'running'
        action = db.get(ReplyAction, action_id)
        assert action.status == 'sent'
        assert db.get(Task, action.claimed_task_id).status == 'completed'
        assert len(list(db.scalars(select(SentAck).where(SentAck.reply_action_id == action_id)))) == 1
