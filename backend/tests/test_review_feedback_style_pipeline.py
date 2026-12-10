"""Reviewer feedback -> actual model HTTP -> formal Worker/history/ACK.

Model responses and Hook transport are synthetic. Coordinator reconstruction
below tests durable records, not a Windows or process-restart acceptance.
"""
from copy import deepcopy
from datetime import timezone
import hashlib
import json
import sqlite3
import time

import pytest
from sqlalchemy import select

from app.core.config import get_settings
from app.core.database import SessionLocal
from app.models.c3 import HandoffEvent, MessageBatch, ReplyAction, SentAck
from app.models.task import Task
from app.models.wechat import MessageEvent
from app.models.worker import Worker
from app.services import ai_adapter
import test_model_query_hook_pipeline as pipeline
from test_ai_repair_feedback_pipeline import actual_brain, formal_worker, identity_client, lab, clean, checked_transport
from test_program_preparation_pipeline import configure
from apps.wechat_ai_customer_service import llm_config
from apps.wechat_ai_customer_service.workflows import customer_service_brain as brain

reviewer = pipeline.reviewer
TAIL = '真正应改的点：客户已经明确5—8万元并要具体车源，必须给本轮候选的车名和报价，不能再次泛问偏好。'
REASON = '本轮材料包含客户原话、已核实条件和可推荐车辆。' * 18 + TAIL


def finish_failed(runtime, binding, bid):
    with SessionLocal() as db:
        batch = db.get(MessageBatch, bid)
        due = batch.generated_at.replace(tzinfo=timezone.utc).timestamp() + get_settings().c3_batch_retry_delay_seconds
    time.sleep(max(0, due - time.time()) + .03)
    runtime.reply_once(binding, runtime.batch_view(bid))
    reopened = type(runtime)(runtime.client, runtime.credentials, runtime.gateway, runtime.prepared, runtime.private_root)
    for _ in range(2):
        reopened.reply_once(binding, reopened.batch_view(bid))
    with SessionLocal() as db:
        batch = db.get(MessageBatch, bid)
        assert not batch.active
        assert batch.generation_attempt_count <= get_settings().c3_batch_recovery_max_attempts
        assert len(list(db.scalars(select(HandoffEvent).where(HandoffEvent.batch_id == bid)))) == 1
        assert not list(db.scalars(select(ReplyAction).where(ReplyAction.batch_id == bid)))
        assert db.get(Worker, runtime.credentials.worker_id).run_status == 'running'
        assert not runtime.active_flow_id and not reopened.active_flow_id
        return deepcopy(batch.ai_response_snapshot)


def assert_ack_identity(runtime, binding, bid, server):
    physical = [body for path, body, _ in server.requests if path == '/SendTextMsg']
    with SessionLocal() as db:
        actions = list(db.scalars(select(ReplyAction).where(ReplyAction.batch_id == bid)))
        assert len(actions) == len(physical) == 1
        action = actions[0]
        acks = list(db.scalars(select(SentAck).where(SentAck.reply_action_id == action.id)))
        assert len(acks) == 1
        ack = acks[0]
        task = db.get(Task, ack.task_id)
        assert task.id == action.claimed_task_id and task.reply_action_id == action.id
        assert task.status == 'completed' and action.status == ack.send_result == 'sent'
        assert ack.reply_text_hash == action.reply_text_hash
        evidence = ack.evidence
        assert evidence['native_msg_id'] and evidence['candidate_count'] == 1
        events = list(db.scalars(select(MessageEvent).where(MessageEvent.conversation_id == binding['conversation_id'], MessageEvent.sender_role == 'self')))
        matched = [e for e in events if e.raw_payload.get('native_msg_id') == evidence['native_msg_id']]
        assert len(matched) == 1
        assert matched[0].content == action.reply_text == physical[0]['msg']
        assert matched[0].raw_payload['ai_reply_action_id'] == action.id
        settlement = action.ai_payload['native_send_settlement']['result']
        assert settlement['native_msg_id'] == evidence['native_msg_id']
        assert not settlement['automatic_resend_allowed']
        journals = list((runtime.private_root / 'sends').glob('**/intent.json'))
        assert len(journals) == 1
        assert hashlib.sha256(journals[0].read_bytes()).hexdigest() == evidence['journal_sha256']
        intent = json.loads(journals[0].read_text())
        assert intent['reply_action_id'] == action.id and intent['task_id'] == task.id
        assert .5 <= intent['delay_seconds'] <= 3
        return {'batch_id': bid, 'action_id': action.id, 'task_id': task.id,
                'native_msg_id': evidence['native_msg_id'],
                'reply_text_hash': action.reply_text_hash,
                'journal_sha256': evidence['journal_sha256']}


@pytest.mark.parametrize('mode', ['intact', 'old_cut', 'durable_retry', 'multiple', 'overflow'])
def test_current_review_reaches_wire_and_terminal(monkeypatch, formal_worker, actual_brain, mode):
    state = actual_brain
    configure(monkeypatch, state, 'M02', 'normal')
    original = llm_config.call_llm_request_once_with_wall_timeout
    reason = REASON if mode != 'overflow' else REASON + '长说明' * 3000
    errors = ['回答不完整'] if mode != 'multiple' else ['缺少车名\n需列出具体车源', '缺少报价\n需使用当前价格']
    instruction = '请依据具体原因修正。' if mode != 'multiple' else '先核对车名。\n再核对报价。' * 50
    seen = []
    if mode == 'old_cut':
        normalize = reviewer.normalize_quality_review_result
        def truncated(value):
            result = normalize(value)
            result['reason'] = result.get('reason', '')[:300]
            return result
        monkeypatch.setattr(reviewer, 'normalize_quality_review_result', truncated)

    def transport(**kw):
        if kw['model'] == 'synthetic-reviewer':
            state['wire'].append(kw)
            request = json.loads(kw['messages'][1]['content'])['review_request']
            assert request['authority_evidence_summary'] == state['authority_blocks'][-1]
            value = pipeline.joined.review('vehicle_facts', verdict='repair', semantic_errors=errors,
                repair_instruction=instruction, reason=reason)
            return {'ok': True, 'status': 200, 'response_text': json.dumps(value, ensure_ascii=False)}
        result = original(**kw)
        user, _ = json.JSONDecoder().raw_decode(kw['messages'][1]['content'])
        feedback = user.get('failed_quality_verification', {})
        is_repair = 'original_brain_plan' in user
        retry = user['brain_input']['current_message'].get('retry_instruction', '')
        if is_repair:
            seen.append(deepcopy(user))
            assert feedback['errors'] == errors + ['answer_incomplete']
            assert user['repair_instruction'] == instruction
            assert feedback['reason'] == (reason[:300] if mode == 'old_cut' else reason)
            assert user['brain_input']['content_basis'] == state['authority_blocks'][0]
            assert 'review_history' not in user['brain_input']
        correct = TAIL in feedback.get('reason', '') or TAIL in retry
        if mode == 'durable_retry' and len(state['invocations']) == 1:
            correct = False
        if not correct:
            value = json.loads(result['response_text'])
            value['reply_segments'] = ['有合适的车，您更喜欢什么类型呢？']
            result['response_text'] = json.dumps(value, ensure_ascii=False)
        return result

    monkeypatch.setattr(llm_config, 'call_llm_request_once_with_wall_timeout', checked_transport(transport))
    runtime, binding, bid = formal_worker.create()
    result = pipeline.generate(bid)
    if mode == 'durable_retry':
        assert result['decision'] == 'retry_later', result
        with SessionLocal() as db:
            first_snapshot = deepcopy(db.get(MessageBatch, bid).ai_response_snapshot)
            due = db.get(MessageBatch, bid).generated_at.replace(tzinfo=timezone.utc).timestamp() + get_settings().c3_batch_retry_delay_seconds
        time.sleep(max(0, due - time.time()) + .03)
        runtime = type(runtime)(runtime.client, runtime.credentials, runtime.gateway, runtime.prepared, runtime.private_root)
        runtime.batch_view(bid)
        assert TAIL in state['invocations'][1]['target_state']['brain_retry_instruction']
        assert first_snapshot['raw_payload']['omniauto_brain_result']['review_history']
        formal_worker.settle(runtime, binding, bid)
        assert_ack_identity(runtime, binding, bid, formal_worker.server)
    elif mode in {'old_cut', 'overflow'}:
        assert result['decision'] == ('handoff' if mode == 'overflow' else 'retry_later'), result
        snapshot = finish_failed(runtime, binding, bid)
        if mode == 'overflow':
            assert len(state['wire']) == 2 and not seen
            native = snapshot['raw_payload']['omniauto_brain_result']
            failure = native['quality_repair']
            assert failure['error'] == 'review_feedback_capacity_exceeded'
            assert failure['feedback_chars'] > failure['feedback_limit'] == 8192
            assert failure['feedback_fields']['reason'] == len(reason)
            assert native['review_history'][0]['raw_result']['reason'] == reason
            assert native['model_response_history'][-1]['response']['error_kind'] == 'input_capacity_exceeded'
    else:
        assert result['decision'] == 'send_reply', result
        formal_worker.settle(runtime, binding, bid)
        assert_ack_identity(runtime, binding, bid, formal_worker.server)
        assert len(state['wire']) == 3 and len(seen) == 1
        with SessionLocal() as db:
            native = db.get(MessageBatch, bid).ai_response_snapshot['raw_payload']['omniauto_brain_result']
            assert native['review_history'][0]['raw_result']['reason'] == reason
            assert native['model_response_history'][-1]['request']['messages'][1]['content'].find(TAIL) >= 0
            assert not list(db.scalars(select(HandoffEvent)))


@pytest.mark.parametrize('mode', ['style', 'none', 'old_style', 'mixed', 'unavailable', 'conflict'])
def test_advice_is_not_clearance_and_valid_reply_still_sends(monkeypatch, formal_worker, actual_brain, mode):
    state = actual_brain
    original = llm_config.call_llm_request_once_with_wall_timeout
    repairs = []
    def transport(**kw):
        if kw['model'] == 'synthetic-reviewer':
            state['wire'].append(kw)
            assert '只写warnings' in kw['messages'][0]['content']
            if mode == 'unavailable':
                return {'ok': False, 'status': 0, 'error_kind': 'transport', 'error': 'synthetic_timeout', 'wall_timeout': True}
            value = pipeline.joined.review('vehicle_facts', warnings=[] if mode == 'none' else ['建议更热情一些。'], reason='已核对车辆报价、含义及当前问题。')
            if mode in {'old_style', 'mixed'}:
                value.update(verdict='repair', semantic_errors=['语气生硬'] if mode == 'old_style' else ['漏答条件\n遗漏客户问题'],
                    hard_boundary_concerns=[] if mode == 'old_style' else ['未获授权的政策承诺'], repair_instruction='按错误逐项修正。')
            if mode == 'conflict':
                value['semantic_errors'] = ['车价不符']
            return {'ok': True, 'status': 200, 'response_text': json.dumps(value, ensure_ascii=False)}
        result = original(**kw)
        value = json.loads(result['response_text'])
        if 'reply_segments' in value:
            price = state['receipt']['recommendations'][0]['price']
            value['reply_segments'].append(f'大约{round(float(price))}万上下。')
            user, _ = json.JSONDecoder().raw_decode(kw['messages'][1]['content'])
            if 'original_brain_plan' in user:
                repairs.append(user['failed_quality_verification'])
            result['response_text'] = json.dumps(value, ensure_ascii=False)
        return result
    monkeypatch.setattr(llm_config, 'call_llm_request_once_with_wall_timeout', checked_transport(transport))
    runtime, binding, bid = formal_worker.create()
    result = pipeline.generate(bid)
    if mode in {'none', 'style'}:
        assert result['decision'] == 'send_reply', result
        formal_worker.settle(runtime, binding, bid)
        # Query + draft + the one necessary review; advice adds no repair call.
        assert not repairs and state['query_calls'] == 1
        assert [r['model'] for r in state['wire']] == [
            'synthetic-brain', 'synthetic-brain', 'synthetic-reviewer']
        with SessionLocal() as db:
            native = db.get(MessageBatch, bid).ai_response_snapshot['raw_payload']['omniauto_brain_result']
            review = native[native['last_semantic_review_stage']]
            assert review['warnings'] == ([] if mode == 'none' else ['建议更热情一些。'])
            assert not list(db.scalars(select(HandoffEvent)))
    else:
        assert result['decision'] == 'retry_later', result
        finish_failed(runtime, binding, bid)
        if mode == 'mixed':
            assert repairs and all('漏答条件\n遗漏客户问题' in r['errors'] and 'hard_boundary_concern:未获授权的政策承诺' in r['errors'] for r in repairs)
        if mode in {'unavailable', 'conflict'}:
            assert not repairs


@pytest.mark.parametrize('profile', ['default', 'lean', 'routine_product_fast', 'low_authority_fast'])
@pytest.mark.parametrize('extra', [0, 1])
def test_review_feedback_capacity_uses_complete_fields(monkeypatch, profile, extra):
    errors = ['车名不完整\n应核对来源', '报价不完整']
    instruction = '保留所有条件\n逐项修复。'
    reason = '甲' * (8192 - sum(map(len, errors)) - len(instruction) - len(TAIL) + extra) + TAIL
    quality = reviewer.semantic_review_to_quality(reviewer.normalize_quality_review_result(pipeline.joined.review('vehicle_facts',
        verdict='repair', semantic_errors=errors, repair_instruction=instruction, reason=reason)))
    current = brain.build_brain_input(settings={}, target_name='合成客户', target_state={}, batch=[], combined='查车', raw_capture={}, evidence_pack={})
    settings = {'prompt_profile': profile} if profile not in {'default', 'lean'} else {'lean_prompt_threshold_chars': 1 if profile == 'lean' else 0}
    monkeypatch.setattr(brain, 'resolve_effective_llm_provider', lambda *a, **k: 'synthetic')
    monkeypatch.setattr(brain, 'resolve_llm_api_key', lambda **k: 'test-only')
    monkeypatch.setattr(brain, 'resolve_llm_tier_model', lambda **k: 'synthetic')
    monkeypatch.setattr(brain, 'resolve_llm_base_url', lambda **k: 'http://127.0.0.1')
    calls = []
    def provider(**request):
        calls.append(request)
        return {'ok': False, 'error_kind': 'transport', 'error': 'sentinel'}
    monkeypatch.setattr(brain, 'call_llm_request_with_failover', provider)
    response = brain.run_brain_repair_llm(settings=settings, brain_input=current, plan={}, quality=quality)
    if extra:
        assert not calls and response['error'] == 'review_feedback_capacity_exceeded'
        assert response['feedback_chars'] == 8193 and response['feedback_stage'] == 'brain_quality_repair'
    else:
        assert len(calls) == 1
        user, _ = json.JSONDecoder().raw_decode(calls[0]['messages'][1]['content'])
        assert user['failed_quality_verification']['errors'] == errors
        assert user['failed_quality_verification']['reason'] == reason
        assert user['repair_instruction'] == instruction


@pytest.mark.parametrize('field,value', [('reason', None), ('reason', []), ('repair_instruction', {}), ('warnings', '语气'), ('semantic_errors', [1]), ('hard_boundary_concerns', None)])
def test_invalid_review_never_becomes_advice(field, value):
    raw = pipeline.joined.review('vehicle_facts')
    raw[field] = value
    assert not reviewer.quality_reviewer_contract_is_complete(raw)


@pytest.mark.parametrize('case', ['current', 'post_guard', 'first_attempt', 'passed', 'different_draft', 'guard', 'protocol', 'repair_passed', 'invalid_new_draft'])
def test_durable_feedback_does_not_reuse_an_earlier_rejection(case):
    current = {'status': 'ok', 'ok': False, 'reason': REASON,
               'errors': ['回答不完整\n需列具体车源'], 'repair_instruction': '逐项修正。'}
    native = {'reason': 'brain_quality_verification_failed',
              'last_semantic_review_stage': 'repaired_quality_gate_v2',
              'repaired_quality_gate_v2': current,
              'repaired_quality_verification': {'ok': False, 'reason': REASON}}
    batch = {'generation_attempt': 2, 'previous_ai_response_snapshot': {
        'error_code': 'AI_ENGINE_NO_VISIBLE_REPLY',
        'raw_payload': {'omniauto_brain_result': native}}}
    if case == 'first_attempt':
        batch['generation_attempt'] = 1
    elif case == 'passed':
        current['ok'] = True
    elif case == 'different_draft':
        native['repaired_quality_verification']['reason'] = '另一稿的错误'
    elif case == 'guard':
        native['reason'] = 'brain_guard_rejected'
        native['guard_repaired_quality_verification'] = {'ok': True, 'reason': ''}
    elif case == 'protocol':
        current['error_kind'] = 'protocol'
    elif case == 'repair_passed':
        native['repaired_quality_verification']['ok'] = True
    elif case == 'invalid_new_draft':
        native['failed_draft'] = {'stage': 'repaired_plan_validation', 'errors': ['missing_reply']}
    elif case == 'post_guard':
        native['reason'] = 'brain_guard_rejected'
        native['last_semantic_review_stage'] = 'post_guard_quality_gate_v2'
        native['post_guard_quality_gate_v2'] = current
        native['post_guard_quality_verification'] = {'ok': False, 'reason': REASON}
    instruction = ai_adapter._brain_retry_instruction(batch)
    assert (TAIL in instruction) is (case in {'current', 'post_guard'})
    if case in {'current', 'post_guard'}:
        feedback = json.loads(instruction[instruction.index('{'):])
        assert feedback['reason'] == REASON
        assert feedback['errors'] == current['errors']
        assert feedback['repair_instruction'] == current['repair_instruction']


def test_failed_customer_does_not_block_another_customer_send(
        monkeypatch, formal_worker, actual_brain, record_property):
    from test_hook_clock_review_recovery import second_binding
    from test_hook_history_business_http import confirm_initial_binding
    state = actual_brain
    original = llm_config.call_llm_request_once_with_wall_timeout

    def unavailable(**kw):
        if kw['model'] == 'synthetic-reviewer':
            state['wire'].append(kw)
            return {'ok': False, 'status': 0, 'error_kind': 'transport',
                    'error': 'synthetic_timeout', 'wall_timeout': True}
        response = original(**kw)
        value = json.loads(response['response_text'])
        if 'reply_segments' in value:
            price = state['receipt']['recommendations'][0]['price']
            value['reply_segments'].append(f'大约{round(float(price))}万上下。')
            response['response_text'] = json.dumps(value, ensure_ascii=False)
        return response

    monkeypatch.setattr(llm_config, 'call_llm_request_once_with_wall_timeout', checked_transport(unavailable))
    runtime, first, failed_bid = formal_worker.create()
    assert pipeline.generate(failed_bid)['decision'] == 'retry_later'
    original_failure = finish_failed(runtime, first, failed_bid)
    monkeypatch.setattr(llm_config, 'call_llm_request_once_with_wall_timeout', original)
    credentials = runtime.credentials
    w = {'id': credentials.worker_id, 'worker_token': credentials.worker_token,
         'instance': credentials.client_instance_id}
    scope = runtime.prepared.registration.scope
    account = {'self_wxid': scope.self_wxid, 'account_epoch': scope.account_epoch,
               'process_generation': runtime.prepared.process.generation}
    second = second_binding(w, account, index=7)
    confirm_initial_binding(w, account, second)
    table = sqlite3.connect(':memory:', check_same_thread=False)
    table.row_factory = sqlite3.Row
    try:
        table.execute('CREATE TABLE MSG(localId INTEGER PRIMARY KEY,MsgSvrID TEXT,Type INTEGER,IsSender INTEGER,CreateTime INTEGER,Sequence INTEGER,MsgServerSeq INTEGER,MsgSequence INTEGER,StrTalker TEXT,StrContent TEXT)')
        fields = ['localId','MsgSvrID','Type','IsSender','CreateTime','Sequence','MsgServerSeq','MsgSequence','StrTalker','StrContent']
        time.sleep(max(0, int(second['history_since_create_time']) + 1 - time.time()) + .02)
        for row in pipeline.coverage(second)['scans'][0]['databases'][0]['pages'][0]:
            row.update(CreateTime=int(time.time()), Sequence=int(time.time())*1000+int(row['localId']),
                       MsgSequence=int(row['localId']), MsgServerSeq=0)
            table.execute('INSERT INTO MSG VALUES(?,?,?,?,?,?,?,?,?,?)', [row[key] for key in fields])
        server = formal_worker.server
        server.query_response = lambda body: {'data': [dict(row) for row in table.execute(body['sql']).fetchall()]}
        def receive(path):
            server.raw_override = None
            if path == '/SendTextMsg':
                row_id = table.execute('SELECT MAX(localId) FROM MSG').fetchone()[0] + 1
                created = int(time.time())
                table.execute('INSERT INTO MSG VALUES(?,?,?,?,?,?,?,?,?,?)',
                    (row_id, str(8100000000000000000+row_id), 1, 1, created, created*1000+row_id,
                     0, row_id, second['peer_wxid'], server.requests[-1][1]['msg']))
                server.raw_override = b'{"SendTextMsg":"1"}'
        server.on_request = receive
        synced = runtime.sync(second)
        assert synced['history_ready'], synced
        bid = synced['message_batch']['batch_id']
        assert pipeline.generate(bid)['decision'] == 'send_reply'
        formal_worker.settle(runtime, second, bid)
        identity = assert_ack_identity(runtime, second, bid, server)
        record_property('synthetic_settlement_identity', json.dumps(identity))
        with SessionLocal() as db:
            assert db.get(MessageBatch, failed_bid).ai_response_snapshot == original_failure
            assert not db.get(MessageBatch, failed_bid).active
            assert len(list(db.scalars(select(HandoffEvent)))) == 1
            assert db.get(Worker, credentials.worker_id).run_status == 'running'
    finally:
        table.close()
