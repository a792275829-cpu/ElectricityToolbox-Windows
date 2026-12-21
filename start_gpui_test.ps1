param(
    [switch]$Release,
    [switch]$Smoke,
    [string]$Python,
    [string]$DataRoot,
    [switch]$Console
)
$ErrorActionPreference = 'Stop'
$root = $PSScriptRoot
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
    throw "未找到 Python：$Python。请先运行 setup_windows.ps1 或传入 -Python。"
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

Push-Location -LiteralPath $project
try {
    & $cargo.Source @buildArgs
    if ($LASTEXITCODE -ne 0) { throw "cargo build 失败（退出码 $LASTEXITCODE）。" }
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
