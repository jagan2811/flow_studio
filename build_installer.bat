@echo off
rem Builds dist\VeoMarkRemover-Setup.exe: first the app exe, then a setup wizard that carries it.
cd /d "%~dp0"
call "%~dp0build_exe.bat" || goto :err
python -m PyInstaller --noconfirm --clean --onefile --windowed ^
  --name "VeoMarkRemover-Setup" --icon "%~dp0packaging\veo.ico" ^
  --add-data "%~dp0dist\Veo Mark Remover.exe;." --add-data "%~dp0packaging\veo.ico;." ^
  --workpath "%~dp0build" --distpath "%~dp0dist" --specpath "%~dp0build" ^
  "%~dp0packaging\installer.py" || goto :err
echo.
echo Built: dist\VeoMarkRemover-Setup.exe
goto :eof
:err
echo Build failed.
exit /b 1
