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

import time as _time

from . import crashreport, policy, condense, core, disks, drivecheck, evidence, freespace, report, updater as _updater

VERSION = "1.10.1"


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
        self.checks = {}      # source id -> drive check result
        self.evidence = {}    # source id -> list of proof-file records
        self.shred = {}       # volume id -> files to securely delete
        self.on_focus = None  # set by the launcher: bring the window to the front
        self.condense_scan = None
        self.space = None
        self.on_quit = None   # set by the launcher: close the window and exit
        self.initial = None   # page/drive to reopen on after "Allow access"
        self.updater = _updater.Updater(VERSION)
        self.pinged = False
        self.problems = []    # earlier runs that crashed or failed to open (crashreport)
        self._disks = []
        self.disk_error = None
        self._admit = threading.Lock()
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
        # check-and-claim under one lock: two requests arriving together (ThreadingHTTPServer)
        # must not both start a job (review finding F06)
        with self._admit:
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
        policy.check_carve_output(out, d)
        base = os.path.join(out, "DriveRecover " + time.strftime("%Y-%m-%d %H.%M"))
        out, k = base, 1
        while os.path.exists(out):          # a second run in the same minute gets its own folder
            k += 1
            out = f"{base} ({k})"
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
        policy.check_image_dest(dest, d)
        free = shutil.disk_usage(os.path.dirname(dest)).free
        if d["size"] and free < d["size"]:
            raise ValueError(f"Not enough free space: the image needs {core.human(d['size'])}, "
                             f"but only {core.human(free)} is free there.")
        return self.start("image", {"source": d["id"], "name": d["name"], "dest": dest},
                          lambda job, p, f: core.make_image(d["path"], dest, d["size"] or None, progress=p, cancel=job.cancel))

    def drive_check(self, sid, fresh=False):
        d = self.find(sid)
        if fresh or sid not in self.checks:
            self.checks[sid] = drivecheck.check(d)
        return self.checks[sid]

    def add_evidence(self, sid, path):
        d = self.find(sid)
        if d.get("image") and not d.get("demo"):
            raise ValueError("Proof files work with real drives, not disk image files.")
        if d.get("demo"):
            raise ValueError("Proof files need a real drive (demo drives are image files).")
        lst = self.evidence.setdefault(sid, [])
        if any(e["path"] == path for e in lst):
            raise ValueError("That file is already in the list.")
        if len(lst) >= 10:
            raise ValueError("Up to 10 proof files.")
        try:
            rec = evidence.locate(path, d)
        except evidence.EvidenceError as e:
            raise ValueError(str(e))
        lst.append(rec)
        return lst

    def do_wipe(self, body):
        d = self.find(body["source"])
        passes = int(body.get("passes", 1))
        policy.check_wipe(d, body.get("confirm"), passes)
        verify = bool(body.get("verify", True))
        verify_each = bool(body.get("verify_each", False))
        final_zero = bool(body.get("final_zero", True))
        remove_hpa = bool(body.get("remove_hpa", False))
        report_dir = (body.get("report_dir") or "").strip() or default_report_dir()
        ev_before = list(self.evidence.get(d["id"], []))
        real = not d.get("image") and not self.demo

        def run(job, p, f):
            check = self.drive_check(d["id"])
            size = d["size"] or None
            hpa_removed = False
            if real:
                p({"phase": "prepare", "pct": 0})
                if remove_hpa and disks.SYSTEM == "linux" and (check.get("hpa") or {}).get("present"):
                    size = drivecheck.remove_hpa_linux(d, check["hpa"]["native_sectors"])
                    hpa_removed = True
                disks.prepare_for_wipe(d)
            res = None
            try:
                res = core.wipe(d["path"], passes, verify, size, progress=p, cancel=job.cancel,
                                verify_each=verify_each, final_zero=final_zero)
                ev_after = evidence.after(ev_before, d["path"], res["size"]) if ev_before else []
                res["evidence"] = [dict(b, **a) for b, a in zip(ev_before, ev_after)]
                res["check"] = check
                res["hpa_removed"] = hpa_removed
                try:
                    res["report"] = report.write(report_dir, d, check, res, ev_before, ev_after, VERSION, hpa_removed)
                except Exception as e:
                    res["report_error"] = str(e)
                return res
            finally:
                if real:
                    try:
                        disks.finish_after_wipe(d)
                    except Exception as e:
                        traceback.print_exc()
                        if res is not None:   # shown with the result instead of silently ignored
                            res["cleanup_error"] = f"Couldn't bring the drive back online: {e}"
                self.evidence.pop(d["id"], None)
                self.checks.pop(d["id"], None)
        return self.start("wipe", {"source": d["id"], "name": d["name"], "passes": passes,
                                   "verify_each": verify_each, "final_zero": final_zero}, run)


def _same_volume(path, vol):
    a, m = os.path.abspath(path), os.path.abspath(vol["mount"])
    if os.name == "nt":
        return a.upper().startswith(m.upper())
    m = m.rstrip("/") or "/"
    # the file's own mount point must be exactly this volume's
    p = os.path.realpath(a)
    while not os.path.ismount(p):
        p = os.path.dirname(p)
    return p == m


def disks_data_dir():
    base = os.environ.get("LOCALAPPDATA") or os.path.join(os.path.expanduser("~"), ".local", "share")
    d = os.path.join(base, "DriveRecover")
    os.makedirs(d, exist_ok=True)
    return d


def problem_report(app, note=""):
    import tempfile
    extra = {"Administrator access": disks.is_admin(), "Demo mode": app.demo}
    try:
        import webview
        extra["pywebview"] = getattr(webview, "__version__", "?")
    except Exception:
        pass
    log_path = getattr(app, "log_path", None) or os.path.join(tempfile.gettempdir(), "DriveRecover.log")
    return crashreport.build(VERSION, log_path, app.problems, extra, note)


def default_report_dir():
    home = os.path.expanduser("~")
    cands = [os.path.join(os.environ[k], "Documents") for k in ("OneDrive", "OneDriveConsumer") if os.environ.get(k)]
    cands.append(os.path.join(home, "Documents"))
    docs = next((c for c in cands if os.path.isdir(c)), home)
    return os.path.join(docs, "DriveRecover Reports")


# --------------------------------------------------------------------- free space
def _volumes(app):
    if app.demo:
        from . import demo
        return demo.volumes(), None
    return disks.list_volumes()


def _find_volume(app, vid):
    vols, _ = _volumes(app)
    for v in vols:
        if v["id"] == vid:
            return v
    raise ValueError("That volume is no longer available. Refresh the drive list.")


def shred_add(app, vid, path):
    v = _find_volume(app, vid)
    path = os.path.abspath(os.path.expanduser(path.strip().strip('"')))
    if not os.path.isfile(path):
        raise ValueError("File not found.")
    if not _same_volume(path, v):
        raise ValueError(f"That file isn't on {v['mount']}. Pick files stored on the selected volume.")
    lst = app.shred.setdefault(vid, [])
    if any(x["path"] == path for x in lst):
        raise ValueError("That file is already in the list.")
    rec = {"path": path, "name": os.path.basename(path), "size": os.path.getsize(path), "proof": None, "note": None}
    disk = next((d for d in app.all_sources() if d["id"] == v["disk_id"]), None)
    if disk and not app.demo:
        try:
            rec["proof"] = evidence.locate(path, disk)
        except evidence.EvidenceError as e:
            rec["note"] = "No on-disk proof for this file: " + str(e)
    else:
        rec["note"] = "Demo volume: no on-disk proof."
    lst.append(rec)
    return lst


def do_freespace(app, body):
    v = _find_volume(app, body["volume"])
    if v.get("readonly"):
        raise ValueError("That volume is read-only.")
    disk = next((d for d in app.all_sources() if d["id"] == v["disk_id"]), None)
    ssd = bool(disk and disk.get("ssd"))
    files = list(app.shred.get(v["id"], []))
    verify = bool(body.get("verify", True))
    clear_names = bool(body.get("clear_names", True))
    trim = bool(body.get("trim", True))
    report_dir = (body.get("report_dir") or "").strip() or default_report_dir()
    limit = (32 << 20) if app.demo else None

    def before_fill():
        for f in files:
            if os.path.exists(f["path"]):
                freespace.shred_file(f["path"])

    def run(job, p, f):
        try:
            res = freespace.wipe_free_space(v["mount"], v.get("fs", ""), ssd, verify, clear_names, trim,
                                            progress=p, cancel=job.cancel, max_bytes=limit, before_fill=before_fill)
            ev = [x["proof"] for x in files if x.get("proof")]
            after = evidence.after(ev, disk["path"], disk.get("size") or None) if ev else []
            it = iter(after)
            ev_after = [next(it) if x.get("proof") else None for x in files]
            res["shredded"] = [dict(x, after=a) for x, a in zip(files, ev_after)]
            try:
                res["report"] = report.write_freespace(report_dir, v, disk, res, files, ev_after, VERSION)
            except Exception as e:
                res["report_error"] = str(e)
            return res
        finally:
            app.shred.pop(v["id"], None)
    return app.start("freespace", {"source": v["disk_id"], "volume": v["id"], "mount": v["mount"],
                                   "fs": v.get("fs"), "files": len(files)}, run)


# --------------------------------------------------------------------- condense
def _condense_summary(r):
    out = {k: v for k, v in r.items() if k not in ("methods", "_space")}
    out["methods"] = {}
    for k, v in r["methods"].items():
        out["methods"][k] = {x: y for x, y in v.items() if x != "items"}
    return out


def _share_error(e, root):
    if isinstance(e, PermissionError) or getattr(e, "winerror", None) in (5, 86, 1326, 1244):
        return ValueError(f"Access denied to {root}. Enter the share's username and password below, then scan again.")
    if isinstance(e, FileNotFoundError) or getattr(e, "winerror", None) in (2, 3, 53, 67, 1231):
        return ValueError(f"Can't reach {root}. Check the path (for example \\\\SERVER\\Share\\Photos) and that "
                          "the server is on.")
    return e


def do_condense_scan(app, body):
    root = condense.resolve_path(body.get("root") or "")
    if not root:
        raise ValueError("Enter the folder or network path to condense.")
    ms = int(body.get("max_short") or 0) or None
    opts = dict(archive_months=int(body.get("months", 24)), photo_preset=body.get("photo_preset", "high"),
                video_preset=body.get("video_preset", "high"), video_codec=body.get("video_codec", "h264"),
                max_short=ms, engine=body.get("engine") if body.get("engine") in ("auto", "software") else "auto",
                min_video_bytes=int(max(0.0, float(body.get("min_video_gb", 1.5))) * 1024 ** 3))

    try:
        rr = [x for x in app.updater.settings.get("recent_roots", []) if x.lower() != root.lower()]
        app.updater.settings["recent_roots"] = ([root] + rr)[:6]
        _updater.save_settings(app.updater.settings)
    except Exception:
        pass

    def run(job, p, f):
        try:
            r = condense.scan(root, progress=p, cancel=job.cancel, **opts)
        except (OSError, FileNotFoundError) as e:
            raise _share_error(e, root)
        r["options"] = opts
        app.condense_scan = r
        app.space = r.get("_space")
        out = _condense_summary(r)
        if app.space:
            out["space"] = app.space.node()
        return out
    return app.start("condense-scan", {"source": "condense", "root": root}, run)


def do_space(app, body):
    root = condense.resolve_path(body.get("root") or "")
    if not root:
        raise ValueError("Enter the folder or network path first.")

    def run(job, p, f):
        try:
            idx = condense.space_usage(root, progress=p, cancel=job.cancel)
        except (OSError, FileNotFoundError) as e:
            raise _share_error(e, root)
        app.space = idx
        return idx.node()
    return app.start("space", {"source": "condense", "root": root}, run)


def do_condense_apply(app, body):
    r = app.condense_scan
    if not r:
        raise ValueError("Scan the folder first.")
    methods = [m for m in body.get("methods", []) if m in r["methods"]]
    if not methods:
        raise ValueError("Choose at least one way to condense.")
    o = r.get("options", {})
    log_dir = default_report_dir()
    vc = body.get("video_codec") if body.get("video_codec") in ("h264", "h265") else o.get("video_codec", "h264")
    vp = body.get("video_preset") if body.get("video_preset") in ("high", "balanced", "small") else o.get("video_preset", "high")
    pp = body.get("photo_preset") if body.get("photo_preset") in ("high", "balanced", "small") else o.get("photo_preset", "high")

    def run(job, p, f):
        res = condense.apply(r, methods, pp, vp, vc, log_dir=log_dir, progress=p, cancel=job.cancel,
                             max_short=o.get("max_short"), engine=o.get("engine", "auto"))
        app.condense_scan = None
        return res
    return app.start("condense", {"source": "condense", "root": r["root"], "methods": methods}, run)


# --------------------------------------------------------------------- updates
def do_update(app):
    u = app.updater
    if not u.available():
        raise ValueError("You already have the latest version.")
    if not u.state()["can_install"]:
        raise ValueError("Automatic install is only available on Windows. Download the new version from GitHub.")

    def run(job, p, f):
        try:
            path, digest = u.download(p, job.cancel)
        except InterruptedError:
            raise core.Cancelled()
        p({"phase": "install", "pct": 100})
        import sys as _sys
        print(f"update: installer started ({path}, sha256 {digest})", file=_sys.stderr, flush=True)
        try:
            from .launcher import log
            log(f"update: installer started for {u.info['latest']} (sha256 {digest[:16]}...)")
        except Exception:
            pass
        u.launch_installer(path)

        def quit_soon():
            time.sleep(1.5)
            if app.on_quit:
                app.on_quit()
            else:
                crashreport.end(disks_data_dir())
                os._exit(0)
        threading.Thread(target=quit_soon, daemon=True).start()
        return {"installing": u.info["latest"]}
    return app.start("update", {"source": "update", "version": u.info["latest"]}, run)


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
                    "home": os.path.expanduser("~"), "update": app.updater.state(), "initial": self._initial(),
                    "reports": default_report_dir(),
                    "problems": [{"when": x.get("when"), "title": x.get("title"), "detail": x.get("detail", "")}
                                 for x in app.problems]}

        def _initial(self):
            i, app.initial = app.initial, None
            return i

        def do_POST(self):
            if not self._auth():
                return self._send(403, {"error": "forbidden"})
            try:
                n = int(self.headers.get("Content-Length", 0))
                body = json.loads(self.rfile.read(n) or b"{}")
                path = self.path.split("?")[0]
                if path == "/api/ping":
                    if not app.pinged:
                        print(time.strftime("%Y-%m-%d %H:%M:%S ") + "window loaded the app "
                              f"(admin={disks.is_admin()})", flush=True)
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
                    if app.busy():
                        raise ValueError("Finish or cancel the current task first.")
                    args = ["--elevated-restart", "--after-pid", str(os.getpid())]
                    if body.get("page"):
                        args += ["--page", str(body["page"])]
                    if body.get("select"):
                        args += ["--select", str(body["select"])]
                    if app.demo:
                        args.append("--demo")
                    ok = disks.relaunch_elevated(args)
                    if ok:
                        def bye():
                            time.sleep(1.0)
                            if app.on_quit:
                                app.on_quit()
                            else:
                                crashreport.end(disks_data_dir())
                                os._exit(0)
                        threading.Thread(target=bye, daemon=True).start()
                    return self._send(200, {"ok": ok})
                if path == "/api/problem":
                    return self._send(200, {"report": problem_report(app, body.get("note", "")),
                                            "problems": app.problems})
                if path == "/api/problem/github":
                    import webbrowser
                    rep_text = problem_report(app, body.get("note", ""))
                    copied = crashreport.copy_to_clipboard(rep_text)
                    webbrowser.open(crashreport.issue_url(rep_text, app.problems, clipboard=copied))
                    return self._send(200, {"ok": True, "copied": copied})
                if path == "/api/problem/save":
                    folder = default_report_dir()
                    os.makedirs(folder, exist_ok=True)
                    out = os.path.join(folder, "DriveRecover problem report - " + time.strftime("%Y-%m-%d %H.%M.%S") + ".txt")
                    with open(out, "w", encoding="utf-8") as f:
                        f.write(problem_report(app, body.get("note", "")))
                    disks.open_folder(folder)
                    return self._send(200, {"path": out})
                if path == "/api/problem/dismiss":
                    crashreport.dismiss(disks_data_dir())
                    app.problems = []
                    return self._send(200, {"ok": True})
                if path == "/api/update/check":
                    return self._send(200, app.updater.check())
                if path == "/api/update/install":
                    return self._send(200, do_update(app).snapshot())
                if path == "/api/settings":
                    if "auto_check" in body:
                        app.updater.set_auto(body["auto_check"])
                    return self._send(200, app.updater.state())
                if path == "/api/open-url":
                    url = body.get("url", "")
                    if not url.startswith("https://github.com/"):
                        raise ValueError("Only GitHub links can be opened.")
                    import webbrowser
                    webbrowser.open(url)
                    return self._send(200, {"ok": True})
                if path == "/api/network-folders":
                    recent = app.updater.settings.get("recent_roots", [])
                    return self._send(200, {"folders": disks.network_folders(), "recent": recent})
                if path == "/api/condense/scan":
                    return self._send(200, do_condense_scan(app, body).snapshot())
                if path == "/api/condense/apply":
                    return self._send(200, do_condense_apply(app, body).snapshot())
                if path == "/api/condense/space":
                    return self._send(200, do_space(app, body).snapshot())
                if path == "/api/condense/space/node":
                    if not app.space:
                        raise ValueError("Run Space usage first.")
                    return self._send(200, app.space.node(body.get("path")))
                if path == "/api/condense/skip":
                    condense.SKIP.set()
                    return self._send(200, {"ok": True})
                if path == "/api/condense/connect":
                    condense.connect_share(condense.resolve_path(body["root"]), body.get("user", ""), body.get("password", ""))
                    return self._send(200, {"ok": True})
                if path == "/api/focus":
                    if app.on_focus:
                        app.on_focus()
                    return self._send(200, {"ok": True})
                if path == "/api/volumes":
                    vols, err = _volumes(app)
                    return self._send(200, {"volumes": vols, "error": err})
                if path == "/api/shred":
                    vid = body["volume"]
                    if body.get("add"):
                        lst = shred_add(app, vid, body["add"])
                    elif body.get("remove"):
                        lst = [x for x in app.shred.get(vid, []) if x["path"] != body["remove"]]
                        app.shred[vid] = lst
                    else:
                        lst = app.shred.get(vid, [])
                    return self._send(200, {"files": lst})
                if path == "/api/freespace":
                    return self._send(200, do_freespace(app, body).snapshot())
                if path == "/api/drive-check":
                    return self._send(200, app.drive_check(body["source"], bool(body.get("fresh"))))
                if path == "/api/evidence":
                    sid = body["source"]
                    if body.get("add"):
                        lst = app.add_evidence(sid, body["add"])
                    elif body.get("remove"):
                        lst = [e for e in app.evidence.get(sid, []) if e["path"] != body["remove"]]
                        app.evidence[sid] = lst
                    else:
                        lst = app.evidence.get(sid, [])
                    return self._send(200, {"files": lst})
                if path == "/api/open-file":
                    disks.open_folder(body["path"])
                    return self._send(200, {"ok": True})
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
