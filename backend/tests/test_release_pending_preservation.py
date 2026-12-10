"""Release inspection preserves untouched native work and rejects execution facts."""
import pytest
from sqlalchemy import select, text
from app.core.database import Base, SessionLocal, engine
from app.models.base import utcnow
from app.models.worker import Worker
from app.models.task import Task, TaskEvent
from app.models.wechat import WechatSessionBinding
from app.models.c3 import Conversation, MessageBatch, ReplyAction, SentAck
from app.services.release_readiness import release_readiness
from app.services.c3_service import claim_message_batch_generation


def setup_function():
    Base.metadata.drop_all(bind=engine)
    Base.metadata.create_all(bind=engine)


def seed(db, reply=False, segments=1):
    w=Worker(worker_name='Synthetic paused worker',worker_token_hash='synthetic',worker_token_encrypted='synthetic',run_status='paused')
    db.add(w);db.flush()
    c=Conversation(worker_id=w.id);db.add(c);db.flush()
    binding=WechatSessionBinding(worker_id=w.id,conversation_id=c.conversation_id,display_name='Synthetic customer',native_self_wxid='synthetic_self',native_peer_wxid='synthetic_peer',bind_status='bound',allow_listening=True)
    db.add(binding)
    b=MessageBatch(conversation_id=c.conversation_id,status='reply_action_created' if reply else 'collecting',active=True,ai_request_snapshot={'model_query_contract':'vehicle_need_v3'})
    db.add(b);db.flush()
    actions=[];task=None
    if reply:
        for n in range(1,segments+1):
            a=ReplyAction(batch_id=b.id,conversation_id=c.conversation_id,status='queued',current=n==1,segment_index=n,segment_count=segments,reply_text='Synthetic reply',predecessor_reply_action_id=actions[-1].id if actions else None)
            db.add(a);db.flush();actions.append(a)
        task=Task(task_type='chat_reply',status='pending',worker_id=w.id,reply_action_id=actions[0].id)
        db.add(task);db.flush()
    return w,b,binding,actions,task


def snapshot(db):
    return {t:[dict(r) for r in db.execute(text('select * from '+t)).mappings()]
            for t in ('workers','tasks','task_events','wechat_session_bindings','conversations','message_batches','reply_actions','sent_acks')}


def test_untouched_native_reply_retains_all_records_across_inspection():
    segments=1
    with SessionLocal() as db:
        seed(db,reply=True,segments=segments)
        before=snapshot(db)
        r=release_readiness(db)
        assert r['ready'] and r['preserved_queued_tasks']==1
        assert snapshot(db)==before


@pytest.mark.parametrize('field,value',[
    ('claimed_at','time'),('lease_fencing_token',1),('lease_owner_worker_id','worker'),
    ('lease_owner_client_instance_id','client'),('lease_expires_at','time'),
    ('current_step','send'),('original_task_id','retry'),('status','running'),
])
def test_claimed_or_retried_reply_task_cannot_pass(field,value):
    with SessionLocal() as db:
        *_,task=seed(db,reply=True)
        setattr(task,field,utcnow() if value=='time' else value);db.flush()
        assert not release_readiness(db)['ready']


@pytest.mark.parametrize('field,value',[
    ('status','sending'),('status','unknown_send_result'),('status','sent'),
    ('send_token','permit'),('claimed_by_worker_id','worker'),('claimed_task_id','task'),
    ('sending_claimed_at','time'),('sent_at','time'),('ai_payload',{'native_send_identity':{'task_id':'original'}}),
    ('current',False),('deleted_at','time'),('pre_send_fact_checkpoint',{'facts':'checked'}),
])
def test_any_segment_execution_or_unknown_result_blocks(field,value):
    with SessionLocal() as db:
        _,_,_,actions,_=seed(db,reply=True)
        setattr(actions[-1],field,utcnow() if value=='time' else value);db.flush()
        assert not release_readiness(db)['ready']


def test_ack_execution_event_missing_segment_and_wrong_owner_block():
    with SessionLocal() as db:
        w,b,bind,actions,t=seed(db,reply=True)
        before=snapshot(db)
        for row in [TaskEvent(task_id=t.id,event_type='claimed'),
                    SentAck(reply_action_id=actions[0].id,task_id=t.id,worker_id=w.id,send_token='synthetic',send_result='unknown',action_phase='send')]:
            db.add(row);db.flush();assert not release_readiness(db)['ready'];db.delete(row);db.flush()
        assert snapshot(db)==before
        t.worker_id=None;db.flush();assert not release_readiness(db)['ready'];t.worker_id=w.id
        actions[-1].segment_count=3;db.flush();assert not release_readiness(db)['ready']


def test_collecting_native_input_waits_for_client_even_after_restart():
    with SessionLocal() as db:
        w,b,*_=seed(db)
        before=snapshot(db)
        assert release_readiness(db)['ready']
        assert release_readiness(db)['preserved_collecting_batches']==1
        result=claim_message_batch_generation(db,batch_id=b.id)
        assert result['run'] is False and result['suggested_action']=='wait_worker_resume'
        assert snapshot(db)==before
        db.commit();bid=b.id
    with SessionLocal() as db:
        before=snapshot(db)
        assert release_readiness(db)['ready']
        assert claim_message_batch_generation(db,batch_id=bid)['run'] is False
        assert snapshot(db)==before


@pytest.mark.parametrize('field,value',[
    ('status','generating'),('status','retry_wait'),('generation_attempt_count',1),
    ('generation_capacity_wait_count',1),('generation_started_at','time'),('generated_at','time'),
    ('ai_request_snapshot',{'request':'started'}),('ai_response_snapshot',{'result':'unknown'}),
    ('deleted_at','time'),('superseded_by_batch_id','other'),('retryable',True),('error_code','unknown')])
def test_started_or_inconsistent_batch_blocks(field,value):
    with SessionLocal() as db:
        _,b,*_=seed(db)
        setattr(b,field,utcnow() if value=='time' else value);db.flush()
        assert not release_readiness(db)['ready']


@pytest.mark.parametrize('field,value',[
    ('run_status','running'),('local_lock_summary',{'locked':True,'expired':True}),
    ('inflight_flow_state',{'status':'active'}),('current_task','task')])
def test_exit_and_expired_lock_are_not_silently_inferred(field,value):
    with SessionLocal() as db:
        w,*_=seed(db)
        setattr(w,field,value);db.flush()
        assert not release_readiness(db)['ready']


def test_non_native_binding_cannot_preserve_batch():
    with SessionLocal() as db:
        _,_,bind,*_=seed(db)
        bind.native_self_wxid=None;db.flush();assert not release_readiness(db)['ready']


@pytest.mark.parametrize('segments',[2,3])
def test_segmented_reply_stays_blocked_until_sequence_support_is_verified(segments):
    with SessionLocal() as db:
        seed(db,reply=True,segments=segments)
        assert not release_readiness(db)['ready']
