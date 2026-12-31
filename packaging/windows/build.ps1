param([Parameter(Mandatory=$true)][string]$PythonRoot, [string]$ForecastWorkbook, [switch]$FullOnly,
      [switch]$PruneArchive, [switch]$DryRun, [switch]$KeepGuard, [string]$ArchiveRoot,
      [switch]$DevelopmentBuild, [string]$BaselineInstaller, [switch]$DeferRestoreCheck,
      [string]$UnpackedDir, [switch]$Gpui, [string]$Makensis = $env:TOOLBOX_MAKENSIS,
      [string]$SignCommandJson = $env:TOOLBOX_SIGN_COMMAND_JSON,
      [string]$CertificateThumbprint = $env:TOOLBOX_SIGN_CERT_THUMBPRINT)
$ErrorActionPreference = 'Stop'
$root = [IO.Path]::GetFullPath((Join-Path $PSScriptRoot '../..'))
Set-Location -LiteralPath $root
# Preserve caller safeguards. -KeepGuard remains a compatible no-op.
$env:PYTHONUTF8 = '1'
$env:PYTHONIOENCODING = 'utf-8'
$env:PATH = "$env:USERPROFILE/.cargo/bin;$root/.venv/Scripts;$env:PATH"
$archiveRoot = if ($ArchiveRoot) { [IO.Path]::GetFullPath($ArchiveRoot) } else { Join-Path $root 'dist/build-archive' }
# Preserve the previous explicit GPUI development output path.
$output = if ($DevelopmentBuild -and $Gpui) { Join-Path $root 'dist/windows-gpui-development' }
          elseif ($DevelopmentBuild) { Join-Path $root 'dist/windows-development' }
          else { Join-Path $root 'dist/windows' }
$gpuiStage = Join-Path ([IO.Path]::GetTempPath()) ("tbg-" + [IO.Path]::GetRandomFileName())
$payload = Join-Path $gpuiStage 'payload'
if (-not $Makensis) { $Makensis = 'makensis.exe' }
function Run-Native([string]$Program, [string[]]$Arguments) {
    & $Program @Arguments
    if ($LASTEXITCODE -ne 0) { throw "Command failed ($LASTEXITCODE): $Program" }
}
function Read-Native([string]$Program, [string[]]$Arguments) {
    $result = & $Program @Arguments
    if ($LASTEXITCODE -ne 0) { throw "Version check failed: $Program" }
    return $result
}
function Assert-PinnedVersion([string]$Tool, [string]$Actual, [string]$Expected) {
    if (-not $Expected -or $Actual -cne $Expected) {
        throw "$Tool runs '$Actual'; repository pins '$Expected'."
    }
}
function Assert-Authenticode([string]$File) {
    if ((Get-AuthenticodeSignature -LiteralPath $File).Status -ne 'Valid') {
        throw "Authenticode verification failed: $File"
    }
}
function Sign-GpuiFile([string]$File) {
    if ($SignCommandJson) {
        $signArgs = @($command.args | ForEach-Object { if ($_ -ceq '%1') { $File } else { $_ } })
        Run-Native $command.cmd $signArgs
    } elseif ($CertificateThumbprint) {
        Run-Native 'signtool.exe' @('sign', '/sha1', $CertificateThumbprint, '/fd', 'SHA256', $File)
    } else { return }
    Assert-Authenticode $File
}
$arguments = @('packaging/windows/prepare_payload.py', '--python-root', $PythonRoot, '--archive-root', $archiveRoot)
if ($ForecastWorkbook) { $arguments += @('--forecast-workbook', $ForecastWorkbook) }
if ($DevelopmentBuild) { $arguments += '--development-build' }
$arguments += @('--payload-dir', $payload)
if ($DryRun) {
    Run-Native "$root/.venv/Scripts/python.exe" ($arguments + '--dry-run')
    Write-Host 'Windows dry run complete; no file was changed.'
    exit 0
}
# Refuse a version mismatch or empty release notes before changing generated trees.
if ($PruneArchive) {
    # Preview validates the cleanup boundary before an expensive build begins.
    Run-Native "$root/.venv/Scripts/python.exe" @('packaging/windows/prune_build_archive.py', '--root', $archiveRoot, '--keep', '1')
}
$sourceArgs = @('tools/release_source.py')
$versionArgs = @('packaging/common/version.py', 'check')
if ($DevelopmentBuild) { $sourceArgs += '--development' }
else { $versionArgs += '--require-notes' }
Run-Native "$root/.venv/Scripts/python.exe" $sourceArgs
Run-Native "$root/.venv/Scripts/python.exe" $versionArgs
# `.python-version` is the single source of truth for the packaged interpreter.
# Without this check the same version number could ship 3.11.15 from a local
# build and 3.12 from CI, and the difference only surfaces on a user's machine.
$expectedPython = (Get-Content -LiteralPath (Join-Path $root '.python-version') -Raw).Trim()
if (-not $expectedPython) { throw '.python-version is empty.' }
$runtimePython = Join-Path $PythonRoot 'python.exe'
if (-not (Test-Path -LiteralPath $runtimePython)) { throw "PythonRoot must contain python.exe: $PythonRoot" }
$actualPython = Read-Native $runtimePython @('-c', "import sys;print('.'.join(map(str,sys.version_info[:3])))")
Assert-PinnedVersion 'PythonRoot' $actualPython $expectedPython
$expectedNode = (Get-Content -LiteralPath (Join-Path $root '.node-version') -Raw).Trim()
if (Test-Path -LiteralPath "$root/runtime/node/node.exe") {
    $env:PATH = "$root/runtime/node;$env:PATH"
}
Assert-PinnedVersion 'Node.js' (Read-Native 'node.exe' @('--version')) "v$expectedNode"
$expectedRust = Read-Native "$root/.venv/Scripts/python.exe" @('-c', "import tomllib; print(tomllib.load(open('rust-toolchain.toml','rb'))['toolchain']['channel'])")
$rustInfo = Read-Native 'rustc.exe' @('--version', '--verbose')
Assert-PinnedVersion 'Rust' (($rustInfo -clike 'release: *') -replace '^release: ', '') $expectedRust
Assert-PinnedVersion 'Rust host' (($rustInfo -clike 'host: *') -replace '^host: ', '') 'x86_64-pc-windows-msvc'
$signing = 'unsigned'
if ($SignCommandJson -and $CertificateThumbprint) { throw 'Choose one Authenticode signing method.' }
if ($SignCommandJson) {
    try { $command = $SignCommandJson | ConvertFrom-Json }
    catch { throw 'Invalid Authenticode signing command JSON.' }
    if ($command.cmd -isnot [string] -or -not $command.cmd.Trim() -or
        $command.args -isnot [array] -or '%1' -cnotin $command.args) {
        throw 'Signing command needs cmd and an args array containing %1.'
    }
}
if ($CertificateThumbprint) {
    if ($CertificateThumbprint -notmatch '^[a-fA-F0-9]{40}$') { throw 'Invalid signing certificate thumbprint.' }
}
$nsisVersion = Read-Native $Makensis @('/VERSION')
Assert-PinnedVersion 'NSIS' $nsisVersion 'v3.11'
$gpuiRustVersion = Read-Native "$root/.venv/Scripts/python.exe" @('-c', "import tomllib; print(tomllib.load(open('desktop/gpui/rust-toolchain.toml','rb'))['toolchain']['channel'])")
$gpuiRust = Read-Native 'rustc.exe' @("+$gpuiRustVersion", '--version', '--verbose')
Assert-PinnedVersion 'GPUI Rust' (($gpuiRust -clike 'release: *') -replace '^release: ', '') $gpuiRustVersion
Assert-PinnedVersion 'GPUI Rust host' (($gpuiRust -clike 'host: *') -replace '^host: ', '') 'x86_64-pc-windows-msvc'
$version = Read-Native "$root/.venv/Scripts/python.exe" @('-c', "import tomllib; print(tomllib.load(open('desktop/gpui/Cargo.toml','rb'))['package']['version'])")
$downloadName = "ElectricityToolbox_${version}_windows_x64_setup.exe"
$destination = Join-Path $output $downloadName
if (Test-Path -LiteralPath $destination) { throw "Versioned installer already exists: $destination" }
Write-Host "Pinned Python $expectedPython, Node.js $expectedNode, Rust $expectedRust (Windows x64)"
Run-Native "$root/.venv/Scripts/python.exe" @('-m', 'pip', 'install', '--only-binary', ':all:', '--require-hashes', '-r', 'packaging/windows/build-requirements.txt')
Run-Native "$root/.venv/Scripts/python.exe" $arguments
# Verify the assembled payload against the checkout before building a host.
$verifyArgs = @('packaging/windows/verify_payload.py')
if ($DevelopmentBuild) { $verifyArgs += '--development-build' }
Run-Native "$root/.venv/Scripts/python.exe" ($verifyArgs + @('--payload-dir', $payload))
$target = if ($env:CARGO_TARGET_DIR) { [IO.Path]::GetFullPath($env:CARGO_TARGET_DIR) } else { "$root/desktop/gpui/target" }
Run-Native 'cargo.exe' @("+$gpuiRustVersion", 'build', '--release', '--locked', '--manifest-path', 'desktop/gpui/Cargo.toml', '--target-dir', $target)
$mainExe = Join-Path $gpuiStage 'electricity-toolbox.exe'
Copy-Item -LiteralPath "$target/release/toolbox-gpui.exe" -Destination $mainExe
Run-Native "$root/.venv/Scripts/python.exe" @('tools/smoke_windows_payload.py', $payload, '--gpui-exe', $mainExe)
Sign-GpuiFile $mainExe
$stagedInstaller = Join-Path $gpuiStage $downloadName
$icon = Join-Path $root 'desktop/assets/icon.ico'
Run-Native $Makensis @('/INPUTCHARSET', 'UTF8', '/WX', "/DVERSION=$version", "/DINSTALLER_OUTPUT=$stagedInstaller",
                      "/DINSTALLER_ICON=$icon", "/DPAYLOAD_DIR=$payload", "/DGPUI_EXE=$mainExe", 'packaging/windows/installer.nsi')
Sign-GpuiFile $stagedInstaller
if ($SignCommandJson -or $CertificateThumbprint) { $signing = 'signed' }
New-Item -ItemType Directory -Force $output | Out-Null
Move-Item -LiteralPath $stagedInstaller -Destination $destination
$digest = (Get-FileHash -LiteralPath $destination -Algorithm SHA256).Hash.ToLowerInvariant()
[IO.File]::WriteAllText("$destination.sha256", "$digest  $downloadName`n")
Write-Host "Windows installer and SHA256: $output"
$sourceArgs += @('--signing', $signing)
if ($FullOnly) { $sourceArgs += '--full-only' }
Run-Native "$root/.venv/Scripts/python.exe" ($sourceArgs + @('--output', (Join-Path $output "source-$version.json")))

if ($DevelopmentBuild) {
    Write-Host 'Development build only: do not publish; release delta generation is skipped.'
    if ($PruneArchive) {
        Run-Native "$root/.venv/Scripts/python.exe" @('packaging/windows/prune_build_archive.py', '--root', $archiveRoot, '--keep', '1', '--apply')
    }
    exit 0
}

$deltaArguments = @('packaging/windows/build_updates.py', '--installer', (Join-Path $output $downloadName), '--output', $output)
if ($FullOnly) { $deltaArguments += '--full-only' }
elseif ($BaselineInstaller) { $deltaArguments += @('--base-installer', $BaselineInstaller) }
if ($DeferRestoreCheck) { $deltaArguments += '--defer-restore-check' }
if ($UnpackedDir) { $deltaArguments += @('--keep-unpacked', $UnpackedDir) }
Run-Native "$root/.venv/Scripts/python.exe" $deltaArguments

# A release without this index silently disables the delta channel for every client.
$manifest = Join-Path $output "updates-$version/windows-update-manifest.json"
if (-not (Test-Path -LiteralPath $manifest)) { throw "Windows delta index was not produced: $manifest" }
Write-Host "Windows delta index: $manifest"
Get-ChildItem -LiteralPath (Split-Path -Parent $manifest) | Select-Object Name, Length | Format-Table -AutoSize
if ($PruneArchive) {
    Run-Native "$root/.venv/Scripts/python.exe" @('packaging/windows/prune_build_archive.py', '--root', $archiveRoot, '--keep', '1', '--apply')
} else {
    Write-Host "Build archive kept at $archiveRoot; pass -PruneArchive or run prune_build_archive.py to reclaim it."
}
