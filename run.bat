@echo off
rem Runs exam-alert and restarts it if it crashes. Windows Task Scheduler starts this at boot.
rem Works from any folder, including paths with spaces.
setlocal
cd /d "%~dp0"
if not exist "%~dp0logs" mkdir "%~dp0logs"
:loop
"%~dp0venv\Scripts\python.exe" -m exam_alert --quiet >> "%~dp0logs\service.out.log" 2>&1
set "EXITCODE=%ERRORLEVEL%"
if "%EXITCODE%"=="0" goto :eof
echo %date% %time% exam-alert exited with code %EXITCODE%, restarting in 60 seconds>> "%~dp0logs\service.out.log"
rem "timeout" needs a console, which Task Scheduler does not give; ping works everywhere.
ping -n 61 127.0.0.1 > nul
goto loop
