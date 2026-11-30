# Changelog

## 1.10.1
- **Allow access no longer closes the app:** after you chose Yes, the reopened window could fail to start and DriveRecover closed without a message. It was sharing its window data with the non-administrator window, which Windows' web component doesn't allow. Each access level now has its own, and the new window waits for the old one to close first.
- **Report a problem:** if DriveRecover closed unexpectedly or its window couldn't open, it says so the next time it opens and offers **Report on GitHub** (a prefilled issue opens in your browser, with the full report on your clipboard to paste; nothing is sent until you click Create) or **Save report file** (to attach to a chat). Your user name, computer name, home folder and session codes are removed. Also available any time in **Settings > Report a problem**, with a preview.
- If the window can't open, DriveRecover now shows a message instead of disappearing.

## 1.10.0
Safety fixes from an outside code review (details: `chatgpt-recommendations/06-claude-response.md`).
- **Secure wipe - verification can no longer pass by mistake:** a sector that couldn't be read used to be treated as zeros, so a final zero pass could "verify" sectors that were never read back. Unreadable or short reads now count as failures, and write-flush errors stop the wipe instead of being ignored.
- **Secure wipe - honest results:** a wipe run with verification off now says **Overwrite finished, but not verified** (in the app and the report) instead of "verified". On SSDs the report notes that spare blocks can't be reached by any software.
- **Command line:** `wipe`, `carve` and `image` follow the same rules as the app (system drive refused, unknown devices refused, same confirmation text, drive taken offline first).
- **Recover:** files with unreadable sectors or cut short are saved as `*_incomplete` and listed as Partial; nothing already in the folder is ever overwritten, and a second run in the same minute gets its own folder.
- **Create image:** written to a temporary file and renamed only when complete, so a stopped copy never replaces an existing image. Unreadable sectors are counted.
- **Destination checks:** if DriveRecover can't tell whether a folder is on the source drive, it refuses instead of assuming it's safe. Subst drives and junctions are resolved.
- **Condense - videos:** subtitles, chapters and (MKV) attachments are kept. Videos with cover art, several video tracks or telemetry/GPS tracks are left untouched with the reason in the log. Phone timing-metadata tracks are the only ones dropped, and the log says so. Each new video is checked for the same number of audio and subtitle tracks before it replaces the original.
- **Condense - photos:** XMP (including extended), IPTC, comments and every other metadata block are now kept. Motion photos (a video stored after the picture) are left untouched.
- **Condense - archives:** only files that went into the zip, unchanged, are deleted. A file saved into the folder while it was being zipped stays. Folders containing links or junctions are skipped.
- **Condense - duplicates:** never deletes a "duplicate" that is really the same file reached by another path.
- **Network share sign-in:** the password is passed to Windows directly, never on a command line.
- **Updates:** an installer without a published SHA-256 is refused (in the app and in `install.ps1`). `install.ps1` falls back to the newest release that has an installer. Releases now check that the installer is really attached (1.9.0 was published without it).
- Two tasks started at the same moment can no longer both run.
- Build tools are pinned (`requirements-build.txt`); new safety tests run on Windows, Linux and macOS before any release.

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
