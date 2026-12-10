"""Synthetic offline fixtures only; never loads or sends through WeChat."""
import hashlib
import importlib.util
import json
from pathlib import Path
import sqlite3
import sys
import pytest

ROOT=Path(__file__).resolve().parents[2]
spec=importlib.util.spec_from_file_location('component_fixture',ROOT/'worker-client/tests/test_hook_component_update.py')
fixture=importlib.util.module_from_spec(spec);spec.loader.exec_module(fixture)
installation=fixture.installation
from chejin_worker_client import hook_component_update as update
from chejin_worker_client.hook_config import DEPLOYMENT_KEY,VOICE_SETTING_KEY
spec=importlib.util.spec_from_file_location('maintenance',Path(__file__).with_name('maintenance.py'))
maintenance=importlib.util.module_from_spec(spec);spec.loader.exec_module(maintenance)


def rows(home):
    with sqlite3.connect(home/'worker_client.sqlite3') as db:
        return {name:list(db.execute('SELECT * FROM "'+name+'"')) for (name,) in db.execute(
            "SELECT name FROM sqlite_master WHERE type='table' ORDER BY name")}


@pytest.fixture
def case(installation,monkeypatch,tmp_path):
    candidate,target,pending,activation=installation
    monkeypatch.setattr(maintenance,'NEW_SHA',update.NEW_HASH)
    monkeypatch.setattr(maintenance,'OLD_SHA',update.OLD_HASH)
    monkeypatch.setattr(maintenance,'check_worker',lambda directory:None)
    monkeypatch.setattr(maintenance,'check_desktop_and_processes',lambda:None)
    home=fixture.storage.APP_DIR
    # Non-empty retained records. No pruning, migrations or state reset are allowed.
    with sqlite3.connect(home/'worker_client.sqlite3') as db:
        db.execute('CREATE TABLE retained_test_evidence (kind TEXT, payload BLOB)')
        db.executemany('INSERT INTO retained_test_evidence VALUES (?,?)',[(k,b'unchanged-'+k.encode()) for k in
            ['unuploaded_voice','unknown_send','callback','unfinished_task','binding_proof','pause','fault']])
    return home,candidate,target,pending,activation


def perform(case,**kw):
    home,candidate,*_=case
    return maintenance.maintain(home,home,candidate,confirmed=True,**kw)


def test_full_component_cycle_preserves_all_business_tables_and_proofs(case):
    home,candidate,target,pending,activation=case
    before=rows(home); proof=pending.read_bytes();license_before=activation.read_bytes()
    result=perform(case)
    assert result['status']=='installed_pending_validation'
    assert result['launch']['arguments']==['StartPort=49883','ConnectType=http','RecvType=0']
    assert target.read_bytes()==candidate.read_bytes()
    after=rows(home)
    assert set(after)==set(before)
    for table in before:
        if table!='client_settings':assert after[table]==before[table]
    assert [r for r in after['client_settings'] if r[0] not in (DEPLOYMENT_KEY,VOICE_SETTING_KEY)]==[r for r in before['client_settings'] if r[0] not in (DEPLOYMENT_KEY,VOICE_SETTING_KEY)]
    assert perform(case)['status']=='installed_pending_validation'
    assert rows(home)==after
    assert perform(case,rollback=True)['status']=='rolled_back'
    assert rows(home)==before and update._hash(target)==update.OLD_HASH
    assert pending.read_bytes()==proof and activation.read_bytes()==license_before
    assert perform(case,rollback=True)['status']=='rolled_back'
    assert perform(case)['status']=='installed_pending_validation'


@pytest.mark.parametrize('failure',['replace','commit'])
def test_interrupted_transaction_retries_and_rolls_back_without_record_loss(case,monkeypatch,failure):
    home,candidate,target,*_=case;before=rows(home)
    if failure=='replace':
        original=update._atomic
        def atomic(path,data):
            original(path,data)
            if path==target:raise SystemExit('power loss')
        monkeypatch.setattr(update,'_atomic',atomic)
    else:
        from contextlib import contextmanager
        original=maintenance.ExistingStore.db_connection
        class Connection:
            def __init__(self,db):self.db=db
            def __getattr__(self,n):return getattr(self.db,n)
            def commit(self):raise OSError('simulated disk failure')
        @contextmanager
        def connection(self):
            with original(self) as db:yield Connection(db)
        monkeypatch.setattr(maintenance.ExistingStore,'db_connection',connection)
    with pytest.raises((SystemExit,OSError)):perform(case)
    if failure=='replace':monkeypatch.setattr(update,'_atomic',original)
    else:monkeypatch.setattr(maintenance.ExistingStore,'db_connection',original)
    assert perform(case)['status']=='installed_pending_validation'
    perform(case,rollback=True)
    assert rows(home)==before and update._hash(target)==update.OLD_HASH


@pytest.mark.parametrize('failure',['bad_candidate','wrong_installed','running','missing_confirmation','db_missing','wechat_live','worker_live','data_busy','unknown_backup'])
def test_refusals_preserve_data(case,monkeypatch,failure):
    from chejin_worker_client import single_instance,update_data_access
    home,candidate,target,*_=case
    confirmed=True
    held=None
    if failure=='bad_candidate':candidate.write_bytes(b'bad')
    if failure=='wrong_installed':target.write_bytes(b'unknown')
    if failure=='running':
        with sqlite3.connect(home/'worker_client.sqlite3') as db:db.execute("UPDATE binding SET run_status='running'")
    if failure=='missing_confirmation':confirmed=False
    if failure=='db_missing':
        with pytest.raises(ValueError):maintenance.ExistingStore(home/'missing')
        assert not (home/'missing').exists();return
    if failure=='wechat_live':monkeypatch.setattr(update,'assert_wechat_stopped',lambda:(_ for _ in ()).throw(ValueError('HOOK_COMPONENT_WECHAT_RUNNING')))
    if failure=='worker_live':monkeypatch.setattr(single_instance,'acquire_single_instance',lambda:(_ for _ in ()).throw(single_instance.SingleInstanceAlreadyRunning('busy')))
    if failure=='data_busy':held=update_data_access.DataAccess(update_data_access.lock_path(home),True)
    if failure=='unknown_backup':
        perform(case)
        (home/'transactions/hook/components'/update.NEW_HASH/'original-version.dll').write_bytes(b'corrupt')
    before=rows(home);file_before=target.read_bytes()
    try:
        with pytest.raises((ValueError,RuntimeError)):
            maintenance.maintain(home,home,candidate,confirmed=confirmed)
    finally:
        if held:held.close()
    assert rows(home)==before and target.read_bytes()==file_before


def test_component_descriptor_refuses_unbounded_or_equal_hashes():
    for value in ['', 'abc', 'F'*64]:
        with pytest.raises(ValueError):update.ComponentRelease(value,'r',(update.OLD_HASH,))
    with pytest.raises(ValueError):update.ComponentRelease(update.NEW_HASH,'r',(update.NEW_HASH,))


def test_existing_store_does_not_initialize_or_migrate(tmp_path):
    db=tmp_path/'worker_client.sqlite3'
    with sqlite3.connect(db) as c:c.execute('CREATE TABLE sentinel(x TEXT)')
    store=maintenance.ExistingStore(tmp_path)
    with pytest.raises(sqlite3.OperationalError):store.load_binding()
    with sqlite3.connect(db) as c:assert c.execute('SELECT name FROM sqlite_master').fetchall()==[('sentinel',)]


def test_sealed_worker_identity_and_executable_are_both_required(tmp_path,monkeypatch):
    internal=tmp_path/'_internal';internal.mkdir()
    exe=tmp_path/'CheJinWorkerClient.exe';exe.write_bytes(b'synthetic worker')
    monkeypatch.setattr(maintenance,'WORKER_SHA',hashlib.sha256(exe.read_bytes()).hexdigest())
    identity={'version':'0.10.35','git_commit':maintenance.SOURCE_SHA,'transport':'hook'}
    path=internal/'runtime-build-identity.json';path.write_text(json.dumps(identity))
    maintenance.check_worker(tmp_path)
    identity['version']='0.10.36';path.write_text(json.dumps(identity))
    with pytest.raises(ValueError):maintenance.check_worker(tmp_path)
    identity['version']='0.10.35';path.write_text(json.dumps(identity));exe.write_bytes(b'modified')
    with pytest.raises(ValueError):maintenance.check_worker(tmp_path)


def test_native_single_instance_conflicts_when_held():
    if sys.platform!='win32':pytest.skip('Windows mutex only')
    from chejin_worker_client.single_instance import acquire_single_instance,SingleInstanceAlreadyRunning
    guard=acquire_single_instance()
    try:
        with pytest.raises(SingleInstanceAlreadyRunning):acquire_single_instance()
    finally:guard.release()
