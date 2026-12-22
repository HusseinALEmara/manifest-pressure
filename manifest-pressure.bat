@echo off
rem Runs Manifest Pressure from its container. Double-click it, or drop a video on it.
powershell -NoProfile -ExecutionPolicy Bypass -File "%~dp0manifest-pressure.ps1" %*
exit /b %ERRORLEVEL%
