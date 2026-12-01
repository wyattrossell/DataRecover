"""Main window: a four-stage guided flow — choose, diagnose, recover, finish."""
from __future__ import annotations

import os
import string
import time

from PySide6.QtCore import QEvent, Qt, QTimer, QUrl
from PySide6.QtGui import QDesktopServices, QIcon
from PySide6.QtWidgets import (QApplication, QCheckBox, QDialog, QFileDialog, QHBoxLayout, QLabel, QMainWindow,
                               QPushButton, QScrollArea, QStackedWidget, QVBoxLayout, QWidget)

from . import (capacity, carve, devices, diagnose, filecopy, fsrecover, imaging, partfix, repair, report, store,
               update, verify)
from .devices import Disk
from .rawio import RawSource, RawTarget
from .ui_picker import FilePicker
from .ui_widgets import (GLYPH, STYLE, Card, EraseStepOne, EraseStepTwo, Message, TaskDialog, Worker, badge,
                         banner, chip, label, restyle)
from .util import (APP_NAME, APP_VERSION, base_dir, free_space, data_dir, human, is_admin, relaunch_as_admin, volume_features,
                   volume_filesystem)

GiB = 1024 ** 3


def clear_layout(layout):
    while layout.count():
        item = layout.takeAt(0)
        w = item.widget()
        if w:
            w.hide()
            w.deleteLater()
        elif item.layout():
            clear_layout(item.layout())


def open_folder(path: str):
    QDesktopServices.openUrl(QUrl.fromLocalFile(path))


def breakable(path: str) -> str:
    """Let a long path wrap at its backslashes instead of forcing the window wider."""
    return path.replace("\\", "\\​")


def link(text: str, fn) -> QPushButton:
    full = text
    if len(text) > 86:
        text = text[:40] + " … " + text[-42:]
    b = QPushButton(text)
    b.setToolTip(full)
    b.setObjectName("link")
    b.setCursor(Qt.PointingHandCursor)
    b.clicked.connect(lambda: fn())
    return b


class Session:
    def __init__(self):
        self.inv: devices.Inventory | None = None
        self.disk: Disk | None = None
        self.diag: diagnose.Diagnosis | None = None
        self.dest = ""
        self.image = ""               # rescued copy of the drive, once made
        self.results: dict[str, dict] = {}
        self.formatted_letter = ""
        self.intent = "broken"        # "broken": the drive will not open properly; "deleted": it works, files were deleted

    def reset_for(self, disk: Disk):
        self.disk, self.diag, self.image, self.results, self.formatted_letter = disk, None, "", {}, ""

    def source(self) -> tuple[str, int, int]:
        """What the scanning steps should read: the rescued copy if there is one, else the drive."""
        if self.image and os.path.exists(self.image):
            return self.image, os.path.getsize(self.image), self.disk.sector
        return self.disk.path, self.disk.size, self.disk.sector

    @property
    def on_copy(self) -> bool:
        return bool(self.image) or self.disk.is_image


class VScroll(QScrollArea):
    """A scroll area whose contents get the height their wrapped text really needs.

    Qt sizes a scroll area's contents from a minimum that ignores word-wrapping, so long pages
    get squashed into the window instead of scrolling. This keeps the minimum in step with the
    current width."""

    def setWidget(self, w):
        super().setWidget(w)
        w.installEventFilter(self)

    def sync(self):
        w = self.widget()
        if w is not None and w.layout() is not None:
            h = w.layout().totalHeightForWidth(self.viewport().width())
            if h > 0 and h != w.minimumHeight():
                w.setMinimumHeight(h)

    def resizeEvent(self, e):
        super().resizeEvent(e)
        self.sync()

    def eventFilter(self, obj, e):
        if obj is self.widget() and e.type() == QEvent.LayoutRequest:
            self.sync()
        return super().eventFilter(obj, e)


class Page(QWidget):
    title = ""
    lead = ""
    next_label = "Next"

    def __init__(self, win: "MainWindow"):
        super().__init__()
        self.win = win
        self.s = win.session
        outer = QVBoxLayout(self)
        outer.setContentsMargins(0, 0, 0, 0)
        scroll = VScroll()
        scroll.setWidgetResizable(True)
        scroll.setHorizontalScrollBarPolicy(Qt.ScrollBarAlwaysOff)
        inner = QWidget()
        inner.setObjectName("content")
        self.col = QVBoxLayout(inner)
        self.col.setContentsMargins(34, 6, 34, 20)
        self.col.setSpacing(12)
        scroll.setWidget(inner)
        outer.addWidget(scroll)

    def enter(self):
        pass

    def can_next(self) -> bool:
        return True


# =================================================================================================
class SelectPage(Page):
    title = "Which drive needs help?"
    lead = "Plug in the USB stick or external drive, then choose it below. Nothing is changed on any drive at this stage."

    def __init__(self, win):
        super().__init__(win)
        self.col.addWidget(banner(
            "warn", "Before you start: stop using the drive",
            "If Windows offers to “Format”, “Initialize” or “Scan and fix” the drive, choose Cancel. Do not save "
            "anything new onto it. Each of those can overwrite the files you are trying to get back."))
        row = QHBoxLayout()
        row.addWidget(label("Connected drives", "h2"), 1)
        self.refresh_btn = QPushButton("Refresh list")
        self.refresh_btn.clicked.connect(self.refresh)
        row.addWidget(self.refresh_btn)
        img = QPushButton("Open a disk image file…")
        img.clicked.connect(self.open_image)
        row.addWidget(img)
        self.col.addLayout(row)
        self.list = QVBoxLayout()
        self.list.setSpacing(10)
        self.col.addLayout(self.list)
        self.col.addWidget(label("What do you need?", "h2"))
        pick = QHBoxLayout()
        pick.setSpacing(10)
        self.intents: dict[str, Card] = {}
        for key, title, text in (
                ("broken", "The drive will not open, or files are missing or damaged",
                 "Full check of the drive, then recovery starting with the gentlest method."),
                ("deleted", "The drive works — I just need deleted files back",
                 "Also for a drive that was formatted by mistake. Goes straight to the search for deleted files.")):
            card = Card(margins=(16, 12, 16, 12), spacing=4)
            card.setCursor(Qt.PointingHandCursor)
            card.body.addWidget(label(title, "h2"))
            card.body.addWidget(label(text, "muted"))
            card.clicked.connect(lambda k=key: self.set_intent(k))
            pick.addWidget(card, 1)
            self.intents[key] = card
        self.col.addLayout(pick)
        self.set_intent(self.s.intent)
        self.col.addStretch()
        self.resume_offer = True
        self.cards: list[tuple[Card, Disk]] = []
        self.extra: list[Disk] = []
        self._bg = None
        self.loaded = False

    def enter(self):
        if not self.loaded:
            self.refresh()

    def set_intent(self, key: str):
        self.s.intent = key
        for k, card in self.intents.items():
            card.flag("selected", k == key)

    # ---- picking up an earlier recovery ----
    def _resume_card(self, last: dict):
        card = Card()
        card.flag("recommended", True)
        card.body.addWidget(label("Continue where you left off?", "h2"))
        done = " ".join(r.get("summary", "") for r in last["results"].values() if isinstance(r, dict))[:300]
        card.body.addWidget(label(
            f"A recovery of “{last['disk'].get('title', 'a drive')}” was in progress on {last.get('saved_at', 'an earlier day')}. "
            f"Files were being saved to {breakable(last['dest'])}." + (f" So far: {done}" if done else ""), "muted"))
        row = QHBoxLayout()
        go = QPushButton("Continue that recovery")
        go.setObjectName("primary")
        go.clicked.connect(lambda: self.resume(last))
        fresh = QPushButton("Start a new one")
        fresh.clicked.connect(self.dismiss_resume)
        row.addWidget(go)
        row.addWidget(fresh)
        row.addStretch()
        card.body.addLayout(row)
        return card

    def dismiss_resume(self):
        self.resume_offer = False
        store.forget()
        self.populate()

    def resume(self, last: dict):
        saved = last["disk"]
        disk = None
        if saved.get("image_path"):
            if os.path.exists(saved["image_path"]):
                disk = devices.image_as_disk(saved["image_path"])
        else:
            disk = next((d for d in self.s.inv.disks if not d.is_system and d.size == saved.get("size")
                         and d.serial == saved.get("serial") and d.name == saved.get("name")), None)
        note = ""
        if disk is None and last.get("image"):
            disk = devices.image_as_disk(last["image"])       # the drive is gone, but its safe copy is not
            disk.sector = saved.get("sector") or 512
            note = ("The drive itself is not connected, so the recovery will continue from the safe copy that "
                    "was made of it.")
        if disk is None:
            Message.ask(self, "info", "Plug the drive back in",
                        f"“{saved.get('title')}” is not connected at the moment. Plug it in, press “Refresh list”, "
                        "and choose Continue again.")
            return
        self.resume_offer = False
        if disk.is_image:
            self.extra = [disk]
        self.s.reset_for(disk)
        self.s.dest = last["dest"]
        self.s.intent = last.get("intent") or "broken"
        self.s.formatted_letter = last.get("formatted_letter") or ""
        self.s.results = {k: v for k, v in last["results"].items() if isinstance(v, dict)}
        if last.get("image") and not disk.is_image:
            self.s.image = last["image"]
        self.set_intent(self.s.intent)
        self.populate()
        if note:
            Message.ask(self, "info", "Continuing from the safe copy", note)
        self.win.go(1)

    def refresh(self):
        self.refresh_btn.setEnabled(False)
        clear_layout(self.list)
        self.cards = []
        self.list.addWidget(label("Looking for drives…", "muted"))
        self._bg = Worker(lambda cancel, progress, log: devices.scan())
        self._bg.finished_ok.connect(self._loaded)
        self._bg.failed.connect(lambda msg: self._loaded(devices.Inventory([], [], msg)))
        self._bg.start()

    def _loaded(self, inv: devices.Inventory):
        self.loaded = True
        self.s.inv = inv
        self.refresh_btn.setEnabled(True)
        self.populate()

    def populate(self):
        inv = self.s.inv
        clear_layout(self.list)
        self.cards = []
        last = store.load_last() if (self.resume_offer and not self.s.results) else None
        if last:
            self.list.addWidget(self._resume_card(last))
        if inv.error:
            self.list.addWidget(banner("bad", "Windows could not list the drives", inv.error))
        for p in inv.problem_devices:
            self.list.addWidget(banner(
                "warn", f"Windows reports a problem with a connected device: {p.get('Name') or 'Unknown device'}",
                f"Status “{p.get('Status')}” (code {p.get('Code')}). If this is your drive, Windows cannot talk to it "
                "at all. Try a different USB port directly on the computer (not a hub), a different cable, and a "
                "different computer before anything else."))
        shown = [d for d in inv.disks if not d.is_system] + self.extra
        if not shown:
            self.list.addWidget(banner(
                "info", "No external drives were found",
                "Check that the drive is plugged in firmly, try another USB port or cable, then press “Refresh "
                "list”. If the drive never appears here or in any other computer, its electronics have probably "
                "failed and it needs a professional recovery service."))
        for d in shown:
            card = Card()
            card.setCursor(Qt.PointingHandCursor)
            top = QHBoxLayout()
            top.setSpacing(10)
            top.addWidget(label(d.title, "h2"), 1)
            if d.no_media:
                top.addWidget(chip("No storage reported", "bad"))
            elif d.style == "RAW" or any(v.is_raw for v in d.volumes):
                top.addWidget(chip("Windows cannot read it", "bad"))
            elif d.read_only:
                top.addWidget(chip("Read-only", "warn"))
            if not d.external:
                top.addWidget(chip("Internal drive", "skip"))
            card.body.addLayout(top)
            card.body.addWidget(label(d.subtitle, "muted"))
            names = [f"{v.letter}: {v.label or 'no name'} ({v.fs or 'unreadable'})" for v in d.volumes if v.letter]
            if names:
                card.body.addWidget(label("   ·   ".join(names), "small"))
            card.clicked.connect(lambda d=d: self.select(d))
            self.list.addWidget(card)
            self.cards.append((card, d))
        if self.s.disk:
            for card, d in self.cards:
                if d.path == self.s.disk.path:
                    card.flag("selected", True)
        self.win.update_nav()

    def select(self, disk: Disk):
        if not self.s.disk or self.s.disk.path != disk.path:
            self.s.reset_for(disk)
        for card, d in self.cards:
            card.flag("selected", d is disk)
        self.win.update_nav()

    def open_image(self):
        path, _ = QFileDialog.getOpenFileName(self, "Open a disk image", "",
                                              "Disk images (*.img *.dd *.bin *.raw *.iso);;All files (*)")
        if path:
            disk = devices.image_as_disk(os.path.normpath(path))
            self.extra = [disk]
            self.populate()
            self.select(self.cards[-1][1])

    def can_next(self):
        return self.s.disk is not None


# =================================================================================================
class DiagnosePage(Page):
    title = "Checking the drive"
    lead = "These checks only read from the drive. They work out what has gone wrong before anything else is tried."
    next_label = "Continue to recovery"

    def __init__(self, win):
        super().__init__(win)
        self.checks = Card(spacing=6)
        self.col.addWidget(self.checks)
        self.results = QVBoxLayout()
        self.results.setSpacing(12)
        self.col.addLayout(self.results)
        self.col.addStretch()
        self.rows: dict[str, tuple[QLabel, QLabel]] = {}
        self.running = False
        self._bg = None
        self._for = None

    def enter(self):
        if self.s.diag is None or self._for != self.s.disk.path:
            self.start()

    def start(self):
        self._for = self.s.disk.path
        self.s.diag = None
        self.running = True
        clear_layout(self.checks.body)
        clear_layout(self.results)
        self.rows = {}
        self.checks.body.addWidget(label(f"Checking {self.s.disk.title}", "h2"))
        for key, text in diagnose.STEPS:
            row = QHBoxLayout()
            row.setSpacing(12)
            b = badge(GLYPH["wait"], "wait", 24)
            detail = label("", "small")
            detail.setAlignment(Qt.AlignRight | Qt.AlignVCenter)
            row.addWidget(b)
            row.addWidget(label(text), 2)
            row.addWidget(detail, 3)
            self.checks.body.addLayout(row)
            self.rows[key] = (b, detail)
        disk = self.s.disk

        def work(cancel, progress, log):
            return diagnose.diagnose(disk, cancel, lambda k, state, detail="": progress(
                {"key": k, "state": state, "detail": detail}))

        self._bg = Worker(work)
        self._bg.progress.connect(self._step)
        self._bg.finished_ok.connect(self._done)
        self._bg.failed.connect(self._failed)
        self._bg.start()
        self.win.update_nav()

    def _step(self, info):
        b, detail = self.rows[info["key"]]
        state = info["state"]
        from .ui_widgets import TINT
        bg, fg = TINT[state]
        b.setText(GLYPH[state])
        b.setStyleSheet(f"background:{bg}; color:{fg}; border-radius:12px; font-weight:700; font-size:10pt;")
        detail.setText(info["detail"] or ("Checking…" if state == "run" else ""))

    def _failed(self, msg):
        self.running = False
        self.results.addWidget(banner("bad", "The check could not be completed", msg))
        self.win.update_nav()

    def _done(self, d: diagnose.Diagnosis):
        self.running = False
        self.s.diag = d
        kind = "bad" if (d.fatal or d.physical) else ("ok" if d.has("healthy") else "warn")
        self.results.addWidget(banner(kind, d.headline, d.advice))
        if self.s.intent == "deleted" and not d.fatal:
            self.results.addWidget(banner(
                "info", "To get deleted files back",
                "Continue to recovery and use Step 3: it lists deleted files with their names so you can pick the "
                "ones you want. If the drive was formatted, or Step 3 does not find them, use the deep scan "
                "(Step 4). Until then, do not save anything new onto the drive."))
        if d.limited:
            self.results.addWidget(banner(
                "info", "Only the basic checks could run",
                "The health record and reading test need administrator rights. Use “Restart as administrator” "
                "in the left panel for a complete diagnosis."))
        for f in d.findings:
            card = Card()
            top = QHBoxLayout()
            top.setSpacing(12)
            top.addWidget(badge(GLYPH[f.severity], f.severity), 0, Qt.AlignTop)
            top.addWidget(label(f.title, "h2"), 1)
            card.body.addLayout(top)
            for head, text in (("WHAT THIS MEANS", f.what), ("HOW IT USUALLY HAPPENS", f.cause),
                               ("HOW TO AVOID IT NEXT TIME", f.prevent)):
                if text:
                    card.body.addWidget(label(head, "label"))
                    card.body.addWidget(label(text))
            if f.action == "assign_letter":
                fix = QPushButton("Give this drive a letter")
                fix.setObjectName("primary")
                fix.setEnabled(is_admin())
                fix.clicked.connect(self.win.assign_letter)
                row = QHBoxLayout()
                row.addWidget(fix)
                row.addWidget(label("" if is_admin() else "Needs administrator rights.", "small"), 1)
                card.body.addLayout(row)
            elif f.action == "show_hidden":
                show = QPushButton("Show hidden items…")
                show.setObjectName("primary")
                show.clicked.connect(lambda _=False, key=f.key: self.win.show_hidden(
                    1 if key in ("hidden_parts", "hidden_system", "no_letter") else 0))
                row = QHBoxLayout()
                row.addWidget(show)
                row.addStretch()
                card.body.addLayout(row)
            self.results.addWidget(card)
        again = QHBoxLayout()
        again.addWidget(link("Run the checks again", self.start))
        again.addStretch()
        self.results.addLayout(again)
        self.win.update_nav()

    def can_next(self):
        return not self.running and self.s.diag is not None and not self.s.diag.fatal


# =================================================================================================
STEP_DEFS = [
    ("copy", "Copy the files Windows can still see", "No risk · reads only", "ok",
     "The gentlest method. Copies every file that still opens, and skips damaged ones instead of stopping "
     "like File Explorer does."),
    ("image", "Make a safe copy of the whole drive", "Very low risk · reads only", "ok",
     "Reads the entire drive once into a single file on a healthy disk, working around damaged areas. "
     "Everything after this works from the copy, so a failing drive can be unplugged and left alone."),
    ("scan", "Rebuild files from the drive's index", "Low risk · reads only", "info",
     "Reads the drive's own index directly, without Windows. Brings back files with their names and folders, "
     "including recently deleted ones, even if Windows says the drive must be formatted."),
    ("deep", "Deep scan for files by their contents", "Low risk · slow", "info",
     "Ignores the index completely and searches the whole drive for recognisable files (photos, documents, "
     "videos and hundreds of other types). Finds the most, but file names and folders are lost."),
    ("repair", "Repair the drive itself", "High risk · changes the drive", "bad",
     "Lets Windows rewrite the damaged index on the drive. This can make a drive usable again, but it can "
     "also destroy files that were still recoverable. Only do this after your files are safe."),
]
DELETED_DIR = "Deleted files found"
FOLDERS = {"copy": "1 - Copied files", "image": "2 - Drive image", "scan": "3 - Files rebuilt from index",
           "deep": "4 - Deep scan results"}


class RecoverPage(Page):
    title = "Recover your files"
    lead = ("Work down the list. Each step is a little more forceful than the one before, so stop as soon as "
            "you have your files back.")
    next_label = "Finish"

    def __init__(self, win):
        super().__init__(win)
        self.dest_card = Card()
        self.col.addWidget(self.dest_card)
        self.steps = QVBoxLayout()
        self.steps.setSpacing(10)
        self.col.addLayout(self.steps)
        self.col.addStretch()

    # ---- destination ---------------------------------------------------------------------------
    def default_dest(self) -> str:
        best, best_free = "", 0
        avoid = {x.upper() for x in self.s.disk.letters}
        for letter in string.ascii_uppercase:
            if letter in avoid or not os.path.exists(f"{letter}:\\"):
                continue
            d = devices.disk_of_path(f"{letter}:\\", self.s.inv) if self.s.inv else None
            if d is None or d.read_only:
                continue
            free = free_space(f"{letter}:\\")
            if free > best_free:
                best, best_free = letter, free
        if not best:
            return ""
        return os.path.join(f"{best}:\\", "Recovered Files", time.strftime("%Y-%m-%d ") + _safe(self.s.disk.title))

    def choose_dest(self):
        start = self.s.dest or ""
        while start and not os.path.exists(start):
            start = os.path.dirname(start) if os.path.dirname(start) != start else ""
        path = QFileDialog.getExistingDirectory(self, "Where should recovered files be saved?", start)
        if path:
            self.s.dest = os.path.normpath(path)
            self.rebuild()

    def dest_problem(self, need: int = 0, single_file: bool = False) -> tuple[str, str]:
        """('block'|'confirm'|", message) for the current destination."""
        dest = self.s.dest
        if not dest:
            return "block", "Choose where to save the recovered files first."
        disk = self.s.disk
        target = devices.disk_of_path(dest, self.s.inv) if self.s.inv else None
        if not disk.is_image and target is not None and target.number == disk.number:
            letter = os.path.splitdrive(dest)[0].rstrip(":").upper()
            vol = next((v for v in disk.volumes if v.letter.upper() == letter), None)
            healthy = vol and not vol.is_raw and vol.health in ("Healthy", "") and (vol.root in self.s.diag.readable_roots)
            if self.s.diag.physical or not healthy or len([v for v in disk.volumes if v.letter]) < 2:
                return "block", ("That folder is on the drive being recovered. Saving recovered files onto the "
                                 "damaged drive would overwrite the very files you are trying to get back. "
                                 "Choose a folder on a different drive.")
            return "confirm", (f"<b>{letter}:</b> is a separate, healthy section of the same physical device. "
                               "This is allowed because no hardware fault was found, but if the device itself "
                               "fails you will lose both the original and the recovered copy. A completely "
                               "separate drive is always safer.<br><br>Save to the healthy section anyway?")
        free = free_space(dest)
        if need and 0 <= free < need:
            return "block", (f"Not enough room: this step needs about {human(need)}, but only {human(free)} is "
                             "free there. Choose a drive with more free space.")
        if single_file and need > 4 * GiB - 1 and volume_filesystem(dest).upper() == "FAT32":
            return "block", ("That destination is formatted as FAT32, which cannot hold a single file larger "
                             "than 4 GB. Choose a drive formatted as NTFS or exFAT.")
        return "", ""

    def dest_ok(self, need=0, single_file=False) -> bool:
        if not self.s.dest:
            self.choose_dest()
            if not self.s.dest:
                return False
        kind, msg = self.dest_problem(need, single_file)
        if kind == "block":
            Message.ask(self, "warn", "Please choose a different location", msg)
            return False
        if kind == "confirm":
            return Message.ask(self, "warn", "Save onto the same device?", msg, ok="Save there anyway",
                               cancel="Choose somewhere else")
        return True

    # ---- step state ----------------------------------------------------------------------------
    def availability(self, key: str) -> tuple[bool, str]:
        s, disk, d = self.s, self.s.disk, self.s.diag
        admin = is_admin()
        need_admin = "Needs administrator rights. Use “Restart as administrator” in the left panel."
        if key == "copy":
            if disk.is_image:
                return False, "Not applicable: you are working from an image file."
            if not d.readable_roots:
                return False, "Not possible: Windows cannot open this drive, so there is nothing it can copy."
            return True, ""
        if key == "image":
            if disk.is_image:
                return False, "Not needed: you are already working from an image file."
            return (True, "") if admin else (False, need_admin)
        if key in ("scan", "deep"):
            if d.encrypted and not s.on_copy:
                return False, "The drive is encrypted. Unlock it in Windows first, then use Step 1."
            return (True, "") if (admin or s.on_copy) else (False, need_admin)
        if key == "repair":
            if disk.is_image:
                return False, "Not applicable to image files."
            if disk.read_only:
                return False, "The drive is read-only, so it cannot be repaired."
            return (True, "") if admin else (False, need_admin)
        return False, ""

    def recommended(self) -> str:
        order = ["copy", "image", "scan", "deep"]
        start = order.index(self.s.diag.recommended) if self.s.diag.recommended in order else 0
        r = self.s.results
        if self.s.intent == "deleted":
            if "scan" not in r and self.availability("scan")[0]:
                return "scan"
            if r.get("scan", {}).get("failed") and "deep" not in r and self.availability("deep")[0]:
                return "deep"
            return ""
        if "copy" in r and not r["copy"].get("errors") and not r["copy"].get("cancelled") and start == 0:
            return ""            # everything visible was copied cleanly
        if r.get("scan", {}).get("files") and "deep" not in r:
            return ""            # index rebuild produced files; deep scan is optional
        for key in order[start:]:
            if key not in r and self.availability(key)[0]:
                return key
        return ""

    def enter(self):
        if not self.s.dest:
            self.s.dest = self.default_dest()
        self.rebuild()

    def rebuild(self):
        s = self.s
        clear_layout(self.dest_card.body)
        row = QHBoxLayout()
        row.setSpacing(12)
        col = QVBoxLayout()
        col.setSpacing(2)
        col.addWidget(label("SAVE RECOVERED FILES TO", "label"))
        col.addWidget(label(breakable(s.dest) if s.dest else "Not chosen yet", "h2"))
        kind, msg = self.dest_problem()
        if s.dest and kind == "block":
            warn = label(msg)
            warn.setStyleSheet("color:#C0392B;")
            col.addWidget(warn)
        elif s.dest:
            free = free_space(s.dest)
            col.addWidget(label(f"{human(free)} free there. Recovered files are never saved onto the damaged "
                                "drive itself." if free >= 0 else "", "small"))
        row.addLayout(col, 1)
        change = QPushButton("Change…")
        change.clicked.connect(self.choose_dest)
        row.addWidget(change, 0, Qt.AlignVCenter)
        self.dest_card.body.addLayout(row)

        clear_layout(self.steps)
        if s.diag.hidden_count:
            card = Card(margins=(18, 10, 18, 10))
            line = QHBoxLayout()
            line.setSpacing(12)
            line.addWidget(badge("i", "info", 24))
            line.addWidget(label("This drive has hidden items: " +
                                 (diagnose.hidden.describe(s.diag.hidden_parts, s.diag.hidden_files) or "see the list")
                                 + "."), 1)
            see = QPushButton("Show hidden items…")
            see.clicked.connect(lambda: (self.win.show_hidden(), self.rebuild()))
            line.addWidget(see)
            card.body.addLayout(line)
            self.steps.addWidget(card)
        rec = self.recommended()
        if s.results and not rec:
            self.steps.addWidget(banner(
                "ok", "Check your recovered files",
                "Open the folder and make sure the files you need are there and open correctly. If they are, "
                "press Finish. If something is missing, continue with the next step down."))
        for i, (key, title, risk, risk_kind, text) in enumerate(STEP_DEFS, 1):
            ok, why = self.availability(key)
            res = s.results.get(key)
            card = Card()
            card.flag("recommended", key == rec)
            card.flag("disabled", not ok)
            top = QHBoxLayout()
            top.setSpacing(12)
            top.addWidget(badge("✓" if res and not res.get("failed") else str(i),
                                "ok" if res and not res.get("failed") else ("info" if ok else "skip")), 0, Qt.AlignTop)
            mid = QVBoxLayout()
            mid.setSpacing(5)
            head = QHBoxLayout()
            head.setSpacing(8)
            head.addWidget(label(title, "h2", wrap=False))
            head.addWidget(chip(risk, risk_kind))
            if key == rec:
                head.addWidget(chip("Recommended next", "info"))
            head.addStretch()
            mid.addLayout(head)
            mid.addWidget(label(text, "muted"))
            if key in ("scan", "deep") and ok:
                mid.addWidget(label("Will read from the safe copy made in Step 2." if s.on_copy and not s.disk.is_image
                                    else ("Will read from the image file." if s.disk.is_image else
                                          "Will read directly from the drive (make a safe copy in Step 2 first if "
                                          "the drive is failing)."), "small"))
            if not ok:
                mid.addWidget(label(why, "small"))
            if res:
                line = QHBoxLayout()
                line.setSpacing(14)
                summary = label(res["summary"])
                summary.setStyleSheet("font-weight:600;" + ("color:#C0392B;" if res.get("failed") else ""))
                line.addWidget(summary, 1)
                mid.addLayout(line)
                if res.get("quality"):
                    mid.addWidget(label(res["quality"], "muted"))
                if res.get("outdir") and os.path.isdir(res["outdir"]):
                    mid.addWidget(link("Open the folder", lambda p=res["outdir"]: open_folder(p)))
            top.addLayout(mid, 1)
            btn = QPushButton(("Run again" if res else "Start") if key != "repair" else "Repair options…")
            if key == rec:
                btn.setObjectName("primary")
            btn.setEnabled(ok)
            btn.clicked.connect(getattr(self, "run_" + key))
            top.addWidget(btn, 0, Qt.AlignVCenter)
            card.body.addLayout(top)
            self.steps.addWidget(card)
        store.save(s)
        self.win.update_nav()

    def _task(self, title, intro, fn, **kw):
        dlg = TaskDialog(self, title, intro, fn, **kw)
        dlg.exec()
        if dlg.error:
            Message.ask(self, "bad", "That step ran into a problem", dlg.error)
            return None
        return dlg.result

    def _direct_read_ok(self) -> bool:
        if self.s.on_copy or not self.s.diag.physical:
            return True
        return Message.ask(
            self, "warn", "This drive is failing — make a safe copy first?",
            "This step reads the whole drive, sometimes more than once. On a drive that is physically failing, "
            "that extra work can finish it off.<br><br>The safer route is <b>Step 2</b>, which reads the drive "
            "just once and lets every later step work from the copy.",
            ok="Scan the drive directly anyway", cancel="Go back")

    # ---- step 1 --------------------------------------------------------------------------------
    def run_copy(self):
        s = self.s
        roots = list(s.diag.readable_roots)
        need = sum(v.size - v.free for v in s.disk.volumes if v.root in roots)
        if not self.dest_ok(need):
            return
        base = os.path.join(s.dest, FOLDERS["copy"])

        def work(cancel, progress, log):
            total = {"files": 0, "total_files": 0, "errors": [], "cancelled": False, "report": ""}
            for root in roots:
                out = os.path.join(base, f"Drive {root[0]}") if len(roots) > 1 else base
                r = filecopy.copy_tree(root, out, cancel, progress)
                total["files"] += r["files"]
                total["total_files"] += r["total_files"]
                total["errors"] += r["errors"]
                total["cancelled"] = r["cancelled"]
                total["report"] = r["report"] or total["report"]
            return total

        r = self._task("Copying files", "Reading files from the drive and saving them to the safe location. "
                                         "Damaged files are skipped and listed at the end.", work,
                       stop_note="You can stop at any time. Files already copied are kept, and running this "
                                 "step again continues where it left off.")
        if r is None:
            return
        n_err = len(r["errors"])
        summary = f"Copied {r['files']:,} of {r['total_files']:,} files."
        if n_err:
            summary += f" {n_err:,} could not be read completely (see the list in the folder)."
        if r["cancelled"]:
            summary += " Stopped early."
        s.results["copy"] = {**r, "summary": summary, "outdir": base}
        self.rebuild()
        if n_err and not r["cancelled"]:
            Message.ask(self, "warn", "Some files could not be copied",
                        f"{n_err:,} files or folders were damaged and could not be read normally. The next "
                        "steps can often get those back.")

    # ---- step 2 --------------------------------------------------------------------------------
    def image_options(self, disk, feats: dict, free: int, resume: bool) -> dict | None:
        """Explain how much room the copy needs and offer compression. None if cancelled."""
        dlg = QDialog(self)
        dlg.setWindowTitle("Make a safe copy of the drive")
        dlg.setMinimumWidth(560)
        lay = QVBoxLayout(dlg)
        lay.setContentsMargins(26, 24, 26, 20)
        lay.setSpacing(12)
        lay.addWidget(label("Make a safe copy of the drive", "h1"))
        if feats["sparse"]:
            text = (f"The drive is {human(disk.size)}, but empty areas take up no room in the copy, so it usually "
                    f"needs much less. {human(free)} is free at the destination.")
            if free < disk.size:
                text += (" If the drive turns out to be fuller than that, the copy pauses safely before the "
                         "destination fills up and can be continued later.")
        else:
            text = (f"The copy will take the full {human(disk.size)} because the destination drive's format "
                    "cannot store empty areas compactly (an NTFS destination can).")
        lay.addWidget(label(text))
        box = QCheckBox("Also compress the copy (smaller, but slower to make)")
        box.setEnabled(feats["compression"] and not resume)
        lay.addWidget(box)
        if not feats["compression"]:
            lay.addWidget(label("Compression needs an NTFS destination.", "small"))
        elif resume:
            lay.addWidget(label("A copy was already started here; it will continue with its original settings.", "small"))
        row = QHBoxLayout()
        row.addStretch()
        c = QPushButton("Cancel")
        c.clicked.connect(dlg.reject)
        go = QPushButton("Continue the copy" if resume else "Start the copy")
        go.setObjectName("primary")
        go.clicked.connect(dlg.accept)
        row.addWidget(c)
        row.addWidget(go)
        lay.addLayout(row)
        if dlg.exec() != QDialog.Accepted:
            return None
        return {"compress": box.isChecked()}

    def run_image(self):
        s = self.s
        disk = s.disk
        if not s.dest:
            self.choose_dest()
            if not s.dest:
                return
        feats = volume_features(s.dest)
        if not self.dest_ok(0 if feats["sparse"] else disk.size, single_file=True):
            return
        path = os.path.join(s.dest, FOLDERS["image"], "drive-copy.img")
        resume = os.path.exists(path) and os.path.exists(path + ".map")
        opts = self.image_options(disk, feats, free_space(s.dest), resume)
        if opts is None:
            return

        def work(cancel, progress, log):
            with RawSource(disk.path, disk.size, disk.sector) as src:
                return imaging.Imager(src, path, progress=progress, cancel=cancel, compress=opts["compress"]).run()

        r = self._task("Making a safe copy of the drive",
                       ("Continuing the copy that was started earlier. " if resume else "") +
                       f"Reading all {human(disk.size)} of the drive into one file. Easy areas are copied first; "
                       "damaged areas are left until last so they cannot hold up the rest.", work,
                       stop_note="You can stop at any time. What has been copied so far is kept and can be "
                                 "used, and starting this step again continues from where it stopped.")
        if r is None:
            return
        pct = 100 * r["good"] / r["size"] if r["size"] else 0
        if r["good"] == 0:
            s.results["image"] = {"summary": "Nothing could be read from the drive.", "failed": True}
        else:
            s.image = path
            summary = f"{pct:.2f}% of the drive copied ({human(r['good'])}), taking {human(r['on_disk'])} of room."
            if r["bad"]:
                summary += f" {human(r['bad'])} in {r['bad_regions']:,} damaged spots could not be read."
            if r["out_of_space"]:
                summary += " Paused: the destination is nearly full."
            elif not r["complete"]:
                summary += f" {human(r['pending'])} not attempted yet (stopped early)."
            s.results["image"] = {**r, "summary": summary, "outdir": os.path.dirname(path)}
        self.rebuild()
        if r["out_of_space"]:
            Message.ask(self, "warn", "The destination is nearly full",
                        "The copy was paused safely before the destination ran out of room. Free up some space "
                        "there and start Step 2 again to continue from where it stopped. The part already copied "
                        "can be used by Steps 3 and 4 in the meantime.")
        elif r["good"] and r["complete"]:
            Message.ask(self, "ok", "The safe copy is ready",
                        "The next steps will work from this copy instead of the drive."
                        + (" Because the drive is failing, it is best to leave it alone now."
                           if s.diag.physical else ""))

    # ---- step 3 --------------------------------------------------------------------------------
    def choose_files(self, files: list[dict], free: int, extractor, preset: str, note: str):
        """Show the picker. Returns (chosen files, also search for lost folders) or None if cancelled."""
        dlg = FilePicker(self, files, free, extractor, preset, note)
        if dlg.exec() != QDialog.Accepted:
            return None
        return dlg.selected(), dlg.lost.isChecked()

    def run_scan(self):
        s = self.s
        if not self.dest_ok() or not self._direct_read_ok():
            return
        path, size, sector = s.source()
        base = os.path.join(s.dest, FOLDERS["scan"])

        def look(cancel, progress, log):
            progress({"phase": "Looking for file systems on the drive", "fraction": None})
            found = [f for f in fsrecover.find_filesystems(path, size, sector, cancel) if f.fstype != "BitLocker"]
            listing = []
            for n, fs in enumerate(found):
                if cancel.is_set():
                    break
                phase = f"Reading the index ({fs.title})"
                progress({"phase": phase, "fraction": None})
                top = fsrecover.top_level(path, fs, sector, cancel)
                tell = lambda count: progress({"phase": phase, "files_found": count, "fraction": None})  # noqa: E731
                existing = fsrecover.list_files(path, fs, sector, cancel, tell, "existing", top)
                gone = fsrecover.list_files(path, fs, sector, cancel, tell, "deleted", top)
                prefix = f"Partition {n + 1}/" if len(found) > 1 else ""
                for f in existing:
                    f.update(deleted=False, fs=n, path=prefix + f["path"])
                for f in gone:
                    f.update(deleted=True, fs=n, path=prefix + f["path"])
                listing.append({"fs": fs, "top": top, "existing": existing, "deleted": gone, "prefix": prefix})
            return {"found": len(found), "listing": listing, "cancelled": cancel.is_set()}

        found = self._task("Reading the drive's index", "Reading the drive's own record of files and folders "
                                                        "directly, without going through Windows.", look,
                           stop_note="Nothing is copied yet. You will choose what to recover next.")
        if found is None or found["cancelled"]:
            return
        listing = found["listing"]
        files = [f for part in listing for f in part["existing"] + part["deleted"]]
        if not found["found"]:
            s.results["scan"] = {"summary": "No readable index was found on the drive. Use the deep scan (Step 4).",
                                 "files": 0, "failed": True}
            self.rebuild()
            return
        note = "" if s.on_copy else "Reading straight from the drive."
        picked = self.choose_files(files, free_space(s.dest),
                                   lambda f, target: fsrecover.extract(path, listing[f["fs"]]["fs"], sector, f, target),
                                   "deleted" if s.intent == "deleted" else "all", note)
        if picked is None:
            return
        chosen, want_lost = picked

        def work(cancel, progress, log):
            total = {"files": 0, "bytes": 0, "deleted": 0}
            for n, part in enumerate(listing):
                if cancel.is_set():
                    break
                fs = part["fs"]
                keep = [f for f in chosen if f["fs"] == n and not f["deleted"]]
                if keep and len(keep) == len(part["existing"]):
                    # everything was chosen: the bulk method is much faster than one file at a time
                    out = os.path.join(base, part["prefix"].rstrip("/")) if part["prefix"] else base
                    r = fsrecover.recover(path, fs, out, sector, len(keep), cancel, lambda info: progress(
                        {**info, "phase": "Rebuilding files", "total_files": len(keep)}), part["top"])
                    total["files"] += len(keep) if not cancel.is_set() else min(r["files"], len(keep))
                    total["bytes"] += sum(f["size"] for f in keep)
                elif keep:
                    r = fsrecover.recover_files(path, fs, keep, base, sector, cancel, lambda info: progress(
                        {**info, "phase": "Rebuilding the chosen files"}), deleted=False)
                    total["files"] += r["files"]
                    total["bytes"] += r["bytes"]
                gone = [f for f in chosen if f["fs"] == n and f["deleted"]]
                if gone and not cancel.is_set():
                    r = fsrecover.recover_files(path, fs, gone, os.path.join(base, DELETED_DIR), sector, cancel,
                                                lambda info: progress({**info, "phase": "Rebuilding deleted files"}))
                    total["deleted"] += r["files"]
                    total["bytes"] += r["bytes"]
            if want_lost:
                hunting = ("Searching the whole drive for lost folders. This can take as long as reading the "
                           "entire drive" + ("" if s.on_copy else " (it is quicker from a safe copy made in Step 2)")
                           + "; press Stop to skip it")
                for n, part in enumerate(listing):
                    if cancel.is_set():
                        break
                    progress({"phase": hunting, "fraction": None,
                              "text": f"{total['files'] + total['deleted']:,} files rebuilt so far"})
                    lost = fsrecover.list_files(path, part["fs"], sector, cancel, mode="lost", top=part["top"])
                    for f in lost:
                        f["path"] = part["prefix"] + f["path"]
                    if lost and not cancel.is_set():
                        r = fsrecover.recover_files(path, part["fs"], lost, os.path.join(base, DELETED_DIR), sector,
                                                    cancel, lambda info: progress({**info, "phase": "Rebuilding lost files"}))
                        total["deleted"] += r["files"]
                        total["bytes"] += r["bytes"]
            total["cancelled"] = cancel.is_set()
            if not cancel.is_set() and os.path.isdir(base):
                total["verify"] = verify.check_tree(base, cancel, progress, move_damaged=False)
            return total

        r = self._task("Rebuilding files from the index", "Copying the chosen files out of the drive, keeping their "
                                                          "names and folders.", work,
                       stop_note="You can stop at any time. Files already rebuilt are kept.")
        if r is None:
            return
        if not r["files"] and not r["deleted"]:
            s.results["scan"] = {"summary": "No files could be rebuilt from the index. Use the deep scan (Step 4).",
                                 "files": 0, "failed": True}
        else:
            if r["files"]:
                summary = f"Rebuilt {r['files']:,} files"
                if r["deleted"]:
                    summary += f" plus {r['deleted']:,} deleted files (in the “{DELETED_DIR}” folder)"
            else:
                summary = f"Recovered {r['deleted']:,} deleted files (in the “{DELETED_DIR}” folder)"
            summary += f", {human(r['bytes'])} in total."
            if r["cancelled"]:
                summary += " Stopped before finishing."
            quality = verify.describe(r.get("verify"))
            if r.get("verify", {}).get("damaged"):
                quality += " The damaged ones are listed in “_possibly_damaged_files.txt” in the folder."
            s.results["scan"] = {**r, "files": r["files"] + r["deleted"], "summary": summary, "outdir": base,
                                 "quality": quality}
        self.rebuild()

    # ---- step 4 --------------------------------------------------------------------------------
    def run_deep(self):
        s = self.s
        if not self.dest_ok() or not self._direct_read_ok():
            return
        path, size, sector = s.source()
        free = free_space(s.dest)
        if 0 <= free < size and not Message.ask(
                self, "warn", "The destination may fill up",
                f"A deep scan can recover up to the full size of the drive ({human(size)}), and only "
                f"{human(free)} is free at the destination. The scan will stop if it runs out of room.",
                ok="Start anyway", cancel="Choose somewhere else"):
            return
        base = os.path.join(s.dest, FOLDERS["deep"])

        def work(cancel, progress, log):
            r = carve.deep_scan(path, size, base, sector, cancel,
                                lambda info: progress({**info, "phase": "Searching the drive for files"}))
            if r["files"]:
                # Stop also ends the scan early; the files found so far are still worth checking.
                r["verify"] = verify.check_tree(base, None, progress, move_damaged=True)
            return r

        r = self._task("Deep scan", "Searching every part of the drive for recognisable files, then checking that "
                                    "each one opens. This is thorough and can take a long time on large drives.",
                       work, stop_note="You can stop at any time. Files already found are kept.")
        if r is None:
            return
        if r["files"]:
            kinds = ", ".join(f"{n:,} in {cat}" for cat, n in sorted(r["by_type"].items(), key=lambda x: -x[1]))
            summary = f"Found {r['files']:,} files ({human(r['bytes'])}): {kinds}."
            if r["cancelled"]:
                summary += " Stopped early."
            quality = verify.describe(r.get("verify"))
            if r.get("verify", {}).get("damaged"):
                quality += f" The damaged ones were moved to the “{verify.DAMAGED_DIR}” folder."
            s.results["deep"] = {**r, "summary": summary, "quality": quality}
        else:
            s.results["deep"] = {"summary": "The deep scan did not find any recognisable files.", "files": 0,
                                 "failed": True}
        self.rebuild()
        if r["files"]:
            Message.ask(self, "info", "About deep scan results",
                        "Files found this way have lost their original names and folders, so they are sorted "
                        "by type (Pictures, Documents, Videos…) with numbered names. Each one was test-opened; "
                        f"any that look incomplete are kept separately in “{verify.DAMAGED_DIR}”.")

    # ---- step 5 --------------------------------------------------------------------------------
    def _map_backup(self) -> str:
        return os.path.join(self.s.dest or data_dir(), "partition-map-backup.bin")

    def run_repair(self):
        s = self.s
        have = any(r.get("files") for r in s.results.values()) or bool(s.image)
        text = ("Repairing rewrites parts of the drive in place. If the repair guesses wrong, files that could "
                "still have been recovered can be lost for good.<br><br>")
        text += ("You have already recovered files or made a safe copy, which is the right order to do this in."
                 if have else
                 "<b>You have not recovered any files or made a safe copy yet.</b> It is strongly recommended "
                 "to complete Steps 1–4 first.")
        if s.diag.physical:
            text += ("<br><br><b>This drive shows signs of physical failure.</b> A repair cannot fix failing "
                     "hardware and the extra strain may make it worse.")
        if not Message.ask(self, "bad", "Repairing changes the drive", text, ok="I understand — show repair options",
                           cancel="Go back", danger=True):
            return
        dlg = QDialog(self)
        dlg.setWindowTitle("Repair options")
        dlg.setMinimumWidth(580)
        lay = QVBoxLayout(dlg)
        lay.setContentsMargins(26, 24, 26, 20)
        lay.setSpacing(10)
        lay.addWidget(label("Repair options", "h1"))
        choice = {}

        def option(text, note, enabled=True, **what):
            b = QPushButton(text)
            b.setEnabled(enabled)
            b.clicked.connect(lambda _=False: (choice.update(what), dlg.accept()))
            lay.addWidget(b)
            lay.addWidget(label(note, "small"))

        lost_map = s.diag.has("no_partition")
        option("Rebuild the lost partition map  (guided)",
               "Finds the file systems still on the drive and writes a new map pointing to them. Only the first "
               "sector of the drive is changed, and its old contents are saved so the change can be undone."
               if lost_map else "Not needed: this drive's partition map was not found to be missing.",
               enabled=lost_map, kind="map")
        if os.path.exists(self._map_backup()):
            option("Undo the last partition map change", "Puts the first sector of the drive back exactly as it "
                                                         "was before the map was rebuilt.", kind="undo")
        for letter in s.disk.letters:
            option(f"Check and repair the file system on {letter}:  (Windows CHKDSK)",
                   "Fixes mistakes in the index so the drive opens normally again.", kind="chkdsk", letter=letter)
        if not s.disk.letters and s.disk.volumes:
            option("Give the drive a letter", "Makes the drive appear in File Explorer. Changes a Windows setting "
                                              "only; nothing on the drive is modified.", kind="letter")
        option("Open TestDisk  (advanced)", "An expert tool that opens in its own text window, for cases the guided "
                                            "repair cannot handle (drives over 2 TB, overlapping or damaged partitions).",
               kind="testdisk")
        c = QPushButton("Cancel")
        c.clicked.connect(dlg.reject)
        lay.addWidget(c, 0, Qt.AlignRight)
        if dlg.exec() != QDialog.Accepted:
            return
        kind = choice["kind"]
        if kind == "testdisk":
            if not repair.launch_testdisk(s.disk):
                Message.ask(self, "bad", "TestDisk could not be started", "The bundled TestDisk program was not found.")
        elif kind == "map":
            self.rebuild_map()
        elif kind == "undo":
            ok = partfix.undo(s.disk.path, self._map_backup())
            partfix.refresh_windows(s.disk.number)
            self.win.refresh_disk()
            s.results["repair"] = {"summary": "The partition map change was undone." if ok else
                                   "The partition map could not be put back.", "failed": not ok}
            self.rebuild()
        elif kind == "letter":
            self.win.assign_letter()
        else:
            letter = choice["letter"]
            r = self._task(f"Repairing {letter}:", "Windows is checking and repairing the file system. Do not unplug "
                                                   "the drive.",
                           lambda cancel, progress, log: repair.chkdsk(letter, True, cancel, log),
                           can_stop=False, show_log=True)
            if r is None:
                return
            s.results["repair"] = {"summary": r["summary"], "failed": not r["ok"]}
            self.win.refresh_disk()
            self.rebuild()

    def rebuild_map(self):
        s = self.s
        disk = s.disk
        plan = self._task("Searching for lost partitions", "Looking through the drive for file systems that the "
                                                           "missing partition map used to point to. Nothing is "
                                                           "changed during the search.",
                          lambda cancel, progress, log: partfix.find(disk.path, disk.size, disk.sector, cancel))
        if plan is None:
            return
        if plan["reason"]:
            Message.ask(self, "warn", "The guided repair cannot be used here",
                        plan["reason"] + "<br><br>Nothing was changed. The advanced tool (TestDisk) in the repair "
                                         "options can handle more unusual cases.")
            return
        found = "".join(f"<br>• {p.describe(disk.sector)}" + (" (using its spare header)" if p.spare_header else "")
                        for p in plan["parts"])
        backup = self._map_backup()
        if not Message.ask(self, "bad", "Write a new partition map?",
                           f"Found on the drive:{found}<br><br>A new partition map pointing to "
                           f"{'this file system' if len(plan['parts']) == 1 else 'these file systems'} will be written "
                           "to the first sector of the drive. Nothing else is changed.<br><br>The current contents of "
                           f"that sector will be saved first to:<br>{breakable(backup)}<br>so the change can be undone "
                           "from the repair options.", ok="Write the new map", cancel="Cancel", danger=True):
            return

        def work(cancel, progress, log):
            r = partfix.apply(disk.path, plan["parts"], backup, disk.sector)
            if r["ok"]:
                log("New partition map written. Asking Windows to re-read the drive…")
                partfix.refresh_windows(disk.number)
                letters = repair.assign_letters(disk.number)
                r["letters"] = letters["letters"]
            return r

        r = self._task("Writing the partition map", "Writing the new map and asking Windows to read it.", work,
                       can_stop=False, show_log=True)
        if r is None:
            return
        self.win.refresh_disk()
        letters = self.s.disk.letters
        if r["ok"]:
            where = (f" The drive now appears as {', '.join(x + ':' for x in letters)}." if letters else
                     " Windows has not shown a drive letter yet: unplug the drive, plug it back in, and check again.")
            s.results["repair"] = {"summary": "A new partition map was written." + where}
        else:
            s.results["repair"] = {"summary": "The new partition map could not be written.", "failed": True}
        self.rebuild()
        if r["ok"] and Message.ask(self, "ok", "The partition map has been rebuilt",
                                   s.results["repair"]["summary"] + "<br><br>Check the drive again to confirm it "
                                   "is now healthy?", ok="Check again", cancel="Not now"):
            self.win.go(1)
            self.win.pages[1].start()


def _safe(name: str) -> str:
    return "".join(c for c in name if c.isalnum() or c in " -_").strip()[:40] or "drive"


# =================================================================================================
class FinishPage(Page):
    title = "Finishing up"
    lead = "Check what was recovered, decide what to do with the old drive, and see how to avoid this next time."
    next_label = "Close"

    def enter(self):
        self.rebuild()

    def rebuild(self):
        s = self.s
        clear_layout(self.col)
        got = {k: r for k, r in s.results.items() if r.get("outdir") and not r.get("failed")}
        card = Card()
        card.body.addWidget(label("What was recovered", "h2"))
        if got:
            for key, r in got.items():
                card.body.addWidget(label(r["summary"]))
                card.body.addWidget(link(r["outdir"], lambda p=r["outdir"]: open_folder(p)))
            card.body.addWidget(label("Open a good sample of your files to make sure they work before doing "
                                      "anything else to the old drive.", "muted"))
        else:
            card.body.addWidget(label("No files have been recovered in this session.", "muted"))
        row = QHBoxLayout()
        rep = QPushButton("Save a report of this recovery…")
        rep.clicked.connect(self.save_report)
        row.addWidget(rep)
        row.addStretch()
        card.body.addLayout(row)
        self.col.addWidget(card)

        # ---- the old drive ----
        if not s.disk.is_image:
            card = Card()
            card.body.addWidget(label("The old drive", "h2"))
            fake = s.diag.fake_size or (s.results.get("capacity") or {}).get("fake")
            if fake:
                card.body.addWidget(banner(
                    "bad", "This drive is a counterfeit: throw it away",
                    "It reports more storage than it really has, so it will keep corrupting files however "
                    "it is formatted."))
            elif s.diag.physical or s.disk.read_only:
                card.body.addWidget(banner(
                    "bad", "Do not rely on this drive again",
                    "It showed signs of physical failure. Formatting may make it appear to work, but it is "
                    "likely to fail again without warning. Replace it."))
            else:
                card.body.addWidget(label(
                    "No hardware fault was found, so once your files are safe the drive can be erased and "
                    "used again. Formatting gives it a brand-new, empty index.", "muted"))
            row = QHBoxLayout()
            fmt = QPushButton("Erase and format this drive…")
            fmt.setObjectName("danger")
            fmt.setEnabled(is_admin() and not s.disk.read_only)
            fmt.clicked.connect(self.format)
            row.addWidget(fmt)
            back = QPushButton("Copy recovered files back onto the drive…")
            back.setEnabled(bool(s.formatted_letter) and bool(got))
            back.clicked.connect(self.copy_back)
            row.addWidget(back)
            row.addStretch()
            card.body.addLayout(row)
            if not is_admin():
                card.body.addWidget(label("Formatting needs administrator rights.", "small"))
            elif s.formatted_letter:
                card.body.addWidget(label(f"The drive was formatted and is now {s.formatted_letter}:.", "small"))
            else:
                card.body.addWidget(label("You will be asked to confirm twice before anything is erased. Copying "
                                          "files back becomes available after a successful format.", "small"))
            self.col.addWidget(card)

        # ---- prevention ----
        card = Card()
        card.body.addWidget(label("How to avoid this next time", "h2"))
        tips, seen = [], set()
        for f in s.diag.findings:
            for sentence in filter(None, (t.strip() for t in f.prevent.replace("  ", " ").split(". "))):
                sentence = sentence.rstrip(".") + "."
                if sentence not in seen:
                    seen.add(sentence)
                    tips.append(sentence)
        for t in tips[:8]:
            row = QHBoxLayout()
            row.setSpacing(10)
            row.addWidget(badge("✓", "ok", 22), 0, Qt.AlignTop)
            row.addWidget(label(t), 1)
            card.body.addLayout(row)
        self.col.addWidget(card)
        self.col.addStretch()

    def format(self):
        s = self.s
        disk = s.disk
        got = [r["summary"] for r in s.results.values() if r.get("outdir") and not r.get("failed")]
        summary = ("In this session: " + " ".join(got)) if got else \
            "<b>Nothing has been recovered from this drive in this session.</b>"
        one = EraseStepOne(self, disk.title, disk.subtitle, summary, s.diag.physical, disk.size)
        if one.exec() != QDialog.Accepted:
            return
        fs, name, full = one.fs.currentData(), one.name.text(), one.full.isChecked()
        if EraseStepTwo(self, disk.title, disk.subtitle, fs).exec() != QDialog.Accepted:
            return
        # Make sure the same physical drive is still sitting at the same position.
        inv = devices.scan()
        now = next((d for d in inv.disks if d.number == disk.number), None)
        if not now or now.size != disk.size or now.serial != disk.serial or now.name != disk.name:
            Message.ask(self, "bad", "Nothing was erased",
                        "The drive is no longer connected in the same way as when it was checked. For safety "
                        "nothing was changed. Go back to the first screen and select the drive again.")
            return
        try:
            repair.assert_safe_to_erase(now)
        except PermissionError as e:
            Message.ask(self, "bad", "Nothing was erased", str(e))
            return
        if one.cap.isChecked():
            test = TaskDialog(self, "Checking the drive's true capacity",
                              "Writing small test marks across the whole drive and reading them back. A genuine "
                              "drive returns every one; a counterfeit cannot.",
                              lambda cancel, progress, log: repair.capacity_test(now, cancel, progress), can_stop=False)
            test.exec()
            cap = test.result or {"ok": None, "error": test.error}
            if cap.get("ok") is False:
                real = cap.get("real_size") or 0
                s.results["capacity"] = {"fake": True, "failed": True, "summary":
                                         f"Counterfeit drive: it claims {human(now.size)} but really holds about "
                                         f"{human(real)} ({cap['failed']} of {cap['tested']} test marks were lost)."}
                self.rebuild()
                store.save(s)
                Message.ask(self, "bad", "This drive is a counterfeit",
                            s.results["capacity"]["summary"] + "<br><br>It has not been formatted. Anything saved "
                            "past its real size is silently lost, so it cannot be trusted for any use. Keep your "
                            "recovered files where they are and replace the drive.")
                return
            s.results["capacity"] = {"summary": "The drive really has the capacity it claims."
                                     if cap.get("ok") else "The capacity test could not be completed on this drive."}
        dlg = TaskDialog(self, "Formatting the drive", "Erasing the drive and creating a fresh file system. "
                                                       "Do not unplug the drive.",
                         lambda cancel, progress, log: repair.format_disk(now, fs, name, full, cancel, log),
                         can_stop=False, show_log=True)
        dlg.exec()
        r = dlg.result
        if dlg.error or not r or not r["ok"]:
            Message.ask(self, "bad", "The format did not complete",
                        (dlg.error or (r or {}).get("error") or "Unknown error.") +
                        "<br><br>If the drive cannot be formatted it has most likely failed and should be replaced.")
            return
        s.formatted_letter = r["letter"]
        s.results["format"] = {"summary": f"The drive was erased and formatted as {fs} ({r['letter']}:)."}
        store.save(s)
        s.inv = devices.scan()
        self.win.pages[0].loaded = False
        self.rebuild()
        Message.ask(self, "ok", "The drive has been formatted",
                    f"It is now an empty {fs} drive at {r['letter']}:. You can copy your recovered files back "
                    "onto it, but keep the recovered copy too: a single copy is never safe.")

    def save_report(self):
        s = self.s
        folder = s.dest if (s.dest and os.path.isdir(s.dest)) else \
            QFileDialog.getExistingDirectory(self, "Where should the report be saved?")
        if not folder:
            return
        try:
            path = report.save(s, folder)
        except OSError as e:
            Message.ask(self, "bad", "The report could not be saved", str(e))
            return
        if Message.ask(self, "ok", "Report saved", f"Saved to:<br>{breakable(path)}", ok="Open it", cancel="Close"):
            open_folder(path)

    def copy_back(self):
        s = self.s
        src = s.dest
        dst = os.path.join(f"{s.formatted_letter}:\\", "Recovered files")
        need = sum(r.get("bytes", 0) for r in s.results.values() if r.get("outdir") and not r.get("failed"))
        free = free_space(f"{s.formatted_letter}:\\")
        if 0 <= free < need:
            Message.ask(self, "warn", "Not everything will fit",
                        f"The recovered files take about {human(need)} but the drive only has {human(free)} free.")
            return
        folders = [r["outdir"] for k, r in s.results.items() if k != "image" and r.get("outdir") and not r.get("failed")]

        def work(cancel, progress, log):
            out = {"files": 0, "errors": []}
            for folder in folders:
                r = filecopy.copy_tree(folder, os.path.join(dst, os.path.basename(folder)), cancel, progress)
                out["files"] += r["files"]
                out["errors"] += r["errors"]
            return out

        dlg = TaskDialog(self, "Copying files back", f"Copying recovered files from {src} to {dst}.", work)
        dlg.exec()
        if dlg.result:
            Message.ask(self, "ok", "Files copied back",
                        f"{dlg.result['files']:,} files were copied to {dst}. The recovered copy at {src} has "
                        "been left in place as your backup.")


# =================================================================================================
class MainWindow(QMainWindow):
    NAV = ["Choose the drive", "Diagnose", "Recover files", "Finish"]

    def __init__(self):
        super().__init__()
        self.session = Session()
        self.setWindowTitle(f"{APP_NAME} — guided drive recovery")
        self.resize(1080, 760)
        self.setMinimumSize(920, 620)
        root = QWidget()
        self.setCentralWidget(root)
        lay = QHBoxLayout(root)
        lay.setContentsMargins(0, 0, 0, 0)
        lay.setSpacing(0)

        side = QWidget()
        side.setObjectName("sidebar")
        side.setFixedWidth(232)
        sl = QVBoxLayout(side)
        sl.setContentsMargins(18, 24, 18, 18)
        sl.setSpacing(4)
        sl.addWidget(label(APP_NAME, "brand", wrap=False))
        sl.addWidget(label("Guided recovery for USB\nand external drives", "brandSub"))
        sl.addSpacing(22)
        self.nav: list[QLabel] = []
        for i, name in enumerate(self.NAV, 1):
            lb = QLabel(f"{i}   {name}")
            lb.setObjectName("navItem")
            sl.addWidget(lb)
            self.nav.append(lb)
        sl.addStretch()
        admin = is_admin()
        sl.addWidget(label("Running as administrator:\nall checks available" if admin else
                           "Running with standard rights:\nsome steps are unavailable", "brandSub"))
        if not admin:
            b = QPushButton("Restart as administrator")
            b.setObjectName("sideBtn")
            b.clicked.connect(self.elevate)
            sl.addSpacing(6)
            sl.addWidget(b)
        sl.addSpacing(8)
        self.update_btn = QPushButton("")
        self.update_btn.setStyleSheet("QPushButton { background:#1F5FD1; color:white; border:1px solid #1F5FD1; "
                                      "font-weight:600; } QPushButton:hover { background:#1A52B8; }")
        self.update_btn.clicked.connect(self.show_update)
        self.update_btn.hide()
        sl.addWidget(self.update_btn)
        about = link(f"Version {APP_VERSION} · About and licences", self.about)
        about.setStyleSheet("color:#8FA0BA; font-size:9pt;")
        sl.addWidget(about)
        check = link("Check for updates", lambda: self.check_updates(manual=True))
        check.setStyleSheet("color:#8FA0BA; font-size:9pt;")
        sl.addWidget(check)
        self.update_info: dict | None = None
        self._upd = None
        lay.addWidget(side)

        right = QWidget()
        right.setObjectName("content")
        rl = QVBoxLayout(right)
        rl.setContentsMargins(0, 0, 0, 0)
        rl.setSpacing(0)
        head = QVBoxLayout()
        head.setContentsMargins(34, 26, 34, 10)
        head.setSpacing(4)
        self.h1 = label("", "h1")
        self.lead = label("", "lead")
        head.addWidget(self.h1)
        head.addWidget(self.lead)
        rl.addLayout(head)
        self.stack = QStackedWidget()
        self.pages: list[Page] = [SelectPage(self), DiagnosePage(self), RecoverPage(self), FinishPage(self)]
        for p in self.pages:
            self.stack.addWidget(p)
        rl.addWidget(self.stack, 1)
        foot = QHBoxLayout()
        foot.setContentsMargins(34, 12, 34, 18)
        self.back = QPushButton("Back")
        self.back.clicked.connect(lambda: self.go(self.stack.currentIndex() - 1))
        self.next = QPushButton("Next")
        self.next.setObjectName("primary")
        self.next.setMinimumWidth(170)
        self.next.clicked.connect(self.forward)
        foot.addWidget(self.back)
        foot.addStretch()
        foot.addWidget(self.next)
        rl.addLayout(foot)
        lay.addWidget(right, 1)
        self.go(0)
        if self.auto_update and update.auto_enabled():
            QTimer.singleShot(1500, self.check_updates)

    # ---- updates ----
    auto_update = True          # the tests switch this off so they never touch the network

    def check_updates(self, manual: bool = False):
        if self._upd is not None:
            return
        blank = {"ok": False, "newer": False, "current": APP_VERSION, "version": "", "notes": "", "page": update.PAGE,
                 "asset_url": "", "asset_name": "", "asset_size": 0, "sha256": "", "error": ""}
        self._upd = Worker(lambda cancel, progress, log: update.check())
        self._upd.finished_ok.connect(lambda info: self._update_result(info, manual))
        self._upd.failed.connect(lambda msg: self._update_result({**blank, "error": msg}, manual))
        self._upd.start()

    def _update_result(self, info: dict, manual: bool):
        self._upd = None
        self.update_info = info
        if info["ok"] and info["newer"]:
            self.update_btn.setText(f"Update available: {info['version']}")
            self.update_btn.show()
        if manual:
            self.show_update()

    def show_update(self):
        if self.update_info:
            from .ui_update import UpdateDialog
            UpdateDialog(self, self.update_info).exec()

    def about(self):
        folder = os.path.join(base_dir(), "tools")
        if Message.ask(
                self, "info", f"{APP_NAME} {APP_VERSION}",
                "A guided tool for getting files back from failing USB sticks and external drives.<br><br>"
                "It works with these free, open-source engines, which are included unmodified under their "
                "own licences:<br>"
                "• <b>smartmontools</b> (GPL) — drive health records<br>"
                "• <b>The Sleuth Kit</b> (IPL/CPL) — reads damaged file systems directly<br>"
                "• <b>TestDisk &amp; PhotoRec</b> (GPL) — deep scan and partition repair<br>"
                "• Imaging method after <b>GNU ddrescue</b><br><br>"
                "No recovery tool can promise results. If the data is irreplaceable and the drive is "
                "physically failing, a professional recovery laboratory is the safest choice.",
                ok="Show licence files", cancel="Close"):
            open_folder(folder)

    def refresh_disk(self) -> bool:
        """Re-read the list of drives after something changed, keeping the same drive selected."""
        s = self.session
        old = s.disk
        s.inv = devices.scan()
        self.pages[0].loaded = False
        fresh = next((d for d in s.inv.disks if d.number == old.number and d.size == old.size
                      and d.name == old.name), None) if old and not old.is_image else None
        if fresh:
            s.disk = fresh
        return bool(fresh)

    def show_hidden(self, tab: int | None = None):
        from .ui_hidden import HiddenDialog
        dlg = HiddenDialog(self)
        if tab is not None:
            dlg.tabs.setCurrentIndex(tab)
        dlg.exec()

    def assign_letter(self):
        s = self.session
        r = repair.assign_letters(s.disk.number)
        self.refresh_disk()
        if r["ok"]:
            Message.ask(self, "ok", "The drive now has a letter",
                        f"It appears in File Explorer as {', '.join(x + ':' for x in r['letters'])}. "
                        "The checks will now run again.")
            self.go(1)
            self.pages[1].start()
        else:
            Message.ask(self, "bad", "A drive letter could not be assigned",
                        (r["error"] or "Windows did not accept the request.") + "<br><br>Try unplugging the drive "
                        "and plugging it back in.")

    def elevate(self):
        if relaunch_as_admin():
            QApplication.quit()
        else:
            Message.ask(self, "info", "Still running with standard rights",
                        "Administrator access was not granted, so the program will carry on with the checks "
                        "that do not need it.")

    def forward(self):
        i = self.stack.currentIndex()
        if i == len(self.pages) - 1:
            self.close()
        else:
            self.go(i + 1)

    def go(self, index: int):
        index = max(0, min(len(self.pages) - 1, index))
        self.stack.setCurrentIndex(index)
        page = self.pages[index]
        self.h1.setText(page.title)
        self.lead.setText(page.lead)
        page.enter()
        self.update_nav()

    def update_nav(self):
        i = self.stack.currentIndex()
        page = self.pages[i]
        for n, lb in enumerate(self.nav):
            lb.setProperty("state", "current" if n == i else ("done" if n < i else ""))
            lb.setText(f"{'✓' if n < i else n + 1}   {self.NAV[n]}")
            restyle(lb)
        self.back.setVisible(i > 0)
        self.next.setText(page.next_label)
        self.next.setEnabled(page.can_next())


def main(argv: list[str]) -> int:
    app = QApplication(argv)
    app.setApplicationName(APP_NAME)
    app.setStyleSheet(STYLE)
    app.setWindowIcon(QIcon(os.path.join(base_dir(), "assets", "DataRecover.ico")))
    if not is_admin() and "--no-elevate" not in argv:
        if Message.ask(None, "info", "Administrator rights recommended",
                       "To diagnose a failing drive properly and reach files Windows cannot open, this program "
                       "needs to read the drive directly, which Windows only allows for administrators."
                       "<br><br>Nothing is ever written to your drive without a clear warning first.",
                       ok="Restart as administrator", cancel="Continue with basic checks only"):
            if relaunch_as_admin():
                return 0
    win = MainWindow()
    win.show()
    return app.exec()
