@echo off
cd /d "%~dp0"
powershell.exe -NoProfile -ExecutionPolicy Bypass -File tools\shop_watchdog.ps1 -StopMonitoring
