"""Transactional raw-to-observation projection. No network or business side effects."""
from __future__ import annotations

import hashlib
import json
from dataclasses import asdict
from typing import Any

from . import storage
from .hook_facts import callback_observations
from .hook_inbox import HookReceiveScope
from .models import utc_now_iso
from . import hook_callback_contract

PROJECTION_VERSION = "hook-observation-projection-v4"
READABLE_PROJECTION_VERSIONS = frozenset({"hook-observation-projection-v2", "hook-observation-projection-v3", PROJECTION_VERSION})
# Both intake and business recovery write the same SQLite projection table.
PROJECTION_MAX_ENTRIES = hook_callback_contract.MAX_CALLBACK_ENTRIES


def create_projection_store() -> "NativeProjectionStore":
    return NativeProjectionStore(max_projection_bytes=hook_callback_contract.RETAINED_BYTES_LIMIT, max_entries=PROJECTION_MAX_ENTRIES)


PROJECTION_FIELDS = ("receive_seq", "contract_version", "projection_digest", "projection_json", "projected_at")


class NativeProjectionStore:
    def __init__(self, *, max_projection_bytes: int | None, max_entries: int) -> None:
        if ((max_projection_bytes is not None and (type(max_projection_bytes) is not int or max_projection_bytes <= 0))
                or type(max_entries) is not int or max_entries <= 0):
            raise ValueError("HOOK_PROJECTION_LIMIT_INVALID")
        self.max_projection_bytes = max_projection_bytes
        self.max_entries = max_entries

    @staticmethod
    def _verify_schema(conn):
        fields = tuple(r["name"] for r in conn.execute("PRAGMA table_info(hook_observation_projection)"))
        if fields != PROJECTION_FIELDS:
            raise RuntimeError("HOOK_PROJECTION_SCHEMA_UNSUPPORTED")

    def project_next(self, scope: HookReceiveScope) -> dict[str, Any] | None:
        """Project one complete package. Repeat calls resume after committed rows.

        Scope is explicit, including the original process generation. Runtime
        recovery must present each retained scope; it cannot relabel old data
        as a newly logged-in account. This store creates no upload authorization.
        """
        with storage.db_connection() as conn:
            try:
                tables = {entry[0] for entry in conn.execute(
                    "SELECT name FROM sqlite_master WHERE type='table' AND name IN ('hook_raw_inbox','hook_observation_projection')")}
                if 'hook_raw_inbox' not in tables:
                    return None
                pending_from = """ FROM hook_raw_inbox i
                    LEFT JOIN hook_observation_projection p ON p.receive_seq=i.receive_seq
                    WHERE p.receive_seq IS NULL AND i.self_wxid=? AND i.account_epoch=?
                    AND i.process_generation=? ORDER BY i.receive_seq ASC LIMIT 1"""
                scope_key = (scope.self_wxid, scope.account_epoch, scope.process_generation)
                if 'hook_observation_projection' in tables:
                    self._verify_schema(conn)
                    if conn.execute("SELECT 1" + pending_from, scope_key).fetchone() is None:
                        return None
                elif conn.execute("SELECT 1 FROM hook_raw_inbox WHERE self_wxid=? AND account_epoch=? "
                                  "AND process_generation=? LIMIT 1", scope_key).fetchone() is None:
                    return None
                conn.execute("BEGIN IMMEDIATE")
                conn.execute("""CREATE TABLE IF NOT EXISTS hook_observation_projection (
                    receive_seq INTEGER PRIMARY KEY REFERENCES hook_raw_inbox(receive_seq),
                    contract_version TEXT NOT NULL, projection_digest TEXT NOT NULL,
                    projection_json TEXT NOT NULL, projected_at TEXT NOT NULL)""")
                self._verify_schema(conn)
                row = conn.execute("SELECT i.*" + pending_from, scope_key).fetchone()
                if row is None:
                    conn.commit()
                    return None
                raw = row["raw_body"]
                if not isinstance(raw, bytes) or hashlib.sha256(raw).hexdigest() != row["raw_digest"]:
                    raise RuntimeError("HOOK_RAW_EVIDENCE_CHANGED")
                payload = {"contract_version": PROJECTION_VERSION, "event_uuid": row["event_uuid"],
                    "receive_seq": row["receive_seq"], "raw_evidence_digest": row["raw_digest"],
                    "observed_at": row["received_at"], "status": "projected", "reason_code": None,
                    "observations": []}
                try:
                    observations = callback_observations(raw, scope, event_uuid=row["event_uuid"],
                        receive_seq=row["receive_seq"], max_entries=self.max_entries)
                    payload["observations"] = [asdict(o) for o in observations]
                except ValueError as exc:
                    payload["status"] = "quarantined"
                    code = str(exc)
                    payload["reason_code"] = code if code.startswith("HOOK_") and code.replace("_", "").isalnum() else "HOOK_PROJECTION_INVALID"
                encoded = json.dumps(payload, ensure_ascii=False, sort_keys=True, separators=(",", ":"), allow_nan=False)
                if self.max_projection_bytes is not None:
                    used = conn.execute("SELECT COALESCE(SUM(length(CAST(projection_json AS BLOB))),0) FROM hook_observation_projection").fetchone()[0]
                    if used + len(encoded.encode("utf-8")) > self.max_projection_bytes:
                        raise RuntimeError("HOOK_PROJECTION_CAPACITY_EXCEEDED")
                conn.execute("INSERT INTO hook_observation_projection VALUES (?,?,?,?,?)",
                    (row["receive_seq"], PROJECTION_VERSION, hashlib.sha256(encoded.encode("utf-8")).hexdigest(), encoded, utc_now_iso()))
                conn.commit()
                from .performance_evidence import emit
                emit('counter', name='projected_packages', count=1, rows=len(payload['observations']), status=payload['status'])
                return payload
            except Exception:
                conn.rollback()
                raise
