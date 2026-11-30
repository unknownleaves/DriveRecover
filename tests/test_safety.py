"""Regression tests for the ChatGPT review findings (chatgpt-recommendations/).

Every test works on temporary files only: no physical drive is ever opened or written.
Run: python -m unittest tests/test_safety.py -v   (stdlib only; ffmpeg/Pillow tests skip if missing)
"""
import io
import os
import shutil
import subprocess
import sys
import tempfile
import threading
import time
import unittest
import warnings
import zipfile
from unittest import mock

sys.path.insert(0, os.path.dirname(os.path.dirname(os.path.abspath(__file__))))
from driverecover import condense, core, disks, policy  # noqa: E402

MiB = 1 << 20


class Tmp(unittest.TestCase):
    def setUp(self):
        self.dir = tempfile.mkdtemp(prefix="dr-test-")

    def tearDown(self):
        shutil.rmtree(self.dir, ignore_errors=True)

    def img(self, size=4 * MiB, name="disk.img"):
        p = os.path.join(self.dir, name)
        with open(p, "wb") as f:
            f.write(os.urandom(size))
        return p


def failing_reads(lo, hi, short=False):
    """Patch Source._pread so reads overlapping [lo, hi) fail (or come back short)."""
    real = core.Source._pread

    def fake(self, offset, length):
        if offset < hi and offset + length > lo:
            if short:
                return real(self, offset, max(0, lo - offset))
            raise OSError(5, "Input/output error (injected)")
        return real(self, offset, length)
    return mock.patch.object(core.Source, "_pread", fake)


# ----------------------------------------------------------------------------- F02
class WipeVerification(Tmp):
    def test_clean_wipe_is_verified(self):
        r = core.wipe(self.img(), passes=1, verify=True, final_zero=True)
        self.assertEqual(r["status"], "verified")
        self.assertTrue(r["ok"])

    def test_unreadable_region_is_not_counted_as_zeros(self):
        # the final pass writes zeros; a failed read used to come back as zeros and "match"
        p = self.img()
        with failing_reads(MiB, MiB + 4096):
            r = core.wipe(p, passes=1, verify=True, final_zero=True)
        self.assertEqual(r["status"], "failed")
        self.assertFalse(r["ok"])
        self.assertGreaterEqual(r["unreadable_regions"], 1)

    def test_short_read_is_a_failure(self):
        p = self.img()
        with failing_reads(2 * MiB, 3 * MiB, short=True):
            r = core.wipe(p, passes=1, verify=True, final_zero=True)
        self.assertEqual(r["status"], "failed")

    def test_no_verify_is_not_reported_as_verified(self):
        r = core.wipe(self.img(), passes=1, verify=False)
        self.assertEqual(r["status"], "completed_unverified")
        self.assertFalse(r["ok"])

    def test_flush_io_error_fails_the_wipe(self):
        with mock.patch.object(core.os, "fsync", side_effect=OSError(5, "EIO")):
            with self.assertRaises(OSError):
                core.wipe(self.img(1 * MiB), passes=1, verify=True)

    def test_flush_unsupported_is_tolerated(self):
        import errno
        with mock.patch.object(core.os, "fsync", side_effect=OSError(errno.EINVAL, "EINVAL")):
            r = core.wipe(self.img(1 * MiB), passes=1, verify=True)
        self.assertEqual(r["status"], "verified")
        self.assertEqual(r["log"][0]["flush"], "unsupported")

    def test_read_exact(self):
        p = self.img(64 * 1024)
        with core.Source(p) as s:
            self.assertEqual(len(s.read_exact(100, 5000)), 5000)
            with self.assertRaises(core.ReadError):
                s.read_exact(60 * 1024, 8 * 1024)        # past the end
        with failing_reads(0, 4096), core.Source(p) as s:
            with self.assertRaises(core.ReadError):
                s.read_exact(0, 512)
            self.assertEqual(s.read_at(0, 512), b"\0" * 512)   # recovery path still zero-fills...
            self.assertGreater(s.bad_sectors, 0)              # ...but now counts it


# ----------------------------------------------------------------------------- F03
class Destinations(Tmp):
    def test_same_device_unknown_is_refused(self):
        d = {"path": "/dev/sdz", "volumes": ["/mnt/x"], "system": False}
        with mock.patch.object(disks.os.path, "realpath", side_effect=RuntimeError("boom")):
            self.assertIsNone(disks.same_device(self.dir, d))
            with self.assertRaises(policy.Refused):
                policy.check_carve_output(self.dir, d)

    def test_same_device_true_is_refused(self):
        d = {"path": "/dev/sdz", "volumes": [], "system": False}
        with mock.patch.object(disks, "same_device", return_value=True):
            with self.assertRaises(policy.Refused):
                policy.check_image_dest(os.path.join(self.dir, "x.img"), d)

    def test_image_never_leaves_a_partial_file_under_the_real_name(self):
        src = self.img(2 * MiB)
        dest = os.path.join(self.dir, "out.img")
        with open(dest, "wb") as f:
            f.write(b"previous image")
        cancel = threading.Event()

        def prog(p):
            if p["done"] >= MiB:
                cancel.set()
        with mock.patch.object(core, "CHUNK", 256 * 1024), self.assertRaises(core.Cancelled):
            core.make_image(src, dest, progress=prog, cancel=cancel)
        with open(dest, "rb") as f:
            self.assertEqual(f.read(), b"previous image")      # untouched
        self.assertFalse(os.path.exists(dest + ".partial"))

    def test_image_reports_unreadable_sectors(self):
        src = self.img(2 * MiB)
        dest = os.path.join(self.dir, "out.img")
        with failing_reads(MiB, MiB + 512):
            r = core.make_image(src, dest)
        self.assertGreater(r["bad_sectors"], 0)
        self.assertEqual(os.path.getsize(dest), 2 * MiB)

    def test_image_onto_source_refused(self):
        src = self.img(MiB)
        with self.assertRaises(ValueError):
            core.make_image(src, src)


# ----------------------------------------------------------------------------- F04
def make_jpeg(n=40_000):
    body = os.urandom(n).replace(b"\xff", b"\x00")
    return b"\xff\xd8\xff\xe0\x00\x10JFIF\x00\x01\x01\x00\x00\x01\x00\x01\x00\x00" + \
           b"\xff\xda\x00\x08\x01\x01\x00\x00\x3f\x00" + body + b"\xff\xd9"


class Carving(Tmp):
    def disk_with_jpeg(self):
        p = os.path.join(self.dir, "disk.img")
        jpg = make_jpeg()
        with open(p, "wb") as f:
            f.write(b"\0" * MiB + jpg + b"\0" * MiB)
        return p, jpg

    def test_good_file_is_intact(self):
        p, jpg = self.disk_with_jpeg()
        files = []
        r = core.carve(p, os.path.join(self.dir, "out"), types=["jpg"], on_file=files.append)
        self.assertEqual(r["found"], 1)
        self.assertTrue(files[0]["intact"])
        with open(files[0]["path"], "rb") as f:
            self.assertEqual(f.read(), jpg)

    def test_unreadable_sectors_mark_the_file_incomplete(self):
        p, jpg = self.disk_with_jpeg()
        files = []
        real = core.Source._pread

        def fake(self_, off, ln):
            # the scan (16 MiB) and parser (64 KiB) reads see the data; the copy-out read
            # (~40 KiB) hits a bad sector
            if ln < 65536 and off <= MiB + 16_384 < off + ln:
                raise OSError(5, "injected")
            return real(self_, off, ln)
        with mock.patch.object(core.Source, "_pread", fake):
            core.carve(p, os.path.join(self.dir, "out"), types=["jpg"], on_file=files.append)
        self.assertTrue(files)
        self.assertFalse(files[0]["intact"])
        self.assertIn("_incomplete", files[0]["path"])
        self.assertFalse([x for x in os.listdir(os.path.dirname(files[0]["path"])) if x.endswith(".partial")])

    def test_rerun_into_same_folder_never_overwrites(self):
        p, jpg = self.disk_with_jpeg()
        out = os.path.join(self.dir, "out")
        a, b = [], []
        core.carve(p, out, types=["jpg"], on_file=a.append)
        core.carve(p, out, types=["jpg"], on_file=b.append)
        self.assertNotEqual(a[0]["path"], b[0]["path"])
        self.assertTrue(os.path.exists(a[0]["path"]) and os.path.exists(b[0]["path"]))


# ----------------------------------------------------------------------------- F01
class CliPolicy(Tmp):
    def test_system_drive_refused(self):
        listed = [{"id": "d0", "path": "/dev/sda", "name": "Boot", "size": 1, "volumes": ["/"],
                   "system": True, "confirm": "WIPE BOOT"}]
        d = policy.resolve_target("/dev/sda", listed)
        with self.assertRaises(policy.Refused):
            policy.check_wipe(d, "WIPE BOOT", 1)

    def test_unknown_device_refused(self):
        with self.assertRaises(policy.Refused):
            policy.resolve_target("/dev/does-not-exist", [])

    def test_wrong_confirmation_refused(self):
        d = policy.resolve_target(self.img(MiB), [])
        with self.assertRaises(policy.Refused):
            policy.check_wipe(d, "WIPE SOMETHING ELSE", 1)
        policy.check_wipe(d, d["confirm"], 1)

    def test_cli_wipe_refuses_system_drive_without_writing(self):
        from driverecover import cli
        listed = [{"id": "d0", "path": "/dev/sda", "name": "Boot", "size": 1, "volumes": ["/"],
                   "system": True, "confirm": "WIPE BOOT"}]
        with mock.patch.object(disks, "list_disks", return_value=(listed, None)), \
                mock.patch.object(core, "wipe") as w, mock.patch("builtins.input", return_value="WIPE BOOT"):
            with self.assertRaises(SystemExit):
                cli.main(["wipe", "/dev/sda"])
        w.assert_not_called()


# ----------------------------------------------------------------------------- F06
class JobAdmission(unittest.TestCase):
    def test_only_one_job_starts_under_concurrent_requests(self):
        from driverecover import server
        app = server.App(demo=True)
        gate = threading.Event()
        started, refused = [], []
        go = threading.Barrier(16)

        def req():
            go.wait()
            try:
                app.start("analyze", {}, lambda job, p, f: gate.wait(5))
                started.append(1)
            except ValueError:
                refused.append(1)
        ts = [threading.Thread(target=req) for _ in range(16)]
        [t.start() for t in ts]
        [t.join() for t in ts]
        gate.set()
        self.assertEqual(len(started), 1)
        self.assertEqual(len(refused), 15)


# ----------------------------------------------------------------------------- C01
FF = condense._ffmpeg()


@unittest.skipUnless(FF, "ffmpeg not available")
class VideoStreams(Tmp):
    def make(self, name, extra):
        p = os.path.join(self.dir, name)
        srt = os.path.join(self.dir, "s.srt")
        with open(srt, "w") as f:
            f.write("1\n00:00:00,000 --> 00:00:02,000\nhello\n")
        cmd = [FF, "-y", "-loglevel", "error", "-f", "lavfi", "-i", "testsrc2=size=640x360:rate=25:duration=3",
               "-f", "lavfi", "-i", "sine=duration=3", "-i", srt] + extra + [p]
        subprocess.run(cmd, check=True)
        return p

    def test_plan_keeps_subtitles_mkv(self):
        p = self.make("a.mkv", ["-map", "0", "-map", "1", "-map", "2", "-c:v", "mpeg4", "-q:v", "1", "-c:s", "srt"])
        info = condense._probe(p)
        maps, why, dropped = condense._stream_plan(info, "matroska")
        self.assertIsNone(why)
        self.assertIn("0:s?", maps)

    def test_plan_keeps_mov_text_mp4(self):
        p = self.make("a.mp4", ["-map", "0", "-map", "1", "-map", "2", "-c:v", "mpeg4", "-q:v", "1", "-c:s", "mov_text"])
        maps, why, _ = condense._stream_plan(condense._probe(p), "mp4")
        self.assertIsNone(why)

    def test_video_with_subtitles_keeps_them_after_condense(self):
        p = self.make("b.mkv", ["-map", "0", "-map", "1", "-map", "2", "-c:v", "mpeg4", "-q:v", "1", "-c:s", "srt"])
        st = {"skipped": 0, "done": 0, "saved": 0, "changed": 0, "errors": []}
        rows = []
        log = mock.Mock(row=lambda *a: rows.append(a))
        with mock.patch.object(condense, "_sample_ratio", return_value=0.3):
            condense._apply_videos({"items": [p]}, st, log, lambda d: None, threading.Event(), set(),
                                   video_preset="balanced", video_codec="h264", engine="software")
        self.assertEqual(st["errors"], [])
        after = condense._probe(p)
        self.assertEqual(sum(1 for x in after["streams"] if x[0] == "Subtitle"), 1, rows)

    def test_unknown_data_track_means_keep_original(self):
        info = {"streams": [("Video", "h264", ""), ("Audio", "aac", ""),
                            ("Data", "bin_data", " (gpmd / 0x646D7067), 50 kb/s")]}
        maps, why, _ = condense._stream_plan(info, "mp4")
        self.assertIsNone(maps)
        self.assertIn("gpmd", why)

    def test_phone_metadata_tracks_are_dropped_and_logged(self):
        info = {"streams": [("Video", "hevc", ""), ("Audio", "aac", ""),
                            ("Data", "none", " (mebx / 0x7862656D), 0 kb/s"),
                            ("Data", "none", " (tmcd / 0x64636D74)")]}
        maps, why, dropped = condense._stream_plan(info, "mov")
        self.assertIsNone(why)
        self.assertEqual(dropped, ["mebx", "tmcd"])

    def test_cover_art_keeps_original(self):
        info = {"streams": [("Video", "h264", ""), ("Video", "mjpeg", ", 600x600 (attached pic)")]}
        self.assertIsNone(condense._stream_plan(info, "mp4")[0])


# ----------------------------------------------------------------------------- C02
try:
    from PIL import Image
except ImportError:
    Image = None


@unittest.skipUnless(Image, "Pillow not available")
class PhotoMetadata(unittest.TestCase):
    def photo(self):
        warnings.simplefilter("ignore")
        im = Image.effect_noise((1200, 900), 60).convert("RGB")
        b = io.BytesIO()
        ex = Image.Exif()
        ex[0x010F] = "TestCam"
        im.save(b, "JPEG", quality=98, exif=ex.tobytes(), xmp=b"<x:xmpmeta>rating=5</x:xmpmeta>",
                icc_profile=b"\0" * 128, comment=b"first")
        return condense._splice_segments(b.getvalue(), [
            ("APP13", b"Photoshop 3.0\0" + b"8BIM\x04\x04" + b"\0" * 10),
            ("APP1", b"http://ns.adobe.com/xmp/extension/\0" + b"ext" * 10),
            ("COM", b"second")])

    def test_all_metadata_survives(self):
        data = self.photo()
        new, why = condense._encode_photo(data, "balanced")
        self.assertIsNone(why)
        self.assertLess(len(new), len(data))
        a, b = Image.open(io.BytesIO(data)), Image.open(io.BytesIO(new))
        keep = lambda im: [x for x in im.applist if not condense._pillow_writes(*x)]
        self.assertEqual(keep(a), keep(b))
        for k in ("exif", "icc_profile", "xmp"):
            self.assertEqual(a.info.get(k), b.info.get(k), k)

    def test_motion_photo_trailer_keeps_original(self):
        new, why = condense._encode_photo(self.photo() + b"\0\0\0\x18ftypmp42" + os.urandom(5000), "balanced")
        self.assertIsNone(new)
        self.assertIn("extra data", why)

    def test_zero_padding_is_fine(self):
        new, why = condense._encode_photo(self.photo() + b"\0" * 500, "balanced")
        self.assertIsNone(why)


# ----------------------------------------------------------------------------- C03 / C04
class CondenseFiles(Tmp):
    def st(self):
        return {"skipped": 0, "done": 0, "saved": 0, "changed": 0, "errors": []}

    def test_file_added_during_archiving_is_not_deleted(self):
        src = os.path.join(self.dir, "Old")
        os.makedirs(src)
        for i in range(5):
            with open(os.path.join(src, f"log{i}.txt"), "w") as f:
                f.write("same line\n" * 20000)
        late = os.path.join(src, "added-later.txt")
        real_test = zipfile.ZipFile.testzip

        def testzip(self_):
            with open(late, "w") as f:          # someone saves a file while the zip is checked
                f.write("important")
            return real_test(self_)
        st = self.st()
        with mock.patch.object(zipfile.ZipFile, "testzip", testzip):
            condense._apply_archives({"items": [{"path": src, "bytes": 5 * 200000}]}, st,
                                     mock.Mock(), lambda d: None, threading.Event(), set())
        self.assertEqual(st["errors"], [])
        self.assertTrue(os.path.exists(src + ".zip"))
        self.assertTrue(os.path.exists(late))
        self.assertEqual(os.listdir(src), ["added-later.txt"])

    def test_duplicate_that_is_the_same_file_is_kept(self):
        keep = os.path.join(self.dir, "a.bin")
        with open(keep, "wb") as f:
            f.write(os.urandom(100000))
        alias = os.path.join(self.dir, "alias.bin")
        try:
            os.link(keep, alias)
        except OSError:
            self.skipTest("hard links not supported here")
        h = condense._full_hash(keep, threading.Event())
        st = self.st()
        condense._apply_dupes({"items": [{"keep": keep, "remove": [alias], "hash": h, "size": 100000}]},
                              st, mock.Mock(), lambda d: None, threading.Event(), set())
        self.assertTrue(os.path.exists(alias) and os.path.exists(keep))
        self.assertEqual(st["changed"], 0)

    def test_real_duplicate_is_removed(self):
        keep, dup = os.path.join(self.dir, "a.bin"), os.path.join(self.dir, "b.bin")
        data = os.urandom(100000)
        for p in (keep, dup):
            with open(p, "wb") as f:
                f.write(data)
        h = condense._full_hash(keep, threading.Event())
        st = self.st()
        condense._apply_dupes({"items": [{"keep": keep, "remove": [dup], "hash": h, "size": 100000}]},
                              st, mock.Mock(), lambda d: None, threading.Event(), set())
        self.assertFalse(os.path.exists(dup))
        self.assertEqual(st["changed"], 1)


# ----------------------------------------------------------------------------- F07
class FreeSpaceLeftovers(Tmp):
    def test_foreign_folder_with_our_name_is_not_deleted(self):
        from driverecover import freespace
        d = freespace.tmp_dir(self.dir)
        os.makedirs(d)
        with open(os.path.join(d, "thesis.docx"), "w") as f:
            f.write("not ours")
        with self.assertRaises(ValueError):
            freespace.cleanup_leftovers(self.dir)
        self.assertTrue(os.path.exists(os.path.join(d, "thesis.docx")))

    def test_our_folder_is_cleaned(self):
        from driverecover import freespace
        freespace.make_work_dir(self.dir)
        freespace.cleanup_leftovers(self.dir)
        self.assertFalse(os.path.exists(freespace.tmp_dir(self.dir)))


# ----------------------------------------------------------------------------- F08
class UpdaterDigest(Tmp):
    def test_missing_digest_refused(self):
        from driverecover import updater
        u = updater.Updater.__new__(updater.Updater)
        u.version = "1.0.0"
        u.info = {"url": "https://github.com/x/y/releases/download/v9/Setup.exe", "latest": "9.0.0",
                  "size": 5, "sha256": None}
        resp = mock.MagicMock()
        resp.__enter__.return_value = resp
        resp.headers = {"Content-Length": "5"}
        resp.read.side_effect = [b"hello", b""]
        with mock.patch.object(updater.urllib.request, "urlopen", return_value=resp), \
                mock.patch.object(updater.tempfile, "gettempdir", return_value=self.dir):
            with self.assertRaises(ValueError):
                u.download(lambda p: None, threading.Event())
        self.assertEqual(os.listdir(self.dir), [])


if __name__ == "__main__":
    unittest.main(verbosity=2)
