"""Prepared model projections only; no live model, no business state changes."""
from copy import deepcopy
import json

import pytest
import test_catalog_brain_joined
from test_program_catalog_preparation import prepared
from apps.wechat_ai_customer_service.workflows import customer_service_brain as brain
from apps.wechat_ai_customer_service.workflows import customer_service_quality_reviewer as reviewer
from apps.wechat_ai_customer_service.workflows.reply_evidence_builder import reply_authority_snapshot
from apps.wechat_ai_customer_service.workflows.model_input_contract import (
    brain_model_view, feedback_model_view, review_model_view,
)


@pytest.mark.parametrize('profile', ['', 'lean', 'routine_product_fast', 'low_authority_fast'])
def test_generation_repair_keep_old_constraints_current_turn_and_custom_guidance(profile):
    history = '客户：总价4万元，首付1万元，不要黑色。\n客服：贷款须银行审核。'
    pack, _, inp, _ = prepared('白色，预算不变。', history=[history])
    inp['conversation'] = {'history_text': history, 'summary': history,
                           'current_batch_text': history, 'history_authority': brain.CHEJIN_HISTORY_AUTHORITY,
                           'context': {'earlier_budget': 4, 'down_payment': 1, 'must_not': '黑色'}}
    custom = brain.build_brain_runtime_principles(settings={})
    custom['reply_style'] = ['仅在客户问路线时提示地铁出口。', '保留负二楼，不是二楼。']
    inp['runtime'] = {'runtime_principles': custom}
    reply_authority_snapshot(pack)  # normal freeze precedes model projection
    before = deepcopy(inp)
    projections = [brain.build_brain_prompt_pack(settings={'prompt_profile': profile}, brain_input=inp),
                   brain.build_brain_repair_prompt_pack(settings={'prompt_profile': profile}, brain_input=inp,
                                                       plan={}, quality={})]
    for prompt in projections:
        view = prompt['user']['brain_input']
        conversation = view['conversation']
        assert conversation['history_text'] == conversation['current_batch_text'] == history
        assert conversation['input_reuse'] == {'summary': 'history_text'}
        assert 'summary' not in conversation
        assert conversation['context'] == before['conversation']['context']
        assert view['catalog_protocol']['sources']  # source identities not merged
        # Fast mode already omits custom styles before this projection; other
        # profiles must keep them, rather than treating all runtime prose as default.
        if profile != 'routine_product_fast':
            assert view['runtime_principles']['reply_style'] == custom['reply_style']
        assert 'hard_opt_out' in prompt['response_schema']
        assert 'source_message_key/customer_text' in prompt['response_schema']
        assert 'reply_segments=[]' in prompt['response_schema']
    assert inp == before


@pytest.mark.parametrize('summary', ['客户：预算4万元。', '客服：预算4万元。', '客户：预算不是4万元。'])
def test_partial_overlap_different_speaker_and_negation_remain(summary):
    payload = {'conversation': {'summary': summary, 'history_text': '客户：预算4万元。\n客户：首付1万元。'},
               'runtime_principles': {}, 'reading_guide': {}}
    assert brain_model_view(payload, default_principles={})['conversation'] == payload['conversation']


def test_auxiliary_and_unknown_runtime_conditions_remain_without_collection_counts():
    payload = {'conversation': {}, 'runtime_principles': {'reply_style': ['保持条件。', '保持条件。'],
                                                        'custom_limit': '仅预约确认后', 'enabled': False},
               'reading_guide': {}, 'auxiliary': {
                   'ai_experience_pool': {'excluded_hit_count': 5, 'reference_hit_count': 2,
                                          'reference_ids': ['e1'], 'hits': [{'id':'e1','text':'先承接等待'}],
                                          'can_authorize_reply_content': False},
                   'common_sense': {'guidance_points': ['不保证审批', '不保证审批', '报价不含保险']},
                   'style_context': [{'id':'s1','text':'保持完整'}, {'id':'s2','text':'保持完整'}],
                   'rag': {'hits': [{'id':'k1','text':'负二楼','condition':'预约确认'}]}}}
    before = deepcopy(payload)
    view = brain_model_view(payload, default_principles={'reply_style':['默认指引']})
    assert view['runtime_principles'] == {'reply_style':['保持条件。'], 'custom_limit':'仅预约确认后', 'enabled':False}
    for key in ('style_context', 'rag'):
        assert view['auxiliary'][key] == payload['auxiliary'][key]
    assert view['auxiliary']['ai_experience_pool']['hits'] == payload['auxiliary']['ai_experience_pool']['hits']
    assert view['auxiliary']['ai_experience_pool']['can_authorize_reply_content'] is False
    assert view['auxiliary']['common_sense']['guidance_points'] == ['不保证审批','报价不含保险']
    assert payload == before


def test_review_keeps_one_complete_current_draft_and_separate_review_rounds():
    pack, _, inp, _ = prepared('在哪里？')
    inp['conversation'] = {'history_text': '客户：门店在哪？', 'summary': '客户：门店在哪？'}
    plan = {'reply_segments':['门店在负二楼。','周一到周五，预约需确认。']}
    request = reviewer.build_quality_review_request(settings={}, brain_input=inp, evidence_pack=pack,
                                                    plan=plan, deterministic_quality={})
    reason = '原始资料：负二楼，预约须确认；原稿写成二楼。' * 50
    request['previous_reviews'] = [
        {'draft_segments': plan['reply_segments'], 'verdict':'repair', 'semantic_errors':[reason, reason],
         'reason':reason, 'repair_instruction':'楼层改为负二楼'},
        {'draft_segments':['无须预约，直接到二楼。'], 'verdict':'repair', 'semantic_errors':['预约不可省略'],
         'reason':'第二轮新增预约错误', 'repair_instruction':'保留楼层和预约条件'},
    ]
    before = deepcopy(request)
    view = review_model_view(request)
    assert view['draft_reply'] == '\n'.join(plan['reply_segments'])
    assert 'statements' not in view['policy_reference_map']
    assert view['input_reuse'] == {'conversation_summary':'recent_context'}
    first, second = view['previous_reviews']
    assert first['draft_is_current'] is True and 'draft_segments' not in first
    assert first['reason'] == reason and first['semantic_errors'] == [reason]
    assert second == request['previous_reviews'][1]
    assert request == before
    assert len(json.dumps(view,ensure_ascii=False)) < len(json.dumps(request,ensure_ascii=False))
    # Incomplete body: cannot discard the only full text in the statement map.
    request['draft_reply'] = '门店在负二楼。'
    assert review_model_view(request)['policy_reference_map']['statements'] == request['policy_reference_map']['statements']


def test_error_dedup_does_not_merge_categories_or_cut_long_feedback():
    reason = '预算4万元不是首付4万元，不能保证审批。' * 200
    payload = {'errors':[reason,reason], 'hard_boundary_concerns':[reason], 'warnings':['语气建议'],
               'reason':reason, 'repair_instruction':'纠正总价和首付，不保证审批。',
               'validation_details':{'field':'budget','actual':{'value':4,'unit':'万元'}}}
    before = deepcopy(payload)
    result = feedback_model_view(payload)
    assert result['errors'] == result['hard_boundary_concerns'] == [reason]
    assert result['reason'] == reason
    assert result['repair_instruction'] == payload['repair_instruction']
    assert result['validation_details'] == payload['validation_details']
    assert payload == before


def test_prepared_output_field_contract_unchanged_and_legacy_untouched():
    pack, _, _, _ = prepared()
    old = brain.BRAIN_RESPONSE_SCHEMA_PROMPT.replace(
        'evidence_used(obj keys:product_ids/formal_knowledge_ids/conversation_fact_ids/common_sense_topics/style_ids/rag_ids), '
        'facts_claimed(list of {fact_type,value,source_level,source_id}), ', '')
    schema = brain.draft_response_schema(pack)
    assert schema.startswith(old.split('所有字段尽量短；',1)[0])
    assert brain.draft_response_schema({}) == brain.BRAIN_RESPONSE_SCHEMA_PROMPT
    assert len(schema) < len(old)


@pytest.mark.parametrize('mode,amount', [('upper', {'value':4}), ('range', {'lower':3,'upper':5})])
def test_understanding_budget_examples_follow_the_actual_query_contract(mode, amount):
    from apps.wechat_ai_customer_service.workflows import catalog_query as cq
    from apps.wechat_ai_customer_service.workflows.model_input_contract import UNDERSTANDING
    from test_catalog_query import evidence
    budget={'state':'specified','mode':mode,**amount,'source_ids':['消息ID']}
    encoded=json.dumps(budget,ensure_ascii=False,separators=(',',':'))
    assert encoded in UNDERSTANDING
    payload=deepcopy(cq.V2_QUERY_EXAMPLE['catalog_query'])
    payload['budget']=json.loads(encoded.replace('消息ID','m1'))
    payload['source_ids']=['m1']
    source=evidence('总价不超过4万' if mode=='upper' else '总价3到5万')
    normalized=cq.normalize_model_query(payload,cq.message_sources(source),contract=cq.MODEL_QUERY_CONTRACT,current_ids=['m1'])
    assert normalized['budget']['mode']==mode
    for key,value in amount.items():assert normalized['budget'][key]==value
