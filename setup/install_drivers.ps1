<#
Sets up this repo on a PC: the vendor drivers, then the Python packages in the project's own venv.

    Double-click setup\INSTALL_DRIVERS.bat, or:
    powershell -ExecutionPolicy Bypass -File setup\install_drivers.ps1 [-CheckOnly] [-InstallerDir <folder>]

The drivers are not pip packages and no package manager carries them, so for each missing one:
  1. if its installer .exe is in the installer folder (default: setup\installers), run it;
  2. otherwise open the vendor's download page, and wait while you download and run the installer.
Each vendor installer puts its DLLs where the code looks for them (the default install folder),
so accept the default install location.

Then it creates the project venv (<repo>\.venv) if there is none, and installs requirements.txt into
it. Nothing is installed into the global Python.

Keep the downloaded installers in setup\installers (git ignores them) or on a lab share with
-InstallerDir, and the next PC installs without any downloading.
#>
param(
    [switch]$CheckOnly,
    [string]$InstallerDir = (Join-Path $PSScriptRoot "installers")
)

$ErrorActionPreference = "Stop"
$RepoRoot = Split-Path $PSScriptRoot -Parent

# What each driver brings, where the code looks for it, and where to get it.
# Paths must match the DLL search lists in the code:
#   cinogy_uc480/_uc480_api.py, thorlabs_zelux/_tsi_api.py, thorlabs_power_meter/tlpm.py
$Drivers = @(
    @{
        Name      = "ThorCam (Thorlabs)"
        For       = "CinCam (uc480 driver) and Thorlabs Zelux (camera SDK)"
        Files     = @(
            "C:\Windows\System32\uc480_64.dll",
            "C:\Program Files\Thorlabs\Scientific Imaging\ThorCam\uc480_64.dll"
        )
        AlsoFiles = @(   # Zelux SDK: ThorCam or ThorImageCAM brings it
            "C:\Program Files\Thorlabs\Scientific Imaging\ThorCam\thorlabs_tsi_camera_sdk.dll",
            "C:\Program Files\Thorlabs\ThorImageCAM\Bin\thorlabs_tsi_camera_sdk.dll"
        )
        Installer = "*ThorCam*.exe"
        Url       = "https://www.thorlabs.com/software_pages/ViewSoftwarePage.cfm?Code=ThorCam"
        Note      = "Pick the 64-bit ThorCam installer."
    },
    @{
        Name      = "Vimba X SDK (Allied Vision)"
        For       = "Allied Vision Alvium / Mako cameras"
        Files     = @("C:\Program Files\Allied Vision\Vimba X\bin\VmbC.dll")
        Installer = "*Vimba*X*.exe"
        Url       = "https://www.alliedvision.com/en/products/software/vimba-x-sdk/"
        Note      = "The site asks for an email. Get Vimba X (not the old 'Vimba SDK'); include the USB/GigE driver component."
    },
    @{
        Name      = "Optical Power Monitor (Thorlabs)"
        For       = "Thorlabs power meters (TLPM driver)"
        Files     = @("C:\Program Files\IVI Foundation\VISA\Win64\Bin\TLPM_64.dll")
        Installer = "*Optical*Power*Monitor*.exe"
        Url       = "https://www.thorlabs.com/software_pages/ViewSoftwarePage.cfm?Code=OPM"
        Note      = "Installs TLPM_64.dll (and NI-VISA runtime if asked)."
    }
)

function Test-Driver($d) {
    $main = @($d.Files | Where-Object { Test-Path $_ }).Count -gt 0
    if (-not $d.AlsoFiles) { return $main }
    return $main -and (@($d.AlsoFiles | Where-Object { Test-Path $_ }).Count -gt 0)
}

function Read-YesNo($question) {
    $answer = Read-Host "$question [Y/n]"
    return ($answer -eq "" -or $answer -match "^[yYjJ]")
}

function Install-Driver($d) {
    $local = $null
    if (Test-Path $InstallerDir) {
        $local = Get-ChildItem $InstallerDir -Filter $d.Installer -File -ErrorAction SilentlyContinue |
                 Sort-Object LastWriteTime -Descending | Select-Object -First 1
    }
    if ($local) {
        Write-Host "  Running $($local.Name) - accept the default install folder." -ForegroundColor Cyan
        Start-Process -FilePath $local.FullName -Wait
    } else {
        Write-Host "  No installer matching '$($d.Installer)' in $InstallerDir." -ForegroundColor Yellow
        Write-Host "  Opening the download page. $($d.Note)"
        Write-Host "  Download and run the installer (default install folder), then come back here."
        Start-Process $d.Url
        Read-Host "  Press Enter when the installer has finished"
    }
}

Write-Host ""
Write-Host "cameras-beam-profilers setup" -ForegroundColor White
Write-Host "============================"
Write-Host "1. Checks the camera / power-meter drivers. For each missing one it asks before installing."
Write-Host "2. Sets up the Python packages in this project's own folder (.venv), after asking."
Write-Host "Nothing is installed without your OK. Close this window at any time to stop."

foreach ($d in $Drivers) {
    Write-Host ""
    Write-Host "$($d.Name)  -  for $($d.For)"
    if (Test-Driver $d) {
        Write-Host "  already installed" -ForegroundColor Green
        continue
    }
    Write-Host "  NOT installed" -ForegroundColor Red
    if ($CheckOnly) { continue }
    if (-not (Read-YesNo "  Install it now? (skip it if this PC never uses that device)")) { continue }
    Install-Driver $d
    if (Test-Driver $d) {
        Write-Host "  installed" -ForegroundColor Green
    } else {
        Write-Host "  still not found where the code looks: $($d.Files -join ', ')" -ForegroundColor Red
        Write-Host "  (was it installed to a non-default folder, or as 32-bit?)"
    }
}

# Python packages
Write-Host ""
Write-Host "Python packages (requirements.txt)"
# Always into the project's own venv (<repo>\.venv), never into the global Python.
$VenvDir = Join-Path $RepoRoot ".venv"
$venvPython = Join-Path $VenvDir "Scripts\python.exe"

function Find-BasePython {
    # A Python >= 3.11, 64-bit (the drivers are 64-bit): the py launcher first, then python on PATH
    $check = "import sys; ok = sys.version_info >= (3, 11) and sys.maxsize > 2**32; print(sys.executable if ok else '')"
    foreach ($cmd in @(@("py", "-3"), ,@("python"))) {
        if (-not (Get-Command $cmd[0] -ErrorAction SilentlyContinue)) { continue }
        $args_ = @($cmd | Select-Object -Skip 1) + @("-c", $check)
        try { $exe = (& $cmd[0] @args_ 2>$null | Select-Object -Last 1) } catch { $exe = $null }
        if ($exe) { return $exe.Trim() }
    }
    return $null
}

$haveVenv = Test-Path $venvPython
$base = $null
if ($haveVenv) {
    Write-Host "  project venv found: $VenvDir"
} else {
    Write-Host "  no project venv yet ($VenvDir)" -ForegroundColor Yellow
    $base = Find-BasePython
    if (-not $base) {
        Write-Host "  No 64-bit Python >= 3.11 found. Install one from python.org, then run this again." -ForegroundColor Red
    }
}

if (-not $CheckOnly -and ($haveVenv -or $base)) {
    # Say exactly what will happen, then ask
    Write-Host ""
    Write-Host "  This will:"
    if (-not $haveVenv) {
        Write-Host "    - create the folder $VenvDir, a private Python for this project (from $base)"
    }
    Write-Host "    - install the packages of requirements.txt into it: this repo (editable), numpy,"
    Write-Host "      matplotlib, scipy, vmbpy, pyqtgraph, PySide6 (a few hundred MB, from PyPI)"
    Write-Host "    Nothing is installed into the global Python. Delete .venv\ to undo it all."
    if (Read-YesNo "  Go ahead?") {
        if (-not $haveVenv) {
            Write-Host "  creating the venv..."
            & $base -m venv $VenvDir
        }
        if (Test-Path $venvPython) {
            Write-Host "  installing packages..."
            Push-Location $RepoRoot
            try {
                & $venvPython -m pip install --upgrade pip --quiet
                & $venvPython -m pip install -r requirements.txt
                if ($LASTEXITCODE -eq 0) { Write-Host "  packages installed" -ForegroundColor Green }
                else { Write-Host "  pip failed (exit code $LASTEXITCODE), see above" -ForegroundColor Red }
            } finally { Pop-Location }
        } else {
            Write-Host "  creating the venv failed, see above" -ForegroundColor Red
        }
    } else {
        Write-Host "  skipped. To do it yourself, see 'Setting up a virtual environment' in README.md"
    }
}

Write-Host ""
Write-Host "Summary" -ForegroundColor White
foreach ($d in $Drivers) {
    $ok = Test-Driver $d
    $mark = if ($ok) { "OK     " } else { "MISSING" }
    $color = if ($ok) { "Green" } else { "Red" }
    Write-Host "  $mark $($d.Name)" -ForegroundColor $color
}
Write-Host ""
Write-Host "Open a NEW terminal (installers set environment variables), then run e.g.:"
Write-Host "  .\.venv\Scripts\python.exe examples\launcher.py"
Write-Host "Close ThorCam / RayCi / VimbaXViewer before using a camera from Python."
