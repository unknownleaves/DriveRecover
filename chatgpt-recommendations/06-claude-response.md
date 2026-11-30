# 06 — Claude's response and decision log

Response to the review in files 01–05. Each finding was checked against the code at v1.9.0
(`bd7549b`) before anything was changed. Fixes ship in **v1.10.0**. They are incremental: there's no
rewrite, and the GUI and features are unchanged. Every fix has a regression test in
`tests/test_safety.py`. Those tests use temp files and fault injection only; no physical drive is
opened or written. CI runs them on Windows, Linux and macOS, and a release waits for all of them.

Status key: **Fixed**, **Partly fixed** (what's left is listed), **Deferred** (agreed, not yet done),
**Owner decision** (changes a default or costs money, so it's the owner's call), **Disagree**.

## Confirmed beyond the review

- **v1.9.0 false pass, reproduced.** On v1.9.0 code, a wipe with a final zero pass and an
  unreadable 4 KiB region returns `ok = True, bad_regions = 0`. F02 below is a real defect, not a
  theoretical one.
- **Unverified wipes reported as verified (not in the review).** With verification turned off,
  `ok` was `True`, so both the app and the report said "Wipe complete and verified". Fixed with F02.
- **v1.9.0 release had no installer (not in the review).** The release was published with no
  `DriveRecover-Setup.exe`, and the publish step still reported success. `install.ps1` fails on it,
  and that's why CI failed on the review's own doc commits. Now the release job checks the attached
  file's size and SHA-256 and fails if it's missing. `install.ps1` falls back to the newest release
  that has an installer, with a warning.
- **JPEG parser bug (not in the review).** The parser missed an end marker sitting in the last 2
  bytes of its input, which is what happens for a photo at the very end of a drive. Fixed while
  adding C02.

## Foundation (01)

| ID | Verdict | Status | What changed / why |
|---|---|---|---|
| F01 shared destructive policy | Agree | **Fixed** | New `policy.py` used by both `server.py` and `cli.py`. CLI `wipe` now resolves the target to the same disk record as the app, so the system drive and unknown devices are refused. It also uses the same confirmation text, takes the drive offline first, and exits 2 on a failed verify. CLI `carve` and `image` use the same destination checks. A full `OperationService` with device-identity locks is **deferred**: the single-job lock (F06) plus one shared policy covers the real risk for a one-user desktop app. |
| F02 read errors ≠ zeros | Agree | **Fixed** | `Source.read_exact()` raises `ReadError` on any I/O error or short read and never zero-fills. Wipe verification uses it, and unreadable regions count as failures. Write passes now flush, and a real I/O error on flush fails the wipe. "Flush not supported" on raw devices is only noted. Results carry `status`: `verified`, `completed_unverified` or `failed`; a cancel stays the job state `cancelled`. Zero-filling remains only for recovery and imaging, where it's standard (ddrescue does the same), and it is now counted (`bad_sectors`). |
| F03 destination safety | Agree | **Fixed** | `same_device()` returns `None` when it can't tell, and the policy refuses on `None`. It resolves subst drives, junctions and symlinks (`realpath`), and network paths are treated as other drives. Images are written to `<dest>.partial` and renamed only when complete, so an existing image survives a cancel. Destinations that are devices or the source itself are refused. |
| F04 recovery correctness | Agree | **Fixed** | Carved files are written under a temporary name. A file cut short, or containing zero-filled unreadable sectors, is saved as `*_incomplete` and shown as Partial. `recovery_log.csv` gains `written` and `status` columns, and the totals count bytes actually written. Nothing in the folder is overwritten (name clashes get `_2`), and a second run in the same minute gets its own folder. |
| F05 imaging map/resume | Agree | **Deferred** | P1. Bad sectors are now counted. A ddrescue-style map with resume is a larger feature, planned separately. |
| F06 job admission | Agree | **Fixed** | Check-and-claim now happens under one lock; the test fires 16 simultaneous starts and exactly 1 wins. Wipe cleanup errors (bringing the drive back online) are shown with the result instead of being swallowed. |
| F07 geometry and honest claims | Partly agree | **Partly fixed** | The README and UI already said overwriting can't reach SSD spare blocks and recommended Secure Erase/Sanitize. The *report* didn't: on SSDs it now says "Overwrite verified - SSD caveat" and recommends a device-native purge. Free-space cleanup now deletes only a folder DriveRecover created (marker file, or nothing but its own fill files); a same-named folder of yours is refused. The stale "asks for administrator rights at launch" line in the README is fixed. Still **deferred**: OS-reported geometry instead of size probing (the probe is only a fallback when seeking fails), and warnings about free-space saturation on the system volume. |
| F08 privilege and supply chain | Agree | **Partly fixed** | SMB sign-in uses `WNetAddConnection2W`, so the password is never on a command line; a CI check runs it against a real share. Updates without a published SHA-256 are refused, both in the app and in `install.ps1`. Build tools are pinned in `requirements-build.txt` to the last known-good versions. See the next two rows for what's left. |
| F08 ARM ffmpeg pin | Agree with the goal | **Deferred** | BtbN deletes old dated builds, so pinning their URL would break builds later. The workable fix is to mirror one vetted build as an asset in this repo and verify its hash. That means redistributing a GPL binary, with source-offer obligations, so it needs the owner's OK. |
| F08 signing, signed manifest, Actions SHA pins | Agree | **Owner decision / deferred** | Authenticode signing needs a paid certificate, which is the owner's call. Until then, the GitHub-published SHA-256 is now *required*, not optional. Pinning Actions to SHAs is low risk and planned next. |

## Content preservation (02)

| ID | Verdict | Status | What changed / why |
|---|---|---|---|
| C01 video streams | Agree | **Fixed** | Subtitles are kept (`-c:s copy`; MP4/MOV only when they're `mov_text`), along with MKV attachments and chapters. Videos with cover art, several video tracks, or unknown data/telemetry tracks (e.g. GoPro `gpmd`) are left untouched, with the reason in the log. The phone timing-metadata tracks `mebx` and `tmcd` are the only ones dropped on purpose; skipping every iPhone video for them would make video condensing useless, and the log names what was dropped. After encoding, the audio, subtitle and attachment track counts must match the original before it is replaced. |
| C02 photo metadata | Agree | **Fixed** | EXIF, ICC and XMP are written back and checked byte-for-byte after encoding. Extended XMP, IPTC (APP13), comments and every other APP segment are copied back verbatim and compared. Photos with data after the image (motion photos with an embedded video) and MPO/multi-picture files are left untouched. |
| C03 archive race | Agree | **Fixed** | No more blanket `rmtree`: only files that went into the zip and are unchanged (same size and modified time) are deleted, then empty folders are removed. A file saved during archiving stays (tested). Folders containing links or junctions are skipped. |
| C04 duplicates | Partly agree | **Fixed / owner decision** | Fixed: a "duplicate" that is the same file reached by another path (alias, mapped twice, hard link) is never deleted. The file is re-hashed right before deletion, as before; the remaining window between hash and delete is milliseconds. Quarantine instead of delete is an **owner decision**: the owner chose "Replace automatically". |
| C05 transaction model | Agree in principle | **Deferred / owner decision** | Each step is already verified before the swap (`os.replace`). A journal with undo is worth doing together with the quarantine option above. |

## Performance (03) and roadmap (04)

- **Performance:** agree that a baseline comes first. No performance changes in this release.
- **Roadmap, done:**
  - pytest-style fault-injection tests (stdlib `unittest`, so no extra dependency);
  - no physical-device writes in tests;
  - `tests/test_condense.py` refuses any existing folder it didn't create (it used to `rmtree` its argument);
  - Linux and macOS CI;
  - pinned build tools;
  - this decision log.
- **Roadmap, deferred:** schema validation of API payloads, Actions SHA pins, and the ffmpeg mirror.

## Needs the owner's decision

1. **Quarantine instead of delete in Condense** (C04/C05): keep originals in a recycle folder for N days, at the cost of temporarily using more space.
2. **Code signing certificate** (F08): yearly cost, but it removes SmartScreen warnings and proves who built the installer.
3. **Hosting a pinned ARM ffmpeg build in this repo's releases** (F08): GPL redistribution obligations apply.
