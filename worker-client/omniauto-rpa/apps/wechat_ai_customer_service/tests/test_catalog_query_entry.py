"""Full Brain→query→repair→semantic→Guard regressions with synthetic transports only."""
from copy import deepcopy
import json
import sys
from pathlib import Path
import pytest
from test_catalog_query import cq, ev, Runtime, row, query, evidence, execute
import run_customer_service_brain_contract_checks as fixtures
import reply_evidence_builder as legacy_ev


def review(kind='vehicle_facts', **changes):
    value={'verdict':'pass','catalog_claim_kind':kind,'confidence':0.95,'semantic_errors':[],
           'hard_boundary_concerns':[],'customer_visible_risk':'low','repair_instruction':'','reason':'合成审核',
           'policy_refs':{}}
    value.update(changes);return value


def run_entry(monkeypatch, *, rows, make_plan, semantic, raw_query=None, before_plan=None, config_changes=None):
    runner=fixtures.brain_module
    text='买车总预算四万，打算先付一万剩下分期，有什么车'
    rt=Runtime(rows);calls=[];receipts=[]
    original_attach=cq.attach_receipt
    def attach(pack, receipt):
        receipts.append(receipt);return original_attach(pack,receipt)
    monkeypatch.setattr(cq,'attach_receipt',attach)
    monkeypatch.setattr(ev,'KnowledgeRuntime',lambda:rt)
    monkeypatch.setattr(legacy_ev,'build_evidence_pack',lambda *a,**k:{'evidence':{'products':[]},'safety':{'allowed_auto_reply':True,'must_handoff':False,'reasons':[]}})
    monkeypatch.setattr(legacy_ev,'catalog_product_candidates',lambda *a,**k:pytest.fail('legacy selection'))
    monkeypatch.setattr(runner,'resolve_llm_api_key',lambda **k:'synthetic')
    def transport(**kwargs):
        calls.append(kwargs)
        assert len(calls)<=8
        if before_plan:before_plan(len(calls),rt)
        payload={'catalog_query':raw_query} if len(calls)==1 and raw_query else make_plan(receipts[-1] if receipts else None)
        return {'ok':True,'status':200,'response_text':json.dumps(payload,ensure_ascii=False)}
    monkeypatch.setattr(runner,'call_llm_request_with_failover',transport)
    config=fixtures.base_config(fixtures.base_plan())
    config['customer_service_brain'].update(mode='brain_first',provider='openai',low_authority_fast_enabled=False,semantic_reviewer_result=semantic)
    config['customer_service_brain'].update(config_changes or {})
    result=runner.maybe_run_customer_service_brain(config=config,target_name='合成客户',target_state={
        'history_authority':ev.CHEJIN_HISTORY_AUTHORITY,'chejin_brain_context':{'conversation_id':'synthetic-full','history_authority':ev.CHEJIN_HISTORY_AUTHORITY,'history':[],'history_text':'','current_batch_text':text}},
        batch=[{'id':'m1','sender':'customer','content':text}],combined=text,decision=fixtures.ReplyDecision('','',False,False,''),reply_text='',intent_assist={},rag_reply={},llm_reply={},product_knowledge={},data_capture={},raw_capture={'conversation':{'conversation_id':'synthetic-full','chat_type':'private'}},customer_profile=None)
    return result,calls


def summary_plan(receipt, declared=True):
    plan=fixtures.base_plan()
    plan.update(answer_mode='direct_answer',reply_segments=['按您四万元以内的条件，目前没有匹配的在售车辆。'],evidence_used={},facts_claimed=[])
    if declared:
        plan['facts_claimed']=[{'fact_type':'catalog_match_count','value':0,'source_level':'catalog_query','source_id':receipt['query_id'] if receipt else 'invented'}]
    return plan


@pytest.mark.parametrize('queried,declared,allowed',[(False,False,False),(False,True,False),(True,False,False),(True,True,True)])
def test_same_absence_claim_requires_complete_query_and_declared_aggregate(monkeypatch,queried,declared,allowed):
    result,calls=run_entry(monkeypatch,rows=[],make_plan=lambda r:summary_plan(r,declared),semantic=review('query_summary'),raw_query=query() if queried else None)
    assert bool(result.get('adoptable') and result.get('guard',{}).get('allowed')) is allowed,json.dumps(result,ensure_ascii=False)


def test_budget_rejection_survives_all_repairs_with_legacy_softpass_enabled(monkeypatch):
    def plan(_):
        p=fixtures.base_plan();p.update(answer_mode='recommend_from_catalog',reply_segments=['可以先看合成车fit，报价0.8万。'],evidence_used={'product_ids':['fit']},facts_claimed=[{'fact_type':'price','value':'0.8万','source_level':'product_master','source_id':'fit'}]);return p
    q=query();q['budget']['value']=1
    result,_=run_entry(monkeypatch,rows=[row('fit',.8),row('four',3.58)],make_plan=plan,raw_query=q,
        semantic=review(verdict='repair',semantic_errors=['一万是首付款，客户总额为四万，需求理解有误'],repair_instruction='重新理解总预算'))
    assert not result.get('adoptable'),json.dumps(result,ensure_ascii=False)
    assert not result.get('repaired_quality_soft_pass',{}).get('ok')


def test_ordinary_chat_has_one_generation_and_required_review(monkeypatch):
    def plan(_):
        p=fixtures.base_plan();p.update(answer_mode='direct_answer',reply_segments=['好的，您方便时再聊。'],evidence_used={},facts_claimed=[]);return p
    result,calls=run_entry(monkeypatch,rows=[],make_plan=plan,semantic=review('non_inventory'))
    assert result['adoptable'] and result['guard']['allowed'],json.dumps(result,ensure_ascii=False)
    assert len(calls)==1


@pytest.mark.parametrize('field,op,value',[('energy_type','eq','新能源纯电'),('drive_type','eq','前驱'),('battery_capacity_kwh','gte',50),('displacement','eq','1.5T')])
def test_real_vehicle_producer_query_field_contract(field,op,value):
    root=Path(__file__).resolve().parents[5]
    sys.path.insert(0,str(root/'backend'))
    from app.schemas.vehicle import VehicleCreate
    from app.services.vehicle_service import _build_product_payload
    v=VehicleCreate(display_name='合成电车',brand='合成',series='国产新能源',model='合成A',energy_type='electric',battery_capacity_kwh='60',drive_type='front_wheel_drive',public_price='3.58',displacement='1.5T')
    payload=_build_product_payload('synthetic',v.model_dump(),listed=True)
    r=execute(query(filters=[{'field':field,'op':op,'value':value,'source_ids':['m1']}]),[payload])
    assert r['match_count']==1 and not r['unknown_fields']


@pytest.mark.parametrize('field,op,value',[('energy_type','eq','electric-ish'),('displacement','lte',2)])
def test_unsupported_vehicle_representation_is_not_zero_inventory(field,op,value):
    with pytest.raises(cq.CatalogQueryError):execute(query(filters=[{'field':field,'op':op,'value':value,'source_ids':['m1']}]),[])


def name(text,kind='reference'):
    return {'text':text,'kind':kind,'source_ids':['m1']}


def test_named_comparison_before_budget_and_display_limit():
    rows=[row(str(i),i+10) for i in range(40)]
    rows[-1]['data']['name']='2024 合成 1.5T';rows[-2]['data']['name']='2024 合成 2.0T'
    r=execute(query(operation='compare',name_queries=[name('２０２４合成１.５Ｔ'),name('2024合成2.0T')]),rows)
    assert [x['status'] for x in r['name_results']]==['unique','unique']
    assert {p['id'] for p in r['references']}=={'38','39'} and not r['recommendations']
    assert all(p['within_budget'] is False for p in r['references'])


def test_ambiguous_exclusion_cannot_silently_ignore_or_exclude_everything():
    rows=[row(str(i),3,model='合成A') for i in range(35)]
    r=execute(query(name_queries=[name('合成A','exclude')]),rows)
    match=r['name_results'][0]
    assert match['status']=='ambiguous' and match['match_count']==35 and len(match['matched_ids'])==35 and match['truncated']
    assert r['requirement_uncertain'] and not r['recommendations'] and not cq.aggregate_ready(r)


def test_missing_name_not_no_inventory_and_reference_exclusion_conflict():
    r=execute(query(operation='details',name_queries=[name('unknown')]),[row('one',3)])
    assert r['name_results'][0]['status']=='not_found' and r['scanned_count']==1 and not cq.aggregate_ready(r)
    with pytest.raises(cq.CatalogQueryError,match='conflict'):
        execute(query(name_queries=[name('合成车one'),name('合成车one','exclude')]),[row('one',3)])


def test_untrusted_ids_and_changed_reply_cannot_reuse_clearance():
    with pytest.raises(cq.CatalogQueryError,match='trusted'):
        cq.normalize_query(query(reference_ids=['invented']),cq.message_sources(evidence()))
    pack=evidence();receipt=execute(query(),[]);cq.attach_receipt(pack,receipt)
    p=summary_plan(receipt)
    assert cq.record_semantic_clearance(pack,p,review('query_summary'),{'ok':True})['ok']
    assert cq.clearance_kind(p['reply_segments'][0],pack)=='query_summary'
    assert cq.clearance_kind('店里什么车都没有',pack) is None
    pack['catalog_protocol']['receipt']['match_count']=3
    assert cq.clearance_kind(p['reply_segments'][0],pack) is None


def test_snapshot_change_during_semantic_review_cannot_reach_send(monkeypatch):
    saved=cq.record_semantic_clearance
    rows=[]
    def change(pack,plan,raw,result):
        value=saved(pack,plan,raw,result)
        rows.append(row('new',3.5))
        return value
    monkeypatch.setattr(cq,'record_semantic_clearance',change)
    result,_=run_entry(monkeypatch,rows=rows,make_plan=summary_plan,semantic=review('query_summary'),raw_query=query())
    assert not result.get('adoptable'),result
    assert rows, 'semantic review was not reached'


def test_all_brain_query_completion_and_repair_calls_share_deadline(monkeypatch):
    from apps.wechat_ai_customer_service import llm_config
    clock=[100.0];remaining=[]
    monkeypatch.setattr(llm_config.time,'monotonic',lambda:clock[0])
    def advance(stage,rt):
        remaining.append(llm_config.llm_total_time_budget_remaining_seconds())
        clock[0]+=3
    result,_=run_entry(monkeypatch,rows=[],make_plan=lambda r:summary_plan(r,False),semantic=review('query_summary'),raw_query=query(),before_plan=advance,config_changes={'total_time_budget_seconds':30})
    assert not result.get('adoptable')
    assert len(remaining)>=3 and all(v is not None for v in remaining)
    assert remaining==[30-3*i for i in range(len(remaining))],remaining
    assert llm_config.llm_total_time_budget_remaining_seconds() is None


def test_summary_authority_does_not_authorize_arbitrary_price():
    from apps.wechat_ai_customer_service.workflows.llm_reply_guard import validate_reply_fact_authority
    pack=evidence();r=execute(query(budget={'state':'not_mentioned','unit':'万元','source_ids':[]}),[row('a',3),row('b',8)])
    cq.attach_receipt(pack,r)
    for amount,ok in [(8,True),(9,False)]:
        plan=summary_plan(r);plan['reply_segments']=[f'符合条件的车最高{amount}万。']
        plan['facts_claimed']=[{'fact_type':'catalog_price_max','value':8,'source_level':'catalog_query','source_id':r['query_id']}]
        cq.record_semantic_clearance(pack,plan,review('query_summary'),{'ok':True})
        assert validate_reply_fact_authority(plan['reply_segments'][0],pack)['ok'] is ok


def test_missing_empty_budget_source_normalizes_only_not_mentioned():
    r=execute(query(budget={'state':'not_mentioned','unit':'万元'}),[row('a',3)])
    assert r['query']['budget']['source_ids']==[] and r['match_count']==1
    for state in ('specified','unlimited','uncertain'):
        with pytest.raises(cq.CatalogQueryError):execute(query(budget={'state':state,'unit':'万元'}),[])


@pytest.mark.parametrize('initial_failure',['confidence','price'])
@pytest.mark.parametrize('final_review',['pass','reject','unavailable','invalid_review','changed_reply','changed_receipt'])
def test_second_guard_repair_gets_fresh_semantic_review(monkeypatch, initial_failure, final_review):
    runner=fixtures.brain_module
    original=runner.review_brain_reply_semantics
    observed=[]
    final_text='合成车fit报价3.58万，您可以先了解一下。'
    def audited(**kwargs):
        final=kwargs['plan']['reply_segments']==[final_text]
        if final and final_review in ('reject','unavailable','invalid_review'):
            kwargs['settings']={**kwargs['settings'],'semantic_reviewer_result':
                review(verdict='repair',semantic_errors=['合成审核拒绝']) if final_review=='reject' else
                {'status':'error','error':'synthetic invalid review','error_kind':'protocol'} if final_review=='invalid_review' else {'status':'error','error':'synthetic timeout'}}
        result=original(**kwargs)
        observed.append((kwargs['plan']['reply_segments'][:], result.get('ok')))
        if final and final_review=='changed_reply':
            kwargs['plan']['reply_segments']=['合成车fit报价3.58万，欢迎了解。']
        if final and final_review=='changed_receipt':
            kwargs['evidence_pack']['catalog_protocol']['receipt']['match_count']+=1
        return result
    monkeypatch.setattr(runner,'review_brain_reply_semantics',audited)
    produced=[]
    def plan(_):
        n=len(produced)
        p=fixtures.base_plan()
        text=final_text if n>=2 else ('可以先看合成车fit，报价3.58万，建议' if n==1 else
              '可以先看合成车fit，报价9万。' if initial_failure=='price' else '可以先看合成车fit，报价3.58万。')
        p.update(answer_mode='recommend_from_catalog',confidence=.1 if n==0 and initial_failure=='confidence' else .95,
                 reply_segments=[text],evidence_used={'product_ids':['fit']},
                 facts_claimed=[{'fact_type':'price','value':'3.58万','source_level':'product_master','source_id':'fit'}])
        produced.append(p);return deepcopy(p)
    result,calls=run_entry(monkeypatch, rows=[row('fit',3.58)],make_plan=plan,raw_query=query(),semantic=review())
    assert len(produced)==3 and len(calls)==4
    assert any(text==[final_text] for text,ok in observed),observed
    assert bool(result.get('adoptable')) is (final_review=='pass'),result
    category=result['model_call_accounting']['failure_category']
    if final_review=='pass':assert category=='success'
    elif final_review=='unavailable':assert category=='service_unavailable'
    elif final_review=='invalid_review':assert category=='output_format'
    else:assert category=='content_review'
    if final_review in ('reject','unavailable','invalid_review'):
        assert result['post_guard_quality_gate_v2']['ok'] is False
    elif final_review.startswith('changed_'):
        assert result['guard_repaired_guard']['reason']=='catalog_semantic_clearance_missing_or_stale'


@pytest.mark.parametrize('mode',['brain_first','shadow'])
def test_successful_model_and_review_do_not_imply_adopted_turn(mode,monkeypatch):
    result,calls=run_entry(monkeypatch,rows=[],make_plan=summary_plan,semantic=review('query_summary'),
                           raw_query=query(),config_changes={'mode':mode})
    assert calls and result['llm_status']['ok'] and result['quality_gate_v2']['ok']
    assert result['adoptable']==(mode=='brain_first')
    assert (result['model_call_accounting']['failure_category']=='success')==(mode=='brain_first')


@pytest.mark.parametrize('asked,title,expected', [
    ('Cayenne', '2021款 卡宴Cayenne Coupé 3.0T', 1),
    ('A4', '2022款 奥迪 A4L 40 TFSI', None),
    ('A4L', '2022款 奥迪 A4L 40 TFSI', 1),
    ('3系', '2022款 宝马3系 325Li', 1),
    ('22款雅阁', '本田 雅阁 混动', None),
])
def test_named_series_tokens_keep_variant_and_year_evidence(asked, title, expected):
    vehicle = row('v', 3, brand='奥迪' if '奥迪' in title else '宝马' if '宝马' in title else '本田')
    vehicle['data']['name'] = title
    sources = cq.message_sources(evidence(asked))
    receipt = cq.execute_query(cq.normalize_query(query(name_queries=[name(asked)]), sources),
                               Runtime([vehicle]), scope={'current_message_ids': ['m1']}, sources=sources)
    assert receipt['match_count'] == expected
    if asked == '22款雅阁':
        assert receipt['unknown_fields'] == {'v': ['model_year']}


def lookup_customer_model(messages, proposed, cars):
    sources = [{'id': f'prior-{index}', 'sender': 'customer', 'content': message}
               for index, message in enumerate(messages[:-1])]
    sources.extend(cq.message_sources(evidence(messages[-1])))
    raw = query(name_queries=[name(proposed)], budget={'state': 'not_mentioned', 'unit': '万元', 'source_ids': []})
    return cq.execute_query(cq.normalize_query(raw, sources), Runtime(cars), scope={'current_message_ids': ['m1']})


@pytest.mark.parametrize('question, proposed', [
    ('22款卡宴', '卡宴'),
    ('卡宴22款', '卡宴'),
    ('卡宴22款', '22款卡宴'),
    ('卡宴22款', '卡宴22款'),
    ('Cayenne２０２２年款', '卡宴'),
])
@pytest.mark.parametrize('has_2022', [True, False])
def test_stated_year_survives_lookup_in_either_order(question, proposed, has_2022):
    rows = []
    for key, title in [('older', '2020款 卡宴'), ('coupe', '2021款 卡宴Cayenne Coupé'),
                       ('wanted', '2022款 卡宴'), ('wanted-en', '2022款 Cayenne')]:
        if title.startswith('2022') and not has_2022:
            continue
        car = row(key, 20, brand='保时捷', first_registration='2022-01')
        car['data']['name'] = title
        rows.append(car)
    receipt = lookup_customer_model([question], proposed, rows)
    expected = {'wanted', 'wanted-en'} if has_2022 else set()
    assert receipt['evaluation_state'] == 'complete'
    assert receipt['name_results'][0]['model_year'] == 2022
    assert receipt['match_count'] == len(expected)
    assert {r['id'] for r in receipt['recommendations']} == expected


@pytest.mark.parametrize('question, proposed, other', [
    ('A4L22款', 'A4', 'A4L'), ('海豹06发我看看', '海豹', '海豹06'),
])
def test_year_suffix_does_not_authorize_a_shorter_model_code(question, proposed, other):
    cars = [row('short', 20), row('other', 22)]
    for car, model in zip(cars, [proposed, other]):
        car['data']['name'] = f'2022款 {model}'
    receipt = lookup_customer_model([question], proposed, cars)
    assert receipt['evaluation_state'] == 'clarification_required'
    assert not receipt['recommendations']


@pytest.mark.parametrize('messages, proposed, expected', [
    (['海豹06 22款'], '海豹06', '海豹06-2022'),
    (['海豹0622款'], '海豹06', None),
    (['海豹0622款'], '22款海豹06', None),
    (['海豹0622款', '要白色的'], '海豹06', None),
    (['海豹0622款', '是22款的海豹06'], '海豹06', '海豹06-2022'),
    (['A422款'], 'A4', None),
    (['卡宴22款还是24款'], '卡宴', None),
    (['卡宴22款和帕美24款'], '卡宴', None),
])
def test_unclear_year_returns_no_stock_conclusion(messages, proposed, expected):
    cars = []
    for model in ('海豹06', 'A4', '卡宴', '帕美'):
        for year in (2020, 2022, 2024):
            car = row(f'{model}-{year}', 20)
            car['data']['name'] = f'{year}款 {model}'
            cars.append(car)
    receipt = lookup_customer_model(messages, proposed, cars)
    if expected is None:
        assert receipt['evaluation_state'] == 'clarification_required'
        assert 'model_year_scope_uncertain' in receipt['clarification_reasons']
        assert receipt['match_count'] is None and not receipt['recommendations']
    else:
        assert receipt['match_count'] == 1
        assert [r['id'] for r in receipt['recommendations']] == [expected]


def test_missing_model_does_not_authorize_stock_reply():
    from apps.wechat_ai_customer_service.workflows.vehicle_public_facts import validate_reply_public_facts
    pack = evidence('星云X9发我看看')
    pack['catalog_protocol']['preparation'] = {'route': 'model'}
    cq.attach_receipt(pack, execute(query(name_queries=[name('星云X9')]), [row('one', 3)]))
    plan = fixtures.base_plan()
    plan['reply_segments'] = ['目前门店在售库存里没检索到星云X9这款车。您说的是哪款？']
    finding = validate_reply_public_facts(plan, pack)
    assert 'inventory_absence_not_verified' in finding['errors']
    assert 'unresolved_name_stock_denial' in finding['hard_errors']
    assert cq.prepared_review_route(pack, plan)['verdict'] == 'repair'


@pytest.mark.parametrize('question, proposed_name, title, called', [
    ('有24款帕美吗', 'Panamera', '2024款 Panamera 行政加长版', '帕美'),
    ('有24款Panamera吗', 'panamera', '2024款 帕美', 'Panamera'),
    ('22款卡宴发我看看', '卡宴', '2022款 卡宴 Cayenne', '卡宴'),
    ('想看看23款雅阁', '雅阁', '2023款 雅阁 Accord', '雅阁'),
    ('有海豹06吗', '海豹06', '2024款 海豹06', '海豹06'),
])
def test_bare_series_question_cannot_supply_inventory_classification(question, proposed_name, title, called):
    sources = cq.message_sources(evidence(question))
    invented = {'field': 'series', 'op': 'eq', 'value': '其他', 'source_ids': ['m1']}
    raw = query(budget={'state': 'not_mentioned', 'unit': '万元', 'source_ids': []},
                name_queries=[name(proposed_name)], filters=[invented])
    normalized = cq.normalize_query(raw, sources)
    car = row('found', 20, series='德系车')
    car['data']['name'] = title
    result = cq.execute_query(normalized, Runtime([car]), scope={'current_message_ids':['m1']}, sources=sources)
    assert result['query']['request']['filters'] == [invented]
    assert result['query']['filters'] == []
    assert result['name_results'][0]['customer_name'] == called
    assert [item['id'] for item in result['recommendations']] == ['found']


@pytest.mark.parametrize('earlier', [True, False])
def test_named_question_keeps_explicit_color_condition(earlier):
    current = '有24款帕美吗' if earlier else '有白色的24款帕美吗'
    sources = cq.message_sources(evidence(current))
    if earlier:
        sources.insert(0, {'id': 'previous', 'sender': 'customer', 'content': '只看白色'})
    color = {'field': 'exterior_color', 'op': 'eq', 'value': '白色',
             'source_ids': ['previous' if earlier else 'm1']}
    raw = query(budget={'state': 'not_mentioned', 'unit': '万元', 'source_ids': []},
                name_queries=[name('Panamera')], filters=[color])
    white, black = [row(key, 10, exterior_color=value) for key, value in [('w', '白'), ('b', '黑')]]
    for car in (white, black):
        car['data']['name'] = '2024款 Panamera'
    receipt = cq.execute_query(cq.normalize_query(raw, sources), Runtime([black, white]),
                               scope={'current_message_ids':['m1']}, sources=sources)
    assert receipt['query']['filters'] == [color]
    assert [item['id'] for item in receipt['recommendations']] == ['w']


def test_year_is_not_a_budget_and_nickname_is_not_an_inventory_category():
    sources = cq.message_sources(evidence('有24款帕美吗'))
    invented = {'field': 'series', 'op': 'eq', 'value': '帕美', 'source_ids': ['m1']}
    raw = query(name_queries=[name('24款帕美')], filters=[invented], sort='budget_distance')
    result = cq.normalize_query(raw, sources)
    assert result['budget_bounds'] is None and result['sort'] == 'price_asc'
    assert result['filters'] == [] and result['request']['filters'] == [invented]
    invented['source_ids'] = ['made-up']
    with pytest.raises(cq.CatalogQueryError):
        cq.normalize_query(raw, sources)


@pytest.mark.parametrize('spoken,title,brand,aliases,draft', [
    ('帕美', '2024款 Panamera', '保时捷', [], '24款 Panamera 行政加长版 2.9T'),
    ('Panamera', '2024款 帕美', '保时捷', [], '24款帕美，83.8万'),
    ('卡宴', '2022款 卡宴 Cayenne', '保时捷', [], '卡宴 Cayenne Coupé 3.0T'),
    ('思域', '2024款 本田 思域 Civic', '本田', ['本田','Civic'], '本田 思域 Civic 豪华版'),
    ('海豹06', '2024款 比亚迪 海豹06 DM-i', '比亚迪', ['海豹'], '海豹06 DM-i，另有海豹'),
])
def test_alias_matches_inventory_and_preserves_draft_through_packing(spoken, title, brand, aliases, draft):
    from apps.wechat_ai_customer_service.workflows.customer_service_brain_contract import normalize_brain_plan
    car = row('v', 88, brand=brand)
    car['source'] = {'type': 'chejin_backend'}
    car['data'].update(name=title, aliases=aliases)
    pack = evidence('有' + spoken + '吗')
    sources = cq.message_sources(pack)
    raw = query(name_queries=[name(spoken)], budget={'state':'not_mentioned','source_ids':[],'unit':'万元'})
    receipt = cq.execute_query(cq.normalize_query(raw, sources), Runtime([car]), scope={}, sources=sources)
    pack['catalog_protocol']['preparation'] = {'route':'model'}
    cq.attach_receipt(pack, receipt)
    plan = fixtures.base_plan()
    plan.update(answer_mode='recommend_from_catalog', reply_segments=[draft])
    normalized = normalize_brain_plan(plan, evidence_pack=pack,
        settings={'reply_sequence_version':1, 'reply_sequence_max_chars':120, 'reply_sequence_max_segments':3})
    assert receipt['name_results'][0]['matched_ids'] == ['v']
    assert normalized['reply_segments'] == [draft]
    assert pack['candidate_history'][-1]['reply_segments'] == [draft]


@pytest.mark.parametrize('previous, current, proposed, wanted', [
    ('', '有帕美吗', '24款Panamera', None),
    ('有24款雅阁吗', '有帕美吗', '24款帕美', None),
    ('要24款帕美', '有白色的帕美吗', '22款帕美', 2024),
    ('有帕美吗', '只要22款的', '24款帕美', 2022),
    ('有22款帕美吗', '有24款白色的帕美吗', '22款帕美', 2024),
])
def test_year_comes_from_the_customer_and_the_same_series(previous, current, proposed, wanted):
    sources = cq.message_sources(evidence(current))
    if previous:
        sources.insert(0, {'id':'old', 'sender':'customer', 'content':previous})
    cited = [s['id'] for s in sources]
    source_name = {'kind':'reference', 'text':proposed, 'source_ids':cited}
    raw = query(name_queries=[source_name], budget={'state':'not_mentioned','unit':'万元','source_ids':[]})
    rows = [row(str(year), 8) for year in (2022, 2024)]
    for car in rows:
        car['data']['name'] = car['id'] + '款 Panamera'
    receipt = cq.execute_query(cq.normalize_query(raw, sources), Runtime(rows), scope={}, sources=sources)
    matched = receipt['name_results'][0]
    assert matched.get('model_year') == wanted
    assert set(matched['matched_ids']) == ({str(wanted)} if wanted else {'2022','2024'})
    assert receipt['query']['request']['name_queries'] == [source_name]


@pytest.mark.parametrize('speech, proposed, retained', [
    ('德系车里有24款帕美吗', ['德系车','其他'], ['德系车']),
    ('24款白色的帕美还有其他颜色吗', ['其他'], []),
    ('车系分类为其他的有帕美吗', ['其他'], ['其他']),
])
def test_named_search_checks_each_classification_value(speech, proposed, retained):
    sources = cq.message_sources(evidence(speech))
    candidates = {'field':'series','op':'in','value':proposed,'source_ids':['m1']}
    raw = query(name_queries=[name('帕美')], filters=[candidates])
    normalized = cq.normalize_query(raw, sources)
    assert normalized['filters'] == ([{**candidates,'value':retained}] if retained else [])


def test_two_stated_years_do_not_admit_a_third_model_year():
    sources = cq.message_sources(evidence('我想看22款帕美和24款帕美'))
    raw = query(name_queries=[name('22款帕美'), name('24款帕美')],
                budget={'state':'not_mentioned','unit':'万元','source_ids':[]})
    cars = [row(str(y), 8) for y in (2020, 2022, 2024)]
    for car in cars:
        car['data']['name'] = car['id'] + '款 Panamera'
    r = cq.execute_query(cq.normalize_query(raw, sources), Runtime(cars), scope={}, sources=sources)
    assert [item['model_year'] for item in r['name_results']] == [2022, 2024]
    assert {car['id'] for car in r['recommendations']} == {'2022', '2024'}


@pytest.mark.parametrize('messages, proposed, expected', [
    (['要24款帕美', '有白色的帕美吗'], '帕美', [2024]),
    (['要24款帕美', '改看白色的'], '帕美', [2024]),
    (['要24款帕美', '那有22款帕美吗？'], '22款帕美', [2022]),
    (['要24款帕美', '那有22款的吗？'], '22款帕美', [2022]),
    (['要24款帕美', '还有2022款的现车吗？'], '帕美', [2022]),
    (['要24款帕美', '22款的呢？'], '24款帕美', [2022]),
    (['要24款雅阁', '那有22款的吗？', '有帕美吗？'], '22款帕美', [2022, 2024]),
    (['要24款帕美', '有22款思域吗？', '再看看帕美'], '帕美', [2022, 2024]),
    (['要24款帕美', '年份不限，有白色的帕美吗'], '帕美', [2022, 2024]),
    (['要24款帕美', '年份不限', '要白色的'], '24款帕美', [2022, 2024]),
    (['要24款帕美', '年份不限', '现在只要22款的'], '帕美', [2022]),
    (['有雅阁吗', '只要24款的', '雅阁先不看了，现在帕美各个年款都有些什么？'], '帕美', [2022, 2024]),
    (['有雅阁吗', '只要24款的', '换帕美看看'], '24款帕美', [2022, 2024]),
    (['有雅阁吗', '只要24款的', '换帕美，年款照旧'], '帕美', [2024]),
    (['要22款雅阁', '换帕美', '也按之前的年款'], '帕美', [2022]),
    (['想看24款思域', '换帕美，也按之前的年款'], '帕美', [2024]),
    (['有雅阁吗', '只要24款的', '换帕美，不用沿用之前的年款'], '帕美', [2022, 2024]),
    (['要24款帕美', '有雅阁吗', '只要22款的', '再看看帕美'], '帕美', [2022, 2024]),
])
def test_model_year_tracks_the_active_series_in_customer_order(messages, proposed, expected):
    sources = [{'id': str(i), 'sender':'customer', 'content':text} for i, text in enumerate(messages)]
    raw = query(name_queries=[{'kind':'reference','text':proposed,'source_ids':[sources[-1]['id']]}],
                source_ids=[sources[-1]['id']], budget={'state':'not_mentioned','unit':'万元','source_ids':[]})
    cars = [row(str(y), 8) for y in (2022, 2024)]
    for car in cars:
        car['data']['name'] = car['id'] + '款 Panamera'
    receipt = cq.execute_query(cq.normalize_query(raw, sources), Runtime(cars),
                               scope={'current_message_ids':[sources[-1]['id']]}, sources=sources)
    assert sorted(int(car['id']) for car in receipt['recommendations']) == expected


@pytest.mark.parametrize('series, question, color', [
    ('帕美', '那有22款帕美的白色现车吗？', '白色'),
    ('帕美', '那有22款的白色现车吗？', '白色'),
    ('帕美', '有白色的22款吗？', '白色'),
    ('帕美', '白色的有22款吗？', '白色'),
    ('帕美', '22款还有白色现车吗？', '白色'),
    ('雅阁', '珍珠白现车还有没有22款的？', '珍珠白'),
    ('雅阁', '那有珍珠白的22款现车吗？', '珍珠白'),
])
def test_year_and_color_followup_filters_both_attributes(series, question, color):
    sources = cq.message_sources(evidence(question))
    sources.insert(0, {'id': 'old', 'sender': 'customer', 'content': '要24款' + series})
    paint = {'field': 'exterior_color', 'op': 'eq', 'value': color, 'source_ids': ['m1']}
    raw = query(name_queries=[name('22款' + series)], filters=[paint],
                budget={'state': 'not_mentioned', 'unit': '万元', 'source_ids': []})
    cars = []
    for key, year, exterior in [('wanted', 2022, color), ('wrong-year', 2024, color), ('wrong-color', 2022, '黑色')]:
        car = row(key, 8, exterior_color=exterior)
        car['data']['name'] = f'{year}款 {series}'
        cars.append(car)
    receipt = cq.execute_query(cq.normalize_query(raw, sources), Runtime(cars),
                               scope={'current_message_ids': ['m1']}, sources=sources)
    assert receipt['name_results'][0]['model_year'] == 2022
    assert receipt['query']['filters'] == [paint]
    assert [car['id'] for car in receipt['recommendations']] == ['wanted']


@pytest.mark.parametrize('new_series, listed, year', [
    ('卡宴', True, '22款'), ('卡宴', False, ''), ('卡宴', True, ''),
    ('思域', True, '22款'), ('思域', False, '22款'), ('思域', False, ''),
])
def test_conflicting_customer_subject_cannot_authorize_previous_car(new_series, listed, year):
    pack = evidence(f'有白色的{year}{new_series}吗？')
    sources = cq.message_sources(pack)
    sources.insert(0, {'id': 'old', 'sender': 'customer', 'content': '要24款帕美'})
    raw = query(name_queries=[name('22款帕美')], reference_ids=['2022'],
                filters=[{'field': 'exterior_color', 'op': 'eq', 'value': '白色', 'source_ids': ['m1']}],
                budget={'state': 'not_mentioned', 'unit': '万元', 'source_ids': []})
    cars = [row(str(year), 8, exterior_color='白色') for year in (2022, 2024)]
    for car in cars:
        car['data']['name'] = car['id'] + '款 Panamera'
    if listed:
        other = row('other', 10, exterior_color='白色')
        other['data']['name'] = '2022款 ' + new_series
        cars.append(other)
    normalized = cq.normalize_query(raw, sources, known_ids={'2022': ['confirmed_native_reply']})
    receipt = cq.execute_query(normalized, Runtime(cars),
                               scope={'current_message_ids': ['m1']}, sources=sources)
    assert cq.receipt_state(receipt) == 'clarification_required'
    assert not receipt['recommendations'] and not receipt['known_condition_facts']
    assert not receipt['references'] and not receipt['name_results'][0]['matched_ids']
    cq.attach_receipt(pack, receipt)
    for mode in ('recommend_from_catalog', 'ask_clarifying_question'):
        stale_draft = {'answer_mode': mode, 'reply_segments': ['白色帕美，报价57.8万元。']}
        assert 'conflicting_vehicle_requires_clarification' in cq.query_plan_errors(stale_draft, pack)


@pytest.mark.parametrize('verb', ['换', '换成'])
@pytest.mark.parametrize('old, new', [('帕美', '卡宴'), ('雅阁', '思域')])
@pytest.mark.parametrize('select_new', [False, True])
def test_same_sentence_switch_uses_destination_and_allows_identity_confirmation(verb, old, new, select_new):
    chosen = new if select_new else old
    pack = evidence(f'{old}{verb}{new}，想看白色22款的。')
    sources = cq.message_sources(pack)
    sources.insert(0, {'id': 'old', 'sender': 'customer', 'content': f'要24款{old}'})
    paint = {'field': 'exterior_color', 'op': 'eq', 'value': '白色', 'source_ids': ['m1']}
    raw = query(name_queries=[name('22款' + chosen)], filters=[paint],
                budget={'state': 'not_mentioned', 'unit': '万元', 'source_ids': []})
    cars = []
    for series, year, color in [(old, 2022, '白色'), (new, 2022, '白色'),
                                (new, 2024, '白色'), (new, 2022, '黑色')]:
        car = row(f'{series}-{year}-{color}', 50, exterior_color=color)
        car['data']['name'] = f'{year}款 {series}'
        cars.append(car)
    receipt = cq.execute_query(cq.normalize_query(raw, sources), Runtime(cars),
                               scope={'current_message_ids': ['m1']}, sources=sources)
    if select_new:
        assert [c['id'] for c in receipt['recommendations']] == [f'{new}-2022-白色']
        return
    assert receipt['evaluation_state'] == 'clarification_required'
    assert not cq.receipt_products(receipt)
    cq.attach_receipt(pack, receipt)
    for body, allowed in [
        (f'您是想看{new}，之前的{old}先不看了，对吗？', True),
        (f'您想先看{new}，还是继续看{old}？', True),
        (f'我建议先确认一下，您现在要看{new}，{old}先不看了，对吗？', True),
        (f'建议您还是选{old}，要看吗？', False),
        (f'{old}报价57.8，要看吗？', False),
        (f'您可以考虑{old}，要我发资料吗？', False),
        ('老款的报价57.8万元，要看吗？', False),
    ]:
        plan = {'answer_mode': 'ask_clarifying_question', 'reply_segments': [body]}
        assert (not cq.query_plan_errors(plan, pack)) == allowed, body


def test_selected_vehicle_ids_come_from_model_and_settled_evidence():
    pack = evidence('这台还有其他颜色的吗')
    sources = cq.message_sources(pack)
    known = {key: [{'source_id': 'echo', 'kind': 'confirmed_native_reply'}] for key in ('A', 'B')}
    proposal = query(budget={'state': 'not_mentioned', 'unit': '万元', 'source_ids': []})
    for selected in ([], ['B']):
        raw = {**proposal, 'exclude_ids': selected}
        actual = cq.normalize_model_query(raw, sources, known_ids=known)
        assert actual['exclude_ids'] == selected
        assert actual['alternative_search'] == bool(selected)
        assert set(actual['id_sources']) == set(selected)
    with pytest.raises(cq.CatalogQueryError, match='vehicle_id_without_trusted_conversation_source'):
        cq.normalize_model_query({**proposal, 'exclude_ids': ['invented']}, sources, known_ids=known)


def test_named_color_contradiction_requires_correction():
    pack = evidence('有白色的22款帕美吗')
    sources = cq.message_sources(pack)
    raw = query(name_queries=[name('22款帕美')], filters=[
        {'field': 'exterior_color', 'op': 'eq', 'value': '黑色', 'source_ids': ['m1']}])
    with pytest.raises(cq.CatalogQueryError, match='color_conflicts_with_source'):
        cq.normalize_query(raw, sources)
