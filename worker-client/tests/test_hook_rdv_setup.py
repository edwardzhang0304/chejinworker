"""Synthetic installation/recovery only: no native DLL and no live backend."""
import json
import uuid
from dataclasses import replace
from contextlib import ExitStack
from pathlib import Path
from types import SimpleNamespace
import pytest
from chejin_worker_client import hook_rdv_setup as setup
from chejin_worker_client.hook_config import HookDeployment, DEPLOYMENT_KEY, load_hook_deployment
from chejin_worker_client.hook_installation import deployment_launch_information
from chejin_worker_client.hook_process import HookProcessSnapshot, HookProcessError
from chejin_worker_client.hook_backend import HookHeartbeatIdentity
from test_hook_component_update import installation

@pytest.fixture
def profile():
    return {'schema_version':1,'api_base_url':'https://synthetic.example/api','deployment':HookDeployment('synthetic',r'C:\Work\WeChat.exe','a'*64,31981,31982).to_payload()}

def answer(url, application_id, code):
    assert len(code)==43
    return {'application_id':application_id,'rdv':'12345678'}

def test_lost_response_and_profile_write_failure_reuse_saved_id(profile,tmp_path,monkeypatch):
    target=tmp_path/'profile.json';calls=[]
    def lost(url,appid,code):
        calls.append(appid)
        assert json.loads((tmp_path/'rdv-application.json').read_text())['application_id']==appid
        raise ValueError('HOOK_RDV_ALLOCATION_UNAVAILABLE')
    with pytest.raises(ValueError):setup.prepare_profile(profile,target,allocate=lost)
    real=setup.atomic_json
    def no_space(path,value):
        if Path(path)==target:raise OSError('disk full')
        real(path,value)
    def allocate(url,appid,code):calls.append(appid);return answer(url,appid,code)
    monkeypatch.setattr(setup,'atomic_json',no_space)
    with pytest.raises(OSError):setup.prepare_profile(profile,target,allocate=allocate)
    assert not target.exists()
    monkeypatch.setattr(setup,'atomic_json',real)
    saved=setup.prepare_profile(profile,target,allocate=allocate)
    assert len(set(calls))==1 and saved['deployment']['rdv_application_id']==calls[0]
    before=target.read_bytes()
    assert setup.prepare_profile(profile,target,allocate=lambda *a:pytest.fail('must not allocate'))==saved
    assert target.read_bytes()==before
    proof=json.loads((tmp_path/'rdv-application.json').read_text())['installation_proof']
    assert proof not in target.read_text()

def test_application_write_failure_never_requests_code_or_backend(profile,tmp_path,monkeypatch):
    monkeypatch.setattr(setup,'atomic_json',lambda *args:(_ for _ in ()).throw(OSError('disk full')))
    with pytest.raises(OSError):setup.prepare_profile(profile,tmp_path/'profile.json',allocate=lambda *a:pytest.fail('network'))

def test_legacy_profile_preserved_and_bad_receipt_cannot_create_shortcut(profile,tmp_path):
    target=tmp_path/'profile.json';target.write_text(json.dumps(profile))
    before=target.read_bytes()
    assert setup.prepare_profile(profile,target)==profile
    assert before==target.read_bytes()
    target.unlink()
    with pytest.raises(ValueError,match='RESPONSE_INVALID'):
        setup.prepare_profile(profile,target,allocate=lambda *a:{'application_id':str(uuid.uuid4()),'rdv':'12345678'})
    assert not target.exists()

def test_shortcut_rebuild_uses_same_config_and_actual_process_must_match(profile,tmp_path):
    saved=setup.prepare_profile(profile,tmp_path/'profile.json',allocate=answer)
    dep=HookDeployment.from_payload(saved['deployment'])
    launch=deployment_launch_information({k:saved[k] for k in ('schema_version','api_base_url')},dep)
    assert launch['arguments']==['StartPort=31981','ConnectType=http','RecvType=0','RDV=12345678']
    process=HookProcessSnapshot(123,100.0,dep.wechat_exe,'3.9.10.16',0x14c,0x14c,dep.dll_sha256,True,tuple(launch['arguments']),(123,),1,False)
    process.validate(dep)
    for args in [process.command_arguments[:-1],process.command_arguments[:-1]+('RDV=12345679',),process.command_arguments+('RDV=12345678',)]:
        with pytest.raises(HookProcessError,match='ARGUMENTS'):replace(process,command_arguments=args).validate(dep)
    identity=HookHeartbeatIdentity('wxid_synthetic','generation',dep.revision,dep.dll_sha256,rdv=dep.rdv,rdv_application_id=dep.rdv_application_id)
    assert identity.payload()['rdv']==dep.rdv
    assert identity.payload()['rdv_application_id']==dep.rdv_application_id

@pytest.mark.parametrize('rdv,appid',[('0',str(uuid.uuid4())),('ffffffff',str(uuid.uuid4())),('12345678',None),(None,str(uuid.uuid4())),('12345678','bad')])
def test_invalid_pairs_fail_closed(profile,rdv,appid):
    with pytest.raises(ValueError):HookDeployment.from_payload({**profile['deployment'],'rdv':rdv,'rdv_application_id':appid})

def test_component_update_and_rollback_keep_rdv_and_old_proofs(installation):
    from chejin_worker_client import storage,hook_component_update as update
    candidate,target,pending,activation=installation
    appid=str(uuid.uuid4())
    with storage.db_connection() as db:
        raw=json.loads(db.execute('SELECT value FROM client_settings WHERE key=?',(DEPLOYMENT_KEY,)).fetchone()[0]);raw.update(rdv='12345678',rdv_application_id=appid)
        db.execute('UPDATE client_settings SET value=? WHERE key=?',(json.dumps(raw),DEPLOYMENT_KEY));db.commit()
    for rollback in (False,True):
        update.update_component(None if rollback else candidate,rollback=rollback,automatic_text_disabled=True)
        dep=load_hook_deployment()
        assert (dep.rdv,dep.rdv_application_id)==('12345678',appid)
        assert dep.launch_arguments[-1]=='RDV=12345678'
        assert pending.read_bytes()==b'original unresolved send proof'
        assert activation.read_bytes()==b'synthetic existing activation'

def test_cli_allocation_then_launch_report_and_existing_data_guard(profile,tmp_path,monkeypatch):
    from chejin_worker_client import main,config,release_transport
    home=tmp_path/'data';profile_path=tmp_path/'profile.json';source=tmp_path/'pending.json';report=tmp_path/'report.json'
    source.write_text(json.dumps(profile))
    monkeypatch.setattr(config,'CONFIG',SimpleNamespace(app_dir=home))
    monkeypatch.setattr(release_transport,'selected_release_channel',lambda _: 'gray-hook')
    real=setup.prepare_profile
    monkeypatch.setattr(setup,'prepare_profile',lambda p,t:real(p,t,allocate=answer))
    def run(args):
        monkeypatch.setattr(main.sys,'argv',['worker',*args,'--write-report',str(report)])
        with ExitStack() as stack:return main._main(stack)
    assert run(['--hook-prepare-profile',str(source),'--hook-profile-output',str(profile_path)])==0
    assert run(['--hook-profile-launch-info',str(profile_path)])==0
    assert json.loads(report.read_text())['arguments'][-1]=='RDV=12345678'
    home.mkdir(exist_ok=True);(home/'unknown-business-record').write_text('keep')
    assert run(['--hook-prepare-profile',str(source),'--hook-profile-output',str(profile_path)])==4
    assert json.loads(report.read_text())['error_code']=='HOOK_INSTALL_EXISTING_DATA_REQUIRES_REVIEW'
    assert (home/'unknown-business-record').read_text()=='keep'
