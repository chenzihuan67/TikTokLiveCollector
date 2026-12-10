$ErrorActionPreference = "Stop"
$ProgressPreference = "SilentlyContinue"
Set-StrictMode -Version 2.0

$Base = $PSScriptRoot
$Version = "unknown"
$Runtime = Join-Path $Base "_runtime"
$Cache = Join-Path $Base "_cache"
$PyDir = Join-Path $Runtime "python"
$PyZip = Join-Path $Runtime "python.zip"
$GetPip = Join-Path $Runtime "get-pip.py"
$PipCache = Join-Path $Cache "pip"
$Temp = Join-Path $Cache "temp"
$StepLogs = Join-Path $Cache "step_logs"
$DirectSite = Join-Path $Runtime "piratetok_site"
$PirateWheel = Join-Path $Runtime "piratetok_live_py-0.2.0-py3-none-any.whl"
$Log = Join-Path $Base "build.log"
$ErrLog = Join-Path $Base "build_error.log"

$env:TEMP = $Temp
$env:TMP = $Temp
$env:PIP_CACHE_DIR = $PipCache
$env:PYTHONPYCACHEPREFIX = Join-Path $Cache "pycache"
$env:PYTHONUSERBASE = Join-Path $Runtime "userbase"
$env:PYTHONNOUSERSITE = "1"
$env:PIP_DISABLE_PIP_VERSION_CHECK = "1"
$env:PIP_CONFIG_FILE = "NUL"
$env:XDG_CACHE_HOME = Join-Path $Cache "xdg"
$env:LOCALAPPDATA = Join-Path $Runtime "localappdata"
$env:APPDATA = Join-Path $Runtime "appdata"

function Log([string]$Text) {
    $line = "[{0}] {1}" -f (Get-Date).ToString("HH:mm:ss"), $Text
    Write-Host $line
    $line | Out-File $Log -Append -Encoding UTF8
}
function Run-Step([string]$Name, [string]$FilePath, [string[]]$Arguments, [string]$Stem) {
    $stdout = Join-Path $StepLogs ($Stem + "_stdout.log")
    $stderr = Join-Path $StepLogs ($Stem + "_stderr.log")
    Remove-Item -Force $stdout,$stderr -ErrorAction SilentlyContinue
    Log $Name
    # Windows PowerShell joins ArgumentList into a single command line.
    $CommandLine = ($Arguments | ForEach-Object { if ($_ -match '\s') { '"' + $_ + '"' } else { $_ } }) -join ' '
    $p = Start-Process -FilePath $FilePath -ArgumentList $CommandLine -WorkingDirectory $Base -NoNewWindow -Wait -PassThru -RedirectStandardOutput $stdout -RedirectStandardError $stderr
    if (Test-Path $stdout) { Get-Content $stdout -ErrorAction SilentlyContinue | Out-File $Log -Append -Encoding UTF8 }
    if (Test-Path $stderr) { Get-Content $stderr -ErrorAction SilentlyContinue | Out-File $Log -Append -Encoding UTF8 }
    if ($p.ExitCode -ne 0) {
        Write-Host ("Test/step failed: " + $Name + " (exit code " + $p.ExitCode + ")") -ForegroundColor Red
        if (Test-Path $stderr) {
            Get-Content $stderr -Tail 80 -ErrorAction SilentlyContinue | ForEach-Object { Write-Host $_ -ForegroundColor Red }
        }
        Write-Host ("Complete logs: " + $stdout + " ; " + $stderr) -ForegroundColor Yellow
        $detail = if (Test-Path $stderr) { (Get-Content $stderr -Tail 40 -ErrorAction SilentlyContinue) -join "`r`n" } else { "" }
        if (-not $detail -and (Test-Path $stdout)) {
            $detail = (Get-Content $stdout -Tail 40 -ErrorAction SilentlyContinue) -join "`r`n"
        }
        throw ("Step failed: " + $Name + "; exit code " + $p.ExitCode + "; see " + $stderr + "`r`n" + $detail)
    }
}
function Run-OptionalStep([string]$Name, [string]$FilePath, [string[]]$Arguments, [string]$Stem) {
    $stdout = Join-Path $StepLogs ($Stem + "_stdout.log")
    $stderr = Join-Path $StepLogs ($Stem + "_stderr.log")
    Remove-Item -Force $stdout,$stderr -ErrorAction SilentlyContinue
    Log ($Name + " (optional; failure will not block Collector)")
    try {
        $CommandLine = ($Arguments | ForEach-Object { if ($_ -match '\s') { '"' + $_ + '"' } else { $_ } }) -join ' '
        $p = Start-Process -FilePath $FilePath -ArgumentList $CommandLine -WorkingDirectory $Base -NoNewWindow -Wait -PassThru -RedirectStandardOutput $stdout -RedirectStandardError $stderr
        if (Test-Path $stdout) { Get-Content $stdout -ErrorAction SilentlyContinue | Out-File $Log -Append -Encoding UTF8 }
        if (Test-Path $stderr) { Get-Content $stderr -ErrorAction SilentlyContinue | Out-File $Log -Append -Encoding UTF8 }
        if ($p.ExitCode -ne 0) { Log ("Optional step unavailable: " + $Name + "; exit code " + $p.ExitCode) }
        return ($p.ExitCode -eq 0)
    } catch {
        Log ("Optional step unavailable: " + $Name + "; " + $_.Exception.Message)
        return $false
    }
}

try {
    $VersionFile = Join-Path $Base "VERSION.json"
    $ManifestFile = Join-Path $Base "SOURCE_MANIFEST.json"
    if (-not (Test-Path $VersionFile -PathType Leaf)) { throw "VERSION.json missing" }
    if (-not (Test-Path $ManifestFile -PathType Leaf)) { throw "SOURCE_MANIFEST.json missing" }
    $Version = [string]((Get-Content $VersionFile -Raw -Encoding UTF8 | ConvertFrom-Json).collector_version)
    $ExpectedVersion = [string]((Get-Content $ManifestFile -Raw -Encoding UTF8 | ConvertFrom-Json).collector_version)
    if ([string]::IsNullOrWhiteSpace($Version) -or $Version -ne $ExpectedVersion) { throw ("Build version mismatch: VERSION.json=" + $Version + ", SOURCE_MANIFEST.json=" + $ExpectedVersion) }
    Remove-Item -Force $Log,$ErrLog -ErrorAction SilentlyContinue
    New-Item -ItemType Directory -Force -Path $Runtime,$Cache,$PyDir,$PipCache,$Temp,$StepLogs,$DirectSite | Out-Null
    "=== TikTok LIVE Collector v$Version RUNTIME SETUP ===" | Out-File $Log -Encoding UTF8

    foreach ($required in @(
        "worker_status.py","atomic_io.py","moderation_engine.py","collector.py","collector_shadow.py","collector_direct.py","collector_tikfinity.py","piratetok_adapter.py","connection_transport.py","auth_session.py","gui.py",
        "v3_store.py","v3_merge.py","v3_pipeline.py","evidence_compactor.py","replay_v3.py","treasure_forensics.py","treasure_replay.py","test_treasure_forensics.py","test_lifecycle_v317.py","self_check_v3.py","diagnostic_bundle_v3.py",
        "report_data.py","report_i18n.py","report_excel.py","report_routes.py","report_ui.py","history_data.py","history_routes.py","history_ui.py","history_database.py","audience_analytics.py","audience_ui.py","member_projection.py","member_window.html","member_native_overlay.py","member_native_runtime.py","member_alert_history.py","member_unicode.py","avatar_profiles.py","avatar_ui.js","ui_preferences.py","gift_catalog.py","gift_names_ja.json","requirements.txt","source_policy.py","SOURCE_POLICY.default.json",
        "PREPARE_NODE_SOURCES.ps1","node_sources\package.json","node_sources\collector_node_source.mjs","node_sources\collector_browser_dom.mjs"
    )) {
        if (-not (Test-Path (Join-Path $Base $required))) { throw ("Missing program file: " + $required) }
    }

    $PythonVersion = "3.12.10"
    $PythonUrls = @(
        "https://www.python.org/ftp/python/$PythonVersion/python-$PythonVersion-embed-amd64.zip",
        "https://www.python.org/ftp/python/$PythonVersion/python-$PythonVersion-embeddable-amd64.zip"
    )
    $GetPipUrl = "https://bootstrap.pypa.io/get-pip.py"
    if (-not (Test-Path (Join-Path $PyDir "python.exe"))) {
        Log ("Downloading official Python " + $PythonVersion + " embeddable package")
        $downloaded = $false
        $lastDownloadError = $null
        foreach ($PythonUrl in $PythonUrls) {
            try {
                Remove-Item -Force $PyZip -ErrorAction SilentlyContinue
                Log ("Trying " + $PythonUrl)
                Invoke-WebRequest -Uri $PythonUrl -OutFile $PyZip -UseBasicParsing
                if (-not (Test-Path $PyZip) -or (Get-Item $PyZip).Length -lt 1000000) {
                    throw "Downloaded Python archive is missing or unexpectedly small"
                }
                $downloaded = $true
                break
            } catch {
                $lastDownloadError = $_.Exception.Message
                Log ("Python download candidate failed: " + $lastDownloadError)
            }
        }
        if (-not $downloaded) { throw ("All official Python download URLs failed. Last error: " + $lastDownloadError) }
        try {
            Expand-Archive -Path $PyZip -DestinationPath $PyDir -Force
        } catch {
            Remove-Item -Force $PyZip -ErrorAction SilentlyContinue
            throw ("Downloaded Python archive could not be extracted: " + $_.Exception.Message)
        }
    }

    $pthItem = Get-ChildItem -Path $PyDir -Filter "python*._pth" -File | Sort-Object Name | Select-Object -First 1
    if (-not $pthItem) { throw "Embedded Python _pth file was not found" }
    $pth = $pthItem.FullName
    $txt = Get-Content $pth -Raw
    $txt = $txt -replace "#import site", "import site"
    $pthLines = @($txt -split "`r?`n")
    if ($pthLines -notcontains "Lib\site-packages") { $txt = $txt.TrimEnd() + "`r`nLib\site-packages`r`n" }
    $pthLines = @($txt -split "`r?`n")
    if ($pthLines -notcontains "..\..") { $txt = $txt.TrimEnd() + "`r`n..\..`r`n" }
    Set-Content -Path $pth -Value $txt -Encoding ASCII

    $Python = Join-Path $PyDir "python.exe"
    $PythonW = Join-Path $PyDir "pythonw.exe"
    if (-not (Test-Path $GetPip)) { Invoke-WebRequest -Uri $GetPipUrl -OutFile $GetPip -UseBasicParsing }

    Run-Step "Install/update pip" $Python @($GetPip,"--no-warn-script-location") "01_pip"
    Run-Step "Install build tools" $Python @("-m","pip","install","--no-warn-script-location","--upgrade","pip","setuptools","wheel") "02_tools"

    $ProtoArchive = Join-Path $Runtime "protobuf3-to-dict-0.1.5.tar.gz"
    $ProtoExtract = Join-Path $Runtime "protobuf3_to_dict_src"
    $ProtoUrl = "https://files.pythonhosted.org/packages/source/p/protobuf3-to-dict/protobuf3-to-dict-0.1.5.tar.gz"
    if (-not (Test-Path $ProtoArchive)) { Invoke-WebRequest -Uri $ProtoUrl -OutFile $ProtoArchive -UseBasicParsing }
    $ProtoHash = (Get-FileHash -Path $ProtoArchive -Algorithm SHA256).Hash.ToLowerInvariant()
    if ($ProtoHash -ne "1e42c25b5afb5868e3a9b1962811077e492c17557f9c66f0fe40d821375d2b5a") { throw "protobuf3-to-dict SHA256 mismatch" }
    Remove-Item -Recurse -Force $ProtoExtract -ErrorAction SilentlyContinue
    New-Item -ItemType Directory -Force -Path $ProtoExtract | Out-Null
    & tar.exe -xf $ProtoArchive -C $ProtoExtract
    if ($LASTEXITCODE -ne 0) { throw "Failed to extract protobuf3-to-dict" }
    $ProtoModule = Get-ChildItem -Path $ProtoExtract -Recurse -Filter "protobuf_to_dict.py" | Select-Object -First 1
    if (-not $ProtoModule) { throw "protobuf_to_dict.py was not found" }
    $SitePackages = Join-Path $PyDir "Lib\site-packages"
    New-Item -ItemType Directory -Force -Path $SitePackages | Out-Null
    Copy-Item $ProtoModule.FullName (Join-Path $SitePackages "protobuf_to_dict.py") -Force

    $TransportWheel = Join-Path $Base "vendor\tiktoklive-6.6.6-py3-none-any.whl"
    if ((Get-FileHash $TransportWheel -Algorithm SHA256).Hash.ToLowerInvariant() -ne "d76b73f06f6fcd1a2e5a2e57b25df6c298098355c7fe082a2d7283e0b6a733e4") { throw "TikTokLive wheel SHA256 mismatch" }
    Run-Step "Install TikTokLive 6.6.6" $Python @("-m","pip","install","--no-warn-script-location","--no-deps",$TransportWheel) "03_tiktoklive"
    Run-Step "Install TikTokLive protocol dependencies" $Python @("-m","pip","install","--no-warn-script-location","--prefer-binary","httpx==0.28.1","pyee==13.0.1","ffmpy>=0.3.0","websockets_proxy==0.1.3","websockets==15.0.1","betterproto2==0.9.1","async-timeout>=4.0.3","mashumaro>=3.5","protobuf>=3.19.5","TikTokLiveProto==0.2.0","EulerApiSdk==0.1.0","six>=1.9") "04_protocol_deps"
    Run-Step "Install application dependencies" $Python @("-m","pip","install","--no-warn-script-location","--prefer-binary","openpyxl==3.1.5","psutil==7.0.0","tzdata==2026.2") "05_app_deps"
    Run-Step "Install lightweight native overlay renderer" $Python @("-m","pip","install","--no-warn-script-location","--prefer-binary","Pillow==11.3.0") "05a_overlay"

    $ModerationDepsReady = Run-OptionalStep "Install classic multilingual comment moderation" $Python @("-m","pip","install","--no-warn-script-location","--prefer-binary","glin-profanity==3.4.0","wiqaya==0.2.4","deep-translator==1.11.4") "05b_moderation"

    $PirateUrl = "https://files.pythonhosted.org/packages/9a/a6/7304f216c12f5d6d768a201ff7ab509c37e6eda1427b2465f51b99d67991/piratetok_live_py-0.2.0-py3-none-any.whl"
    $PirateSha256 = "518751c256a4f64f8da59b4cf5281b5abbb4c76d2421d74192c6557622a20b4e"
    if (-not (Test-Path $PirateWheel)) {
        Log "Downloading PirateTok live-py 0.2.0 (0BSD)"
        Invoke-WebRequest -Uri $PirateUrl -OutFile $PirateWheel -UseBasicParsing
    }
    if ((Get-FileHash $PirateWheel -Algorithm SHA256).Hash.ToLowerInvariant() -ne $PirateSha256) { throw "PirateTok wheel SHA256 mismatch" }
    Remove-Item -Recurse -Force $DirectSite -ErrorAction SilentlyContinue
    New-Item -ItemType Directory -Force -Path $DirectSite | Out-Null
    Run-Step "Install isolated PirateTok direct WSS source" $Python @("-m","pip","install","--no-warn-script-location","--prefer-binary","--ignore-installed","--target",$DirectSite,$PirateWheel) "06_piratetok"

    # Developer regressions run against the release before distribution.
    # A customer install only needs the offline runtime smoke check.
    Run-Step "Verify offline runtime and database" $Python @("self_check_v3.py") "07_v3_selfcheck"
    $NodeSourcesReady = $false # Optional observers can be prepared separately with PREPARE_NODE_SOURCES.ps1

    if (-not (Test-Path $PythonW)) { throw "Embedded Python does not contain pythonw.exe" }
    $buildInfo = [ordered]@{
        collector_version = $Version
        prepared_at = (Get-Date).ToString("o")
        python = (& $Python --version 2>&1 | Out-String).Trim()
        launch_mode = "portable-python-source"
        entrypoint = "gui.py"
        direct_source = "piratetok-live-py 0.2.0 (isolated, 0BSD)"
        comment_moderation = "flag-only; GLIN + Wiqaya + local rules; no-key translation supplement"
        moderation_dependencies_ready = [bool]$ModerationDepsReady
        all_channels = @("authenticated","anonymous","piratetok-live-py","piratetok-live-js","tiktok-live-connector-anonymous","tiktok-live-connector-authenticated","browser-dom","tikfinity")
        optional_node_sources_ready = [bool]$NodeSourcesReady
        removed_legacy_node_sources = $false
    }
    $buildInfo | ConvertTo-Json -Depth 10 | Set-Content (Join-Path $Base "BUILD_INFO.json") -Encoding UTF8
    Write-Host ""
    Write-Host ("v" + $Version + " runtime setup completed") -ForegroundColor Green
    exit 0
}
catch {
    $msg = $_ | Out-String
    $msg | Set-Content $ErrLog -Encoding UTF8
    Write-Host $msg -ForegroundColor Red
    Write-Host ("Error log: " + $ErrLog) -ForegroundColor Yellow
    exit 1
}
