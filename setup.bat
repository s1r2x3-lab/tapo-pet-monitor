@echo off
chcp 65001 >nul
cd /d "%~dp0"

where python >nul 2>nul
if errorlevel 1 (
    echo [錯誤] 找不到 Python，請先安裝 Python 3.10 以上版本：https://www.python.org/downloads/
    pause
    exit /b 1
)

python scripts\wizard.py
echo.
pause
