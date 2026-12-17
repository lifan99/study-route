@echo off
setlocal
"%~dp0runtime\python.exe" -X utf8 "%~dp0start.py" %*
if errorlevel 1 pause
