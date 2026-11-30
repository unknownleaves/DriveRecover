"""End-to-end Condense test. On Windows CI it runs against a real SMB share
(\\\\localhost\\C$\\...), including NTFS in-place compression.
Usage: python tests/test_condense.py <local_dir> [path_to_use]"""
import csv, glob, io, os, shutil, subprocess, sys, time, zipfile
sys.path.insert(0, os.path.dirname(os.path.dirname(os.path.abspath(__file__))))
from PIL import Image, ImageFilter
from driverecover import condense
from driverecover.core import human

local = sys.argv[1]
use = sys.argv[2] if len(sys.argv) > 2 else local
# This test deletes and rebuilds its folder. Refuse anything that isn't a fresh path or a folder
# this test made before (marker file), so a typo can't erase real data (review roadmap item).
MARKER = ".driverecover-test-fixture"
if os.path.exists(local):
    if not os.path.isfile(os.path.join(local, MARKER)):
        sys.exit(f"Refusing to use {local}: it already exists and wasn't created by this test. "
                 "Pass a path that doesn't exist yet.")
    shutil.rmtree(local)
os.makedirs(local)
open(os.path.join(local, MARKER), "w").close()
for d in ("Photos/2023", "Photos/Imported", "Videos", "Docs", "Old Projects/logs"):
    os.makedirs(os.path.join(local, d))
J = lambda *p: os.path.join(local, *p)
for i in range(4):
    base = Image.effect_mandelbrot((2400, 1800), (-2 + i * .05, -1.2, 1, 1.2), 120).convert("RGB").filter(ImageFilter.GaussianBlur(1))
    im = Image.blend(base, Image.effect_noise((2400, 1800), 18).convert("RGB"), .15)
    ex = Image.Exif(); ex[0x0132] = "2023:07:01 12:00:00"; ex[0x010F] = "TestCam"
    im.save(J("Photos", "2023", f"IMG_{i}.jpg"), "JPEG", quality=96, exif=ex.tobytes())
shutil.copy2(J("Photos", "2023", "IMG_0.jpg"), J("Photos", "Imported", "IMG_0 (1).jpg"))
with open(J("Docs", "data.csv"), "w") as f:
    for r in range(80000): f.write(f"{r},2023-01-{r % 28 + 1:02d},sensor-{r % 17},OK\n")
for k in range(3):
    with open(J("Old Projects", "logs", f"s{k}.log"), "w") as f:
        for r in range(30000): f.write(f"2019-05-0{k + 1} 10:{r % 60:02d}:00 INFO server{k} path=/api/{r % 500} status=200\n")
old = time.time() - 4 * 365 * 86400
for p in glob.glob(J("Old Projects", "**", "*"), recursive=True):
    os.utime(p, (old, old))
ff = condense._ffmpeg()
subprocess.run([ff, "-loglevel", "error", "-y", "-f", "lavfi", "-i", "testsrc2=size=1920x1080:rate=30:duration=6",
                "-f", "lavfi", "-i", "sine=duration=6", "-vf", "noise=alls=8:allf=t", "-c:v", "libx264", "-crf", "12",
                "-preset", "veryfast", "-c:a", "aac", J("Videos", "VID_1.mp4")], check=True)
for p in glob.glob(J("Photos", "**", "*.jpg"), recursive=True) + [J("Videos", "VID_1.mp4")]:
    os.utime(p, (1690000000, 1690000000))
ctime_before = os.stat(J("Photos", "2023", "IMG_1.jpg")).st_ctime

sp = condense.space_usage(use).node()
assert sp["files"] > 0 and sum(c["size"] for c in sp["children"]) + sp["direct"] == sp["size"], "space usage sizes don't add up"
top = sp["children"][0]
assert top["name"] in ("Videos", "Photos"), top
print(f"space usage: {len(sp['children'])} folders, biggest {top['name']} {human(top['size'])}, largest file {sp['largest'][0]['name']}: OK")
r0 = condense.scan(use, archive_months=24)   # default: only videos over 1.5 GB
assert r0["methods"]["videos"]["count"] == 0 and r0["methods"]["videos"]["below_min"] == 1, "1.5 GB default not applied"
print("default 1.5 GB limit leaves the small video alone: OK")
r = condense.scan(use, archive_months=24, min_video_bytes=1_000_000)
print("scan:", {k: (v["count"], human(v["estimate"])) for k, v in r["methods"].items()})
a = condense.apply(r, ["duplicates", "photos", "videos", "compress", "archives"], log_dir=os.path.join(local, "..", "logs"))
for k, v in a["steps"].items():
    print(f"{k:10} changed={v['changed']} skipped={v['skipped']} saved={human(v['saved'])} errors={v['errors'][:2]}")
S = a["steps"]
fail = []
if S["duplicates"]["changed"] != 1: fail.append("duplicate not removed")
if S["photos"]["changed"] < 3: fail.append("photos not shrunk")
if S["videos"]["changed"] != 1: fail.append("video not shrunk")
if S["archives"]["changed"] != 1: fail.append("old folder not archived")
if os.name == "nt" and S["compress"]["changed"] < 1: fail.append("NTFS compression did nothing")
im = Image.open(J("Photos", "2023", "IMG_1.jpg")); ex = im.getexif()
if ex.get(0x0132) != "2023:07:01 12:00:00": fail.append("EXIF lost")
if int(os.path.getmtime(J("Photos", "2023", "IMG_1.jpg"))) != 1690000000: fail.append("photo modified time not kept")
if os.name == "nt" and abs(os.stat(J("Photos", "2023", "IMG_1.jpg")).st_ctime - ctime_before) > 2: fail.append("creation time not kept")
if int(os.path.getmtime(J("Videos", "VID_1.mp4"))) != 1690000000: fail.append("video modified time not kept")
z = zipfile.ZipFile(J("Old Projects.zip"))
if z.testzip() is not None or len(z.namelist()) != 3: fail.append("archive broken")
if glob.glob(J("**", "*.drtmp"), recursive=True): fail.append("temp files left")
print("saved total", human(a["saved"]), "| log", a["log"])
if fail:
    print("FAIL:", fail); sys.exit(1)
print("CONDENSE TEST PASSED")
