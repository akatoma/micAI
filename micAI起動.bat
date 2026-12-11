@echo off
cd /d "%~dp0"
title micAI
where py >nul 2>&1
if %errorlevel%==0 (set "PY=py -3") else (set "PY=python")
%PY% start.py
if errorlevel 1 (
    echo.
    echo micAI を起動できませんでした。上のメッセージを確認してください。
    pause
)
