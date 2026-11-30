@echo off
rem Launcher for the train ticket monitor (double-click me).
rem Anything you type after start.bat is passed to the script, e.g.:
rem   start.bat --once         (one check, then exit)
rem   start.bat --test-alert   (fake alert to test notifications)
cd /d "%~dp0"
".venv\Scripts\python.exe" -X utf8 train_ticket_monitor.py %*
echo.
echo (monitor stopped)
pause
