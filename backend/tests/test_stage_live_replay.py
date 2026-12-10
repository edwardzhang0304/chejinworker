"""Opt-in replay of synthetic live receipts; makes zero external model calls."""
import json,os
from pathlib import Path
import pytest
from test_review_feedback_style_pipeline import actual_brain,formal_worker,identity_client,lab,clean
from test_program_preparation_pipeline import configure
import test_model_query_hook_pipeline as pipeline
from apps.wechat_ai_customer_service import llm_config as llm
from apps.wechat_ai_customer_service.workflows.customer_service_brain_contract import normalize_brain_plan,validate_brain_plan

@pytest.mark.parametrize('case',['new-writing','content-repair'])
def test_live_synthetic_plan_to_worker(monkeypatch,actual_brain,formal_worker,case):
    folder=os.environ.get('CHEJIN_SYNTHETIC_LIVE_RECEIPTS')
    if not folder:pytest.skip('requires explicit synthetic receipt directory; no model call')
    root=Path(folder)
    def response(name):
        data=json.loads((root/(name+'-response.json')).read_text())
        assert data['http_status']==200
        return data['body']['choices'][0]['message']['content']
    draft=response(case)
    assert validate_brain_plan(normalize_brain_plan(json.loads(draft)))['ok']
    configure(monkeypatch,actual_brain,'M02','normal')
    calls=[]
    def transport(**kw):
        calls.append(kw)
        if kw['model']=='synthetic-reviewer':
            request=json.loads(kw['messages'][1]['content'])['review_request']
            assert request['draft_reply']=='\n'.join(json.loads(draft)['reply_segments'])
            if case=='content-repair':
                # The eight-call budget has no second review of this changed draft.
                return {'ok':False,'status':0,'error_kind':'transport','error':'no_live_rereview_receipt'}
            return {'ok':True,'status':200,'response_text':response('generated-review')}
        return {'ok':True,'status':200,'response_text':draft}
    monkeypatch.setattr(llm,'call_llm_request_once_with_wall_timeout',transport)
    runtime,binding,bid=formal_worker.create()
    result=pipeline.generate(bid)
    if case=='content-repair':
        assert result['decision']=='retry_later',result
        assert not [x for x in formal_worker.server.requests if x[0]=='/SendTextMsg']
        assert any(c['model']=='synthetic-reviewer' for c in calls)
        return
    assert result['decision']=='send_reply',result
    formal_worker.settle(runtime,binding,bid)
    sends=[x for x in formal_worker.server.requests if x[0]=='/SendTextMsg']
    assert [s[1]['msg'] for s in sends]==json.loads(draft)['reply_segments']
    assert len(calls)==2
