"""Approved content -> persisted C3 -> reconstructed Worker/history/ACK.

Model and Hook transports are synthetic; this does not test model accuracy or
Windows. Negative controls restore the old decision at its actual consumer.
"""
from copy import deepcopy
import json
import pytest
from sqlalchemy import select
from app.core.database import SessionLocal
from app.models.c3 import MessageBatch, ReplyAction
from test_unified_policy_fact_pipeline import actual_brain, formal_worker, identity_client, lab, clean
from test_program_preparation_pipeline import publish_policy, original_coverage
from test_review_feedback_style_pipeline import finish_failed, assert_ack_identity
from test_ai_repair_feedback_pipeline import checked_transport
import test_model_query_hook_pipeline as pipeline
from apps.wechat_ai_customer_service import llm_config
from apps.wechat_ai_customer_service.workflows import catalog_query as catalog
from apps.wechat_ai_customer_service.workflows import llm_reply_guard as guard
from apps.wechat_ai_customer_service.workflows.customer_service_brain_contract import brain_plan_to_guard_candidate

LOAN = '我们支持分期购车，正常利息三厘左右，具体根据征信审核。'
PRICE = LOAN + '价格不能锁定。'
APPOINTMENT = '目前没有约好到店时间，请不要直接过来。'
POLICY = '客户询问贷款或分期时，我们支持分期购车。正常情况利息在3厘左右，根据你的征信情况来。价格不承诺锁定。到店前必须确认时间和车源状态；未确认不能直接到店。'


def configure(monkeypatch, text, confidence=.9, mode='pass'):
    publish_policy(POLICY)
    def coverage(binding):
        value = original_coverage(binding)
        question = '现在能直接过去看车吗？' if '到店' in text or '过来' in text else '可以分期吗，价格能锁定吗？'
        for scan in value['scans']:
            for row in scan['databases'][0]['pages'][0]: row['StrContent'] = question
        return value
    monkeypatch.setattr(pipeline, 'coverage', coverage)
    monkeypatch.setattr(pipeline.native, 'coverage', coverage)
    wire = []
    def transport(**kw):
        wire.append(kw)
        if kw['model'] == 'synthetic-reviewer':
            request = json.loads(kw['messages'][1]['content'])['review_request']
            assert request['draft_reply'] == text
            assert request['policy_reference_map']['knowledge']
            assert '不能凭关键词或生成AI的confidence自评分判断错误' in kw['messages'][0]['content']
            assert '肯定或否定' in kw['messages'][0]['content']
            if mode == 'timeout':
                return {'ok': False, 'status': 0, 'error_kind': 'transport', 'error': 'synthetic_timeout', 'wall_timeout': True}
            value = pipeline.joined.review('non_inventory', verdict='block' if mode == 'block' else 'pass')
            value.pop('policy_refs', None)
            if mode in {'block', 'conflicting'}:
                value.update(semantic_errors=['正式资料未授权该承诺'], repair_instruction='删除无依据的肯定承诺')
        else:
            value = pipeline.joined.fixtures.base_plan()
            value.update(answer_mode='direct_answer', reply_segments=[text], facts_claimed=[], evidence_used={}, confidence=confidence)
        return {'ok': True, 'status': 200, 'response_text': json.dumps(value, ensure_ascii=False)}
    monkeypatch.setattr(llm_config, 'call_llm_request_once_with_wall_timeout', checked_transport(transport))
    return wire


@pytest.mark.parametrize('text,confidence', [
    (LOAN, 0), (LOAN, .1), (LOAN, .2), (LOAN, .9),
    (PRICE, 0), (PRICE, .9),
    (LOAN + '目前不提供保价。', .1),
    (APPOINTMENT, 0), (APPOINTMENT, .9),
    ('到店时间还没有安排，请勿直接过来。', .1),
])
def test_valid_review_survives_score_and_reload(monkeypatch, actual_brain, formal_worker, text, confidence):
    wire = configure(monkeypatch, text, confidence)
    runtime, binding, bid = formal_worker.create()
    assert pipeline.generate(bid)['decision'] == 'send_reply'
    assert len(wire) == 2  # One generation, one necessary review; no repairs.
    with SessionLocal() as db:
        n = deepcopy(db.get(MessageBatch, bid).ai_response_snapshot['raw_payload']['omniauto_brain_result'])
    n = json.loads(json.dumps(n))  # Consume actual saved producer output.
    assert catalog.serialized_clearance_valid(n, require_current=True)
    assessment = n['_catalog_clearance']['guard']['generation_assessment']
    assert assessment['confidence'] == confidence and assessment['min_confidence'] == .2
    assert assessment['basis'] == 'bound_semantic_approval'
    evidence = n['brain_input']['evidence']
    # The final result carries the proof/history too; use the persisted full
    # evidence rather than synthesizing a clearance or approving a candidate.
    assert catalog.prepared_semantic_approval_matches(text, n['brain_plan'], evidence)
    result = guard.guard_synthesized_reply(candidate=brain_plan_to_guard_candidate(n['brain_plan']),
        evidence_pack=evidence, settings={'min_confidence': .2}, reviewed_plan=n['brain_plan'])
    assert result['allowed']
    # A stale/contradictory review cannot supply a score or semantic exemption.
    for change in ['reply', 'request', 'review', 'plan', 'authority', 'program']:
        e = deepcopy(evidence); plan = deepcopy(n['brain_plan']); body = text
        if change == 'reply': body += '已锁价。'
        elif change == 'request': e['review_history'][-1]['request']['draft_reply'] = '另一稿'
        elif change == 'review': e['review_history'][-1]['raw_result']['semantic_errors'] = ['仍有错误']
        elif change == 'plan': plan['confidence'] = .33
        elif change == 'authority': e['policy_reference_map']['knowledge'] = {}
        else: e['_catalog_clearance']['method'] = 'program'
        assert not catalog.prepared_semantic_approval_matches(body, plan, e), change
    # Coordinator reconstruction, not an OS process restart.
    runtime = type(runtime)(runtime.client, runtime.credentials, runtime.gateway, runtime.prepared, runtime.private_root)
    formal_worker.settle(runtime, binding, bid)
    assert_ack_identity(runtime, binding, bid, formal_worker.server)


@pytest.mark.parametrize('text,confidence,mode', [
    (LOAN, .1, 'old_gate'), (PRICE, .9, 'old_gate'),
    (LOAN + '价格已经锁定。', .1, 'block'),
    ('已经约好了，您直接过来就行。', .1, 'block'),
    (PRICE, .1, 'conflicting'), (PRICE, .1, 'timeout'),
    # Interest-rate interpretation is owned by the reviewer, not the vehicle
    # price parser. Mechanical wrong-price coverage lives in preparation tests.
    ('我们支持分期，正常利息9厘左右，根据征信审核。', .1, 'block'),
    ('我们支持分期，正常利息九厘左右，根据征信审核。', .1, 'block'),
])
def test_failed_or_old_decision_closes_without_sending(monkeypatch, actual_brain, formal_worker, text, confidence, mode):
    wire = configure(monkeypatch, text, confidence, mode)
    if mode == 'old_gate':
        # Restore the old lack of semantic exemption at the live Guard entry.
        monkeypatch.setattr(catalog, 'prepared_semantic_approval_matches', lambda *a: False)
    runtime, binding, bid = formal_worker.create()
    assert pipeline.generate(bid)['decision'] == 'retry_later'
    finish_failed(runtime, binding, bid)
    assert not [r for r in formal_worker.server.requests if r[0] == '/SendTextMsg']
    if mode != 'pass': assert any(w['model'] == 'synthetic-reviewer' for w in wire)
    with SessionLocal() as db:
        assert not list(db.scalars(select(ReplyAction).where(ReplyAction.batch_id == bid)))


def test_unreviewed_low_score_keeps_original_rule():
    candidate = {'reply': '请问您的购车预算大概是多少？', 'confidence': .1, 'recommended_action': 'send_reply',
                 'can_answer': True, 'needs_handoff': False, 'used_evidence': ['conversation:current_message']}
    assert guard.evaluate_content_rules(candidate=candidate, evidence_pack={}, settings={'min_confidence': .2})['reason'] == 'confidence_below_threshold'
