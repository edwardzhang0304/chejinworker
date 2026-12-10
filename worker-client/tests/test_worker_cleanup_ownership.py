"""Run different maintenance owners on the same synthetic installation."""
import json
import os
import threading
from datetime import datetime, timedelta, timezone
from pathlib import Path
from types import SimpleNamespace as NS
from unittest.mock import Mock

import pytest

from chejin_worker_client import storage
from chejin_worker_client.artifact_retention import cleanup_artifacts
from chejin_worker_client.hook_dispatcher import HookBusinessDispatcher
from chejin_worker_client.hook_retention import HistoryArtifactBudget, retire_c1_roi
from chejin_worker_client.task_runner import TaskRunner
from test_hook_history_retention import record
from test_hook_outbox import setup


def write(path, value):
    path.parent.mkdir(parents=True, exist_ok=True)
    path.write_text(json.dumps(value))


def test_owners_can_sweep_same_task_tree_in_either_order(tmp_path):
    root = tmp_path/'transactions/hook'
    area = tmp_path/'artifacts'
    tasks = area/'tasks'
    ident = '00000000-0000-4000-8000-000000000001'
    other = '00000000-0000-4000-8000-000000000002'
    now = datetime.now(timezone.utc)
    for task in (ident,other):
        write(tasks/task/'ocr/20261001_100000/frame.json', {'frame':True})
        write(tasks/task/'diagnostics/send-check.json', {'unknown':True})
    write(root/'finished'/f'{ident}.json', {'finished':True,'flow_id':ident})
    write(root/'invites/worker'/ident/'backend-submission-receipt.json', {'task':{'id':ident,'status':'completed','result_code':'invite_sent'}})
    current = tasks/ident/'chat_reply/20261001_101000'
    write(current/'capture.json', {})
    reserved = area/'exports/open-export'
    reserved.mkdir(parents=True)
    for path in tasks.rglob('*'):
        past = (now-timedelta(days=40)).timestamp()
        os.utime(path,(past,past))
    def sweep():
        cleanup_artifacts(app_dir=tmp_path, now=now, max_bytes=0, protected_paths=[current.parent])
    sweep()
    assert (tasks/ident/'ocr/20261001_100000/frame.json').is_file()
    assert retire_c1_roi(root,retention_days=7,now=now,artifact_root=area) == 1
    sweep()
    assert not (tasks/ident/'ocr').exists()
    assert (tasks/other/'ocr/20261001_100000/frame.json').is_file()
    assert all((tasks/task/'diagnostics/send-check.json').is_file() for task in (ident,other))
    assert (current/'capture.json').is_file() and reserved.is_dir()


def test_startup_diagnostics_require_matching_final_report(tmp_path):
    root = tmp_path/'artifacts/tasks'
    now = datetime.now(timezone.utc)
    for i, (state, match, age) in enumerate([('passed',True,8),('failed',True,8),('failed',True,31),
                                              ('checking',True,40),('passed',False,40)]):
        folder = root/f'startup-search-{i:032x}'
        write(folder/'diagnostics/startup-check.json', {'status':state,'task_id':folder.name if match else 'another'})
        write(folder/'ocr/20261001_100000/frame.json', {'test':True})
        stamp = (now-timedelta(days=age)).timestamp()
        for path in [folder,*folder.rglob('*')]:
            os.utime(path,(stamp,stamp))
    cleanup_artifacts(app_dir=tmp_path,now=now)
    assert [int(p.name.split('-')[-1],16) for p in sorted(root.iterdir())] == [1,3,4]


@pytest.mark.parametrize('gate',['inflight_flow_id','update_no_new_work'])
def test_periodic_and_resumed_cleanup_both_defer_for_recovery(setup,monkeypatch,gate):
    root, _, _ = setup
    monkeypatch.setattr(storage, 'load_runtime_control', lambda: {gate:True})
    monkeypatch.setattr('chejin_worker_client.task_runner.load_runtime_control',storage.load_runtime_control)
    sweep = Mock()
    monkeypatch.setattr('chejin_worker_client.hook_retention.retire_inbox',sweep)
    generic = Mock()
    monkeypatch.setattr('chejin_worker_client.task_runner.cleanup_artifacts',generic)
    runner = NS(binding=NS(run_status='paused'),stop_event=threading.Event(),
                _next_outbox_cleanup=0,last_artifact_cleanup_at=0,_cleanup_outbox_page=Mock())
    dispatcher = HookBusinessDispatcher(None,root,None,None,automatic_transcription_disabled=True)
    dispatcher.tick(runner, NS(connection=NS(prepared=None)))
    TaskRunner._maybe_cleanup_artifacts(runner, force=True)
    import time
    runner.last_artifact_cleanup_at=time.monotonic()
    TaskRunner._maybe_cleanup_artifacts(runner)
    sweep.assert_not_called()
    generic.assert_not_called()
    runner._cleanup_outbox_page.assert_not_called()


def test_hook_heartbeat_runs_periodic_maintenance_without_restart():
    runner=NS(current_task=None,stop_event=threading.Event(),hook_services=NS(tick=Mock()),_maybe_cleanup_artifacts=Mock())
    TaskRunner._tick_once(runner)
    runner._maybe_cleanup_artifacts.assert_called_once()
    runner.current_task='in progress'
    TaskRunner._tick_once(runner)
    runner._maybe_cleanup_artifacts.assert_called_once()


def test_history_capacity_recovers_while_paused_without_network(setup):
    root, _, _ = setup
    _, name, _ = record(root, raw='a'*8192)
    budget = HistoryArtifactBudget(root, maximum_bytes=7000, retention_days=30)
    budget.begin_capture(allow_retire=False)
    assert not budget.ready
    dispatcher = HookBusinessDispatcher(None,root,None,None,automatic_transcription_disabled=True)
    dispatcher.runtime=NS(history_budget=budget,active_flow_id=None)
    runner=NS(binding=NS(run_status='paused'),stop_event=threading.Event())
    dispatcher.tick(runner,NS(connection=NS(prepared=None)))
    assert budget.ready and not (root/name).exists() and runner.binding.run_status=='paused'


def test_history_receipts_do_not_exhaust_capture_quota_and_only_retry_diagnostics_expire(tmp_path):
    import uuid
    from chejin_worker_client.hook_retention import retire_history_artifacts
    budget = HistoryArtifactBudget(tmp_path, maximum_bytes=1024, retention_days=30)
    receipt = tmp_path/'history-receipts'/f'{uuid.uuid4()}.json'
    budget.save(receipt, {'evidence':'x'*4096}, settlement=True)
    budget.begin_capture(allow_retire=False)
    assert budget.ready
    capture = tmp_path/'history-captures'/('b'*64+'.json')
    budget.save(capture, {'capture':'still fits'})
    event = {'reason_code':'HOOK_HISTORY_CALLBACK_BARRIER_CHANGED', 'physical_send_retried':False,
             'retry_allowed':True, 'attempt':1}
    retry_dir = tmp_path/'history-retries'
    recent, old, unknown = [retry_dir/f'{uuid.uuid4()}.json' for _ in range(3)]
    write(recent,event)
    write(old,event)
    write(unknown,dict(event,physical_send_retried=True))
    past = (datetime.now(timezone.utc)-timedelta(days=31)).timestamp()
    for path in (old,unknown):
        os.utime(path,(past,past))
    assert retire_history_artifacts(tmp_path,retention_days=30)['released_bytes'] == len(json.dumps(event))
    assert not old.exists()
    assert all(p.exists() for p in (receipt,capture,recent,unknown))


def test_paused_history_gate_rechecks_the_failed_write_after_restart(setup, monkeypatch):
    from chejin_worker_client import hook_retention
    from chejin_worker_client.shared_rules import hook_contract_rules as rules

    root, _, _ = setup
    directory = root/'history-captures'
    held = {'raw_utf8': 'x' * 880}
    wanted = {'raw_utf8': 'y' * 256}
    held_path = directory/(rules.digest(held) + '.json')
    target = directory/(rules.digest(wanted) + '.json')
    budget = HistoryArtifactBudget(root, maximum_bytes=1024, retention_days=30)
    budget.save(held_path, held)
    assert budget.used == 895 and len(rules.canonical(wanted).encode()) == 271
    with pytest.raises(ValueError, match='CAPACITY_EXCEEDED'):
        budget.save(target, wanted)

    # Recreate the owner with the original installation's persisted failure.
    restarted = HistoryArtifactBudget(root, maximum_bytes=1024, retention_days=30)
    dispatcher = HookBusinessDispatcher(None, root, None, None, automatic_transcription_disabled=True)
    dispatcher.runtime = NS(history_budget=restarted, active_flow_id=None)
    runner = NS(binding=NS(run_status='paused'), stop_event=threading.Event())
    services = NS(connection=NS(prepared=None))
    dispatcher.tick(runner, services)
    assert not dispatcher.history_storage_ready() and restarted.used == 895
    assert held_path.exists() and not target.exists()

    # Simulate 142 bytes freed, exactly the difference required for this record.
    held_path.write_bytes(b' ' * 753)
    for volume_free, ready in ((270, False), (271, True)):
        monkeypatch.setattr(hook_retention.shutil, 'disk_usage', lambda _: NS(free=volume_free))
        dispatcher._inbox_cleanup_due = dispatcher._history_recheck_due = 0
        dispatcher.tick(runner, services)
        assert dispatcher.history_storage_ready() is ready
    assert dispatcher.history_storage_ready() and runner.binding.run_status == 'paused'
    restarted.save(target, wanted)
    assert restarted.used == 1024 and json.loads(target.read_bytes()) == wanted

@pytest.mark.parametrize("code", ["PHONE_NOT_FOUND","WECHAT_NOT_FOUND","CONTACTS_NOT_FOUND","UNKNOWN_SEND_RESULT"])
@pytest.mark.parametrize("days,finished", [(31,True),(29,True),(31,False)])
def test_settled_not_found_roi_uses_failure_retention(tmp_path,code,days,finished):
    root = tmp_path/"hook"
    task = "00000000-0000-4000-8000-000000000001"
    folder = root/"invites/worker"/task
    identity = {"task_id":task,"flow_id":task,"worker_id":"worker","client_instance_id":"client","lease_fencing_token":1}
    write(folder/"pre-ui.json",identity)
    write(folder/"backend-result-receipt.json", {"id":task,"status":"failed","error_code":code,
          "failure_receipt":{**identity,"task_type":"add_friend","error_code":code}})
    if finished:
        write(root/"finished"/(task+".json"),{"finished":True,"flow_id":task})
    frame = root/"roi"/task/"capture.png"
    write(frame, {})
    now = datetime.now(timezone.utc)
    stamp = (now-timedelta(days=days)).timestamp()
    os.utime(frame,(stamp,stamp))
    expected = code != "UNKNOWN_SEND_RESULT" and finished and days > 30
    assert retire_c1_roi(root,retention_days=7,now=now) == int(expected)
    assert frame.exists() != expected
