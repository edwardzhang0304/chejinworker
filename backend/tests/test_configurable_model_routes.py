"""Formal config -> serialized settings -> production model stages; synthetic transport."""
import json
from pathlib import Path
import pytest
from app.core.config import get_settings
from app.errors import AppError
from app.services.ai_adapter import RealOmniAutoAIEngineAdapter as Adapter
import test_model_prompt_boundary as boundary
from apps.wechat_ai_customer_service import llm_config as llm
brain, reviewer = boundary.brain, boundary.reviewer


def configured(tmp_path, monkeypatch, *, review=None, **options):
    data=json.loads((Path(__file__).parents[1]/'configs/chejin_c3_brain.json').read_text())
    data['customer_service_brain'].update(provider='openai_compatible',model='synthetic-generator',
        base_url='https://gateway.example/v1',api_key_env='SYNTHETIC_MODEL_KEY',**options)
    p=tmp_path/'brain.json';p.write_text(json.dumps(data))
    settings=get_settings()
    monkeypatch.setattr(settings,'c3_omniauto_config_path',str(p))
    for name in ('provider','model','base_url','api_key_env','json_mode','send_temperature','reviewer_json_mode','reviewer_send_temperature'):
        monkeypatch.setattr(settings,'c3_omniauto_'+name,None)
    monkeypatch.setattr(settings,'c3_omniauto_reviewer_model',review)
    monkeypatch.setenv('SYNTHETIC_MODEL_KEY','synthetic-secret-only')
    monkeypatch.setenv('LLM_PROVIDER','deepseek')  # stale global selection cannot redirect a formal request
    monkeypatch.setenv('LLM_FALLBACK_ENABLED','true')
    monkeypatch.setenv('LLM_FALLBACK_PROVIDER','deepseek')
    monkeypatch.setenv('DEEPSEEK_API_KEY','wrong-provider-key')
    cfg=json.loads(json.dumps(Adapter._load_config()))
    Adapter._require_api_key(cfg)
    assert 'synthetic-secret-only' not in json.dumps(cfg)
    return brain.effective_brain_settings(cfg)


@pytest.mark.parametrize('review',[None,'synthetic-reviewer',''])
def test_generation_review_repair_use_selected_models(tmp_path,monkeypatch,review):
    settings=configured(tmp_path,monkeypatch,review=review,json_mode=False,send_temperature=False)
    requests=[]
    def transport(**kw):
        requests.append(kw)
        return {'ok':True,'status':200,'response_text':'{}'}
    monkeypatch.setattr(llm,'call_llm_request_once_with_wall_timeout',transport)
    data=boundary.inputs()
    brain.run_brain_llm(settings=settings,brain_input=data)
    review_cfg=reviewer.effective_reviewer_settings(settings)
    reviewer.run_quality_reviewer_llm(settings=review_cfg,request={})
    brain.run_brain_repair_llm(settings=settings,brain_input=data,plan={'reply_segments':['合成回复']},quality={})
    brain.maybe_repair_brain_json_structure(settings=settings,brain_input=data,
        raw_text='{"catalog_query":{"operation" "search"}}',stage='brain_llm')
    assert len(requests)==4
    assert [r['model'] for r in requests]==['synthetic-generator',review or 'synthetic-generator','synthetic-generator','synthetic-generator']
    for r in requests:
        assert r['provider']=='openai_compatible' and r['base_url']=='https://gateway.example/v1'
        assert r['api_key']=='synthetic-secret-only'
        assert r['temperature'] is None and r['json_mode'] is False


def test_auth_failure_cannot_silently_call_other_provider(tmp_path,monkeypatch):
    settings=configured(tmp_path,monkeypatch)
    calls=[]
    def transport(**kw):
        calls.append(kw);return {'ok':False,'status':401,'error':'unauthorized'}
    monkeypatch.setattr(llm,'call_llm_request_once_with_wall_timeout',transport)
    result=reviewer.run_quality_reviewer_llm(settings=reviewer.effective_reviewer_settings(settings),request={})
    assert len(calls)==1 and result['status']=='error'
    assert result['failover']['attempted'] is False


def test_missing_named_key_fails_before_generation(tmp_path,monkeypatch):
    settings=configured(tmp_path,monkeypatch)
    monkeypatch.delenv('SYNTHETIC_MODEL_KEY')
    with pytest.raises(AppError,match='缺少真实模型'):
        Adapter._require_api_key({'customer_service_brain':settings})
    assert llm.resolve_llm_api_key(provider='openai_compatible',config=settings)==''


def test_review_options_independent_and_default_inherited(tmp_path,monkeypatch):
    settings=configured(tmp_path,monkeypatch,json_mode=True,send_temperature=True,
        semantic_reviewer_json_mode=False,semantic_reviewer_send_temperature=False)
    cfg=reviewer.effective_reviewer_settings(settings)
    assert settings['json_mode'] is True and cfg['json_mode'] is False
    assert settings['send_temperature'] is True and cfg['send_temperature'] is False


@pytest.mark.parametrize('options',[
    {'base_url':'http://gateway.example/v1'}, {'base_url':'https://secret@gateway.example/v1'},
    {'base_url':'https://gateway.example/v1?api_key=secret'}, {'provider':'typo'},
    {'model':'bad\nmodel'}, {'api_key':'never-inline'}, {'api_key_env':'bad-name'},
    {'semantic_reviewer_provider':'deepseek'}, {'json_mode':'false'},
])
def test_invalid_route_rejected_before_any_request(tmp_path,monkeypatch,options):
    config={'customer_service_brain':{'provider':'openai_compatible','model':'synthetic','base_url':'https://gateway.example/v1',**options}}
    p=tmp_path/'bad.json';p.write_text(json.dumps(config))
    monkeypatch.setattr(get_settings(),'c3_omniauto_config_path',str(p))
    with pytest.raises(AppError) as exc:Adapter._load_config()
    assert exc.value.code=='AI_ENGINE_CONFIG_INVALID'


def test_changed_reviewer_does_not_reuse_previous_model_cache(tmp_path, monkeypatch):
    settings = configured(tmp_path, monkeypatch, json_mode=False, send_temperature=False)
    calls = []
    def transport(**kw):
        calls.append(kw['model'])
        return {'ok': True, 'status': 200, 'response_text': json.dumps({
            'verdict': 'pass', 'catalog_claim_kind': 'non_inventory', 'confidence': .95,
            'semantic_errors': [], 'hard_boundary_concerns': [], 'customer_visible_risk': 'low',
            'repair_instruction': '', 'reason': '合成日常回复合适', 'policy_refs': {}})}
    monkeypatch.setattr(llm, 'call_llm_request_once_with_wall_timeout', transport)
    monkeypatch.setattr(reviewer, '_REVIEW_CACHE', {})
    data = {'current_message': {'content': '谢谢，下次再聊'}, 'conversation': {}, 'evidence': {}}
    plan = {'reply_segments': ['好的，下次聊。'], 'answer_mode': 'direct_answer', 'facts_claimed': []}
    def check(cfg):
        return reviewer.review_brain_reply_semantics(settings=cfg, brain_input=data,
            evidence_pack={}, plan=plan, deterministic_quality={}, force=True)
    assert check(settings)['ok']
    assert check(settings)['cache_hit']
    changed = dict(settings, semantic_reviewer_model='synthetic-second-reviewer')
    assert check(changed)['ok']
    assert calls == ['synthetic-generator', 'synthetic-second-reviewer']


def test_selected_models_complete_backend_claim_and_ack(tmp_path, monkeypatch):
    from copy import deepcopy
    from sqlalchemy import select
    import test_catalog_brain_joined as joined
    from app.core.database import SessionLocal
    from app.models.vehicle import KnowledgeItem
    from app.models.c3 import ReplyAction, Conversation
    from app.models.task import Task
    joined.api.setup_function()
    joined.api._create_listed_vehicle()
    settings = configured(tmp_path, monkeypatch, review='synthetic-reviewer', json_mode=False, send_temperature=False)
    config = {'customer_service_brain': settings}
    receipts, invocations, requests = [], [], []
    class DBRuntime:
        def __init__(self):
            with SessionLocal() as db:
                self.tenant_id = db.scalar(select(KnowledgeItem.tenant_id).where(KnowledgeItem.category_id == 'products'))
        def list_items(self, kind):
            assert kind == 'products'
            with SessionLocal() as db:
                return [x.payload for x in db.scalars(select(KnowledgeItem).where(KnowledgeItem.category_id == 'products'))]
    attach = joined.cq.attach_receipt
    def record(pack, receipt):
        receipts.append(receipt)
        return attach(pack, receipt)
    monkeypatch.setattr(joined.cq, 'attach_receipt', record)
    monkeypatch.setattr(joined.ev, 'KnowledgeRuntime', DBRuntime)
    monkeypatch.setattr(joined.legacy_ev, 'build_evidence_pack', lambda *a, **kw: {
        'evidence': {'products': []}, 'safety': {'allowed_auto_reply': True, 'must_handoff': False, 'reasons': []}})
    def transport(**kw):
        requests.append(kw)
        if kw['model'] == 'synthetic-reviewer':
            payload = joined.review('query_summary')
        elif not receipts:
            mid = str(invocations[-1]['batch'][-1]['id'])
            q = joined.query(source_ids=[mid]); q['budget'].update(source_ids=[mid], value=200)
            payload = {'catalog_query': q}
        else:
            payload = joined.summary_plan(receipts[-1])
            payload['facts_claimed'][0]['value'] = receipts[-1]['match_count']
            payload['reply_segments'] = [f"按您的预算条件，目前符合条件的在售车辆有{receipts[-1]['match_count']}辆。"]
        return {'ok': True, 'status': 200, 'response_text': json.dumps(payload, ensure_ascii=False)}
    monkeypatch.setattr(llm, 'call_llm_request_once_with_wall_timeout', transport)
    class InProcessAdapter(Adapter):
        def _load_config(self):
            return deepcopy(config)
        def _run_brain_isolated(self, *, config, invocation, timeout_seconds):
            request = json.loads(json.dumps({'config': config, 'invocation': invocation}))
            invocations.append(request['invocation'])
            return self._load_brain()(config=request['config'], **request['invocation'])
    monkeypatch.setattr(get_settings(), 'c3_omniauto_root', str(Path(__file__).parents[2] / 'worker-client/omniauto-rpa'))
    ingest = joined.api._ingest
    monkeypatch.setattr(joined.api, '_ingest', lambda w,cid,key,text,**kw: ingest(w,cid,key,'预算两百万元以内有什么车',**kw))
    w, batch, result = joined.flow.generate(monkeypatch, InProcessAdapter())
    assert result['decision'] == 'send_reply', result
    claimed = joined.flow.claim(w, batch, result)
    response = joined.flow.claim_send(w, result, claimed)
    assert response.status_code == 200, response.text
    sent = response.json()['data']
    ack = joined.api.client.post(f"/api/reply-actions/{result['reply_action_id']}/sent-ack", json={
        'worker_id': w['id'], 'task_id': result['task_id'], 'client_instance_id': 'client-c3',
        'send_token': sent['send_token'], 'send_result': 'sent', 'action_phase': 'confirmed',
        'reply_text_hash': sent['reply_text_hash'], 'sidecar_run_id': 'synthetic-configurable-models'},
        headers=joined.api._worker_headers(w))
    assert ack.status_code == 200, ack.text
    with SessionLocal() as db:
        assert db.get(ReplyAction, result['reply_action_id']).status == 'sent'
        assert db.get(Task, result['task_id']).status == 'completed'
        assert db.get(Conversation, batch['conversation_id']).status == 'waiting_user_reply'
    assert [r['model'] for r in requests] == ['synthetic-generator', 'synthetic-generator', 'synthetic-reviewer']
    assert all(r['base_url'] == 'https://gateway.example/v1' and r['api_key'] == 'synthetic-secret-only' for r in requests)


def test_selected_hydrogen_profile_loads_from_env_file(monkeypatch):
    import app.services.ai_adapter as adapter_module
    from app.core.config import Settings
    configs = Path(__file__).parents[1] / 'configs'
    settings = Settings(_env_file=configs / 'hydrogen.env.example',
                        c3_omniauto_config_path=str(configs / 'chejin_c3_hydrogen.json'))
    monkeypatch.setattr(adapter_module, 'get_settings', lambda: settings)
    monkeypatch.setenv('CHEJIN_MODEL_API_KEY', 'synthetic-profile-secret')
    config = Adapter._load_config()
    Adapter._require_api_key(config)
    generation = brain.effective_brain_settings(config)
    review = reviewer.effective_reviewer_settings(generation)
    assert generation['model'] == review['model'] == 'gemini-4-hydrogen'
    assert generation['base_url'] == review['base_url'] == 'https://model-gateway.example.invalid/v1'
    assert generation['json_mode'] is review['json_mode'] is False
    assert generation['send_temperature'] is review['send_temperature'] is False
    assert generation['json_structure_repair_max_tokens'] == 8192
    assert 'C3_OMNIAUTO_JSON_MODE' in config['_brain_config_source']['backend_overrides']
    assert 'synthetic-profile-secret' not in json.dumps(config)
    settings.c3_omniauto_model = 'another-generator'
    settings.c3_omniauto_reviewer_model = 'another-reviewer'
    changed = Adapter._load_config()
    assert changed['customer_service_brain']['model'] == 'another-generator'
    assert changed['customer_service_brain']['semantic_reviewer_model'] == 'another-reviewer'
    assert changed['_brain_config_source']['effective_brain_sha256'] != config['_brain_config_source']['effective_brain_sha256']
