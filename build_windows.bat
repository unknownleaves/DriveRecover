@echo off
rem Builds dist\DriveRecover.exe (asks for administrator rights when opened).
rem Needs Python 3.9+ from python.org, with "Add python.exe to PATH" ticked.
cd /d "%~dp0"
py -3 -m pip install --upgrade pyinstaller pywebview || goto :err
py -3 -m PyInstaller --noconfirm --clean --onefile --windowed --uac-admin ^
  --name DriveRecover --icon assets\icon.ico ^
  --add-data "driverecover\ui;driverecover\ui" ^
  DriveRecover.py || goto :err
echo.
echo Done: %~dp0dist\DriveRecover.exe
pause
exit /b 0
:err
echo Build failed.
pause
exit /b 1
