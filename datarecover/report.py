"""Writes a one-page summary of a recovery: what was wrong, what was done, what came back."""
from __future__ import annotations

import html
import os
import time

from .util import APP_NAME, APP_VERSION, human

STEP_NAMES = {"copy": "Step 1 · Copied the files Windows could still see",
              "image": "Step 2 · Made a safe copy of the whole drive",
              "scan": "Step 3 · Rebuilt files from the drive's index",
              "deep": "Step 4 · Deep scan for files by their contents",
              "repair": "Step 5 · Repair of the drive itself",
              "hidden": "Hidden items copied to a safe folder",
              "format": "Erase and format",
              "capacity": "True-capacity test"}
COLOURS = {"ok": "#1A7F4B", "info": "#1F5FD1", "warn": "#A85F00", "bad": "#C0392B"}

CSS = """
body{font-family:'Segoe UI',Arial,sans-serif;color:#1B2433;max-width:820px;margin:32px auto;padding:0 24px;line-height:1.5}
h1{font-size:24px;margin:0 0 4px} h2{font-size:17px;margin:30px 0 10px;border-bottom:1px solid #E1E5EC;padding-bottom:6px}
.muted{color:#5E6B7D} .card{border:1px solid #E1E5EC;border-radius:10px;padding:14px 18px;margin:10px 0}
.card h3{margin:0 0 6px;font-size:15px} .label{font-size:11px;font-weight:600;color:#5E6B7D;letter-spacing:.04em;margin-top:8px}
table{border-collapse:collapse;width:100%} td{padding:5px 10px 5px 0;vertical-align:top} td:first-child{color:#5E6B7D;white-space:nowrap;width:1%}
.verdict{border-radius:10px;padding:14px 18px;margin:12px 0;color:#fff} .path{font-family:Consolas,monospace;font-size:13px;word-break:break-all}
ul{margin:6px 0;padding-left:22px} @media print{body{margin:0}}
"""


def _e(text) -> str:
    return html.escape(str(text or ""))


def build(session) -> str:
    disk, d = session.disk, session.diag
    out = [f"<!doctype html><html><head><meta charset='utf-8'><title>{APP_NAME} recovery report</title>"
           f"<style>{CSS}</style></head><body>",
           f"<h1>Recovery report</h1><div class='muted'>{time.strftime('%d %B %Y, %H:%M')} · "
           f"{APP_NAME} {APP_VERSION}</div>"]

    out.append("<h2>The drive</h2><table>")
    rows = [("Name", disk.title), ("Size", human(disk.size) if disk.size else "none reported"),
            ("Connection", "Disk image file" if disk.is_image else disk.bus),
            ("Serial number", disk.serial), ("Partition style", disk.style)]
    if disk.volumes:
        rows.append(("Volumes", "; ".join(f"{(v.letter + ':') if v.letter else 'no letter'} "
                                          f"{v.fs or 'unreadable'} {human(v.size)}" for v in disk.volumes)))
    out += [f"<tr><td>{_e(k)}</td><td>{_e(v)}</td></tr>" for k, v in rows if v]
    out.append("</table>")

    if d:
        kind = "bad" if (d.fatal or d.physical) else ("ok" if d.has("healthy") else "warn")
        out.append(f"<h2>What was wrong</h2><div class='verdict' style='background:{COLOURS[kind]}'>"
                   f"<b>{_e(d.headline)}</b><br>{_e(d.advice)}</div>")
        for f in d.findings:
            out.append(f"<div class='card'><h3 style='color:{COLOURS.get(f.severity, '#1B2433')}'>{_e(f.title)}</h3>"
                       f"<div class='label'>WHAT THIS MEANS</div>{_e(f.what).replace(chr(10), '<br>')}"
                       + (f"<div class='label'>HOW IT USUALLY HAPPENS</div>{_e(f.cause)}" if f.cause else "")
                       + "</div>")
        if d.limited:
            out.append("<p class='muted'>The health record and reading test were skipped because the program "
                       "was not running as administrator.</p>")

    items = (getattr(d, "hidden_files", None) or {}).get("items", [])
    parts = getattr(d, "hidden_parts", None) or []
    if parts or items:
        out.append("<h2>Hidden items found</h2>")
        for p in parts:
            out.append(f"<div class='card'><h3>{_e(p.title)}</h3><div class='label'>WHERE IT IS</div>"
                       f"{_e(p.where(disk.sector))}<div class='label'>WHY IT IS NOT VISIBLE</div>{_e(p.why)}</div>")
        if items:
            out.append(f"<div class='card'><h3>{len(items):,} hidden files and folders</h3><ul>")
            out += [f"<li><span class='path'>{_e(i.path)}</span> – {_e(i.note)}"
                    + (f" ({i.files:,} files, {human(i.size)})" if i.is_dir else "") + "</li>" for i in items[:60]]
            if len(items) > 60:
                out.append(f"<li class='muted'>… and {len(items) - 60:,} more.</li>")
            out.append("</ul></div>")

    out.append("<h2>What was done</h2>")
    if not session.results:
        out.append("<p class='muted'>No recovery steps were run.</p>")
    for key in ("copy", "image", "scan", "deep", "hidden", "repair", "capacity", "format"):
        r = session.results.get(key)
        if not r:
            continue
        out.append(f"<div class='card'><h3>{_e(STEP_NAMES.get(key, key))}</h3>{_e(r.get('summary'))}")
        if r.get("quality"):
            out.append(f"<br>{_e(r['quality'])}")
        if r.get("outdir"):
            out.append(f"<div class='label'>SAVED IN</div><div class='path'>{_e(r['outdir'])}</div>")
        errors = r.get("errors") or []
        if errors:
            out.append(f"<div class='label'>COULD NOT BE READ ({len(errors)}{'+' if len(errors) >= 100 else ''})</div><ul>")
            out += [f"<li class='path'>{_e(e[0] if isinstance(e, (list, tuple)) else e)}</li>" for e in errors[:25]]
            if len(errors) > 25:
                out.append("<li class='muted'>… and more; the full list is in the recovery folder.</li>")
            out.append("</ul>")
        out.append("</div>")

    if d:
        tips, seen = [], set()
        for f in d.findings:
            for s in filter(None, (t.strip() for t in f.prevent.split(". "))):
                s = s.rstrip(".") + "."
                if s not in seen:
                    seen.add(s)
                    tips.append(s)
        if tips:
            out.append("<h2>How to avoid this next time</h2><ul>")
            out += [f"<li>{_e(t)}</li>" for t in tips[:10]]
            out.append("</ul>")
    out.append("</body></html>")
    return "".join(out)


def save(session, folder: str) -> str:
    os.makedirs(folder, exist_ok=True)
    path = os.path.join(folder, f"{APP_NAME} report.html")
    with open(path, "w", encoding="utf-8") as f:
        f.write(build(session))
    return path
