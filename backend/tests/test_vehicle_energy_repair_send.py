"""Wrong capacity used for consumption must be rewritten before the simulated WeChat send."""
import json

import pytest

from test_ai_repair_feedback_pipeline import formal_worker
from test_hook_account_client import identity_client
from test_hook_business_http import clean
from test_hook_gateway import lab
from test_model_query_hook_pipeline import actual_brain
from test_review_feedback_style_pipeline import assert_ack_identity, finish_failed
from test_vehicle_energy_send_pipeline import (
    CAPACITY, ELECTRIC, FUEL, inputs, model_vehicles, on_sale, pipeline, query, reply, send_and_trace, use_model,
)


ENERGY_ONLY = "{name}的电耗是{electric}度/百公里。"
ENERGY_FIRST = "{name}的电耗是{electric}度/百公里，电池容量是{capacity}度。"
CAPACITY_FIRST = "{name}的电池容量是{capacity}度，电耗是{electric}度/百公里。"
FUEL_FIRST = "{name}百公里油耗{fuel}升，电耗{electric}度/百公里。"
FUEL_WITH_PRICE = "{name}百公里油耗{fuel}升、电耗{electric}度/百公里（kWh/100km），这台目前12.88万。"
MEASURES = {
    "electric": (ELECTRIC, "电耗"), "capacity": (CAPACITY, "电池容量"), "fuel": (FUEL, "油耗")
}


@pytest.mark.parametrize(("wrong_draft_verdict", "correct_on_rewrite", "sentence", "wrong"), [
    pytest.param("repair", True, ENERGY_ONLY, {"electric": "75"}, id="review-rejects"),
    pytest.param("pass", True, ENERGY_ONLY, {"electric": "75"}, id="review-misapproves"),
    pytest.param("pass", False, ENERGY_ONLY, {"electric": "75"}, id="rewrite-still-wrong"),
    pytest.param("pass", True, ENERGY_FIRST, {"electric": "75"}, id="two-facts-first-wrong"),
    pytest.param("pass", True, CAPACITY_FIRST, {"electric": "75"}, id="two-facts-second-wrong"),
    pytest.param("pass", True, ENERGY_FIRST, {"electric": "75", "capacity": "15.8"}, id="two-facts-both-wrong"),
    pytest.param("pass", True, FUEL_FIRST, {"electric": "75"}, id="fuel-prefix-electric-wrong"),
    pytest.param("pass", True, FUEL_FIRST, {"fuel": "7.5"}, id="fuel-prefix-fuel-wrong"),
    pytest.param("pass", True, FUEL_WITH_PRICE, {"electric": "75"}, id="rate-with-unit-note-and-price"),
])
def test_wrong_consumption_draft_repaired_from_same_car_and_only_corrected_reply_sent(
        formal_worker, actual_brain, monkeypatch, record_property,
        wrong_draft_verdict, correct_on_rewrite, sentence, wrong):
    with_fuel = sentence in (FUEL_FIRST, FUEL_WITH_PRICE)
    name = "星湖插混" if with_fuel else "合成云舟"
    values = {"capacity": "75", "electric": "15.8", "fuel": "6.3"}
    code = on_sale(name, **{field: values[key] for key, (field, _) in MEASURES.items()})
    # 75 is also a legitimate consumption value, but for a different car.
    on_sale("合成对照车", **{CAPACITY: "82.5", ELECTRIC: "75"})
    question = "这台车每百公里耗多少电？" if sentence == ENERGY_ONLY else "这台车每百公里耗多少电？电池容量多大？"
    if with_fuel:
        question = "这台插混的百公里油耗和电耗各是多少？"
    if sentence == FUEL_WITH_PRICE:
        question += "这台多少钱？"
    monkeypatch.setattr(pipeline, "coverage", lambda binding: inputs(binding, f"我想看看{name}", question))
    expected = sentence.format(name=name, **values)
    draft = sentence.format(name=name, **(values | wrong))
    error = "把电池容量用于回答百公里电耗"
    log = []

    def provider(payload, wire):
        if "review_request" in payload:
            review = payload["review_request"]
            authority = review["authority_evidence_summary"]["product_master"]["items"]
            car, = [car for car in authority if car["id"] == code]
            assert all(car["public_details"][field] == values[key] for key, (field, _) in MEASURES.items())
            if review["draft_reply"] == expected:
                return pipeline.joined.review("vehicle_facts", claim_kind="factual", required_action="reply")
            assert review["draft_reply"] == draft
            log.append((wrong_draft_verdict, review["draft_reply"]))
            if wrong_draft_verdict == "pass":
                return pipeline.joined.review("vehicle_facts", verdict="pass", claim_kind="factual", required_action="reply")
            return pipeline.joined.review("vehicle_facts", verdict="repair", claim_kind="factual",
                required_action="reply", semantic_errors=[error], repair_instruction="请使用同一车源的电耗。", reason=error)
        protocol = payload["brain_input"]["catalog_protocol"]
        if not protocol.get("receipt"):
            messages = [r["id"] for r in protocol["sources"] if r["sender"] == "customer"]
            return query(messages, operation="details", name_queries=[
                {"kind": "reference", "text": name, "source_ids": messages[:1]}])
        car, = model_vehicles(payload, "references")
        assert car["id"] == code
        if sentence == FUEL_WITH_PRICE:
            assert float(car["price"]) == 12.88
        if "original_brain_plan" in payload:
            errors = payload["failed_quality_verification"]["errors"]
            if wrong_draft_verdict == "repair":
                assert error in errors
            else:
                record_property("numeric_feedback", json.dumps(errors, ensure_ascii=False))
                assert "confirmed_public_fact_conflict" in errors
                for key, wrong_value in wrong.items():
                    parts = (name, MEASURES[key][1], wrong_value, values[key])
                    if key in ("electric", "fuel"):
                        parts += ("百公里",)
                    assert any(all(value in line for value in parts) for line in errors), (key, errors)
                assert not any(path == "/SendTextMsg" for path, _, _ in formal_worker.server.requests)
            stage = "corrected" if correct_on_rewrite else "still_wrong"
        else:
            stage = "wrong_draft"
        facts = car["public_details"]
        measurements = {key: facts[field] for key, (field, _) in MEASURES.items()}
        if stage != "corrected":
            measurements.update(wrong)
        body = sentence.format(name=car["name"], **measurements)
        log.append((stage, body))
        return reply(body, "quote_product_fact")

    use_model(monkeypatch, provider)
    runtime, binding, batch = formal_worker.create()
    if not correct_on_rewrite:
        assert pipeline.generate(batch)["decision"] == "retry_later"
        finish_failed(runtime, binding, batch)
        assert ("pass", draft) in log and ("still_wrong", draft) in log
        assert not any(path == "/SendTextMsg" for path, _, _ in formal_worker.server.requests)
        record_property("rewrite", json.dumps(log, ensure_ascii=False))
        return
    send_and_trace(runtime, binding, batch, formal_worker, actual_brain, expected, record_property)
    assert log == [("wrong_draft", draft), (wrong_draft_verdict, draft), ("corrected", expected)]
    receipt = assert_ack_identity(runtime, binding, batch, formal_worker.server)
    reopened = type(runtime)(runtime.client, runtime.credentials, runtime.gateway, runtime.prepared, runtime.private_root)
    reopened.reply_once(binding, reopened.batch_view(batch))
    assert assert_ack_identity(reopened, binding, batch, formal_worker.server) == receipt
    assert [b["msg"] for path, b, _ in formal_worker.server.requests if path == "/SendTextMsg"] == [expected]
    record_property("rewrite", json.dumps(log, ensure_ascii=False))
