"""
Updates: check GitHub Releases for a newer DriveRecover, download the tested installer,
verify it (size + SHA-256 published by GitHub), install it silently and reopen the app.
"""

import hashlib
import json
import os
import re
import subprocess
import tempfile
import threading
import time
import urllib.request

REPO = "unknownleaves/driverecover"
FEED = f"https://api.github.com/repos/{REPO}/releases/latest"
ASSET = "DriveRecover-Setup.exe"
CHECK_EVERY = 6 * 3600
IS_WINDOWS = os.name == "nt"


def _data_dir():
    base = os.environ.get("LOCALAPPDATA") or os.path.join(os.path.expanduser("~"), ".local", "share")
    d = os.path.join(base, "DriveRecover")
    os.makedirs(d, exist_ok=True)
    return d


def load_settings():
    try:
        with open(os.path.join(_data_dir(), "settings.json"), encoding="utf-8") as f:
            s = json.load(f)
    except (OSError, ValueError):
        s = {}
    s.setdefault("auto_check", True)
    return s


def save_settings(s):
    with open(os.path.join(_data_dir(), "settings.json"), "w", encoding="utf-8") as f:
        json.dump(s, f, indent=1)


def vtuple(v):
    return tuple(int(x) for x in (re.findall(r"\d+", v or "") + ["0", "0", "0"])[:3])


class Updater:
    def __init__(self, version):
        self.version = version
        self.compare_as = os.environ.get("DRIVERECOVER_FAKE_VERSION") or version   # testing aid
        self.settings = load_settings()
        self.info = self.settings.get("last_info")
        self.error = None
        self.lock = threading.Lock()
        self._thread = None
        self.just_updated = None
        self.update_failed = None
        pend = os.path.join(_data_dir(), "pending_update.json")
        try:
            with open(pend, encoding="utf-8") as f:
                want = json.load(f).get("version")
            os.remove(pend)
            if want and vtuple(want) == vtuple(version):
                self.just_updated = want
            elif want and vtuple(want) > vtuple(version):
                self.update_failed = want
        except (OSError, ValueError):
            pass

    # ---------------------------------------------------------------- check
    def check(self):
        feed = os.environ.get("DRIVERECOVER_UPDATE_FEED") or FEED
        req = urllib.request.Request(feed, headers={"Accept": "application/vnd.github+json",
                                                    "User-Agent": f"DriveRecover/{self.version}"})
        try:
            with urllib.request.urlopen(req, timeout=15) as r:
                rel = json.load(r)
        except Exception as e:
            with self.lock:
                self.error = f"Couldn't check for updates: {getattr(e, 'reason', e)}"
            return self.state()
        asset = next((a for a in rel.get("assets", []) if a.get("name") == ASSET), None)
        latest = (rel.get("tag_name") or "").lstrip("v")
        info = {"latest": latest, "notes": rel.get("body") or "", "page": rel.get("html_url"),
                "published": rel.get("published_at"),
                "url": asset.get("browser_download_url") if asset else None,
                "size": asset.get("size") if asset else None,
                "sha256": (asset.get("digest") or "").replace("sha256:", "") if asset else None,
                "checked": time.time()}
        with self.lock:
            self.info, self.error = info, None
            self.settings["last_info"] = info
            try:
                save_settings(self.settings)
            except OSError:
                pass
        return self.state()

    def available(self):
        i = self.info
        return bool(i and i.get("latest") and vtuple(i["latest"]) > vtuple(self.compare_as))

    def state(self):
        with self.lock:
            return {"current": self.version, "info": self.info, "available": self.available(),
                    "error": self.error, "auto_check": self.settings.get("auto_check", True),
                    "can_install": IS_WINDOWS and bool(self.info and self.info.get("url")),
                    "just_updated": self.just_updated, "update_failed": self.update_failed,
                    "frozen": bool(__import__("sys").__dict__.get("frozen"))}

    def set_auto(self, on):
        self.settings["auto_check"] = bool(on)
        save_settings(self.settings)

    def start_background(self):
        def loop():
            time.sleep(3)
            while True:
                if self.settings.get("auto_check", True):
                    self.check()
                time.sleep(CHECK_EVERY)
        self._thread = threading.Thread(target=loop, daemon=True)
        self._thread.start()

    # ---------------------------------------------------------------- install
    def download(self, progress, cancel):
        i = self.info
        if not i or not i.get("url"):
            raise ValueError("No installer is available for this update.")
        dest = os.path.join(tempfile.gettempdir(), f"DriveRecover-Setup-{i['latest']}.exe")
        req = urllib.request.Request(i["url"], headers={"User-Agent": f"DriveRecover/{self.version}"})
        h = hashlib.sha256()
        got = 0
        with urllib.request.urlopen(req, timeout=60) as r, open(dest, "wb") as f:
            total = int(r.headers.get("Content-Length") or i.get("size") or 0)
            while True:
                if cancel.is_set():
                    raise InterruptedError("cancelled")
                b = r.read(1 << 20)
                if not b:
                    break
                f.write(b)
                h.update(b)
                got += len(b)
                progress({"phase": "download", "done": got, "total": total,
                          "pct": got / total * 100 if total else 0})
        if i.get("size") and got != i["size"]:
            os.remove(dest)
            raise ValueError(f"The download is incomplete ({got:,} of {i['size']:,} bytes). Try again.")
        if not i.get("sha256"):
            os.remove(dest)
            raise ValueError("GitHub didn't publish a SHA-256 for this installer, so it can't be checked - "
                             "not installed. Download it from the releases page instead.")
        if h.hexdigest() != i["sha256"]:
            os.remove(dest)
            raise ValueError("The downloaded installer doesn't match GitHub's published SHA-256 - not installed.")
        return dest, h.hexdigest()

    def launch_installer(self, path):
        """Run the installer silently; it waits for this app to close, installs, and reopens DriveRecover."""
        try:
            with open(os.path.join(_data_dir(), "pending_update.json"), "w", encoding="utf-8") as f:
                json.dump({"version": self.info["latest"], "time": time.time()}, f)
        except OSError:
            pass
        flags = 0x00000008 | 0x00000200 if IS_WINDOWS else 0   # DETACHED_PROCESS | NEW_PROCESS_GROUP
        subprocess.Popen([path, "/SILENT", "/SUPPRESSMSGBOXES", "/NORESTART", "/CLOSEAPPLICATIONS",
                          "/UPDATE=1"], creationflags=flags, close_fds=True)
