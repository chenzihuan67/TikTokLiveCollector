$ErrorActionPreference = "Stop"
$ProgressPreference = "SilentlyContinue"
Set-StrictMode -Version 2.0

$Base = $PSScriptRoot
$Runtime = Join-Path $Base "_runtime"
$Cache = Join-Path $Base "_cache"
$NodeDir = Join-Path $Runtime "node"
$NodeZip = Join-Path $Runtime "node-v22.23.0-win-x64.zip"
$NodeTemp = Join-Path $Cache "node_extract"
$NodeSources = Join-Path $Base "node_sources"
$NpmCache = Join-Path $Cache "npm"
$StepLogs = Join-Path $Cache "step_logs"
$StatusFile = Join-Path $Base "NODE_SOURCE_STATUS.json"
$Log = Join-Path $Base "node_sources_setup.log"
$NodeUrl = "https://nodejs.org/download/release/v22.23.0/node-v22.23.0-win-x64.zip"
$NodeSha256 = "425a5bd68cc95e8eb16bcccd0a75081b48983fc6a26f67126bd4d6c7198231e8"

function Log([string]$Text) {
    $line = "[{0}] {1}" -f (Get-Date).ToString("HH:mm:ss"), $Text
    Write-Host $line
    $line | Out-File $Log -Append -Encoding UTF8
}

function Write-Status([bool]$Ready, [string]$Reason, [string]$NodeVersion, [string]$PirateVersion, [string]$ConnectorVersion) {
    $obj = [ordered]@{
        collector_version = "3.18.1"
        ready = $Ready
        checked_at = (Get-Date).ToString("o")
        reason = $Reason
        node_version = $NodeVersion
        piratetok_js = $PirateVersion
        authenticated_connector = "enabled_when_monitor_login_is_configured"
        tiktok_live_connector = $ConnectorVersion
    }
    $obj | ConvertTo-Json -Depth 5 | Set-Content $StatusFile -Encoding UTF8
}

function Run-Node([string]$Name, [string]$NodeExe, [string[]]$Arguments, [string]$Stem, [string]$WorkingDir) {
    $stdout = Join-Path $StepLogs ($Stem + "_stdout.log")
    $stderr = Join-Path $StepLogs ($Stem + "_stderr.log")
    Remove-Item -Force $stdout,$stderr -ErrorAction SilentlyContinue
    Log $Name
    $p = Start-Process -FilePath $NodeExe -ArgumentList $Arguments -WorkingDirectory $WorkingDir -NoNewWindow -Wait -PassThru -RedirectStandardOutput $stdout -RedirectStandardError $stderr
    if (Test-Path $stdout) { Get-Content $stdout -ErrorAction SilentlyContinue | Out-File $Log -Append -Encoding UTF8 }
    if (Test-Path $stderr) { Get-Content $stderr -ErrorAction SilentlyContinue | Out-File $Log -Append -Encoding UTF8 }
    if ($p.ExitCode -ne 0) { throw ("Step failed: " + $Name + "; exit code " + $p.ExitCode) }
}

try {
    Remove-Item -Force $Log -ErrorAction SilentlyContinue
    New-Item -ItemType Directory -Force -Path $Runtime,$Cache,$NodeDir,$NodeTemp,$NpmCache,$StepLogs | Out-Null
    if (-not (Test-Path (Join-Path $NodeSources "package.json"))) { throw "node_sources/package.json is missing" }

    $NodeExe = Join-Path $NodeDir "node.exe"
    if (-not (Test-Path $NodeExe)) {
        Log "Preparing portable Node.js 22.23.0"
        if (-not (Test-Path $NodeZip)) {
            Log "Downloading official Node.js portable ZIP"
            Invoke-WebRequest -Uri $NodeUrl -OutFile $NodeZip -UseBasicParsing
        }
        $actual = (Get-FileHash $NodeZip -Algorithm SHA256).Hash.ToLowerInvariant()
        if ($actual -ne $NodeSha256) { throw "Node.js ZIP SHA256 mismatch" }
        Remove-Item -Recurse -Force $NodeTemp -ErrorAction SilentlyContinue
        New-Item -ItemType Directory -Force -Path $NodeTemp | Out-Null
        Expand-Archive -Path $NodeZip -DestinationPath $NodeTemp -Force
        $Extracted = Join-Path $NodeTemp "node-v22.23.0-win-x64"
        if (-not (Test-Path (Join-Path $Extracted "node.exe"))) { throw "Node.js extracted tree is incomplete" }
        Remove-Item -Recurse -Force $NodeDir -ErrorAction SilentlyContinue
        New-Item -ItemType Directory -Force -Path $NodeDir | Out-Null
        Copy-Item (Join-Path $Extracted "*") $NodeDir -Recurse -Force
        Remove-Item -Recurse -Force $NodeTemp -ErrorAction SilentlyContinue
    }

    if (-not (Test-Path $NodeExe)) { throw "Portable node.exe is missing" }
    $NodeVersion = (& $NodeExe --version 2>&1 | Out-String).Trim()
    if (-not $NodeVersion.StartsWith("v22.")) { throw ("Unexpected Node.js version: " + $NodeVersion) }

    $NpmCli = Join-Path $NodeDir "node_modules\npm\bin\npm-cli.js"
    if (-not (Test-Path $NpmCli)) { throw "Portable npm-cli.js is missing" }

    # Never depend on a system Node/npm/PATH. npm itself is executed by the exact
    # portable node.exe above. This fixes Windows spawn ENOENT / exit code -4058.
    $env:PATH = $NodeDir + ";" + $env:PATH
    $env:npm_config_cache = $NpmCache
    $env:npm_config_fund = "false"
    $env:npm_config_audit = "false"
    $env:npm_config_update_notifier = "false"
    $env:npm_config_progress = "false"

    $PirateModule = Join-Path $NodeSources "node_modules\piratetok-live-js\package.json"
    $ConnectorModule = Join-Path $NodeSources "node_modules\tiktok-live-connector\package.json"
    $InstalledPirateVersion = ""
    $InstalledConnectorVersion = ""
    if (Test-Path $PirateModule) { try { $InstalledPirateVersion = [string](Get-Content $PirateModule -Raw -Encoding UTF8 | ConvertFrom-Json).version } catch {} }
    if (Test-Path $ConnectorModule) { try { $InstalledConnectorVersion = [string](Get-Content $ConnectorModule -Raw -Encoding UTF8 | ConvertFrom-Json).version } catch {} }
    $needInstall = (-not (Test-Path $PirateModule)) -or ($InstalledPirateVersion -ne "0.1.5") -or (-not (Test-Path $ConnectorModule)) -or ($InstalledConnectorVersion -ne "2.5.0")
    if ($needInstall) {
        Run-Node "Install isolated Node event sources" $NodeExe @($NpmCli,"install","--omit=dev","--no-audit","--no-fund","--save-exact") "08_node_sources" $NodeSources
    }
    if (-not (Test-Path $PirateModule)) { throw "piratetok-live-js was not installed" }
    if (-not (Test-Path $ConnectorModule)) { throw "tiktok-live-connector was not installed" }

    $PirateVersion = [string](Get-Content $PirateModule -Raw -Encoding UTF8 | ConvertFrom-Json).version
    $ConnectorVersion = [string](Get-Content $ConnectorModule -Raw -Encoding UTF8 | ConvertFrom-Json).version
    if ($PirateVersion -ne "0.1.5") { throw ("Unexpected piratetok-live-js version: " + $PirateVersion) }
    if ($ConnectorVersion -ne "2.5.0") { throw ("Unexpected tiktok-live-connector version: " + $ConnectorVersion) }
    Run-Node "Self-check Node treasure adapter" $NodeExe @((Join-Path $NodeSources "collector_node_source.mjs"),"--self-test") "09_node_selfcheck" $NodeSources
    Run-Node "Self-check Browser DOM adapter" $NodeExe @((Join-Path $NodeSources "collector_browser_dom.mjs"),"--self-test") "09b_dom_selfcheck" $NodeSources
    Write-Status $true "ready" $NodeVersion $PirateVersion $ConnectorVersion
    Log ("Node sources ready: Node " + $NodeVersion + "; PirateTok JS " + $PirateVersion + "; connector " + $ConnectorVersion + "; Browser DOM adapter ready")
    exit 0
}
catch {
    $reason = ($_ | Out-String).Trim()
    Write-Status $false $reason "" "" ""
    Write-Host $reason -ForegroundColor Yellow
    Write-Host "Optional Node sources are disabled; core Collector remains usable." -ForegroundColor Yellow
    exit 2
}
