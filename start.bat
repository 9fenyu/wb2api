@echo off
setlocal
cd /d "%~dp0"
chcp 65001 >nul
set "PY=python"
py -3 --version >nul 2>nul && set "PY=py -3"
%PY% -u main.py %*
if errorlevel 1 pause
