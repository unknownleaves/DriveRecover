"""
Free-space wipe: overwrite every free cluster of a mounted volume (where deleted files
still live) without touching existing files.

Steps
  1. fill    - write files of random data into a temp folder until the volume is full
               (random, so NTFS compression / SSD controllers can't shrink it)
  2. verify  - read the fill back with OS caching bypassed and compare
  3. names   - NTFS: while the volume is full, create tiny files so freed file-table (MFT)
               records - which keep deleted file names and tiny files - get reused
  4. cleanup - delete everything that was created
  5. trim    - SSDs: tell the drive all free space is unused (TRIM)

If the app is closed mid-way, the temp folder is removed at the next run.
"""

import errno
import os
import re
import random
import shutil
import subprocess
import threading
import time

from .core import Cancelled, Rate

TMP_NAME = "DriveRecover-FreeSpaceWipe.tmp"
FILE_MAX = 1 << 30          # 1 GiB per fill file (FAT32-safe)
BLOCK = 4 << 20             # 4 MiB writes
FULL_ERRNOS = {errno.ENOSPC, getattr(errno, "EDQUOT", -1), errno.EFBIG}
IS_WINDOWS = os.name == "nt"


def _is_full(e):
    return isinstance(e, OSError) and (e.errno in FULL_ERRNOS or getattr(e, "winerror", None) in (39, 112))


def tmp_dir(mount):
    return os.path.join(mount, TMP_NAME)


OWNER_MARK = ".driverecover-owned"


def cleanup_leftovers(mount):
    """Remove fill files left by an interrupted run - only from a folder DriveRecover created
    (marker file), never a same-named folder someone else made (review finding F07)."""
    d = tmp_dir(mount)
    if not os.path.lexists(d):
        return
    def ours():
        if os.path.isfile(os.path.join(d, OWNER_MARK)):
            return True
        # left by a version before the marker: only fillNNNNNN.bin files and the names folder
        return all(re.fullmatch(r"fill\d{6}\.bin|names", n) for n in os.listdir(d))
    if os.path.islink(d) or not os.path.isdir(d) or not ours():
        raise ValueError(f"{d} exists but wasn't created by DriveRecover, so it won't be touched. "
                         "Move or rename it, then try again.")
    shutil.rmtree(d, ignore_errors=True)


def make_work_dir(mount):
    d = tmp_dir(mount)
    os.makedirs(d)
    open(os.path.join(d, OWNER_MARK), "w").close()
    return d


# ------------------------------------------------------------------ uncached reads
class UncachedReader:
    """Read a file bypassing the OS cache, so verification sees what's on the disk."""

    def __init__(self, path):
        self.path = path
        self.mode = "cached"
        self.fd = None
        self.h = None
        if IS_WINDOWS:
            self._open_windows()
        else:
            flags = os.O_RDONLY
            if hasattr(os, "O_DIRECT"):
                try:
                    self.fd = os.open(path, flags | os.O_DIRECT)
                    self.mode = "direct"
                except OSError:
                    self.fd = None
            if self.fd is None:
                self.fd = os.open(path, flags)
                try:
                    import fcntl
                    if hasattr(fcntl, "F_NOCACHE"):
                        fcntl.fcntl(self.fd, fcntl.F_NOCACHE, 1)   # macOS
                        self.mode = "nocache"
                    elif hasattr(os, "posix_fadvise"):
                        os.posix_fadvise(self.fd, 0, 0, os.POSIX_FADV_DONTNEED)
                        self.mode = "fadvise"
                except Exception:
                    pass
            if self.mode == "direct":
                import mmap
                self.buf = mmap.mmap(-1, BLOCK)

    def _open_windows(self):
        import ctypes
        from ctypes import wintypes as wt
        k = ctypes.WinDLL("kernel32", use_last_error=True)
        k.CreateFileW.restype = wt.HANDLE
        k.CreateFileW.argtypes = [wt.LPCWSTR, wt.DWORD, wt.DWORD, ctypes.c_void_p, wt.DWORD, wt.DWORD, wt.HANDLE]
        k.ReadFile.argtypes = [wt.HANDLE, ctypes.c_void_p, wt.DWORD, ctypes.POINTER(wt.DWORD), ctypes.c_void_p]
        k.VirtualAlloc.restype = ctypes.c_void_p
        k.VirtualAlloc.argtypes = [ctypes.c_void_p, ctypes.c_size_t, wt.DWORD, wt.DWORD]
        k.VirtualFree.argtypes = [ctypes.c_void_p, ctypes.c_size_t, wt.DWORD]
        k.CloseHandle.argtypes = [wt.HANDLE]
        self.k, self.ct, self.wt = k, ctypes, wt
        h = k.CreateFileW(self.path, 0x80000000, 7, None, 3, 0x20000000, None)  # NO_BUFFERING
        if h in (None, wt.HANDLE(-1).value):
            self.fd = os.open(self.path, os.O_RDONLY | os.O_BINARY)
            return
        self.h = h
        self.buf = k.VirtualAlloc(None, BLOCK, 0x3000, 0x04)   # page-aligned
        self.mode = "direct"

    def read(self, n):
        """Read up to n bytes (n <= BLOCK)."""
        if self.h is not None:
            got = self.wt.DWORD()
            want = -(-n // 4096) * 4096
            if not self.k.ReadFile(self.h, self.buf, min(want, BLOCK), self.ct.byref(got), None):
                raise OSError(f"read failed ({self.ct.get_last_error()})")
            return self.ct.string_at(self.buf, min(got.value, n))
        if self.mode == "direct":
            want = -(-n // 4096) * 4096
            mv = memoryview(self.buf)[:min(want, BLOCK)]
            got = os.readv(self.fd, [mv])
            return bytes(mv[:min(got, n)])
        return os.read(self.fd, n)

    def close(self):
        if self.h is not None:
            self.k.CloseHandle(self.h)
            self.k.VirtualFree(self.buf, 0, 0x8000)
        if self.fd is not None:
            os.close(self.fd)


# ------------------------------------------------------------------ main operation
def wipe_free_space(mount, fs="", ssd=False, verify=True, clear_names=True, trim=True,
                    progress=None, cancel=None, max_bytes=None, before_fill=None):
    """Returns a result dict. `before_fill` is called once the temp folder exists
    (used to delete the user's 'securely delete' files at the right moment)."""
    cancel = cancel or threading.Event()
    progress = progress or (lambda d: None)
    mount = os.path.abspath(mount)
    cleanup_leftovers(mount)
    work = make_work_dir(mount)
    if IS_WINDOWS:
        subprocess.run(["attrib", "+h", work], capture_output=True, creationflags=0x08000000)
    if before_fill:
        before_fill()
    free0 = shutil.disk_usage(mount).free
    resv = _ext4_reserve(mount, fs)         # Linux ext4 keeps a reserve normal writes can't use
    limit = max_bytes or float("inf")       # write until the volume reports full
    target = min(free0, limit)              # for progress only
    seed = int.from_bytes(os.urandom(8), "little")
    files = []            # (path, size, seed, block size)
    res = {"mount": mount, "fs": fs, "free_before": free0, "written": 0, "files": 0,
           "verified": False, "verify_mode": None, "mismatches": 0, "names_cleared": None,
           "trim": None, "started": time.time()}
    rate = Rate()
    written = 0

    def report(phase, done, total, **kw):
        speed, left = rate.eta(done, total) if total else (0, None)
        progress(dict({"phase": phase, "done": done, "total": total,
                       "pct": (done / total * 100) if total else 100, "speed": speed, "eta": left}, **kw))

    try:
        # ---- 1. fill
        block = BLOCK
        idx = 0
        while written < limit:
            if cancel.is_set():
                raise Cancelled()
            path = os.path.join(work, f"fill{idx:06d}.bin")
            fseed = (seed + idx) & 0xFFFFFFFFFFFF
            try:
                fd = os.open(path, os.O_WRONLY | os.O_CREAT | os.O_TRUNC | getattr(os, "O_BINARY", 0))
            except OSError as e:
                if _is_full(e):
                    break
                raise
            size, j, hit_full = 0, 0, False
            try:
                while size < FILE_MAX and written < limit:
                    if cancel.is_set():
                        raise Cancelled()
                    n = int(min(block, FILE_MAX - size, limit - written))
                    data = _block(fseed, j, block)[:n]
                    try:
                        w = os.write(fd, data)
                    except OSError as e:
                        if not _is_full(e):
                            raise
                        w = 0
                    size += w
                    written += w
                    j += 1
                    if w < n:
                        hit_full = True
                        break
                    if written % (64 << 20) < block:
                        report("fill", min(written, target), target, files=idx + 1)
                try:
                    os.fsync(fd)
                except OSError:
                    pass
            finally:
                os.close(fd)
            files.append((path, size, fseed, block))
            idx += 1
            if hit_full:
                if block <= 4096:
                    break
                block = max(4096, block // 8)   # squeeze the last free clusters in
        res["written"], res["files"] = written, len(files)
        res["left_unwritten"] = _free_left(mount) if not max_bytes else 0
        report("fill", target, target, files=len(files))

        # ---- 2. verify (OS cache bypassed)
        if verify:
            checked = 0
            for path, size, fseed, bs in files:
                if size == 0:
                    continue
                r = UncachedReader(path)
                res["verify_mode"] = r.mode
                try:
                    pos = 0
                    while pos < size:
                        if cancel.is_set():
                            raise Cancelled()
                        n = min(BLOCK, size - pos)
                        if r.read(n) != _expected(fseed, bs, pos, n):
                            res["mismatches"] += 1
                            break
                        pos += n
                        checked += n
                        if checked % (64 << 20) < BLOCK:
                            report("verify", checked, written)
                finally:
                    r.close()
            res["verified"] = True
            report("verify", written, written)

        # ---- 3. reuse freed NTFS file-table records while the volume is full
        if clear_names and fs.upper() == "NTFS" and not max_bytes:
            report("names", 0, 0)
            res["names_cleared"] = _fill_mft(work, cancel)

    finally:
        # ---- 4. cleanup (always)
        report("cleanup", 0, 0)
        shutil.rmtree(work, ignore_errors=True)
        if resv:
            resv()

    # ---- 5. TRIM
    if trim and ssd:
        report("trim", 0, 0)
        res["trim"] = _trim(mount)
    res["finished"] = time.time()
    left = res.get("left_unwritten") or 0
    res["coverage"] = written / (written + left) if written + left else 1.0
    res["ok"] = res["mismatches"] == 0 and left <= 1 << 20
    return res


def _free_left(mount):
    """Free space still unwritten after the fill (all of it, including root/system reserves)."""
    try:
        if hasattr(os, "statvfs"):
            st = os.statvfs(mount)
            return st.f_bfree * st.f_frsize
        return shutil.disk_usage(mount).free
    except OSError:
        return None


def _ext4_reserve(mount, fs):
    """Temporarily set ext4's reserved_clusters to 0 so the fill reaches every free block.
    Returns a function that restores it, or None."""
    if fs.lower() not in ("ext4", "ext3") or not hasattr(os, "statvfs"):
        return None
    try:
        st = os.stat(mount)
        name = os.path.basename(os.path.realpath(f"/sys/dev/block/{os.major(st.st_dev)}:{os.minor(st.st_dev)}"))
        knob = f"/sys/fs/ext4/{name}/reserved_clusters"
        old = open(knob).read().strip()
        with open(knob, "w") as f:
            f.write("0")

        def restore():
            try:
                with open(knob, "w") as f:
                    f.write(old)
            except OSError:
                pass
        return restore
    except OSError:
        return None


def shred_file(path):
    """Overwrite a file's contents in place with random data, scramble its name, delete it.
    (On SSDs and copy-on-write file systems the overwrite may land elsewhere - the
    free-space wipe and TRIM that follow cover the original location.)"""
    size = os.path.getsize(path)
    with open(path, "r+b", buffering=0) as f:
        left = size
        while left > 0:
            n = min(BLOCK, left)
            f.write(os.urandom(n) if n < 65536 else random.Random(os.urandom(8)).randbytes(n))
            left -= n
        f.flush()
        os.fsync(f.fileno())
    d = os.path.dirname(path)
    new = os.path.join(d, os.urandom(8).hex() + ".tmp")
    os.replace(path, new)
    os.remove(new)


def _block(fseed, j, bs):
    return random.Random((fseed << 24) | j).randbytes(bs)


def _expected(fseed, bs, pos, n):
    """Bytes a fill file holds at [pos, pos+n)."""
    out = bytearray()
    j = pos // bs
    off = pos - j * bs
    while len(out) < n:
        out += _block(fseed, j, bs)[off:]
        off = 0
        j += 1
    return bytes(out[:n])


def _fill_mft(work, cancel, limit=2_000_000, seconds=900):
    """Create tiny files until no free file-table record is left (volume is full, so NTFS
    must reuse freed records). Each file's data (~600 bytes) stays inside its record,
    overwriting the old resident data and name."""
    d = os.path.join(work, "names")
    os.makedirs(d, exist_ok=True)
    payload = os.urandom(600)
    n, t0 = 0, time.time()
    sub = None
    while n < limit and time.time() - t0 < seconds:
        if cancel.is_set():
            raise Cancelled()
        if n % 5000 == 0:
            sub = os.path.join(d, f"{n // 5000:04d}")
            try:
                os.mkdir(sub)
            except OSError:
                break
        try:
            with open(os.path.join(sub, f"{n:07d}_" + "x" * 40), "wb") as f:
                f.write(payload)
        except OSError:
            break
        n += 1
    return n


def _trim(mount):
    try:
        if IS_WINDOWS:
            letter = os.path.splitdrive(mount)[0].rstrip(":")
            r = subprocess.run(["powershell", "-NoProfile", "-Command", f"Optimize-Volume -DriveLetter {letter} -ReTrim"],
                               capture_output=True, text=True, timeout=3600, creationflags=0x08000000)
        elif shutil.which("fstrim"):
            r = subprocess.run(["fstrim", "-v", mount], capture_output=True, text=True, timeout=3600)
        else:
            return {"ok": False, "note": "fstrim not available"}
        return {"ok": r.returncode == 0, "note": (r.stdout or r.stderr or "").strip()[:300]}
    except Exception as e:
        return {"ok": False, "note": str(e)}
