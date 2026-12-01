"""Exercises the write-capable features against a REAL sacrificial USB drive.

Covers: space-saving copy, drive-letter fix, partition map rebuild (and undo), true-capacity test.
Usage (elevated): python real_features_test.py <drive letter> <expected size in bytes> <log file> <work dir>
The drive is ERASED and left as an empty FAT32 stick.
"""
import hashlib
import os
import shutil
import sys
import threading
import time
import traceback

sys.path.insert(0, os.path.dirname(os.path.dirname(os.path.abspath(__file__))))

from datarecover import devices, diagnose, imaging, partfix, repair  # noqa: E402
from datarecover.rawio import RawSource, RawTarget  # noqa: E402
from datarecover.util import is_admin, powershell  # noqa: E402

letter, expected_size, log_path, work = sys.argv[1].upper(), int(sys.argv[2]), sys.argv[3], sys.argv[4]
LOG = open(log_path, "w", encoding="utf-8", buffering=1)
FAILS = []
MiB = 1024 * 1024


def say(*a):
    LOG.write(" ".join(str(x) for x in a) + "\n")


def check(name, cond, detail=""):
    say(("PASS  " if cond else "FAIL  ") + name + (f"   [{detail}]" if detail != "" else ""))
    if not cond:
        FAILS.append(name)


def by_number(number):
    disk = next((d for d in devices.scan().disks if d.number == number), None)
    assert disk and disk.bus == "USB" and not disk.is_system and disk.size == expected_size, "SAFETY STOP"
    return disk


class Capped:
    def __init__(self, inner, size):
        self.inner, self.size, self.sector = inner, size, inner.sector

    def read_at(self, off, n):
        return self.inner.read_at(off, min(n, self.size - off))


def main():
    say("admin:", is_admin())
    disk = next((d for d in devices.scan().disks if letter in d.letters), None)
    assert disk and disk.bus == "USB" and not disk.is_system and disk.size == expected_size and letter != "C", "SAFETY STOP"
    number = disk.number
    say("target:", disk.title, disk.subtitle, "partition offsets:", [v.offset for v in disk.volumes])
    shutil.rmtree(work, ignore_errors=True)
    os.makedirs(work)
    payload = os.urandom(700_000)
    with open(f"{letter}:\\feature_test.bin", "wb") as f:
        f.write(payload)
        f.flush()
        os.fsync(f.fileno())
    time.sleep(2)

    # ---- space-saving copy of the first 512 MiB --------------------------------------------------
    cap = 512 * MiB
    image = os.path.join(work, "drive.img")
    with RawSource(disk.path, disk.size, disk.sector) as src:
        r = imaging.Imager(Capped(src, cap), image).run()
        direct = hashlib.sha1()
        for off in range(0, cap, 4 * MiB):
            direct.update(src.read_at(off, 4 * MiB))
    h = hashlib.sha1()
    with open(image, "rb") as f:
        for chunk in iter(lambda: f.read(4 * MiB), b""):
            h.update(chunk)
    check("space-saving copy is exact and smaller than the area copied",
          r["complete"] and h.hexdigest() == direct.hexdigest() and r["on_disk"] < cap,
          f"{r['on_disk'] / MiB:.0f} MB on disk for {cap / MiB:.0f} MB copied")

    # ---- drive letter fix ------------------------------------------------------------------------
    part = next(v for v in disk.volumes if v.letter == letter)
    powershell(f"Remove-PartitionAccessPath -DiskNumber {number} -PartitionNumber {part.number} -AccessPath '{letter}:\\'")
    time.sleep(2)
    gone = by_number(number)
    d = diagnose.diagnose(gone)
    check("with its letter removed, the diagnosis says so and offers the fix",
          not gone.letters and any(f.key == "no_letter" and f.action == "assign_letter" for f in d.findings),
          str([f.key for f in d.findings]))
    r = repair.assign_letters(number)
    time.sleep(2)
    back = by_number(number)
    ok = bool(back.letters) and open(f"{back.letters[0]}:\\feature_test.bin", "rb").read() == payload
    check("drive letter assigned and the files are reachable again", r["ok"] and ok, f"{r} -> {back.letters}")
    current = back.letters[0] if back.letters else letter

    # ---- hidden partition ------------------------------------------------------------------------
    from datarecover import fsrecover, hidden
    part_now = next((v for v in back.volumes if v.letter), None)
    if back.style != "MBR" or part_now is None or part_now.offset == 0:
        say("SKIP  hidden partition test: needs an MBR drive with a lettered partition")
    else:
        with RawSource(back.path, back.size, back.sector) as src:
            first = src.read_at(0, 512)
        slot = next(i for i in range(4) if int.from_bytes(first[454 + 16 * i:458 + 16 * i], "little") * 512 == part_now.offset)
        old_type = first[450 + 16 * slot]
        hide_as = {0x0B: 0x1B, 0x0C: 0x1C, 0x07: 0x17, 0x0E: 0x1E, 0x06: 0x16}.get(old_type)
        say(f"partition {part_now.number} has type 0x{old_type:02X}")
        if not hide_as:
            say("SKIP  hidden partition test: unexpected partition type")
        else:
            where = f"-DiskNumber {number} -PartitionNumber {part_now.number}"
            try:
                rc, out, err = powershell(f"try {{ Set-Partition {where} -MbrType {hide_as} -ErrorAction Stop; 'OK' }} "
                                          f"catch {{ \"ERR:$($_.Exception.Message)\" }}")
                if "OK" not in out:
                    say("SKIP  hidden partition test: Windows would not mark the partition hidden:", out.strip(), err.strip())
                else:
                    # Windows keeps an already-open stick mounted; take the letter away as a re-plug would.
                    powershell(f"Remove-PartitionAccessPath {where} -AccessPath '{part_now.letter}:\\'")
                    partfix.refresh_windows(number)
                    time.sleep(3)
                    hid = by_number(number)
                    say("after hiding: letters", hid.letters, "volumes", [(v.number, v.letter, v.ptype, v.fs) for v in hid.volumes])
                    parts = hidden.find_partitions(hid)
                    say("found:", [(p.kind, p.title, p.where(), p.browsable, p.can_letter, p.number) for p in parts])
                    hp = next((p for p in parts if p.kind == "hidden_type"), None)
                    check("a partition flagged hidden is found at the right place and can be read directly",
                          hp is not None and hp.start * 512 == part_now.offset and hp.browsable and hp.can_letter
                          and hp.unhide_type == old_type & 0xEF)
                    d = diagnose.diagnose(hid)
                    check("the diagnosis reports the hidden partition", d.has("hidden_parts"), str([f.key for f in d.findings]))
                    if hp:
                        fs = fsrecover.FoundFS(hp.start, hp.sectors, hp.fstype)
                        files = fsrecover.list_files(hid.path, fs, hid.sector)
                        got = os.path.join(work, "from_hidden")
                        fsrecover.recover_files(hid.path, fs, files, got, hid.sector, deleted=False)
                        target = os.path.join(got, "feature_test.bin")
                        check("a file inside the hidden partition is copied out intact without Windows",
                              os.path.exists(target) and open(target, "rb").read() == payload, str([f["path"] for f in files]))
                        r = repair.unhide_partition(number, hp.number or part_now.number, hp.unhide_type, hp.gpt_hidden)
                        time.sleep(3)
                        shown = by_number(number)
                        say("unhide:", r, "letters now", shown.letters)
                        ok = bool(shown.letters) and open(f"{shown.letters[0]}:\\feature_test.bin", "rb").read() == payload
                        check("unhiding makes Windows show the partition again with its files", r["ok"] and ok, str(shown.letters))
                        check("nothing is reported hidden afterwards", hidden.find_partitions(shown) == [])
            finally:
                with RawSource(back.path, back.size, back.sector) as src:
                    now_type = src.read_at(0, 512)[450 + 16 * slot]
                if now_type != old_type:
                    powershell(f"Set-Partition {where} -MbrType {old_type}")
                    partfix.refresh_windows(number)
                    time.sleep(2)
                    say(f"restored the partition type (was left as 0x{now_type:02X})")
                if not by_number(number).letters:
                    repair.assign_letters(number)
                    time.sleep(2)
        back = by_number(number)
        current = back.letters[0] if back.letters else current

    # ---- partition map rebuild -------------------------------------------------------------------
    if any(v.offset == 0 for v in back.volumes) or not back.volumes:
        say("SKIP  partition map test: this stick has no partition map (file system starts at sector 0)")
    else:
        with RawSource(back.path, back.size, back.sector) as src:
            original = src.read_at(0, 512)
        try:
            held = repair._hold_volumes(back.letters)
            with RawTarget(back.path, back.size, back.sector) as dev:
                dev.write_at(0, bytes(512))                      # simulate a wiped partition map
                dev.flush()
            import ctypes
            for hnd in held:
                ctypes.windll.kernel32.CloseHandle(ctypes.c_void_p(hnd))
            partfix.refresh_windows(number)
            time.sleep(3)
            broken = by_number(number)
            d = diagnose.diagnose(broken)
            say("after wiping the map: style", broken.style, "volumes", len(broken.volumes), [f.key for f in d.findings])
            check("wiped partition map is diagnosed", d.has("no_partition"), str([f.key for f in d.findings]))
            plan = partfix.find(broken.path, broken.size, broken.sector)
            say("plan:", plan["reason"] or [p.describe() for p in plan["parts"]])
            check("lost file system found at its original position",
                  not plan["reason"] and len(plan["parts"]) == 1 and plan["parts"][0].start == part.offset // 512,
                  f"expected start {part.offset // 512}")
            if not plan["reason"]:
                backup = os.path.join(work, "map-backup.bin")
                r = partfix.apply(broken.path, plan["parts"], backup, broken.sector)
                partfix.refresh_windows(number)
                time.sleep(3)
                letters = repair.assign_letters(number)
                time.sleep(2)
                fixed = by_number(number)
                say("after rebuild: style", fixed.style, "letters", fixed.letters, "assign:", letters)
                ok = bool(fixed.letters) and open(f"{fixed.letters[0]}:\\feature_test.bin", "rb").read() == payload
                check("after rebuilding the map Windows opens the drive and the file is intact", r["ok"] and ok,
                      str(fixed.letters))
                d = diagnose.diagnose(fixed)
                check("rebuilt drive diagnoses as healthy", [f.key for f in d.findings] == ["healthy"],
                      str([f.key for f in d.findings]))
                current = fixed.letters[0] if fixed.letters else current
        finally:
            with RawSource(back.path, back.size, back.sector) as src:
                now = src.read_at(0, 512)
            if now[446:512] != original[446:512] and not any(now[446:510]):
                with RawTarget(back.path, back.size, back.sector) as dev:     # put the real map back
                    dev.write_at(0, original)
                partfix.refresh_windows(number)
                say("restored the original first sector")

    # ---- true capacity ---------------------------------------------------------------------------
    disk = by_number(number)
    t = time.time()
    r = repair.capacity_test(disk, threading.Event(), lambda info: None)
    say("capacity:", r, f"{time.time() - t:.0f} s")
    check("true-capacity test passes this genuine drive", r.get("ok") is True and r.get("real_size") == disk.size,
          f"{r.get('tested')} marks, {r.get('failed')} failed")

    # ---- leave the stick clean ---------------------------------------------------------------------
    lines = []
    r = repair.format_disk(by_number(number), "FAT32", "USB DRIVE", False, threading.Event(), lines.append)
    check("drive erased and formatted at the end", r["ok"], str(r))


try:
    main()
except Exception:
    say("CRASH", traceback.format_exc())
    FAILS.append("crash")
say("")
say("ALL PASSED" if not FAILS else f"{len(FAILS)} FAILED: {FAILS}")
say("FINISHED")
LOG.close()
