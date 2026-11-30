# DriveRecover

Recover deleted files, image failing drives, and securely wipe drives on Windows 11/10, macOS and Linux (Debian, Ubuntu, Fedora…).

- **Recover:** scans every byte of a drive for photos, documents, videos, audio and archives. It works after deletion, a quick format, or a damaged file system. The source drive is opened read-only and never written to.
- **Analyze:** a sector map shows how much of the drive still holds data and how much is empty or wiped, so you know what to expect before recovering.
- **Create image:** copies a failing drive to one file, skipping unreadable sectors, so you can recover from the copy.
- **Clean free space:** overwrites the empty space on a drive you still use, where deleted files still live, without touching your current files. It can also securely delete chosen files and prove their old sectors no longer hold the data.
- **Condense:** frees space on a folder or network share (`\\\\SERVER\\Share`). It removes duplicates, shrinks photos and videos, compresses files in place, and packs old folders into archives. Everything is verified before replacing, keeps file dates, and is logged.
- **Secure wipe:** 1–35 passes, then reads the last pass back to verify it. It refuses to wipe the drive your computer is running from, and you have to type a phrase like `WIPE DISK 1` to confirm.

## Condense a server or folder

Type a network path like `\\\\SERVER\\Share\\Photos`, or a mapped drive like `Z:\\Photos`, and click **Scan**. DriveRecover shows how much each method would save before anything changes:

| Method | What it does | Typical savings |
|---|---|---|
| Remove duplicate files | Deletes byte-identical copies, keeping the oldest | Often the biggest win in photo libraries |
| Shrink photos | Re-encodes JPEGs, keeping EXIF data (date, camera, GPS), orientation and file dates | 20-60% per photo |
| Shrink videos | Re-encodes to H.264 (plays everywhere) or H.265 (smaller), keeping resolution, audio and recording date | 30-70% for phone videos |
| Compress in place | Lossless NTFS compression; files open normally | Documents, logs, RAW and WAV files; nothing for JPEG/MP4 |
| Pack old folders | Zips folders untouched for N months | Same as above; skipped when it wouldn't help |

Before replacing anything, DriveRecover checks the new version:
- a re-encoded photo has to open correctly
- a re-encoded video has to have the same length
- archives have to pass a CRC check
- the new file has to be at least 10% smaller

It's then swapped in atomically. Every action goes to a CSV log in `Documents\\DriveRecover Reports`.

Shrinking photos and videos replaces the originals. At High quality the difference isn't visible, but back up anything irreplaceable first. If the share asks for a password, DriveRecover asks for it.

## Clean free space (protect a drive you keep using)

Deleting a file only removes its name; its data stays on the disk until something overwrites it. That's what recovery tools find, whether that's Disk Drill or PhotoRec, Foremost and Autopsy on Kali, CAINE or SystemRescue. **Clean free space** removes those leftovers:

1. **Fill:** fills all free space with random data. Random data means NTFS compression or an SSD controller can't skip any of it.
2. **Verify:** reads the fill back with Windows' cache bypassed, so it checks the actual disk.
3. **Clear deleted names:** on NTFS, reuses freed file-table entries so deleted file names and tiny files disappear too.
4. **Clean up:** deletes the fill files.
5. **TRIM:** on SSDs, runs TRIM afterwards.

The report shows how much free space was written and confirms that none was left unwritten.

Under **Securely delete files**, add files you want gone for good. DriveRecover records where each one sits on the disk, overwrites and deletes it, cleans the free space, then reads those old sectors again to show the data is gone.

Two things it can't reach: copies of the file elsewhere (backups, cloud sync, OneDrive, Windows "Previous Versions"/shadow copies), and the unused space at the end of other files' clusters. For full protection against someone who takes the drive, turn on **BitLocker**.

## Proving a wipe (the "can anyone recover it?" test)

1. Copy a few files (each over 4 KB) onto the hard drive you'll wipe. Then safely eject it and plug it back in, so the files are definitely written to the disk.
2. Open **Secure wipe** and select the drive. The **Drive check** reads the model, serial number and SMART data, and looks for:
   - retired (reallocated) sectors
   - a Host Protected Area (HPA)

   These are the only places an overwrite can't reach. If the check finds none, every sector is covered.
3. Under **Proof files**, add the files. DriveRecover fingerprints each one (SHA-256) and finds exactly where it sits on the disk, confirming that by reading the raw sectors back.
4. Choose your passes (for example 10) and tick **Verify every pass**. Type the confirmation phrase and wipe.
5. When it finishes, DriveRecover saves a **wipe report** to `Documents\DriveRecover Reports`. The report shows:
   - the drive's identity
   - the checks
   - every pass and its verification
   - the bytes at each proof file's location before the wipe (the file's data) and after (zeros)

   Hand over the drive and the report. Anyone can try any recovery tool on it.

## What's possible and what isn't

| Situation | Recoverable? |
|---|---|
| Deleted, emptied Recycle Bin, quick format (hard drive) | Usually yes, until new files overwrite the space |
| Deleted on an SSD with TRIM on (most modern PCs) | Often not: the SSD erases deleted blocks within minutes |
| Overwritten by a wipe (1, 3, 5 or 35 passes) | **No.** No software or lab can recover overwritten data |

One overwrite pass is enough on modern hard drives (NIST SP 800-88). Passes **cannot** reliably wipe SSDs because their spare blocks are hidden from software. For SSDs, use the drive's own Secure Erase or Sanitize (the app shows how).

## Windows 10/11: download and install

Download **[DriveRecover-Setup.exe](https://github.com/unknownleaves/driverecover/releases/latest/download/DriveRecover-Setup.exe)** and double-click it. Every release is built and tested on Windows by GitHub before it's published: the app has to open from the Start Menu, reuse its window when opened a second time, and uninstall cleanly.

## Windows: one-line install (alternative)


Open **PowerShell** (Start, then type "PowerShell") and paste:

```powershell
irm https://raw.githubusercontent.com/unknownleaves/driverecover/main/install.ps1 | iex
```

The script:
- installs Python 3.12 if you don't have it (only used to build the app; other Python versions are left alone)
- makes sure the Windows WebView2 component is present (it draws the app's window; built into Windows 11)
- downloads and builds DriveRecover as its own app (its own window and taskbar icon, not a browser)
- installs it to `%LOCALAPPDATA%\Programs\DriveRecover`
- adds Start Menu and Desktop shortcuts
- registers the app in **Settings → Apps** so you can uninstall it there

Installing doesn't need admin rights, and DriveRecover opens like any app. Windows asks for permission only when you use a feature that reads drives directly. The installer opens DriveRecover when it's done.

If it doesn't open, run `Get-Content "$env:TEMP\DriveRecover.log" -Tail 30` and look at the last lines.

From a downloaded copy, run `powershell -ExecutionPolicy Bypass -File .\install.ps1`. Add `-NoDesktopShortcut` to skip the Desktop shortcut, or `-Uninstall` to remove the app.

## Windows 11: build it yourself

1. Install Python 3.9+ from python.org and tick **Add python.exe to PATH**.
2. Double-click **`build_windows.bat`**. It creates `dist\DriveRecover.exe` with the app icon.
3. Run `DriveRecover.exe`. It opens without an administrator prompt; when a task needs to read or write a drive directly, click **Allow access** and Windows asks once.

To run without building, double-click `run_windows.bat`.

The `.exe` isn't code-signed, so SmartScreen may warn the first time. Choose **More info → Run anyway**.

## macOS

```bash
./build_mac.sh        # creates dist/DriveRecover.app
```
The app asks for your password to read drives. macOS may also ask you to allow **Full Disk Access** in System Settings → Privacy & Security.

## Linux (Debian/Ubuntu)

```bash
sudo apt install python3-venv dpkg zenity
./build_linux.sh      # creates dist/DriveRecover and a .deb
sudo apt install ./dist/driverecover_1.0.0_amd64.deb
```
Or run from source with `./run.sh`. It asks for your password through polkit. The window opens in Chrome, Chromium or Edge, or in a native window if `pywebview` is installed.

## Try it safely first

```bash
python DriveRecover.py --demo
```
Demo mode uses practice drives stored as files, so no real disk is touched. You can analyze, recover, image and wipe them freely.

## Command line

```bash
python driverecover-cli.py list
python driverecover-cli.py analyze \\.\PhysicalDrive1
python driverecover-cli.py carve   \\.\PhysicalDrive1 -o D:\Recovered --types jpg,pdf,docx
python driverecover-cli.py image   \\.\PhysicalDrive1 D:\drive.img
python driverecover-cli.py wipe    \\.\PhysicalDrive1 --passes 3
```
On macOS use `/dev/rdisk2`; on Linux use `/dev/sdb`.

## Tips for the best recovery

1. Stop using the drive straight away. Every write can overwrite deleted files.
2. Always save recovered files to a **different** drive. The app blocks saving to the source drive.
3. Is the drive clicking or very slow? Use **Create image** first, then recover from the image.
4. Recovered files get new names, because original names and folders aren't stored with the file data. Files stored in scattered pieces may come back partly damaged.

## Supported file types

JPEG, PNG, GIF, BMP, WebP, HEIC, PDF, DOCX/XLSX/PPTX, DOC/XLS/PPT, EPUB, ZIP, JAR, MP4, MOV, M4A, AVI, WAV, MP3, SQLite.

## How it's built

The app uses only Python's standard library, with optional `pywebview` for a native window. It's made of:
- `driverecover/core.py`: the recovery, analysis, imaging and wipe engine
- `driverecover/disks.py`: the per-OS drive layer (PowerShell Storage cmdlets, `diskutil`, `lsblk`)
- `driverecover/server.py`: a local server bound to 127.0.0.1, protected by a random per-launch token
- `driverecover/ui/index.html`: the interface

The interface opens in a native window, or as a chromeless Microsoft Edge app window on Windows.
