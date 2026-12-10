"""Actual review -> provider JSON -> C3 -> Worker/history/ACK; synthetic IO only."""
import json
from copy import deepcopy
import pytest
from app.core.database import SessionLocal
from app.models.c3 import MessageBatch
from test_review_feedback_style_pipeline import (
    actual_brain, formal_worker, identity_client, lab, clean,
    assert_ack_identity, finish_failed, checked_transport,
)
from test_program_preparation_pipeline import configure
import test_model_query_hook_pipeline as pipeline
from apps.wechat_ai_customer_service import llm_config
from apps.wechat_ai_customer_service.workflows.catalog_query import serialized_clearance_valid


@pytest.mark.parametrize('mode', ['query_summary', 'omitted_kind', 'uncertain_kind',
                                 'low_confidence', 'risk_tag', 'high_intent_tag', 'followup_wording',
                                 'rejected', 'contradictory'])
def test_one_bound_content_decision_reaches_terminal(monkeypatch, actual_brain, formal_worker, mode):
    state = actual_brain
    configure(monkeypatch, state, 'M02', 'normal')
    original = llm_config.call_llm_request_once_with_wall_timeout
    def transport(**kw):
        response = original(**kw)
        value = json.loads(response['response_text'])
        if kw['model'] == 'synthetic-reviewer':
            value['catalog_claim_kind'] = 'query_summary' if mode == 'query_summary' else 'vehicle_facts'
            if mode == 'omitted_kind': value.pop('catalog_claim_kind')
            if mode == 'uncertain_kind': value['catalog_claim_kind'] = 'uncertain'
            if mode == 'rejected':
                value.update(verdict='repair', semantic_errors=['合成当前错误'], repair_instruction='纠正本稿错误。')
            if mode == 'contradictory':
                value['semantic_errors'] = ['当前报价错误']
        elif 'reply_segments' in value:
            price = state['receipt']['recommendations'][0]['price']
            value['reply_segments'].append(f'大约{round(float(price))}万上下。')
            if mode == 'low_confidence': value['confidence'] = .1
            if mode == 'high_intent_tag': value['risk']['risk_tags'] = ['customer_high_intent']
            if mode == 'risk_tag': value['risk']['risk_tags'] = ['policy_violation']
            if mode == 'followup_wording': value['reply_segments'].append('我帮您问一下门店核实车况，具体以实车为准。')
        response['response_text'] = json.dumps(value, ensure_ascii=False)
        return response
    monkeypatch.setattr(llm_config, 'call_llm_request_once_with_wall_timeout', checked_transport(transport))
    runtime, binding, bid = formal_worker.create()
    result = pipeline.generate(bid)
    if mode in {'rejected', 'contradictory'}:
        assert result['decision'] == 'retry_later', result
        finish_failed(runtime, binding, bid)
        assert not [r for r in formal_worker.server.requests if r[0] == '/SendTextMsg']
        return
    assert result['decision'] == 'send_reply', result
    with SessionLocal() as db:
        native = deepcopy(db.get(MessageBatch, bid).ai_response_snapshot['raw_payload']['omniauto_brain_result'])
    assert len(native['review_history']) == 1
    assert native['guard']['reason'] == 'bound_semantic_review_passed'
    assert serialized_clearance_valid(json.loads(json.dumps(native)), require_current=True)
    assert len(state['wire']) == 2  # No extra rewrite/review for labels or author metadata.
    for damage in ['body', 'authority', 'review']:
        altered = deepcopy(native)
        if damage == 'body': altered['reply_text'] += '改变了正文'
        if damage == 'authority': altered['reply_authority_snapshot']['sha256'] = 'changed'
        if damage == 'review': altered['review_history'][-1]['raw_result']['verdict'] = 'block'
        assert not serialized_clearance_valid(altered, require_current=True)
    formal_worker.settle(runtime, binding, bid)  # Re-entry also proves no duplicate send.
    assert_ack_identity(runtime, binding, bid, formal_worker.server)
