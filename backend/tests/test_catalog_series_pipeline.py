"""Public model-series lookup through actual catalog, generation and native settlement."""
import json

import pytest
from app.core.config import get_settings
from apps.wechat_ai_customer_service import llm_config
from test_ai_repair_feedback_pipeline import checked_transport, formal_worker
from test_catalog_field_pipeline import original_coverage
from test_hook_account_client import identity_client
from test_hook_business_http import clean
from test_hook_gateway import lab
from test_model_query_hook_pipeline import actual_brain
from test_program_preparation_pipeline import listed
from test_review_feedback_style_pipeline import assert_ack_identity
import test_model_query_hook_pipeline as pipeline


@pytest.mark.parametrize("question,term,expected", [
    ("卡宴发给我看看", "卡宴", [0, 1, 2, 8]),
    ("22款卡宴", "卡宴", [2, 8]),
    ("卡宴22款", "卡宴", [2, 8]),
    ("22款卡宴发我看看", "21款卡宴", [2, 8]),
    ("我想看卡宴，要22款的", "21款卡宴", [2, 8]),
    ("22款保时捷卡宴发我看看", "21款卡宴", [2, 8]),
    ("海豹06发我看看", "海豹06", [6]),
    ("福克斯发我看看", "福克斯", [4, 5]),
    ("帕美发我看看", "帕美", [9, 10, 11]),
    ("有帕拉梅拉吗", "帕拉梅拉", [9, 10, 11]),
    ("看看Panamera", "Panamera", [9, 10, 11]),
    ("22款帕美发我看看", "Panamera", [10]),
    ("我想看看雅阁", "雅阁", [3]),
    ("有没有22款卡宴", "22款卡宴", []),
    ("星云X9发我看看", "星云X9", None),
])
def test_series_search_to_native_receipt(monkeypatch, actual_brain, question, term, expected):
    _series_pipeline(monkeypatch, actual_brain, question, term, expected)


@pytest.mark.parametrize("question,term,filters,expected", [
    ("有白色的24款帕美吗", "24款帕美", [("exterior_color", "白色"), ("series", "其他")], [9]),
    ("有白色的24款帕美吗", "24款帕美", [("exterior_color", "白色"), ("series", "帕美")], [9]),
    ("有帕美吗", "24款帕美", [], [9, 10, 11]),
])
def test_ungrounded_model_conditions_to_native_receipt(monkeypatch, actual_brain, question, term, filters, expected):
    _series_pipeline(monkeypatch, actual_brain, question, term, expected, filters)


def _series_pipeline(monkeypatch, actual_brain, question, term, expected, filters=()):
    coverage = _setup_series_case(monkeypatch, actual_brain, question, term, expected, filters)
    monkeypatch.setattr(pipeline.native, "coverage", coverage)
    pipeline.native.test_one_native_history_match_settles_original_reply_without_resend("unique", monkeypatch)
    assert actual_brain.get("receipt")


@pytest.mark.parametrize("question,term,in_stock", [
    ("22款卡宴", "卡宴", True),
    ("卡宴22款", "卡宴", True),
    ("卡宴22款", "22款卡宴", True),
    ("卡宴22款", "卡宴22款", False),
])
def test_explicit_year_to_worker_send_and_ack(monkeypatch, actual_brain, formal_worker, question, term, in_stock):
    # An inbound inventory question can be answered even during recall quiet hours.
    monkeypatch.setattr(get_settings(), "c3_recall_quiet_start_hour", 0)
    monkeypatch.setattr(get_settings(), "c3_recall_quiet_end_hour", 24)
    expected = [2, 8] if in_stock else []
    coverage = _setup_series_case(monkeypatch, actual_brain, question, term, expected)
    monkeypatch.setattr(pipeline, "coverage", coverage)
    runtime, binding, batch_id = formal_worker.create()
    assert pipeline.generate(batch_id)["decision"] == "send_reply"
    formal_worker.settle(runtime, binding, batch_id)
    assert_ack_identity(runtime, binding, batch_id, formal_worker.server)
    sent = [body["msg"] for path, body, _ in formal_worker.server.requests if path == "/SendTextMsg"]
    assert sent == (["2022款 卡宴 Cayenne 3.0T报价22万元，2022款 Cayenne 3.0T报价28万元。"]
                    if in_stock else ["按您要的22款卡宴查了，目前没有匹配的车。"])


def _setup_series_case(monkeypatch, actual_brain, question, term, expected, filters=()):
    titles = ["2020款 卡宴 Cayenne 3.0T", "2021款 卡宴Cayenne Coupé 3.0T",
              "2022款 卡宴 Cayenne 3.0T", "2022款 本田 雅阁 混动",
              "2018款 福特福克斯两厢经典", "2017款 福特 福克斯 三厢",
              "2024款 比亚迪海豹06 DM-i", "2024款 比亚迪海豹 EV", "2022款 Cayenne 3.0T",
              "2024款 Panamera 行政加长版 2.9T", "2022款 保时捷帕美", "2021款 帕拉梅拉",
              "2022款 Macan 2.0T"]
    brands = ["保时捷", "保时捷", "保时捷", "本田", "福特", "福特", "比亚迪", "比亚迪", "保时捷"] + ["保时捷"] * 4
    for index, title in enumerate(titles):
        if expected == [] and index in {2, 8}:
            continue
        listed(title, 20 + index, brand=brands[index], exterior_color="白色" if index == 9 else "黑色",
               model="卡宴" if index == 8 else title, first_registration="2023-03" if index == 2 else "2022-01")

    def coverage(binding):
        result = original_coverage(binding)
        for scan in result["scans"]:
            for message in scan["databases"][0]["pages"][0]:
                message["StrContent"] = question
        return result

    def transport(**request):
        if request["model"] == "synthetic-reviewer":
            kind = "vehicle_facts" if expected else ("query_summary" if expected == [] else "non_inventory")
            plan = pipeline.joined.review(kind, required_action="reply")
        elif not actual_brain.get("receipt"):
            source = pipeline.wire_sources(request)[-1]["id"]
            query = pipeline.joined.query(source_ids=[source], name_queries=[
                {"text": term, "kind": "reference", "source_ids": [source]}])
            query["budget"] = {"state": "not_mentioned", "source_ids": []}
            query["filters"] = [{"field": field, "op": "eq", "value": value, "source_ids": [source]}
                                for field, value in filters]
            query.pop("version")
            query.pop("sort")
            plan = {"catalog_query": query}
        else:
            receipt = actual_brain["receipt"]
            assert [p["name"] for p in receipt["recommendations"]] == [titles[i] for i in expected or []]
            assert receipt["match_count"] == (len(expected) if expected is not None else None)
            plan = pipeline.joined.fixtures.base_plan()
            if expected:
                mode = "recommend_from_catalog"
                reply = "，".join(f"{titles[i]}报价{20+i}万元" for i in expected[:2]) + "。"
            elif expected is None:
                mode, reply = "ask_clarifying_question", "这个车型称呼我还没对上，能告诉我品牌或完整车名吗？"
            else:
                mode, reply = "direct_answer", "按您要的22款卡宴查了，目前没有匹配的车。"
            plan.update(answer_mode=mode, reply_segments=[reply])
            plan.pop("facts_claimed", None)
            plan.pop("evidence_used", None)
        return {"ok": True, "status": 200, "response_text": json.dumps(plan, ensure_ascii=False)}

    monkeypatch.setattr(llm_config, "call_llm_request_once_with_wall_timeout", checked_transport(transport))
    return coverage
