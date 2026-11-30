"""Remembers a recovery in progress so it can be picked up again after the program is closed.

The record lives next to the recovered files (so it travels with them) and a small pointer to
the most recent one is kept in the user's local app-data folder.
"""
from __future__ import annotations

import json
import os
import time

from .util import data_dir

FILE = "_datarecover_session.json"


def _pointer() -> str:
    return os.path.join(data_dir(), "last_session.json")


def _plain(value, depth=0):
    """Reduce results to JSON-safe values, trimming long lists."""
    if isinstance(value, dict):
        return {str(k): _plain(v, depth + 1) for k, v in value.items()}
    if isinstance(value, (list, tuple)):
        return [_plain(v, depth + 1) for v in list(value)[:100]]
    if isinstance(value, (str, int, float, bool)) or value is None:
        return value
    return str(value)


def save(session) -> None:
    disk = session.disk
    if not disk or not session.dest or not (session.results or session.image):
        return
    data = {
        "saved_at": time.strftime("%Y-%m-%d %H:%M"),
        "dest": session.dest,
        "image": session.image,
        "intent": session.intent,
        "formatted_letter": session.formatted_letter,
        "results": _plain(session.results),
        "disk": {"title": disk.title, "name": disk.name, "serial": disk.serial, "size": disk.size,
                 "bus": disk.bus, "sector": disk.sector, "image_path": disk.image_path},
    }
    try:
        os.makedirs(session.dest, exist_ok=True)
        for path in (os.path.join(session.dest, FILE), _pointer()):
            tmp = path + ".tmp"
            with open(tmp, "w", encoding="utf-8") as f:
                json.dump(data, f, indent=1)
            os.replace(tmp, path)
    except OSError:
        pass


def load_last() -> dict | None:
    """The most recent unfinished recovery, if its folder still exists."""
    try:
        with open(_pointer(), encoding="utf-8") as f:
            pointer = json.load(f)
        with open(os.path.join(pointer["dest"], FILE), encoding="utf-8") as f:
            data = json.load(f)
    except (OSError, ValueError, KeyError):
        return None
    if not isinstance(data.get("results"), dict) or not isinstance(data.get("disk"), dict):
        return None
    if data.get("image") and not os.path.exists(data["image"]):
        data["image"] = ""
    for key, r in list(data["results"].items()):
        if isinstance(r, dict) and r.get("outdir") and not os.path.isdir(r["outdir"]):
            del data["results"][key]
    return data if (data["results"] or data["image"]) else None


def forget() -> None:
    try:
        os.remove(_pointer())
    except OSError:
        pass
