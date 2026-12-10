"""Use two connections to the same real WAL, including a changing read snapshot."""
import sqlite3
from concurrent.futures import ThreadPoolExecutor
from threading import Event

import pytest

from chejin_worker_client import hook_active_calls as calls, hook_read_retry as retry, storage
from chejin_worker_client.models import Binding
from test_hook_outbox import setup, project, NOW, HookDeliveryOutbox, rules
from test_hook_retention import age_raw
from test_hook_gateway import lab
from test_hook_native_sender import setup as make_sender
from test_hook_worker_services import runtime, backend_peer


def seed_events(conn, size):
    calls.ensure(conn)
    retry.ensure(conn)
    conn.executemany('INSERT INTO hook_transport_events VALUES (?,?,?,?,?,?)',
        [(str(i), str(i), 'g', 'QueryDB', '{}', '2000') for i in range(size)])
    conn.commit()


def test_login_write_during_cleanup_scan(setup):
    with storage.db_connection() as conn:
        seed_events(conn, 160)
    storage.save_binding(Binding('worker', 'token', 'test', 'running'))
    reached, resume = Event(), Event()

    def sweep():
        with storage.db_connection() as conn:
            def trace(sql):
                sql = ' '.join(sql.lower().split())
                if not reached.is_set() and 'from hook_transport_events' in sql and 'not exists' in sql:
                    reached.set()
                    resume.wait(5)
            conn.set_trace_callback(trace)
            return retry.retire_completed_evidence(conn, '2020')

    with ThreadPoolExecutor(max_workers=2) as pool:
        cleanup = pool.submit(sweep)
        try:
            assert reached.wait(3)
            write = pool.submit(calls.reserve, 'g', '0', 'IsLoginStatus')
            write.result(timeout=2)
        finally:
            resume.set()
        positions = cleanup.result(timeout=5)
    assert 'hook_transport_events' in positions  # snapshot changed: no stale deletion
    with storage.db_connection() as conn:
        while positions:
            positions = retry.retire_completed_evidence(conn, '2020', positions)
        assert [r[0] for r in conn.execute('SELECT action_id FROM hook_transport_events')] == ['0']
    calls.finish('g', '0', True)
    assert storage.load_binding().run_status == 'running'


def test_batch_bound_resume_and_busy_business_writer(setup):
    with storage.db_connection() as cleaner, storage.db_connection() as writer:
        seed_events(cleaner, 1800)
        writer.execute('BEGIN IMMEDIATE')
        positions = retry.retire_completed_evidence(cleaner, '2020')
        assert positions and not cleaner.in_transaction
        assert cleaner.execute('SELECT count(*) FROM hook_transport_events').fetchone()[0] == 1800
        writer.commit()
        positions = retry.retire_completed_evidence(cleaner, '2020', positions)
        assert cleaner.execute('SELECT count(*) FROM hook_transport_events').fetchone()[0] == 1736
    # A restarted coordinator can safely rescan; recently written rows stay.
    retry.record_transport('g', 'new', 'QueryDB', {})
    with storage.db_connection() as cleaner:
        positions = None
        while positions != {}:
            positions = retry.retire_completed_evidence(cleaner, '2020', positions)
        assert [r[0] for r in cleaner.execute('SELECT action_id FROM hook_transport_events')] == ['new']


def test_inbox_validation_allows_receipt_writer(setup, monkeypatch):
    from chejin_worker_client import hook_retention
    root, scope, receive = setup
    row = project(receive)
    age_raw()
    outbox = HookDeliveryOutbox(max_storage_bytes=1048576)
    outbox.enqueue_projection(row['receive_seq'], scope, now=NOW)
    claim = outbox.claim_next(scope, now=NOW, lease_seconds=30)
    assert outbox.mark_stored(claim, rules.receipt(claim.envelope), now=NOW)
    real = hook_retention.terminal_delivery
    def verify(delivery):
        with storage.db_connection() as other:
            other.execute('PRAGMA busy_timeout=0')
            other.execute('BEGIN IMMEDIATE')
            other.rollback()
        return real(delivery)
    monkeypatch.setattr(hook_retention, 'terminal_delivery', verify)
    assert hook_retention.retire_inbox(root, retention_days=30)['retired_rows'] == 1
    assert outbox.claim_next(scope, now=NOW, lease_seconds=10) is None


def test_outbox_file_check_does_not_block_writes(setup, monkeypatch):
    from chejin_worker_client import send_request_evidence
    with storage.db_connection() as conn:
        for n in range(70):
            conn.execute("""INSERT INTO c2_ingest_outbox
                (outbox_id,conversation_id,authorization_revision,read_run_id,payload_json,status,attempt_count,created_at,updated_at)
                VALUES (?,'c','r',?,'{}','confirmed',0,'2000','2000')""", (str(n), str(n)))
        conn.execute("""INSERT INTO reply_send_ack_outbox
            (reply_action_id,task_id,send_token,status,ack_payload_json,attempt_count,created_at,updated_at)
            VALUES ('hold','t','s','confirmed','{}',0,'2000','2000')""")
        conn.commit()
    def retains(row):
        with storage.db_connection() as other:
            other.execute('PRAGMA busy_timeout=0')
            other.execute('BEGIN IMMEDIATE')
            other.rollback()
        return True
    monkeypatch.setattr(send_request_evidence, 'retains_files', retains)
    first = storage.prune_terminal_outboxes()
    assert first['has_more'] and first['c2_ingest_outbox'] == 64
    assert storage.prune_terminal_outboxes()['c2_ingest_outbox'] == 6
    with storage.db_connection() as conn:
        assert conn.execute('SELECT status FROM reply_send_ack_outbox').fetchone()[0] == 'confirmed'


def test_readonly_errors_still_propagate(setup):
    with storage.db_connection() as conn:
        seed_events(conn, 1)
        conn.execute('PRAGMA query_only=ON')
        with pytest.raises(sqlite3.OperationalError) as exc:
            retry.retire_completed_evidence(conn, '2020')
        assert exc.value.sqlite_errorcode == sqlite3.SQLITE_READONLY
        assert not conn.in_transaction


def test_log_backlog_cleanup_is_incremental(setup):
    with storage.db_connection() as conn:
        conn.executemany("""INSERT INTO local_logs(id,created_at,level,event,message)
            VALUES (?,'2000','INFO','old','test')""", [(str(i),) for i in range(230)])
        conn.commit()
    def old_count():
        with storage.db_connection() as conn:
            return conn.execute("SELECT COUNT(*) FROM local_logs WHERE event='old'").fetchone()[0]
    storage.append_log('INFO', 'current', 'test')
    assert old_count() == 166
    for _ in range(3):
        storage.append_log('INFO', 'current', 'test')
    assert old_count() == 0
    assert sum(row['event'] == 'current' for row in storage.read_logs()) == 4


def test_running_worker_can_send_while_journal_scan_is_paused(runtime, lab, backend_peer, tmp_path):
    import json
    runner, services, binding, _, errors, _, posted, _ = runtime
    binding.run_status = 'running'
    heartbeat = json.loads(backend_peer.body)
    heartbeat['data']['run_status'] = 'running'
    backend_peer.body = json.dumps(heartbeat).encode()
    runner.binding = binding
    services.attach(binding, runner._hook_persistence_failed)
    runner.tick_once()
    server, gateway, process, scope, sender, permit, _, refresh, _ = make_sender(lab, tmp_path)
    with storage.db_connection() as conn:
        seed_events(conn, 160)
    reached, resume = Event(), Event()

    def sweep():
        with storage.db_connection() as conn:
            def trace(sql):
                if not reached.is_set() and 'from hook_transport_events' in sql.lower() and 'not exists' in sql.lower():
                    reached.set()
                    resume.wait(15)
            conn.set_trace_callback(trace)
            return retry.retire_completed_evidence(conn, '2020')

    with ThreadPoolExecutor(max_workers=1) as pool:
        cleanup = pool.submit(sweep)
        try:
            assert reached.wait(5)
            assert gateway.login_status(process).self_wxid == scope.self_wxid
            assert sender.execute(permit, process, scope, refresh)['hook_submission_flag']
            assert not resume.is_set() and not cleanup.done()
        finally:
            resume.set()
        cleanup.result(timeout=5)
    runner.tick_once()
    assert binding.run_status == 'running' and 'faulted' not in posted and not errors
    with pytest.raises(ValueError, match='PREVIOUS_ATTEMPT'):
        sender.execute(permit, process, scope, refresh)
    assert sum(route == '/SendTextMsg' for route, *_ in server.requests) == 1


def test_dispatcher_resumes_deferred_cleanup_on_next_idle_tick(setup):
    from chejin_worker_client.hook_dispatcher import HookBusinessDispatcher

    root, _, _ = setup
    dispatcher = HookBusinessDispatcher(None, root, None, None, automatic_transcription_disabled=True)
    with storage.db_connection() as business:
        seed_events(business, 150)
        business.execute('BEGIN IMMEDIATE')
        dispatcher._run_idle_maintenance()
        count = 'SELECT count(*) FROM hook_transport_events'
        assert business.execute(count).fetchone()[0] == 150
        business.commit()
        for remaining in (86, 22, 0):
            dispatcher._run_idle_maintenance()
            assert business.execute(count).fetchone()[0] == remaining
        assert not dispatcher._retention_pages
