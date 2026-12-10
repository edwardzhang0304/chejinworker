"""Native time differs from Windows while formal send/receipt APIs remain real."""
from copy import deepcopy
from datetime import datetime
import uuid
import pytest
from app.core.database import SessionLocal
from app.contracts.shared_rules import shared_adapter
from app.models.c3 import ReplyAction
from app.models.hook_native import HookHistoryReceipt
from app.services import hook_history_service
from test_hook_business_http import clean, post
from test_hook_native_send_http import beginning


@pytest.mark.parametrize('offset',[-5,-4,-3,5,3600])
@pytest.mark.parametrize('count',[1,2])
def test_native_clock_skew_does_not_discard_sent_reply(offset,count,monkeypatch,legacy=False):
    w,p,b,h,permit,value,path,now,start=beginning(monkeypatch)
    if legacy:
        with SessionLocal() as db:
            action=db.get(ReplyAction,permit['reply_action_id'])
            data=deepcopy(action.ai_payload)
            data['native_send_identity'].pop('native_history_baseline')
            data['native_send_identity'].pop('baseline_history_receipt_id')
            action.ai_payload=data
            db.commit()
    since=int(b['history_since_create_time'])
    for scan in value['scans']:
        d=scan['databases'][0];rows=d['pages'][0]
        for i in range(count):
            rows.append({**rows[0],'localId':str(7803+i),'CreateTime':str(since+40+offset),
                'Sequence':str((since+40+offset)*1000+i),'MsgSequence':str(780013+i),
                'MsgSvrID':str(8000000000000000003+i),'IsSender':'1','StrContent':permit['reply_text']})
        d['row_count']=d['count_after']=str(len(rows));d['upper_local_id']=rows[-1]['localId'];scan['observed_at']=now(50)
    monkeypatch.setattr(hook_history_service,'utcnow',lambda:datetime.fromisoformat(now(60)))
    coverage={**p,'binding_id':b['binding_id'],'binding_revision':b['binding_revision'],
        'capture_id':str(uuid.uuid4()),'coverage':value,'coverage_digest':shared_adapter('hook_contract_rules').digest(value)}
    r=post(w,f"/workers/{w['id']}/wechat/native-history/coverage",coverage);assert r.status_code==200,r.text
    payload={**p,'task_id':permit['task_id'],'send_token':permit['send_token'],'journal_sha256':start['journal_sha256'],
        'completed_at':now(41),'call_completed':True,'local_call_window':{
            'source':'physical_call_v1','started_at':now(40),'completed_at':now(41),'elapsed_seconds':1.0}}
    # A new DB session re-loads durable permit and evidence, like receipt recovery.
    observed=post(w,path+'/observe',payload,h);assert observed.status_code==200,observed.text
    assert observed.json()['data']['candidate_count']==count
    settled=post(w,path+'/settle',payload,h);assert settled.status_code==200,settled.text
    assert settled.json()['data']['local_send_observed'] == (count==1)
    assert not settled.json()['data']['automatic_resend_allowed']
    assert post(w,path+'/settle',payload,h).json()['data']==settled.json()['data']


def test_legacy_permit_uses_original_receipt_after_restart(monkeypatch):
    test_native_clock_skew_does_not_discard_sent_reply(-4,1,monkeypatch,legacy=True)


def test_baseline_record_is_not_a_new_send(monkeypatch):
    w,p,b,h,permit,value,path,now,start=beginning(monkeypatch)
    with SessionLocal() as db:
        action=db.get(ReplyAction,permit['reply_action_id'])
        receipt=db.get(HookHistoryReceipt,action.ai_payload['native_send_identity']['baseline_history_receipt_id'])
        old=deepcopy(receipt.payload_json)
        for scan in old['coverage']['scans']:
            row=scan['databases'][0]['pages'][0][-1]
            row.update(IsSender='1',StrContent=permit['reply_text'])
        receipt.payload_json=old
        db.commit()
    # Shared baseline rule is also used for restriction notices.
    rules=shared_adapter('hook_history_rules')
    checked=rules.validate_coverage(old['coverage'],b['peer_wxid'],int(b['history_since_create_time']))
    assert rules.rows_after_baseline(checked,checked)==[]


def test_durable_native_baseline_survives_old_receipt_removal(monkeypatch):
    from sqlalchemy import delete
    w,p,b,h,permit,value,path,now,start=beginning(monkeypatch)
    with SessionLocal() as db:
        action=db.get(ReplyAction,permit['reply_action_id'])
        identity=action.ai_payload['native_send_identity']
        summary=deepcopy(identity['native_history_baseline'])
        db.execute(delete(HookHistoryReceipt).where(HookHistoryReceipt.id==identity['baseline_history_receipt_id']))
        db.commit()
    rules=shared_adapter('hook_history_rules')
    checked=rules.validate_coverage(value,b['peer_wxid'],int(b['history_since_create_time']))
    row={**checked['rows'][-1],'localId':'7803','MsgSvrID':'8000000000000000099',
         'Sequence':str(int(checked['rows'][-1]['Sequence'])+1),'MsgSequence':'780013',
         'IsSender':'1','StrContent':permit['reply_text']}
    checked['rows'].append(row)
    from app.services.hook_send_service import rows_after_send_baseline
    from app.models.wechat import WechatSessionBinding
    with SessionLocal() as db:
        action=db.get(ReplyAction,permit['reply_action_id']);binding=db.get(WechatSessionBinding,b['binding_id'])
        assert action.ai_payload['native_send_identity']['native_history_baseline']==summary
        assert rows_after_send_baseline(db,action,binding,checked)==[row]
