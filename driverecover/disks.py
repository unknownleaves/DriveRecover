"""
Platform layer: list physical disks, detect SSDs, check/obtain admin rights, and take a
disk out of use before a wipe. Windows 11 is the primary target; macOS and Linux
(Debian, Ubuntu, Fedora, ...) are supported too.
"""

import json
import os
import plistlib
import re
import shutil
import subprocess
import sys

SYSTEM = "windows" if os.name == "nt" else ("mac" if sys.platform == "darwin" else "linux")
NO_WINDOW = 0x08000000 if SYSTEM == "windows" else 0  # CREATE_NO_WINDOW


def _run(cmd, timeout=60, check=False):
    r = subprocess.run(cmd, capture_output=True, text=True, timeout=timeout,
                       stdin=subprocess.DEVNULL, creationflags=NO_WINDOW,
                       encoding="utf-8", errors="replace")
    if check and r.returncode != 0:
        raise RuntimeError((r.stderr or r.stdout or "command failed").strip())
    return r


def _ps(script, timeout=60, check=False):
    return _run(["powershell", "-NoProfile", "-NonInteractive", "-ExecutionPolicy", "Bypass",
                 "-Command", script], timeout=timeout, check=check)


# ------------------------------------------------------------------- admin
def is_admin():
    if os.environ.get("DRIVERECOVER_FORCE_NONADMIN") == "1":   # testing aid
        return False
    if SYSTEM == "windows":
        try:
            import ctypes
            return bool(ctypes.windll.shell32.IsUserAnAdmin())
        except Exception:
            return False
    return os.geteuid() == 0


def relaunch_elevated(args):
    """Start a copy of this program with admin rights. Returns True if it was started."""
    exe = sys.executable
    frozen = getattr(sys, "frozen", False)
    argv = ([] if frozen else [os.path.abspath(sys.argv[0])]) + list(args)
    if SYSTEM == "windows":
        import ctypes
        params = subprocess.list2cmdline(argv)
        rc = ctypes.windll.shell32.ShellExecuteW(None, "runas", exe, params, None, 0)
        return rc > 32
    if SYSTEM == "mac":
        cmd = " ".join(_sh_quote(a) for a in [exe] + argv) + " >/dev/null 2>&1 &"
        script = f'do shell script "{cmd.replace(chr(92), chr(92) * 2).replace(chr(34), chr(92) + chr(34))}" with administrator privileges'
        return _run(["osascript", "-e", script], timeout=300).returncode == 0
    if shutil.which("pkexec"):
        env = [f"{k}={os.environ[k]}" for k in ("DISPLAY", "XAUTHORITY", "WAYLAND_DISPLAY",
                                                "XDG_RUNTIME_DIR", "DBUS_SESSION_BUS_ADDRESS") if k in os.environ]
        subprocess.Popen(["pkexec", "env"] + env + [exe] + argv, stdin=subprocess.DEVNULL,
                         stdout=subprocess.DEVNULL, stderr=subprocess.DEVNULL)
        return True
    return False


def _sh_quote(s):
    return "'" + str(s).replace("'", "'\\''") + "'"


# ------------------------------------------------------------------- listing
def list_disks():
    try:
        if SYSTEM == "windows":
            try:
                if os.environ.get("DRIVERECOVER_DISK_FALLBACK") == "1":
                    raise RuntimeError("forced")
                disks = _list_windows()        # Storage cmdlets: richest info (may need admin)
            except Exception:
                disks = []
            if not disks:
                disks = _list_windows_basic()  # WMI: works without administrator rights
        elif SYSTEM == "mac":
            disks = _list_mac()
        else:
            disks = _list_linux()
    except Exception as e:  # never break the UI because of listing
        return [], f"Couldn't list drives: {e}"
    return disks, None


def _disk(id, path, name, size, kind, bus, volumes, system, number=None, confirm=None, removable=False):
    return {"id": id, "path": path, "name": name or "Unknown drive", "size": int(size or 0),
            "kind": kind, "bus": bus or "", "volumes": volumes, "system": bool(system),
            "number": number, "removable": removable,
            "confirm": confirm or f"WIPE {os.path.basename(path).upper()}",
            "ssd": kind in ("SSD", "NVMe SSD", "Flash")}


_CIM_DISKS = r"""
$out = foreach ($d in Get-CimInstance Win32_DiskDrive) {
  $letters = @()
  foreach ($part in (Get-CimAssociatedInstance -InputObject $d -ResultClassName Win32_DiskPartition -ErrorAction SilentlyContinue)) {
    foreach ($ld in (Get-CimAssociatedInstance -InputObject $part -ResultClassName Win32_LogicalDisk -ErrorAction SilentlyContinue)) {
      $letters += [pscustomobject]@{ L = "$($ld.DeviceID)".TrimEnd(':'); FS = "$($ld.FileSystem)"; Label = "$($ld.VolumeName)" }
    }
  }
  [pscustomobject]@{ Index = $d.Index; Model = "$($d.Model)"; Size = $d.Size; Iface = "$($d.InterfaceType)";
                     Media = "$($d.MediaType)"; Pnp = "$($d.PNPDeviceID)"; Letters = @($letters) }
}
@($out) | ConvertTo-Json -Depth 5 -Compress
"""


def _cim_disks():
    """Disk list that works WITHOUT administrator rights (Win32_DiskDrive via WMI)."""
    r = _ps(_CIM_DISKS, check=True)
    data = json.loads(r.stdout or "[]")
    if isinstance(data, dict):
        data = [data]
    return data


def _list_windows_basic():
    sysdrive = os.environ.get("SystemDrive", "C:").rstrip(":").upper()
    out = []
    for d in _cim_disks():
        n = int(d["Index"])
        vols = sorted(f'{x["L"]}:' for x in (d.get("Letters") or []) if x.get("L"))
        iface, media, pnp = d.get("Iface", "").upper(), d.get("Media", "").lower(), d.get("Pnp", "").upper()
        if "NVME" in pnp or "NVME" in (d.get("Model") or "").upper():
            kind, bus = "NVMe SSD", "NVMe"
        elif iface == "USB" or "removable" in media:
            kind, bus = "Flash" if "removable" in media else "Drive", "USB"
        elif "SSD" in (d.get("Model") or "").upper():
            kind, bus = "SSD", iface
        else:
            kind, bus = "Drive", iface
        out.append(_disk(f"disk{n}", rf"\\.\PhysicalDrive{n}", d.get("Model"), d.get("Size"), kind, bus, vols,
                         f"{sysdrive}:" in vols, number=n, confirm=f"WIPE DISK {n}", removable=bus == "USB"))
    return out


def _volumes_windows_basic():
    sysdrive = os.environ.get("SystemDrive", "C:").rstrip(":").upper()
    out = []
    for d in _cim_disks():
        for x in d.get("Letters") or []:
            if x.get("L"):
                L = x["L"].upper()
                out.append(_vol(f"vol:{L}:", f"{L}:\\", x.get("Label"), x.get("FS"), f"disk{int(d['Index'])}",
                                system=(L == sysdrive)))
    return out


def network_folders():
    """Mapped network drives and network places for this user - read from the registry, so it works
    even when Windows hides mapped drives from an app running as administrator."""
    out = []
    if SYSTEM != "windows":
        return out
    try:
        import winreg
        with winreg.OpenKey(winreg.HKEY_CURRENT_USER, "Network") as k:
            i = 0
            while True:
                try:
                    letter = winreg.EnumKey(k, i)
                except OSError:
                    break
                i += 1
                try:
                    with winreg.OpenKey(k, letter) as sub:
                        remote = winreg.QueryValueEx(sub, "RemotePath")[0]
                    out.append({"label": f"{letter.upper()}:", "path": remote})
                except OSError:
                    pass
    except OSError:
        pass
    # network places (File Explorer > This PC > Network locations)
    try:
        nd = os.path.join(os.environ.get("APPDATA", ""), r"Microsoft\Windows\Network Shortcuts")
        for name in sorted(os.listdir(nd)):
            lnk = os.path.join(nd, name, "target.lnk")
            if os.path.exists(lnk):
                tgt = _ps(f"(New-Object -ComObject WScript.Shell).CreateShortcut('{lnk}').TargetPath", timeout=15).stdout.strip()
                if tgt.startswith("\\\\"):
                    out.append({"label": name, "path": tgt})
    except OSError:
        pass
    seen, uniq = set(), []
    for f in out:
        if f["path"].lower() not in seen:
            seen.add(f["path"].lower())
            uniq.append(f)
    return uniq


def _list_windows():
    script = r"""
$d = Get-Disk | Select-Object Number,FriendlyName,Size,IsSystem,IsBoot,IsOffline,@{n='BusType';e={"$($_.BusType)"}}
$p = Get-PhysicalDisk | Select-Object DeviceId,@{n='MediaType';e={"$($_.MediaType)"}},@{n='BusType';e={"$($_.BusType)"}}
$v = Get-Partition | Where-Object DriveLetter | Select-Object DiskNumber,DriveLetter
[pscustomobject]@{disks=@($d);phys=@($p);parts=@($v)} | ConvertTo-Json -Depth 4 -Compress
"""
    r = _ps(script, check=True)
    data = json.loads(r.stdout)
    phys = {str(p.get("DeviceId")): p for p in data.get("phys") or []}
    letters = {}
    for p in data.get("parts") or []:
        letters.setdefault(p["DiskNumber"], []).append(f'{p["DriveLetter"]}:')
    out = []
    for d in data.get("disks") or []:
        n = d["Number"]
        ph = phys.get(str(n), {})
        media = str(ph.get("MediaType", ""))
        bus = str(d.get("BusType", "") or ph.get("BusType", ""))
        media = {"3": "HDD", "4": "SSD", "5": "SCM"}.get(media, media)
        bus = {"7": "USB", "8": "RAID", "11": "SATA", "12": "SD", "13": "MMC", "17": "NVMe",
               "10": "SAS", "3": "ATA", "1": "SCSI"}.get(bus, bus)
        if bus.upper() == "NVME":
            kind = "NVMe SSD"
        elif media == "SSD":
            kind = "SSD"
        elif bus.upper() in ("USB", "SD", "MMC") and media != "HDD":
            kind = "Flash"
        elif media == "HDD":
            kind = "HDD"
        else:
            kind = "Drive"
        vols = sorted(letters.get(n, []))
        out.append(_disk(f"disk{n}", rf"\\.\PhysicalDrive{n}", d.get("FriendlyName"), d.get("Size"),
                         kind, bus, vols, d.get("IsSystem") or d.get("IsBoot") or "C:" in vols,
                         number=n, confirm=f"WIPE DISK {n}", removable=bus.upper() in ("USB", "SD", "MMC")))
    return out


def _list_linux():
    cols = "NAME,PATH,SIZE,MODEL,ROTA,TYPE,TRAN,RM,MOUNTPOINT"
    r = _run(["lsblk", "-J", "-b", "-o", cols], check=True)
    data = json.loads(r.stdout)
    sys_mounts = {"/", "/boot", "/boot/efi", "/usr", "/var", "[SWAP]"}
    out = []
    for d in data.get("blockdevices", []):
        name = str(d.get("name", ""))
        if name.startswith("loop") and os.environ.get("DRIVERECOVER_INCLUDE_LOOP") == "1" and d.get("type") == "loop":
            pass  # testing aid: treat loop devices as disks
        elif d.get("type") != "disk" or name.startswith(("loop", "zram", "ram")):
            continue
        mounts = []

        def walk(node):
            if node.get("mountpoint"):
                mounts.append(node["mountpoint"])
            for c in node.get("children") or []:
                walk(c)
        walk(d)
        tran = (d.get("tran") or "").lower()
        rota = str(d.get("rota")) in ("1", "True", "true")
        rm = str(d.get("rm")) in ("1", "True", "true")
        if tran == "nvme":
            kind = "NVMe SSD"
        elif tran in ("usb", "mmc") and not rota:
            kind = "Flash"
        elif not rota:
            kind = "SSD"
        else:
            kind = "HDD"
        path = d.get("path") or f"/dev/{d['name']}"
        out.append(_disk(path, path, (d.get("model") or "").strip(), d.get("size"), kind, tran,
                         mounts, any(m in sys_mounts for m in mounts), removable=rm))
    return out


def _list_mac():
    r = _run(["diskutil", "list", "-plist", "physical"], check=True)
    pl = plistlib.loads(r.stdout.encode())
    out = []
    root = os.path.realpath("/")
    for ent in pl.get("AllDisksAndPartitions", []):
        ident = ent["DeviceIdentifier"]
        info = plistlib.loads(_run(["diskutil", "info", "-plist", ident]).stdout.encode())
        mounts = [p.get("MountPoint") for p in ent.get("Partitions", []) if p.get("MountPoint")]
        # APFS containers hide the system volume on a synthesized disk; treat internal boot disk as system
        internal = info.get("Internal", False)
        ssd = info.get("SolidState", False)
        bus = info.get("BusProtocol", "")
        kind = "NVMe SSD" if "PCI" in bus and ssd else ("SSD" if ssd else ("Flash" if bus == "USB" and not internal else "HDD"))
        system = internal and any(m in ("/", "/System/Volumes/Data") for m in mounts) or \
            (internal and ident == _mac_boot_disk())
        out.append(_disk(ident, f"/dev/r{ident}", info.get("MediaName") or info.get("IORegistryEntryName"),
                         info.get("TotalSize") or info.get("Size"), kind, bus, mounts, system,
                         removable=not internal))
    return out


_boot = None


def _mac_boot_disk():
    global _boot
    if _boot is None:
        try:
            info = plistlib.loads(_run(["diskutil", "info", "-plist", "/"]).stdout.encode())
            parent = info.get("ParentWholeDisk", "")
            # APFS: physical store of the container
            ap = plistlib.loads(_run(["diskutil", "apfs", "list", "-plist"]).stdout.encode())
            for c in ap.get("Containers", []):
                if c.get("ContainerReference") == parent:
                    stores = c.get("PhysicalStores", [])
                    if stores:
                        parent = re.sub(r"s\d+$", "", stores[0].get("DeviceIdentifier", parent))
            _boot = parent
        except Exception:
            _boot = ""
    return _boot


# ------------------------------------------------------------------- volumes
def list_volumes():
    """Mounted volumes (for free-space wipes): id, mount, label, fs, size, free, disk_id."""
    try:
        if SYSTEM == "windows":
            try:
                if os.environ.get("DRIVERECOVER_DISK_FALLBACK") == "1":
                    raise RuntimeError("forced")
                v = _volumes_windows()
            except Exception:
                v = []
            return (v or _volumes_windows_basic()), None
        if SYSTEM == "mac":
            return _volumes_mac(), None
        return _volumes_linux(), None
    except Exception as e:
        return [], f"Couldn't list volumes: {e}"


def _vol(id, mount, label, fs, disk_id, system=False):
    try:
        u = shutil.disk_usage(mount)
        size, free = u.total, u.free
    except OSError:
        size = free = 0
    readonly = False
    if hasattr(os, "statvfs"):
        try:
            readonly = bool(os.statvfs(mount).f_flag & os.ST_RDONLY)
        except OSError:
            pass
    return {"id": id, "mount": mount, "label": label or "", "fs": fs or "", "size": size, "free": free,
            "disk_id": disk_id, "system": bool(system), "readonly": readonly}


def _volumes_windows():
    script = r"""
$v = Get-Volume | Where-Object { $_.DriveLetter } | Select-Object @{n='L';e={"$($_.DriveLetter)"}},FileSystemLabel,@{n='FS';e={"$($_.FileSystem)"}}
$p = Get-Partition | Where-Object { $_.DriveLetter } | Select-Object @{n='L';e={"$($_.DriveLetter)"}},DiskNumber,IsBoot,IsSystem
[pscustomobject]@{v=@($v);p=@($p)} | ConvertTo-Json -Depth 4 -Compress
"""
    data = json.loads(_ps(script, check=True).stdout)
    parts = {p["L"]: p for p in data.get("p") or []}
    sysdrive = os.environ.get("SystemDrive", "C:").rstrip(":").upper()
    out = []
    for v in data.get("v") or []:
        L = v["L"].upper()
        p = parts.get(L)
        if not p:
            continue
        out.append(_vol(f"vol:{L}:", f"{L}:\\", v.get("FileSystemLabel"), v.get("FS"), f"disk{p['DiskNumber']}",
                        system=(L == sysdrive)))
    return out


def _volumes_linux():
    r = _run(["lsblk", "-J", "-b", "-o", "NAME,PATH,FSTYPE,MOUNTPOINT,LABEL,TYPE"], check=True)
    out = []
    include_loop = os.environ.get("DRIVERECOVER_INCLUDE_LOOP") == "1"
    fstypes = {}
    try:
        for line in open("/proc/mounts"):
            parts = line.split()
            fstypes.setdefault(parts[1].replace("\\040", " "), parts[2])
    except OSError:
        pass

    def walk(node, disk_path):
        mp = node.get("mountpoint")
        fs = node.get("fstype") or fstypes.get(mp or "")
        if mp and mp != "[SWAP]" and fs:
            out.append(_vol("vol:" + (node.get("path") or node["name"]), mp, node.get("label"), fs,
                            disk_path, system=mp in ("/", "/boot", "/boot/efi", "/usr", "/var")))
        for c in node.get("children") or []:
            walk(c, disk_path)

    for d in json.loads(r.stdout).get("blockdevices", []):
        if d.get("type") == "disk" or (include_loop and d.get("type") == "loop"):
            walk(d, d.get("path") or "/dev/" + d["name"])
    return out


def _volumes_mac():
    out = []
    for line in _run(["mount"]).stdout.splitlines():
        m = re.match(r"^/dev/(disk\d+)s\d+\S* on (.+) \(([^,]+),", line)
        if not m or not (m.group(2) == "/" or m.group(2).startswith("/Volumes/")):
            continue
        out.append(_vol("vol:" + m.group(2), m.group(2), os.path.basename(m.group(2)) or "Macintosh HD",
                        m.group(3), m.group(1), system=m.group(2) == "/"))
    return out


# ------------------------------------------------------------------- wipe prep
def prepare_for_wipe(disk):
    """Take the disk out of use so raw writes are allowed. Raises on failure."""
    if disk.get("system"):
        raise RuntimeError("This is the drive your computer is running from. Boot from a USB "
                           "stick to wipe it.")
    if SYSTEM == "windows":
        n = int(disk["number"])
        _ps(f"Set-Disk -Number {n} -IsReadOnly $false; Set-Disk -Number {n} -IsOffline $true", check=True)
    elif SYSTEM == "mac":
        _run(["diskutil", "unmountDisk", "force", disk["id"]], check=True)
    else:
        for m in disk.get("volumes", []):
            if m and m != "[SWAP]":
                _run(["umount", m], check=True)


def finish_after_wipe(disk):
    if SYSTEM == "windows":
        n = int(disk["number"])
        _ps(f"Set-Disk -Number {n} -IsOffline $false; Update-HostStorageCache")
    elif SYSTEM == "linux":
        _run(["blockdev", "--rereadpt", disk["path"]])


def secure_erase_help(disk):
    """Commands for the drive's own erase (the right way to wipe an SSD)."""
    if SYSTEM == "windows":
        return ("Use your SSD maker's tool (Samsung Magician, Crucial Storage Executive, WD "
                "Dashboard, Intel MAS) or the Secure Erase / Sanitize option in your PC's UEFI setup.")
    if SYSTEM == "mac":
        return ("Apple-silicon and T2 Macs: use Erase All Content and Settings for the internal "
                "drive. External SSDs: use the maker's tool.")
    p = disk["path"]
    if "nvme" in p:
        return f"sudo nvme sanitize {p} --sanact=2   (or: sudo nvme format {p} --ses=1)"
    return (f"sudo hdparm --user-master u --security-set-pass p {p} && "
            f"sudo hdparm --user-master u --security-erase p {p}")


# ------------------------------------------------------------------- helpers
def same_device(path_a, disk):
    """Is folder path_a stored on the given disk? True / False, or None when it can't be told
    (callers must treat None as "refuse", never as "different drive")."""
    try:
        p = os.path.abspath(path_a)
        while not os.path.exists(p):
            parent = os.path.dirname(p)
            if parent == p:
                break
            p = parent
        p = os.path.realpath(p)          # resolves symlinks, junctions and subst drive letters
        if SYSTEM == "windows":
            if p.startswith("\\\\?\\UNC\\") or (p.startswith("\\\\") and not p.startswith("\\\\?\\")):
                return False             # network path: never on a local disk
            p = p[4:] if p.startswith("\\\\?\\") else p
            drive = os.path.splitdrive(p)[0].upper()
            if not drive:
                return None
            return drive in [v.upper() for v in disk.get("volumes", [])]
        while not os.path.ismount(p):
            p = os.path.dirname(p)
        return p in disk.get("volumes", [])
    except Exception:
        return None


def pick(kind, initial=""):
    """Native file/folder dialog. kind: folder | open | save. Returns path or ''."""
    try:
        if SYSTEM == "windows":
            if kind == "folder":
                s = ("Add-Type -AssemblyName System.Windows.Forms;$f=New-Object System.Windows.Forms.FolderBrowserDialog;"
                     "$f.Description='Choose where to save recovered files';$f.ShowNewFolderButton=$true;"
                     "if($f.ShowDialog((New-Object System.Windows.Forms.Form -Property @{TopMost=$true}))-eq'OK'){$f.SelectedPath}")
            else:
                cls = "SaveFileDialog" if kind == "save" else "OpenFileDialog"
                filt = ("All files (*.*)|*.*" if kind == "anyfile" else
                        "Disk images (*.img;*.dd;*.raw;*.bin;*.iso)|*.img;*.dd;*.raw;*.bin;*.iso|All files (*.*)|*.*")
                s = (f"Add-Type -AssemblyName System.Windows.Forms;$f=New-Object System.Windows.Forms.{cls};"
                     f"$f.Filter='{filt}';"
                     + ("$f.FileName='drive.img';" if kind == "save" else "") +
                     "if($f.ShowDialog((New-Object System.Windows.Forms.Form -Property @{TopMost=$true}))-eq'OK'){$f.FileName}")
            return _ps("[Console]::OutputEncoding=[Text.Encoding]::UTF8;" + s, timeout=3600).stdout.strip()
        if SYSTEM == "mac":
            s = {"folder": 'POSIX path of (choose folder with prompt "Choose where to save recovered files")',
                 "open": 'POSIX path of (choose file with prompt "Choose a disk image")',
                 "anyfile": 'POSIX path of (choose file with prompt "Choose a proof file on the drive to wipe")',
                 "save": 'POSIX path of (choose file name with prompt "Save drive image as" default name "drive.img")'}[kind]
            return _run(["osascript", "-e", s], timeout=3600).stdout.strip()
        if shutil.which("zenity"):
            a = {"folder": ["--directory"], "open": [], "anyfile": [], "save": ["--save", "--filename=drive.img"]}[kind]
            return _run(["zenity", "--file-selection"] + a, timeout=3600).stdout.strip()
        if shutil.which("kdialog"):
            a = {"folder": ["--getexistingdirectory"], "open": ["--getopenfilename"], "anyfile": ["--getopenfilename"],
                 "save": ["--getsavefilename", "drive.img"]}[kind]
            return _run(["kdialog"] + a, timeout=3600).stdout.strip()
    except Exception:
        pass
    return ""


def open_folder(path):
    if SYSTEM == "windows":
        os.startfile(path)  # noqa
    elif SYSTEM == "mac":
        subprocess.Popen(["open", path])
    else:
        subprocess.Popen(["xdg-open", path])
