"""Replay the incident draft through the real query, repair, send permit and ACK."""
import json
from uuid import UUID

import pytest
from sqlalchemy import select

from app.core.database import SessionLocal
from app.services.reply_sequence_policy import sequence_policy
from app.models.c3 import MessageBatch, ReplyAction
from app.models.wechat import MessageEvent
from apps.wechat_ai_customer_service import llm_config
from test_hook_business_http import clean
from test_hook_history_business_http import coverage
from test_model_query_hook_pipeline import actual_brain
import test_model_query_hook_pipeline as pipeline
from test_program_preparation_pipeline import listed


BUDGET = '我预算8-15万都可以'
FOLLOWUP = '可以，新一点的就行'
DRAFT = [
    '8-15万、2020年后上牌的有3台：21款理想ONE增程六座版，10.88万，2022年1月上牌，10万公里；'
    '25款极狐S5，10.68万，2025年12月上牌，1.9万公里；23款奔驰C260L，14.88万，2023年1月上牌，9万公里。',
    '车况和检测情况还需要现场核实。',
]
EDIT = '这三台都在8–15万内：21款理想ONE增程六座版10.88万，25款极狐S5 10.68万，23款奔驰C260L 14.88万，都是2020年以后上牌。车况和检测情况还需要现场核实。'


@pytest.mark.parametrize('case', ['repair', 'unchanged', 'unknown', 'wrong_budget', 'wrong_source_and_amount', 'wrong_amount', 'superseded_budget'])
def test_incident_short_sources_and_measured_repair(actual_brain, monkeypatch, case):
    actual_brain["brain_config"].update(sequence_policy())
    assert list(map(len, DRAFT)) == [122, 15]
    listed('21款理想ONE增程六座版', 10.88, first_registration='2022-01', mileage_km=100000)
    listed('25款极狐S5', 10.68, first_registration='2025-12', mileage_km=19000)
    listed('23款奔驰C260L', 14.88, first_registration='2023-01', mileage_km=90000)
    if case in {'wrong_source_and_amount','wrong_amount'}:
        listed('合成超预算车', 16.88, first_registration='2024-01')
    followup = '预算改成10万以内，新一点的就行' if case == 'superseded_budget' else FOLLOWUP

    def incident_history(binding):
        result = coverage(binding)
        for scan in result['scans']:
            rows = scan['databases'][0]['pages'][0]
            rows[0]['StrContent'], rows[1]['StrContent'] = BUDGET, followup
        return result
    monkeypatch.setattr(pipeline.native, 'coverage', incident_history)
    monkeypatch.setattr(pipeline, 'coverage', incident_history)
    repair_feedback = []
    def transport(**kw):
        if kw['model'] == 'synthetic-reviewer':
            value = pipeline.joined.review('vehicle_facts')
        elif not actual_brain.get('receipt'):
            rows = pipeline.wire_sources(kw)
            assert [(r['id'], r['content']) for r in rows] == [('M1', BUDGET), ('M2', followup)]
            value = {'catalog_query': {
                'operation': 'search', 'requirement_state': 'clear', 'source_ids': ['M1', 'M2'],
                'filters': [{'field':'first_registration', 'op':'gte', 'value':'2020-01','source_ids':['M2']}],
                'budget': {'state':'specified','mode':'range','lower':8,
                           'upper':18 if case in {'wrong_source_and_amount','wrong_amount'} else 15,
                           'source_ids':[{'unknown':'M999', 'wrong_budget':'M2', 'wrong_source_and_amount':'M2'}.get(case,'M1')]},
                'reference_ids':[], 'exclude_ids':[], 'unsupported_requirements':[],
                'interpretation':'沿用预算，客户希望看更新的车'}}
        else:
            payload, _ = json.JSONDecoder().raw_decode(kw['messages'][1]['content'])
            value = pipeline.joined.fixtures.base_plan()
            value.pop('facts_claimed', None)
            value.pop('evidence_used', None)
            value.update(answer_mode='recommend_from_catalog', reply_segments=DRAFT)
            if 'repair_instruction' in payload:
                feedback = payload['repair_instruction']
                assert all(word in feedback for word in ['第1段122字','超出14字','第2段15字','最多108字','最多发3段'])
                repair_feedback.append(feedback)
                if case == 'repair':
                    value['reply_segments'] = [EDIT]
        return {'ok':True,'status':200,'response_text':json.dumps(value, ensure_ascii=False)}
    monkeypatch.setattr(llm_config, 'call_llm_request_once_with_wall_timeout', transport)
    if case == 'repair':
        pipeline.native.test_one_native_history_match_settles_original_reply_without_resend('unique', monkeypatch)
        with SessionLocal() as db:
            assert db.scalar(select(ReplyAction)).reply_text == EDIT
            assert db.scalar(select(MessageEvent).where(MessageEvent.sender_role=='self')).content == EDIT
        query = actual_brain['receipt']['query']
        budget_id, newer_id = (row['id'] for row in actual_brain['invocations'][0]['batch'])
        assert all(UUID(key) for key in (budget_id,newer_id))
        assert query['budget']['source_ids'] == [budget_id] and query['filters'][0]['source_ids'] == [newer_id]
    else:
        *_, batch_id = pipeline.created(monkeypatch)
        assert pipeline.generate(batch_id)['decision'] == 'retry_later'
        with SessionLocal() as db:
            assert db.scalar(select(ReplyAction)) is None
            model = db.get(MessageBatch,batch_id).ai_response_snapshot['raw_payload']['omniauto_brain_result']
        if case != 'unchanged':
            assert not actual_brain['receipts']
            assert model['catalog_stages']['error_code'] == {
                'unknown':'message_source_not_in_frozen_conversation',
                'wrong_budget':'budget_source_missing_explicit_amount',
                'wrong_source_and_amount':'budget_source_missing_explicit_amount',
                'wrong_amount':'budget_conflicts_with_explicit_source',
                'superseded_budget':'budget_source_missing_explicit_amount',
            }[case]
            assert 'budget.source_ids' in model['catalog_stages']['validation_error']['fields']
        else:
            assert 'reply_sequence_rewrite_required' in model['repaired_plan_validation']['errors']
    assert len(repair_feedback) == int(case in {'repair','unchanged'})


def _resolve_after_restart(batch_id, connection):
    # Independent interpreter, fresh SQLAlchemy engine, no prior in-memory mapping.
    from app.services import c3_service
    from app.models.wechat import WechatSessionBinding
    from apps.wechat_ai_customer_service.workflows.catalog_query import catalog_source_table, resolve_query_sources
    with SessionLocal() as db:
        batch = db.get(MessageBatch, batch_id)
        binding = db.scalar(select(WechatSessionBinding).where(WechatSessionBinding.conversation_id==batch.conversation_id))
        batch.ai_request_snapshot = dict(batch.ai_request_snapshot, effective_context_digest='force-history-refresh')
        snapshot = c3_service._build_brain_context_snapshot(db, binding=binding, batch=batch)
        rows = [{'id':x.id, 'sender':'customer', 'content':x.content} for x in c3_service._customer_messages(db,batch)]
        evidence = {'catalog_source_order':snapshot['catalog_source_order'], 'current_batch':rows}
        connection.send((catalog_source_table(evidence), resolve_query_sources({'source_ids':['M2','M1']}, evidence)))
    connection.close()


def test_same_batch_resolution_after_interpreter_restart(monkeypatch, actual_brain):
    import multiprocessing
    actual_brain['scenario'] = 'review_timeout'
    *_, batch_id = pipeline.created(monkeypatch)
    assert pipeline.generate(batch_id)['decision'] == 'retry_later'
    batch_rows = actual_brain['invocations'][0]['batch']
    wire = actual_brain['wire_sources'][0]
    expected = {row['id']: item['id'] for row,item in zip(wire,batch_rows,strict=True)}
    ctx = multiprocessing.get_context('spawn')
    reader, writer = ctx.Pipe(duplex=False)
    child = ctx.Process(target=_resolve_after_restart,args=(batch_id,writer))
    child.start()
    writer.close()
    try:
        assert reader.poll(30), 'fresh interpreter did not return a mapping'
        table, resolved = reader.recv()
        assert table == expected
        assert resolved['source_ids'] == [batch_rows[1]['id'],batch_rows[0]['id']]
    finally:
        reader.close()
        child.join(10)
        if child.is_alive():
            child.terminate()
            child.join()
    assert child.exitcode == 0


def test_refreshed_sources_cannot_reassign_reserved_numbers():
    from apps.wechat_ai_customer_service.workflows import catalog_query as catalog
    order = ['old-budget','current-question','newly-readable']
    evidence = {'catalog_source_order':order, 'current_batch':[{'id':key} for key in reversed(order[1:])]}
    proposal = {'source_ids':['M2'], 'sort':{'source_ids':['M3']}, 'name_queries':[{'source_ids':['M2']}],
                'reference_ids':['car-1'], 'exclude_ids':['car-2']}
    resolved = catalog.resolve_query_sources(proposal,evidence)
    assert resolved == {'source_ids':['current-question'], 'sort':{'source_ids':['newly-readable']},
                        'name_queries':[{'source_ids':['current-question']}], 'reference_ids':['car-1'],'exclude_ids':['car-2']}
    for key in ('M1','M0','M02','M4','old-budget'):
        with pytest.raises(catalog.CatalogQueryError,match='message_source_not_in_frozen_conversation'):
            catalog.resolve_query_sources({'source_ids':[key]},evidence)


@pytest.mark.parametrize('later,mode,amount', [('预算改成15万左右','around',15), ('10以内都行','upper',10)])
def test_later_customer_budget_can_replace_an_explicit_range(later, mode, amount):
    from apps.wechat_ai_customer_service.workflows import catalog_query as catalog
    evidence = {'catalog_source_order':['original','revised'], 'current_batch':[
        {'id':'original','sender':'customer','content':BUDGET},
        {'id':'revised','sender':'customer','content':later}]}
    proposal = pipeline.joined.query(source_ids=['M2'])
    proposal.pop('version')
    proposal.pop('sort')
    proposal['budget'] = {'state':'specified','mode':mode,'value':amount,'source_ids':['M2']}
    query = catalog.normalize_model_query(catalog.resolve_query_sources(proposal,evidence),
        catalog.message_sources(evidence),contract=catalog.SHORT_SOURCE_CONTRACT,current_ids=['revised'])
    assert query['budget']['source_ids'] == ['revised'] and query['budget_bounds']['target'] == amount


@pytest.mark.parametrize('ids', [['M1'], ['M1','M2'], ['M2']])
def test_explicit_revision_invalidates_the_old_budget(ids):
    from apps.wechat_ai_customer_service.workflows import catalog_query as catalog
    evidence = {'catalog_source_order':['old','new'], 'current_batch':[
        {'id':'old','sender':'customer','content':BUDGET},
        {'id':'new','sender':'customer','content':'预算改成10万以内，新一点的就行'}]}
    query = pipeline.joined.query(source_ids=['M1','M2'])
    query.pop('version')
    query.pop('sort')
    query['budget'] = {'state':'specified','mode':'range','lower':8,'upper':15,'source_ids':ids}
    def validate():
        return catalog.normalize_model_query(catalog.resolve_query_sources(query,evidence),
            catalog.message_sources(evidence),contract=catalog.SHORT_SOURCE_CONTRACT,current_ids=['new'])
    with pytest.raises(catalog.CatalogQueryError, match='budget_(source_missing|conflicts)'):
        validate()
    query['budget'] = {'state':'specified','mode':'upper','value':10,'source_ids':['M2']}
    assert validate()['budget_bounds']['upper'] == 10
