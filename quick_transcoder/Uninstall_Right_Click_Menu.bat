@echo off
cd /d "%~dp0"
python.exe -m app.shell_integration --uninstall
echo.
echo Quick Transcode right-click menu, Send to, and Start Menu shortcuts removed.
pause
