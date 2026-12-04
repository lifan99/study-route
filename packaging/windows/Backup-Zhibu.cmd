@echo off
setlocal
"%~dp0runtime\python.exe" -X utf8 -m zhibu.backup %*
exit /b %ERRORLEVEL%
