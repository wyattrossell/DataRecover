"""Detects counterfeit drives that claim more storage than they really have.

A fake "128 GB" stick may hold 8 GB. Everything written past the real limit is silently lost or
lands on top of older data, which looks exactly like random file corruption.

alias_check   read-only, used during diagnosis. Catches the common "wrap-around" fakes.
marker_test   WRITES to the drive, so it is only offered when the drive is about to be erased
              anyway. Catches every kind of fake and estimates the real size.
"""
from __future__ import annotations

import hashlib
import math
import os
import struct
import threading

MiB = 1024 * 1024
BLOCK = 4096


def _boring(buf: bytes) -> bool:
    return len(set(buf)) < 8        # blank or near-blank blocks prove nothing when they match


def alias_check(src) -> dict:
    """Does the start of the drive reappear further along? On a genuine drive it never does."""
    result = {"fake": False, "real_size": 0, "conclusive": False}
    size = src.size
    try:
        ref = src.read_at(0, BLOCK)
        ref2 = src.read_at(MiB, BLOCK) if size > 2 * MiB else b""
    except OSError:
        return result
    if _boring(ref):
        return result
    result["conclusive"] = True
    off = 64 * MiB
    while off + MiB + BLOCK <= size:
        try:
            if src.read_at(off, BLOCK) == ref:
                second = (not ref2) or _boring(ref2) or src.read_at(off + MiB, BLOCK) == ref2
                if second:
                    result.update(fake=True, real_size=off)
                    return result
        except OSError:
            pass
        off *= 2
    return result


def _marker(offset: int, nonce: bytes) -> bytes:
    out = b""
    seed = b"DataRecover capacity marker" + struct.pack("<Q", offset) + nonce
    while len(out) < BLOCK:
        seed = hashlib.sha256(seed).digest()
        out += seed
    return out[:BLOCK]


def _offsets(size: int) -> list[int]:
    last = (size - BLOCK) // BLOCK * BLOCK
    spots = {MiB, last}
    p = 16 * MiB
    while p < size:                         # fakes almost always stop at a power of two
        spots.update((p - BLOCK, p, p + 8 * MiB))
        p *= 2
    spots.update(last * i // 48 // BLOCK * BLOCK for i in range(1, 48))
    return sorted(o for o in spots if MiB <= o <= last)


def marker_test(dev, cancel: threading.Event | None = None, progress=lambda info: None) -> dict:
    """Write a unique block at ~100 places across the whole drive, then read every one back.

    `dev` needs .size, .read_at(offset, n), .write_at(offset, data) and .flush().
    DESTROYS data at the tested spots: only for a drive that is being erased.
    """
    cancel = cancel or threading.Event()
    nonce = os.urandom(16)
    spots = _offsets(dev.size)
    written = []
    for i, off in enumerate(spots):
        if cancel.is_set():
            return {"ok": None, "cancelled": True}
        try:
            dev.write_at(off, _marker(off, nonce))
            written.append(off)
        except OSError:
            pass
        progress({"phase": "Checking the drive's true capacity (writing test marks)",
                  "fraction": 0.5 * (i + 1) / len(spots)})
    if not written:                         # Windows refused every write: that says nothing about the drive
        return {"ok": None, "cancelled": False, "error": "The drive could not be written to for the test."}
    dev.flush()
    bad = [o for o in spots if o not in written]
    expected = {_marker(o, nonce): o for o in written}
    wraps = 0                               # distance between a spot and the spot whose mark it shows
    for i, off in enumerate(written):
        if cancel.is_set():
            return {"ok": None, "cancelled": True}
        try:
            got = dev.read_at(off, BLOCK)
            if got != _marker(off, nonce):
                bad.append(off)
                other = expected.get(got)
                if other is not None:       # storage wraps round: both spots are the same physical place
                    wraps = math.gcd(wraps, abs(other - off))
        except OSError:
            bad.append(off)
        progress({"phase": "Checking the drive's true capacity (reading the marks back)",
                  "fraction": 0.5 + 0.5 * (i + 1) / len(written)})
    for off in written:                     # leave no stray marks behind
        try:
            dev.write_at(off, bytes(BLOCK))
        except OSError:
            pass
    dev.flush()
    bad.sort()
    good_below = [o for o in written if not bad or o < bad[0]]
    if not bad:
        real = dev.size
    elif wraps:
        real = wraps
    else:
        real = (good_below[-1] + BLOCK) if good_below else 0
    return {"ok": not bad, "cancelled": False, "claimed": dev.size, "tested": len(spots), "failed": len(bad),
            "real_size": real}
