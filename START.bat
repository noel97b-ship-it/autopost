@echo off
chcp 65001 >nul
set PYTHONUTF8=1
cd /d "%~dp0"
where python >nul 2>nul
if %errorlevel%==0 (
  python einrichten.py
) else (
  where py >nul 2>nul
  if errorlevel 1 (
    echo Python fehlt auf diesem PC. Bitte Claude Bescheid geben.
  ) else (
    py einrichten.py
  )
)
echo.
pause
