@echo off
rem Builds dist\DriveRecover\DriveRecover.exe - its own app window (asks for admin rights when opened).
rem Needs Python 3.12 from python.org ("py -3.12" must work). Easiest alternative: run install.ps1.
cd /d "%~dp0"
py -3.12 -m pip install --upgrade pyinstaller pywebview pillow imageio-ffmpeg || goto :err
py -3.12 -c "import webview, clr; from webview.platforms import winforms" || goto :err
py -3.12 -m PyInstaller --noconfirm --clean --onedir --windowed --uac-admin ^
  --name DriveRecover --icon assets\icon.ico ^
  --add-data "driverecover\ui;driverecover\ui" ^
  --collect-all webview --collect-all clr_loader --collect-all pythonnet --hidden-import clr ^
  --collect-all imageio_ffmpeg --hidden-import PIL ^
  DriveRecover.py || goto :err
echo.
echo Done: %~dp0dist\DriveRecover\DriveRecover.exe
pause
exit /b 0
:err
echo Build failed.
pause
exit /b 1
