"""
Pre-wipe drive check: identity (model / serial / firmware), SMART counts of retired and
pending sectors, and the Host Protected Area (HPA) - the places an overwrite can't reach.

Windows: ATA pass-through (IDENTIFY DEVICE, READ NATIVE MAX ADDRESS EXT - both read-only)
         and SMART data from WMI. Works for SATA drives; USB adapters and NVMe often
         don't pass these commands, which is reported as "couldn't check".
Linux:   hdparm and smartctl (if installed).
macOS:   smartctl (if installed); HPA can't be checked.
"""

import json
import os
import re
import shutil
import struct

from .disks import SYSTEM, _ps, _run


def check(disk):
    res = {"model": disk.get("name"), "serial": None, "firmware": None,
           "smart": None, "smart_note": None,
           "hpa": None, "hpa_note": None,
           "security": None, "notes": []}
    if disk.get("demo"):
        res.update(serial="DEMO-0001", firmware="1.0",
                   smart={"reallocated": 0, "pending": 0, "uncorrectable": 0},
                   hpa={"present": False, "user_sectors": disk["size"] // 512,
                        "native_sectors": disk["size"] // 512})
        return finish(res)
    if disk.get("image"):
        res["notes"].append("Disk image file: there are no hidden areas or retired sectors.")
        res["hpa"] = {"present": False, "user_sectors": disk["size"] // 512, "native_sectors": disk["size"] // 512}
        res["smart"] = {"reallocated": 0, "pending": 0, "uncorrectable": 0}
        return finish(res)
    try:
        if SYSTEM == "windows":
            _check_windows(disk, res)
        elif SYSTEM == "linux":
            _check_linux(disk, res)
        else:
            _check_mac(disk, res)
    except Exception as e:  # a check must never block the wipe screen
        res["notes"].append(f"Drive check error: {e}")
    return finish(res)


def finish(res):
    """Plain-language verdict on whether overwriting reaches every sector."""
    issues, unknown = [], []
    s = res.get("smart")
    if s is None:
        unknown.append("retired sectors (SMART unavailable)")
    elif (s.get("reallocated") or 0) > 0 or (s.get("pending") or 0) > 0:
        issues.append(f"{s.get('reallocated') or 0} retired and {s.get('pending') or 0} pending sector(s). "
                      "Retired sectors are hidden from software and keep whatever they held when retired.")
    h = res.get("hpa")
    if h is None:
        unknown.append("hidden area (HPA)")
    elif h.get("present"):
        gap = h["native_sectors"] - h["user_sectors"]
        issues.append(f"A Host Protected Area hides {gap:,} sectors ({gap * 512 / 1e9:.2f} GB) at the end of the drive.")
    res["issues"] = issues
    res["unknown"] = unknown
    res["all_reachable"] = not issues and not unknown
    return res


# ------------------------------------------------------------------- SMART parsing
def _smart_from_vendor_bytes(vs):
    """Parse the 512-byte SMART attribute table (offset 2, 30 entries x 12 bytes)."""
    out = {}
    for i in range(30):
        e = vs[2 + i * 12: 14 + i * 12]
        if len(e) < 12 or e[0] == 0:
            continue
        raw = int.from_bytes(bytes(e[5:11]), "little")
        if e[0] == 5:
            out["reallocated"] = raw
        elif e[0] == 197:
            out["pending"] = raw
        elif e[0] == 198:
            out["uncorrectable"] = raw
    return out if out else None


def _identify_strings(idw):
    def s(a, b):
        raw = b"".join(struct.pack(">H", w) for w in idw[a:b])
        return raw.decode("ascii", "replace").strip() or None
    return s(27, 47), s(10, 20), s(23, 27)


def _security(idw):
    w = idw[128]
    if not w & 1:
        return {"supported": False}
    return {"supported": True, "enabled": bool(w & 2), "locked": bool(w & 4), "frozen": bool(w & 8),
            "enhanced_erase": bool(w & 32),
            "erase_minutes": (idw[89] & 0x7FFF) * 2 if idw[89] else None,
            "enhanced_minutes": (idw[90] & 0x7FFF) * 2 if idw[90] else None}


# ------------------------------------------------------------------- Windows
def _check_windows(disk, res):
    n = int(disk["number"])
    try:
        idw, native = _win_ata(n)
        model, serial, fw = _identify_strings(idw)
        res.update(model=model or res["model"], serial=serial, firmware=fw, security=_security(idw))
        user = idw[100] | idw[101] << 16 | idw[102] << 32 | idw[103] << 48
        if not user:
            user = idw[60] | idw[61] << 16
        if native is not None and user:
            res["hpa"] = {"present": native > user, "user_sectors": user, "native_sectors": native}
        else:
            res["hpa_note"] = "The drive didn't report its native size."
    except Exception as e:
        res["hpa_note"] = ("Couldn't query the drive directly (common for USB adapters and NVMe drives). "
                           f"[{e}]")
    # SMART via WMI (SATA); map WMI InstanceName to this disk's PNPDeviceID
    script = (f"$d=Get-CimInstance Win32_DiskDrive -Filter 'Index={n}';"
              "$s=Get-CimInstance -Namespace root\\wmi -ClassName MSStorageDriver_FailurePredictData -ErrorAction SilentlyContinue;"
              "$m=$s | Where-Object { $_.InstanceName -like ($d.PNPDeviceID.Replace('\\','?') + '*') -or "
              "$_.InstanceName.ToUpper().StartsWith($d.PNPDeviceID.ToUpper()) } | Select-Object -First 1;"
              "[pscustomobject]@{serial=\"$($d.SerialNumber)\".Trim();vs=@($m.VendorSpecific)} | ConvertTo-Json -Compress")
    try:
        r = _ps(script, timeout=30)
        data = json.loads(r.stdout or "{}")
        if not res.get("serial") and data.get("serial"):
            res["serial"] = data["serial"]
        vs = data.get("vs") or []
        if len(vs) >= 362:
            res["smart"] = _smart_from_vendor_bytes(vs)
        if res["smart"] is None:
            res["smart_note"] = "SMART data isn't available for this drive through Windows (common over USB)."
    except Exception as e:
        res["smart_note"] = f"Couldn't read SMART data: {e}"


def _win_ata(disk_number):
    """IDENTIFY DEVICE + READ NATIVE MAX ADDRESS EXT via IOCTL_ATA_PASS_THROUGH."""
    import ctypes
    from ctypes import wintypes as wt

    class ATA_PASS_THROUGH_EX(ctypes.Structure):
        _fields_ = [("Length", ctypes.c_ushort), ("AtaFlags", ctypes.c_ushort),
                    ("PathId", ctypes.c_ubyte), ("TargetId", ctypes.c_ubyte), ("Lun", ctypes.c_ubyte),
                    ("ReservedAsUchar", ctypes.c_ubyte), ("DataTransferLength", ctypes.c_ulong),
                    ("TimeOutValue", ctypes.c_ulong), ("ReservedAsUlong", ctypes.c_ulong),
                    ("DataBufferOffset", ctypes.c_size_t),
                    ("PreviousTaskFile", ctypes.c_ubyte * 8), ("CurrentTaskFile", ctypes.c_ubyte * 8)]

    k = ctypes.WinDLL("kernel32", use_last_error=True)
    k.CreateFileW.restype = wt.HANDLE
    k.CreateFileW.argtypes = [wt.LPCWSTR, wt.DWORD, wt.DWORD, ctypes.c_void_p, wt.DWORD, wt.DWORD, wt.HANDLE]
    k.DeviceIoControl.argtypes = [wt.HANDLE, wt.DWORD, ctypes.c_void_p, wt.DWORD, ctypes.c_void_p,
                                  wt.DWORD, ctypes.POINTER(wt.DWORD), ctypes.c_void_p]
    k.DeviceIoControl.restype = wt.BOOL
    k.CloseHandle.argtypes = [wt.HANDLE]
    h = k.CreateFileW(rf"\\.\PhysicalDrive{disk_number}", 0xC0000000, 3, None, 3, 0, None)
    if h in (None, wt.HANDLE(-1).value):
        raise OSError(f"open failed ({ctypes.get_last_error()})")
    IOCTL = 0x0004D02C
    DRDY, DATA_IN, EXT48 = 1, 2, 8
    try:
        class Buf(ctypes.Structure):
            _fields_ = [("apt", ATA_PASS_THROUGH_EX), ("data", ctypes.c_ubyte * 512)]
        b = Buf()
        b.apt.Length = ctypes.sizeof(ATA_PASS_THROUGH_EX)
        b.apt.AtaFlags = DRDY | DATA_IN
        b.apt.DataTransferLength = 512
        b.apt.TimeOutValue = 10
        b.apt.DataBufferOffset = Buf.data.offset
        b.apt.CurrentTaskFile[6] = 0xEC  # IDENTIFY DEVICE
        ret = wt.DWORD()
        if not k.DeviceIoControl(h, IOCTL, ctypes.byref(b), ctypes.sizeof(b), ctypes.byref(b),
                                 ctypes.sizeof(b), ctypes.byref(ret), None):
            raise OSError(f"IDENTIFY failed ({ctypes.get_last_error()})")
        idw = struct.unpack("<256H", bytes(b.data))
        if idw[0] & 0x8000 or not any(idw[27:47]):
            raise OSError("not an ATA device")

        native = None
        if idw[82] & (1 << 10):  # HPA feature set supported
            a = ATA_PASS_THROUGH_EX()
            a.Length = ctypes.sizeof(ATA_PASS_THROUGH_EX)
            a.AtaFlags = DRDY | EXT48
            a.TimeOutValue = 10
            a.DataBufferOffset = 0
            a.CurrentTaskFile[5] = 0x40   # LBA mode
            a.CurrentTaskFile[6] = 0x27   # READ NATIVE MAX ADDRESS EXT
            if k.DeviceIoControl(h, IOCTL, ctypes.byref(a), ctypes.sizeof(a), ctypes.byref(a),
                                 ctypes.sizeof(a), ctypes.byref(ret), None):
                c, p = a.CurrentTaskFile, a.PreviousTaskFile
                lba = c[2] | c[3] << 8 | c[4] << 16 | p[2] << 24 | p[3] << 32 | p[4] << 40
                native = lba + 1
        return idw, native
    finally:
        k.CloseHandle(h)


# ------------------------------------------------------------------- Linux
def _check_linux(disk, res):
    dev = disk["path"]
    if shutil.which("hdparm"):
        r = _run(["hdparm", "-I", dev], timeout=20)
        t = r.stdout
        m = re.search(r"Model Number:\s*(.+)", t); res["model"] = m.group(1).strip() if m else res["model"]
        m = re.search(r"Serial Number:\s*(.+)", t); res["serial"] = m.group(1).strip() if m else None
        m = re.search(r"Firmware Revision:\s*(.+)", t); res["firmware"] = m.group(1).strip() if m else None
        if "Security:" in t:
            sec = t.split("Security:", 1)[1][:600]
            res["security"] = {"supported": "supported" in sec,
                               "enabled": bool(re.search(r"^\s*enabled", sec, re.M)),
                               "locked": bool(re.search(r"^\s*locked", sec, re.M)),
                               "frozen": bool(re.search(r"^\s*frozen", sec, re.M)),
                               "enhanced_erase": "supported: enhanced erase" in sec}
        r = _run(["hdparm", "-N", dev], timeout=20)
        m = re.search(r"max sectors\s*=\s*(\d+)/(\d+),\s*HPA is (enabled|disabled)", r.stdout)
        if m:
            res["hpa"] = {"present": m.group(3) == "enabled" and int(m.group(1)) < int(m.group(2)),
                          "user_sectors": int(m.group(1)), "native_sectors": int(m.group(2))}
        else:
            res["hpa_note"] = "The drive doesn't support HPA queries (normal for NVMe and many USB adapters)."
    else:
        res["hpa_note"] = "Install hdparm (sudo apt install hdparm) to check for a hidden area."
    _smartctl(dev, res)


def _check_mac(disk, res):
    res["hpa_note"] = "macOS can't check for a hidden area (HPA)."
    _smartctl(disk["path"].replace("/dev/r", "/dev/"), res)


def _smartctl(dev, res):
    exe = shutil.which("smartctl")
    if not exe:
        res["smart_note"] = ("Install smartmontools (smartctl) to check for retired sectors." if SYSTEM != "windows" else None)
        return
    r = _run([exe, "-A", "-i", "-j", dev], timeout=30)
    try:
        j = json.loads(r.stdout)
    except ValueError:
        res["smart_note"] = "smartctl couldn't read this drive."
        return
    res["serial"] = res.get("serial") or j.get("serial_number")
    res["model"] = j.get("model_name") or res["model"]
    out = {}
    for a in (j.get("ata_smart_attributes") or {}).get("table", []):
        if a.get("id") in (5, 197, 198):
            out[{5: "reallocated", 197: "pending", 198: "uncorrectable"}[a["id"]]] = a.get("raw", {}).get("value", 0)
    nv = j.get("nvme_smart_health_information_log")
    if nv:
        out = {"reallocated": 0, "pending": 0, "uncorrectable": nv.get("media_errors", 0)}
        res["notes"].append("NVMe drive: use its built-in Sanitize/Format for a complete erase.")
    res["smart"] = out or None
    if not out:
        res["smart_note"] = "The drive didn't report SMART sector counts."


def remove_hpa_linux(disk, native_sectors):
    """Temporarily (until power-off) expose the hidden area so the wipe covers it."""
    _run(["hdparm", "--yes-i-know-what-i-am-doing", "-N", str(int(native_sectors)), disk["path"]],
         timeout=30, check=True)
    _run(["blockdev", "--rereadpt", disk["path"]], timeout=30)
    r = _run(["blockdev", "--getsize64", disk["path"]], timeout=10, check=True)
    return int(r.stdout.strip())
