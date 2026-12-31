param(
    [switch]$Release,
    [switch]$Smoke,
    [string]$Python,
    [string]$DataRoot,
    [switch]$Console,
    [switch]$QuietBuild
)
$ErrorActionPreference = 'Stop'
$root = Split-Path -Parent $PSScriptRoot
$project = Join-Path $root 'desktop/gpui'

$cargoBin = Join-Path $env:USERPROFILE '.cargo/bin'
if (Test-Path -LiteralPath $cargoBin) {
    $env:PATH = "$cargoBin;$env:PATH"
}
$cargo = Get-Command cargo -CommandType Application -ErrorAction SilentlyContinue
if (-not $cargo) {
    throw "未找到 cargo，请安装 Rust 工具链或将 $cargoBin 加入 PATH。"
}

if (-not $Python) { $Python = Join-Path $root '.venv/Scripts/python.exe' }
if (-not (Test-Path -LiteralPath $Python -PathType Leaf)) {
    throw "未找到 Python：$Python。请先运行 scripts/setup_windows.ps1 或传入 -Python。"
}
if (-not $DataRoot) { $DataRoot = Join-Path $root '.toolbox/gpui-test/data' }
$env:TOOLBOX_PYTHON = (Resolve-Path -LiteralPath $Python).ProviderPath
$env:TOOLBOX_DATA_ROOT = $ExecutionContext.SessionState.Path.GetUnresolvedProviderPathFromPSPath($DataRoot)

$profile = if ($Release) { 'release' } else { 'debug' }
$targetDir = if ($env:CARGO_TARGET_DIR) {
    $ExecutionContext.SessionState.Path.GetUnresolvedProviderPathFromPSPath($env:CARGO_TARGET_DIR)
} else {
    Join-Path $project 'target'
}
$env:CARGO_TARGET_DIR = $targetDir
$exePath = Join-Path $targetDir "$profile/toolbox-gpui.exe"
$buildArgs = @('build', '--locked')
if ($Release) { $buildArgs += '--release' }

if ($env:TOOLBOX_SERVICE_BACKEND -cne 'python') {
    $native = Join-Path $root 'native/price-xlsx'
    $serviceTarget = Join-Path $native 'target'
    $serviceArgs = $buildArgs + @('--manifest-path', (Join-Path $native 'Cargo.toml'),
        '--bin', 'toolbox-service', '--target-dir', $serviceTarget)
    if ($QuietBuild) {
        $logDir = Join-Path $root '.toolbox/logs'
        New-Item -ItemType Directory -Force -Path $logDir | Out-Null
        $serviceLog = Join-Path $logDir 'service-build.log'
        $previous = $ErrorActionPreference
        try {
            $ErrorActionPreference = 'Continue'
            & $cargo.Source @serviceArgs *> $serviceLog
        } finally {
            $ErrorActionPreference = $previous
        }
        if ($LASTEXITCODE -ne 0) { throw "Rust 任务服务构建失败，详见 $serviceLog" }
    } else {
        & $cargo.Source @serviceArgs
        if ($LASTEXITCODE -ne 0) { throw "Rust 任务服务构建失败。" }
    }
    $env:TOOLBOX_SOURCE_SERVICE = Join-Path $serviceTarget "$profile/toolbox-service.exe"
}

Push-Location -LiteralPath $project
try {
    if ($QuietBuild) {
        $buildLogDir = Join-Path $root '.toolbox/logs'
        New-Item -ItemType Directory -Force -Path $buildLogDir | Out-Null
        $buildLog = Join-Path $buildLogDir 'gpui-build.log'
        $prevEap = $ErrorActionPreference
        $ErrorActionPreference = 'Continue'
        try {
            & $cargo.Source @buildArgs *> $buildLog
            $buildExit = $LASTEXITCODE
        } finally {
            $ErrorActionPreference = $prevEap
        }
        if ($buildExit -ne 0) {
            $tail = (Get-Content -LiteralPath $buildLog -Tail 30 -ErrorAction SilentlyContinue) -join "`n"
            throw "cargo build 失败（退出码 $buildExit，完整日志：$buildLog）：`n$tail"
        }
        Write-Output "GPUI_BUILD=OK ($buildLog)"
    } else {
        & $cargo.Source @buildArgs
        if ($LASTEXITCODE -ne 0) { throw "cargo build 失败（退出码 $LASTEXITCODE）。" }
    }
} finally {
    Pop-Location
}

$launchArgs = @('--source', $root)
if ($Smoke) {
    Write-Output "GPUI_EXE=$exePath"
    & $exePath @launchArgs --smoke | Write-Output
    exit $LASTEXITCODE
}
if ($Console) {
    & $exePath @launchArgs | Write-Output
    exit $LASTEXITCODE
}

$quotedRoot = '"' + $root + '"'
$launchArgs[1] = $quotedRoot
$startInfo = New-Object System.Diagnostics.ProcessStartInfo
$startInfo.FileName = $exePath
$startInfo.Arguments = $launchArgs -join ' '
$startInfo.UseShellExecute = $false
$startInfo.CreateNoWindow = $true
$process = [System.Diagnostics.Process]::Start($startInfo)
Write-Output "GPUI_PID=$($process.Id)"
exit 0
