"""Ground the AI's selected model year in the customer turn, then send the actual catalog quote."""
import json

import pytest

from apps.wechat_ai_customer_service import llm_config
from test_ai_repair_feedback_pipeline import checked_transport, formal_worker
from test_hook_account_client import identity_client
from test_hook_business_http import clean
from test_hook_gateway import lab
from test_model_query_hook_pipeline import actual_brain
from test_program_preparation_pipeline import listed
from test_review_feedback_style_pipeline import assert_ack_identity
import test_model_query_hook_pipeline as pipeline


@pytest.mark.parametrize("history,question,target,title,expected_price", [
    ("要24款帕美", "卡宴先不看，还是要22款帕美，要白色的。", "帕美", "Panamera", 57.8),
    ("要24款帕美", "卡宴先不看，还是要帕美，年款改成22款，要白色的。", "帕美", "Panamera", 57.8),
    ("要24款雅阁", "雅阁先不看了，想看白色22款思域。", "思域", "思域 Civic", 10.8),
    ("要24款雅阁", "雅阁换思域，颜色要白的，年款改成22款。", "思域", "思域 Civic", 10.8),
    ("要24款思域", "雅阁先不看，还是要思域，年款改成22款，要白色的。", "思域", "思域 Civic", 10.8),
], ids=["panamera-attached", "panamera-separate", "civic-switch-attached",
        "civic-switch-separate", "civic-keep-separate"])
def test_customer_year_to_sent_quote(history, question, target, title, expected_price,
                                     monkeypatch, formal_worker, actual_brain, record_property):
    original_coverage = pipeline.coverage

    def coverage(binding):
        result = original_coverage(binding)
        for scan in result["scans"]:
            first, second = scan["databases"][0]["pages"][0]
            first["StrContent"], second["StrContent"] = history, question
        return result

    monkeypatch.setattr(pipeline, "coverage", coverage)
    car_ids = {}
    vehicles = [
        ("Panamera", 2024, "白色", 83.8), ("Panamera", 2022, "白色", 57.8),
        ("Panamera", 2022, "黑色", 64.8), ("卡宴 Cayenne", 2022, "白色", 50.8),
        ("雅阁 Accord", 2022, "白色", 16.8), ("思域 Civic", 2022, "白色", 10.8),
        ("思域 Civic", 2024, "白色", 13.8), ("思域 Civic", 2022, "黑色", 11.8),
    ]
    for model, year, color, price in vehicles:
        car_ids[model, year, color] = listed(f"{year}款 {model}", price, exterior_color=color)
    expected_id = car_ids[title, 2022, "白色"]
    expected = f"有一辆白色22款{target}，报价{expected_price}万元。"
    calls = []
    customer_ids = []
    actual_brain["brain_config"]["semantic_reviewer_force"] = False

    def transport(**kwargs):
        data, _ = json.JSONDecoder().raw_decode(kwargs["messages"][1]["content"])
        if "review_request" in data:
            calls.append("review")
            assert data["review_request"]["draft_reply"] == expected
            value = pipeline.joined.review("vehicle_facts")
        elif not actual_brain.get("receipt"):
            calls.append("query")
            rows = [r for r in pipeline.wire_sources(kwargs) if r["sender"] == "customer"][-2:]
            assert [r["content"] for r in rows] == [history, question]
            customer_ids[:] = [r["id"] for r in rows]
            query = pipeline.joined.query(
                name_queries=[{"kind": "reference", "text": "22款" + target, "source_ids": customer_ids}],
                source_ids=customer_ids, budget={"state": "not_mentioned", "source_ids": []},
                filters=[{"field": "exterior_color", "op": "eq", "value": "白色", "source_ids": customer_ids[-1:]}],
            )
            query.pop("version")
            query.pop("sort")
            value = {"catalog_query": query}
        else:
            calls.append("write")
            receipt = actual_brain["receipt"]
            assert receipt["evaluation_state"] == "complete", receipt["evaluation_state"]
            assert [v["id"] for v in receipt["recommendations"]] == [expected_id]
            car = receipt["recommendations"][0]
            assert car["name"] == f"2022款 {title}" and float(car["price"]) == expected_price
            name = receipt["query"]["name_queries"][0]
            assert name["customer_name"] == target and name["text"] == f"2022款{target}"
            reply = f"有一辆白色22款{name['customer_name']}，报价{car['price']}万元。"
            value = pipeline.joined.fixtures.base_plan()
            value.update(answer_mode="recommend_from_catalog", reply_segments=[reply],
                         evidence_used={"product_ids": [car["id"]]}, facts_claimed=[])
        return {"ok": True, "status": 200, "response_text": json.dumps(value, ensure_ascii=False)}

    monkeypatch.setattr(llm_config, "call_llm_request_once_with_wall_timeout", checked_transport(transport))
    runtime, binding, batch_id = formal_worker.create()
    decision = pipeline.generate(batch_id)
    assert decision["decision"] == "send_reply", (decision, calls, actual_brain.get("receipt"))
    formal_worker.settle(runtime, binding, batch_id)
    ack = assert_ack_identity(runtime, binding, batch_id, formal_worker.server)
    sent = [body["msg"] for path, body, _ in formal_worker.server.requests if path == "/SendTextMsg"]
    assert calls == ["query", "write", "review"]
    assert sent == [expected]
    record_property("trace", json.dumps(dict(history=history, question=question, calls=calls,
        receipt=actual_brain["receipt"], sent=sent, ack=ack), ensure_ascii=False))
