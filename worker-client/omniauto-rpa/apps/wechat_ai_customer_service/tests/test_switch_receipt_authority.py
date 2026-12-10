"""Exercise both sides of a vehicle switch against a real, frozen catalog receipt."""
import json

import pytest

from test_catalog_query import Runtime, cq, evidence, query, row


@pytest.mark.parametrize("chosen,segments,permitted", [
    ("帕美", ["您现在想看卡宴，先不看帕美了，对吗？"], True),
    ("帕美", ["卡宴还是继续看Panamera？"], True),
    ("帕美", ["您是想看帕美，还是想看卡宴？"], True),
    ("帕美", ["您这次是想看卡宴这款，不是帕美，对吗？"], True),
    ("帕美", ["我觉得保时捷Panamera更合适，考虑一下？"], False),
    ("帕美", ["您是想看卡宴，之前的帕美先不看了，对吗？", "推荐您还是看看原来那台。"], False),
    ("帕美", ["您想先看卡宴，还是继续看帕美？", "帕美动力更好，建议优先看它。"], False),
    ("卡宴", ["之前的帕美先不看了，有一辆白色22款卡宴。"], True),
    ("卡宴", ["给您推荐帕纳梅拉，要我发资料吗？"], False),
    ("卡宴", ["建议先确认一下，您是想看卡宴，之前的帕美先不看了，对吗？"], True),
])
def test_serialized_switch_licenses_only_the_current_vehicle(chosen, segments, permitted):
    pack = evidence("帕美换卡宴，想看白色22款的。")
    sources = [{"id": "prior", "sender": "customer", "content": "要24款帕美"}, *cq.message_sources(pack)]
    raw = query(name_queries=[{"text": "22款" + chosen, "kind": "reference", "source_ids": ["m1"]}],
                budget={"state": "not_mentioned", "unit": "万元", "source_ids": []})
    cars = [row("a", 57.8), row("b", 50.8)]
    for car, name in zip(cars, ["Panamera", "卡宴"]):
        car["data"]["name"] = "2022款 " + name
    receipt = cq.execute_query(cq.normalize_query(raw, sources), Runtime(cars),
                               scope={"current_message_ids": ["m1"]}, sources=sources)
    cq.attach_receipt(pack, json.loads(json.dumps(receipt)))
    assert "other_customer_series" not in cq.model_receipt_view(receipt)["name_results"][0]
    plan = {"answer_mode": "ask_clarifying_question", "reply_segments": segments}
    errors = cq.query_plan_errors(plan, pack)
    assert errors == ([] if permitted else ["conflicting_vehicle_requires_clarification"])


@pytest.mark.parametrize("old,new", [("帕美", "卡宴"), ("雅阁", "思域")])
@pytest.mark.parametrize("choice", ["old", "new"])
def test_current_switch_without_an_earlier_turn(old, new, choice):
    pack = evidence(f"{old}换{new}，想看白色22款的。")
    sources = cq.message_sources(pack)
    raw = query(name_queries=[{"text": "22款" + (old if choice == "old" else new),
                              "kind": "reference", "source_ids": ["m1"]}],
                budget={"state": "not_mentioned", "unit": "万元", "source_ids": []})
    cars = [row("old", 57.8), row("new", 50.8)]
    for car, model in zip(cars, [old, new]):
        car["data"]["name"] = "2022款 " + model
    receipt = cq.execute_query(cq.normalize_query(raw, sources), Runtime(cars),
                               scope={"current_message_ids": ["m1"]}, sources=sources)
    cq.attach_receipt(pack, receipt)
    assert [r["id"] for r in receipt["recommendations"]] == ([] if choice == "old" else ["new"])
    assert cq.query_plan_errors({"answer_mode": "ask_clarifying_question",
                                 "reply_segments": [f"要不还是看{old}吧？"]}, pack)
    assert not cq.query_plan_errors({"answer_mode": "ask_clarifying_question",
                                     "reply_segments": [f"您是想看{new}，之前的{old}先不看了，对吗？"]}, pack)
