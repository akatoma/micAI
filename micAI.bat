@echo off
cd /d "%~dp0"
title micAI
powershell -NoProfile -ExecutionPolicy Bypass -File "%~dp0scripts\open_micai.ps1"
if errorlevel 1 (
    echo.
    pause
)
