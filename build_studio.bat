@echo off
rem Builds dist\Flow Studio.exe (needs: python -m pip install pyinstaller playwright)
cd /d "%~dp0"
python packaging\make_icon.py packaging\veo.ico || goto :err
python packaging\make_flow_html.py || goto :err
python -m PyInstaller --noconfirm --clean --onefile --windowed ^
  --name "Flow Studio" --icon "%~dp0packaging\veo.ico" ^
  --paths "%~dp0." --add-data "%~dp0flow_automator\web;flow_automator\web" --add-data "%~dp0flow_automator\assets;flow_automator\assets" ^
  --collect-all playwright ^
  --workpath "%~dp0build" --distpath "%~dp0dist" --specpath "%~dp0build" ^
  "%~dp0packaging\flow_studio_entry.py" || goto :err
echo.
echo Built: dist\Flow Studio.exe
goto :eof
:err
echo Build failed.
exit /b 1
