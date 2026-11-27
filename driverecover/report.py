"""Printable wipe report (self-contained HTML) - the evidence to hand to a reviewer."""

import html
import os
import platform
import re
import time

from .core import human

CSS = """
body{margin:0;background:#fff;color:#12161C;font:14px/1.5 "Segoe UI",system-ui,-apple-system,Arial,sans-serif}
.page{max-width:900px;margin:0 auto;padding:40px 44px 60px}
h1{font-size:26px;margin:0 0 4px} h2{font-size:16px;margin:28px 0 10px;padding-bottom:6px;border-bottom:1px solid #E3E7ED}
.muted{color:#5B6472} .mono{font-family:Consolas,"Cascadia Mono",Menlo,monospace;font-size:12.5px}
table{width:100%;border-collapse:collapse;margin:6px 0} th,td{text-align:left;padding:7px 10px;border-bottom:1px solid #EEF1F5;vertical-align:top}
th{font-size:12px;color:#5B6472;font-weight:600;background:#F7F8FA}
.verdict{display:flex;gap:14px;align-items:flex-start;padding:16px 18px;border-radius:10px;margin:18px 0}
.ok{background:#E9F8F4;border:1px solid #9ADBC9} .bad{background:#FDECEC;border:1px solid #F2B8B8} .warn{background:#FFF6E0;border:1px solid #F0D48A}
.tag{display:inline-block;padding:1px 8px;border-radius:999px;font-size:12px;font-weight:600;white-space:nowrap;font-family:"Segoe UI",system-ui,sans-serif}
.t-ok{background:#E9F8F4;color:#0E6B57} .t-bad{background:#FDECEC;color:#9B1C1C} .t-warn{background:#FFF6E0;color:#7A5200}
.hex{word-break:break-all}
.brand{display:flex;align-items:center;gap:10px;margin-bottom:22px;color:#5B6472;font-size:13px}
@media print{.page{padding:0}.noprint{display:none}}
"""


def _e(x):
    return html.escape("" if x is None else str(x))


def _t(ts):
    return time.strftime("%Y-%m-%d %H:%M:%S", time.localtime(ts))


def _dur(s):
    s = int(s)
    return f"{s // 3600}h {s % 3600 // 60}m {s % 60}s" if s >= 3600 else (f"{s // 60}m {s % 60}s" if s >= 60 else f"{s}s")


def write(folder, disk, check, wipe, ev_before, ev_after, version, hpa_removed=False):
    os.makedirs(folder, exist_ok=True)
    model = (check or {}).get("model") or disk.get("name") or "drive"
    stamp = time.strftime("%Y-%m-%d %H.%M", time.localtime(wipe["finished"]))
    safe = re.sub(r"[^\w .-]+", "_", model)[:40].strip()
    path = os.path.join(folder, f"Wipe report - {safe} - {stamp}.html")

    ok = wipe["ok"]
    files_ok = all(a["all_zero"] and not a["original_found"] for a in ev_after) if ev_after else None
    issues = (check or {}).get("issues") or []
    unknown = (check or {}).get("unknown") or []

    if ok and not issues:
        vclass, vtitle = "ok", "Wipe complete and verified."
        vtext = (f"All {human(wipe['size'])} ({wipe['size']:,} bytes) of user-addressable storage were overwritten "
                 f"{wipe['passes']} time(s) and read back with zero mismatches.")
        if ev_after:
            vtext += f" The sectors that held the {len(ev_after)} proof file(s) now contain only zeros."
    elif ok:
        vclass, vtitle = "warn", "Overwrite verified - with caveats below."
        vtext = "Every user-addressable sector was overwritten and verified, but the drive check found areas software can't reach."
    else:
        vclass, vtitle = "bad", "Verification FAILED."
        vtext = f"{wipe['bad_regions']} region(s) did not read back as written. Treat this drive as NOT sanitized."

    sec = (check or {}).get("security") or {}
    smart = (check or {}).get("smart")
    hpa = (check or {}).get("hpa")
    rows_check = [
        ("Model", _e(model)), ("Serial number", _e((check or {}).get("serial") or "not reported")),
        ("Firmware", _e((check or {}).get("firmware") or "not reported")),
        ("Device", f'<span class="mono">{_e(disk["path"])}</span>'),
        ("Capacity wiped", f"{human(wipe['size'])} ({wipe['size']:,} bytes, {wipe['size'] // 512:,} sectors)"),
        ("Drive type", _e(disk.get("kind"))),
    ]
    if smart is not None:
        r_, p_ = smart.get("reallocated") or 0, smart.get("pending") or 0
        tag = '<span class="tag t-ok">none</span>' if r_ == 0 and p_ == 0 else '<span class="tag t-bad">present</span>'
        rows_check.append(("Retired / pending sectors (SMART 5 / 197)", f"{r_} / {p_} &nbsp;{tag}"))
    else:
        rows_check.append(("Retired / pending sectors", f'<span class="tag t-warn">not checked</span> {_e((check or {}).get("smart_note"))}'))
    if hpa is not None:
        if hpa.get("present") and not hpa_removed:
            v = f'<span class="tag t-bad">present</span> {hpa["native_sectors"] - hpa["user_sectors"]:,} hidden sectors'
        elif hpa.get("present") and hpa_removed:
            v = f'<span class="tag t-ok">unlocked and wiped</span> {hpa["native_sectors"] - hpa["user_sectors"]:,} sectors'
        else:
            v = f'<span class="tag t-ok">none</span> user = native = {hpa["native_sectors"]:,} sectors'
        rows_check.append(("Host Protected Area (HPA)", v))
    else:
        rows_check.append(("Host Protected Area (HPA)", f'<span class="tag t-warn">not checked</span> {_e((check or {}).get("hpa_note"))}'))

    prow = []
    for p in wipe["log"]:
        if not p.get("verified"):
            v = '<span class="muted">-</span>'
        elif p.get("bad_regions", 0) == 0:
            v = '<span class="tag t-ok">0 mismatches</span>'
        else:
            v = f'<span class="tag t-bad">{p["bad_regions"]} bad regions</span>'
        prow.append(f"<tr><td>{p['pass']}</td><td class='mono'>{_e(p['pattern'])}</td>"
                    f"<td>{_dur(p['write_seconds'])}</td><td>{v}</td></tr>")
    passes = "".join(prow)

    evid = ""
    if ev_before:
        trs = []
        for b, a in zip(ev_before, ev_after):
            locs = ", ".join(f"{x['disk_offset']:,}" for x in b["extents"][:4]) + (" ..." if len(b["extents"]) > 4 else "")
            res = ('<span class="tag t-ok">overwritten - all zeros</span>' if a["all_zero"] and not a["original_found"]
                   else '<span class="tag t-bad">original data still present</span>' if a["original_found"]
                   else '<span class="tag t-warn">overwritten (not all zeros)</span>')
            trs.append(f"""<tr><td><strong>{_e(b['name'])}</strong><br><span class="muted">{b['size']:,} bytes</span><br>
              <span class="mono muted">SHA-256 {b['sha256']}</span></td>
              <td class="mono">byte offset {locs}<br><span class="muted">{len(b['extents'])} extent(s), {b['compared_bytes']:,} bytes confirmed on disk</span></td>
              <td class="mono hex">{_e(b['before_preview'])}<br><span class="muted">{_e(b['before_text'])}</span></td>
              <td class="mono hex">{_e(a['after_preview'])}<br>{res}</td></tr>""")
        evid = f"""<h2>Proof files</h2>
        <p class="muted">Before the wipe, each file's physical location was found and confirmed by reading the raw disk and
        comparing it byte-for-byte with the file. After the wipe, those same sectors were read again.</p>
        <table><tr><th>File</th><th>Location on disk</th><th>First bytes before</th><th>Same bytes after</th></tr>{''.join(trs)}</table>"""

    caveats = ""
    if issues or unknown:
        li = "".join(f"<li>{_e(i)}</li>" for i in issues) + "".join(f"<li>Not checked: {_e(u)}.</li>" for u in unknown)
        caveats = f"<h2>Areas outside the overwrite</h2><ul>{li}</ul>"

    doc = f"""<!doctype html><html lang="en"><head><meta charset="utf-8"><title>Wipe report - {_e(model)}</title><style>{CSS}</style></head>
<body><div class="page">
<div class="brand">DriveRecover {version} &middot; secure wipe report</div>
<h1>{_e(model)}</h1>
<div class="muted">Serial {_e((check or {}).get('serial') or 'not reported')} &middot; {_t(wipe['started'])} to {_t(wipe['finished'])} ({_dur(wipe['finished'] - wipe['started'])})</div>
<div class="verdict {vclass}"><div><strong>{_e(vtitle)}</strong><br>{_e(vtext)}</div></div>
<h2>Drive</h2><table>{''.join(f'<tr><th style="width:38%">{k}</th><td>{v}</td></tr>' for k, v in rows_check)}</table>
{caveats}
<h2>Method</h2>
<table><tr><th>Pass</th><th>Pattern</th><th>Write time</th><th>Read-back verification</th></tr>{passes}</table>
<p class="muted">Every pass wrote all {wipe['size'] // 512:,} sectors from the first to the last. Verification re-reads the whole drive
from the disk (bypassing the operating-system cache) and compares every byte with what was written.
Reference: NIST SP 800-88 - a single verified overwrite of all user-addressable locations satisfies "Clear" for hard drives.</p>
{evid}
<h2>System</h2><table>
<tr><th style="width:38%">Software</th><td>DriveRecover {version}</td></tr>
<tr><th>Computer</th><td>{_e(platform.node())} &middot; {_e(platform.platform())}</td></tr></table>
<p class="noprint muted" style="margin-top:30px">Print this page or save it as PDF (Ctrl+P) to keep a copy.</p>
</div></body></html>"""
    with open(path, "w", encoding="utf-8") as f:
        f.write(doc)
    return path
