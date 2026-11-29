# Changelog

## 1.9.0
- **Condense - Space usage:** see which folders take the most space (each total includes all its subfolders), drill into any folder, and see the largest files. **Condense** on a folder points Condense at it; **Open** shows it in File Explorer. Quick: it only lists files. A full Scan shows it too.

## 1.8.1
- **Condense:** only videos larger than **1.5 GB** are shrunk by default. Smaller videos are left as they are. Change the limit with **Only videos larger than** (it's remembered).

## 1.8.0
- **Condense - videos are much faster:** uses your graphics hardware's video encoder (NVIDIA, Intel Quick Sync, AMD or the Windows hardware encoder) when available, and a native encoder on ARM PCs (Snapdragon) instead of an emulated one. Choose **Best compression** for the slower processor encoder.
- Each video now shows its own progress, speed and time left, with a **Skip this video** button.
- If a video stops making progress for 5 minutes (for example the network share stops answering), it's stopped, the original is kept, and Condense moves on.
- Tested on Windows on ARM as well as Intel/AMD before every release.

## 1.7.2
- Drives are listed even before you click **Allow access** (uses a part of Windows that doesn't need administrator rights).
- **Condense** shows your mapped network drives and network locations as one-click buttons - visible even when Windows hides them from an app running as administrator - plus folders you've used before.
- The install script opens DriveRecover as a normal app, even from an administrator PowerShell window.

## 1.7.1
- **Fix:** an in-app update could start installing before DriveRecover had fully closed and leave the app broken ("Cannot find win-arm64"). The installer now waits for the app to close first.
- The installer and install script stop a video encoder left running by an interrupted Condense, which could block installing ("code 5"). Video encoding now always stops when DriveRecover closes.
- If an update ever doesn't finish, DriveRecover says so and offers **Try again**; after a successful update it confirms the new version.

## 1.7.0
- **Condense - videos:** the scan now test-encodes short clips of your own videos and shows the real savings for every setting (H.264 / H.265 x High / Balanced / Smallest). Click a setting to choose it - no rescan needed.
- New **Max video resolution** option (e.g. 4K -> 1080p).
- HDR videos (recent iPhones) can now be shrunk with H.265 and stay HDR.
- Each video gets a quick test before its full encode, so videos that won't shrink are skipped in seconds.

## 1.6.1
- If Windows hides the drive list until permission is given, DriveRecover shows Allow access straight away.

## 1.6.0
- **Opens like a normal app** - no Windows permission prompt when you start it. DriveRecover asks only when you use something that reads drives directly (Recover, Create image, Clean free space, Secure wipe), then reopens on the same screen with access. Condense, Settings and updates never ask.
- Updates install without any permission prompt.
- New simpler PowerShell installer: downloads the tested installer, checks its SHA-256 and installs it.

## 1.5.0
- **Updates:** DriveRecover checks for new versions when it opens and every 6 hours. A banner offers **Update now**, and **Settings** (gear icon) shows your version, release notes and a "Check for updates" button.
- Updates download the tested installer, verify its SHA-256 against GitHub, install silently and reopen the app.
- Automatic checks can be turned off in Settings.

## 1.4.0
- **Condense** for folders and network shares (`\\SERVER\Share`): remove duplicates, shrink photos and videos, compress files in place (NTFS), and pack old folders into archives. Every change is verified and logged.

## 1.3.0
- Normal Windows installer (DriveRecover-Setup.exe), built and tested on Windows by GitHub before each release.
- Opening DriveRecover again brings the open window to the front.

## 1.2.0
- **Clean free space:** overwrite deleted files' leftovers without touching your files, with optional secure delete and a report.

## 1.1.0
- Secure wipe: drive check (SMART, hidden area), proof files, verify every pass, and a printable wipe report.
