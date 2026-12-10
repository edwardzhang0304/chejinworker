from __future__ import annotations

from .c2_contract import IMAGE_FORBIDDEN_FIELD_PREFIXES

import hashlib
import json
import sqlite3
import threading
import sys
import traceback
import uuid
from contextlib import contextmanager
from dataclasses import asdict
from datetime import datetime, timedelta, timezone
from pathlib import Path
import re
from typing import Any, Callable, TypeVar

from .sqlite_contention import ObservedConnection, MAINTENANCE_BATCH_SIZE, MAINTENANCE_BUSY, maintenance_batch
from .update_data_access import acquire_data_access
from .config import CONFIG
from .c2_contract import c2_contract_v3
from .models import Binding, utc_now_iso


APP_DIR = CONFIG.app_dir
DB_FILE = APP_DIR / "worker_client.sqlite3"
_INITIALIZATION_LOCK = threading.RLock()
_post_update_initialized_database: Path | None = None
_initialized_database_identity: tuple[Path, int, int] | None = None
MAX_LOGS = 1000
RETENTION_DAYS = 30
MAX_C2_LEDGER_ROWS_PER_CONVERSATION = 2000
DEFAULT_ACCEPT_SCHEDULE = {"enabled": False, "start": "09:00", "end": "21:00"}
RUNTIME_CONTROL_KEY = "runtime_control_v1"
LEGACY_MEDIA_CUTOVER_KEY = "legacy_media_recovery_cutover_v1"
LEGACY_MEDIA_RECOVERY_STATE_PREFIX = "legacy_media_recovery_v1:"
DEFAULT_RUNTIME_CONTROL = {
    "pause_requested": False,
    "pause_requested_at": None,
    "inflight_flow_id": None,
    "inflight_flow_kind": None,
    "inflight_started_at": None,
    "update_no_new_work": False,
    "update_request_id": None,
}
TIME_RE = re.compile(r"^\d{2}:\d{2}$")
T = TypeVar("T")
C2_OUTBOX_METADATA_COLUMNS = (
    "outbox_id, conversation_id, authorization_revision, read_run_id, payload_json, "
    "operation, status, attempt_count, refresh_attempt_count, last_error, "
    "next_attempt_at, created_at, updated_at"
)


def _c2_outbox_states() -> set[str]:
    state_machine = (
        c2_contract_v3().get("outbox_recovery_contract") or {}
    ).get("state_machine")
    return {
        str(value)
        for value in (
            state_machine.get("states")
            if isinstance(state_machine, dict)
            else []
        )
    }


def _c2_outbox_terminal_states() -> set[str]:
    # Scheduling labels alone do not prove safe settlement. The shared DB
    # projection below checks their required durable evidence before release.
    return {'confirmed', 'identity_quarantined', 'split_completed',
            'target_terminated', 'conversation_terminated', 'correction_rejected'}


def unsettled_c2_outbox_rows(conn: sqlite3.Connection, *, read_run_id: str | None = None) -> list[dict]:
    """One predicate for restart, dependencies, upgrade and recovery readiness."""
    from .shared_rules import read_settlement
    from .text_correction_outbox import terminal_receipt_matches
    rows = [dict(row) for row in conn.execute(f'SELECT {C2_OUTBOX_METADATA_COLUMNS} FROM c2_ingest_outbox')]
    corrections = [row for row in rows if row['operation'] == 'historical_text_correction']
    unknown = [row for row in rows if row['operation'] not in {'ingest', 'historical_text_correction'}]
    rows = [row for row in rows if row['operation'] == 'ingest']
    state_rows = conn.execute("SELECT key,value FROM c2_runtime_state WHERE key LIKE 'read_settlement:%' OR key LIKE 'identity_quarantine:%' OR key LIKE 'identity_quarantine_outbox:%'")
    states = {row['key']: json.loads(row['value']) for row in state_rows}
    safe = {row['outbox_id'] for row in rows if row['status'] == 'confirmed'}
    payloads = {}
    for row in rows:
        try:
            payload = json.loads(row['payload_json'])
            payloads[row['outbox_id']] = payload
            if row['status'] in read_settlement.TERMINAL_ACTIONS:
                result = states.get('read_settlement:' + row['outbox_id']) or {}
                proof = result.get('recovery_settlement') or {}
                read_settlement.validate_settlement(payload, result, worker_id=proof.get('worker_id'),
                    client_instance_id=proof.get('client_instance_id'), bound_at=proof.get('bound_at'))
                if result['recovery_action'] == row['status']:
                    safe.add(row['outbox_id'])
            elif row['status'] == 'identity_quarantined':
                scope = states.get('identity_quarantine:' + row['conversation_id']) or {}
                proof = states.get('identity_quarantine_outbox:' + row['outbox_id']) or scope
                if (scope.get('active') is True and proof.get('active') is True
                        and proof.get('outbox_id') == row['outbox_id']
                        and proof.get('read_run_id') == row['read_run_id']
                        and proof.get('conversation_id') == row['conversation_id']
                        and set(_c2_outbox_message_keys(payload)).issubset(proof.get('source_message_keys') or [])):
                    safe.add(row['outbox_id'])
        except (ValueError, TypeError, KeyError, AttributeError):
            # Corruption is a current blocker, never an empty queue.
            continue
    for parent in rows:
        if parent['status'] != 'split_completed' or parent['outbox_id'] not in payloads:
            continue
        expected = set(_c2_outbox_message_keys(payloads[parent['outbox_id']]))
        children = []
        for child in rows:
            body = payloads.get(child['outbox_id']) or {}
            part = (body.get('evidence') or {}).get('ingest_partition') or {}
            if (child['outbox_id'] != parent['outbox_id'] and part.get('group_id') == parent['read_run_id']
                    and child['conversation_id'] == parent['conversation_id']
                    and set(part.get('expected_source_message_keys') or []) == expected):
                children.append((child, part, body))
        if (children and all(child['outbox_id'] in safe for child, _, _ in children)
                and all(part.get('count') == len(children) for _, part, _ in children)
                and {part.get('index') for _, part, _ in children} == set(range(1, len(children) + 1))
                and set().union(*(set(_c2_outbox_message_keys(body)) for _, _, body in children)) == expected):
            safe.add(parent['outbox_id'])
    unsettled = [row for row in rows if row['outbox_id'] not in safe
                 and (read_run_id is None or row['read_run_id'] == read_run_id)]
    if read_run_id is None:
        unsettled.extend(row for row in corrections if not terminal_receipt_matches(conn, row))
        unsettled.extend(unknown)
    return unsettled


def _outbox_backoff_seconds(attempt_count: int) -> int:
    contract = c2_contract_v3().get("outbox_recovery_contract") or {}
    machine = contract.get("state_machine") or {}
    schedule = [
        max(1, int(value))
        for value in (machine.get("retry_backoff_seconds") or [])
    ]
    if not schedule:
        schedule = [1, 2, 5, 10, 30, 60]
    index = min(max(0, int(attempt_count) - 1), len(schedule) - 1)
    maximum = max(
        schedule[-1],
        int(machine.get("max_retry_interval_seconds") or schedule[-1]),
    )
    return min(schedule[index], maximum)


def _next_attempt_iso(attempt_count: int) -> str:
    return (
        datetime.now(timezone.utc)
        + timedelta(seconds=_outbox_backoff_seconds(attempt_count))
    ).isoformat()


def ensure_app_dir() -> None:
    APP_DIR.mkdir(parents=True, exist_ok=True)


class _GuardedConnection(ObservedConnection):
    data_access = None

    def close(self) -> None:
        try:
            super().close()
        finally:
            if self.data_access is not None:
                self.data_access.close()
                self.data_access = None


def connect() -> sqlite3.Connection:
    global _initialized_database_identity
    access = acquire_data_access(APP_DIR)
    conn = None
    try:
        ensure_app_dir()
        conn = sqlite3.connect(DB_FILE, factory=_GuardedConnection)
        conn.database_path = DB_FILE
        conn.data_access = access
        conn.row_factory = sqlite3.Row
        conn.execute("PRAGMA foreign_keys=ON")
        with _INITIALIZATION_LOCK:
            path = DB_FILE.resolve()
            stat = path.stat()
            identity = (path, stat.st_dev, stat.st_ino)
            if _post_update_initialized_database != path and _initialized_database_identity != identity:
                conn.execute("PRAGMA journal_mode=WAL")
                init_db(conn)
                # Cache only a successful initialization of this database file.
                # Ordinary reads must not rerun migration writes behind another writer.
                _initialized_database_identity = identity
        return conn
    except Exception:
        if conn is not None:
            conn.close()
        elif access is not None:
            access.close()
        raise


@contextmanager
def db_connection():
    conn = connect()
    try:
        yield conn
    finally:
        conn.close()


def initialize_post_update_database(data_dir: Path) -> None:
    """Run compatible initialization once before the startup integrity check.

    Subsequent UI/runtime connections must not run migrations after that check.
    The authenticated updater child already owns access to this directory.
    """
    global _post_update_initialized_database, _initialized_database_identity
    if APP_DIR.resolve() != data_dir.resolve() or DB_FILE.resolve() != (data_dir / "worker_client.sqlite3").resolve():
        raise RuntimeError("UPDATE_STARTUP_DATA_DIR_MISMATCH")
    with _INITIALIZATION_LOCK:
        # The update integrity boundary must include its own initialization,
        # even if this process opened the source database before handoff.
        if _post_update_initialized_database != DB_FILE.resolve():
            _initialized_database_identity = None
        try:
            with db_connection():
                pass
        except Exception as exc:
            raise RuntimeError("UPDATE_PROTECTED_DATABASE_INITIALIZATION_FAILED") from exc
        _post_update_initialized_database = DB_FILE.resolve()


def init_db(conn: sqlite3.Connection) -> None:
    conn.execute(
        """
        CREATE TABLE IF NOT EXISTS binding (
          id INTEGER PRIMARY KEY CHECK (id = 1),
          worker_id TEXT NOT NULL,
          worker_token TEXT NOT NULL,
          client_instance_id TEXT NOT NULL,
          run_status TEXT NOT NULL,
          bound_at TEXT NOT NULL,
          updated_at TEXT NOT NULL
        )
        """
    )
    conn.execute(
        """
        CREATE TABLE IF NOT EXISTS local_logs (
          id TEXT PRIMARY KEY,
          created_at TEXT NOT NULL,
          level TEXT NOT NULL,
          event TEXT NOT NULL,
          task_id TEXT,
          error_code TEXT,
          message TEXT NOT NULL,
          metadata TEXT NOT NULL DEFAULT '{}'
        )
        """
    )
    conn.execute(
        """
        CREATE TABLE IF NOT EXISTS client_settings (
          key TEXT PRIMARY KEY,
          value TEXT NOT NULL,
          updated_at TEXT NOT NULL
        )
        """
    )
    conn.execute(
        """
        CREATE TABLE IF NOT EXISTS c2_runtime_state (
          key TEXT PRIMARY KEY,
          value TEXT NOT NULL,
          updated_at TEXT NOT NULL
        )
        """
    )
    # This marker is written exactly once on the first 0.9.31-capable open.
    # Rows/files older than it are eligible for the bounded cross-version
    # recovery path; records produced afterwards must satisfy the current
    # identity contract and are never silently downgraded to "legacy".
    conn.execute(
        """
        INSERT OR IGNORE INTO c2_runtime_state (key, value, updated_at)
        VALUES (?, ?, ?)
        """,
        (
            LEGACY_MEDIA_CUTOVER_KEY,
            json.dumps(
                {"cutover_at": utc_now_iso()},
                ensure_ascii=False,
                separators=(",", ":"),
            ),
            utc_now_iso(),
        ),
    )
    conn.execute(
        """
        CREATE TABLE IF NOT EXISTS c2_message_ledger (
          conversation_id TEXT NOT NULL,
          source_message_key TEXT NOT NULL,
          origin_read_run_id TEXT NOT NULL,
          dedupe_key TEXT,
          message_type TEXT NOT NULL,
          terminal_state TEXT NOT NULL,
          ingest_state TEXT NOT NULL,
          result_json TEXT NOT NULL DEFAULT '{}',
          first_seen_at TEXT NOT NULL,
          updated_at TEXT NOT NULL,
          PRIMARY KEY (conversation_id, source_message_key)
        )
        """
    )
    conn.execute(
        """
        CREATE TABLE IF NOT EXISTS c2_ingest_outbox (
          outbox_id TEXT PRIMARY KEY,
          conversation_id TEXT NOT NULL,
          authorization_revision TEXT NOT NULL,
          read_run_id TEXT NOT NULL,
          payload_json TEXT NOT NULL,
          status TEXT NOT NULL,
          attempt_count INTEGER NOT NULL DEFAULT 0,
          refresh_attempt_count INTEGER NOT NULL DEFAULT 0,
          last_error TEXT,
          next_attempt_at TEXT,
          created_at TEXT NOT NULL,
          updated_at TEXT NOT NULL
        )
        """
    )
    conn.execute(
        """
        CREATE TABLE IF NOT EXISTS c2_action_journal (
          flow_id TEXT NOT NULL,
          conversation_id TEXT NOT NULL,
          source_message_key TEXT NOT NULL,
          origin_read_run_id TEXT NOT NULL,
          outcome_json TEXT NOT NULL,
          created_at TEXT NOT NULL,
          updated_at TEXT NOT NULL,
          PRIMARY KEY (flow_id, source_message_key)
        )
        """
    )
    outbox_columns = {
        str(row["name"])
        for row in conn.execute("PRAGMA table_info(c2_ingest_outbox)").fetchall()
    }
    if "operation" not in outbox_columns:
        conn.execute("ALTER TABLE c2_ingest_outbox ADD COLUMN operation TEXT NOT NULL DEFAULT 'ingest'")
    if "correction_image" not in outbox_columns:
        conn.execute("ALTER TABLE c2_ingest_outbox ADD COLUMN correction_image BLOB")
    if "refresh_attempt_count" not in outbox_columns:
        conn.execute(
            "ALTER TABLE c2_ingest_outbox "
            "ADD COLUMN refresh_attempt_count INTEGER NOT NULL DEFAULT 0"
        )
    if "next_attempt_at" not in outbox_columns:
        conn.execute(
            "ALTER TABLE c2_ingest_outbox "
            "ADD COLUMN next_attempt_at TEXT"
        )
    ledger_columns = {
        str(row["name"])
        for row in conn.execute("PRAGMA table_info(c2_message_ledger)").fetchall()
    }
    if "origin_read_run_id" not in ledger_columns:
        conn.execute(
            "ALTER TABLE c2_message_ledger "
            "ADD COLUMN origin_read_run_id TEXT NOT NULL DEFAULT ''"
        )
    action_journal_columns = {
        str(row["name"])
        for row in conn.execute("PRAGMA table_info(c2_action_journal)").fetchall()
    }
    if "origin_read_run_id" not in action_journal_columns:
        conn.execute(
            "ALTER TABLE c2_action_journal "
            "ADD COLUMN origin_read_run_id TEXT NOT NULL DEFAULT ''"
        )
    conn.execute(
        "UPDATE c2_ingest_outbox "
        "SET status = 'capability_paused', next_attempt_at = COALESCE(next_attempt_at, ?) "
        "WHERE operation = 'ingest' AND status IN ('quarantined', 'abandoned', 'payload_terminated')",
        (utc_now_iso(),),
    )
    conn.execute(
        "UPDATE c2_message_ledger SET ingest_state = 'waiting' "
        "WHERE ingest_state = 'quarantined'"
    )
    # Legacy terminal labels predate durable settlement receipts. Requeue only
    # missing receipts; preserve the frozen request and never trust the label.
    conn.execute("""UPDATE c2_ingest_outbox
        SET status='capability_paused', next_attempt_at=COALESCE(next_attempt_at, ?)
        WHERE operation='ingest' AND status IN ('conversation_terminated','target_terminated')
          AND NOT EXISTS (SELECT 1 FROM c2_runtime_state s
                          WHERE s.key='read_settlement:' || c2_ingest_outbox.outbox_id)""",
        (utc_now_iso(),))
    conn.execute(
        """
        CREATE TABLE IF NOT EXISTS reply_send_ack_outbox (
          reply_action_id TEXT PRIMARY KEY,
          task_id TEXT NOT NULL,
          send_token TEXT NOT NULL,
          status TEXT NOT NULL,
          action_phase TEXT NOT NULL DEFAULT 'not_attempted',
          reply_text_hash TEXT,
          ack_payload_json TEXT,
          attempt_count INTEGER NOT NULL DEFAULT 0,
          last_error TEXT,
          next_attempt_at TEXT,
          created_at TEXT NOT NULL,
          updated_at TEXT NOT NULL
        )
        """
    )
    send_ack_columns = {
        str(row["name"])
        for row in conn.execute(
            "PRAGMA table_info(reply_send_ack_outbox)"
        ).fetchall()
    }
    if "action_phase" not in send_ack_columns:
        conn.execute(
            "ALTER TABLE reply_send_ack_outbox "
            "ADD COLUMN action_phase TEXT NOT NULL DEFAULT 'not_attempted'"
        )
    if "reply_text_hash" not in send_ack_columns:
        conn.execute(
            "ALTER TABLE reply_send_ack_outbox "
            "ADD COLUMN reply_text_hash TEXT"
        )
    if "next_attempt_at" not in send_ack_columns:
        conn.execute(
            "ALTER TABLE reply_send_ack_outbox "
            "ADD COLUMN next_attempt_at TEXT"
        )
    conn.execute(
        """
        UPDATE reply_send_ack_outbox
        SET status = CASE
              WHEN COALESCE(ack_payload_json, '') != '' THEN 'waiting'
              ELSE 'intent'
            END,
            next_attempt_at = COALESCE(next_attempt_at, ?)
        WHERE status = 'abandoned'
        """,
        (utc_now_iso(),),
    )
    conn.execute("CREATE INDEX IF NOT EXISTS idx_local_logs_created_at ON local_logs(created_at)")
    conn.execute("CREATE INDEX IF NOT EXISTS idx_c2_ledger_updated ON c2_message_ledger(conversation_id, updated_at DESC)")
    conn.execute("CREATE INDEX IF NOT EXISTS idx_c2_outbox_waiting ON c2_ingest_outbox(status, created_at)")
    conn.execute(
        "CREATE INDEX IF NOT EXISTS idx_c2_action_journal_conversation "
        "ON c2_action_journal(conversation_id, created_at)"
    )
    conn.execute(
        "CREATE INDEX IF NOT EXISTS idx_reply_send_ack_outbox_waiting "
        "ON reply_send_ack_outbox(status, created_at)"
    )
    conn.commit()


def new_client_instance_id() -> str:
    return f"client_{uuid.uuid4()}"


def load_binding() -> Binding | None:
    with db_connection() as conn:
        row = conn.execute("SELECT worker_id, worker_token, client_instance_id, run_status, bound_at FROM binding WHERE id = 1").fetchone()
    if not row:
        return None
    return Binding(
        worker_id=row["worker_id"],
        worker_token=row["worker_token"],
        client_instance_id=row["client_instance_id"],
        run_status=row["run_status"],
        bound_at=row["bound_at"],
    )


def save_binding(binding: Binding) -> None:
    now = utc_now_iso()
    with db_connection() as conn:
        conn.execute(
            """
            INSERT INTO binding (id, worker_id, worker_token, client_instance_id, run_status, bound_at, updated_at)
            VALUES (1, ?, ?, ?, ?, ?, ?)
            ON CONFLICT(id) DO UPDATE SET
              worker_id = excluded.worker_id,
              worker_token = excluded.worker_token,
              client_instance_id = excluded.client_instance_id,
              run_status = excluded.run_status,
              bound_at = excluded.bound_at,
              updated_at = excluded.updated_at
            WHERE binding.worker_id IS NOT excluded.worker_id
               OR binding.worker_token IS NOT excluded.worker_token
               OR binding.client_instance_id IS NOT excluded.client_instance_id
               OR binding.run_status IS NOT excluded.run_status
               OR binding.bound_at IS NOT excluded.bound_at
            """,
            (binding.worker_id, binding.worker_token, binding.client_instance_id, binding.run_status, binding.bound_at, now),
        )
        conn.commit()


def clear_binding() -> None:
    with db_connection() as conn:
        conn.execute("BEGIN IMMEDIATE")
        from .hook_rdv_reprepare import preserve_reset_owner
        preserve_reset_owner(conn)
        conn.execute("DELETE FROM binding WHERE id = 1")
        conn.commit()


def _normalize_time(value: str, fallback: str) -> str:
    value = str(value or "").strip()
    if not TIME_RE.match(value):
        return fallback
    hour_text, minute_text = value.split(":", 1)
    hour = int(hour_text)
    minute = int(minute_text)
    if hour > 23 or minute > 59:
        return fallback
    return f"{hour:02d}:{minute:02d}"


def _normalize_schedule(payload: dict[str, Any] | None) -> dict[str, Any]:
    payload = payload or {}
    return {
        "enabled": bool(payload.get("enabled", DEFAULT_ACCEPT_SCHEDULE["enabled"])),
        "start": _normalize_time(str(payload.get("start") or ""), DEFAULT_ACCEPT_SCHEDULE["start"]),
        "end": _normalize_time(str(payload.get("end") or ""), DEFAULT_ACCEPT_SCHEDULE["end"]),
    }


def load_accept_schedule() -> dict[str, Any]:
    with db_connection() as conn:
        row = conn.execute("SELECT value FROM client_settings WHERE key = 'accept_schedule'").fetchone()
    if not row:
        return dict(DEFAULT_ACCEPT_SCHEDULE)
    try:
        payload = json.loads(row["value"])
    except json.JSONDecodeError as exc:
        from .failure_evidence import record_capture_failure

        record_capture_failure("storage.load_accept_schedule", exc)
        return dict(DEFAULT_ACCEPT_SCHEDULE)
    return _normalize_schedule(payload if isinstance(payload, dict) else None)


def save_accept_schedule(*, enabled: bool, start: str, end: str) -> dict[str, Any]:
    schedule = _normalize_schedule({"enabled": enabled, "start": start, "end": end})
    with db_connection() as conn:
        conn.execute(
            """
            INSERT INTO client_settings (key, value, updated_at)
            VALUES ('accept_schedule', ?, ?)
            ON CONFLICT(key) DO UPDATE SET
              value = excluded.value,
              updated_at = excluded.updated_at
            """,
            (json.dumps(schedule, ensure_ascii=False), utc_now_iso()),
        )
        conn.commit()
    return schedule


def _normalize_runtime_control(payload: dict[str, Any] | None) -> dict[str, Any]:
    source = payload if isinstance(payload, dict) else {}
    flow_id = str(source.get("inflight_flow_id") or "").strip() or None
    flow_kind = str(source.get("inflight_flow_kind") or "").strip() or None
    if flow_kind not in {None, "task", "c2_read", "chat_reply"}:
        flow_kind = None
    if not flow_id:
        flow_kind = None
    return {
        "pause_requested": bool(source.get("pause_requested")),
        "pause_requested_at": (
            str(source.get("pause_requested_at") or "").strip() or None
        ),
        "inflight_flow_id": flow_id,
        "inflight_flow_kind": flow_kind,
        "inflight_started_at": (
            str(source.get("inflight_started_at") or "").strip()
            or None
        ) if flow_id else None,
        "update_no_new_work": bool(source.get("update_no_new_work")),
        "update_request_id": (
            str(source.get("update_request_id") or "").strip() or None
        ),
    }


def load_runtime_control() -> dict[str, Any]:
    with db_connection() as conn:
        row = conn.execute(
            "SELECT value FROM client_settings WHERE key = ?",
            (RUNTIME_CONTROL_KEY,),
        ).fetchone()
    if not row:
        return dict(DEFAULT_RUNTIME_CONTROL)
    try:
        payload = json.loads(row["value"])
    except (json.JSONDecodeError, TypeError) as exc:
        from .failure_evidence import record_capture_failure

        record_capture_failure("storage.load_runtime_control", exc)
        return dict(DEFAULT_RUNTIME_CONTROL)
    return _normalize_runtime_control(payload)
def _mutate_runtime_control(
    mutate: Callable[[dict[str, Any]], dict[str, Any] | None],
) -> dict[str, Any]:
    """Read, validate and write runtime control under one SQLite lock."""

    with db_connection() as conn:
        try:
            conn.execute("BEGIN IMMEDIATE")
            row = conn.execute(
                "SELECT value FROM client_settings WHERE key = ?",
                (RUNTIME_CONTROL_KEY,),
            ).fetchone()
            if row:
                try:
                    decoded = json.loads(row["value"])
                except (json.JSONDecodeError, TypeError):
                    decoded = {}
            else:
                decoded = {}
            current = _normalize_runtime_control(decoded)
            candidate = mutate(dict(current))
            state = _normalize_runtime_control(
                candidate if isinstance(candidate, dict) else current
            )
            if row is not None and decoded == state:
                conn.commit()
                return state
            conn.execute(
                """
                INSERT INTO client_settings (key, value, updated_at)
                VALUES (?, ?, ?)
                ON CONFLICT(key) DO UPDATE SET
                  value = excluded.value,
                  updated_at = excluded.updated_at
                """,
                (
                    RUNTIME_CONTROL_KEY,
                    json.dumps(state, ensure_ascii=False, sort_keys=True),
                    utc_now_iso(),
                ),
            )
            conn.commit()
            return state
        except Exception:
            conn.rollback()
            raise


def request_runtime_pause() -> dict[str, Any]:
    def mutate(state: dict[str, Any]) -> dict[str, Any]:
        state["pause_requested"] = True
        state["pause_requested_at"] = (
            state.get("pause_requested_at") or utc_now_iso()
        )
        return state

    return _mutate_runtime_control(mutate)


def clear_runtime_pause() -> dict[str, Any]:
    def mutate(state: dict[str, Any]) -> dict[str, Any]:
        state["pause_requested"] = False
        state["pause_requested_at"] = None
        return state

    return _mutate_runtime_control(mutate)


def set_update_new_work_gate(
    blocked: bool,
    *,
    update_request_id: str | None = None,
) -> dict[str, Any]:
    """Persist the updater's new-work barrier without touching an active Flow."""

    clean_request_id = str(update_request_id or "").strip() or None

    def mutate(state: dict[str, Any]) -> dict[str, Any]:
        active_request_id = str(state.get("update_request_id") or "").strip() or None
        if (
            not blocked
            and clean_request_id is not None
            and active_request_id is not None
            and active_request_id != clean_request_id
        ):
            # A late result reconciler from an older update must never reopen
            # intake for a newer request.  Returning the unchanged state makes
            # the compare-and-clear operation idempotent and fail closed.
            return state
        state["update_no_new_work"] = bool(blocked)
        state["update_request_id"] = clean_request_id if blocked else None
        return state

    return _mutate_runtime_control(mutate)


def begin_runtime_flow(flow_id: str, flow_kind: str) -> dict[str, Any]:
    clean_flow_id = str(flow_id or "").strip()
    if not clean_flow_id or flow_kind not in {"task", "c2_read", "chat_reply"}:
        raise ValueError("RUNTIME_INFLIGHT_FLOW_INVALID")

    def mutate(state: dict[str, Any]) -> dict[str, Any]:
        existing = str(state.get("inflight_flow_id") or "")
        if existing and existing != clean_flow_id:
            raise ValueError("RUNTIME_INFLIGHT_FLOW_CONFLICT")
        state.update(
            {
                "inflight_flow_id": clean_flow_id,
                "inflight_flow_kind": flow_kind,
                "inflight_started_at": (
                    state.get("inflight_started_at") or utc_now_iso()
                ),
            }
        )
        return state

    return _mutate_runtime_control(mutate)


def finish_runtime_flow(flow_id: str) -> dict[str, Any]:
    clean_flow_id = str(flow_id or "").strip()

    def mutate(state: dict[str, Any]) -> dict[str, Any]:
        if str(state.get("inflight_flow_id") or "") != clean_flow_id:
            raise ValueError("RUNTIME_INFLIGHT_FLOW_MISMATCH")
        state.update(
            {
                "inflight_flow_id": None,
                "inflight_flow_kind": None,
                "inflight_started_at": None,
            }
        )
        return state

    return _mutate_runtime_control(mutate)


def claim_read_recheck(read_run_id: str, *, kind: str, evidence: dict[str, Any] | None = None) -> bool:
    """All continuity rereads share one durable claim; corrupt/existing rows stay spent."""
    if not str(read_run_id or "").strip():
        return False
    with db_connection() as conn:
        cursor = conn.execute(
            "INSERT OR IGNORE INTO c2_runtime_state (key,value,updated_at) VALUES (?,?,?)",
            (f"read_recheck:{read_run_id}", json.dumps({"read_run_id": read_run_id,
                "kind": kind, "consumed": True, "evidence": evidence or {}}, ensure_ascii=False), utc_now_iso()),
        )
        conn.commit()
        return cursor.rowcount == 1


def save_c2_state(key: str, value: dict[str, Any]) -> None:
    clean_key = str(key or "").strip()
    if not clean_key:
        return
    with db_connection() as conn:
        conn.execute(
            """
            INSERT INTO c2_runtime_state (key, value, updated_at)
            VALUES (?, ?, ?)
            ON CONFLICT(key) DO UPDATE SET
              value = excluded.value,
              updated_at = excluded.updated_at
            """,
            (clean_key, json.dumps(value, ensure_ascii=False), utc_now_iso()),
        )
        conn.commit()


def load_c2_state(key: str) -> dict[str, Any]:
    clean_key = str(key or "").strip()
    if not clean_key:
        return {}
    with db_connection() as conn:
        row = conn.execute("SELECT value FROM c2_runtime_state WHERE key = ?", (clean_key,)).fetchone()
    if not row:
        return {}
    try:
        payload = json.loads(row["value"])
    except json.JSONDecodeError as exc:
        from .failure_evidence import record_capture_failure

        record_capture_failure("storage.load_c2_state", exc)
        return {}
    return payload if isinstance(payload, dict) else {}


def update_c2_state_atomic(
    key: str,
    updater: Callable[[dict[str, Any]], tuple[dict[str, Any], T]],
) -> T:
    """Read, update and persist one C2 state row under one write lock.

    Identity sequence allocation uses this path so concurrent reader threads
    cannot observe the same ``next_sequence`` value.
    """

    clean_key = str(key or "").strip()
    if not clean_key:
        raise ValueError("C2_STATE_KEY_MISSING")
    with db_connection() as conn:
        conn.execute("BEGIN IMMEDIATE")
        row = conn.execute(
            "SELECT value FROM c2_runtime_state WHERE key = ?",
            (clean_key,),
        ).fetchone()
        current: dict[str, Any] = {}
        if row:
            try:
                decoded = json.loads(row["value"])
            except (TypeError, json.JSONDecodeError):
                decoded = {}
            if isinstance(decoded, dict):
                current = decoded
        updated, result = updater(current)
        if not isinstance(updated, dict):
            raise ValueError("C2_STATE_UPDATE_INVALID")
        conn.execute(
            """
            INSERT INTO c2_runtime_state (key, value, updated_at)
            VALUES (?, ?, ?)
            ON CONFLICT(key) DO UPDATE SET
              value = excluded.value,
              updated_at = excluded.updated_at
            """,
            (
                clean_key,
                json.dumps(updated, ensure_ascii=False),
                utc_now_iso(),
            ),
        )
        conn.commit()
        return result


def clear_c2_state(key: str) -> None:
    clean_key = str(key or "").strip()
    if not clean_key:
        return
    with db_connection() as conn:
        conn.execute("DELETE FROM c2_runtime_state WHERE key = ?", (clean_key,))
        conn.commit()


def legacy_media_recovery_cutover_at() -> str:
    state = load_c2_state(LEGACY_MEDIA_CUTOVER_KEY)
    return str(state.get("cutover_at") or "").strip()


def legacy_media_recovery_state_key(flow_id: str) -> str:
    clean_flow_id = str(flow_id or "").strip()
    if not clean_flow_id:
        raise ValueError("LEGACY_MEDIA_FLOW_ID_MISSING")
    return f"{LEGACY_MEDIA_RECOVERY_STATE_PREFIX}{clean_flow_id}"


def load_legacy_media_recovery(flow_id: str) -> dict[str, Any]:
    return load_c2_state(legacy_media_recovery_state_key(flow_id))


def save_legacy_media_recovery_decision(
    *,
    flow_id: str,
    legacy_record_digest: str,
    decision: str,
    conversation_id: str | None,
    record_summary: dict[str, Any],
) -> dict[str, Any]:
    """Persist one immutable legacy classification before any side effect."""

    clean_digest = str(legacy_record_digest or "").strip().lower()
    clean_decision = str(decision or "").strip()
    clean_conversation_id = str(conversation_id or "").strip()
    if not re.fullmatch(r"[0-9a-f]{64}", clean_digest):
        raise ValueError("LEGACY_MEDIA_RECORD_DIGEST_INVALID")
    if clean_decision not in {
        "legacy_cancelled_before_trigger",
        "legacy_proven_identity_migration",
        "legacy_identity_unresolved_handoff",
        "legacy_owner_unknown_incident",
    }:
        raise ValueError("LEGACY_MEDIA_RECOVERY_DECISION_INVALID")
    if (
        clean_decision == "legacy_identity_unresolved_handoff"
        and not clean_conversation_id
    ):
        raise ValueError("LEGACY_MEDIA_RECOVERY_CONVERSATION_MISSING")
    now = utc_now_iso()

    def update(current: dict[str, Any]) -> tuple[dict[str, Any], dict[str, Any]]:
        if current:
            if (
                str(current.get("legacy_record_digest") or "").strip()
                != clean_digest
                or str(current.get("decision") or "").strip()
                != clean_decision
                or str(current.get("conversation_id") or "").strip()
                != clean_conversation_id
            ):
                raise ValueError("LEGACY_MEDIA_RECOVERY_DECISION_COLLISION")
            return current, current
        persisted = {
            "schema_version": 1,
            "flow_id": str(flow_id or "").strip(),
            "legacy_record_digest": clean_digest,
            "decision": clean_decision,
            "conversation_id": clean_conversation_id or None,
            "record_summary": dict(record_summary or {}),
            "status": "classified",
            "attempt_count": 0,
            "next_attempt_at": None,
            "last_error": None,
            "classified_at": now,
            "backend_confirmed_at": None,
            "archived_at": None,
        }
        return persisted, persisted

    return update_c2_state_atomic(
        legacy_media_recovery_state_key(flow_id),
        update,
    )


def mark_legacy_media_recovery_retry(
    flow_id: str,
    *,
    error_code: str,
) -> dict[str, Any]:
    """Persist retry/backoff without changing the frozen classification."""

    def update(current: dict[str, Any]) -> tuple[dict[str, Any], dict[str, Any]]:
        if not current:
            raise ValueError("LEGACY_MEDIA_RECOVERY_DECISION_MISSING")
        attempt_count = int(current.get("attempt_count") or 0) + 1
        updated = {
            **current,
            "status": "retry_waiting",
            "attempt_count": attempt_count,
            "next_attempt_at": _next_attempt_iso(attempt_count),
            "last_error": str(error_code or "LEGACY_MEDIA_RECOVERY_RETRY"),
        }
        return updated, updated

    return update_c2_state_atomic(
        legacy_media_recovery_state_key(flow_id),
        update,
    )


def mark_legacy_media_recovery_manual_review(
    flow_id: str,
    *,
    error_code: str,
    error_detail: dict[str, Any] | None = None,
) -> dict[str, Any]:
    """Stop automatic retry after a permanent contract/response failure."""

    now = utc_now_iso()

    def update(current: dict[str, Any]) -> tuple[dict[str, Any], dict[str, Any]]:
        if not current:
            raise ValueError("LEGACY_MEDIA_RECOVERY_DECISION_MISSING")
        if current.get("status") in {"backend_confirmed", "archived"}:
            raise ValueError("LEGACY_MEDIA_RECOVERY_ALREADY_CONFIRMED")
        updated = {
            **current,
            "status": "manual_review_required",
            "next_attempt_at": None,
            "last_error": str(
                error_code or "LEGACY_MEDIA_RECOVERY_PERMANENT_FAILURE"
            ),
            "manual_review_detail": dict(error_detail or {}),
            "manual_review_required_at": (
                current.get("manual_review_required_at") or now
            ),
        }
        return updated, updated

    return update_c2_state_atomic(
        legacy_media_recovery_state_key(flow_id),
        update,
    )


def mark_legacy_media_recovery_confirmed(
    flow_id: str,
    *,
    backend_result: dict[str, Any] | None = None,
) -> dict[str, Any]:
    now = utc_now_iso()

    def update(current: dict[str, Any]) -> tuple[dict[str, Any], dict[str, Any]]:
        if not current:
            raise ValueError("LEGACY_MEDIA_RECOVERY_DECISION_MISSING")
        result = dict(backend_result or {})
        decision = str(current.get("decision") or "").strip()
        confirmed_resolution = str(result.get("resolution") or "").strip()
        allowed_resolutions = {decision}
        if decision == "legacy_identity_unresolved_handoff":
            allowed_resolutions.add("legacy_owner_unknown_incident")
        if (
            result.get("confirmed") is not True
            or str(result.get("legacy_record_digest") or "").strip()
            != str(current.get("legacy_record_digest") or "").strip()
            or confirmed_resolution not in allowed_resolutions
        ):
            raise ValueError("LEGACY_MEDIA_RECOVERY_CONFIRMATION_INVALID")
        updated = {
            **current,
            "status": "backend_confirmed",
            "next_attempt_at": None,
            "last_error": None,
            "backend_result": result,
            "backend_confirmed_at": (
                current.get("backend_confirmed_at") or now
            ),
        }
        return updated, updated

    return update_c2_state_atomic(
        legacy_media_recovery_state_key(flow_id),
        update,
    )


_OUTBOX_FORBIDDEN_KEYS = set(
    (c2_contract_v3().get("image_persistence_policy") or {}).get("forbidden_field_names") or []
)

_OUTBOX_FORBIDDEN_KEY_PREFIXES = IMAGE_FORBIDDEN_FIELD_PREFIXES


def _assert_outbox_text_only(value: Any, *, path: str = "payload") -> None:
    if isinstance(value, dict):
        for key, child in value.items():
            normalized = str(key).strip().lower()
            if normalized in _OUTBOX_FORBIDDEN_KEYS or normalized.startswith(_OUTBOX_FORBIDDEN_KEY_PREFIXES):
                raise ValueError(f"C2_OUTBOX_FORBIDDEN_IMAGE_FIELD:{path}.{key}")
            _assert_outbox_text_only(child, path=f"{path}.{key}")
        return
    if isinstance(value, list):
        for index, child in enumerate(value):
            _assert_outbox_text_only(child, path=f"{path}[{index}]")
        return
    if isinstance(value, str):
        compact = value.strip().lower()
        image_context = any(token in path.lower() for token in ("image", "vision", "thumbnail", "asset"))
        if compact.startswith("data:image/") or (image_context and (compact.startswith("file://") or re.match(r"^[a-z]:[\\/]", compact))):
            raise ValueError(f"C2_OUTBOX_FORBIDDEN_IMAGE_VALUE:{path}")
        return
    if value is None or isinstance(value, (bool, int, float)):
        return
    raise ValueError(f"C2_OUTBOX_NON_JSON_VALUE:{path}")


def load_c2_ledger_entry(conversation_id: str, source_message_key: str) -> dict[str, Any] | None:
    with db_connection() as conn:
        row = conn.execute(
            """
            SELECT conversation_id, source_message_key, dedupe_key, message_type,
                   origin_read_run_id, terminal_state, ingest_state, result_json,
                   first_seen_at, updated_at
            FROM c2_message_ledger
            WHERE conversation_id = ? AND source_message_key = ?
            """,
            (str(conversation_id), str(source_message_key)),
        ).fetchone()
    if not row:
        return None
    item = dict(row)
    try:
        item["result"] = json.loads(item.pop("result_json") or "{}")
    except json.JSONDecodeError:
        item["result"] = {}
    return item


def list_c2_ledger_entries(
    conversation_id: str,
    *,
    message_type: str | None = None,
    ingest_state: str | None = None,
) -> list[dict[str, Any]]:
    clauses = ["conversation_id = ?"]
    values: list[Any] = [str(conversation_id)]
    if message_type:
        clauses.append("message_type = ?")
        values.append(str(message_type))
    if ingest_state:
        clauses.append("ingest_state = ?")
        values.append(str(ingest_state))
    with db_connection() as conn:
        rows = conn.execute(
            f"""
            SELECT conversation_id, source_message_key, dedupe_key, message_type,
                   origin_read_run_id, terminal_state, ingest_state, result_json,
                   first_seen_at, updated_at
            FROM c2_message_ledger
            WHERE {' AND '.join(clauses)}
            ORDER BY first_seen_at ASC, source_message_key ASC
            """,
            values,
        ).fetchall()
    result: list[dict[str, Any]] = []
    for row in rows:
        item = dict(row)
        try:
            item["result"] = json.loads(
                item.pop("result_json") or "{}"
            )
        except json.JSONDecodeError:
            item["result"] = {}
        result.append(item)
    return result


def list_waiting_c2_ledger_conversation_ids(
    *,
    message_type: str | None = None,
) -> list[str]:
    clauses = ["ingest_state = 'waiting'"]
    values: list[Any] = []
    if message_type:
        clauses.append("message_type = ?")
        values.append(str(message_type))
    with db_connection() as conn:
        rows = conn.execute(
            f"""
            SELECT conversation_id, result_json, first_seen_at
            FROM c2_message_ledger
            WHERE {' AND '.join(clauses)}
            ORDER BY first_seen_at ASC, conversation_id ASC
            """,
            values,
        ).fetchall()
    ordered: list[str] = []
    seen: set[str] = set()
    for row in rows:
        conversation_id = str(row["conversation_id"] or "").strip()
        if not conversation_id or conversation_id in seen:
            continue
        try:
            result = json.loads(row["result_json"] or "{}")
        except json.JSONDecodeError:
            result = {}
        if not isinstance(result.get("replayable_observation"), dict):
            continue
        ordered.append(conversation_id)
        seen.add(conversation_id)
    return ordered


def save_c2_ledger_terminal(
    *,
    conversation_id: str,
    source_message_key: str,
    origin_read_run_id: str,
    dedupe_key: str | None,
    message_type: str,
    terminal_state: str,
    ingest_state: str,
    result: dict[str, Any] | None = None,
) -> None:
    clean_origin_read_run_id = str(origin_read_run_id or "").strip()
    if not clean_origin_read_run_id:
        raise ValueError("C2_LEDGER_ORIGIN_READ_RUN_ID_MISSING")
    if terminal_state not in {"completed", "failed", "ignored"}:
        raise ValueError("C2_LEDGER_TERMINAL_STATE_INVALID")
    if ingest_state not in {
        "not_required",
        "waiting",
        "confirmed",
    }:
        raise ValueError("C2_LEDGER_INGEST_STATE_INVALID")
    _assert_outbox_text_only(result or {}, path="ledger_result")
    now = utc_now_iso()
    with db_connection() as conn:
        existing_origin = conn.execute(
            """
            SELECT origin_read_run_id FROM c2_message_ledger
            WHERE conversation_id = ? AND source_message_key = ?
            """,
            (str(conversation_id), str(source_message_key)),
        ).fetchone()
        if (
            existing_origin
            and str(existing_origin["origin_read_run_id"] or "").strip()
            and str(existing_origin["origin_read_run_id"]).strip()
            != clean_origin_read_run_id
        ):
            raise ValueError("C2_LEDGER_ORIGIN_READ_RUN_ID_CONFLICT")
        conn.execute(
            """
            INSERT INTO c2_message_ledger (
              conversation_id, source_message_key, origin_read_run_id,
              dedupe_key, message_type,
              terminal_state, ingest_state, result_json, first_seen_at, updated_at
            ) VALUES (?, ?, ?, ?, ?, ?, ?, ?, ?, ?)
            ON CONFLICT(conversation_id, source_message_key) DO UPDATE SET
              origin_read_run_id = CASE
                WHEN c2_message_ledger.origin_read_run_id = ''
                THEN excluded.origin_read_run_id
                ELSE c2_message_ledger.origin_read_run_id
              END,
              dedupe_key = COALESCE(excluded.dedupe_key, c2_message_ledger.dedupe_key),
              message_type = excluded.message_type,
              terminal_state = excluded.terminal_state,
              ingest_state = excluded.ingest_state,
              result_json = excluded.result_json,
              updated_at = excluded.updated_at
            """,
            (
                str(conversation_id),
                str(source_message_key),
                clean_origin_read_run_id,
                str(dedupe_key or "") or None,
                str(message_type),
                terminal_state,
                ingest_state,
                json.dumps(result or {}, ensure_ascii=False, separators=(",", ":")),
                now,
                now,
            ),
        )
        rows = conn.execute(
            """
            SELECT source_message_key FROM c2_message_ledger
            WHERE conversation_id = ? AND ingest_state = 'confirmed'
            ORDER BY updated_at DESC
            LIMIT -1 OFFSET ?
            """,
            (str(conversation_id), MAX_C2_LEDGER_ROWS_PER_CONVERSATION),
        ).fetchall()
        if rows:
            conn.executemany(
                "DELETE FROM c2_message_ledger WHERE conversation_id = ? AND source_message_key = ?",
                [(str(conversation_id), str(row["source_message_key"])) for row in rows],
            )
        conn.commit()


def reconcile_waiting_c2_ledger_from_confirmed_action(
    *,
    conversation_id: str,
    source_message_key: str,
    origin_read_run_id: str,
    message_type: str,
    completed_result: dict[str, Any],
) -> bool:
    """Repair one pre-ack failed Ledger from a confirmed physical Journal.

    This is deliberately narrower than ``save_c2_ledger_terminal``.  It is
    only legal while the old local result is still waiting for backend ack;
    backend-confirmed facts and every completed->failed transition remain
    immutable.  The previous failed payload is retained inside the repaired
    result so incident evidence is not destroyed.
    """

    clean_conversation_id = str(conversation_id or "").strip()
    clean_source_key = str(source_message_key or "").strip()
    clean_origin = str(origin_read_run_id or "").strip()
    clean_message_type = str(message_type or "").strip().lower()
    if not all(
        (
            clean_conversation_id,
            clean_source_key,
            clean_origin,
            clean_message_type,
        )
    ):
        raise ValueError("C2_LEDGER_RECONCILIATION_IDENTITY_MISSING")
    if clean_message_type not in {"voice", "image"}:
        raise ValueError("C2_LEDGER_RECONCILIATION_ACTION_KIND_INVALID")
    if str(completed_result.get("state") or "").strip() != "completed":
        raise ValueError("C2_LEDGER_RECONCILIATION_RESULT_INVALID")
    _assert_outbox_text_only(
        completed_result,
        path="ledger_reconciliation_result",
    )
    now = utc_now_iso()
    with db_connection() as conn:
        try:
            conn.execute("BEGIN IMMEDIATE")
            row = conn.execute(
                """
                SELECT origin_read_run_id, message_type, terminal_state,
                       ingest_state, result_json
                FROM c2_message_ledger
                WHERE conversation_id = ? AND source_message_key = ?
                """,
                (clean_conversation_id, clean_source_key),
            ).fetchone()
            if not row:
                conn.rollback()
                return False
            if str(row["origin_read_run_id"] or "").strip() != clean_origin:
                raise ValueError("C2_LEDGER_ORIGIN_READ_RUN_ID_CONFLICT")
            if str(row["message_type"] or "").strip().lower() != clean_message_type:
                raise ValueError("C2_LEDGER_RECONCILIATION_ACTION_KIND_CONFLICT")
            old_terminal = str(row["terminal_state"] or "").strip()
            old_ingest = str(row["ingest_state"] or "").strip()
            if old_terminal != "failed" or old_ingest != "waiting":
                raise ValueError("C2_LEDGER_RECONCILIATION_NOT_ALLOWED")
            try:
                previous_result = json.loads(row["result_json"] or "{}")
            except (json.JSONDecodeError, TypeError) as exc:
                raise ValueError("C2_LEDGER_RECONCILIATION_OLD_RESULT_INVALID") from exc
            if not isinstance(previous_result, dict):
                raise ValueError("C2_LEDGER_RECONCILIATION_OLD_RESULT_INVALID")
            reconciled_result = {
                **dict(completed_result),
                "terminal_reconciliation": {
                    "schema_version": 1,
                    "basis": "confirmed_physical_action_journal",
                    "previous_terminal_state": old_terminal,
                    "previous_ingest_state": old_ingest,
                    "previous_result": previous_result,
                    "reconciled_at": now,
                },
            }
            _assert_outbox_text_only(
                reconciled_result,
                path="ledger_reconciled_result",
            )
            cursor = conn.execute(
                """
                UPDATE c2_message_ledger
                SET terminal_state = 'completed', result_json = ?,
                    updated_at = ?
                WHERE conversation_id = ? AND source_message_key = ?
                  AND origin_read_run_id = ? AND message_type = ?
                  AND terminal_state = 'failed' AND ingest_state = 'waiting'
                """,
                (
                    json.dumps(
                        reconciled_result,
                        ensure_ascii=False,
                        separators=(",", ":"),
                    ),
                    now,
                    clean_conversation_id,
                    clean_source_key,
                    clean_origin,
                    clean_message_type,
                ),
            )
            if cursor.rowcount != 1:
                raise ValueError("C2_LEDGER_RECONCILIATION_RACE")
            conn.commit()
            return True
        except Exception:
            conn.rollback()
            raise


def mark_c2_ledger_ingested(conversation_id: str, source_message_keys: list[str]) -> None:
    keys = [str(value).strip() for value in source_message_keys if str(value).strip()]
    if not keys:
        return
    now = utc_now_iso()
    with db_connection() as conn:
        conn.executemany(
            """
            UPDATE c2_message_ledger
            SET ingest_state = 'confirmed', updated_at = ?
            WHERE conversation_id = ? AND source_message_key = ?
            """,
            [(now, str(conversation_id), key) for key in keys],
        )
        conn.commit()


def mark_c2_ledger_rejected(conversation_id: str, source_message_keys: list[str]) -> None:
    keys = [str(value).strip() for value in source_message_keys if str(value).strip()]
    if not keys:
        return
    now = utc_now_iso()
    with db_connection() as conn:
        conn.executemany(
            """
            UPDATE c2_message_ledger
            SET terminal_state = 'failed', ingest_state = 'not_required', updated_at = ?
            WHERE conversation_id = ? AND source_message_key = ?
            """,
            [(now, str(conversation_id), key) for key in keys],
        )
        conn.commit()


def terminate_waiting_c2_image_ledger(
    conversation_id: str,
    *,
    reason: str,
) -> int:
    """Close only waiting image facts after backend confirms target termination."""

    now = utc_now_iso()
    updates: list[tuple[str, str, str, str]] = []
    with db_connection() as conn:
        rows = conn.execute(
            """
            SELECT source_message_key, result_json
            FROM c2_message_ledger
            WHERE conversation_id = ?
              AND message_type = 'image'
              AND ingest_state = 'waiting'
            ORDER BY first_seen_at ASC, source_message_key ASC
            """,
            (str(conversation_id),),
        ).fetchall()
        for row in rows:
            try:
                result = json.loads(row["result_json"] or "{}")
            except json.JSONDecodeError:
                result = {}
            if not isinstance(result, dict):
                result = {}
            result["recovery"] = {
                "state": "target_terminated",
                "reason": str(reason or "backend_confirmed"),
                "confirmed_at": now,
            }
            _assert_outbox_text_only(result, path="ledger_result")
            updates.append(
                (
                    json.dumps(
                        result,
                        ensure_ascii=False,
                        separators=(",", ":"),
                    ),
                    now,
                    str(conversation_id),
                    str(row["source_message_key"]),
                )
            )
        if updates:
            conn.executemany(
                """
                UPDATE c2_message_ledger
                SET ingest_state = 'not_required',
                    result_json = ?,
                    updated_at = ?
                WHERE conversation_id = ?
                  AND source_message_key = ?
                  AND ingest_state = 'waiting'
                """,
                updates,
            )
        conn.commit()
    return len(updates)


def checkpoint_c2_action_outcomes(
    *,
    flow_id: str,
    conversation_id: str,
    origin_read_run_id: str,
    outcomes: list[dict[str, Any]],
) -> None:
    """Persist irreversible action facts before the flow can exit or crash."""

    normalized_flow_id = str(flow_id or "").strip()
    normalized_conversation_id = str(conversation_id or "").strip()
    normalized_origin_read_run_id = str(origin_read_run_id or "").strip()
    if (
        not normalized_flow_id
        or not normalized_conversation_id
        or not normalized_origin_read_run_id
    ):
        raise ValueError("C2_ACTION_JOURNAL_IDENTITY_MISSING")
    now = utc_now_iso()
    rows: list[tuple[str, str, str, str, str, str, str]] = []
    for outcome in outcomes:
        if not isinstance(outcome, dict):
            continue
        source_message_key = str(
            outcome.get("source_message_key") or ""
        ).strip()
        result = str(outcome.get("result") or "").strip().lower()
        if not source_message_key or result not in {"completed", "failed"}:
            continue
        _assert_outbox_text_only(
            outcome,
            path="c2_action_journal.outcome",
        )
        rows.append(
            (
                normalized_flow_id,
                normalized_conversation_id,
                source_message_key,
                normalized_origin_read_run_id,
                json.dumps(
                    outcome,
                    ensure_ascii=False,
                    separators=(",", ":"),
                ),
                now,
                now,
            )
        )
    if not rows:
        return
    with db_connection() as conn:
        for row in rows:
            existing = conn.execute(
                """
                SELECT origin_read_run_id FROM c2_action_journal
                WHERE flow_id = ? AND source_message_key = ?
                """,
                (row[0], row[2]),
            ).fetchone()
            if (
                existing
                and str(existing["origin_read_run_id"] or "").strip()
                and str(existing["origin_read_run_id"]).strip() != row[3]
            ):
                raise ValueError(
                    "C2_ACTION_JOURNAL_ORIGIN_READ_RUN_ID_CONFLICT"
                )
        conn.executemany(
            """
            INSERT INTO c2_action_journal (
              flow_id, conversation_id, source_message_key, origin_read_run_id,
              outcome_json, created_at, updated_at
            ) VALUES (?, ?, ?, ?, ?, ?, ?)
            ON CONFLICT(flow_id, source_message_key) DO UPDATE SET
              outcome_json = excluded.outcome_json,
              updated_at = excluded.updated_at
            """,
            rows,
        )
        conn.commit()


def list_c2_action_journal(
    conversation_id: str,
) -> list[dict[str, Any]]:
    with db_connection() as conn:
        rows = conn.execute(
            """
            SELECT flow_id, conversation_id, source_message_key,
                   origin_read_run_id, outcome_json, created_at, updated_at
            FROM c2_action_journal
            WHERE conversation_id = ?
            ORDER BY created_at ASC, source_message_key ASC
            """,
            (str(conversation_id),),
        ).fetchall()
    results: list[dict[str, Any]] = []
    for row in rows:
        item = dict(row)
        try:
            item["outcome"] = json.loads(
                item.pop("outcome_json") or "{}"
            )
        except json.JSONDecodeError:
            item["outcome"] = {}
        item["outcome"]["origin_read_run_id"] = str(
            item.get("origin_read_run_id") or ""
        )
        results.append(item)
    return results


def c2_flow_conversation_ids(read_run_id: str) -> list[str]:
    """Return durable conversation owners for one local C2 flow.

    Restart reconciliation must not guess a conversation from UI state.  The
    only admissible owners are the conversation ids already persisted by the
    Ledger, Outbox or action journal for the exact read run.
    """

    clean_read_run_id = str(read_run_id or "").strip()
    if not clean_read_run_id:
        return []
    with db_connection() as conn:
        rows = conn.execute(
            """
            SELECT conversation_id
            FROM c2_message_ledger
            WHERE origin_read_run_id = ?
            UNION
            SELECT conversation_id
            FROM c2_ingest_outbox
            WHERE operation = 'ingest' AND read_run_id = ?
            UNION
            SELECT conversation_id
            FROM c2_action_journal
            WHERE origin_read_run_id = ? OR flow_id = ?
            ORDER BY conversation_id ASC
            """,
            (
                clean_read_run_id,
                clean_read_run_id,
                clean_read_run_id,
                clean_read_run_id,
            ),
        ).fetchall()
    return sorted(
        {
            str(row["conversation_id"] or "").strip()
            for row in rows
            if str(row["conversation_id"] or "").strip()
        }
    )


def legacy_media_flow_snapshot(read_run_id: str) -> dict[str, Any]:
    """Load the immutable local facts used to classify one old media flow."""

    clean_read_run_id = str(read_run_id or "").strip()
    if not clean_read_run_id:
        raise ValueError("LEGACY_MEDIA_FLOW_ID_MISSING")
    with db_connection() as conn:
        ledger_rows = conn.execute(
            """
            SELECT conversation_id, source_message_key, origin_read_run_id,
                   dedupe_key, message_type, terminal_state, ingest_state,
                   result_json, first_seen_at
            FROM c2_message_ledger
            WHERE origin_read_run_id = ?
              AND message_type IN ('voice', 'image')
            ORDER BY conversation_id, source_message_key
            """,
            (clean_read_run_id,),
        ).fetchall()
        action_rows = conn.execute(
            """
            SELECT flow_id, conversation_id, source_message_key,
                   origin_read_run_id, outcome_json, created_at
            FROM c2_action_journal
            WHERE origin_read_run_id = ? OR flow_id = ?
            ORDER BY conversation_id, source_message_key
            """,
            (clean_read_run_id, clean_read_run_id),
        ).fetchall()
        outbox_rows = conn.execute(
            """
            SELECT outbox_id, conversation_id, authorization_revision,
                   read_run_id, payload_json, status, created_at
            FROM c2_ingest_outbox
            WHERE operation = 'ingest' AND read_run_id = ?
            ORDER BY outbox_id
            """,
            (clean_read_run_id,),
        ).fetchall()

    def decode_rows(
        rows: list[sqlite3.Row],
        *,
        json_column: str,
        decoded_column: str,
    ) -> list[dict[str, Any]]:
        decoded: list[dict[str, Any]] = []
        for row in rows:
            item = dict(row)
            try:
                value = json.loads(item.pop(json_column) or "{}")
            except (json.JSONDecodeError, TypeError):
                value = {}
            item[decoded_column] = value if isinstance(value, dict) else {}
            decoded.append(item)
        return decoded

    return {
        "flow_id": clean_read_run_id,
        "ledger": decode_rows(
            ledger_rows,
            json_column="result_json",
            decoded_column="result",
        ),
        "action_journal": decode_rows(
            action_rows,
            json_column="outcome_json",
            decoded_column="outcome",
        ),
        "outbox": decode_rows(
            outbox_rows,
            json_column="payload_json",
            decoded_column="payload",
        ),
    }


def flow_has_pre_cutover_media_records(read_run_id: str) -> bool:
    """Return whether SQLite facts predate the 0.9.31 recovery cutover."""

    clean_read_run_id = str(read_run_id or "").strip()
    cutover_at = legacy_media_recovery_cutover_at()
    if not clean_read_run_id or not cutover_at:
        return False
    with db_connection() as conn:
        row = conn.execute(
            """
            SELECT 1
            FROM (
              SELECT first_seen_at AS created_at
              FROM c2_message_ledger
              WHERE origin_read_run_id = ?
                AND message_type IN ('voice', 'image')
              UNION ALL
              SELECT created_at
              FROM c2_action_journal
              WHERE origin_read_run_id = ? OR flow_id = ?
              UNION ALL
              SELECT created_at
              FROM c2_ingest_outbox
              WHERE operation = 'ingest' AND read_run_id = ?
            ) AS legacy_candidates
            WHERE created_at < ?
            LIMIT 1
            """,
            (
                clean_read_run_id,
                clean_read_run_id,
                clean_read_run_id,
                clean_read_run_id,
                cutover_at,
            ),
        ).fetchone()
    return row is not None


def archive_legacy_media_flow_records(
    flow_id: str,
    *,
    legacy_record_digest: str,
    resolution: str,
    backend_result: dict[str, Any] | None = None,
) -> dict[str, Any]:
    """Atomically terminalize old local facts after the frozen exit is safe."""

    clean_flow_id = str(flow_id or "").strip()
    clean_digest = str(legacy_record_digest or "").strip().lower()
    state_key = legacy_media_recovery_state_key(clean_flow_id)
    now = utc_now_iso()
    with db_connection() as conn:
        try:
            conn.execute("BEGIN IMMEDIATE")
            state_row = conn.execute(
                "SELECT value FROM c2_runtime_state WHERE key = ?",
                (state_key,),
            ).fetchone()
            if not state_row:
                raise ValueError("LEGACY_MEDIA_RECOVERY_DECISION_MISSING")
            try:
                state = json.loads(state_row["value"] or "{}")
            except (json.JSONDecodeError, TypeError) as exc:
                raise ValueError("LEGACY_MEDIA_RECOVERY_STATE_INVALID") from exc
            if str(state.get("legacy_record_digest") or "").strip() != clean_digest:
                raise ValueError("LEGACY_MEDIA_RECOVERY_DECISION_COLLISION")
            decision = str(state.get("decision") or "").strip()
            clean_resolution = str(resolution or "").strip()
            allowed_resolutions = {decision}
            if decision == "legacy_identity_unresolved_handoff":
                allowed_resolutions.add("legacy_owner_unknown_incident")
            if clean_resolution not in allowed_resolutions:
                raise ValueError("LEGACY_MEDIA_RECOVERY_DECISION_COLLISION")
            if (
                decision != "legacy_proven_identity_migration"
                and str(state.get("status") or "").strip()
                not in {"backend_confirmed", "archived"}
            ):
                raise ValueError(
                    "LEGACY_MEDIA_RECOVERY_BACKEND_CONFIRMATION_MISSING"
                )

            ledger_rows = conn.execute(
                """
                SELECT conversation_id, source_message_key, result_json
                FROM c2_message_ledger
                WHERE origin_read_run_id = ?
                  AND message_type IN ('voice', 'image')
                  AND ingest_state != 'confirmed'
                """,
                (clean_flow_id,),
            ).fetchall()
            for row in ledger_rows:
                try:
                    result = json.loads(row["result_json"] or "{}")
                except (json.JSONDecodeError, TypeError):
                    result = {}
                if not isinstance(result, dict):
                    result = {}
                result["legacy_media_recovery"] = {
                    "state": "archived",
                    "resolution": clean_resolution,
                    "legacy_record_digest": clean_digest,
                    "archived_at": now,
                }
                conn.execute(
                    """
                    UPDATE c2_message_ledger
                    SET ingest_state = 'not_required',
                        result_json = ?, updated_at = ?
                    WHERE conversation_id = ? AND source_message_key = ?
                    """,
                    (
                        json.dumps(
                            result,
                            ensure_ascii=False,
                            separators=(",", ":"),
                        ),
                        now,
                        str(row["conversation_id"]),
                        str(row["source_message_key"]),
                    ),
                )
            conn.execute(
                "DELETE FROM c2_action_journal "
                "WHERE origin_read_run_id = ? OR flow_id = ?",
                (clean_flow_id, clean_flow_id),
            )
            conn.execute(
                "DELETE FROM c2_ingest_outbox WHERE operation = 'ingest' AND read_run_id = ?",
                (clean_flow_id,),
            )
            archived = {
                **state,
                "status": "archived",
                "next_attempt_at": None,
                "last_error": None,
                "backend_result": dict(
                    backend_result
                    if backend_result is not None
                    else state.get("backend_result") or {}
                ),
                "backend_confirmed_at": (
                    state.get("backend_confirmed_at")
                    or (now if backend_result is not None else None)
                ),
                "archived_at": state.get("archived_at") or now,
            }
            conn.execute(
                "UPDATE c2_runtime_state SET value = ?, updated_at = ? "
                "WHERE key = ?",
                (
                    json.dumps(
                        archived,
                        ensure_ascii=False,
                        separators=(",", ":"),
                    ),
                    now,
                    state_key,
                ),
            )
            conn.commit()
            return archived
        except Exception:
            conn.rollback()
            raise


def clear_c2_action_journal(flow_id: str) -> None:
    with db_connection() as conn:
        conn.execute(
            "DELETE FROM c2_action_journal WHERE flow_id = ?",
            (str(flow_id),),
        )
        conn.commit()


_OUTBOX_BATCH_NAMESPACE = "chejin:c2-local-outbox:v1"
_OUTBOX_IMMUTABLE_MESSAGE_FIELDS = (
    "source_message_key",
    "dedupe_key",
    "sender_role_hint",
    "message_type",
    "content",
    "item_state",
    "flow_state",
)
_OUTBOX_STABLE_VOICE_META_FIELDS = (
    "state",
    "action_phase",
    "ui_action_performed",
    "business_state",
    "business_result_confirmed",
    "canonical_voice_action_id",
    "voice_action_stage",
    "selected_pre_observation_id",
    "selected_action_token",
    "selected_target_fingerprint",
    "message_viewport_change_digest",
    "reserved_worker_stable_id",
    "transcript_binding_status",
    "transcript_binding_method",
    "binding_candidate_count",
    "native_source_message_id",
    "confirmed_action_mapping",
)
_OUTBOX_STABLE_IMAGE_UNDERSTANDING_FIELDS = (
    "schema_version",
    "enabled",
    "applied",
    "adoptable",
    "reason",
    "vision_summary",
    "image_ocr_text",
    "classification",
    "entities",
    "intent_hints",
    "bridge",
    "catalog_alignment",
)


def _canonical_json(value: Any) -> str:
    return json.dumps(
        value,
        ensure_ascii=False,
        sort_keys=True,
        separators=(",", ":"),
    )


def _sorted_unique_strings(values: Any) -> list[str]:
    return sorted(
        {
            str(value or "").strip()
            for value in (values if isinstance(values, list) else [])
            if str(value or "").strip()
        }
    )


def _c2_outbox_message_keys(payload: dict[str, Any]) -> list[str]:
    evidence = (
        payload.get("evidence")
        if isinstance(payload.get("evidence"), dict)
        else {}
    )
    partition = (
        evidence.get("ingest_partition")
        if isinstance(evidence.get("ingest_partition"), dict)
        else {}
    )
    expected_keys = partition.get("expected_source_message_keys")
    if isinstance(expected_keys, list):
        return _sorted_unique_strings(expected_keys)
    return _sorted_unique_strings(
        [
            item.get("source_message_key")
            for item in (payload.get("messages") or [])
            if isinstance(item, dict)
        ]
    )


def c2_outbox_batch_key(payload: dict[str, Any]) -> str:
    """Return the deterministic local identity for one immutable fact set."""

    evidence = (
        payload.get("evidence")
        if isinstance(payload.get("evidence"), dict)
        else {}
    )
    message_keys = _c2_outbox_message_keys(payload)
    flow_gate_errors = _sorted_unique_strings(
        evidence.get("flow_gate_errors")
    )
    authorization_scope = str(
        payload.get("authorization_scope") or ""
    ).strip()
    if message_keys:
        payload_kind = "messages"
    elif authorization_scope == "fact_settlement":
        payload_kind = "fact_settlement"
    elif flow_gate_errors:
        payload_kind = "flow_gate"
    else:
        payload_kind = "control_read"

    def evidence_or_payload(key: str) -> str:
        return str(evidence.get(key) or payload.get(key) or "").strip()

    flow_gate_identity_key = evidence_or_payload(
        "flow_gate_identity_key"
    ) or "\n".join(flow_gate_errors)
    control_key = ""
    if payload_kind == "control_read":
        control_key = ":".join(
            (
                evidence_or_payload("authorization_read_reason"),
                evidence_or_payload("continuation_batch_id"),
                evidence_or_payload("recall_cycle_id"),
            )
        )
    seed = {
        "namespace": _OUTBOX_BATCH_NAMESPACE,
        "conversation_id": str(
            payload.get("conversation_id") or ""
        ).strip(),
        "read_run_id": str(payload.get("read_run_id") or "").strip(),
        "payload_kind": payload_kind,
        "source_message_keys": message_keys,
        "flow_gate_identity_key": flow_gate_identity_key,
        "recovery_transaction_id": evidence_or_payload(
            "recovery_transaction_id"
        ),
        "source_message_key_digest": evidence_or_payload(
            "source_message_key_digest"
        ),
        "control_key": control_key,
    }
    return hashlib.sha256(
        _canonical_json(seed).encode("utf-8")
    ).hexdigest()


def c2_outbox_id(payload: dict[str, Any]) -> str:
    read_run_id = str(payload.get("read_run_id") or "").strip()
    evidence = (
        payload.get("evidence")
        if isinstance(payload.get("evidence"), dict)
        else {}
    )
    partition = (
        evidence.get("ingest_partition")
        if isinstance(evidence.get("ingest_partition"), dict)
        else {}
    )
    partition_index = int(partition.get("index") or 0)
    base = (
        f"c2-outbox:{read_run_id}:batch-{c2_outbox_batch_key(payload)}"
    )
    return f"{base}:part-{partition_index}" if partition_index > 0 else base


def _stable_media_fact(message: dict[str, Any]) -> dict[str, Any]:
    raw_payload = (
        message.get("raw_payload")
        if isinstance(message.get("raw_payload"), dict)
        else {}
    )
    voice_meta = (
        raw_payload.get("voice_transcription_meta")
        if isinstance(raw_payload.get("voice_transcription_meta"), dict)
        else {}
    )
    image_understanding = (
        raw_payload.get("customer_image_understanding")
        if isinstance(
            raw_payload.get("customer_image_understanding"), dict
        )
        else {}
    )
    stable: dict[str, Any] = {}
    if voice_meta:
        stable["voice_transcription_meta"] = {
            key: voice_meta.get(key)
            for key in _OUTBOX_STABLE_VOICE_META_FIELDS
            if key in voice_meta
        }
    if image_understanding:
        stable["customer_image_understanding"] = {
            key: image_understanding.get(key)
            for key in _OUTBOX_STABLE_IMAGE_UNDERSTANDING_FIELDS
            if key in image_understanding
        }
    if "visual_bridge_input" in raw_payload:
        stable["visual_bridge_input"] = raw_payload.get(
            "visual_bridge_input"
        )
    for key in ("error_code", "reason_detail"):
        if key in raw_payload:
            stable[key] = raw_payload.get(key)
    return stable


def _c2_outbox_immutable_fact_digest(payload: dict[str, Any]) -> str:
    messages = []
    for item in (payload.get("messages") or []):
        if not isinstance(item, dict):
            continue
        messages.append(
            {
                **{
                    key: item.get(key)
                    for key in _OUTBOX_IMMUTABLE_MESSAGE_FIELDS
                },
                "stable_media_result": _stable_media_fact(item),
            }
        )
    messages.sort(
        key=lambda item: (
            str(item.get("source_message_key") or ""),
            _canonical_json(item),
        )
    )
    return hashlib.sha256(
        _canonical_json(messages).encode("utf-8")
    ).hexdigest()


def _assert_existing_outbox_fact_matches(
    existing_payload_json: str,
    payload: dict[str, Any],
) -> None:
    try:
        existing_payload = json.loads(existing_payload_json or "{}")
    except json.JSONDecodeError as exc:
        raise ValueError("C2_OUTBOX_LOGICAL_FACT_COLLISION") from exc
    if _c2_outbox_immutable_fact_digest(
        existing_payload
    ) != _c2_outbox_immutable_fact_digest(payload):
        raise ValueError("C2_OUTBOX_LOGICAL_FACT_COLLISION")


def enqueue_c2_outbox(payload: dict[str, Any]) -> str:
    _assert_outbox_text_only(payload)
    read_run_id = str(payload.get("read_run_id") or "").strip()
    conversation_id = str(payload.get("conversation_id") or "").strip()
    authorization_revision = str(payload.get("authorization_revision") or "").strip()
    if not read_run_id or not conversation_id or not authorization_revision:
        raise ValueError("C2_OUTBOX_IDENTITY_MISSING")
    outbox_id = c2_outbox_id(payload)
    now = utc_now_iso()
    encoded = json.dumps(payload, ensure_ascii=False, separators=(",", ":"))
    with db_connection() as conn:
        cursor = conn.execute(
            """
            INSERT INTO c2_ingest_outbox (
              outbox_id, conversation_id, authorization_revision, read_run_id,
              payload_json, status, attempt_count, created_at, updated_at
            ) VALUES (?, ?, ?, ?, ?, 'waiting', 0, ?, ?)
            ON CONFLICT(outbox_id) DO NOTHING
            """,
            (
                outbox_id,
                conversation_id,
                authorization_revision,
                read_run_id,
                encoded,
                now,
                now,
            ),
        )
        if cursor.rowcount == 0:
            existing = conn.execute(
                "SELECT payload_json FROM c2_ingest_outbox WHERE operation = 'ingest' AND outbox_id = ?",
                (outbox_id,),
            ).fetchone()
            if not existing:
                raise ValueError("C2_OUTBOX_LOGICAL_FACT_COLLISION")
            _assert_existing_outbox_fact_matches(
                str(existing["payload_json"] or "{}"),
                payload,
            )
        conn.commit()
    return outbox_id


def list_c2_outbox_waiting(
    limit: int = 20, *, read_run_id: str | None = None,
) -> list[dict[str, Any]]:
    now = utc_now_iso()
    with db_connection() as conn:
        rows = conn.execute(
            """
            SELECT outbox_id, conversation_id, authorization_revision, read_run_id,
                   payload_json, operation, status, attempt_count, refresh_attempt_count,
                   last_error, next_attempt_at, created_at, updated_at
            FROM c2_ingest_outbox
            WHERE (status IN (
              'waiting', 'retry_waiting', 'refresh_pending',
              'rebuild_pending', 'split_pending', 'capability_paused'
            ) OR (operation='historical_text_correction' AND status='correction_rejected'
                AND NOT EXISTS (SELECT 1 FROM c2_runtime_state s
                    WHERE s.key='ocr_correction_resolution:' || c2_ingest_outbox.outbox_id)))
              AND (next_attempt_at IS NULL OR next_attempt_at <= ?)
              AND (? IS NULL OR (operation = 'ingest' AND read_run_id = ?))
            ORDER BY created_at ASC
            LIMIT ?
            """,
            (now, read_run_id, read_run_id, max(1, int(limit))),
        ).fetchall()
    result: list[dict[str, Any]] = []
    for row in rows:
        item = dict(row)
        try:
            item["payload"] = json.loads(item.pop("payload_json"))
        except json.JSONDecodeError:
            item["payload"] = {}
        result.append(item)
    return result


def has_pending_c2_outbox() -> bool:
    with db_connection() as conn:
        return bool(unsettled_c2_outbox_rows(conn))


def has_pending_c2_outbox_for_read_run_id(read_run_id: str) -> bool:
    clean_id = str(read_run_id or "").strip()
    if not clean_id:
        return False
    with db_connection() as conn:
        return bool(unsettled_c2_outbox_rows(conn, read_run_id=clean_id))


def c2_outbox_recovery_blocker() -> str:
    """Current capability failure for display, independent of retry due time."""
    with db_connection() as conn:
        row = conn.execute("""SELECT last_error FROM c2_ingest_outbox
            WHERE status='capability_paused' ORDER BY updated_at DESC LIMIT 1""").fetchone()
    return str(row['last_error'] or '') if row else ''


def c2_outbox_capability_error_for_read_run_id(
    read_run_id: str,
) -> str:
    """Return one permanent local/HTTP contract error for a read flow."""

    clean_id = str(read_run_id or "").strip()
    if not clean_id:
        return ""
    with db_connection() as conn:
        row = conn.execute(
            """
            SELECT last_error
            FROM c2_ingest_outbox
            WHERE operation = 'ingest' AND read_run_id = ?
              AND status = 'capability_paused'
            ORDER BY updated_at DESC, created_at DESC
            LIMIT 1
            """,
            (clean_id,),
        ).fetchone()
    return str(row["last_error"] or "").strip() if row is not None else ""


def has_c2_outbox_for_read_run_id(read_run_id: str) -> bool:
    """Return whether the read run has created any durable Outbox artifact."""

    clean_id = str(read_run_id or "").strip()
    if not clean_id:
        return False
    with db_connection() as conn:
        row = conn.execute(
            """
            SELECT 1 FROM c2_ingest_outbox
            WHERE operation = 'ingest' AND read_run_id = ?
            LIMIT 1
            """,
            (clean_id,),
        ).fetchone()
    return row is not None


def has_c2_ledger_for_origin_read_run_id(
    read_run_id: str,
    *,
    pending_only: bool = False,
) -> bool:
    clean_id = str(read_run_id or "").strip()
    if not clean_id:
        return False
    pending_clause = "AND ingest_state = 'waiting'" if pending_only else ""
    with db_connection() as conn:
        row = conn.execute(
            f"""
            SELECT 1 FROM c2_message_ledger
            WHERE origin_read_run_id = ? {pending_clause}
            LIMIT 1
            """,
            (clean_id,),
        ).fetchone()
    return row is not None


def has_c2_action_journal_for_origin_read_run_id(read_run_id: str) -> bool:
    clean_id = str(read_run_id or "").strip()
    if not clean_id:
        return False
    with db_connection() as conn:
        row = conn.execute(
            """
            SELECT 1 FROM c2_action_journal
            WHERE origin_read_run_id = ?
            LIMIT 1
            """,
            (clean_id,),
        ).fetchone()
    return row is not None


def has_c2_outbox_for_source_keys(
    conversation_id: str,
    source_message_keys: list[str] | set[str] | tuple[str, ...],
) -> bool:
    """Return whether any durable Outbox contains one of the exact facts."""

    expected = {
        str(value).strip()
        for value in source_message_keys
        if str(value).strip()
    }
    if not expected:
        return False
    with db_connection() as conn:
        rows = conn.execute(
            """
            SELECT payload_json
            FROM c2_ingest_outbox
            WHERE operation = 'ingest' AND conversation_id = ?
            """,
            (str(conversation_id),),
        ).fetchall()
    for row in rows:
        try:
            payload = json.loads(row["payload_json"] or "{}")
        except (json.JSONDecodeError, TypeError) as exc:
            from .failure_evidence import record_capture_failure

            record_capture_failure("storage.has_c2_outbox_for_source_keys", exc)
            return True
        actual = {
            str(item.get("source_message_key") or "").strip()
            for item in (payload.get("messages") or [])
            if isinstance(item, dict)
        }
        if expected & actual:
            return True
    return False


def load_c2_outbox_origin_read_run_ids(
    conversation_id: str,
) -> dict[str, str]:
    """Return immutable fact ownership recorded by every local Outbox.

    A source key appearing under different read runs is an identity conflict;
    callers receive an empty origin so they can fail closed as unknown.
    """

    with db_connection() as conn:
        rows = conn.execute(
            """
            SELECT read_run_id, payload_json
            FROM c2_ingest_outbox
            WHERE operation = 'ingest' AND conversation_id = ?
            ORDER BY created_at ASC, outbox_id ASC
            """,
            (str(conversation_id),),
        ).fetchall()
    origins: dict[str, str] = {}
    conflicts: set[str] = set()
    for row in rows:
        try:
            payload = json.loads(row["payload_json"] or "{}")
        except (json.JSONDecodeError, TypeError):
            continue
        evidence = (
            payload.get("evidence")
            if isinstance(payload.get("evidence"), dict)
            else {}
        )
        slot_origins = {
            str(item.get("source_message_key") or "").strip(): str(
                item.get("origin_read_run_id") or ""
            ).strip()
            for item in (evidence.get("slot_ledger_states") or [])
            if isinstance(item, dict)
            and str(item.get("source_message_key") or "").strip()
        }
        for item in payload.get("messages") or []:
            if not isinstance(item, dict):
                continue
            source_key = str(item.get("source_message_key") or "").strip()
            if not source_key:
                continue
            origin_read_run_id = str(
                slot_origins.get(source_key) or ""
            ).strip()
            if not origin_read_run_id:
                conflicts.add(source_key)
                continue
            previous = origins.get(source_key)
            if previous and previous != origin_read_run_id:
                conflicts.add(source_key)
            else:
                origins[source_key] = origin_read_run_id
    for source_key in conflicts:
        origins[source_key] = ""
    return origins


def load_c2_outbox_entry(outbox_id: str) -> dict[str, Any] | None:
    with db_connection() as conn:
        row = conn.execute(
            """
            SELECT outbox_id, conversation_id, authorization_revision,
                   read_run_id, payload_json, operation, status, attempt_count,
                   refresh_attempt_count, last_error, next_attempt_at,
                   created_at, updated_at
            FROM c2_ingest_outbox
            WHERE outbox_id = ?
            """,
            (str(outbox_id),),
        ).fetchone()
    if not row:
        return None
    item = dict(row)
    try:
        item["payload"] = json.loads(item.pop("payload_json"))
    except json.JSONDecodeError:
        item["payload"] = {}
    return item


def mark_c2_outbox_attempt(outbox_id: str, error: str | None = None) -> None:
    with db_connection() as conn:
        conn.execute(
            """
            UPDATE c2_ingest_outbox
            SET attempt_count = attempt_count + 1, last_error = ?, updated_at = ?
            WHERE outbox_id = ?
              AND status IN (
                'waiting', 'retry_waiting', 'refresh_pending',
                'rebuild_pending', 'split_pending', 'capability_paused'
              )
            """,
            (str(error or "") or None, utc_now_iso(), str(outbox_id)),
        )
        conn.commit()


def settle_c2_outbox(outbox_id: str, result: dict, binding: Binding, *, server_bound_at: str) -> None:
    """Validate and persist one server settlement with its exact waiting facts.

    No payload mutation or new state machine. Existing runtime-state storage
    indexes the proof; all writes share the Outbox/Ledger SQLite transaction.
    """
    from .shared_rules import read_settlement
    with db_connection() as conn:
        conn.execute('BEGIN IMMEDIATE')
        row = conn.execute("SELECT * FROM c2_ingest_outbox WHERE operation = 'ingest' AND outbox_id=?", (outbox_id,)).fetchone()
        if row is None:
            raise ValueError('C2_RECOVERY_OUTBOX_MISSING')
        payload = json.loads(row['payload_json'])
        proof = read_settlement.validate_settlement(payload, result, worker_id=binding.worker_id,
            client_instance_id=binding.client_instance_id, bound_at=server_bound_at)
        key = 'read_settlement:' + outbox_id
        prior = conn.execute('SELECT value FROM c2_runtime_state WHERE key=?', (key,)).fetchone()
        if prior:
            if json.loads(prior['value']) != result or row['status'] != result['recovery_action']:
                raise ValueError('C2_RECOVERY_SAVED_PROOF_CONFLICT')
            return
        if row['status'] in {'confirmed', 'split_completed', 'identity_quarantined', *read_settlement.TERMINAL_ACTIONS}:
            raise ValueError('C2_RECOVERY_OUTBOX_STATE_CONFLICT')
        accepted = set(result['accepted_source_message_keys'])
        cancelled = set(proof['source_message_keys'])
        now = utc_now_iso()
        for source_key in sorted(accepted | cancelled):
            ledger = conn.execute('SELECT * FROM c2_message_ledger WHERE conversation_id=? AND source_message_key=?',
                                  (payload['conversation_id'], source_key)).fetchone()
            if ledger is None or ledger['origin_read_run_id'] != payload['read_run_id']:
                raise ValueError('C2_RECOVERY_LEDGER_OWNER_MISMATCH')
            if ledger['ingest_state'] == 'confirmed':
                if source_key in cancelled:
                    raise ValueError('C2_RECOVERY_CONFIRMED_FACT_CONFLICT')
                continue
            if ledger['ingest_state'] != 'waiting':
                raise ValueError('C2_RECOVERY_LEDGER_STATE_CONFLICT')
            saved_result = json.loads(ledger['result_json'])
            saved_result['recovery_settlement'] = {'proof_id': proof['proof_id'],
                'reason_code': proof['reason_code'], 'disposition': 'accepted' if source_key in accepted else 'business_cancelled'}
            conn.execute('''UPDATE c2_message_ledger SET terminal_state=?, ingest_state=?, result_json=?, updated_at=?
                            WHERE conversation_id=? AND source_message_key=? AND origin_read_run_id=? AND ingest_state='waiting' ''',
                (ledger['terminal_state'] if source_key in accepted else 'failed',
                 'confirmed' if source_key in accepted else 'not_required',
                 json.dumps(saved_result, ensure_ascii=False), now, payload['conversation_id'], source_key, payload['read_run_id']))
        conn.execute("UPDATE c2_ingest_outbox SET status=?, last_error=?, next_attempt_at=NULL, updated_at=? WHERE operation = 'ingest' AND outbox_id=?",
                     (result['recovery_action'], proof['reason_code'], now, outbox_id))
        conn.execute('INSERT INTO c2_runtime_state(key, value, updated_at) VALUES (?, ?, ?)',
                     (key, json.dumps(result, ensure_ascii=False), now))
        # Only an actually active matching read may change its local finish
        # request. Ended Flow history and a different current Flow stay intact.
        control_row = conn.execute('SELECT value FROM client_settings WHERE key=?', (RUNTIME_CONTROL_KEY,)).fetchone()
        control = json.loads(control_row['value']) if control_row else {}
        if control.get('inflight_flow_id') == payload['read_run_id']:
            receipt_key = 'inflight_finish_receipt:' + payload['read_run_id']
            prior_receipt = conn.execute('SELECT value FROM c2_runtime_state WHERE key=?', (receipt_key,)).fetchone()
            receipt = json.loads(prior_receipt['value']) if prior_receipt else {}
            if not receipt.get('read_completion') and receipt.get('conversation_id', payload['conversation_id']) == payload['conversation_id']:
                receipt.update(terminal_kind='read_cancelled', conversation_id=payload['conversation_id'],
                               error_code=proof['reason_code'], recovery_settlement_proof_id=proof['proof_id'])
                conn.execute('''INSERT INTO c2_runtime_state(key,value,updated_at) VALUES (?,?,?)
                                ON CONFLICT(key) DO UPDATE SET value=excluded.value, updated_at=excluded.updated_at''',
                             (receipt_key, json.dumps(receipt, ensure_ascii=False), now))
        conn.commit()


def set_c2_outbox_error(outbox_id: str, error: str) -> None:
    with db_connection() as conn:
        conn.execute(
            """
            UPDATE c2_ingest_outbox
            SET last_error = ?, updated_at = ?
            WHERE outbox_id = ?
              AND status IN (
                'waiting', 'retry_waiting', 'refresh_pending',
                'rebuild_pending', 'split_pending', 'capability_paused'
              )
            """,
            (str(error or "") or None, utc_now_iso(), str(outbox_id)),
        )
        conn.commit()


def refresh_c2_outbox_payload(
    outbox_id: str,
    payload: dict[str, Any],
    *,
    next_status: str,
) -> None:
    _assert_outbox_text_only(payload)
    if c2_outbox_id(payload) != str(outbox_id):
        raise ValueError("C2_OUTBOX_IDENTITY_MISMATCH")
    encoded = json.dumps(payload, ensure_ascii=False, separators=(",", ":"))
    authorization_revision = str(
        payload.get("authorization_revision") or ""
    ).strip()
    if not authorization_revision:
        raise ValueError("C2_OUTBOX_AUTHORIZATION_REVISION_MISSING")
    if str(next_status) not in _c2_outbox_states():
        raise ValueError("C2_OUTBOX_TARGET_STATE_INVALID")
    with db_connection() as conn:
        conn.execute("BEGIN IMMEDIATE")
        existing = conn.execute(
            """
            SELECT payload_json
            FROM c2_ingest_outbox
            WHERE operation = 'ingest' AND outbox_id = ? AND status = 'refresh_pending'
            """,
            (str(outbox_id),),
        ).fetchone()
        if not existing:
            raise ValueError("C2_OUTBOX_NOT_WAITING")
        _assert_existing_outbox_fact_matches(
            str(existing["payload_json"] or "{}"),
            payload,
        )
        cursor = conn.execute(
            """
            UPDATE c2_ingest_outbox
            SET authorization_revision = ?, payload_json = ?,
                status = ?, last_error = NULL, next_attempt_at = NULL,
                updated_at = ?
            WHERE operation = 'ingest' AND outbox_id = ? AND status = 'refresh_pending'
            """,
            (
                authorization_revision,
                encoded,
                str(next_status),
                utc_now_iso(),
                str(outbox_id),
            ),
        )
        if cursor.rowcount != 1:
            raise ValueError("C2_OUTBOX_NOT_WAITING")
        conn.commit()


def prepare_c2_outbox_payload(
    outbox_id: str,
    payload: dict[str, Any],
) -> None:
    """Persist a successfully prepared transport payload over its raw checkpoint."""

    _assert_outbox_text_only(payload)
    if c2_outbox_id(payload) != str(outbox_id):
        raise ValueError("C2_OUTBOX_IDENTITY_MISMATCH")
    encoded = json.dumps(payload, ensure_ascii=False, separators=(",", ":"))
    with db_connection() as conn:
        conn.execute("BEGIN IMMEDIATE")
        existing = conn.execute(
            """
            SELECT payload_json
            FROM c2_ingest_outbox
            WHERE operation = 'ingest' AND outbox_id = ?
              AND status IN (
                'waiting', 'retry_waiting', 'refresh_pending',
                'rebuild_pending', 'split_pending', 'capability_paused'
              )
            """,
            (str(outbox_id),),
        ).fetchone()
        if not existing:
            raise ValueError("C2_OUTBOX_NOT_PREPARABLE")
        _assert_existing_outbox_fact_matches(
            str(existing["payload_json"] or "{}"),
            payload,
        )
        cursor = conn.execute(
            """
            UPDATE c2_ingest_outbox
            SET payload_json = ?, status = 'waiting', last_error = NULL,
                next_attempt_at = NULL, updated_at = ?
            WHERE operation = 'ingest' AND outbox_id = ?
              AND status IN (
                'waiting', 'retry_waiting', 'refresh_pending',
                'rebuild_pending', 'split_pending', 'capability_paused'
              )
            """,
            (encoded, utc_now_iso(), str(outbox_id)),
        )
        if cursor.rowcount != 1:
            raise ValueError("C2_OUTBOX_NOT_PREPARABLE")
        conn.commit()


def replace_c2_outbox_with_partitions(
    outbox_id: str,
    payloads: list[dict[str, Any]],
) -> list[str]:
    if len(payloads) < 2:
        raise ValueError("C2_OUTBOX_PARTITIONS_REQUIRED")
    now = utc_now_iso()
    rows: list[tuple[str, str, str, str, str]] = []
    for payload in payloads:
        _assert_outbox_text_only(payload)
        child_id = c2_outbox_id(payload)
        conversation_id = str(payload.get("conversation_id") or "").strip()
        authorization_revision = str(
            payload.get("authorization_revision") or ""
        ).strip()
        read_run_id = str(payload.get("read_run_id") or "").strip()
        if (
            not child_id
            or not conversation_id
            or not authorization_revision
            or not read_run_id
        ):
            raise ValueError("C2_OUTBOX_PARTITION_IDENTITY_MISSING")
        rows.append(
            (
                child_id,
                conversation_id,
                authorization_revision,
                read_run_id,
                json.dumps(
                    payload,
                    ensure_ascii=False,
                    separators=(",", ":"),
                ),
            )
        )
    with db_connection() as conn:
        parent = conn.execute(
            "SELECT status FROM c2_ingest_outbox WHERE operation = 'ingest' AND outbox_id = ?",
            (str(outbox_id),),
        ).fetchone()
        if not parent or str(parent["status"]) != "split_pending":
            raise ValueError("C2_OUTBOX_NOT_SPLIT_PENDING")
        for row, payload in zip(rows, payloads, strict=True):
            cursor = conn.execute(
                """
                INSERT INTO c2_ingest_outbox (
                  outbox_id, conversation_id, authorization_revision,
                  read_run_id, payload_json, status, attempt_count,
                  created_at, updated_at
                ) VALUES (?, ?, ?, ?, ?, 'waiting', 0, ?, ?)
                ON CONFLICT(outbox_id) DO NOTHING
                """,
                (*row, now, now),
            )
            if cursor.rowcount == 0:
                existing = conn.execute(
                    "SELECT payload_json FROM c2_ingest_outbox WHERE operation = 'ingest' AND outbox_id = ?",
                    (row[0],),
                ).fetchone()
                if not existing:
                    raise ValueError("C2_OUTBOX_LOGICAL_FACT_COLLISION")
                _assert_existing_outbox_fact_matches(
                    str(existing["payload_json"] or "{}"),
                    payload,
                )
        conn.execute(
            """
            UPDATE c2_ingest_outbox
            SET status = 'split_completed', last_error = NULL,
                next_attempt_at = NULL, updated_at = ?
            WHERE operation = 'ingest' AND outbox_id = ? AND status = 'split_pending'
            """,
            (now, str(outbox_id)),
        )
        conn.commit()
    return [row[0] for row in rows]


def transition_c2_outbox(
    outbox_id: str,
    *,
    status: str,
    error: str | None = None,
    increment_refresh: bool = False,
) -> None:
    if str(status) not in _c2_outbox_states():
        raise ValueError("C2_OUTBOX_TARGET_STATE_INVALID")
    with db_connection() as conn:
        row = conn.execute(
            """
            SELECT attempt_count
            FROM c2_ingest_outbox
            WHERE operation = 'ingest' AND outbox_id = ?
            """,
            (str(outbox_id),),
        ).fetchone()
        attempt_count = int(row["attempt_count"] or 0) if row else 0
        next_attempt_at = (
            None
            if str(status) == "waiting"
            or str(status) in _c2_outbox_terminal_states()
            else _next_attempt_iso(attempt_count)
        )
        cursor = conn.execute(
            """
            UPDATE c2_ingest_outbox
            SET status = ?, last_error = ?, next_attempt_at = ?, updated_at = ?,
                refresh_attempt_count = refresh_attempt_count + ?
            WHERE operation = 'ingest' AND outbox_id = ?
              AND status IN (
                'waiting', 'retry_waiting', 'refresh_pending',
                'rebuild_pending', 'split_pending', 'capability_paused'
              )
            """,
            (
                str(status),
                str(error or "") or None,
                next_attempt_at,
                utc_now_iso(),
                1 if increment_refresh else 0,
                str(outbox_id),
            ),
        )
        if cursor.rowcount != 1:
            raise ValueError("C2_OUTBOX_TRANSITION_SOURCE_INVALID")
        conn.commit()


def mark_c2_outbox_capability_paused(
    outbox_id: str,
    error: str,
) -> None:
    transition_c2_outbox(
        outbox_id,
        status="capability_paused",
        error=error,
    )


def mark_c2_outbox_identity_quarantined(
    outbox_id: str,
    error: str,
) -> None:
    transition_c2_outbox(
        outbox_id,
        status="identity_quarantined",
        error=error,
    )


def quarantine_legacy_malformed_c2_outbox(
    outbox_id: str,
    *,
    error: str,
) -> dict[str, Any]:
    """Terminally quarantine one released malformed Outbox and its Ledger.

    Older released clients can leave immutable message facts whose sequence
    evidence cannot satisfy the current transport contract.  Retrying those
    bytes can never succeed.  This transition therefore preserves the exact
    Outbox payload for audit, closes only its exact waiting Ledger rows, and
    removes the record from the global automatic-retry barrier atomically.

    The per-conversation quarantine remains visible to C2 so the Worker does
    not silently reinterpret the malformed facts on a later scan.
    """

    clean_outbox_id = str(outbox_id or "").strip()
    clean_error = str(error or "").strip()
    if not clean_outbox_id or not clean_error:
        raise ValueError("C2_OUTBOX_QUARANTINE_IDENTITY_MISSING")
    pending_states = {
        "waiting",
        "retry_waiting",
        "refresh_pending",
        "rebuild_pending",
        "split_pending",
        "capability_paused",
    }
    now = utc_now_iso()
    with db_connection() as conn:
        conn.execute("BEGIN IMMEDIATE")
        row = conn.execute(
            """
            SELECT conversation_id, read_run_id, payload_json, status
            FROM c2_ingest_outbox
            WHERE operation = 'ingest' AND outbox_id = ?
            """,
            (clean_outbox_id,),
        ).fetchone()
        if not row:
            conn.rollback()
            raise ValueError("C2_OUTBOX_NOT_FOUND")
        current_status = str(row["status"] or "").strip()
        if current_status == "identity_quarantined":
            conn.commit()
            return {
                "outbox_id": clean_outbox_id,
                "status": current_status,
                "ledger_rows_closed": 0,
                "already_quarantined": True,
            }
        if current_status not in pending_states:
            conn.rollback()
            raise ValueError("C2_OUTBOX_TRANSITION_SOURCE_INVALID")
        try:
            payload = json.loads(str(row["payload_json"] or "{}"))
        except (json.JSONDecodeError, TypeError) as exc:
            conn.rollback()
            raise ValueError("C2_OUTBOX_PAYLOAD_JSON_INVALID") from exc
        if not isinstance(payload, dict):
            conn.rollback()
            raise ValueError("C2_OUTBOX_PAYLOAD_JSON_INVALID")
        conversation_id = str(row["conversation_id"] or "").strip()
        read_run_id = str(row["read_run_id"] or "").strip()
        evidence = (
            payload.get("evidence")
            if isinstance(payload.get("evidence"), dict)
            else {}
        )
        source_message_keys = {
            str(item.get("source_message_key") or "").strip()
            for item in (payload.get("messages") or [])
            if isinstance(item, dict)
            and str(item.get("source_message_key") or "").strip()
        }
        source_message_keys.update(
            str(item.get("source_message_key") or "").strip()
            for item in (evidence.get("slot_ledger_states") or [])
            if isinstance(item, dict)
            and str(item.get("source_message_key") or "").strip()
        )
        cursor = conn.execute(
            """
            UPDATE c2_ingest_outbox
            SET status = 'identity_quarantined', last_error = ?,
                next_attempt_at = NULL, updated_at = ?
            WHERE operation = 'ingest' AND outbox_id = ?
              AND status IN (
                'waiting', 'retry_waiting', 'refresh_pending',
                'rebuild_pending', 'split_pending', 'capability_paused'
              )
            """,
            (clean_error, now, clean_outbox_id),
        )
        if cursor.rowcount != 1:
            conn.rollback()
            raise ValueError("C2_OUTBOX_TRANSITION_SOURCE_INVALID")
        ledger_rows_closed = 0
        if conversation_id and read_run_id and source_message_keys:
            placeholders = ",".join("?" for _ in source_message_keys)
            cursor = conn.execute(
                f"""
                UPDATE c2_message_ledger
                SET terminal_state = 'failed', ingest_state = 'not_required',
                    updated_at = ?
                WHERE conversation_id = ?
                  AND origin_read_run_id = ?
                  AND source_message_key IN ({placeholders})
                  AND ingest_state = 'waiting'
                """,
                (
                    now,
                    conversation_id,
                    read_run_id,
                    *sorted(source_message_keys),
                ),
            )
            ledger_rows_closed = max(0, int(cursor.rowcount or 0))
        if conversation_id:
            state_key = f"identity_quarantine:{conversation_id}"
            state_value = {
                "active": True,
                "quarantine_kind": "legacy_malformed_outbox",
                "error_code": clean_error,
                "outbox_id": clean_outbox_id,
                "conversation_id": conversation_id,
                "read_run_id": read_run_id,
                "source_message_keys": sorted(source_message_keys),
                "quarantined_at": now,
            }
            # Keep each batch's exact proof when another batch of the same
            # customer refreshes the existing conversation quarantine index.
            previous_row = conn.execute('SELECT value FROM c2_runtime_state WHERE key=?', (state_key,)).fetchone()
            previous = json.loads(previous_row['value']) if previous_row else {}
            if previous.get('active') is True and previous.get('outbox_id') and previous.get('conversation_id') == conversation_id:
                conn.execute(
                    'INSERT OR IGNORE INTO c2_runtime_state(key,value,updated_at) VALUES (?,?,?)',
                    ('identity_quarantine_outbox:' + previous['outbox_id'], previous_row['value'], now),
                )
            conn.execute(
                "INSERT INTO c2_runtime_state(key,value,updated_at) VALUES (?,?,?)",
                ('identity_quarantine_outbox:' + clean_outbox_id,
                 json.dumps(state_value, ensure_ascii=False), now),
            )
            conn.execute(
                """
                INSERT INTO c2_runtime_state (key, value, updated_at)
                VALUES (?, ?, ?)
                ON CONFLICT(key) DO UPDATE SET
                  value = excluded.value,
                  updated_at = excluded.updated_at
                """,
                (
                    state_key,
                    json.dumps(
                        state_value,
                        ensure_ascii=False,
                        separators=(",", ":"),
                    ),
                    now,
                ),
            )
        conn.commit()
    return {
        "outbox_id": clean_outbox_id,
        "status": "identity_quarantined",
        "ledger_rows_closed": ledger_rows_closed,
        "already_quarantined": False,
        "conversation_id": conversation_id,
        "read_run_id": read_run_id,
        "source_message_keys": sorted(source_message_keys),
    }


def save_reply_send_intent(
    *,
    reply_action_id: str,
    task_id: str,
    send_token: str,
    reply_text_hash: str | None = None,
    intent_evidence: dict[str, Any] | None = None,
) -> None:
    if not reply_action_id or not task_id or not send_token:
        raise ValueError("REPLY_SEND_INTENT_IDENTITY_MISSING")
    now = utc_now_iso()
    with db_connection() as conn:
        conn.execute(
            """
            INSERT INTO reply_send_ack_outbox (
              reply_action_id, task_id, send_token, status, action_phase,
              reply_text_hash,
              ack_payload_json, attempt_count, created_at, updated_at
            ) VALUES (?, ?, ?, 'intent', 'not_attempted', ?, ?, 0, ?, ?)
            ON CONFLICT(reply_action_id) DO UPDATE SET
              task_id = excluded.task_id,
              send_token = excluded.send_token,
              reply_text_hash = excluded.reply_text_hash,
              ack_payload_json = CASE WHEN reply_send_ack_outbox.status = 'intent'
                THEN COALESCE(reply_send_ack_outbox.ack_payload_json, excluded.ack_payload_json)
                ELSE reply_send_ack_outbox.ack_payload_json END,
              updated_at = excluded.updated_at
            WHERE reply_send_ack_outbox.status != 'confirmed'
            """,
            (
                reply_action_id,
                task_id,
                send_token,
                str(reply_text_hash or "") or None,
                json.dumps({"evidence": intent_evidence}, ensure_ascii=False) if intent_evidence is not None else None,
                now,
                now,
            ),
        )
        conn.commit()


def finalize_reply_send_ack(
    *,
    reply_action_id: str,
    ack_payload: dict[str, Any],
) -> None:
    with db_connection() as conn:
        previous = conn.execute("SELECT ack_payload_json FROM reply_send_ack_outbox WHERE reply_action_id = ?",
                                (reply_action_id,)).fetchone()
        from .send_request_evidence import with_journal_references
        ack_payload = with_journal_references(reply_action_id, ack_payload,
            json.loads(previous["ack_payload_json"] or "{}") if previous else None)
        _assert_outbox_text_only(ack_payload, path="reply_send_ack")
        encoded = json.dumps(ack_payload, ensure_ascii=False, separators=(",", ":"))
        cursor = conn.execute(
            """
            UPDATE reply_send_ack_outbox
            SET status = 'waiting', ack_payload_json = ?,
                action_phase = ?,
                last_error = NULL, next_attempt_at = NULL, updated_at = ?
            WHERE reply_action_id = ? AND status != 'confirmed'
            """,
            (
                encoded,
                str(ack_payload.get("action_phase") or "not_attempted"),
                utc_now_iso(),
                reply_action_id,
            ),
        )
        if cursor.rowcount != 1:
            raise ValueError("REPLY_SEND_INTENT_NOT_FOUND")
        conn.commit()


def list_reply_send_ack_outbox(limit: int = 20) -> list[dict[str, Any]]:
    now = utc_now_iso()
    with db_connection() as conn:
        rows = conn.execute(
            """
            SELECT reply_action_id, task_id, send_token, status, action_phase,
                   reply_text_hash,
                   ack_payload_json, attempt_count, last_error, next_attempt_at,
                   created_at, updated_at
            FROM reply_send_ack_outbox
            WHERE status IN ('intent', 'waiting', 'capability_paused')
              AND (next_attempt_at IS NULL OR next_attempt_at <= ?)
            ORDER BY created_at ASC
            LIMIT ?
            """,
            (now, max(1, int(limit))),
        ).fetchall()
    items: list[dict[str, Any]] = []
    for row in rows:
        item = dict(row)
        encoded = item.pop("ack_payload_json") or ""
        try:
            item["ack_payload"] = json.loads(encoded) if encoded else None
        except json.JSONDecodeError:
            item["ack_payload"] = None
        items.append(item)
    return items


def has_pending_reply_send_ack_outbox() -> bool:
    with db_connection() as conn:
        row = conn.execute(
            """
            SELECT 1
            FROM reply_send_ack_outbox
            WHERE status IN ('intent', 'waiting', 'capability_paused')
            LIMIT 1
            """
        ).fetchone()
        return row is not None


def update_install_business_blockers() -> dict[str, int]:
    """Return durable business facts that forbid replacing the program.

    This is a read-only projection.  The updater may wait for the normal
    recovery loops to settle these rows, but it must never mutate them.
    """

    with db_connection() as conn:
        counts = {
            "waiting_ledger": int(
                conn.execute(
                    "SELECT COUNT(*) FROM c2_message_ledger WHERE ingest_state = 'waiting'"
                ).fetchone()[0]
            ),
            "pending_c2_outbox": len(unsettled_c2_outbox_rows(conn)),
            "pending_sqlite_action_journal": int(
                conn.execute("SELECT COUNT(*) FROM c2_action_journal").fetchone()[0]
            ),
            "pending_sent_ack": int(
                conn.execute(
                    """
                    SELECT COUNT(*) FROM reply_send_ack_outbox
                    WHERE status IN ('intent', 'waiting', 'capability_paused')
                    """
                ).fetchone()[0]
            ),
        }
    try:
        from .action_journal import list_action_journals

        counts["pending_file_action_journal"] = len(list_action_journals())
    except Exception:
        # An unreadable Journal is an unknown physical-action state and must
        # fail closed instead of being treated as no blocker.
        counts["pending_file_action_journal"] = 1
        counts["action_journal_state_unavailable"] = 1
    return counts


def hook_update_business_blockers(process_generation: str | None, *, private_root=None) -> dict[str, int]:
    """Count Hook facts; historical isolated calls remain preserved across updates.

    A verified new process supersedes the old DLL process, not its records.
    Without a verified process, unknown calls cannot be assumed historical.
    """
    counts = {'hook_unresolved_calls': 0, 'hook_pending_delivery': 0}
    from .hook_voice_receipts import pending_count
    if private_root is None:
        from .config import CONFIG
        private_root = CONFIG.app_dir / 'transactions/hook'
    with db_connection() as conn:
        tables = {row[0] for row in conn.execute("SELECT name FROM sqlite_master WHERE type='table'")}
        for table, states in (('hook_active_calls', ('calling', 'uncertain')),
                              ('hook_voice_attempts', ('transcribing', 'uncertain'))):
            if table not in tables:
                continue
            sql = 'SELECT COUNT(*) FROM ' + table + ' WHERE state IN (?,?)'
            args = list(states)
            if process_generation is not None:
                sql += ' AND process_generation=?'
                args.append(process_generation)
            elif table == 'hook_active_calls' and 'hook_process_recovery' in tables:
                # Login/callback readiness is not OS process liveness. A failed
                # login must not discard already recorded death proof for an old
                # read. Do not settle/delete records or exempt sends/voices.
                from .hook_active_calls import UPDATE_READ_KINDS
                from .hook_read_retry import validate_schema
                validate_schema(conn, 'hook_process_recovery')
                read_kinds = sorted(UPDATE_READ_KINDS)
                placeholders = ','.join('?' for _ in read_kinds)
                sql += f''' AND NOT (kind IN ({placeholders}) AND EXISTS (
                    SELECT 1 FROM hook_process_recovery AS proof
                    WHERE proof.old_generation=hook_active_calls.process_generation
                    AND proof.new_generation<>proof.old_generation
                    AND proof.death_proof='os_process_generation_absent'
                    AND length(proof.evidence_sha256)=64
                    AND length(proof.verified_at)>0))'''
                args.extend(read_kinds)
            counts['hook_unresolved_calls'] += int(conn.execute(sql, args).fetchone()[0])
        counts['hook_pending_voice_results'] = pending_count(conn, private_root)
        if 'hook_delivery_outbox' in tables:
            from .hook_delivery_lifecycle import terminal_delivery
            counts['hook_pending_delivery'] = sum(not terminal_delivery(row) for row in conn.execute(
                "SELECT * FROM hook_delivery_outbox WHERE status != 'stored'"))
    return counts


def has_pending_reply_send_ack_for_task_id(task_id: str) -> bool:
    clean_id = str(task_id or "").strip()
    if not clean_id:
        return False
    with db_connection() as conn:
        row = conn.execute(
            """
            SELECT 1 FROM reply_send_ack_outbox
            WHERE task_id = ?
              AND status IN ('intent', 'waiting', 'capability_paused')
            LIMIT 1
            """,
            (clean_id,),
        ).fetchone()
    return row is not None


def load_reply_send_ack_outbox(reply_action_id: str) -> dict[str, Any] | None:
    with db_connection() as conn:
        row = conn.execute(
            """
            SELECT reply_action_id, task_id, send_token, status, action_phase,
                   reply_text_hash,
                   ack_payload_json, attempt_count, last_error, next_attempt_at,
                   created_at, updated_at
            FROM reply_send_ack_outbox
            WHERE reply_action_id = ?
            """,
            (reply_action_id,),
        ).fetchone()
    if not row:
        return None
    item = dict(row)
    encoded = item.pop("ack_payload_json") or ""
    try:
        item["ack_payload"] = json.loads(encoded) if encoded else None
    except json.JSONDecodeError:
        item["ack_payload"] = None
    return item


def discard_reply_send_intent(reply_action_id: str) -> None:
    """Remove only a persisted send that is proven not physically attempted."""

    with db_connection() as conn:
        conn.execute(
            """
            DELETE FROM reply_send_ack_outbox
            WHERE reply_action_id = ?
              AND status = 'intent'
              AND action_phase = 'not_attempted'
            """,
            (reply_action_id,),
        )
        conn.commit()


def mark_reply_send_ack_attempt(reply_action_id: str) -> None:
    with db_connection() as conn:
        conn.execute(
            """
            UPDATE reply_send_ack_outbox
            SET attempt_count = attempt_count + 1, updated_at = ?
            WHERE reply_action_id = ?
              AND status IN ('intent', 'waiting', 'capability_paused')
            """,
            (utc_now_iso(), reply_action_id),
        )
        conn.commit()


def set_reply_send_ack_error(
    reply_action_id: str,
    error: str,
    *,
    status: str = "waiting",
) -> None:
    if status not in {"waiting", "capability_paused"}:
        raise ValueError("REPLY_SEND_ACK_STATUS_INVALID")
    with db_connection() as conn:
        row = conn.execute(
            """
            SELECT attempt_count
            FROM reply_send_ack_outbox
            WHERE reply_action_id = ?
            """,
            (reply_action_id,),
        ).fetchone()
        attempt_count = int(row["attempt_count"] or 0) if row else 0
        conn.execute(
            """
            UPDATE reply_send_ack_outbox
            SET status = ?, last_error = ?, next_attempt_at = ?, updated_at = ?
            WHERE reply_action_id = ?
              AND status IN ('intent', 'waiting', 'capability_paused')
            """,
            (
                status,
                str(error or "") or None,
                _next_attempt_iso(attempt_count),
                utc_now_iso(),
                reply_action_id,
            ),
        )
        conn.commit()


def mark_reply_send_ack_confirmed(reply_action_id: str) -> None:
    with db_connection() as conn:
        conn.execute(
            """
            UPDATE reply_send_ack_outbox
            SET status = 'confirmed', last_error = NULL,
                next_attempt_at = NULL, updated_at = ?
            WHERE reply_action_id = ?
            """,
            (utc_now_iso(), reply_action_id),
        )
        conn.commit()


def prune_terminal_outboxes(
    *,
    retention_days: int = 30,
    max_terminal_rows: int = 5000,
) -> dict[str, int]:
    """Delete only old terminal records; never remove waiting or intent work."""

    cutoff = (
        datetime.now(timezone.utc)
        - timedelta(days=max(1, int(retention_days)))
    ).isoformat()
    keep_limit = max(100, int(max_terminal_rows))
    deleted = {}
    more = False
    with db_connection() as conn:
        for table, identity_column, terminal_statuses in (
            ("c2_ingest_outbox", "outbox_id", tuple(sorted(_c2_outbox_terminal_states()))),
            ("reply_send_ack_outbox", "reply_action_id", ("confirmed",)),
        ):
            result = maintenance_batch(conn, _prune_outbox_page, table, identity_column,
                                       terminal_statuses, cutoff, keep_limit)
            if result is MAINTENANCE_BUSY:
                deleted[table] = 0
                more = True
            else:
                deleted[table], remaining = result
                more |= remaining
    return {**deleted, 'has_more': more}


def _prune_outbox_page(conn, table, identity_column, terminal_statuses, cutoff, keep_limit):
    placeholders = ",".join("?" for _ in terminal_statuses)
    rows = [dict(row) for row in conn.execute(
        f"SELECT {C2_OUTBOX_METADATA_COLUMNS if table == 'c2_ingest_outbox' else '*'} FROM {table} WHERE status IN ({placeholders}) ORDER BY updated_at DESC",
        terminal_statuses)]
    blocked = ({row['outbox_id'] for row in unsettled_c2_outbox_rows(conn)}
               if table == 'c2_ingest_outbox' else set())
    if table == 'reply_send_ack_outbox':
        from .send_request_evidence import retains_files
        blocked.update(row['reply_action_id'] for row in rows if retains_files(row))
    settled = [row for row in rows if row[identity_column] not in blocked]
    stale = [row for index, row in enumerate(settled)
             if row['updated_at'] < cutoff or index >= keep_limit]
    if table == 'c2_ingest_outbox':
        # A page must never delete a child's proof before its split parent.
        parents = {row['read_run_id'] for row in rows if row['status'] == 'split_completed'}
        eligible = []
        for row in stale:
            payload = json.loads(row['payload_json'])
            partition = (payload.get('evidence') or {}).get('ingest_partition') or {}
            if partition.get('group_id') not in parents:
                eligible.append(row)
        stale = eligible
    page = stale[:MAINTENANCE_BATCH_SIZE]
    for row in page:
        conn.execute(f"DELETE FROM {table} WHERE {identity_column}=?", (row[identity_column],))
    # A removed split parent can release more children on the next pass.
    more = len(stale) > len(page) or any(row['status'] == 'split_completed' for row in page)
    return len(page), more


def is_accept_schedule_active(schedule: dict[str, Any] | None, now: datetime | None = None) -> bool:
    schedule = _normalize_schedule(schedule)
    if not schedule["enabled"]:
        return True
    current = now or datetime.now()
    current_minutes = current.hour * 60 + current.minute
    start_hour, start_minute = [int(part) for part in schedule["start"].split(":")]
    end_hour, end_minute = [int(part) for part in schedule["end"].split(":")]
    start_minutes = start_hour * 60 + start_minute
    end_minutes = end_hour * 60 + end_minute
    if start_minutes == end_minutes:
        return True
    if start_minutes < end_minutes:
        return start_minutes <= current_minutes < end_minutes
    return current_minutes >= start_minutes or current_minutes < end_minutes


def append_log(
    level: str,
    event: str,
    message: str,
    *,
    task_id: str | None = None,
    error_code: str | None = None,
    metadata: dict[str, Any] | None = None,
    force_incident: bool = False,
    include_exception_text: bool = True,
) -> dict[str, Any]:
    """Record a log; filtered boundaries can forbid explicit and implicit traceback text."""
    record_id = str(uuid.uuid4())
    stored_metadata = dict(metadata or {})
    # A failure remains evidence-worthy even when its caller can recover and
    # deliberately logs WARN/INFO. Log severity is not the capture contract.
    from .log_evidence_rules import is_fault_evidence
    capture_incident = is_fault_evidence(level, error_code, force_incident=force_incident)
    if force_incident:
        stored_metadata["force_incident"] = True
    if not include_exception_text:
        # Filtering is a caller policy, not a missing-field default to fill in.
        stored_metadata.pop("traceback", None)
        exc = sys.exc_info()[1]
        if exc is not None:
            from .failure_evidence import exception_details

            stored_metadata.update(exception_details(exc))
    elif capture_incident:
        if not stored_metadata.get("traceback"):
            exc_type, exc, exc_traceback = sys.exc_info()
            if exc_type is not None and exc is not None and exc_traceback is not None:
                stored_metadata["traceback"] = "".join(
                    traceback.format_exception(exc_type, exc, exc_traceback)
                )
    try:
        from .incident_evidence import redact_diagnostic

        message = str(redact_diagnostic(message))
        stored_metadata = dict(redact_diagnostic(stored_metadata))
    except Exception:
        message = "日志脱敏失败，原始内容未记录。"
        stored_metadata = {"redaction_failed": True}
    with db_connection() as conn:
        conn.execute(
            """
            INSERT INTO local_logs (id, created_at, level, event, task_id, error_code, message, metadata)
            VALUES (?, ?, ?, ?, ?, ?, ?, ?)
            """,
            (
                record_id,
                utc_now_iso(),
                level,
                event,
                task_id,
                error_code,
                message,
                json.dumps(stored_metadata, ensure_ascii=False),
            ),
        )
        _prune_logs(conn)
        conn.commit()
    incident: dict[str, Any] | None = None
    if capture_incident:
        try:
            from .incident_evidence import schedule_incident, start_incident_worker

            incident = schedule_incident(
                event=event,
                error_code=error_code,
                message=message,
                task_id=task_id,
                metadata=stored_metadata,
                traceback_text=str(stored_metadata.get("traceback") or ""),
                log_record_id=record_id,
                start_worker=False,
            )
        except Exception as exc:
            stored_metadata["incident_capture_error"] = type(exc).__name__
            from .failure_evidence import record_capture_failure

            record_capture_failure(event, exc)
        else:
            stored_metadata.update(incident)
        with db_connection() as conn:
            conn.execute(
                "UPDATE local_logs SET metadata = ? WHERE id = ?",
                (json.dumps(stored_metadata, ensure_ascii=False), record_id),
            )
            conn.commit()
        if incident:
            start_incident_worker()
    return {
        "id": record_id,
        "incident_id": str((incident or {}).get("incident_id") or ""),
        "evidence_path": str((incident or {}).get("evidence_path") or ""),
    }


def update_log_incident_path(
    record_id: str,
    incident_id: str,
    evidence_path: str,
) -> None:
    """Update an existing log after asynchronous incident capture completes."""

    with db_connection() as conn:
        row = conn.execute(
            "SELECT metadata FROM local_logs WHERE id = ?",
            (record_id,),
        ).fetchone()
        if not row:
            return
        try:
            metadata = json.loads(row["metadata"] or "{}")
        except json.JSONDecodeError:
            metadata = {}
        if not isinstance(metadata, dict):
            metadata = {}
        metadata.update(
            {
                "incident_id": str(incident_id or ""),
                "evidence_path": str(evidence_path or ""),
                "incident_pending": False,
            }
        )
        conn.execute(
            "UPDATE local_logs SET metadata = ? WHERE id = ?",
            (json.dumps(metadata, ensure_ascii=False), record_id),
        )
        conn.commit()


def read_logs(limit: int = 200) -> list[dict[str, Any]]:
    with db_connection() as conn:
        rows = conn.execute(
            """
            SELECT id, created_at, level, event, task_id, error_code, message, metadata
            FROM local_logs
            ORDER BY created_at DESC
            LIMIT ?
            """,
            (limit,),
        ).fetchall()
    result: list[dict[str, Any]] = []
    for row in rows:
        item = dict(row)
        try:
            item["metadata"] = json.loads(item.get("metadata") or "{}")
        except json.JSONDecodeError:
            item["metadata"] = {}
        result.append(item)
    return result


def _prune_logs(conn) -> None:
    cutoff = (datetime.now(timezone.utc) - timedelta(days=RETENTION_DAYS)).isoformat()
    conn.execute("""DELETE FROM local_logs WHERE rowid IN (
        SELECT rowid FROM local_logs WHERE created_at < ? ORDER BY created_at LIMIT ?)""",
        (cutoff, MAINTENANCE_BATCH_SIZE))
    conn.execute("""DELETE FROM local_logs WHERE rowid IN (
        SELECT rowid FROM local_logs ORDER BY created_at DESC, rowid DESC LIMIT ? OFFSET ?)""",
        (MAINTENANCE_BATCH_SIZE, MAX_LOGS))


def export_debug_snapshot() -> dict[str, Any]:
    binding = load_binding()
    return {
        "app_dir": str(APP_DIR),
        "db_file": str(DB_FILE),
        "binding": asdict(binding) if binding else None,
        "accept_schedule": load_accept_schedule(),
        "c2": {
            "last_scan": load_c2_state("last_scan"),
            "last_message_read": load_c2_state("last_message_read"),
        },
        "recent_logs": read_logs(limit=50),
    }
