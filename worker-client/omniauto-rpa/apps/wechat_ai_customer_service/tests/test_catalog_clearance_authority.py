"""A semantic approval cannot grant access to unlicensed inventory facts."""
import pytest

from test_catalog_query import Runtime, cq, evidence, query, row
from test_catalog_query_entry import fixtures, review
from apps.wechat_ai_customer_service.workflows.customer_service_quality_reviewer import normalize_quality_review_result


@pytest.mark.parametrize("change", [
    {"answer_mode": "recommend_from_catalog"},
    {"reply_segments": ["帕美报价57.8万元，要看吗？"]},
    {"evidence_used": {"product_ids": ["old"]}},
    {"facts_claimed": [{"source_level": "product_master", "source_id": "old", "fact_type": "product_price"}]},
])
def test_passing_review_cannot_supply_a_missing_vehicle_or_permit(change):
    pack = evidence("有白色的22款卡宴吗？")
    raw_query = query(name_queries=[{"text": "22款帕美", "kind": "reference", "source_ids": ["m1"]}])
    sources = cq.message_sources(pack)
    raw_query["budget"] = {"state": "not_mentioned", "unit": "万元", "source_ids": []}
    car = row("old", 57.8)
    car["data"]["name"] = "2022款 Panamera"
    receipt = cq.execute_query(cq.normalize_query(raw_query, sources), Runtime([car]),
                               scope={"current_message_ids": ["m1"]}, sources=sources)
    assert receipt["evaluation_state"] == "clarification_required"
    cq.attach_receipt(pack, receipt)
    plan = fixtures.base_plan()
    plan.update(answer_mode="ask_clarifying_question", reply_segments=["您想看卡宴，对吗？"],
                evidence_used={}, facts_claimed=[])
    plan.update(change)
    passed = review("non_inventory")
    decision = cq.record_semantic_clearance(pack, plan, passed, normalize_quality_review_result(passed))
    assert not decision["ok"] and "conflicting_vehicle_requires_clarification" in decision["errors"]
    assert "_catalog_clearance" not in pack


def test_model_cannot_assign_a_year_only_the_salesperson_mentioned():
    sources = [
        {"id": "prior", "sender": "customer", "content": "要24款帕美"},
        {"id": "sales", "sender": "self", "content": "有25款的"},
        {"id": "current", "sender": "customer", "content": "卡宴先不看，还是要帕美，年款改成22款，要白色的。"},
    ]
    ids = ["prior", "current"]
    request = query(source_ids=ids, budget={"state": "not_mentioned", "unit": "万元", "source_ids": []},
                    name_queries=[{"kind": "reference", "text": "25款帕美", "source_ids": ids}])
    cars = [row("p22", 57.8), row("p25", 89.8), row("c22", 50.8)]
    for car, title in zip(cars, ["2022款 Panamera", "2025款 Panamera", "2022款 卡宴"]):
        car["data"]["name"] = title

    receipt = cq.execute_query(cq.normalize_query(request, sources), Runtime(cars),
                               scope={"current_message_ids": ["current"]}, sources=sources)
    assert "model_year_scope_uncertain" in receipt["clarification_reasons"]
    assert receipt["evaluation_state"] == "clarification_required"
    assert not receipt["recommendations"]
