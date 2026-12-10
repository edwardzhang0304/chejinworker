"""Read-only RDV evidence; never query the DLL, allocate, or alter shortcuts."""
import json
import os
import subprocess
import sys
from .hook_config import load_hook_deployment


def observe_windows(deployment):
    if sys.platform != 'win32':
        return {'status': 'unsupported_platform'}
    # Separate bounded process keeps COM/Windows inspection off the exporter thread.
    script = r'''
$ErrorActionPreference='Stop'
function Rdv($text) {
  @([regex]::Matches([string]$text,'(?i)(?:^|[\s&])RDV=([^\s&]+)') | ForEach-Object {
    if ($_.Groups[1].Value -cmatch '^[1-7][0-9a-f]{7}$') { $_.Groups[1].Value } else { 'invalid' }
  })
}
$p=@(Get-CimInstance Win32_Process -Filter "Name='WeChat.exe'")
$rows=@($p | Select-Object -First 8 | ForEach-Object {
  @{path_matches=([string]$_.ExecutablePath -eq $env:CHEJIN_RDV_EXE);rdv=@(Rdv $_.CommandLine)}
})
$s=New-Object -ComObject WScript.Shell
$path=Join-Path $s.SpecialFolders.Item('Desktop') 'Work WeChat.lnk'
$link=@{status='missing'}
if (Test-Path -LiteralPath $path) {
  $v=$s.CreateShortcut($path)
  $link=@{status='read';path_matches=($v.TargetPath -eq $env:CHEJIN_RDV_EXE);rdv=@(Rdv $v.Arguments);arguments_match=($v.Arguments -ceq $env:CHEJIN_RDV_ARGS);working_directory_matches=($v.WorkingDirectory -eq (Split-Path -Parent $env:CHEJIN_RDV_EXE))}
}
@{status='read';processes=$rows;process_count=$p.Count;shortcut=$link} | ConvertTo-Json -Depth 6 -Compress
'''
    env = {**os.environ, 'CHEJIN_RDV_EXE': deployment.wechat_exe, 'CHEJIN_RDV_ARGS': ' '.join(deployment.launch_arguments)}
    result = subprocess.run(['powershell.exe', '-NoProfile', '-NonInteractive', '-Command', script],
        env=env, capture_output=True, timeout=5, creationflags=0x08000000)
    if result.returncode or len(result.stdout) > 8192:
        return {'status': 'read_failed'}
    return json.loads(result.stdout.decode('utf-8-sig'))


def snapshot(*, deployment=None, observe=None):
    try:
        deployment = deployment or load_hook_deployment()
    except Exception:
        return {'status': 'configuration_unavailable'}
    result = {'status': 'configured', 'mode': 'allocated' if deployment.rdv else 'legacy',
              'configured_rdv': deployment.rdv, 'application_id': deployment.rdv_application_id}
    try:
        observed = (observe or observe_windows)(deployment)
        expected = [deployment.rdv] if deployment.rdv else []
        processes = observed.get('processes', [])
        result['observation'] = observed
        result['process_matches'] = (len(processes) == 1 and observed.get('process_count') == 1
            and processes[0].get('path_matches') is True and processes[0].get('rdv') == expected) if observed.get('status') == 'read' else None
        shortcut = observed.get('shortcut', {})
        result['shortcut_matches'] = (shortcut.get('path_matches') is True and shortcut.get('rdv') == expected) if shortcut.get('status') == 'read' else None
    except subprocess.TimeoutExpired:
        result['observation'] = {'status': 'timeout'}
    except Exception:
        result['observation'] = {'status': 'read_failed'}
    return result
