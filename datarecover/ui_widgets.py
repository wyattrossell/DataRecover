"""Look and feel, shared widgets, the progress dialog and the two-step erase confirmation."""
from __future__ import annotations

import threading
import traceback

from PySide6.QtCore import Qt, QThread, QTimer, Signal
from PySide6.QtWidgets import (QCheckBox, QComboBox, QDialog, QFrame, QHBoxLayout, QLabel, QLineEdit,
                               QPlainTextEdit, QProgressBar, QPushButton, QSizePolicy, QVBoxLayout, QWidget)

from .util import duration, human

INK = "#1B2433"
MUTED = "#5E6B7D"
LINE = "#E1E5EC"
BG = "#F4F6F9"
ACCENT = "#1F5FD1"
GOOD = "#1A7F4B"
WARN = "#A85F00"
BAD = "#C0392B"
TINT = {"ok": ("#E8F5EE", GOOD), "info": ("#EAF1FD", ACCENT), "warn": ("#FFF4E0", WARN), "bad": ("#FDECEA", BAD),
        "skip": ("#EEF0F4", MUTED), "run": ("#EAF1FD", ACCENT), "wait": ("#EEF0F4", MUTED)}

STYLE = f"""
* {{ font-family: 'Segoe UI'; font-size: 10pt; color: {INK}; }}
QMainWindow, QDialog, #content {{ background: {BG}; }}
#sidebar {{ background: #152238; }}
#sidebar QLabel {{ color: #C9D3E3; background: transparent; }}
#brand {{ color: white; font-size: 15pt; font-weight: 600; }}
#brandSub {{ color: #8FA0BA; font-size: 9pt; }}
#navItem {{ color: #9FB0CA; font-size: 10.5pt; padding: 9px 12px; border-radius: 8px; }}
#navItem[state="current"] {{ color: white; background: #24365A; font-weight: 600; }}
#navItem[state="done"] {{ color: #CFE6DA; }}
#h1 {{ font-size: 19pt; font-weight: 600; }}
#h2 {{ font-size: 12pt; font-weight: 600; }}
#lead {{ color: {MUTED}; font-size: 10.5pt; }}
#muted {{ color: {MUTED}; }}
#small {{ color: {MUTED}; font-size: 9pt; }}
#label {{ color: {MUTED}; font-size: 8.5pt; font-weight: 600; }}
#card {{ background: white; border: 1px solid {LINE}; border-radius: 12px; }}
#card[selected="true"] {{ border: 2px solid {ACCENT}; background: #F5F9FF; }}
#card[recommended="true"] {{ border: 2px solid {ACCENT}; }}
#card[disabled="true"] {{ background: #FAFBFC; }}
#card QLabel {{ background: transparent; }}
QPushButton {{ background: white; border: 1px solid #C9D0DB; border-radius: 8px; padding: 7px 16px; }}
QPushButton:hover {{ background: #F1F4F8; }}
QPushButton:disabled {{ color: #A4ADBA; background: #F3F5F8; border-color: {LINE}; }}
QPushButton#primary {{ background: {ACCENT}; color: white; border: 1px solid {ACCENT}; font-weight: 600; }}
QPushButton#primary:hover {{ background: #1A52B8; }}
QPushButton#primary:disabled {{ background: #A9C0EA; border-color: #A9C0EA; color: white; }}
QPushButton#danger {{ background: {BAD}; color: white; border: 1px solid {BAD}; font-weight: 600; }}
QPushButton#danger:hover {{ background: #A93226; }}
QPushButton#danger:disabled {{ background: #E6B0AA; border-color: #E6B0AA; color: white; }}
QPushButton#link {{ border: none; background: transparent; color: {ACCENT}; padding: 2px 0; text-align: left; }}
QPushButton#link:hover {{ text-decoration: underline; }}
QPushButton#sideBtn {{ background: #24365A; color: white; border: 1px solid #34497A; }}
QPushButton#sideBtn:hover {{ background: #2D4372; }}
QProgressBar {{ border: none; background: #E3E8F0; border-radius: 5px; height: 10px; text-align: center; }}
QProgressBar::chunk {{ background: {ACCENT}; border-radius: 5px; }}
QPlainTextEdit {{ background: white; border: 1px solid {LINE}; border-radius: 8px; font-family: Consolas; font-size: 9pt; }}
QLineEdit, QComboBox {{ background: white; border: 1px solid #C9D0DB; border-radius: 8px; padding: 6px 8px; }}
QScrollArea {{ border: none; background: transparent; }}
QScrollBar:vertical {{ background: transparent; width: 10px; margin: 2px; }}
QScrollBar::handle:vertical {{ background: #C5CCD8; border-radius: 4px; min-height: 30px; }}
QScrollBar::add-line:vertical, QScrollBar::sub-line:vertical {{ height: 0; }}
QCheckBox {{ spacing: 8px; }}
QTabWidget::pane {{ border: none; border-top: 1px solid {LINE}; }}
QTabBar::tab {{ background: transparent; color: {MUTED}; padding: 8px 18px; font-weight: 600;
               border: none; border-bottom: 3px solid transparent; }}
QTabBar::tab:selected {{ color: {ACCENT}; border-bottom: 3px solid {ACCENT}; }}
QTabBar::tab:hover {{ color: {INK}; }}
"""


def label(text="", name="", wrap=True) -> QLabel:
    lb = QLabel(text)
    lb.setWordWrap(wrap)
    lb.setTextInteractionFlags(Qt.TextSelectableByMouse)
    if name:
        lb.setObjectName(name)
    return lb


def restyle(w: QWidget):
    w.style().unpolish(w)
    w.style().polish(w)


def chip(text: str, kind: str) -> QLabel:
    bg, fg = TINT.get(kind, TINT["skip"])
    lb = QLabel(text)
    lb.setStyleSheet(f"background:{bg}; color:{fg}; border-radius:9px; padding:2px 10px; font-size:8.5pt; font-weight:600;")
    lb.setSizePolicy(QSizePolicy.Maximum, QSizePolicy.Maximum)
    return lb


def badge(text: str, kind: str, size: int = 26) -> QLabel:
    bg, fg = TINT.get(kind, TINT["skip"])
    lb = QLabel(text)
    lb.setFixedSize(size, size)
    lb.setAlignment(Qt.AlignCenter)
    lb.setStyleSheet(f"background:{bg}; color:{fg}; border-radius:{size // 2}px; font-weight:700; font-size:10pt;")
    return lb


GLYPH = {"ok": "✓", "bad": "!", "warn": "!", "info": "i", "skip": "–", "run": "…", "wait": "·"}


class Card(QFrame):
    clicked = Signal()

    def __init__(self, margins=(18, 16, 18, 16), spacing=8):
        super().__init__()
        self.setObjectName("card")
        self.body = QVBoxLayout(self)
        self.body.setContentsMargins(*margins)
        self.body.setSpacing(spacing)

    def mousePressEvent(self, e):
        self.clicked.emit()
        super().mousePressEvent(e)

    def flag(self, name: str, on: bool):
        self.setProperty(name, "true" if on else "false")
        restyle(self)


def banner(kind: str, title: str, text: str) -> QFrame:
    bg, fg = TINT[kind]
    f = QFrame()
    f.setStyleSheet(f"QFrame {{ background:{bg}; border:1px solid {fg}33; border-radius:12px; }} "
                    f"QLabel {{ background:transparent; border:none; }}")
    lay = QVBoxLayout(f)
    lay.setContentsMargins(18, 14, 18, 14)
    lay.setSpacing(4)
    t = label(title)
    t.setStyleSheet(f"color:{fg}; font-weight:600; font-size:11.5pt;")
    lay.addWidget(t)
    if text:
        lay.addWidget(label(text))
    return f


# ------------------------------------------------------------------------------------------------
class Worker(QThread):
    progress = Signal(dict)
    log = Signal(str)
    finished_ok = Signal(object)
    failed = Signal(str)

    _alive: set = set()     # Qt aborts the program if a thread object is discarded while still running

    def __init__(self, fn):
        super().__init__()
        self.fn = fn
        self.cancel = threading.Event()
        Worker._alive.add(self)
        self.finished.connect(lambda: Worker._alive.discard(self))

    def run(self):
        try:
            result = self.fn(self.cancel, self.progress.emit, self.log.emit)
            self.finished_ok.emit(result)
        except Exception as e:  # shown to the user rather than crashing the app
            traceback.print_exc()
            self.failed.emit(f"{type(e).__name__}: {e}")


class TaskDialog(QDialog):
    """Runs one long job with a progress bar, live figures and a Stop button."""

    def __init__(self, parent, title: str, intro: str, fn, can_stop=True, stop_note="", show_log=False):
        super().__init__(parent)
        self.setWindowTitle(title)
        self.setModal(True)
        self.setMinimumWidth(620)
        self.setWindowFlag(Qt.WindowCloseButtonHint, False)
        self.result = None
        self.error = ""
        lay = QVBoxLayout(self)
        lay.setContentsMargins(26, 24, 26, 22)
        lay.setSpacing(12)
        lay.addWidget(label(title, "h2"))
        lay.addWidget(label(intro, "muted"))
        self.bar = QProgressBar()
        self.bar.setTextVisible(False)
        self.bar.setRange(0, 0)
        lay.addWidget(self.bar)
        self.phase = label("Starting…")
        self.phase.setStyleSheet("font-weight:600;")
        lay.addWidget(self.phase)
        self.stats = label("", "muted")
        lay.addWidget(self.stats)
        self.logbox = QPlainTextEdit()
        self.logbox.setReadOnly(True)
        self.logbox.setMinimumHeight(170)
        self.logbox.setVisible(show_log)
        lay.addWidget(self.logbox)
        if stop_note:
            lay.addWidget(label(stop_note, "small"))
        row = QHBoxLayout()
        row.addStretch()
        self.stop = QPushButton("Stop")
        self.stop.setVisible(can_stop)
        self.stop.clicked.connect(self._stop)
        row.addWidget(self.stop)
        lay.addLayout(row)

        self.worker = Worker(fn)
        self.worker.progress.connect(self._progress)
        self.worker.log.connect(self._log)
        self.worker.finished_ok.connect(self._done)
        self.worker.failed.connect(self._failed)
        QTimer.singleShot(0, self.worker.start)

    def _stop(self):
        self.stop.setEnabled(False)
        self.stop.setText("Stopping…")
        self.phase.setText("Stopping safely. This can take a moment if the drive is slow to respond…")
        self.worker.cancel.set()

    def _log(self, line: str):
        self.logbox.setVisible(True)
        self.logbox.appendPlainText(line)

    def _progress(self, info: dict):
        frac = info.get("fraction")
        if frac is None:
            self.bar.setRange(0, 0)
        else:
            self.bar.setRange(0, 1000)
            self.bar.setValue(int(max(0.0, min(1.0, frac)) * 1000))
        if info.get("phase"):
            self.phase.setText(info["phase"])
        bits = []
        if "good" in info:
            bits.append(f"{human(info['good'])} of {human(info['size'])} copied")
            if info.get("bad"):
                bits.append(f"{human(info['bad'])} unreadable")
            if info.get("rate"):
                bits.append(f"{human(info['rate'])}/s")
            if info.get("eta") is not None and info.get("pending"):
                bits.append(f"about {duration(info['eta'])} left")
        else:
            if "files_found" in info:
                bits.append(f"{info['files_found']:,} files found so far")
            if "files" in info:
                n = f"{info['files']:,}"
                bits.append(f"{n} of {info['total_files']:,} files" if info.get("total_files") else f"{n} files recovered")
            if info.get("bytes"):
                bits.append(human(info["bytes"]) + (f" of {human(info['total_bytes'])}" if info.get("total_bytes") else ""))
            if info.get("current"):
                bits.append(info["current"][-70:])
            if info.get("text"):
                bits.append(info["text"])
        self.stats.setText("   ·   ".join(bits))

    def _done(self, result):
        self.result = result
        self.accept()

    def _failed(self, message: str):
        self.error = message
        self.reject()

    def keyPressEvent(self, e):
        if e.key() != Qt.Key_Escape:
            super().keyPressEvent(e)


# ------------------------------------------------------------------------------------------------
class Message(QDialog):
    """A clear, roomy message box with custom button wording."""

    def __init__(self, parent, kind: str, title: str, text: str, ok="OK", cancel: str | None = None, danger=False):
        super().__init__(parent)
        self.setWindowTitle(title)
        self.setModal(True)
        self.setMinimumWidth(520)
        self.setMaximumWidth(640)
        lay = QVBoxLayout(self)
        lay.setContentsMargins(26, 24, 26, 20)
        lay.setSpacing(14)
        head = QHBoxLayout()
        head.setSpacing(12)
        head.addWidget(badge(GLYPH.get(kind, "i"), kind, 30), 0, Qt.AlignTop)
        head.addWidget(label(title, "h2"), 1)
        lay.addLayout(head)
        body = label(text)
        body.setTextFormat(Qt.RichText)
        lay.addWidget(body)
        row = QHBoxLayout()
        row.addStretch()
        if cancel:
            c = QPushButton(cancel)
            c.clicked.connect(self.reject)
            row.addWidget(c)
        b = QPushButton(ok)
        b.setObjectName("danger" if danger else "primary")
        b.setDefault(not danger)
        b.clicked.connect(self.accept)
        row.addWidget(b)
        lay.addLayout(row)

    @staticmethod
    def ask(parent, kind, title, text, ok="OK", cancel=None, danger=False) -> bool:
        return Message(parent, kind, title, text, ok, cancel, danger).exec() == QDialog.Accepted


class EraseStepOne(QDialog):
    """Warning 1 of 2: spell out the consequences and collect explicit acknowledgements."""

    def __init__(self, parent, drive_title: str, drive_sub: str, recovered_summary: str, physical: bool, size: int):
        super().__init__(parent)
        self.setWindowTitle("Erase and format — warning 1 of 2")
        self.setModal(True)
        self.setMinimumWidth(600)
        lay = QVBoxLayout(self)
        lay.setContentsMargins(26, 24, 26, 20)
        lay.setSpacing(12)
        lay.addWidget(chip("WARNING 1 OF 2", "bad"))
        lay.addWidget(label("Erase everything on this drive?", "h1"))
        card = Card()
        card.body.addWidget(label(drive_title, "h2"))
        card.body.addWidget(label(drive_sub, "muted"))
        lay.addWidget(card)
        lay.addWidget(label(
            "<b>Formatting permanently destroys every file on the drive</b>, including any files that have not "
            "been recovered yet. After formatting, further recovery from this drive becomes much harder or "
            "impossible.<br><br>" + recovered_summary))
        if physical:
            lay.addWidget(banner("warn", "This drive showed signs of physical failure",
                                 "Formatting does not fix worn-out or damaged hardware. Even if the format "
                                 "succeeds, do not trust this drive with anything important again."))
        self.c1 = QCheckBox("I have opened several of my recovered files and checked that they work.")
        self.c2 = QCheckBox("I understand that everything on this drive will be permanently erased.")
        lay.addWidget(self.c1)
        lay.addWidget(self.c2)

        opts = QHBoxLayout()
        opts.setSpacing(10)
        self.fs = QComboBox()
        if size <= 32 * 1024 ** 3:
            self.fs.addItem("FAT32 — works in almost every device", "FAT32")
        self.fs.addItem("exFAT — best for USB drives, large files, Windows and Mac", "exFAT")
        self.fs.addItem("NTFS — best for Windows-only external hard drives", "NTFS")
        self.name = QLineEdit("USB DRIVE")
        self.name.setMaxLength(11)
        self.name.setFixedWidth(140)
        opts.addWidget(label("Format as", "muted", wrap=False))
        opts.addWidget(self.fs, 1)
        opts.addWidget(label("Name", "muted", wrap=False))
        opts.addWidget(self.name)
        lay.addLayout(opts)
        self.full = QCheckBox("Thorough format: test the whole drive for bad areas (much slower, recommended "
                              "if the drive had errors)")
        lay.addWidget(self.full)
        self.cap = QCheckBox("Test the drive's true capacity first (detects counterfeit drives; takes a few minutes)")
        self.cap.setChecked(size > 32 * 1024 ** 3)
        lay.addWidget(self.cap)

        row = QHBoxLayout()
        row.addStretch()
        cancel = QPushButton("Cancel — keep the drive as it is")
        cancel.setDefault(True)
        cancel.clicked.connect(self.reject)
        self.go = QPushButton("Continue to final warning")
        self.go.setObjectName("danger")
        self.go.setEnabled(False)
        self.go.clicked.connect(self.accept)
        row.addWidget(cancel)
        row.addWidget(self.go)
        lay.addLayout(row)
        for c in (self.c1, self.c2):
            c.toggled.connect(lambda: self.go.setEnabled(self.c1.isChecked() and self.c2.isChecked()))


class EraseStepTwo(QDialog):
    """Warning 2 of 2: typed confirmation plus a short enforced pause."""

    WORD = "ERASE"

    def __init__(self, parent, drive_title: str, drive_sub: str, fs: str):
        super().__init__(parent)
        self.setWindowTitle("Erase and format — warning 2 of 2")
        self.setModal(True)
        self.setMinimumWidth(560)
        self.remaining = 5
        lay = QVBoxLayout(self)
        lay.setContentsMargins(26, 24, 26, 20)
        lay.setSpacing(12)
        lay.addWidget(chip("FINAL WARNING — 2 OF 2", "bad"))
        lay.addWidget(label("This cannot be undone", "h1"))
        lay.addWidget(label(
            f"You are about to erase <b>{drive_title}</b> ({drive_sub}) and format it as {fs}.<br><br>"
            f"Make sure this is the right drive. To go ahead, type the word <b>{self.WORD}</b> below."))
        self.edit = QLineEdit()
        self.edit.setPlaceholderText(f"Type {self.WORD} to confirm")
        lay.addWidget(self.edit)
        row = QHBoxLayout()
        row.addStretch()
        cancel = QPushButton("Cancel — do not erase")
        cancel.setDefault(True)
        cancel.clicked.connect(self.reject)
        self.go = QPushButton()
        self.go.setObjectName("danger")
        self.go.setAutoDefault(False)
        self.go.clicked.connect(self.accept)
        row.addWidget(cancel)
        row.addWidget(self.go)
        lay.addLayout(row)
        self.edit.textChanged.connect(self._update)
        self.timer = QTimer(self)
        self.timer.timeout.connect(self._tick)
        self.timer.start(1000)
        self._update()

    def _tick(self):
        self.remaining -= 1
        if self.remaining <= 0:
            self.timer.stop()
        self._update()

    def _update(self):
        typed = self.edit.text().strip() == self.WORD
        self.go.setEnabled(typed and self.remaining <= 0)
        self.go.setText("Erase and format now" if self.remaining <= 0 else f"Erase and format ({self.remaining})")
