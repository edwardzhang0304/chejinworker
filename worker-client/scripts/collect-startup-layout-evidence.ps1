#Requires -Version 5.1
[CmdletBinding()]
param(
    [string]$ClientExe,
    [string]$OutputRoot
)

$ErrorActionPreference = 'Stop'
Set-StrictMode -Version Latest
$utf8 = New-Object System.Text.UTF8Encoding($false)
$runDir = $null
$child = $null
$failure = $null
$envName = 'CHEJIN_WECHAT_STARTUP_CALIBRATION_PATH'
$previousEnv = [Environment]::GetEnvironmentVariable($envName, 'Process')

try {
    if (-not $ClientExe) {
        $nearbyExe = Join-Path $PSScriptRoot 'CheJinWorkerClient.exe'
        if (Test-Path -LiteralPath $nearbyExe -PathType Leaf) {
            $ClientExe = $nearbyExe
        } else {
            Add-Type -AssemblyName System.Windows.Forms
            $picker = New-Object System.Windows.Forms.OpenFileDialog
            try {
                $picker.Title = 'Select the installed CheJinWorkerClient.exe'
                $picker.Filter = 'CheJin Worker|CheJinWorkerClient.exe'
                if ($picker.ShowDialog() -ne [System.Windows.Forms.DialogResult]::OK) {
                    throw 'No client selected. Nothing was changed.'
                }
                $ClientExe = $picker.FileName
            } finally {
                $picker.Dispose()
            }
        }
    }
    $ClientExe = (Resolve-Path -LiteralPath $ClientExe).ProviderPath
    if ((Split-Path -Leaf $ClientExe) -ine 'CheJinWorkerClient.exe') {
        throw 'Select CheJinWorkerClient.exe from the installed client folder.'
    }
    if (@(Get-Process -Name 'CheJinWorkerClient' -ErrorAction SilentlyContinue).Count -gt 0) {
        throw 'Exit CheJin Worker first (including its tray icon). Keep WeChat open and logged in, then run this script again.'
    }
    if (-not $OutputRoot) {
        $OutputRoot = Join-Path ([Environment]::GetFolderPath('Desktop')) 'CheJinStartupEvidence'
    }
    $runName = 'startup_' + (Get-Date -Format 'yyyyMMdd_HHmmss') + '_' + [Guid]::NewGuid().ToString('N').Substring(0, 8)
    $runDir = Join-Path $OutputRoot $runName
    New-Item -ItemType Directory -Path $runDir -Force | Out-Null
    $runDir = (Resolve-Path -LiteralPath $runDir).ProviderPath
    $calibrationPath = Join-Path $runDir 'calibration.json'
    $stdoutPath = Join-Path $runDir 'sidecar-stdout.jsonl'
    $stderrPath = Join-Path $runDir 'sidecar-stderr.log'
    $requestPath = Join-Path $runDir 'request.jsonl'
    $request = @{ action = 'normalize-window'; artifact_dir = $runDir }
    $requestText = ($request | ConvertTo-Json -Compress) + "`n" + '{"action":"exit"}' + "`n"
    [IO.File]::WriteAllText($requestPath, $requestText, $utf8)

    $workerData = if ($env:CHEJIN_WORKER_HOME) { $env:CHEJIN_WORKER_HOME } else { Join-Path $env:LOCALAPPDATA 'CheJinWorker' }
    $previousCalibration = Join-Path $workerData 'wechat_startup_layout_calibration_v0.9.35.json'
    if (Test-Path -LiteralPath $previousCalibration -PathType Leaf) {
        Copy-Item -LiteralPath $previousCalibration -Destination (Join-Path $runDir 'previous-calibration.json')
    }
    $manifest = [ordered]@{
        script_version = '0.1'
        started_at_utc = [DateTime]::UtcNow.ToString('o')
        executable = $ClientExe
        executable_sha256 = (Get-FileHash -LiteralPath $ClientExe -Algorithm SHA256).Hash
        file_version = (Get-Item -LiteralPath $ClientExe).VersionInfo.FileVersion
        action = 'normalize-window'
        evidence_complete = $false
    }
    [IO.File]::WriteAllText((Join-Path $runDir 'collection.json'), ($manifest | ConvertTo-Json -Depth 8), $utf8)

    # This override is inherited only by this diagnostic child. Do not replace
    # the installed client's active calibration or modify installed files.
    [Environment]::SetEnvironmentVariable($envName, $calibrationPath, 'Process')
    Write-Host 'Collecting startup layout. Keep WeChat visible; do not move or cover it.'
    # The packaged daemon restores redirected stdio; the GUI one-shot entry
    # can have no stdout. Both routes execute the same normalize-window action.
    $child = Start-Process -FilePath $ClientExe -ArgumentList @('--omniauto-sidecar', '--daemon') `
        -WorkingDirectory (Split-Path -Parent $ClientExe) -WindowStyle Hidden `
        -RedirectStandardInput $requestPath -RedirectStandardOutput $stdoutPath `
        -RedirectStandardError $stderrPath -PassThru
    if (-not $child.WaitForExit(120000)) {
        $child.Kill()
        $child.WaitForExit()
        throw 'Diagnostic startup timed out after 120 seconds. Partial evidence has been kept.'
    }
    $child.WaitForExit()
    $manifest['process_exit_code'] = $child.ExitCode
    $payloads = @(Get-Content -LiteralPath $stdoutPath -Encoding UTF8 | ForEach-Object {
        try { $_ | ConvertFrom-Json } catch { }
    })
    $result = $payloads | Where-Object {
        $_.PSObject.Properties['state'] -and $_.state -ne 'daemon_exit'
    } | Select-Object -First 1
    if ($null -eq $result) { throw 'No diagnostic result was returned. Please send the collected logs.' }
    [IO.File]::WriteAllText((Join-Path $runDir 'result.json'), ($result | ConvertTo-Json -Depth 100), $utf8)
    if (-not (Test-Path -LiteralPath $calibrationPath -PathType Leaf)) {
        throw 'Startup failed before producing calibration.json. Please send the collected logs.'
    }
    $calibration = Get-Content -LiteralPath $calibrationPath -Encoding UTF8 -Raw | ConvertFrom-Json
    if (-not $calibration.screenshot_path -or -not (Test-Path -LiteralPath $calibration.screenshot_path -PathType Leaf)) {
        throw 'The calibration result has no saved input screenshot. Please send the collected logs.'
    }
    $rawPath = (Resolve-Path -LiteralPath $calibration.screenshot_path).ProviderPath
    if (-not $rawPath.StartsWith($runDir + [IO.Path]::DirectorySeparatorChar, [StringComparison]::OrdinalIgnoreCase)) {
        throw 'The screenshot is not from this diagnostic run.'
    }
    if ($result.startup_layout_calibration.calibration_id -ne $calibration.calibration_id) {
        throw 'The returned calibration and saved result do not match.'
    }
    $manifest['calibration_id'] = $calibration.calibration_id
    $manifest['calibration_ok'] = [bool]$calibration.executable
    $manifest['screenshot_sha256'] = (Get-FileHash -LiteralPath $rawPath -Algorithm SHA256).Hash
    $manifest['evidence_complete'] = $true
    [IO.File]::WriteAllText((Join-Path $runDir 'collection.json'), ($manifest | ConvertTo-Json -Depth 8), $utf8)
    Write-Host 'Evidence collected. A failed layout result is useful too; please return the ZIP.'
} catch {
    $failure = $_.Exception.Message
    Write-Host ('Collection notice: ' + $failure) -ForegroundColor Yellow
    if ($runDir) {
        [IO.File]::WriteAllText((Join-Path $runDir 'collection-error.txt'), $failure, $utf8)
    }
} finally {
    [Environment]::SetEnvironmentVariable($envName, $previousEnv, 'Process')
    if ($child) { $child.Dispose() }
}

if ($runDir) {
    try {
        $zipPath = $runDir + '.zip'
        Compress-Archive -LiteralPath $runDir -DestinationPath $zipPath -CompressionLevel Optimal
        Write-Host ('Send this ZIP: ' + $zipPath) -ForegroundColor Green
        Start-Process -FilePath 'explorer.exe' -ArgumentList ('/select,"' + $zipPath + '"') | Out-Null
    } catch {
        $failure = 'Could not ZIP the evidence. Send this folder: ' + $runDir
        Write-Host $failure -ForegroundColor Yellow
    }
}
if ($failure) { exit 1 }
exit 0
