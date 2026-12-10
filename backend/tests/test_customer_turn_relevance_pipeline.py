"""Synthetic WeChat history through the real Brain, review routing and send settlement."""
import json

import pytest
from sqlalchemy import select

import test_model_query_hook_pipeline as pipeline
from apps.wechat_ai_customer_service import llm_config
from app.core.database import SessionLocal
from app.models.c3 import ReplyAction, SentAck
from test_ai_repair_feedback_pipeline import formal_worker
from test_catalog_field_pipeline import original_coverage
from test_hook_account_client import identity_client
from test_hook_business_http import clean
from test_hook_gateway import lab
from test_model_query_hook_pipeline import actual_brain
from test_program_preparation_pipeline import listed


@pytest.mark.parametrize("case", ["mixed", "greeting", "unsolicited"])
def test_current_turn_to_confirmed_send(case, monkeypatch, actual_brain, formal_worker):
    question = "你好 我想了解一下帕美23款" if case == "mixed" else "你好"
    car = "2023款 帕美 2.9T"
    listed(car, 47.6, brand="保时捷", model="Panamera")
    actual_brain["brain_config"]["semantic_reviewer_force"] = False
    hello = "您好，您说。"
    pitch = "您好，我给您推荐一款，您预算多少？"
    quote = "23款帕美这台2.9T报价47.6万。"
    final = quote if case == "mixed" else hello
    reviews = []
    drafts = []

    def coverage(binding):
        history = original_coverage(binding)
        for scan in history["scans"]:
            db = scan["databases"][0]
            msg = db["pages"][0][-1]
            msg["StrContent"] = question
            db.update(pages=[[msg]], row_count="1", count_after="1")
        return history

    def response(**request):
        if request["model"] == "synthetic-reviewer":
            packet = json.loads(request["messages"][1]["content"])["review_request"]
            draft = packet["draft_reply"]
            reviews.append(draft)
            result = pipeline.joined.review("vehicle_facts" if case == "mixed" else "non_inventory")
            if draft == pitch:
                result.update(verdict="repair", semantic_errors=["本轮只在问候，主动推销跑题"],
                              repair_instruction="只回应客户的问候。")
        elif case == "mixed" and not actual_brain.get("receipt"):
            source = pipeline.wire_sources(request)[-1]["id"]
            query = pipeline.joined.query(source_ids=[source], name_queries=[
                {"text": "帕美23款", "kind": "reference", "source_ids": [source]}])
            query.update(budget={"state":"not_mentioned","source_ids":[]}, filters=[])
            for key in ("version", "sort"):
                query.pop(key)
            result = {"catalog_query": query}
        else:
            wording = pitch if case == "unsolicited" and not drafts else final
            drafts.append(wording)
            result = pipeline.joined.fixtures.base_plan()
            result.update(answer_mode="recommend_from_catalog" if case == "mixed" else "soft_social_reply",
                          reply_segments=[wording])
            result.pop("facts_claimed", None)
            result.pop("evidence_used", None)
        return {"ok": True, "status": 200, "response_text": json.dumps(result, ensure_ascii=False)}

    monkeypatch.setattr(pipeline, "coverage", coverage)
    monkeypatch.setattr(llm_config, "call_llm_request_once_with_wall_timeout", response)
    runtime, binding, batch_id = formal_worker.create()
    result = pipeline.generate(batch_id)
    assert result["decision"] == "send_reply", result
    formal_worker.settle(runtime, binding, batch_id)
    if case == "mixed":
        assert actual_brain["receipt"]["match_count"] == 1
        assert reviews == [quote]
    elif case == "unsolicited":
        assert pitch in reviews and drafts == [pitch, hello]
    else:
        assert not reviews
    with SessionLocal() as db:
        sent = db.scalars(select(ReplyAction)).one()
        assert sent.status == "sent" and sent.reply_text == final
        assert db.scalars(select(SentAck)).one().reply_action_id == sent.id
