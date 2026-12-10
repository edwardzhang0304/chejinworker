"""Bounded, read-only support collection shared by the UI and rescue entry.

No runtime/configuration imports, business APIs, schema initialization or recovery
actions are permitted here. A damaged client database must not prevent file export.
"""
from __future__ import annotations

import hashlib
import io
import json
import os
import re
from pathlib import Path
import sqlite3
import stat
import sys
import time
import uuid
import zipfile
from datetime import datetime, timezone
from contextlib import contextmanager

from .evidence_paths import artifacts, incident_roots, update_root
from .incident_evidence import _sanitize, _SECRET_KEY_RE, _FORBIDDEN_FILE_RE
from . import __version__
from .diagnostic_selection import SnapshotPriority, json_shape_invalid
from .diagnostic_callback import summarize_callback
from .diagnostic_attachments import incident_records, related_evidence, timestamp

MAX_BYTES = 100 * 1024 * 1024
MAX_FILE_BYTES = 8 * 1024 * 1024
MAX_FILES = 3000
MAX_ROWS = 1000
MAX_SECONDS = 45
TABLES = (
    "local_logs", "hook_friend_discovery", "hook_raw_inbox", "hook_observation_projection",
    "hook_delivery_outbox", "hook_voice_attempts", "hook_voice_result_delivery", "hook_voice_interruptions", "hook_active_calls", "hook_transport_events", "hook_read_retry", "hook_process_recovery",
    "hook_history_pages", "hook_retired_observations", "hook_retired_deliveries",
    "hook_callback_gap_reads", "hook_callback_gap_holds",
    "c2_runtime_state", "c2_message_ledger", "c2_ingest_outbox",
    "c2_action_journal", "reply_send_ack_outbox",
)
TEXT_SUFFIXES = {".json", ".jsonl", ".log", ".txt"}
IMAGE_SUFFIXES = {".png", ".jpg", ".jpeg", ".webp", ".bmp"}
BODY_KEYS = {"text", "content", "msg", "message_text", "reply_text", "transcript",
             "strcontent", "raw_body", "audio", "audio_hex", "voice_hex", "voice", "base64"}


UPDATE_DIAGNOSTICS = {
    "updater-progress.json", "updater-progress.jsonl", "worker-progress.json", "worker-progress.jsonl",
    "update-state.json", "update-result.json", "worker-startup.jsonl",
    "worker-shutdown-failed.json", "worker-shutdown.jsonl", "worker-shutdown.previous.jsonl", "updater-startup.jsonl",
    "updater-recovery-startup.jsonl", "updater-ready.json", "healthy.json",
    "missing-result-recovery-ready.json", "updater.jsonl", "updater.log",
}
DATABASE_SECONDS = 2


class ExportWriteError(Exception):
    """Destination I/O failure, distinct from an optional source read failure."""


def _json(value):
    return json.dumps(value, ensure_ascii=False, indent=2, default=str).encode("utf-8")


def build_identity():
    result = {"version": __version__}
    path = Path(getattr(sys, "_MEIPASS", Path(__file__).resolve().parents[1])) / "runtime-build-identity.json"
    try:
        value = json.loads(path.read_text(encoding="utf-8-sig"))
        result.update({k: value[k] for k in ("version", "git_commit", "transport")
                       if isinstance(value.get(k), str)})
    except (OSError, ValueError, AttributeError):
        result["build_identity_unavailable"] = True
    return result

def _content_safe(value, *, ocr=False):
    """Retain correlation IDs and diagnostic codes, omit conversation/audio bodies."""
    if isinstance(value, dict):
        out = {}
        for k, v in value.items():
            if k.lower() == "raw_utf8" and isinstance(v, str):
                # Native capture envelopes contain another JSON document. Decode
                # before scrubbing so IDs survive but message bodies do not.
                try:
                    out[k] = _content_safe(json.loads(v), ocr=False)
                except (ValueError, RecursionError):
                    out[k] = {"omitted": "unparseable_native_response",
                              "bytes": len(v.encode("utf-8")),
                              "sha256": hashlib.sha256(v.encode("utf-8")).hexdigest()}
            elif k.lower() in BODY_KEYS and not (ocr and k.lower() == "text") and isinstance(v, (str, bytes)):
                raw = v.encode("utf-8") if isinstance(v, str) else v
                out[k] = {"omitted": "message_or_audio_body", "bytes": len(raw),
                          "sha256": hashlib.sha256(raw).hexdigest()}
                if isinstance(v, str) and "现在可以开始聊天了" in v:
                    out[k]["friend_added_notice"] = True
            else:
                out[k] = _content_safe(v, ocr=ocr)
        return out
    if isinstance(value, list):
        return [_content_safe(v, ocr=ocr) for v in value]
    if isinstance(value, bytes):
        return {"omitted": "binary", "bytes": len(value)}
    return value


class Collector:
    def __init__(self, root, destination, progress=None, *, max_bytes=MAX_BYTES, max_seconds=MAX_SECONDS, capture_request=None, incident_id=None):
        self.capture_request = capture_request
        self.requested_incident = incident_id
        self.root = Path(root).resolve()
        self.destination = Path(destination)
        self.progress = progress or (lambda _value: None)
        self.max_bytes = max_bytes
        self.deadline = time.monotonic() + max_seconds
        self.entries = []
        self.secrets = {v for k, v in os.environ.items() if _SECRET_KEY_RE.search(k) and len(v) >= 6}
        self.bytes = 0
        self.visited = 0
        self.members = set()
        self.latest_logs = []
        self.priority_tasks = set()
        self.priority_voices = []
        self.priority_incident_paths = set()
        self.attachment_paths = {}
        self.historical_tasks = {}
        self.task_metadata = {}
        self.action_tasks = {}
        self.indexed_tasks = set()
        self.tree_usage = {}
        self.source_deadline = self.deadline
        self.source_end = MAX_FILES

    def record(self, source, status, **details):
        self.entries.append({"source": str(source), "status": status, **details})

    def emit(self, percent, stage):
        self.progress({"percent": percent, "stage": stage})

    def limited(self):
        return time.monotonic() >= min(self.deadline, self.source_deadline) or self.visited >= min(MAX_FILES, self.source_end)

    @contextmanager
    def source_budget(self, *, files=400, seconds=4):
        """A source allowance cannot leak into the next collector, even on error."""
        previous = self.source_end, self.source_deadline
        self.source_end = min(previous[0], self.visited + max(0, files))
        self.source_deadline = min(previous[1], self.deadline,
                                   time.monotonic() + max(0, seconds))
        try:
            yield
        finally:
            self.source_end, self.source_deadline = previous

    def clean(self, value, *, ocr=False):
        return _sanitize(_content_safe(value, ocr=ocr), self.secrets)

    def evidence_issues(self, value, source):
        if not isinstance(value, dict):
            return
        if value.get('evidence_kind') == 'memory_capture_request' and value.get('status') != 'finished':
            state = value.get('status')
            self.record(source, 'read_failed' if state == 'failed' else 'incomplete' if state in ('queued', 'accepted', 'running', 'timeout') else 'missing',
                        reason=self.clean(value.get('reason')), capture_status=self.clean(state),
                        request_id=self.clean(value.get('request_id')), capture_id=self.clean(value.get('capture_id')),
                        capture_age_seconds=value.get('capture_age_seconds'))
        if value.get('status') == 'pre_call_evidence_failed':
            self.record(source, 'read_failed', reason='hook_pre_call_evidence_failed')
        if value.get('evidence_kind') == 'python_allocations':
            state = value.get('status')
            identity = self.clean({k: value.get(k) for k in ('capture_id', 'pid', 'started_wall', 'enabled')})
            if state != 'finished':
                self.record(source, 'missing' if state == 'disabled' else ('read_failed' if state == 'capture_failed' else 'incomplete'),
                            reason='python_profile_disabled' if state == 'disabled' else 'python_profile_not_completed',
                            capture_status=self.clean(state), capture_identity=identity,
                            capture_reason=self.clean(value.get('reason', value.get('capture_failed'))))
            samples = value.get('samples')
            if value.get('omitted_samples') or (isinstance(samples, list) and any(
                    isinstance(item, dict) and item.get('omitted_sites') for item in samples)):
                self.record(source, 'omitted', reason='python_profile_detail_budget')
        if value.get('event') == 'evidence_capture_failed':
            self.record(source, 'read_failed', reason='source_evidence_capture_failed',
                        context=self.clean(value.get('context', {})))
        evidence = value.get('evidence', {})
        if isinstance(evidence, dict):
            failures = evidence.get('failures', [])
            if not isinstance(failures, list):
                self.record(source, 'read_failed', reason='invalid_evidence_failures')
                return
            for failure in failures[:64]:
                self.record(source, 'read_failed', reason='source_evidence_capture_failed',
                            context=self.clean(failure))

    def text_bytes(self, data, suffix, *, ocr=False, source='text'):
        text = data.decode("utf-8", errors="replace")
        if suffix == ".json":
            value = json.loads(text)
            self.evidence_issues(value, source)
            return _json(self.clean(value, ocr=ocr))
        if suffix == ".jsonl":
            lines = []
            for number, raw in enumerate(data.splitlines(), 1):
                if time.monotonic() >= min(self.deadline, self.source_deadline) or number > 10000:
                    self.record(source, 'omitted', reason='jsonl_line_or_time_limit', line=number)
                    break
                if not raw.strip():
                    continue
                try:
                    value = json.loads(raw)
                    self.evidence_issues(value, source)
                    lines.append(_json(self.clean(value, ocr=ocr)).replace(b"\n", b" "))
                except (ValueError, UnicodeError, RecursionError) as exc:
                    self.record(source, 'read_failed', reason='invalid_jsonl_line', line=number,
                                bytes=len(raw), sha256=hashlib.sha256(raw).hexdigest(),
                                error_type=type(exc).__name__)
            return b"\n".join(lines)
        return _sanitize(text, self.secrets).encode("utf-8")

    def add(self, archive, member, data, source):
        if member in self.members:
            return
        digest = hashlib.sha256(data).hexdigest()
        attachment = (member.startswith(('tasks/', 'receipts/'))
                      or (member.startswith('incidents/') and ('/evidence/' in member or '/ipc/' in member)))
        owner = {}
        if attachment:
            parts = member.split('/')
            if member.startswith('receipts/hook/'):
                task = self.receipt_task(parts)
                if task:
                    owner['task_id'] = task
            elif parts[0] == 'incidents':
                owner['incident_id'] = parts[2]
        if attachment and digest in self.attachment_paths:
            self.members.add(member)
            self.record(source, 'collected', logical_path=member, archive_path=self.attachment_paths[digest],
                        bytes=len(data), sha256=digest, **owner)
            return
        if self.bytes + len(data) > self.max_bytes:
            self.record(source, "omitted", reason="total_size_limit")
            return
        try:
            archive.writestr(member, data)
        except OSError as exc:
            raise ExportWriteError(type(exc).__name__) from exc
        self.bytes += len(data)
        self.members.add(member)
        if attachment:
            self.attachment_paths[digest] = member
        self.record(source, "collected", archive_path=member, bytes=len(data),
                    sha256=digest,
                    collected_at=datetime.now(timezone.utc).isoformat(), **owner)

    def source_allowed(self, path, allowed_root=None, *, allow_missing=False):
        """Reject linked descendants (including Windows junctions) before reading."""
        boundary = Path(allowed_root or self.root)
        path = Path(path)
        try:
            relative = path.relative_to(boundary)
            # Ancestors of an explicitly configured external update root count too.
            for ancestor in boundary.parents:
                info = ancestor.lstat()
                if stat.S_ISLNK(info.st_mode) or getattr(info, "st_file_attributes", 0) & 0x400:
                    return False
            current = boundary
            for part in (None, *relative.parts):
                if part is not None:
                    current /= part
                try:
                    info = current.lstat()
                except FileNotFoundError:
                    if allow_missing:
                        continue
                    raise
                if stat.S_ISLNK(info.st_mode) or getattr(info, "st_file_attributes", 0) & 0x400:
                    return False
            return path.resolve().is_relative_to(boundary.resolve())
        except (ValueError, OSError):
            return False

    def connection(self, name="worker_client.sqlite3"):
        path = self.root / name
        if not self.source_allowed(path):
            raise OSError("source_boundary")
        db = sqlite3.connect(path.as_uri() + "?mode=ro", uri=True, timeout=.25)
        try:
            db.row_factory = sqlite3.Row
            db.execute("PRAGMA query_only=ON")
            db.set_progress_handler(lambda: int(time.monotonic() >= self.deadline), 1000)
            db.execute("SELECT name FROM sqlite_master LIMIT 1").fetchone()
        except BaseException:
            db.close()
            raise
        return db

    def read_secrets(self):
        # Only credential fields are read internally; neither table is exported.
        try:
            db = self.connection()
            try:
                names = {r[0] for r in db.execute("SELECT name FROM sqlite_master WHERE type='table'")}
                if "binding" in names:
                    for row in db.execute("SELECT worker_token FROM binding LIMIT 10"):
                        if row[0]:
                            self.secrets.add(str(row[0]))
                if "client_settings" in names:
                    def find(v):
                        if isinstance(v, dict):
                            for k, item in v.items():
                                if _SECRET_KEY_RE.search(k) and isinstance(item, str) and len(item) >= 6:
                                    self.secrets.add(item)
                                find(item)
                        elif isinstance(v, list):
                            for item in v:
                                find(item)
                    for row in db.execute("SELECT key,value FROM client_settings LIMIT 1000"):
                        try:
                            value = json.loads(row["value"])
                            if _SECRET_KEY_RE.search(row["key"]) and isinstance(value, str):
                                self.secrets.add(value)
                            find(value)
                        except (ValueError, TypeError):
                            pass
            finally:
                db.close()
        except (OSError, sqlite3.Error):
            self.record("database_credentials", "read_failed", reason="credential_values_unavailable")

    def voice_receipt_path(self, account, epoch, mid):
        keys = (account, epoch, mid)
        if not all(isinstance(v, str) and v not in {'.', '..'} and v and
                   all(c.isalnum() or c in '-_' for c in v) for v in keys):
            return None
        return self.root / 'transactions/hook/voice-receipts' / account / epoch / (mid+'.json')

    def voice_receipt_known(self, attempt):
        """Collection hint only. Unreadable or mismatched receipts stay important."""
        from .shared_rules import hook_contract_rules as rules
        path = self.voice_receipt_path(*(attempt.get(k) for k in ('self_wxid', 'account_epoch', 'native_msg_id')))
        if path is None:
            return False
        if not self.source_allowed(path):
            return False
        try:
            with path.open('rb') as stream:
                data = stream.read(65537)
            value = json.loads(data) if len(data) <= 65536 else None
            return (isinstance(value, dict) and isinstance(value.get('receipt'), dict)
                    and value.get('attempt_digest') == rules.digest(attempt))
        except (OSError, ValueError, RecursionError):
            return False

    def database(self, archive, *, name="worker_client.sqlite3", tables=TABLES):
        if not (self.root / name).exists():
            self.record(name, "absent")
            return
        try:
            db = self.connection(name)
        except (OSError, sqlite3.Error) as exc:
            self.record(name, "read_failed", error_type=type(exc).__name__)
            return
        snapshots = []
        callback_packets = []
        snapshot_at = datetime.now(timezone.utc).isoformat()
        snapshot_deadline = min(self.deadline, time.monotonic() + DATABASE_SECONDS)
        try:
            db.set_progress_handler(lambda: int(time.monotonic() >= snapshot_deadline), 1000)
            db.execute("BEGIN")
            db.execute("SELECT name FROM sqlite_master LIMIT 1").fetchone()
            priority = SnapshotPriority(db, MAX_ROWS, self.record, self.voice_receipt_known, deadline=snapshot_deadline) if name == "worker_client.sqlite3" else None
            for table in tables:
                if self.limited() or time.monotonic() >= snapshot_deadline:
                    self.record(table, "omitted", reason="collection_limit")
                    continue
                try:
                    columns = [r["name"] for r in db.execute(f'PRAGMA table_info("{table}")')]
                    if not columns:
                        self.record(table, "absent")
                        continue
                    # Never materialize raw callback/history/audio BLOBs.
                    selected = [c for c in columns if c not in {"raw_body", "audio", "audio_hex"}]
                    expressions = []
                    for c in selected:
                        quoted = '"' + c.replace('"', '""') + '"'
                        expressions.append(f"CASE WHEN length({quoted}) > 65536 THEN "
                                           f"'[OMITTED: cell_size_limit]' ELSE {quoted} END AS {quoted}")
                    if "raw_body" in columns:
                        expressions.append('length(raw_body) AS raw_body_bytes')
                        if table == "hook_raw_inbox":
                            expressions.append("CASE WHEN length(raw_body)<=65536 THEN raw_body END AS diagnostic_callback")
                    query = (priority.query(table, ",".join(expressions)) if priority else
                             f'SELECT {",".join(expressions)}, 0 AS diagnostic_priority FROM "{table}" ORDER BY rowid DESC LIMIT ?')
                    rows = db.execute(query, (MAX_ROWS + 1,))
                    payload = []
                    table_bytes = 0
                    truncated = False
                    for row in rows:
                        if len(payload) >= MAX_ROWS or self.limited() or time.monotonic() >= snapshot_deadline:
                            truncated = True
                            self.record(table, "omitted", reason=("critical_rows_limit" if row["diagnostic_priority"]
                                        else "row_or_time_limit"), omitted_at_least=1,
                                        receive_seq=dict(row).get('receive_seq'),
                                        **({'original_count':None, 'collected_count':0, 'omitted_count':None}
                                           if table == 'hook_raw_inbox' else {}))
                            break
                        record = dict(row)
                        important = record.pop("diagnostic_priority", False)
                        if table == 'hook_voice_attempts' and important:
                            self.priority_voices.append(tuple(record.get(k) for k in
                                ('self_wxid', 'account_epoch', 'native_msg_id')))
                        callback = record.pop("diagnostic_callback", None)
                        if table == 'hook_raw_inbox':
                            entries, summary = summarize_callback(callback, raw_bytes=record.get('raw_body_bytes'),
                                expired=lambda: self.limited() or time.monotonic() >= snapshot_deadline)
                            record['callback_messages'] = entries
                            record['callback_summary'] = summary
                            for reason in summary['reasons']:
                                self.record(table, 'omitted', reason=reason, receive_seq=record.get('receive_seq'),
                                    original_count=summary['original_count'], collected_count=summary['collected_count'],
                                    omitted_count=summary['omitted_count'])
                        for k, v in record.items():
                            if v == "[OMITTED: cell_size_limit]":
                                self.record(table, "omitted", reason="cell_size_limit", field=k,
                                            receive_seq=record.get('receive_seq'))
                            if isinstance(v, str) and (k.endswith("_json") or k in {"metadata", "value"}):
                                try:
                                    record[k] = json.loads(v)
                                    if json_shape_invalid(table, k, record[k]):
                                        self.record(table, "read_failed", reason="invalid_snapshot_json_shape", field=k,
                                                    receive_seq=record.get('receive_seq'), event_uuid=record.get('event_uuid'))
                                        record[k] = {"invalid_json_shape": True, "bytes": len(v.encode('utf-8')),
                                                     "sha256": hashlib.sha256(v.encode('utf-8')).hexdigest()}
                                except (ValueError, RecursionError):
                                    record[k] = {"invalid_json": True}
                                    self.record(table, "read_failed", reason="invalid_snapshot_json", field=k,
                                                receive_seq=record.get('receive_seq'), event_uuid=record.get('event_uuid'))
                        cleaned = self.clean(record)
                        size = len(_json(cleaned))
                        if table_bytes + size > MAX_FILE_BYTES:
                            truncated = True
                            summary = record.get('callback_summary', {})
                            self.record(table, "omitted", reason="table_size_limit", receive_seq=record.get('receive_seq'),
                                        original_count=summary.get('original_count'), collected_count=0,
                                        omitted_count=summary.get('original_count'))
                            break
                        table_bytes += size
                        payload.append(cleaned)
                        if table == 'hook_raw_inbox':
                            callback_packets.append((record.get('receive_seq'), record['callback_summary']['original_count']))
                    rows.close()
                    if priority:
                        priority.captured_chain(table, payload)
                    data = _json({
                        "snapshot_at": snapshot_at, "database": name,
                        "consistent_database_snapshot": True,
                        "captured_at": datetime.now(timezone.utc).isoformat(),
                        "rows": payload, "limit": MAX_ROWS, "truncated": truncated,
                        "raw_bodies_excluded": True,
                        "selection_policy": "current_fault_then_unfinished_oldest_then_recent_history",
                    })
                    snapshots.append((f"state/{table}.json", data, table))
                    if table == "local_logs":
                        self.latest_logs = payload
                        snapshots.append(("logs/latest_logs.json", _json(payload), table))
                    if truncated:
                        self.record(table, "omitted", reason="row_or_time_limit")
                except (sqlite3.Error, ValueError) as exc:
                    self.record(table, "read_failed", error_type=type(exc).__name__)
        except sqlite3.Error as exc:
            self.record(name, "read_failed", error_type=type(exc).__name__)
        finally:
            db.close()  # Release the read snapshot before compression or file collection.
        for member, data, source in snapshots:
            self.add(archive, member, data, source)
            if source == 'hook_raw_inbox' and member not in self.members:
                for seq, original_count in callback_packets:
                    self.record(source, 'omitted', reason='callback_snapshot_total_size_limit', receive_seq=seq,
                                original_count=original_count, collected_count=0, omitted_count=original_count)

    def priority_recovery(self, archive):
        """Find unresolved journals independently of age, then follow their index.

        This reads evidence only. Receipt presence is a collection hint, never
        a business settlement decision. Discovery and output remain bounded.
        """
        hook = self.root / "transactions" / "hook"
        deadline = min(self.deadline, time.monotonic() + 8)
        examined = 0

        def records(folder, filename=None):
            nonlocal examined
            stack = [folder]
            while stack:
                directory = stack.pop()
                if not directory.exists():
                    continue
                if not self.source_allowed(directory):
                    self.record(str(directory.relative_to(self.root)), "omitted", reason="source_boundary")
                    continue
                try:
                    with os.scandir(directory) as listing:
                        for entry in listing:
                            examined += 1
                            if examined > 12000 or time.monotonic() >= deadline:
                                self.record("priority_recovery", "omitted", reason="discovery_limit")
                                return
                            path = Path(entry.path)
                            if not self.source_allowed(path):
                                self.record(str(path.relative_to(self.root)), "omitted", reason="source_boundary")
                                continue
                            if entry.is_dir(follow_symlinks=False):
                                stack.append(path)
                            elif path.suffix == ".json" and (filename is None or path.name == filename):
                                try:
                                    with path.open("rb") as stream:
                                        raw = stream.read(MAX_FILE_BYTES + 1)
                                    if len(raw) > MAX_FILE_BYTES:
                                        self.record(str(path.relative_to(self.root)), "omitted", reason="file_size_limit")
                                        continue
                                    value = json.loads(raw)
                                    if isinstance(value, dict):
                                        yield path, value
                                except (OSError, ValueError, RecursionError) as exc:
                                    self.record(str(path.relative_to(self.root)), "read_failed", error_type=type(exc).__name__)
                except OSError as exc:
                    self.record(str(directory.relative_to(self.root)), "read_failed", error_type=type(exc).__name__)

        def collect(path):
            member = "receipts/" + path.relative_to(self.root / "transactions").as_posix()
            if member in self.members:
                return
            if not path.exists():
                self.record(member, "absent")
                return
            self.visited += 1
            if self.limited():
                self.record(member, "omitted", reason="priority_budget_limit")
                return
            self.file(path, member, archive)

        for keys in self.priority_voices:
            path = self.voice_receipt_path(*keys)
            if path is None:
                self.record('priority_recovery/voice', 'omitted', reason='invalid_voice_reference')
            else:
                collect(path)

        # A locally retained flow can outlive its ACK. Keep that journal too.
        flows = {p.stem for p, _ in records(hook / "flows")
                 if not self.source_allowed(hook / "finished" / p.name)}
        try:
            db = self.connection()
            try:
                row = db.execute("SELECT value FROM client_settings WHERE key='runtime_control_v1'").fetchone()
                control = json.loads(row[0]) if row else {}
                flow = control.get("inflight_flow_id") if isinstance(control, dict) else None
                if isinstance(flow, str) and len(flow) <= 128 and Path(flow).name == flow:
                    flows.add(flow)
            finally:
                db.close()
        except (OSError, sqlite3.Error, ValueError):
            self.record("priority_recovery/runtime_control", "read_failed", reason="current_flow_unavailable")
        # Lost acknowledgements may have no sends/intent.json at all. Keep
        # their independent original request before optional historical files.
        for path, request in records(hook / 'recovery', 'request.json'):
            if request.get('flow_id') in flows or not self.source_allowed(path.parent / 'receipt.json'):
                collect(path)
                collect(path.parent / 'receipt.json')
                flow = request.get('flow_id')
                if isinstance(flow, str) and Path(flow).name == flow and flow not in {'.', '..'}:
                    self.priority_tasks.add(flow)
                    collect(hook / 'flows' / (flow + '.json'))
        self.priority_tasks.update(flows)
        for path, started in records(hook / "invites", "ui-started.json"):
            task = started.get("task_id")
            if isinstance(task, str) and path.parent.name == task and (task in flows or not self.source_allowed(hook / 'finished' / (task + '.json'))):
                self.priority_tasks.add(task)
                diagnostic = artifacts(self.root)/'tasks'/task/'diagnostics'
                if not any(self.source_allowed(diagnostic/name) for name in ('outcome.json', 'initialization.json')):
                    self.record('tasks/'+task+'/diagnostics', 'read_failed', reason='required_c1_diagnostics_missing', task_id=task)
                for name in ("pre-ui.json", "preparation.json", "ui-started.json", "submit-attempt.json", "outcome.json", "submission-proof.json"):
                    collect(path.parent / name)
                if (path.parent/'native-invite-boundary.json').exists():
                    collect(path.parent/'native-invite-boundary.json')
        actions = set()
        send_diagnostics = []
        for path, intent in records(hook / "sends", "intent.json"):
            action = intent.get("reply_action_id")
            if not isinstance(action, str) or path.parent.name != action:
                continue
            receipt = hook / "send-receipts" / (action + ".json")
            # A malformed/unreadable receipt is not evidence that we may omit
            # the original. Keep every unacknowledged action before history.
            receipt_valid = False
            if self.source_allowed(receipt):
                try:
                    with receipt.open("rb") as stream:
                        data = stream.read(MAX_FILE_BYTES + 1)
                    value = json.loads(data) if len(data) <= MAX_FILE_BYTES else None
                    receipt_valid = isinstance(value, dict) and value.get("automatic_resend_allowed") is False
                except (OSError, ValueError, RecursionError):
                    pass
            task = intent.get('task_id')
            if isinstance(task, str):
                self.action_tasks[action] = task
                if receipt_valid:
                    self.historical_tasks.setdefault(task, {})
            if receipt_valid and intent.get("task_id") not in flows:
                continue
            if isinstance(task, str):
                self.priority_tasks.add(task)
            actions.add(action)
            for name in ("permit.json", "intent.json", "trigger.json", "outcome.json", "response.json"):
                collect(path.parent / name)
            collect(receipt)
            task = intent.get("task_id")
            if isinstance(task, str) and task in flows:
                collect(hook / "flows" / (task + ".json"))
            if isinstance(task, str) and self.source_allowed(path.parent / 'trigger.json'):
                send_diagnostics.append((task, action))
        # Pick the latest complete capture per current action in each pool;
        # its references take priority over unrelated newer raw pages.
        for pool in (hook, hook / "history-reconcile"):
            latest = {}
            for path, index in records(pool / "history-artifact-index"):
                action = index.get("retained_reply_action_id")
                if action not in actions or not isinstance(index.get("files"), dict):
                    continue
                try:
                    stamp = path.stat().st_mtime
                except OSError as exc:
                    self.record(str(path.relative_to(self.root)), "read_failed", error_type=type(exc).__name__)
                    continue
                if action not in latest or stamp > latest[action][0]:
                    latest[action] = (stamp, path, index)
            for _, path, index in latest.values():
                collect(path)
                collect(pool / "history-receipts" / path.name)
                for relative in index["files"]:
                    ref = Path(relative)
                    if (ref.is_absolute() or len(ref.parts) != 2 or ".." in ref.parts
                            or ref.parts[0] not in {"history-captures", "history-coverage"}):
                        self.record("priority_recovery", "omitted", reason="invalid_index_reference")
                        continue
                    collect(pool / ref)

        # Supplementary metadata must not consume the budget ahead of any
        # unresolved original journal or its existing indexed history proof.
        # Closed tasks remain in the ordinary task-artifact pass.
        from .hook_send_diagnostics import diagnostic_path
        for task, action in send_diagnostics:
            try:
                diagnostic = diagnostic_path(self.root, task, action)
                member = 'tasks/' + diagnostic.relative_to(artifacts(self.root) / 'tasks').as_posix()
                self.visited += 1
                if self.limited():
                    self.record(member, 'omitted', reason='priority_budget_limit')
                    continue
                if self.source_allowed(diagnostic):
                    self.file(diagnostic, member, archive)
                else:
                    self.record(member, 'omitted', reason='send_diagnostics_unavailable_legacy_or_capture_failed')
            except ValueError:
                self.record('send_diagnostics', 'omitted', reason='invalid_send_identifier')

        for path, value in records(hook / 'finished'):
            if value.get('finished') is True and value.get('flow_id') == path.stem:
                self.historical_tasks[path.stem] = {}

    def priority_incidents(self, archive):
        """Current/related fault facts only, before optional performance detail.

        Resolve bounded authoritative IDs, not the whole incident directory.
        Historical incident traversal keeps its existing separate source budget.
        """
        selected = []
        roots = tuple(zip(incident_roots(self.root), ('current', 'legacy')))

        def select(value):
            if not isinstance(value, str) or not value.startswith('INC-') or len(value) > 128 or not all(c.isalnum() or c in '-_' for c in value):
                self.record('priority_incidents', 'omitted', reason='invalid_incident_reference')
            elif value not in selected:
                if len(selected) < 32:
                    selected.append(value)
                else:
                    self.record('priority_incidents/'+value, 'omitted', reason='priority_selection_limit')

        if self.requested_incident:
            select(self.requested_incident)
            if not selected:
                raise ValueError("INVALID_REQUESTED_INCIDENT")
        for root, _ in roots:
            if self.requested_incident and selected:
                break
            latest = root/'latest.json'
            if not latest.exists():
                continue
            if not self.source_allowed(latest):
                self.record('priority_incidents/latest', 'omitted', reason='source_boundary')
                continue
            try:
                with latest.open('rb') as stream:
                    raw = stream.read(65537)
                if len(raw) > 65536:
                    raise ValueError('latest_index_size')
                select(json.loads(raw)['incident_id'])
            except (OSError, ValueError, KeyError, TypeError) as exc:
                self.record('priority_incidents/latest', 'read_failed', error_type=type(exc).__name__)
        # Read just the small metadata records first. An unrelated historical ZIP may be
        # large; opening its entire contents would use the current fault's budget.
        headers = {}
        details = []
        discovery_deadline = min(self.deadline, time.monotonic() + 3)
        for root, label in roots:
            if not self.source_allowed(root):
                continue
            try:
                listing = os.scandir(root)
            except OSError as exc:
                self.record('incident_headers/'+label, 'read_failed', error_type=type(exc).__name__)
                continue
            with listing:
                for number, entry in enumerate(listing):
                    if number >= MAX_FILES or self.limited() or time.monotonic() >= discovery_deadline:
                        self.record('incident_headers/'+label, 'omitted', reason='discovery_limit')
                        break
                    path = Path(entry.path)
                    if (not entry.name.startswith('INC-') or not entry.name.endswith(('.zip', '.incident.json'))
                            or not self.source_allowed(path)):
                        continue
                    try:
                        facts = incident_records(path, lambda: self.limited() or time.monotonic() >= discovery_deadline)
                    except (OSError, ValueError, KeyError, TypeError, RuntimeError, zipfile.BadZipFile, RecursionError):
                        self.record('incidents/'+label+'/'+entry.name, 'read_failed', reason='incident_header_unavailable')
                        continue  # Preserve recoverable contents via the ordinary file pass.
                    headers[path] = facts[0]
                    details.extend(facts)
        # A legacy log may be the only explicit reference to an incident;
        # retain unresolved references and report absent originals as before.
        for row in self.latest_logs[:50]:
            meta = row.get('metadata')
            incident = meta.get('incident_id') if isinstance(meta, dict) else None
            if incident and not self.requested_incident and (not selected or timestamp(row.get('created_at')) is None):
                select(incident)
        has_fault_reference = any(header["incident_id"] in selected for header in headers.values())
        links = related_evidence(details, selected, self.latest_logs, self.priority_tasks)
        for key, value in sorted(links):
            if key == 'incident_id' and value not in selected:
                select(value)
        self.priority_tasks.update(v for k, v in links if k in {'task_id', 'flow_id'})
        for path, header in headers.items():
            incident = header['incident_id']
            if ('incident_id', incident) in links:
                if incident not in selected:
                    selected.append(incident)
            else:
                task = header.get('task_id')
                if isinstance(task, str):
                    self.historical_tasks[task] = header
                label = 'current' if path.parent == roots[0][0] else 'legacy'
                self.record('incidents/'+label+'/'+path.name, 'indexed', **self.clean(self.summary(header)))
                self.priority_incident_paths.add(path)
        for row in sorted([*details, *self.latest_logs], key=lambda v: timestamp(v.get('created_at')) or 0):
            task = row.get('task_id')
            if isinstance(task, str):
                self.task_metadata.setdefault(task, {}).update(self.summary(row))
        self.select_task_directories(has_fault_reference)
        # Keep unknown/unowned receipts. Only suppress attachments we can tie
        # to a historical task; pending journals have already been collected.
        for task in self.historical_tasks.keys() - self.priority_tasks:
            self.index_task(task)
        with self.source_budget():
            for incident in selected:
                found = False
                for root, label in roots:
                    for suffix in ('.zip', '.incident.json'):
                        path = root/(incident + suffix)
                        if not path.exists():
                            continue
                        found = True
                        member = 'incidents/'+label+'/'+path.name
                        if self.limited():
                            self.record(member, 'omitted', reason='priority_time_or_file_limit')
                            continue
                        self.visited += 1
                        self.file(path, member, archive, allowed_root=self.root)
                        self.priority_incident_paths.add(path)
                if not found:
                    self.record('priority_incidents/'+incident, 'read_failed', reason='referenced_incident_unavailable_or_pending')

    @staticmethod
    def summary(row):
        build = row.get('build')
        fields = {key: row[key] for key in ('task_id', 'incident_id', 'created_at', 'error_code', 'version')
                  if isinstance(row.get(key), str)}
        if isinstance(build, dict) and isinstance(build.get('version'), str):
            fields['version'] = build['version']
        return fields

    def select_task_directories(self, has_fault_reference):
        folder = artifacts(self.root)/'tasks'
        if not self.source_allowed(folder):
            return
        tasks = {}
        try:
            with os.scandir(folder) as listing:
                for number, entry in enumerate(listing):
                    if number >= MAX_FILES or self.limited():
                        self.record('tasks', 'omitted', reason='directory_listing_limit')
                        break
                    if entry.is_dir(follow_symlinks=False) and self.source_allowed(Path(entry.path)):
                        tasks[entry.name] = entry.stat(follow_symlinks=False).st_mtime
        except OSError as exc:
            self.record('tasks', 'read_failed', error_type=type(exc).__name__)
        has_task_details = bool(self.priority_tasks.intersection(tasks))
        if tasks and (not has_fault_reference or (not self.requested_incident and not has_task_details)):
            # Directory mtime alone cannot identify all tasks from the latest run.
            # Use the sampler's existing session ranges when available, leaving
            # its collection/export policy untouched.
            if not has_task_details:
                self.priority_tasks.add(max(tasks, key=tasks.get))
            index = artifacts(self.root)/'performance'/'index.json'
            if self.source_allowed(index):
                try:
                    with index.open('rb') as stream:
                        raw = stream.read(256 * 1024 + 1)
                    if len(raw) <= 256 * 1024:
                        segments = json.loads(raw)['segments']
                        if segments:
                            session = max(segments, key=lambda item: item['last'])['session']
                            start = min(item['first'] for item in segments if item['session'] == session)
                            self.priority_tasks.update(task for task, stamp in tasks.items() if stamp >= start)
                except (OSError, ValueError, TypeError, KeyError, RecursionError):
                    pass  # Retain the known task details when the session range is unavailable.
        for task, mtime in tasks.items():
            if task not in self.priority_tasks:
                metadata = self.task_metadata.setdefault(task, {})
                outcome = folder/task/'diagnostics'/'outcome.json'
                if not self.limited() and not metadata.get('error_code') and self.source_allowed(outcome):
                    try:
                        with outcome.open('rb') as stream:
                            data = stream.read(65537)
                        if len(data) <= 65536:
                            result = json.loads(data)
                            if isinstance(result, dict):
                                metadata.update(self.summary(result))
                                if isinstance(result.get('captured_at'), str):
                                    metadata['captured_at'] = result['captured_at']
                    except (ValueError, OSError, RecursionError):
                        pass  # The log/index still identifies this historical task.
                self.historical_tasks[task] = metadata
                self.index_task(task, mtime)

    def index_task(self, task, mtime=None):
        if task in self.indexed_tasks:
            return
        details = self.summary(self.historical_tasks.get(task, {}))
        details.update(self.task_metadata.get(task, {}))
        details['task_id'] = task
        if mtime is not None:
            details['directory_modified_at'] = datetime.fromtimestamp(mtime, timezone.utc).isoformat()
        self.record('tasks/'+task, 'indexed', **self.clean(details))
        self.indexed_tasks.add(task)

    def receipt_task(self, parts):
        if len(parts) < 4 or parts[:2] != ['receipts', 'hook']:
            return None
        pool, name = parts[2], Path(parts[-1]).stem
        if pool in {'finished', 'flows'}:
            return name
        if pool == 'invites':
            return parts[-2]
        if pool in {'sends', 'send-receipts'}:
            return self.action_tasks.get(parts[-2] if pool == 'sends' else name)
        return None

    def historical_receipt(self, member):
        task = self.receipt_task(member.split('/'))
        if task in self.historical_tasks and task not in self.priority_tasks:
            self.index_task(task)
            return True
        return False

    def tree(self, folder, prefix, archive, *, update_only=False, allowed_root=None, ocr=False, task_priority=None):
        if not folder.exists():
            self.record(prefix, "absent")
            return
        if not self.source_allowed(folder, allowed_root):
            self.record(prefix, "omitted", reason="source_boundary")
            return
        # One noisy/legacy source cannot consume the entire export budget.
        # The two task passes share the original source budget. Splitting
        # essential and historical evidence must not double its allowance.
        used_count, used_seconds = self.tree_usage.get(prefix, (0, 0))
        started, first_visited = time.monotonic(), self.visited
        def walk(directory, relative, depth=0):
            if self.limited() or depth > 32:
                self.record(prefix, "omitted", reason="time_or_file_limit")
                return
            try:
                if not self.source_allowed(directory, allowed_root):
                    self.record(f"{prefix}/{relative}", "omitted", reason="source_boundary")
                    return
                if update_only:
                    expected = {"update-state.json"} if directory == folder else (
                        {"update-result.json", "worker-startup.jsonl", "updater-startup.jsonl"}
                        if directory.name == "control" else set())
                    for name in sorted(expected):
                        if not (directory / name).exists():
                            self.record(f"{prefix}/{relative}/{name}", "absent")
                with os.scandir(directory) as listing:
                    recent = []
                    for entry in listing:
                        if len(recent) >= MAX_FILES or self.limited():
                            self.record(f"{prefix}/{relative}", "omitted", reason="directory_listing_limit")
                            break
                        try:
                            recent.append((entry.stat(follow_symlinks=False).st_mtime, entry))
                        except OSError as exc:
                            self.record(f"{prefix}/{relative}/{entry.name}", "read_failed", error_type=type(exc).__name__)
                    recent.sort(key=lambda item: (directory == folder and prefix == 'tasks'
                                and item[1].name in self.priority_tasks, item[0]), reverse=True)
                    for _, entry in recent:
                        if directory == folder and task_priority is not None:
                            if entry.name in self.indexed_tasks:
                                continue
                            if (entry.name in self.priority_tasks) != task_priority:
                                continue
                        if self.limited():
                            self.record(prefix, "omitted", reason="time_or_file_limit")
                            return
                        self.visited += 1
                        rel = f"{relative}/{entry.name}".lstrip("/")
                        if not self.source_allowed(Path(entry.path), allowed_root):
                            self.record(f"{prefix}/{rel}", "omitted", reason="source_boundary")
                            continue
                        if entry.is_dir(follow_symlinks=False):
                            if prefix.startswith('tasks/legacy-') and entry.name in self.indexed_tasks:
                                continue
                            if prefix == "receipts" and directory == self.root/"transactions"/"hook" and entry.name in {
                                "sends", "send-receipts", "history-receipts", "history-captures", "friend-discovery", "friend-reads", "relationship-reviews",
                            }:
                                continue
                            if folder == artifacts(self.root) and entry.name in {
                                "tasks", "runtime", "incidents", "ui_failures", "wechat_c2", "performance",
                            }:
                                continue
                            if entry.name in {"exports", "download", "staging", "backup", "control", "failed-program", "roi"}:
                                if update_only and entry.name == "control":
                                    walk(Path(entry.path), rel, depth+1)
                                continue
                            walk(Path(entry.path), rel, depth+1)
                        elif entry.is_file(follow_symlinks=False):
                            path = Path(entry.path)
                            if path in self.priority_incident_paths:
                                continue
                            if path.resolve() == self.destination.resolve() or path.name.endswith(".tmp"):
                                continue
                            if update_only and path.name not in UPDATE_DIAGNOSTICS:
                                continue
                            if self.historical_receipt(f"{prefix}/{rel}"):
                                continue
                            self.file(path, f"{prefix}/{rel}", archive, allowed_root=allowed_root,
                                      ocr=ocr or (prefix == "tasks" and "ocr" in Path(rel).parts))
            except OSError as exc:
                self.record(f"{prefix}/{relative}", "read_failed", error_type=type(exc).__name__)
        with self.source_budget(files=400-used_count, seconds=4-used_seconds):
            try:
                walk(folder, "")
            finally:
                self.tree_usage[prefix] = (used_count+self.visited-first_visited,
                                           used_seconds+time.monotonic()-started)

    def file(self, path, member, archive, *, allowed_root=None, ocr=False):
        if not self.source_allowed(path, allowed_root, allow_missing=True):
            self.record(member, "omitted", reason="source_boundary")
            return
        if _FORBIDDEN_FILE_RE.search(path.name) or path.suffix.lower() not in TEXT_SUFFIXES | IMAGE_SUFFIXES | {".zip"}:
            self.record(member, "omitted", reason="unsupported_or_private_file")
            return
        if path.suffix.lower() == '.zip' and member.startswith('incidents/'):
            try:
                with path.open("rb") as stream:
                    self.incident_zip(stream, member, archive)
            except (OSError, ValueError, zipfile.BadZipFile, RuntimeError, RecursionError) as exc:
                self.record(member, "read_failed", error_type=type(exc).__name__)
            return
        observed_file = path.is_file()
        try:
            # Bound actual reads too (file may grow after stat).
            with path.open("rb") as stream:
                data = stream.read(MAX_FILE_BYTES + 1)
            if len(data) > MAX_FILE_BYTES:
                self.record(member, "omitted", reason="file_size_limit")
                return
            if path.suffix.lower() in TEXT_SUFFIXES:
                data = self.text_bytes(data, path.suffix.lower(), ocr=ocr, source=member)
        except FileNotFoundError:
            self.record(member, "read_failed" if observed_file else "missing", reason="file_not_found",
                        error_type="FileNotFoundError")
            return
        except (OSError, ValueError, RuntimeError, RecursionError) as exc:
            self.record(member, "read_failed", error_type=type(exc).__name__)
            return
        if path.suffix.lower() == ".zip":
            try:
                self.incident_zip(data, member, archive)
            except (ValueError, zipfile.BadZipFile, RuntimeError, RecursionError) as exc:
                self.record(member, "read_failed", error_type=type(exc).__name__)
            return
        # Destination failures abort atomically; never present a broken ZIP as partial success.
        self.add(archive, member, data, member)

    def incident_zip(self, data, member, archive):
        with zipfile.ZipFile(io.BytesIO(data) if isinstance(data, bytes) else data) as source:
            for info in source.infolist():
                self.visited += 1
                if self.limited():
                    self.record(member, "omitted", reason="time_or_file_limit")
                    break
                path = Path(info.filename)
                if info.is_dir():
                    continue
                if (path.is_absolute() or ".." in path.parts or "\\" in info.filename
                        or info.file_size > MAX_FILE_BYTES or _FORBIDDEN_FILE_RE.search(path.name)
                        or path.suffix.lower() not in TEXT_SUFFIXES | IMAGE_SUFFIXES):
                    self.record(f"{member}/{info.filename}", "omitted", reason="unsafe_or_oversize_member")
                    continue
                source_name = f"{member}!/{info.filename}"
                try:
                    raw = source.read(info)
                    if path.suffix.lower() in TEXT_SUFFIXES:
                        raw = self.text_bytes(raw, path.suffix.lower(), ocr="ocr" in path.parts, source=source_name)
                except (OSError, ValueError, RuntimeError, RecursionError, zipfile.BadZipFile) as exc:
                    self.record(source_name, "read_failed", error_type=type(exc).__name__)
                    continue
                self.add(archive, f"{member.removesuffix('.zip')}/{info.filename}", raw, source_name)

    def installation_rdv(self, archive):
        from .hook_config import HookDeployment, DEPLOYMENT_KEY
        from .hook_rdv_diagnostics import snapshot
        try:
            db = self.connection()
            try:
                row = db.execute("SELECT value FROM client_settings WHERE key=?", (DEPLOYMENT_KEY,)).fetchone()
                from .hook_rdv_reprepare import INTENT_KEY
                intent_row = db.execute("SELECT value FROM client_settings WHERE key=?", (INTENT_KEY,)).fetchone()
            finally:
                db.close()
            deployment = HookDeployment.from_payload(json.loads(row[0])) if row else None
            if deployment is None:
                raise ValueError("missing")
            value = snapshot(deployment=deployment)
            intent = json.loads(intent_row[0]) if intent_row else None
            phase = intent.get("phase") if isinstance(intent, dict) else None
            value["preparation_phase"] = phase if phase in {"requested", "configured", "complete"} else ("unavailable" if intent_row else "not_requested")
        except (OSError, ValueError, TypeError, sqlite3.Error):
            value = {"status": "configuration_unavailable"}
        self.add(archive, "state/installation-rdv.json", _json(value), "installation-rdv")

    def run(self):
        self.destination.parent.mkdir(parents=True, exist_ok=True)
        temporary = self.destination.with_name(f".{self.destination.name}.{uuid.uuid4().hex}.tmp")
        self.emit(5, "读取诊断配置")
        self.read_secrets()
        try:
            with zipfile.ZipFile(temporary, "w", compression=zipfile.ZIP_DEFLATED, compresslevel=1) as archive:
                self.emit(15, "读取最新状态")
                from .memory_evidence_coverage import coverage
                self.add(archive, "memory/coverage.json", json.dumps(coverage()).encode(), "generated-memory-coverage")
                if self.capture_request is not None:
                    self.add(archive, 'memory/request.json', _json(self.clean(self.capture_request)), 'generated-memory-request')
                    self.evidence_issues(self.capture_request, 'memory/request.json')
                    report = self.capture_request.get('report_file')
                    if isinstance(report, str) and re.fullmatch(r'[0-9a-f]{32}\.json', report):
                        self.file(artifacts(self.root)/'runtime/python-memory'/report,
                                  'logs/runtime/python-memory/'+report, archive, allowed_root=self.root)
                    for name in ('python-memory-status.json', 'python-memory-gap.json', 'memory-capture-gap.json'):
                        self.file(artifacts(self.root)/'runtime'/name, 'logs/runtime/'+name, archive, allowed_root=self.root)
                self.installation_rdv(archive)
                self.database(archive)
                self.database(archive, name="worker_telemetry.sqlite3", tables=(
                    "telemetry_stage_events", "telemetry_process_links",
                    "telemetry_stage_attempts", "telemetry_authority_snapshots"))
                self.tree(self.root/"transactions"/"hook"/"relationship-reviews",
                          "receipts/hook/relationship-reviews", archive, allowed_root=self.root)
                for directory in ('friend-discovery',):
                    self.tree(self.root/"transactions"/"hook"/directory,
                              "receipts/hook/"+directory, archive, allowed_root=self.root)
                self.priority_recovery(archive)
                self.priority_incidents(archive)
                self.file(self.root/"storage-maintenance.json", "logs/storage-maintenance.json",
                          archive, allowed_root=self.root)
                # A failed task diagnostic may exist only in this bounded
                # fallback log. Keep it with current proofs before old images.
                self.tree(artifacts(self.root)/"runtime", "logs/runtime", archive)
                if not (artifacts(self.root)/"runtime"/"python-memory-status.json").exists():
                    self.record("python_allocations", "missing", reason="not_enabled_or_no_capture")
                self.tree(artifacts(self.root)/"tasks", "tasks", archive, task_priority=True)
                updates_root = update_root(self.root).absolute()
                # Current recovery proofs first; legacy incident volume cannot starve them.
                sources = [
                    *[(self.root/"transactions"/"hook"/name, "receipts/hook/"+name, False, self.root, False)
                      for name in ("sends", "send-receipts", "history-receipts", "history-captures")],
                    (self.root/"transactions", "receipts", False, self.root, False),
                    (updates_root, "logs/update", True, updates_root, False),
                    (self.root/"diagnostics", "logs/legacy-startup", False, self.root, False),
                    (self.root.parent/"CheJinWorker"/"diagnostics", "logs/legacy-packaging-startup", False, self.root.parent, False),
                    (incident_roots(self.root)[0], "incidents/current", False, self.root, False),
                    (self.root/"transactions"/"hook"/"roi", "tasks/legacy-hook", False, self.root, True),
                    (artifacts(self.root)/"ui_failures", "tasks/legacy-ui", False, self.root, True),
                    (artifacts(self.root)/"wechat_c2", "tasks/legacy-ocr", False, self.root, True),
                    (artifacts(self.root), "tasks/legacy-artifacts", False, self.root, False),
                    (incident_roots(self.root)[1], "incidents/legacy", False, self.root, False),
                    (artifacts(self.root)/"tasks", "tasks", False, self.root, False),
                ]
                for index, (folder, prefix, updates, boundary, ocr) in enumerate(sources):
                    self.emit(25 + int(index * 65 / len(sources)), "收集现场和关联凭证")
                    self.tree(folder, prefix, archive, update_only=updates, allowed_root=boundary, ocr=ocr,
                              task_priority=False if prefix == "tasks" else None)
                    if prefix == "receipts":
                        from .performance_export import collect as collect_performance
                        collect_performance(self, archive)
                        from .windows_exit_evidence import collect as collect_windows_events
                        collect_windows_events(self, archive)
                from .memory_evidence_coverage import current_collection
                self.add(archive, 'memory/collection.json', _json(self.clean(current_collection(self.capture_request, self.entries))), 'generated-memory-collection')
                issues = [e for e in self.entries if e["status"] in {"read_failed", "omitted"}
                          or (e.get("source") == "memory/request.json"
                              and e["status"] in {"missing", "incomplete"})]
                manifest = {"schema_version": 2, "exported_at": datetime.now(timezone.utc).isoformat(),
                            "build": build_identity(),
                            "log_last_at": self.latest_logs[0].get("created_at") if self.latest_logs else None,
                            "partial": bool(issues), "limits": {"bytes": self.max_bytes, "files": MAX_FILES,
                            "rows_per_table": MAX_ROWS, "seconds": MAX_SECONDS}, "sources": self.entries,
                            "business_actions_performed": False,
                            "content_policy": "Conversation/audio bodies and credentials excluded; screenshots may contain customer information."}
                if "logs/latest_logs.json" not in self.members:
                    archive.writestr("logs/latest_logs.json", b"[]")
                archive.writestr("收集清单.json", _json(manifest))
                archive.writestr("export.json", _json(manifest))
                archive.writestr("evidence-index/export.json", _json({
                    "schema_version": 2,
                    "files": [e for e in self.entries if e["status"] == "collected"],
                    "history": [e for e in self.entries if e["status"] == "indexed"],
                    "omissions": issues,
                }))
                archive.writestr('发送取证说明.txt', (
                    '发送证据供技术提供方定位，不作为发送成功判定。\n'
                    '1. tasks/<任务ID>/diagnostics/send-<回复动作ID>.json：原调用返回、耗时、微信版本、DLL摘要及历史记录变化。\n'
                    '2. receipts/hook/sends/：原始申请、触发、返回及结果凭证；send-receipts/：后台最终结算。\n'
                    '3. 按 database + database_generation + local_id 区分记录；同文的新 local_id 不能替代原发送。\n'
                    '4. Status 仅原样取值（最多64字符），含义需提供方解释；空值、缺字段、读取失败分别记录。\n'
                    '5. read_completed 只表示本次查询校验完成，不代表历史业务完整或发送成功。原记录查不到不等于删除或未送达。\n'
                    '6. omitted_events/omitted_rows 是体积限制省略数；gaps 和收集清单列缺项。旧版本没有的现场无法补造。\n'
                    '7. 未抓取网络包，也未获得提供方内部日志/微信服务器回执；这些原因仍可能需要提供方结合时间和编号查询。\n'
                    '8. 本包排除正文和凭据；通过 reply_text_hash 比较同文。导出不会重发、重试或修改原凭证。\n'
                ).encode('utf-8'))
                archive.writestr("诊断摘要.txt", (
                    "车金故障证据\n包含故障现场、导出时状态和关联凭证；未执行任何业务动作。\n"
                    + ("部分材料未收集，请先查看收集清单中的缺项。\n" if issues else "已完成本次收集，请查看收集清单。\n")
                    + "历史任务索引见 evidence-index/export.json 的 history；相同附件按 files 中的 logical_path 查 archive_path。\n"
                    + "state 内的任务、消息及动作编号可用于查询后台记录。\n"
                    + "本包含本机现场，仅用于授权排查，不应提交公开仓库。\n").encode("utf-8"))
            # Publish the completed ZIP exclusively: never replace an earlier
            # diagnostic package, including when two exports choose one name.
            # The temporary file is in this same destination directory.
            if os.name == 'nt':
                os.rename(temporary, self.destination)  # Windows refuses existing destinations.
            else:
                os.link(temporary, self.destination)
            self.emit(100, "导出完成" if not issues else "导出完成，部分证据缺失")
            return self.destination
        finally:
            temporary.unlink(missing_ok=True)


def export_bundle(root, destination, progress=None, **limits):
    return Collector(root, destination, progress, **limits).run()
