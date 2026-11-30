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

from . import crashreport, disks
from .server import VERSION, App, serve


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


def _data_dir():
    base = os.environ.get("LOCALAPPDATA") or os.path.join(os.path.expanduser("~"), ".local", "share")
    d = os.path.join(base, "DriveRecover")
    os.makedirs(d, exist_ok=True)
    return d


_mutex = None


def _already_running():
    """Windows: if another DriveRecover window is open, bring it to the front and return True."""
    global _mutex
    if disks.SYSTEM != "windows":
        return False
    try:
        import ctypes
        k = ctypes.WinDLL("kernel32", use_last_error=True)
        _mutex = k.CreateMutexW(None, False, "Local\\DriveRecover.App")
        if ctypes.get_last_error() != 183:   # ERROR_ALREADY_EXISTS
            return False
        import json
        import urllib.request
        info = json.load(open(os.path.join(_data_dir(), "instance.json")))
        req = urllib.request.Request(f"http://127.0.0.1:{info['port']}/api/focus", data=b"{}", method="POST",
                                     headers={"X-Token": info["token"], "Content-Type": "application/json"})
        urllib.request.urlopen(req, timeout=5).read()
        return True
    except Exception as e:
        log(f"another instance check: {e!r}")
        return False


def _webview2_version():
    if disks.SYSTEM != "windows":
        return "n/a"
    try:
        import winreg
        key = r"SOFTWARE\WOW6432Node\Microsoft\EdgeUpdate\Clients\{F3017226-FE2A-4295-8BDF-00C3A9A7E4C5}"
        for hive in (winreg.HKEY_LOCAL_MACHINE, winreg.HKEY_CURRENT_USER):
            try:
                with winreg.OpenKey(hive, key) as k:
                    return "WebView2 " + winreg.QueryValueEx(k, "pv")[0]
            except OSError:
                continue
    except Exception:
        pass
    return "WebView2 not found"


def _setup_crash_logging():
    """Record native crashes (e.g. inside the window component) and pywebview's own log."""
    try:
        import faulthandler
        global _fault_file
        _fault_file = open(LOG_PATH, "a", buffering=1, encoding="utf-8")
        faulthandler.enable(_fault_file, all_threads=True)
    except Exception:
        pass
    try:
        import logging
        h = logging.FileHandler(LOG_PATH, encoding="utf-8")
        h.setFormatter(logging.Formatter("%(asctime)s pywebview %(levelname)s %(message)s", "%Y-%m-%d %H:%M:%S"))
        lg = logging.getLogger("pywebview")
        lg.addHandler(h)
        lg.setLevel(logging.DEBUG)
    except Exception:
        pass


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
    ap.add_argument("--browser", action="store_true", help="use a browser window instead of the app's own window")
    ap.add_argument("--elevated-restart", action="store_true", help=argparse.SUPPRESS)
    ap.add_argument("--page", default="", help=argparse.SUPPRESS)
    ap.add_argument("--select", default="", help=argparse.SUPPRESS)
    ap.add_argument("--after-pid", type=int, default=0, help=argparse.SUPPRESS)
    args = ap.parse_args(argv)
    _setup_logging()
    _setup_crash_logging()
    log(f"start v{__import__('driverecover.server', fromlist=['VERSION']).VERSION} {disks.SYSTEM} "
        f"frozen={getattr(sys, 'frozen', False)} admin={disks.is_admin()} args={sys.argv[1:]}")

    selftest = os.environ.get("DRIVERECOVER_SELFTEST", "")
    # A normal app: open without asking for administrator rights. The window asks only when a
    # feature that reads drives directly is used (then DriveRecover reopens with permission).
    if args.elevated_restart:
        _wait_for_exit(args.after_pid)   # the window being replaced closes first
        _already_running()                # hold the single-instance mutex for this window too
    elif _already_running():
        log("DriveRecover is already open - brought its window to the front")
        return 0

    problems = crashreport.begin(_data_dir(), VERSION, disks.is_admin(), sys.argv[1:])
    if problems:
        log(f"earlier problems to offer for reporting: {[p['title'] for p in problems]}")
    app = App(demo=args.demo)
    app.problems = problems
    app.log_path = LOG_PATH
    app.initial = {"page": args.page, "select": args.select} if args.page else None
    if not selftest or os.environ.get("DRIVERECOVER_UPDATE_FEED"):
        app.updater.start_background()
    httpd, port = serve(app, args.port)
    url = f"http://127.0.0.1:{port}/#t={app.token}"
    log(f"server listening on 127.0.0.1:{port} (open {url} in a browser if no window appears)")
    try:
        import json
        with open(os.path.join(_data_dir(), "instance.json"), "w") as f:
            json.dump({"port": port, "token": app.token, "pid": os.getpid()}, f)
    except OSError:
        pass

    if args.no_window:
        print(url, flush=True)
        try:
            while True:
                time.sleep(3600)
        except KeyboardInterrupt:
            return 0

    # Windows and macOS: DriveRecover always opens in its own native window.
    # (Windows draws it with WebView2, the system web component built into Windows 11.)
    native_required = disks.SYSTEM in ("windows", "mac") and not args.browser
    use_native = not args.browser and not (disks.SYSTEM == "linux" and os.geteuid() == 0)
    if use_native:
        try:
            import webview
        except ImportError as e:
            webview = None
            log(f"pywebview not available: {e!r}")
            if native_required:
                _error_box("DriveRecover's window component is missing from this build.\n\n"
                           "Run the installer again:\n"
                           "irm https://raw.githubusercontent.com/unknownleaves/driverecover/main/install.ps1 | iex\n\n"
                           f"Details: {LOG_PATH}")
                httpd.shutdown()
                return 1
        if webview is not None:
            try:
                log(f"opening native window (pywebview {getattr(webview, '__version__', '?')}, "
                    f"python {sys.version.split()[0]}, {_webview2_version()})")
                # WebView2 can't share one data folder between an admin and a non-admin process
                # (the window then fails to open), so each access level gets its own folder.
                storage = os.path.join(_data_dir(), "WebView2-admin" if disks.is_admin() else "WebView2")
                # Windows (WinForms) needs a real .ico file - a PNG crashes System.Drawing.Icon
                icon = os.path.join(os.path.dirname(__file__), "ui",
                                    "icon.ico" if disks.SYSTEM == "windows" else "icon.png")
                window = webview.create_window("DriveRecover", url, width=1280, height=840,
                                               min_size=(900, 600), background_color="#0E1116")

                user_closed = []

                def on_closing():
                    user_closed.append(1)
                    if app.busy():
                        try:
                            return window.create_confirmation_dialog(
                                "DriveRecover", "A task is still running. Closing stops it - a wipe would be left "
                                "unfinished. Close anyway?")
                        except Exception:
                            return True
                    return True
                try:
                    window.events.closing += on_closing
                except Exception:
                    pass

                def focus():
                    for fn in (lambda: window.restore(), lambda: window.show()):
                        try:
                            fn()
                        except Exception:
                            pass
                    try:
                        window.on_top = True
                        window.on_top = False
                    except Exception:
                        pass
                app.on_focus = focus

                def quit_app():
                    user_closed.append(1)     # closing on purpose (e.g. reopening with permission)
                    try:
                        window.destroy()
                    except Exception:
                        crashreport.end(_data_dir())
                        os._exit(0)
                app.on_quit = quit_app

                if selftest:
                    import threading

                    def watch():
                        t0 = time.time()
                        while not app.pinged and time.time() - t0 < 90:
                            time.sleep(0.5)
                        log("SELFTEST OK window loaded" if app.pinged else "SELFTEST FAIL window did not load in 90 s")
                        try:
                            from . import condense
                            ff = condense._ffmpeg()
                            from PIL import Image  # noqa: F401
                            log(f"SELFTEST ffmpeg {'OK ' + ff if ff and os.path.exists(ff) else 'MISSING'}; Pillow OK; "
                                f"native_arm64={condense.native_arm64()}")
                            for c in ("h264", "h265"):
                                lab, fps, _ = condense.benchmark(c, "auto")
                                log(f"SELFTEST encode {c}: {lab}, {fps} fps at 1080p")
                        except Exception as e:
                            log(f"SELFTEST condense components MISSING: {e!r}")
                        if selftest == "hold":
                            time.sleep(45)
                        try:
                            window.destroy()
                        except Exception:
                            crashreport.end(_data_dir())
                            os._exit(0 if app.pinged else 3)
                    threading.Thread(target=watch, daemon=True).start()
                kw = {"gui": "edgechromium"} if disks.SYSTEM == "windows" else {}
                log("starting window loop")
                try:
                    webview.start(icon=icon if os.path.exists(icon) else None, debug=False, private_mode=False,
                                  storage_path=storage, **kw)
                except TypeError:  # older pywebview without these arguments
                    webview.start(debug=False, **kw)
                log("window loop ended")
                if app.busy() and app.job:
                    app.job.cancel.set()
                    for _ in range(30):
                        if not app.busy():
                            break
                        time.sleep(1)
                if not app.pinged and not selftest and not user_closed:
                    _window_failed(args.elevated_restart)
                if app.pinged or native_required:
                    log("native window closed" if app.pinged else "native window closed without loading the app")
                    httpd.shutdown()
                    return 0 if (app.pinged or not selftest) else 3
                log("native window never loaded the app - falling back to a browser window")
            except Exception as e:
                log(f"native window failed: {e!r}")
                if native_required:
                    msg = str(e)
                    hint = ""
                    if disks.SYSTEM == "windows" and ("webview2" in msg.lower() or "edgechromium" in msg.lower()
                                                     or "runtime" in msg.lower()):
                        hint = ("\n\nInstall the Microsoft Edge WebView2 Runtime (it's part of Windows 11; "
                                "on Windows 10 get it from https://go.microsoft.com/fwlink/p/?LinkId=2124703), "
                                "then start DriveRecover again.")
                    crashreport.record_problem(_data_dir(), "DriveRecover couldn't open its window", msg)
                    _error_box(f"DriveRecover couldn't open its window:\n\n{msg}{hint}\n\n"
                               "Open DriveRecover again and it will offer to send these details so it can be fixed."
                               f"\n\nDetails: {LOG_PATH}")
                    httpd.shutdown()
                    return 1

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


def _wait_for_exit(pid, timeout=20):
    if not pid:
        return
    t0 = time.time()
    while time.time() - t0 < timeout and crashreport.pid_alive(pid):
        time.sleep(0.25)
    log(f"previous window (pid {pid}) {'closed' if not crashreport.pid_alive(pid) else 'still open'} "
        f"after {time.time() - t0:.1f} s")


def _window_failed(elevated):
    """The window closed without ever loading the app and the user didn't close it."""
    title = ("DriveRecover's window didn't open after Allow access" if elevated
             else "DriveRecover's window didn't open")
    log("PROBLEM: " + title)
    crashreport.record_problem(_data_dir(), title, "the window closed before the app loaded")
    _error_box(f"{title}.\n\nOpen DriveRecover again from the Start menu. It will offer to send the details "
               f"(a log with personal details removed) so this can be fixed.\n\nLog: {LOG_PATH}")


def main(argv=None):
    try:
        return _main(argv)
    except SystemExit:
        raise
    except BaseException as e:
        import traceback
        log("FATAL: " + "".join(traceback.format_exception(type(e), e, e.__traceback__)))
        try:
            crashreport.record_problem(_data_dir(), "DriveRecover couldn't start", str(e))
        except Exception:
            pass
        _error_box(f"DriveRecover couldn't start:\n\n{e}\n\nOpen it again to send the details so it can "
                   f"be fixed.\n\nDetails were saved to:\n{LOG_PATH}")
        return 1
    finally:
        try:
            crashreport.end(_data_dir())
        except Exception:
            pass


if __name__ == "__main__":
    sys.exit(main())
