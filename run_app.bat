@echo off
title Autonomous Job Hunter & Application Tracker
cd /d "%~dp0"

echo ====================================================================
echo   Starting Autonomous Job Hunter & Application Tracker Dashboard...
echo   Localhost Address: http://localhost:8080
echo ====================================================================

start /B python server.py 8080
timeout /t 2 /nobreak >nul
start http://localhost:8080
echo Server running at http://localhost:8080. Press Ctrl+C or close this window to stop.
pause

