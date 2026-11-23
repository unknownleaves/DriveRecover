#!/bin/bash
# Builds dist/DriveRecover (single file) and dist/driverecover_1.0.0_amd64.deb for Debian/Ubuntu.
# Needs: python3, python3-pip (or python3-venv), dpkg-deb. Opens in Chrome/Chromium/Edge, or pywebview if installed.
set -e
cd "$(dirname "$0")"
python3 -m venv .buildenv && . .buildenv/bin/activate
pip install --upgrade pyinstaller
pyinstaller --noconfirm --clean --onefile --name DriveRecover \
  --add-data "driverecover/ui:driverecover/ui" DriveRecover.py
deactivate
PKG=build/deb/driverecover_1.0.0_amd64
rm -rf "$PKG"
mkdir -p "$PKG/DEBIAN" "$PKG/opt/driverecover" "$PKG/usr/bin" "$PKG/usr/share/applications"
for s in 16 24 32 48 64 128 256 512; do
  mkdir -p "$PKG/usr/share/icons/hicolor/${s}x${s}/apps"
  cp "assets/png/icon-$s.png" "$PKG/usr/share/icons/hicolor/${s}x${s}/apps/driverecover.png"
done
cp dist/DriveRecover "$PKG/opt/driverecover/DriveRecover"
ln -sf /opt/driverecover/DriveRecover "$PKG/usr/bin/driverecover"
cat > "$PKG/usr/share/applications/driverecover.desktop" <<DESK
[Desktop Entry]
Name=DriveRecover
Comment=Recover deleted files and securely wipe drives
Exec=/opt/driverecover/DriveRecover
Icon=driverecover
Terminal=false
Type=Application
Categories=System;Utility;
DESK
cat > "$PKG/DEBIAN/control" <<CTRL
Package: driverecover
Version: 1.0.0
Architecture: amd64
Maintainer: DriveRecover
Depends: policykit-1 | polkitd, util-linux
Recommends: zenity
Description: Recover deleted files and securely wipe drives
CTRL
dpkg-deb --build --root-owner-group "$PKG" dist/
echo "Done: dist/DriveRecover and dist/driverecover_1.0.0_amd64.deb"
echo "Install with: sudo apt install ./dist/driverecover_1.0.0_amd64.deb"
