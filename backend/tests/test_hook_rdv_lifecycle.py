"""Real local preparation + HTTP + original client binding/heartbeat.

Only Windows process/shortcut observations are synthetic; no DLL or business send.
"""
import json
from dataclasses import replace
from test_hook_account_http import reset_from_current_binding
import pytest
from sqlalchemy import select
from test_hook_account_client import identity_client
from test_hook_rdv_allocation import client, new_bound_worker
from app.core.database import SessionLocal
from app.models.hook_installation import HookInstallation
from chejin_worker_client import storage, hook_component_update
from chejin_worker_client.api import WorkerApiClient, ApiError
from chejin_worker_client.models import Binding
from chejin_worker_client.hook_config import HookDeployment, DEPLOYMENT_KEY, INSTALLATION_KEY, TRANSPORT_KEY, load_hook_deployment
from chejin_worker_client.hook_rdv_setup import prepare_profile
from chejin_worker_client import hook_rdv_reprepare as preparation
from chejin_worker_client.hook_backend import HookHeartbeatIdentity, HookHeartbeatState, HookWorkerCredentials
from chejin_worker_client.hook_installation import launch_information
from chejin_worker_client.hook_process import HookProcessSnapshot


@pytest.mark.parametrize('client_saw_reset', [True, False])
def test_fresh_prepare_a_reset_prepare_b_bind_and_restart(identity_client, tmp_path, monkeypatch, client_saw_reset):
    monkeypatch.setattr(storage, 'APP_DIR', tmp_path/'data')
    monkeypatch.setattr(storage, 'DB_FILE', storage.APP_DIR/'worker_client.sqlite3')
    monkeypatch.setattr(hook_component_update, 'assert_wechat_stopped', lambda: None)
    dep = HookDeployment('synthetic', r'C:\Work\WeChat.exe', 'a'*64, 31981, 31982)
    profile = {'schema_version':1, 'api_base_url':identity_client.base_url, 'deployment':dep.to_payload()}
    target = tmp_path/'profile.json'
    saved = prepare_profile(profile, target)  # Real bounded HTTP allocation.
    dep = HookDeployment.from_payload(saved['deployment'])
    with storage.db_connection() as db:
        for key, value in ((DEPLOYMENT_KEY, dep.to_payload()), (TRANSPORT_KEY, {'mode':'hook'}),
                (INSTALLATION_KEY, {k:saved[k] for k in ('schema_version','api_base_url')})):
            preparation._save(db, key, value)
        db.commit()
    original = storage.APP_DIR/'transactions/hook/original-settled-proof.json'
    original.parent.mkdir(parents=True); original.write_bytes(b'original immutable evidence')
    worker = new_bound_worker('A')
    credentials = HookWorkerCredentials(worker['id'], worker['worker_token'], 'A')
    storage.save_binding(Binding(credentials.worker_id, credentials.worker_token, 'A', 'paused'))
    state = HookHeartbeatState('idle','ready','logged_in',None,None,'{}')
    def identity(account, deployment):
        launch = launch_information()
        assert launch['arguments'] == list(deployment.launch_arguments)
        process = HookProcessSnapshot(123,100.0,deployment.wechat_exe,'3.9.10.16',0x14c,0x14c,
            deployment.dll_sha256,True,tuple(launch['arguments']),(123,),1,False)
        process.validate(deployment)
        return HookHeartbeatIdentity(account,process.generation,deployment.revision,deployment.dll_sha256,
            rdv=deployment.rdv,rdv_application_id=deployment.rdv_application_id)
    a = identity_client.heartbeat(credentials, identity('wxid_synthetic_a', dep), state)
    assert not a.blocked and a.run_status == 'paused'
    # The backend and disk both said running before reset. The client may exit
    # before its next heartbeat, without seeing 401 or clearing its binding.
    running = client.post(f"/api/workers/{worker['id']}/run-status", json={
        'client_instance_id':'A','run_status':'running'},
        headers={'X-Worker-Token':credentials.worker_token})
    assert running.status_code == 200, running.text
    storage.save_binding(Binding(credentials.worker_id, credentials.worker_token, 'A', 'running'))
    reset = reset_from_current_binding(client, worker).json()['data']
    assert reset['run_status']=='paused'
    if client_saw_reset:
        with pytest.raises(ApiError) as error:
            identity_client.heartbeat(credentials, identity('wxid_synthetic_a', dep), state)
        assert error.value.status_code == 401
        storage.clear_binding()  # Original credential-invalid lifecycle.
    else:
        assert storage.load_binding().run_status=='running'

    calls = []
    def response_lost(url, owner):
        calls.append(preparation.request_reset(url,owner))
        raise ValueError('HOOK_RDV_ALLOCATION_UNAVAILABLE')
    with pytest.raises(ValueError,match='UNAVAILABLE'):
        preparation.prepare(target,allocate=response_lost)
    assert load_hook_deployment()==dep
    if client_saw_reset:assert storage.load_binding() is None
    else:assert storage.load_binding().run_status=='running'
    prepared = preparation.prepare(target)  # Actual retry returns the same reserved B seed.
    assert storage.load_binding() is None
    b_dep = load_hook_deployment()
    assert b_dep.rdv==calls[0]['rdv'] and b_dep.rdv != dep.rdv
    assert b_dep == replace(dep,rdv=calls[0]['rdv'],rdv_application_id=calls[0]['application_id'])
    with pytest.raises(ValueError,match='INCOMPLETE'):launch_information()
    preparation.finish(observe=lambda observed_dep: {
        'status':'read','process_count':0,'shortcut':{
            'path_matches':observed_dep==b_dep,'working_directory_matches':True,'arguments_match':True}})
    assert launch_information()==prepared
    api = WorkerApiClient(identity_client.base_url)
    profile_b = api.bind(worker['id'],reset['worker_token'],'B')  # Original client binding API.
    assert profile_b.run_status=='paused'
    b_credentials = HookWorkerCredentials(worker['id'],reset['worker_token'],'B')
    storage.save_binding(Binding(worker['id'],reset['worker_token'],'B','paused'))
    b = identity_client.heartbeat(b_credentials,identity('wxid_synthetic_b',b_dep),state)
    assert not b.blocked and b.run_status=='paused' and b.account_epoch!=a.account_epoch
    assert b.receive_scope(b_dep.hook_api_port).self_wxid=='wxid_synthetic_b'
    restarted = identity_client.heartbeat(b_credentials,identity('wxid_synthetic_b',load_hook_deployment()),state)
    assert restarted.account_epoch==b.account_epoch and restarted.run_status=='paused'
    assert json.loads(target.read_text())['deployment']==b_dep.to_payload()
    assert original.read_bytes()==b'original immutable evidence'
    with SessionLocal() as db:
        rows=list(db.scalars(select(HookInstallation)))
        assert len(rows)==2 and {r.self_wxid for r in rows}=={'wxid_synthetic_a','wxid_synthetic_b'}


@pytest.mark.parametrize('condition',['not_reset','wrong_token','wrong_instance','backend_inflight'])
def test_stale_running_cannot_replace_backend_reset_authority(identity_client,tmp_path,monkeypatch,condition):
    from app.models.worker import Worker
    monkeypatch.setattr(storage,'APP_DIR',tmp_path/'data')
    monkeypatch.setattr(storage,'DB_FILE',storage.APP_DIR/'worker_client.sqlite3')
    monkeypatch.setattr(hook_component_update,'assert_wechat_stopped',lambda:None)
    dep=HookDeployment('synthetic',r'C:\Work\WeChat.exe','a'*64,31981,31982)
    with storage.db_connection() as db:
        for key,value in ((DEPLOYMENT_KEY,dep.to_payload()),(TRANSPORT_KEY,{'mode':'hook'}),
                (INSTALLATION_KEY,{'schema_version':1,'api_base_url':identity_client.base_url})):
            preparation._save(db,key,value)
        db.commit()
    worker=new_bound_worker('A')
    credentials=HookWorkerCredentials(worker['id'],worker['worker_token'],'A')
    a=identity_client.heartbeat(credentials,HookHeartbeatIdentity('wxid_synthetic_a','process-A',dep.revision,dep.dll_sha256),
        HookHeartbeatState('idle','ready','logged_in',None,None,'{}'))
    assert not a.blocked
    if condition!='not_reset':
        result=reset_from_current_binding(client, worker)
        assert result.status_code==200,result.text
    if condition=='backend_inflight':
        with SessionLocal() as db:
            w=db.get(Worker,worker['id']);w.inflight_flow_state={'flow_id':'original','status':'draining'};db.commit()
    binding=Binding(worker['id'],'wrong-token' if condition=='wrong_token' else worker['worker_token'],
        'wrong-instance' if condition=='wrong_instance' else 'A','running')
    storage.save_binding(binding)
    target=tmp_path/'profile.json'
    with pytest.raises(ValueError,match='HOOK_RDV_ALLOCATION_FAILED'):
        preparation.prepare(target)  # Real HTTP/auth/reset/settlement route, no stub allocation.
    assert storage.load_binding()==binding and load_hook_deployment()==dep and not target.exists()
    with SessionLocal() as db:
        assert not list(db.scalars(select(HookInstallation)))
        if condition=='backend_inflight':assert db.get(Worker,worker['id']).inflight_flow_state['flow_id']=='original'
