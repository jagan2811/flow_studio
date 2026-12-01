@echo off
rem Opens Flow Studio: generate a prompts file's clips in Google Flow and save them as line_001.mp4 ...
cd /d "%~dp0"
where pythonw >nul 2>nul
if %errorlevel%==0 (
    start "" pythonw -m flow_automator.flow_studio
) else (
    python -m flow_automator.flow_studio
)
