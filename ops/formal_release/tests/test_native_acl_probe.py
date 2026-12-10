import json,os,sys
from pathlib import Path
from unittest.mock import patch
import pytest
sys.path.insert(0,str(Path(__file__).resolve().parents[1]))
import artifact_store as s


@pytest.mark.skipif(sys.platform != 'win32', reason='Requires native Windows PowerShell and ACLs')
def test_native_windows_acl_from_parent_shell():
 """Exercise the real ACL subprocess; never connect or use real credentials."""
 real_run=s.subprocess.run
 native=str(Path(os.environ['SystemRoot'])/'System32'/'OpenSSH'/'ssh.exe')
 cfg={'host':'example.invalid','user':'chejin-evidence','port':22,'private_key':'SYNTHETIC ONLY','host_key':'ssh-ed25519 synthetic'}
 checked=[]
 def run(args,**kwargs):
  if args[0]!=native:
   return real_run(args,**kwargs)
  key=Path(args[args.index('-i')+1])
  env={k:v for k,v in os.environ.items() if k.lower()!='psmodulepath'}
  env['CHEJIN_STORE_KEY_PATH']=str(key)
  probe="""$ErrorActionPreference='Stop';
$a=Get-Acl -LiteralPath $env:CHEJIN_STORE_KEY_PATH;
$sid=[System.Security.Principal.WindowsIdentity]::GetCurrent().User.Value;
$r=@($a.GetAccessRules($true,$true,[System.Security.Principal.SecurityIdentifier]));
[pscustomobject]@{protected=$a.AreAccessRulesProtected;owner=$a.GetOwner([System.Security.Principal.SecurityIdentifier]).Value;sid=$sid;count=$r.Count;identity=$r[0].IdentityReference.Value;rights=$r[0].FileSystemRights.ToString();type=$r[0].AccessControlType.ToString();inherited=$r[0].IsInherited}|ConvertTo-Json -Compress"""
  result=real_run(['powershell.exe','-NoProfile','-NonInteractive','-Command',probe],env=env,check=True,capture_output=True,text=True)
  a=json.loads(result.stdout)
  assert a['protected'] is True and a['owner']==a['identity']==a['sid']
  assert a['count']==1 and a['rights']=='FullControl' and a['type']=='Allow' and a['inherited'] is False
  checked.append(True)
  return type('Result',(),{'returncode':0,'stdout':b'[]','stderr':b''})()
 with patch.dict(os.environ,CHEJIN_EVIDENCE_SSH_SECRET=json.dumps(cfg)),patch.object(s.subprocess,'run',side_effect=run):
  assert s.ssh('list 42')==b'[]'
 assert checked==[True]
