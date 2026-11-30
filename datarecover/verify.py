"""Checks whether recovered files are actually usable, so nobody has to open hundreds by hand.

Verdicts:  good       the file's structure is complete and (for pictures) it decodes
           damaged    truncated, scrambled, or not what its extension says
           unchecked  a type this module has no test for
"""
from __future__ import annotations

import os
import shutil
import struct
import threading
import zipfile

GOOD, DAMAGED, UNCHECKED = "good", "damaged", "unchecked"
DAMAGED_DIR = "Possibly damaged"

_QT_IMAGES = {"jpg", "jpeg", "png", "gif", "bmp"}
_ZIP_BASED = {"zip", "docx", "xlsx", "pptx", "odt", "ods", "odp", "epub", "jar", "apk", "kmz"}
_ISO_MEDIA = {"mp4", "mov", "m4v", "m4a", "3gp", "3g2", "heic", "heif", "cr3"}
_RIFF = {"avi", "wav", "webp"}
_OLE = {"doc", "xls", "ppt", "msg", "pub"}
_OLE_MAGIC = b"\xd0\xcf\x11\xe0\xa1\xb1\x1a\xe1"


def _tail(f, size: int, n: int) -> bytes:
    f.seek(max(0, size - n))
    return f.read(n)


def _image(path: str, ext: str, size: int) -> str:
    with open(path, "rb") as f:
        head = f.read(16)
        tail = _tail(f, size, 65536)
    if ext in ("jpg", "jpeg"):
        if head[:2] != b"\xff\xd8" or b"\xff\xd9" not in tail:
            return DAMAGED          # a JPEG that never reaches its end marker was cut short
    elif ext == "png":
        if head[:8] != b"\x89PNG\r\n\x1a\n" or b"IEND" not in tail[-64:]:
            return DAMAGED
    elif ext == "gif":
        if head[:3] != b"GIF" or not tail.rstrip(b"\x00").endswith(b";"):
            return DAMAGED
    elif ext == "bmp":
        if head[:2] != b"BM" or struct.unpack_from("<I", head, 2)[0] > size:
            return DAMAGED
    try:
        from PySide6.QtCore import QSize
        from PySide6.QtGui import QImageReader
    except ImportError:
        return GOOD
    reader = QImageReader(path)
    full = reader.size()
    if not full.isValid() or full.width() <= 0 or full.height() <= 0:
        return DAMAGED
    if max(full.width(), full.height()) > 512:      # decode small: far quicker, still reads the whole file
        reader.setScaledSize(full.scaled(QSize(512, 512), __import__("PySide6.QtCore").QtCore.Qt.KeepAspectRatio))
    return DAMAGED if reader.read().isNull() else GOOD


def _iso_media(path: str, size: int) -> str:
    """MP4 / MOV / HEIC: a chain of boxes, each stating its own length."""
    seen = set()
    with open(path, "rb") as f:
        pos = 0
        while pos + 8 <= size:
            f.seek(pos)
            head = f.read(16)
            length, kind = struct.unpack_from(">I4s", head, 0)
            if length == 1:
                if len(head) < 16:
                    return DAMAGED
                length = struct.unpack_from(">Q", head, 8)[0]
            elif length == 0:
                length = size - pos
            if length < 8:
                return DAMAGED
            if not all(32 <= c < 127 or c == 0xA9 for c in kind):
                return DAMAGED if not seen else (GOOD if _complete(seen) else DAMAGED)   # trailing junk
            if pos + length > size:
                return DAMAGED      # the box says it is longer than the file: cut short
            seen.add(kind)
            pos += length
    return GOOD if _complete(seen) else DAMAGED


def _complete(seen: set) -> bool:
    if b"ftyp" not in seen:
        return False
    if b"meta" in seen and b"moov" not in seen:
        return True                 # still image formats (HEIC)
    return b"moov" in seen and (b"mdat" in seen or b"moof" in seen)


def check_file(path: str) -> str:
    try:
        size = os.path.getsize(path)
        if size == 0:
            return DAMAGED
        ext = os.path.splitext(path)[1].lstrip(".").lower()
        if ext in _QT_IMAGES:
            return _image(path, ext, size)
        if ext == "pdf":
            with open(path, "rb") as f:
                head = f.read(1024)
                tail = _tail(f, size, 2048)
            return GOOD if b"%PDF-" in head and b"%%EOF" in tail else DAMAGED
        if ext in _ZIP_BASED:
            try:
                with zipfile.ZipFile(path) as z:
                    if size > 500 * 1024 * 1024:
                        return GOOD if z.namelist() else DAMAGED    # too big to re-read fully
                    return GOOD if z.testzip() is None else DAMAGED
            except (zipfile.BadZipFile, OSError, RuntimeError, NotImplementedError, EOFError, ValueError):
                return DAMAGED
        if ext in _ISO_MEDIA:
            return _iso_media(path, size)
        if ext in _RIFF:
            with open(path, "rb") as f:
                head = f.read(12)
            if head[:4] != b"RIFF":
                return DAMAGED
            return GOOD if struct.unpack_from("<I", head, 4)[0] + 8 <= size + 1 else DAMAGED
        if ext in _OLE:
            with open(path, "rb") as f:
                return UNCHECKED if f.read(8) == _OLE_MAGIC else DAMAGED
        return UNCHECKED
    except OSError:
        return DAMAGED


def _files(folder: str, skip: set):
    for root, dirs, names in os.walk(folder):
        dirs[:] = [d for d in dirs if d not in skip]
        for name in names:
            if not name.startswith("_"):
                yield os.path.join(root, name)


def check_tree(folder: str, cancel: threading.Event | None = None, progress=lambda info: None,
               move_damaged: bool = False) -> dict:
    """Check every file under folder.

    move_damaged=True  (deep-scan results, where names mean nothing): damaged files are moved into
                       a 'Possibly damaged' folder so the good ones are left on their own.
    move_damaged=False (files with real names and folders): nothing is moved; a list is written.
    """
    cancel = cancel or threading.Event()
    paths = list(_files(folder, {DAMAGED_DIR}))
    counts = {GOOD: 0, DAMAGED: 0, UNCHECKED: 0}
    damaged: list[str] = []
    for i, path in enumerate(paths):
        if cancel.is_set():
            break
        verdict = check_file(path)
        counts[verdict] += 1
        if verdict == DAMAGED:
            rel = os.path.relpath(path, folder)
            damaged.append(rel)
            if move_damaged:
                target = os.path.join(folder, DAMAGED_DIR, rel)
                try:
                    os.makedirs(os.path.dirname(target), exist_ok=True)
                    shutil.move(path, target)
                except OSError:
                    pass
        if i % 10 == 0 or i + 1 == len(paths):
            progress({"phase": "Checking that the recovered files open", "files": i + 1, "total_files": len(paths),
                      "fraction": (i + 1) / len(paths)})
    report = ""
    if damaged and not move_damaged:
        report = os.path.join(folder, "_possibly_damaged_files.txt")
        try:
            with open(report, "w", encoding="utf-8") as f:
                f.write("These recovered files look incomplete or damaged and may not open:\r\n\r\n")
                f.writelines(rel + "\r\n" for rel in damaged)
        except OSError:
            report = ""
    return {"good": counts[GOOD], "damaged": counts[DAMAGED], "unchecked": counts[UNCHECKED],
            "checked": sum(counts.values()), "total": len(paths), "damaged_list": damaged[:200],
            "report": report, "cancelled": cancel.is_set()}


def describe(v: dict) -> str:
    if not v or not v.get("checked"):
        return ""
    bits = [f"{v['good']:,} checked and open correctly"]
    if v["damaged"]:
        bits.append(f"{v['damaged']:,} look damaged")
    if v["unchecked"]:
        bits.append(f"{v['unchecked']:,} of types that cannot be checked automatically")
    return "Quality check: " + ", ".join(bits) + "."
