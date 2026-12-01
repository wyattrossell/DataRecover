# DataRecover

Guided recovery for USB sticks and external drives that will not open properly (Windows 10/11).

**Get it** from the [latest release](https://github.com/wyattrossell/DataRecover/releases/latest):

- `DataRecover-Setup-x.y.exe` – the installer (recommended). Adds a Start menu entry, starts
  quickly, and can be removed from Windows' "Installed apps".
- `DataRecover.exe` – a stand-alone copy that runs without installing, for example from a
  second USB stick.

Never install or save the program onto the drive you are trying to recover.

## What it does

1. **Choose the drive** – lists connected drives (never the Windows system drive).
2. **Diagnose** – read-only checks: is storage reported, S.M.A.R.T. health record, a gentle
   reading test across the drive, partition map, file system, hidden items, and Windows' own error log.
   Each finding is explained in plain language with its usual cause and how to avoid it.
3. **Recover** – five steps, least risky first. Stop as soon as the files are back.

   | Step | What it does | Writes to the drive? |
   |---|---|---|
   | 1 Copy visible files | Copies what Windows can still see, skipping damaged files | No |
   | 2 Safe copy (image) | Sector-by-sector copy that works around bad areas; resumable | No |
   | 3 Rebuild from index | Reads FAT/exFAT/NTFS/ext/HFS+ directly, with names, folders and deleted files | No |
   | 4 Deep scan | Finds files by content when the index is gone (no names) | No |
   | 5 Repair | CHKDSK or TestDisk, behind a warning | **Yes** |

   Recovered files go to a folder you choose. The damaged drive itself is refused as a
   destination; a separate healthy partition on the same device is allowed (with a warning)
   only when no hardware fault was found.
4. **Finish** – summary, prevention tips, and optionally **erase and format** the old drive
   behind two separate warnings (tick-box acknowledgements, then typing `ERASE` after a
   5-second pause). After a successful format the recovered files can be copied back.

## Other features

- **Choose what to recover** – Step 3 lists everything it found (existing and deleted files) in a
  tree with tick boxes, search, quick filters (pictures, videos, documents, deleted only) and
  picture previews. Only the ticked files are copied.
- **"I just need deleted files back"** – a shortcut on the first screen that leads straight to
  Step 3 with only the deleted files pre-selected.
- **Quality check** – recovered pictures, PDFs, Office/zip files and MP4/MOV videos are test-opened.
  Deep-scan files that look incomplete are moved to a "Possibly damaged" folder; for Step 3 a
  list is written instead, so names and folders are left alone.
- **Space-saving drive copies** – empty areas of the drive take no room in the copy (NTFS
  destinations), with optional compression. The copy pauses safely if the destination fills up.
- **Counterfeit-drive detection** – a read-only check during diagnosis, plus an optional
  write-and-read-back test of the true capacity just before a drive is erased.
- **Guided partition map repair** – finds the file systems a wiped partition map used to point
  to and writes a new map (first sector only, with an undo file). Drives over 2 TB and odd cases
  are handed to TestDisk.
- **Drive letter fix** – assigns a letter when that is all that is wrong.
- **Hidden items** – the diagnosis also reports what File Explorer does not show, and where it is:
  - *Hidden files and folders* (hidden / system flags), with Windows' own housekeeping left out.
    Recognises the "shortcut virus" pattern (real folders hidden, fake shortcuts in their place)
    and refuses to open hidden programs. Items can be opened, copied to the safe location as
    ordinary visible files, or made visible again on the drive (a flag change, behind a warning).
  - *Hidden partitions*: areas with no drive letter, areas flagged hidden in an MBR or GPT map,
    Linux and Mac partitions, start-up and recovery areas, file systems missing from the map, and
    unassigned space. Each is shown with its position and size and the reason it is invisible.
    Files inside can be browsed and copied out without Windows (read-only), or the partition can be
    given a drive letter (unhiding it first if needed, behind a warning).
- **Resume** – a recovery in progress is remembered and offered again the next time the program
  starts, including continuing from the safe copy if the drive is no longer plugged in.
- **Report** – a one-page HTML summary of the diagnosis, what was done and what came back.
- **Update check** – at start-up the program asks GitHub whether a newer release exists (one
  request for the public release list; nothing about the user, computer or drives is sent). If
  there is one, a button appears in the side panel; the installer is downloaded only from this
  project's release pages, checked against the size and SHA-256 that GitHub publishes, and then
  run. The automatic check can be switched off under "Check for updates".

Steps 2–5 and the full diagnosis need administrator rights; the program offers to restart
itself elevated. If the administrator account is a different user, keep the .exe on a local
disk (not a network folder) so that account can reach it.

## Engines

Bundled unmodified in `tools\` (licences in `tools\THIRD_PARTY_NOTICES.txt`):
smartmontools 7.5, The Sleuth Kit 4.15.0, TestDisk & PhotoRec 7.2. The imaging step is
written here, following the GNU ddrescue method and writing a ddrescue-compatible map file.

## Developing

    powershell -ExecutionPolicy Bypass -File build.ps1      # builds dist\DataRecover.exe and dist\DataRecover-Setup-x.y.exe
    python DataRecover.pyw                                   # run from source (needs PySide6-Essentials)

The installer needs [Inno Setup 6](https://jrsoftware.org/isinfo.php) (`winget install JRSoftware.InnoSetup`);
without it only the stand-alone .exe is built. The installer script is `installer\DataRecover.iss`.

### Publishing a release

1. Raise `APP_VERSION` in `datarecover\util.py`, commit, and run `build.ps1`.
2. On GitHub: Releases → Draft a new release. Use the version number as the tag (`1.3` or `v1.3`),
   and write a few lines about what changed; installed copies show that text in their update window.
3. Attach `dist\DataRecover-Setup-x.y.exe` (keep "Setup" in the name: that is how the program
   finds the installer) and, optionally, `dist\DataRecover.exe`.
4. Publish. Copies of the program with a lower version number will offer the update the next time
   they start. Drafts and pre-releases are not offered.

Tests (the first two use simulated damaged disk images and need `pyfatfs` and `setuptools<81`):

    python tests\test_engines.py <empty work folder>
    python tests\ui_smoke.py <empty work folder> [bootsector|nombr|wiped|healthy]
    python tests\real_drive_test.py <letter> <size in bytes> <log file> <work folder>   # elevated; ERASES that drive
    python tests\format_test.py <disk number> <size in bytes> <log file>                # elevated; ERASES that drive

## Limits

- A drive that reports no capacity, is not detected at all, or clicks/beeps needs a
  professional recovery laboratory; software cannot reach it.
- BitLocker-encrypted drives must be unlocked in Windows first.
- Deleted files and deep-scan results can be incomplete if their space was reused.
