"""Verify the delivered EXE imports, CLI and refusal without a valid old install."""
import hashlib,json,os,subprocess,tempfile
from pathlib import Path
root=Path(__file__).resolve().parents[2]
exe=root/'dist/CheJinHookMaintenance.exe'
with tempfile.TemporaryDirectory(prefix='chejin-component-smoke-') as tmp:
    directory=Path(tmp)
    env=dict(os.environ,LOCALAPPDATA=str(directory))
    result=subprocess.run([str(exe),'--worker-directory',str(directory/'absent'),
                           '--confirm-auto-text-disabled'],env=env,capture_output=True,text=True,timeout=60)
    assert result.returncode==4,(result.returncode,result.stdout,result.stderr)
    reports=list(directory.glob('CheJinWorkerHook/artifacts/hook/component-updates/*.json'))
    assert len(reports)==1,(result.stdout,result.stderr)
    report=json.loads(reports[0].read_text())
    assert report['status']=='failed' and not (directory/'CheJinWorkerHook/worker_client.sqlite3').exists()
    assert 'ModuleNotFoundError' not in result.stderr and 'No module named' not in result.stderr
(root/'dist/frozen-smoke.json').write_text(json.dumps({'status':'passed','exe_sha256':hashlib.sha256(exe.read_bytes()).hexdigest(),
 'scope':'Frozen EXE import and invalid-install refusal. Windows source tests use synthetic DLL bytes; real WeChat pending.'},indent=2))
