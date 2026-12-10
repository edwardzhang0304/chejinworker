"""Replay real Hook conversations against local inventory and a controlled model."""
import hashlib
import json

import pytest
from sqlalchemy import select

import test_model_query_hook_pipeline as pipeline
from app.core.config import get_settings
from app.core.database import SessionLocal
from app.models.c3 import MessageBatch, ReplyAction, SentAck
from app.models.task import Task
from apps.wechat_ai_customer_service import llm_config
from test_ai_repair_feedback_pipeline import checked_transport, formal_worker
from test_hook_account_client import identity_client
from test_hook_business_http import clean
from test_hook_formal_runtime import drive_reply
from test_hook_gateway import lab
from test_hook_history_business_http import coverage
from test_model_query_hook_pipeline import actual_brain
from test_program_preparation_pipeline import listed
from test_reply_settings_live_generation import publish
from test_self_reception_init import initialize


def reply(text, mode="direct_answer"):
    plan = pipeline.joined.fixtures.base_plan()
    plan.update(answer_mode=mode, reply_segments=[text], understanding={"need": text})
    plan.pop("facts_claimed", None)
    plan.pop("evidence_used", None)
    return plan


def query(source_ids, **fields):
    fields.setdefault("filters", [])
    proposal = pipeline.joined.query(source_ids=source_ids, budget={"state": "not_mentioned", "source_ids": []}, **fields)
    proposal.pop("version")
    proposal.pop("sort")
    return {"catalog_query": proposal}


def use_model(monkeypatch, respond):
    def transport(**request):
        payload = json.JSONDecoder().raw_decode(request["messages"][-1]["content"])[0]
        return {"ok": True, "status": 200, "response_text": json.dumps(respond(payload, request), ensure_ascii=False)}
    monkeypatch.setattr(llm_config, "call_llm_request_once_with_wall_timeout", checked_transport(transport))


def inputs(binding, first, second):
    history = coverage(binding)
    for scan in history["scans"]:
        rows = scan["databases"][0]["pages"][0]
        rows[0]["StrContent"], rows[1]["StrContent"] = first, second
    return history


OFFER = "帮您按2020年以后上牌的车查，可以吗？"
CLOSING = "您先考虑，有需要再联系。"


@pytest.mark.parametrize("previous,stubborn", [(OFFER, False), (CLOSING, False), (OFFER, True)],
                         ids=["accept-search", "polite-closing", "retry-still-skips-search"])
def test_acknowledgement_after_real_sent_message(monkeypatch, actual_brain, formal_worker, previous, stubborn):
    car = listed("合成甲车", 12, first_registration="2021-06")
    listed("合成乙车", 12, first_registration="2019-06")
    quoted = "有一辆合成甲车，公开售价12万元。"
    monkeypatch.setattr(pipeline, "coverage", lambda b: inputs(b, "想看看二手车。", "希望上牌时间近些。"))
    checked = []

    def respond(payload, wire):
        if "review_request" in payload:
            review = payload["review_request"]
            result = pipeline.joined.review("non_inventory", claim_kind="non_factual")
            if review["draft_reply"] == "好的。":
                assert review["check_requested_action"]
                sources = review["catalog_protocol"]["sources"]
                assert [row["content"] for row in sources][-2:] == [previous, "好的"]
                checked.append(previous)
                if previous == OFFER:
                    result.update(verdict="repair", required_action="catalog_query", semantic_errors=["缺少本轮查车结果"],
                                  repair_instruction="按客户确认的上牌条件实际查库。")
                else:
                    result["required_action"] = "reply"
            elif review["draft_reply"] == quoted:
                result = pipeline.joined.review("vehicle_facts", claim_kind="factual")
            elif review.get("check_requested_action"):
                result["required_action"] = "reply"
            return result
        protocol = payload["brain_input"]["catalog_protocol"]
        rows = protocol["sources"]
        if rows[-1]["content"] != "好的":
            return reply(previous, "ask_clarifying_question" if previous == OFFER else "direct_answer")
        if protocol.get("receipt"):
            return reply(quoted, "recommend_from_catalog")
        if protocol.get("required_action") == "catalog_query" and not stubborn:
            refs = [r["id"] for r in rows[-2:]]
            return query(refs, filters=[{"field": "first_registration", "op": "gte", "value": "2020-01",
                                         "source_ids": refs}])
        return reply("好的。")

    use_model(monkeypatch, respond)
    runtime, binding, first = formal_worker.create()
    assert pipeline.generate(first)["decision"] == "send_reply"
    formal_worker.settle(runtime, binding, first)
    formal_worker.append_message(binding, "好的")
    batch_id = runtime.sync(binding)["message_batch"]["batch_id"]
    decision = pipeline.generate(batch_id)["decision"]
    if stubborn:
        assert checked and decision != "send_reply"
        with SessionLocal() as db:
            assert not db.scalars(select(ReplyAction).where(ReplyAction.batch_id == batch_id)).all()
            assert len(db.scalars(select(SentAck)).all()) == 1  # The preceding, confirmed proposal.
        assert [body["msg"] for path, body, _ in formal_worker.server.requests if path == "/SendTextMsg"] == [previous]
        return
    assert decision == "send_reply"
    assert checked == [previous]
    assert drive_reply(runtime, binding, batch_id)["sends"][0]["local_send_observed"]
    expected = quoted if previous == OFFER else "好的。"
    assert [body["msg"] for path, body, _ in formal_worker.server.requests if path == "/SendTextMsg"] == [previous, expected]
    with SessionLocal() as db:
        batch = db.get(MessageBatch, batch_id)
        result = batch.ai_response_snapshot["raw_payload"]["omniauto_brain_result"]
        receipt = result["catalog_protocol"].get("receipt")
        if previous == OFFER:
            assert receipt["query_id"] and receipt["scan_complete"]
            assert receipt["scope"]["current_message_ids"] == batch.message_event_ids
            assert [v["id"] for v in receipt["recommendations"]] == [car]
        else:
            assert not receipt
        action = db.scalars(select(ReplyAction).where(ReplyAction.batch_id == batch_id)).one()
        ack = db.scalars(select(SentAck).where(SentAck.reply_action_id == action.id)).one()
        assert action.reply_text == expected and ack.reply_text_hash == action.reply_text_hash
        assert db.get(Task, ack.task_id).status == "completed"


@pytest.mark.parametrize("standard", [False, True], ids=["default-alias", "published-standard-name"])
def test_operator_naming_reaches_review_and_native_ack(monkeypatch, actual_brain, standard):
    monkeypatch.setattr(get_settings(), "omniauto_knowledge_tenant", "chejin")
    with SessionLocal() as db:
        initialize(db)
    method = "首次介绍时用库存标准名称 Panamera。"
    if standard:
        publish(method, key="self0111-car-name")
    vehicle = listed("2024款 Panamera", 29, brand="保时捷")
    monkeypatch.setattr(pipeline.native, "coverage", lambda b: inputs(b, "想了解一款车。", "有帕美吗？"))
    expected = "2024款 " + ("Panamera" if standard else "帕美") + " 报价29万元。"
    drafts = []

    def respond(payload, wire):
        if "review_request" in payload:
            drafts.append(payload["review_request"]["draft_reply"])
            return pipeline.joined.review("vehicle_facts", claim_kind="factual")
        protocol = payload["brain_input"]["catalog_protocol"]
        if not protocol.get("receipt"):
            source = protocol["sources"][-1]["id"]
            return query([source], name_queries=[{"text": "帕美", "kind": "reference", "source_ids": [source]}])
        prompt = str(wire["messages"])
        assert (method in prompt) == standard
        assert ("沿用聊清楚的车型称呼" in prompt) != standard
        wording = "Panamera" if method in prompt else "帕美"
        return reply(f"2024款 {wording} 报价29万元。", "recommend_from_catalog")

    use_model(monkeypatch, respond)
    _, permit = pipeline.native.settle_native_history_match("unique", monkeypatch)
    # A directly verifiable stock title/price can pass the factual checker locally.
    assert all(text == expected for text in drafts)
    assert permit["reply_text"] == expected
    with SessionLocal() as db:
        action = db.get(ReplyAction, permit["reply_action_id"])
        result = db.get(MessageBatch, action.batch_id).ai_response_snapshot["raw_payload"]["omniauto_brain_result"]
        assert result["brain_plan"]["reply_segments"] == [expected]
        facts = result["plan_validation"]["public_fact_validation"]
        checked_text = json.dumps([expected], ensure_ascii=False, separators=(",", ":")).encode()
        assert facts["reply_sha256"] == hashlib.sha256(checked_text).hexdigest()
        if standard:
            assert facts["ok"] and facts["product_ids"] == [vehicle]
        else:
            assert drafts == [expected]
        ack = db.scalars(select(SentAck).where(SentAck.reply_action_id == action.id)).one()
        assert action.reply_text == expected and ack.reply_text_hash == action.reply_text_hash
    assert actual_brain["receipt"]["name_results"][0]["matched_ids"] == [vehicle]
