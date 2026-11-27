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
            log(f"launching {exe}")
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


LOG_PATH = os.path.join(tempfile.gettempdir(), "DriveRecover.log")


def log(msg):
    line = time.strftime("%Y-%m-%d %H:%M:%S ") + str(msg)
    try:
        with open(LOG_PATH, "a", encoding="utf-8") as f:
            f.write(line + "\n")
    except OSError:
        pass


def _error_box(msg):
    if disks.SYSTEM == "windows":
        try:
            import ctypes
            ctypes.windll.user32.MessageBoxW(None, msg, "DriveRecover", 0x10)
            return
        except Exception:
            pass
    print(msg, file=sys.stderr)


def _setup_logging():
    """Windowed builds have no console; send output to a log file instead of crashing."""
    if sys.stdout is None or sys.stderr is None or getattr(sys, "frozen", False):
        try:
                f = open(LOG_PATH, "a", buffering=1, encoding="utf-8")
        except OSError:
            f = open(os.devnull, "w")
        sys.stdout = sys.stdout or f
        sys.stderr = f


def _main(argv=None):
    ap = argparse.ArgumentParser(prog="DriveRecover")
    ap.add_argument("--demo", action="store_true", help="use fake demo drives (no real disk is touched)")
    ap.add_argument("--port", type=int, default=0)
    ap.add_argument("--no-elevate", action="store_true", help="don't ask for administrator rights")
    ap.add_argument("--no-window", action="store_true", help="print the URL instead of opening a window")
    ap.add_argument("--browser", action="store_true", help="skip the native window; use an Edge/Chrome app window")
    ap.add_argument("--elevated-restart", action="store_true", help=argparse.SUPPRESS)
    args = ap.parse_args(argv)
    _setup_logging()
    log(f"start v{__import__('driverecover.server', fromlist=['VERSION']).VERSION} {disks.SYSTEM} "
        f"frozen={getattr(sys, 'frozen', False)} admin={disks.is_admin()} args={sys.argv[1:]}")

    if not args.demo and not args.no_elevate and not args.elevated_restart and not disks.is_admin():
        if disks.relaunch_elevated(sys.argv[1:] + ["--elevated-restart"]):
            log("relaunched with administrator rights")
            return 0
        log("administrator rights declined/unavailable - continuing without them")

    app = App(demo=args.demo)
    httpd, port = serve(app, args.port)
    url = f"http://127.0.0.1:{port}/#t={app.token}"
    log(f"server listening on 127.0.0.1:{port} (open {url} in a browser if no window appears)")

    if args.no_window:
        print(url, flush=True)
        try:
            while True:
                time.sleep(3600)
        except KeyboardInterrupt:
            return 0

    use_native = not args.browser and not (disks.SYSTEM == "linux" and os.geteuid() == 0)
    if use_native:
        try:
            import webview  # optional: pip install pywebview -> true native window
            log("opening native window (pywebview)")
            icon = os.path.join(os.path.dirname(__file__), "ui", "icon.png")
            webview.create_window("DriveRecover", url, width=1280, height=840, min_size=(900, 600))
            webview.start(icon=icon if os.path.exists(icon) else None)
            if app.pinged:
                log("native window closed")
                while app.busy():          # let a running task (e.g. a wipe) finish
                    time.sleep(2)
                httpd.shutdown()
                return 0
            log("native window never loaded the app - falling back to a browser window")
        except ImportError:
            log("pywebview not available")
        except Exception as e:
            log(f"native window failed: {e!r} - falling back to a browser window")

    proc = open_window(url)
    log(f"opened app window: {'browser app window' if proc else 'default browser'}")
    fallback_done = proc is None
    t_open = time.time()
    # Stay alive while the window is open (heartbeat from the page), then exit.
    while True:
        time.sleep(2)
        if not app.pinged and not fallback_done and time.time() - t_open > 25:
            log("app window didn't load within 25 s - opening the default browser instead")
            webbrowser.open(url)
            fallback_done = True
        idle = time.time() - app.last_ping
        if app.busy():
            continue
        if app.pinged and idle > 20:
            break
        if not app.pinged and idle > 180:
            break
    httpd.shutdown()
    return 0


def main(argv=None):
    try:
        return _main(argv)
    except SystemExit:
        raise
    except BaseException as e:
        import traceback
        log("FATAL: " + "".join(traceback.format_exception(type(e), e, e.__traceback__)))
        _error_box(f"DriveRecover couldn't start:\n\n{e}\n\nDetails were saved to:\n{LOG_PATH}")
        return 1


if __name__ == "__main__":
    sys.exit(main())
