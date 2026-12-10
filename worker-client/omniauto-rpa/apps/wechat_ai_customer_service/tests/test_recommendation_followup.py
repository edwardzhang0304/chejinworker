"""Synthetic protocol regressions; live semantic acceptance is recorded separately."""
from copy import deepcopy
import pytest
from test_program_catalog_preparation import prepared, brain, reviewer
from apps.wechat_ai_customer_service.workflows import customer_service_brain_contract as contract
from apps.wechat_ai_customer_service.workflows import catalog_query as cq
from apps.wechat_ai_customer_service.workflows.chejin_brain_context_bridge import canonical_prior_message, ChejinBrainContextError


def test_risk_contract_and_precise_repair_share_allowed_values():
    pack, _, inp, _ = prepared()
    plan = {'can_answer':True,'understanding':{},'answer_mode':'direct_answer','reply_strategy':{},
            'reply_segments':['请问您想了解哪一台？'],'recommended_action':'send_reply',
            'risk':{'risk_level':'safe','risk_tags':[],'needs_handoff':False,'handoff_reason':''}}
    norm = contract.normalize_brain_plan(plan,evidence_pack=pack)
    validation = contract.validate_brain_plan(norm)
    assert validation['errors']==['invalid_draft_field:risk']
    field, = validation['field_errors']
    assert field['field']=='risk.risk_level' and field['actual']=='safe'
    assert field['expected']['enum']==list(contract.RISK_LEVELS)
    feedback = brain.plan_validation_repair_feedback(validation,combined='就第一辆')
    repair = brain.build_brain_repair_prompt_pack(settings={},brain_input=inp,plan=norm,quality=feedback)
    assert 'risk.risk_level' in feedback['repair_instruction']
    for value in contract.RISK_LEVELS:
        assert value in repair['response_schema'] and value in feedback['repair_instruction']
        plan['risk']['risk_level']=value
        assert contract.validate_brain_plan(contract.normalize_brain_plan(plan,evidence_pack=pack))['ok']
    assert norm['risk']['risk_level']=='safe'  # No silent downgrade.


@pytest.mark.parametrize('field,value',[('risk_level',None),('risk_level',1),('needs_handoff','false'),('risk_tags','none'),('handoff_reason',False)])
def test_each_risk_field_reports_its_exact_path(field,value):
    risk={'risk_level':'low','risk_tags':[],'needs_handoff':False,'handoff_reason':''};risk[field]=value
    assert contract.risk_field_errors(risk)[0]['field']=='risk.'+field


def history_row():
    return {'message_event_id':'sent1','sender_role':'self','message_type':'text',
            'content':'先看25款合成乙，再看21款合成甲。',
            'confirmed_reply':{'action':'a','batch':'b','native':'n','vehicles':['a','b'],
                               'vehicle_labels':{'a':'21款合成甲','b':'25款合成乙'}}}


def test_confirmed_text_preserves_order_independently_of_id_list():
    row=canonical_prior_message(history_row())
    state={'chejin_brain_context':{'conversation_id':'c','history':[row]}}
    ids=cq.trusted_vehicle_ids(state,[],'c')
    assert ids['b'][0]['vehicle_name']=='25款合成乙'
    assert ids['b'][0]['reply_text'].startswith('先看25款合成乙')
    assert not cq.trusted_vehicle_ids(state,[],'other')
    state['chejin_brain_context']['history'].append({'sender_role':'self','content':'稍后联系'})
    assert not cq.trusted_vehicle_ids(state,[],'c')


def test_unconfirmed_labels_cannot_introduce_new_vehicle():
    row=history_row();row['confirmed_reply']['vehicle_labels']['not-sent']='伪造车'
    with pytest.raises(ChejinBrainContextError,match='invalid_confirmed_vehicle_labels'):
        canonical_prior_message(row)
    row=history_row();row['confirmed_reply'].pop('vehicle_labels')
    assert 'vehicle_labels' not in canonical_prior_message(row)['confirmed_reply']


def test_rereview_gets_prior_instruction_only_for_same_authority():
    pack,_,inp,_=prepared()
    plan={'reply_segments':['已经按要求修改。']}
    first=reviewer.build_quality_review_request(settings={},brain_input=inp,evidence_pack=pack,plan=plan,deterministic_quality={})
    assert not first['previous_reviews']
    pack['review_history']=[{'authority_sha256':pack['reply_authority_snapshot']['sha256'],
                            'request':first,'raw_result':{'status':'ok','verdict':'repair','repair_instruction':'删除无依据的库存结论。'}}]
    second=reviewer.build_quality_review_request(settings={},brain_input=inp,evidence_pack=pack,plan=plan,deterministic_quality={})
    assert second['previous_reviews'][0]['repair_instruction']=='删除无依据的库存结论。'
    assert 'request' not in second['previous_reviews'][0]
    pack['review_history'][0]['authority_sha256']='other'
    assert not reviewer.previous_review_context(pack)
    pack['review_history'][0]['authority_sha256']=pack['reply_authority_snapshot']['sha256']
    pack['review_history'][0]['raw_result']['status']='timeout'
    assert not reviewer.previous_review_context(pack)


@pytest.mark.parametrize("second_name", [None, "合成雅阁", "极狐S5"])
def test_other_cars_then_back_to_original(second_name):
    from test_catalog_query import Runtime, evidence, row
    from apps.wechat_ai_customer_service.workflows.vehicle_public_facts import validate_reply_public_facts

    rows = [row("s5", 10.68, model="轿车"), row("suv", 10, model="SUV"),
            row("cheap", 3.58, model="轿车")]
    rows[0]["data"]["name"] = "极狐S5"
    if second_name:
        rows.append(row("other", 11, model="轿车"))
        rows[-1]["data"]["name"] = second_name
    runtime = Runtime(rows)
    history = []
    state = {"chejin_brain_context": {"conversation_id": "c1", "history": history}}

    def turn(number, text, *, ref=None, exclude=()):
        mid = f"m{number}"
        pack = evidence(text)
        pack["current_batch"][0]["id"] = mid
        pack["conversation"]["history"] = [{"id": r["message_event_id"], "sender": r["sender_role"],
                                             "content": r["content"]} for r in history]
        known = cq.trusted_vehicle_ids(state, pack["current_batch"], "c1")
        pack["catalog_protocol"].update(model_query_contract=cq.MODEL_QUERY_CONTRACT, known_ids=known)
        inp = {"evidence": pack, "target": {"conversation_id": "c1"}, "current_message": {"message_ids": [mid]}}
        need = cq.prepare_catalog_round(evidence=pack, settings={}, brain_input=inp, runtime_factory=lambda: runtime)
        assert need["route"] == "semantic"
        proposal = {"operation": "details" if ref else "search", "requirement_state": "clear",
                    "budget": {"state": "specified", "mode": "around", "value": 10, "source_ids": ["m1"]},
                    "filters": [{"field": "model", "op": "eq", "value": "轿车", "source_ids": ["m1"]}],
                    "source_ids": [mid], "reference_ids": [ref] if ref else [], "exclude_ids": list(exclude),
                    "unsupported_requirements": [], "interpretation": text}
        def complete(**_):
            receipt = pack["catalog_protocol"]["receipt"]
            shown = receipt["references"] if ref else receipt["recommendations"]
            if shown:
                car = shown[0]
                reply = f"{car['name']}，报价{car['price']}万。"
            else:
                reply = "按刚才的预算和轿车条件，除了刚才那台极狐S5，目前没有其他匹配的。"
            return {"ok": True, "brain_plan": {"reply_segments": [reply], "answer_mode": "direct_answer"}}

        result = cq.run_catalog_round(first_result={"ok": True, "brain_plan": {"catalog_query": proposal}},
                                      settings={"max_catalog_candidates": 1}, brain_input=inp,
                                      run_llm=complete, runtime_factory=lambda: runtime)
        assert result["ok"], result
        receipt = pack["catalog_protocol"]["receipt"]
        plan = result["brain_plan"]
        validated = validate_reply_public_facts(plan, pack)
        assert validated["ok"], validated["errors"]
        if number == 2:
            bad = dict(plan, reply_segments=["除了刚才那台极狐S5，它的报价是99万。"])
            assert not validate_reply_public_facts(bad, pack)["ok"]
            if second_name:
                absence = dict(plan, reply_segments=["按刚才的条件，目前没有其他匹配的。"])
                assert not validate_reply_public_facts(absence, pack)["ok"]
            else:
                assert any(f["fact_type"] == "catalog_match_count" and f["value"] == 0
                           for f in validated["facts_claimed"])
        shown = receipt["references"] if ref else receipt["recommendations"]
        history.extend([{"message_event_id": mid, "sender_role": "customer", "content": text},
                        {"message_event_id": f"s{number}", "sender_role": "self", "content": plan["reply_segments"][0],
                         "confirmed_reply": {"batch": mid, "native": f"n{number}", "action": f"a{number}",
                                             "vehicles": [p["id"] for p in shown],
                                             "vehicle_labels": {p["id"]: p["name"] for p in shown}}}])
        return receipt, plan["reply_segments"][0], need

    first, _, _ = turn(1, "10万左右轿车")
    assert [p["id"] for p in first["recommendations"]] == ["s5"]
    second, reply, need = turn(2, "还有其他的吗")
    assert need["answer_goal"] == "recommendation"
    assert second["query"]["exclude_ids"] == ["s5"]
    assert second["query"]["filters"] == first["query"]["filters"]
    assert second["query"]["budget_bounds"] == first["query"]["budget_bounds"]
    assert second["match_count"] == int(bool(second_name))
    assert [p["id"] for p in second["recommendations"]] == (["other"] if second_name else [])
    assert (second_name or "没有其他匹配") in reply
    seen = {"s5", "other"} if second_name else {"s5"}
    for number, excluded in ((3, []), (4, sorted(seen))):
        repeated, reply, _ = turn(number, "还有其他的吗", exclude=excluded)
        assert set(repeated["query"]["exclude_ids"]) == seen
        assert repeated["match_count"] == 0
        assert "没有其他匹配" in reply
    third, reply, _ = turn(5, "那还是看刚才那台", ref="s5")
    assert third["query"]["exclude_ids"] == []
    assert [p["id"] for p in third["references"]] == ["s5"]
    assert "10.68" in reply


@pytest.mark.parametrize(("text", "excluded"), [
    ("还有别的吗？", ["a", "b"]), ("看看其他的车", ["a", "b"]), ("这台还有其他颜色吗", []),
    ("有没有其他配置", []), ("不用看别的了", []),
])
def test_followup_excludes_only_settled_cars_for_this_search(text, excluded):
    from test_catalog_query import query
    known = {k: [{"kind": "confirmed_native_reply", "source_id": "sent"}] for k in ("a", "b")}
    known["image"] = [{"kind": "backend_validated_image", "source_id": "image-source"}]
    sources = [{"id": "m1", "sender": "customer", "content": text}]
    for protocol in (cq.PROTOCOL, cq.MODEL_QUERY_CONTRACT):
        raw = query(budget={"state": "not_mentioned", "unit": "万元", "source_ids": []})
        if protocol == cq.MODEL_QUERY_CONTRACT:
            raw.pop("sort")
        result = cq.normalize_model_query(raw, sources, known_ids=known, contract=protocol)
        assert result["exclude_ids"] == excluded
        assert all(result["id_sources"][key] == known[key] for key in excluded)


def test_other_color_stays_on_referenced_vehicle_and_missing_sent_proof_cannot_exclude():
    from test_catalog_query import Runtime, evidence, row, query
    rt = Runtime([row("s5", 10.68, model="轿车")])
    pack = evidence("这台还有其他颜色吗")
    sources = cq.message_sources(pack)
    known = {"s5": [{"kind": "confirmed_native_reply", "source_id": "sent"}]}
    raw = query(operation="details", reference_ids=["s5"], budget={"state": "not_mentioned", "unit": "万元", "source_ids": []})
    request = cq.normalize_model_query(raw, sources, known_ids=known)
    receipt = cq.execute_query(request, rt, scope={"current_message_ids": ["m1"]}, sources=sources)
    assert cq.reply_target(receipt, pack)["kind"] == "named_reference"
    assert receipt["query"]["exclude_ids"] == []
    assert [p["id"] for p in receipt["references"]] == ["s5"]

    sources = cq.message_sources(evidence("还有其他的吗"))
    request = cq.normalize_model_query(query(), sources, known_ids={})
    receipt = cq.execute_query(request, rt, scope={"current_message_ids": ["m1"]}, sources=sources)
    assert "unresolved_previous_exclusion" in receipt["clarification_reasons"]
    assert receipt["match_count"] is None and not receipt["recommendations"]

def test_settled_alternatives_survive_history_window_and_reset_on_new_recommendation():
    previous = {"first": "极狐S5", "second": "雅阁"}
    sent = history_row()
    sent["confirmed_reply"].update(vehicles=[], vehicle_labels={}, previous_alternatives=previous)
    history = [canonical_prior_message(sent)]
    state = {"chejin_brain_context": {"conversation_id": "c", "history": history}}
    known = cq.trusted_vehicle_ids(state, [], "c")
    assert set(known) == set(previous)
    assert all(known[key][0]["vehicle_name"] == label for key, label in previous.items())
    assert not cq.trusted_vehicle_ids(state, [], "different-conversation")
    history.extend([{"sender_role": "customer", "content": "那还是看刚才那台"},
                    canonical_prior_message(history_row())])
    assert set(cq.trusted_vehicle_ids(state, [], "c")) == {"a", "b"}


def test_omitted_and_partial_ids_use_the_current_settled_search_chain():
    from test_catalog_query import query
    known = {
        "first": [{"kind": "confirmed_before_alternatives", "source_id": "first-echo"}],
        "second": [{"kind": "confirmed_native_reply", "source_id": "second-echo"}],
        "photo": [{"kind": "backend_validated_image", "source_id": "photo"}],
    }
    raw = query(budget={"state": "not_mentioned", "unit": "万元", "source_ids": []})
    sources = [{"id": "m1", "sender": "customer", "content": "还有其他的吗"}]
    for selected in ([], ["second"]):
        effective = cq.normalize_model_query({**raw, "exclude_ids": selected}, sources, known_ids=known)
        assert effective["exclude_ids"] == ["first", "second"]
        assert effective["id_sources"] == {key: known[key] for key in ("first", "second")}
        assert effective["alternative_search"]


def test_return_restores_the_identified_vehicle_even_if_the_model_retains_an_exclusion():
    from test_catalog_query import query
    raw = query(exclude_ids=["first"])
    sources = [{"id": "m1", "sender": "customer", "content": "那还是看刚才那台"}]
    known = {"first": [{"kind": "confirmed_native_reply", "source_id": "sent"}]}
    result = cq.normalize_model_query(raw, sources, known_ids=known)
    assert result["operation"] == "details" and result["reference_ids"] == ["first"]
    assert result["exclude_ids"] == [] and not result["alternative_search"]
    with pytest.raises(cq.CatalogQueryError, match="missing_referenced_vehicle"):
        cq.normalize_model_query(raw, sources, known_ids={**known, "second": known["first"]})


def test_previous_offer_cannot_supply_a_new_quote_but_can_be_named_as_an_exclusion():
    from apps.wechat_ai_customer_service.workflows.vehicle_public_facts import excluded_offer_error
    receipt = {"query": {
        "budget": {"state": "specified", "mode": "around", "value": 10},
        "exclude_ids": ["a"], "id_sources": {"a": [{"kind": "confirmed_native_reply",
            "vehicle_name": "极狐S5", "reply_text": "极狐S5，报价10.68万元。"}]}},
        "recommendations": [], "known_condition_facts": []}
    assert excluded_offer_error(["极狐S5，报价10.68万元。"], receipt)
    assert excluded_offer_error(["这辆极狐S5售价10.68万。"], receipt)
    assert excluded_offer_error(["我这次给您挑的是极狐S5。"], receipt)
    assert not excluded_offer_error(["除了极狐S5，10万左右目前没有其他匹配的。"], receipt)
    receipt["recommendations"].append({"id": "b", "name": "极狐S5"})
    assert not excluded_offer_error(["另有一辆极狐S5，报价11万元。"], receipt)
