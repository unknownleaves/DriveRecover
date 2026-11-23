#!/bin/bash
# Builds dist/DriveRecover.app. Needs Python 3.9+ (python.org installer or Homebrew).
set -e
cd "$(dirname "$0")"
python3 -m pip install --upgrade pyinstaller pywebview
python3 -m PyInstaller --noconfirm --clean --windowed --name DriveRecover \
  --icon assets/icon.icns --add-data "driverecover/ui:driverecover/ui" DriveRecover.py
echo "Done: dist/DriveRecover.app  (drag it to Applications)"
