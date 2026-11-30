"""
DriveRecover engine: read-only recovery (file carving), drive analysis, imaging and
verified secure wipe. Pure Python standard library; works on Windows, macOS and Linux.

Every long operation takes:
  progress(dict)  - called often with status fields for the UI
  cancel          - a threading.Event; set it to stop the operation cleanly
"""

import math
import errno
import os
import random
import re
import struct
import sys
import threading
import time
from collections import Counter

CHUNK = 16 * 1024 * 1024
ALIGN = 4096          # raw-device reads/writes are aligned to this (covers 512e and 4Kn drives)
SECTOR = 512
IS_WINDOWS = os.name == "nt"


class Cancelled(Exception):
    pass


def human(n):
    n = float(n)
    for unit in ("B", "KB", "MB", "GB", "TB"):
        if n < 1024 or unit == "TB":
            return f"{int(n)} B" if unit == "B" else f"{n:.1f} {unit}"
        n /= 1024


# --------------------------------------------------------------------------- I/O
class ReadError(OSError):
    """A region could not be read. Never treated as data (a failed read is not a block of zeros)."""

    def __init__(self, offset, length, why=""):
        super().__init__(f"read failed at byte {offset:,} ({length:,} bytes){': ' + why if why else ''}")
        self.offset, self.length = offset, length


class Source:
    """Read-only random access to a raw device or an image file."""

    def __init__(self, path, size=None):
        self.path = path
        self.fd = os.open(path, os.O_RDONLY | getattr(os, "O_BINARY", 0))
        self.size = size or self._size()
        self.bad_sectors = 0        # sectors read_at had to substitute with zeros

    def _pread(self, offset, length):
        os.lseek(self.fd, offset, os.SEEK_SET)
        return os.read(self.fd, length)

    def _size(self):
        try:
            size = os.lseek(self.fd, 0, os.SEEK_END)
            if size > 0:
                return size
        except OSError:
            pass
        # Some raw devices (Windows) don't report a size by seeking: probe for the end.
        lo, hi = 0, 1 << 46
        while hi - lo > ALIGN:
            mid = (lo + hi) // 2 // ALIGN * ALIGN
            try:
                os.lseek(self.fd, mid - ALIGN, os.SEEK_SET)
                ok = len(os.read(self.fd, ALIGN)) == ALIGN
            except OSError:
                ok = False
            lo, hi = (mid, hi) if ok else (lo, mid)
        return lo

    def read_at(self, offset, length):
        if offset >= self.size or length <= 0:
            return b""
        length = min(length, self.size - offset)
        start = offset // ALIGN * ALIGN
        end = min(-(-(offset + length) // ALIGN) * ALIGN, -(-self.size // SECTOR) * SECTOR)
        try:
            buf = self._pread(start, end - start)
        except OSError:
            buf = self.read_skip_bad(start, end - start)
        return buf[offset - start: offset - start + length]

    def read_exact(self, offset, length):
        """Read exactly `length` bytes or raise ReadError. Used where a substituted zero would be
        mistaken for real data (wipe verification): no zero-filling, no short results."""
        if offset < 0 or offset + length > self.size:
            raise ReadError(offset, length, "outside the device")
        start = offset // ALIGN * ALIGN
        end = min(-(-(offset + length) // ALIGN) * ALIGN, -(-self.size // SECTOR) * SECTOR)
        buf = bytearray()
        pos = start
        while pos < end:
            try:
                part = self._pread(pos, end - pos)
            except OSError as e:
                raise ReadError(offset, length, str(e)) from e
            if not part:
                break
            buf += part
            pos += len(part)
        out = bytes(buf[offset - start: offset - start + length])
        if len(out) != length:
            raise ReadError(offset, length, f"short read ({len(out):,} bytes)")
        return out

    def read_skip_bad(self, start, length):
        """Read sector by sector, substituting zeros for unreadable sectors (recovery/imaging only;
        counted in self.bad_sectors so callers can report it)."""
        out = bytearray()
        for s in range(start, start + length, SECTOR):
            try:
                part = self._pread(s, SECTOR)
                if len(part) < SECTOR and s + SECTOR <= self.size:
                    self.bad_sectors += 1
                out += part.ljust(SECTOR, b"\0")
            except OSError:
                self.bad_sectors += 1
                out += b"\0" * SECTOR
        return bytes(out)

    def close(self):
        try:
            os.close(self.fd)
        except OSError:
            pass

    def __enter__(self):
        return self

    def __exit__(self, *a):
        self.close()


class Rate:
    def __init__(self):
        self.t0 = time.time()

    def eta(self, done, total):
        el = time.time() - self.t0
        speed = done / el if el > 0.5 else 0
        left = (total - done) / speed if speed else None
        return speed, left


# ---------------------------------------------------------------- file parsers
# Each parser gets (src, offset, max_size) and returns the file length, or None.

class Lazy:
    """Bytes of a candidate file, read on demand in growing steps (never the whole max size)."""

    def __init__(self, src, off, maxsz, first=1 << 16):
        self.src, self.off, self.max = src, off, maxsz
        self.b = bytearray(src.read_at(off, min(first, maxsz)))
        self.step = max(first, 1 << 16)

    def more(self):
        if len(self.b) >= self.max:
            return False
        n = min(self.step, self.max - len(self.b))
        part = self.src.read_at(self.off + len(self.b), n)
        if not part:
            return False
        self.b += part
        self.step = min(self.step * 2, 8 << 20)
        return True

    def need(self, end):
        while len(self.b) < end:
            if not self.more():
                return False
        return True


def p_jpeg(src, off, maxsz):
    L = Lazy(src, off, maxsz)
    b = L.b
    i = 2
    while L.need(i + 2):
        if b[i] != 0xFF:
            return None
        m = b[i + 1]
        if m == 0xFF:
            i += 1
            continue
        if m in (0xD8, 0x01) or 0xD0 <= m <= 0xD7:
            i += 2
            continue
        if m == 0xD9:
            return i + 2          # end marker may be the very last 2 bytes available
        if not L.need(i + 4):
            return None
        seglen = (b[i + 2] << 8) | b[i + 3]
        if seglen < 2:
            return None
        i += 2 + seglen
        if m == 0xDA:  # entropy-coded scan data: jump between 0xFF bytes
            while True:
                j = b.find(b"\xff", i)
                if j == -1 or j + 1 >= len(b):
                    if not L.more():
                        return None
                    continue
                n = b[j + 1]
                if n == 0x00 or 0xD0 <= n <= 0xD7:
                    i = j + 2
                    continue
                if n == 0xFF:
                    i = j + 1
                    continue
                i = j
                break
    return None


def p_png(src, off, maxsz):
    i = 8
    while i + 12 <= maxsz:
        hdr = src.read_at(off + i, 8)
        if len(hdr) < 8:
            return None
        length = struct.unpack(">I", hdr[:4])[0]
        ctype = hdr[4:8]
        if not ctype.isalpha() or length > maxsz:
            return None
        i += 12 + length
        if ctype == b"IEND":
            return i
    return None


def p_gif(src, off, maxsz):
    L = Lazy(src, off, maxsz)
    b = L.b
    if not L.need(13):
        return None
    flags = b[10]
    i = 13 + (3 * 2 ** ((flags & 7) + 1) if flags & 0x80 else 0)
    while L.need(i + 1):
        c = b[i]
        if c == 0x3B:
            return i + 1
        if c == 0x21:
            i += 2
        elif c == 0x2C:
            if not L.need(i + 10):
                return None
            lf = b[i + 9]
            i += 10 + (3 * 2 ** ((lf & 7) + 1) if lf & 0x80 else 0) + 1
        else:
            return None
        while L.need(i + 1):
            n = b[i]
            i += 1 + n
            if n == 0:
                break
    return None


def p_pdf(src, off, maxsz):
    """Ends at the last %%EOF before the next PDF header (handles incremental updates),
    giving up 8 MB after the last %%EOF seen."""
    pos, last, block = 0, None, 1 << 20
    while pos < maxsz:
        buf = src.read_at(off + pos, min(block + 16, maxsz - pos))
        if not buf:
            break
        nxt = buf.find(b"%PDF-", 5 if pos == 0 else 0)
        scan = buf if nxt == -1 else buf[:nxt]
        e = scan.rfind(b"%%EOF")
        if e != -1:
            last = pos + e + 5
        if nxt != -1 or (last is not None and pos - last > (8 << 20)):
            break
        pos += block
    if last is None:
        return None
    tail = src.read_at(off + last, 2)
    for ch in tail:
        if ch in b"\r\n":
            last += 1
        else:
            break
    return last


def p_zip(src, off, maxsz):
    hdr = src.read_at(off, 30)
    if len(hdr) < 30:
        return None
    ver, flags, method = struct.unpack("<HHH", hdr[4:10])
    nlen, xlen = struct.unpack("<HH", hdr[26:30])
    if ver > 63 or method not in (0, 1, 6, 8, 9, 12, 14, 93, 95, 98, 99) or not 0 < nlen < 1024 or xlen > 4096:
        return None
    name = src.read_at(off + 30, nlen)
    if any(c < 0x20 for c in name):
        return None
    pos, block = 0, 4 << 20
    while pos < maxsz:
        buf = src.read_at(off + pos, min(block + 22, maxsz - pos))
        if len(buf) < 22:
            return None
        k = 0
        while True:
            e = buf.find(b"PK\x05\x06", k)
            if e == -1 or e + 22 > len(buf):
                break
            cd_size, cd_off, clen = struct.unpack("<IIH", buf[e + 12:e + 22])
            if cd_off + cd_size == pos + e:
                return pos + e + 22 + clen
            k = e + 4
        pos += block
    return None


def zip_kind(src, off, size):
    head = src.read_at(off, min(size, 1 << 20))
    tail = src.read_at(off + max(0, size - (1 << 20)), min(size, 1 << 20))
    blob = head + tail
    if b"word/" in blob:
        return "docx"
    if b"xl/" in blob:
        return "xlsx"
    if b"ppt/" in blob:
        return "pptx"
    if b"mimetypeapplication/epub" in blob:
        return "epub"
    if b"META-INF/MANIFEST.MF" in blob:
        return "jar"
    return "zip"


def p_riff(src, off, maxsz):
    hdr = src.read_at(off, 12)
    size = struct.unpack("<I", hdr[4:8])[0] + 8
    if hdr[8:12] not in (b"WAVE", b"AVI ", b"WEBP") or size > maxsz or size < 12:
        return None
    return size


def riff_kind(src, off, size):
    return {b"WAVE": "wav", b"AVI ": "avi", b"WEBP": "webp"}[src.read_at(off + 8, 4)]


def p_bmp(src, off, maxsz):
    hdr = src.read_at(off, 30)
    size = struct.unpack("<I", hdr[2:6])[0]
    dib = struct.unpack("<I", hdr[14:18])[0]
    if dib not in (12, 40, 52, 56, 108, 124) or not (54 <= size <= maxsz) or hdr[6:10] != b"\0\0\0\0":
        return None
    return size


MP4_BOXES = {b"ftyp", b"moov", b"mdat", b"free", b"skip", b"wide", b"uuid", b"meta",
             b"pdin", b"moof", b"mfra", b"styp", b"sidx", b"udta"}


def p_mp4(src, off, maxsz):
    i, seen_moov, seen_mdat = 0, False, False
    while i + 8 <= maxsz:
        hdr = src.read_at(off + i, 16)
        if len(hdr) < 8:
            break
        size, btype = struct.unpack(">I", hdr[:4])[0], hdr[4:8]
        if btype not in MP4_BOXES:
            break
        if size == 1:
            size = struct.unpack(">Q", hdr[8:16])[0]
        elif size == 0:
            return None
        if size < 8:
            break
        seen_moov |= btype == b"moov"
        seen_mdat |= btype == b"mdat"
        i += size
    if i and seen_moov and i <= maxsz:
        return i
    return None


def mp4_kind(src, off, size):
    brand = src.read_at(off + 8, 4)
    if brand.startswith(b"qt"):
        return "mov"
    if brand in (b"heic", b"heix", b"mif1", b"msf1"):
        return "heic"
    if brand.startswith(b"M4A"):
        return "m4a"
    return "mp4"


def p_sqlite(src, off, maxsz):
    hdr = src.read_at(off, 100)
    psz = struct.unpack(">H", hdr[16:18])[0]
    psz = 65536 if psz == 1 else psz
    pages = struct.unpack(">I", hdr[28:32])[0]
    if psz < 512 or psz & (psz - 1) or not pages:
        return None
    size = psz * pages
    return size if size <= maxsz else None


def p_ole(src, off, maxsz):
    """Legacy Office .doc/.xls/.ppt (Compound File)."""
    hdr = src.read_at(off, 512)
    sector_shift = struct.unpack("<H", hdr[30:32])[0]
    if sector_shift not in (9, 12):
        return None
    ssz = 1 << sector_shift
    n_fat = struct.unpack("<I", hdr[44:48])[0]
    # Read the FAT sectors listed in the header DIFAT (first 109) to find the highest used sector.
    difat = struct.unpack("<109I", hdr[76:512])
    highest = 0
    for fs in difat[:n_fat]:
        if fs >= 0xFFFFFFFA:
            continue
        highest = max(highest, fs)
        fat = src.read_at(off + (fs + 1) * ssz, ssz)
        for idx, v in enumerate(struct.unpack(f"<{ssz // 4}I", fat)):
            if v != 0xFFFFFFFF:
                highest = max(highest, idx + (difat.index(fs)) * (ssz // 4))
    size = (highest + 2) * ssz
    return size if size <= maxsz else None


def ole_kind(src, off, size):
    blob = src.read_at(off, min(size, 1 << 20)).replace(b"\0", b"")
    if b"WordDocument" in blob:
        return "doc"
    if b"Workbook" in blob or b"Book" in blob:
        return "xls"
    if b"PowerPoint" in blob:
        return "ppt"
    if b"__substg1.0_" in blob:
        return "msg"
    return "ole"


def p_mp3(src, off, maxsz):
    hdr = src.read_at(off, 10)
    tag = ((hdr[6] & 0x7F) << 21) | ((hdr[7] & 0x7F) << 14) | ((hdr[8] & 0x7F) << 7) | (hdr[9] & 0x7F)
    i = 10 + tag
    rates = [0, 32, 40, 48, 56, 64, 80, 96, 112, 128, 160, 192, 224, 256, 320, 0]
    srs = [44100, 48000, 32000, 0]
    frames = 0
    while i + 4 <= maxsz:
        h = src.read_at(off + i, 4)
        if len(h) < 4 or h[0] != 0xFF or (h[1] & 0xE0) != 0xE0:
            break
        br, sr = rates[h[2] >> 4], srs[(h[2] >> 2) & 3]
        if not br or not sr or (h[1] & 0x18) != 0x18 or (h[1] & 0x06) != 0x02:
            break  # only MPEG-1 Layer III handled
        i += 144000 * br // sr + ((h[2] >> 1) & 1)
        frames += 1
    if frames < 10:
        return None
    if src.read_at(off + i, 3) == b"TAG":
        i += 128
    return i


# name, header regex, parser, extension or kind-function, max size
SIGNATURES = [
    ("jpg",  rb"\xFF\xD8\xFF[\xDB\xE0-\xEF\xFE]", p_jpeg,   "jpg",     64 << 20),
    ("png",  rb"\x89PNG\r\n\x1a\n",              p_png,    "png",     128 << 20),
    ("gif",  rb"GIF8[79]a",                       p_gif,    "gif",     64 << 20),
    ("bmp",  rb"BM....\x00\x00\x00\x00",          p_bmp,    "bmp",     256 << 20),
    ("pdf",  rb"%PDF-1\.[0-9]|%PDF-2\.0",         p_pdf,    "pdf",     512 << 20),
    ("zip",  rb"PK\x03\x04[\x0a\x14\x2d]\x00",    p_zip,    zip_kind,  1 << 30),
    ("ole",  rb"\xD0\xCF\x11\xE0\xA1\xB1\x1A\xE1", p_ole,   ole_kind,  512 << 20),
    ("riff", rb"RIFF....(?:WAVE|AVI |WEBP)",      p_riff,   riff_kind, 4 << 30),
    ("mp4",  rb"(?<=\x00\x00\x00[\x0c-\x40])ftyp",     p_mp4,    mp4_kind,  8 << 30),
    ("mp3",  rb"ID3[\x02-\x04]\x00",              p_mp3,    "mp3",     64 << 20),
    ("sqlite", rb"SQLite format 3\x00",           p_sqlite, "sqlite",  2 << 30),
]

# Friendly --types names mapped to signature groups
TYPE_ALIASES = {"jpeg": "jpg", "docx": "zip", "xlsx": "zip", "pptx": "zip", "doc": "ole",
                "xls": "ole", "ppt": "ole", "wav": "riff", "avi": "riff", "webp": "riff",
                "mov": "mp4", "heic": "mp4", "m4a": "mp4", "db": "sqlite"}




def resolve_types(types):
    if not types:
        return SIGNATURES
    wanted = {TYPE_ALIASES.get(t.strip().lower(), t.strip().lower()) for t in types}
    return [s for s in SIGNATURES if s[0] in wanted]


TYPE_GROUPS = {
    "Photos": {"jpg", "png", "gif", "bmp", "webp", "heic"},
    "Documents": {"pdf", "docx", "xlsx", "pptx", "doc", "xls", "ppt", "epub", "msg"},
    "Videos": {"mp4", "mov", "avi"},
    "Audio": {"mp3", "wav", "m4a"},
}


def group_of(ext):
    for g, exts in TYPE_GROUPS.items():
        if ext in exts:
            return g
    return "Other"


# ---------------------------------------------------------------------- analyze
CLASSES = ("data", "random", "zero", "wiped")


def classify(block):
    if not block.strip(b"\0"):
        return "zero"
    if block.count(block[0]) == len(block):
        return "wiped"
    for p in (2, 3, 4, 8, 16):
        if block == block[:p] * (len(block) // p) + block[:len(block) % p]:
            return "wiped"
    counts = Counter(block)
    n = len(block)
    ent = -sum(c / n * math.log2(c / n) for c in counts.values())
    return "random" if ent > 7.9 else "data"


def verdict(stats):
    total = sum(stats.values()) or 1
    data, rnd, wiped = stats["data"] / total, stats["random"] / total, stats["wiped"] / total
    if stats["data"] + stats["random"] == 0:
        return ("none", "Nothing to recover.",
                "Every sampled block is zeros or a wipe pattern. The drive has been wiped or "
                "TRIMmed, and no tool can recover overwritten data.")
    if stats["data"] == 0 and rnd > 0.9:
        return ("encrypted", "Looks encrypted or randomly wiped.",
                "Almost every block is random-looking. If this is a BitLocker / FileVault / LUKS "
                "drive, unlock it first and recover from the unlocked volume.")
    msg = f"Structured data remains on about {data * 100:.0f}% of the drive."
    if wiped > 0.005:
        msg += " Some regions were overwritten with wipe patterns; files stored there can't be recovered by any tool."
    level = "good" if data > 0.05 else "some"
    title = "Good chance of recovery." if level == "good" else "Some data may be recoverable."
    return (level, title, msg)


def analyze(path, size=None, buckets=600, samples=20000, progress=None, cancel=None):
    """Sample the drive. Returns stats, a per-bucket class map and a verdict."""
    cancel = cancel or threading.Event()
    progress = progress or (lambda d: None)
    with Source(path, size) as src:
        per = max(1, samples // buckets)
        span = src.size / buckets
        stats = Counter({k: 0 for k in CLASSES})
        cmap = []
        rate = Rate()
        for b in range(buckets):
            if cancel.is_set():
                raise Cancelled()
            local = Counter()
            for k in range(per):
                off = int(b * span + (k + 0.5) * span / per) // ALIGN * ALIGN
                blk = src.read_at(off, 4096)
                if not blk:
                    continue
                c = classify(blk)
                local[c] += 1
                stats[c] += 1
            if local["data"] >= per * 0.25:
                cmap.append("data")
            elif local:
                cmap.append(local.most_common(1)[0][0])
            else:
                cmap.append("zero")
            if b % 4 == 3 or b == buckets - 1:
                done = int((b + 1) * span)
                speed, left = rate.eta(b + 1, buckets)
                progress({"phase": "analyze", "done": done, "total": src.size,
                          "pct": (b + 1) / buckets * 100, "eta": left,
                          "stats": dict(stats), "map": list(cmap)})
        level, title, msg = verdict(stats)
        return {"size": src.size, "stats": dict(stats), "map": cmap,
                "verdict": {"level": level, "title": title, "message": msg}}


# ------------------------------------------------------------------------ carve
def carve(path, out_dir, size=None, types=None, min_size=128, nested=False, start=0,
          progress=None, on_file=None, cancel=None):
    cancel = cancel or threading.Event()
    progress = progress or (lambda d: None)
    on_file = on_file or (lambda d: None)
    sigs = resolve_types(types)
    if not sigs:
        raise ValueError("No known file types selected.")
    combined = re.compile(b"|".join(b"(" + s[1] + b")" for s in sigs), re.DOTALL)
    out = os.path.abspath(out_dir)
    os.makedirs(out, exist_ok=True)
    found = Counter()
    total_bytes = 0
    with Source(path, size) as src, open(os.path.join(out, "recovery_log.csv"), "a") as log:
        if log.tell() == 0:
            log.write("file,type,offset,size,written,status\n")
        skip_until = 0
        overlap = 64
        rate = Rate()
        pos = start
        while pos < src.size:
            if cancel.is_set():
                break
            back = 4 if pos >= 4 else 0
            chunk = src.read_at(pos - back, CHUNK + overlap + back)
            base = pos - back
            if not chunk:
                break
            for m in combined.finditer(chunk):
                if cancel.is_set():
                    break
                name = sigs[m.lastindex - 1][0]
                off = base + m.start() - (4 if name == "mp4" else 0)
                if off >= pos + CHUNK:
                    break
                if off < pos:
                    continue
                if off < skip_until and not nested:
                    continue
                name, _, parser, kind, maxsz = sigs[m.lastindex - 1]
                try:
                    fsize = parser(src, off, min(maxsz, src.size - off))
                except (struct.error, IndexError, ValueError, KeyError, OverflowError):
                    fsize = None
                if not fsize or fsize < min_size:
                    continue
                ext = kind(src, off, fsize) if callable(kind) else kind
                rel = f"{ext}/{found[ext]:06d}_{off:012x}.{ext}"
                os.makedirs(os.path.join(out, ext), exist_ok=True)
                # copy to a temporary name; only a complete, fully readable copy gets the real name
                bad_before = src.bad_sectors
                written = 0
                tmp = os.path.join(out, rel + ".partial")
                with open(tmp, "wb") as f:          # our own temp name; the final name is never overwritten
                    left, o = fsize, off
                    while left:
                        part = src.read_at(o, min(left, CHUNK))
                        if not part:
                            break
                        f.write(part)
                        o += len(part)
                        left -= len(part)
                        written += len(part)
                intact = written == fsize and src.bad_sectors == bad_before
                if not intact:
                    rel = f"{ext}/{found[ext]:06d}_{off:012x}_incomplete.{ext}"
                stem, dot, x = rel.rpartition(".")
                k = 1
                while os.path.exists(os.path.join(out, rel)):    # resumed run: keep both
                    k += 1
                    rel = f"{stem}_{k}.{x}"
                os.replace(tmp, os.path.join(out, rel))
                why = "ok" if intact else ("unreadable sectors filled with zeros" if written == fsize else "truncated")
                log.write(f"{rel},{ext},{off},{fsize},{written},{why}\n")
                log.flush()
                found[ext] += 1
                total_bytes += written
                skip_until = max(skip_until, off + fsize)
                speed, left = rate.eta(off - start, src.size - start)
                progress({"phase": "carve", "done": off, "total": src.size,
                          "pct": off / src.size * 100, "speed": speed, "eta": left,
                          "found": sum(found.values()), "bytes": total_bytes, "by_type": dict(found)})
                on_file({"file": rel, "path": os.path.join(out, rel), "ext": ext,
                         "group": group_of(ext), "offset": off, "size": written,
                         "intact": intact})
            pos += CHUNK
            done = min(pos, src.size)
            speed, left = rate.eta(done - start, src.size - start)
            progress({"phase": "carve", "done": done, "total": src.size,
                      "pct": done / src.size * 100, "speed": speed, "eta": left,
                      "found": sum(found.values()), "bytes": total_bytes,
                      "by_type": dict(found)})
    return {"found": sum(found.values()), "by_type": dict(found), "bytes": total_bytes,
            "out": out, "cancelled": cancel.is_set(), "resume_at": pos}


# ------------------------------------------------------------------------ image
def make_image(path, dest, size=None, progress=None, cancel=None):
    """Sector-by-sector copy. Written to <dest>.partial and renamed only once complete, so an
    interrupted run never leaves something that looks like a finished image. Unreadable sectors
    are zero-filled (as ddrescue does) and counted in the result."""
    cancel = cancel or threading.Event()
    progress = progress or (lambda d: None)
    if os.path.abspath(dest) == os.path.abspath(path):
        raise ValueError("The image can't be written onto the source.")
    if os.path.exists(dest):
        if not os.path.isfile(dest):
            raise ValueError("The image destination must be a file, not a drive or folder.")
        try:
            if os.path.samefile(dest, path):
                raise ValueError("The image can't be written onto the source.")
        except OSError:
            pass
    tmp = dest + ".partial"
    bad = 0
    ok = False
    try:
        with Source(path, size) as src, open(tmp, "wb") as f:
            rate = Rate()
            off = 0
            while off < src.size:
                if cancel.is_set():
                    raise Cancelled()
                n = min(CHUNK, src.size - off)
                try:
                    data = src._pread(off, -(-n // SECTOR) * SECTOR)[:n]
                    if len(data) < n:
                        raise OSError
                except OSError:
                    data = src.read_skip_bad(off, -(-n // SECTOR) * SECTOR)[:n]
                    bad += 1
                f.write(data.ljust(n, b"\0"))
                off += n
                speed, left = rate.eta(off, src.size)
                progress({"phase": "image", "done": off, "total": src.size,
                          "pct": off / src.size * 100, "speed": speed, "eta": left,
                          "bad_chunks": bad})
            f.flush()
            os.fsync(f.fileno())
            res = {"size": src.size, "bad_chunks": bad, "bad_sectors": src.bad_sectors, "dest": dest}
        os.replace(tmp, dest)
        ok = True
        return res
    finally:
        if not ok:
            try:
                os.remove(tmp)
            except OSError:
                pass


# ------------------------------------------------------------------------- wipe
PASS_PATTERNS = [b"\x00", b"\xFF", "random", b"\x55", b"\xAA", "random", b"\x92\x49\x24"]


def pattern_name(p):
    return "random" if p == "random" else "0x" + p.hex().upper()


def pass_plan(passes, final_zero=False):
    plan = [PASS_PATTERNS[i % len(PASS_PATTERNS)] for i in range(passes)]
    if final_zero and passes > 1:
        plan[-1] = b"\x00"
    return plan


def _buffer(pattern, length, rng):
    if pattern == "random":
        return rng.randbytes(length)
    return (pattern * (length // len(pattern) + 1))[:length]


# fsync on some raw devices just isn't supported (not an I/O failure)
_FLUSH_UNSUPPORTED = {getattr(errno, n) for n in ("EINVAL", "ENOTSUP", "EOPNOTSUPP", "ENOTTY", "EROFS")
                      if hasattr(errno, n)}


def _flush(fd):
    """Push written data to the device. Returns "ok" or "unsupported"; a real I/O error raises,
    because a wipe whose writes may not have reached the disk must not be reported as done."""
    try:
        os.fsync(fd)
        return "ok"
    except OSError as e:
        if e.errno in _FLUSH_UNSUPPORTED or getattr(e, "winerror", None) in (1, 50, 87):
            return "unsupported"
        raise


def _drop_cache(fd):
    """Make the next read come from the disk, not the OS cache (Linux block devices/files).
    Windows physical-drive handles and macOS /dev/rdisk are uncached already."""
    try:
        os.fsync(fd)
    except OSError:
        pass   # read-only handle: nothing of ours to flush
    if hasattr(os, "posix_fadvise"):
        try:
            os.posix_fadvise(fd, 0, 0, os.POSIX_FADV_DONTNEED)
        except OSError:
            pass


def wipe(path, passes=1, verify=True, size=None, progress=None, cancel=None,
         verify_each=False, final_zero=False):
    """Overwrite every byte `passes` times and read back to verify (the final pass, or every
    pass with verify_each). The caller handles confirmation and taking the disk offline.
    Returns a per-pass log for the wipe report."""
    if not 1 <= passes <= 35:
        raise ValueError("passes must be 1-35")
    cancel = cancel or threading.Event()
    progress = progress or (lambda d: None)
    with Source(path, size) as s:
        total = s.size
    if total <= 0:
        raise ValueError("Target size is 0.")
    plan = pass_plan(passes, final_zero)
    seed = int.from_bytes(os.urandom(8), "little")
    verify_set = set(range(1, len(plan) + 1)) if verify_each else ({len(plan)} if verify else set())
    steps = len(plan) + len(verify_set)
    done_steps = 0
    rate = Rate()
    log = []
    started = time.time()

    def expected(pat, rng, ln, fixed):
        return fixed[:ln] if fixed is not None else rng.randbytes(ln)

    for n, pat in enumerate(plan, 1):
        entry = {"pass": n, "pattern": pattern_name(pat), "bytes": total}
        t0 = time.time()
        fixed = None if pat == "random" else _buffer(pat, CHUNK, None)
        rng = random.Random(seed + n)
        fd = os.open(path, os.O_WRONLY | getattr(os, "O_BINARY", 0))
        try:
            os.lseek(fd, 0, os.SEEK_SET)
            off = 0
            while off < total:
                if cancel.is_set():
                    raise Cancelled()
                ln = min(CHUNK, total - off)
                buf = expected(pat, rng, ln, fixed)
                w = 0
                while w < ln:
                    n_w = os.write(fd, buf[w:])
                    if n_w <= 0:
                        raise OSError(f"the drive stopped accepting writes at byte {off + w:,}")
                    w += n_w
                off += ln
                overall = (done_steps * total + off) / (steps * total)
                speed, left = rate.eta(overall, 1.0)
                progress({"phase": "wipe", "pass": n, "passes": len(plan), "pattern": entry["pattern"],
                          "done": off, "total": total, "pct": overall * 100, "eta": left, "log": log})
            entry["flush"] = _flush(fd)
            _drop_cache(fd)
        finally:
            os.close(fd)
        done_steps += 1
        entry["write_seconds"] = round(time.time() - t0, 1)

        if n in verify_set:
            t1 = time.time()
            rng = random.Random(seed + n)
            bad = unreadable = 0
            first_bad = None
            with Source(path, total) as src:
                _drop_cache(src.fd)
                off = 0
                while off < total:
                    if cancel.is_set():
                        raise Cancelled()
                    ln = min(CHUNK, total - off)
                    want = expected(pat, rng, ln, fixed)   # always advance the pattern stream
                    try:
                        got = src.read_exact(off, ln)
                    except ReadError:
                        got = None
                        unreadable += 1
                    if got != want:
                        bad += 1
                        first_bad = off if first_bad is None else first_bad
                    off += ln
                    overall = (done_steps * total + off) / (steps * total)
                    speed, left = rate.eta(overall, 1.0)
                    progress({"phase": "verify", "pass": n, "passes": len(plan), "pattern": entry["pattern"],
                              "done": off, "total": total, "pct": overall * 100, "eta": left, "log": log})
            done_steps += 1
            entry["verified"] = True
            entry["bad_regions"] = bad
            entry["unreadable_regions"] = unreadable
            entry["first_bad_offset"] = first_bad
            entry["verify_seconds"] = round(time.time() - t1, 1)
        else:
            entry["verified"] = False
        log.append(entry)

    bad_total = sum(e.get("bad_regions", 0) for e in log)
    unreadable_total = sum(e.get("unreadable_regions", 0) for e in log)
    # "verified": every byte was read back and matched. "completed_unverified": written, never read
    # back - not proof of anything. "failed": some region didn't read back as written (or at all).
    status = "failed" if bad_total else ("verified" if verify_set else "completed_unverified")
    return {"size": total, "passes": len(plan), "verified": bool(verify_set), "verify_each": verify_each,
            "bad_regions": bad_total, "unreadable_regions": unreadable_total, "status": status,
            "ok": status == "verified", "log": log,
            "final_pattern": log[-1]["pattern"], "started": started, "finished": time.time()}
