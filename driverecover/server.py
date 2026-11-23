"""
Local app server: serves the UI and a small JSON API on 127.0.0.1 only.
Every API call must carry a random per-launch token, and the Host header is checked,
so other websites or local users' pages cannot drive the app (e.g. trigger a wipe).
"""

import json
import os
import secrets
import shutil
import threading
import time
import traceback
from http.server import BaseHTTPRequestHandler, ThreadingHTTPServer
from importlib import resources

from . import core, disks

VERSION = "1.0.0"


def _ui_dir():
    import sys
    base = getattr(sys, "_MEIPASS", None)
    if base:
        return os.path.join(base, "driverecover", "ui")
    return os.path.join(os.path.dirname(os.path.abspath(__file__)), "ui")


# --------------------------------------------------------------------- jobs
class Job:
    def __init__(self, kind, meta):
        self.id = secrets.token_hex(4)
        self.kind = kind
        self.meta = meta
        self.state = "running"          # running | done | error | cancelled
        self.progress = {}
        self.result = None
        self.error = None
        self.files = []
        self.cancel = threading.Event()
        self.started = time.time()
        self.lock = threading.Lock()

    def snapshot(self, since=0):
        with self.lock:
            return {"id": self.id, "kind": self.kind, "meta": self.meta, "state": self.state,
                    "progress": self.progress, "result": self.result, "error": self.error,
                    "files": self.files[since:since + 500], "files_total": len(self.files),
                    "elapsed": time.time() - self.started}


class App:
    def __init__(self, demo=False):
        self.demo = demo
        self.token = secrets.token_urlsafe(24)
        self.job = None
        self.extra_sources = []  # disk images opened by the user
        self.last_ping = time.time()
        self.pinged = False
        self._disks = []
        self.disk_error = None
        self.refresh_disks()

    # ---------------------------------------------------------------- disks
    def refresh_disks(self):
        if self.demo:
            from . import demo
            self._disks, self.disk_error = demo.disks(), None
        else:
            self._disks, self.disk_error = disks.list_disks()
        return self.all_sources()

    def all_sources(self):
        return self._disks + self.extra_sources

    def find(self, sid):
        for d in self.all_sources():
            if d["id"] == sid:
                return d
        raise ValueError("That drive is no longer connected. Refresh the drive list.")

    def add_image(self, path):
        if not os.path.isfile(path):
            raise ValueError("File not found.")
        for d in self.extra_sources:
            if d["path"] == path:
                return d
        d = {"id": "img:" + path, "path": path, "name": os.path.basename(path),
             "size": os.path.getsize(path), "kind": "Image", "bus": "file", "volumes": [],
             "system": False, "number": None, "removable": False, "ssd": False,
             "confirm": "WIPE " + os.path.basename(path).upper(), "image": True}
        self.extra_sources.append(d)
        return d

    # ---------------------------------------------------------------- jobs
    def busy(self):
        return self.job is not None and self.job.state == "running"

    def start(self, kind, meta, fn):
        if self.busy():
            raise ValueError("Another task is still running. Cancel it first.")
        job = Job(kind, meta)
        self.job = job

        def progress(p):
            with job.lock:
                job.progress = p

        def on_file(f):
            with job.lock:
                job.files.append(f)

        def run():
            try:
                res = fn(job, progress, on_file)
                with job.lock:
                    job.result = res
                    job.state = "cancelled" if job.cancel.is_set() else "done"
            except core.Cancelled:
                with job.lock:
                    job.state = "cancelled"
            except PermissionError:
                with job.lock:
                    job.state = "error"
                    job.error = ("Permission denied. DriveRecover needs to run as administrator "
                                 "to read or write drives.")
            except Exception as e:
                traceback.print_exc()
                with job.lock:
                    job.state = "error"
                    job.error = str(e) or e.__class__.__name__
        threading.Thread(target=run, daemon=True).start()
        return job

    # ---------------------------------------------------------------- actions
    def do_analyze(self, body):
        d = self.find(body["source"])
        return self.start("analyze", {"source": d["id"], "name": d["name"]},
                          lambda job, p, f: core.analyze(d["path"], d["size"] or None, progress=p, cancel=job.cancel))

    def do_carve(self, body):
        d = self.find(body["source"])
        out = body.get("out", "").strip()
        if not out:
            raise ValueError("Choose a folder to save recovered files to.")
        out = os.path.abspath(os.path.expanduser(out))
        if not d.get("image") and disks.same_device(out, d):
            raise ValueError("That folder is on the drive you're recovering from. Saving there would "
                             "overwrite the very files you're trying to get back. Choose a folder on "
                             "a different drive.")
        out = os.path.join(out, "DriveRecover " + time.strftime("%Y-%m-%d %H.%M"))
        types = body.get("types") or None
        return self.start("carve", {"source": d["id"], "name": d["name"], "out": out},
                          lambda job, p, f: core.carve(d["path"], out, d["size"] or None, types=types,
                                                       progress=p, on_file=f, cancel=job.cancel))

    def do_image(self, body):
        d = self.find(body["source"])
        dest = body.get("dest", "").strip()
        if not dest:
            raise ValueError("Choose where to save the image file.")
        dest = os.path.abspath(os.path.expanduser(dest))
        if not d.get("image") and disks.same_device(os.path.dirname(dest), d):
            raise ValueError("The image must be saved on a different drive from the one you're copying.")
        free = shutil.disk_usage(os.path.dirname(dest)).free
        if d["size"] and free < d["size"]:
            raise ValueError(f"Not enough free space: the image needs {core.human(d['size'])}, "
                             f"but only {core.human(free)} is free there.")
        return self.start("image", {"source": d["id"], "name": d["name"], "dest": dest},
                          lambda job, p, f: core.make_image(d["path"], dest, d["size"] or None, progress=p, cancel=job.cancel))

    def do_wipe(self, body):
        d = self.find(body["source"])
        passes = int(body.get("passes", 1))
        if not 1 <= passes <= 35:
            raise ValueError("Passes must be between 1 and 35.")
        if (body.get("confirm") or "").strip() != d["confirm"]:
            raise ValueError(f'Type {d["confirm"]} exactly to confirm.')
        if d.get("system"):
            raise ValueError("This is the drive your computer is running from. To wipe it, boot from "
                             "a USB stick instead.")
        verify = bool(body.get("verify", True))

        def run(job, p, f):
            if not d.get("image") and not self.demo:
                p({"phase": "prepare", "pct": 0})
                disks.prepare_for_wipe(d)
            try:
                return core.wipe(d["path"], passes, verify, d["size"] or None, progress=p, cancel=job.cancel)
            finally:
                if not d.get("image") and not self.demo:
                    try:
                        disks.finish_after_wipe(d)
                    except Exception:
                        pass
        return self.start("wipe", {"source": d["id"], "name": d["name"], "passes": passes}, run)


# --------------------------------------------------------------------- HTTP
def make_handler(app, port_ref):
    ui = _ui_dir()

    class H(BaseHTTPRequestHandler):
        server_version = "DriveRecover/" + VERSION

        def log_message(self, *a):
            pass

        def _send(self, code, body, ctype="application/json"):
            data = body if isinstance(body, bytes) else json.dumps(body).encode()
            self.send_response(code)
            self.send_header("Content-Type", ctype)
            self.send_header("Content-Length", str(len(data)))
            self.send_header("Cache-Control", "no-store")
            self.send_header("X-Content-Type-Options", "nosniff")
            self.send_header("Referrer-Policy", "no-referrer")
            self.end_headers()
            self.wfile.write(data)

        def _host_ok(self):
            return self.headers.get("Host", "") in (f"127.0.0.1:{port_ref[0]}", f"localhost:{port_ref[0]}")

        def _auth(self):
            return self._host_ok() and secrets.compare_digest(self.headers.get("X-Token", ""), app.token)

        def do_GET(self):
            if not self._host_ok():
                return self._send(403, {"error": "forbidden"})
            path = self.path.split("?")[0]
            if path in ("/", "/index.html"):
                html = open(os.path.join(ui, "index.html"), "rb").read()
                return self._send(200, html, "text/html; charset=utf-8")
            if path in ("/icon.svg", "/icon.png"):
                f = os.path.join(ui, path.lstrip("/"))
                if os.path.exists(f):
                    return self._send(200, open(f, "rb").read(),
                                      "image/svg+xml" if f.endswith(".svg") else "image/png")
            if not path.startswith("/api/"):
                return self._send(404, {"error": "not found"})
            if not self._auth():
                return self._send(403, {"error": "forbidden"})
            if path == "/api/state":
                return self._send(200, self.state())
            if path == "/api/job":
                since = int((self.path.split("since=") + ["0"])[1].split("&")[0] or 0)
                return self._send(200, app.job.snapshot(since) if app.job else None)
            return self._send(404, {"error": "not found"})

        def state(self):
            return {"version": VERSION, "system": disks.SYSTEM, "admin": disks.is_admin() or app.demo,
                    "demo": app.demo, "sources": app.all_sources(), "disk_error": app.disk_error,
                    "job": app.job.snapshot(10 ** 9) if app.job else None,
                    "home": os.path.expanduser("~")}

        def do_POST(self):
            if not self._auth():
                return self._send(403, {"error": "forbidden"})
            try:
                n = int(self.headers.get("Content-Length", 0))
                body = json.loads(self.rfile.read(n) or b"{}")
                path = self.path.split("?")[0]
                if path == "/api/ping":
                    app.last_ping, app.pinged = time.time(), True
                    return self._send(200, {"ok": True})
                if path == "/api/refresh":
                    app.refresh_disks()
                    return self._send(200, self.state())
                if path == "/api/cancel":
                    if app.job:
                        app.job.cancel.set()
                    return self._send(200, {"ok": True})
                if path == "/api/pick":
                    return self._send(200, {"path": disks.pick(body.get("kind", "folder"))})
                if path == "/api/open-image":
                    d = app.add_image(body["path"])
                    return self._send(200, {"source": d, "state": self.state()})
                if path == "/api/open-folder":
                    disks.open_folder(body["path"])
                    return self._send(200, {"ok": True})
                if path == "/api/elevate":
                    ok = disks.relaunch_elevated(["--elevated-restart"])
                    if ok:
                        threading.Timer(1.5, lambda: os._exit(0)).start()
                    return self._send(200, {"ok": ok})
                if path == "/api/secure-erase-help":
                    return self._send(200, {"text": disks.secure_erase_help(app.find(body["source"]))})
                actions = {"/api/analyze": app.do_analyze, "/api/carve": app.do_carve,
                           "/api/image": app.do_image, "/api/wipe": app.do_wipe}
                if path in actions:
                    job = actions[path](body)
                    return self._send(200, job.snapshot())
                return self._send(404, {"error": "not found"})
            except (ValueError, RuntimeError, KeyError) as e:
                return self._send(400, {"error": str(e)})
            except Exception as e:
                traceback.print_exc()
                return self._send(500, {"error": str(e)})

    return H


def serve(app, port=0):
    port_ref = [0]
    httpd = ThreadingHTTPServer(("127.0.0.1", port), make_handler(app, port_ref))
    port_ref[0] = httpd.server_address[1]
    t = threading.Thread(target=httpd.serve_forever, daemon=True)
    t.start()
    return httpd, port_ref[0]
