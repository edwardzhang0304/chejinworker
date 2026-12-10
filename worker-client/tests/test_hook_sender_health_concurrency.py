"""Deterministic send/health interleavings; real local HTTP, locks and SQLite."""
from concurrent.futures import ThreadPoolExecutor
from threading import Event
import json
import sqlite3
import uuid
import zipfile

import pytest
from test_hook_gateway import lab
from test_hook_native_sender import setup
from test_hook_worker_services import runtime, backend_peer
from chejin_worker_client import hook_sender, storage, ui_lock
from chejin_worker_client.hook_active_calls import reserve, finish, unresolved
from chejin_worker_client.hook_gateway import HookLocalError
from chejin_worker_client.diagnostic_bundle import export_bundle


@pytest.mark.parametrize('boundary', ['response_file', 'call_state'])
def test_live_send_bookkeeping_cannot_fault_worker(runtime, lab, backend_peer, tmp_path, monkeypatch, boundary):
    runner, services, binding, _, errors, _, posted, _ = runtime
    binding.run_status = 'running'
    heartbeat = json.loads(backend_peer.body)
    heartbeat['data']['run_status'] = 'running'
    backend_peer.body = json.dumps(heartbeat).encode()
    runner.binding = binding
    services.attach(binding, runner._hook_persistence_failed)
    runner.tick_once()
    server, gateway, process, scope, sender, permit, _, refresh, _ = setup(lab, tmp_path)
    entered, release = Event(), Event()
    def pause():
        entered.set()
        assert release.wait(10)
    original_save, original_finish = hook_sender._save, hook_sender.finish
    def save(path, value):
        if path.name == 'response.json' and boundary == 'response_file': pause()
        return original_save(path, value)
    def complete(generation, action, completed):
        if action == permit.reply_action_id and boundary == 'call_state': pause()
        return original_finish(generation, action, completed)
    monkeypatch.setattr(hook_sender, '_save', save)
    monkeypatch.setattr(hook_sender, 'finish', complete)
    with ThreadPoolExecutor(max_workers=1) as pool:
        task = pool.submit(sender.execute, permit, process, scope, refresh)
        try:
            assert entered.wait(10)
            assert unresolved(process.generation)
            runner.tick_once()  # actual lifecycle treats an occupied lease as waiting
            assert binding.run_status == 'running'
            assert 'faulted' not in posted and not errors
            assert ui_lock.lock_summary()['locked']
        finally:
            release.set()
        assert task.result(timeout=10)['hook_submission_flag']
    runner.tick_once()
    assert not unresolved(process.generation) and binding.run_status == 'running'
    assert 'faulted' not in posted and not errors
    assert gateway.login_status(process).self_wxid == scope.self_wxid
    assert sum(r[0] == '/SendTextMsg' for r in server.requests) == 1
    with pytest.raises(ValueError, match='PREVIOUS_ATTEMPT'):
        sender.execute(permit, process, scope, refresh)


@pytest.mark.parametrize('failure', ['response_file', 'call_state'])
def test_failed_send_bookkeeping_retains_recovery_gate(lab, tmp_path, monkeypatch, failure):
    server, gateway, process, scope, sender, permit, _, refresh, _ = setup(lab, tmp_path)
    original_save, original_finish = hook_sender._save, hook_sender.finish
    def save(path, value):
        if path.name == 'response.json' and failure == 'response_file':
            raise OSError('synthetic journal failure')
        return original_save(path, value)
    def complete(generation, action, completed):
        if action == permit.reply_action_id and failure == 'call_state':
            raise sqlite3.OperationalError('synthetic state failure')
        return original_finish(generation, action, completed)
    monkeypatch.setattr(hook_sender, '_save', save)
    monkeypatch.setattr(hook_sender, 'finish', complete)
    with pytest.raises((OSError, sqlite3.OperationalError)):
        sender.execute(permit, process, scope, refresh)
    assert unresolved(process.generation)
    assert not ui_lock.lock_summary()['locked']
    with pytest.raises(HookLocalError, match='ACTIVE_CALL_QUARANTINED') as caught:
        gateway.login_status(process)
    assert caught.value.active_call_check['calls'][0]['action_id'] == permit.reply_action_id
    with pytest.raises(ValueError, match='PREVIOUS_ATTEMPT'):
        sender.execute(permit, process, scope, refresh)
    assert sum(r[0] == '/SendTextMsg' for r in server.requests) == 1


def test_actual_blocker_snapshot_survives_completion_and_export(runtime, lab, tmp_path):
    runner, services, binding, *_ = runtime
    runner.binding = binding
    _, gateway, process, *_ = lab
    action = str(uuid.uuid4())
    reserve(process.generation, action, 'send_text')
    with pytest.raises(HookLocalError) as caught:
        gateway.login_status(process)
    error = caught.value
    assert error.code == 'HOOK_PROCESS_ACTIVE_CALL_QUARANTINED'
    finish(process.generation, action, True)  # exporter must retain check-time state
    error.active_call_check['private_message'] = 'secret-must-not-export'
    services._fault(runner, error.code, local_error=error)
    assert binding.run_status == 'faulted'
    with zipfile.ZipFile(export_bundle(storage.APP_DIR, tmp_path/'evidence.zip')) as bundle:
        raw = bundle.read('logs/latest_logs.json')
        assert b'secret-must-not-export' not in raw
        rows = json.loads(raw)
        row = next(r for r in rows if r['event'] == 'hook_connection_fault')
        detail = row['metadata']['active_call_check']
        assert detail['process_generation'] == process.generation
        assert detail['step'] == 'hook_login_check'
        assert detail['count'] == 1 and detail['truncated'] is False
        assert detail['voice_pending'] is False
        assert detail['calls'] == [{'action_id': action, 'kind': 'send_text',
                                  'state': 'calling', 'attempted_at': error.active_call_check['calls'][0]['attempted_at']}]


def test_blocker_details_are_bounded_and_do_not_weaken_gate(lab):
    _, gateway, process, *_ = lab
    for _ in range(21): reserve(process.generation, str(uuid.uuid4()), 'send_text')
    with pytest.raises(HookLocalError) as caught: gateway.login_status(process)
    detail = caught.value.active_call_check
    assert detail['count'] == 21 and detail['truncated']
    assert len(detail['calls']) == 20 and unresolved(process.generation)
