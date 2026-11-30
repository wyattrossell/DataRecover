"""Deep scan using PhotoRec: ignores the file system and finds files by their contents.

Works even when the drive's index is completely destroyed. File names and folders cannot be
recovered this way, so results are sorted into folders by type.
"""
from __future__ import annotations

import os
import re
import shutil
import subprocess
import threading
import time

from .util import CREATE_NEW_CONSOLE, PHOTOREC

CATEGORIES = {
    "Pictures": "jpg jpeg png gif bmp tif tiff heic webp raw cr2 cr3 nef arw dng orf rw2 psd ico svg".split(),
    "Videos": "mp4 mov avi mkv wmv mpg mpeg m4v 3gp flv webm mts m2ts".split(),
    "Music and audio": "mp3 wav flac m4a aac ogg wma aif aiff mid".split(),
    "Documents": "pdf doc docx xls xlsx ppt pptx odt ods odp rtf txt csv pages numbers key epub pub one msg pst eml".split(),
    "Archives": "zip rar 7z gz tar bz2 xz iso cab".split(),
}
_EXT = {ext: cat for cat, exts in CATEGORIES.items() for ext in exts}


def photorec_device(path: str) -> str:
    r"""PhotoRec (a Cygwin program) names \\.\PhysicalDrive2 as /dev/sdc."""
    m = re.match(r"\\\\\.\\PhysicalDrive(\d+)$", path, re.I)
    if not m:
        return path
    n = int(m.group(1))
    name = ""
    n += 1
    while n:
        n, r = divmod(n - 1, 26)
        name = chr(ord("a") + r) + name
    return "/dev/sd" + name


def _stats(outdir: str) -> tuple[int, int]:
    n = total = 0
    try:
        for d in os.scandir(outdir):
            if d.is_dir() and d.name.startswith("recup_dir"):
                for f in os.scandir(d.path):
                    if f.is_file() and f.name != "report.xml":
                        n += 1
                        total += f.stat().st_size
    except OSError:
        pass
    return n, total


def _last_sector(log_path: str) -> int:
    try:
        with open(log_path, "rb") as f:
            f.seek(0, os.SEEK_END)
            f.seek(max(0, f.tell() - 8192))
            tail = f.read().decode("utf-8", "replace")
    except OSError:
        return 0
    hits = re.findall(r"\t\s*(\d+)-(\d+)", tail)
    return int(hits[-1][1]) if hits else 0


def organise(outdir: str) -> dict:
    """Move PhotoRec's recup_dir.N output into folders by type. Returns counts per category."""
    counts: dict[str, int] = {}
    for d in sorted(os.scandir(outdir), key=lambda e: e.name):
        if not (d.is_dir() and d.name.startswith("recup_dir")):
            continue
        for f in os.scandir(d.path):
            if not f.is_file():
                continue
            if f.name == "report.xml":
                os.remove(f.path)
                continue
            ext = os.path.splitext(f.name)[1].lstrip(".").lower()
            cat = _EXT.get(ext, "Other files")
            target_dir = os.path.join(outdir, cat)
            os.makedirs(target_dir, exist_ok=True)
            target = os.path.join(target_dir, f.name)
            i = 1
            while os.path.exists(target):
                stem, e = os.path.splitext(f.name)
                target = os.path.join(target_dir, f"{stem}_{i}{e}")
                i += 1
            shutil.move(f.path, target)
            counts[cat] = counts.get(cat, 0) + 1
        try:
            os.rmdir(d.path)
        except OSError:
            pass
    return counts


def deep_scan(path: str, size: int, outdir: str, sector: int = 512, cancel: threading.Event | None = None,
              progress=lambda info: None) -> dict:
    cancel = cancel or threading.Event()
    os.makedirs(outdir, exist_ok=True)
    workdir = os.path.join(outdir, "_scan_log")
    os.makedirs(workdir, exist_ok=True)
    log_path = os.path.join(workdir, "photorec.log")
    # "dovecot" is switched off because it mistakes empty space for mail files.
    script = ("partition_none,options,keep_corrupted_file_no,"
              "fileopt,everything,enable,dovecot,disable,wholespace,search")
    cmd = [PHOTOREC(), "/log", "/d", os.path.join(outdir, "recup_dir"), "/cmd", photorec_device(path), script]
    # PhotoRec draws a text-mode screen, so it needs a console of its own (kept hidden) and
    # must not have its output piped, or it stalls.
    si = subprocess.STARTUPINFO()
    si.dwFlags |= subprocess.STARTF_USESHOWWINDOW
    si.wShowWindow = 0
    p = subprocess.Popen(cmd, cwd=workdir, startupinfo=si, creationflags=CREATE_NEW_CONSOLE)
    total_sectors = max(1, size // sector)
    while p.poll() is None:
        if cancel.is_set():
            p.kill()
            break
        time.sleep(1.0)
        n, total = _stats(outdir)
        frac = min(0.99, _last_sector(log_path) / total_sectors)
        progress({"files": n, "bytes": total, "fraction": frac or None})   # position is only known once files turn up
    p.wait()
    ok = False
    try:
        with open(log_path, "rb") as f:
            f.seek(max(0, os.path.getsize(log_path) - 2000))
            ok = b"PhotoRec exited normally" in f.read()
    except OSError:
        pass
    n, total = _stats(outdir)
    counts = organise(outdir)
    shutil.rmtree(workdir, ignore_errors=True)
    return {"files": n, "bytes": total, "outdir": outdir, "by_type": counts,
            "cancelled": cancel.is_set(), "finished": ok}
