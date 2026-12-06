[CmdletBinding()]
param(
    [string]$BridgeDir,
    [string]$DshProfileDir = (Join-Path $env:USERPROFILE ".dsh\profiles\desktop"),
    [switch]$CheckOnly,
    [switch]$Uninstall
)

Set-StrictMode -Version Latest
$ErrorActionPreference = "Stop"

$PackageName = "@local/agent-desk-bridge"
$BridgeStatePath = Join-Path $env:LOCALAPPDATA "AgentDesk\bridge.json"
$Utf8NoBom = New-Object System.Text.UTF8Encoding($false)

function Resolve-BridgeDirectory {
    param([string]$ExplicitPath)

    $candidates = @()
    if ($ExplicitPath) {
        $candidates += $ExplicitPath
    } else {
        $candidates += (Join-Path $PSScriptRoot "dsh-bridge")
        $parentDir = Split-Path -Path $PSScriptRoot -Parent
        if ($parentDir) {
            $candidates += (Join-Path $parentDir "dsh-bridge")
        }
        if ($env:LOCALAPPDATA) {
            $candidates += (Join-Path $env:LOCALAPPDATA "Programs\AgentDesk\dsh-bridge")
        }
    }

    foreach ($candidate in $candidates) {
        if ($candidate -and
            (Test-Path (Join-Path $candidate "package.json")) -and
            (Test-Path (Join-Path $candidate "index.js"))) {
            return (Resolve-Path $candidate).Path
        }
    }
    return $null
}

function Find-DshExecutable {
    $candidates = @()
    if ($env:AGENT_DESK_DSH) {
        $candidates += $env:AGENT_DESK_DSH
    }
    if ($env:LOCALAPPDATA) {
        $candidates += (Join-Path $env:LOCALAPPDATA "Programs\DeepSeek Harness\DeepSeek Harness.exe")
    }
    if ($env:USERPROFILE) {
        $candidates += (Join-Path $env:USERPROFILE "deepseek\DeepSeek Harness.exe")
    }
    foreach ($candidate in $candidates) {
        if ($candidate -and (Test-Path $candidate)) {
            return (Resolve-Path $candidate).Path
        }
    }
    return $null
}

function Remove-LinkSafely {
    param([Parameter(Mandatory)][string]$Path)

    if (-not (Test-Path -LiteralPath $Path)) {
        return
    }
    $item = Get-Item -LiteralPath $Path -Force
    if ($item.Attributes -band [System.IO.FileAttributes]::ReparsePoint) {
        [System.IO.Directory]::Delete($Path, $false)
    } else {
        Remove-Item -LiteralPath $Path -Recurse -Force
    }
}

function Write-JsonNoBom {
    param(
        [Parameter(Mandatory)][string]$Path,
        [Parameter(Mandatory)]$Data
    )
    $json = ($Data | ConvertTo-Json -Depth 12) + "`n"
    [System.IO.File]::WriteAllText($Path, $json, $Utf8NoBom)
}

$resolvedBridge = Resolve-BridgeDirectory -ExplicitPath $BridgeDir
$dshExe = Find-DshExecutable
$profilePkgPath = Join-Path $DshProfileDir "package.json"
$linkPath = Join-Path $DshProfileDir "node_modules\@local\agent-desk-bridge"

Write-Host "Agent Desk - DeepSeek Harness Bridge Setup" -ForegroundColor Cyan
Write-Host "------------------------------------------"
Write-Host ("Bridge directory : {0}" -f ($(if ($resolvedBridge) { $resolvedBridge } else { "(not found)" })))
Write-Host ("DSH executable   : {0}" -f ($(if ($dshExe) { $dshExe } else { "(not detected)" })))
Write-Host ("DSH profile      : {0}" -f $DshProfileDir)
Write-Host ("Discovery file   : {0} ({1})" -f $BridgeStatePath, ($(if (Test-Path $BridgeStatePath) { "present" } else { "not created yet" })))
Write-Host ""

if (-not $Uninstall -and -not $resolvedBridge) {
    Write-Error "Could not locate dsh-bridge next to Agent Desk. Pass -BridgeDir <path-to-dsh-bridge> explicitly."
    exit 1
}

if (-not (Test-Path $profilePkgPath)) {
    Write-Warning "DeepSeek Harness Desktop profile was not found at '$profilePkgPath'."
    if (-not $dshExe) {
        Write-Host "DeepSeek Harness Desktop does not appear to be installed on this machine."
        Write-Host ""
        Write-Host "Next steps:"
        Write-Host "  1. Install DeepSeek Harness Desktop."
        Write-Host "  2. Launch DeepSeek Harness Desktop once to initialize %USERPROFILE%\.dsh\profiles\desktop."
        Write-Host "  3. Re-run this script, or add the plugin manually in DSH Plugin Manager:"
        if ($resolvedBridge) {
            Write-Host "     Add local directory -> $resolvedBridge"
        }
    } else {
        Write-Host "DeepSeek Harness is installed at '$dshExe', but the desktop profile has not been initialized yet."
        Write-Host ""
        Write-Host "Next steps:"
        Write-Host "  1. Launch DeepSeek Harness Desktop once."
        Write-Host "  2. Re-run this script to register the bridge into the desktop profile."
    }
    exit $(if ($CheckOnly) { 0 } else { 2 })
}

$pkg = Get-Content -LiteralPath $profilePkgPath -Raw -Encoding UTF8 | ConvertFrom-Json

if ($CheckOnly) {
    $hasBundle = $false
    if ($pkg.PSObject.Properties["dsh"] -and $pkg.dsh.PSObject.Properties["profile"] -and $pkg.dsh.profile.PSObject.Properties["bundles"]) {
        $hasBundle = ($pkg.dsh.profile.bundles -contains $PackageName)
    }
    $depValue = $null
    if ($pkg.PSObject.Properties["dependencies"] -and $pkg.dependencies.PSObject.Properties[$PackageName]) {
        $depValue = $pkg.dependencies.$PackageName
    }
    Write-Host ("Registered bundle: {0}" -f $hasBundle)
    Write-Host ("Dependency entry : {0}" -f ($(if ($depValue) { $depValue } else { "(none)" })))
    Write-Host ("Linked module    : {0}" -f (Test-Path -LiteralPath $linkPath))
    exit 0
}

$backupPath = "$profilePkgPath.agentdesk.bak"
Copy-Item -LiteralPath $profilePkgPath -Destination $backupPath -Force

if ($Uninstall) {
    if ($pkg.PSObject.Properties["dsh"] -and $pkg.dsh.PSObject.Properties["profile"] -and $pkg.dsh.profile.PSObject.Properties["bundles"]) {
        $pkg.dsh.profile.bundles = @($pkg.dsh.profile.bundles | Where-Object { $_ -ne $PackageName })
    }
    if ($pkg.PSObject.Properties["dependencies"] -and $pkg.dependencies.PSObject.Properties[$PackageName]) {
        $pkg.dependencies.PSObject.Properties.Remove($PackageName)
    }
    Write-JsonNoBom -Path $profilePkgPath -Data $pkg
    Remove-LinkSafely -Path $linkPath

    Write-Host "Removed $PackageName from DeepSeek Harness Desktop profile." -ForegroundColor Green
    Write-Host "Backup saved at: $backupPath"
    Write-Host "Restart DeepSeek Harness Desktop to apply changes."
    exit 0
}

# Ensure dsh.profile.bundles includes @local/agent-desk-bridge
if (-not $pkg.PSObject.Properties["dsh"] -or $null -eq $pkg.dsh) {
    $pkg | Add-Member -NotePropertyName "dsh" -NotePropertyValue ([PSCustomObject]@{}) -Force
}
if (-not $pkg.dsh.PSObject.Properties["profile"] -or $null -eq $pkg.dsh.profile) {
    $pkg.dsh | Add-Member -NotePropertyName "profile" -NotePropertyValue ([PSCustomObject]@{}) -Force
}
if (-not $pkg.dsh.profile.PSObject.Properties["bundles"] -or $null -eq $pkg.dsh.profile.bundles) {
    $pkg.dsh.profile | Add-Member -NotePropertyName "bundles" -NotePropertyValue @() -Force
}
$bundles = @($pkg.dsh.profile.bundles)
if ($bundles -notcontains $PackageName) {
    $bundles += $PackageName
    $pkg.dsh.profile.bundles = $bundles
}

# Ensure dependencies links to the resolved dsh-bridge directory
if (-not $pkg.PSObject.Properties["dependencies"] -or $null -eq $pkg.dependencies) {
    $pkg | Add-Member -NotePropertyName "dependencies" -NotePropertyValue ([PSCustomObject]@{}) -Force
}
$linkTargetUrl = "link:" + ($resolvedBridge -replace "\\", "/")
$pkg.dependencies | Add-Member -NotePropertyName $PackageName -NotePropertyValue $linkTargetUrl -Force

Write-JsonNoBom -Path $profilePkgPath -Data $pkg

# Create/refresh junction inside desktop profile node_modules\@local
$localScopeDir = Join-Path $DshProfileDir "node_modules\@local"
New-Item -ItemType Directory -Path $localScopeDir -Force | Out-Null
Remove-LinkSafely -Path $linkPath
New-Item -ItemType Junction -Path $linkPath -Target $resolvedBridge | Out-Null

Write-Host "Installed $PackageName into DeepSeek Harness Desktop profile." -ForegroundColor Green
Write-Host "  Profile package.json : $profilePkgPath (backup: $backupPath)"
Write-Host "  Linked directory     : $linkPath -> $resolvedBridge"
Write-Host ""

$dshRunning = Get-Process -Name "DeepSeek Harness" -ErrorAction SilentlyContinue
Write-Host "Next steps:"
if ($dshRunning) {
    Write-Host "  1. Restart DeepSeek Harness Desktop so the host loads the updated bridge."
} else {
    Write-Host "  1. Start DeepSeek Harness Desktop."
}
Write-Host "  2. Confirm that '$BridgeStatePath' is created after DSH finishes starting."
Write-Host "  3. Launch Agent Desk and verify the sidebar reports 'DSH Desktop 已连接'."
Write-Host "  4. Alternative manual setup: in DSH Plugin Manager, add local directory '$resolvedBridge'."
