"""Normal reads must not repeat initialization writes or wait on a writer."""
import sqlite3
import threading
from concurrent.futures import ThreadPoolExecutor
import pytest
from chejin_worker_client import storage

@pytest.fixture
def database(tmp_path, monkeypatch):
    monkeypatch.setattr(storage, 'APP_DIR', tmp_path)
    monkeypatch.setattr(storage, 'DB_FILE', tmp_path / 'worker_client.sqlite3')
    monkeypatch.setattr(storage, '_post_update_initialized_database', None)
    monkeypatch.setattr(storage, '_initialized_database_identity', None)
    return tmp_path


def test_read_connection_does_not_request_write_lock(database):
    with storage.db_connection() as writer:
        writer.execute("INSERT INTO client_settings VALUES ('synthetic','retained','test')")
        # WAL permits a separate reader of committed data while this write is open.
        with storage.db_connection() as reader:
            assert reader.execute('SELECT COUNT(*) FROM client_settings').fetchone()[0] == 0
        writer.commit()
    with storage.db_connection() as reader:
        assert reader.execute('SELECT COUNT(*) FROM client_settings').fetchone()[0] == 1


def test_parallel_first_connections_initialize_once(database, monkeypatch):
    original = storage.init_db
    calls = []
    def initialize(conn):
        calls.append(True)
        original(conn)
    monkeypatch.setattr(storage, 'init_db', initialize)
    barrier = threading.Barrier(4)
    def read(_):
        barrier.wait()
        with storage.db_connection() as conn:
            return conn.execute('SELECT COUNT(*) FROM binding').fetchone()[0]
    with ThreadPoolExecutor(max_workers=4) as pool:
        assert list(pool.map(read, range(4))) == [0] * 4
    assert calls == [True]


def test_failed_initialization_is_not_cached(database, monkeypatch):
    original = storage.init_db
    def broken(conn):
        raise sqlite3.OperationalError('synthetic initialization failure')
    monkeypatch.setattr(storage, 'init_db', broken)
    with pytest.raises(sqlite3.OperationalError):
        storage.connect()
    monkeypatch.setattr(storage, 'init_db', original)
    with storage.db_connection() as conn:
        assert conn.execute('SELECT COUNT(*) FROM binding').fetchone()[0] == 0


def test_replaced_database_is_initialized_again(database):
    with storage.db_connection():
        pass
    # Offline file replacement is a different database despite the same path.
    old = storage.DB_FILE.with_suffix('.old')
    storage.DB_FILE.rename(old)
    with storage.db_connection() as conn:
        assert conn.execute('SELECT COUNT(*) FROM binding').fetchone()[0] == 0


def test_initialized_read_needs_no_write_but_real_writes_still_fail(database, monkeypatch):
    with storage.db_connection():
        pass
    connect = sqlite3.connect
    def readonly(*args, **kwargs):
        conn = connect(*args, **kwargs)
        conn.execute('PRAGMA query_only=ON')
        return conn
    monkeypatch.setattr(sqlite3, 'connect', readonly)
    with storage.db_connection() as conn:
        assert conn.execute('SELECT COUNT(*) FROM binding').fetchone()[0] == 0
    with pytest.raises(sqlite3.OperationalError, match='readonly'):
        storage.append_log('INFO', 'synthetic', 'must not silently accept a failed write')


def test_unobserved_writer_records_unknown_without_replaying_statement(database):
    import json
    with storage.db_connection() as waiter, sqlite3.connect(storage.DB_FILE) as unknown:
        waiter.execute("PRAGMA busy_timeout=10")
        unknown.execute("BEGIN IMMEDIATE")
        with pytest.raises(sqlite3.OperationalError) as failure:
            waiter.execute("INSERT INTO client_settings VALUES ('token-in-fixture','data','now')")
        assert failure.value.sqlite_errorcode == sqlite3.SQLITE_BUSY and not waiter.in_transaction
        unknown.rollback()
        assert waiter.execute("SELECT count(*) FROM client_settings").fetchone()[0] == 0
    text = (database/'artifacts/runtime/sqlite-contention.jsonl').read_text()
    rows = [json.loads(line) for line in text.splitlines()]
    assert [row['outcome'] for row in rows] == ['retry_begin','busy']
    assert all(row['owner_status']=='unknown' and row['observed_writer'] is None for row in rows)
    assert 'token-in-fixture' not in text


@pytest.mark.parametrize('external', [False, True], ids=['worker-writer', 'other-process'])
def test_failed_reads_capture_each_caller_and_export_without_retry(database, monkeypatch, external):
    import json
    import os
    import subprocess
    import sys
    import zipfile
    from contextlib import ExitStack
    from chejin_worker_client.diagnostic_bundle import export_bundle

    # A regular WAL writer permits reads. Force a real exclusive lock solely to
    # reproduce the observed SQLite return code, without assuming its field cause.
    connect = sqlite3.connect
    def short_timeout(*args, **kwargs):
        kwargs.setdefault('timeout', .04)
        return connect(*args, **kwargs)
    monkeypatch.setattr(sqlite3, 'connect', short_timeout)
    with storage.db_connection():
        pass
    def own_lock(ready, release):
        with storage.db_connection() as conn:
            conn.execute('PRAGMA locking_mode=EXCLUSIVE')
            conn.execute('BEGIN EXCLUSIVE')
            ready.set()
            assert release.wait(10)
    with ExitStack() as stack:
        if external:
            script = ("import sqlite3, sys\n"
                      "db = sqlite3.connect(sys.argv[1])\n"
                      "db.execute('PRAGMA locking_mode=EXCLUSIVE')\n"
                      "db.execute('BEGIN EXCLUSIVE')\n"
                      "print('ready', flush=True)\n"
                      "sys.stdin.read(1)\n"
                      "db.close()")
            proc = stack.enter_context(subprocess.Popen(
                [sys.executable, '-c', script, str(storage.DB_FILE)],
                stdin=subprocess.PIPE, stdout=subprocess.PIPE, text=True))
            stack.callback(proc.stdin.close)
            assert proc.stdout.readline().strip() == 'ready'
        else:
            ready, release = threading.Event(), threading.Event()
            pool = stack.enter_context(ThreadPoolExecutor(max_workers=1))
            future = pool.submit(own_lock, ready, release)
            stack.callback(future.result)
            stack.callback(release.set)
            assert ready.wait(5)
        for read in (storage.read_logs, storage.load_runtime_control):
            with pytest.raises(sqlite3.OperationalError) as failure:
                read()
            assert failure.value.sqlite_errorcode == sqlite3.SQLITE_BUSY
    assert isinstance(storage.load_runtime_control(), dict)
    source = database/'artifacts/runtime/sqlite-contention.jsonl'
    rows = [json.loads(line) for line in source.read_text().splitlines()]
    assert [r['waiter']['function'] for r in rows] == ['read_logs', 'load_runtime_control']
    for row in rows:
        assert row['waiter']['pid'] == os.getpid()
        assert row['waiter']['thread_id'] == threading.get_native_id()
        assert (row['operation'], row['outcome'], row['attempt']) == ('select', 'busy', 1)
        assert row['sqlite_errorcode'] == 5 and row['sqlite_errorname'] == 'SQLITE_BUSY'
        assert row['wait_ms'] >= 20
        assert set(row['database_files']) == {'database', 'wal', 'shm'}
        assert row['database_files']['database']['size_bytes'] > 0
        if external:
            assert row['owner_status'] == 'unknown'
            assert row['writer_before'] is None and row['writer_at_error'] is None
        else:
            assert row['owner_status'] == 'observed_in_process'
            for writer in (row['writer_before'], row['writer_at_error']):
                assert writer['function'] == 'own_lock' and writer['begin_mode'] == 'EXCLUSIVE'
                assert writer['pid'] == os.getpid()
                assert writer['thread_id'] != row['waiter']['thread_id']
    with zipfile.ZipFile(export_bundle(database, database.with_suffix('.zip'))) as bundle:
        text = bundle.read('logs/runtime/sqlite-contention.jsonl').decode()
        assert all(json.loads(line) == row for line, row in zip(text.splitlines(), rows, strict=True))
        assert 'SELECT ' not in text and str(database) not in text
