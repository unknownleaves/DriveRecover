"""Starts the app: asks for admin rights, runs the local server, and opens the UI in a
native window (pywebview, if installed) or a chromeless Edge/Chrome app window."""

import argparse
import os
import shutil
import subprocess
import sys
import tempfile
import time
import webbrowser

from . import disks
from .server import App, serve


def _browser_candidates():
    if disks.SYSTEM == "windows":
        roots = [os.environ.get(k, "") for k in ("PROGRAMFILES(X86)", "PROGRAMFILES", "LOCALAPPDATA")]
        rels = [r"Microsoft\Edge\Application\msedge.exe", r"Google\Chrome\Application\chrome.exe",
                r"BraveSoftware\Brave-Browser\Application\brave.exe"]
        return [os.path.join(r, p) for p in rels for r in roots if r]
    if disks.SYSTEM == "mac":
        return ["/Applications/Google Chrome.app/Contents/MacOS/Google Chrome",
                "/Applications/Microsoft Edge.app/Contents/MacOS/Microsoft Edge",
                "/Applications/Chromium.app/Contents/MacOS/Chromium",
                "/Applications/Brave Browser.app/Contents/MacOS/Brave Browser"]
    return [shutil.which(n) or "" for n in ("google-chrome", "google-chrome-stable", "chromium",
                                            "chromium-browser", "microsoft-edge", "brave-browser")]


def open_window(url):
    """Returns a Popen for the app window, or None if a regular browser tab was used."""
    profile = os.path.join(tempfile.gettempdir(), "DriveRecover-window")
    for exe in _browser_candidates():
        if exe and os.path.exists(exe):
            cmd = [exe, f"--app={url}", f"--user-data-dir={profile}", "--window-size=1280,840",
                   "--no-first-run", "--no-default-browser-check", "--disable-extensions"]
            prefix = []
            if disks.SYSTEM == "linux" and os.geteuid() == 0:
                user = os.environ.get("SUDO_USER") or os.environ.get("PKEXEC_UID")
                if user and user.isdigit():
                    import pwd
                    user = pwd.getpwuid(int(user)).pw_name
                if user:
                    prefix = ["sudo", "-u", user, "env"] + [f"{k}={os.environ[k]}" for k in
                              ("DISPLAY", "XAUTHORITY", "WAYLAND_DISPLAY", "XDG_RUNTIME_DIR") if k in os.environ]
                    cmd[2] = f"--user-data-dir={profile}-{user}"
                else:
                    cmd.append("--no-sandbox")
            try:
                return subprocess.Popen(prefix + cmd, stdout=subprocess.DEVNULL, stderr=subprocess.DEVNULL)
            except OSError:
                continue
    webbrowser.open(url)
    return None


def _setup_logging():
    """Windowed builds have no console; send output to a log file instead of crashing."""
    if sys.stdout is None or sys.stderr is None or getattr(sys, "frozen", False):
        try:
            log = open(os.path.join(tempfile.gettempdir(), "DriveRecover.log"), "a", buffering=1,
                       encoding="utf-8")
        except OSError:
            log = open(os.devnull, "w")
        sys.stdout = sys.stdout or log
        sys.stderr = log


def main(argv=None):
    ap = argparse.ArgumentParser(prog="DriveRecover")
    ap.add_argument("--demo", action="store_true", help="use fake demo drives (no real disk is touched)")
    ap.add_argument("--port", type=int, default=0)
    ap.add_argument("--no-elevate", action="store_true", help="don't ask for administrator rights")
    ap.add_argument("--no-window", action="store_true", help="print the URL instead of opening a window")
    ap.add_argument("--elevated-restart", action="store_true", help=argparse.SUPPRESS)
    args = ap.parse_args(argv)
    _setup_logging()

    if not args.demo and not args.no_elevate and not args.elevated_restart and not disks.is_admin():
        if disks.relaunch_elevated(sys.argv[1:] + ["--elevated-restart"]):
            return 0
        # elevation declined or unavailable: continue without it (disk images still work)

    app = App(demo=args.demo)
    httpd, port = serve(app, args.port)
    url = f"http://127.0.0.1:{port}/#t={app.token}"

    if args.no_window:
        print(url, flush=True)
        try:
            while True:
                time.sleep(3600)
        except KeyboardInterrupt:
            return 0

    try:
        if disks.SYSTEM == "linux" and os.geteuid() == 0:
            raise ImportError  # GTK/Qt windows as root fail on Wayland: open the window as the user instead
        import webview  # optional: pip install pywebview -> true native window
        icon = os.path.join(os.path.dirname(__file__), "ui", "icon.png")
        webview.create_window("DriveRecover", url, width=1280, height=840, min_size=(900, 600))
        webview.start(icon=icon if os.path.exists(icon) else None)
        return 0
    except ImportError:
        pass
    except Exception as e:
        print("Native window unavailable, using a browser window:", e, file=sys.stderr)

    proc = open_window(url)
    # Stay alive while the window is open (heartbeat from the page), then exit.
    while True:
        time.sleep(2)
        idle = time.time() - app.last_ping
        if app.busy():
            continue
        if app.pinged and idle > 20:
            break
        if not app.pinged and idle > 180:
            break
    httpd.shutdown()
    return 0


if __name__ == "__main__":
    sys.exit(main())
