@echo off
setlocal
"%~dp0runtime\python.exe" -X utf8 -m study_route.backup %*
exit /b %ERRORLEVEL%
