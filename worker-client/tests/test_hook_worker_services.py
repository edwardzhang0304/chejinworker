"""Original TaskRunner threads, real HTTP/SQLite; Windows/DLL facts are fixtures."""
from dataclasses import replace
from datetime import datetime, timezone
import json
import threading
import time
from types import SimpleNamespace

import pytest

from test_hook_gateway import lab
from test_hook_backend import peer as backend_peer
from test_hook_connection import setup, callback
from chejin_worker_client import storage
from chejin_worker_client.emergency_stop import reset_emergency_stop_for_tests, emergency_stop_requested
from chejin_worker_client.hook_projection import NativeProjectionStore
from chejin_worker_client.hook_worker_services import HookWorkerServices
from chejin_worker_client.models import Binding, WorkerProfile
from chejin_worker_client.task_runner import TaskRunner


def until(predicate, seconds=3):
    deadline = time.monotonic() + seconds
    while time.monotonic() < deadline:
        if predicate():
            return
        time.sleep(.01)
    assert predicate()


@pytest.fixture
def runtime(lab, backend_peer):
    reset_emergency_stop_for_tests()
    manager, credentials, state, response = setup(lab, backend_peer)
    # Business-enabled startup now also validates the authenticated UTC field.
    # Supply the real heartbeat shape, rather than omitting its clock metadata.
    heartbeat = json.loads(backend_peer.body)
    heartbeat['data']['last_heartbeat_at'] = datetime.now(timezone.utc).isoformat()
    backend_peer.body = json.dumps(heartbeat).encode()
    backend_peer.live_heartbeat_time = True
    services = HookWorkerServices(manager, NativeProjectionStore(max_projection_bytes=65536, max_entries=20),
        intake_interval_seconds=.02, projection_batch_size=3)
    profiles, errors, statuses, posted = [], [], [], []
    def set_status(binding, status, **kwargs):
        posted.append(status)
        return WorkerProfile(binding.worker_id, "Synthetic", status)
    def prohibited(*args, **kwargs):
        pytest.fail("Hook lifecycle entered an OCR/vision/physical business path")
    runner = TaskRunner(SimpleNamespace(set_run_status=set_status, get_vision_credential=prohibited),
        SimpleNamespace(probe=prohibited), on_profile=profiles.append, on_status=statuses.append,
        on_step=prohibited, on_task=prohibited, on_result=prohibited, on_error=errors.append,
        hook_services=services)
    runner.poll_interval_seconds=.04
    runner._maybe_cleanup_artifacts=lambda **kwargs:None
    binding=Binding(credentials.worker_id, credentials.worker_token, credentials.client_instance_id, 'paused')
    storage.save_binding(binding)
    try:
        yield runner, services, binding, profiles, errors, statuses, posted, response
    finally:
        runner.stop_for_update(5)
        reset_emergency_stop_for_tests()


def projected_count():
    with storage.db_connection() as conn:
        if conn.execute("SELECT 1 FROM sqlite_master WHERE name='hook_observation_projection'").fetchone() is None:
            return 0
        return conn.execute('SELECT COUNT(*) FROM hook_observation_projection').fetchone()[0]


@pytest.mark.parametrize('entry', ['heartbeat', 'business', 'status_sync'])
def test_revoked_binding_stops_once_keeps_evidence_and_late_error_cannot_clear_new_binding(runtime, backend_peer, entry):
    from chejin_worker_client.api import ApiError
    runner, services, binding, _, errors, statuses, *_ = runtime
    runner.binding = binding
    services.attach(binding, runner._hook_persistence_failed)
    runner.tick_once()
    callback(services.connection)
    with storage.db_connection() as db:
        original = tuple(db.execute('SELECT * FROM hook_raw_inbox').fetchone())
    def revoked(*args, **kwargs):
        raise ApiError('WORKER_TOKEN_INVALID', 'invalid', 401)
    if entry == 'heartbeat':
        backend_peer.status, backend_peer.body = 401, b'{"code":"WORKER_TOKEN_INVALID"}'
        runner.tick_once()
    elif entry == 'business':
        services.dispatcher = SimpleNamespace(tick=revoked, interval_seconds=.01)
        services.business_loop(runner, lambda _: None)
    else:
        runner.api.set_run_status = revoked
        runner._pending_run_status_sync = 'paused'
        runner._sync_pending_run_status(force=True)
    assert statuses.count('invalid') == 1 and runner.stop_event.is_set()
    assert errors[-1] == '绑定已失效，请重新绑定。'
    assert not runner._can_start_new_flow()
    assert runner._handle_binding_invalid(ApiError('WORKER_TOKEN_INVALID', 'invalid', 401), binding)
    assert statuses.count('invalid') == 1
    with storage.db_connection() as db:
        assert tuple(db.execute('SELECT * FROM hook_raw_inbox').fetchone()) == original
    runner.binding = Binding(binding.worker_id, 'new-token', 'new-instance', 'paused')
    runner.stop_event.clear()
    assert runner._handle_binding_invalid(ApiError('WORKER_TOKEN_INVALID', 'invalid', 401), binding)
    assert not runner.stop_event.is_set() and statuses.count('invalid') == 1


def test_rebind_waits_for_old_writer_before_resetting_runtime(runtime):
    from chejin_worker_client.api import ApiError
    runner, services, binding, *_ = runtime
    runner.binding = binding
    services.attach(binding, runner._hook_persistence_failed)
    runner._handle_binding_invalid(ApiError('WORKER_TOKEN_INVALID', 'invalid', 401), binding)
    release = threading.Event()
    writer = threading.Thread(target=lambda: release.wait(3))
    runner.hook_business_thread = writer
    writer.start()
    try:
        with pytest.raises(RuntimeError, match='正在保存原任务记录'):
            runner.ensure_binding_restart_ready()
        assert services._credentials is not None
    finally:
        release.set()
        writer.join(3)
    runner.ensure_binding_restart_ready()
    assert services._credentials is None


def test_drained_rebind_resets_dispatcher_memory_but_keeps_disk_journals(runtime, tmp_path):
    from chejin_worker_client.api import ApiError
    from chejin_worker_client.hook_dispatcher import HookBusinessDispatcher
    runner, services, binding, *_ = runtime
    dispatcher = HookBusinessDispatcher(None, tmp_path, None, None,
        automatic_transcription_disabled=lambda: True)
    services.dispatcher = dispatcher
    dispatcher.runtime = SimpleNamespace(account={'self_wxid':'wxid_A', 'account_epoch':'epoch-A'})
    dispatcher._reconciled = True
    import time
    dispatcher._sync_cache['A'] = ((0,0), time.monotonic(), {'synthetic': 'old message'})
    evidence = tmp_path / 'permit.json'
    evidence.write_text('{"account_epoch":"epoch-A","result":"unknown"}')
    runner.binding = binding
    services.attach(binding, runner._hook_persistence_failed)
    runner._handle_binding_invalid(ApiError('WORKER_TOKEN_INVALID', 'invalid', 401), binding)
    runner.ensure_binding_restart_ready()
    assert dispatcher.runtime is None and not dispatcher._reconciled and not dispatcher._sync_cache
    assert evidence.read_text() == '{"account_epoch":"epoch-A","result":"unknown"}'


def test_late_status_ack_and_draining_fault_cannot_restore_revoked_binding(runtime):
    from chejin_worker_client.api import ApiError
    runner, _, binding, profiles, _, statuses, *_ = runtime
    runner.binding = binding
    def delayed_ack(*args, **kwargs):
        runner._handle_binding_invalid(ApiError('WORKER_TOKEN_INVALID', 'invalid', 401), binding)
        storage.clear_binding()  # Existing GUI invalid handler.
        return WorkerProfile(binding.worker_id, 'Synthetic', 'paused')
    runner.api.set_run_status = delayed_ack
    runner._pending_run_status_sync = 'paused'
    runner._sync_pending_run_status(force=True)
    runner._preserve_stopped_run_status('faulted')
    assert storage.load_binding() is None
    assert statuses == ['invalid'] and not profiles
    assert runner.stop_event.is_set()


def test_original_supervisor_receives_and_projects_while_paused_without_ocr_or_business(runtime, lab):
    runner, services, binding, profiles, errors, _, posted, _ = runtime
    runner.start(binding)
    until(lambda: services.connection.prepared is not None)
    callback(services.connection)
    until(lambda: projected_count()==1)
    until(lambda: runner.post_update_runtime_health_snapshot()['ready'])
    health=runner.post_update_runtime_health_snapshot()
    assert health['required_threads']==['task_runner','thread_monitor','hook_intake']
    assert runner.c2_thread is None and binding.run_status=='paused'
    assert profiles and not errors and set(posted)<={'paused'}
    assert all(path in {'/IsLoginStatus','/ConfigureMsgReciveFullURL'} for path, *_ in lab[0].requests)
    runner.stop_for_update(5)
    assert services.connection.prepared is None
    assert not runner.thread.is_alive() and not runner.hook_intake_thread.is_alive()
    assert projected_count()==1


def test_manual_login_wait_is_installation_healthy_and_requires_no_c2(runtime, lab):
    runner, services, binding, _, errors, statuses, *_ = runtime
    lab[0].login_status='0'
    runner.start(binding)
    until(lambda:'waiting_wechat' in statuses)
    until(lambda:runner.post_update_runtime_health_snapshot()['ready'])
    assert not errors and services.connection.prepared is None
    lab[0].login_status='3'
    until(lambda:services.connection.prepared is not None)
    callback(services.connection)
    until(lambda:projected_count()==1)
    assert not errors


def test_backend_outage_keeps_passive_approved_receiver_and_paused_status(runtime, backend_peer):
    runner, services, binding, _, errors, statuses, *_=runtime
    runner.start(binding)
    until(lambda:services.connection.prepared is not None)
    backend_peer.server_close()
    until(lambda:'connecting' in statuses)
    callback(services.connection)
    until(lambda:projected_count()==1)
    assert binding.run_status=='paused' and not errors
    assert runner.post_update_runtime_health_snapshot()['ready']


def test_normal_stop_drains_a_callback_commit_without_deleting_raw_evidence(runtime, monkeypatch):
    runner, services, binding, *_=runtime
    runner.start(binding)
    until(lambda:services.connection.prepared is not None)
    entered, allow_commit = threading.Event(), threading.Event()
    persist=services.connection.inbox.persist
    def delayed(raw, scope):
        entered.set()
        assert allow_commit.wait(3)
        return persist(raw, scope)
    monkeypatch.setattr(services.connection.inbox,'persist',delayed)
    failures=[]
    def call():
        try:callback(services.connection)
        except BaseException as exc:failures.append(exc)
    sending=threading.Thread(target=call);sending.start()
    assert entered.wait(2)
    runner.stop()
    assert runner.thread.is_alive()  # Still draining the actual server writer.
    allow_commit.set();sending.join(3)
    until(lambda:not runner.thread.is_alive())
    assert not failures and services.connection.prepared is None
    with storage.db_connection() as conn:
        assert conn.execute('SELECT COUNT(*) FROM hook_raw_inbox').fetchone()[0]==1


def test_slow_heartbeat_never_undoes_a_newer_manual_pause(runtime, monkeypatch, backend_peer):
    runner, services, binding, profiles, errors, _, posted, _=runtime
    runner.binding=binding
    services.attach(binding, runner._hook_persistence_failed)
    payload=json.loads(backend_peer.body);payload['data']['run_status']='running'
    backend_peer.body=json.dumps(payload).encode()
    binding.run_status='running';storage.save_binding(binding)
    original=services.connection.prepare
    def pause_during_response(*args):
        prepared=original(*args)
        assert runner.set_run_status('paused')
        return prepared
    monkeypatch.setattr(services.connection,'prepare',pause_during_response)
    runner.tick_once()
    assert binding.run_status=='paused' and storage.load_binding().run_status=='paused'
    assert profiles[-1].run_status=='paused' and posted==['paused'] and not errors


def test_dead_registered_receiver_fails_original_health_and_closes_new_work(runtime):
    runner, services, binding, *_=runtime
    runner.binding=binding
    services.attach(binding, runner._hook_persistence_failed)
    runner.tick_once()
    manager=services.connection
    manager._receiver.shutdown();manager._receiver_thread.join(2)
    assert not services.health_snapshot()['ready']
    runner.tick_once()
    assert emergency_stop_requested() and binding.run_status=='paused'
    assert not runner._can_start_new_flow()
    assert runner.post_update_runtime_health_snapshot()['startup_failures']==['hook_intake']


def test_changed_wechat_faults_original_worker_and_keeps_old_raw_account(runtime, lab):
    runner, services, binding, _, errors, _, _, response=runtime
    runner.binding=binding
    services.attach(binding,runner._hook_persistence_failed)
    runner.tick_once()
    original=services.connection.prepared
    callback(services.connection)
    lab[0].wxid='wxid_sales_B';response(blocked=True,rebind=True)
    runner.tick_once()
    assert binding.run_status=='faulted' and services.connection.prepared is None
    assert not runner._can_start_new_flow() and len(errors)==1
    with storage.db_connection() as conn:
        assert conn.execute('SELECT self_wxid FROM hook_raw_inbox').fetchone()[0]==original.account.self_wxid


def test_local_health_read_does_not_wait_for_a_backend_operation_lock(runtime):
    _, services, *_=runtime
    entered, release=threading.Event(),threading.Event()
    def hold():
        with services.connection._operation_lock:
            entered.set();release.wait(2)
    thread=threading.Thread(target=hold);thread.start();assert entered.wait(1)
    started=time.monotonic()
    try:
        assert services.health_snapshot()['ready']
        assert time.monotonic()-started < .2
    finally:release.set();thread.join(2)


def test_projection_writer_failure_closes_original_new_work_gate_but_raw_receiver_survives(runtime,monkeypatch):
    runner,services,binding,*_=runtime
    def failed_projection(*args):raise OSError('synthetic projection storage failure')
    monkeypatch.setattr(services.projection,'project_next',failed_projection)
    runner.start(binding)
    until(lambda:'hook_intake' in runner.post_update_runtime_health_snapshot()['startup_failures'])
    assert emergency_stop_requested() and not runner._can_start_new_flow()
    assert not runner.post_update_runtime_health_snapshot()['ready']
    callback(services.connection)
    with storage.db_connection() as conn:
        assert conn.execute('SELECT COUNT(*) FROM hook_raw_inbox').fetchone()[0]==1


def test_update_timeout_cannot_take_ownership_before_callback_commit(runtime,monkeypatch):
    runner,services,binding,*_=runtime
    runner.start(binding)
    until(lambda:services.connection.prepared is not None)
    entered,release=threading.Event(),threading.Event()
    original=services.connection.inbox.persist
    def delayed(raw,scope):
        entered.set();assert release.wait(3)
        return original(raw,scope)
    monkeypatch.setattr(services.connection.inbox,'persist',delayed)
    sender=threading.Thread(target=lambda:callback(services.connection));sender.start()
    assert entered.wait(2)
    try:
        with pytest.raises(RuntimeError,match='UPDATE_WRITERS_NOT_STOPPED'):runner.stop_for_update(.01)
        # Callback writer is now drained by the shared shutdown owner, not
        # indirectly by the heartbeat thread. It must still be alive/protected.
        assert sender.is_alive() and services.connection._receiver_thread.is_alive()
    finally:release.set();sender.join(3)
    runner.stop_for_update(5)
    with storage.db_connection() as conn:
        assert conn.execute('SELECT COUNT(*) FROM hook_raw_inbox').fetchone()[0]==1


def test_credential_change_requires_full_stop_then_restart_reauthorizes(runtime,backend_peer):
    runner,services,binding,*_=runtime
    runner.start(binding)
    until(lambda:services.connection.prepared is not None)
    candidate=Binding(binding.worker_id,'synthetic-rotated-token',binding.client_instance_id,'paused')
    with pytest.raises(ValueError,match='REBIND_REQUIRES_STOP'):
        services.attach(candidate,runner._hook_persistence_failed)
    runner.stop_for_update(5)
    runner.start(candidate)
    until(lambda:services.connection.prepared is not None)
    until(lambda:runner.post_update_runtime_health_snapshot()['ready'])
    assert backend_peer.requests[-1][1]['X-Worker-Token']=='synthetic-rotated-token'
    assert candidate.run_status=='paused'
    callback(services.connection)
    until(lambda:projected_count()==1)


def test_business_writer_does_not_block_heartbeat_and_update_cannot_take_live_storage(runtime):
    runner,services,binding,*_=runtime
    entered=threading.Event();release=threading.Event()
    class Business:
        interval_seconds=.02
        def tick(self,runner,services):entered.set();release.wait(5)
    services.dispatcher=Business()
    runner.start(binding)
    until(entered.is_set)
    try:
        until(lambda:services.connection.prepared is not None)
        t=runner._recovery_heartbeat_at
        until(lambda:runner._recovery_heartbeat_at>t)
        assert runner.post_update_runtime_health_snapshot()['threads']['hook_business']['alive']
        with pytest.raises(RuntimeError,match='UPDATE_WRITERS_NOT_STOPPED'):runner.stop_for_update(.1)
        assert runner.hook_business_thread.is_alive()
    finally:release.set();runner.stop_for_update(5)
    assert not runner.hook_business_thread.is_alive()


def test_quarantine_without_call_identity_shows_generic_cause_and_keeps_both_audit_codes(runtime):
    from chejin_worker_client.hook_gateway import HookLocalError
    from chejin_worker_client.hook_progress import HookProgressTimeline
    runner,services,binding,*_=runtime
    runner.binding=binding;timeline=HookProgressTimeline();events=[]
    runner._emit_runtime_process=lambda event:(events.append(event),timeline.apply(event))
    error=HookLocalError('HOOK_LOCAL_TRANSPORT_FAILED',outcome_unknown=True)
    error.operation='Voice2Text';error.transport_kind='timeout'
    services._fault(runner,error.code,local_error=error)
    services._fault(runner,'HOOK_PROCESS_ACTIVE_CALL_QUARANTINED')
    rows=[item for item in timeline.model() if item['title']=='已停止接单']
    assert any('语音转写等待超时' in row['description'] for row in rows)
    from chejin_worker_client import startup_check_state
    assert services._display_fault==startup_check_state.failed('HOOK_PROCESS_ACTIVE_CALL_QUARANTINED')
    assert '语音转写等待超时' not in services._display_fault['message']
    assert binding.run_status=='faulted' and not services.startup_check_state()['canStart']
    with storage.db_connection() as db:
        faults=db.execute("SELECT error_code,metadata FROM local_logs WHERE event='hook_connection_fault' ORDER BY created_at").fetchall()
    assert [row['error_code'] for row in faults]==['HOOK_LOCAL_TRANSPORT_FAILED','HOOK_PROCESS_ACTIVE_CALL_QUARANTINED']
    assert json.loads(faults[0]['metadata'])['transport_kind']=='timeout'


def test_fault_diagnostics_never_echo_arbitrary_exception_attributes(runtime):
    runner,services,binding,*_=runtime;runner.binding=binding
    error=SimpleNamespace(operation='private phone and url',transport_kind='private text',
        diagnostic_details={'body':'private text','account_length':'private text','MsgSvrID':'private text'})
    services._fault(runner,'HOOK_LOCAL_TRANSPORT_FAILED',local_error=error)
    with storage.db_connection() as db:
        meta=json.loads(db.execute("SELECT metadata FROM local_logs WHERE event='hook_connection_fault' ORDER BY created_at DESC LIMIT 1").fetchone()[0])
    assert meta['local_operation'] is None and meta['transport_kind'] is None
    assert 'private phone and url' not in json.dumps(meta)
    assert 'private text' not in json.dumps(meta)


def test_minimized_window_only_blocks_readiness_and_preserves_pause(runtime, monkeypatch):
    runner, services, binding, _, errors, _, posted, _ = runtime
    runner.binding = binding
    services.attach(binding, runner._hook_persistence_failed)
    prepare = services.connection.prepare
    minimized = [True]
    def current(*args):
        result = prepare(*args)
        return replace(result, process=replace(result.process, minimized=minimized[0]))
    monkeypatch.setattr(services.connection, 'prepare', current)
    runner.tick_once()
    assert services.startup_check_state()['title'] == '微信窗口不可操作'
    assert not services.startup_check_state()['canStart']
    assert binding.run_status == 'paused' and not errors and not posted
    minimized[0] = False
    runner.tick_once()
    assert services.startup_check_state()['canStart']
    assert binding.run_status == 'paused' and not errors and not posted


@pytest.mark.parametrize('entry', ['connection', 'business'])
def test_sqlite_failure_in_both_loops_uses_same_fault_gate(runtime, monkeypatch, entry):
    import sqlite3
    runner, services, binding, _, errors, _, _, _ = runtime
    runner.binding = binding
    services.attach(binding, runner._hook_persistence_failed)
    def fail(*args):
        raise sqlite3.OperationalError('attempt to write a readonly database')
    if entry == 'connection':
        monkeypatch.setattr(services.connection, 'prepare', fail)
        runner.tick_once()
    else:
        services.dispatcher = SimpleNamespace(tick=fail, interval_seconds=.01)
        services.business_loop(runner, lambda _:None)
    assert binding.run_status == 'faulted' and runner.stop_event.is_set()
    assert emergency_stop_requested()
    assert len(errors) == 1 and '本机记录' in errors[0]
    assert services.startup_check_state()['canStart'] is False
    row = next(r for r in storage.read_logs() if r['event'] == 'hook_connection_fault')
    assert row['error_code'] == 'HOOK_LOCAL_STORAGE_FAILED'


def test_login_shape_survives_fault_log_and_export_without_account(runtime,tmp_path):
    from chejin_worker_client.hook_gateway import HookLocalError
    from chejin_worker_client.diagnostic_bundle import export_bundle
    import zipfile
    runner,services,binding,*_=runtime;runner.binding=binding
    error=HookLocalError('HOOK_LOGIN_IDENTITY_MISSING');error.operation='IsLoginStatus'
    error.diagnostic_details={'account_length':11,'account_matches_rule':False,
                              'account_present':True,'selfwxid':'private-unexported-account'}
    services._fault(runner,error.code,local_error=error)
    with zipfile.ZipFile(export_bundle(storage.APP_DIR,tmp_path/'result.zip')) as bundle:
        raw=bundle.read('logs/latest_logs.json')
        assert b'private-unexported-account' not in raw
        logs=json.loads(raw)
        record=next(row for row in logs if row['event']=='hook_connection_fault')
        metadata=record['metadata']
        if isinstance(metadata,str):metadata=json.loads(metadata)
        assert metadata['protocol_check']=={'account_length':11,'account_matches_rule':False,'account_present':True}


def test_history_error_survives_actual_business_loop_log_and_export(runtime,tmp_path):
    from chejin_worker_client.shared_rules import hook_history_rules
    from chejin_worker_client.diagnostic_bundle import export_bundle
    import zipfile
    runner,services,binding,*_=runtime;runner.binding=binding
    row={'localId':'7801','MsgSvrID':'0','Type':'1','IsSender':'0','CreateTime':'1791543610',
         'Sequence':'1','MsgSequence':'1','MsgServerSeq':'1','StrTalker':'wxid_synthetic','StrContent':'private body'}
    scan={'catalog_fingerprint':'a'*64,'observed_at':'2026-10-21T00:00:00+00:00',
          'databases':[{'name':'MSG0.db','generation':'b'*64,'upper_local_id':'7801',
                        'row_count':'1','count_after':'1','pages':[[row]]}]}
    def tick(*args):
        runner.stop_event.set()
        hook_history_rules.validate_scan(scan,'wxid_synthetic',1791543600)
    services.dispatcher=SimpleNamespace(tick=tick,interval_seconds=0)
    services.business_loop(runner,lambda _:None)
    with zipfile.ZipFile(export_bundle(storage.APP_DIR,tmp_path/'history.zip')) as bundle:
        logs=json.loads(bundle.read('logs/latest_logs.json'))
        record=next(row for row in logs if row['event']=='hook_connection_fault')
        meta=record['metadata']
        if isinstance(meta,str):meta=json.loads(meta)
        assert record['error_code']=='HOOK_HISTORY_MESSAGE_ID_UNRESOLVED'
        assert meta['protocol_check']=={'identity_failure':'zero_id_not_outgoing_text','database':'MSG0.db',
            'localId':'7801','MsgSvrID':'0','Type':'1','IsSender':'0'}


@pytest.mark.parametrize('reason,expected_title',[
    ('HOOK_SALES_DISABLED','销售账号已停用'),
    ('HOOK_ACCOUNT_CHANGED','工作微信账号与原绑定不一致'),
    ('HOOK_SALES_BINDING_REQUIRED','销售绑定尚未确认'),
    ('UNRECOGNIZED_REASON','工作微信账号核验未通过'),
    ('WORKER_DISABLED','Worker 已停用'),
])
@pytest.mark.parametrize('action_locked',[False,True])
def test_account_stop_reason_finishes_startup_step_and_keeps_original_evidence(runtime,lab,backend_peer,monkeypatch,reason,expected_title,action_locked):
    from chejin_worker_client.hook_progress import HookProgressTimeline
    runner,services,binding,_,errors,_,posted,response=runtime
    timeline=HookProgressTimeline()
    runner.on_runtime_process=timeline.apply
    runner.binding=binding
    services.attach(binding,runner._hook_persistence_failed)
    runner.tick_once()
    original=services.connection.prepared
    callback(services.connection)
    with storage.db_connection() as db:
        raw_before=[tuple(row) for row in db.execute('SELECT * FROM hook_raw_inbox').fetchall()]
    if action_locked:
        from chejin_worker_client import ui_lock
        monkeypatch.setattr(ui_lock,'lock_summary',lambda:{'locked':True})
    response(blocked=True,rebind=reason=='HOOK_ACCOUNT_CHANGED')
    body=json.loads(backend_peer.body)
    body['data']['hook_context']['reason_code']=reason
    backend_peer.body=json.dumps(body).encode()
    if reason=='WORKER_DISABLED':
        backend_peer.status=400;backend_peer.body=b'{"code":"WORKER_DISABLED","message":"private details"}'
    runner.tick_once()
    assert services.startup_check_state()['title']==expected_title
    assert not services.startup_check_state()['canStart']
    assert binding.run_status=='faulted' and services.connection.prepared is None
    assert not runner._can_start_new_flow()
    if reason!='UNRECOGNIZED_REASON':
        assert expected_title in errors[-1]
    assert 'running' not in posted
    assert timeline.latest[('startup','environment')]['state']=='error'
    assert not any(item['state']=='current' for item in timeline.steps if item.get('_group')=='startup')
    with storage.db_connection() as db:
        assert raw_before==[tuple(row) for row in db.execute('SELECT * FROM hook_raw_inbox').fetchall()]
    # A later ready receipt cannot start work. Real server rebind latch is covered
    # by test_hook_account_client; this synthetic peer only tests the client gate.
    # macOS keeps the HTTP callback socket in TIME_WAIT after teardown. Allocate
    # a fresh isolated test listener; never relax production exclusive-port policy.
    from chejin_worker_client.hook_receiver import create_receiver
    probe=create_receiver(port=0,inbox=services.connection.inbox,scope=original.registration.scope,
        request_timeout_seconds=1,on_persistence_failure=lambda:None)
    services.connection.gateway.deployment=replace(services.connection.gateway.deployment,receiver_port=probe.server_port)
    probe.server_close()
    backend_peer.status=200;response()
    runner.tick_once()
    assert binding.run_status=='faulted' and 'running' not in posted
    assert services.connection.prepared is not None, (services.startup_check_state(), errors, runner.stop_event.is_set(), emergency_stop_requested())
    assert services.connection.prepared.account.account_epoch==original.account.account_epoch


@pytest.fixture
def contended_worker(runtime, backend_peer, tmp_path, monkeypatch):
    """Real runner, dispatcher, SQLite locks and HTTP heartbeat. Fake inventory and desktop."""
    from chejin_worker_client.hook_dispatcher import HookBusinessDispatcher
    from chejin_worker_client import hook_worker_services
    runner, services, binding, profiles, errors, _, posted, _ = runtime
    pulls = []
    runner.on_task = lambda _: None
    def inventory(credentials, method, path, body=None, **kwargs):
        if path.endswith('/tasks/pull'):
            pulls.append(credentials.worker_id)
            return {'task': None}
        assert path.endswith('/wechat/native-work'), path
        return {**body, 'schema_version':'hook-native-work-v1', 'observation_query_version':1,
                'run_status':binding.run_status, 'inflight_flow':{}, 'bindings':[],
                'invitations':[], 'retained_sends':[], 'inflight_task':None}
    services.dispatcher = HookBusinessDispatcher(SimpleNamespace(call=inventory, base_url=services.connection.backend.base_url,
        timeout_seconds=2, max_response_bytes=65536), tmp_path/'transactions',
        None, lambda *args: None, automatic_transcription_disabled=lambda: True, interval_seconds=.04)
    monkeypatch.setattr(hook_worker_services, 'inspect_windows_window_geometry', lambda *_: {'left':0,'top':0})
    real_connect = storage.connect
    def connect():
        conn = real_connect()
        conn.execute('PRAGMA busy_timeout=300')
        return conn
    monkeypatch.setattr(storage, 'connect', connect)
    real_status = runner.api.set_run_status
    def status(b, value, **kwargs):
        response = json.loads(backend_peer.body)
        response['data']['run_status'] = value
        backend_peer.body = json.dumps(response).encode()
        return real_status(b, value, **kwargs)
    runner.api.set_run_status = status
    runner.start(binding)
    until(lambda: services.startup_check_state()['canStart'] or errors)
    assert not errors, [(r['message'], r['metadata']) for r in storage.read_logs() if r['level']=='ERROR']
    assert runner.set_run_status('running')
    until(lambda: pulls or errors)
    assert pulls and not errors, errors
    return runner, services, binding, profiles, errors, posted, pulls


def contention_events():
    path = storage.APP_DIR/'artifacts/runtime/sqlite-contention.jsonl'
    return [json.loads(line) for line in path.read_text().splitlines()] if path.exists() else []


@pytest.fixture
def pending_observation(contended_worker, monkeypatch):
    """Arrange the observed incident order: raw message committed, projection waiting to start."""
    from contextlib import ExitStack
    from chejin_worker_client import ui_lock
    _, services, *_ = contended_worker
    ready, proceed = threading.Event(), threading.Event()
    original = services.projection.project_next
    def project(scope):
        ready.set()
        assert proceed.wait(5)
        return original(scope)
    monkeypatch.setattr(services.projection, 'project_next', project)
    try:
        assert ready.wait(2)
        # Half-close the fixture client first. This allows the same exclusive
        # receiver port to be rebound immediately on the POSIX test host.
        import socket
        from urllib.parse import urlsplit
        registration = services.connection.prepared.registration
        scope = registration.scope
        url = urlsplit(registration.callback_url)
        raw = json.dumps({'ServerPort':str(scope.hook_api_port), 'selfwxid':scope.self_wxid,
            'sendorrecv':'2','msgnumber':'1','msglist':[{'index':'1','msgtype':'1',
            'msgsvrid':'1010101','msg':'synthetic','fromid':'wxid_test','toid':scope.self_wxid}]}).encode()
        with socket.create_connection((url.hostname, url.port), timeout=2) as client:
            headers = (f"POST {url.path} HTTP/1.0\r\nContent-Type: application/json\r\n"
                       f"Content-Length: {len(raw)}\r\n\r\n").encode()
            client.sendall(headers + raw)
            client.shutdown(socket.SHUT_WR)
            assert b' 200 ' in client.recv(1024).splitlines()[0]
        # The production heartbeat can use the last authenticated identity
        # while an existing action holds the lease. No second DLL call is needed.
        lease = ui_lock.acquire_ui_lock(operation_type='add_friend', owner='fixture-action', timeout_seconds=1)
        with ExitStack() as cleanup:
            cleanup.callback(lease.release)
            yield proceed, cleanup.close
    finally:
        proceed.set()


def test_running_worker_transient_real_lock_resumes_pull_heartbeat_and_callback(contended_worker, pending_observation, tmp_path):
    runner, services, binding, profiles, errors, posted, pulls = contended_worker
    from chejin_worker_client.diagnostic_bundle import export_bundle
    import zipfile
    with storage.db_connection() as holder:
        holder.execute('BEGIN IMMEDIATE')
        pending_observation[0].set()
        heartbeat_at_lock = profiles[-1].last_heartbeat_at
        until(lambda: any(e['outcome']=='retry_begin' and e['waiter']['function']=='project_next' for e in contention_events()))
        assert profiles[-1].last_heartbeat_at != heartbeat_at_lock
        holder.commit()
    pending_observation[1]()
    heartbeat_before = profiles[-1].last_heartbeat_at
    previous_pulls = len(pulls)
    until(lambda: len(pulls)>previous_pulls and profiles[-1].last_heartbeat_at != heartbeat_before)
    until(lambda: projected_count()==1)
    assert binding.run_status=='running' and posted[-1]=='running' and not errors
    assert runner.post_update_runtime_health_snapshot()['ready'] and not emergency_stop_requested()
    path = export_bundle(storage.APP_DIR, tmp_path/'evidence.zip')
    with zipfile.ZipFile(path) as bundle:
        rows = bundle.read('logs/runtime/sqlite-contention.jsonl').decode()
    assert 'test_running_worker_transient_real_lock' in rows
    assert '"retry_begin"' in rows and '"acquired"' in rows and 'isolated-worker-token' not in rows


def test_persistent_lock_shows_reason_and_restart_requires_explicit_start(contended_worker, pending_observation):
    from chejin_worker_client import sqlite_contention
    runner, services, binding, profiles, errors, posted, pulls = contended_worker
    with storage.db_connection() as holder:
        holder.execute('BEGIN IMMEDIATE')
        pending_observation[0].set()
        until(lambda: services.terminal_failure)
        until(lambda: sqlite_contention.stop_marker().exists())
        assert not services.startup_check_state()['canStart']
        holder.commit()
    pending_observation[1]()
    runner.stop_for_update(5)
    from chejin_worker_client.web_ui import WorkerWebWindow
    check = WorkerWebWindow._startup_check_state(SimpleNamespace(runner=runner, connection_status='offline'))
    assert check['state']=='failed' and '占用' in check['title'] and '重开' in check['message']
    assert not runner.set_run_status('running')
    # Model a new process using the same disk and the same server. Even stale
    # running intent on both sides must pass through the durable pause first.
    services2 = HookWorkerServices(services.connection, services.projection, dispatcher=services.dispatcher,
                                  intake_interval_seconds=.02, projection_batch_size=3)
    services.dispatcher.reset_binding_session()
    runner2 = TaskRunner(runner.api, SimpleNamespace(), on_profile=profiles.append, on_status=lambda _:None,
                         on_error=errors.append, on_step=lambda *_:None,on_task=lambda *_:None,
                         on_result=lambda *_:None,hook_services=services2)
    runner2.poll_interval_seconds=.04
    runner2._maybe_cleanup_artifacts=lambda **kwargs:None
    reset_emergency_stop_for_tests()
    binding.run_status='running'
    storage.save_binding(binding)
    storage.clear_runtime_pause()
    previous_pulls=len(pulls)
    try:
        runner2.start(binding)
        until(lambda: services2.startup_check_state()['canStart'])
        assert binding.run_status=='paused' and len(pulls)==previous_pulls and posted[-1]=='paused'
        assert runner2.set_run_status('running')
        until(lambda: len(pulls)>previous_pulls)
        assert not sqlite_contention.stop_marker().exists() and runner2.post_update_runtime_health_snapshot()['ready']
    finally:
        runner2.stop_for_update(5)
