"""Demo mode (--demo): fake drives backed by image files, so the app can be tried and
tested without touching any real disk. Images live in the user's temp folder."""

import io
import os
import random
import tempfile
import zipfile

DIR = os.path.join(tempfile.gettempdir(), "DriveRecover-demo")


def _make(path, size_mb, layout):
    if os.path.exists(path) and os.path.getsize(path) == size_mb << 20:
        return
    rnd = random.Random(42)
    disk = bytearray(size_mb << 20)
    files = _sample_files()
    off = 1 << 20
    for frac_start, frac_end, kind in layout:
        a, b = int(len(disk) * frac_start), int(len(disk) * frac_end)
        if kind == "files":
            off = max(off, a)
            while off < b - (1 << 20):
                data = files[rnd.randrange(len(files))]
                if off + len(data) >= b:
                    break
                disk[off:off + len(data)] = data
                off += (len(data) // 4096 + 1) * 4096 + rnd.randint(0, 6) * 4096
        elif kind == "noise":
            disk[a:b] = rnd.randbytes(b - a)
        elif kind == "wipe":
            disk[a:b] = b"\xff" * (b - a)
    os.makedirs(DIR, exist_ok=True)
    with open(path, "wb") as f:
        f.write(disk)


def _sample_files():
    out = []
    try:
        from PIL import Image
        for i in range(4):
            im = Image.effect_mandelbrot((320, 240), (-2 + i * 0.2, -1.2, 1, 1.2), 60).convert("RGB")
            for fmt in ("JPEG", "PNG"):
                b = io.BytesIO()
                im.save(b, fmt)
                out.append(b.getvalue())
    except Exception:
        pass
    for i in range(3):
        b = io.BytesIO()
        with zipfile.ZipFile(b, "w", zipfile.ZIP_DEFLATED) as z:
            z.writestr("[Content_Types].xml", "<Types/>")
            z.writestr("word/document.xml", "<w:document>" + ("Quarterly notes %d. " % i) * 800 + "</w:document>")
        out.append(b.getvalue())
    pdf = (b"%PDF-1.4\n1 0 obj<</Type/Catalog/Pages 2 0 R>>endobj\n2 0 obj<</Type/Pages/Count 0/Kids[]>>endobj\n"
           b"trailer<</Root 1 0 R>>\n" + b"% padding\n" * 400 + b"%%EOF\n")
    out.append(pdf)
    return out


def disks():
    hdd = os.path.join(DIR, "demo-hdd.img")
    usb = os.path.join(DIR, "demo-usb.img")
    _make(hdd, 192, [(0, 0.35, "files"), (0.35, 0.45, "noise"), (0.45, 0.6, "files"), (0.6, 0.64, "wipe")])
    _make(usb, 48, [(0, 0.2, "files")])

    def d(i, path, name, kind, vols, confirm, ssd=False):
        return {"id": f"demo{i}", "path": path, "name": name, "size": os.path.getsize(path), "kind": kind,
                "bus": "Demo", "volumes": vols, "system": False, "number": i, "removable": False,
                "ssd": ssd, "confirm": confirm, "image": True, "demo": True}
    return [d(1, hdd, "Demo hard drive", "HDD", [], "WIPE DISK 1"),
            d(2, usb, "Demo USB stick", "Flash", [], "WIPE DISK 2", ssd=True)]


def volumes():
    """A demo volume: a temp folder; the free-space wipe is capped at 32 MB in demo mode."""
    import shutil
    root = os.path.join(DIR, "demo-volume")
    os.makedirs(root, exist_ok=True)
    u = shutil.disk_usage(root)
    return [{"id": "vol:demo", "mount": root, "label": "Demo volume", "fs": "NTFS", "size": u.total,
             "free": min(u.free, 32 << 20), "disk_id": "demo1", "system": False, "readonly": False}]
