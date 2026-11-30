"""Makes a sector-by-sector copy of a failing drive, working around bad areas.

The approach follows GNU ddrescue: grab everything that reads easily first, jump away from
trouble spots, and only afterwards go back and pick at the damaged areas in small pieces.
Progress is kept in a ddrescue-compatible map file so a copy can be stopped and resumed
(and even continued with the real ddrescue).

Region states:  ?  not tried    *  failed as a big block, not yet examined
                +  copied       -  bad sector (unreadable)
"""
from __future__ import annotations

import ctypes
import msvcrt
import os
import struct
import threading
import time

from .util import free_space, size_on_disk

MiB = 1024 * 1024
FSCTL_SET_SPARSE = 0x000900C4
FSCTL_SET_COMPRESSION = 0x0009C040
LOW_SPACE = 300 * MiB


def _fsctl(fileobj, code: int, payload: bytes = b"") -> bool:
    handle = msvcrt.get_osfhandle(fileobj.fileno())
    returned = ctypes.c_ulong(0)
    buf = ctypes.create_string_buffer(payload, len(payload)) if payload else None
    return bool(ctypes.windll.kernel32.DeviceIoControl(ctypes.c_void_p(handle), code, buf, len(payload),
                                                       None, 0, ctypes.byref(returned), None))


def _set_length(fileobj, size: int) -> None:
    """Give the file its final length without writing anything. (Python's own truncate() fills
    the new space with zeros, which would take hours on a big drive and defeat sparse files.)"""
    handle = ctypes.c_void_p(msvcrt.get_osfhandle(fileobj.fileno()))
    k32 = ctypes.windll.kernel32
    if not (k32.SetFilePointerEx(handle, ctypes.c_longlong(size), None, 0) and k32.SetEndOfFile(handle)):
        fileobj.truncate(size)
    fileobj.seek(0)


class Map:
    def __init__(self, size: int):
        self.size = size
        self.regions = [[0, size, "?"]] if size else []   # [start, end, status], sorted, contiguous

    def mark(self, start: int, end: int, status: str):
        if end <= start:
            return
        out = []
        for s, e, st in self.regions:
            if e <= start or s >= end:
                out.append([s, e, st])
                continue
            if s < start:
                out.append([s, start, st])
            if e > end:
                out.append([end, e, st])
        out.append([start, end, status])
        out.sort()
        merged = []
        for r in out:
            if merged and merged[-1][2] == r[2] and merged[-1][1] == r[0]:
                merged[-1][1] = r[1]
            else:
                merged.append(r)
        self.regions = merged

    def total(self, status: str) -> int:
        return sum(e - s for s, e, st in self.regions if st == status)

    def spans(self, status: str):
        return [(s, e) for s, e, st in self.regions if st == status]

    def save(self, path: str, pos: int = 0):
        tmp = path + ".tmp"
        with open(tmp, "w", encoding="ascii") as f:
            f.write("# Mapfile. Created by DataRecover (GNU ddrescue compatible)\n")
            f.write("# current_pos  current_status  current_pass\n")
            f.write(f"0x{pos:08X}     ?               1\n")
            f.write("#      pos        size  status\n")
            for s, e, st in self.regions:
                f.write(f"0x{s:08X}  0x{e - s:08X}  {st}\n")
        os.replace(tmp, path)

    @classmethod
    def load(cls, path: str, size: int) -> "Map | None":
        try:
            rows = []
            with open(path, encoding="ascii") as f:
                lines = [ln.split() for ln in f if ln.strip() and not ln.startswith("#")]
            for parts in lines[1:]:
                s, ln, st = int(parts[0], 16), int(parts[1], 16), parts[2]
                rows.append([s, s + ln, "?" if st == "/" else st])
            if not rows or rows[0][0] != 0 or rows[-1][1] != size:
                return None
            m = cls(size)
            m.regions = rows
            return m
        except (OSError, ValueError, IndexError):
            return None


class Imager:
    """Copies `source` (a RawSource-like object) into the file `image_path`."""

    def __init__(self, source, image_path: str, progress=None, cancel: threading.Event | None = None,
                 block: int = MiB, retries: int = 1, compress: bool = False):
        self.src = source
        self.image_path = image_path
        self.map_path = image_path + ".map"
        self.progress = progress or (lambda info: None)
        self.cancel = cancel or threading.Event()
        self.block = block
        self.retries = retries
        self.compress = compress
        self.out_of_space = False
        self._last_space = 0.0
        self.size = source.size
        self.fine = max(source.sector, 512)
        self.map = Map(self.size)
        self.resumed = False
        self._t0 = time.time()
        self._last_emit = 0.0
        self._last_save = time.time()
        self._session_bytes = 0
        self.phase = ""

    # ---- helpers -------------------------------------------------------------------------
    def _emit(self, pos: int, force=False):
        now = time.time()
        if not force and now - self._last_emit < 0.25:
            return
        self._last_emit = now
        good, bad = self.map.total("+"), self.map.total("-")
        pending = self.size - good - bad
        elapsed = max(now - self._t0, 0.001)
        rate = self._session_bytes / elapsed
        self.progress({
            "phase": self.phase, "pos": pos, "size": self.size, "good": good, "bad": bad,
            "pending": pending, "rate": rate, "eta": (pending / rate) if rate > 0 else None,
            "fraction": (good + bad) / self.size if self.size else 0,
        })
        if now - self._last_space > 3:
            self._last_space = now
            free = free_space(self.image_path)
            if 0 <= free < LOW_SPACE:      # stop cleanly while the map can still be saved
                self.out_of_space = True
                self.cancel.set()
        if now - self._last_save > 5:
            self.map.save(self.map_path, pos)
            self._last_save = now

    def _try(self, out, start: int, end: int) -> bool:
        try:
            data = self.src.read_at(start, end - start)
        except OSError:
            return False
        if data.count(0) != len(data):      # empty areas are left as holes: they take no room in the copy
            out.seek(start)
            out.write(data)
        self._session_bytes += len(data)
        self.map.mark(start, end, "+")
        return True

    def _sweep(self, out, from_status: str, fail_status: str, block: int, skip: bool, reverse: bool = False):
        """Read every region currently in `from_status`. With skip=True, leap away from errors."""
        max_skip = max(block, min(64 * MiB, self.size // 100 or block))
        for rs, re_ in (reversed(self.map.spans(from_status)) if reverse else self.map.spans(from_status)):
            pos = re_ if reverse else rs
            skip_size = 0
            while (pos > rs) if reverse else (pos < re_):
                if self.cancel.is_set():
                    return
                if reverse:
                    a = max(rs, ((pos - 1) // block) * block)
                    b = pos
                else:
                    a = pos
                    b = min(re_, (pos // block + 1) * block)
                if self._try(out, a, b):
                    skip_size = 0
                    pos = a if reverse else b
                else:
                    self.map.mark(a, b, fail_status)
                    if skip:
                        skip_size = min(max_skip, max(block, skip_size * 2))
                    pos = max(rs, a - skip_size) if reverse else min(re_, b + skip_size)
                self._emit(pos)

    # ---- main ----------------------------------------------------------------------------
    def run(self) -> dict:
        os.makedirs(os.path.dirname(os.path.abspath(self.image_path)), exist_ok=True)
        if os.path.exists(self.image_path) and os.path.exists(self.map_path):
            loaded = Map.load(self.map_path, self.size)
            if loaded:
                self.map, self.resumed = loaded, True
        mode = "r+b" if self.resumed else "wb"
        with open(self.image_path, mode) as out:
            if not self.resumed:
                _fsctl(out, FSCTL_SET_SPARSE)
                if self.compress:
                    _fsctl(out, FSCTL_SET_COMPRESSION, struct.pack("<H", 1))
                _set_length(out, self.size)
            steps = [
                ("Copying the easy-to-read areas", lambda: self._sweep(out, "?", "*", self.block, skip=True)),
                ("Copying the areas that were skipped", lambda: self._sweep(out, "?", "*", self.block, skip=True, reverse=True)),
                ("Copying remaining areas", lambda: self._sweep(out, "?", "*", self.block, skip=False)),
                ("Examining damaged areas piece by piece", lambda: self._sweep(out, "*", "-", self.fine, skip=False)),
            ]
            for _ in range(self.retries):
                steps.append(("Retrying unreadable sectors", lambda: self._sweep(out, "-", "-", self.fine, skip=False)))
            for name, fn in steps:
                if self.cancel.is_set():
                    break
                self.phase = name
                fn()
            out.flush()
        self.map.save(self.map_path)
        self._emit(self.size, force=True)
        good, bad = self.map.total("+"), self.map.total("-")
        return {
            "image": self.image_path, "map": self.map_path, "size": self.size, "good": good, "bad": bad,
            "pending": self.size - good - bad, "cancelled": self.cancel.is_set(),
            "complete": good + bad == self.size, "bad_regions": len(self.map.spans("-")),
            "resumed": self.resumed, "out_of_space": self.out_of_space,
            "on_disk": size_on_disk(self.image_path),
        }
