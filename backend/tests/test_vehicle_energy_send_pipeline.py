"""Vehicle admin API -> same-turn catalog -> formal Worker send, history and backend receipt.

Only model responses and the WeChat transport/history are simulated.
"""
import json

import pytest
from sqlalchemy import select

import test_model_query_hook_pipeline as pipeline
from app.core.database import SessionLocal
from app.models.c3 import MessageBatch, ReplyAction, SentAck
from app.models.task import Task
from app.models.vehicle import KnowledgeItem
from test_ai_repair_feedback_pipeline import formal_worker
from test_hook_account_client import identity_client
from test_hook_business_http import clean
from test_hook_formal_runtime import drive_reply
from test_hook_gateway import lab
from test_model_query_hook_pipeline import actual_brain
from test_reception_context_and_naming import inputs, query, reply, use_model

FUEL = "fuel_consumption_l_per_100km"
ELECTRIC = "electric_consumption_kwh_per_100km"
CAPACITY = "battery_capacity_kwh"
api = pipeline.joined.api


def request(method, path, **kwargs):
    response = api.client.request(method, "/api/vehicles" + path, headers=api.HEADERS, **kwargs)
    assert response.status_code == 200, response.text
    return response.json()["data"]


def on_sale(name, **fields):
    car = request("POST", "", json={"display_name": name, "public_price": "12.88", **fields})
    code = car["vehicle_code"]
    request("POST", f"/{code}/list")
    return code


def model_vehicles(payload, selection):
    """Resolve the compact IDs against only the public materials sent to the writer."""
    brain_input = payload["brain_input"]
    receipt = brain_input["catalog_protocol"]["receipt"]
    items = {p["id"]: p for p in brain_input["content_basis"]["product_master"]["items"]}
    return [items[vehicle_id] for vehicle_id in receipt[selection]]


def send_and_trace(runtime, binding, batch, worker, brain, expected, record):
    prior = len(brain["receipts"])
    decision = pipeline.generate(batch)
    assert decision["decision"] == "send_reply", decision
    assert len(brain["receipts"]) == prior + 1
    receipt = brain["receipts"][-1]
    sent = drive_reply(runtime, binding, batch)
    assert [s["local_send_observed"] for s in sent["sends"]] == [True]
    body = [b["msg"] for path, b, _ in worker.server.requests if path == "/SendTextMsg"][-1]
    assert body == expected
    with SessionLocal() as db:
        action = db.scalars(select(ReplyAction).where(ReplyAction.batch_id == batch)).one()
        ack = db.scalars(select(SentAck).where(SentAck.reply_action_id == action.id)).one()
        assert db.get(Task, ack.task_id).status == "completed"
        assert action.status == ack.send_result == "sent"
        assert action.reply_text == body and action.reply_text_hash == ack.reply_text_hash
        assert receipt["scope"]["current_message_ids"] == db.get(MessageBatch, batch).message_event_ids
        record("turn", json.dumps({"batch": batch, "query_id": receipt["query_id"],
            "candidates": [{"id": v["id"], "name": v["name"], "price": v["price"],
                            "fields": v["public_details"]} for v in receipt["recommendations"]],
            "references": receipt["references"], "sent": body, "ack": ack.id, "native_message": ack.evidence["native_msg_id"],
            "state": ack.send_result}, ensure_ascii=False))


@pytest.mark.parametrize("case", ["both", "missing", "fuel", "under", "inclusive", "hybrid", "missing_fuel", "fuel_ceiling"])
def test_energy_question_to_terminal(case, formal_worker, actual_brain, monkeypatch, record_property):
    a, b, c = "合成星湖", "合成远山", "合成云杉"
    first = on_sale(a, energy_type="hybrid", **{CAPACITY: "75", ELECTRIC: "15.8", FUEL: "7.5"})
    second = on_sale(b, **{ELECTRIC: "18", FUEL: "7.6"})
    third = on_sale(c, **{CAPACITY: "82.5"})
    if case == "inclusive":
        request("PUT", f"/{second}", json={ELECTRIC: "16"})
    history, question, expected, ids = {
        "both": (f"我想了解{a}", "这台车电池多大？百公里耗多少电？", "电池容量75度，电耗15.8度/百公里。", [first]),
        "missing": (f"我想了解{c}", "这台车百公里耗多少电？", "这台车的电耗暂未录入。", [third]),
        "fuel": (f"我想了解{a}", "这台车百公里几个油？", "油耗7.5升/百公里。", [first]),
        "under": ("我想买车", "电耗不超过16度/百公里的有哪些？", a + "的电耗是15.8度/百公里。", [first]),
        "inclusive": ("我想买车", "电耗不超过16度/百公里的有哪些？", a + "的电耗是15.8度/百公里，" + b + "的电耗是16度/百公里。", [first, second]),
        "hybrid": (f"我想了解{a}", "这台插混车百公里油耗和电耗各多少？", "油耗7.5升/百公里，电耗15.8度/百公里。", [first]),
        "missing_fuel": (f"我想了解{c}", "这台车的油耗呢？", "这台车的油耗暂未录入。", [third]),
        "fuel_ceiling": ("我想买车", "油耗不超过7.5升/百公里的有哪些？", a + "的油耗是7.5升/百公里。", [first]),
    }[case]
    with SessionLocal() as db:
        cars = db.scalars(select(KnowledgeItem).where(KnowledgeItem.category_id == "products",
                                                      KnowledgeItem.item_id.in_([first, second, third])))
        stored = {car.item_id: {field: car.payload["data"]["additional_details"].get(field)
                                for field in (CAPACITY, ELECTRIC, FUEL)} for car in cars}
    assert set(stored) == {first, second, third}
    monkeypatch.setattr(pipeline, "coverage", lambda binding: inputs(binding, history, question))
    filtering = case in {"under", "inclusive", "fuel_ceiling"}
    asking_fuel = case in {"fuel", "missing_fuel", "fuel_ceiling"}
    field, label, unit = (FUEL, "油耗", "升/百公里") if asking_fuel else (ELECTRIC, "电耗", "度/百公里")
    threshold = 7.5 if asking_fuel else 16
    target = c if case in {"missing", "missing_fuel"} else a
    writer_fields = {}

    def model(payload, wire):
        if "review_request" in payload:
            return pipeline.joined.review("vehicle_facts", claim_kind="factual", required_action="reply")
        protocol = payload["brain_input"]["catalog_protocol"]
        if not protocol.get("receipt"):
            rows = [r for r in protocol["sources"] if r["sender"] == "customer"][-2:]
            assert [r["content"] for r in rows] == [history, question]
            sources = [r["id"] for r in rows]
            if filtering:
                return query(sources, interpretation=question, filters=[
                    {"field": field, "op": "lte", "value": threshold, "source_ids": sources[-1:]}])
            return query(sources, interpretation=history + "，" + question, operation="details", name_queries=[
                {"kind": "reference", "text": target, "source_ids": sources[:1]}])
        vehicles = model_vehicles(payload, "recommendations" if filtering else "references")
        assert {v["id"] for v in vehicles} == set(ids)
        for v in vehicles:
            writer_fields[v["id"]] = {k: v["public_details"].get(k) for k in (CAPACITY, ELECTRIC, FUEL)}
            assert writer_fields[v["id"]] == stored[v["id"]]
        facts = vehicles[0]["public_details"]
        if case == "both":
            text = f"电池容量{facts[CAPACITY]}度，电耗{facts[ELECTRIC]}度/百公里。"
        elif case == "hybrid":
            text = f"油耗{facts[FUEL]}升/百公里，电耗{facts[ELECTRIC]}度/百公里。"
        elif case == "fuel":
            text = f"油耗{facts[FUEL]}升/百公里。"
        elif case in {"missing", "missing_fuel"}:
            assert field not in facts and facts[CAPACITY] == "82.5"
            text = f"这台车的{label}暂未录入。"
        else:
            by_id = {v["id"]: v for v in vehicles}
            text = "，".join(f"{by_id[i]['name']}的{label}是{by_id[i]['public_details'][field]}{unit}" for i in ids) + "。"
        value = reply(text, "recommend_from_catalog" if filtering else "direct_answer")
        value["evidence_used"] = {"product_ids": ids}
        return value

    use_model(monkeypatch, model)
    runtime, binding, batch = formal_worker.create()
    send_and_trace(runtime, binding, batch, formal_worker, actual_brain, expected, record_property)
    receipt = actual_brain["receipts"][-1]
    assert receipt["scan_complete"] and receipt["query_id"]
    selected = receipt["recommendations"] if filtering else receipt["references"]
    assert {v["id"] for v in selected} == set(ids)
    for v in selected:
        assert {k: v["public_details"].get(k) for k in (CAPACITY, ELECTRIC, FUEL)} == stored[v["id"]]
    if filtering:
        condition, = receipt["query"]["filters"]
        assert (condition["field"], condition["op"], condition["value"]) == (field, "lte", threshold)
    record_property("energy_evidence", json.dumps({"database": stored, "writer_fields": writer_fields,
                    "query": receipt["query"], "scan_complete": True, "model": "synthetic"}, ensure_ascii=False))


def test_same_car_no_image_quote_request_upload_remove_delist(formal_worker, actual_brain, monkeypatch, record_property):
    name = "合成秋水"
    code = on_sale(name)
    first = "这台车多少钱？"
    monkeypatch.setattr(pipeline, "coverage", lambda binding: inputs(binding, f"我想看{name}", first))

    def model(payload, wire):
        if "review_request" in payload:
            return pipeline.joined.review("vehicle_facts", claim_kind="factual", required_action="reply")
        protocol = payload["brain_input"]["catalog_protocol"]
        rows = protocol["sources"]
        if not protocol.get("receipt"):
            source = next(r["id"] for r in rows if name in r["content"])
            return query([source, rows[-1]["id"]], interpretation=rows[-1]["content"], operation="details", name_queries=[
                {"kind": "reference", "text": name, "source_ids": [source]}])
        receipt = protocol["receipt"]
        vehicles = model_vehicles(payload, "references")
        if "还在售吗" in rows[-1]["content"]:
            assert receipt["scan_complete"] and not vehicles and not receipt["recommendations"]
            return reply("目前没有查到这台车在售。")
        assert [v["id"] for v in vehicles] == [code], receipt["name_results"]
        car = vehicles[0]
        assert "image_count" in car["public_details"], car
        text = f"这台车报价{car['price']}万元。"
        if "实拍" in rows[-1]["content"]:
            text = "这台车有实拍。" if car["public_details"]["image_count"] else "这台车暂无实拍。"
        result = reply(text)
        result["evidence_used"] = {"product_ids":[code]}
        return result

    use_model(monkeypatch, model)
    runtime, binding, batch = formal_worker.create()
    send_and_trace(runtime, binding, batch, formal_worker, actual_brain, "这台车报价12.88万元。", record_property)

    def follow_up(question, expected):
        formal_worker.append_message(binding, question)
        batch_id = runtime.sync(binding)["message_batch"]["batch_id"]
        send_and_trace(runtime, binding, batch_id, formal_worker, actual_brain, expected, record_property)

    follow_up("有这台车的实拍图吗？", "这台车暂无实拍。")
    request("POST", f"/{code}/images", files={"files": ("car.png", api.PNG_1X1, "image/png")})
    info = request("GET", f"/{code}")
    follow_up("那现在有实拍了吗？", "这台车有实拍。")
    request("DELETE", f"/{code}/images/{info['images'][0]['id']}")
    follow_up("再确认下这台车的报价？", "这台车报价12.88万元。")
    assert actual_brain["receipt"]["references"][0]["public_details"]["image_count"] == 0
    request("POST", f"/{code}/unlist")
    assert code not in [v["vehicle_code"] for v in request("GET", "", params={"listing_status": "listed"})["items"]]
    follow_up(f"{name}还在售吗？", "目前没有查到这台车在售。")


def test_two_cars_with_unclear_reference_asks_before_quoting(formal_worker, actual_brain, monkeypatch, record_property):
    on_sale("合成星湖", **{ELECTRIC: "15.8"})
    on_sale("合成远山", **{ELECTRIC: "18"})
    history, question = "合成星湖和合成远山我都在看。", "这台百公里耗多少电？"
    expected = "您问的是合成星湖还是合成远山？"
    monkeypatch.setattr(pipeline, "coverage", lambda binding: inputs(binding, history, question))

    def model(payload, wire):
        if "review_request" in payload:
            return pipeline.joined.review("non_inventory", claim_kind="non_factual", required_action="reply")
        protocol = payload["brain_input"]["catalog_protocol"]
        receipt = protocol.get("receipt")
        if not receipt:
            rows = [r for r in protocol["sources"] if r["sender"] == "customer"][-2:]
            assert [r["content"] for r in rows] == [history, question]
            return query([r["id"] for r in rows], requirement_state="uncertain",
                         interpretation="正在讨论两辆车，客户还没确认所指。")
        assert receipt["requirement_uncertain"] and not receipt["recommendations"]
        return reply(expected, "ask_clarifying_question")

    use_model(monkeypatch, model)
    runtime, binding, batch = formal_worker.create()
    send_and_trace(runtime, binding, batch, formal_worker, actual_brain, expected, record_property)
