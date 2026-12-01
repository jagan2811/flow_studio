@echo off
rem One-time setup. Uses your installed Google Chrome, so no Playwright browser download is needed.
cd /d "%~dp0"
python -m pip install -r requirements.txt
echo.
echo Done. Start the app with "Flow Automator.bat".
pause
