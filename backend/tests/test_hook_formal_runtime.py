"""Official coordinator against HTTP backend/Hook simulator and durable SQLite.

UI/OCR replay and model mode are explicitly simulated. No live WeChat action.
"""
from dataclasses import replace
from types import SimpleNamespace
from copy import deepcopy
import json,sqlite3,time
from pathlib import Path
import pytest
from sqlalchemy import select
from app.core.database import SessionLocal
from app.models.task import Task
from app.models.wechat import MessageEvent
from test_hook_business_http import clean,claimed,post
from test_hook_account_client import identity_client
from test_hook_gateway import lab
from chejin_worker_client.hook_backend import HookWorkerCredentials, HookHeartbeatIdentity, HookHeartbeatState
from chejin_worker_client.hook_clock import HookBackendClock
from chejin_worker_client.hook_formal_client import HookFormalClient
from chejin_worker_client.hook_formal_runtime import HookFormalRuntime
from apps.wechat_ai_customer_service.tests.test_hook_c1_flow import ReplayUI


def calibrated_clock(identity_client, credentials, gateway, process, scope):
    """Give simulated prepared connections the authenticated clock production has."""
    receipt = identity_client.heartbeat(credentials,
        HookHeartbeatIdentity(scope.self_wxid, process.generation,
            gateway.deployment.revision, process.dll_sha256, account_epoch=scope.account_epoch),
        HookHeartbeatState('idle', 'ready', 'logged_in', None, None, '{}'))
    clock = HookBackendClock()
    clock.observe(receipt)
    return clock


def drive_reply(runtime, binding, batch_id, *, max_wait_seconds=30):
    """Bound only this test driver; all physical work uses the production entry."""
    deadline = time.monotonic() + max_wait_seconds
    sends = []
    last_task = None
    while time.monotonic() < deadline:
        data = runtime.batch_view(batch_id)
        if data.get('processing'):
            runtime.wait(.05)
            continue
        action = data.get('reply_action') or {}
        if action.get('status') != 'queued':
            if runtime.active_flow_id and (data.get('reply_sequence') or {}).get('terminal'):
                runtime.finish(last_task['id'], runtime.active_flow_id,
                               last_task['lease_fencing_token'], binding['conversation_id'])
            return {'decision': data.get('decision'), 'batch_id': batch_id, 'sends': sends}
        history = runtime.sync(binding, show_progress=False)
        reads = []
        original_sync = runtime.sync
        def checked_sync(*args, **kwargs):
            reads.append(kwargs)
            return original_sync(*args, **kwargs)
        runtime.sync = checked_sync
        try:
            result = runtime.reply_once(binding, {**data, 'batch_id': batch_id}, history=history)
        finally:
            runtime.sync = original_sync
        if result and result['status'] == 'sent':
            # Live dispatch supplies its admitted receipt. Physical send must
            # still perform the pre-send and post-send reads, exactly once each.
            assert len(reads) == 2
            assert 'reconciliation' not in reads[0]
            assert reads[1].get('reconciliation') is not None
        if result and result['status'] in {'sent', 'unknown_send_result'}:
            task = data['task']
            # The original persisted task provides the current fencing token.
            from app.core.database import SessionLocal
            from app.models.task import Task
            with SessionLocal() as db:
                row = db.get(Task, task['id'])
                last_task = {'id': row.id, 'lease_fencing_token': row.lease_fencing_token}
            sends.append({**result, 'local_send_observed': result['status'] == 'sent'})
            if result['status'] == 'unknown_send_result':
                return {'decision': 'unknown_send_result', 'batch_id': batch_id, 'sends': sends}
        runtime.wait(.05)
    raise AssertionError('Production reply entry did not settle within the test budget')


@pytest.mark.parametrize('peer',['wxid_customer_A','nativecustomer2468','Legacy-Customer_42'])
@pytest.mark.parametrize('segments',[1,2])
def test_coordinator_pulls_formal_invite_binds_history_generates_and_sends(identity_client,lab,tmp_path,monkeypatch,segments,peer,clock_offset=0,discovery_case=None,native_offset=None,pending_anchor=None):
    if clock_offset:
        from datetime import datetime, timedelta
        from chejin_worker_client import hook_sender, hook_history_sync
        from apps.wechat_ai_customer_service.adapters.wechat_win32_ocr import hook_c1_flow
        class LocalClock(datetime):
            @classmethod
            def now(cls, tz=None):
                return datetime.now(tz)+timedelta(seconds=clock_offset)
        monkeypatch.setattr(hook_sender, 'datetime', LocalClock)
        monkeypatch.setattr(hook_history_sync, 'datetime', LocalClock)
        monkeypatch.setattr(hook_c1_flow, 'time', SimpleNamespace(
            **{k:getattr(time,k) for k in dir(time) if not k.startswith('_')},
        ))
        monkeypatch.setattr(hook_c1_flow.time, 'time', lambda:time.time()+clock_offset)
    if segments==2:
        from app.services import c3_service
        from app.services.ai_adapter import AIEngineDecision
        class Model:
            def generate_reply_decision(self,**kwargs):
                parts=['这台车的资料需要按实际检测结果核实，'*3+'我们会说明已知的情况。', '另一台车也需要核实使用情况，'*4+'不能保证没有未发现的问题。']
                return AIEngineDecision(decision='send_reply',reply_text=' '.join(parts),guard_result='pass',raw_payload={'omniauto_brain_result':{'brain_plan':{'reply_segments':parts}}})
        monkeypatch.setattr(c3_service,'get_ai_engine_adapter',Model)
    server,gateway,process,scope,*_=lab
    w,t,account=claimed(process_generation=process.generation,pending=True)
    scope=replace(scope,account_epoch=account['account_epoch'])
    credentials=HookWorkerCredentials(w['id'],w['worker_token'],w['instance'])
    prepared=SimpleNamespace(process=process,registration=SimpleNamespace(scope=scope),
        clock=calibrated_clock(identity_client,credentials,gateway,process,scope))
    runtime=HookFormalRuntime(HookFormalClient(identity_client.base_url,5),
        credentials,gateway,prepared,tmp_path/'coordinator')
    uis=[]
    def factory(prep,guard):
        class ClipboardReplay(ReplayUI):
            def __init__(self):super().__init__();self.clipboard_field_events=[]
            def replace(self,frame,text):
                guard();super().replace(frame,text)
                if frame.name.startswith('fields'):
                    self.clipboard_field_events.append({'copy_calls':1,'paste_calls':1,'clipboard_match':True,'completion_guard_passed':True})
            def capture(self,name):
                guard();frame=super().capture(name)
                if name=='lookup':
                    for row in frame.rows:row['text']=row['text'].replace('13800000051',prep['primary_phone'])
                return frame
        ui=ClipboardReplay();uis.append(ui);return ui
    table=sqlite3.connect(':memory:',check_same_thread=False);table.row_factory=sqlite3.Row
    table.execute('CREATE TABLE MSG(localId INTEGER PRIMARY KEY,MsgSvrID TEXT,Type INTEGER,IsSender INTEGER,CreateTime INTEGER,Sequence INTEGER,MsgServerSeq INTEGER,MsgSequence INTEGER,StrTalker TEXT,StrContent TEXT)')
    server.catalog_entries=[{'dbpath':r'C:\WeChat Files\wxid_sales_A\Msg\Multi\MSG0.db','dbhandle':'runtime-test-handle'}]
    server.query_response=lambda body:{'data':[dict(row) for row in table.execute(body['sql']).fetchall()]}
    if pending_anchor is not None:
        created=int(time.time())-10
        table.execute('INSERT INTO MSG VALUES(?,?,?,?,?,?,?,?,?,?)',
            (1,'0' if pending_anchor else '889901',1,1,created,created*1000+1,0,1,'wxid_other_customer','收到'))
    outcome=runtime.invite(t,factory)
    if pending_anchor is not None:
        original_boundary=(runtime.c1.namespace(t['id'])/'native-invite-boundary.json').read_bytes()
        table.execute("UPDATE MSG SET MsgSvrID='889901' WHERE localId=1")
    assert outcome['settlement']['task']['result_code']=='invite_sent'
    code=outcome['preparation']['remark_code']
    def on_request(path):
        server.raw_override=None
        if path=='/GetFriendAndChatRoomList':server.raw_override=json.dumps({'code':0,'data':[{'wxid':peer,'markname':code}]}).encode()
        if path=='/SendTextMsg':
            text=server.requests[-1][1]['msg'];created=int(time.time()+(clock_offset if native_offset is None else native_offset));seq=table.execute('SELECT COUNT(*) FROM MSG').fetchone()[0]+1
            table.execute('INSERT INTO MSG VALUES(?,?,?,?,?,?,?,?,?,?)',(seq,str(8000000000000000000+seq),1,1,created,created*1000+seq,0,seq,peer,text))
            server.raw_override=b'{"SendTextMsg":"1"}'
    server.on_request=on_request
    # Drive the actual callback discovery entry, not a direct binding shortcut.
    from chejin_worker_client.hook_dispatcher import HookBusinessDispatcher
    from chejin_worker_client.hook_inbox import NativeInbox
    dispatch=HookBusinessDispatcher(runtime.client,tmp_path/'coordinator',None,None,automatic_transcription_disabled=True)
    dispatch.runtime=runtime
    dispatch._discover_invitations(None,[],[])
    event={'ServerPort':str(scope.hook_api_port),'selfwxid':scope.self_wxid,
           'sendorrecv':'2','msgnumber':'1','msglist':[{'msgsvrid':'900001','msgtype':'1','fromtype':'1',
           'fromid':peer,'toid':scope.self_wxid,'msg':'我通过了你的朋友验证请求，现在我们可以开始聊天了',
           'time':time.strftime('%Y-%m-%d %H:%M:%S')}]}
    created=int(time.time()+(clock_offset if native_offset is None else native_offset))
    first=table.execute('SELECT COUNT(*) FROM MSG').fetchone()[0]+1
    table.execute('INSERT INTO MSG VALUES(?,?,?,?,?,?,?,?,?,?)',(first,'900001',1,0,created,created*1000+first,0,first,peer,event['msglist'][0]['msg']))
    if pending_anchor is not None:
        table.execute('INSERT INTO MSG VALUES(?,?,?,?,?,?,?,?,?,?)',
            (first+1,'900002',1,0,created,created*1000+first+1,0,first+1,peer,'预算十万，想买辆代步车'))
    NativeInbox(max_body_bytes=4096,max_inbox_bytes=1024*1024).persist(json.dumps(event).encode(),scope)
    work_path=f'/workers/{w["id"]}/wechat/native-work'
    inventory=post(w,work_path,account).json()['data']
    assert inventory['invitations'][0]['remark_code']==code
    if discovery_case=='lock':
        from chejin_worker_client import ui_lock
        gateway.lock_timeout_seconds=.1
        lease=ui_lock.acquire_ui_lock(operation_type='hook_control',owner='other-test-action',timeout_seconds=.1)
        try:
            with pytest.raises(ui_lock.UiLockError) as error:
                dispatch._discover_invitations(None,inventory['invitations'],inventory['bindings'])
            assert error.value.code==ui_lock.UI_LOCK_BUSY
            assert not [r for r in server.requests if r[0]=='/GetFriendAndChatRoomList']
        finally:lease.release()
    if discovery_case=='contact_lag':
        from chejin_worker_client import hook_friend_discovery
        clock=[1000.0]
        monkeypatch.setattr(hook_friend_discovery,'monotonic',lambda:clock[0])
        original_handler=server.on_request
        def delayed_contacts(path):
            original_handler(path)
            if path=='/GetFriendAndChatRoomList':server.raw_override=b'{"code":0,"data":[]}'
        server.on_request=delayed_contacts
        dispatch._discover_invitations(None,inventory['invitations'],inventory['bindings'])
        server.on_request=original_handler
        clock[0]+=2
    dispatch._discover_invitations(None,inventory['invitations'],inventory['bindings'])
    inventory=post(w,work_path,account).json()['data']
    assert not inventory['invitations'] and not inventory['relationship_bindings']
    binding=inventory['bindings'][0]
    assert not binding['relationship_confirmation_pending']
    assert binding['peer_wxid']==peer
    if pending_anchor is not None:
        runtime=HookFormalRuntime(runtime.client,credentials,gateway,prepared,tmp_path/'coordinator')
        dispatch.runtime=runtime
        server.catalog_entries[0]['dbhandle']='restarted-native-handle'
    before=runtime.sync(binding);assert before['history_ready']
    batch=before['message_batch']['batch_id']
    result=drive_reply(runtime,binding,batch,max_wait_seconds=30)
    assert len(result['sends'])==segments and all(item['local_send_observed'] for item in result['sends'])
    assert uis[0].actions.count('confirm_invite_once')==1
    assert len([r for r in server.requests if r[0]=='/SendTextMsg'])==len(result['sends'])
    with SessionLocal() as db:
        assert db.get(Task,t['id']).result_code=='invite_sent'
        messages=list(db.scalars(select(MessageEvent).where(MessageEvent.sender_role=='self')))
        assert all(m.raw_payload['sender_source']=='ai' for m in messages)
    assert list((tmp_path/'coordinator'/'finished').glob('*.json'))
    for _ in range(3):dispatch._discover_invitations(None,[],[binding])
    assert len([r for r in server.requests if r[0]=='/GetFriendAndChatRoomList'])==(2 if discovery_case=='contact_lag' else 1)
    final=post(w,work_path,account).json()['data']
    assert final['run_status']=='running' and not final['inflight_flow']
    if pending_anchor is not None:
        assert (runtime.c1.namespace(t['id'])/'native-invite-boundary.json').read_bytes()==original_boundary
        fresh=HookFormalRuntime(runtime.client,credentials,gateway,prepared,tmp_path/'coordinator')
        for _ in range(2):fresh.sync(binding)
        assert len([r for r in server.requests if r[0]=='/SendTextMsg'])==segments
        with SessionLocal() as db:
            native_ids=[m.raw_payload.get('native_msg_id') for m in db.scalars(select(MessageEvent))]
            assert native_ids.count('900002')==1
            assert '889901' not in native_ids
    table.close()


@pytest.mark.parametrize('discovery_case',['lock','contact_lag'])
def test_discovery_wait_recovery_through_send_ack(identity_client,lab,tmp_path,monkeypatch,discovery_case):
    test_coordinator_pulls_formal_invite_binds_history_generates_and_sends(
        identity_client,lab,tmp_path,monkeypatch,segments=1,peer='wxid_customer_A',discovery_case=discovery_case)


@pytest.mark.parametrize('clock_offset',[-3600,-2,2,3600])
def test_actual_invite_send_history_ack_with_separate_clocks(identity_client,lab,tmp_path,monkeypatch,clock_offset):
    test_coordinator_pulls_formal_invite_binds_history_generates_and_sends(
        identity_client,lab,tmp_path,monkeypatch,segments=1,peer='wxid_customer_A',clock_offset=clock_offset)


@pytest.mark.parametrize('native_offset',[-3600,-5,5,3600])
def test_native_message_clock_independent_of_windows_through_actual_runtime(
        identity_client,lab,tmp_path,monkeypatch,native_offset):
    test_coordinator_pulls_formal_invite_binds_history_generates_and_sends(
        identity_client,lab,tmp_path,monkeypatch,segments=2,peer='wxid_customer_A',native_offset=native_offset)


@pytest.mark.parametrize('pending_anchor',[False,True])
def test_other_customer_id_settles_during_invite_and_restart(identity_client,lab,tmp_path,monkeypatch,pending_anchor):
    test_coordinator_pulls_formal_invite_binds_history_generates_and_sends(
        identity_client,lab,tmp_path,monkeypatch,segments=2,peer='wxid_customer_A',pending_anchor=pending_anchor)


def test_old_anchor_equality_blocks_after_successful_binding(identity_client,lab,tmp_path,monkeypatch):
    from chejin_worker_client.shared_rules import hook_history_rules as history_rules
    from app.models.wechat import WechatSessionBinding
    monkeypatch.setattr(history_rules,'invitation_anchor_matches',lambda a,b:a==b)
    with pytest.raises(ValueError,match='HOOK_HISTORY_NATIVE_BOUNDARY_MISMATCH'):
        test_coordinator_pulls_formal_invite_binds_history_generates_and_sends(
            identity_client,lab,tmp_path,monkeypatch,segments=2,peer='wxid_customer_A',pending_anchor=True)
    with SessionLocal() as db:
        assert len(list(db.scalars(select(WechatSessionBinding))))==1
        assert db.scalar(select(Task)).result_code=='invite_sent'
    assert not [r for r in lab[0].requests if r[0]=='/SendTextMsg']
