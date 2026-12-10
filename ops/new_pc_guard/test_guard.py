import importlib.util
import json
from pathlib import Path
import sqlite3
import pytest

spec = importlib.util.spec_from_file_location('setup_guard', Path(__file__).with_name('guard.py'))
guard = importlib.util.module_from_spec(spec)
spec.loader.exec_module(guard)


def snapshot(home):
    return {str(p.relative_to(home)): p.read_bytes() for p in home.rglob('*') if p.is_file()}


@pytest.fixture
def state(tmp_path):
    home = tmp_path / 'CheJinWorkerHook'
    home.mkdir()
    profile = {'schema_version': 1, 'api_base_url': 'https://example.invalid/api', 'deployment': {
        'revision': 'synthetic', 'wechat_exe': r'C:\synthetic\WeChat.exe',
        'dll_sha256': 'a'*64, 'hook_api_port': 30009, 'receiver_port': 18019}}
    db = sqlite3.connect(home / 'worker_client.sqlite3')
    db.executescript('''CREATE TABLE binding(id TEXT); CREATE TABLE client_settings(key TEXT,value TEXT);
        CREATE TABLE c2_ingest_outbox(id TEXT); CREATE TABLE reply_send_ack_outbox(id TEXT);
        CREATE TABLE c2_runtime_state(key TEXT,value TEXT); CREATE TABLE local_logs(error_code TEXT);
        INSERT INTO c2_runtime_state VALUES ('legacy_media_recovery_cutover_v1','{}');''')
    db.commit(); db.close()
    return home, profile


def configure(state):
    home, p = state
    expected = ({'schema_version': 1, 'api_base_url': p['api_base_url']}, p['deployment'], {'mode': 'hook'},
                {'deployment_revision': p['deployment']['revision'], 'disabled': True, 'operator_confirmed': True})
    with sqlite3.connect(home/'worker_client.sqlite3') as db:
        db.executemany('INSERT INTO client_settings VALUES (?,?)', zip(guard.KEYS, map(json.dumps, expected)))


def test_fresh_inspection_does_not_create_home(tmp_path):
    home = tmp_path/'missing'
    assert guard.inspect(home)['reason'] == 'fresh'
    assert not home.exists()


def test_empty_or_diagnostic_directory_can_continue_without_deleting(tmp_path):
    home = tmp_path/'home'; home.mkdir()
    assert guard.inspect(home)['allowed']
    report = home/'artifacts/hook/component-updates/failed.json'
    report.parent.mkdir(parents=True); report.write_text('{"status":"failed"}')
    before = snapshot(home)
    assert guard.inspect(home)['reason'] == 'diagnostic_only'
    assert snapshot(home) == before


def test_failed_first_launch_empty_database_can_continue(state):
    home, p = state; before = snapshot(home)
    assert guard.inspect(home, p)['reason'] == 'unconfigured_empty_database'
    assert snapshot(home) == before


def test_configured_but_shortcut_failed_can_continue(state):
    configure(state); home,p = state; before = snapshot(home)
    assert guard.inspect(home,p)['reason'] == 'same_unbound_installation'
    assert snapshot(home) == before


@pytest.mark.parametrize('table', ['binding','c2_ingest_outbox','reply_send_ack_outbox'])
def test_existing_business_never_admitted_or_changed(state, table):
    configure(state); home,p=state
    with sqlite3.connect(home/'worker_client.sqlite3') as db: db.execute('INSERT INTO '+table+' VALUES (?)',('synthetic-protected',))
    before=snapshot(home)
    assert guard.inspect(home,p)['reason']=='SETUP_EXISTING_BUSINESS_DATA'
    assert snapshot(home)==before


def test_existing_recovery_state_blocks(state):
    home,p=state
    with sqlite3.connect(home/'worker_client.sqlite3') as db: db.execute("INSERT INTO c2_runtime_state VALUES ('unknown_send','{}')")
    assert guard.inspect(home,p)['reason']=='SETUP_EXISTING_RECOVERY_STATE'


@pytest.mark.parametrize('field,value', [('revision','different'),('hook_api_port',31000),('dll_sha256','b'*64)])
def test_different_deployment_never_overwritten(state,field,value):
    configure(state); home,p=state; p['deployment'][field]=value; before=snapshot(home)
    assert guard.inspect(home,p)['reason']=='SETUP_DIFFERENT_DEPLOYMENT'
    assert snapshot(home)==before


def test_partial_config_blocks(state):
    home,p=state
    with sqlite3.connect(home/'worker_client.sqlite3') as db: db.execute('INSERT INTO client_settings VALUES (?,?)',(guard.KEYS[0],'{}'))
    assert not guard.inspect(home,p)['allowed']


@pytest.mark.parametrize('name', ['transactions/unknown-send.json','unknown.bin'])
def test_unknown_file_preserved_and_blocked(state,name):
    home,p=state; f=home/name; f.parent.mkdir(parents=True,exist_ok=True); f.write_bytes(b'protected')
    before=snapshot(home)
    assert not guard.inspect(home,p)['allowed']
    assert snapshot(home)==before


def test_corrupt_database_not_reinitialized(state):
    home,p=state; f=home/'worker_client.sqlite3'; f.write_bytes(b'not a database')
    with pytest.raises(sqlite3.DatabaseError): guard.inspect(home,p)
    assert f.read_bytes()==b'not a database'


def test_unknown_table_with_records_blocks(state):
    home,p=state
    with sqlite3.connect(home/'worker_client.sqlite3') as db:
        db.executescript("CREATE TABLE future_outbox(x TEXT);INSERT INTO future_outbox VALUES ('protected');")
    assert not guard.inspect(home,p)['allowed']


def test_previous_error_codes_without_sensitive_content(state):
    home,p=state
    with sqlite3.connect(home/'worker_client.sqlite3') as db:
        db.executemany('INSERT INTO local_logs VALUES (?)', [('HOOK_INSTALL_COMPONENT_HASH_MISMATCH',),('private token text',)])
    r=guard.inspect(home,p)
    assert r['prior_error_codes']==['HOOK_INSTALL_COMPONENT_HASH_MISMATCH']
    assert 'private' not in json.dumps(r)
