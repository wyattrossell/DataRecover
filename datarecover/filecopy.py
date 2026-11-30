"""Gentlest recovery method: copy whatever Windows can still see, skipping unreadable files.

Unlike Explorer, one bad file never stops the whole copy. Nothing is written to the source.
"""
from __future__ import annotations

import os
import threading
import time

from .util import long_path

SKIP_DIRS = {"system volume information", "$recycle.bin", "recycler", "found.000"}
CHUNK = 1024 * 1024


def _walk(root: str, errors: list, cancel: threading.Event):
    stack = [root]
    while stack and not cancel.is_set():
        folder = stack.pop()
        try:
            entries = list(os.scandir(long_path(folder)))
        except OSError as e:
            errors.append((folder, f"folder could not be opened ({e.strerror or e})"))
            continue
        for entry in entries:
            path = os.path.join(folder, entry.name)
            try:
                if entry.is_dir(follow_symlinks=False):
                    if entry.name.lower() not in SKIP_DIRS:
                        stack.append(path)
                elif entry.is_file(follow_symlinks=False):
                    yield path, entry.stat(follow_symlinks=False)
            except OSError as e:
                errors.append((path, f"could not be examined ({e.strerror or e})"))


def copy_tree(src_root: str, dst_root: str, cancel: threading.Event | None = None,
              progress=lambda info: None) -> dict:
    cancel = cancel or threading.Event()
    errors: list[tuple[str, str]] = []
    progress({"phase": "Looking through the drive", "fraction": None})
    files = []
    total = 0
    for path, st in _walk(src_root, errors, cancel):
        files.append((path, st.st_size, st.st_mtime))
        total += st.st_size
        if len(files) % 200 == 0:
            progress({"phase": "Looking through the drive", "files_found": len(files), "fraction": None})

    done_files = done_bytes = skipped = partial = 0
    last = 0.0
    for path, size, mtime in files:
        if cancel.is_set():
            break
        rel = os.path.relpath(path, src_root)
        dst = os.path.join(dst_root, rel)
        try:
            if os.path.exists(long_path(dst)) and os.path.getsize(long_path(dst)) == size:
                done_files += 1
                done_bytes += size
                skipped += 1
                continue
            os.makedirs(long_path(os.path.dirname(dst)), exist_ok=True)
        except OSError as e:
            errors.append((path, f"could not create destination ({e.strerror or e})"))
            continue
        copied = 0
        failure = None
        for attempt in range(2):
            copied = 0
            failure = None
            try:
                with open(long_path(path), "rb", buffering=0) as fin, open(long_path(dst), "wb") as fout:
                    while not cancel.is_set():
                        buf = fin.read(CHUNK)
                        if not buf:
                            break
                        fout.write(buf)
                        copied += len(buf)
                        now = time.time()
                        if now - last > 0.2:
                            last = now
                            progress({"phase": "Copying files", "current": rel, "files": done_files,
                                      "total_files": len(files), "bytes": done_bytes + copied,
                                      "total_bytes": total,
                                      "fraction": (done_bytes + copied) / total if total else None})
                break
            except OSError as e:
                failure = e.strerror or str(e)
        if cancel.is_set() and copied < size:
            try:
                os.remove(long_path(dst))
            except OSError:
                pass
            break
        if failure:
            if copied:
                partial += 1
                bad = dst + ".INCOMPLETE"
                try:
                    os.replace(long_path(dst), long_path(bad))
                except OSError:
                    pass
                errors.append((path, f"only the first {copied:,} of {size:,} bytes could be read ({failure})"))
            else:
                try:
                    os.remove(long_path(dst))
                except OSError:
                    pass
                errors.append((path, f"could not be read ({failure})"))
            done_bytes += size
            continue
        try:
            os.utime(long_path(dst), (mtime, mtime))
        except OSError:
            pass
        done_files += 1
        done_bytes += size

    report = ""
    if errors:
        report = os.path.join(dst_root, "_files_that_could_not_be_copied.txt")
        try:
            os.makedirs(dst_root, exist_ok=True)
            with open(report, "w", encoding="utf-8") as f:
                f.write("These items could not be copied completely:\r\n\r\n")
                for path, why in errors:
                    f.write(f"{path}\r\n    {why}\r\n")
        except OSError:
            report = ""
    return {"files": done_files, "total_files": len(files), "bytes": total, "errors": errors,
            "partial": partial, "already_there": skipped, "report": report, "outdir": dst_root,
            "cancelled": cancel.is_set()}
