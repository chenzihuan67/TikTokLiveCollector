$ErrorActionPreference = "Stop"
Set-StrictMode -Version 2.0

$PackageRoot = $PSScriptRoot
$Version = "unknown"
$VersionPath = Join-Path $PackageRoot "VERSION.json"
$Target = $PackageRoot
$env:PIP_CONFIG_FILE = "NUL"
$env:PIP_CACHE_DIR = Join-Path $PackageRoot "_cache\pip"
$env:PYTHONNOUSERSITE = "1"
$ManifestPath = Join-Path $PackageRoot "SOURCE_MANIFEST.json"

function Banner([string]$Text) {
    Write-Host ""
    Write-Host ("[v" + $Version + "] " + $Text) -ForegroundColor Cyan
}

function Load-Manifest([string]$Path) {
    if (-not (Test-Path $Path)) { throw "SOURCE_MANIFEST.json is missing" }
    $m = Get-Content $Path -Raw -Encoding UTF8 | ConvertFrom-Json
    if ([string]$m.collector_version -ne $Version) { throw ("SOURCE_MANIFEST version mismatch: expected " + $Version + ", found " + [string]$m.collector_version) }
    if (@($m.files).Count -lt 20) { throw "SOURCE_MANIFEST has no valid release file list" }
    return $m
}

function Test-StaticTree([string]$Root, $Manifest) {
    foreach ($entry in @($Manifest.files)) {
        $p = Join-Path $Root (([string]$entry.path) -replace '/', '\')
        if (-not (Test-Path $p -PathType Leaf)) { throw ("Missing release file: " + [string]$entry.path) }
        $actual = (Get-FileHash $p -Algorithm SHA256).Hash.ToLowerInvariant()
        $expected = ([string]$entry.sha256).ToLowerInvariant()
        if ($actual -ne $expected) { throw ("Corrupt or outdated release file: " + [string]$entry.path + " (SHA256 mismatch)") }
    }
    return $true
}


try {
    if (-not (Test-Path $VersionPath -PathType Leaf)) { throw "VERSION.json missing from the extracted package" }
    $VersionInfo = Get-Content $VersionPath -Raw -Encoding UTF8 | ConvertFrom-Json
    $Version = [string]$VersionInfo.collector_version
    if ([string]::IsNullOrWhiteSpace($Version)) { throw "VERSION.json has no collector_version" }
    Banner "Install / start"
    $Manifest = Load-Manifest $ManifestPath
    [void](Test-StaticTree $PackageRoot $Manifest)

    # The extracted folder IS the app: no second copy or global install.

    $python = Join-Path $Target "_runtime\python\python.exe"
    $pythonw = Join-Path $Target "_runtime\python\pythonw.exe"
    $ready = Join-Path $Target "BUILD_INFO.json"
    $ReadyMatchesVersion = $false
    if (Test-Path $ready -PathType Leaf) {
        try {
            $Info = Get-Content $ready -Raw -Encoding UTF8 | ConvertFrom-Json
            $ReadyMatchesVersion = ([string]$Info.collector_version -eq $Version)
        } catch { $ReadyMatchesVersion = $false }
    }
    if (-not (Test-Path $pythonw) -or -not (Test-Path $python) -or -not $ReadyMatchesVersion) {
        & powershell.exe -NoProfile -ExecutionPolicy Bypass -File (Join-Path $Target "BUILD_ONCE.ps1")
        $BuildExitCode = $LASTEXITCODE
        if ($BuildExitCode -ne 0) {
            $BuildError = Join-Path $Target "build_error.log"
            $BuildDetails = if (Test-Path $BuildError -PathType Leaf) {
                Get-Content $BuildError -Raw -Encoding UTF8 -ErrorAction SilentlyContinue
            } else { "" }
            throw ("v$Version runtime setup failed with exit code $BuildExitCode" + [Environment]::NewLine + $BuildDetails)
        }
    }
    if (-not (Test-Path $pythonw) -or -not (Test-Path $python)) { throw "portable Python was not found after runtime setup" }
    & $python -c "from PIL import Image" 2>$null
    if ($LASTEXITCODE -ne 0) {
        Banner "Preparing native transparent display in this folder"
        & $python -m pip install --no-warn-script-location --prefer-binary Pillow==11.3.0
        if ($LASTEXITCODE -ne 0) { throw "Portable transparent overlay dependency failed" }
    }


    # Fast offline smoke/integrity gate on every launch. This catches a damaged
    # installed static tree/runtime before opening the browser GUI. Output is ASCII.
    $SelfCheck = Join-Path $Target "self_check_v3.py"
    $SelfCheckLog = Join-Path $Target "self_check_last.log"
    if (-not (Test-Path $SelfCheck)) { throw "self_check_v3.py is missing" }
    & $python $SelfCheck *> $SelfCheckLog
    if ($LASTEXITCODE -ne 0) { throw "v3 offline self-check failed; see self_check_last.log" }

    Banner "Starting v$Version"
    $RuntimeState = Join-Path $Target "_runtime_state"
    foreach ($d in @(
        $RuntimeState,
        (Join-Path $RuntimeState "xdg"),
        (Join-Path $RuntimeState "home"),
        (Join-Path $RuntimeState "appdata"),
        (Join-Path $RuntimeState "localappdata")
    )) {
        New-Item -ItemType Directory -Force -Path $d | Out-Null
    }

    $psi = New-Object System.Diagnostics.ProcessStartInfo
    $psi.FileName = $pythonw
    $psi.Arguments = ('"' + (Join-Path $Target "gui.py") + '"')
    $psi.WorkingDirectory = $Target
    $psi.UseShellExecute = $false
    $psi.EnvironmentVariables["TLC_RUNTIME_ROOT"] = $RuntimeState
    $psi.EnvironmentVariables["XDG_CACHE_HOME"] = Join-Path $RuntimeState "xdg"
    $psi.EnvironmentVariables["HOME"] = Join-Path $RuntimeState "home"
    $psi.EnvironmentVariables["APPDATA"] = Join-Path $RuntimeState "appdata"
    $psi.EnvironmentVariables["LOCALAPPDATA"] = Join-Path $RuntimeState "localappdata"

    $proc = [System.Diagnostics.Process]::Start($psi)
    if ($null -eq $proc) { throw "pythonw.exe failed to start" }
    Start-Sleep -Milliseconds 600
    if ($proc.HasExited -and $proc.ExitCode -ne 0) {
        throw ("Collector exited immediately with code " + $proc.ExitCode)
    }
    exit 0
}
catch {
    $msg = $_ | Out-String
    Write-Host ""
    Write-Host ("v" + $Version + " install/start failed") -ForegroundColor Red
    Write-Host $msg -ForegroundColor Red
    try {
        ((Get-Date).ToString("o") + "`r`n" + $msg) | Set-Content (Join-Path $PackageRoot "install_error.log") -Encoding UTF8
    } catch {}
    exit 1
}
