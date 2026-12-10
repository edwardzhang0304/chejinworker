"""Windows installer regression: original 0.10.35 EXE; synthetic WeChat only.

No actual Hook DLL, activation, customer, server or WeChat messages are used.
The CI desktop identity and final interactive Worker start are the only mocked
bootstrap actions. The original configure command and shortcut writer execute.
"""
import ast
import hashlib
import json
import os
from pathlib import Path
import shutil
import subprocess
import zipfile

ROOT=Path.cwd()
OUT=ROOT/'native-evidence'
OUT.mkdir(exist_ok=True)
class Progress(list):
    def append(self, value):
        super().append(value)
        (OUT/'progress.json').write_text(json.dumps(list(self),indent=2))
PASSED=Progress()


def run(args, env=None, input=None, ok=0):
    p=subprocess.run(list(map(str,args)),env=env,input=input,text=True,capture_output=True,timeout=180)
    if p.returncode!=ok:
        raise AssertionError(f'{Path(str(args[0])).name}: exit {p.returncode}\n{p.stdout[-3000:]}\n{p.stderr[-3000:]}')
    return p


def sha(p): return hashlib.sha256(p.read_bytes()).hexdigest()


def main():
    archive=next(p for p in (ROOT/'original').rglob('CheJinWorkerClient_V0.10.35.zip'))
    assert sha(archive)=='4c6a328281f00a1a7ee0bed1b52aa721801375c2c2d72fa6e110afeb17f4319c'
    with zipfile.ZipFile(archive) as z:
        manifest_hash=hashlib.sha256(z.read('CheJinWorkerClient/update-package-manifest.json')).hexdigest()
    case=ROOT/'native synthetic case'
    case.mkdir(exist_ok=True); (case/'WeChat').mkdir(exist_ok=True); (case/'worker').mkdir(exist_ok=True)
    shutil.copy2(archive,case/'worker'/archive.name)
    shutil.copy2(ROOT/'dist/CheJinSetupGuard.exe',case/'CheJinSetupGuard.exe')
    cs=case/'synthetic.cs'
    cs.write_text('''using System; using System.Reflection; using System.Threading;
[assembly:AssemblyFileVersion("3.9.10.16")]
class Program { static void Main(string[] args) { Thread.Sleep(300000); } }''')
    compiler=Path(os.environ['WINDIR'])/'Microsoft.NET/Framework/v4.0.30319/csc.exe'
    run([compiler,'/nologo','/platform:x86','/target:winexe','/out:'+str(case/'WeChat/WeChat.exe'),cs])
    (case/'WeChat/version.dll').write_bytes(b'SYNTHETIC ONLY - NOT A HOOK DLL')
    names=['WeChat/WeChat.exe','WeChat/version.dll','worker/'+archive.name,'CheJinSetupGuard.exe']
    manifest={'installation_mode':'portable_new_pc_test','wechat_executable':'WeChat/WeChat.exe',
        'product_version':'0.10.35','expected_installed_wechat_file_version':'3.9.10.16',
        'worker_manifest_sha256':manifest_hash,'files':{n:sha(case/n) for n in names}}
    (case/'bundle-manifest.json').write_text(json.dumps(manifest))
    source=(ROOT/'ops/formal_release/new-pc-setup.ps1').read_text(encoding='utf-8-sig')
    assert source.count('        Assert-SetupUserContext\n')==1
    assert source.count('        Start-Process -FilePath $shortcut\n')==1
    source=source.replace('        Assert-SetupUserContext\n',"        Write-Host 'CI: synthetic desktop owner; permission tests separate'\n")
    source=source.replace('        Start-Process -FilePath $shortcut\n',"        'verified-original-shortcut' | Set-Content -LiteralPath (Join-Path $root 'final-launch-observed.txt')\n")
    script=case/'new-pc-setup.ps1'; script.write_text(source,encoding='utf-8-sig')
    env={k:v for k,v in os.environ.items() if k.lower() != 'psmodulepath'}
    env['PSModulePath']=str(Path(os.environ['WINDIR'])/'System32/WindowsPowerShell/v1.0/Modules')
    env['LOCALAPPDATA']=str(case/'local-appdata'); Path(env['LOCALAPPDATA']).mkdir()
    env['CHEJIN_WORKER_HOME']=str(Path(env['LOCALAPPDATA'])/'CheJinWorkerHook')
    home=Path(env['CHEJIN_WORKER_HOME'])
    def stage(s): return run(['powershell','-NoProfile','-ExecutionPolicy','Bypass','-File',script,'-Stage',s],env,input='Y\n\n')
    def guard():
        run([case/'CheJinSetupGuard.exe','--profile',case/'runtime/CheJinWorkerClient/profile.json','--report',case/'check.json'],env)
        return json.loads((case/'check.json').read_text())
    # Interrupt extraction after a partial known entry; production Prepare must resume.
    (case/'runtime/CheJinWorkerClient').mkdir(parents=True)
    (case/'runtime/CheJinWorkerClient/CheJinWorkerClient.exe').write_bytes(b'partial extraction')
    (case/'runtime-extracting.json').write_text(json.dumps({'zip_sha256':sha(archive)}))
    stage('Prepare')
    PASSED.append('recorded interrupted extraction resumes and verifies original package')
    assert not home.exists(), 'Prepare unexpectedly created Worker home'
    PASSED.append('fresh Prepare creates profile/shortcut but no Worker data')
    # A failed second step keeps its precise stage and emits a ZIP without creating home.
    failed=run(['powershell','-NoProfile','-ExecutionPolicy','Bypass','-File',script,'-Stage','OpenWorker'],env,ok=1)
    assert 'Open desktop Work WeChat' in failed.stdout
    evidence=next(case.glob('setup-evidence-*.zip'))
    with zipfile.ZipFile(evidence) as z:
        assert any(n.endswith('setup-events.jsonl') for n in z.namelist())
        events=''.join(z.read(n).decode('utf-8-sig') for n in z.namelist() if n.endswith('setup-events.jsonl'))
        assert 'failed' in events and 'Open desktop Work WeChat' in events
    assert not home.exists()
    PASSED.append('failed step 2 archives stage/reason and does not create home')
    # Apply the delivered script-only repair to an original bootstrap; runtime/profile remain byte-identical.
    repair=case/'repair-payload';repair.mkdir()
    old=subprocess.check_output(['git','show','984731a4:ops/formal_release/new-pc-setup.ps1'])
    assert hashlib.sha256(old).hexdigest()=='9280a89eed2229d3075b628f3e73c62aeea99f2e7ea09ed18ee9c5919f72cba8'
    script.write_bytes(old)
    shutil.copy2(ROOT/'ops/formal_release/new-pc-setup.ps1',repair/'new-pc-setup.ps1')
    shutil.copy2(ROOT/'dist/CheJinSetupGuard.exe',repair/'CheJinSetupGuard.exe')
    shutil.copy2(ROOT/'ops/new_pc_guard/Repair-NewPc.ps1',repair/'Repair-NewPc.ps1')
    (repair/'repair-files.json').write_text(json.dumps({'files':{n:sha(repair/n) for n in ['new-pc-setup.ps1','CheJinSetupGuard.exe']}}))
    before_profile=(case/'runtime/CheJinWorkerClient/profile.json').read_bytes()
    run(['powershell','-NoProfile','-ExecutionPolicy','Bypass','-File',repair/'Repair-NewPc.ps1','-BundleDirectory',case],env)
    assert script.read_bytes()==(repair/'new-pc-setup.ps1').read_bytes()
    assert before_profile==(case/'runtime/CheJinWorkerClient/profile.json').read_bytes()
    script.write_text(source,encoding='utf-8-sig') # CI-only desktop/final-launch substitutions, as above.
    PASSED.append('script-only repair preserves profile and original Worker; adds hash-bound classifier')
    worker=case/'runtime/CheJinWorkerClient'
    exe=worker/'CheJinWorkerClient.exe'
    assert sha(exe)=='cab2776f8be86bcdc3f0bfd915499aefb5ef622bc0c349aafcc2e7fd3c990f0f'
    # Start the actual generated link, not the synthetic EXE directly.
    ps="$s=(New-Object -ComObject WScript.Shell).CreateShortcut([IO.Path]::Combine([Environment]::GetFolderPath('Desktop'),'Work WeChat.lnk')); Start-Process ([IO.Path]::Combine([Environment]::GetFolderPath('Desktop'),'Work WeChat.lnk')); Start-Sleep 2; Get-CimInstance Win32_Process -Filter \"Name='WeChat.exe'\" | Select-Object ExecutablePath,CommandLine | ConvertTo-Json"
    observed=json.loads(run(['powershell','-NoProfile','-Command',ps],env).stdout)
    profile=json.loads((worker/'profile.json').read_text(encoding='utf-8-sig'))
    assert observed['ExecutablePath'].lower()==str(case/'WeChat/WeChat.exe').lower()
    for arg in (f"StartPort={profile['deployment']['hook_api_port']}",'ConnectType=http','RecvType=0'):
        assert arg in observed['CommandLine']
    PASSED.append('clicked Work WeChat link launches synthetic executable with all configured arguments')
    stage('OpenWorker')
    assert (case/'final-launch-observed.txt').exists()
    assert guard()['reason']=='same_unbound_installation'
    PASSED.append('fresh Prepare followed by fresh OpenWorker completes')
    # Synthetic-only first-run result is retained, then test a genuinely empty home.
    home.rename(case/'completed-fresh-synthetic-home')
    launch_report=case/'launch-check.json'
    run([exe,'--hook-launch-info','--write-report',launch_report],env,ok=4)
    assert home.exists()
    assert json.loads(launch_report.read_text())['error_code']=='HOOK_INSTALL_REQUIRED'
    assert guard()['reason']=='unconfigured_empty_database'
    PASSED.append('original EXE failed first launch creates empty DB; resume allows it')
    run([exe,'--hook-configure',worker/'profile.json','--confirm-auto-text-disabled','--write-report',case/'configured.json'],env)
    assert guard()['reason']=='same_unbound_installation'
    PASSED.append('original EXE configure completed; interruption before shortcuts is resumable')
    try:
        stage('OpenWorker')
        assert (case/'final-launch-observed.txt').exists()
        assert guard()['reason']=='same_unbound_installation'
        stage('OpenWorker')
        PASSED.append('OpenWorker resume and repeat both complete using original setup/shortcut writer')
        tree=ast.parse((ROOT/'worker-client/scripts/run-windows-hook-preserve-install.py').read_text())
        readers=[n.value for n in ast.walk(tree) if isinstance(n,ast.Constant) and isinstance(n.value,str)
                 and n.value.startswith("$ErrorActionPreference='Stop'") and 'class ShortcutReader' in n.value]
        assert len(readers)==1
        reader=case/'read-shortcuts.ps1';reader.write_text(readers[0],encoding='utf-8-sig')
        run(['powershell','-NoProfile','-File',reader,OUT/'shortcuts.json'],env)
        info=json.loads((OUT/'shortcuts.json').read_text(encoding='utf-8-sig'))['links']
        assert len(info)==3
        assert any('--export-diagnostics' in x['arguments'] for x in info)
        PASSED.append('all three real desktop shortcuts created; diagnostics entry preserved')
    finally:
        run(['powershell','-NoProfile','-Command',"Get-Process WeChat -ErrorAction SilentlyContinue | Stop-Process"],env)
    (OUT/'result.json').write_text(json.dumps({'passed':PASSED,'original_worker_rebuilt':False,
        'limits':['Synthetic WeChat, no actual DLL/activation/port/environment validation',
                  'CI desktop identity substituted; final interactive Worker start observed, not launched',
                  'Customer original first-failure cause not established without original records']},indent=2))


if __name__=='__main__': main()
