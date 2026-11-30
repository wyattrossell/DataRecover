"""Read-only raw access to a physical drive or a disk image file."""
from __future__ import annotations

import ctypes
import msvcrt
import os
import struct

IOCTL_DISK_GET_LENGTH_INFO = 0x0007405C


class RawSource:
    """Opens a drive or image strictly for reading. Never writes."""

    def __init__(self, path: str, size: int = 0, sector: int = 512):
        self.path = path
        self.sector = sector or 512
        self.is_device = path.startswith("\\\\.\\")
        self._f = open(path, "rb", buffering=0)
        self.size = size or self._detect_size()

    def _detect_size(self) -> int:
        if not self.is_device:
            return os.fstat(self._f.fileno()).st_size
        handle = msvcrt.get_osfhandle(self._f.fileno())
        out = ctypes.c_ulonglong(0)
        returned = ctypes.c_ulong(0)
        ok = ctypes.windll.kernel32.DeviceIoControl(
            ctypes.c_void_p(handle), IOCTL_DISK_GET_LENGTH_INFO, None, 0,
            ctypes.byref(out), 8, ctypes.byref(returned), None)
        return out.value if ok else 0

    def read_at(self, offset: int, length: int) -> bytes:
        """Read `length` bytes at `offset` (both sector aligned). Raises OSError on a bad area."""
        if self.size:
            length = min(length, self.size - offset)
        if length <= 0:
            return b""
        self._f.seek(offset)
        chunks, got = [], 0
        while got < length:
            b = self._f.read(length - got)
            if not b:
                break
            chunks.append(b)
            got += len(b)
        data = b"".join(chunks)
        if len(data) < length:
            raise OSError(f"short read at {offset}: wanted {length}, got {len(data)}")
        return data

    def close(self):
        try:
            self._f.close()
        except OSError:
            pass

    def __enter__(self):
        return self

    def __exit__(self, *a):
        self.close()


class RawTarget:
    """Read/write access to a drive or image. Only used by operations that are meant to change
    the drive (capacity test before an erase, partition map repair) after explicit warnings."""

    def __init__(self, path: str, size: int = 0, sector: int = 512):
        self.path = path
        self.sector = sector or 512
        self._f = open(path, "r+b", buffering=0)
        self.size = size or os.fstat(self._f.fileno()).st_size

    def read_at(self, offset: int, length: int) -> bytes:
        self._f.seek(offset)
        data = self._f.read(length)
        if len(data) < length:
            raise OSError(f"short read at {offset}")
        return data

    def write_at(self, offset: int, data: bytes) -> None:
        self._f.seek(offset)
        if self._f.write(data) != len(data):
            raise OSError(f"short write at {offset}")

    def flush(self) -> None:
        try:
            os.fsync(self._f.fileno())
        except OSError:
            pass

    def close(self):
        try:
            self._f.close()
        except OSError:
            pass

    def __enter__(self):
        return self

    def __exit__(self, *a):
        self.close()


def sniff_fs(buf: bytes) -> str:
    """Identify a file system from the first 4 KiB of a volume. '' if unrecognised."""
    if len(buf) < 512:
        return ""
    tag = buf[3:11]
    if tag == b"NTFS    ":
        return "NTFS"
    if tag == b"EXFAT   ":
        return "exFAT"
    if tag == b"-FVE-FS-":
        return "BitLocker"
    if buf[510:512] == b"\x55\xaa" and buf[0] in (0xEB, 0xE9):
        bps = struct.unpack_from("<H", buf, 11)[0]
        if bps in (512, 1024, 2048, 4096) and buf[13] and buf[16] in (1, 2):
            if buf[82:87] == b"FAT32":
                return "FAT32"
            if buf[54:57] == b"FAT":
                return buf[54:59].decode("ascii", "replace").strip()
    if len(buf) >= 1082 and buf[1080:1082] == b"\x53\xef":
        return "ext"
    if len(buf) >= 1026 and buf[1024:1026] in (b"H+", b"HX"):
        return "HFS+"
    if len(buf) >= 36 and buf[32:36] == b"NXSB":
        return "APFS"
    return ""


def parse_mbr(sector0: bytes) -> dict:
    """Describe sector 0: {'kind': 'empty'|'mbr'|'gpt'|'superfloppy'|'unknown', 'parts': [(start_lba, sectors, type)]}"""
    if not any(sector0[:512]):
        return {"kind": "empty", "parts": []}
    fs = sniff_fs(sector0)
    if fs:
        return {"kind": "superfloppy", "fs": fs, "parts": []}
    if sector0[510:512] != b"\x55\xaa":
        return {"kind": "unknown", "parts": []}
    parts = []
    for i in range(4):
        e = sector0[446 + 16 * i: 462 + 16 * i]
        ptype = e[4]
        start, count = struct.unpack_from("<II", e, 8)
        if ptype and count:
            parts.append((start, count, ptype))
    if any(p[2] == 0xEE for p in parts):
        return {"kind": "gpt", "parts": parts}
    return {"kind": "mbr" if parts else "unknown", "parts": parts}
