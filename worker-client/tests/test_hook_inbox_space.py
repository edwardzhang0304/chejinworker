"""Exercise the production inbox, disk-space policy and durable restart boundary."""
import json
import sqlite3
import subprocess
import sys
import threading
from datetime import datetime, timedelta
from types import SimpleNamespace

import pytest

from chejin_worker_client import hook_factory, hook_retention, sqlite_contention, storage
from chejin_worker_client.hook_dispatcher import HookBusinessDispatcher
from chejin_worker_client.hook_inbox import NativeInbox
from chejin_worker_client.hook_outbox import HookDeliveryOutbox
from chejin_worker_client.hook_projection import create_projection_store
from chejin_worker_client.hook_sender import HookNativeSender
from chejin_worker_client.shared_rules import hook_contract_rules as rules
from test_hook_gateway import lab
from test_hook_native_sender import setup as make_sender
from test_hook_outbox import NOW, message, project, setup


def stored(scope, projection):
    box = HookDeliveryOutbox(max_storage_bytes=1048576)
    box.enqueue_projection(projection['receive_seq'], scope, now=NOW)
    claim = box.claim_next(scope, now=NOW, lease_seconds=30)
    assert box.mark_stored(claim, rules.receipt(claim.envelope), now=NOW)
    return claim


def raw_bytes(receive, number):
    return json.dumps(dict(ServerPort=str(receive.hook_api_port), selfwxid=receive.self_wxid,
        sendorrecv='2', msgnumber='1', msglist=[message(receive, msgsvrid=str(number))])).encode()


def dispatcher_tick(root):
    # Paused before a connection can be prepared. No backend or WeChat required.
    dispatcher = HookBusinessDispatcher(None, root, None, None, automatic_transcription_disabled=True)
    runner = SimpleNamespace(binding=SimpleNamespace(run_status='paused'), stop_event=threading.Event())
    dispatcher.tick(runner, SimpleNamespace(connection=SimpleNamespace(prepared=None)))
    assert runner.binding.run_status == 'paused'
    return dispatcher


@pytest.mark.parametrize('has_receipt', [True, False], ids=['confirmed-and-pending','all-pending'])
def test_hanlei_158_bytes_and_actual_production_intake(setup, monkeypatch, has_receipt):
    root, scope, receive = setup
    monkeypatch.setattr(hook_factory, '_setting', lambda _: {'mode':'hook'})
    monkeypatch.setattr(hook_factory, 'load_hook_deployment', lambda: SimpleNamespace(revision='synthetic'))
    inbox = hook_factory.create_hook_services(SimpleNamespace(base_url='http://127.0.0.1:1')).connection.inbox
    old_limit = 128 * 1024**2
    packet = 2 * 1024**2
    for n in range(64):
        size = packet if n < 63 else packet - 158
        inbox.persist(raw_bytes(receive, 1000+n).ljust(size), receive)
    projection = create_projection_store().project_next(receive)
    if has_receipt:
        stored(scope, projection)
    with storage.db_connection() as db:
        assert db.execute('SELECT sum(length(raw_body)) FROM hook_raw_inbox').fetchone()[0] == old_limit - 158
    incoming = raw_bytes(receive, 9001)
    assert len(incoming) > 158
    with pytest.raises(RuntimeError, match='HOOK_INBOX_CAPACITY_EXCEEDED'):
        NativeInbox(max_body_bytes=packet, max_inbox_bytes=old_limit).persist(incoming, receive)
    # Intake can continue even before the first sweep.
    assert inbox.persist(incoming, receive)['receive_seq'] == 65
    monkeypatch.setattr(hook_retention.shutil, 'disk_usage', lambda _: SimpleNamespace(free=1024**3))
    dispatcher_tick(root)
    with storage.db_connection() as db:
        rows = [r[0] for r in db.execute('SELECT receive_seq FROM hook_raw_inbox ORDER BY receive_seq')]
        assert rows == list(range(2 if has_receipt else 1, 66))
        assert db.execute('SELECT raw_body FROM hook_raw_inbox WHERE receive_seq=65').fetchone()[0] == incoming
    assert inbox.persist(raw_bytes(receive, 9002), receive)['receive_seq'] == 66
    with pytest.raises(ValueError, match='BODY_SIZE'):
        inbox.persist(b' ' * (packet + 1), receive)


def test_keep_72_hours_and_missing_receipt_at_any_age(setup):
    root, scope, receive = setup
    first = project(receive)
    receipt = stored(scope, first)
    t = datetime.fromisoformat(first['observed_at'])
    assert hook_retention.retire_inbox(root, now=t+timedelta(hours=71, minutes=59))['retired_rows'] == 0
    with storage.db_connection() as db:
        db.execute('UPDATE hook_delivery_outbox SET receipt_json=NULL')
        db.commit()
    assert hook_retention.retire_inbox(root, now=t+timedelta(days=10), disk_pressure=True)['retired_rows'] == 0
    with storage.db_connection() as db:
        db.execute('UPDATE hook_delivery_outbox SET receipt_json=?', (rules.canonical(rules.receipt(receipt.envelope)),))
        db.commit()
    assert hook_retention.retire_inbox(root, now=t+timedelta(hours=72, seconds=1))['retired_rows'] == 1


def test_real_free_pages_stop_early_retirement(setup, monkeypatch):
    root, scope, receive = setup
    inbox = NativeInbox(max_body_bytes=2*1024**2)
    projector = create_projection_store()
    for n in [1, 2]:
        inbox.persist(raw_bytes(receive, n).ljust(1024**2), receive)
        stored(scope, projector.project_next(receive))
    free = hook_retention.LOW_DISK_BYTES - 512*1024
    monkeypatch.setattr(hook_retention.shutil, 'disk_usage', lambda _: SimpleNamespace(free=free))
    assert hook_retention.inbox_under_disk_pressure()
    dispatcher_tick(root)
    assert not hook_retention.inbox_under_disk_pressure()
    dispatcher_tick(root)
    with storage.db_connection() as db:
        assert [r[0] for r in db.execute('SELECT receive_seq FROM hook_raw_inbox')] == [2]


def test_restart_halfway_rolls_back_and_sends_only_once(setup, lab, tmp_path):
    root, scope, receive = setup
    server, gateway, process, send_scope, sender, permit, client, refresh, _ = make_sender(lab, tmp_path)
    # Use the same actor, process and binding for the inbox and simulated send.
    from dataclasses import replace
    receive = send_scope
    scope = replace(scope, self_wxid=receive.self_wxid, account_epoch=receive.account_epoch,
        worker_id=permit.worker_id, client_instance_id=permit.client_instance_id, peer_wxid=permit.peer_wxid)
    inbox = NativeInbox(max_body_bytes=65536)
    envelopes = {}
    for n in (1, 2, 3):
        inbox.persist(raw_bytes(receive, n), receive)
        p = create_projection_store().project_next(receive)
        if n <= 2:
            claim = stored(scope, p)
            envelopes[claim.event_uuid] = claim.envelope
        else:
            HookDeliveryOutbox(max_storage_bytes=1048576).enqueue_projection(3, scope, now=NOW)
    assert sender.execute(permit, process, send_scope, refresh)['hook_submission_flag']
    crash = """
import os, sys
from pathlib import Path
from chejin_worker_client import storage, hook_retention as retention
storage.APP_DIR = Path(sys.argv[1])
storage.DB_FILE = storage.APP_DIR/'worker_client.sqlite3'
original = retention._retire_observation
def cut_power(conn, seq, *args):
    result = original(conn, seq, *args)
    if seq == 2 and result:
        os._exit(73)
    return result
retention._retire_observation = cut_power
retention.retire_inbox(storage.APP_DIR, disk_pressure=True)
"""
    assert subprocess.run([sys.executable, '-c', crash, str(root)], timeout=30).returncode == 73
    with storage.db_connection() as db:
        assert [r[0] for r in db.execute('SELECT receive_seq FROM hook_raw_inbox ORDER BY 1')] == [2,3]
        assert [r[0] for r in db.execute('SELECT receive_seq FROM hook_retired_observations')] == [1]
    assert hook_retention.retire_inbox(root, disk_pressure=True)['retired_rows'] == 1
    assert hook_retention.retire_inbox(root, disk_pressure=True)['retired_rows'] == 0
    with storage.db_connection() as db:
        assert db.execute('PRAGMA integrity_check').fetchone()[0] == 'ok'
        assert [r[0] for r in db.execute('SELECT receive_seq FROM hook_raw_inbox')] == [3]
        archived = [json.loads(r[0]) for r in db.execute('SELECT record_json FROM hook_retired_deliveries')]
        assert sorted(row['receive_seq'] for row in archived) == [1,2]
        for row in archived:
            rules.validate_receipt(envelopes[row['event_uuid']], json.loads(row['receipt_json']))
            assert 'payload_json' not in row
        assert hook_retention.retired_peer_facts(db, receive, scope.peer_wxid, with_ids=True) == (2, {'1', '2'})
    box = HookDeliveryOutbox(max_storage_bytes=1048576)
    claim = box.claim_next(scope, now=NOW, lease_seconds=30)
    assert claim.envelope['receive_seq'] == '3'
    assert box.mark_stored(claim, rules.receipt(claim.envelope), now=NOW)
    assert box.claim_next(scope, now=NOW, lease_seconds=30) is None
    restarted = HookNativeSender(gateway, client, sender.credentials, sender.private_root)
    with pytest.raises(ValueError, match='PREVIOUS_ATTEMPT'):
        restarted.execute(permit, process, send_scope, refresh)
    assert sum(route == '/SendTextMsg' for route, *_ in server.requests) == 1


def test_sqlite_full_is_reported_separately(tmp_path):
    with sqlite3.connect(tmp_path/'tiny.db') as db:
        db.execute('CREATE TABLE sample (body BLOB)')
        db.execute('PRAGMA max_page_count=2')
        with pytest.raises(sqlite3.OperationalError) as err:
            db.execute('INSERT INTO sample VALUES (zeroblob(65536))')
    assert sqlite_contention.failure_code(err.value) == 'HOOK_LOCAL_STORAGE_FULL'


def test_all_three_live_stages_cross_former_limits_and_ack(setup, monkeypatch):
    from chejin_worker_client.hook_formal_runtime import HookFormalRuntime
    from chejin_worker_client.hook_backend import HookWorkerCredentials
    root, scope, receive = setup
    monkeypatch.setattr(hook_factory, '_setting', lambda _: {'mode':'hook'})
    monkeypatch.setattr(hook_factory, 'load_hook_deployment', lambda: SimpleNamespace(revision='test'))
    api = SimpleNamespace(base_url='http://127.0.0.1:1',timeout_seconds=1,max_response_bytes=2097152)
    services = hook_factory.create_hook_services(api)
    runtime = HookFormalRuntime(api, HookWorkerCredentials(scope.worker_id,'synthetic',scope.client_instance_id),
        None, SimpleNamespace(clock=None, process=None, registration=SimpleNamespace(scope=receive)), root)
    for n in range(128):
        messages = [message(receive, msgsvrid=str(n*64+i+1), msg='x'*16384) for i in range(64)]
        raw = json.dumps(dict(ServerPort='30001', selfwxid=receive.self_wxid, sendorrecv='2',
                              msgnumber='64', msglist=messages)).encode()
        seq = services.connection.inbox.persist(raw, receive)['receive_seq']
        projector = services.projection if n % 2 == 0 else runtime.projection
        assert projector.project_next(receive)['receive_seq'] == seq
        runtime.outbox.enqueue_projection(seq, scope, now=NOW)
    with storage.db_connection() as db:
        assert db.execute('SELECT sum(length(raw_body)) FROM hook_raw_inbox').fetchone()[0] > 128*1024**2
        assert db.execute('SELECT sum(length(projection_json)) FROM hook_observation_projection').fetchone()[0] > 128*1024**2
        assert db.execute('SELECT sum(length(payload_json)) FROM hook_delivery_outbox').fetchone()[0] > 32*1024**2
    claim = runtime.outbox.claim_next(scope, now=NOW, lease_seconds=30)
    assert runtime.outbox.mark_stored(claim, rules.receipt(claim.envelope), now=NOW)
    binding = {'peer_wxid': scope.peer_wxid}
    before = runtime.barrier(binding)
    assert hook_retention.retire_inbox(root, limit=32, disk_pressure=True)['retired_rows'] == 1
    assert runtime.barrier(binding) == before
    with storage.db_connection() as db:
        assert db.execute("SELECT count(*) FROM hook_delivery_outbox WHERE status='pending'").fetchone()[0] == 127
        archived = db.execute("SELECT record_json FROM hook_retired_deliveries").fetchone()[0]
        assert len(archived.encode()) < 16384
        assert set(json.loads(archived)['message_ids']) == {m['native_msg_id'] for m in claim.envelope['messages']}


def test_binding_and_account_barrier_survive_retirement_including_old_archive(setup):
    from dataclasses import replace
    from chejin_worker_client.hook_formal_runtime import HookFormalRuntime
    root, scope, receive = setup
    projection = project(receive)
    claim = stored(scope, projection)
    runtime = object.__new__(HookFormalRuntime)
    runtime.scope, runtime.stop_check, runtime.fault_check = receive, lambda: False, lambda: False
    binding = {'peer_wxid': scope.peer_wxid}
    assert runtime.barrier(binding) == runtime.barrier() == (1, 0)
    with storage.db_connection() as db:
        legacy = dict(db.execute('SELECT * FROM hook_delivery_outbox').fetchone())
    assert hook_retention.retire_inbox(root, disk_pressure=True)['retired_rows'] == 1
    for original in (False, True):
        with storage.db_connection() as db:
            if original:
                db.execute('UPDATE hook_retired_deliveries SET record_json=?', (rules.canonical(legacy),))
                db.commit()
            assert hook_retention.retired_peer_facts(db, receive, scope.peer_wxid, with_ids=True) == (1, {claim.envelope['messages'][0]['native_msg_id']})
            assert hook_retention.retired_peer_facts(db, replace(receive,process_generation='other'), scope.peer_wxid, with_ids=True) == (0, set())
        assert runtime.barrier(binding) == runtime.barrier() == (1, 0)
        assert runtime.barrier({'peer_wxid':'wxid_other'}) == (0, 0)


def test_unknown_physical_send_holds_even_under_pressure(setup):
    import uuid
    root, scope, receive = setup
    stored(scope, project(receive))
    action = str(uuid.uuid4())
    intent = root/'sends'/scope.worker_id/scope.account_epoch/action/'intent.json'
    intent.parent.mkdir(parents=True)
    intent.write_text(json.dumps({'reply_action_id':action}))
    held = hook_retention.retire_inbox(root, disk_pressure=True)
    assert held['unresolved_send_hold'] and held['retired_rows'] == 0
    receipt = root/'send-receipts'/f'{action}.json'
    receipt.parent.mkdir()
    receipt.write_text(json.dumps({'physical_send_attempted':True, 'local_send_observed':False}))
    assert hook_retention.retire_inbox(root, disk_pressure=True)['retired_rows'] == 0
    receipt.write_text(json.dumps({'physical_send_attempted':True, 'local_send_observed':True}))
    assert hook_retention.retire_inbox(root, disk_pressure=True)['retired_rows'] == 1


def test_peerless_voice_sequence_survives_retirement_and_process_restart(lab, tmp_path):
    import uuid
    from dataclasses import replace
    from chejin_worker_client.hook_formal_runtime import HookFormalRuntime
    from chejin_worker_client.hook_outbox import HookDeliveryScope
    from chejin_worker_client.hook_voice_receipts import publish
    from test_hook_voice import capture, persist, transcriber, PEER

    server, gateway, process, scope = lab[:4]
    scope = replace(scope, account_epoch=str(uuid.uuid4()))
    lab = (*lab[:3], scope, *lab[4:])
    delivery = HookDeliveryScope(str(uuid.uuid4()), 'instance-A', scope.self_wxid, scope.account_epoch,
                                 str(uuid.uuid4()), 1, PEER)
    persist(lab, metadata=True)
    stored(delivery, create_projection_store().project_next(scope))
    persist(lab, audio=True, fromid='', fields={'toid': ''})
    projection = create_projection_store().project_next(scope)
    assert projection['observations'][0]['disposition'] == 'parent_lookup_required'
    server.voice_response = {'status': 1, 'text': '本地合成转写'}
    attempt = transcriber().transcribe_once(gateway, process, capture(lab),
                                             automatic_transcription_disabled=lambda: True)
    runtime = object.__new__(HookFormalRuntime)
    runtime.scope, runtime.stop_check, runtime.fault_check = scope, lambda: False, lambda: False
    binding = {'binding_id': delivery.binding_id, 'binding_revision': 1, 'peer_wxid': PEER}
    assert runtime.barrier(binding) == (2, 0)
    assert hook_retention.retire_inbox(tmp_path, disk_pressure=True)['retired_rows'] == 0
    publish(SimpleNamespace(voice_result=lambda *_: {'stored': True}), None, {}, binding, attempt, tmp_path)
    assert hook_retention.retire_inbox(tmp_path, disk_pressure=True)['retired_rows'] == 2
    assert runtime.barrier(binding) == runtime.barrier() == (2, 0)
    assert runtime.barrier({'peer_wxid': 'another-peer'}) == (0, 0)
    runtime.scope = replace(scope, process_generation='another-generation')
    assert runtime.barrier(binding) == (0, 0)
    script = """
import sys
from pathlib import Path
from chejin_worker_client import storage
from chejin_worker_client.hook_inbox import HookReceiveScope
from chejin_worker_client.hook_formal_runtime import HookFormalRuntime
storage.APP_DIR = Path(sys.argv[1])
storage.DB_FILE = storage.APP_DIR/'worker_client.sqlite3'
rt = object.__new__(HookFormalRuntime)
rt.scope = HookReceiveScope(*sys.argv[2:5], int(sys.argv[5]))
rt.stop_check = rt.fault_check = lambda: False
assert rt.barrier({'peer_wxid': sys.argv[6]}) == rt.barrier() == (2, 0)
"""
    subprocess.run([sys.executable, '-c', script, str(tmp_path), scope.self_wxid, scope.account_epoch,
                    scope.process_generation, str(scope.hook_api_port), PEER], check=True, timeout=30)
    from chejin_worker_client.update_data_snapshot import (
        SnapshotMismatch, assert_protected_update_snapshot, protected_update_snapshot,
    )
    snapshot = protected_update_snapshot(data_dir=tmp_path, digest_key='synthetic')
    assert_protected_update_snapshot(snapshot, data_dir=tmp_path, digest_key='synthetic')
    with storage.db_connection() as db:
        db.execute('UPDATE hook_retired_voice_watermarks SET receive_seq=1')
        db.commit()
    with pytest.raises(SnapshotMismatch, match='UPDATE_PROTECTED_DATABASE_CHANGED'):
        assert_protected_update_snapshot(snapshot, data_dir=tmp_path, digest_key='synthetic')
