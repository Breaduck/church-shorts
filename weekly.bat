@echo off
REM weekly auto shorts: new sermons on the church channel -> shorts in output\_weekly
REM registered in Windows Task Scheduler (every Monday). see scripts\weekly_shorts.py
cd /d "%~dp0"
set PYTHONIOENCODING=utf-8
"%~dp0venv\Scripts\python.exe" -X utf8 scripts\weekly_shorts.py %*
