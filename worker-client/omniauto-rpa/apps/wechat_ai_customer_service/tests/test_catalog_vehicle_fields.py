"""Public management fields must remain usable across query and reply authority."""
from copy import deepcopy
import ast
import json
from pathlib import Path

import pytest
from test_catalog_query import cq, execute, query, row, evidence, Runtime as cq_test_runtime
from test_program_catalog_preparation import prepared
from apps.wechat_ai_customer_service.adapters.vehicle_fields import CATALOG_FILTER_TYPES, PUBLIC_DETAIL_FIELDS
from apps.wechat_ai_customer_service.workflows.reply_evidence_builder import prepare_policy_reference_map
from apps.wechat_ai_customer_service.workflows.vehicle_public_facts import validate_reply_public_facts, validate_reviewed_reply_facts


def condition(field, value, op="eq"):
    return {"field": field, "op": op, "value": value, "source_ids": ["m1"]}


@pytest.mark.parametrize("field", ["exterior_color", "interior_color"])
@pytest.mark.parametrize("reverse", [False, True])
def test_color_scans_whole_inventory_normalizes_basic_labels_without_guessing_shades(field, reverse):
    rows = [row(str(i), 3, **{field: "黑"}) for i in range(65)]
    rows += [row("fit", 3.8, **{field: "白"}), row("shade", 3.7, **{field: "珍珠白"}),
             row("two-tone", 3.6, **{field: "黑白双色"})]
    receipt = execute(query(filters=[condition(field, "白色")]), rows[::-1] if reverse else rows)
    assert receipt["scanned_count"] == 68
    assert receipt["match_count"] == 1
    assert [p["id"] for p in receipt["recommendations"]] == ["fit"]


def test_color_in_alias_intersection_and_price_boundaries():
    receipt = execute(query(filters=[condition("exterior_color", ["白色", "黑色"], "in"),
                                    condition("exterior_color", "白")]),
                      [row("fit", 4, exterior_color="白色"), row("over", 4.01, exterior_color="白"),
                       row("black", 3, exterior_color="黑")])
    assert receipt["evaluation_state"] == "complete" and receipt["match_count"] == 1


@pytest.mark.parametrize("field, value, op, valid", [
    ("exterior_color", "白色", "eq", "白"),
    ("interior_color", "黑色", "eq", "黑"),
    ("first_registration", "2021-01", "gte", "2022-03"),
])
@pytest.mark.parametrize("missing", [None, "", "未知", {}, True])
def test_missing_or_malformed_stock_fields_are_unknown_not_matches_or_false_zero(field, value, op, valid, missing):
    receipt = execute(query(filters=[condition(field, value, op)]),
                      [row("known", 3, **{field: valid}), row("unknown", 3, **{field: missing})])
    assert receipt["evaluation_state"] == "partial" and receipt["match_count"] is None
    assert receipt["unknown_fields"] == {"unknown": [field]}
    assert [p["id"] for p in receipt["recommendations"]] == ["known"]


@pytest.mark.parametrize("op,expected", [("eq", ["b"]), ("gte", ["b", "c"]), ("lte", ["a", "b"])])
def test_registration_month_comparison_is_calendar_order(op, expected):
    receipt = execute(query(filters=[condition("first_registration", "2021-01", op)]),
                      [row("a", 3, first_registration="2020-12"), row("b", 3, first_registration="2021-01"),
                       row("c", 3, first_registration="2021-10")])
    assert [p["id"] for p in receipt["recommendations"]] == expected


@pytest.mark.parametrize("bad", ["2021", "2021-1", "2021-13", "2021-00", "2021-02-01", "21款", 2021, True, None, []])
def test_registration_filter_rejects_invalid_or_model_year_inputs(bad):
    with pytest.raises(cq.CatalogQueryError) as error:
        cq.normalize_query(query(filters=[condition("first_registration", bad)]), cq.message_sources(evidence()))
    assert error.value.fields == ["filters.0.value"]


def test_conflicting_registration_bounds_require_clarification():
    receipt = execute(query(filters=[condition("first_registration", "2022-01", "gte"),
                                    condition("first_registration", "2021-12", "lte")]), [])
    assert receipt["evaluation_state"] == "clarification_required" and receipt["match_count"] is None


def test_unsupported_inventory_condition_is_not_an_unclear_customer_requirement():
    receipt = execute(query(unsupported_requirements=["无大修"]), [row("a", 3)])
    assert receipt["evaluation_state"] == "partial" and not receipt["requirement_uncertain"]
    assert receipt["match_count"] is None and not cq.aggregate_ready(receipt)
    assert receipt["known_condition_match_count"] == 1
    legacy = deepcopy(receipt)
    legacy["requirement_uncertain"] = True  # Earlier exporter conflated unsupported and ambiguous.
    assert cq.receipt_view(legacy)["evaluation_state"] == "partial"
    assert legacy["requirement_uncertain"] is True
    unclear = execute(query(requirement_state="uncertain", unsupported_requirements=["年份近一点"]), [row("a", 3)])
    assert unclear["evaluation_state"] == "clarification_required"


def test_color_requirement_reaches_prepared_reply_without_forced_repeat_question():
    pack, preparation, _, runtime = prepared("我想要四万左右的白色车", rows=[
        row("a", 3.8, exterior_color="白", interior_color="黑"), row("b", 4, exterior_color="黑")])
    assert preparation["route"] == "semantic"
    raw = query(filters=[condition("exterior_color", "白色")])
    normalized = cq.normalize_query(raw, cq.message_sources(pack))
    receipt = cq.execute_query(normalized, runtime, scope={"conversation_id": "c1"})
    cq.attach_receipt(pack, receipt)
    plan = {"answer_mode": "recommend_from_catalog", "reply_segments": ["合成车a报价3.8万元，登记的外观颜色是白色。"]}
    checked = validate_reply_public_facts(plan, pack)
    assert "catalog_clarification_required" not in checked["errors"]
    assert [p["id"] for p in pack["knowledge"]["product_master"]["items"]] == ["a"]
    assert receipt["evaluation_state"] == "complete" and receipt["match_count"] == 1


def test_vehicle_management_fields_have_an_explicit_public_query_or_private_role():
    root = next(p for p in Path(__file__).resolve().parents if (p / "backend/app/schemas/vehicle.py").exists())
    module = ast.parse((root / "backend/app/schemas/vehicle.py").read_text())
    schema = next(n for n in module.body if isinstance(n, ast.ClassDef) and n.name == "VehicleFields")
    fields = {n.target.id for n in schema.body if isinstance(n, ast.AnnAssign)}
    private = {"vin", "plate_number", "purchase_price", "internal_notes"}
    # Name resolution, price bounds and public narrative have separate deliberate roles.
    assert fields == set(CATALOG_FILTER_TYPES) | private | {"display_name", "public_price", "customer_description"}
    assert set(PUBLIC_DETAIL_FIELDS) == set(CATALOG_FILTER_TYPES) | {"customer_description"}
    receipt = execute(query(), [row("a", 3, **dict.fromkeys(private, "PRIVATE_SENTINEL"))])
    assert "PRIVATE_SENTINEL" not in json.dumps(cq.receipt_products(receipt))
    for field in private | {"customer_description"}:
        with pytest.raises(cq.CatalogQueryError):
            cq.normalize_query(query(filters=[condition(field, "x")]), cq.message_sources(evidence()))


@pytest.mark.parametrize("field,value,op,stored,other", [
    ("brand", "合成甲", "eq", "合成甲", "合成乙"),
    ("series", "德系车", "eq", "德系车", "日系车"),
    ("model", "SUV", "eq", "SUV", "轿车"),
    ("energy_type", "新能源纯电", "eq", "electric", "fuel"),
    ("drive_type", "前驱", "eq", "front_wheel_drive", "rear_wheel_drive"),
    ("location", "合成城市", "eq", "合成城市", "其他城市"),
    ("displacement", "1.5T", "eq", "1.5T", "2.0T"),
    ("mileage_km", 60000, "lte", 59999, 60001),
    ("battery_capacity_kwh", 60, "gte", "60.0", "59.9"),
    ("fuel_consumption_l_per_100km", 7.5, "eq", "7.50", "9.0"),
    ("electric_consumption_kwh_per_100km", 16, "lte", "16.0", "16.01"),
    ("exterior_color", "白色", "eq", "白", "黑"),
    ("interior_color", "黑色", "eq", "黑", "米"),
    ("first_registration", "2021-01", "gte", "2022-02", "2020-12"),
])
def test_all_structured_public_fields_filter_before_display_limit(field, value, op, stored, other):
    rows = [row(str(i), 3, **{field: other}) for i in range(65)]
    rows.append(row("fit", 3.8, **{field: stored}))
    receipt = execute(query(filters=[condition(field, value, op)]), rows)
    assert receipt["scanned_count"] == 66
    assert receipt["evaluation_state"] == "complete"
    assert receipt["match_count"] == 1
    assert [p["id"] for p in receipt["recommendations"]] == ["fit"]


@pytest.mark.parametrize('supplied', ['price_asc', 'price_desc', 'budget_distance'])
def test_model_cannot_turn_a_color_request_into_a_customer_sort_preference(supplied):
    # Reduced from the live model result: the source exists, but says nothing
    # about ordering. Keep the raw output for diagnosis; do not reject the reply.
    sources = [{'id': 'm1', 'sender': 'customer',
                'content': '四万元以内，内饰要黑色的车，有哪些？请说下车名、价格和内饰颜色。'}]
    raw = query(filters=[condition('interior_color', '黑色')])
    raw.pop('version'); raw['budget'].pop('unit')
    raw['sort'] = {'value': supplied, 'source_ids': ['m1']}
    q = cq.normalize_model_query(raw, sources, contract=cq.MODEL_QUERY_CONTRACT)
    assert q['raw_model_query'] == raw
    assert (q['sort'], q['sort_origin'], q['sort_source_ids']) == ('budget_distance', 'program_default', [])
    result = cq.execute_query(q, cq_test_runtime([
        row(str(i), price, interior_color='黑') for i, price in enumerate([2.5, 2.8, 3, 3.2, 3.9])
    ]), scope={}, limit=4)
    assert result['match_count'] == 5
    assert [p['price'] for p in result['recommendations']] == [3.9, 3.2, 3, 2.8]


@pytest.mark.parametrize('text,supplied,expected', [
    ('四万以内，便宜的先推荐', 'price_desc', 'price_asc'),
    ('四万以内，价格从高到低', 'price_asc', 'price_desc'),
    ('四万以内，先看更实惠的', 'price_asc', 'price_asc'),
])
def test_real_customer_order_still_overrides_default(text, supplied, expected):
    raw = query(); raw.pop('version'); raw['budget'].pop('unit')
    raw['sort'] = {'value': supplied, 'source_ids': ['m1']}
    q = cq.normalize_model_query(raw, [{'id':'m1','sender':'customer','content':text}], contract=cq.MODEL_QUERY_CONTRACT)
    assert (q['sort'], q['sort_origin']) == (expected, 'customer_explicit')


def test_unrelated_later_message_cannot_replace_an_earlier_customer_order():
    sources = [{'id':'h1','sender':'customer','content':'四万以内，价格从高到低'},
               {'id':'m1','sender':'customer','content':'内饰要黑色，价格是多少？'}]
    raw = query(filters=[condition('interior_color','黑色')]); raw.pop('version'); raw['budget'].pop('unit')
    raw['sort'] = {'value':'price_asc','source_ids':['m1']}
    q = cq.normalize_model_query(raw, sources, contract=cq.MODEL_QUERY_CONTRACT)
    assert (q['sort'],q['sort_source_ids']) == ('price_desc',['h1'])


@pytest.mark.parametrize("unit,field,value", [
    ("度", "battery_capacity_kwh", "75"),
    ("度/百公里", "electric_consumption_kwh_per_100km", "15.8"),
    (" kWh/100km", "electric_consumption_kwh_per_100km", "15.8"),
    (" 升／百公里", "fuel_consumption_l_per_100km", "7.5"),
    ("L/100公里", "fuel_consumption_l_per_100km", "7.5"),
])
def test_consumption_units_are_verified_against_the_right_vehicle_field(unit, field, value):
    vehicle = row("a", 4, battery_capacity_kwh="75", electric_consumption_kwh_per_100km="15.8",
                  fuel_consumption_l_per_100km="7.5", displacement="1.5L")
    vehicle["source"] = {"type": "chejin_backend"}
    pack = evidence("这台耗多少电？")
    cq.attach_receipt(pack, execute(query(reference_ids=["a"]), [vehicle]))
    for product_value in [value, "100"]:
        plan = {"answer_mode": "quote_product_fact", "reply_segments": [f"合成车a是{product_value}{unit}。"]}
        result = validate_reply_public_facts(plan, pack)
        occurrence, = result["occurrences"]
        assert occurrence["product_id"] == "a"
        assert occurrence["role"] == field and occurrence["expected"] == value
        assert occurrence["verified"] is (product_value == value)


def test_electric_constraint_distinguishes_zero_from_missing_capacity_and_malformed_fields():
    field = "electric_consumption_kwh_per_100km"
    rows = [row("zero", 2, **{field: "0"}), row("capacity-only", 2, battery_capacity_kwh="16"),
            row("invalid", 2, **{field: "-1"}), row("normal", 2, **{field: "0.001"})]
    result = execute(query(filters=[condition(field, 0, "lte")]), rows)
    assert [p["id"] for p in result["recommendations"]] == ["zero"]
    assert result["unknown_fields"] == {"capacity-only": [field], "invalid": [field]}


def test_denominator_before_energy_value_is_not_a_mileage_or_a_capacity_claim():
    from apps.wechat_ai_customer_service.adapters.vehicle_fields import factual_number_spans

    spans = factual_number_spans("每百公里耗电15.8度，百公里油耗7.5L；电池容量75度。")
    assert [(n["unit"], n["value"]) for n in spans] == [
        ("度/百公里", "15.8"), ("升/百公里", "7.5"), ("kWh", "75")]


@pytest.fixture
def energy_review_car():
    return row("a", 4, battery_capacity_kwh="75", electric_consumption_kwh_per_100km="15.8",
               fuel_consumption_l_per_100km="7.5", mileage_km=38500)


def review_energy_reply(body, *vehicles):
    for vehicle in vehicles:
        vehicle["source"] = {"type": "chejin_backend"}
    pack = evidence("我想了解这台车的能耗。")
    cq.attach_receipt(pack, execute(query(reference_ids=[v["id"] for v in vehicles]), vehicles))
    plan = {"answer_mode": "quote_product_fact", "reply_segments": [body]}
    mapping = prepare_policy_reference_map(plan, pack)
    return validate_reviewed_reply_facts(plan, pack, refs=cq.standard_source_refs(mapping), mapping=mapping,
                                         semantic_approved=True)


@pytest.mark.parametrize("field,label,unit,stored,wrong", [
    ("electric_consumption_kwh_per_100km", "电耗", "ｋＷｈ／１００ｋｍ", "15.8", "75"),
    ("fuel_consumption_l_per_100km", "油耗", "Ｌ／１００ｋｍ", "7.5", "15.8"),
    ("battery_capacity_kwh", "电池容量", "度", "75", "15.8"),
])
def test_reviewed_energy_assertion_requires_value_from_same_field(energy_review_car, field, label, unit, stored, wrong):
    def assertion(value):
        return f"合成车a的{label}是{value}{unit}。"

    result = review_energy_reply(assertion(wrong), energy_review_car)
    assert not result["ok"] and "confirmed_public_fact_conflict" in result["hard_errors"]
    conflict, = result["confirmed_conflicts"]
    assert (conflict["product_id"], conflict["role"], conflict["expected"], conflict["value"]) == ("a", field, stored, wrong)

    corrected = review_energy_reply(assertion(stored), energy_review_car)
    assert corrected["ok"] and not corrected["confirmed_conflicts"]
    number, = corrected["occurrences"]
    assert number["verified"] and number["role"] == field


@pytest.mark.parametrize("body,extracted_role", [
    ("合成车a的电耗低于16度/百公里。", "electric_consumption_kwh_per_100km"),
    ("合成车a的电耗是15度/百公里以上。", "electric_consumption_kwh_per_100km"),
    ("合成车a每百公里耗电约16度。", "electric_consumption_kwh_per_100km"),
    ("合成车a的电耗是75度/百公里？", "electric_consumption_kwh_per_100km"),
    ("您之前问的是“合成车a的电耗是75度/百公里”。", "electric_consumption_kwh_per_100km"),
    ("合成车a这次充电用了20度。", "battery_capacity_kwh"),
    ("合成车a的续航是500公里。", "mileage_km"),
])
def test_review_pass_for_other_numeric_roles_is_preserved(energy_review_car, body, extracted_role):
    approved = review_energy_reply(body, energy_review_car)
    extracted, = approved["occurrences"]
    assert extracted["product_id"] == "a" and extracted["role"] == extracted_role
    assert not extracted["verified"] and extracted["disposition"] == "semantic_pending"
    assert approved["ok"] and not approved["confirmed_conflicts"]


def test_review_pass_for_ambiguous_vehicle_or_unrecorded_value_is_preserved(energy_review_car):
    body = "合成车a的电耗是75度/百公里。"
    same_name = row("b", 3.8, electric_consumption_kwh_per_100km="9")
    same_name["data"]["name"] = energy_review_car["data"]["name"]
    ambiguous = review_energy_reply(body, energy_review_car, same_name)
    occurrence, = ambiguous["occurrences"]
    assert set(occurrence["candidate_product_ids"]) == {"a", "b"}
    assert ambiguous["ok"] and not ambiguous["confirmed_conflicts"]

    missing = review_energy_reply(body, row("a", 4, battery_capacity_kwh="75"))
    occurrence, = missing["occurrences"]
    assert occurrence["product_id"] == "a" and occurrence["expected"] is None
    assert missing["ok"] and not missing["confirmed_conflicts"]


@pytest.mark.parametrize("body,field,wrong,stored", [
    ("合成云舟的电耗是75度/百公里，电池容量是75度。", "electric_consumption_kwh_per_100km", "75", "15.8"),
    ("合成云舟的电耗是15.8度/百公里，电池容量是15.8度。", "battery_capacity_kwh", "15.8", "75"),
    ("合成云舟电池容量75度，电耗15.8度/百公里，油耗15.8Ｌ／１００ｋｍ。", "fuel_consumption_l_per_100km", "15.8", "7.5"),
])
def test_reviewed_coordinated_energy_fields_report_only_the_wrong_value(energy_review_car, body, field, wrong, stored):
    energy_review_car["data"]["name"] = "合成云舟"
    approved = review_energy_reply(body, energy_review_car)
    assert not approved["ok"]
    conflict, = approved["confirmed_conflicts"]
    assert (conflict["product_id"], conflict["role"], conflict["value"], conflict["expected"]) == ("a", field, wrong, stored)
    corrected = body[:conflict["start"]] + conflict["text"].replace(wrong, stored, 1) + body[conflict["end"]:]
    rechecked = review_energy_reply(corrected, energy_review_car)
    assert rechecked["ok"] and all(o["verified"] for o in rechecked["occurrences"])


def test_reviewed_coordinated_energy_fields_switch_to_the_explicitly_named_car(energy_review_car):
    other = row("b", 3.8, battery_capacity_kwh="82.5", electric_consumption_kwh_per_100km="75")
    body = "合成车a电耗15.8度/百公里，合成车b电耗75度/百公里，电池容量75度。"
    reviewed = review_energy_reply(body, energy_review_car, other)
    conflict, = reviewed["confirmed_conflicts"]
    assert not reviewed["ok"]
    assert (conflict["product_id"], conflict["role"], conflict["expected"]) == ("b", "battery_capacity_kwh", "82.5")

    swapped = review_energy_reply("合成车a电耗75度/百公里，合成车b电耗15.8度/百公里。", energy_review_car, other)
    assert not swapped["ok"]
    assert {(o["product_id"], o["value"], o["expected"]) for o in swapped["confirmed_conflicts"]} == {
        ("a", "75", "15.8"), ("b", "15.8", "75")}


@pytest.mark.parametrize("body", [
    "合成车a的电池容量是75度，电耗低于16度/百公里。",
    "合成车a的电耗是75度/百公里，电池容量是75度吗？",
    "您提到，合成车a的电耗是75度/百公里，电池容量是75度。",
    "合成车a和合成车b，这台车电池容量是15.8度，电耗是75度/百公里。",
])
def test_review_pass_is_preserved_for_uncertain_coordinated_energy_fields(energy_review_car, body):
    other = row("b", 3.8, battery_capacity_kwh="82.5", electric_consumption_kwh_per_100km="12")
    approved = review_energy_reply(body, energy_review_car, other)
    assert len(approved["occurrences"]) == 2
    assert approved["ok"] and not approved["confirmed_conflicts"]


@pytest.mark.parametrize("body", [
    "合成车a的电耗是75度/百公里，电池容量约75度。",
    "合成车a的电池容量超过70度，电耗是75度/百公里。",
    "合成车a的油耗待核实，电耗是75度/百公里。",
])
def test_qualified_neighbour_does_not_cancel_a_confirmed_field(energy_review_car, body):
    checked = review_energy_reply(body, energy_review_car)
    conflict, = checked["confirmed_conflicts"]
    assert not checked["ok"]
    assert (conflict["product_id"], conflict["role"], conflict["expected"]) == (
        "a", "electric_consumption_kwh_per_100km", "15.8")


@pytest.fixture
def star_lake_hybrid():
    car = row("hybrid", 4, battery_capacity_kwh="75", fuel_consumption_l_per_100km="6.3",
              electric_consumption_kwh_per_100km="15.8", mileage_km=38500)
    car["data"]["name"] = "星湖插混"
    return car


@pytest.mark.parametrize("body,field,wrong,stored", [
    ("星湖插混百公里油耗6.3升，电耗75度/百公里。", "electric_consumption_kwh_per_100km", "75", "15.8"),
    ("星湖插混每百公里油耗15.8升，电耗15.8度/百公里。", "fuel_consumption_l_per_100km", "15.8", "6.3"),
    ("星湖插混百公里油耗6.3升，每百公里耗电75度。", "electric_consumption_kwh_per_100km", "75", "15.8"),
    ("星湖插混每百公里油耗约6升，电耗75度/百公里。", "electric_consumption_kwh_per_100km", "75", "15.8"),
    ("星湖插混表显里程38500公里，电耗75度/百公里。", "electric_consumption_kwh_per_100km", "75", "15.8"),
    ("星湖插混电耗75度/百公里，您随时可以来看车。", "electric_consumption_kwh_per_100km", "75", "15.8"),
])
def test_mixed_vehicle_clauses_keep_independently_confirmed_mismatch(star_lake_hybrid, body, field, wrong, stored):
    checked = review_energy_reply(body, star_lake_hybrid)
    assert not checked["ok"]
    conflict, = checked["confirmed_conflicts"]
    assert (conflict["product_id"], conflict["role"], conflict["value"], conflict["expected"]) == (
        "hybrid", field, wrong, stored)


def test_missing_fuel_measurement_does_not_hide_wrong_electric_value(star_lake_hybrid):
    del star_lake_hybrid["data"]["additional_details"]["fuel_consumption_l_per_100km"]
    checked = review_energy_reply("星湖插混百公里油耗未录，电耗75度/百公里。", star_lake_hybrid)
    assert not checked["ok"]
    conflict, = checked["confirmed_conflicts"]
    assert (conflict["product_id"], conflict["role"], conflict["value"], conflict["expected"]) == (
        "hybrid", "electric_consumption_kwh_per_100km", "75", "15.8")


@pytest.mark.parametrize("body", [
    "星湖插混百公里油耗6.3升，每百公里耗电15.8度。",
    "星湖插混每百公里耗电约16度，油耗6.3升/百公里。",
    "星湖插混百公里油耗6.3度，电耗15.8度/百公里。",
    "您提到，星湖插混百公里油耗6.3升，电耗75度/百公里。",
    "星湖插混每百公里耗电75度，油耗6.3升/百公里吗？",
])
def test_prefixed_measurement_requires_clear_field_unit_and_statement(star_lake_hybrid, body):
    approved = review_energy_reply(body, star_lake_hybrid)
    assert len(approved["occurrences"]) == 2
    assert approved["ok"] and not approved["confirmed_conflicts"]


@pytest.mark.parametrize("body", [
    "星湖插混的卖家当时说，电耗75度/百公里，外观是白色。",
    "星湖插混，您之前提到，电耗是75度/百公里，外观是白色。",
])
def test_indirect_speech_after_a_vehicle_name_preserves_original_review(star_lake_hybrid, body):
    star_lake_hybrid["data"]["additional_details"]["exterior_color"] = "白色"
    approved = review_energy_reply(body, star_lake_hybrid)
    number, = approved["occurrences"]
    assert number["role"] == "electric_consumption_kwh_per_100km" and not number["verified"]
    assert approved["ok"] and not approved["confirmed_conflicts"]


@pytest.mark.parametrize(("annotation", "should_block"), [
    ("（kWh/100km）", True),
    ("(度/百公里)", True),
    ("（kWh）", False),
    ("（是您说的吗）", False),
])
def test_only_a_matching_unit_annotation_preserves_an_exact_measure(energy_review_car, annotation, should_block):
    result = review_energy_reply(f"合成车a的电耗是75度/百公里{annotation}。", energy_review_car)
    assert bool(result["confirmed_conflicts"]) == should_block
