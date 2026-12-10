"""Stage config through Provider serialization, Worker send/history/ACK. Synthetic IO."""
import io,json,os
from copy import deepcopy
from pathlib import Path
import pytest
from test_review_feedback_style_pipeline import actual_brain, formal_worker, identity_client, lab, clean, assert_ack_identity
from test_program_preparation_pipeline import configure, listed
import test_model_query_hook_pipeline as pipeline
from apps.wechat_ai_customer_service import llm_config as llm
from apps.wechat_ai_customer_service.workflows import customer_service_brain as brain
REAL_ONCE=llm.call_llm_request_once_with_wall_timeout


@pytest.mark.parametrize('route',['direct','understanding','short'])
def test_stage_profile_to_worker_receipt(monkeypatch,actual_brain,formal_worker,route):
    state=actual_brain
    if route=='direct':configure(monkeypatch,state,'M02','normal')
    elif route=='understanding': listed('合成宝马测试车', 12.8)
    else:
        original_coverage=pipeline.coverage
        def social_coverage(binding):
            value=original_coverage(binding)
            rows=value['scans'][0]['databases'][0]['pages'][0]
            rows[:]=rows[-1:]
            rows[0]['StrContent']='谢谢，先这样。'
            return value
        monkeypatch.setattr(pipeline,'coverage',social_coverage)
        state['brain_config']['low_authority_fast_enabled']=True
    cfg=state['brain_config']
    cfg.update(provider='deepseek',base_url='https://api.deepseek.com',model='deepseek-v4-flash',semantic_reviewer_model='deepseek-v4-flash',formal_model_route=True,stage_sampling={'enabled':True})
    original=llm.call_llm_request_once_with_wall_timeout
    records=[];inputs=[]
    original_prompt=brain.build_sized_brain_prompt
    def capture(**kw):
        pack,user,estimate=original_prompt(**kw)
        inputs.append({'settings':{k:v for k,v in kw['settings'].items() if k not in {'api_key'}},'brain_input':deepcopy(kw['brain_input']),'repair_plan':kw.get('repair_plan'),'repair_quality':kw.get('repair_quality')})
        return pack,user,estimate
    monkeypatch.setattr(brain,'build_sized_brain_prompt',capture)
    class Response(io.BytesIO):status=200;headers={}
    def urlopen(request,**kw):
        wire=json.loads(request.data);records.append(wire)
        user, _ = json.JSONDecoder().raw_decode(wire['messages'][1]['content'])
        is_review='review_request' in user
        if route=='short':
            value=pipeline.joined.fixtures.base_plan()
            value.update(answer_mode='soft_social_reply',reply_segments=['不客气。'],facts_claimed=[],evidence_used={})
            response={'response_text':json.dumps(value,ensure_ascii=False)}
        else:
            response=original(**{**wire,'model':'synthetic-reviewer' if is_review else 'synthetic-brain'})
        value=json.loads(response['response_text'])
        if route!='short' and not is_review and 'reply_segments' in value:
            price=state['receipt']['recommendations'][0]['price']
            value['reply_segments'][0] += f'第一辆大约{round(float(price))}万上下。'
            response['response_text']=json.dumps(value,ensure_ascii=False)
        return Response(json.dumps({'choices':[{'message':{'content':response['response_text']},'finish_reason':'stop'}]}).encode())
    monkeypatch.setattr(llm,'llm_urlopen',urlopen)
    monkeypatch.setattr(llm,'call_llm_request_once_with_wall_timeout',REAL_ONCE)
    runtime,binding,bid=formal_worker.create()
    result=pipeline.generate(bid)
    assert result['decision']=='send_reply',result
    assert len(records)=={'direct':2,'understanding':3,'short':1}[route]
    expected={'direct':['disabled','enabled'],'understanding':['enabled','disabled','enabled'],'short':['disabled']}[route]
    assert [r['thinking']['type'] for r in records]==expected
    assert all(r.get('temperature')==(.7 if r['thinking']['type']=='disabled' else None) for r in records)
    formal_worker.settle(runtime,binding,bid)
    assert_ack_identity(runtime,binding,bid,formal_worker.server)
    if os.getenv('CHEJIN_SYNTHETIC_STAGE_CAPTURE'):
        out=Path(os.environ['CHEJIN_SYNTHETIC_STAGE_CAPTURE']);out.mkdir(parents=True,exist_ok=True)
        (out/(route+'.json')).write_text(json.dumps({'requests':records,'inputs':inputs},ensure_ascii=False,indent=2))
