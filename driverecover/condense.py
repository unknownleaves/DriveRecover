"""
Condense: reclaim space on a folder or network share (\\\\SERVER\\Share) by
  - removing duplicate files (byte-identical; one copy always kept)
  - shrinking photos (JPEG re-encode) and videos (H.264/H.265 re-encode)
  - compressing files in place (NTFS compression - lossless, files open normally)
  - packing old folders into .zip archives

Every change is verified before the original is replaced, timestamps are preserved,
and every action is written to a CSV log.
"""

import csv
import hashlib
import io
import os
import random
import re
import shutil
import subprocess
import tempfile
import threading
import time
import zipfile
import zlib
from collections import defaultdict

from .core import Cancelled, Rate, human

IS_WINDOWS = os.name == "nt"
NO_WINDOW = 0x08000000 if IS_WINDOWS else 0

PHOTO_EXT = {".jpg", ".jpeg"}
VIDEO_EXT = {".mp4", ".mov", ".m4v", ".mkv"}
MEDIA_EXT = PHOTO_EXT | VIDEO_EXT | {
    ".heic", ".heif", ".avif", ".webp", ".png", ".gif", ".avi", ".wmv", ".3gp", ".mts", ".m2ts", ".webm",
    ".mp3", ".aac", ".m4a", ".ogg", ".opus", ".flac"}
COMPRESSED_EXT = MEDIA_EXT | {
    ".zip", ".7z", ".rar", ".gz", ".bz2", ".xz", ".zst", ".cab", ".msi", ".iso", ".dmg",
    ".docx", ".xlsx", ".pptx", ".odt", ".ods", ".epub", ".jar", ".apk", ".pdf"}
SKIP_DIRS = {"$recycle.bin", "system volume information", "#recycle", "@eadir", "#snapshot", ".snapshot",
             "~snapshot", "@recycle", ".recycle", "recycler"}
TMP_SUFFIX = ".drtmp"
STALL_SECONDS = int(os.environ.get("DRIVERECOVER_STALL_SECONDS", "300"))
SKIP = threading.Event()   # set by the UI's "Skip this video"


class _Skip(Exception):
    pass

PHOTO_PRESETS = {
    "high": {"quality": 90, "max_side": None, "label": "High quality (looks identical)"},
    "balanced": {"quality": 85, "max_side": 4096, "label": "Balanced (max 4096 px)"},
    "small": {"quality": 80, "max_side": 3000, "label": "Smallest (max 3000 px)"},
}
VIDEO_CRF = {"h264": {"high": 20, "balanced": 23, "small": 26}, "h265": {"high": 24, "balanced": 27, "small": 30}}
# rough H.264 bitrates (bits/s) produced at the "high" preset, by vertical resolution
H264_TARGET = [(2160, 22e6), (1440, 13e6), (1080, 8e6), (720, 4.5e6), (0, 2.2e6)]
PRESET_SCALE = {"high": 1.0, "balanced": 0.65, "small": 0.45}


# --------------------------------------------------------------------- helpers
def resolve_path(p):
    """Mapped drive letters aren't visible to an elevated app: turn Z:\\x into \\\\server\\share\\x."""
    p = p.strip().strip('"')
    if IS_WINDOWS and re.match(r"^[A-Za-z]:", p) and not os.path.exists(p[:2] + "\\"):
        try:
            import winreg
            with winreg.OpenKey(winreg.HKEY_CURRENT_USER, rf"Network\{p[0].upper()}") as k:
                remote = winreg.QueryValueEx(k, "RemotePath")[0]
            return remote.rstrip("\\") + p[2:]
        except OSError:
            pass
    return p


def connect_share(root, user, password):
    """Windows: authenticate to \\\\server\\share for this session only (not saved). Uses
    WNetAddConnection2W so the password never appears on a command line (review finding F08)."""
    m = re.match(r"^(\\\\[^\\]+\\[^\\]+)", root)
    if not IS_WINDOWS or not m:
        raise ValueError("Credentials are only needed for Windows network paths like \\\\SERVER\\Share.")
    import ctypes
    from ctypes import wintypes

    class NETRESOURCEW(ctypes.Structure):
        _fields_ = [("dwScope", wintypes.DWORD), ("dwType", wintypes.DWORD),
                    ("dwDisplayType", wintypes.DWORD), ("dwUsage", wintypes.DWORD),
                    ("lpLocalName", wintypes.LPWSTR), ("lpRemoteName", wintypes.LPWSTR),
                    ("lpComment", wintypes.LPWSTR), ("lpProvider", wintypes.LPWSTR)]
    nr = NETRESOURCEW()
    nr.dwType = 1                       # RESOURCETYPE_DISK
    nr.lpRemoteName = m.group(1)
    mpr = ctypes.WinDLL("mpr")
    mpr.WNetAddConnection2W.argtypes = [ctypes.POINTER(NETRESOURCEW), wintypes.LPCWSTR, wintypes.LPCWSTR, wintypes.DWORD]
    rc = mpr.WNetAddConnection2W(ctypes.byref(nr), password, user or None, 4)   # CONNECT_TEMPORARY
    if rc != 0:
        msgs = {5: "Access denied - check the user name and password.",
                86: "The password is incorrect.", 1326: "The user name or password is incorrect.",
                53: "The server can't be found on the network.", 67: "That share name doesn't exist.",
                1219: "Windows is already connected to this server with a different user. Disconnect "
                      "it (net use * /delete) or use the same account."}
        raise ValueError(msgs.get(rc, f"Couldn't connect (Windows error {rc}): {ctypes.FormatError(rc).strip()}"))


_job = None


def _tie_to_app(proc):
    """Windows: put a child process in a job object that closes when DriveRecover exits, so a
    video encoder can never keep running (and keep files locked) after the app is gone."""
    global _job
    if not IS_WINDOWS:
        return
    try:
        import ctypes
        from ctypes import wintypes as wt
        k = ctypes.WinDLL("kernel32", use_last_error=True)
        k.CreateJobObjectW.restype = wt.HANDLE
        k.SetInformationJobObject.argtypes = [wt.HANDLE, ctypes.c_int, ctypes.c_void_p, wt.DWORD]
        k.AssignProcessToJobObject.argtypes = [wt.HANDLE, wt.HANDLE]
        if _job is None:
            job = k.CreateJobObjectW(None, None)

            class BASIC(ctypes.Structure):
                _fields_ = [("PerProcessUserTimeLimit", ctypes.c_int64), ("PerJobUserTimeLimit", ctypes.c_int64),
                            ("LimitFlags", wt.DWORD), ("MinimumWorkingSetSize", ctypes.c_size_t),
                            ("MaximumWorkingSetSize", ctypes.c_size_t), ("ActiveProcessLimit", wt.DWORD),
                            ("Affinity", ctypes.c_size_t), ("PriorityClass", wt.DWORD), ("SchedulingClass", wt.DWORD)]

            class IO(ctypes.Structure):
                _fields_ = [(n, ctypes.c_uint64) for n in ("r", "w", "o", "rb", "wb", "ob")]

            class EXT(ctypes.Structure):
                _fields_ = [("Basic", BASIC), ("Io", IO), ("ProcessMemoryLimit", ctypes.c_size_t),
                            ("JobMemoryLimit", ctypes.c_size_t), ("PeakProcessMemoryUsed", ctypes.c_size_t),
                            ("PeakJobMemoryUsed", ctypes.c_size_t)]
            info = EXT()
            info.Basic.LimitFlags = 0x2000   # JOB_OBJECT_LIMIT_KILL_ON_JOB_CLOSE
            k.SetInformationJobObject(job, 9, ctypes.byref(info), ctypes.sizeof(info))
            _job = job
        k.AssignProcessToJobObject(_job, int(proc._handle))
    except Exception:
        pass


def native_arm64():
    """True on ARM64 Windows - also when this (x64) app runs under emulation there, where
    IsWow64Process2 and the process environment report AMD64."""
    if not IS_WINDOWS:
        return False
    try:
        import winreg
        with winreg.OpenKey(winreg.HKEY_LOCAL_MACHINE,
                            r"SYSTEM\CurrentControlSet\Control\Session Manager\Environment") as k:
            if str(winreg.QueryValueEx(k, "PROCESSOR_ARCHITECTURE")[0]).upper() == "ARM64":
                return True
    except OSError:
        pass
    try:
        import ctypes
        from ctypes import wintypes as wt
        k = ctypes.WinDLL("kernel32")
        attrs = ctypes.c_int(0)
        # GetMachineTypeAttributes(IMAGE_FILE_MACHINE_ARM64): UserEnabled bit set only where ARM64 code runs
        if hasattr(k, "GetMachineTypeAttributes") and k.GetMachineTypeAttributes(wt.USHORT(0xAA64), ctypes.byref(attrs)) == 0:
            return bool(attrs.value & 1)
    except Exception:
        pass
    return False


def _bundled(name):
    import sys
    base = getattr(sys, "_MEIPASS", os.path.dirname(os.path.dirname(os.path.abspath(__file__))))
    p = os.path.join(base, name, "ffmpeg.exe")
    return p if os.path.exists(p) else None


_ff_cache = []


def _ffmpeg():
    if _ff_cache:
        return _ff_cache[0]
    ff = None
    if os.environ.get("DRIVERECOVER_FFMPEG"):
        ff = os.environ["DRIVERECOVER_FFMPEG"]
    elif native_arm64():
        ff = _bundled("ffmpeg-arm64")          # native ARM encoder: several times faster than emulated x64
    if not ff:
        try:
            import imageio_ffmpeg
            ff = imageio_ffmpeg.get_ffmpeg_exe()
        except Exception:
            ff = shutil.which("ffmpeg")
    _ff_cache.append(ff)
    return ff


HW_ENCODERS = {"h264": ["h264_nvenc", "h264_qsv", "h264_amf", "h264_mf"],
               "h265": ["hevc_nvenc", "hevc_qsv", "hevc_amf", "hevc_mf"]}
HW_NAMES = {"nvenc": "NVIDIA", "qsv": "Intel Quick Sync", "amf": "AMD", "mf": "Windows hardware encoder"}
HW_FACTOR = {"high": 0.62, "balanced": 0.47, "small": 0.34}   # target bitrate vs source
_hw_cache = {}


def _hw_args(enc):
    extra = {"nvenc": ["-preset", "p5", "-rc", "vbr"], "qsv": ["-preset", "medium"],
             "amf": ["-quality", "quality", "-rc", "vbr_peak"], "mf": ["-hw_encoding", "1", "-rate_control", "u_vbr"]}
    return extra[enc.split("_", 1)[1]]


def hardware_encoder(codec):
    """First graphics-hardware encoder that actually works on this PC (tested once, cached)."""
    if codec in _hw_cache:
        return _hw_cache[codec]
    found = None
    ff = _ffmpeg()
    if ff and os.environ.get("DRIVERECOVER_NO_HW") != "1":
        for enc in HW_ENCODERS[codec]:
            try:
                r = subprocess.run([ff, "-hide_banner", "-nostdin", "-loglevel", "error", "-f", "lavfi", "-i",
                                    "testsrc2=size=640x360:rate=30:duration=0.5", "-pix_fmt", "nv12", "-c:v", enc]
                                   + _hw_args(enc) + ["-b:v", "1M", "-f", "null", "-"],
                                   capture_output=True, creationflags=NO_WINDOW, timeout=60)
                if r.returncode == 0:
                    found = enc
                    break
            except Exception:
                continue
    _hw_cache[codec] = found
    return found


def engine_label(codec, engine):
    if engine == "hardware":
        enc = hardware_encoder(codec)
        if enc:
            return "Fast - " + HW_NAMES[enc.split("_", 1)[1]]
    return "Software (processor)" + (" - native ARM" if native_arm64() and _bundled("ffmpeg-arm64") and
                                     _ffmpeg() == _bundled("ffmpeg-arm64") else "")


def resolve_engine(codec, engine):
    if engine in ("auto", "hardware"):
        return "hardware" if hardware_encoder(codec) else "software"
    return "software"


def set_times(path, st):
    """Restore modified/accessed time (and creation time on Windows)."""
    try:
        os.utime(path, ns=(st.st_atime_ns, st.st_mtime_ns))
    except OSError:
        pass
    if IS_WINDOWS:
        try:
            import ctypes
            from ctypes import wintypes as wt
            k = ctypes.WinDLL("kernel32", use_last_error=True)
            k.CreateFileW.restype = wt.HANDLE
            k.CreateFileW.argtypes = [wt.LPCWSTR, wt.DWORD, wt.DWORD, ctypes.c_void_p, wt.DWORD, wt.DWORD, wt.HANDLE]
            ft = wt.FILETIME()
            v = int(st.st_ctime * 10_000_000) + 116444736000000000   # st_ctime = creation on Windows
            ft.dwLowDateTime, ft.dwHighDateTime = v & 0xFFFFFFFF, v >> 32
            h = k.CreateFileW(path, 0x100, 7, None, 3, 0x02000000, None)  # FILE_WRITE_ATTRIBUTES
            if h not in (None, wt.HANDLE(-1).value):
                k.SetFileTime(h, ctypes.byref(ft), None, None)
                k.CloseHandle(h)
        except Exception:
            pass


def _replace(path, new_path_or_bytes, st):
    """Write the new version next to the original, check it, then swap it in atomically."""
    tmp = path + TMP_SUFFIX
    if isinstance(new_path_or_bytes, (bytes, bytearray)):
        with open(tmp, "wb") as f:
            f.write(new_path_or_bytes)
            f.flush()
            os.fsync(f.fileno())
        expect = len(new_path_or_bytes)
    else:
        shutil.copyfile(new_path_or_bytes, tmp)
        expect = os.path.getsize(new_path_or_bytes)
    if os.path.getsize(tmp) != expect:
        os.remove(tmp)
        raise OSError("copy to the share was incomplete")
    os.replace(tmp, path)
    set_times(path, st)


# --------------------------------------------------------------------- scan
def walk(root, cancel, progress):
    files, n, nbytes = [], 0, 0
    stack = [root]
    while stack:
        if cancel.is_set():
            raise Cancelled()
        d = stack.pop()
        try:
            it = os.scandir(d)
        except OSError:
            continue
        with it:
            for e in it:
                try:
                    if e.is_dir(follow_symlinks=False):
                        if e.name.lower() not in SKIP_DIRS and not e.name.startswith("DriveRecover-"):
                            stack.append(e.path)
                    elif e.is_file(follow_symlinks=False):
                        if e.name.endswith(TMP_SUFFIX):
                            continue
                        st = e.stat(follow_symlinks=False)
                        files.append((e.path, st.st_size, st.st_mtime))
                        n += 1
                        nbytes += st.st_size
                        if n % 500 == 0:
                            progress({"phase": "listing", "files": n, "bytes": nbytes})
                except OSError:
                    continue
    return files


def _quick_hash(path, size):
    h = hashlib.blake2b(digest_size=16)
    with open(path, "rb") as f:
        h.update(f.read(65536))
        if size > 131072:
            f.seek(size - 65536)
            h.update(f.read(65536))
    return h.digest()


def _full_hash(path, cancel):
    h = hashlib.sha256()
    with open(path, "rb") as f:
        while True:
            if cancel.is_set():
                raise Cancelled()
            b = f.read(4 << 20)
            if not b:
                break
            h.update(b)
    return h.hexdigest()


def find_duplicates(files, cancel, progress):
    by_size = defaultdict(list)
    for p, s, m in files:
        if s >= 1024:
            by_size[s].append((p, s, m))
    cands = [g for g in by_size.values() if len(g) > 1]
    total = sum(len(g) for g in cands)
    done = 0
    groups = []
    for g in cands:
        qh = defaultdict(list)
        for f in g:
            try:
                qh[_quick_hash(f[0], f[1])].append(f)
            except OSError:
                pass
            done += 1
            if done % 50 == 0:
                progress({"phase": "duplicates", "done": done, "total": total})
        for sub in qh.values():
            if len(sub) < 2:
                continue
            fh = defaultdict(list)
            for f in sub:
                try:
                    fh[_full_hash(f[0], cancel)].append(f)
                except OSError:
                    pass
            for h, same in fh.items():
                if len(same) > 1:
                    # keep the oldest copy (ties: shortest path)
                    same.sort(key=lambda f: (f[2], len(f[0]), f[0]))
                    groups.append({"hash": h, "size": same[0][1], "keep": same[0][0],
                                   "remove": [f[0] for f in same[1:]]})
    return groups


def _probe(path):
    """Duration, bitrates, codecs, size, HDR/colour info - from ffmpeg's header read (fast, even over a LAN)."""
    ff = _ffmpeg()
    if not ff:
        return None
    r = subprocess.run([ff, "-hide_banner", "-nostdin", "-i", path], capture_output=True, text=True,
                       errors="replace", creationflags=NO_WINDOW, timeout=120)
    t = r.stderr
    m = re.search(r"Duration: (\d+):(\d+):([\d.]+)", t)
    if not m:
        return None
    dur = int(m.group(1)) * 3600 + int(m.group(2)) * 60 + float(m.group(3))
    br = re.search(r"bitrate: (\d+) kb/s", t)
    v = re.search(r"Stream #\S+.*?Video: (\w+)([^\n]*)", t)
    a = re.search(r"Stream #\S+.*?Audio: (\w+)([^\n]*)", t)
    if not v:
        return None
    vline = v.group(2)
    res = re.search(r"(\d{2,5})x(\d{2,5})", vline)
    w, h = (int(res.group(1)), int(res.group(2))) if res else (0, 0)
    vbr = re.search(r"(\d+) kb/s", vline)
    abr = re.search(r"(\d+) kb/s", a.group(2)) if a else None
    col = re.search(r"\((?:tv|pc), ([\w-]+)/([\w-]+)/([\w-]+)", vline)
    total = int(br.group(1)) * 1000 if br else 0
    audio = int(abr.group(1)) * 1000 if abr else (128000 if a else 0)
    vbits = int(vbr.group(1)) * 1000 if vbr else max(1, total - audio)
    rot = re.search(r"rotate\s*:\s*(-?\d+)|displaymatrix: rotation of (-?[\d.]+)", t)
    streams = [(k, c, rest) for k, c, rest in
               re.findall(r"Stream #0:\d+[^:\n]*: (Video|Audio|Subtitle|Data|Attachment): (\w+)([^\n]*)", t)]
    return {"streams": streams,"duration": dur, "bitrate": total, "vbitrate": vbits, "abitrate": audio, "vcodec": v.group(1),
            "width": w, "height": h, "short": min(w, h) if w and h else h,
            "hdr": any(x in vline for x in ("smpte2084", "arib-std-b67")),
            "color": {"space": col.group(1), "primaries": col.group(2), "trc": col.group(3)} if col else None,
            "acodec": a.group(1) if a else None}


# timed-metadata tracks phones and cameras add that hold no picture or sound (iPhone "mebx",
# QuickTime timecode "tmcd"); they're the only streams dropped on purpose, and the log says so
DROPPABLE_DATA = ("mebx", "tmcd")


def _stream_plan(info, fmt):
    """Map options that carry every stream DriveRecover can keep, or (None, reason) to keep the
    original untouched (review finding C01: never silently drop subtitles, tracks or telemetry)."""
    streams = info.get("streams") or []
    videos = [x for x in streams if x[0] == "Video"]
    if len(videos) > 1:
        what = "cover art" if any("attached pic" in x[2] for x in videos) else "more than one video track"
        return None, f"has {what} that re-encoding would drop - original kept", []
    maps = ["-map", "0:v:0", "-map", "0:a?"]
    dropped = []
    subs = [x for x in streams if x[0] == "Subtitle"]
    if subs:
        ok_sub = {"matroska": None, "mp4": {"mov_text"}, "mov": {"mov_text"}}[fmt]
        if ok_sub is not None and any(x[1] not in ok_sub for x in subs):
            return None, "has subtitles this container can't carry after re-encoding - original kept", []
        maps += ["-map", "0:s?", "-c:s", "copy"]
    if any(x[0] == "Attachment" for x in streams):
        if fmt != "matroska":
            return None, "has attachments - original kept", []
        maps += ["-map", "0:t?", "-c:t", "copy"]
    for x in streams:
        if x[0] == "Data":
            tag = re.search(r"\((\w{4})", x[2])
            tag = tag.group(1) if tag else x[1]
            if tag not in DROPPABLE_DATA:
                return None, f"has a data track ({tag}, e.g. GPS/telemetry) that can't be carried over - original kept", []
            dropped.append(tag)
    return maps, None, dropped


def _venc(info, codec, preset, max_short, engine="software"):
    """ffmpeg video options for a setting, or None if this video can't use it (HDR -> H.264)."""
    if info["hdr"] and codec == "h264":
        return None
    opts = []
    scale = 1.0
    if max_short and info["short"] and info["short"] > max_short:
        # limit the short side (works for landscape and portrait phone videos)
        opts += ["-vf", (f"scale=-2:{max_short}" if info["width"] >= info["height"] else f"scale={max_short}:-2")
                 + ":flags=lanczos"]
        scale = (max_short / info["short"]) ** 2
    hw = hardware_encoder(codec) if engine == "hardware" and not info["hdr"] else None
    if hw:
        # hardware encoders: target a bitrate below the source's (measured by the test clip anyway)
        t = max(300_000, int(info["vbitrate"] * HW_FACTOR[preset] * scale * (0.8 if codec == "h265" and info["vcodec"] == "h264" else 1.0)))
        opts += ["-c:v", hw] + _hw_args(hw) + ["-b:v", str(t), "-maxrate", str(int(t * 1.5)),
                                               "-bufsize", str(int(t * 2)), "-pix_fmt", "nv12"]
        return opts + (["-tag:v", "hvc1"] if codec == "h265" else [])
    crf = str(VIDEO_CRF[codec][preset])
    if codec == "h264":
        return opts + ["-c:v", "libx264", "-preset", "medium", "-crf", crf, "-pix_fmt", "yuv420p"]
    opts += ["-c:v", "libx265", "-preset", "medium", "-crf", crf, "-tag:v", "hvc1", "-x265-params", "log-level=error"]
    if info["hdr"] and info.get("color"):
        c = info["color"]
        return opts + ["-pix_fmt", "yuv420p10le", "-color_primaries", c["primaries"], "-color_trc", c["trc"],
                       "-colorspace", c["space"]]
    return opts + ["-pix_fmt", "yuv420p"]


def _sample_ratio(path, info, codec, preset, max_short, secs=3.0, cancel=None, engine="software"):
    """Encode a short clip from the middle of the video; return new/old video bitrate ratio."""
    ff = _ffmpeg()
    v = _venc(info, codec, preset, max_short, engine)
    if not ff or v is None or not info["vbitrate"]:
        return None
    secs = min(secs, max(1.0, info["duration"] - 0.5))
    start = max(0.0, info["duration"] / 2 - secs / 2)
    out = os.path.join(tempfile.gettempdir(), f"DriveRecover-sample-{os.getpid()}-{threading.get_ident()}.mkv")
    try:
        r = subprocess.run([ff, "-hide_banner", "-nostdin", "-y", "-ss", f"{start:.2f}", "-t", f"{secs:.2f}",
                            "-i", path, "-map", "0:v:0", "-an"] + v + ["-f", "matroska", out],
                           capture_output=True, creationflags=NO_WINDOW, timeout=600)
        if r.returncode != 0 or not os.path.exists(out):
            return None
        return (os.path.getsize(out) * 8 / secs) / info["vbitrate"]
    except subprocess.TimeoutExpired:
        return None
    finally:
        try:
            os.remove(out)
        except OSError:
            pass


def _target_bitrate(short_side, preset, codec):
    base = next(b for lim, b in H264_TARGET if short_side >= lim)
    return base * PRESET_SCALE[preset] * (0.6 if codec == "h265" else 1.0)


# APP segments Pillow writes itself from the arguments below; every other one is copied as-is
def _pillow_writes(name, payload):
    return ((name == "APP0" and payload.startswith(b"JFIF")) or
            (name == "APP1" and (payload.startswith(b"Exif") or payload.startswith(b"http://ns.adobe.com/xap/1.0/"))) or
            (name == "APP2" and payload.startswith(b"ICC_PROFILE")) or name == "APP14")


class _Bytes:
    def __init__(self, b):
        self.b, self.size = b, len(b)

    def read_at(self, off, n):
        return self.b[off:off + n]


def _splice_segments(jpeg, segments):
    """Insert raw APPn/COM segments after the header segments of a JPEG Pillow wrote."""
    if not segments:
        return jpeg
    i = 2
    while i + 4 <= len(jpeg) and jpeg[i] == 0xFF and (0xE0 <= jpeg[i + 1] <= 0xEF or jpeg[i + 1] == 0xFE):
        i += 2 + ((jpeg[i + 2] << 8) | jpeg[i + 3])
    raw = b"".join(b"\xFF" + bytes([0xFE if n == "COM" else 0xE0 + int(n[3:])]) + (len(d) + 2).to_bytes(2, "big") + d
                   for n, d in segments)
    return jpeg[:i] + raw + jpeg[i:]


def _encode_photo(data, preset):
    """Re-encode a JPEG keeping its metadata: EXIF, ICC, XMP (incl. extended), IPTC and every
    other APP segment, plus comments - copied verbatim (review finding C02). Returns (bytes, None) or (None, why)."""
    from PIL import Image
    from . import core
    p = PHOTO_PRESETS[preset]
    im = Image.open(io.BytesIO(data))
    im.load()
    if im.format != "JPEG":
        return None, "not a JPEG"
    end = core.p_jpeg(_Bytes(data), 0, len(data))
    if not end:
        return None, "couldn't read the JPEG structure"
    if data[end:].strip(b"\0\xff"):
        return None, "has extra data after the image (e.g. a motion photo's video) - kept"
    exif = im.info.get("exif")
    icc = im.info.get("icc_profile")
    xmp = im.info.get("xmp")
    keep = [(n, d) for n, d in getattr(im, "applist", []) if not _pillow_writes(n, d)]
    resized = False
    if p["max_side"] and max(im.size) > p["max_side"]:
        r = p["max_side"] / max(im.size)
        im = im.resize((max(1, round(im.size[0] * r)), max(1, round(im.size[1] * r))), Image.LANCZOS)
        resized = True
    if im.mode not in ("RGB", "L", "CMYK"):
        im = im.convert("RGB")
    # comment=b"": Pillow would otherwise re-add the first comment; all COM segments are spliced back verbatim
    kw = {"quality": p["quality"], "optimize": True, "progressive": True, "comment": b""}
    if exif:
        kw["exif"] = exif
    if icc:
        kw["icc_profile"] = icc
    if xmp:
        kw["xmp"] = xmp
    kw["subsampling"] = "keep" if not resized and preset == "high" else 2
    out = io.BytesIO()
    try:
        im.save(out, "JPEG", **kw)
    except (ValueError, OSError):
        kw["subsampling"] = 2
        out = io.BytesIO()
        im.save(out, "JPEG", **kw)
    new = _splice_segments(out.getvalue(), keep)
    chk = Image.open(io.BytesIO(new))
    chk.load()
    if chk.size != im.size:
        return None, "verification failed"
    for k, v in (("exif", exif), ("icc_profile", icc), ("xmp", xmp)):
        if v and chk.info.get(k) != v:
            return None, f"couldn't keep the photo's {k.upper().replace('_PROFILE', '')} metadata - kept"
    got = [(n, d) for n, d in chk.applist if not _pillow_writes(n, d)]
    if got != keep:
        return None, "couldn't keep all of the photo's metadata - kept"
    return new, None


def _compress_ratio(path, size):
    """Estimate how small the file gets with fast compression (sampled)."""
    try:
        with open(path, "rb") as f:
            if size > 262144:
                f.seek(size // 2 - 131072)
            b = f.read(262144)
        if not b:
            return 1.0
        return len(zlib.compress(b, 1)) / len(b)
    except OSError:
        return 1.0


def scan(root, archive_months=24, photo_preset="high", video_preset="high", video_codec="h264",
         progress=None, cancel=None, max_short=None, engine="auto", min_video_bytes=int(1.5 * 1024 ** 3)):
    cancel = cancel or threading.Event()
    progress = progress or (lambda d: None)
    root = resolve_path(root)
    if not os.path.isdir(root):
        os.listdir(root)            # raises the real reason (access denied, not found, ...)
        raise FileNotFoundError(root)
    t0 = time.time()
    files = walk(root, cancel, progress)
    space = SpaceIndex(root, files)
    total_bytes = sum(s for _, s, _ in files)
    res = {"root": root, "files": len(files), "bytes": total_bytes, "methods": {}, "started": t0}

    # duplicates
    groups = find_duplicates(files, cancel, progress)
    dup_bytes = sum(g["size"] * len(g["remove"]) for g in groups)
    dup_set = {p for g in groups for p in g["remove"]}
    res["methods"]["duplicates"] = {"count": sum(len(g["remove"]) for g in groups), "groups": len(groups),
                                    "estimate": dup_bytes, "items": groups,
                                    "examples": [{"keep": g["keep"], "remove": g["remove"][:3], "size": g["size"]}
                                                 for g in sorted(groups, key=lambda g: -g["size"] * len(g["remove"]))[:8]]}

    live = [f for f in files if f[0] not in dup_set]

    # photos: measure on a sample, extrapolate
    photos = [f for f in live if os.path.splitext(f[0])[1].lower() in PHOTO_EXT and f[1] >= 150_000]
    sample = random.Random(1).sample(photos, min(12, len(photos)))
    ratios = []
    for i, (p, s, m) in enumerate(sample):
        if cancel.is_set():
            raise Cancelled()
        progress({"phase": "photos", "done": i, "total": len(sample)})
        try:
            with open(p, "rb") as f:
                data = f.read()
            new, _ = _encode_photo(data, photo_preset)
            ratios.append(len(new) / len(data) if new and len(new) < 0.9 * len(data) else 1.0)
        except Exception:
            ratios.append(1.0)
    pr = sum(ratios) / len(ratios) if ratios else 1.0
    pbytes = sum(s for _, s, _ in photos)
    res["methods"]["photos"] = {"count": len(photos), "bytes": pbytes, "estimate": int(pbytes * (1 - pr)),
                                "items": [p for p, _, _ in photos], "sampled": len(sample)}

    # videos: probe each, then test-encode short clips to measure real savings per setting
    all_videos = [f for f in live if os.path.splitext(f[0])[1].lower() in VIDEO_EXT]
    videos = [f for f in all_videos if f[1] >= max(2_000_000, min_video_bytes)]
    below_min = len(all_videos) - len(videos)
    other_vids = sum(1 for f in live if os.path.splitext(f[0])[1].lower() in (".avi", ".wmv", ".3gp", ".mts", ".m2ts", ".webm"))
    has_ff = bool(_ffmpeg())
    infos, unreadable = {}, 0
    for i, (p, s_, m) in enumerate(videos):
        if cancel.is_set():
            raise Cancelled()
        progress({"phase": "videos", "done": i, "total": len(videos)})
        info = _probe(p) if has_ff else None
        if not info or not info["duration"]:
            unreadable += 1
            continue
        info["size"] = s_
        infos[p] = info
    # pick sample videos per source family (HEVC-like vs older codecs), largest first
    fam = lambda i: "efficient" if i["vcodec"] in ("hevc", "h265", "av1", "vp9") else "classic"
    groups = defaultdict(list)
    for p, i in infos.items():
        groups[fam(i)].append(p)
    samples = {g: sorted(ps, key=lambda p: -infos[p]["size"])[:(2 if len(ps) >= 6 else 1)] for g, ps in groups.items()}
    settings = [(c, q) for c in ("h264", "h265") for q in ("high", "balanced", "small")]
    ratios = {}   # (family, codec, preset) -> ratio
    n_tests = sum(len(v) for v in samples.values()) * len(settings)
    k = 0
    for g, ps in samples.items():
        for c, q in settings:
            vals = []
            for p in ps:
                if cancel.is_set():
                    raise Cancelled()
                progress({"phase": "video-test", "done": k, "total": n_tests})
                k += 1
                rr = _sample_ratio(p, infos[p], c, q, max_short, cancel=cancel, engine=resolve_engine(c, engine))
                if rr is not None:
                    vals.append(rr)
            ratios[(g, c, q)] = sum(vals) / len(vals) if vals else None
    matrix = {c: {} for c in ("h264", "h265")}
    for c, q in settings:
        est, n = 0, 0
        for p, i in infos.items():
            rr = ratios.get((fam(i), c, q))
            if rr is None or (i["hdr"] and c == "h264"):
                continue
            vshare = i["vbitrate"] * i["duration"] / 8
            saving = vshare * (1 - rr)
            if saving > 0.1 * i["size"]:
                est += int(saving * 0.9)     # slightly conservative
                n += 1
        matrix[c][q] = {"estimate": est, "count": n}
    sel = matrix[video_codec][video_preset]
    codecs = defaultdict(int)
    for i in infos.values():
        codecs[{"hevc": "HEVC/H.265", "h264": "H.264"}.get(i["vcodec"], i["vcodec"].upper())] += 1
    res["methods"]["videos"] = {"count": len(infos), "bytes": sum(i["size"] for i in infos.values()),
                                "estimate": sel["estimate"], "worth": sel["count"], "matrix": matrix,
                                "items": list(infos.keys()), "hdr": sum(1 for i in infos.values() if i["hdr"]),
                                "unreadable": unreadable, "ffmpeg": has_ff, "codecs": dict(codecs),
                                "other_formats": other_vids, "max_short": max_short,
                                "four_k": sum(1 for i in infos.values() if i["short"] >= 2000),
                                "below_min": below_min, "min_video_bytes": min_video_bytes,
                                "engine": engine, "engines": {c: engine_label(c, resolve_engine(c, engine)) for c in ("h264", "h265")},
                                "hardware": {c: bool(hardware_encoder(c)) for c in ("h264", "h265")},
                                "speed_note": _speed_note(infos)}

    # compress in place (NTFS): compressible, not-media files
    comp = [f for f in live if os.path.splitext(f[0])[1].lower() not in COMPRESSED_EXT and f[1] >= 65536]
    sample = random.Random(2).sample(comp, min(150, len(comp)))
    if sample:
        r = sum(_compress_ratio(p, s) * s for p, s, _ in sample) / max(1, sum(s for _, s, _ in sample))
    else:
        r = 1.0
    cbytes = sum(s for _, s, _ in comp)
    lznt_saving = max(0.0, (1 - r) * 0.75)       # NTFS's LZNT1 is weaker than zlib
    res["methods"]["compress"] = {"count": len(comp), "bytes": cbytes, "estimate": int(cbytes * lznt_saving),
                                  "items": [p for p, _, _ in comp], "available": IS_WINDOWS}

    # archives: top-level folders untouched for archive_months
    cutoff = time.time() - archive_months * 30.4 * 86400
    per_folder = defaultdict(lambda: [0, 0.0, 0, 0.0])   # bytes, newest mtime, files, est saved
    top = os.path.normpath(root)
    for p, s, m in live:
        rel = os.path.relpath(p, top)
        parts = rel.split(os.sep)
        if len(parts) < 2:
            continue
        pf = per_folder[os.path.join(top, parts[0])]
        pf[0] += s
        pf[1] = max(pf[1], m)
        pf[2] += 1
        ext = os.path.splitext(p)[1].lower()
        if ext not in COMPRESSED_EXT:
            pf[3] += s * (1 - r)
    folders = [{"path": k, "bytes": v[0], "files": v[2], "estimate": int(v[3]), "newest": v[1]}
               for k, v in per_folder.items() if v[1] < cutoff]
    worth = [f for f in folders if f["estimate"] > 0.05 * f["bytes"]]
    res["methods"]["archives"] = {"count": len(worth), "folders_old": len(folders),
                                  "estimate": sum(f["estimate"] for f in worth), "items": worth,
                                  "months": archive_months}
    res["seconds"] = time.time() - t0
    res["_space"] = space
    return res


# --------------------------------------------------------------------- space usage
class SpaceIndex:
    """Folder sizes including all subfolders, for the 'where does the space go' view."""

    def __init__(self, root, files):
        self.root = os.path.normpath(root)
        self.files = files                      # (path, size, mtime)
        self.size = defaultdict(int)            # folder -> bytes incl. subfolders
        self.count = defaultdict(int)           # folder -> files incl. subfolders
        self.direct = defaultdict(int)          # folder -> bytes of files directly inside
        self.children = defaultdict(set)
        for p, s, m in files:
            d = os.path.dirname(p)
            self.direct[d] += s
            while True:
                self.size[d] += s
                self.count[d] += 1
                if os.path.normcase(d) == os.path.normcase(self.root) or len(d) <= len(self.root):
                    break
                parent = os.path.dirname(d)
                if parent == d:
                    break
                self.children[parent].add(d)
                d = parent
        self.total = sum(s for _, s, _ in files)
        self.size[self.root] = self.total
        self.count[self.root] = len(files)

    def node(self, path=None, limit=200, top_files=15):
        path = os.path.normpath(path or self.root)
        kids = sorted(self.children.get(path, ()), key=lambda c: -self.size[c])
        prefix = path.rstrip("\\/") + os.sep
        inside = [f for f in self.files if f[0].startswith(prefix)] if path != self.root else self.files
        largest = sorted(inside, key=lambda f: -f[1])[:top_files]
        crumbs, d = [], path
        while True:
            crumbs.append({"path": d, "name": os.path.basename(d.rstrip("\\/")) or d})
            if os.path.normcase(d) == os.path.normcase(self.root) or len(d) <= len(self.root):
                break
            d = os.path.dirname(d)
        return {"path": path, "root": self.root, "size": self.size[path], "files": self.count[path],
                "total": self.total, "direct": self.direct.get(path, 0),
                "crumbs": list(reversed(crumbs)),
                "children": [{"path": c, "name": os.path.basename(c), "size": self.size[c],
                              "files": self.count[c]} for c in kids[:limit]],
                "more_children": max(0, len(kids) - limit),
                "largest": [{"path": p, "name": os.path.basename(p), "size": s, "folder": os.path.dirname(p),
                             "modified": m} for p, s, m in largest]}


def space_usage(root, progress=None, cancel=None):
    cancel = cancel or threading.Event()
    progress = progress or (lambda d: None)
    root = resolve_path(root)
    if not os.path.isdir(root):
        os.listdir(root)
        raise FileNotFoundError(root)
    return SpaceIndex(root, walk(root, cancel, progress))


# --------------------------------------------------------------------- apply
class Log:
    def __init__(self, folder):
        os.makedirs(folder, exist_ok=True)
        self.path = os.path.join(folder, f"Condense log - {time.strftime('%Y-%m-%d %H.%M.%S')}.csv")
        self.f = open(self.path, "w", newline="", encoding="utf-8")
        self.w = csv.writer(self.f)
        self.w.writerow(["time", "action", "path", "size_before", "size_after", "result"])

    def row(self, action, path, before, after, result):
        self.w.writerow([time.strftime("%Y-%m-%d %H:%M:%S"), action, path, before, after, result])
        self.f.flush()

    def close(self):
        self.f.close()


def apply(scan_res, methods, photo_preset="high", video_preset="high", video_codec="h264",
          log_dir=None, progress=None, cancel=None, max_short=None, engine="auto"):
    cancel = cancel or threading.Event()
    progress = progress or (lambda d: None)
    log = Log(log_dir or tempfile.gettempdir())
    out = {"log": log.path, "steps": {}, "saved": 0, "started": time.time()}
    M = scan_res["methods"]
    order = [m for m in ("duplicates", "photos", "videos", "compress", "archives") if m in methods]
    removed = set()
    try:
        for step_i, m in enumerate(order):
            fn = {"duplicates": _apply_dupes, "photos": _apply_photos, "videos": _apply_videos,
                  "compress": _apply_compress, "archives": _apply_archives}[m]
            st = {"done": 0, "saved": 0, "skipped": 0, "errors": [], "changed": 0}
            out["steps"][m] = st

            def prog(d, m=m, step_i=step_i):
                progress(dict(d, step=m, step_index=step_i, steps=len(order), saved_total=out["saved"] + st["saved"]))
            fn(M[m], st, log, prog, cancel, removed=removed, photo_preset=photo_preset,
               video_preset=video_preset, video_codec=video_codec, max_short=max_short, engine=engine)
            out["saved"] += st["saved"]
    finally:
        log.close()
        out["finished"] = time.time()
    return out


def _err(st, path, e):
    if len(st["errors"]) < 100:
        st["errors"].append(f"{path}: {e}")


def _same_file(a, b):
    """True if a and b are one file on disk, or if that can't be ruled out."""
    if os.path.normcase(os.path.abspath(a)) == os.path.normcase(os.path.abspath(b)):
        return True
    try:
        sa, sb = os.stat(a), os.stat(b)
    except OSError:
        return True
    if not sa.st_ino and not sb.st_ino:
        return False          # file system reports no IDs: paths differ, content hash decides
    return (sa.st_ino, sa.st_dev) == (sb.st_ino, sb.st_dev)


def _apply_dupes(meth, st, log, prog, cancel, removed, **kw):
    groups = meth["items"]
    total = sum(len(g["remove"]) for g in groups)
    for g in groups:
        if cancel.is_set():
            raise Cancelled()
        keep = g["keep"]
        try:
            if not os.path.exists(keep) or _full_hash(keep, cancel) != g["hash"]:
                st["skipped"] += len(g["remove"])
                continue
        except OSError as e:
            _err(st, keep, e)
            continue
        for p in g["remove"]:
            try:
                if _same_file(p, keep):
                    # the same file reached by a second path (alias, mapped twice, hard link):
                    # deleting it would delete the copy being kept (review finding C04)
                    st["skipped"] += 1
                    log.row("duplicate kept", p, g["size"], g["size"], f"same file as {keep} (another path to it)")
                elif os.path.getsize(p) == g["size"] and _full_hash(p, cancel) == g["hash"]:
                    os.remove(p)
                    removed.add(p)
                    st["saved"] += g["size"]
                    st["changed"] += 1
                    log.row("duplicate removed", p, g["size"], 0, f"identical to {keep}")
                else:
                    st["skipped"] += 1
                    log.row("duplicate kept", p, g["size"], g["size"], "changed since the scan")
            except OSError as e:
                _err(st, p, e)
            st["done"] += 1
            prog({"done": st["done"], "total": total, "current": p})


def _apply_photos(meth, st, log, prog, cancel, removed, photo_preset, **kw):
    items = [p for p in meth["items"] if p not in removed]
    for p in items:
        if cancel.is_set():
            raise Cancelled()
        try:
            s0 = os.stat(p)
            with open(p, "rb") as f:
                data = f.read()
            new, why = _encode_photo(data, photo_preset)
            if new is None or len(new) > 0.9 * len(data):
                st["skipped"] += 1
                log.row("photo kept", p, len(data), len(data), why or "already efficient")
            else:
                _replace(p, new, s0)
                st["saved"] += len(data) - len(new)
                st["changed"] += 1
                log.row("photo shrunk", p, len(data), len(new), PHOTO_PRESETS[photo_preset]["label"])
        except Exception as e:
            _err(st, p, e)
        st["done"] += 1
        prog({"done": st["done"], "total": len(items), "current": p})


def _apply_videos(meth, st, log, prog, cancel, removed, video_preset, video_codec, max_short=None,
                  engine="auto", **kw):
    ff = _ffmpeg()
    items = [p for p in meth["items"] if p not in removed]
    if not ff:
        st["errors"].append("ffmpeg is not available")
        return
    work = os.path.join(tempfile.gettempdir(), "DriveRecover-condense")
    os.makedirs(work, exist_ok=True)
    SKIP.clear()
    engine = resolve_engine(video_codec, engine)
    eng_label = engine_label(video_codec, engine)
    for i, p in enumerate(items):
        if cancel.is_set():
            raise Cancelled()
        ext = os.path.splitext(p)[1].lower()
        tmp = os.path.join(work, f"v{i}{ext}")
        try:
            s0 = os.stat(p)
            info = _probe(p)
            if not info:
                raise OSError("couldn't read the video")
            if shutil.disk_usage(work).free < s0.st_size * 1.2:
                raise OSError("not enough free space on this computer for the temporary copy")
            vcodec = _venc(info, video_codec, video_preset, max_short, engine)
            if vcodec is None:
                st["skipped"] += 1
                log.row("video kept", p, s0.st_size, s0.st_size, "HDR video - choose H.265 to shrink it and keep HDR")
                st["done"] += 1
                continue
            prog({"done": st["done"], "total": len(items), "current": p, "file_pct": 0, "testing": True})
            rr = _sample_ratio(p, info, video_codec, video_preset, max_short, cancel=cancel, engine=engine)
            if rr is not None and rr > 0.88:
                st["skipped"] += 1
                log.row("video kept", p, s0.st_size, s0.st_size, f"already efficient at these settings (test clip {rr:.0%})")
                st["done"] += 1
                prog({"done": st["done"], "total": len(items), "current": p, "file_pct": 0})
                continue
            acodec = ["-c:a", "copy"] if info["acodec"] in ("aac", "mp3") else ["-c:a", "aac", "-b:a", "192k"]
            fmt = {".mov": "mov", ".mp4": "mp4", ".m4v": "mp4", ".mkv": "matroska"}[ext]
            maps, why_keep, dropped = _stream_plan(info, fmt)
            if maps is None:
                st["skipped"] += 1
                log.row("video kept", p, s0.st_size, s0.st_size, why_keep)
                st["done"] += 1
                prog({"done": st["done"], "total": len(items), "current": p, "file_pct": 0})
                continue
            cmd = [ff, "-hide_banner", "-nostdin", "-y", "-i", p] + maps + [
                   "-map_metadata", "0", "-map_chapters", "0"] + vcodec + acodec
            if fmt in ("mov", "mp4"):
                cmd += ["-movflags", "+faststart+use_metadata_tags"]
            cmd += ["-progress", "pipe:1", "-nostats", "-f", fmt, tmp]
            proc = subprocess.Popen(cmd, stdout=subprocess.PIPE, stderr=subprocess.DEVNULL, text=True,
                                    creationflags=NO_WINDOW)
            _tie_to_app(proc)
            # watchdog: stop the encoder if it makes no progress (e.g. the network share stopped answering)
            state = {"last": time.time(), "t": -1.0, "stalled": False, "skipped": False}
            stop_watch = threading.Event()

            def watch():
                while not stop_watch.wait(5):
                    if SKIP.is_set():
                        state["skipped"] = True
                        proc.kill()
                        return
                    if time.time() - state["last"] > STALL_SECONDS:
                        state["stalled"] = True
                        proc.kill()
                        return
            threading.Thread(target=watch, daemon=True).start()
            speed = 0.0
            t0 = time.time()
            try:
                for line in proc.stdout:
                    if cancel.is_set():
                        proc.kill()
                        raise Cancelled()
                    k, _, val = line.strip().partition("=")
                    if k == "speed":
                        try:
                            speed = float(val.rstrip("x"))
                        except ValueError:
                            pass
                    elif k in ("out_time_us", "out_time_ms"):
                        try:
                            t = int(val) / 1e6
                        except ValueError:
                            continue
                        if t > state["t"]:
                            state["t"], state["last"] = t, time.time()
                        dur = info["duration"] or 1
                        rate = speed or (t / max(0.1, time.time() - t0))
                        prog({"done": st["done"], "total": len(items), "current": p, "file_size": s0.st_size,
                              "file_pct": min(100, t / dur * 100), "speed": round(rate, 2),
                              "file_eta": (dur - t) / rate if rate > 0 else None,
                              "engine": eng_label, "res": f"{info['width']}x{info['height']}"})
            finally:
                stop_watch.set()
            rc = proc.wait()
            if state["skipped"]:
                SKIP.clear()
                st["skipped"] += 1
                log.row("video kept", p, s0.st_size, s0.st_size, "skipped by you")
                raise _Skip()
            if state["stalled"]:
                raise OSError(f"the encoder made no progress for {STALL_SECONDS // 60} minutes "
                              "(network share not responding?) - original kept")
            if rc != 0:
                raise OSError("ffmpeg couldn't encode this video")
            new_size = os.path.getsize(tmp)
            chk = _probe(tmp)
            if not chk or abs(chk["duration"] - info["duration"]) > max(1.0, 0.01 * info["duration"]):
                raise OSError("the new video's length doesn't match - original kept")
            def kinds(i, k):
                return sum(1 for x in i.get("streams") or [] if x[0] == k)
            for k in ("Audio", "Subtitle", "Attachment"):
                if kinds(chk, k) != kinds(info, k):
                    raise OSError(f"the new video has {kinds(chk, k)} {k.lower()} track(s) instead of "
                                  f"{kinds(info, k)} - original kept")
            if new_size > 0.9 * s0.st_size:
                st["skipped"] += 1
                log.row("video kept", p, s0.st_size, s0.st_size, "already efficient")
            else:
                _replace(p, tmp, s0)
                st["saved"] += s0.st_size - new_size
                st["changed"] += 1
                log.row("video shrunk", p, s0.st_size, new_size,
                        f"{video_codec} {video_preset} ({eng_label})" + (f" max {max_short}p" if max_short else "")
                        + (f"; timed-metadata track(s) not kept: {', '.join(dropped)}" if dropped else ""))
        except Cancelled:
            raise
        except _Skip:
            pass
        except Exception as e:
            _err(st, p, e)
        finally:
            try:
                os.remove(tmp)
            except OSError:
                pass
        st["done"] += 1
        prog({"done": st["done"], "total": len(items), "current": p, "file_pct": 100})


def _speed_note(infos):
    total = sum(i["duration"] for i in infos.values())
    return {"total_seconds": total, "native_arm": native_arm64()}


def benchmark(codec="h264", engine="auto", seconds=2):
    """Encode a short 1080p test clip; returns (engine label, frames per second)."""
    ff = _ffmpeg()
    eng = resolve_engine(codec, engine)
    info = {"hdr": False, "short": 1080, "width": 1920, "height": 1080, "vbitrate": 8_000_000, "vcodec": "h264"}
    v = _venc(info, codec, "balanced", None, eng)
    t = time.time()
    r = subprocess.run([ff, "-hide_banner", "-nostdin", "-loglevel", "error", "-f", "lavfi", "-i",
                        f"testsrc2=size=1920x1080:rate=30:duration={seconds}"] + v + ["-f", "null", "-"],
                       capture_output=True, creationflags=NO_WINDOW, timeout=600)
    fps = seconds * 30 / (time.time() - t) if r.returncode == 0 else 0
    return engine_label(codec, eng), round(fps, 1), ff


def _compressed_size(path):
    import ctypes
    from ctypes import wintypes as wt
    hi = wt.DWORD()
    lo = ctypes.windll.kernel32.GetCompressedFileSizeW(path, ctypes.byref(hi))
    return (hi.value << 32) + lo


def _ntfs_compress(path, on=True):
    import ctypes
    from ctypes import wintypes as wt
    k = ctypes.WinDLL("kernel32", use_last_error=True)
    k.CreateFileW.restype = wt.HANDLE
    k.CreateFileW.argtypes = [wt.LPCWSTR, wt.DWORD, wt.DWORD, ctypes.c_void_p, wt.DWORD, wt.DWORD, wt.HANDLE]
    k.DeviceIoControl.argtypes = [wt.HANDLE, wt.DWORD, ctypes.c_void_p, wt.DWORD, ctypes.c_void_p,
                                  wt.DWORD, ctypes.POINTER(wt.DWORD), ctypes.c_void_p]
    h = k.CreateFileW(path, 0xC0000000, 1, None, 3, 0, None)
    if h in (None, wt.HANDLE(-1).value):
        raise OSError(f"couldn't open ({ctypes.get_last_error()})")
    try:
        fmt = ctypes.c_ushort(1 if on else 0)
        ret = wt.DWORD()
        if not k.DeviceIoControl(h, 0x9C040, ctypes.byref(fmt), 2, None, 0, ctypes.byref(ret), None):
            err = ctypes.get_last_error()
            raise OSError(err, "compression not supported here" if err in (1, 50, 87) else f"error {err}")
    finally:
        k.CloseHandle(h)


def _apply_compress(meth, st, log, prog, cancel, removed, **kw):
    if not IS_WINDOWS:
        st["errors"].append("In-place compression needs Windows and an NTFS share")
        return
    items = [p for p in meth["items"] if p not in removed]
    unsupported = 0
    for p in items:
        if cancel.is_set():
            raise Cancelled()
        try:
            s0 = os.stat(p)
            before = _compressed_size(p)
            _ntfs_compress(p, True)
            after = _compressed_size(p)
            set_times(p, s0)
            if after > before * 0.95:
                _ntfs_compress(p, False)   # not worth it for this file
                set_times(p, s0)
                st["skipped"] += 1
            else:
                st["saved"] += before - after
                st["changed"] += 1
                log.row("compressed in place", p, before, after, "NTFS compression")
        except OSError as e:
            if getattr(e, "errno", None) in (1, 50, 87):
                unsupported += 1
                if unsupported >= 3 and st["changed"] == 0:
                    st["errors"].append("The server's file system doesn't support compression "
                                        "(only NTFS shares do). Nothing was changed.")
                    return
            _err(st, p, e)
        st["done"] += 1
        prog({"done": st["done"], "total": len(items), "current": p})


COMPRESS_TYPES = None


def _apply_archives(meth, st, log, prog, cancel, removed, **kw):
    folders = meth["items"]
    for fo in folders:
        if cancel.is_set():
            raise Cancelled()
        src = fo["path"]
        zpath = src.rstrip("\\/") + ".zip"
        if os.path.exists(zpath):
            st["skipped"] += 1
            log.row("folder kept", src, fo["bytes"], fo["bytes"], f"{os.path.basename(zpath)} already exists")
            continue
        tmp = zpath + TMP_SUFFIX
        try:
            entries = []
            archived = []       # (path, size, mtime) of exactly what went into the zip
            with zipfile.ZipFile(tmp, "w", allowZip64=True) as z:
                for dp, dn, fn in os.walk(src):
                    isj = getattr(os.path, "isjunction", lambda x: False)
                    if any(os.path.islink(os.path.join(dp, x)) or isj(os.path.join(dp, x)) for x in dn + fn):
                        raise OSError("the folder contains links or junctions - kept as it is")
                    for n in fn:
                        fp = os.path.join(dp, n)
                        if fp in removed:
                            continue
                        fst = os.stat(fp)
                        arc = os.path.relpath(fp, os.path.dirname(src))
                        ctype = zipfile.ZIP_STORED if os.path.splitext(n)[1].lower() in COMPRESSED_EXT else zipfile.ZIP_DEFLATED
                        z.write(fp, arc, compress_type=ctype, compresslevel=6 if ctype == zipfile.ZIP_DEFLATED else None)
                        entries.append((arc, os.path.getsize(fp)))
                        archived.append((fp, fst.st_size, fst.st_mtime_ns))
                        if cancel.is_set():
                            raise Cancelled()
            # verify: every entry present, sizes match, CRCs check out
            with zipfile.ZipFile(tmp) as z:
                info = {i.filename: i.file_size for i in z.infolist()}
                bad = z.testzip()
            if bad or any(info.get(a.replace(os.sep, "/")) != s for a, s in entries):
                raise OSError(f"archive verification failed ({bad or 'size mismatch'})")
            zsize = os.path.getsize(tmp)
            if zsize > 0.95 * fo["bytes"]:
                os.remove(tmp)
                st["skipped"] += 1
                log.row("folder kept", src, fo["bytes"], fo["bytes"], "archive wouldn't save space")
            else:
                os.replace(tmp, zpath)
                # delete only files that are in the zip and unchanged since; anything added or
                # edited meanwhile stays (review finding C03 - no blanket rmtree)
                left = []
                for fp, size, mtime in archived:
                    try:
                        cur = os.stat(fp)
                        if cur.st_size == size and cur.st_mtime_ns == mtime:
                            os.remove(fp)
                        else:
                            left.append(fp)
                    except OSError:
                        left.append(fp)
                for dp, dn, fn in os.walk(src, topdown=False):
                    try:
                        os.rmdir(dp)        # only succeeds for folders that are now empty
                    except OSError:
                        pass
                st["saved"] += fo["bytes"] - zsize
                st["changed"] += 1
                log.row("folder archived", src, fo["bytes"], zsize,
                        zpath + (f"; {len(left)} file(s) changed during archiving were left in place" if left else ""))
        except Cancelled:
            try:
                os.remove(tmp)
            except OSError:
                pass
            raise
        except Exception as e:
            try:
                os.remove(tmp)
            except OSError:
                pass
            _err(st, src, e)
        st["done"] += 1
        prog({"done": st["done"], "total": len(folders), "current": src})
