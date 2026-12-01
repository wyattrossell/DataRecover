"""Checks GitHub for a newer release of the program, and fetches its installer.

What is sent: one ordinary web request for the public list of releases. No information about
the user, the computer or its drives is included. The check can be switched off.

Only downloads from this project's own release pages over HTTPS are accepted, and a
downloaded installer is compared against the size and SHA-256 fingerprint GitHub publishes
for it before it is ever run.
"""
from __future__ import annotations

import hashlib
import json
import os
import re
import tempfile
import threading
import urllib.error
import urllib.request

from .util import APP_NAME, APP_VERSION, data_dir

REPO = "wyattrossell/DataRecover"
API = f"https://api.github.com/repos/{REPO}/releases/latest"
PAGE = f"https://github.com/{REPO}/releases/latest"
PAGE_PREFIX = f"https://github.com/{REPO}/"
ASSET_PREFIX = f"https://github.com/{REPO}/releases/download/"
AGENT = f"{APP_NAME}-UpdateCheck"
INSTALLER = re.compile(r"setup.*\.exe$", re.IGNORECASE)


def parse_version(text: str) -> tuple[int, ...]:
    """'v1.3', '1.3.0' and 'DataRecover 1.3' all become (1, 3). () if there is no number."""
    m = re.search(r"\d+(?:\.\d+)*", text or "")
    if not m:
        return ()
    parts = [int(x) for x in m.group(0).split(".")]
    while len(parts) > 1 and parts[-1] == 0:
        parts.pop()
    return tuple(parts)


def _settings_path() -> str:
    return os.path.join(data_dir(), "settings.json")


def _settings() -> dict:
    try:
        with open(_settings_path(), encoding="utf-8") as f:
            data = json.load(f)
        return data if isinstance(data, dict) else {}
    except (OSError, ValueError):
        return {}


def auto_enabled() -> bool:
    return _settings().get("check_updates", True) is not False


def set_auto(on: bool) -> None:
    data = _settings()
    data["check_updates"] = bool(on)
    try:
        with open(_settings_path(), "w", encoding="utf-8") as f:
            json.dump(data, f)
    except OSError:
        pass


def check(current: str = APP_VERSION, timeout: float = 8.0) -> dict:
    """Ask GitHub for the latest release.

    Returns {'ok', 'newer', 'current', 'version', 'notes', 'page', 'asset_url', 'asset_name',
    'asset_size', 'sha256', 'error'}. ok=False means the check itself could not be made
    (no internet, GitHub unreachable); that is never treated as "an update exists".
    """
    out = {"ok": False, "newer": False, "current": current, "version": "", "notes": "", "page": PAGE,
           "asset_url": "", "asset_name": "", "asset_size": 0, "sha256": "", "error": ""}
    req = urllib.request.Request(API, headers={"User-Agent": AGENT, "Accept": "application/vnd.github+json"})
    try:
        with urllib.request.urlopen(req, timeout=timeout) as r:
            data = json.loads(r.read(2 * 1024 * 1024).decode("utf-8", "replace"))
    except urllib.error.HTTPError as e:
        if e.code == 404:                 # nothing has been published yet
            out["ok"] = True
        else:
            out["error"] = f"GitHub answered with error {e.code}."
        return out
    except (OSError, ValueError) as e:
        out["error"] = str(getattr(e, "reason", e)) or "No connection."
        return out
    if not isinstance(data, dict):
        out["error"] = "Unexpected answer from GitHub."
        return out
    out["ok"] = True
    tag = str(data.get("tag_name") or "")
    latest = parse_version(tag) or parse_version(str(data.get("name") or ""))
    shown = re.search(r"\d+(?:\.\d+)*", tag) or re.search(r"\d+(?:\.\d+)*", str(data.get("name") or ""))
    out["version"] = shown.group(0) if shown else ""
    out["notes"] = str(data.get("body") or "").strip()[:4000]
    page = str(data.get("html_url") or "")
    if page.startswith(PAGE_PREFIX):
        out["page"] = page
    out["newer"] = bool(latest) and latest > parse_version(current)
    for a in data.get("assets") or []:
        name, url = str(a.get("name") or ""), str(a.get("browser_download_url") or "")
        if INSTALLER.search(name) and url.startswith(ASSET_PREFIX) and a.get("state", "uploaded") == "uploaded":
            digest = str(a.get("digest") or "")
            out.update(asset_url=url, asset_name=os.path.basename(name), asset_size=int(a.get("size") or 0),
                       sha256=digest[7:].lower() if digest.startswith("sha256:") else "")
            break
    return out


def download(info: dict, cancel: threading.Event | None = None, progress=lambda info: None) -> dict:
    """Fetch the installer named in a check() result into a fresh temporary folder and verify it.
    Returns {'ok', 'path', 'verified', 'cancelled', 'error'}; the file is removed unless ok."""
    cancel = cancel or threading.Event()
    url = info.get("asset_url") or ""
    if not url.startswith(ASSET_PREFIX):
        return {"ok": False, "path": "", "verified": False, "cancelled": False, "error": "No installer is attached to this release."}
    folder = tempfile.mkdtemp(prefix="datarecover_update_")
    path = os.path.join(folder, info.get("asset_name") or "DataRecover-Setup.exe")
    want_size, want_hash = int(info.get("asset_size") or 0), info.get("sha256") or ""
    sha = hashlib.sha256()
    got = 0
    error = ""
    try:
        req = urllib.request.Request(url, headers={"User-Agent": AGENT})
        with urllib.request.urlopen(req, timeout=30) as r, open(path, "wb") as f:
            total = want_size or int(r.headers.get("Content-Length") or 0)
            while not cancel.is_set():
                chunk = r.read(256 * 1024)
                if not chunk:
                    break
                f.write(chunk)
                sha.update(chunk)
                got += len(chunk)
                progress({"phase": "Downloading the update", "bytes": got, "total_bytes": total,
                          "fraction": got / total if total else None})
    except (OSError, ValueError) as e:
        error = str(getattr(e, "reason", e)) or "The download failed."
    if not error and not cancel.is_set():
        if want_size and got != want_size:
            error = "The download is incomplete."
        elif want_hash and sha.hexdigest() != want_hash:
            error = "The downloaded file does not match the one published, so it was thrown away."
    if error or cancel.is_set():
        try:
            os.remove(path)
            os.rmdir(folder)
        except OSError:
            pass
        return {"ok": False, "path": "", "verified": False, "cancelled": cancel.is_set(), "error": error}
    return {"ok": True, "path": path, "verified": bool(want_hash), "cancelled": False, "error": ""}
