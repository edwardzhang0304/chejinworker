"""Offline reset preparation through original storage, process and launch gates."""
import json
import uuid
from dataclasses import asdict
from types import SimpleNamespace
import pytest
from chejin_worker_client import storage, hook_rdv_reprepare as reset, hook_component_update
from chejin_worker_client.hook_config import HookDeployment, DEPLOYMENT_KEY, INSTALLATION_KEY, TRANSPORT_KEY, VOICE_SETTING_KEY, load_hook_deployment
from chejin_worker_client.hook_installation import launch_information
from chejin_worker_client.models import Binding

@pytest.fixture
def installed(tmp_path,monkeypatch):
    monkeypatch.setattr(storage,'APP_DIR',tmp_path/'data')
    monkeypatch.setattr(storage,'DB_FILE',storage.APP_DIR/'worker_client.sqlite3')
    monkeypatch.setattr(hook_component_update,'assert_wechat_stopped',lambda:None)
    dep=HookDeployment('synthetic',r'C:\Work\WeChat.exe','a'*64,31981,31982)
    owner=Binding(str(uuid.uuid4()),'synthetic-old-worker-token','synthetic-instance','paused')
    storage.save_binding(owner)
    values={INSTALLATION_KEY:{'schema_version':1,'api_base_url':'https://synthetic.example/api'},
        TRANSPORT_KEY:{'mode':'hook'}, DEPLOYMENT_KEY:dep.to_payload(),
        VOICE_SETTING_KEY:{'deployment_revision':dep.revision,'disabled':True,'operator_confirmed':True},
        'unchanged_setting':{'value':'original'}}
    with storage.db_connection() as db:
        db.executemany('INSERT INTO client_settings(key,value,updated_at) VALUES(?,?,?)',
            [(k,json.dumps(v),'original') for k,v in values.items()]);db.commit()
    receipt={'application_id':str(uuid.uuid4()),'rdv':'12345678'}
    return owner,dep,tmp_path/'profile.json',receipt


def observed(dep):
    return {'status':'read','process_count':0,'shortcut':{
        'path_matches':True,'working_directory_matches':True,'arguments_match':True}}


def test_clear_binding_preserves_owner_before_ui_and_prepare_keeps_data(installed):
    owner,dep,target,receipt=installed
    proof=storage.APP_DIR/'transactions/hook/sends/settled/original.json'
    proof.parent.mkdir(parents=True);proof.write_bytes(b'original settled proof')
    storage.clear_binding();assert storage.load_binding() is None
    with storage.db_connection() as db:
        assert reset._setting(db,reset.OWNER_KEY)=={k:getattr(owner,k) for k in ('worker_id','worker_token','client_instance_id')}
        before=list(db.execute("SELECT key,value,updated_at FROM client_settings WHERE key NOT IN (?,?) ORDER BY key",(DEPLOYMENT_KEY,reset.OWNER_KEY)))
    calls=[]
    def request(url,credentials):
        calls.append(credentials);return receipt
    info=reset.prepare(target,allocate=request)
    assert info['arguments']==['StartPort=31981','ConnectType=http','RecvType=0','RDV=12345678']
    with pytest.raises(ValueError,match='INCOMPLETE'):launch_information()
    assert target.exists() and proof.read_bytes()==b'original settled proof'
    # A failed/partial shortcut write never unlocks startup.
    with pytest.raises(ValueError,match='SHORTCUT'):reset.finish(observe=lambda _: {'status':'read','process_count':0,'shortcut':{}})
    reset.finish(observe=observed)
    assert launch_information()==info
    # Repeat same preparation or repair shortcut without a second allocation.
    assert reset.prepare(target,allocate=lambda *a:pytest.fail('duplicate allocation'))==info
    reset.finish(observe=observed)
    assert len(calls)==1 and storage.load_binding() is None
    with storage.db_connection() as db:
        after=list(db.execute("SELECT key,value,updated_at FROM client_settings WHERE key NOT IN (?,?,?) ORDER BY key",(DEPLOYMENT_KEY,reset.OWNER_KEY,reset.INTENT_KEY)))
    assert [tuple(r) for r in before]==[tuple(r) for r in after]


def test_lost_response_and_profile_disk_failure_resume_same_reset(installed,monkeypatch):
    owner,dep,target,receipt=installed
    calls=[]
    def lost(url,credentials):calls.append(credentials.copy());raise ValueError('HOOK_RDV_ALLOCATION_UNAVAILABLE')
    with pytest.raises(ValueError,match='UNAVAILABLE'):reset.prepare(target,allocate=lost)
    assert load_hook_deployment()==dep
    # Query failure hasn't prevented original runtime/recovery from loading.
    launch_information()
    real=reset.atomic_json
    monkeypatch.setattr(reset,'atomic_json',lambda *a: (_ for _ in ()).throw(OSError('disk full')))
    def delivered(url,credentials):calls.append(credentials.copy());return receipt
    with pytest.raises(OSError):reset.prepare(target,allocate=delivered)
    assert load_hook_deployment().rdv==receipt['rdv']
    with pytest.raises(ValueError,match='INCOMPLETE'):launch_information()
    monkeypatch.setattr(reset,'atomic_json',real)
    reset.prepare(target,allocate=lambda *a:pytest.fail('already saved'))
    reset.finish(observe=observed)
    assert calls[0]==calls[1] and launch_information()['arguments'][-1]=='RDV=12345678'


@pytest.mark.parametrize('blocker',['flow','send','unknown_call','wechat'])
def test_original_safety_gates_stop_before_allocation(installed,monkeypatch,blocker):
    owner,dep,target,receipt=installed
    owner.run_status='running';storage.save_binding(owner)
    if blocker=='flow':storage.begin_runtime_flow('original-flow','task')
    elif blocker=='send':
        from chejin_worker_client.action_journal import list_action_journals
        monkeypatch.setattr('chejin_worker_client.action_journal.list_action_journals',lambda:['original'])
    elif blocker=='unknown_call':
        with storage.db_connection() as db:
            db.execute('CREATE TABLE hook_active_calls (process_generation TEXT, kind TEXT, state TEXT)')
            db.execute("INSERT INTO hook_active_calls VALUES('old','SendText','uncertain')");db.commit()
    else:monkeypatch.setattr(hook_component_update,'assert_wechat_stopped',lambda:(_ for _ in ()).throw(ValueError('HOOK_COMPONENT_WECHAT_RUNNING')))
    with pytest.raises(ValueError):reset.prepare(target,allocate=lambda *a:pytest.fail('must not allocate'))
    assert load_hook_deployment()==dep and not target.exists()
    assert storage.load_binding()==owner


def test_invalid_response_and_changed_settings_do_not_overwrite(installed):
    owner,dep,target,receipt=installed
    with pytest.raises(ValueError,match='RESPONSE_INVALID'):
        reset.prepare(target, allocate=lambda *a: {'profile_mode':'legacy_without_rdv'})
    with pytest.raises(ValueError,match='RESPONSE_INVALID'):
        reset.prepare(target,allocate=lambda *a:{'rdv':'garbage','application_id':receipt['application_id']})
    assert load_hook_deployment()==dep
    with storage.db_connection() as db:
        reset._save(db,DEPLOYMENT_KEY,{**dep.to_payload(),'receiver_port':31999});db.commit()
    with pytest.raises(ValueError,match='CONFIGURATION_CHANGED'):
        reset.prepare(target,allocate=lambda *a:pytest.fail('unexpected network'))


def test_cli_prepare_and_finalize(installed,monkeypatch,tmp_path):
    from chejin_worker_client import config,release_transport
    owner,dep,target,receipt=installed
    monkeypatch.setattr(config,'CONFIG',SimpleNamespace(app_dir=storage.APP_DIR))
    monkeypatch.setattr(release_transport,'selected_release_channel',lambda _: 'gray-hook')
    real=reset.prepare
    monkeypatch.setattr(reset,'prepare',lambda target:real(target,allocate=lambda *a:receipt))
    monkeypatch.setattr('chejin_worker_client.hook_rdv_diagnostics.observe_windows',observed)
    report=tmp_path/'report.json'
    args=SimpleNamespace(hook_restore_profile=None,hook_finish_reprepare=False,hook_reprepare_profile=target,write_report=report)
    assert reset.run_cli(args)==0 and json.loads(report.read_text())['arguments'][-1]=='RDV=12345678'
    args.hook_finish_reprepare=True
    assert reset.run_cli(args)==0 and json.loads(report.read_text())=={'prepared':True}


@pytest.mark.parametrize('failure',['HOOK_RDV_HTTP_403','HOOK_RDV_ALLOCATION_UNAVAILABLE'])
def test_stale_running_needs_backend_authorization(installed,failure):
    owner,dep,target,receipt=installed
    owner.run_status='running';storage.save_binding(owner)
    calls=[]
    def reject(url,credentials):
        calls.append(credentials)
        raise ValueError(failure)
    with pytest.raises(ValueError,match=failure):reset.prepare(target,allocate=reject)
    assert len(calls)==1
    assert storage.load_binding()==owner and load_hook_deployment()==dep
    assert not target.exists()
    with storage.db_connection() as db:
        assert reset._setting(db,reset.INTENT_KEY)['after'] is None
    # A direct finalization must not treat the old running state as paused.
    with pytest.raises(ValueError,match='PAUSE_REQUIRED'):reset.finish(observe=observed)


@pytest.mark.parametrize('late_blocker',['flow','wechat'])
def test_stale_running_rechecks_safety_after_reset_receipt(installed,monkeypatch,late_blocker):
    owner,dep,target,receipt=installed
    owner.run_status='running';storage.save_binding(owner)
    wechat_running = False
    def check_process():
        if wechat_running:raise ValueError('HOOK_COMPONENT_WECHAT_RUNNING')
    monkeypatch.setattr(hook_component_update,'assert_wechat_stopped',check_process)
    def allocate(url,credentials):
        nonlocal wechat_running
        if late_blocker=='flow':storage.begin_runtime_flow('original-flow','task')
        else:wechat_running = True
        return receipt
    with pytest.raises(ValueError):reset.prepare(target,allocate=allocate)
    assert storage.load_binding()==owner and load_hook_deployment()==dep and not target.exists()
    if late_blocker=='flow':assert storage.load_runtime_control()['inflight_flow_id']=='original-flow'
