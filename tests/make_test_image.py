"""Builds small simulated disk images with deliberate damage, for testing.

Usage: python make_test_image.py <output_dir>

Creates:
  disk_healthy.img     MBR + one FAT32 partition, some files, some deleted
  disk_bootsector.img  same, primary FAT boot sector zeroed  (volume shows RAW)
  disk_nombr.img       same, partition table zeroed          (drive "not initialized")
  disk_wiped.img       boot sectors, FATs and root directory zeroed (only carving works)
"""
import io
import os
import random
import shutil
import struct
import sys
import warnings
import zipfile

warnings.filterwarnings("ignore")

from pyfatfs.PyFat import PyFat  # noqa: E402
from pyfatfs.PyFatFS import PyFatFS  # noqa: E402
from PySide6.QtGui import QColor, QGuiApplication, QImage, QPainter  # noqa: E402

SECTOR = 512
PART_START = 2048  # sectors
FS_SIZE = 128 * 1024 * 1024


def picture(fmt: str, seed: int, size=(640, 480)) -> bytes:
    from PySide6.QtCore import QBuffer, QIODevice
    rnd = random.Random(seed)
    img = QImage(size[0], size[1], QImage.Format_RGB32)
    img.fill(QColor(rnd.randrange(256), rnd.randrange(256), rnd.randrange(256)))
    p = QPainter(img)
    for _ in range(60):
        p.fillRect(rnd.randrange(size[0]), rnd.randrange(size[1]), rnd.randrange(200), rnd.randrange(200),
                   QColor(rnd.randrange(256), rnd.randrange(256), rnd.randrange(256)))
    p.end()
    buf = QBuffer()
    buf.open(QIODevice.WriteOnly)
    img.save(buf, fmt)
    return bytes(buf.data())


def pdf(text: str) -> bytes:
    objs = [
        b"<< /Type /Catalog /Pages 2 0 R >>",
        b"<< /Type /Pages /Kids [3 0 R] /Count 1 >>",
        b"<< /Type /Page /Parent 2 0 R /MediaBox [0 0 612 792] /Contents 4 0 R "
        b"/Resources << /Font << /F1 5 0 R >> >> >>",
        None,
        b"<< /Type /Font /Subtype /Type1 /BaseFont /Helvetica >>",
    ]
    stream = ("BT /F1 18 Tf 72 720 Td (%s) Tj ET" % text).encode()
    objs[3] = b"<< /Length %d >>\nstream\n" % len(stream) + stream + b"\nendstream"
    out = io.BytesIO()
    out.write(b"%PDF-1.4\n")
    offsets = []
    for i, o in enumerate(objs, 1):
        offsets.append(out.tell())
        out.write(b"%d 0 obj\n" % i + o + b"\nendobj\n")
    xref = out.tell()
    out.write(b"xref\n0 %d\n0000000000 65535 f \n" % (len(objs) + 1))
    for off in offsets:
        out.write(b"%010d 00000 n \n" % off)
    out.write(b"trailer\n<< /Size %d /Root 1 0 R >>\nstartxref\n%d\n%%%%EOF\n" % (len(objs) + 1, xref))
    return out.getvalue()


def zipped(seed: int) -> bytes:
    rnd = random.Random(seed)
    out = io.BytesIO()
    with zipfile.ZipFile(out, "w", zipfile.ZIP_DEFLATED) as z:
        for i in range(4):
            z.writestr(f"notes_{i}.txt", " ".join(str(rnd.random()) for _ in range(2000)))
    return out.getvalue()


def build(outdir: str) -> dict:
    os.makedirs(outdir, exist_ok=True)
    _app = QGuiApplication.instance() or QGuiApplication(["-platform", "offscreen"])
    fs_img = os.path.join(outdir, "_fs.img")
    if os.path.exists(fs_img):
        os.remove(fs_img)
    with open(fs_img, "wb") as f:
        f.truncate(FS_SIZE)
    pf = PyFat()
    pf.mkfs(fs_img, PyFat.FAT_TYPE_FAT32, size=FS_SIZE, label="TESTDRIVE")
    pf.close()

    keep = {
        "/Photos/holiday1.jpg": picture("JPG", 1),
        "/Photos/holiday2.jpg": picture("JPG", 2, (1024, 768)),
        "/Photos/diagram.png": picture("PNG", 3),
        "/Documents/report.pdf": pdf("Quarterly report - keep me"),
        "/Documents/letter.txt": ("Dear reader,\r\n" + "This file should survive. " * 400).encode(),
        "/Documents/Archive/backup.zip": zipped(4),
        "/readme.txt": b"Top level file on the test drive.\r\n",
    }
    deleted = {
        "/Photos/deleted_photo.jpg": picture("JPG", 5, (800, 600)),
        "/Documents/deleted_notes.pdf": pdf("These notes were deleted"),
    }
    fs = PyFatFS(fs_img)
    for path, data in {**keep, **deleted}.items():
        fs.makedirs(os.path.dirname(path), recreate=True)
        fs.writebytes(path, data)
    fs.close()

    with open(fs_img, "rb") as f:
        fsdata = bytearray(f.read())
    os.remove(fs_img)
    # Delete the way Windows does: mark directory entries 0xE5 and free the FAT chain,
    # leaving the file contents in place.
    reserved, nfats = struct.unpack_from("<H", fsdata, 14)[0], fsdata[16]
    spf = struct.unpack_from("<I", fsdata, 36)[0]
    data_start = (reserved + nfats * spf) * SECTOR
    for data in deleted.values():
        pos = data_start
        while pos < len(fsdata):
            e = fsdata[pos:pos + 32]
            if e[11] not in (0x0F, 0x08) and e[0] not in (0, 0xE5) and \
                    struct.unpack_from("<I", e, 28)[0] == len(data):
                break
            pos += 32
        else:
            raise RuntimeError("directory entry not found")
        cluster = (struct.unpack_from("<H", fsdata, pos + 20)[0] << 16) | struct.unpack_from("<H", fsdata, pos + 26)[0]
        fsdata[pos] = 0xE5
        q = pos - 32
        while fsdata[q + 11] == 0x0F:
            fsdata[q] = 0xE5
            q -= 32
        while 2 <= cluster < 0x0FFFFFF8:
            nxt = struct.unpack_from("<I", fsdata, reserved * SECTOR + cluster * 4)[0] & 0x0FFFFFFF
            for n in range(nfats):
                struct.pack_into("<I", fsdata, (reserved + n * spf) * SECTOR + cluster * 4, 0)
            cluster = nxt
    # tell the file system where it lives on the disk (hidden sectors), in both boot sector copies
    for bs in (0, 6 * SECTOR):
        struct.pack_into("<I", fsdata, bs + 0x1C, PART_START)

    mbr = bytearray(SECTOR)
    entry = struct.pack("<B3sB3sII", 0x00, b"\xfe\xff\xff", 0x0C, b"\xfe\xff\xff", PART_START, len(fsdata) // SECTOR)
    mbr[446:462] = entry
    mbr[440:444] = struct.pack("<I", 0x1234ABCD)
    mbr[510:512] = b"\x55\xaa"
    gap = bytes(PART_START * SECTOR - SECTOR)
    part_off = PART_START * SECTOR

    def write(name, mutate=None):
        disk = bytearray(mbr) + gap + fsdata
        if mutate:
            mutate(disk)
        p = os.path.join(outdir, name)
        with open(p, "wb") as f:
            f.write(disk)
        return p

    def kill_boot(d):
        d[part_off:part_off + SECTOR] = bytes(SECTOR)

    def kill_mbr(d):
        d[0:SECTOR] = bytes(SECTOR)

    def wipe(d):
        reserved, nfats = struct.unpack_from("<H", fsdata, 14)[0], fsdata[16]
        spf = struct.unpack_from("<I", fsdata, 36)[0]
        spc = fsdata[13]
        meta = (reserved + nfats * spf + spc * 4) * SECTOR
        d[part_off:part_off + meta] = bytes(meta)
        d[0:SECTOR] = bytes(SECTOR)

    # A drive with things Windows would not show: a partition flagged hidden, a file system that
    # is missing from the partition map, and unassigned space at the end.
    small = 32 * 1024 * 1024

    def small_fs(label: str, files: dict) -> bytes:
        tmp = os.path.join(outdir, "_small.img")
        with open(tmp, "wb") as f:
            f.truncate(small)
        maker = PyFat()
        maker.mkfs(tmp, PyFat.FAT_TYPE_FAT16, size=small, label=label)
        maker.close()
        vol = PyFatFS(tmp)
        for path, data in files.items():
            vol.makedirs(os.path.dirname(path), recreate=True)
            vol.writebytes(path, data)
        vol.close()
        with open(tmp, "rb") as f:
            data = f.read()
        os.remove(tmp)
        return data

    secret = {"/Private/secret_plan.txt": b"Stored in the hidden partition.\r\n" * 50,
              "/Private/hidden_photo.jpg": picture("JPG", 7)}
    lost = {"/Old/forgotten.txt": b"From a partition that is no longer in the map.\r\n" * 50,
            "/Old/old_photo.png": picture("PNG", 8, (320, 240))}
    p1 = len(fsdata) // SECTOR
    hid_start = PART_START + p1
    lost_start = hid_start + small // SECTOR + 4 * 2048           # 4 MiB of nothing, then the lost file system
    hmbr = bytearray(mbr)
    hmbr[462:478] = struct.pack("<B3sB3sII", 0x00, b"\xfe\xff\xff", 0x16, b"\xfe\xff\xff", hid_start, small // SECTOR)
    hidden_disk = bytes(hmbr) + gap + bytes(fsdata) + small_fs("SECRET", secret) + bytes(4 * 1024 * 1024) + \
        small_fs("OLDPART", lost) + bytes(24 * 1024 * 1024)
    hidden_path = os.path.join(outdir, "disk_hidden.img")
    with open(hidden_path, "wb") as f:
        f.write(hidden_disk)

    paths = {
        "hidden": hidden_path,
        "healthy": write("disk_healthy.img"),
        "bootsector": write("disk_bootsector.img", kill_boot),
        "nombr": write("disk_nombr.img", kill_mbr),
        "wiped": write("disk_wiped.img", wipe),
    }
    return {"images": paths, "keep": keep, "deleted": deleted, "secret": secret, "lost": lost,
            "hidden_start": hid_start, "lost_start": lost_start}


if __name__ == "__main__":
    out = sys.argv[1] if len(sys.argv) > 1 else "."
    info = build(out)
    for k, v in info["images"].items():
        print(k, v, os.path.getsize(v))
