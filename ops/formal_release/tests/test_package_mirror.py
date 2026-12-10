"""Exact-byte package mirror cannot change source, reports, or release success."""
import hashlib,json,os,sys,subprocess
from pathlib import Path
from unittest.mock import patch
import pytest
sys.path.insert(0,str(Path(__file__).resolve().parents[1]))
import artifact_store as s
RAW=b'SYNTHETIC SEALED PACKAGE'
HASH=hashlib.sha256(RAW).hexdigest()
ID=s.artifact_id('42','1','CheJinWorkerClient_V0.10.38',HASH)
META={'id':123,'state':'uploaded','name':'CheJinWorkerClient_V0.10.38-'+HASH+'.zip','label':ID,'size':len(RAW),'digest':'sha256:'+HASH}
ENV={'CHEJIN_RELEASE_PACKAGE_MIRRORS':json.dumps({ID:'123'})}

def write_download(args,**kwargs):
 assert args==['gh','api','repos/'+s.REPO+'/releases/assets/123','-H','Accept: application/octet-stream']
 kwargs['stdout'].write(RAW)
 return subprocess.CompletedProcess(args,0)

def test_exact_package_uses_fixed_repository_asset_and_no_ssh():
 with patch.dict(os.environ,ENV),patch.object(s.subprocess,'check_output',return_value=json.dumps(META).encode()),patch.object(s.subprocess,'run',side_effect=write_download),patch.object(s,'ssh') as ssh:
  assert s.download(ID)==RAW
  ssh.assert_not_called()

@pytest.mark.parametrize('field,value',[('id',124),('state','new'),('name','other.zip'),('label',ID.replace(':42:',':43:')),('size',0),('size',s.MAX_BYTES+1),('size',True),('digest','sha256:'+'a'*64)])
def test_wrong_asset_identity_fails_before_download(field,value):
 with patch.dict(os.environ,ENV),patch.object(s.subprocess,'check_output',return_value=json.dumps({**META,field:value}).encode()),patch.object(s.subprocess,'run') as run,patch.object(s,'ssh') as ssh,pytest.raises(ValueError,match='IDENTITY'):
  s.download(ID)
 run.assert_not_called();ssh.assert_not_called()

@pytest.mark.parametrize('body,code',[(RAW[:-1],'SIZE_MISMATCH'),(b'x'*len(RAW),'HASH_MISMATCH')])
def test_truncated_or_corrupted_mirror_cannot_fall_back(body,code):
 def download(args,**kwargs):kwargs['stdout'].write(body)
 with patch.dict(os.environ,ENV),patch.object(s.subprocess,'check_output',return_value=json.dumps(META).encode()),patch.object(s.subprocess,'run',side_effect=download),patch.object(s,'ssh') as ssh,pytest.raises(ValueError,match=code):
  s.download(ID)
 ssh.assert_not_called()

@pytest.mark.parametrize('mapping',[[],{ID:'123/../../other'}, {ID:123}, {s.artifact_id('42','1','source-evidence',HASH):'123'}, {'bad':'123'}])
def test_mapping_cannot_redirect_reports_or_arbitrary_endpoints(mapping):
 with patch.dict(os.environ,CHEJIN_RELEASE_PACKAGE_MIRRORS=json.dumps(mapping)),patch.object(s.subprocess,'check_output') as gh,pytest.raises(ValueError):
  s.download(ID)
 gh.assert_not_called()

def test_report_still_uses_server_with_mirrors_configured():
 def ssh(command,**kwargs):
  assert command=='get 42 1 report '+HASH
  kwargs['output_file'].write(RAW)
 with patch.dict(os.environ,ENV),patch.object(s,'ssh',side_effect=ssh),patch.object(s.subprocess,'check_output') as gh:
  assert s.download(s.artifact_id('42','1','report',HASH))==RAW
 gh.assert_not_called()

def test_mirror_outage_fails_closed_no_silent_route_change():
 with patch.dict(os.environ,ENV),patch.object(s.subprocess,'check_output',side_effect=subprocess.CalledProcessError(1,['gh'])),patch.object(s,'ssh') as ssh,pytest.raises(subprocess.CalledProcessError):
  s.download(ID)
 ssh.assert_not_called()
