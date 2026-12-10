param(
  [switch]$SkipTests,
  [switch]$SkipPreflight,
  [switch]$DevelopmentBuild,
  [string]$ApiBaseUrl = "",
  [ValidateSet("ocr", "hook")][string]$Transport = "ocr"
)

$ErrorActionPreference = "Stop"
$env:CHEJIN_RELEASE_TRANSPORT = $Transport
$env:PYTHONUTF8 = "1"
$env:PYTHONIOENCODING = "utf-8"

$Root = Split-Path -Parent (Split-Path -Parent $MyInvocation.MyCommand.Path)
Set-Location $Root

$ReportsDir = Join-Path $Root "dist\reports"
$PackageDir = Join-Path $Root "dist\CheJinWorkerClient"
$ExePath = Join-Path $PackageDir "CheJinWorkerClient.exe"
$UpdaterExePath = Join-Path $PackageDir "CheJinUpdater.exe"
$UpdatePackageManifestPath = Join-Path $PackageDir "update-package-manifest.json"
$ManifestPath = Join-Path $ReportsDir "CheJinWorkerClient.manifest.json"
$PreflightReportPath = Join-Path $ReportsDir "preflight-build-report.json"
$PackagingDiagnosticPath = Join-Path $ReportsDir "packaging-runtime-diagnostics.jsonl"
$UatLauncherSourcePath = Join-Path $Root "packaging\start-uat.ps1"
$UatLauncherPath = Join-Path $PackageDir "start-uat.ps1"
$UatEvidenceCollectorSourcePath = Join-Path $Root "packaging\collect-uat-evidence.ps1"
$UatEvidenceCollectorPath = Join-Path $PackageDir "collect-uat-evidence.ps1"
$UatEvidenceHelperSourcePath = Join-Path $Root "packaging\collect_uat_evidence.py"
$UatEvidenceHelperPath = Join-Path $PackageDir "collect_uat_evidence.py"
$UatLauncherValidatorPath = Join-Path $Root "scripts\validate-uat-launcher.ps1"
$ReleaseSigningKeysPath = Join-Path $ReportsDir "release-signing-public-keys.json"
$UpdaterDistPath = Join-Path $ReportsDir "updater-dist"
$OmniAutoSourcePath = Join-Path $Root "omniauto-rpa"
$OmniAutoProvenancePath = Join-Path $OmniAutoSourcePath ".chejin-source.json"
$OmniAutoSidecarPath = Join-Path $OmniAutoSourcePath "apps\wechat_ai_customer_service\adapters\wechat_win32_ocr_sidecar.py"
$GeneratedObservationSchemaPath = Join-Path $OmniAutoSourcePath "apps\wechat_ai_customer_service\adapters\chejin_c2_observation_schema.generated.json"
$TestsStatus = "not_run"
$SourceTestEvidence = $null
$PreflightStatus = "not_run"
$BuildSourceArgs = @("scripts\build_source.py")
if ($DevelopmentBuild) {
  $BuildSourceArgs += "--development-build"
}
$BuildSourceJson = & python @BuildSourceArgs
if ($LASTEXITCODE -ne 0) {
  throw "正式打包失败：缺少有效 Git 来源或合同文件。$BuildSourceJson"
}
$BuildSource = $BuildSourceJson | ConvertFrom-Json
if ($BuildSource.ok -ne $true) {
  throw "正式打包失败：源码身份检查未通过。"
}
$GitCommit = [string]$BuildSource.git_commit
$GitBranch = [string]$BuildSource.git_branch
$GitDirty = [bool]$BuildSource.git_dirty
$SourceContractPath = [string]$BuildSource.contract_path

if (-not $DevelopmentBuild -and $GitDirty) {
  throw "正式打包失败：Git 工作区存在未提交修改。调试包请显式使用 -DevelopmentBuild。"
}
if (-not $DevelopmentBuild -and $SkipTests) {
  throw "正式打包失败：不允许跳过测试。"
}
if (-not $DevelopmentBuild -and $SkipPreflight) {
  throw "正式打包失败：不允许跳过 Preflight。"
}
if (-not (Test-Path $OmniAutoProvenancePath)) {
  throw "打包失败：缺少 OmniAuto 来源说明 $OmniAutoProvenancePath"
}
$OmniAutoProvenance = Get-Content -Raw -Encoding UTF8 $OmniAutoProvenancePath | ConvertFrom-Json
$OmniAutoProvenanceSchema = [int]$OmniAutoProvenance.schema_version
$OmniAutoUpstreamBaseCommit = [string]$OmniAutoProvenance.upstream_base_commit
$OmniAutoChejinIntegrationCommit = $GitCommit.Trim()
$OmniAutoSelectiveIntegrations = @($OmniAutoProvenance.selective_integrations)
$OmniAutoHistoricalIntegrations = @($OmniAutoProvenance.historical_integrations)
$OmniAutoChejinOverlays = @($OmniAutoProvenance.chejin_overlays)
if ($OmniAutoUpstreamBaseCommit -notmatch '^[0-9a-fA-F]{40}$') {
  throw "打包失败：OmniAuto upstream base commit 不合法"
}
if ($OmniAutoChejinIntegrationCommit -notmatch '^[0-9a-fA-F]{40}$') {
  throw "打包失败：OmniAuto chejin integration commit 不合法"
}
foreach ($Integration in $OmniAutoSelectiveIntegrations) {
  if ([string]$Integration.source_commit -notmatch '^[0-9a-fA-F]{40}$') {
    throw "打包失败：OmniAuto selective source commit 不合法"
  }
  if (@($Integration.scope).Count -lt 1) {
    throw "打包失败：OmniAuto selective integration scope 不能为空"
  }
}
if ($OmniAutoProvenanceSchema -ge 3) {
  if ($OmniAutoChejinOverlays.Count -lt 1) {
    throw "打包失败：OmniAuto chejin overlays 不能为空"
  }
  if ($OmniAutoHistoricalIntegrations.Count -lt 1) {
    throw "打包失败：OmniAuto historical integrations 不能为空"
  }
  foreach ($Integration in $OmniAutoHistoricalIntegrations) {
    if ([string]$Integration.upstream_base_commit -notmatch '^[0-9a-fA-F]{40}$' -or
        [string]$Integration.source_commit -notmatch '^[0-9a-fA-F]{40}$' -or
        [string]$Integration.chejin_integration_commit -notmatch '^[0-9a-fA-F]{40}$') {
      throw "打包失败：OmniAuto historical integration commit 不合法"
    }
    if (@($Integration.scope).Count -lt 1) {
      throw "打包失败：OmniAuto historical integration scope 不能为空"
    }
  }
} elseif ($OmniAutoSelectiveIntegrations.Count -lt 1) {
  throw "打包失败：OmniAuto selective integrations 不能为空"
}

if ($DevelopmentBuild) {
  if (-not (Test-Path ".venv")) { python -m venv .venv }
  .\.venv\Scripts\python.exe -m pip install --disable-pip-version-check -r requirements.txt
  if ($LASTEXITCODE -ne 0) { throw "打包失败：依赖安装失败" }
  if (-not $SkipTests) {
    .\.venv\Scripts\python.exe -m pip install --disable-pip-version-check -r requirements-test.txt
    if ($LASTEXITCODE -ne 0) { throw "打包失败：测试依赖安装失败" }
  }
} elseif (-not (Test-Path ".venv\Scripts\python.exe")) {
  throw "正式打包失败：必须使用流水线已经准备好的构建环境。"
}

if (-not $DevelopmentBuild) {
  .\.venv\Scripts\python.exe ..\ops\formal_release\source_evidence.py verify
  if ($LASTEXITCODE -ne 0) {
    throw "正式打包失败：缺少匹配的可信源码/发布工具测试凭证，不会自动重跑全量测试。"
  }
  $TestsStatus = "passed"
  $SourceTestEvidence = Get-Content -Raw -Encoding UTF8 $env:CHEJIN_FORMAL_SOURCE_RECEIPT | ConvertFrom-Json
}
.\.venv\Scripts\python.exe -c "import uiautomation; print('uiautomation import passed')"
if ($LASTEXITCODE -ne 0) {
  throw "打包失败：uiautomation 导入失败"
}
$RapidOcrSourceProbe = & .\.venv\Scripts\python.exe -c "import json; import onnxruntime; from PIL import Image; from rapidocr_onnxruntime import RapidOCR; assert onnxruntime.__version__ == '1.20.1', onnxruntime.__version__; image = Image.new('RGB', (96, 48), 'white'); items, _ = RapidOCR()(image); image.close(); print(json.dumps({'ok': True, 'onnxruntime_version': onnxruntime.__version__, 'ocr_item_count': len(items or [])}))"
if ($LASTEXITCODE -ne 0) {
  throw "打包失败：源码环境无法初始化固定版本的图片复核 OCR。$RapidOcrSourceProbe"
}

if ($DevelopmentBuild -and -not $SkipTests) {
  .\.venv\Scripts\python.exe run_checks.py
  if ($LASTEXITCODE -ne 0) {
    throw "打包失败：Worker 完整测试未通过"
  }
  $TestsStatus = "passed"
}

New-Item -ItemType Directory -Force -Path $ReportsDir | Out-Null
$env:CHEJIN_BUILD_KIND = if ($DevelopmentBuild) { "development" } else { "official" }
if ($DevelopmentBuild) {
  $env:CHEJIN_RELEASE_SIGNING_KEYS_PATH = Join-Path $Root "packaging\release-signing-public-keys.json"
} else {
  if ([string]$env:GITHUB_ACTIONS -ne "true") {
    throw "正式打包失败：正式发布必须由 GitHub Actions 执行。"
  }
  $ReleaseSigningKeyId = [string]$env:CHEJIN_RELEASE_SIGNING_KEY_ID
  $ReleaseSigningPublicKey = [string]$env:CHEJIN_RELEASE_SIGNING_PUBLIC_KEY_BASE64
  if ([string]::IsNullOrWhiteSpace($ReleaseSigningKeyId) -or [string]::IsNullOrWhiteSpace($ReleaseSigningPublicKey)) {
    throw "正式打包失败：CI 未注入客户端发布签名公钥及 key_id。"
  }
  try {
    $ReleaseSigningPublicBytes = [Convert]::FromBase64String($ReleaseSigningPublicKey.Trim())
  } catch {
    throw "正式打包失败：客户端发布签名公钥不是合法 Base64。"
  }
  if ($ReleaseSigningPublicBytes.Length -ne 32) {
    throw "正式打包失败：Ed25519 发布签名公钥必须为 32 字节。"
  }
  $ReleaseSigningKeysJson = [ordered]@{
    schema_version = 1
    keys = @(
      [ordered]@{
        key_id = $ReleaseSigningKeyId.Trim()
        algorithm = "ed25519"
        public_key_base64 = $ReleaseSigningPublicKey.Trim()
      }
    )
  } | ConvertTo-Json -Depth 5 -Compress
  [System.IO.File]::WriteAllText(
    $ReleaseSigningKeysPath,
    $ReleaseSigningKeysJson,
    (New-Object System.Text.UTF8Encoding($false))
  )
  $env:CHEJIN_RELEASE_SIGNING_KEYS_PATH = $ReleaseSigningKeysPath
}

if (-not $SkipPreflight) {
  $env:CHEJIN_RPA_MODE = "mock"
  $env:CHEJIN_WORKER_HOME = Join-Path $Root ".tmp-build-preflight"
  if ($ApiBaseUrl -ne "") {
    $env:CHEJIN_API_BASE_URL = $ApiBaseUrl
  }
  .\.venv\Scripts\python.exe -m chejin_worker_client.main --preflight --skip-backend --skip-wechat --preflight-format json --write-report $PreflightReportPath
  if ($LASTEXITCODE -ne 0) {
    throw "打包失败：Preflight 未通过"
  }
  $PreflightStatus = "passed"
}

if (-not (Test-Path $OmniAutoSidecarPath)) {
  throw "打包失败：当前分支未找到 OmniAuto sidecar $OmniAutoSidecarPath"
}
if (-not (Test-Path $GeneratedObservationSchemaPath)) {
  throw "打包失败：缺少生成的 C2 observation schema"
}
.\.venv\Scripts\python.exe scripts\generate-c2-observation-schema.py --check
if ($LASTEXITCODE -ne 0) {
  throw "打包失败：C2 observation schema 校验失败"
}
$env:CHEJIN_OMNIAUTO_RPA_SOURCE = $OmniAutoSourcePath
$OmniAutoSourceSidecarHash = Get-FileHash -Algorithm SHA256 $OmniAutoSidecarPath
$GeneratedObservationSchemaHash = Get-FileHash -Algorithm SHA256 $GeneratedObservationSchemaPath
$OmniAutoSourceTreeJson = & .\.venv\Scripts\python.exe scripts\verify-omniauto-tree.py --source $OmniAutoSourcePath
if ($LASTEXITCODE -ne 0) {
  throw "打包失败：OmniAuto 源码树校验失败"
}
$OmniAutoSourceTree = $OmniAutoSourceTreeJson | ConvertFrom-Json

$Version = .\.venv\Scripts\python.exe -c "from chejin_worker_client import __version__; print(__version__)"
$DefaultApiBaseUrl = .\.venv\Scripts\python.exe -c "from chejin_worker_client.config import DEFAULT_API_BASE_URL; print(DEFAULT_API_BASE_URL)"
if ($LASTEXITCODE -ne 0) {
  throw "打包失败：无法读取客户端默认 API 地址"
}
if (-not $DevelopmentBuild -and $DefaultApiBaseUrl.Trim() -ne "https://service.example.invalid/api") {
  throw "正式打包失败：客户端默认 API 地址不是生产环境"
}
$RuntimeBuildIdentityPath = Join-Path $ReportsDir "runtime-build-identity.json"
@{
  transport = $Transport
  version = $Version.Trim()
  git_commit = $GitCommit.Trim()
  git_branch = $GitBranch.Trim()
  build_kind = if ($DevelopmentBuild) { "development" } else { "official" }
  formal_release = -not $DevelopmentBuild
} | ConvertTo-Json -Depth 4 | Set-Content -Encoding UTF8 $RuntimeBuildIdentityPath
$env:CHEJIN_BUILD_IDENTITY_PATH = $RuntimeBuildIdentityPath

.\.venv\Scripts\pyinstaller.exe --clean --noconfirm packaging\chejin-worker-client.spec
if ($LASTEXITCODE -ne 0) {
  throw "打包失败：PyInstaller 构建失败"
}

if (Test-Path $UpdaterDistPath) {
  Remove-Item -LiteralPath $UpdaterDistPath -Recurse -Force
}
.\.venv\Scripts\pyinstaller.exe --clean --noconfirm --distpath $UpdaterDistPath packaging\chejin-updater.spec
if ($LASTEXITCODE -ne 0) {
  throw "打包失败：独立 Updater 构建失败"
}
$BuiltUpdaterExePath = Join-Path $UpdaterDistPath "CheJinUpdater.exe"
if (-not (Test-Path $BuiltUpdaterExePath)) {
  throw "打包失败：未找到独立 CheJinUpdater.exe"
}
Copy-Item -LiteralPath $BuiltUpdaterExePath -Destination $UpdaterExePath -Force

if (-not (Test-Path $ExePath)) {
  throw "打包失败：未找到 $ExePath"
}
if (-not (Test-Path $UatLauncherSourcePath)) {
  throw "打包失败：未找到 UAT 启动脚本 $UatLauncherSourcePath"
}
if (-not (Test-Path $UatLauncherValidatorPath)) {
  throw "打包失败：未找到 UAT 启动脚本校验器 $UatLauncherValidatorPath"
}
if (-not (Test-Path $UatEvidenceCollectorSourcePath)) {
  throw "打包失败：未找到 UAT 证据收集脚本 $UatEvidenceCollectorSourcePath"
}
if (-not (Test-Path $UatEvidenceHelperSourcePath)) {
  throw "打包失败：未找到 UAT 证据脱敏导出器 $UatEvidenceHelperSourcePath"
}
Copy-Item -LiteralPath $UatLauncherSourcePath -Destination $UatLauncherPath -Force
& powershell.exe -NoProfile -NonInteractive -ExecutionPolicy Bypass -File $UatLauncherValidatorPath -ScriptPath $UatLauncherPath
if ($LASTEXITCODE -ne 0) {
  throw "打包失败：UAT 启动脚本未通过 Windows PowerShell 5.1 BOM/语法门禁"
}
Copy-Item -LiteralPath $UatEvidenceCollectorSourcePath -Destination $UatEvidenceCollectorPath -Force
Copy-Item -LiteralPath $UatEvidenceHelperSourcePath -Destination $UatEvidenceHelperPath -Force
& powershell.exe -NoProfile -NonInteractive -ExecutionPolicy Bypass -File $UatLauncherValidatorPath -ScriptPath $UatEvidenceCollectorPath
if ($LASTEXITCODE -ne 0) {
  throw "打包失败：UAT 证据收集脚本未通过 Windows PowerShell 5.1 BOM/语法门禁"
}
if ($Transport -eq "hook") {
  foreach ($ComponentEntry in @('update-hook-component.ps1','Update-CheJin-Hook.cmd','Rollback-CheJin-Hook.cmd')) {
    Copy-Item -LiteralPath (Join-Path $Root ('packaging\' + $ComponentEntry)) -Destination (Join-Path $PackageDir $ComponentEntry) -Force
  }
  & powershell.exe -NoProfile -NonInteractive -ExecutionPolicy Bypass -File $UatLauncherValidatorPath -ScriptPath (Join-Path $PackageDir 'update-hook-component.ps1')
  if ($LASTEXITCODE -ne 0) { throw 'Hook component maintenance script failed syntax verification' }
  $HookLauncherPath = Join-Path $PackageDir "start-hook.ps1"
  Copy-Item -LiteralPath (Join-Path $Root "packaging\start-hook.ps1") -Destination $HookLauncherPath -Force
  Copy-Item -LiteralPath (Join-Path $Root "packaging\Prepare-New-WeChat.cmd") -Destination (Join-Path $PackageDir "Prepare-New-WeChat.cmd") -Force
  Copy-Item -LiteralPath (Join-Path $Root "packaging\Restore-Original-WeChat.cmd") -Destination (Join-Path $PackageDir "Restore-Original-WeChat.cmd") -Force
  Copy-Item -LiteralPath (Join-Path $Root "packaging\Setup-CheJin-Hook.cmd") -Destination (Join-Path $PackageDir "Setup-CheJin-Hook.cmd") -Force
  Copy-Item -LiteralPath (Join-Path $Root "packaging\Refresh-CheJin-Shortcuts.cmd") -Destination (Join-Path $PackageDir "Refresh-CheJin-Shortcuts.cmd") -Force
  Copy-Item -LiteralPath (Join-Path $Root "packaging\Diagnose-CheJin.cmd") -Destination (Join-Path $PackageDir "Diagnose-CheJin.cmd") -Force
  & powershell.exe -NoProfile -NonInteractive -ExecutionPolicy Bypass -File $UatLauncherValidatorPath -ScriptPath $HookLauncherPath
  if ($LASTEXITCODE -ne 0) { throw "Hook launcher failed Windows PowerShell syntax verification" }
}
$UpdatePackageManifestJson = & .\.venv\Scripts\python.exe scripts\generate-update-package-manifest.py `
  --package-root $PackageDir `
  --version $Version.Trim() `
  --git-commit $GitCommit.Trim() `
  --transport $Transport `
  --output $UpdatePackageManifestPath
if ($LASTEXITCODE -ne 0) {
  throw "打包失败：无法生成自动更新包内文件清单。$UpdatePackageManifestJson"
}
$UpdatePackageManifest = $UpdatePackageManifestJson | ConvertFrom-Json
if ($UpdatePackageManifest.ok -ne $true) {
  throw "打包失败：自动更新包内文件清单无效。"
}
$env:CHEJIN_PACKAGING_DIAGNOSTIC_PATH = $PackagingDiagnosticPath
if (Test-Path $PackagingDiagnosticPath) {
  Remove-Item -Force $PackagingDiagnosticPath
}
$BundledSidecarProbe = Start-Process -FilePath $ExePath -ArgumentList @("--omniauto-sidecar", "--help") -Wait -PassThru
if ($BundledSidecarProbe.ExitCode -ne 0) {
  if (Test-Path $PackagingDiagnosticPath) {
    Get-Content -Raw -Encoding UTF8 $PackagingDiagnosticPath | Write-Host
  }
  throw "打包失败：最终 exe 无法启动内置 OmniAuto sidecar"
}
$BundledVisionOcrProbe = Start-Process -FilePath $ExePath -ArgumentList @("--omniauto-ocr-probe") -Wait -PassThru
if ($BundledVisionOcrProbe.ExitCode -ne 0) {
  if (Test-Path $PackagingDiagnosticPath) {
    Get-Content -Raw -Encoding UTF8 $PackagingDiagnosticPath | Write-Host
  }
  throw "打包失败：最终 exe 无法启动图片复核 OCR 独立进程"
}
$BundledVisionPreflightReport = Join-Path $ReportsDir "packaged-vision-preflight.json"
$BundledVisionPreflight = Start-Process -FilePath $ExePath -ArgumentList @(
  "--preflight", "--skip-backend", "--skip-wechat", "--preflight-format", "json",
  "--write-report", $BundledVisionPreflightReport
) -Wait -PassThru
if ($BundledVisionPreflight.ExitCode -ne 0) {
  throw "打包失败：最终 exe 运行环境预检未通过"
}
$BundledVisionPreflightPayload = Get-Content -Raw -Encoding UTF8 $BundledVisionPreflightReport | ConvertFrom-Json
$BundledVisionCheck = @($BundledVisionPreflightPayload.checks | Where-Object { $_.name -eq "vision_credential" })
if ($Transport -eq "hook") {
  if ($BundledVisionCheck.Count -ne 0) {
    throw "Hook package must not probe remote Vision credentials"
  }
} elseif ($BundledVisionCheck.Count -ne 1 -or
    $BundledVisionCheck[0].detail.credential_source -ne "worker_backend" -or
    $BundledVisionCheck[0].detail.configured -ne $false) {
  throw "打包失败：最终 exe 必须从后台取得 Vision 凭据，出厂应为未配置"
}
if (@(Get-ChildItem -Path $PackageDir -Recurse -File -Filter "vision-runtime.json").Count -ne 0) {
  throw "打包失败：包内包含旧 Vision 凭据资源"
}
$PackagedPythonArchiveLines = & .\.venv\Scripts\pyi-archive_viewer.exe -l -r $ExePath
if ($LASTEXITCODE -ne 0) {
  throw "打包失败：无法读取最终 exe 的 Python 归档"
}
$PackagedPythonArchive = $PackagedPythonArchiveLines -join "`n"
$RequiredArchiveModules = @(
  "uiautomation",
  "PIL.ImageEnhance",
  "PIL.ImageGrab",
  "rapidocr_onnxruntime",
  "pyperclip",
  "pywinauto",
  "psutil",
  "tkinter"
)
foreach ($RequiredArchiveModule in $RequiredArchiveModules) {
  if ($PackagedPythonArchive -notmatch [regex]::Escape($RequiredArchiveModule)) {
    throw "打包失败：最终 exe 未包含运行依赖 $RequiredArchiveModule"
  }
}

$SidecarCandidates = @(
  (Join-Path $PackageDir "_internal\omniauto-rpa\apps\wechat_ai_customer_service\adapters\wechat_win32_ocr_sidecar.py"),
  (Join-Path $PackageDir "omniauto-rpa\apps\wechat_ai_customer_service\adapters\wechat_win32_ocr_sidecar.py")
)
$GeneratedSchemaCandidates = @(
  (Join-Path $PackageDir "_internal\omniauto-rpa\apps\wechat_ai_customer_service\adapters\chejin_c2_observation_schema.generated.json"),
  (Join-Path $PackageDir "omniauto-rpa\apps\wechat_ai_customer_service\adapters\chejin_c2_observation_schema.generated.json")
)
$SidecarPath = $SidecarCandidates | Where-Object { Test-Path $_ } | Select-Object -First 1
if (-not $SidecarPath) {
  throw "打包失败：dist 产物中未找到 OmniAuto wechat_win32_ocr_sidecar.py"
}
$PackagedSidecarHash = Get-FileHash -Algorithm SHA256 $SidecarPath
if ($PackagedSidecarHash.Hash -ne $OmniAutoSourceSidecarHash.Hash) {
  throw "打包失败：dist 中 OmniAuto sidecar 与当前分支源码不一致"
}
$PackagedGeneratedSchemaPath = $GeneratedSchemaCandidates | Where-Object { Test-Path $_ } | Select-Object -First 1
if (-not $PackagedGeneratedSchemaPath) {
  throw "打包失败：dist 产物中未找到生成的 C2 observation schema"
}
$PackagedGeneratedSchemaHash = Get-FileHash -Algorithm SHA256 $PackagedGeneratedSchemaPath
if ($PackagedGeneratedSchemaHash.Hash -ne $GeneratedObservationSchemaHash.Hash) {
  throw "打包失败：dist 中生成的 C2 observation schema 与当前合同不一致"
}
$PackagedOmniAutoCandidates = @(
  (Join-Path $PackageDir "_internal\omniauto-rpa"),
  (Join-Path $PackageDir "omniauto-rpa")
)
$PackagedOmniAutoPath = $PackagedOmniAutoCandidates | Where-Object { Test-Path $_ } | Select-Object -First 1
if (-not $PackagedOmniAutoPath) {
  throw "打包失败：dist 产物中未找到完整 OmniAuto 目录"
}
$ClientBoundaryJson = & .\.venv\Scripts\python.exe scripts\client_delivery_policy.py --omniauto-root $OmniAutoSourcePath --scan-root $PackagedOmniAutoPath
if ($LASTEXITCODE -ne 0) {
  throw "打包失败：客户端产物包含服务器私有文件。$ClientBoundaryJson"
}
$ClientBoundary = $ClientBoundaryJson | ConvertFrom-Json
if ($ClientBoundary.ok -ne $true) {
  throw "打包失败：客户端交付边界检查未通过。"
}
$OmniAutoTreeVerificationJson = & .\.venv\Scripts\python.exe scripts\verify-omniauto-tree.py --source $OmniAutoSourcePath --packaged $PackagedOmniAutoPath
if ($LASTEXITCODE -ne 0) {
  throw "打包失败：最终产物 OmniAuto 树校验失败"
}
$OmniAutoTreeVerification = $OmniAutoTreeVerificationJson | ConvertFrom-Json

$Hash = Get-FileHash -Algorithm SHA256 $ExePath
$UpdaterHash = Get-FileHash -Algorithm SHA256 $UpdaterExePath
$UpdatePackageManifestHash = Get-FileHash -Algorithm SHA256 $UpdatePackageManifestPath
$Files = Get-ChildItem $PackageDir -Recurse -File
$TotalBytes = ($Files | Measure-Object -Property Length -Sum).Sum
$ContractRevision = .\.venv\Scripts\python.exe -c "from chejin_worker_client.c2_contract import contract_revision; print(contract_revision())"
if ($LASTEXITCODE -ne 0) {
  throw "打包失败：无法读取 C2 合同版本"
}
$ContractCanonicalSha256 = .\.venv\Scripts\python.exe -c "from chejin_worker_client.c2_contract import contract_sha256; print(contract_sha256())"
if ($LASTEXITCODE -ne 0) {
  throw "打包失败：无法读取 C2 合同哈希"
}
$PackagedContractCandidates = @(
  (Join-Path $PackageDir "_internal\contracts\c2_contract_v3.json"),
  (Join-Path $PackageDir "contracts\c2_contract_v3.json")
)
$PackagedContractPath = $PackagedContractCandidates | Where-Object { Test-Path $_ } | Select-Object -First 1
if (-not (Test-Path $SourceContractPath)) {
  throw "打包失败：源码合同文件不存在 $SourceContractPath"
}
if (-not $PackagedContractPath) {
  throw "打包失败：dist 产物中未找到 C2 合同文件"
}
$SourceContractHash = Get-FileHash -Algorithm SHA256 $SourceContractPath
$PackagedContractHash = Get-FileHash -Algorithm SHA256 $PackagedContractPath
if ($SourceContractHash.Hash -ne $PackagedContractHash.Hash) {
  throw "打包失败：源码合同与安装包合同 SHA256 不一致"
}

$Manifest = [ordered]@{
  app_name = "CheJinWorkerClient"
  version = $Version.Trim()
  default_api_base_url = $DefaultApiBaseUrl.Trim()
  built_at = (Get-Date).ToUniversalTime().ToString("o")
  package_dir = $PackageDir
  exe_path = $ExePath
  exe_sha256 = $Hash.Hash
  updater_exe_path = $UpdaterExePath
  updater_exe_sha256 = $UpdaterHash.Hash
  update_package_manifest_path = $UpdatePackageManifestPath
  update_package_manifest_sha256 = $UpdatePackageManifestHash.Hash
  update_package_file_count = [int]$UpdatePackageManifest.file_count
  git_commit = $GitCommit.Trim()
  git_branch = $GitBranch.Trim()
  git_dirty = $GitDirty
  build_kind = if ($DevelopmentBuild) { "development" } else { "official" }
  formal_release = -not $DevelopmentBuild
  vision_credential_embedded = $false
  vision_credential_source = if ($Transport -eq "hook") { "not_required" } else { "worker_backend" }
  vision_configuration_locked = -not $DevelopmentBuild
  vision_provider = if ($Transport -eq "hook") { $null } else { "anthropic_compatible" }
  vision_base_url = if ($Transport -eq "hook") { $null } else { "https://model.example.invalid/v1" }
  vision_model = if ($Transport -eq "hook") { $null } else { "doubao-seed-2-0-lite-260428" }
  vision_request_style = if ($Transport -eq "hook") { $null } else { "anthropic_messages_vision" }
  vision_live_probe_check = if ($Transport -eq "hook") { "not_applicable" } else { "runtime_after_binding" }
  tests_status = $TestsStatus
  source_test_evidence = $SourceTestEvidence
  preflight_status = $PreflightStatus
  c2_contract_revision = $ContractRevision.Trim()
  c2_contract_sha256 = $PackagedContractHash.Hash
  c2_contract_path = $PackagedContractPath
  source_c2_contract_sha256 = $SourceContractHash.Hash
  canonical_c2_contract_sha256 = $ContractCanonicalSha256.Trim()
  c2_contract_file_check = "passed"
  generated_observation_schema_sha256 = $GeneratedObservationSchemaHash.Hash
  packaged_generated_observation_schema_sha256 = $PackagedGeneratedSchemaHash.Hash
  omniauto_upstream_base_commit = $OmniAutoUpstreamBaseCommit
  omniauto_selective_integrations = $OmniAutoSelectiveIntegrations
  omniauto_historical_integrations = $OmniAutoHistoricalIntegrations
  omniauto_chejin_overlays = $OmniAutoChejinOverlays
  omniauto_chejin_integration_commit = $OmniAutoChejinIntegrationCommit
  omniauto_source_path = $OmniAutoSourcePath
  omniauto_source_tree_sha256 = $OmniAutoTreeVerification.source.tree_sha256
  omniauto_source_file_count = $OmniAutoTreeVerification.source.file_count
  packaged_omniauto_tree_sha256 = $OmniAutoTreeVerification.packaged.tree_sha256
  packaged_omniauto_file_count = $OmniAutoTreeVerification.packaged.file_count
  omniauto_tree_check = "passed"
  client_delivery_boundary_check = "passed"
  omniauto_source_sidecar_sha256 = $OmniAutoSourceSidecarHash.Hash
  sidecar_path = $SidecarPath
  packaged_sidecar_sha256 = $PackagedSidecarHash.Hash
  file_count = $Files.Count
  package_bytes = $TotalBytes
  preflight_report = if (Test-Path $PreflightReportPath) { $PreflightReportPath } else { $null }
}

$Manifest | ConvertTo-Json -Depth 12 | Set-Content -Encoding UTF8 $ManifestPath

Write-Host "Built: $ExePath"
Write-Host "SHA256: $($Hash.Hash)"
Write-Host "Manifest: $ManifestPath"
