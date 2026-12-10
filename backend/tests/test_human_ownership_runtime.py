"""Real Worker/backend with simulated Hook HTTP, mock AI, virtual due check."""
from test_hook_formal_runtime import (
    replace, SimpleNamespace, json, sqlite3, time, Path, pytest, select,
    SessionLocal, Task, MessageEvent, clean, claimed, post, identity_client, lab,
    HookWorkerCredentials, HookFormalClient, HookFormalRuntime, ReplayUI,
    calibrated_clock, drive_reply,
)
from test_partial_reply_recovery_provider import recovery_provider_factory
from app.services.ai_adapter import RealOmniAutoAIEngineAdapter
from app.services import c3_service
from app.core.config import get_settings
from app.models.c3 import ReplyAction, SentAck

from datetime import datetime,timedelta,timezone
from app.models.c3 import Conversation,MessageBatch,HumanReplyReminder
from app.models.sales import Sales
from app.services import human_reminder_service as reminders, recall_schedule, wechat_service
from test_human_reply_ownership import Adapter

@pytest.fixture
def human_runtime(identity_client,lab,tmp_path,monkeypatch):

    # Shorten only the recall delay for physical-loop tests; the API timing
    # tests separately verify the production 72-hour and quiet-hour settings.
    monkeypatch.setattr(get_settings(),"c3_recall_after_hours",0.001)
    monkeypatch.setattr(get_settings(),"c3_recall_quiet_start_hour",0)
    monkeypatch.setattr(get_settings(),"c3_recall_quiet_end_hour",0)
    server,gateway,process,scope,*_=lab
    # The pre-invite scan sees the same (still empty) account database.
    server.catalog_entries=[{'dbpath':r'C:\WeChat Files\wxid_sales_A\Msg\Multi\MSG0.db','dbhandle':'runtime-test-handle'}]
    server.query_response=lambda body:{'data':[]}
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
    outcome=runtime.invite(t,factory)
    assert 'task' in outcome.get('settlement',{}),outcome
    assert outcome['settlement']['task']['result_code']=='invite_sent'
    code=outcome['preparation']['remark_code']
    table=sqlite3.connect(':memory:',check_same_thread=False);table.row_factory=sqlite3.Row
    table.execute('CREATE TABLE MSG(localId INTEGER PRIMARY KEY,MsgSvrID TEXT,Type INTEGER,IsSender INTEGER,CreateTime INTEGER,Sequence INTEGER,MsgServerSeq INTEGER,MsgSequence INTEGER,StrTalker TEXT,StrContent TEXT)')
    server.query_response=lambda body:{'data':[dict(row) for row in table.execute(body['sql']).fetchall()]}
    def on_request(path):
        server.raw_override=None
        if path=='/GetFriendAndChatRoomList':server.raw_override=json.dumps({'code':0,'data':[{'wxid':'wxid_customer_A','markname':code}]}).encode()
        if path=='/SendTextMsg':
            text=server.requests[-1][1]['msg'];created=int(time.time());seq=table.execute('SELECT COUNT(*) FROM MSG').fetchone()[0]+1
            before=getattr(server,'before_send',None)
            if before:before()
            seq=table.execute('SELECT COUNT(*) FROM MSG').fetchone()[0]+1
            table.execute('INSERT INTO MSG VALUES(?,?,?,?,?,?,?,?,?,?)',(seq,str(8000000000000000000+seq),1,1,created,created*1000+seq,0,seq,'wxid_customer_A',text))
            after=getattr(server,'after_send',None)
            if after:after()
            server.raw_override=b'{"SendTextMsg":"1"}'
    server.on_request=on_request
    binding=runtime.discover(t['id'], runtime.gateway.friend_list(runtime.process, runtime.scope).payload)
    # Clear the invite's ambiguous boundary second without changing production guards.
    time.sleep(1.05)
    return runtime,binding,table,server,w


def add_message(table,*,sender,text):
    seq=table.execute('SELECT COUNT(*) FROM MSG').fetchone()[0]+1
    created=int(time.time())
    table.execute('INSERT INTO MSG VALUES(?,?,?,?,?,?,?,?,?,?)',(seq,str(8000000000000000000+seq),1,sender,created,created*1000+seq,0,seq,'wxid_customer_A',text))


@pytest.mark.parametrize("photo_sequence", [2, 0], ids=["numbered", "preceding-customer-anchor"])
def test_sales_photo_without_customer_reply_is_recalled_once(
        human_runtime, monkeypatch, recovery_provider_factory, photo_sequence):
    from app.services.hook_business_time import aware, received_at

    runtime, binding, table, server, _ = human_runtime
    monkeypatch.setattr(get_settings(), "c3_recall_after_hours", 1)
    root = str(Path(__file__).resolve().parents[2] / "worker-client/omniauto-rpa")
    monkeypatch.setenv("C3_OMNIAUTO_ROOT", root)
    monkeypatch.setattr(get_settings(), "c3_omniauto_root", root)
    recovery_provider_factory("上次发您的实拍图看到了吗？", catalog_claim_kind="non_inventory")
    monkeypatch.setattr(c3_service, "get_ai_engine_adapter", RealOmniAutoAIEngineAdapter)

    add_message(table, sender=0, text="这台车有没有实拍图？")
    time.sleep(1.05)  # Distinct native seconds establish the order of an unnumbered photo.
    photo_time = int(time.time())
    table.execute("INSERT INTO MSG VALUES(?,?,?,?,?,?,?,?,?,?)", (
        2, "8000000000000000002", 3, 1, photo_time, photo_time * 1000 + 2,
        0, photo_sequence, binding["peer_wxid"], "<msg><img/></msg>"))
    first = runtime.sync(binding)
    assert first["history_ready"] and first["message_batch"] is None
    with SessionLocal() as db:
        conversation = db.get(Conversation, binding["conversation_id"])
        photo = db.get(MessageEvent, first["message_event_ids"][-1])
        assert photo.message_type == "image" and photo.raw_payload["sender_source"] == "human"
        assert conversation.status == "sales_replied_waiting_user"
        due = received_at(photo) + timedelta(hours=1)
        assert aware(conversation.next_recall_at) == due

    with monkeypatch.context() as timer:
        timer.setattr(wechat_service, "utcnow", lambda: due - timedelta(seconds=1))
        assert runtime.sync(binding)["message_batch"] is None
        timer.setattr(wechat_service, "utcnow", lambda: due)
        batch_id = runtime.sync(binding)["message_batch"]["batch_id"]
    time.sleep(max(0, photo_time + 1 - time.time()))  # The echo is a later, numbered native message.
    sent = drive_reply(runtime, binding, batch_id)["sends"]
    assert len(sent) == 1 and sent[0]["local_send_observed"]
    assert not drive_reply(runtime, binding, batch_id)["sends"]
    assert not runtime.sync(binding)["message_batch"]
    wire = [r[1]["msg"] for r in server.requests if r[0] == "/SendTextMsg"]
    with SessionLocal() as db:
        assert list(db.scalars(select(MessageBatch.id))) == [batch_id]
        assert db.get(MessageBatch, batch_id).trigger_type == "recall"
        assert db.scalar(select(HumanReplyReminder.id)) is None
        action = db.scalars(select(ReplyAction).where(ReplyAction.batch_id == batch_id)).one()
        assert wire == [action.reply_text] and action.status == "sent"
        baseline = action.ai_payload["native_send_identity"]["native_history_baseline"]
        assert int(baseline["anchor"]["MsgSequence"]) == photo_sequence
        assert int(baseline["msg_sequence"]) == max(1, photo_sequence)
        ack = db.scalars(select(SentAck).where(SentAck.reply_action_id == action.id)).one()
        assert ack.send_result == "sent"
        echo = db.scalars(select(MessageEvent).where(MessageEvent.content == action.reply_text)).one()
        assert int(echo.raw_payload["ordering_fields"]["MsgSequence"]) > int(baseline["msg_sequence"])
        assert echo.raw_payload["ai_reply_action_id"] == action.id and echo.raw_payload["sender_source"] == "ai"
        assert db.get(Conversation, binding["conversation_id"]).recall_count == 1


@pytest.mark.parametrize("after_begin,new_message", [
    (False, None), (False, "customer"), (False, "sales"), (True, None),
])
def test_queued_recall_entering_quiet_never_reaches_wechat(
        human_runtime, monkeypatch, recovery_provider_factory, after_begin, new_message):
    runtime, binding, table, server, _ = human_runtime
    cfg = get_settings()
    monkeypatch.setattr(cfg, "c3_omniauto_root", str(Path(__file__).resolve().parents[2] / "worker-client/omniauto-rpa"))
    monkeypatch.setenv("C3_OMNIAUTO_ROOT", cfg.c3_omniauto_root)
    recovery_provider_factory("之前聊过的车，您最近还有想了解的吗？")
    monkeypatch.setattr(c3_service, "get_ai_engine_adapter", RealOmniAutoAIEngineAdapter)
    add_message(table, sender=0, text="我先看看")
    add_message(table, sender=1, text="好，先按您的节奏来")
    assert runtime.sync(binding)["history_ready"]
    with SessionLocal() as db:
        due = db.get(Conversation, binding["conversation_id"]).next_recall_at.replace(tzinfo=timezone.utc)
    time.sleep(max(0, (due - datetime.now(timezone.utc)).total_seconds()) + .05)
    batch_id = runtime.sync(binding)["message_batch"]["batch_id"]

    # Compress the calendar window only. Queueing, eligibility, timers and
    # send receipts still run on the real HTTP/SQLite path.
    limit = time.monotonic() + 30
    while runtime.batch_view(batch_id).get("processing"):
        assert time.monotonic() < limit
        runtime.wait(.05)
    start = datetime.now(timezone.utc) + timedelta(seconds=8 if after_begin else 0)
    end = start + timedelta(seconds=5)

    def short_quiet_period(at, settings):
        if at < end:
            return start, end
        return start + timedelta(days=1), end + timedelta(days=1)

    monkeypatch.setattr(recall_schedule, "quiet_period", short_quiet_period)
    began = []
    with monkeypatch.context() as wire:
        if after_begin:
            begin = HookFormalClient.native_send_begin

            def delayed_begin_response(*args, **kwargs):
                result = begin(*args, **kwargs)
                assert result["may_call_hook"] is True
                began.append(True)
                time.sleep(max(0, (start - datetime.now(timezone.utc)).total_seconds()) + .01)
                return result

            wire.setattr(HookFormalClient, "native_send_begin", delayed_begin_response)
        assert not drive_reply(runtime, binding, batch_id)["sends"]
    assert len(began) == int(after_begin)
    assert not runtime.active_flow_id
    assert not [r for r in server.requests if r[0] == "/SendTextMsg"]
    with SessionLocal() as db:
        conv = db.get(Conversation, binding["conversation_id"])
        assert conv.recall_count == conv.recall_daily_count == 0
        assert not conv.recall_cycle_id
        assert conv.next_recall_at.replace(tzinfo=timezone.utc) == end
        assert not db.scalars(select(SentAck).where(SentAck.send_result == "sent")).first()
    assert not runtime.sync(binding)["message_batch"]
    time.sleep(max(0, (end - datetime.now(timezone.utc)).total_seconds()) + .05)
    if new_message:
        add_message(table, sender=int(new_message == "sales"),
                    text="还有个问题" if new_message == "customer" else "我来接着处理")
    next_batch = runtime.sync(binding)["message_batch"]
    if new_message:
        assert not next_batch
        assert not [r for r in server.requests if r[0] == "/SendTextMsg"]
        return
    assert next_batch["batch_id"] != batch_id
    sends = drive_reply(runtime, binding, next_batch["batch_id"])["sends"]
    assert len(sends) == 1 and sends[0]["status"] == "sent"
    assert not drive_reply(runtime, binding, batch_id)["sends"]
    assert len([r for r in server.requests if r[0] == "/SendTextMsg"]) == 1
    with SessionLocal() as db:
        conv = db.get(Conversation, binding["conversation_id"])
        assert conv.recall_count == conv.recall_daily_count == 1
        assert len(list(db.scalars(select(SentAck).where(SentAck.send_result == "sent")))) == 1


def test_human_recall_ai_reply_human_again_and_one_reminder(human_runtime,monkeypatch,recovery_provider_factory):
    runtime,binding,table,server,w=human_runtime
    add_message(table,sender=0,text='请帮我看看车辆')
    add_message(table,sender=1,text='我来帮您确认，后续我负责')
    first=runtime.sync(binding);assert first['history_ready'] and first['message_batch'] is None, json.dumps(first,ensure_ascii=False)
    with SessionLocal() as db:
        conv=db.get(Conversation,binding['conversation_id'])
        assert conv.reply_ownership['owner']=='human'
        from app.services.dashboard.service import dashboard
        assert dashboard(db)['metrics']['human_pending_rounds'] == 0
        due=conv.next_recall_at.replace(tzinfo=timezone.utc)
    time.sleep(max(0,(due-datetime.now(timezone.utc)).total_seconds())+.05)
    recall=runtime.sync(binding);assert recall['message_batch'],recall
    bid=recall['message_batch']['batch_id']
    from app.models.base import utcnow
    monkeypatch.setattr(wechat_service,'utcnow',utcnow)
    monkeypatch.setenv('C3_OMNIAUTO_ROOT',str(Path(__file__).resolve().parents[2]/'worker-client/omniauto-rpa'))
    recovery_provider_factory('之前聊过购车的事情，您最近还有想了解的吗？可以按您的节奏慢慢聊。')
    monkeypatch.setattr(get_settings(),'c3_omniauto_root',str(Path(__file__).resolve().parents[2]/'worker-client/omniauto-rpa'))
    monkeypatch.setattr(c3_service,'get_ai_engine_adapter',RealOmniAutoAIEngineAdapter)
    result=drive_reply(runtime,binding,bid,max_wait_seconds=30)
    assert len(result['sends'])==1 and result['sends'][0]['local_send_observed'],result
    with SessionLocal() as db:
        conv=db.get(Conversation,binding['conversation_id'])
        assert conv.reply_ownership['owner']=='ai' and conv.reply_ownership['recall_streak']==1
        assert conv.recall_count==1
        assert dashboard(db)['metrics']['human_pending_rounds'] == 0
    # A real new customer fact (not replay or transcript replacement) resets
    # the silence streak, while the confirmed daily usage remains recorded.
    from app.models.base import utcnow
    from app.services.ai_adapter import MockOmniAutoAIEngineAdapter
    monkeypatch.setattr(wechat_service,"utcnow",utcnow)
    monkeypatch.setattr(c3_service,"get_ai_engine_adapter",MockOmniAutoAIEngineAdapter)
    add_message(table,sender=0,text='现在想看看五万元以内的车')
    next_turn=runtime.sync(binding);assert next_turn['message_batch'],next_turn
    reply=drive_reply(runtime,binding,next_turn['message_batch']['batch_id'],max_wait_seconds=30)
    assert len(reply['sends'])>=1 and all(x['local_send_observed'] for x in reply['sends']),reply
    add_message(table,sender=1,text='我接着处理，您先看我的介绍')
    runtime.sync(binding)
    add_message(table,sender=0,text='那具体情况请你再说一下')
    waiting=runtime.sync(binding);assert waiting['message_batch'] is None
    with SessionLocal() as db:
        conv=db.get(Conversation,binding['conversation_id']);row=db.scalar(select(HumanReplyReminder).where(HumanReplyReminder.closed_at.is_(None)))
        assert conv.reply_ownership['owner']=='human' and conv.reply_ownership['recall_streak']==0
        assert conv.recall_daily_count==1
        rid=row.id
        assert dashboard(db)['metrics']['human_pending_rounds'] == 1
        # Move only the round due time for this consumer check. The producer
        # timestamp and complete hour/night arithmetic have separate API tests.
        row.next_attempt_at=datetime.now(timezone.utc)-timedelta(seconds=1)
        db.get(Sales,conv.sales_id).feishu_user_id='ou_synthetic_runtime'
        db.commit()
    runtime.sync(binding)
    adapter=Adapter()
    monkeypatch.setattr(reminders,'next_daytime',lambda now:now)
    assert reminders.dispatch_reminder(rid,adapter=adapter)=='succeeded'
    assert reminders.dispatch_reminder(rid,adapter=adapter)=='not_due'
    assert len(adapter.calls)==1
    assert len([r for r in server.requests if r[0]=='/SendTextMsg'])==1+len(reply['sends'])


@pytest.mark.parametrize('interruption',['human_after','customer_before','customer_after','none'])
def test_first_recall_segment_ownership_uses_native_order_and_keeps_receipts(
        human_runtime,monkeypatch,recovery_provider_factory,interruption):
    runtime,binding,table,server,w=human_runtime
    add_message(table,sender=0,text='先了解一下')
    add_message(table,sender=1,text='销售先为您介绍')
    assert runtime.sync(binding)['history_ready']
    _run_recall_cycle(human_runtime,monkeypatch,recovery_provider_factory,interruption)


def _run_recall_cycle(human_runtime,monkeypatch,recovery_provider_factory,interruption):
    runtime,binding,table,server,w=human_runtime
    with SessionLocal() as db:
        previous_count=db.get(Conversation,binding['conversation_id']).recall_count
    with SessionLocal() as db:
        due=db.get(Conversation,binding['conversation_id']).next_recall_at.replace(tzinfo=timezone.utc)
    time.sleep(max(0,(due-datetime.now(timezone.utc)).total_seconds())+.05)
    recall=runtime.sync(binding);bid=recall['message_batch']['batch_id']
    from app.models.base import utcnow
    monkeypatch.setattr(wechat_service,'utcnow',utcnow)
    monkeypatch.setenv('C3_OMNIAUTO_ROOT',str(Path(__file__).resolve().parents[2]/'worker-client/omniauto-rpa'))
    monkeypatch.setattr(get_settings(),'c3_omniauto_root',str(Path(__file__).resolve().parents[2]/'worker-client/omniauto-rpa'))
    recovery_provider_factory(['之前聊过购车的事情，您最近还有想了解的吗？可以先告诉我您打算怎么用车，我再帮您梳理下一步要看的信息，也可以先了解一下您比较关注的用车需求。','如果目前还在考虑也没关系，可以按您的节奏慢慢聊。您有具体问题时随时告诉我，我会先确认情况再继续介绍，也会把目前能确认的情况和需要核实的信息分开说明。'])
    monkeypatch.setattr(c3_service,'get_ai_engine_adapter',RealOmniAutoAIEngineAdapter)
    def interrupt():
        server.before_send=server.after_send=None
        add_message(table,sender=1 if interruption=='human_after' else 0,text='这是一条新的人工回复' if interruption=='human_after' else '客户还有新问题')
    if interruption=='customer_before':server.before_send=interrupt
    elif interruption!='none':server.after_send=interrupt
    # Stop after the first physically sent segment to inspect the true cutover,
    # before a later normal poll applies the newly observed actors.
    deadline=time.monotonic()+30
    while time.monotonic()<deadline:
        view=runtime.batch_view(bid)
        if not view.get('processing'):break
        runtime.wait(.05)
    assert view['reply_action']['status']=='queued',view
    history=runtime.sync(binding,show_progress=False)
    first=runtime.reply_once(binding,{**view,'batch_id':bid},history=history)
    assert first['status']=='sent',first
    with SessionLocal() as db:
        conv=db.get(Conversation,binding['conversation_id'])
        assert conv.reply_ownership['owner']==('ai' if interruption in {'none','customer_after'} else 'human')
        assert conv.recall_count==previous_count+1
        assert db.scalar(select(SentAck)).send_result=='sent'
    runtime.sync(binding,show_progress=False)
    with SessionLocal() as db:
        conv=db.get(Conversation,binding['conversation_id'])
        actions=list(db.scalars(select(ReplyAction).where(ReplyAction.batch_id==bid).order_by(ReplyAction.segment_index)))
        assert len(actions)==2 and actions[0].status=='sent'
        if interruption!='none':assert actions[1].status in {'cancelled','superseded'},actions[1].status
        else:assert actions[1].status=='queued'
        assert conv.reply_ownership['owner']==('human' if interruption in {'human_after','customer_before'} else 'ai')
        if interruption=='customer_before':assert conv.reply_ownership['round_id']
        assert conv.reply_ownership['recall_streak']==(0 if interruption in {'customer_after','customer_before'} else previous_count+1)
        # Replayed original ACK cannot consume a second quota or change owner.
        before=dict(conv.reply_ownership);counts=(conv.recall_count,conv.recall_daily_count)
        replay=c3_service.sent_ack(db,reply_action_id=actions[0].id,payload=SimpleNamespace(),native_verified=True)
        assert replay['duplicated']
        assert conv.reply_ownership==before and (conv.recall_count,conv.recall_daily_count)==counts
        assert len(list(db.scalars(select(SentAck))))==previous_count+1
    assert len([r for r in server.requests if r[0]=='/SendTextMsg'])==previous_count+1
    if interruption!='none':
        terminal=runtime.batch_view(bid)
        assert terminal['reply_sequence']['terminal']
        with SessionLocal() as db:
            task=db.get(Task,first['task_id']);token=task.lease_fencing_token
        runtime.finish(first['task_id'],runtime.active_flow_id,token,binding['conversation_id'])


def test_three_confirmed_recalls_with_human_retake_exhaust_silence_quota(human_runtime,monkeypatch,recovery_provider_factory):
    # Compress three days into this loop; daily-limit=1 is covered separately.
    # Keep the real three-success silence limit and physical/ACK pipeline.
    monkeypatch.setattr(get_settings(),'c3_recall_daily_limit',3)
    runtime,binding,table,server,w=human_runtime
    add_message(table,sender=0,text='先看看')
    add_message(table,sender=1,text='我先处理')
    assert runtime.sync(binding)['history_ready']
    for _ in range(3):
        _run_recall_cycle(human_runtime,monkeypatch,recovery_provider_factory,'human_after')
    with SessionLocal() as db:
        conv=db.get(Conversation,binding['conversation_id'])
        assert conv.reply_ownership['owner']=='human' and conv.reply_ownership['recall_streak']==3
        assert conv.recall_count==3 and conv.recall_daily_count==3
        due=conv.next_recall_at.replace(tzinfo=timezone.utc)
    time.sleep(max(0,(due-datetime.now(timezone.utc)).total_seconds())+.05)
    # Allow daily headroom so this assertion specifically proves silence gating.
    monkeypatch.setattr(get_settings(),'c3_recall_daily_limit',4)
    assert runtime.sync(binding)['message_batch'] is None
    assert len([r for r in server.requests if r[0]=='/SendTextMsg'])==3


@pytest.mark.parametrize("customer_replies", [False, True], ids=["silent", "customer-replies"])
def test_lone_unnumbered_sales_text_recall(human_runtime, monkeypatch, recovery_provider_factory, customer_replies):
    from app.services.hook_business_time import aware, received_at

    runtime, binding, table, server, _ = human_runtime
    cfg = get_settings()
    monkeypatch.setattr(cfg, "c3_recall_after_hours", 1)
    root = str(Path(__file__).resolve().parents[2] / "worker-client/omniauto-rpa")
    monkeypatch.setenv("C3_OMNIAUTO_ROOT", root)
    monkeypatch.setattr(cfg, "c3_omniauto_root", root)
    recovery_provider_factory("上次聊的车，您最近还有什么想了解的？", catalog_claim_kind="non_inventory")
    monkeypatch.setattr(c3_service, "get_ai_engine_adapter", RealOmniAutoAIEngineAdapter)

    sales_time = int(time.time())
    table.execute("INSERT INTO MSG VALUES(?,?,?,?,?,?,?,?,?,?)", (
        1, "8000000000000000001", 1, 1, sales_time, sales_time * 1000, 0, 0,
        binding["peer_wxid"], "您还有哪些选车需求？"))
    first = runtime.sync(binding)
    assert first["history_ready"] and first["message_batch"] is None
    [sales_id] = first["message_event_ids"]
    repeat = runtime.sync(binding)
    assert repeat["message_event_ids"] == [sales_id] and not repeat["new_message_event_ids"]
    with SessionLocal() as db:
        sales = db.get(MessageEvent, sales_id)
        assert sales.raw_payload["sender_source"] == "human"
        conv = db.get(Conversation, binding["conversation_id"])
        due = received_at(sales) + timedelta(hours=1)
        assert aware(conv.next_recall_at) == due and aware(conv.last_sales_reply_at) == received_at(sales)
        assert conv.reply_ownership["owner"] == "human" and conv.reply_ownership["last_message_id"] == sales.id

    # Keep native seconds distinct. The new customer's message or simulated
    # send echo must be provably later than the zero-numbered sales message.
    time.sleep(max(0, sales_time + 1 - time.time()))
    if customer_replies:
        add_message(table, sender=0, text="想找一台家用车")
        answered = runtime.sync(binding)
        assert answered["history_ready"] and len(answered["new_message_event_ids"]) == 1
        with SessionLocal() as db:
            incoming = db.get(MessageEvent, answered["new_message_event_ids"][0])
            assert incoming.sender_role == "customer" and received_at(incoming) < due

    with monkeypatch.context() as timer:
        timer.setattr(wechat_service, "utcnow", lambda: due - timedelta(seconds=1))
        assert not runtime.sync(binding)["message_batch"]
        timer.setattr(wechat_service, "utcnow", lambda: due)
        result = runtime.sync(binding)
    restarted = HookFormalRuntime(runtime.client, runtime.credentials, runtime.gateway, runtime.prepared, runtime.private_root)
    if customer_replies:
        assert not result["message_batch"] and not restarted.sync(binding)["message_batch"]
        with SessionLocal() as db:
            conv = db.get(Conversation, binding["conversation_id"])
            assert conv.status == "waiting_sales_reply" and conv.next_recall_at is None
            assert db.scalar(select(MessageBatch.id)) is None
            assert db.scalar(select(SentAck.id)) is None
        assert not any(r[0] == "/SendTextMsg" for r in server.requests)
        return

    batch_id = result["message_batch"]["batch_id"]
    assert len(drive_reply(runtime, binding, batch_id)["sends"]) == 1
    assert not drive_reply(restarted, binding, batch_id)["sends"]
    assert not restarted.sync(binding)["message_batch"]
    with SessionLocal() as db:
        [batch] = db.scalars(select(MessageBatch)).all()
        [action] = db.scalars(select(ReplyAction)).all()
        [ack] = db.scalars(select(SentAck)).all()
        assert batch.id == batch_id and batch.trigger_type == "recall"
        assert action.batch_id == batch_id and action.status == "sent"
        assert ack.reply_action_id == action.id and ack.send_result == "sent"
        assert [r[1]["msg"] for r in server.requests if r[0] == "/SendTextMsg"] == [action.reply_text]
        echo = db.scalars(select(MessageEvent).where(MessageEvent.content == action.reply_text)).one()
        assert echo.raw_payload["sender_source"] == "ai" and echo.raw_payload["ai_reply_action_id"] == action.id
        assert db.get(Conversation, binding["conversation_id"]).recall_count == 1


def test_later_sales_text_moves_singleton_recall_due(human_runtime, monkeypatch):
    from app.services.hook_business_time import aware, received_at

    runtime, binding, table, _, _ = human_runtime
    monkeypatch.setattr(get_settings(), "c3_recall_after_hours", 1)
    start = int(time.time())
    due_times = []
    for index, body in enumerate(("您平时用车最大的需求是什么？", "有喜欢的车型也可以告诉我。"), start=1):
        created = start + index - 1
        time.sleep(max(0, created - time.time()))
        table.execute("INSERT INTO MSG VALUES(?,?,?,?,?,?,?,?,?,?)", (
            index, str(8000000000000000000 + index), 1, 1, created, created * 1000, 0, 0,
            binding["peer_wxid"], body))
        synchronized = runtime.sync(binding)
        assert synchronized["history_ready"] and not synchronized["message_batch"]
        [mid] = synchronized["new_message_event_ids"]
        with SessionLocal() as db:
            msg = db.get(MessageEvent, mid)
            conv = db.get(Conversation, binding["conversation_id"])
            assert msg.raw_payload["sender_source"] == "human"
            assert aware(conv.last_sales_reply_at) == received_at(msg)
            assert aware(conv.next_recall_at) == received_at(msg) + timedelta(hours=1)
            due_times.append(aware(conv.next_recall_at))
    first_due, latest_due = due_times
    assert latest_due > first_due
    monkeypatch.setattr(wechat_service, "utcnow", lambda: first_due)
    assert not runtime.sync(binding)["message_batch"]
    monkeypatch.setattr(wechat_service, "utcnow", lambda: latest_due)
    batch_id = runtime.sync(binding)["message_batch"]["batch_id"]
    with SessionLocal() as db:
        [batch] = db.scalars(select(MessageBatch)).all()
        assert batch.id == batch_id and batch.trigger_type == "recall"
