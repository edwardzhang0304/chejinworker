"""Switch-of-model replies through the actual review, Worker, native history and ack."""
import json

import pytest
from sqlalchemy import select

from app.core.database import SessionLocal
from app.models.c3 import HandoffEvent
from apps.wechat_ai_customer_service import llm_config
from test_ai_repair_feedback_pipeline import checked_transport, formal_worker
from test_hook_account_client import identity_client
from test_hook_business_http import clean
from test_hook_gateway import lab
from test_model_query_hook_pipeline import actual_brain
from test_program_preparation_pipeline import listed
from test_review_feedback_style_pipeline import assert_ack_identity
import test_model_query_hook_pipeline as pipeline


HISTORY = "要24款帕美"
QUESTION = "帕美换卡宴，想看白色22款的。"
CONFIRM = "您是想看卡宴，之前的帕美先不看了，对吗？"
REORDERED = "那我们先不看帕美了，您想看的是卡宴，对吗？"
STALE = "建议您还是选帕美，要看吗？"


@pytest.mark.parametrize("case", [
    "first", "reordered", "semantic_repair", "semantic_false_pass",
    "current_quote", "wrong_price", "unsupported_price", "unauthorized_action",
])
def test_switch_first_draft_to_native_ack(case, monkeypatch, formal_worker, actual_brain, record_property):
    lookup_target = "卡宴" if case in {"current_quote", "wrong_price"} else "帕美"
    actual_brain["brain_config"]["semantic_reviewer_force"] = False
    original_coverage = pipeline.coverage

    def coverage(binding):
        result = original_coverage(binding)
        for scan in result["scans"]:
            rows = scan["databases"][0]["pages"][0]
            assert len(rows) == 2
            rows[0]["StrContent"], rows[1]["StrContent"] = HISTORY, QUESTION
        return result

    monkeypatch.setattr(pipeline, "coverage", coverage)
    for model, year, price, color in [
        ("Panamera", 2024, 83.8, "白色"), ("Panamera", 2022, 57.8, "白色"),
        ("Panamera", 2022, 64.8, "黑色"), ("卡宴 Cayenne", 2022, 50.8, "白色"),
        ("卡宴 Cayenne", 2020, 38.8, "白色"),
    ]:
        listed(f"{year}款 {model}", price, brand="保时捷", series="德系车",
               exterior_color=color, customer_description="合成车源")
    calls, reviews, drafts = [], [], []

    def transport(**kwargs):
        data, _ = json.JSONDecoder().raw_decode(kwargs["messages"][1]["content"])
        if "review_request" in data:
            calls.append("review")
            draft = data["review_request"]["draft_reply"]
            reject = case == "semantic_repair" and draft == STALE
            value = pipeline.joined.review("non_inventory" if lookup_target == "帕美" else "vehicle_facts")
            if reject:
                value.update(verdict="repair", semantic_errors=["仍在推荐客户不再看的车"],
                             repair_instruction="只确认客户现在想看的车型。")
            reviews.append((draft, value["verdict"]))
        elif not actual_brain.get("receipt"):
            calls.append("query")
            customers = [s for s in pipeline.wire_sources(kwargs) if s["sender"] == "customer"]
            assert [s["content"] for s in customers][-2:] == [HISTORY, QUESTION]
            ids = [s["id"] for s in customers[-2:]]
            query = pipeline.joined.query(name_queries=[{"kind": "reference", "text": "22款" + lookup_target,
                                                        "source_ids": ids}], source_ids=ids)
            query.update(budget={"state": "not_mentioned", "source_ids": []},
                         filters=[{"field": "exterior_color", "op": "eq", "value": "白色", "source_ids": ids[-1:]}],
                         interpretation="核对本轮提及的白色22款车型。")
            query.pop("version")
            query.pop("sort")
            value = {"catalog_query": query}
        else:
            repair = "repair_instruction" in data
            calls.append("repair" if repair else "write")
            receipt = actual_brain["receipt"]
            mode, text = "ask_clarifying_question", CONFIRM
            if lookup_target == "卡宴":
                cars = receipt["recommendations"]
                assert len(cars) == 1 and cars[0]["name"].startswith("2022款 卡宴") and float(cars[0]["price"]) == 50.8
                mode = "recommend_from_catalog"
                amount = 57.8 if case == "wrong_price" and not repair else cars[0]["price"]
                text = f"有一辆白色22款卡宴，报价{amount}万元。"
            else:
                assert receipt["evaluation_state"] == "clarification_required"
                assert not any(receipt[k] for k in ("recommendations", "references", "known_condition_facts"))
                if not repair:
                    if case == "reordered":
                        text = REORDERED
                    elif case in {"semantic_repair", "semantic_false_pass", "unauthorized_action"}:
                        text = STALE
                    elif case == "unsupported_price":
                        text = "帕美报价57.8万元，要看吗？"
                    if case == "unauthorized_action":
                        mode = "recommend_from_catalog"
            drafts.append(text)
            value = pipeline.joined.fixtures.base_plan()
            value.update(answer_mode=mode, reply_segments=[text], evidence_used={}, facts_claimed=[])
        return {"ok": True, "status": 200, "response_text": json.dumps(value, ensure_ascii=False)}

    monkeypatch.setattr(llm_config, "call_llm_request_once_with_wall_timeout", checked_transport(transport))
    runtime, binding, bid = formal_worker.create()
    result = pipeline.generate(bid)
    assert result["decision"] == "send_reply", result
    formal_worker.settle(runtime, binding, bid)
    identity = assert_ack_identity(runtime, binding, bid, formal_worker.server)
    sent = [body["msg"] for path, body, _ in formal_worker.server.requests if path == "/SendTextMsg"]
    if lookup_target == "卡宴":
        expected = "有一辆白色22款卡宴，报价50.8万元。"
    else:
        expected = {"reordered": REORDERED, "semantic_false_pass": STALE}.get(case, CONFIRM)
    assert sent == [expected]
    needs_repair = case in {"semantic_repair", "wrong_price", "unsupported_price", "unauthorized_action"}
    assert calls.count("repair") == int(needs_repair)
    assert calls.count("write") == calls.count("query") == 1
    assert reviews == ([(STALE, "repair"), (CONFIRM, "pass")] if case == "semantic_repair" else [(expected, "pass")])
    with SessionLocal() as db:
        assert db.scalar(select(HandoffEvent.id).where(HandoffEvent.batch_id == bid)) is None
    receipt = actual_brain["receipt"]
    record_property("trace", json.dumps(dict(question=QUESTION, history=HISTORY, calls=calls,
        drafts=drafts, reviews=reviews, sent=sent, ack=identity, receipt_state=receipt["evaluation_state"], receipt=receipt,
        target=receipt["query"]["name_queries"], matched=receipt["match_count"], scanned=receipt["scanned_count"],
        handoff=False, task="completed", repeat_sends=0), ensure_ascii=False))
