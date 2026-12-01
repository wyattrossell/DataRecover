"""Read-only diagnosis of a drive: works out what is wrong and explains it in plain language."""
from __future__ import annotations

import json
import os
import threading
import time
from dataclasses import dataclass, field

from . import capacity, hidden, smart
from .devices import Disk
from .rawio import RawSource, parse_mbr, sniff_fs
from .util import human, is_admin, powershell

OK, INFO, WARN, BAD = "ok", "info", "warn", "bad"


@dataclass
class Finding:
    key: str
    severity: str
    title: str
    what: str                 # what is wrong, in plain words
    cause: str = ""           # how this usually happens
    prevent: str = ""         # how to avoid it next time
    action: str = ""          # a fix the program can offer directly (e.g. 'assign_letter')


@dataclass
class Diagnosis:
    findings: list[Finding] = field(default_factory=list)
    physical: bool = False            # signs of hardware failure -> handle the drive as little as possible
    fatal: bool = False               # software cannot reach the drive at all
    readable_roots: list[str] = field(default_factory=list)   # e.g. ["E:\\"] that Windows can still list
    recommended: str = ""             # copy | image | scan | deep | ""
    headline: str = ""
    advice: str = ""
    limited: bool = False             # ran without admin rights
    encrypted: bool = False
    fake_size: int = 0                # real capacity, if the drive lies about its size
    hidden_parts: list = field(default_factory=list)   # hidden.HiddenPart: areas Windows does not show
    hidden_files: dict | None = None  # result of hidden.scan_files (None = not looked for)

    @property
    def hidden_count(self) -> int:
        return len(self.hidden_parts) + len((self.hidden_files or {}).get("items", []))

    def has(self, key: str) -> bool:
        return any(f.key == key for f in self.findings)


PREVENT_EJECT = ("Always use “Safely Remove Hardware / Eject” before unplugging, and wait for any activity "
                 "light to stop. Never unplug while files are being copied.")
PREVENT_BACKUP = ("Keep important files in at least two places (for example this drive plus a cloud folder or a "
                  "second drive). A single copy on a USB drive is never safe.")
PREVENT_WEAR = ("Flash drives and hard drives wear out. Replace drives that are several years old or that have "
                "ever shown errors, and buy known brands from reputable sellers (counterfeit drives are common).")
PREVENT_HANDLING = ("Avoid drops, knocks, heat and moving a hard drive while it is spinning. Plug external hard "
                    "drives directly into the computer rather than an unpowered hub, using a good cable.")


def _can_list(root: str, timeout: float = 20) -> bool | None:
    box: list = []

    def work():
        try:
            os.listdir(root)
            box.append(True)
        except OSError:
            box.append(False)

    t = threading.Thread(target=work, daemon=True)
    t.start()
    t.join(timeout)
    return box[0] if box else None


def _events(disk: Disk) -> dict:
    letters = "|".join(disk.letters) or "~"
    script = rf"""
$ErrorActionPreference='SilentlyContinue'
$ev = Get-WinEvent -FilterHashtable @{{LogName='System'; StartTime=(Get-Date).AddDays(-14);
  ProviderName='disk','Ntfs','volmgr','exfat','fastfat','Microsoft-Windows-Ntfs'}} -MaxEvents 4000 |
  ? {{ $_.Message -match 'Harddisk{disk.number}\\|Disk {disk.number} |volume ({letters}):' }}
$g = @{{}}; foreach ($e in $ev) {{ $k = "$($e.ProviderName):$($e.Id)"; $g[$k] = 1 + [int]$g[$k] }}
$g | ConvertTo-Json -Compress
"""
    rc, out, _ = powershell(script, timeout=60)
    try:
        return json.loads(out[out.index("{"):]) or {}
    except (ValueError, IndexError):
        return {}


def read_test(src: RawSource, cancel: threading.Event, samples: int = 40, chunk: int = 256 * 1024,
              progress=lambda f: None) -> dict:
    size = src.size
    if size <= 0:
        return {"tested": 0, "errors": 0, "slow": 0}
    chunk = min(chunk, max(src.sector, (size // src.sector) * src.sector))
    span = max(0, size - chunk)
    offsets = sorted({(span * i // max(1, samples - 1)) // src.sector * src.sector for i in range(samples)})
    errors = slow = 0
    for i, off in enumerate(offsets):
        if cancel.is_set():
            break
        t = time.time()
        try:
            src.read_at(off, chunk)
        except OSError:
            errors += 1
        if time.time() - t > 2.0:
            slow += 1
        progress((i + 1) / len(offsets))
        if errors >= 8:      # clearly failing: stop poking it
            break
    return {"tested": len(offsets), "errors": errors, "slow": slow}


def diagnose(disk: Disk, cancel: threading.Event | None = None, step=lambda name, state, detail="": None) -> Diagnosis:
    cancel = cancel or threading.Event()
    d = Diagnosis()
    add = d.findings.append
    can_raw = disk.is_image or is_admin()
    d.limited = not can_raw

    # ---- 1. Is the drive there at all? --------------------------------------------------------
    step("connect", "run")
    if disk.no_media or (not disk.is_image and disk.size == 0):
        d.fatal = True
        add(Finding("no_media", BAD, "The drive is detected, but it reports no storage",
                    "Windows can see that something is plugged in, but the device says it has no storage inside "
                    "(0 bytes / “No Media”). The small controller chip that manages the memory has usually failed. "
                    "No software can read a drive in this state.",
                    "Flash drive controller failure, often after a power surge, being pulled out during a write, "
                    "physical bending of the plug, or simply wear.",
                    PREVENT_BACKUP + " " + PREVENT_EJECT))
        step("connect", "bad", "No storage reported")
        d.headline = "This drive cannot be read by software"
        d.advice = ("First try a different USB port (directly on the computer, not a hub), a different cable, and "
                    "a different computer. If it still shows no capacity, the only remaining option is a "
                    "professional data recovery laboratory, which can read the memory chip directly. Do not keep "
                    "plugging it in and out, and do not let any program “repair” it.")
        return d
    if disk.offline:
        add(Finding("offline", WARN, "Windows has the drive switched “offline”",
                    "The drive is connected but Windows is deliberately not using it. This is a setting, not damage.",
                    "Usually a signature clash with another drive, or a policy on this computer.",
                    "No action needed; it can be brought online in Disk Management."))
    step("connect", "ok", human(disk.size))

    # ---- 2. Health record ---------------------------------------------------------------------
    step("smart", "run")
    if disk.is_image:
        step("smart", "skip", "Not applicable to image files")
    elif not can_raw:
        step("smart", "skip", "Needs administrator rights")
    else:
        s = smart.read(disk.number)
        if not s["available"]:
            step("smart", "skip", "This drive does not provide a health record (normal for most USB sticks)")
        elif s["problems"]:
            d.physical = True
            add(Finding("smart", BAD, "The drive's own health record shows physical damage",
                        "The drive keeps an internal log of its condition. It reports: " + " ".join(s["problems"]) +
                        " This means parts of the drive are wearing out or damaged, and it is likely to get worse "
                        "each time the drive is used.",
                        "Age and wear, heat, knocks or drops, or a manufacturing fault.",
                        PREVENT_WEAR + " " + PREVENT_HANDLING))
            step("smart", "bad", "Physical damage recorded")
        else:
            bits = []
            if s["hours"]:
                bits.append(f"{s['hours']:,} hours of use")
            if s["temperature"]:
                bits.append(f"{s['temperature']} °C")
            step("smart", "ok", ", ".join(bits) or "No damage recorded")

    # ---- 3. Reading test and structure --------------------------------------------------------
    step("read", "run")
    layout = None
    alias = None
    boot_types: dict[int, str] = {}
    spare_boot = False
    if not can_raw:
        step("read", "skip", "Needs administrator rights")
    else:
        try:
            with RawSource(disk.path, disk.size, disk.sector) as src:
                rt = read_test(src, cancel, progress=lambda f: step("read", "run", f"{int(f * 100)}%"))
                alias = capacity.alias_check(src)
                try:
                    sector0 = src.read_at(0, max(4096, disk.sector))
                    layout = parse_mbr(sector0)
                    starts = [0] if layout["kind"] == "superfloppy" else \
                        [p[0] for p in layout["parts"] if p[2] != 0xEE]
                    starts += [v.offset // disk.sector for v in disk.volumes]
                    for lba in sorted(set(starts)):
                        try:
                            fs = sniff_fs(src.read_at(lba * disk.sector, 4096))
                            if not fs:
                                alt = sniff_fs(src.read_at((lba + 6) * disk.sector, 4096))
                                if alt:
                                    spare_boot = True
                            boot_types[lba] = fs
                        except OSError:
                            boot_types[lba] = ""
                except OSError:
                    layout = {"kind": "unreadable", "parts": []}
            if rt["errors"]:
                d.physical = True
                add(Finding("read_errors", BAD, "Parts of the drive cannot be read",
                            f"A gentle reading test at {rt['tested']} spots across the drive failed at "
                            f"{rt['errors']} of them. The drive has physically damaged areas (“bad sectors”), or "
                            "its connection keeps dropping. Every extra minute of use risks making this worse.",
                            "Worn-out flash memory, a hard drive that was knocked or dropped, a failing drive "
                            "motor or head, or a faulty cable, port or enclosure.",
                            PREVENT_HANDLING + " " + PREVENT_WEAR))
                step("read", "bad", f"{rt['errors']} of {rt['tested']} test spots unreadable")
            elif rt["slow"] >= 3:
                d.physical = True
                add(Finding("slow", WARN, "The drive is responding very slowly",
                            f"{rt['slow']} of {rt['tested']} test reads took several seconds each. Drives slow "
                            "down like this when they struggle to read weak areas, which is an early sign of "
                            "physical failure.",
                            "Wear, early mechanical failure, or a poor cable or port.",
                            PREVENT_WEAR))
                step("read", "warn", "Very slow responses")
            else:
                step("read", "ok", f"All {rt['tested']} test spots read normally")
        except OSError as e:
            d.physical = True
            add(Finding("no_open", BAD, "The drive does not respond to read requests",
                        f"Windows lists the drive, but it could not be opened for reading ({e.strerror or e}). "
                        "The drive may be disconnecting, or its electronics may be failing.",
                        "A failing drive or enclosure, or a bad cable or USB port.",
                        PREVENT_HANDLING))
            step("read", "bad", "Could not be opened")

    # ---- 3b. Honest about its size? -----------------------------------------------------------
    step("capacity", "run")
    if not can_raw:
        step("capacity", "skip", "Needs administrator rights")
    elif alias and alias["fake"]:
        d.fake_size = alias["real_size"]
        add(Finding("fake_capacity", BAD, "This drive is lying about its size (counterfeit)",
                    f"The drive claims to hold {human(disk.size)}, but its storage starts repeating after about "
                    f"{human(alias['real_size'])}. It is a counterfeit: a small drive reprogrammed to report a "
                    "bigger size. Anything saved past the real limit was silently written on top of older "
                    "files or thrown away, which is why files on it turn out corrupted. Files stored early in "
                    "the drive's life are the most likely to be intact.",
                    "Fake-capacity drives are sold cheaply online and at markets, often with a famous brand "
                    "name printed on them.",
                    "Buy storage from reputable sellers, be suspicious of prices far below normal, and test a "
                    "new drive's true capacity before trusting it. This drive should be thrown away."))
        step("capacity", "bad", f"Really about {human(alias['real_size'])}, not {human(disk.size)}")
    elif alias and alias["conclusive"]:
        step("capacity", "ok", "No sign of a counterfeit (quick read-only check)")
    else:
        step("capacity", "skip", "Could not be judged without writing to the drive")

    # ---- 4. Partition layout ------------------------------------------------------------------
    step("layout", "run")
    lost_partition = False
    if disk.is_image:
        lost_partition = bool(layout) and layout["kind"] in ("empty", "unknown")
    else:
        lost_partition = disk.style == "RAW" or (not disk.volumes and disk.size > 0)
        if layout and layout["kind"] == "superfloppy":
            lost_partition = False
        elif layout and layout["kind"] == "empty":
            lost_partition = True       # USB sticks: Windows still shows one (unreadable) volume when the map is blank
    if lost_partition:
        add(Finding("no_partition", BAD, "The drive's “table of contents” for partitions is missing",
                    "The very first part of a drive holds a small map saying where the storage areas (partitions) "
                    "begin and end. On this drive that map is blank or damaged, so Windows treats the whole drive "
                    "as empty or “not initialized”. Your files are very likely still there, just not being "
                    "pointed to.",
                    "Unplugging during a write, a power cut, a virus, or accidentally starting to set up the drive "
                    "on another device (TV, camera, games console, another operating system).",
                    PREVENT_EJECT + " If Windows offers to “initialize” or “format” a drive that should have "
                    "files on it, always choose Cancel."))
        step("layout", "bad", "Partition map missing or damaged")
    else:
        kind = disk.style or (layout or {}).get("kind", "")
        step("layout", "ok", f"{len(disk.volumes) or 1} storage area(s) found" + (f" ({kind})" if kind else ""))

    # ---- 5. File system -----------------------------------------------------------------------
    step("fs", "run")
    fs_notes = []
    if "BitLocker" in boot_types.values():
        d.encrypted = True
        add(Finding("bitlocker", WARN, "The drive is encrypted with BitLocker",
                    "The contents are scrambled on purpose and can only be read after unlocking with the password "
                    "or 48-digit recovery key. Recovery tools cannot see through encryption.",
                    "This is a security feature, not a fault.",
                    "Keep the BitLocker recovery key somewhere safe (your Microsoft account, a printout, or your "
                    "IT department)."))
    for v in disk.volumes:
        name = f"{v.letter}:" if v.letter else f"partition {v.number}"
        if v.ptype in ("Reserved", "System", "Recovery", "Unknown") and not v.letter and v.size < 2 * 1024 ** 3:
            continue
        if v.is_raw or (v.letter and not v.has_volume):
            add(Finding("raw_fs", BAD, f"The file system on {name} is damaged (shows as “RAW”)",
                        "Each storage area has an index (the file system) that records every file's name and where "
                        "its pieces are. Here the start of that index is unreadable, so Windows cannot open the "
                        "drive and may ask to format it. Do not format: the files themselves are usually still "
                        "intact, and can be rebuilt from the remaining parts of the index."
                        + (" Good news: a spare copy of the damaged index header was found on the drive."
                           if spare_boot else ""),
                        "Most often the drive was unplugged or lost power while Windows was still writing to it. "
                        "Also caused by failing memory, malware, or use in a device that writes differently.",
                        PREVENT_EJECT + " " + PREVENT_BACKUP))
            fs_notes.append(f"{name} unreadable")
        elif v.letter and v.has_volume:
            listing = _can_list(v.root)
            if listing:
                d.readable_roots.append(v.root)
                if v.health and v.health not in ("Healthy", "Unknown"):
                    add(Finding("fs_errors", WARN, f"Windows reports errors in the file system on {name}",
                                "The drive opens, but its index contains mistakes. Some files or folders may be "
                                "missing, show the wrong size, or fail to open.",
                                "Unplugging without ejecting, power loss, or early signs of the drive wearing out.",
                                PREVENT_EJECT))
                    fs_notes.append(f"{name} has errors")
                else:
                    fs_notes.append(f"{name} opens ({v.fs})")
            else:
                add(Finding("no_list", BAD, f"Drive {name} cannot be opened",
                            "Windows recognises the file system type but fails or hangs when asked to list the "
                            "files. The index is damaged further in, or the drive cannot read the area where "
                            "the index is stored.",
                            "Unsafe removal, power loss during a write, or physical bad areas on the drive.",
                            PREVENT_EJECT + " " + PREVENT_BACKUP))
                fs_notes.append(f"{name} will not open")
    if disk.is_image:
        for lba, fs in boot_types.items():
            if not fs:
                add(Finding("raw_fs", BAD, "The file system in this image is damaged",
                            f"The storage area starting at sector {lba} has an unreadable index header, so it "
                            "cannot be opened normally. The files themselves are usually still intact."
                            + (" A spare copy of the header was found." if spare_boot else ""),
                            "Most often the drive was unplugged or lost power while being written to.",
                            PREVENT_EJECT + " " + PREVENT_BACKUP))
                fs_notes.append("index header damaged")
            else:
                fs_notes.append(f"{fs} found")
    if not disk.is_image and disk.volumes and not disk.letters and not d.findings:
        add(Finding("no_letter", INFO, "The drive has no drive letter",
                    "The drive and its file system look fine, but Windows has not given it a letter (like E:), "
                    "so it does not appear in File Explorer.",
                    "A letter clash with a network drive, or a setting carried over from another computer.",
                    "No prevention needed. This program can assign a letter for you; it changes a Windows "
                    "setting only and does not touch the files on the drive.", action="assign_letter"))
    bad_fs = any(f.key in ("raw_fs", "no_list") for f in d.findings)
    step("fs", "bad" if bad_fs else ("warn" if d.has("fs_errors") else "ok"),
         "; ".join(fs_notes) or ("Checked on the image" if disk.is_image else "Nothing to check"))

    # ---- 5b. Things File Explorer does not show -------------------------------------------------
    step("hidden", "run")
    if can_raw and not lost_partition and not d.encrypted:
        d.hidden_parts = hidden.find_partitions(disk, cancel, gaps=not d.physical)
    elif not can_raw and not disk.is_image:
        d.hidden_parts = hidden._from_windows(disk)
    if d.has("no_letter"):
        d.hidden_parts = [p for p in d.hidden_parts if p.kind != "no_letter"]      # already explained above
        if any(p.kind == "hidden_type" for p in d.hidden_parts):
            for f in d.findings:               # the letter is missing because of the hidden marking: say so
                if f.key == "no_letter":
                    f.what = ("The drive's storage area is marked as hidden, so Windows has not given it a letter "
                              "(like E:) and it does not appear in File Explorer. The files on it look intact.")
                    f.cause = ("A partitioning tool, a manufacturer's security program or a virus set the hidden "
                               "marking.")
                    f.prevent = ("No prevention needed. The hidden items window can copy the files out without "
                                 "changing anything, or remove the marking so the drive shows up again.")
                    f.action = "show_hidden"
    if d.readable_roots and not d.physical:
        d.hidden_files = hidden.scan_files(d.readable_roots, cancel, budget=15)
    virus = (d.hidden_files or {}).get("virus")
    if virus:
        add(Finding("shortcut_virus", WARN, "Your folders have been hidden and replaced by shortcuts",
                    f"{virus['folders']} folder(s) at the top of {virus['root']} are hidden, and "
                    f"{len(virus['shortcuts'])} shortcut(s) with the same names have been put in their place. "
                    "This is the mark of a “shortcut virus”. Your real folders and files are still on the drive, "
                    "untouched; they have only been made invisible. Do not open the shortcuts: they are what "
                    "spreads the virus.",
                    "The drive was plugged into an infected computer (often a shared or public one).",
                    "Keep antivirus software switched on, be careful with shared computers, and never "
                    "double-click a shortcut on a USB drive that you did not create.", action="show_hidden"))
    summary = hidden.describe(d.hidden_parts, d.hidden_files)
    if d.physical and d.readable_roots:
        summary = (summary + "; " if summary else "") + "file search skipped to spare the failing drive"
    step("hidden", "warn" if virus else ("info" if d.hidden_count else ("skip" if d.physical else "ok")),
         summary or "Nothing hidden was found")

    # ---- 6. Windows' own error log ------------------------------------------------------------
    step("events", "run")
    if disk.is_image:
        step("events", "skip", "Not applicable to image files")
    else:
        ev = _events(disk)
        io_errors = sum(n for k, n in ev.items() if k.lower() in ("disk:7", "disk:11", "disk:51", "disk:153"))
        removals = ev.get("disk:157", 0)
        corruption = sum(n for k, n in ev.items() if k.split(":")[0].lower() != "disk")
        if io_errors:
            if io_errors >= 5:
                d.physical = True
            add(Finding("event_io", BAD if io_errors >= 5 else WARN,
                        f"Windows logged {io_errors} read/write failures on this drive recently",
                        "Over the last two weeks Windows recorded low-level errors while talking to this drive "
                        "(bad blocks, retries or controller errors). This points to a hardware problem with the "
                        "drive, its cable or the USB port.",
                        "A failing drive, a damaged or loose cable, or an underpowered USB port or hub.",
                        PREVENT_HANDLING))
        if removals:
            add(Finding("event_removed", INFO,
                        f"The drive was unplugged without being ejected {removals} time(s) recently",
                        "Windows recorded the drive disappearing while it was still in use. This is the single "
                        "most common cause of the kind of damage found on removable drives.",
                        "Pulling the drive out (or a loose connection) while Windows was still using it.",
                        PREVENT_EJECT))
        if corruption and not bad_fs and not d.has("fs_errors"):
            add(Finding("event_fs", WARN, "Windows has logged file system corruption on this drive",
                        "Windows noticed mistakes in the drive's index during normal use.",
                        "Unsafe removal or early drive wear.", PREVENT_EJECT))
        step("events", "bad" if io_errors >= 5 else ("warn" if (io_errors or removals or corruption) else "ok"),
             f"{io_errors} hardware errors, {removals} unsafe removals" if (io_errors or removals)
             else "No recent errors logged")

    if disk.read_only and not disk.is_image:
        add(Finding("read_only", WARN, "The drive has locked itself into read-only mode",
                    "Nothing can be written to or deleted from this drive. Unless it has a physical lock switch "
                    "that is set, flash drives do this deliberately when their memory is nearly worn out, to "
                    "give you one last chance to copy the files off.",
                    "The flash memory has reached the end of its life (or the lock switch on the side is on).",
                    PREVENT_WEAR + " A drive that has locked itself cannot be repaired or formatted: replace it."))

    # ---- verdict ------------------------------------------------------------------------------
    logical_damage = lost_partition or bad_fs
    if d.encrypted and not d.readable_roots:
        d.headline = "The drive is encrypted and locked"
        d.advice = ("Unlock it in File Explorer with its BitLocker password or recovery key, then run the check "
                    "again. Without the key the contents cannot be recovered by any tool.")
        d.recommended = ""
    elif d.physical:
        d.headline = "This drive shows signs of physical failure"
        d.advice = ("Treat every minute of use as precious. The safest plan is to make one complete copy of the "
                    "drive right now (Step 2), then unplug it and do all further recovery from that copy. "
                    "If the files are irreplaceable and the drive clicks, beeps or keeps disconnecting, stop and "
                    "contact a professional recovery service instead.")
        d.recommended = "image"
    elif logical_damage:
        d.headline = "The drive's index is damaged, but the hardware looks sound"
        d.advice = ("Your files are probably still on the drive; Windows just cannot find them. Make a safe copy "
                    "of the drive first (Step 2), then rebuild the files from it (Step 3). Do not format the "
                    "drive and do not run any “repair” until your files are safely somewhere else.")
        d.recommended = "image"
    elif d.readable_roots:
        if d.findings and any(f.severity in (WARN, BAD) for f in d.findings):
            d.headline = "The drive still opens, but it has problems"
            d.advice = "Copy your files off it now while it still works (Step 1), before attempting any repair."
        else:
            d.headline = "No damage was found on this drive"
            d.advice = ("The drive looks healthy. If you are missing files that were deleted, or the drive was "
                        "formatted by mistake, copy off what you can see (Step 1) and then use Step 3 to look "
                        "for deleted files.")
            if d.limited:
                d.advice += " Note: the deeper hardware checks were skipped because the program is not running as administrator."
        d.recommended = "copy"
    else:
        d.headline = "Windows cannot open this drive"
        d.advice = "Make a safe copy of the drive (Step 2), then search the copy for your files (Steps 3 and 4)."
        d.recommended = "image"
    if disk.is_image and d.recommended in ("image", "copy"):
        d.recommended = "scan"
        if logical_damage:
            d.advice = ("The files are probably still inside this image; the index that points to them is damaged. "
                        "Rebuild the files from the index (Step 3). If that does not find everything, use the "
                        "deep scan (Step 4).")
        elif not d.physical:
            d.headline = "No damage was found in this image"
            d.advice = "Use Step 3 to copy the files out of the image, including recently deleted ones."
    if not d.findings:
        add(Finding("healthy", OK, "No problems detected",
                    "The checks that could be run found nothing wrong with this drive.",
                    "", PREVENT_BACKUP + " " + PREVENT_EJECT))

    # Hidden items are information, not damage, so they are listed after the verdict.
    real = [p for p in d.hidden_parts if p.interesting]
    other = [p for p in d.hidden_parts if not p.interesting]
    lines = lambda parts: "".join(f"\n• {p.title}: {p.where(disk.sector)}" for p in parts)  # noqa: E731
    if real:
        add(Finding("hidden_parts", INFO,
                    f"{len(real)} hidden partition{'s' if len(real) != 1 else ''} found on this drive",
                    "Part of this drive does not appear in File Explorer, so any files there are out of sight:"
                    + lines(real) + (("\nAlso on the drive, holding no files of yours:" + lines(other)) if other else "")
                    + "\nUse the button below to see why each one is hidden and to open it.",
                    "Second partitions made on another computer, areas hidden by the manufacturer or by a "
                    "program, partitions made by Linux or a Mac, or a partition that was deleted.",
                    "", action="show_hidden"))
    elif other:
        add(Finding("hidden_system", INFO, "The drive has system areas that Windows keeps out of sight",
                    "These are a normal part of the drive and do not hold personal files:" + lines(other),
                    "Created when the drive was set up, or left unused.", "", action="show_hidden"))
    found = d.hidden_files
    if found and found["items"]:
        n = len(found["items"])
        more = "+" if found["partial"] else ""
        sample = "".join(f"\n• {i.path}" + (f"  ({i.files:,} files, {human(i.size)})" if i.is_dir else "")
                         for i in found["items"][:6])
        add(Finding("hidden_files", INFO,
                    f"{n:,}{more} hidden file{'s' if n != 1 else ''} and folder{'s' if n != 1 else ''} found",
                    "These are on the drive and take up space, but File Explorer does not show them:" + sample
                    + (f"\n…and {n - 6:,}{more} more." if n > 6 else "")
                    + (" The search stopped early to keep this check quick; the full list is one click away."
                       if found["partial"] else ""),
                    "Items are hidden by the program that made them, by a person, by a phone or camera, or by "
                    "a virus.", "", action="show_hidden"))
    return d


STEPS = [
    ("connect", "Is the drive connected and reporting its size?"),
    ("smart", "The drive's built-in health record"),
    ("read", "Gentle reading test across the drive"),
    ("capacity", "Does it really have the capacity it claims?"),
    ("layout", "Partition map"),
    ("fs", "File system (the index of your files)"),
    ("hidden", "Hidden files, folders and partitions"),
    ("events", "Windows error log for this drive"),
]
