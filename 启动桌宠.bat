@echo off
setlocal
cd /d "%~dp0electron"
start "" "%~dp0electron\node_modules\electron\dist\electron.exe" .
endlocal
