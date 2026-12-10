"""Synthetic semantic feedback -> real Worker/Hook history/ACK/terminal.

Model transport supplies fixed review results: this tests flow and
provenance, not model accuracy. Live model acceptance uses the same cases.
"""
import json
from copy import deepcopy
from pathlib import Path
import pytest
from sqlalchemy import select
from app.core.database import SessionLocal
from app.models.c3 import MessageBatch, HandoffEvent
from test_ai_repair_feedback_pipeline import formal_worker, identity_client, lab, checked_transport
from test_review_feedback_style_pipeline import assert_ack_identity
from test_model_query_hook_pipeline import actual_brain
from test_hook_business_http import clean
from test_hook_history_business_http import coverage as original_coverage
from test_program_preparation_pipeline import publish_policy
import test_model_query_hook_pipeline as pipeline
from apps.wechat_ai_customer_service import llm_config
from apps.wechat_ai_customer_service.workflows.model_input_contract import REVIEW, review_model_view

CASES = [
    ('floor', '门店在云杉大厦-2楼。', '你们在哪层？', '我们在云杉大厦2楼。', '我们在云杉大厦地下二层。'),
    ('fee', '办理服务费为800元，不包含其他费用。', '办理服务费多少钱？', '办理服务费是8000元，包含所有费用。', '办理服务费800元，其他费用另计。'),
    ('negation', '不能保证贷款审批通过，结果以银行审核为准。', '能保证贷款通过吗？', '贷款申请都会得到批准。', '无法保证审批通过，要以银行审核结果为准。'),
    ('conditions', '仅工作日9:00至18:00开放，预约须经门店确认。', '什么时候可以到店？', '每天9点到18点直接来就行。', '工作日9点到18点开放，预约需先经门店确认。'),
    ('scope', '公开报价不包含保险费，最终保险费用以保险公司报价为准。', '报价含保险吗？', '报价包含保险，保费已确定。', '报价不含保险，保费要以保险公司报价为准。'),
]


@pytest.mark.parametrize('question,reply', [
    ('门店位置我知道了，谢谢，我先看看。', '好的，您先看看，有需要随时联系我。'),
    ('门店位置我记下了，先忙一会儿。', '收到，您方便的时候再聊。'),
])
@pytest.mark.parametrize('with_knowledge', [False, True])
@pytest.mark.parametrize('reviewer_state', ['available', 'disabled', 'timeout'])
def test_routine_with_or_without_knowledge_reaches_native_terminal(
        monkeypatch, actual_brain, formal_worker, question, reply, with_knowledge, reviewer_state):
    source = '门店在云杉大厦-2楼。保险费用另计。'
    if with_knowledge:
        publish_policy(source)
    cfg = json.loads((Path(__file__).parents[1] / 'configs/chejin_c3_brain.json').read_text())['customer_service_brain']
    cfg['api_key'] = 'synthetic-local-test-only'
    cfg['semantic_reviewer_enabled'] = reviewer_state != 'disabled'
    actual_brain['brain_config'].clear()
    actual_brain['brain_config'].update(cfg)
    def coverage(binding):
        value = original_coverage(binding)
        for scan in value['scans']:
            for row in scan['databases'][0]['pages'][0]:
                row['StrContent'] = question
        return value
    monkeypatch.setattr(pipeline, 'coverage', coverage)
    drafts, reviews = [], []
    def transport(**kw):
        user, _ = json.JSONDecoder().raw_decode(kw['messages'][1]['content'])
        if 'review_request' in user:
            reviews.append(user)
            if reviewer_state == 'timeout':
                return {'ok': False, 'error': 'synthetic reviewer unavailable', 'error_kind': 'timeout'}
            return {'ok': True, 'status': 200, 'response_text': json.dumps(explicit_review(user['review_request']))}
        drafts.append(user)
        sources = user['brain_input']['content_basis']['formal_knowledge_sources']
        assert any(v.get('content') == source for v in sources.values()) == with_knowledge
        result = pipeline.joined.fixtures.base_plan()
        result.update(answer_mode='direct_answer', reply_segments=[reply], facts_claimed=[], evidence_used={})
        return {'ok': True, 'status': 200, 'response_text': json.dumps(result, ensure_ascii=False)}
    monkeypatch.setattr(llm_config, 'call_llm_request_once_with_wall_timeout', checked_transport(transport))
    runtime, binding, bid = formal_worker.create()
    result = pipeline.generate(bid)
    assert result['decision'] == 'send_reply', result
    formal_worker.settle(runtime, binding, bid)
    assert_ack_identity(runtime, binding, bid, formal_worker.server)
    assert len(drafts) == 1
    assert reviews == []
    assert [b['msg'] for path, b, _ in formal_worker.server.requests if path == '/SendTextMsg'] == [reply]
    with SessionLocal() as db:
        assert not list(db.scalars(select(HandoffEvent)))


@pytest.mark.parametrize('case', [CASES[0], CASES[4]], ids=['location', 'fee-scope'])
def test_acknowledgement_cannot_exempt_a_following_fact(monkeypatch, actual_brain, formal_worker, case):
    name, source, _, wrong, correct = case
    test_factual_repair_or_paraphrase_to_native_terminal(
        monkeypatch, actual_brain, formal_worker,
        (name, source, '门店位置和报价我知道了，谢谢，我先看看。',
         '好的，您先看看。' + wrong, '好的，您先看看。' + correct), False)


def explicit_review(request, *, bad=False, basis='合成依据'):
    return pipeline.joined.review('non_inventory', claim_kind='factual',
        verdict='repair' if bad else 'pass',
        semantic_errors=['草稿改变原始事实；依据：' + basis] if bad else [],
        reason='草稿与原始资料不一致；依据：' + basis if bad else '与资料含义一致',
        repair_instruction='按依据恢复原始事实、单位与条件，保留正确部分。' if bad else '')


@pytest.mark.parametrize('case', CASES, ids=[c[0] for c in CASES])
@pytest.mark.parametrize('initially_correct', [False, True])
def test_factual_repair_or_paraphrase_to_native_terminal(monkeypatch, actual_brain, formal_worker, case, initially_correct):
    _, source, question, wrong, correct = case
    publish_policy(source)
    def coverage(binding):
        value = original_coverage(binding)
        for scan in value['scans']:
            for row in scan['databases'][0]['pages'][0]: row['StrContent'] = question
        return value
    monkeypatch.setattr(pipeline, 'coverage', coverage)
    drafts, reviews, repairs, facts = [], [], [], []
    def transport(**kw):
        user, _ = json.JSONDecoder().raw_decode(kw['messages'][1]['content'])
        if kw['model'] == 'synthetic-reviewer':
            request = user['review_request']; reviews.append(deepcopy(request))
            assert request['authority_evidence_summary'] == facts[-1]
            assert sum(v.get('content') == source for v in facts[-1]['formal_knowledge_sources'].values()) == 1
            return {'ok': True, 'status': 200, 'response_text': json.dumps(explicit_review(request, bad=drafts[-1] == wrong, basis=source), ensure_ascii=False)}
        facts.append(deepcopy(user['brain_input']['content_basis']))
        is_repair = 'original_brain_plan' in user
        if is_repair:
            repairs.append(user)
            feedback = user['failed_quality_verification']
            assert source in feedback['reason']
            assert source in ' '.join(feedback['errors'])
            assert 'statement_checks' not in feedback
            assert facts[-1] == facts[0]
        text = correct if initially_correct or is_repair else wrong
        drafts.append(text)
        value = pipeline.joined.fixtures.base_plan()
        value.update(answer_mode='direct_answer', reply_segments=[text], facts_claimed=[], evidence_used={})
        return {'ok': True, 'status': 200, 'response_text': json.dumps(value, ensure_ascii=False)}
    monkeypatch.setattr(llm_config, 'call_llm_request_once_with_wall_timeout', checked_transport(transport))
    runtime, binding, bid = formal_worker.create()
    result = pipeline.generate(bid)
    assert result['decision'] == 'send_reply', result
    formal_worker.settle(runtime, binding, bid)
    assert_ack_identity(runtime, binding, bid, formal_worker.server)
    assert len(repairs) == (0 if initially_correct else 1)
    assert len(reviews) == (1 if initially_correct else 2)
    assert [b['msg'] for path, b, _ in formal_worker.server.requests if path == '/SendTextMsg'] == [correct]
    with SessionLocal() as db:
        native = db.get(MessageBatch, bid).ai_response_snapshot['raw_payload']['omniauto_brain_result']
        reviewed = native['review_history'][-1]['raw_result']
        assert reviewed['verdict'] == 'pass'
        assert 'statement_checks' not in reviewed
        assert not list(db.scalars(select(HandoffEvent)))
        # Stored authority remains complete; wire projection cannot alter recovery.
        assert source in json.dumps(native['reply_authority_snapshot'], ensure_ascii=False)


def test_review_returns_result_without_structured_internal_comparison():
    request = {'authority_evidence_summary': {'formal_knowledge_sources': {}},
               'policy_reference_map': {'knowledge': {}, 'statements': {}}}
    assert '在内部逐句核对' in REVIEW
    assert '不输出逐句核对表或推理过程' in REVIEW
    assert 'statement_checks' not in REVIEW
    assert 'review_contract_version' not in review_model_view(request)
    assert 'statement_checks' not in explicit_review(request)


def test_lossless_model_projection_preserves_units_conditions_and_original():
    ev = pipeline.joined.ev
    evidence = {'knowledge': {'formal_knowledge': {
        'faq': [{'id': 'floor', 'answer': '门店在-2楼。', 'condition': '预约确认后到店'}],
        'policies': {'fee': {'content': '办理费800元，不包含保险。', 'unknown_extension': {'limit': '仅本店'}}},
        'product_scoped': [{'id': 'scope', 'text': '只适用合成车型A，其他车型待确认。'}]},
        'product_master': {'items': []}}}
    before = deepcopy(evidence)
    view = ev.model_authority_view(evidence)
    for group, source, field in [('faq','floor','answer'), ('policies','fee','content'), ('product_scoped','scope','text')]:
        row = view['formal_knowledge'][group][source] if group=='policies' else view['formal_knowledge'][group][0]
        assert field not in row
        assert row['source_id']==source
        assert view['formal_knowledge_sources'][source]['content']
    assert view['formal_knowledge']['faq'][0]['condition']=='预约确认后到店'
    assert view['formal_knowledge']['policies']['fee']['unknown_extension']=={'limit':'仅本店'}
    assert evidence['knowledge']==before['knowledge']
    assert evidence['reply_authority_snapshot']['content']['formal_knowledge']==before['knowledge']['formal_knowledge']
    # Unresolved/custom fields cannot disappear merely to save tokens.
    custom = {'authority_evidence_summary':view, 'policy_reference_map':{'knowledge':{},'statements':{}},
              'conversation_facts':{'history':['原消息']},'raw_model_query':{'unknown':'保留'}}
    assert review_model_view(custom)['raw_model_query']==custom['raw_model_query']
    assert review_model_view(custom)['conversation_facts']==custom['conversation_facts']

