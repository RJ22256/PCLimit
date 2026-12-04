@echo off
title PCLimit
:: Saving NVIDIA driver settings needs administrator rights - ask for them.
net session >nul 2>&1
if %errorlevel% neq 0 (
    powershell -NoProfile -Command "Start-Process -FilePath '%~f0' -Verb RunAs"
    exit /b
)
cd /d "%~dp0"
where py >nul 2>&1 && (py -3 pclimit.py %*) || (python pclimit.py %*)
pause
