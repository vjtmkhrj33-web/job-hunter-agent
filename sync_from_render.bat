@echo off
title Sync Backup from Render to Local Folder
cd /d "%~dp0"

echo ====================================================================
echo   Downloading latest backup from Render to local folder...
echo   Source: https://frustrated-job-hunter.onrender.com/api/backup/export
echo ====================================================================

powershell -NoProfile -Command "$zip = Join-Path $env:TEMP 'job-agent-render-backup.zip'; Invoke-WebRequest -Uri 'https://frustrated-job-hunter.onrender.com/api/backup/export' -OutFile $zip; Expand-Archive -Path $zip -DestinationPath '%~dp0' -Force; Remove-Item $zip -Force"

echo.
echo Backup extracted to %~dp0
pause
