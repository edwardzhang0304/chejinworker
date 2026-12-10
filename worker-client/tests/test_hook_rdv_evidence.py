import hashlib
import importlib.util
import json
import sqlite3
import subprocess
import uuid
import zipfile
from dataclasses import replace
from pathlib import Path
import pytest
from chejin_worker_client import hook_rdv_diagnostics as diagnostics
from chejin_worker_client.hook_config import HookDeployment, DEPLOYMENT_KEY
from chejin_worker_client.diagnostic_bundle import export_bundle


def deployment():
    return HookDeployment('synthetic',r'C:\Work\WeChat.exe','a'*64,31981,31982,'12345678',str(uuid.uuid4()))

def test_actual_zip_contains_current_rdv_even_without_incident_and_preserves_source(tmp_path,monkeypatch):
    root=tmp_path/'data';root.mkdir();dep=deployment();db_path=root/'worker_client.sqlite3'
    from chejin_worker_client.hook_rdv_reprepare import OWNER_KEY, INTENT_KEY
    secret = 'synthetic-revoked-worker-token'
    with sqlite3.connect(db_path) as db:
        db.execute('CREATE TABLE client_settings(key TEXT,value TEXT)')
        db.execute('INSERT INTO client_settings VALUES (?,?)',(DEPLOYMENT_KEY,json.dumps(dep.to_payload())))
        db.execute('INSERT INTO client_settings VALUES (?,?)',(OWNER_KEY,json.dumps({'worker_token':secret})))
        db.execute('INSERT INTO client_settings VALUES (?,?)',(INTENT_KEY,json.dumps({'phase':'configured','owner':'private-owner-digest'})))
    observed={'status':'read','process_count':1,'processes':[{'path_matches':True,'rdv':['12345678']}],
              'shortcut':{'status':'read','path_matches':True,'rdv':['12345678']}}
    monkeypatch.setattr(diagnostics,'observe_windows',lambda _:observed)
    before=hashlib.sha256(db_path.read_bytes()).hexdigest()
    output=export_bundle(root,tmp_path/'evidence.zip')
    with zipfile.ZipFile(output) as z:
        evidence=json.loads(z.read('state/installation-rdv.json'))
        assert evidence['process_matches'] and evidence['shortcut_matches']
        assert evidence['configured_rdv']==dep.rdv and evidence['application_id']==dep.rdv_application_id
        assert evidence['preparation_phase']=='configured'
        assert not any('rdv-application.json' in n or n.endswith('.sqlite3') for n in z.namelist())
        for name in z.namelist():
            assert secret.encode() not in z.read(name)
            assert b'private-owner-digest' not in z.read(name)
    assert hashlib.sha256(db_path.read_bytes()).hexdigest()==before


def test_mismatch_missing_timeout_and_legacy_evidence():
    dep=deployment()
    observed={'status':'read','process_count':1,'processes':[{'path_matches':True,'rdv':['12345679']}], 'shortcut':{'status':'missing'}}
    result=diagnostics.snapshot(deployment=dep,observe=lambda _:observed)
    assert result['process_matches'] is False and result['shortcut_matches'] is None
    def timeout(_):raise subprocess.TimeoutExpired('synthetic',5)
    assert diagnostics.snapshot(deployment=dep,observe=timeout)['observation']=={'status':'timeout'}
    observed['processes'][0]['rdv']=[]
    result=diagnostics.snapshot(deployment=replace(dep,rdv=None,rdv_application_id=None),observe=lambda _:observed)
    assert result['mode']=='legacy' and result['process_matches']
