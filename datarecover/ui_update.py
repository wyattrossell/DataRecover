"""The update window: says whether a newer version exists and offers to install it."""
from __future__ import annotations

import os
import sys

from PySide6.QtCore import QUrl
from PySide6.QtGui import QDesktopServices
from PySide6.QtWidgets import QApplication, QCheckBox, QDialog, QHBoxLayout, QPlainTextEdit, QPushButton, QVBoxLayout

from . import update
from .ui_widgets import Message, TaskDialog, chip, label
from .util import APP_NAME, human


class UpdateDialog(QDialog):
    def __init__(self, parent, info: dict):
        super().__init__(parent)
        self.info = info
        self.setWindowTitle(f"{APP_NAME} updates")
        self.setModal(True)
        self.setMinimumWidth(560)
        lay = QVBoxLayout(self)
        lay.setContentsMargins(26, 24, 26, 20)
        lay.setSpacing(12)
        newer = info["ok"] and info["newer"]
        if newer:
            lay.addWidget(chip("UPDATE AVAILABLE", "info"))
            lay.addWidget(label(f"Version {info['version']} is available", "h1"))
            lay.addWidget(label(f"You are using version {info['current']}. Updating keeps your saved recovery "
                                "session; it only replaces the program itself."))
            if info["notes"]:
                lay.addWidget(label("WHAT IS NEW", "label"))
                notes = QPlainTextEdit(info["notes"])
                notes.setReadOnly(True)
                notes.setStyleSheet("font-family:'Segoe UI'; font-size:10pt;")
                notes.setMaximumHeight(170)
                lay.addWidget(notes)
            if info["asset_url"]:
                size = f" ({human(info['asset_size'])})" if info["asset_size"] else ""
                lay.addWidget(label(f"The installer{size} is downloaded from the project's GitHub page and checked "
                                    "before it runs. Windows will ask for permission to install it.", "small"))
                if getattr(sys, "frozen", False) and not os.path.exists(
                        os.path.join(os.path.dirname(sys.executable), "unins000.exe")):
                    lay.addWidget(label("You are running a stand-alone copy. The update installs the program on "
                                        "this computer; afterwards start it from the Start menu instead of this copy.",
                                        "small"))
            else:
                lay.addWidget(label("This release has no installer attached, so it has to be downloaded from its "
                                    "web page.", "small"))
        elif info["ok"]:
            lay.addWidget(label("You have the latest version", "h1"))
            lay.addWidget(label(f"{APP_NAME} {info['current']} is up to date."
                                + ("" if info["version"] else " No newer release has been published.")))
        else:
            lay.addWidget(label("The update check could not be completed", "h1"))
            lay.addWidget(label("The program could not reach GitHub to look for a newer version. This does not "
                                "affect recovery in any way; check the internet connection and try again later."
                                + (f"\n\nDetails: {info['error']}" if info["error"] else "")))
        self.auto = QCheckBox(f"Check for updates automatically when {APP_NAME} starts")
        self.auto.setChecked(update.auto_enabled())
        self.auto.toggled.connect(update.set_auto)
        lay.addWidget(self.auto)
        lay.addWidget(label("The check only asks GitHub for the list of releases. Nothing about you, this computer "
                            "or your drives is sent.", "small"))
        row = QHBoxLayout()
        row.addStretch()
        close = QPushButton("Not now" if newer else "Close")
        close.clicked.connect(self.reject)
        row.addWidget(close)
        if newer:
            page = QPushButton("Open the download page")
            page.clicked.connect(self.open_page)
            row.addWidget(page)
            if info["asset_url"]:
                go = QPushButton("Download and install")
                go.setObjectName("primary")
                go.clicked.connect(self.install)
                row.addWidget(go)
            else:
                page.setObjectName("primary")
        lay.addLayout(row)

    def open_page(self):
        QDesktopServices.openUrl(QUrl(self.info["page"]))
        self.accept()

    def install(self):
        dlg = TaskDialog(self, "Downloading the update", f"Fetching {self.info['asset_name']} from GitHub.",
                         lambda cancel, progress, log: update.download(self.info, cancel, progress),
                         stop_note="You can stop the download; nothing is installed until it has finished and "
                                   "been checked.")
        dlg.exec()
        r = dlg.result or {"ok": False, "cancelled": False, "error": dlg.error}
        if r.get("cancelled"):
            return
        if not r["ok"]:
            if Message.ask(self, "bad", "The update could not be downloaded",
                           (r.get("error") or "Unknown error.") + "<br><br>You can download it yourself from the "
                           "project's page instead.", ok="Open the download page", cancel="Close"):
                self.open_page()
            return
        if not Message.ask(self, "ok", "The update is ready to install",
                           f"{APP_NAME} will now close and the installer will start. Windows will ask for "
                           "permission. Open the program again afterwards; a recovery in progress can be continued "
                           "from the first screen.", ok="Install now", cancel="Later"):
            return
        try:
            os.startfile(r["path"])
        except OSError as e:
            Message.ask(self, "bad", "The installer could not be started", e.strerror or str(e))
            return
        self.accept()
        QApplication.quit()
