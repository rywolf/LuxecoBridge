# Sync Lights (LUXCEO Mood1 / Mood1 Pro) - one-shot install on a Windows PC.
# Run from the project folder (Dropbox copy or unzipped copy):
#   powershell -ExecutionPolicy Bypass -File .\install.ps1
# Optional: -ComfyNodes "D:\ComfyUI\custom_nodes"  copies the ComfyUI node pack there too.
# What it does: installs Python 3.12 (winget) if missing, pip-installs the WinRT Bluetooth packages,
# points SYNCLIGHTS_BRIDGE_DIR at this folder's bridge\dist, runs the library self-test,
# checks the Bluetooth adapter, and drops a "Sync Lights" shortcut on the Desktop.

param(
    [string]$ComfyNodes = ""
)

$ErrorActionPreference = "Stop"
$Root = Split-Path -Parent $MyInvocation.MyCommand.Path
$Py   = Join-Path $Root "python"
Write-Host "Project folder: $Root"

# ---------------------------------------------------------------- 1. Python 3.12
function Find-Python {
    $c = @(
        "$env:LOCALAPPDATA\Programs\Python\Python312\python.exe",
        "$env:LOCALAPPDATA\Programs\Python\Python313\python.exe",
        "$env:LOCALAPPDATA\Programs\Python\Python311\python.exe",
        "C:\Python312\python.exe", "C:\Python313\python.exe", "C:\Python311\python.exe"
    )
    foreach ($p in $c) { if (Test-Path $p) { return $p } }
    # a real python on PATH (not the Microsoft Store alias, which lives under WindowsApps)
    foreach ($cmd in @("python", "py")) {
        $g = Get-Command $cmd -ErrorAction SilentlyContinue
        if ($g -and $g.Source -notlike "*WindowsApps*") {
            if ($cmd -eq "py") { $s = & py -3 -c "import sys;print(sys.executable)" 2>$null; if ($s) { return $s.Trim() } }
            else { return $g.Source }
        }
    }
    return $null
}

$python = Find-Python
if (-not $python) {
    Write-Host "Python not found - installing Python 3.12 with winget (per-user)..."
    winget install --id Python.Python.3.12 --scope user --accept-package-agreements --accept-source-agreements --silent
    $python = Find-Python
    if (-not $python) { throw "Python install did not land where expected. Install python.org 3.12 (tick 'tcl/tk') and re-run." }
}
Write-Host "Python: $python"
& $python -c "import tkinter" 2>$null
if ($LASTEXITCODE -ne 0) { Write-Warning "tkinter missing - the GUI needs it. Re-run the Python installer with 'tcl/tk and IDLE' ticked." }

# ---------------------------------------------------------------- 2. Bluetooth packages
Write-Host "Installing WinRT Bluetooth packages..."
& $python -m pip install --quiet --upgrade pip
& $python -m pip install --quiet -r (Join-Path $Py "requirements.txt")

# ---------------------------------------------------------------- 3. Bridge location for the ComfyUI nodes
$bridgeDir = Join-Path $Root "bridge\dist"
if (Test-Path (Join-Path $bridgeDir "blebridge.exe")) {
    [Environment]::SetEnvironmentVariable("SYNCLIGHTS_BRIDGE_DIR", $bridgeDir, "User")
    [Environment]::SetEnvironmentVariable("SYNCLIGHTS_BRIDGE_EXE", (Join-Path $bridgeDir "blebridge.exe"), "User")
    $env:SYNCLIGHTS_BRIDGE_DIR = $bridgeDir
    Write-Host "SYNCLIGHTS_BRIDGE_DIR = $bridgeDir"
} else {
    Write-Warning "bridge\dist\blebridge.exe not found; the Python library will use WinRT only."
}

# ---------------------------------------------------------------- 4. Optional: ComfyUI node pack
if ($ComfyNodes) {
    $src = Join-Path $Root "comfyui\comfyui-synclights"
    $dst = Join-Path $ComfyNodes "comfyui-synclights"
    if (-not (Test-Path $ComfyNodes)) { throw "custom_nodes folder not found: $ComfyNodes" }
    Copy-Item $src $dst -Recurse -Force
    Write-Host "ComfyUI node pack copied to $dst (restart ComfyUI)."
    $wf = Join-Path $Root "comfyui\SyncLights demo.json"
    Write-Host "Demo workflow: $wf"
}

# ---------------------------------------------------------------- 5. Bluetooth adapter check
$bt = Get-PnpDevice -Class Bluetooth -Status OK -ErrorAction SilentlyContinue |
      Where-Object { $_.FriendlyName -match "Adapter|Radio|Bluetooth\(R\)|Wireless Bluetooth|Intel|Realtek|Qualcomm|MediaTek|TP-Link|ASUS|CSR" } |
      Select-Object -First 3 -ExpandProperty FriendlyName
if ($bt) { Write-Host "Bluetooth adapter: $($bt -join '; ')" }
else { Write-Warning "No Bluetooth adapter found. The lights are driven by BLE advertising; plug in a Bluetooth 5 USB dongle and re-run." }

# ---------------------------------------------------------------- 6. Self-test (packet builder + transport pick)
Write-Host "Running library self-test..."
& $python (Join-Path $Py "synlights.py") selftest
& $python -c "import sys; sys.path.insert(0, r'$Py'); import synlights; t = synlights.SyncLights(255, transport='auto'); print('Transport:', t.transport.name)"

# ---------------------------------------------------------------- 7. Desktop shortcut + launcher
$pyw = Join-Path (Split-Path $python) "pythonw.exe"
if (-not (Test-Path $pyw)) { $pyw = $python }
$bat = Join-Path $Root "Sync Lights.bat"
@"
@echo off
cd /d "%~dp0python"
start "" "$pyw" synlights_gui.py
"@ | Set-Content -Path $bat -Encoding ASCII

$desktop = [Environment]::GetFolderPath("Desktop")
$lnk = Join-Path $desktop "Sync Lights.lnk"
$ws = New-Object -ComObject WScript.Shell
$sc = $ws.CreateShortcut($lnk)
$sc.TargetPath = $pyw
$sc.Arguments = "`"$(Join-Path $Py 'synlights_gui.py')`""
$sc.WorkingDirectory = $Py
$sc.Description = "Sync Lights control (LUXCEO Mood1 / Mood1 Pro)"
$sc.Save()
Write-Host "Shortcut: $lnk"

Write-Host ""
Write-Host "Done. Start the control app from the Desktop shortcut, or:"
Write-Host "  `"$python`" `"$Py\synlights_gui.py`""
Write-Host "CLI example:  `"$python`" `"$Py\synlights.py`" --id 255 color red"
