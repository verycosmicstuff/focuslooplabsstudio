@echo off
cd /d "%~dp0"
for /f "delims=" %%P in ('python.exe -c "import app.shell_integration as s; print(s.resolve_pythonw_executable())"') do set "QTPYTHONW=%%P"
if "%QTPYTHONW%"=="" set "QTPYTHONW=pythonw.exe"
start "" "%QTPYTHONW%" "%~dp0launcher.py" %*
