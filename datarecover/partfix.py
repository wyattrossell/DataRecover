"""Guided repair of a lost partition map.

When the map at the very start of a drive is wiped, the file systems further in are usually
untouched. This finds them, works out how big each one is from its own header, and writes a
fresh map (MBR) that points at them again. Only the first sector of the drive is changed, and
the old contents of that sector are saved first so the change can be undone.

Windows' own "new partition" command is deliberately not used: it blanks the start of the
partition it creates, which would destroy the very file system being rescued.
"""
from __future__ import annotations

import os
import struct
import threading
from dataclasses import dataclass

from . import fsrecover
from .rawio import RawSource, sniff_fs
from .util import human, powershell

MBR_TYPES = {"FAT32": 0x0C, "FAT16": 0x0E, "FAT12": 0x01, "NTFS": 0x07, "exFAT": 0x07, "ext": 0x83, "HFS+": 0xAF}
LIMIT = 2 ** 32      # an MBR cannot describe anything past this many sectors (2 TB at 512 bytes)


@dataclass
class Part:
    start: int           # sectors
    sectors: int
    fstype: str
    spare_header: bool = False

    def describe(self, sector: int = 512) -> str:
        return f"{self.fstype} file system, {human(self.sectors * sector)}, starting at sector {self.start:,}"


def fs_extent(buf: bytes, sector: int = 512) -> tuple[str, int]:
    """(type, size in device sectors) read from a file system's own header. ('', 0) if unknown."""
    kind = sniff_fs(buf)
    if kind.startswith("FAT"):
        bps = struct.unpack_from("<H", buf, 11)[0]
        total = struct.unpack_from("<H", buf, 19)[0] or struct.unpack_from("<I", buf, 32)[0]
        return kind, total * bps // sector
    if kind == "NTFS":
        bps = struct.unpack_from("<H", buf, 11)[0]
        return kind, (struct.unpack_from("<Q", buf, 0x28)[0] + 1) * bps // sector
    if kind == "exFAT":
        return kind, struct.unpack_from("<Q", buf, 0x48)[0] * (1 << buf[0x6C]) // sector
    if kind == "ext" and len(buf) >= 1024 + 28:
        blocks = struct.unpack_from("<I", buf, 1024 + 4)[0]
        return kind, blocks * (1024 << struct.unpack_from("<I", buf, 1024 + 24)[0]) // sector
    return "", 0


def find(path: str, size: int, sector: int = 512, cancel: threading.Event | None = None) -> dict:
    """Search the drive for file systems and decide whether a new map can safely be written.

    Returns {'parts': [Part], 'reason': why a map cannot be written ('' if it can)}.
    """
    found = fsrecover.find_filesystems(path, size, sector, cancel)
    parts: list[Part] = []
    with RawSource(path, size, sector) as src:
        for fs in found:
            if fs.offset == 0:
                return {"parts": [], "reason": "The file system starts at the very beginning of the drive, so "
                                               "this drive does not use a partition map at all. The damage is "
                                               "somewhere else."}
            kind, sectors, spare = "", 0, False
            for lba in (fs.offset, fs.offset + 6):      # FAT32 keeps a spare header 6 sectors in
                try:
                    kind, sectors = fs_extent(src.read_at(lba * sector, 4096), sector)
                except OSError:
                    kind, sectors = "", 0
                if sectors:
                    spare = lba != fs.offset
                    break
            if sectors:
                parts.append(Part(fs.offset, sectors, kind, spare))
    total = size // sector
    if not parts:
        return {"parts": [], "reason": "No file system with a readable header was found on the drive."}
    parts.sort(key=lambda p: p.start)
    if len(parts) > 4:
        return {"parts": parts, "reason": "More than four file systems were found; this needs the advanced tool."}
    for a, b in zip(parts, parts[1:]):
        if a.start + a.sectors > b.start:
            return {"parts": parts, "reason": "The file systems found overlap each other, so at least one of "
                                              "them is an old leftover. This needs the advanced tool."}
    for p in parts:
        if p.start + p.sectors > total + 2048:
            return {"parts": parts, "reason": "A file system claims to be larger than the drive itself."}
        p.sectors = min(p.sectors, total - p.start)
        if p.start >= LIMIT or p.sectors >= LIMIT:
            return {"parts": parts, "reason": "The drive is larger than 2 TB, which needs the newer GPT style "
                                              "of map. This needs the advanced tool."}
    return {"parts": parts, "reason": ""}


def build_mbr(old: bytes, parts: list[Part]) -> bytes:
    keep_boot_code = old[510:512] == b"\x55\xaa" and not sniff_fs(old + bytes(4096 - len(old)))
    mbr = bytearray(old[:512] if keep_boot_code else bytes(512))
    if not any(mbr[440:444]):
        mbr[440:444] = os.urandom(4)        # disk signature Windows uses to tell drives apart
    mbr[446:510] = bytes(64)
    for i, p in enumerate(parts):
        entry = struct.pack("<B3sB3sII", 0x00, b"\xfe\xff\xff", MBR_TYPES.get(p.fstype, 0x07),
                            b"\xfe\xff\xff", p.start, p.sectors)
        mbr[446 + 16 * i: 462 + 16 * i] = entry
    mbr[510:512] = b"\x55\xaa"
    return bytes(mbr)


def apply(path: str, parts: list[Part], backup_path: str, sector: int = 512) -> dict:
    """Save the current first sector to backup_path, then write the new map. Verifies the write."""
    size = max(sector, 512)
    with open(path, "r+b", buffering=0) as dev:
        old = dev.read(size)
        os.makedirs(os.path.dirname(os.path.abspath(backup_path)), exist_ok=True)
        with open(backup_path, "wb") as b:
            b.write(old)
        new = build_mbr(old, parts) + old[512:size]
        dev.seek(0)
        dev.write(new)
        try:
            os.fsync(dev.fileno())
        except OSError:
            pass
        dev.seek(0)
        ok = dev.read(size) == new
    return {"ok": ok, "backup": backup_path}


def undo(path: str, backup_path: str) -> bool:
    with open(backup_path, "rb") as b:
        old = b.read()
    with open(path, "r+b", buffering=0) as dev:
        dev.write(old)
        dev.seek(0)
        return dev.read(len(old)) == old


def refresh_windows(disk_number: int) -> None:
    """Make Windows re-read the partition map."""
    powershell(f"Update-Disk -Number {disk_number} -ErrorAction SilentlyContinue; "
               "Update-HostStorageCache -ErrorAction SilentlyContinue", timeout=90)
