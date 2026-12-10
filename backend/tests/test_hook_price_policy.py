"""Use one customer question and check the actual native-history -> task/handoff chain."""
import json
import time
from concurrent.futures import ThreadPoolExecutor
from datetime import datetime, timezone
from pathlib import Path
from uuid import uuid4

import pytest
from sqlalchemy import select

from app.contracts.shared_rules import shared_adapter
from app.core.config import get_settings
from app.core.database import SessionLocal
from app.models.c3 import Conversation, HandoffEvent, MessageBatch, ReplyAction, SentAck
from app.models.task import Task
from app.services import hook_history_service
from app.services.ai_adapter import RealOmniAutoAIEngineAdapter
from test_c3_api import _create_listed_vehicle
from test_hook_business_http import clean, post
from test_hook_history_review import add_message
from test_phase3_operations import data
from test_self_reception_init import initialize, legacy_snapshot, operator, review_snapshot
from app.services import self_reception_init
import test_hook_native_send_http as native


def upgrade_with_custom_question(disabled):
    snapshot = review_snapshot()
    old = legacy_snapshot(snapshot, 20)
    with SessionLocal() as db:
        self_reception_init.apply_reviewed(db, operator(), self_reception_init.plan(db, old), old)
    bank = data("GET", "/reply-settings")
    key = str(uuid4())
    method = "先查公开价并报价，再议价才转销售。"
    custom = {"id": key, "title": "客户还没收到公开报价，第一次问帕美底价，怎么接待？", "category": "询价",
              "options": [method], "selected": method, "examples": []}
    bank = data("PUT", "/reply-settings/question", json={"version": bank["version"], "question": custom})
    before = data("POST", f"/reply-settings/questions/{key}/apply", json={"version": bank["version"]})
    with SessionLocal() as db:
        initialize(db)
    bank = data("GET", "/reply-settings")
    assert bank["history"][key] == before["history"][key]
    assert bank["history"]["price"] == before["history"]["price"]
    assert bank["history"]["price"][0]["method"] == "客户明确议价探底时，交给销售确认。"
    if disabled:
        result = data("POST", f"/reply-settings/questions/{key}/apply", json={"version": bank["version"], "rollback": 0})
        assert result["history"][key][0]["method"] == ""
    return custom


@pytest.mark.parametrize("mode", ["immediate", "quote", "switch", "no_price", "declared", "omitted",
                                  "stubborn", "missing_verdict", "after_lookup", "greeting", "truthful_empty", "porsche", "multi_brand",
                                  "custom", "custom_disabled", "custom_unrelated"])
def test_price_choice_changes_actual_next_action(mode, monkeypatch, tmp_path):
    monkeypatch.setenv("PRICE_POLICY_SCENARIO", mode)
    settings = get_settings()
    monkeypatch.setattr(settings, "omniauto_knowledge_tenant", "chejin")
    monkeypatch.setattr(settings, "c3_ai_adapter_mode", "real")
    monkeypatch.setattr(settings, "feishu_app_id", "")
    monkeypatch.setattr(settings, "c3_omniauto_config_path", str(Path(__file__).parents[1] / "configs/chejin_c3_brain.json"))
    monkeypatch.setenv("DEEPSEEK_API_KEY", "test-only")
    monkeypatch.setenv("PRICE_POLICY_WIRES", str(tmp_path))
    monkeypatch.setattr(RealOmniAutoAIEngineAdapter, "_provider_worker_script",
                        Path(__file__).parent / "fixtures/price_policy_provider.py")
    w, _, account, binding = native.bound()
    custom = None
    if mode in {"custom", "custom_disabled", "custom_unrelated"}:
        custom = upgrade_with_custom_question(disabled=mode == "custom_disabled")
        vehicle_id = _create_listed_vehicle() if mode == "custom_unrelated" else _create_listed_vehicle("2024款保时捷帕美")
    elif mode not in {"no_price", "truthful_empty"}:
        vehicle_id = _create_listed_vehicle()
    if custom is None:
        with SessionLocal() as db:
            initialize(db)
    bank = data("GET", "/reply-settings")
    persona_choices = []
    if mode in {"porsche", "multi_brand"}:
        for key in bank["persona_section"]["question_ids"]:
            question = next(q for q in bank["questions"] if q["id"] == key)
            question["selected"] = question["options"][1 if mode == "porsche" else 2]
            persona_choices.append(question["selected"])
            saved = data("PUT", "/reply-settings/question", json={"version": bank["version"], "question": question})
            bank = data("POST", f"/reply-settings/questions/{key}/apply", json={"version": saved["version"]})
    if custom:
        price = custom
        method = custom["selected"]
    else:
        price = next(q for q in bank["questions"] if q["id"] == "price")
        method = price["options"][0 if mode == "immediate" else 1]
        if mode == "porsche":
            # Moving the pricing question is a navigation change only.
            price["category"] = "人设风格"
        price["selected"] = method
        saved = data("PUT", "/reply-settings/question", json={"version": bank["version"], "question": price})
        data("POST", "/reply-settings/questions/price/apply", json={"version": saved["version"]})
    history = native.coverage(binding)
    for scan in history["scans"]:
        rows = scan["databases"][0]["pages"][0]
        rows[0]["StrContent"] = "我看的是2024款发送门禁测试车。"
        rows[1]["StrContent"] = "这台车最低多少钱？"
        if custom and mode != "custom_unrelated":
            rows[0]["StrContent"] = "我看的是2024款保时捷帕美，之前没收到过报价。"
            rows[1]["StrContent"] = "这台帕美最低多少钱？"
        if mode == "greeting":
            del rows[0]
            db_page = scan["databases"][0]
            db_page.update(row_count="1", count_after="1")
            rows[0]["StrContent"] = "你好"
    cid = binding["conversation_id"]

    def counts():
        with SessionLocal() as db:
            tasks = db.execute(select(Task.status, ReplyAction.reply_text).join(
                ReplyAction, ReplyAction.id == Task.reply_action_id).where(ReplyAction.conversation_id == cid)).all()
            events = list(db.scalars(select(HandoffEvent).where(HandoffEvent.conversation_id == cid)))
            return tasks, [e.handoff_reason_code for e in events], db.get(Conversation, cid).status

    if mode in {"quote", "switch", "declared", "omitted", "greeting", "truthful_empty", "porsche", "multi_brand", "custom"}:
        monkeypatch.setattr(native, "bound", lambda: (w, None, account, binding))
        monkeypatch.setattr(native, "coverage", lambda _: history)
        # Change to immediate handoff only after the understanding request left.
        # The following draft and semantic review must both finish under B.
        if mode == "switch":
            (tmp_path / "hold-first").touch()
            def switch_to_immediate():
                deadline = time.monotonic() + 10
                try:
                    while not (tmp_path / "wire-0.json").exists():
                        if time.monotonic() >= deadline:
                            raise TimeoutError("first model request missing")
                        time.sleep(0.01)
                    current = data("GET", "/reply-settings")
                    q = next(item for item in current["questions"] if item["id"] == "price")
                    q["selected"] = q["options"][0]
                    saved = data("PUT", "/reply-settings/question", json={"version": current["version"], "question": q})
                    data("POST", "/reply-settings/questions/price/apply", json={"version": saved["version"]})
                finally:
                    (tmp_path / "released").touch()
            with ThreadPoolExecutor(max_workers=1) as executor:
                switching = executor.submit(switch_to_immediate)
                history, permit = native.settle_native_history_match("unique", monkeypatch)
                switching.result()
        else:
            history, permit = native.settle_native_history_match("unique", monkeypatch)
        if mode == "greeting":
            assert permit["reply_text"] == "您好！"
            assert len(list(tmp_path.glob("wire-*.json"))) == 1
            return
        with SessionLocal() as db:
            batch = db.get(MessageBatch, db.get(ReplyAction, permit["reply_action_id"]).batch_id)
            result = batch.ai_response_snapshot["raw_payload"]["omniauto_brain_result"]
            receipt = result["catalog_protocol"]["receipt"]
            assert receipt["scan_complete"] and receipt["query_id"]
            assert receipt["scope"]["conversation_id"] == cid
            assert set(receipt["scope"]["current_message_ids"]) == set(batch.message_event_ids)
            if mode == "truthful_empty":
                assert not receipt["recommendations"] and not receipt["references"]
                assert result["required_catalog_action"] == "quote_public_price"
                assert permit["reply_text"] == "这台车的公开售价目前无法核实，您能确认一下完整车型吗？"
                return
            assert "12.88" in permit["reply_text"]
            if mode in {"porsche", "multi_brand"}:
                assert ("逐项看" if mode == "porsche" else "一起比较") in permit["reply_text"]
            assert any(vehicle_id in n["matched_ids"] for n in receipt["name_results"])
        tasks, events, _ = counts()
        assert len(tasks) == 1 and tasks[0].status == "completed" and not events
        history = add_message(history, index=4, text="这个价格还能再便宜点吗？")
        since = int(binding["history_since_create_time"])
        for scan in history["scans"]:
            scan["databases"][0]["pages"][0][-1].update(CreateTime=str(since+52), Sequence=str((since+52)*1000+1))
            scan["observed_at"] = datetime.fromtimestamp(since+55, timezone.utc).isoformat()
        monkeypatch.setattr(hook_history_service, "utcnow", lambda: datetime.fromtimestamp(since+65, timezone.utc))
    else:
        since = int(binding["history_since_create_time"])
        monkeypatch.setattr(hook_history_service, "utcnow", lambda: datetime.fromtimestamp(since+30, timezone.utc))
    response = post(w, f"/workers/{w['id']}/wechat/native-history/coverage", {
        **account, "binding_id": binding["binding_id"], "binding_revision": binding["binding_revision"],
        "capture_id": str(uuid4()), "coverage": history, "coverage_digest": shared_adapter("hook_contract_rules").digest(history)})
    assert response.status_code == 200, response.text
    bid = response.json()["data"]["message_batch"]["batch_id"]
    from app.services import c3_service
    with SessionLocal() as db:
        c3_service.generate_for_batch(db, batch_id=bid, native_client_admitted=True)
        db.commit()
        last = db.get(MessageBatch, bid)
        assert last.decision != "send_reply"
        if mode == "no_price":
            validation = last.ai_response_snapshot["raw_payload"]["omniauto_brain_result"]["plan_validation"]
            assert "confirmed_public_fact_conflict" in validation["errors"]
    tasks, events, status = counts()
    wires = [json.loads(f.read_text()) for f in sorted(tmp_path.glob("wire-*.json"))]
    if custom:
        with SessionLocal() as db:
            receipts = db.execute(select(SentAck.task_id, ReplyAction.reply_text).join(
                ReplyAction, ReplyAction.id == SentAck.reply_action_id).where(ReplyAction.conversation_id == cid)).all()
        if mode == "custom":
            assert len(receipts) == 1 and receipts[0].task_id == permit["task_id"]
            assert "12.88" in receipts[0].reply_text
        else:
            assert not receipts
    if mode == "custom_unrelated":
        assert not tasks and events == ["CUSTOMER_HIGH_INTENT"] and status == "waiting_sales_reply"
        assert method in wires[0][-1]["content"] and "没有适用答法而客户已在议价探底" in wires[0][0]["content"]
        return
    if mode in {"immediate", "custom_disabled"}:
        if custom:
            assert all(custom["title"] not in wire[-1]["content"] and method not in wire[-1]["content"] for wire in wires)
        assert not tasks and events == ["CUSTOMER_HIGH_INTENT"] and status == "waiting_sales_reply"
        assert "、议价探底、" in wires[0][0]["content"]
        return
    assert method in wires[0][-1]["content"] and "、议价探底、" not in wires[0][0]["content"]
    inputs = [json.JSONDecoder().raw_decode(wire[-1]["content"])[0] for wire in wires]
    for wire, payload in zip(wires, inputs):
        if "brain_input" in payload:
            assert all(choice in wire[-1]["content"] for choice in persona_choices)
        elif "review_request" in payload:
            assert all(choice not in str(payload["review_request"].get("operator_reception_preferences"))
                       for choice in persona_choices)
    if custom:
        for wire in wires:
            assert "没有适用答法而客户已在议价探底" in wire[0]["content"]
            assert "、议价探底、" not in wire[0]["content"]
            assert custom["title"] in wire[-1]["content"] and method in wire[-1]["content"]
    action_checks = [i["review_request"] for i in inputs if i.get("review_request", {}).get("check_requested_action")]
    if mode in {"omitted", "stubborn", "missing_verdict"}:
        assert action_checks and action_checks[0]["draft_reply"] == "我帮你查一下这台车的价格。"
    if mode == "declared":
        assert not action_checks
    if mode in {"stubborn", "missing_verdict"}:
        assert not tasks
        assert not any(i.get("brain_input", {}).get("catalog_protocol", {}).get("receipt") for i in inputs)
        assert sum(i.get("brain_input", {}).get("catalog_protocol", {}).get(
            "required_action") == "quote_public_price" for i in inputs) == (1 if mode == "stubborn" else 0)
        return
    lookups = [i["brain_input"]["catalog_protocol"]["receipt"] for i in inputs
               if i.get("brain_input", {}).get("catalog_protocol", {}).get("phase") == "queried"]
    assert lookups and lookups[0]["scan_complete"]
    if mode == "after_lookup":
        assert not tasks and vehicle_id in json.dumps(lookups[0])
        return
    if mode == "no_price":
        assert not lookups[0]["references"] and not lookups[0]["recommendations"] and not tasks
        return
    assert vehicle_id in json.dumps(lookups[0])
    assert any(str(p["price"]) == "12.88" for i in inputs
               for p in i.get("brain_input", {}).get("content_basis", {}).get("product_master", {}).get("items", []))
    reviews = [(wire, i["review_request"]) for wire, i in zip(wires, inputs) if "review_request" in i]
    assert reviews and all(r["operator_reception_preferences"] == [{"question": price["title"], "method": method}]
                           and "、议价探底、" not in wire[0]["content"] for wire, r in reviews)
    if mode == "switch":
        assert method not in wires[-1][-1]["content"] and "、议价探底、" in wires[-1][0]["content"]
    else:
        assert method in wires[-1][-1]["content"]
    assert len(tasks) == 1 and events == ["CUSTOMER_HIGH_INTENT"] and status == "waiting_sales_reply"


@pytest.mark.parametrize("complete", [True, False])
@pytest.mark.parametrize("sentence,blocked", [
    ("2024款发送门禁测试车这台目前售价12.88万元。", True),
    ("这台车目前价格为12.88万元。", True),
    ("您说的预算是12.88万元。", False),
    ("您问的是售价12.88万元的那台吗？", False),
    ("现在不能确认售价是12.88万元。", False),
])
def test_unbacked_quote_does_not_depend_on_model_action_label(sentence, blocked, complete):
    RealOmniAutoAIEngineAdapter._load_brain()
    from apps.wechat_ai_customer_service.workflows.fact_review_routing import classify_fact_findings
    start = sentence.index("12.88")
    occurrence = {"segment_index": 0, "start": start, "end": start + len("12.88万元"),
                  "value": "12.88", "unit": "万元", "verified": False}
    receipt = {"scan_complete": complete, "name_results": [
        {"text": "2024款发送门禁测试车", "kind": "reference", "status": "not_found"}]}
    result = classify_fact_findings({"answer_mode": "direct_answer", "reply_segments": [sentence]}, [],
                                    receipt, {"occurrences": [occurrence], "errors": []})
    assert ("confirmed_public_fact_conflict" in result["hard_errors"]) == blocked
