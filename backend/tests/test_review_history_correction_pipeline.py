"""Historical review corrections use reason, never current repair instructions.

Synthetic provider and physical Hook; actual prompt, Brain, C3, Worker and ACK.
"""
from copy import deepcopy
import json
import pytest
from sqlalchemy import select
from app.core.database import SessionLocal
from app.models.c3 import MessageBatch, ReplyAction
from test_review_feedback_style_pipeline import (
    actual_brain, formal_worker, identity_client, lab, clean,
    checked_transport, finish_failed, assert_ack_identity,
)
from test_program_preparation_pipeline import configure
import test_model_query_hook_pipeline as pipeline
from apps.wechat_ai_customer_service import llm_config

EXPLANATION = '完整资料证明当前车价正确，上一轮要求删除推荐的意见有误；当前回复可以发送。'


@pytest.mark.parametrize('mode', ['reason_only', 'with_style_warning', 'current_error', 'conflicting_pass'])
def test_history_correction_and_current_errors_have_distinct_contracts(monkeypatch, actual_brain, formal_worker, mode):
    state = actual_brain
    configure(monkeypatch, state, 'M02', 'normal')
    original = llm_config.call_llm_request_once_with_wall_timeout
    reviews = []
    def transport(**kw):
        if kw['model'] == 'synthetic-reviewer':
            state['wire'].append(kw)
            system = kw['messages'][0]['content']
            # Current compact prompt expresses the same contract; the old
            # literal wording was already absent before this fix. Behavioral
            # repair/pass/conflict and physical-send assertions below stay intact.
            assert '纠正旧审核误判可在reason解释' in system
            assert '当前稿合格即pass' in system
            assert '错误列表与repair_instruction为空' in system
            assert '应在reason和repair_instruction明确解释纠正依据' not in system
            assert '另须显式返回policy_refs' not in system
            request = json.loads(kw['messages'][1]['content'])['review_request']
            raw = pipeline.joined.review('vehicle_facts', reason=EXPLANATION)
            raw.pop('policy_refs')
            if not reviews:
                raw.update(verdict='repair', semantic_errors=['上轮合成误判：请删除具体推荐'],
                           repair_instruction='请删除具体推荐。', reason='合成旧意见，下一轮依据完整资料纠正。')
            else:
                assert request['previous_reviews'][0]['semantic_errors'] == ['上轮合成误判：请删除具体推荐']
                if mode == 'with_style_warning':
                    raw['warnings'] = ['表达可以更热情，这是可选建议。']
                elif mode == 'current_error':
                    raw.update(verdict='repair', semantic_errors=['当前稿存在需要修改的问题'],
                               repair_instruction='请根据当前资料纠正本稿错误。')
                elif mode == 'conflicting_pass':
                    raw['repair_instruction'] = '当前报价错误，必须修改后才能发送。'
            reviews.append(deepcopy(raw))
            return {'ok': True, 'status': 200, 'response_text': json.dumps(raw, ensure_ascii=False)}
        response = original(**kw)
        value = json.loads(response['response_text'])
        if 'reply_segments' in value:
            price = state['receipt']['recommendations'][0]['price']
            value['reply_segments'].append(f'大约{round(float(price))}万上下。')
            response['response_text'] = json.dumps(value, ensure_ascii=False)
        return response
    monkeypatch.setattr(llm_config, 'call_llm_request_once_with_wall_timeout', checked_transport(transport))
    runtime, binding, bid = formal_worker.create()
    result = pipeline.generate(bid)
    if mode in {'reason_only', 'with_style_warning'}:
        assert result['decision'] == 'send_reply', result
        formal_worker.settle(runtime, binding, bid)
        assert_ack_identity(runtime, binding, bid, formal_worker.server)
        assert len(state['wire']) == 4 and len(reviews) == 2
        with SessionLocal() as db:
            native = db.get(MessageBatch, bid).ai_response_snapshot['raw_payload']['omniauto_brain_result']
            history = native['review_history']
            assert len(history) == 2
            assert history[0]['raw_result']['verdict'] == 'repair'
            assert history[-1]['raw_result']['reason'] == EXPLANATION
            assert history[-1]['raw_result']['repair_instruction'] == ''
            assert all('policy_refs' not in entry['raw_result'] for entry in history)
            assert native['_catalog_clearance']['version'] == 3
    else:
        assert result['decision'] == 'retry_later', result
        finish_failed(runtime, binding, bid)
        with SessionLocal() as db:
            assert not list(db.scalars(select(ReplyAction).where(ReplyAction.batch_id == bid)))
        assert not [r for r in formal_worker.server.requests if r[0] == '/SendTextMsg']
