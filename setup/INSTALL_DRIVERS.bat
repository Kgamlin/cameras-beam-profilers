@echo off
rem Double-click to install the camera / power-meter drivers this repo needs.
rem Does the work in install_drivers.ps1 (next to this file).
powershell -NoProfile -ExecutionPolicy Bypass -File "%~dp0install_drivers.ps1" %*
pause
