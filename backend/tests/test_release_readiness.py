"""Release policy against real task creation and PostgreSQL state, without mutating queued work."""
import pytest
from sqlalchemy import select, text
from app.core.database import Base, SessionLocal, engine
from app.models.task import Task, TaskEvent
from app.models.worker import Worker
from app.services.release_readiness import release_readiness
from test_worker_client_api import _create_worker, _bind_worker, _heartbeat, _create_sales, _create_lead, _first_task


def setup_function():
    Base.metadata.drop_all(bind=engine)
    Base.metadata.create_all(bind=engine)


def test_real_queued_task_is_preserved_and_execution_facts_block():
    worker = _create_worker('Release gate synthetic worker')
    _bind_worker(worker)
    _heartbeat(worker, run_status='paused')
    _create_sales(worker['id'])
    _create_lead('Release gate synthetic lead', '13800000064')
    task = _first_task()
    with SessionLocal() as db:
        before = dict(db.execute(text('select * from tasks where id=:id'), {'id': task['id']}).mappings().one())
        assert before['status'] == 'pending'
        ready = release_readiness(db)
        assert ready['ready'] and ready['preserved_queued_tasks'] == 1
        assert dict(db.execute(text('select * from tasks where id=:id'), {'id': task['id']}).mappings().one()) == before
        row = db.get(Task, task['id'])
        row.status = 'blocked'; row.block_code = 'SALES_WORKER_NOT_BOUND'; db.flush()
        assert release_readiness(db)['ready']
        event = TaskEvent(task_id=row.id, event_type='claimed')
        db.add(event); db.flush()
        assert release_readiness(db)['task_blockers'] == {'TASK_EXECUTION_HISTORY': 1}
        db.delete(event); row.status='completed'; row.lease_owner_client_instance_id='stale-owner'; db.flush()
        assert release_readiness(db)['task_blockers'] == {'TASK_LEASE_REMAINS': 1}
        row.lease_owner_client_instance_id=None; db.flush()
        assert release_readiness(db)['ready']
        current_worker = db.get(Worker, worker['id'])
        current_worker.run_status='faulted'; db.flush()
        assert release_readiness(db)['ready']  # Retain fault state; no intake or execution.
        current_worker.run_status='running'; db.flush()
        assert release_readiness(db)['worker_blockers'] == 1
        current_worker.run_status='faulted'
        current_worker.inflight_flow_state={'flow_id':'synthetic-active'}; db.flush()
        assert release_readiness(db)['worker_blockers'] == 1


def test_unstarted_ownership_unblock_is_preserved_without_execution():
    from app.services.task_ownership import synchronize_unstarted_task
    from app.services.task_service import SYSTEM_TASK_LEASE_ACTOR
    worker = _create_worker('Unblock release synthetic worker')
    _bind_worker(worker)
    _heartbeat(worker, run_status='paused')
    _create_sales(worker['id'])
    _create_lead('Unblock release synthetic lead', '13800000065')
    task = _first_task()
    with SessionLocal() as db:
        row = db.get(Task, task['id'])
        executor = db.get(Worker, worker['id'])
        executor.enabled = False
        assert synchronize_unstarted_task(db, row, SYSTEM_TASK_LEASE_ACTOR, executors={executor.id: executor})
        db.flush()
        executor.enabled = True
        assert synchronize_unstarted_task(db, row, SYSTEM_TASK_LEASE_ACTOR, executors={executor.id: executor})
        db.flush()
        events = list(db.scalars(select(TaskEvent).where(TaskEvent.task_id == row.id)))
        assert {event.event_type for event in events} == {'created', 'blocked', 'unblocked'}
        snapshots = lambda: {table: [dict(r) for r in db.execute(text('select * from ' + table)).mappings()]
                             for table in ('tasks', 'task_events', 'workers')}
        before = snapshots()
        assert release_readiness(db)['ready']
        assert release_readiness(db)['preserved_queued_tasks'] == 1
        assert snapshots() == before
        event = next(event for event in events if event.event_type == 'unblocked')
        for key, value in [('from_status', None), ('from_status', 'running'),
                           ('to_status', None), ('to_status', 'running'),
                           ('result_code', 'unknown'), ('error_code', 'unknown'),
                           ('current_step', 'send'), ('block_code', 'unknown')]:
            original = getattr(event, key)
            setattr(event, key, value); db.flush()
            assert release_readiness(db)['task_blockers'] == {'TASK_EXECUTION_HISTORY': 1}
            setattr(event, key, original); db.flush()
        from app.models.base import utcnow
        for key, value, expected in [('claimed_at', utcnow(), 'TASK_EXECUTION_HISTORY'),
                                    ('lease_fencing_token', 1, 'TASK_EXECUTION_HISTORY'),
                                    ('lease_owner_worker_id', worker['id'], 'TASK_LEASE_REMAINS')]:
            original = getattr(row, key)
            setattr(row, key, value); db.flush()
            assert release_readiness(db)['task_blockers'] == {expected: 1}
            setattr(row, key, original); db.flush()
        from app.models.task import TaskEvidence
        evidence = TaskEvidence(task_id=row.id, evidence_type='screenshot')
        db.add(evidence); db.flush()
        assert release_readiness(db)['task_blockers'] == {'TASK_EXECUTION_HISTORY': 1}
        db.delete(evidence); db.flush()
        db.add(TaskEvent(task_id=row.id, event_type='claimed')); db.flush()
        assert release_readiness(db)['task_blockers'] == {'TASK_EXECUTION_HISTORY': 1}
