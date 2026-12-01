@echo off
rem Builds dist\Veo Mark Remover.exe (needs: python -m pip install pyinstaller)
cd /d "%~dp0"
python packaging\make_icon.py packaging\veo.ico || goto :err
python -m PyInstaller --noconfirm --clean --onefile --windowed ^
  --name "Veo Mark Remover" --icon "%~dp0packaging\veo.ico" ^
  --paths "%~dp0." --add-data "%~dp0flow_automator\web;flow_automator\web" --add-data "%~dp0flow_automator\assets;flow_automator\assets" --exclude-module playwright --exclude-module greenlet ^
  --workpath "%~dp0build" --distpath "%~dp0dist" --specpath "%~dp0build" ^
  "%~dp0packaging\veo_mark_remover_entry.py" || goto :err
echo.
echo Built: dist\Veo Mark Remover.exe
goto :eof
:err
echo Build failed.
exit /b 1
