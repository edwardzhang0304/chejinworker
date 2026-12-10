"""Run once against a freshly migrated private PostgreSQL clock_recovery_test."""
from datetime import datetime, timedelta, timezone
import json
import os
import resource
import subprocess
import sys
import time

from sqlalchemy import event, func, select, text
import sqlalchemy

from app.core.database import engine, SessionLocal
from app.models.c3 import Conversation, HumanReplyReminder
from app.models.wechat import MessageEvent, WechatSessionBinding
from app.models.worker import Worker
from app.services.hook_business_time import received_at, restore_pending_clocks


START = datetime(2026, 1, 1, tzinfo=timezone.utc)
N = 7004
MESSAGES = 137


def peak_mib():
    return resource.getrusage(resource.RUSAGE_SELF).ru_maxrss / (1024**2 if sys.platform == 'darwin' else 1024)


def seed():
    with SessionLocal.begin() as db:
        assert not db.scalar(select(func.count()).select_from(WechatSessionBinding))
        db.add(Worker(id='w', worker_name='synthetic', worker_token_hash='unused', worker_token_encrypted='unused'))
        db.flush()
        ids = [str(i) for i in range(MESSAGES)]
        db.add(WechatSessionBinding(id='b', conversation_id='conv', display_name='synthetic', worker_id='w',
            native_self_wxid='synthetic', native_context={'actor_applied_message_ids': ids}))
        db.add(Conversation(conversation_id='conv'))
        db.flush()
        for mid in ids:
            db.add(MessageEvent(id=mid, conversation_id='conv', binding_id='b', worker_id='w', read_run_id='run',
                rpa_session_key='test', dedupe_key=mid, sender_role='customer', message_type='text',
                ingested_at=START+timedelta(days=1)))
        db.add(HumanReplyReminder(conversation_id='conv', first_message_id='0',
            started_at=START, next_attempt_at=START))
        db.execute(text("""
            INSERT INTO hook_history_receipts
              (id,capture_id,worker_id,binding_id,payload_digest,payload_json,result_json,created_at)
            SELECT i::text,i::text,'w','b',md5(i::text),
                   json_build_object('chat', repeat(md5(i::text),4096)),
                   json_build_object('message_event_ids',json_build_array((i % :m)::text),
                                     'other',repeat('x',4096)),
                   CAST(:start AS timestamptz) + (:n-i)*interval '1 second'
            FROM generate_series(0, :n-1) AS i
        """), dict(m=MESSAGES,n=N,start=START))


def receipt_signature(db):
    return db.execute(text("""
        SELECT count(*), md5(string_agg(md5(row_to_json(r)::text), '' ORDER BY id))
        FROM hook_history_receipts r
    """)).one()


def child(crash):
    writes = 0
    peaks = []
    baseline = peak_mib()

    @event.listens_for(engine, 'after_cursor_execute')
    def observe(conn, cursor, statement, params, ctx, many):
        nonlocal writes
        if 'FROM hook_history_receipts' in statement:
            assert 'payload_json' not in statement and ctx.execution_options['yield_per'] == 64
            assert cursor.name  # psycopg server-side cursor
        if statement.startswith('UPDATE message_events'):
            writes += 1
            if writes % 10 == 0:
                peaks.append(round(peak_mib(), 1))
            if crash and writes == 50:
                os._exit(75)

    before = time.monotonic()
    assert restore_pending_clocks() == {'examined':1,'recovered':1,'failed':0}
    assert writes >= 50
    assert restore_pending_clocks()['examined'] == 0
    print(json.dumps(dict(version=sqlalchemy.__version__, seconds=round(time.monotonic()-before,2),
        baseline=baseline, peak=peak_mib(), sampled_peaks=peaks)))
    assert peak_mib() - baseline < 96


def check():
    seed()
    with SessionLocal() as db:
        signature = receipt_signature(db)
    assert signature[0] == N
    child_cmd = [sys.executable, __file__]
    assert subprocess.run(child_cmd+['crash'], timeout=120).returncode == 75
    with SessionLocal() as db:
        ctx = db.get(WechatSessionBinding, 'b').native_context
        assert ctx.get('business_clock_repair_claim') and 'business_clock_version' not in ctx
        assert all(not m.raw_payload for m in db.scalars(select(MessageEvent)))
    subprocess.run(child_cmd+['recover'], check=True, timeout=120)
    with SessionLocal() as db:
        expected = [START+timedelta(seconds=N-(i+(N-1-i)//MESSAGES*MESSAGES)) for i in range(MESSAGES)]
        messages = list(db.scalars(select(MessageEvent)))
        assert len(messages) == MESSAGES
        assert all(received_at(m) == expected[int(m.id)] for m in messages)
        assert db.get(Conversation,'conv').last_inbound_at == max(expected)
        reminder = db.scalar(select(HumanReplyReminder))
        assert reminder.started_at == expected[0]
        assert reminder.next_attempt_at == expected[0]+timedelta(hours=1)
        assert db.get(WechatSessionBinding,'b').native_context['business_clock_version'] == 1
        assert signature == receipt_signature(db)
        print('verified', signature, 'latest_customer_utc', max(expected).isoformat())


if __name__ == '__main__':
    if engine.dialect.name != 'postgresql' or engine.url.database != 'clock_recovery_test':
        raise SystemExit('requires dedicated PostgreSQL clock_recovery_test')
    if len(sys.argv) == 1:
        check()
    else:
        child(sys.argv[1]=='crash')
