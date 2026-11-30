"""Notice when DriveRecover closed unexpectedly, and build a problem report the user can send.

Every run writes session-<pid>.json in the app's data folder and removes it on a clean exit.
A session file whose process is gone means that run crashed or was killed. A run that hits a
problem it can't show in its own window (e.g. the window component fails) records it in
last_problem.json. The next launch offers to send the details: as a GitHub issue (opened in the
browser, prefilled, nothing sent until the user clicks Submit) or as a file to attach to a chat.
Personal details (user name, home folder, computer name, session tokens) are removed first.
"""

import glob
import json
import os
import platform
import re
import sys
import time
import urllib.parse

REPO = "unknownleaves/DriveRecover"
TAIL_LINES = 400
URL_MAX = 2000               # Windows may cut longer links when opening the browser


def _dir(data_dir):
    d = os.path.join(data_dir, "sessions")
    os.makedirs(d, exist_ok=True)
    return d


def pid_alive(pid):
    if pid == os.getpid():
        return True
    if os.name == "nt":
        import ctypes
        k = ctypes.WinDLL("kernel32", use_last_error=True)
        h = k.OpenProcess(0x1000, False, int(pid))      # PROCESS_QUERY_LIMITED_INFORMATION
        if not h:
            return ctypes.get_last_error() == 5           # access denied: it exists
        try:
            code = ctypes.c_ulong()
            k.GetExitCodeProcess(h, ctypes.byref(code))
            return code.value == 259                      # STILL_ACTIVE
        finally:
            k.CloseHandle(h)
    try:
        os.kill(int(pid), 0)
        return True
    except ProcessLookupError:
        return False
    except PermissionError:
        return True


def begin(data_dir, version, admin, args):
    """Record this run. Returns problems left by earlier runs (newest first)."""
    found = previous_problems(data_dir)
    with open(os.path.join(_dir(data_dir), f"session-{os.getpid()}.json"), "w", encoding="utf-8") as f:
        json.dump({"pid": os.getpid(), "started": time.time(), "version": version, "admin": bool(admin),
                   "args": list(args)}, f)
    return found


def end(data_dir):
    try:
        os.remove(os.path.join(_dir(data_dir), f"session-{os.getpid()}.json"))
    except OSError:
        pass


def record_problem(data_dir, title, detail=""):
    """A failure this run can't show in its own window; offered for reporting next time."""
    try:
        with open(os.path.join(data_dir, "last_problem.json"), "w", encoding="utf-8") as f:
            json.dump({"when": time.time(), "title": title, "detail": detail, "pid": os.getpid()}, f)
    except OSError:
        pass


def previous_problems(data_dir):
    out = []
    for p in glob.glob(os.path.join(_dir(data_dir), "session-*.json")):
        try:
            with open(p, encoding="utf-8") as f:
                s = json.load(f)
        except (OSError, ValueError):
            s = None
        if s and pid_alive(s.get("pid", -1)):
            continue                                       # still running (e.g. the other window)
        try:
            os.remove(p)
        except OSError:
            pass
        if s:
            out.append({"when": s["started"], "title": "DriveRecover closed unexpectedly",
                        "detail": f"version {s.get('version')}, "
                                  f"{'with administrator access' if s.get('admin') else 'without administrator access'}"
                                  f"{', after Allow access' if '--elevated-restart' in s.get('args', []) else ''}"})
    lp = os.path.join(data_dir, "last_problem.json")
    if os.path.exists(lp):
        try:
            with open(lp, encoding="utf-8") as f:
                out.append(json.load(f))
        except (OSError, ValueError):
            pass
    # a run that recorded its own problem also left no clean exit; keep the more specific entry
    out.sort(key=lambda x: -x.get("when", 0))
    dedup, seen = [], set()
    for x in out:
        k = round(x.get("when", 0) / 120)
        if k in seen and x["title"] == "DriveRecover closed unexpectedly":
            continue
        seen.add(k)
        dedup.append(x)
    return dedup


def dismiss(data_dir):
    try:
        os.remove(os.path.join(data_dir, "last_problem.json"))
    except OSError:
        pass


def redact(text):
    home = os.path.expanduser("~")
    user = os.environ.get("USERNAME") or os.environ.get("USER") or ""
    pc = os.environ.get("COMPUTERNAME") or platform.node() or ""
    for v, rep in ((home, "%USERPROFILE%"), (user, "<user>"), (pc, "<computer>")):
        if v and len(v) > 2:
            text = re.sub(re.escape(v), rep, text, flags=re.IGNORECASE)
    text = re.sub(r"(#t=|[Tt]oken[\"']?\s*[:=]\s*[\"']?)[A-Za-z0-9_\-]{8,}", r"\1<token>", text)
    text = re.sub(r"(/user:|password[\"']?\s*[:=]\s*)\S+", r"\1<hidden>", text, flags=re.IGNORECASE)
    return text


def log_tail(log_path, lines=TAIL_LINES):
    try:
        with open(log_path, "rb") as f:
            f.seek(0, 2)
            f.seek(max(0, f.tell() - 400_000))
            data = f.read().decode("utf-8", "replace")
    except OSError:
        return "(no log file found)"
    return "\n".join(data.splitlines()[-lines:])


def system_info(version, extra=None):
    info = {"DriveRecover": version, "OS": f"{platform.system()} {platform.release()} ({platform.version()})",
            "Machine": platform.machine(), "Python": sys.version.split()[0],
            "Frozen build": bool(getattr(sys, "frozen", False))}
    info.update(extra or {})
    return info


def build(version, log_path, problems=None, extra=None, user_note=""):
    """The full report text (already redacted)."""
    probs = problems or []
    parts = ["## What happened"]
    parts += [f"- {time.strftime('%Y-%m-%d %H:%M', time.localtime(p.get('when', 0)))}: {p['title']}"
              + (f" ({p['detail']})" if p.get("detail") else "") for p in probs] or ["- Reported from Settings"]
    if user_note.strip():
        parts += ["", "## What I was doing", user_note.strip()]
    parts += ["", "## System"] + [f"- {k}: {v}" for k, v in system_info(version, extra).items()]
    parts += ["", "## Log (last lines)", "```", log_tail(log_path), "```"]
    return redact("\n".join(parts))


def issue_url(report, problems=None, clipboard=True):
    """A prefilled new-issue link that stays under URL_MAX. The summary, system details and the
    newest log lines go in the link; the full report is on the clipboard (if copied) to paste."""
    title = (problems[0]["title"] if problems else "Problem report") + " - DriveRecover"
    head, _, log = report.partition("## Log (last lines)\n```\n")
    log = log.rstrip("`\n")
    note = ("\n\n**The full report is on your clipboard: click here and press Ctrl+V to paste it.**"
            if clipboard else "\n\n_Log shortened: attach the full report file (Settings > Report a problem > Save report file)._")
    base = f"https://github.com/{REPO}/issues/new?"

    def url(lines):
        body = head + "## Log (newest lines)\n```\n" + "\n".join(lines) + "\n```" + note
        return base + urllib.parse.urlencode({"title": title, "body": body})
    lines = log.splitlines()
    lo, hi = 0, len(lines)            # keep as many of the newest lines as fit
    while lo < hi:
        mid = (lo + hi + 1) // 2
        if len(url(lines[-mid:] if mid else [])) <= URL_MAX:
            lo = mid
        else:
            hi = mid - 1
    u = url(lines[-lo:] if lo else [])
    if len(u) > URL_MAX:              # even the summary is too long: title and the note only
        u = base + urllib.parse.urlencode({"title": title, "body": note.strip()})
    return u


def copy_to_clipboard(text):
    import shutil
    import subprocess
    try:
        if os.name == "nt":
            subprocess.run(["clip"], input=text.encode("utf-16"), check=True, timeout=15,
                           creationflags=0x08000000)
            return True
        for cmd in (["pbcopy"], ["wl-copy"], ["xclip", "-selection", "clipboard"]):
            if shutil.which(cmd[0]):
                subprocess.run(cmd, input=text.encode("utf-8"), check=True, timeout=15)
                return True
    except Exception:
        pass
    return False
