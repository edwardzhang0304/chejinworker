"""Synthetic HTTP, database concurrency and real local installer/account pipeline."""
import hashlib
import json
import secrets
import uuid
from concurrent.futures import ThreadPoolExecutor
from test_hook_account_http import reset_from_current_binding
import pytest
from fastapi.testclient import TestClient
from sqlalchemy import create_engine, select, func
from sqlalchemy.orm import Session
from app.main import app
from app.core.database import Base, SessionLocal, engine
from app.models.hook_installation import HookInstallation
from app.models.worker import Worker
from app.services import hook_installation_service as service

client=TestClient(app)

@pytest.fixture
def clean():
    Base.metadata.drop_all(engine); Base.metadata.create_all(engine)

def allocate(appid, proof):
    return client.post('/api/hook-installations/allocate',json={'application_id':appid},headers={'X-Installation-Proof':proof})

@pytest.mark.real_auth
def test_first_install_needs_no_admin_or_worker_token(clean):
    appid=str(uuid.uuid4());proof=secrets.token_urlsafe(32)
    first=allocate(appid,proof)
    assert first.status_code==200,first.text
    assert allocate(appid,proof).json()['data']==first.json()['data']
    assert allocate(appid,secrets.token_urlsafe(32)).status_code==403
    with SessionLocal() as db:
        row=db.scalar(select(HookInstallation));assert row.worker_id is None
        assert row.proof_hash==hashlib.sha256(proof.encode()).hexdigest()
        assert db.scalar(select(func.count()).select_from(Worker))==0
    assert client.post('/api/workers/any/installation-preparation-code').status_code==404

def test_invalid_proof_and_application_do_not_allocate(clean):
    for proof in ['', 'synthetic-secret-invalid']:
        result=allocate(str(uuid.uuid4()),proof)
        assert result.status_code==403 and 'synthetic-secret-invalid' not in result.text
    assert allocate('bad',secrets.token_urlsafe(32)).status_code==400  # Existing API validation envelope.
    with SessionLocal() as db:assert db.scalar(select(func.count()).select_from(HookInstallation))==0

def test_collision_retries_are_bounded(clean,monkeypatch):
    calls=[]
    def fixed(n):calls.append(n);return 7
    monkeypatch.setattr(service.secrets,'randbelow',fixed)
    assert allocate(str(uuid.uuid4()),secrets.token_urlsafe(32)).status_code==200
    calls.clear()
    appid=str(uuid.uuid4());proof=secrets.token_urlsafe(32)
    assert allocate(appid,proof).status_code==503
    assert len(calls)==16
    values=iter([7,8]);monkeypatch.setattr(service.secrets,'randbelow',lambda _:next(values))
    assert allocate(appid,proof).status_code==200

def test_ten_devices_and_same_fresh_device_parallel(tmp_path):
    db_engine=create_engine('sqlite:///'+str(tmp_path/'parallel.db'),connect_args={'timeout':30})
    Base.metadata.create_all(db_engine)
    def claim(pair):
        with Session(db_engine) as db:
            result=service.allocate(db,*pair);db.commit();return result
    pairs=[(str(uuid.uuid4()),secrets.token_urlsafe(32)) for _ in range(10)]
    with ThreadPoolExecutor(max_workers=10) as pool:results=list(pool.map(claim,pairs))
    assert len({r['rdv'] for r in results})==10
    pair=(str(uuid.uuid4()),secrets.token_urlsafe(32))
    with ThreadPoolExecutor(max_workers=10) as pool:results=list(pool.map(claim,[pair]*10))
    assert all(r==results[0] for r in results)
    # New DB session represents restart / lost HTTP response.
    assert claim(pair)==results[0]
    db_engine.dispose()

def new_bound_worker(name):
    w=client.post('/api/workers',json={'worker_name':name,'platform':'windows'}).json()['data']
    s=client.post('/api/sales',json={'sales_name':name,'phone': '13800000014' if name=='A' else '13800000006','enabled':True}).json()['data']
    assert client.post(f"/api/sales/{s['id']}/worker-binding",json={'worker_id':w['id']}).status_code==200
    assert client.post(f"/api/workers/{w['id']}/client-bind",json={'worker_token':w['worker_token'],'client_instance_id':name}).status_code==200
    return w

def test_installer_to_shortcut_process_heartbeat_and_other_worker_cannot_claim(clean,tmp_path):
    from chejin_worker_client.hook_config import HookDeployment
    from chejin_worker_client.hook_rdv_setup import prepare_profile
    from chejin_worker_client.hook_installation import deployment_launch_information
    from chejin_worker_client.hook_backend import HookHeartbeatIdentity
    from chejin_worker_client.hook_process import HookProcessSnapshot
    dep=HookDeployment('synthetic',r'C:\Work\WeChat.exe','a'*64,31981,31982)
    profile={'schema_version':1,'api_base_url':'https://synthetic.example/api','deployment':dep.to_payload()}
    requests=[]
    def claim(url,appid,proof):
        requests.append(appid)
        result=allocate(appid,proof);assert result.status_code==200,result.text
        return result.json()['data']
    saved=prepare_profile(profile,tmp_path/'profile.json',allocate=claim)
    dep=HookDeployment.from_payload(saved['deployment'])
    launch=deployment_launch_information({'schema_version':1,'api_base_url':profile['api_base_url']},dep)
    process=HookProcessSnapshot(123,100.0,dep.wechat_exe,'3.9.10.16',0x14c,0x14c,dep.dll_sha256,True,tuple(launch['arguments']),(123,),1,False)
    process.validate(dep)
    assert launch['arguments'][-1]=='RDV='+dep.rdv
    context=HookHeartbeatIdentity('wxid_synthetic','process-A',dep.revision,dep.dll_sha256,rdv=dep.rdv,rdv_application_id=dep.rdv_application_id).payload()
    w=new_bound_worker('A')
    def heartbeat(worker,identity,instance):
        body={'running_status':'idle','run_status':'paused','client_instance_id':instance,'rpa_component_status':'ready','wechat_status':'logged_in','hook_context':identity}
        return client.post(f"/api/workers/{worker['id']}/heartbeat",json=body,headers={'X-Worker-Token':worker['worker_token']})
    wrong={**context,'rdv':'10000000' if dep.rdv!='10000000' else '10000001'}
    assert heartbeat(w,wrong,'A').json()['data']['hook_context']['blocked']
    with SessionLocal() as db:
        assert db.get(Worker,w['id']).hook_self_wxid is None
        assert db.scalar(select(HookInstallation)).worker_id is None
    result=heartbeat(w,context,'A');assert result.status_code==200,result.text
    assert not result.json()['data']['hook_context']['blocked']
    with SessionLocal() as db:assert db.scalar(select(HookInstallation)).worker_id==w['id']
    second=new_bound_worker('B')
    other={**context,'self_wxid':'wxid_other'}
    assert heartbeat(second,other,'B').json()['data']['hook_context']['blocked']
    assert heartbeat(w,other,'A').json()['data']['hook_context']['blocked']
    # Restart consumes saved config even if allocation endpoint is unavailable.
    assert prepare_profile(profile,tmp_path/'profile.json',allocate=lambda *a:pytest.fail('daily allocation'))==saved
    assert len(requests)==1


def _heartbeat(worker, context, instance='A'):
    return client.post(f"/api/workers/{worker['id']}/heartbeat", json={
        'running_status':'idle','run_status':'paused','client_instance_id':instance,
        'rpa_component_status':'ready','wechat_status':'logged_in','hook_context':context},
        headers={'X-Worker-Token':worker['worker_token']})


def _reset_and_bind(worker, instance='A'):
    response=reset_from_current_binding(client, worker)
    assert response.status_code==200,response.text
    updated=response.json()['data']
    response=client.post(f"/api/workers/{worker['id']}/client-bind",json={
        'worker_token':updated['worker_token'],'client_instance_id':instance})
    assert response.status_code==200,response.text
    return updated


def _context(account, allocation=None):
    value={'self_wxid':account,'process_generation':'synthetic-generation',
        'deployment_revision':'synthetic','dll_sha256':'a'*64,'wechat_file_version':'3.9.10.16'}
    if allocation:
        value.update(rdv=allocation['rdv'],rdv_application_id=allocation['application_id'])
    return value



def prepare(worker, instance='A'):
    return client.post(f"/api/workers/{worker['id']}/hook-preparation",
        headers={'X-Worker-Token':worker['worker_token']},json={'client_instance_id':instance})


def test_reset_prepares_before_login_and_old_token_cannot_do_business(clean):
    a=allocate(str(uuid.uuid4()),secrets.token_urlsafe(32)).json()['data']
    old=new_bound_worker('A')
    assert not _heartbeat(old,_context('wxid_synthetic_a',a)).json()['data']['hook_context']['blocked']
    assert prepare(old).status_code==403
    reset=reset_from_current_binding(client, old).json()['data']
    assert _heartbeat(old,_context('wxid_synthetic_a',a)).status_code==401
    assert prepare({**old,'worker_token':'wrong-token'}).status_code==403
    assert prepare(old,'wrong-instance').status_code==403
    response=prepare(old);assert response.status_code==200,response.text
    b=response.json()['data'];assert b['rdv']!=a['rdv']
    assert prepare(old).json()['data']==b
    with SessionLocal() as db:
        records=list(db.scalars(select(HookInstallation)))
        assert len(records)==2 and sum(row.self_wxid is None for row in records)==1
    # No additional restart after B login: seed was already prepared.
    assert client.post(f"/api/workers/{old['id']}/client-bind",json={
        'worker_token':reset['worker_token'],'client_instance_id':'B-device'}).status_code==200
    wrong=_heartbeat(reset,_context('wxid_synthetic_b',a),'B-device').json()['data']
    assert wrong['hook_context']['reason_code']=='HOOK_RDV_PREPARATION_REQUIRED'
    result=_heartbeat(reset,_context('wxid_synthetic_b',b),'B-device').json()['data']
    assert not result['hook_context']['blocked'] and result['run_status']!='running'
    assert prepare(old).status_code==409
    with SessionLocal() as db:
        assert {row.self_wxid for row in db.scalars(select(HookInstallation))}=={'wxid_synthetic_a','wxid_synthetic_b'}


def test_legacy_upgrade_unchanged_reset_requires_prepare_and_rejects_old_login(clean):
    old=new_bound_worker('A')
    assert not _heartbeat(old,_context('wxid_legacy_a')).json()['data']['hook_context']['blocked']
    with SessionLocal() as db:assert db.scalar(select(func.count()).select_from(HookInstallation))==0
    reset=reset_from_current_binding(client, old).json()['data']
    b=prepare(old).json()['data']
    assert client.post(f"/api/workers/{old['id']}/client-bind",json={
        'worker_token':reset['worker_token'],'client_instance_id':'A'}).status_code==200
    assert _heartbeat(reset,_context('wxid_legacy_b')).json()['data']['hook_context']['reason_code']=='HOOK_RDV_PREPARATION_REQUIRED'
    assert _heartbeat(reset,_context('wxid_legacy_a',b)).json()['data']['hook_context']['reason_code']=='HOOK_RDV_NEW_ACCOUNT_REQUIRED'
    result=_heartbeat(reset,_context('wxid_legacy_b',b)).json()['data']
    assert not result['hook_context']['blocked'] and result['run_status']!='running'


def test_reset_preparation_cannot_discard_original_inflight_records(clean):
    old=new_bound_worker('A')
    _heartbeat(old,_context('wxid_legacy_a'))
    reset_from_current_binding(client, old)
    with SessionLocal() as db:
        worker=db.get(Worker,old['id']);worker.inflight_flow_state={'flow_id':'original','status':'draining'};db.commit()
    response=prepare(old);assert response.status_code==409,response.text
    assert response.json()['code']=='HOOK_RDV_SETTLEMENT_REQUIRED'
    with SessionLocal() as db:
        assert db.get(Worker,old['id']).inflight_flow_state['flow_id']=='original'
        assert db.scalar(select(func.count()).select_from(HookInstallation))==0

@pytest.mark.parametrize('pair',[
    {'rdv':'12345678'},
    {'rdv_application_id':'11111111-1111-4111-8111-111111111111'},
    {'rdv':'12345678','rdv_application_id':'x'*36},
    {'rdv':'ffffffff','rdv_application_id':'11111111-1111-4111-8111-111111111111'},
])
def test_heartbeat_uses_same_pair_validation_as_local_configuration(pair):
    from app.schemas.worker import HookHeartbeatContext
    from pydantic import ValidationError
    with pytest.raises(ValidationError):
        HookHeartbeatContext(**_context('wxid_synthetic'),**pair)
