"""Observe contention on the Worker database without retaining SQL or values."""
import json
import os
from pathlib import Path
import sqlite3
import sys
import threading
import time
from datetime import datetime, timezone


# SQLite already waits for its busy timeout. Only an empty BEGIN can be retried.
BEGIN_ATTEMPTS = 2
_guard = threading.Lock()
_file_guard = threading.Lock()
_writers = {}


def busy(error):
    return (isinstance(error, sqlite3.OperationalError)
            and getattr(error, 'sqlite_errorcode', 0) & 255 in (sqlite3.SQLITE_BUSY, sqlite3.SQLITE_LOCKED))


MAINTENANCE_BUSY = object()
MAINTENANCE_BATCH_SIZE = 64


def maintenance_batch(conn, operation, *args):
    """Validate in a WAL read snapshot. A competing commit invalidates it:
    abandon the whole batch instead of waiting or writing a stale decision.
    """
    if conn.in_transaction:
        raise RuntimeError('Nested SQLite maintenance transaction')
    timeout = conn.execute('PRAGMA busy_timeout').fetchone()[0]
    conn.execute('PRAGMA busy_timeout=0')
    try:
        conn.execute('BEGIN DEFERRED')
        result = operation(conn, *args)
        conn.commit()
        return result
    except sqlite3.OperationalError as exc:
        conn.rollback()
        if busy(exc):
            return MAINTENANCE_BUSY
        raise
    except BaseException:
        conn.rollback()
        raise
    finally:
        conn.execute(f'PRAGMA busy_timeout={int(timeout)}')


def failure_code(exc):
    if isinstance(exc, sqlite3.Error) and getattr(exc, "sqlite_errorcode", 0) & 255 == sqlite3.SQLITE_FULL:
        return "HOOK_LOCAL_STORAGE_FULL"
    return "HOOK_LOCAL_STORAGE_BUSY" if busy(exc) else "HOOK_LOCAL_STORAGE_FAILED"


def stop_marker():
    # Outside SQLite so a locked DB cannot resurrect a previously running Worker.
    from . import storage
    return storage.APP_DIR / "sqlite-stop-pending"


def preserve_stop():
    try:
        stop_marker().touch()
    except OSError as exc:
        from .failure_evidence import record_capture_failure
        record_capture_failure("sqlite_stop_marker", exc)


def _site(frame):
    return {'file': Path(frame.f_code.co_filename).name, 'function': frame.f_code.co_name,
            'line': frame.f_lineno, 'pid': os.getpid(), 'thread_id': threading.get_native_id()}


def _owner(path):
    with _guard:
        writer = _writers.get(path)
        if writer is not None:
            _, start, site = writer
            return {**site, 'held_ms_at_sample': round((time.monotonic() - start) * 1000)}
    return None


def _database_files(path):
    # Stat only: this probe must not open another SQLite connection or retain paths.
    files = {}
    for role, suffix in (('database', ''), ('wal', '-wal'), ('shm', '-shm')):
        try:
            info = path.with_name(path.name + suffix).stat()
            files[role] = {'size_bytes': info.st_size, 'mtime_ns': info.st_mtime_ns}
        except FileNotFoundError:
            files[role] = {'status': 'missing'}
        except OSError:
            files[role] = {'status': 'unavailable'}
    return files


def _record(path, site, owner, start, outcome, attempt, **details):
    try:
        runtime = path.parent / 'artifacts' / 'runtime'
        dest = runtime / 'sqlite-contention.jsonl'
        row = {'at': datetime.now(timezone.utc).isoformat(), 'waiter': site,
               'observed_writer': owner, 'owner_status': 'observed_in_process' if owner else 'unknown',
               'wait_ms': round((time.monotonic() - start) * 1000), 'outcome': outcome, 'attempt': attempt,
               **details}
        if details.get('operation') == 'select':
            row['database_files'] = _database_files(path)
        runtime.mkdir(parents=True, exist_ok=True)
        with _file_guard:
            if dest.exists() and dest.stat().st_size >= 128 * 1024:
                dest.replace(runtime / 'sqlite-contention.previous.jsonl')
            with dest.open('a', encoding='utf-8') as stream:
                stream.write(json.dumps(row, ensure_ascii=False) + '\n')
    except OSError:
        # Diagnostics must never turn contention into a business failure.
        pass


class ObservedConnection(sqlite3.Connection):
    """Acquire before running a write body; never replay a statement, commit or external action."""
    database_path: Path

    _watch_deferred_write = False

    def _release(self):
        self._watch_deferred_write = False
        with _guard:
            item = _writers.get(self.database_path)
            if item and item[0] == id(self):
                del _writers[self.database_path]

    def _begin_write(self, sql, site):
        path = self.database_path
        start = time.monotonic()
        before = _owner(path)
        site = dict(site, begin_mode=sql.strip().rstrip(';').upper().split()[-1])
        for attempt in range(1, BEGIN_ATTEMPTS + 1):
            try:
                cursor = super().execute(sql)
            except sqlite3.OperationalError as exc:
                if not busy(exc):
                    raise
                owner = _owner(path) or before
                retry = (getattr(exc, 'sqlite_errorcode', None) == sqlite3.SQLITE_BUSY
                         and not self.in_transaction and attempt < BEGIN_ATTEMPTS)
                _record(path, site, owner, start, 'retry_begin' if retry else 'busy', attempt)
                if not retry:
                    raise
            else:
                with _guard:
                    _writers[path] = (id(self), time.monotonic(), site)
                if attempt > 1 or time.monotonic() - start >= .1:
                    _record(path, site, before, start, 'acquired', attempt)
                return cursor

    def execute(self, sql, parameters=()):
        words = sql.lstrip().split(None, 1)
        verb = words[0].upper() if words else ''
        if verb == 'BEGIN' and sql.strip().rstrip(';').upper() in ('BEGIN IMMEDIATE', 'BEGIN EXCLUSIVE'):
            return self._begin_write(sql, _site(sys._getframe(1)))
        if verb in ('INSERT', 'UPDATE', 'DELETE', 'REPLACE') and self.isolation_level == '' and not self.in_transaction:
            self._begin_write('BEGIN IMMEDIATE', _site(sys._getframe(1)))
        if verb == 'SELECT':
            # A WAL writer can coexist with a reader. These are observations at
            # two instants, not proof that this transaction blocked the read.
            path = self.database_path
            start = time.monotonic()
            before = _owner(path)
            try:
                return super().execute(sql, parameters)
            except sqlite3.OperationalError as exc:
                if busy(exc):
                    after = _owner(path)
                    _record(path, _site(sys._getframe(1)), after, start, 'busy', 1,
                            operation='select', writer_before=before, writer_at_error=after,
                            sqlite_errorcode=exc.sqlite_errorcode, sqlite_errorname=exc.sqlite_errorname)
                raise
        watch = self._watch_deferred_write and verb in ('INSERT', 'UPDATE', 'DELETE', 'REPLACE')
        if watch:
            started = time.monotonic()
        cursor = super().execute(sql, parameters)
        if sql.strip().upper() == 'BEGIN DEFERRED':
            self._watch_deferred_write = True
        elif watch:
            with _guard:
                _writers[self.database_path] = (id(self), started, dict(_site(sys._getframe(1)), begin_mode='DEFERRED'))
            self._watch_deferred_write = False
        if verb in ('COMMIT', 'ROLLBACK', 'END') and not self.in_transaction:
            self._release()
        return cursor

    def executemany(self, sql, parameters):
        if (not self.in_transaction and self.isolation_level == ''
                and sql.lstrip().split(None, 1)[0].upper() in ('INSERT', 'UPDATE', 'DELETE', 'REPLACE')):
            self._begin_write('BEGIN IMMEDIATE', _site(sys._getframe(1)))
        return super().executemany(sql, parameters)

    def commit(self):
        super().commit()
        self._release()

    def rollback(self):
        super().rollback()
        self._release()

    def __exit__(self, *args):
        try:
            return super().__exit__(*args)
        finally:
            if not self.in_transaction:
                self._release()

    def close(self):
        try:
            super().close()
        finally:
            self._release()
