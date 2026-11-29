@echo off
chcp 65001 >nul
cd /d "%~dp0"
if exist ".venv\Scripts\python.exe" (
  ".venv\Scripts\python.exe" run_checks.py %*
) else (
  python run_checks.py %*
)
echo.
echo Done. See the output txt in this folder.
pause
