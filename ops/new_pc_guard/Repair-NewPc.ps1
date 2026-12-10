param([string]$BundleDirectory = 'C:\chejin')
$ErrorActionPreference = 'Stop'
$mutex = $null
$ownsMutex = $false
function Assert-PlainPath([string]$Path) {
    $current = [IO.Path]::GetFullPath($Path)
    while ($current) {
        if (Test-Path -LiteralPath $current) {
            if ((Get-Item -LiteralPath $current -Force).Attributes -band [IO.FileAttributes]::ReparsePoint) { throw 'REPAIR_REPARSE_PATH' }
        }
        $current = Split-Path -Parent $current
    }
}
try {
    $payload = Get-Content -LiteralPath (Join-Path $PSScriptRoot 'repair-files.json') -Raw | ConvertFrom-Json
    foreach ($file in $payload.files.PSObject.Properties) {
        if ((Get-FileHash -LiteralPath (Join-Path $PSScriptRoot $file.Name)).Hash -ne $file.Value) { throw 'REPAIR_FILE_HASH_MISMATCH' }
    }
    if (-not (Test-Path -LiteralPath (Join-Path $BundleDirectory 'bundle-manifest.json'))) {
        Add-Type -AssemblyName System.Windows.Forms
        $picker = New-Object Windows.Forms.FolderBrowserDialog
        $picker.Description = 'Select the 0.10.35 folder containing 01-Prepare-WorkWeChat and 02-Open-Worker'
        if ($picker.ShowDialog() -ne 'OK') { throw 'Selection cancelled. No data changed.' }
        $BundleDirectory = $picker.SelectedPath
    }
    $sid = [Security.Principal.WindowsIdentity]::GetCurrent().User.Value
    $mutex = New-Object Threading.Mutex($false, ('Local\CheJinNewPcSetup-' + $sid))
    try { $ownsMutex = $mutex.WaitOne(0) } catch [Threading.AbandonedMutexException] { $ownsMutex = $true }
    if (-not $ownsMutex) { throw 'SETUP_ALREADY_RUNNING' }
    if (Get-Process -Name CheJinWorkerClient,CheJinUpdater -ErrorAction SilentlyContinue) { throw 'Normally exit Worker first. WeChat can stay open.' }
    foreach ($name in @('bundle-manifest.json','new-pc-setup.ps1','CheJinSetupGuard.exe','runtime','runtime\CheJinWorkerClient')) {
        Assert-PlainPath (Join-Path $BundleDirectory $name)
    }
    $manifestPath = Join-Path $BundleDirectory 'bundle-manifest.json'
    $manifest = Get-Content -LiteralPath $manifestPath -Raw -Encoding UTF8 | ConvertFrom-Json
    if ($manifest.product_version -ne '0.10.35' -or $manifest.installation_mode -ne 'portable_new_pc_test') { throw 'Only the original 0.10.35 portable new-PC bundle is supported.' }
    $entry = @($manifest.files.PSObject.Properties | Where-Object { $_.Name -like 'worker/*' })
    if ($entry.Count -ne 1 -or $entry[0].Value -ne '4c6a328281f00a1a7ee0bed1b52aa721801375c2c2d72fa6e110afeb17f4319c') { throw 'ORIGINAL_WORKER_IDENTITY_MISMATCH' }
    $archive = Join-Path $BundleDirectory $entry[0].Name
    Assert-PlainPath $archive
    if ((Get-FileHash -LiteralPath $archive).Hash -ne $entry[0].Value) { throw 'ORIGINAL_WORKER_HASH_MISMATCH' }
    $target = Join-Path $BundleDirectory 'new-pc-setup.ps1'
    $oldHash = (Get-FileHash -LiteralPath $target).Hash
    if ($oldHash -ne '9280a89eed2229d3075b628f3e73c62aeea99f2e7ea09ed18ee9c5919f72cba8' -and $oldHash -ne $payload.files.'new-pc-setup.ps1') { throw 'UNKNOWN_BOOTSTRAP_VERSION' }
    $backup = Join-Path $BundleDirectory ('setup-script-backup-' + [guid]::NewGuid().ToString('N'))
    New-Item -ItemType Directory -Path $backup | Out-Null
    Copy-Item -LiteralPath $target -Destination $backup
    Copy-Item -LiteralPath $manifestPath -Destination $backup
    foreach ($name in @('new-pc-setup.ps1','CheJinSetupGuard.exe')) {
        Copy-Item -LiteralPath (Join-Path $PSScriptRoot $name) -Destination (Join-Path $BundleDirectory $name) -Force
        $manifest.files | Add-Member -NotePropertyName $name -NotePropertyValue $payload.files.$name -Force
    }
    $temporary = $manifestPath + '.' + [guid]::NewGuid().ToString('N')
    $manifest | ConvertTo-Json -Depth 10 | Set-Content -LiteralPath $temporary -Encoding UTF8
    Move-Item -LiteralPath $temporary -Destination $manifestPath -Force
    Write-Host 'New-PC bootstrap repaired. Worker, WeChat, DLL, profile and AppData were not replaced or deleted.'
    Write-Host 'Keep Work WeChat logged in; run 02-Open-Worker once and confirm auto-transcription is off. Do not start accepting work.'
} catch {
    Write-Host ('STOP: ' + $_.Exception.Message) -ForegroundColor Red
    exit 1
}
finally {
    if ($ownsMutex) { $mutex.ReleaseMutex() }
    if ($null -ne $mutex) { $mutex.Dispose() }
}
