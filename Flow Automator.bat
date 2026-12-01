@echo off
rem Opens the Flow Video Automator window.
cd /d "%~dp0"
where pythonw >nul 2>nul
if %errorlevel%==0 (
    start "" pythonw -m flow_automator
) else (
    python -m flow_automator
)
