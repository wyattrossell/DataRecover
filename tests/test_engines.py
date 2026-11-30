"""End-to-end checks of the recovery engines against simulated damaged disks.

Usage: python tests/test_engines.py <work_dir>
"""
import hashlib
import os
import shutil
import sys
import threading

sys.path.insert(0, os.path.dirname(os.path.dirname(os.path.abspath(__file__))))
sys.path.insert(0, os.path.dirname(os.path.abspath(__file__)))

from datarecover import carve, diagnose, filecopy, fsrecover, imaging  # noqa: E402
from datarecover.devices import image_as_disk  # noqa: E402
from datarecover.rawio import RawSource  # noqa: E402
import make_test_image  # noqa: E402

FAILS = []


def check(name, cond, detail=""):
    print(("PASS  " if cond else "FAIL  ") + name + (f"   [{detail}]" if detail else ""))
    if not cond:
        FAILS.append(name)


def sha(b):
    return hashlib.sha1(b).hexdigest()


def tree_hashes(folder):
    out = {}
    for root, _d, names in os.walk(folder):
        for n in names:
            with open(os.path.join(root, n), "rb") as f:
                out[os.path.relpath(os.path.join(root, n), folder).replace("\\", "/")] = sha(f.read())
    return out


class FaultySource:
    """Wraps a RawSource and makes chosen byte ranges unreadable, like bad sectors."""

    def __init__(self, inner, bad):
        self.inner, self.bad = inner, bad
        self.size, self.sector = inner.size, inner.sector

    def read_at(self, off, n):
        n = min(n, self.size - off)
        for s, e in self.bad:
            if off < e and off + n > s:
                raise OSError("simulated bad sector")
        return self.inner.read_at(off, n)


class FakeStick:
    """A counterfeit drive: claims `size` but only has `real` bytes of storage."""

    def __init__(self, size, real, mode):
        self.size, self.real, self.mode, self.sector, self.blocks = size, real, mode, 512, {}

    def write_at(self, off, data):
        if self.mode == "wrap":
            off %= self.real
        elif off >= self.real:
            return                      # silently thrown away
        self.blocks[off] = bytes(data)

    def read_at(self, off, n):
        if self.mode == "wrap":
            off %= self.real
        return self.blocks.get(off, bytes(n))

    def flush(self):
        pass


def more(work, info, img):
    """Checks for the later features: verification, counterfeit detection, partition map repair,
    space-saving copies, picking individual files, saved sessions and reports."""
    import struct
    import types
    from datarecover import capacity, partfix, report, store, verify
    from datarecover.util import size_on_disk
    MiB = 1024 * 1024

    # ---- quality check of recovered files ------------------------------------------------------
    vdir = os.path.join(work, "verify")
    os.makedirs(vdir)
    samples = {k.rsplit("/", 1)[-1]: v for k, v in info["keep"].items()}
    box = lambda kind, body=b"": struct.pack(">I4s", 8 + len(body), kind) + body  # noqa: E731
    samples["clip.mp4"] = box(b"ftyp", b"isom\0\0\2\0isomiso2") + box(b"moov", box(b"mvhd", bytes(100))) + \
        box(b"mdat", os.urandom(5000))
    for name, data in samples.items():
        with open(os.path.join(vdir, name), "wb") as f:
            f.write(data)
        stem, ext = os.path.splitext(name)
        if ext in (".jpg", ".png", ".pdf", ".zip", ".mp4"):
            with open(os.path.join(vdir, f"{stem}_cut{ext}"), "wb") as f:
                f.write(data[: len(data) * 2 // 3])
    verdicts = {n: verify.check_file(os.path.join(vdir, n)) for n in sorted(os.listdir(vdir))}
    whole = [n for n in verdicts if "_cut" not in n and not n.endswith(".txt")]
    cut = [n for n in verdicts if "_cut" in n]
    check("verify: complete pictures, PDF, zip and video pass", all(verdicts[n] == "good" for n in whole),
          str({n: verdicts[n] for n in whole}))
    check("verify: every truncated file is caught", all(verdicts[n] == "damaged" for n in cut),
          str({n: verdicts[n] for n in cut}))
    check("verify: plain text is reported as not checkable", verdicts["letter.txt"] == "unchecked")
    r = verify.check_tree(vdir, move_damaged=True)
    moved = os.listdir(os.path.join(vdir, verify.DAMAGED_DIR))
    check("verify: damaged files are moved aside, good ones stay", sorted(moved) == sorted(cut)
          and all(os.path.exists(os.path.join(vdir, n)) for n in whole), f"{r['good']} good, {r['damaged']} damaged")

    # ---- counterfeit detection -----------------------------------------------------------------
    src = RawSource(img["healthy"])
    check("capacity: a genuine drive is not accused", not capacity.alias_check(src)["fake"])

    class Wrapping:
        size, sector = 1024 * MiB, 512

        def read_at(self, off, n):
            return src.read_at(off % (64 * MiB), n)

    a = capacity.alias_check(Wrapping())
    check("capacity: wrap-around counterfeit spotted read-only", a["fake"] and a["real_size"] == 64 * MiB, str(a))
    for mode in ("wrap", "drop"):
        r = capacity.marker_test(FakeStick(64 * 1024 * MiB, 8 * 1024 * MiB, mode))
        check(f"capacity: write test exposes a 64 GB stick that is really 8 GB ({mode})",
              r["ok"] is False and 7 * 1024 * MiB < r["real_size"] <= 8 * 1024 * MiB,
              f"real ~{r['real_size'] / 1024 / MiB:.2f} GB, {r['failed']} of {r['tested']} marks failed")
    r = capacity.marker_test(FakeStick(64 * 1024 * MiB, 64 * 1024 * MiB, "drop"))
    check("capacity: write test passes a genuine drive", r["ok"] is True and r["real_size"] == 64 * 1024 * MiB)
    src.close()

    # ---- partition map repair ------------------------------------------------------------------
    broken = os.path.join(work, "partfix.img")
    shutil.copyfile(img["nombr"], broken)
    plan = partfix.find(broken, os.path.getsize(broken))
    parts = plan["parts"]
    check("partition repair: lost file system found with its size", not plan["reason"] and len(parts) == 1
          and (parts[0].start, parts[0].sectors, parts[0].fstype) == (2048, 262144, "FAT32"),
          plan["reason"] or parts[0].describe())
    backup = os.path.join(work, "partfix-backup.bin")
    r = partfix.apply(broken, parts, backup)
    with open(broken, "rb") as f, open(img["healthy"], "rb") as g:
        fixed, good = f.read(512), g.read(512)
        rest_same = f.read() == g.read()
    check("partition repair: new map matches the original, nothing else touched",
          r["ok"] and fixed[446:462] == good[446:462] and fixed[510:] == b"\x55\xaa" and rest_same)
    d = diagnose.diagnose(image_as_disk(broken))
    check("partition repair: drive diagnoses as healthy afterwards", [f.key for f in d.findings] == ["healthy"],
          str([f.key for f in d.findings]))
    partfix.undo(broken, backup)
    with open(broken, "rb") as f, open(img["nombr"], "rb") as g:
        check("partition repair: undo restores the previous state exactly", f.read() == g.read())
    plan = partfix.find(img["wiped"], os.path.getsize(img["wiped"]))
    check("partition repair: refuses when nothing trustworthy is found", bool(plan["reason"]) and not plan["parts"])

    # ---- space-saving copies -------------------------------------------------------------------
    src = RawSource(img["healthy"])
    with open(img["healthy"], "rb") as f:
        original = f.read()
    for compress in (False, True):
        out = os.path.join(work, "copy", f"sparse_{compress}.img")
        r = imaging.Imager(src, out, compress=compress).run()
        with open(out, "rb") as f:
            same = f.read() == original
        check(f"imaging: empty areas take no room (compress={compress}) and the copy is exact",
              same and r["on_disk"] < src.size // 4 and size_on_disk(out) == r["on_disk"],
              f"{r['on_disk'] / MiB:.1f} MB on disk for a {src.size / MiB:.0f} MB drive")
    src.close()

    # ---- picking individual files ----------------------------------------------------------------
    fs = fsrecover.find_filesystems(img["healthy"], os.path.getsize(img["healthy"]))[0]
    files = fsrecover.list_files(img["healthy"], fs)
    chosen = [f for f in files if f["path"].endswith((".jpg", ".txt"))]
    out = os.path.join(work, "picked")
    r = fsrecover.recover_files(img["healthy"], fs, chosen, out, deleted=False)
    got = tree_hashes(out)
    want = {k.lstrip("/"): sha(v) for k, v in info["keep"].items() if k.endswith((".jpg", ".txt"))}
    check("picker: only the chosen files are recovered, intact, in their folders", got == want, f"{r['files']} files")
    thumb = os.path.join(work, "preview.jpg")
    n = fsrecover.extract(img["healthy"], fs, 512, {**chosen[0], "deleted": False}, thumb)
    check("picker: a single file can be pulled out for preview", n == chosen[0]["size"] and verify.check_file(thumb) == "good")

    # ---- saved session and report ------------------------------------------------------------------
    os.environ["LOCALAPPDATA"] = os.path.join(work, "appdata")
    disk = image_as_disk(img["bootsector"])
    dest = os.path.join(work, "session")
    os.makedirs(os.path.join(dest, "3 - Files rebuilt from index"))
    session = types.SimpleNamespace(
        disk=disk, diag=diagnose.diagnose(disk), dest=dest, image="", intent="broken", formatted_letter="",
        results={"scan": {"summary": "Rebuilt 7 files.", "files": 7, "outdir": os.path.join(dest, "3 - Files rebuilt from index"),
                          "errors": [("a", "b")], "quality": "Quality check: 6 open correctly."},
                 "gone": {"summary": "x", "outdir": os.path.join(dest, "missing")}})
    store.save(session)
    back = store.load_last()
    check("session: saved and loaded again, dropping results whose folder vanished",
          back is not None and back["dest"] == dest and list(back["results"]) == ["scan"]
          and back["disk"]["image_path"] == disk.image_path, str(back and list(back["results"])))
    store.forget()
    check("session: forgotten on request", store.load_last() is None)
    path = report.save(session, dest)
    text = open(path, encoding="utf-8").read()
    check("report: written with diagnosis, steps and prevention tips",
          all(s in text for s in ("Recovery report", "What was wrong", "Rebuilt 7 files.", "How to avoid this next time",
                                  "Quality check")), f"{len(text):,} characters")


def main(work):
    shutil.rmtree(work, ignore_errors=True)
    info = make_test_image.build(os.path.join(work, "img"))
    img = info["images"]
    keep = {k.lstrip("/"): sha(v) for k, v in info["keep"].items()}
    deleted = {k.lstrip("/"): sha(v) for k, v in info["deleted"].items()}
    everything = {**keep, **deleted}

    # ---- diagnosis -------------------------------------------------------------------------
    for name, expect_key, expect_rec in [("healthy", None, None), ("bootsector", "raw_fs", "scan"),
                                         ("nombr", "no_partition", "scan"), ("wiped", "no_partition", "scan")]:
        d = diagnose.diagnose(image_as_disk(img[name]))
        keys = [f.key for f in d.findings]
        if expect_key:
            check(f"diagnose {name}: finds {expect_key}", expect_key in keys, str(keys))
            check(f"diagnose {name}: recommends {expect_rec}", d.recommended == expect_rec, d.recommended)
        else:
            check("diagnose healthy: no damage reported", keys == ["healthy"], str(keys))
        check(f"diagnose {name}: not flagged as physical", not d.physical)

    # ---- file system recovery ----------------------------------------------------------------
    for name in ("healthy", "bootsector", "nombr"):
        size = os.path.getsize(img[name])
        found = fsrecover.find_filesystems(img[name], size)
        check(f"scan {name}: file system located", len(found) == 1 and found[0].offset == 2048,
              str([(f.offset, f.fstype, f.note) for f in found]))
        if not found:
            continue
        files = fsrecover.list_files(img[name], found[0])
        gone = fsrecover.list_files(img[name], found[0], mode="deleted")
        lost = fsrecover.list_files(img[name], found[0], mode="lost")
        check(f"scan {name}: lost-folder search runs", lost == [], str(lost))
        check(f"scan {name}: lists 7 files + 2 deleted", (len(files), len(gone)) == (7, 2), f"{len(files)} + {len(gone)}")
        out = os.path.join(work, "rec_" + name)
        r = fsrecover.recover(img[name], found[0], out, expected=len(files))
        got = tree_hashes(out)
        check(f"scan {name}: the 7 existing files recovered intact with names, and only those",
              got == keep, f"{r['files']} files")
        r = fsrecover.recover_deleted(img[name], found[0], gone, os.path.join(work, "del_" + name))
        got = tree_hashes(os.path.join(work, "del_" + name))
        check(f"scan {name}: both deleted files recovered intact with names", got == deleted, f"{r['files']} files")
    found = fsrecover.find_filesystems(img["wiped"], os.path.getsize(img["wiped"]))
    check("scan wiped: correctly reports nothing readable", found == [], str(found))

    # ---- deep scan ---------------------------------------------------------------------------
    out = os.path.join(work, "deep")
    seen = []
    r = carve.deep_scan(img["wiped"], os.path.getsize(img["wiped"]), out, progress=seen.append)
    got = set(tree_hashes(out).values())
    wanted = {p: h for p, h in everything.items() if p.rsplit(".", 1)[-1] in ("jpg", "png", "pdf", "zip")}
    hit = [p for p, h in wanted.items() if h in got]
    check("deep scan wiped: finished normally", r["finished"], str(r["by_type"]))
    check("deep scan wiped: pictures, PDFs and zip recovered bit-for-bit", len(hit) >= len(wanted) - 1,
          f"{len(hit)}/{len(wanted)} exact; missed {sorted(set(wanted) - set(hit))}")
    check("deep scan: sorted into type folders", os.path.isdir(os.path.join(out, "Pictures")), str(os.listdir(out)))

    # ---- imaging with bad sectors --------------------------------------------------------------
    src = RawSource(img["healthy"])
    bad = [(5 * 1024 * 1024 + 512 * 3, 5 * 1024 * 1024 + 512 * 5), (40 * 1024 * 1024, 40 * 1024 * 1024 + 4096)]
    image = os.path.join(work, "copy", "drive.img")
    r = imaging.Imager(FaultySource(src, bad), image, retries=1).run()
    bad_bytes = sum(e - s for s, e in bad)
    check("imaging: only the bad sectors are lost", r["bad"] == bad_bytes and r["good"] == src.size - bad_bytes,
          f"bad={r['bad']} expected={bad_bytes} regions={r['bad_regions']}")
    with open(img["healthy"], "rb") as f:
        original = bytearray(f.read())
    for s, e in bad:
        original[s:e] = bytes(e - s)
    with open(image, "rb") as f:
        check("imaging: copy is identical outside bad sectors (zero-filled inside)", f.read() == bytes(original))
    check("imaging: map file written", os.path.exists(image + ".map"))

    # cancel + resume
    image2 = os.path.join(work, "copy", "resume.img")
    cancel = threading.Event()

    class StopsPartWay(FaultySource):
        def read_at(self, off, n):
            if off > 30 * 1024 * 1024:
                cancel.set()
            return self.inner.read_at(off, n)

    r1 = imaging.Imager(StopsPartWay(src, []), image2, cancel=cancel).run()
    r2 = imaging.Imager(src, image2).run()
    with open(image2, "rb") as f, open(img["healthy"], "rb") as g:
        same = f.read() == g.read()
    check("imaging: stop and resume gives a perfect copy", r1["cancelled"] and not r1["complete"]
          and r2["resumed"] and r2["complete"] and same, f"first pass good={r1['good']}")
    src.close()

    # the image made from a faulty drive is still recoverable
    found = fsrecover.find_filesystems(image, os.path.getsize(image))
    check("recovery works from the rescued image", len(found) == 1)

    # ---- plain copy ----------------------------------------------------------------------------
    r = filecopy.copy_tree(os.path.join(work, "rec_healthy"), os.path.join(work, "copied"))
    check("file copy: tree copied", tree_hashes(os.path.join(work, "copied")) == tree_hashes(os.path.join(work, "rec_healthy"))
          and not r["errors"], f"{r['files']}/{r['total_files']}")

    more(work, info, img)
    print()
    print("ALL PASSED" if not FAILS else f"{len(FAILS)} FAILED: {FAILS}")
    return 1 if FAILS else 0


if __name__ == "__main__":
    sys.exit(main(sys.argv[1]))
