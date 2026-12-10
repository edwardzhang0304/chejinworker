param([switch]$Rollback)
$ErrorActionPreference='Stop'
Add-Type -AssemblyName System.Windows.Forms
try {
    $base=$PSScriptRoot
    $exe=Join-Path $base 'CheJinHookMaintenance.exe'
    if (-not (Test-Path -LiteralPath $exe)) { throw '请先完整解压维护工具。' }
    $shell=New-Object -ComObject WScript.Shell
    $link=Join-Path ([Environment]::GetFolderPath('Desktop')) 'CheJin Worker.lnk'
    $folder=''
    if (Test-Path -LiteralPath $link) {
        $shortcut=$shell.CreateShortcut($link)
        if ($shortcut.Arguments -match '-File\s+"([^"]+start-hook\.ps1)"') {
            $folder=Split-Path -Parent $Matches[1]
        } elseif ([IO.Path]::GetFileName($shortcut.TargetPath) -eq 'CheJinWorkerClient.exe') {
            $folder=Split-Path -Parent $shortcut.TargetPath
        }
    }
    if (-not $folder -or -not (Test-Path -LiteralPath (Join-Path $folder 'CheJinWorkerClient.exe'))) {
        $picker=New-Object Windows.Forms.OpenFileDialog
        $picker.Title='请选择当前 0.10.35 程序目录中的 CheJinWorkerClient.exe'
        $picker.Filter='Worker|CheJinWorkerClient.exe'
        if ($picker.ShowDialog() -ne 'OK') { exit 0 }
        $folder=Split-Path -Parent $picker.FileName
    }
    $action=if($Rollback){'恢复本工具备份的旧 DLL 和配置'}else{'安装本工具随附的新 DLL 并同步配置'}
    $message="即将$action。`r`n请先暂停接单、等待当前操作结束，正常退出 Worker，并从托盘退出微信。`r`n确认微信自动语音转文字关闭。`r`n绑定、激活信息、聊天、未完成记录均保留。继续？"
    if ([Windows.Forms.MessageBox]::Show($message,'车金组件维护','OKCancel','Information') -ne 'OK') { exit 0 }
    $params=@('--worker-directory',$folder,'--confirm-auto-text-disabled')
    if($Rollback){$params+='--rollback'}
    & $exe @params
    if ($LASTEXITCODE -ne 0) { throw '维护未完成。请保留本窗口中的错误码，停止操作；不要手动覆盖 DLL 或清理数据。' }
    [void][Windows.Forms.MessageBox]::Show('组件和配置已同步，原数据保留。请从桌面 Work WeChat／工作微信快捷方式启动并登录原账号，再打开 CheJin Worker，保持暂停接单。新版 DLL 的真实连接、语音和文字功能仍需验收。','车金组件维护','OK','Information')
} catch {
    [void][Windows.Forms.MessageBox]::Show([string]$_.Exception.Message,'车金组件维护','OK','Error')
    exit 1
}
