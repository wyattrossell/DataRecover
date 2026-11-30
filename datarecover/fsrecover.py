"""File-system level recovery using The Sleuth Kit.

Reads the drive's own index (FAT / exFAT / NTFS / ext / HFS+) directly, without Windows having
to mount it. This gets files back with their names and folders, including recently deleted
ones, even when Windows says the drive "needs to be formatted".
"""
from __future__ import annotations

import os
import re
import subprocess
import threading
import time
from dataclasses import dataclass

from .rawio import RawSource, sniff_fs
from .util import CREATE_NO_WINDOW, TSK, human, long_path, popen, run

MiB = 1024 * 1024


@dataclass
class FoundFS:
    offset: int          # in sectors
    sectors: int
    fstype: str
    note: str = ""
    files: int = 0
    deleted: int = 0
    bytes: int = 0

    @property
    def title(self) -> str:
        size = f" · {human(self.sectors * 512)}" if self.sectors else ""
        return f"{self.fstype or 'Unknown'} file system{size}"


def _fls_ok(path: str, offset: int, sector: int) -> bool:
    rc, out, _ = run([TSK("fls"), "-b", str(sector), "-o", str(offset), path], timeout=120)
    return rc == 0 and bool(out.strip())


def find_filesystems(path: str, size: int, sector: int = 512, cancel: threading.Event | None = None,
                     log=lambda s: None) -> list[FoundFS]:
    """Locate readable file systems: partition table first, then a search for lost boot sectors."""
    found: dict[int, FoundFS] = {}
    cancel = cancel or threading.Event()

    def consider(offset: int, sectors: int, note: str):
        if offset in found or cancel.is_set():
            return
        fstype = ""
        try:
            with RawSource(path, size, sector) as src:
                fstype = sniff_fs(src.read_at(offset * sector, 4096))
                if not fstype and sectors > 16:
                    # FAT32 keeps a spare boot sector 6 sectors in; NTFS keeps one at the very end.
                    for alt in (offset + 6, offset + sectors - 1):
                        try:
                            fstype = sniff_fs(src.read_at(alt * sector, 4096 if alt == offset + 6 else sector))
                        except OSError:
                            fstype = ""
                        if fstype:
                            note = (note + " " if note else "") + "(main boot record damaged, spare copy found)"
                            break
        except OSError:
            pass
        if fstype == "BitLocker":
            found[offset] = FoundFS(offset, sectors, "BitLocker", "Encrypted: needs to be unlocked in Windows first")
            return
        if _fls_ok(path, offset, sector):
            found[offset] = FoundFS(offset, sectors, fstype or "Readable", note)
            log(f"Readable file system at sector {offset}: {fstype or 'unknown type'} {note}")

    # 1. What the partition table says.
    rc, out, _ = run([TSK("mmls"), "-b", str(sector), path], timeout=120)
    if rc == 0:
        for line in out.splitlines():
            m = re.match(r"\s*\d+:\s+(\S+)\s+(\d+)\s+(\d+)\s+(\d+)\s+(.*)", line)
            if m and ":" in m.group(1) and "---" not in m.group(1):
                consider(int(m.group(2)), int(m.group(4)), "")
    # 2. No partition table at all ("superfloppy"): the file system starts at sector 0.
    consider(0, size // sector, "")
    # 3. Partition table lost or wrong: look for boot sectors at the usual alignments.
    if not any(f.fstype != "BitLocker" for f in found.values()):
        log("No file system found through the partition table. Searching for lost partitions...")
        limit = min(size, 64 * 1024 * MiB)
        deadline = time.time() + 180
        hits: list[int] = []
        try:
            with RawSource(path, size, sector) as src:
                candidates = [63 * sector] + list(range(MiB, limit, MiB))
                for off in candidates:
                    if cancel.is_set() or time.time() > deadline:
                        break
                    try:
                        buf = src.read_at(off, sector)
                    except OSError:
                        continue
                    if sniff_fs(buf + bytes(4096 - len(buf))):
                        hits.append(off // sector)
        except OSError:
            pass
        for lba in hits[:16]:
            consider(lba, 0, "(found by searching; partition table is missing or wrong)")
    return sorted(found.values(), key=lambda f: f.offset)

_HEAD = re.compile(r"^(\S)/(\S)\s+(\*\s+)?([^:\s(]+)(\(realloc\))?:$")
_BAD_CHARS = re.compile(r'[:*?"<>|\x00-\x1f]')
ORPHANS = "$OrphanFiles"
LOST_DIR = "Lost files (original folder unknown)"


def _kill_on_cancel(p, cancel: threading.Event):
    """Sleuth Kit tools can be silent for minutes; make sure Stop still works meanwhile."""
    def watch():
        while p.poll() is None:
            if cancel.wait(0.3):
                try:
                    p.kill()
                except OSError:
                    pass
                return
    threading.Thread(target=watch, daemon=True).start()


def _fls(path: str, fs: FoundFS, sector: int, cancel: threading.Event, flags: list[str], inode: str = ""):
    """Run fls and yield one dict per entry: kind ('d' folder, 'r' file, 'v' internal), deleted, inode, name, size."""
    cmd = [TSK("fls"), "-l", *flags, "-b", str(sector), "-o", str(fs.offset), path] + ([inode] if inode else [])
    p = popen(cmd)
    _kill_on_cancel(p, cancel)
    try:
        for raw in p.stdout:
            cols = raw.decode("utf-8", "replace").rstrip("\r\n").split("\t")
            if len(cols) < 7:
                continue
            m = _HEAD.match(cols[0].strip())
            if not m or "(Volume Label Entry)" in cols[1]:
                continue
            kind = m.group(2) if m.group(2) != "-" else m.group(1)
            try:
                size = int(cols[6])
            except ValueError:
                size = 0
            yield {"kind": kind.lower(), "deleted": bool(m.group(3)), "inode": m.group(4), "name": cols[1], "size": size}
    finally:
        p.wait()


def _internal(name: str) -> bool:
    return any(part.startswith("$") for part in name.split("/"))


def top_level(path: str, fs: FoundFS, sector: int = 512, cancel: threading.Event | None = None) -> list[dict]:
    return list(_fls(path, fs, sector, cancel or threading.Event(), []))


def list_files(path: str, fs: FoundFS, sector: int = 512, cancel: threading.Event | None = None,
               progress=lambda n: None, mode: str = "existing", top: list[dict] | None = None) -> list[dict]:
    """Files recorded in the index, as [{'path','size','inode'}].

    mode 'existing': files that are still there (quick).
    mode 'deleted' : deleted files whose folder still exists (quick).
    mode 'lost'    : files whose folder is gone too. The Sleuth Kit has to read the entire drive
                     to find these on FAT and exFAT, so this one can take a long time.

    Each top-level folder is walked separately. Asking for one recursive listing of the whole
    drive would always include the slow 'lost' search.
    """
    cancel = cancel or threading.Event()
    top = top if top is not None else top_level(path, fs, sector, cancel)
    files: list[dict] = []

    def add(entry, prefix=""):
        files.append({"path": prefix + entry["name"], "size": entry["size"], "inode": entry["inode"]})
        if len(files) % 200 == 0:
            progress(len(files))

    if mode == "lost":
        for t in top:
            if t["name"] == ORPHANS:
                for e in _fls(path, fs, sector, cancel, ["-r", "-p"], t["inode"]):
                    if e["kind"] == "r":
                        add(e, ORPHANS + "/")
        fs.deleted += len(files)
        return files

    want_deleted = mode == "deleted"
    for t in top:
        if cancel.is_set():
            break
        if _internal(t["name"]) or t["kind"] == "v":
            continue
        if t["kind"] == "r":
            if t["deleted"] == want_deleted:
                add(t)
        elif t["kind"] == "d":
            if t["deleted"] and not want_deleted:
                continue
            flags = ["-r", "-p"] + ([] if t["deleted"] else ["-d" if want_deleted else "-u"])
            for e in _fls(path, fs, sector, cancel, flags, t["inode"]):
                if e["kind"] == "r" and not _internal(e["name"]):
                    add(e, t["name"] + "/")
    if want_deleted:
        fs.deleted = len(files)
    else:
        fs.files = len(files)
        fs.bytes = sum(f["size"] for f in files)
    return files


def _count(folder: str) -> tuple[int, int]:
    n = total = 0
    for root, _dirs, names in os.walk(folder):
        for name in names:
            n += 1
            try:
                total += os.path.getsize(os.path.join(root, name))
            except OSError:
                pass
    return n, total


def _clean(rel: str) -> str:
    rel = "/".join(_BAD_CHARS.sub("_", part).rstrip(". ") or "_" for part in rel.split("/"))
    return rel.replace(ORPHANS, LOST_DIR)


def _icat(path: str, fs: FoundFS, sector: int, inode: str, target: str, recover_mode: bool) -> int:
    """Write one file's contents to target. Returns bytes written (0 = nothing usable)."""
    target = long_path(target)
    try:
        os.makedirs(os.path.dirname(target), exist_ok=True)
        with open(target, "wb") as out:
            rc = subprocess.run([TSK("icat"), *(["-r"] if recover_mode else []), "-b", str(sector),
                                 "-o", str(fs.offset), path, inode],
                                stdout=out, stderr=subprocess.DEVNULL, stdin=subprocess.DEVNULL,
                                creationflags=CREATE_NO_WINDOW, timeout=3600).returncode
        size = os.path.getsize(target)
        if rc != 0 or size == 0:
            os.remove(target)
            return 0
        return size
    except (OSError, subprocess.SubprocessError):
        try:
            os.remove(target)
        except OSError:
            pass
        return 0


def recover(path: str, fs: FoundFS, outdir: str, sector: int = 512, expected: int = 0,
            cancel: threading.Event | None = None, progress=lambda info: None,
            top: list[dict] | None = None) -> dict:
    """Copy every existing file out of the file system into outdir, keeping names and folders."""
    cancel = cancel or threading.Event()
    os.makedirs(outdir, exist_ok=True)
    top = top if top is not None else top_level(path, fs, sector, cancel)

    def report():
        n, total = _count(outdir)
        progress({"files": n, "bytes": total, "fraction": min(0.99, n / expected) if expected else None})

    for t in top:
        if cancel.is_set():
            break
        if _internal(t["name"]) or t["deleted"] or t["kind"] not in ("r", "d"):
            continue
        target = os.path.join(outdir, _clean(t["name"]))
        if t["kind"] == "r":
            _icat(path, fs, sector, t["inode"], target, False)
            report()
            continue
        os.makedirs(long_path(target), exist_ok=True)
        p = popen([TSK("tsk_recover"), "-a", "-b", str(sector), "-o", str(fs.offset), "-d", t["inode"],
                   path, target])
        while p.poll() is None:
            if cancel.is_set():
                p.kill()
                break
            time.sleep(0.5)
            report()
        p.wait()
    n, total = _count(outdir)
    return {"files": n, "bytes": total, "outdir": outdir, "cancelled": cancel.is_set()}


def extract(path: str, fs: FoundFS, sector: int, file: dict, target: str) -> int:
    """Copy one file out (used for previews). Returns bytes written."""
    return _icat(path, fs, sector, file["inode"], target, bool(file.get("deleted")))


def recover_files(path: str, fs: FoundFS, files: list[dict], outdir: str, sector: int = 512,
                  cancel: threading.Event | None = None, progress=lambda info: None,
                  deleted: bool = True) -> dict:
    """Pull chosen files out one by one, keeping their folders. With deleted=True the files come
    from list_files mode 'deleted' or 'lost'; some of those will be incomplete, because once a
    file is deleted its space can be reused at any time."""
    cancel = cancel or threading.Event()
    limit = fs.sectors * sector if fs.sectors else None
    done = total = 0
    for i, f in enumerate(files):
        if cancel.is_set():
            break
        if (deleted and f["size"] <= 0) or (limit and f["size"] > limit):
            continue
        target = os.path.join(outdir, *_clean(f["path"]).split("/"))
        if f["size"] == 0:                  # an empty file that still exists: recreate it as-is
            try:
                os.makedirs(long_path(os.path.dirname(target)), exist_ok=True)
                open(long_path(target), "wb").close()
                done += 1
            except OSError:
                pass
            continue
        stem, ext = os.path.splitext(target)
        n = 1
        while os.path.exists(long_path(target)):
            target = f"{stem} ({n}){ext}"
            n += 1
        size = _icat(path, fs, sector, f["inode"], target, deleted)
        if size:
            done += 1
            total += size
        progress({"files": done, "total_files": len(files), "bytes": total, "fraction": (i + 1) / len(files)})
    return {"files": done, "bytes": total, "outdir": outdir, "cancelled": cancel.is_set()}


recover_deleted = recover_files      # earlier name, kept for the tests
