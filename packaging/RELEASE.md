# Agent Desk Windows Release & Packaging Guide

This guide covers building, installing, upgrading, uninstalling, and verifying Windows releases of Agent Desk.

## 1. Prerequisites

| Tool | Required for | Notes |
|---|---|---|
| Node.js 20+ & npm | Building the React frontend (`web/dist`) | Skipped only when passing `-SkipFrontend` |
| PowerShell 5.1+ / 7+ | Running `packaging/build_windows.ps1` | Built into Windows |
| NSIS (`makensis`) | Compiling `AgentDesk-<version>-Setup.exe` | Optional; install with `winget install NSIS.NSIS` |
| Rust + MSVC + Windows SDK + WebView2 | Rebuilding `web/AgentDesk.exe` or Tauri native bundles | Needed only when changing `web/src-tauri` |

## 2. Building Windows Packages

### Standard Release (uses system Python 3.10+ on target machines)

```powershell
.\packaging\build_windows.ps1 -Version 0.2.0
```

### Self-Contained Release (bundles Windows embeddable Python)

Use `-BundleEmbeddedPython` to produce builds that run on clean Windows machines without preinstalled Python:

```powershell
.\packaging\build_windows.ps1 -Version 0.2.0 -BundleEmbeddedPython -PythonVersion 3.12.8
```

This downloads `python-<PythonVersion>-embed-amd64.zip` from `python.org`, extracts it into `stage/AgentDesk/python/`, uncomments `import site` in `python*._pth`, and generates launchers that prefer the bundled runtime before falling back to system Python.

### Common Build Flags

- `-Version <semver>`: Release version used in artifact filenames and Windows Add/Remove Programs (default: `0.2.0`).
- `-OutDir <dir>`: Output directory (default: `release`).
- `-SkipFrontend`: Reuse an existing `web/dist/` build without invoking `npm`.
- `-BundleEmbeddedPython`: Bundle official Windows embeddable Python into the package.
- `-PythonVersion <ver>`: Embeddable Python version to download (default: `3.12.8`).

### Rebuilding the Tauri Shell (`web/AgentDesk.exe`)

If `web/src-tauri` changed, rebuild the native shell before running `build_windows.ps1`:

```powershell
Push-Location web
cargo build --release --locked --manifest-path src-tauri/Cargo.toml
Copy-Item src-tauri\target\release\agent-desk.exe AgentDesk.exe -Force
Pop-Location
```

`web/src-tauri/tauri.conf.json` also enables Tauri v2 `nsis` and `msi` bundle targets (`currentUser`, `SimpChinese` + `English`) if you package directly via `tauri build`.

### Build Outputs

All artifacts are written under `<OutDir>` (default `release/`):

- `AgentDesk-<version>-win64-portable.zip`: Extract anywhere and run `Start Agent Desk React.cmd`.
- `AgentDesk-<version>-Setup.exe`: Per-user NSIS installer (created automatically when `makensis` is available).
- `stage/AgentDesk/`: Clean staged runtime tree (excludes `test_*.py`, `live_smoke*.py`, `node_modules`, `__pycache__`, and `.git`).

## 3. Installing

### Interactive Installer

1. Run `AgentDesk-<version>-Setup.exe`.
2. Choose language (Simplified Chinese or English) and optional Desktop shortcut.
3. Installs per-user to `%LOCALAPPDATA%\Programs\AgentDesk` (no Administrator UAC required).
4. Creates Start Menu shortcuts under **Agent Desk** and registers in Windows **Apps & Features** (`HKCU\Software\Microsoft\Windows\CurrentVersion\Uninstall\AgentDesk`).

### Silent Install

```powershell
.\AgentDesk-0.2.0-Setup.exe /S
```

### Portable ZIP

Extract `AgentDesk-<version>-win64-portable.zip` to a writable folder and launch `Start Agent Desk React.cmd` (or `web\AgentDesk.exe` if system Python is installed).

## 4. Installing the DeepSeek Harness Desktop Bridge

To connect Agent Desk to a running DeepSeek Harness Desktop instance, run the bundled helper script from the installed directory (or `packaging/` in the repo):

```powershell
powershell -ExecutionPolicy Bypass -File "$env:LOCALAPPDATA\Programs\AgentDesk\install_dsh_bridge.ps1"
```

Useful options:

- `-CheckOnly`: Verify DSH installation, profile registration, and `%LOCALAPPDATA%\AgentDesk\bridge.json` without making changes.
- `-Uninstall`: Cleanly remove `@local/agent-desk-bridge` from the DSH desktop profile.
- `-BridgeDir <path>`: Explicitly specify the `dsh-bridge` folder.

After running the script, restart DeepSeek Harness Desktop and verify Agent Desk shows **DSH Desktop 已连接**.

## 5. Upgrading

1. Close any running Agent Desk window so `web\AgentDesk.exe` and Python backend processes are not locked.
2. Run the newer `AgentDesk-<new-version>-Setup.exe`.
3. The installer detects the existing installation directory, replaces runtime files cleanly, and updates the version in Windows Add/Remove Programs.
4. User data in `%LOCALAPPDATA%\AgentDesk` (`rooms.sqlite`, settings, and `bridge.json`) is preserved untouched.

## 6. Uninstalling

- Open **Windows Settings -> Apps -> Installed apps -> Agent Desk -> Uninstall**, or run:

```powershell
& "$env:LOCALAPPDATA\Programs\AgentDesk\Uninstall.exe"
```

- For unattended removal:

```powershell
& "$env:LOCALAPPDATA\Programs\AgentDesk\Uninstall.exe" /S
```

Uninstalling removes program files, shortcuts, and registry entries while **preserving user data** in `%LOCALAPPDATA%\AgentDesk`. Delete `%LOCALAPPDATA%\AgentDesk` manually only if you want to wipe all local history and settings.

## 7. Clean Windows VM Verification Checklist

Before publishing a release, validate on a clean Windows 10/11 VM (no Python, no Node.js, standard non-admin user):

1. **Install (`-BundleEmbeddedPython` build)**
   - Run `AgentDesk-<version>-Setup.exe` without admin elevation.
   - Confirm files land in `%LOCALAPPDATA%\Programs\AgentDesk` with no `test_*.py`, `live_smoke*.py`, `node_modules`, or `__pycache__`.
   - Confirm Start Menu shortcut, Desktop shortcut, and Add/Remove Programs entry (name, version, icon, size).
2. **First Launch & Persistence**
   - Launch from Start Menu shortcut; confirm React UI opens in the native WebView2 window with zero console error.
   - Create a room / note, close the app, relaunch, and verify data persists in `%LOCALAPPDATA%\AgentDesk\rooms.sqlite`.
3. **Portable ZIP**
   - Extract `AgentDesk-<version>-win64-portable.zip` into a separate folder and launch `Start Agent Desk React.cmd`.
4. **DSH Bridge Helper**
   - Run `install_dsh_bridge.ps1 -CheckOnly` and verify clear guidance when DSH is absent, and clean registration + `bridge.json` discovery when DSH is present.
5. **In-Place Upgrade**
   - Close Agent Desk, run a higher-version installer over the existing install, confirm updated version in Add/Remove Programs and intact room history.
6. **Uninstall**
   - Run uninstaller from Apps & Features; confirm `%LOCALAPPDATA%\Programs\AgentDesk`, shortcuts, and HKCU uninstall key are removed while `%LOCALAPPDATA%\AgentDesk` remains intact.
