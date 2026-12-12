$ErrorActionPreference = 'Stop'
$version = (Get-Content -LiteralPath .python-version -Raw).Trim()
# Keep the archive URL and hash together when updating .python-version.
$builds = @{
    '3.11.15' = @{
        Date = '20260320'
        SHA256 = 'f75fb3a6e5ff7d4f955ab8495e4d46418d96469cc3715cad7379eba5cc101fb3'
    }
}
$build = $builds[$version]
if (-not $build) { throw "No pinned Windows x64 archive for Python $version" }
$archive = Join-Path $env:RUNNER_TEMP 'toolbox-python.tar.gz'
$runtime = Join-Path $env:RUNNER_TEMP 'toolbox-python'
$name = "cpython-${version}%2B$($build.Date)-x86_64-pc-windows-msvc-install_only.tar.gz"
Invoke-WebRequest -Uri "https://github.com/astral-sh/python-build-standalone/releases/download/$($build.Date)/$name" -OutFile $archive
if ((Get-FileHash -LiteralPath $archive -Algorithm SHA256).Hash -ne $build.SHA256) {
    throw "Standalone Python SHA-256 mismatch"
}
New-Item -ItemType Directory -Path $runtime | Out-Null
tar.exe -xf $archive -C $runtime
if ($LASTEXITCODE -ne 0) { throw 'Could not extract standalone Python' }
$runtime = Join-Path $runtime 'python'
$expected = & (Join-Path $runtime 'python.exe') -c "import sys, platform, tkinter; assert platform.machine() == 'AMD64'; print(platform.python_version())"
if ($LASTEXITCODE -ne 0 -or $expected -ne $version) { throw "Expected Python $version x64 with Tk" }
"$runtime" >> $env:GITHUB_PATH
"PAYLOAD_PYTHON_ROOT=$runtime" >> $env:GITHUB_ENV
