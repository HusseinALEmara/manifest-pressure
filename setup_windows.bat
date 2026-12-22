@echo off
chcp 65001 >nul
cd /d "%~dp0"
where python >nul 2>nul && (
    python "%~dp0install.py"
) || (
    where py >nul 2>nul && (
        py -3 "%~dp0install.py"
    ) || (
        echo [ERROR] Python 3 is not installed or not in PATH.
        echo Download from https://www.python.org/downloads/ and check "Add Python to PATH".
    )
)
echo.
pause
