"""Same-account reinstall through the admin/Worker APIs and simulated native WeChat."""
from collections import Counter
from dataclasses import replace
from datetime import timedelta
from threading import Event
import time
from types import SimpleNamespace

import pytest
from sqlalchemy import select

from app.core.database import SessionLocal
from app.models.c3 import ReplyAction, SentAck
from app.models.task import Task
from app.models.wechat import WechatSessionBinding
from chejin_worker_client.models import Binding
from chejin_worker_client.hook_backend import HookWorkerCredentials
from chejin_worker_client.hook_dispatcher import HookBusinessDispatcher
from chejin_worker_client.hook_formal_client import HookFormalClient
from chejin_worker_client.hook_formal_runtime import HookFormalRuntime
from chejin_worker_client.hook_history_sync import capture_invitation_boundary, sample_reinstall_history
from test_hook_account_client import identity_client
from test_hook_account_http import client, context, heartbeat
from test_hook_business_http import body, claimed, clean, native_payload, post, proof, store_dispatch
from test_hook_formal_runtime import calibrated_clock, drive_reply
from test_hook_gateway import lab
from test_hook_history import history_lab
from test_hook_same_account_reinstall import bind, select_mode, start


def finish_invitation(worker, task, account, headers, preparation, boundary, peer):
    submission = {**proof(account, preparation), 'native_invite_boundary': boundary}
    response = post(worker, f"/tasks/{task['id']}/hook-invite/submitted", submission, headers)
    assert response.status_code == 200, response.text
    root = f"/workers/{worker['id']}"
    response = post(worker, root + '/inflight-flow/finish', {
        'flow_id': task['id'], 'terminal_kind': 'task_terminal'}, headers)
    assert response.status_code == 200, response.text
    response = post(worker, root + '/wechat/native-bindings', body(task, account, preparation, (peer,)))
    assert response.status_code == 200, response.text
    return response.json()['data']


def another_invitation(w, account, phone):
    r = client.post('/api/leads', json={'customer_name': '重装回归', 'phones': [phone]})
    assert r.status_code == 200, r.text
    lead_id = r.json()['data']['id']
    root = f"/workers/{w['id']}"
    r = client.get('/api' + root + '/tasks/pull', headers={
        'X-Worker-Token': w['worker_token'], 'X-Client-Instance-Id': w['instance']})
    task = r.json()['data']['task']
    assert task['business_object']['lead']['id'] == lead_id
    tid = task['id']
    assert post(w, root + '/inflight-flow/start', {'flow_id': tid, 'flow_kind': 'task'}).status_code == 200
    h = {'X-Inflight-Flow-Id': tid}
    claim = post(w, f'/tasks/{tid}/claim', {'worker_id': w['id']}, h).json()['data']
    h['X-Task-Lease-Fencing-Token'] = str(claim['lease_fencing_token'])
    prep = post(w, f'/tasks/{tid}/hook-invite/prepare', account, h).json()['data']
    return task, h, prep


def assert_dispatcher_still_pulls(rt, monkeypatch):
    """Drive one full scheduling cycle, including the actual authenticated pull."""
    rt.prepared.account = rt.heartbeat(passive=True)
    binding = Binding(rt.credentials.worker_id, rt.credentials.worker_token, rt.credentials.client_instance_id, 'running')
    runner = SimpleNamespace(binding=binding, stop_event=Event(), current_task=None, api=SimpleNamespace(),
                             can_pull_tasks=lambda: True, _can_start_new_flow=lambda: True,
                             _worker_transaction_barrier_ready=lambda *a, **k: True)
    services = SimpleNamespace(connection=SimpleNamespace(prepared=rt.prepared, gateway=rt.gateway),
                               _credentials=rt.credentials, startup_window_ready_for=lambda _: True)
    dispatch = HookBusinessDispatcher(rt.client, rt.private_root, None, None, automatic_transcription_disabled=lambda: True)
    dispatch.runtime = rt
    calls = []
    call = HookFormalClient.call
    def record(client, credentials, method, path, *args, **kwargs):
        response = call(client, credentials, method, path, *args, **kwargs)
        calls.append((method, path))
        return response
    with monkeypatch.context() as spy:
        spy.setattr(HookFormalClient, 'call', record)
        dispatch.tick(runner, services)
    assert ('GET', f'/workers/{binding.worker_id}/tasks/pull') in calls
    assert runner.binding.run_status == 'running' and not runner.stop_event.is_set()
    del rt.lifecycle_runner


@pytest.mark.parametrize(('restored', 'mixed'), [
    pytest.param(False, False, id='missing'), pytest.param(True, False, id='intact'),
    pytest.param(False, True, id='missing-with-partly-verified-callback'),
])
def test_bookmark_331_after_system_reinstall(identity_client, history_lab, tmp_path, monkeypatch, restored, mixed):
    server, gateway, process, scope, _, _, table = history_lab
    w, task, account, h, prep = claimed(process_generation=process.generation)
    scope = replace(scope, account_epoch=account['account_epoch'])
    table.execute('DELETE FROM MSG')
    now = int(time.time())
    def insert(local_id, mid, peer, outgoing, at, text):
        table.execute('INSERT INTO MSG VALUES(?,?,?,?,?,?,?,?,?,?)',
                      (local_id, str(mid), 1, outgoing, at, at*1000+local_id, 0, local_id, peer, text))
    insert(331, 3985628466064656421, 'wxid_prior', 0, now-3600, '原库标记')
    boundary = capture_invitation_boundary(gateway, process, scope, lambda _: None)
    assert boundary['databases'][0]['anchor']['localId'] == '331'
    first = finish_invitation(w, task, account, h, prep, boundary, 'wxid_customer_A')
    task2, h2, prep2 = another_invitation(w, account, '13800000022')
    second = finish_invitation(w, task2, account, h2, prep2, boundary, 'wxid_customer_B')
    root = f"/workers/{w['id']}/wechat"
    api = HookFormalClient(identity_client.base_url, 5)
    def worker_runtime(worker, folder):
        credentials = HookWorkerCredentials(worker['id'], worker['worker_token'], worker['instance'])
        prepared = SimpleNamespace(process=process, registration=SimpleNamespace(scope=scope),
            clock=calibrated_clock(identity_client, credentials, gateway, process, scope))
        return HookFormalRuntime(api, credentials, gateway, prepared, tmp_path/folder)
    old_unknown = None
    if not restored:
        original = worker_runtime(w, 'original')
        insert(332, 7000000000000000332, 'wxid_customer_B', 0, int(time.time()), '能介绍一下吗')
        # Advance only the server observation deadline after the physical call;
        # the simulator never inserts the outgoing row into chat history.
        from app.services import hook_send_service
        real_now = hook_send_service.utcnow
        with monkeypatch.context() as clock:
            def no_echo(path):
                server.raw_override = None
                if path == '/SendTextMsg':
                    server.raw_override = b'{"SendTextMsg":"1"}'
                    clock.setattr(hook_send_service, 'utcnow', lambda: real_now() + timedelta(minutes=5))
            server.on_request = no_echo
            batch = original.sync(second)['message_batch']
            unknown = drive_reply(original, second, batch['batch_id'])
        assert unknown['decision'] == 'unknown_send_result'
        with SessionLocal() as db:
            old_unknown = db.scalar(select(ReplyAction.id).where(ReplyAction.status == 'unknown_send_result'))
            task_row = db.scalar(select(Task).where(Task.reply_action_id == old_unknown))
            original_task, lease = task_row.id, task_row.lease_fencing_token
        if original.active_flow_id:
            original.finish(original_task, original.active_flow_id, lease, second['conversation_id'])
        assert len([r for r in server.requests if r[0] == '/SendTextMsg']) == 1
        server.on_request = None

        def observe(binding, mid, text):
            callback = native_payload(w, binding, mid=str(mid), text=text)
            callback['process_generation'] = process.generation
            response = store_dispatch(w, callback)
            assert response.status_code == 200, response.text
            return callback

        # Architect's counterexample: a real callback and a successful old
        # history receipt, followed by loss of the database containing both rows.
        old_mid = 7000000000000000340
        old_text = '重装前已收到的一条消息'
        insert(340, old_mid, first['peer_wxid'], 0, int(time.time()), old_text)
        confirmed = observe(first, old_mid, old_text)
        assert original.sync(first)['history_ready']
        if mixed:
            # Both items arrived in one envelope. The first was already proven;
            # the second will reach the rebuilt database only after the rebind.
            extra = native_payload(w, first, mid=str(old_mid), text=old_text)
            extra['process_generation'] = process.generation
            extra['messages'].append({**extra['messages'][0], 'entry_position': 1,
                                      'native_msg_id': '7000000000000000410', 'content': '你好，想看一台代步车'})
            assert store_dispatch(w, extra).status_code == 200
            assert original.sync(first)['reason_code'] == 'HOOK_HISTORY_CALLBACK_NOT_COVERED'
        # A different previously received callback has never been found in history.
        pending = observe(second, 7000000000000000341, '这条回调还没有核对上')
        assert original.sync(second)['reason_code'] == 'HOOK_HISTORY_CALLBACK_NOT_COVERED'
    w = {**select_mode(w), 'instance': 'reinstalled'}
    bind(w)
    verified = heartbeat(w, context(process_generation=process.generation))
    assert verified.json()['data']['hook_context']['account_epoch'] == scope.account_epoch
    assert start(w, recover=True).status_code == 200
    if not restored:
        table.execute('DELETE FROM MSG')
        insert(2, 7000000000000000002, 'wxid_unrelated', 0, now-7200, '与客户无关的同步历史')
    def inventory():
        r = post(w, root + '/native-work', account)
        assert r.status_code == 200, r.text
        return r.json()['data']
    initial = inventory()
    challenge = initial['reinstall_history_check']
    rt = worker_runtime(w, 'worker')
    report = sample_reinstall_history(rt, challenge, initial['bindings'])
    expected = {b['binding_id']: 'intact' if restored else 'missing' for b in (first, second)}
    assert report['samples'] == [expected, expected]
    # A transient inconsistency may never advance any conversation.
    bad = {**report, 'samples': [report['samples'][0], {**expected, first['binding_id']: 'partial'}]}
    assert post(w, root+'/reinstall-history', {**account, **bad}).status_code == 409
    assert inventory()['reinstall_history_check'] == challenge
    dispatcher = HookBusinessDispatcher(api, tmp_path/'worker', None, None, automatic_transcription_disabled=True)
    dispatcher._check_reinstall_history(rt, initial)
    assert post(w, root+'/reinstall-history', {**account, **report}).status_code == 200
    inv = inventory()
    assert inv['run_status'] == 'running' and 'reinstall_history_check' not in inv
    old = {b['peer_wxid']: b for b in inv['bindings']}
    assert len(old) == 2
    for b in old.values():
        assert b.get('native_invite_boundary') == (boundary if restored else None)
    if not restored:
        empty = rt.sync(old['wxid_customer_A'])
        assert empty['message_batch'] is None
        if mixed:
            assert not empty['history_ready'] and empty['reason_code'] == 'HOOK_HISTORY_CALLBACK_NOT_COVERED'
        else:
            assert empty['history_ready'], empty['reason_code']
        waiting = rt.sync(old['wxid_customer_B'])
        assert waiting['reason_code'] == 'HOOK_HISTORY_CALLBACK_NOT_COVERED'
        assert waiting['message_batch'] is None and not waiting['history_ready']
        assert_dispatcher_still_pulls(rt, monkeypatch)
        assert inventory()['run_status'] == 'running'

    # A new lead takes the normal invitation route and gets its own bookmark.
    task3, h3, prep3 = another_invitation(w, account, '13800000052')
    fresh = capture_invitation_boundary(gateway, process, scope, lambda _: None)
    finish_invitation(w, task3, account, h3, prep3, fresh, 'wxid_customer_C')
    all_bindings = {b['peer_wxid']: b for b in inventory()['bindings']}
    assert all_bindings['wxid_customer_C']['native_invite_boundary'] == fresh
    def echo(path):
        server.raw_override = None
        if path == '/SendTextMsg':
            seq = table.execute('SELECT MAX(localId) FROM MSG').fetchone()[0] + 1
            data = server.requests[-1][1]
            insert(seq, 8000000000000000000 + seq, data['toid'], 1, int(time.time()), data['msg'])
            server.raw_override = b'{"SendTextMsg":"1"}'
    server.on_request = echo
    for i, peer in enumerate(['wxid_customer_A', 'wxid_customer_C'], start=1):
        seq = 400 + i * 10
        insert(seq, 7000000000000000000 + seq, peer, 0, int(time.time()), '你好，想看一台代步车')
        b = all_bindings[peer]
        receipt = rt.sync(b)
        assert receipt['history_ready'], receipt['reason_code']
        result = drive_reply(rt, b, receipt['message_batch']['batch_id'])
        assert [s['status'] for s in result['sends']] == ['sent']
        assert rt.sync(b)['message_batch'] is None
    # Another process reusing the same install cannot create another send.
    rt = worker_runtime(w, 'worker')
    for peer in ['wxid_customer_A', 'wxid_customer_C']:
        assert rt.sync(all_bindings[peer])['message_batch'] is None
    if old_unknown:
        waiting = rt.sync(all_bindings['wxid_customer_B'])
        assert waiting['reason_code'] == 'HOOK_HISTORY_CALLBACK_NOT_COVERED' and waiting['message_batch'] is None
    assert_dispatcher_still_pulls(rt, monkeypatch)
    assert inventory()['run_status'] == 'running'
    expected_sends = {'wxid_customer_A': 1, 'wxid_customer_C': 1}
    if old_unknown:
        expected_sends['wxid_customer_B'] = 1
    assert Counter(r[1]['toid'] for r in server.requests if r[0] == '/SendTextMsg') == expected_sends
    assert len([r for r in server.requests if r[0] == '/SendTextMsg']) == (2 if restored else 3)
    with SessionLocal() as db:
        assert len(list(db.scalars(select(SentAck)))) == (2 if restored else 3)
        actions = {action.id: action for action in db.scalars(select(ReplyAction))}
        acks = Counter((actions[ack.reply_action_id].conversation_id, ack.send_result) for ack in db.scalars(select(SentAck)))
        for peer in ('wxid_customer_A', 'wxid_customer_C'):
            assert acks[all_bindings[peer]['conversation_id'], 'sent'] == 1
        if old_unknown:
            from app.models.hook_native import HookNativeReceipt
            for callback in (confirmed, pending):
                saved = db.scalar(select(HookNativeReceipt).where(HookNativeReceipt.event_uuid == callback['event_uuid']))
                assert saved.payload_json == callback
            assert db.get(ReplyAction, old_unknown).status == 'unknown_send_result'
            assert db.scalar(select(SentAck).where(SentAck.reply_action_id == old_unknown)).send_result == 'unknown'
        assert db.get(WechatSessionBinding, first['binding_id']).conversation_id == first['conversation_id']
        assert db.get(WechatSessionBinding, second['binding_id']).conversation_id == second['conversation_id']


def test_partial_restore_and_unreadable_peer_history(history_lab):
    server, gateway, process, scope, delivery, _, db = history_lab
    boundary = capture_invitation_boundary(gateway, process, scope, lambda _: None)
    assert boundary['databases'][0]['anchor']['localId'] == '4'
    db.execute('DELETE FROM MSG WHERE localId >= 3')
    runtime = SimpleNamespace(
        gateway=gateway, process=process, scope=scope,
        delivery=lambda binding: replace(delivery, peer_wxid=binding['peer_wxid']),
    )
    bindings = [{'binding_id': peer, 'peer_wxid': peer, 'native_invite_boundary': boundary}
                for peer in ('wxid_customer_A', 'wxid_customer_B')]
    challenge = {'reset_id': 'same-account-reset', 'since': '1791543700',
                 'binding_ids': [binding['binding_id'] for binding in bindings]}
    samples = sample_reinstall_history(runtime, challenge, bindings)['samples']
    assert samples == [{'wxid_customer_A': 'partial', 'wxid_customer_B': 'missing'}] * 2

    original_query = server.query_response
    server.query_response = lambda body: {} if 'AS has_prior' in body['sql'] else original_query(body)
    with pytest.raises(ValueError, match='HOOK_HISTORY_RESPONSE_UNCONFIRMED'):
        sample_reinstall_history(runtime, challenge, bindings)
