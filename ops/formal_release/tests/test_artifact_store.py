import hashlib,io,json,os,sys,zipfile
from pathlib import Path
from unittest.mock import patch
import pytest
sys.path.insert(0,str(Path(__file__).resolve().parents[1]))
import artifact_store as s
import artifact_receiver as r


def put(root,raw=b'evidence',name='source-evidence-42-1',attempt='1',digest=None):
 h=digest or hashlib.sha256(raw).hexdigest();out=io.BytesIO()
 r.serve(f'put 42 {attempt} '+ 'a'*40+f' {name} {len(raw)} {h}',io.BytesIO(raw),out,root)
 return json.loads(out.getvalue())


def test_append_only_roundtrip_and_separate_attempts(tmp_path):
 a=put(tmp_path);out=io.BytesIO();r.serve('list 42',io.BytesIO(),out,tmp_path)
 assert json.loads(out.getvalue())==[a]
 out=io.BytesIO();r.serve('get 42 1 '+a['name']+' '+a['digest'][7:],io.BytesIO(),out,tmp_path)
 assert out.getvalue()==b'evidence'
 with pytest.raises(ValueError,match='ALREADY_SEALED'):put(tmp_path,raw=b'changed')
 assert put(tmp_path,attempt='2')['run_attempt']=='2'


@pytest.mark.parametrize('command',['rm -rf /','put ../../etc 1 a x 2 b','list 0','list 42 extra','get 42 1 ../../etc aa'])
def test_no_shell_or_arbitrary_paths(tmp_path,command):
 with pytest.raises(ValueError):r.serve(command,io.BytesIO(),io.BytesIO(),tmp_path)


def test_bad_hash_and_truncated_upload_never_become_visible(tmp_path):
 with pytest.raises(ValueError,match='HASH_MISMATCH'):put(tmp_path,digest='b'*64)
 assert not list(tmp_path.rglob('*.json')) and not list(tmp_path.rglob('*.zip'))
 with pytest.raises(ValueError,match='TRUNCATED'):
  r.serve('put 42 1 '+'a'*40+' report 4 '+'b'*64,io.BytesIO(b'x'),io.BytesIO(),tmp_path)
 assert not list(tmp_path.rglob('tmp*'))


def test_download_rejects_corrupt_bytes():
 def fake(cmd,**kw):kw['output_file'].write(b'wrong')
 with patch.object(s,'ssh',side_effect=fake),pytest.raises(ValueError,match='HASH_MISMATCH'):
  s.download(s.artifact_id('42','1','report',hashlib.sha256(b'right').hexdigest()))


@pytest.mark.parametrize('branch', ['gray-release-0.10.x', 'gray-release-0.11.x'])
def test_listing_binds_commit_and_preserves_github(tmp_path, branch):
 a=put(tmp_path)
 run={'repository':{'full_name':s.REPO},'head_branch':branch,'event':'workflow_dispatch','head_sha':'a'*40,'run_attempt':1}
 def gh(args):return json.dumps({'artifacts':[{'id':99}]} if '/artifacts?' in args[-1] else run).encode()
 with patch.dict(os.environ,CHEJIN_EVIDENCE_SSH_SECRET='configured'),patch.object(s,'list_artifacts',return_value=[a]),patch.object(s.subprocess,'check_output',side_effect=gh):
  assert len(s.api('actions/runs/42/artifacts?per_page=100')['artifacts'])==2
  run['head_sha']='b'*40
  with pytest.raises(ValueError,match='IDENTITY_MISMATCH'):s.api('actions/runs/42/artifacts?per_page=100')


def test_unconfigured_transport_keeps_github():
 with patch.dict(os.environ,{},clear=True),patch.object(s.subprocess,'check_output',return_value=b'{"artifacts":[]}'),patch.object(s,'ssh') as ssh:
  assert s.api('actions/runs/42/artifacts?per_page=100')=={'artifacts':[]};ssh.assert_not_called()


def test_archive_layout_matches_package_consumers(tmp_path):
 d=tmp_path/'dist';(d/'reports').mkdir(parents=True);(d/'package.zip').write_bytes(b'package');(d/'reports'/'result.json').write_text('{}')
 z=tmp_path/'outer.zip';assert s.archive_paths(str(d/'*.zip')+'\n'+str(d/'reports'/'**'),z)
 with zipfile.ZipFile(z) as f:assert set(f.namelist())=={'package.zip','reports/result.json'}
 s.extract(z.read_bytes(),tmp_path/'out');assert (tmp_path/'out'/'reports/result.json').read_text()=='{}'


@pytest.mark.parametrize('name',['../escape','/absolute','C:/escape','folder\\escape'])
def test_download_extraction_does_not_escape(tmp_path,name):
 b=io.BytesIO()
 with zipfile.ZipFile(b,'w') as z:z.writestr(name,'x')
 with pytest.raises(ValueError,match='UNSAFE'):s.extract(b.getvalue(),tmp_path/'out')


def test_low_space_never_starts_upload(tmp_path):
 with patch.object(r.shutil,'disk_usage',return_value=type('D',(),{'free':1})()),pytest.raises(ValueError,match='CAPACITY_LOW'):put(tmp_path)
 assert not list(tmp_path.iterdir())


def test_store_outage_is_not_silent_fallback():
 with patch.dict(os.environ,CHEJIN_EVIDENCE_SSH_SECRET='configured'),patch.object(s.subprocess,'check_output',return_value=b'{"artifacts":[]}'),patch.object(s,'ssh',side_effect=ValueError('offline')),pytest.raises(ValueError,match='offline'):
  s.api('actions/runs/42/artifacts?per_page=100')


def test_windows_ssh_uses_native_client_and_lf_key(tmp_path):
 native=tmp_path/'System32'/'OpenSSH'/'ssh.exe';native.parent.mkdir(parents=True);native.touch()
 cfg={'host':'example.invalid','user':'chejin-evidence','port':22,'private_key':'SYNTHETIC\r\nKEY\r\n','host_key':'ssh-ed25519 synthetic'}
 calls=[]
 def run(args,**kwargs):
  calls.append(args)
  if args[0]==str(native):
   assert Path(args[args.index('-i')+1]).read_bytes()==b'SYNTHETIC\nKEY\n'
   assert 'StrictHostKeyChecking=yes' in args and 'IdentitiesOnly=yes' in args
  return type('Result',(),{'returncode':0,'stdout':b'[]','stderr':b''})()
 with patch.object(s.sys,'platform','win32'),patch.dict(os.environ,CHEJIN_EVIDENCE_SSH_SECRET=json.dumps(cfg),SystemRoot=str(tmp_path),USERNAME='runner'),patch.object(s.subprocess,'run',side_effect=run):
  assert s.ssh('list 42')==b'[]'
 assert calls[0][0]=='powershell.exe' and calls[1][0]==str(native)
 assert 'New-Object System.Security.AccessControl.FileSecurity' in calls[0][-1]
 assert 'SetAccessRuleProtection($true,$false)' in calls[0][-1] and 'SetOwner($sid)' in calls[0][-1]


@pytest.mark.parametrize('module_key', ['PSModulePath', 'PSMODULEPATH', 'psmodulepath'])
def test_windows_acl_isolates_parent_powershell_modules(tmp_path, module_key):
 native=tmp_path/'System32'/'OpenSSH'/'ssh.exe';native.parent.mkdir(parents=True);native.touch()
 cfg={'host':'example.invalid','user':'chejin-evidence','port':22,'private_key':'SYNTHETIC','host_key':'ssh-ed25519 synthetic'}
 def run(args,**kwargs):
  if args[0]=='powershell.exe':
   child=kwargs['env']
   assert not any(k.lower()=='psmodulepath' for k in child)
   assert child['SystemRoot']==str(tmp_path) and child['PATH']==os.environ['PATH']
   assert Path(child['CHEJIN_STORE_KEY_PATH']).read_bytes()==b'SYNTHETIC\n'
   assert kwargs['check'] is True
   assert 'SetAccessRuleProtection($true,$false)' in args[-1]
   assert 'SetOwner($sid)' in args[-1]
  else:
   assert args[0]==str(native) and 'StrictHostKeyChecking=yes' in args
  return type('Result',(),{'returncode':0,'stdout':b'[]','stderr':b''})()
 with patch.object(s.sys,'platform','win32'),patch.dict(os.environ,dict(CHEJIN_EVIDENCE_SSH_SECRET=json.dumps(cfg),SystemRoot=str(tmp_path),**{module_key:'SYNTHETIC POWERSHELL 7 MODULES'})),patch.object(s.subprocess,'run',side_effect=run):
  assert s.ssh('list 42')==b'[]'
  assert os.environ[module_key]=='SYNTHETIC POWERSHELL 7 MODULES'


def test_windows_acl_failure_stops_before_ssh(tmp_path):
 native=tmp_path/'System32'/'OpenSSH'/'ssh.exe';native.parent.mkdir(parents=True);native.touch()
 cfg={'host':'example.invalid','user':'chejin-evidence','port':22,'private_key':'SYNTHETIC','host_key':'ssh-ed25519 synthetic'}
 calls=[]
 def run(args,**kwargs):
  calls.append(args)
  raise s.subprocess.CalledProcessError(1,args)
 with patch.object(s.sys,'platform','win32'),patch.dict(os.environ,CHEJIN_EVIDENCE_SSH_SECRET=json.dumps(cfg),SystemRoot=str(tmp_path)),patch.object(s.subprocess,'run',side_effect=run),pytest.raises(s.subprocess.CalledProcessError):
  s.ssh('list 42')
 assert len(calls)==1 and calls[0][0]=='powershell.exe'


def test_transport_error_does_not_echo_remote_or_secret():
 cfg={'host':'example.invalid','user':'chejin-evidence','port':22,'private_key':'SYNTHETIC','host_key':'ssh-ed25519 synthetic'}
 result=type('Result',(),{'returncode':255,'stdout':b'','stderr':b'Load key SECRET_PATH: invalid format'})()
 with patch.dict(os.environ,CHEJIN_EVIDENCE_SSH_SECRET=json.dumps(cfg)),patch.object(s.subprocess,'run',return_value=result),pytest.raises(ValueError,match='KEY_FORMAT:exit=255') as error:
  s.ssh('list 42')
 assert 'SECRET_PATH' not in str(error.value)


@pytest.mark.parametrize('name,budget', [
 ('CheJinWorkerClient_V0.10.42',2700),
 ('source-evidence-42-1',900),
 ('CheJinWorkerClient_V0.10.42-report',900),
 ('CheJinWorkerClient_Vinvalid',900),
])
@pytest.mark.parametrize('branch', ['gray-release-0.10.x', 'gray-release-0.11.x'])
def test_upload_and_download_share_budget_through_receiver(tmp_path,name,budget,branch):
 source=tmp_path/'source';source.mkdir();(source/'synthetic.txt').write_bytes(b'synthetic package')
 root=tmp_path/'store';root.mkdir();calls=[];receipts=[]
 def transport(command,*,input_file=None,output_file=None,timeout_seconds=900):
  calls.append((command.split()[0],timeout_seconds))
  out=io.BytesIO()
  r.serve(command,input_file or io.BytesIO(),out,root)
  raw=out.getvalue()
  if output_file is not None:output_file.write(raw)
  else:receipts.append(json.loads(raw));return raw
 env={'GITHUB_ACTIONS':'true','GITHUB_REPOSITORY':s.REPO,
      'GITHUB_REF':'refs/heads/'+branch,'GITHUB_RUN_ID':'42',
      'GITHUB_RUN_ATTEMPT':'1','GITHUB_SHA':'a'*40,
      'ARTIFACT_NAME':name,'ARTIFACT_PATH':str(source)}
 with patch.dict(os.environ,env,clear=True),patch.object(sys,'argv',['artifact_store','upload']),patch.object(s,'ssh',side_effect=transport):
  s.main()
  receipt=receipts[0]
  raw=s.download(receipt['id'])
 assert calls==[('put',budget),('get',budget)]
 assert receipt['commit']=='a'*40 and receipt['run_id']=='42'
 assert receipt['size_in_bytes']==len(raw)
 assert receipt['digest']=='sha256:'+hashlib.sha256(raw).hexdigest()
 with zipfile.ZipFile(io.BytesIO(raw)) as z:assert z.read('synthetic.txt')==b'synthetic package'


def test_upload_budget_change_preserves_receipt_validation(tmp_path):
 source=tmp_path/'synthetic.txt';source.write_bytes(b'synthetic')
 env={'GITHUB_ACTIONS':'true','GITHUB_REPOSITORY':s.REPO,
      'GITHUB_REF':'refs/heads/gray-release-0.10.x','GITHUB_RUN_ID':'42',
      'GITHUB_RUN_ATTEMPT':'1','GITHUB_SHA':'a'*40,
      'ARTIFACT_NAME':'CheJinWorkerClient_V0.10.42','ARTIFACT_PATH':str(source)}
 def transport(command,**kwargs):
  assert kwargs['timeout_seconds']==2700
  return json.dumps({'id':'wrong','size_in_bytes':1,'commit':'a'*40}).encode()
 with patch.dict(os.environ,env,clear=True),patch.object(sys,'argv',['artifact_store','upload']),patch.object(s,'ssh',side_effect=transport),pytest.raises(ValueError,match='UPLOAD_RECEIPT_MISMATCH'):
  s.main()
