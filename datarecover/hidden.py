"""Finds what File Explorer does not show on a drive, and where it is.

Two kinds of thing:
  * hidden files and folders (the "hidden" / "system" flags), including the pattern left by
    "shortcut viruses" that hide every folder and put fake shortcuts in their place;
  * hidden partitions: areas with no drive letter, areas flagged as hidden in the partition
    map, areas made by Linux or a Mac, start-up and recovery areas, file systems that are
    missing from the map altogether, and space that belongs to no partition.

Looking is read-only. The two functions that change anything (unhide_files here, and
repair.unhide_partition) only flip flags, never file contents, and are named accordingly.
"""
from __future__ import annotations

import ctypes
import os
import shutil
import struct
import threading
import time
import uuid
from dataclasses import dataclass

from . import filecopy, fsrecover
from .rawio import RawSource, parse_mbr, sniff_fs
from .util import human, long_path

MiB = 1024 * 1024
A_HIDDEN, A_SYSTEM, A_DIR, A_REPARSE = 0x2, 0x4, 0x10, 0x400

# ---- partitions ---------------------------------------------------------------------------------
EXTENDED = (0x05, 0x0F, 0x85)
HIDDEN_MBR = {0x11: 0x01, 0x14: 0x04, 0x16: 0x06, 0x17: 0x07, 0x1B: 0x0B, 0x1C: 0x0C, 0x1E: 0x0E}
EFI_TEXT = ("Holds the small files a computer needs in order to start up from this drive. It is a normal part "
            "of drives that can boot a computer, and does not contain personal files.")
RECOVERY_TEXT = ("Put there by Windows or the manufacturer to hold repair or factory-reset tools. It is normal, "
                 "and does not contain personal files.")
SYSTEM_MBR = {0xEF: ("Start-up (EFI) partition", EFI_TEXT),
              0x27: ("Recovery partition", RECOVERY_TEXT),
              0x12: ("Manufacturer's diagnostic partition", RECOVERY_TEXT),
              0xDE: ("Manufacturer's utility partition", RECOVERY_TEXT)}
FOREIGN_MBR = {0x82: "Linux", 0x83: "Linux", 0x8E: "Linux", 0xFD: "Linux", 0xA5: "BSD", 0xA6: "BSD", 0xA9: "BSD",
               0xA8: "a Mac", 0xAB: "a Mac", 0xAF: "a Mac"}
G_EFI = "C12A7328-F81F-11D2-BA4B-00A0C93EC93B"
G_MSR = "E3C9E316-0B5C-4DB8-817D-F92DF00215AE"
G_WINRE = "DE94BBA4-06D1-4D40-A16A-BFD50179D6AC"
FOREIGN_GPT = {"0FC63DAF-8483-4772-8E79-3D69D8477DE4": "Linux", "0657FD6D-A4AB-43C4-84E5-0933C84B4F4F": "Linux",
               "E6D6D379-F507-44C2-A23C-238F2A3DF928": "Linux", "48465300-0000-11AA-AA11-00306543ECAC": "a Mac",
               "7C3457EF-0000-11AA-AA11-00306543ECAC": "a Mac"}
FOREIGN_FS = {"ext": "Linux", "HFS+": "a Mac", "APFS": "a Mac"}
WINDOWS_FS = ("FAT12", "FAT16", "FAT32", "FAT", "exFAT", "NTFS")
KIND_LABEL = {"hidden_type": "Marked hidden", "no_letter": "No drive letter", "foreign": "Not a Windows format",
              "unmapped": "Missing from the map", "system": "Normal system area", "gap": "Unused space"}
MIN_GAP = 16 * MiB


@dataclass
class HiddenPart:
    kind: str                 # hidden_type | no_letter | foreign | unmapped | system | gap
    start: int                # sectors
    sectors: int
    fstype: str = ""
    title: str = ""
    why: str = ""
    number: int = 0           # Windows' own number for the partition (0 = Windows does not list it)
    letter: str = ""
    browsable: bool = False   # its files can be read directly, without Windows
    can_letter: bool = False  # Windows could show it if it were given a letter
    unhide_type: int = 0      # MBR: the type code that makes it visible again
    gpt_hidden: bool = False

    @property
    def interesting(self) -> bool:
        """Could hold the user's files (as opposed to normal start-up / recovery areas and empty space)."""
        return self.kind in ("hidden_type", "no_letter", "foreign", "unmapped")

    def where(self, sector: int = 512) -> str:
        text = f"{human(self.sectors * sector)}, starting {human(self.start * sector)} into the drive (sector {self.start:,})"
        if self.number:
            text += f", partition {self.number}"
        if self.letter:
            text += f", drive {self.letter}:"
        return text


def read_table(src: RawSource) -> tuple[str, list[dict]]:
    """The partition map as written on the drive: (kind, [{'start','sectors','mbr','guid','attrs','name'}])."""
    sec = src.sector
    layout = parse_mbr(src.read_at(0, max(4096, sec)))
    kind, out = layout["kind"], []
    if kind == "gpt":
        head = src.read_at(sec, max(sec, 512))
        if head[:8] != b"EFI PART":
            return "unknown", []
        lba, count, esize = struct.unpack_from("<QII", head, 72)
        count, esize = min(count, 256), max(esize, 128)
        raw = src.read_at(lba * sec, -(-count * esize // sec) * sec)
        for i in range(count):
            e = raw[i * esize:(i + 1) * esize]
            if len(e) < 128 or not any(e[:16]):
                continue
            first, last, attrs = struct.unpack_from("<QQQ", e, 32)
            if last < first:
                continue
            out.append({"start": first, "sectors": last - first + 1, "mbr": 0, "attrs": attrs,
                        "guid": str(uuid.UUID(bytes_le=bytes(e[:16]))).upper(),
                        "name": e[56:128].decode("utf-16-le", "replace").split("\x00")[0]})
    elif kind == "mbr":
        for start, count, ptype in layout["parts"]:
            if ptype not in EXTENDED:
                out.append({"start": start, "sectors": count, "mbr": ptype, "guid": "", "attrs": 0, "name": ""})
                continue
            nxt = start                       # logical partitions: a chain of small maps inside the extended area
            for _ in range(32):
                try:
                    e = src.read_at(nxt * sec, sec)
                except OSError:
                    break
                if e[510:512] != b"\x55\xaa":
                    break
                ls, lc = struct.unpack_from("<II", e, 454)
                if e[450] and lc:
                    out.append({"start": nxt + ls, "sectors": lc, "mbr": e[450], "guid": "", "attrs": 0, "name": ""})
                ns, nc = struct.unpack_from("<II", e, 470)
                if e[466] in EXTENDED and nc:
                    nxt = start + ns
                else:
                    break
    return kind, out


def _classify(p: dict, fstype: str, vol, is_image: bool) -> tuple[str, str, str] | None:
    """(kind, title, why) for one entry of the map, or None if it is an ordinary visible partition."""
    mbr, guid = p["mbr"], p["guid"]
    wtype = vol.ptype if vol else ""
    if guid == G_MSR or wtype == "Reserved":
        return "system", "Microsoft reserved area", ("Windows sets this small area aside for its own use. It is "
                                                     "normal and holds no files.")
    if guid == G_EFI or mbr == 0xEF or wtype == "System":
        return "system", "Start-up (EFI) partition", EFI_TEXT
    if guid == G_WINRE or wtype == "Recovery":
        return "system", "Recovery partition", RECOVERY_TEXT
    if mbr in SYSTEM_MBR:
        return ("system", *SYSTEM_MBR[mbr])
    maker = FOREIGN_FS.get(fstype) or FOREIGN_GPT.get(guid) or FOREIGN_MBR.get(mbr)
    if maker and fstype not in WINDOWS_FS:
        return "foreign", f"Partition made by {maker}", (
            f"This area was set up by {maker}. Windows cannot open that kind of file system, so it never appears "
            "in File Explorer, even though it may be full of files.")
    if vol and vol.letter:
        return None              # Windows is showing it (it ignores the hidden marking on some USB sticks)
    if mbr in HIDDEN_MBR or p["attrs"] & (1 << 62):
        return "hidden_type", "Partition marked as hidden", (
            "The drive's partition map flags this area as hidden, so Windows will not show it. Manufacturers do "
            "this for bundled software or security tools, some programs (and some viruses) use it to tuck data "
            "out of sight, and partitioning tools can also set the flag by accident.")
    if is_image or not fstype or fstype == "BitLocker":
        return None
    return "no_letter", "Partition with no drive letter", (
        "Windows can read this area, but has not given it a letter (like E:), so it does not appear in File "
        "Explorer. This is common for second partitions on USB sticks and for drives last used on another computer.")


def _from_windows(disk) -> list[HiddenPart]:
    """Without direct access to the drive, all that is known is what Windows itself lists."""
    out = []
    for v in disk.volumes:
        if v.letter:
            continue
        found = _classify({"mbr": 0, "guid": "", "attrs": 0}, v.fs if v.fs in WINDOWS_FS else "", v, False)
        if found:
            out.append(HiddenPart(found[0], v.offset // disk.sector, v.size // disk.sector, v.fs, found[1], found[2],
                                  number=v.number))
    return out


def _search_gap(src: RawSource, path: str, first: int, last: int, deadline: float,
                cancel: threading.Event) -> list[HiddenPart]:
    """Look inside unassigned space [first, last) for file systems the partition map no longer mentions."""
    from .partfix import fs_extent
    sec = src.sector
    step = max(1, MiB // sec)
    found: list[HiddenPart] = []
    pos = first
    tried_63 = False
    limit = min(last, first + 8 * 1024 * MiB // sec)
    while pos < limit and time.time() < deadline and not cancel.is_set():
        try:
            buf = src.read_at(pos * sec, 4096)
            kind, sectors = fs_extent(buf, sec)
        except OSError:
            kind, sectors = "", 0
        if kind and 0 < sectors <= (last - pos) + 2048 and fsrecover._fls_ok(path, pos, sec):
            found.append(HiddenPart(
                "unmapped", pos, min(sectors, last - pos), kind, "Lost partition, missing from the drive's map",
                "A complete file system sits here, but the drive's partition map does not mention it, so Windows "
                "has no idea it exists. This is usually a partition that was deleted, or left behind when the "
                "drive was set up again, and its files are often still intact.", browsable=True))
            pos += sectors
            pos = -(-pos // step) * step
            continue
        if pos == first and not tried_63:
            tried_63 = True
            if first % step:                       # try the old-style 63-sector offset, then the 1 MiB grid
                pos = -(-first // step) * step
                continue
        pos = (pos // step + 1) * step
    return found


def find_partitions(disk, cancel: threading.Event | None = None, gaps: bool = True, budget: float = 20.0,
                    source: tuple[str, int, int] | None = None) -> list[HiddenPart]:
    """Everything on the drive that Windows does not show as a normal lettered drive.

    source=(path, size, sector) reads a rescued copy of the drive instead of the drive itself.
    """
    cancel = cancel or threading.Event()
    path, size, sec = source or (disk.path, disk.size, disk.sector)
    deadline = time.time() + budget
    vols = {v.offset: v for v in disk.volumes}
    out: list[HiddenPart] = []
    try:
        src = RawSource(path, size, sec)
    except OSError:
        return _from_windows(disk)
    with src:
        try:
            kind, table = read_table(src)
        except OSError:
            return _from_windows(disk)
        if kind not in ("mbr", "gpt"):
            return []                # no map at all: that is a different problem, diagnosed elsewhere
        table.sort(key=lambda p: p["start"])
        for p in table:
            if cancel.is_set():
                break
            try:
                fstype = sniff_fs(src.read_at(p["start"] * sec, 4096))
            except OSError:
                fstype = ""
            vol = vols.get(p["start"] * sec)
            found = _classify(p, fstype, vol, disk.is_image)
            if not found:
                continue
            part = HiddenPart(found[0], p["start"], p["sectors"], fstype, found[1], found[2],
                              number=vol.number if vol else 0, letter=vol.letter if vol else "")
            if p["name"] and part.kind != "system":
                part.title += f" (“{p['name']}”)"
            part.browsable = bool(fstype) and fstype != "BitLocker" and fsrecover._fls_ok(path, part.start, sec)
            if part.kind in ("no_letter", "hidden_type") and vol and not vol.letter and fstype in WINDOWS_FS:
                part.can_letter = True
                part.unhide_type = HIDDEN_MBR.get(p["mbr"], 0)
                part.gpt_hidden = bool(p["attrs"] & (1 << 62))
            if part.kind == "foreign" and not part.browsable:
                part.why += " This program cannot read this particular format either; use a computer running " \
                            "the system that made it."
            out.append(part)
        if gaps:
            total = size // sec - (34 if kind == "gpt" else 0)
            cursor = 0
            edges = [(p["start"], p["start"] + p["sectors"]) for p in table] + [(total, total)]
            for start, end in edges:
                if (start - cursor) * sec >= MIN_GAP and not cancel.is_set():
                    lost = _search_gap(src, path, cursor, start, deadline, cancel)
                    out += lost
                    holes, at = [], cursor
                    for x in lost + [HiddenPart("end", start, 0)]:
                        if (x.start - at) * sec >= MIN_GAP:
                            holes.append((at, x.start))
                        at = x.start + x.sectors
                    for a, b in holes:
                        out.append(HiddenPart(
                            "gap", a, b - a, "", "Space that belongs to no partition",
                            "This part of the drive is not assigned to any partition, so nothing can be stored "
                            "there and Windows does not show it. It is often left over after a partition was "
                            "deleted or the drive was set up smaller than its full size. No file system was "
                            "found in it; if files once lived here, the deep scan (Step 4) searches this space too."))
                cursor = max(cursor, end)
    return sorted(out, key=lambda x: x.start)


# ---- files and folders ---------------------------------------------------------------------------
HOUSEKEEPING = {"system volume information", "$recycle.bin", "recycler", "recycled", "desktop.ini", "thumbs.db",
                "ehthumbs.db", "indexervolumeguid", "wpsettings.dat", ".spotlight-v100", ".trashes", ".fseventsd",
                ".ds_store", ".temporaryitems", ".trash-1000", "$extend", "msdownld.tmp", ".apdisk", "config.msi"}
RISKY_EXT = {"exe", "scr", "com", "pif", "bat", "cmd", "vbs", "vbe", "js", "jse", "wsf", "wsh", "ps1", "hta", "msi",
             "dll", "lnk", "inf", "cpl", "jar"}


@dataclass
class HiddenFile:
    path: str
    is_dir: bool
    size: int = 0             # for a folder: everything inside it
    files: int = 0            # for a folder: how many files are inside
    system: bool = False      # also flagged "system", which hides it even when "show hidden files" is on
    risky: bool = False       # a program or script: opening it could run it
    note: str = ""

    @property
    def name(self) -> str:
        return os.path.basename(self.path.rstrip("\\")) or self.path

    @property
    def folder(self) -> str:
        return os.path.dirname(self.path.rstrip("\\"))


def _measure(folder: str, cancel: threading.Event, deadline: float) -> tuple[int, int]:
    files = size = 0
    stack = [folder]
    while stack and not cancel.is_set() and time.time() < deadline:
        try:
            with os.scandir(long_path(stack.pop())) as it:
                for e in it:
                    try:
                        st = e.stat(follow_symlinks=False)
                        if st.st_file_attributes & A_REPARSE:
                            continue
                        if st.st_file_attributes & A_DIR:
                            stack.append(e.path)
                        else:
                            files += 1
                            size += st.st_size
                    except OSError:
                        pass
        except OSError:
            pass
    return files, size


def _note(name: str, is_dir: bool, system: bool, at_root: bool) -> tuple[str, bool]:
    low = name.lower()
    ext = os.path.splitext(low)[1].lstrip(".")
    if is_dir and low.startswith("found.") and low[6:].isdigit():
        return "Fragments of files saved by an earlier Windows disk check (CHKDSK)", False
    if not is_dir and low == "autorun.inf":
        return "Tells Windows to run a program when the drive is plugged in; viruses use this", True
    if not is_dir and ext in RISKY_EXT:
        return ("Hidden program or script" + (" at the top of the drive; viruses do this" if at_root else "")), True
    if system:
        return "Hidden and marked as a system item, so it stays invisible even with “show hidden files” on", False
    return "Hidden", False


def scan_files(roots: list[str], cancel: threading.Event | None = None, progress=lambda info: None,
               budget: float = 0.0, limit: int = 5000) -> dict:
    """List hidden files and folders under the given folders (normally the drive's letters).

    A hidden folder is reported once, with the number and size of the files inside it.
    budget (seconds, 0 = none) stops early on huge drives; the result then says partial=True.
    Returns {'items': [HiddenFile], 'housekeeping': n, 'looked': n, 'partial': bool, 'virus': {...}|None}.
    """
    cancel = cancel or threading.Event()
    deadline = time.time() + budget if budget else float("inf")
    items: list[HiddenFile] = []
    housekeeping = looked = 0
    partial = False
    virus = None
    for root in roots:
        root_hidden_dirs: list[str] = []
        root_links: list[str] = []
        stack = [root]
        while stack:
            if cancel.is_set() or time.time() > deadline or len(items) >= limit:
                partial = True
                break
            folder = stack.pop()
            at_root = folder == root
            try:
                with os.scandir(long_path(folder)) as it:
                    entries = list(it)
            except OSError:
                continue
            for e in entries:
                looked += 1
                try:
                    st = e.stat(follow_symlinks=False)
                except OSError:
                    continue
                attrs = st.st_file_attributes
                is_dir = bool(attrs & A_DIR)
                path = os.path.join(folder, e.name)
                low = e.name.lower()
                if attrs & A_REPARSE:
                    continue
                if low in HOUSEKEEPING or low.startswith("._"):
                    housekeeping += 1
                    continue
                if at_root and not is_dir and low.endswith(".lnk"):
                    root_links.append(path)
                if not attrs & A_HIDDEN:
                    if is_dir:
                        stack.append(path)
                    continue
                system = bool(attrs & A_SYSTEM)
                note, risky = _note(e.name, is_dir, system, at_root)
                item = HiddenFile(path, is_dir, 0 if is_dir else st.st_size, system=system, risky=risky, note=note)
                if is_dir:
                    item.files, item.size = _measure(path, cancel, deadline)
                    if at_root:
                        root_hidden_dirs.append(e.name.lower())
                items.append(item)
            if looked % 500 < len(entries):
                progress({"phase": "Looking for hidden files and folders", "fraction": None,
                          "text": f"{looked:,} items examined, {len(items):,} hidden"})
        # "Shortcut virus": every folder hidden, with a shortcut of the same name left in its place.
        fakes = [p for p in root_links if os.path.splitext(os.path.basename(p))[0].lower() in root_hidden_dirs]
        if fakes and virus is None:
            virus = {"root": root, "folders": len(root_hidden_dirs), "shortcuts": fakes}
    items.sort(key=lambda i: i.path.lower())
    return {"items": items, "housekeeping": housekeeping, "looked": looked, "partial": partial, "virus": virus}


def copy_out(items: list[HiddenFile], outdir: str, cancel: threading.Event | None = None,
             progress=lambda info: None) -> dict:
    """Copy hidden items to a safe folder, where they are ordinary visible files. Reads only."""
    cancel = cancel or threading.Event()
    files = size = 0
    errors: list[tuple[str, str]] = []
    for item in items:
        if cancel.is_set():
            break
        drive, rest = os.path.splitdrive(item.path)
        target = os.path.join(outdir, f"Drive {drive[0].upper()}" if len(drive) == 2 else "Files", rest.lstrip("\\/"))
        if item.is_dir:
            r = filecopy.copy_tree(item.path, target, cancel, progress)
            files += r["files"]
            size += r["bytes"]
            errors += r["errors"]
            continue
        try:
            os.makedirs(long_path(os.path.dirname(target)), exist_ok=True)
            shutil.copyfile(long_path(item.path), long_path(target))
            files += 1
            size += item.size
        except OSError as e:
            errors.append((item.path, e.strerror or str(e)))
        progress({"phase": "Copying hidden files", "files": files, "current": item.name, "fraction": None})
    return {"files": files, "bytes": size, "errors": errors, "outdir": outdir, "cancelled": cancel.is_set()}


def _clear(path: str) -> bool:
    k32 = ctypes.windll.kernel32
    k32.GetFileAttributesW.restype = ctypes.c_uint32
    attrs = k32.GetFileAttributesW(long_path(path))
    if attrs == 0xFFFFFFFF:
        return False
    if not attrs & (A_HIDDEN | A_SYSTEM):
        return True
    return bool(k32.SetFileAttributesW(long_path(path), (attrs & ~(A_HIDDEN | A_SYSTEM)) or 0x80))


def unhide_files(items: list[HiddenFile], cancel: threading.Event | None = None,
                 progress=lambda info: None) -> dict:
    """CHANGES THE DRIVE (flags only): switch off "hidden" and "system" so the items show in File Explorer.
    Hidden items inside a chosen folder are made visible too. File contents are not touched."""
    cancel = cancel or threading.Event()
    done = 0
    failed: list[str] = []
    for item in items:
        if cancel.is_set():
            break
        if _clear(item.path):
            done += 1
        else:
            failed.append(item.path)
        if item.is_dir:
            inner = scan_files([item.path], cancel)
            for sub in inner["items"]:
                _clear(sub.path)
        progress({"phase": "Making items visible", "fraction": None, "text": f"{done:,} done"})
    return {"done": done, "failed": failed, "cancelled": cancel.is_set()}


def describe(parts: list[HiddenPart], files: dict | None) -> str:
    """One line for the checklist, e.g. '1 hidden partition, 14 hidden files and folders'."""
    bits = []
    real = [p for p in parts if p.interesting]
    other = [p for p in parts if not p.interesting]
    if real:
        bits.append(f"{len(real)} hidden partition" + ("s" if len(real) != 1 else ""))
    if other:
        bits.append(f"{len(other)} system or unused area" + ("s" if len(other) != 1 else ""))
    if files and files["items"]:
        n = len(files["items"])
        bits.append(f"{n:,}{'+' if files['partial'] else ''} hidden file{'s' if n != 1 else ''} or folder{'s' if n != 1 else ''}")
    return ", ".join(bits)
