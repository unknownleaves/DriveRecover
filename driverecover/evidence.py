"""
Proof files: before a wipe, record where chosen files physically sit on the disk, and
afterwards show what those exact sectors contain.

Each location is confirmed by reading the raw disk and comparing it with the file's
bytes, so the evidence never relies on file-system arithmetic alone.
Windows: FSCTL_GET_RETRIEVAL_POINTERS (NTFS, exFAT, FAT32). Linux: filefrag (FIEMAP).
"""

import hashlib
import os
import re
import struct
import subprocess

from .core import Source
from .disks import SYSTEM, _run

MAX_CHECK = 256 << 20   # bytes per file compared/read back (plenty for proof files)


class EvidenceError(Exception):
    pass


def sha256_file(path):
    h = hashlib.sha256()
    with open(path, "rb") as f:
        for chunk in iter(lambda: f.read(1 << 20), b""):
            h.update(chunk)
    return h.hexdigest()


def _flush(path):
    try:
        fd = os.open(path, os.O_RDWR | getattr(os, "O_BINARY", 0))
        try:
            os.fsync(fd)
        finally:
            os.close(fd)
    except OSError:
        pass


# ----------------------------------------------------------------- extent discovery
def _win_extents(path):
    """Returns (disk_number, [(file_offset, length, [candidate_disk_offsets])])."""
    import ctypes
    from ctypes import wintypes as wt
    k = ctypes.WinDLL("kernel32", use_last_error=True)
    k.CreateFileW.restype = wt.HANDLE
    k.CreateFileW.argtypes = [wt.LPCWSTR, wt.DWORD, wt.DWORD, ctypes.c_void_p, wt.DWORD, wt.DWORD, wt.HANDLE]
    k.DeviceIoControl.argtypes = [wt.HANDLE, wt.DWORD, ctypes.c_void_p, wt.DWORD, ctypes.c_void_p,
                                  wt.DWORD, ctypes.POINTER(wt.DWORD), ctypes.c_void_p]
    k.DeviceIoControl.restype = wt.BOOL
    k.GetDiskFreeSpaceW.argtypes = [wt.LPCWSTR] + [ctypes.POINTER(wt.DWORD)] * 4
    INVALID = wt.HANDLE(-1).value

    path = os.path.abspath(path)
    root = os.path.splitdrive(path)[0]
    if not re.match(r"^[A-Za-z]:$", root):
        raise EvidenceError("Use a file on a lettered drive (for example E:\\test.jpg).")

    # cluster size
    spc, bps, f1, f2 = wt.DWORD(), wt.DWORD(), wt.DWORD(), wt.DWORD()
    if not k.GetDiskFreeSpaceW(root + "\\", ctypes.byref(spc), ctypes.byref(bps), ctypes.byref(f1), ctypes.byref(f2)):
        raise EvidenceError("Couldn't read the drive's cluster size.")
    cluster = spc.value * bps.value

    # where the volume starts on the physical disk
    hv = k.CreateFileW(r"\\.\%s" % root, 0, 3, None, 3, 0, None)
    if hv == INVALID:
        raise EvidenceError("Couldn't open the volume.")
    out = ctypes.create_string_buffer(1024)
    ret = wt.DWORD()
    try:
        if not k.DeviceIoControl(hv, 0x00560000, None, 0, out, 1024, ctypes.byref(ret), None):
            raise EvidenceError("Couldn't find which disk the volume is on.")
    finally:
        k.CloseHandle(hv)
    count = struct.unpack_from("<I", out.raw, 0)[0]
    if count != 1:
        raise EvidenceError("The file is on a volume that spans several disks (not supported).")
    disk_number, vol_start = struct.unpack_from("<I4xq", out.raw, 8)

    # file extents
    hf = k.CreateFileW(path, 0x80, 7, None, 3, 0, None)   # FILE_READ_ATTRIBUTES
    if hf == INVALID:
        raise EvidenceError("Couldn't open the file.")
    buf = ctypes.create_string_buffer(1 << 16)
    inp = ctypes.c_longlong(0)
    try:
        ok = k.DeviceIoControl(hf, 0x00090073, ctypes.byref(inp), 8, buf, len(buf), ctypes.byref(ret), None)
        err = ctypes.get_last_error()
    finally:
        k.CloseHandle(hf)
    if not ok:
        if err == 38:  # ERROR_HANDLE_EOF: data stored inside the file table (tiny file)
            raise EvidenceError("This file is too small: Windows stores it inside the file table. Use a file larger than 4 KB.")
        if err != 234:  # 234 = more data; we use the first 4000 extents, which is plenty
            raise EvidenceError(f"Couldn't get the file's location on disk (error {err}).")
    n, vcn = struct.unpack_from("<I4xq", buf.raw, 0)
    data_off = _fat_data_offset(disk_number, vol_start)
    extents = []
    for i in range(n):
        next_vcn, lcn = struct.unpack_from("<qq", buf.raw, 16 + 16 * i)
        if lcn >= 0:
            base = [vol_start + lcn * cluster]
            if data_off is not None:
                base += [vol_start + data_off + lcn * cluster, vol_start + data_off + (lcn - 2) * cluster]
            extents.append((vcn * cluster, (next_vcn - vcn) * cluster, base))
        vcn = next_vcn
    return disk_number, extents


def _fat_data_offset(disk_number, vol_start):
    """exFAT/FAT report clusters relative to the data area; find where it starts."""
    try:
        with Source(rf"\\.\PhysicalDrive{disk_number}") as s:
            b = s.read_at(vol_start, 512)
    except OSError:
        return None
    if b[3:11] == b"EXFAT   ":
        return struct.unpack_from("<I", b, 88)[0] << b[108]
    bps = struct.unpack_from("<H", b, 11)[0] or 512
    if b[82:87] == b"FAT32":
        reserved, nfats, fatsz = struct.unpack_from("<H", b, 14)[0], b[16], struct.unpack_from("<I", b, 36)[0]
        return (reserved + nfats * fatsz) * bps
    if b[54:57] == b"FAT":
        reserved, nfats = struct.unpack_from("<H", b, 14)[0], b[16]
        rootents, fatsz = struct.unpack_from("<H", b, 17)[0], struct.unpack_from("<H", b, 22)[0]
        return (reserved + nfats * fatsz) * bps + rootents * 32
    return None


def _linux_extents(path):
    st = os.stat(path)
    major, minor = os.major(st.st_dev), os.minor(st.st_dev)
    sysdev = os.path.realpath(f"/sys/dev/block/{major}:{minor}")
    part = os.path.basename(sysdev)
    if os.path.exists(os.path.join(sysdev, "partition")):
        start = int(open(os.path.join(sysdev, "start")).read()) * 512
        disk = os.path.basename(os.path.dirname(sysdev))
    else:
        start, disk = 0, part
    r = _run(["filefrag", "-e", "-v", "-b4096", path], timeout=60)
    if r.returncode != 0:
        raise EvidenceError("Couldn't get the file's location on disk (filefrag failed; install e2fsprogs).")
    extents = []
    for m in re.finditer(r"^\s*\d+:\s*(\d+)\.\.\s*(\d+):\s*(\d+)\.\.\s*(\d+):\s*(\d+):", r.stdout, re.M):
        lstart, lend, pstart = int(m.group(1)), int(m.group(2)), int(m.group(3))
        extents.append((lstart * 4096, (lend - lstart + 1) * 4096, [start + pstart * 4096]))
    if not extents:
        raise EvidenceError("The file has no data blocks on disk (it may be too small, or stored inline). Use a file larger than 4 KB.")
    return disk, extents


# ----------------------------------------------------------------- public API
def locate(path, disk):
    """Fingerprint a file and confirm its physical location on `disk` by raw comparison."""
    if not os.path.isfile(path):
        raise EvidenceError("File not found.")
    size = os.path.getsize(path)
    if size < 4096:
        raise EvidenceError("Use files of at least 4 KB - smaller files may be stored inside the file table.")
    _flush(path)
    if SYSTEM == "windows":
        dnum, raw = _win_extents(path)
        if disk.get("number") is None or int(dnum) != int(disk["number"]):
            raise EvidenceError(f"That file is on Disk {dnum}, not on the drive selected for wiping.")
    elif SYSTEM == "linux":
        dname, raw = _linux_extents(path)
        if dname != os.path.basename(disk["path"]):
            raise EvidenceError(f"That file is on /dev/{dname}, not on the drive selected for wiping.")
    else:
        raise EvidenceError("Locating files on disk isn't supported on macOS yet.")

    extents, checked = [], 0
    with open(path, "rb") as f, Source(disk["path"], disk.get("size") or None) as src:
        _drop_cache(src.fd)
        for foff, length, cands in raw:
            length = min(length, max(0, size - foff))
            if length <= 0:
                continue
            f.seek(foff)
            want = f.read(min(length, 4096))
            hit = next((c for c in cands if src.read_at(c, len(want)) == want), None)
            if hit is None:
                raise EvidenceError("The file's bytes weren't found where the file system says they are "
                                    "(the file may be compressed, encrypted or not yet written to disk). "
                                    "Try another file, or safely eject and reconnect the drive first.")
            extents.append({"file_offset": foff, "disk_offset": hit, "length": length})
            checked += length
        # full comparison of the located bytes (up to MAX_CHECK)
        h_disk = hashlib.sha256()
        got = 0
        for e in extents:
            n = min(e["length"], MAX_CHECK - got)
            if n <= 0:
                break
            h_disk.update(src.read_at(e["disk_offset"], n))
            got += n
        f.seek(0)
        h_file = hashlib.sha256(f.read(got)).hexdigest()
        preview = src.read_at(extents[0]["disk_offset"], 32)
    if h_disk.hexdigest() != h_file:
        raise EvidenceError("The data on disk doesn't fully match the file yet. Safely eject and reconnect "
                            "the drive (or restart), then add the file again.")
    return {"name": os.path.basename(path), "path": path, "size": size, "sha256": sha256_file(path),
            "extents": extents, "compared_bytes": got, "compared_sha256": h_file,
            "before_preview": preview.hex(" "), "before_text": _printable(preview)}


def after(ev, disk_path, size=None):
    """Read the same sectors after the wipe."""
    out = []
    with Source(disk_path, size) as src:
        _drop_cache(src.fd)
        for item in ev:
            h = hashlib.sha256()
            got = zero = 0
            for e in item["extents"]:
                off, left = e["disk_offset"], min(e["length"], MAX_CHECK - got)
                while left > 0:
                    b = src.read_at(off, min(left, 4 << 20))
                    if not b:
                        break
                    h.update(b)
                    zero += b.count(0)
                    got += len(b)
                    off += len(b)
                    left -= len(b)
            prev = src.read_at(item["extents"][0]["disk_offset"], 32)
            out.append({"name": item["name"], "read_bytes": got, "zero_bytes": zero,
                        "all_zero": got > 0 and zero == got,
                        "after_preview": prev.hex(" "), "after_text": _printable(prev),
                        "original_found": got == item["compared_bytes"] and h.hexdigest() == item["compared_sha256"]})
    return out


def _drop_cache(fd):
    """Read the platters, not stale OS cache (Linux keeps separate caches per device node)."""
    if hasattr(os, "posix_fadvise"):
        try:
            os.posix_fadvise(fd, 0, 0, os.POSIX_FADV_DONTNEED)
        except OSError:
            pass


def _printable(b):
    return "".join(chr(c) if 32 <= c < 127 else "." for c in b)
