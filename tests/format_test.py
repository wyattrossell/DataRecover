"""Erases and formats a REAL sacrificial USB drive, twice (from partitioned and from blank).

Usage (elevated): python format_test.py <disk number> <expected size in bytes> <log file>
"""
import os
import sys
import threading
import time
import traceback

sys.path.insert(0, os.path.dirname(os.path.dirname(os.path.abspath(__file__))))
from datarecover import devices, repair  # noqa: E402
from datarecover.util import powershell  # noqa: E402

number, size, log_path = int(sys.argv[1]), int(sys.argv[2]), sys.argv[3]
LOG = open(log_path, "w", encoding="utf-8", buffering=1)


def say(*a):
    LOG.write(" ".join(str(x) for x in a) + "\n")


def target():
    disk = next((d for d in devices.scan().disks if d.number == number), None)
    assert disk and disk.bus == "USB" and not disk.is_system and disk.size == size, "SAFETY STOP"
    return disk


def fmt(fs, label):
    lines = []
    r = repair.format_disk(target(), fs, label, False, threading.Event(), lines.append)
    say(fs, r, lines)
    if not r["ok"]:
        return False
    time.sleep(2)
    root = f"{r['letter']}:\\"
    p = os.path.join(root, "_w.tmp")
    open(p, "w").close()
    os.remove(p)
    disk = target()
    vol = next((v for v in disk.volumes if v.letter == r["letter"]), None)
    say("  now:", disk.style, [(v.letter, v.fs, v.label, v.size) for v in disk.volumes])
    return bool(vol) and vol.fs == fs and vol.size > size * 0.95


try:
    say("start:", target().style, target().letters)
    a = fmt("exFAT", "DR TEST")                      # from whatever state the drive is in
    say(("PASS" if a else "FAIL"), " format as exFAT")
    b = fmt("FAT32", "USB DRIVE")                    # again, from a normal partitioned state
    say(("PASS" if b else "FAIL"), " format as FAT32 from a partitioned drive")
    rc, out, err = powershell(f"Clear-Disk -Number {number} -RemoveData -Confirm:$false; (Get-Disk {number}).PartitionStyle")
    say("cleared, style now:", out.strip(), err.strip())
    c = fmt("FAT32", "USB DRIVE")                    # from a drive with no partitions at all
    say(("PASS" if c else "FAIL"), " format as FAT32 from a drive with no partition")
    say("ALL PASSED" if a and b and c else "FAILED")
except Exception:
    say("CRASH", traceback.format_exc())
say("FINISHED")
