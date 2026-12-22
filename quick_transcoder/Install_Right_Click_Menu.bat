@echo off
cd /d "%~dp0"
python.exe -m app.shell_integration --install
echo.
echo Quick Transcode right-click menu and Start Menu shortcut installed for your user account.
echo On Windows 11, select up to 100 videos (or any folder) and press Shift + Right-Click (or Show more options) -^> Quick Transcode.
echo Also added to Windows Send to menu and Start Menu Programs.
pause
