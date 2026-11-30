"""Exercises every engine against a REAL sacrificial USB drive, including erasing it.

Usage (elevated):  python real_drive_test.py <drive letter> <expected size in bytes> <log file> <work dir>
The drive must be USB, not a system disk, and match the expected size exactly, or nothing runs.
"""
import hashlib
import os
import shutil
import sys
import threading
import time
import traceback

sys.path.insert(0, os.path.dirname(os.path.dirname(os.path.abspath(__file__))))

from datarecover import carve, devices, diagnose, filecopy, fsrecover, imaging, repair, smart  # noqa: E402
from datarecover.rawio import RawSource  # noqa: E402
from datarecover.util import is_admin  # noqa: E402

letter, expected_size, log_path, work = sys.argv[1].upper(), int(sys.argv[2]), sys.argv[3], sys.argv[4]
LOG = open(log_path, "w", encoding="utf-8", buffering=1)
FAILS = []


def say(*a):
    LOG.write(" ".join(str(x) for x in a) + "\n")


def check(name, cond, detail=""):
    say(("PASS  " if cond else "FAIL  ") + name + (f"   [{detail}]" if detail != "" else ""))
    if not cond:
        FAILS.append(name)


def sha(b):
    return hashlib.sha1(b).hexdigest()


def find_disk():
    inv = devices.scan()
    return inv, next((d for d in inv.disks if letter in d.letters), None)


class Capped:
    def __init__(self, inner, size):
        self.inner, self.size, self.sector = inner, size, inner.sector

    def read_at(self, off, n):
        return self.inner.read_at(off, min(n, self.size - off))


def main():
    say("admin:", is_admin())
    inv, disk = find_disk()
    assert disk, f"no disk carries {letter}:"
    say("target:", disk.title, disk.subtitle, "serial", disk.serial, "style", disk.style)
    assert disk.bus == "USB" and not disk.is_system and disk.size == expected_size and letter != "C", "SAFETY STOP"
    shutil.rmtree(work, ignore_errors=True)
    os.makedirs(work)

    # ---- put known files on the drive, then delete two of them ---------------------------------
    root = f"{letter}:\\"
    folder = os.path.join(root, "DR_TEST")
    for attempt in range(20):
        try:
            shutil.rmtree(folder, ignore_errors=True)
            os.makedirs(os.path.join(folder, "Sub folder"))
            break
        except OSError:
            time.sleep(1.5)
    else:
        raise RuntimeError("could not create the test folder on the drive")
    files = {f"DR_TEST/keep_{i}.bin": os.urandom(300_000 + i * 7919) for i in range(4)}
    files["DR_TEST/Sub folder/notes.txt"] = ("Recovered text file. " * 500).encode()
    gone = {f"DR_TEST/deleted_{i}.bin": os.urandom(200_000 + i * 4099) for i in range(2)}
    for rel, data in {**files, **gone}.items():
        with open(os.path.join(root, rel), "wb") as f:
            f.write(data)
            f.flush()
            os.fsync(f.fileno())
    for rel in gone:
        os.remove(os.path.join(root, rel))
    time.sleep(3)

    # ---- health record ---------------------------------------------------------------------------
    s = smart.read(disk.number)
    say("smart:", s)
    check("smartctl runs against the drive without crashing", isinstance(s, dict))

    # ---- diagnosis -------------------------------------------------------------------------------
    steps = []
    d = diagnose.diagnose(disk, step=lambda k, st, detail="": steps.append((k, st, detail)) if st != "run" else None)
    say("diagnosis:", d.headline, [f.key for f in d.findings], "recommended:", d.recommended)
    say("steps:", steps)
    check("diagnosis runs with full checks", not d.limited)
    check("reading test passes on the healthy drive", ("read", "ok") in [(k, st) for k, st, _ in steps])
    check("healthy drive: copy recommended, not flagged physical", d.recommended == "copy" and not d.physical)

    # ---- step 1: plain copy ------------------------------------------------------------------------
    r = filecopy.copy_tree(root, os.path.join(work, "copy"))
    ok = all(os.path.exists(os.path.join(work, "copy", rel)) and
             sha(open(os.path.join(work, "copy", rel), "rb").read()) == sha(data) for rel, data in files.items())
    check("step 1 copies the visible files intact", ok and not r["errors"], f"{r['files']} files")

    # ---- step 3 straight from the physical drive ---------------------------------------------------
    found = fsrecover.find_filesystems(disk.path, disk.size, disk.sector)
    say("file systems:", [(f.offset, f.fstype, f.note) for f in found])
    check("file system located on the physical drive", len(found) >= 1)
    if found:
        t = time.time()
        listing = fsrecover.list_files(disk.path, found[0], disk.sector)
        check("index of existing files is read quickly from the device",
              {f["path"] for f in listing} >= set(files) and time.time() - t < 60, f"{time.time() - t:.1f} s, {len(listing)} files")
        out = os.path.join(work, "scan")
        fsrecover.recover(disk.path, found[0], out, disk.sector, len(listing))
        good = [rel for rel, data in files.items()
                if os.path.exists(os.path.join(out, rel)) and sha(open(os.path.join(out, rel), "rb").read()) == sha(data)]
        check("step 3 rebuilds existing files bit-for-bit from the device", len(good) == len(files), f"{len(good)}/{len(files)}")
        t = time.time()
        deleted = fsrecover.list_files(disk.path, found[0], disk.sector, mode="deleted")
        check("deleted-file search is quick on the device", time.time() - t < 60, f"{time.time() - t:.1f} s")
        limit = threading.Event()
        timer = threading.Timer(40, limit.set)
        timer.start()
        t = time.time()
        fsrecover.list_files(disk.path, found[0], disk.sector, limit, mode="lost")
        timer.cancel()
        check("lost-folder search can be stopped promptly", time.time() - t < 50,
              f"{time.time() - t:.0f} s, {'stopped by the 40 s limit' if limit.is_set() else 'completed by itself'}")
        check("deleted files are listed", {f["path"] for f in deleted} >= set(gone), str([f["path"] for f in deleted][:10]))
        out = os.path.join(work, "deleted")
        fsrecover.recover_deleted(disk.path, found[0], deleted, out, disk.sector)
        good = [rel for rel, data in gone.items()
                if os.path.exists(os.path.join(out, rel)) and sha(open(os.path.join(out, rel), "rb").read()) == sha(data)]
        check("step 3 rebuilds deleted files bit-for-bit from the device", len(good) == len(gone), f"{len(good)}/{len(gone)}")

    # ---- step 2: imaging (first 512 MiB to keep the test short) -----------------------------------
    cap = 512 * 1024 * 1024
    image = os.path.join(work, "image", "drive.img")
    t = time.time()
    with RawSource(disk.path, disk.size, disk.sector) as src:
        check("device size detected by IOCTL matches Windows", RawSource(disk.path).size == disk.size)
        r = imaging.Imager(Capped(src, cap), image).run()
        direct = hashlib.sha1()
        for off in range(0, cap, 4 * 1024 * 1024):
            direct.update(src.read_at(off, 4 * 1024 * 1024))
    h = hashlib.sha1()
    with open(image, "rb") as f:
        for chunk in iter(lambda: f.read(4 * 1024 * 1024), b""):
            h.update(chunk)
    check("step 2 image is an exact copy with no bad areas", r["complete"] and r["bad"] == 0 and h.hexdigest() == direct.hexdigest(),
          f"{cap / (time.time() - t) / 1e6:.0f} MB/s incl. verify")
    found_img = fsrecover.find_filesystems(image, cap, disk.sector)
    check("the image can be scanned in place of the drive", len(found_img) >= 1)

    # ---- step 4: deep scan reads the real device ---------------------------------------------------
    say("photorec device name:", carve.photorec_device(disk.path))
    cancel = threading.Event()
    seen = []
    threading.Timer(45, cancel.set).start()
    out = os.path.join(work, "deep")
    log_copy = os.path.join(work, "photorec_head.txt")

    def watch(info):
        seen.append(info)
        try:
            shutil.copyfile(os.path.join(out, "_scan_log", "photorec.log"), log_copy)
        except OSError:
            pass

    r = carve.deep_scan(disk.path, disk.size, out, disk.sector, cancel, watch)
    head = open(log_copy, encoding="utf-8", errors="replace").read()[:3000] if os.path.exists(log_copy) else ""
    say("photorec log head:", head[-1500:])
    check("step 4 opens the physical drive", "sector size" in head and carve.photorec_device(disk.path) in head,
          f"files so far {r['files']}, last fraction {seen[-1].get('fraction') if seen else None}")

    # ---- chkdsk, read-only -------------------------------------------------------------------------
    lines = []
    r = repair.chkdsk(letter, False, threading.Event(), lines.append)
    say("chkdsk:", r, lines[-6:])
    check("read-only chkdsk runs", r["returncode"] in (0, 1, 2, 3) and bool(lines))

    # ---- erase and format ---------------------------------------------------------------------------
    lines = []
    inv, disk = find_disk()
    r = repair.format_disk(disk, "FAT32" if disk.size <= 32 * 1024 ** 3 else "exFAT", "DR TEST", False,
                           threading.Event(), lines.append)
    say("format:", r, lines)
    check("format completes and reports the new drive letter", r["ok"] and len(r["letter"]) == 1)
    if r["ok"]:
        time.sleep(2)
        new_root = f"{r['letter']}:\\"
        left = [n for n in os.listdir(new_root) if n != "System Volume Information"]
        check("formatted drive is empty and writable", left == [] and _writable(new_root), str(left))
        r2 = filecopy.copy_tree(os.path.join(work, "copy"), os.path.join(new_root, "Recovered files"))
        check("copying recovered files back onto the formatted drive works", r2["files"] == r2["total_files"] and not r2["errors"],
              f"{r2['files']} files")
    try:
        repair.assert_safe_to_erase(next(d for d in inv.disks if d.is_system))
        check("system disk is refused for erase", False)
    except PermissionError:
        check("system disk is refused for erase", True)
    except Exception:
        pass


def _writable(root):
    try:
        p = os.path.join(root, "_w.tmp")
        open(p, "w").close()
        os.remove(p)
        return True
    except OSError:
        return False


try:
    main()
except Exception:
    say("CRASH", traceback.format_exc())
    FAILS.append("crash")
say("")
say("ALL PASSED" if not FAILS else f"{len(FAILS)} FAILED: {FAILS}")
say("FINISHED")
LOG.close()
