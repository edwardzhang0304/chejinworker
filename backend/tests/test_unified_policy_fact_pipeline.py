"""Actual Brain -> review -> Guard -> C3/native ACK, synthetic model transport.

These tests verify the approval boundary, not model accuracy. Customer evidence
and recorded provider responses are replayed separately outside the repository.
"""
import json
import pytest
from sqlalchemy import select
from app.core.database import SessionLocal
from app.models.c3 import MessageBatch, ReplyAction
from test_hook_business_http import clean
from test_model_query_hook_pipeline import actual_brain
from test_ai_repair_feedback_pipeline import formal_worker, identity_client, lab
import test_model_query_hook_pipeline as pipeline
from test_program_preparation_pipeline import publish_policy, original_coverage
from apps.wechat_ai_customer_service import llm_config


@pytest.mark.parametrize('text',[
    '可以的，我们支持分期购车。正常利息在3厘左右，具体看你的征信情况。',
    '我们可以办理分期，正常情况下三厘左右，具体根据征信审核。',
    '分期可以办理，利率与征信有关，通常3厘上下。',
    '可以贷款。你看的是那台25款极狐S5的话，需要我帮你核实具体分期方案吗？',
    '您说的17款那台，可以了解分期，具体利息需要结合征信核实。',
    '可以先了解分期。这两台怎么选、4万上下是否合适，还得结合你的需求。',
])
@pytest.mark.parametrize('verdict',['pass','block','repair_then_pass'])
def test_semantic_policy_decision_reaches_native_settlement(monkeypatch,actual_brain,formal_worker,text,verdict):
    state=actual_brain
    publish_policy('客户询问贷款或分期时，我们支持分期购车。正常情况利息在3厘左右，根据你的征信情况来。')
    def coverage(binding):
        value=original_coverage(binding)
        for scan in value['scans']:
            for row in scan['databases'][0]['pages'][0]:row['StrContent']='能贷款买吗？'
        return value
    monkeypatch.setattr(pipeline,'coverage',coverage)
    monkeypatch.setattr(pipeline.native,'coverage',coverage)
    def transport(**kw):
        state['wire'].append(kw)
        if kw['model']=='synthetic-reviewer':
            request=json.loads(kw['messages'][1]['content'])['review_request']
            mapping=request['policy_reference_map']
            assert mapping['knowledge'], 'Published loan knowledge must reach the reviewer'
            state['review_count']=state.get('review_count',0)+1
            actual_verdict=('repair' if state['review_count']==1 else 'pass') if verdict=='repair_then_pass' else verdict
            value=pipeline.joined.review('non_inventory',verdict=actual_verdict)
            value.pop('policy_refs')
            assert '另须显式返回policy_refs' not in kw['messages'][0]['content']
            if actual_verdict=='repair':
                value.update(semantic_errors=['9厘与正式知识的3厘不符'],repair_instruction='根据知识改正利息，不要扩大承诺')
            if verdict=='block':value['semantic_errors']=['合成审核拒绝，不得越过']
        else:
            value=pipeline.joined.fixtures.base_plan()
            state['draft_count']=state.get('draft_count',0)+1
            draft='正常利息在9厘左右，根据征信来。' if verdict=='repair_then_pass' and state['draft_count']==1 else text
            value.update(answer_mode='direct_answer',reply_segments=[draft],facts_claimed=[],evidence_used={})
        return {'ok':True,'status':200,'response_text':json.dumps(value,ensure_ascii=False)}
    monkeypatch.setattr(llm_config,'call_llm_request_once_with_wall_timeout',transport)
    if verdict in {'pass','repair_then_pass'}:
        runtime,binding,bid=formal_worker.create()
        assert pipeline.generate(bid)['decision']=='send_reply'
        formal_worker.settle(runtime,binding,bid)
        assert len(state['wire'])==(4 if verdict=='repair_then_pass' else 2)
        with SessionLocal() as db:
            b=db.scalar(select(MessageBatch))
            assert b.ai_response_snapshot['decision']=='send_reply'
            n=b.ai_response_snapshot['raw_payload']['omniauto_brain_result']
            assert 'policy_refs' not in n['brain_plan']
            assert all('policy_refs' not in h['raw_result'] for h in n['review_history'])
            assert n['reply_text']==text
            from apps.wechat_ai_customer_service.workflows.catalog_query import serialized_clearance_valid
            assert serialized_clearance_valid(n,require_current=True)
            from copy import deepcopy
            for field,value in [('verdict','block'),('status','error'),('semantic_errors',['错价']),('customer_visible_risk','high')]:
                changed=deepcopy(n)
                changed['review_history'][-1]['raw_result'][field]=value
                assert not serialized_clearance_valid(changed,require_current=True)
            changed=deepcopy(n);changed['review_history'][-1]['request']['draft_reply']='另一份回复'
            assert not serialized_clearance_valid(changed,require_current=True)
            changed=deepcopy(n);changed['review_history'][-1]['request']['authority_evidence_summary']={}
            assert not serialized_clearance_valid(changed,require_current=True)
            changed=deepcopy(n);changed['reply_authority_snapshot']['content']['formal_knowledge_sources']={}
            assert not serialized_clearance_valid(changed,require_current=True)
    else:
        _,_,bid=formal_worker.create()
        assert pipeline.generate(bid)['decision']=='retry_later'
        with SessionLocal() as db:assert not list(db.scalars(select(ReplyAction)))
