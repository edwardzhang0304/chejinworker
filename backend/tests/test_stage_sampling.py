"""Config -> real request encoding; synthetic HTTP responses, no external calls."""
import io,json
from copy import deepcopy
from pathlib import Path
import pytest
from app.core.config import get_settings
from app.errors import AppError
from app.services.ai_adapter import RealOmniAutoAIEngineAdapter as Adapter
from apps.wechat_ai_customer_service import llm_config as llm
import test_model_prompt_boundary as boundary
brain, reviewer = boundary.brain, boundary.reviewer


def configured(monkeypatch,tmp_path,changes=None):
    cfg=json.loads((Path(__file__).parents[1]/'configs/chejin_c3_deepseek_natural.json').read_text())
    cfg['customer_service_brain'].update(changes or {})
    f=tmp_path/'stage.json';f.write_text(json.dumps(cfg))
    settings=get_settings()
    for name in ('provider','model','base_url','api_key_env','reviewer_model','json_mode','send_temperature','reviewer_json_mode','reviewer_send_temperature','stage_sampling'):
        monkeypatch.setattr(settings,'c3_omniauto_'+name,None)
    monkeypatch.setattr(settings,'c3_omniauto_config_path',str(f))
    monkeypatch.setenv('DEEPSEEK_API_KEY','synthetic-key')
    monkeypatch.setenv('DEEPSEEK_FLASH_REASONING_EFFORT','high')
    return brain.effective_brain_settings(json.loads(json.dumps(Adapter._load_config())))


class Response(io.BytesIO):
    status=200
    headers={}


@pytest.fixture
def wire(monkeypatch):
    calls=[]
    def urlopen(request,**kw):
        calls.append(json.loads(request.data))
        return Response(json.dumps({'choices':[{'message':{'content':'{}'},'finish_reason':'stop'}]}).encode())
    monkeypatch.setattr(llm,'llm_urlopen',urlopen)
    return calls


def test_all_stages_reach_http_with_exact_parameters(monkeypatch,tmp_path,wire):
    settings=configured(monkeypatch,tmp_path)
    data=boundary.inputs()
    with llm.llm_stage_context('understanding'):
        brain.run_brain_llm(settings=settings,brain_input=data)
    with llm.llm_stage_context('completion'):
        brain.run_brain_llm(settings=settings,brain_input=data)
    reviewer.run_quality_reviewer_llm(settings=reviewer.effective_reviewer_settings(settings),request={})
    brain.run_brain_repair_llm(settings=settings,brain_input=data,plan={'reply_segments':['合成答复']},quality={})
    brain.maybe_repair_brain_json_structure(settings=settings,brain_input=data,raw_text='{"catalog_query":{"operation" "search"}}',stage='brain_llm')
    assert len(wire)==5
    for payload,mode,temp in zip(wire,['enabled','disabled','enabled','disabled','disabled'],[None,.7,None,.7,0]):
        assert payload['thinking']=={'type':mode}
        assert payload.get('temperature')==temp
        assert ('temperature' in payload)==(temp is not None)
        assert payload.get('reasoning_effort')==('high' if mode=='enabled' else None)
        assert payload['model']=='deepseek-v4-flash'


@pytest.mark.parametrize('stage,phase,expected',[('understanding','understanding','enabled'),('reply','completion','disabled')])
def test_technical_retry_keeps_stage(monkeypatch,tmp_path,wire,stage,phase,expected):
    settings=configured(monkeypatch,tmp_path)
    settings['_generation_sampling_stage']=stage
    base=llm.llm_urlopen;attempts=[]
    def fail_once(req,**kw):
        attempts.append(json.loads(req.data))
        if len(attempts)==1:
            import urllib.error
            raise urllib.error.HTTPError(req.full_url,503,'synthetic',{},io.BytesIO(b'busy'))
        return base(req,**kw)
    monkeypatch.setattr(llm,'llm_urlopen',fail_once)
    with llm.llm_total_time_budget(60) as accounting,llm.llm_stage_context(phase):
        brain.run_brain_llm(settings=settings,brain_input=boundary.inputs())
    assert len(attempts)==2
    assert attempts[0]['thinking']==attempts[1]['thinking']=={'type':expected}
    assert attempts[0].get('temperature')==attempts[1].get('temperature')
    assert {c['sampling_stage'] for c in accounting['logical_calls']}=={stage}
    assert len({c['sampling_sha256'] for c in accounting['logical_calls']})==1


@pytest.mark.parametrize('change',[
 {'send_temperature':False}, {'semantic_reviewer_send_temperature':False,'stage_sampling':{'enabled':True,'review':{'thinking':'disabled','temperature':.2}}},
 {'stage_sampling':{'enabled':True,'reply':{'temperature':True}}},
 {'stage_sampling':{'enabled':True,'reply':{'temperature':float('nan')}}},
 {'stage_sampling':{'enabled':True,'reply':{'reasoning_effort':'high'}}},
 {'stage_sampling':{'enabled':True,'review':{'temperature':.7}}},
 {'stage_sampling':{'enabled':True,'typo':{}}},
 {'stage_sampling':{'enabled':True},'provider':'openai_compatible','base_url':'https://gateway.example/v1'},
])
def test_invalid_config_before_http(monkeypatch,tmp_path,wire,change):
    with pytest.raises(AppError) as exc: configured(monkeypatch,tmp_path,change)
    assert exc.value.code=='AI_ENGINE_CONFIG_INVALID'
    assert not wire


def test_snapshot_and_cache_isolation(monkeypatch,tmp_path):
    settings=configured(monkeypatch,tmp_path)
    first=llm.stage_request_options(settings,'reply')
    settings['stage_sampling']['reply']={'temperature':.2}
    assert llm.stage_request_options(settings,'reply')==first
    second=llm.resolve_stage_sampling(settings)
    assert second['sha256']!=settings['_stage_sampling_snapshot']['sha256']
    assert llm.stage_request_options({'stage_sampling':{'enabled':False}},'reply')=={}
    assert first['temperature']==.7


def test_env_overrides_old_gateway(monkeypatch):
    from app.core.config import Settings
    configs=Path(__file__).parents[1]/'configs'
    cfg=Settings(_env_file=configs/'deepseek-natural.env.example',c3_omniauto_config_path=str(configs/'chejin_c3_hydrogen.json'))
    monkeypatch.setattr('app.services.ai_adapter.get_settings',lambda:cfg)
    result=Adapter._load_config()['customer_service_brain']
    assert result['provider']=='deepseek' and result['base_url']=='https://api.deepseek.com'
    assert result['semantic_reviewer_model']==result['model']=='deepseek-v4-flash'
    assert result['_stage_sampling_snapshot']['reply']['temperature']==.7


def test_max_effort_and_safe_diagnostics(monkeypatch,tmp_path,wire):
    from app.services.ai_adapter import _safe_response_diagnostics
    settings=configured(monkeypatch,tmp_path,{'stage_sampling':{'enabled':True,'review':{'reasoning_effort':'max'}}})
    reviewer.run_quality_reviewer_llm(settings=reviewer.effective_reviewer_settings(settings),request={})
    assert wire[-1]['reasoning_effort']=='max'
    value=_safe_response_diagnostics({'schema_version':1,'thinking':{'type':'disabled','secret':'omit'},'temperature':.7,'reasoning_effort':'high','secret':'omit'})
    assert value=={'schema_version':1,'thinking':{'type':'disabled'},'temperature':.7,'reasoning_effort':'high'}
