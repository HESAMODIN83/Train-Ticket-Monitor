@echo off
rem Launcher for the train ticket monitor GUI (double-click me - no black console).
cd /d "%~dp0"
start "" ".venv\Scripts\pythonw.exe" -X utf8 ticket_monitor_gui.py
