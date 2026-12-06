[CmdletBinding()]
param(
    [string]$Version = "0.2.0",
    [string]$OutDir = "release",
    [switch]$SkipFrontend,
    [switch]$BundleEmbeddedPython,
    [string]$PythonVersion = "3.12.8"
)

Set-StrictMode -Version Latest
$ErrorActionPreference = "Stop"

$RepoRoot = (Resolve-Path (Join-Path $PSScriptRoot "..")).Path
$OutPath = if ([System.IO.Path]::IsPathRooted($OutDir)) {
    $OutDir
} else {
    Join-Path $RepoRoot $OutDir
}

$StageRoot = Join-Path $OutPath "stage"
$StageDir = Join-Path $StageRoot "AgentDesk"
$WebDir = Join-Path $RepoRoot "web"
$WebDist = Join-Path $WebDir "dist"
$IconFile = Join-Path $WebDir "src-tauri\icons\icon.ico"
$NsiScript = Join-Path $PSScriptRoot "agent_desk.nsi"
$Utf8NoBom = New-Object System.Text.UTF8Encoding($false)

function Write-Step {
    param([string]$Message)
    Write-Host ""
    Write-Host "==> $Message" -ForegroundColor Cyan
}

function Copy-FilteredDirectory {
    param(
        [Parameter(Mandatory)][string]$Source,
        [Parameter(Mandatory)][string]$Destination,
        [string[]]$ExcludeDirs = @("node_modules", "__pycache__", ".git"),
        [string[]]$ExcludeExtensions = @(".pyc", ".pyo")
    )

    New-Item -ItemType Directory -Path $Destination -Force | Out-Null
    foreach ($entry in Get-ChildItem -Path $Source -Force) {
        if ($entry.PSIsContainer) {
            if ($ExcludeDirs -contains $entry.Name) {
                continue
            }
            $childDest = Join-Path $Destination $entry.Name
            Copy-FilteredDirectory -Source $entry.FullName -Destination $childDest `
                -ExcludeDirs $ExcludeDirs -ExcludeExtensions $ExcludeExtensions
        } else {
            if ($ExcludeExtensions -contains $entry.Extension.ToLowerInvariant()) {
                continue
            }
            Copy-Item -Path $entry.FullName -Destination (Join-Path $Destination $entry.Name) -Force
        }
    }
}

function Find-Makensis {
    $cmd = Get-Command makensis -ErrorAction SilentlyContinue
    if ($cmd) {
        return $cmd.Source
    }
    $candidates = @(
        (Join-Path ${env:ProgramFiles(x86)} "NSIS\makensis.exe"),
        (Join-Path $env:ProgramFiles "NSIS\makensis.exe")
    )
    foreach ($candidate in $candidates) {
        if ($candidate -and (Test-Path $candidate)) {
            return $candidate
        }
    }
    return $null
}

# 1. Build React frontend
if (-not $SkipFrontend) {
    Write-Step "Building React frontend in web/"
    $npmCmd = Get-Command npm -ErrorAction SilentlyContinue
    if (-not $npmCmd) {
        throw "npm was not found on PATH. Install Node.js or pass -SkipFrontend if web/dist is already built."
    }

    Push-Location $WebDir
    try {
        if (-not (Test-Path (Join-Path $WebDir "node_modules"))) {
            Write-Host "Installing web dependencies via npm ci..."
            & npm ci
            if ($LASTEXITCODE -ne 0) {
                throw "npm ci failed with exit code $LASTEXITCODE."
            }
        }
        Write-Host "Running npm run build..."
        & npm run build
        if ($LASTEXITCODE -ne 0) {
            throw "npm run build failed with exit code $LASTEXITCODE."
        }
    } finally {
        Pop-Location
    }
} else {
    Write-Step "Skipping React frontend build (-SkipFrontend)"
}

if (-not (Test-Path (Join-Path $WebDist "index.html"))) {
    throw "Frontend build output missing at '$WebDist'. Run without -SkipFrontend first."
}

# 2. Stage clean runtime files
Write-Step "Staging runtime files into $StageDir"
New-Item -ItemType Directory -Path $OutPath -Force | Out-Null
if (Test-Path $StageDir) {
    Remove-Item -Path $StageDir -Recurse -Force
}
New-Item -ItemType Directory -Path $StageDir -Force | Out-Null

$runtimeScripts = Get-ChildItem -Path $RepoRoot -File | Where-Object {
    ($_.Extension -in @(".py", ".pyw")) -and
    ($_.Name -notlike "test_*.py") -and
    ($_.Name -notlike "live_smoke*.py")
}
foreach ($scriptFile in $runtimeScripts) {
    Copy-Item -Path $scriptFile.FullName -Destination (Join-Path $StageDir $scriptFile.Name) -Force
}

foreach ($launcherName in @("Start Agent Desk React.cmd", "Start Agent Desk.cmd")) {
    $launcherSrc = Join-Path $RepoRoot $launcherName
    if (Test-Path $launcherSrc) {
        Copy-Item -Path $launcherSrc -Destination (Join-Path $StageDir $launcherName) -Force
    }
}

$dshBridgeSrc = Join-Path $RepoRoot "dsh-bridge"
if (Test-Path $dshBridgeSrc) {
    Copy-FilteredDirectory -Source $dshBridgeSrc -Destination (Join-Path $StageDir "dsh-bridge")
}

Copy-FilteredDirectory -Source $WebDist -Destination (Join-Path $StageDir "web\dist")

$nativeExe = Join-Path $WebDir "AgentDesk.exe"
if (Test-Path $nativeExe) {
    Copy-Item -Path $nativeExe -Destination (Join-Path $StageDir "web\AgentDesk.exe") -Force
} else {
    Write-Warning "web/AgentDesk.exe was not found; the packaged app will fall back to Edge app mode."
}

$dshHelper = Join-Path $PSScriptRoot "install_dsh_bridge.ps1"
if (Test-Path $dshHelper) {
    Copy-Item -Path $dshHelper -Destination (Join-Path $StageDir "install_dsh_bridge.ps1") -Force
}

# 3. Optionally bundle official Windows embeddable Python
if ($BundleEmbeddedPython) {
    Write-Step "Bundling Windows embeddable Python $PythonVersion"
    [Net.ServicePointManager]::SecurityProtocol = [Net.ServicePointManager]::SecurityProtocol -bor [Net.SecurityProtocolType]::Tls12

    $cacheDir = Join-Path $OutPath ".cache"
    New-Item -ItemType Directory -Path $cacheDir -Force | Out-Null
    $pyZipName = "python-$PythonVersion-embed-amd64.zip"
    $pyZipPath = Join-Path $cacheDir $pyZipName
    $pyUrl = "https://www.python.org/ftp/python/$PythonVersion/$pyZipName"

    if (-not (Test-Path $pyZipPath) -or ((Get-Item $pyZipPath).Length -eq 0)) {
        Write-Host "Downloading $pyUrl ..."
        Invoke-WebRequest -Uri $pyUrl -OutFile $pyZipPath -UseBasicParsing
    } else {
        Write-Host "Using cached embeddable package: $pyZipPath"
    }

    $pyStageDir = Join-Path $StageDir "python"
    if (Test-Path $pyStageDir) {
        Remove-Item -Path $pyStageDir -Recurse -Force
    }
    Expand-Archive -Path $pyZipPath -DestinationPath $pyStageDir -Force

    $pthFiles = Get-ChildItem -Path $pyStageDir -Filter "python*._pth" -File
    if (-not $pthFiles) {
        throw "No python*._pth file found in '$pyStageDir'."
    }
    foreach ($pth in $pthFiles) {
        $lines = [System.IO.File]::ReadAllLines($pth.FullName)
        $updated = New-Object System.Collections.Generic.List[string]
        $hasSite = $false
        $hasParent = $false
        foreach ($line in $lines) {
            if ($line -match '^\s*#\s*import\s+site\s*$') {
                $updated.Add("import site")
                $hasSite = $true
            } elseif ($line -match '^\s*import\s+site\s*$') {
                $updated.Add("import site")
                $hasSite = $true
            } else {
                if ($line.Trim() -eq "..") {
                    $hasParent = $true
                }
                $updated.Add($line)
            }
        }
        if (-not $hasParent) {
            $updated.Insert(0, "..")
        }
        if (-not $hasSite) {
            $updated.Add("import site")
        }
        $content = ($updated -join "`r`n") + "`r`n"
        [System.IO.File]::WriteAllText($pth.FullName, $content, $Utf8NoBom)
        Write-Host "Enabled import site in $($pth.Name)"
    }

    $classicLauncher = @(
        "@echo off",
        "setlocal",
        'cd /d "%~dp0"',
        'if exist "%~dp0python\pythonw.exe" (',
        '  start "" "%~dp0python\pythonw.exe" -B "%~dp0desktop.pyw" %*',
        "  exit /b",
        ")",
        'if exist "%~dp0python\python.exe" (',
        '  "%~dp0python\python.exe" -B "%~dp0desktop.pyw" %*',
        "  exit /b",
        ")",
        "where pythonw.exe >nul 2>nul",
        "if not errorlevel 1 (",
        '  start "" pythonw.exe -B "%~dp0desktop.pyw" %*',
        "  exit /b",
        ")",
        "where python.exe >nul 2>nul",
        "if not errorlevel 1 (",
        '  python.exe -B "%~dp0desktop.pyw" %*',
        "  exit /b",
        ")",
        "echo Python 3 with Tk is required.",
        "pause"
    ) -join "`r`n"
    [System.IO.File]::WriteAllText((Join-Path $StageDir "Start Agent Desk.cmd"), $classicLauncher + "`r`n", $Utf8NoBom)

    $reactLauncher = @(
        "@echo off",
        "setlocal",
        'set "ROOT=%~dp0"',
        'if "%ROOT:~-1%"=="\" set "ROOT=%ROOT:~0,-1%"',
        'cd /d "%ROOT%"',
        'if exist "%ROOT%\python\python.exe" if exist "%ROOT%\web\AgentDesk.exe" (',
        '  set "AGENT_DESK_INSTALL=%ROOT%"',
        '  set "AGENT_DESK_PYTHON=%ROOT%\python\python.exe"',
        '  start "" "%ROOT%\web\AgentDesk.exe" %*',
        "  exit /b",
        ")",
        'if exist "%ROOT%\python\pythonw.exe" (',
        '  start "" "%ROOT%\python\pythonw.exe" -B "%ROOT%\web_launcher.pyw" %*',
        "  exit /b",
        ")",
        'if exist "%ROOT%\python\python.exe" (',
        '  "%ROOT%\python\python.exe" -B "%ROOT%\web_launcher.pyw" %*',
        "  exit /b",
        ")",
        "where pythonw.exe >nul 2>nul",
        "if not errorlevel 1 (",
        '  start "" pythonw.exe -B "%ROOT%\web_launcher.pyw" %*',
        "  exit /b",
        ")",
        "where python.exe >nul 2>nul",
        "if not errorlevel 1 (",
        '  python.exe -B "%ROOT%\web_launcher.pyw" %*',
        "  exit /b",
        ")",
        "echo Python 3 is required to run Agent Desk.",
        "pause"
    ) -join "`r`n"
    [System.IO.File]::WriteAllText((Join-Path $StageDir "Start Agent Desk React.cmd"), $reactLauncher + "`r`n", $Utf8NoBom)
}

# 4. Create portable ZIP archive
$ZipPath = Join-Path $OutPath "AgentDesk-$Version-win64-portable.zip"
Write-Step "Creating portable archive: $ZipPath"
if (Test-Path $ZipPath) {
    Remove-Item -Path $ZipPath -Force
}
Compress-Archive -Path $StageDir -DestinationPath $ZipPath -CompressionLevel Optimal -Force
$zipHash = (Get-FileHash -Path $ZipPath -Algorithm SHA256).Hash
$zipSizeMB = [Math]::Round(((Get-Item $ZipPath).Length / 1MB), 2)
Write-Host "Portable ZIP ready: $ZipPath ($zipSizeMB MB)"
Write-Host "SHA256: $zipHash"

# 5. Build NSIS installer if makensis is available
$InstallerPath = Join-Path $OutPath "AgentDesk-$Version-Setup.exe"
$makensis = Find-Makensis
if ($makensis) {
    Write-Step "Building NSIS installer: $InstallerPath"
    $nsisArgs = @(
        "/V2",
        "/DVERSION=$Version",
        "/DSTAGE_DIR=$StageDir",
        "/DOUT_FILE=$InstallerPath"
    )
    if (Test-Path $IconFile) {
        $nsisArgs += "/DICON_FILE=$IconFile"
    }
    $nsisArgs += $NsiScript

    & $makensis @nsisArgs
    if ($LASTEXITCODE -ne 0) {
        throw "makensis failed with exit code $LASTEXITCODE."
    }

    $exeHash = (Get-FileHash -Path $InstallerPath -Algorithm SHA256).Hash
    $exeSizeMB = [Math]::Round(((Get-Item $InstallerPath).Length / 1MB), 2)
    Write-Host "Installer ready: $InstallerPath ($exeSizeMB MB)"
    Write-Host "SHA256: $exeHash"
} else {
    Write-Step "NSIS (makensis) not found; skipped Setup.exe compilation"
    Write-Host "To build the Windows installer:"
    Write-Host "  1. Install NSIS (e.g. winget install NSIS.NSIS)"
    Write-Host "  2. Run:"
    Write-Host "     makensis /DVERSION=$Version /DSTAGE_DIR=`"$StageDir`" /DOUT_FILE=`"$InstallerPath`" /DICON_FILE=`"$IconFile`" `"$NsiScript`""
}

Write-Host ""
Write-Host "Packaging completed successfully." -ForegroundColor Green
