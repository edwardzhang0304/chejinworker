"""Missing media can use two real coverage receipts only within one proven history."""
from copy import deepcopy

import pytest
from sqlalchemy import select

from app.contracts.shared_rules import shared_adapter
from app.core.database import SessionLocal
from app.models.c3 import HandoffEvent
from app.models.hook_native import HookHistoryReceipt
from app.models.wechat import MessageEvent, WechatSessionBinding
from app.services.hook_handoff_order import _retained_history
from test_hook_business_http import clean, native_payload, store_dispatch
from test_hook_history_business_http import bound, coverage, upload
from test_hook_handoff_history import append_row


@pytest.mark.parametrize(("kind", "case", "settles"), [
    ("49", "same_history", True),
    ("3", "same_history", True),
    ("3", "reopened_database", True),
    ("49", "missing_witness", False),
    ("49", "changed_witness_position", False),
    ("49", "mixed_handoff", False),
])
def test_missing_media_handoff_needs_consistent_receipts(monkeypatch, kind, case, settles):
    worker, _, account, binding = bound()
    old = coverage(binding)
    old["schema_version"] = "hook-history-coverage-v2"
    for scan in old["scans"]:
        media = scan["databases"][0]["pages"][0][-1]
        media.update(Type=kind, StrContent="" if kind == "49" else "<msg><img/></msg>")
    first, _ = upload(worker, account, binding, old, monkeypatch)
    assert first.status_code == 200, first.text
    with SessionLocal() as db:
        event = db.scalars(select(HandoffEvent)).one()
        event_id = event.id
        assert event.closed_at is None
        if case == "mixed_handoff":
            event.risk_flags = [*event.risk_flags, "contact_identity_unconfirmed"]
            db.commit()

    current = deepcopy(old)
    append_row(current, sender="1", text="我来帮你看。")
    for scan in current["scans"]:
        database = scan["databases"][0]
        rows = database["pages"][0]
        rows.pop(1)
        database.update(row_count="2", count_after="2")
        if case == "reopened_database":
            database["generation"] = "b" * 64
            scan["catalog_fingerprint"] = shared_adapter("hook_contract_rules").digest(
                [[database["name"], database["generation"]]])
        elif case == "missing_witness":
            rows[0]["MsgSvrID"] = "7000000000000000012"
        elif case == "changed_witness_position":
            rows[0]["MsgSequence"] = str(int(rows[0]["MsgSequence"]) - 1)
    latest, _ = upload(worker, account, binding, current, monkeypatch)
    assert latest.status_code == 200, latest.text
    assert latest.json()["data"]["history_ready"]
    with SessionLocal() as db:
        assert (db.get(HandoffEvent, event_id).closed_at is not None) is settles


@pytest.mark.parametrize("opening_available", [True, False], ids=["first-valid", "no-valid-receipt"])
def test_legacy_callback_image_opening_receipt(monkeypatch, opening_available):
    worker, _, account, binding = bound()
    snapshot = coverage(binding)
    snapshot["schema_version"] = "hook-history-coverage-v2"
    for scan in snapshot["scans"]:
        scan["databases"][0]["pages"][0][-1].update(Type="3", StrContent="<msg><img/></msg>")
    media_id = snapshot["scans"][0]["databases"][0]["pages"][0][-1]["MsgSvrID"]
    callback = native_payload(worker, binding, mid=media_id)
    callback["messages"][0].update(message_type="image", content=None, media_stage="metadata_observed")
    observed = store_dispatch(worker, callback)
    assert observed.status_code == 200, observed.text
    trigger_id, = observed.json()["data"]["new_message_event_ids"]

    def sync():
        response, _ = upload(worker, account, binding, snapshot, monkeypatch)
        assert response.status_code == 200, response.text
        return response.json()["data"]

    first = sync()
    assert first["history_ready"]
    if opening_available:
        # A later successful observation must not supplant the first valid one.
        assert sync()["history_ready"]
    append_row(snapshot, sender="1", text="我来帮你看。")
    for scan in snapshot["scans"]:
        scan["databases"][0]["pages"][0][-1]["MsgSvrID"] = "0"
    pending = sync()
    assert not pending["history_ready"]
    with SessionLocal() as db:
        handoff = db.scalars(select(HandoffEvent)).one()
        assert handoff.trigger_message_event_ids == [trigger_id]
        handoff.ai_payload = {k: v for k, v in handoff.ai_payload.items() if k != "opening_history_receipt_id"}
        if not opening_available:
            db.delete(db.get(HookHistoryReceipt, first["history_receipt_id"]))
        db.commit()

    with SessionLocal() as db:
        trigger = db.get(MessageEvent, trigger_id)
        assert trigger.read_run_id == callback["source_event_uuid"] != first["capture_id"]
        assert trigger.evidence["native_history_receipt_id"] == pending["history_receipt_id"]
        handoff = db.scalars(select(HandoffEvent)).one()
        proof = _retained_history(db, db.get(WechatSessionBinding, binding["binding_id"]), handoff,
                                  trigger, shared_adapter("hook_history_rules"))
        if opening_available:
            assert proof and proof[0] == handoff.ai_payload["opening_history_receipt_id"] == first["history_receipt_id"]
        else:
            assert proof is None and "opening_history_receipt_id" not in handoff.ai_payload
        db.commit()

    # The callback is still uncovered after local deletion. A historical
    # opening receipt alone must never authorize settlement through this gap.
    for scan in snapshot["scans"]:
        database = scan["databases"][0]
        rows = database["pages"][0]
        rows.pop(1)
        rows[-1]["MsgSvrID"] = str(int(media_id) + 1)
        database.update(row_count="2", count_after="2")
    latest = sync()
    assert not latest["history_ready"] and latest["reason_code"] == "HOOK_HISTORY_CALLBACK_NOT_COVERED"
    assert latest["message_batch"] is None
    with SessionLocal() as db:
        assert db.scalars(select(HandoffEvent)).one().closed_at is None
