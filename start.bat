@echo off
rem Starts Manifest Pressure. The first time it sets everything up by itself; that needs the internet once.
chcp 65001 >nul
setlocal
set "MFPC=%USERPROFILE%\.manifest_pressure\venv\Scripts\mfpc.exe"
if exist "%MFPC%" goto run
echo.
echo   FIRST USE: Manifest Pressure is being set up. This happens once and takes a few minutes.
echo   Everything goes into %USERPROFILE%\.manifest_pressure
echo.
call :find_python
if defined PY goto setup
where winget >nul 2>nul || goto no_python
echo   Python is missing. It can be installed now, for this user only (python.org, about 25 MB).
choice /c YN /m "  Install Python now"
if errorlevel 2 goto no_python
winget install --id Python.Python.3.12 --exact --scope user --silent --accept-package-agreements --accept-source-agreements
set "PY=%LOCALAPPDATA%\Programs\Python\Python312\python.exe"
if not exist "%PY%" goto no_python
:setup
"%PY%" "%~dp0install.py"
if not exist "%MFPC%" goto failed
:run
"%MFPC%" %*
exit /b %errorlevel%

:find_python
rem The "python" of a fresh Windows only opens the Store: one that cannot run a line does not count.
set "PY="
for /f "delims=" %%P in ('python -c "import sys; print(sys.executable)" 2^>nul') do set "PY=%%P"
if defined PY exit /b
for /f "delims=" %%P in ('py -3 -c "import sys; print(sys.executable)" 2^>nul') do set "PY=%%P"
exit /b

:no_python
echo   [ERROR] Python 3 could not be set up. Install it from https://www.python.org/downloads/ and start this file again.
pause
exit /b 1

:failed
echo   [ERROR] The setup did not finish. Check the connection to the internet and start this file again.
pause
exit /b 1
