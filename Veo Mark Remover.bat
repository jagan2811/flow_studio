@echo off
rem Opens the Veo Mark Remover: remove Flow's "Veo" corner mark from up to 100 videos at once.
cd /d "%~dp0"
where pythonw >nul 2>nul
if %errorlevel%==0 (
    start "" pythonw -m flow_automator.batch_web
) else (
    python -m flow_automator.batch_web
)
