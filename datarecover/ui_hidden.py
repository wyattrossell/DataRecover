"""The "hidden items" window: what File Explorer is not showing on this drive, where it is, and
ways to get at it (open it, copy it somewhere safe, or make it visible again)."""
from __future__ import annotations

import os

from PySide6.QtCore import Qt
from PySide6.QtWidgets import (QDialog, QHBoxLayout, QHeaderView, QPushButton, QTabWidget, QTreeWidget,
                               QTreeWidgetItem, QVBoxLayout, QWidget)

from . import fsrecover, hidden, repair
from .ui_widgets import Card, Message, TaskDialog, banner, chip, label
from .util import free_space, human, is_admin

HIDDEN_DIR = "5 - Hidden items"
KIND_TINT = {"hidden_type": "warn", "no_letter": "info", "foreign": "info", "unmapped": "warn", "system": "skip",
             "gap": "skip"}


class HiddenDialog(QDialog):
    def __init__(self, win):
        super().__init__(win)
        from .ui_main import VScroll
        self.win, self.s, self.rp = win, win.session, win.pages[2]
        self.setWindowTitle("Hidden items on this drive")
        self.setModal(True)
        self.resize(1000, 700)
        lay = QVBoxLayout(self)
        lay.setContentsMargins(24, 22, 24, 18)
        lay.setSpacing(10)
        lay.addWidget(label("Hidden items on this drive", "h1"))
        lay.addWidget(label("Things that are on the drive but that File Explorer does not show. Looking at them and "
                            "copying them out is always safe; anything that changes the drive says so first.", "lead"))
        self.tabs = QTabWidget()
        self.files_tab = QWidget()
        self.files_lay = QVBoxLayout(self.files_tab)
        self.files_lay.setContentsMargins(0, 12, 0, 0)
        self.files_lay.setSpacing(10)
        self.parts_scroll = VScroll()
        self.parts_scroll.setWidgetResizable(True)
        self.parts_scroll.setHorizontalScrollBarPolicy(Qt.ScrollBarAlwaysOff)
        self.tabs.addTab(self.files_tab, "")
        self.tabs.addTab(self.parts_scroll, "")
        lay.addWidget(self.tabs, 1)
        row = QHBoxLayout()
        row.addStretch()
        close = QPushButton("Close")
        close.clicked.connect(self.accept)
        row.addWidget(close)
        lay.addLayout(row)
        self.tree: QTreeWidget | None = None
        self.build()
        d = self.s.diag
        if not (d.hidden_files or {}).get("items") and d.hidden_parts:
            self.tabs.setCurrentIndex(1)

    # ---- helpers ---------------------------------------------------------------------------------
    def _task(self, title, intro, fn, **kw):
        dlg = TaskDialog(self, title, intro, fn, **kw)
        dlg.exec()
        if dlg.error:
            Message.ask(self, "bad", "That did not work", dlg.error)
            return None
        return dlg.result

    def _dest(self, need: int = 0) -> str:
        """The safe folder for anything copied out from here ('' if the user backed out)."""
        if not self.s.dest:
            self.s.dest = self.rp.default_dest()
        if not self.rp.dest_ok(need):
            return ""
        return os.path.join(self.s.dest, HIDDEN_DIR)

    def _record(self, files: int, size: int, outdir: str, what: str):
        old = self.s.results.get("hidden", {})
        total = old.get("files", 0) + files
        self.s.results["hidden"] = {"files": total, "bytes": old.get("bytes", 0) + size, "outdir": outdir,
                                    "summary": f"Copied {total:,} hidden file{'s' if total != 1 else ''} to a safe "
                                               f"folder ({what})."}
        from . import store
        store.save(self.s)

    def _writable(self) -> tuple[bool, str]:
        disk, d = self.s.disk, self.s.diag
        if disk.is_image:
            return False, "Not available for image files."
        if disk.read_only:
            return False, "The drive is read-only, so nothing on it can be changed."
        if d.physical:
            return False, "Switched off because the drive is failing: copy the items out instead of changing the drive."
        return True, ""

    def build(self):
        self.build_files()
        self.build_parts()
        d = self.s.diag
        n_files = len((d.hidden_files or {}).get("items", []))
        self.tabs.setTabText(0, f"Files and folders ({n_files:,})")
        self.tabs.setTabText(1, f"Partitions ({len(d.hidden_parts)})")

    # ---- files and folders -----------------------------------------------------------------------
    def build_files(self):
        from .ui_main import breakable, clear_layout, link
        lay = self.files_lay
        clear_layout(lay)
        self.tree = None
        d, disk = self.s.diag, self.s.disk
        found = d.hidden_files
        if found is None:
            if disk.is_image:
                text = ("Hidden files cannot be listed separately inside an image file. Step 3 recovers hidden files "
                        "along with all the others, and they are saved as ordinary visible files.")
            elif not d.readable_roots:
                text = ("Windows cannot open this drive, so its hidden files cannot be listed separately. Steps 3 "
                        "and 4 recover hidden files along with all the others, as ordinary visible files.")
            else:
                text = ("The search for hidden files was skipped because the drive is failing and every extra read "
                        "is a risk. Step 1 and Step 3 copy hidden files along with all the others.")
            lay.addWidget(banner("info", "Hidden files were not searched for", text))
            if d.readable_roots:
                go = QPushButton("Search for hidden files anyway")
                go.clicked.connect(self.rescan)
                lay.addWidget(go, 0, Qt.AlignLeft)
            lay.addStretch()
            return
        virus = found.get("virus")
        if virus:
            lay.addWidget(banner(
                "warn", "Your folders were hidden by a “shortcut virus”",
                f"{virus['folders']} of the hidden folders below are your real folders. The shortcuts with the same "
                "names at the top of the drive are fakes: do not open them. Copy the hidden folders to the safe "
                "location, or make them visible again, then have an antivirus program scan this drive and computer."))
        items = found["items"]
        note = (f"{len(items):,} hidden item{'s' if len(items) != 1 else ''} found."
                if items else "No hidden files or folders were found on this drive.")
        if found["housekeeping"]:
            note += (f" {found['housekeeping']:,} of Windows' own housekeeping items (such as “System Volume "
                     "Information”) are normal and are not listed.")
        lay.addWidget(label(note, "muted"))
        if found["partial"]:
            row = QHBoxLayout()
            row.addWidget(label("The quick search stopped before it had looked through the whole drive.", "small"), 1)
            more = QPushButton("Search the whole drive")
            more.clicked.connect(self.rescan)
            row.addWidget(more)
            lay.addLayout(row)
        if not items:
            lay.addStretch()
            return
        tree = QTreeWidget()
        tree.setColumnCount(4)
        tree.setHeaderLabels(["Name", "Where it is", "Size", "Why it is listed"])
        tree.setRootIsDecorated(False)
        tree.setUniformRowHeights(True)
        tree.setStyleSheet("QTreeWidget { background:white; border:1px solid #E1E5EC; border-radius:8px; } "
                           "QTreeWidget::item { padding:3px 0; }")
        for it in items:
            size = f"{it.files:,} file{'s' if it.files != 1 else ''} · {human(it.size)}" if it.is_dir else human(it.size)
            row = QTreeWidgetItem([("📁 " if it.is_dir else "") + it.name, it.folder, size, it.note])
            row.setCheckState(0, Qt.Unchecked if it.risky else Qt.Checked)
            row.setData(0, Qt.UserRole, it)
            for col in (0, 1, 3):
                row.setToolTip(col, it.path if col < 3 else it.note)
            tree.addTopLevelItem(row)
        head = tree.header()
        head.setStretchLastSection(True)
        head.setSectionResizeMode(0, QHeaderView.Interactive)
        tree.setColumnWidth(0, 250)
        tree.setColumnWidth(1, 230)
        tree.setColumnWidth(2, 150)
        tree.itemDoubleClicked.connect(lambda *_: self.open_item())
        lay.addWidget(tree, 1)
        self.tree = tree
        detail = label("", "small")
        lay.addWidget(detail)

        def describe(row, _old=None):
            it = row.data(0, Qt.UserRole) if row else None
            detail.setText(f"{breakable(it.path)}\n{it.note}." if it else "")

        tree.currentItemChanged.connect(describe)
        tree.setCurrentItem(tree.topLevelItem(0))

        ticks = QHBoxLayout()
        ticks.addWidget(link("Tick all", lambda: self._tick(True)))
        ticks.addWidget(link("Tick none", lambda: self._tick(False)))
        ticks.addStretch()
        lay.addLayout(ticks)
        row = QHBoxLayout()
        row.setSpacing(8)
        op = QPushButton("Open the highlighted item")
        op.clicked.connect(self.open_item)
        row.addWidget(op)
        row.addStretch()
        can, why = self._writable()
        show = QPushButton("Make ticked items visible on the drive…")
        show.setEnabled(can)
        show.setToolTip(why)
        show.clicked.connect(self.unhide)
        row.addWidget(show)
        copy = QPushButton("Copy ticked items to the safe location")
        copy.setObjectName("primary")
        copy.clicked.connect(self.copy_out)
        row.addWidget(copy)
        lay.addLayout(row)
        if not can:
            lay.addWidget(label(why, "small"))

    def _tick(self, on: bool):
        for i in range(self.tree.topLevelItemCount()):
            self.tree.topLevelItem(i).setCheckState(0, Qt.Checked if on else Qt.Unchecked)

    def ticked(self) -> list:
        if self.tree is None:
            return []
        rows = (self.tree.topLevelItem(i) for i in range(self.tree.topLevelItemCount()))
        return [r.data(0, Qt.UserRole) for r in rows if r.checkState(0) == Qt.Checked]

    def open_item(self):
        row = self.tree.currentItem() if self.tree else None
        if row is None:
            return
        it = row.data(0, Qt.UserRole)
        if it.risky:
            Message.ask(self, "warn", "This item was not opened",
                        f"“{it.name}” is a program, script or shortcut that someone or something has hidden. "
                        "Opening it would run it, and hidden programs on USB drives are a common way for viruses "
                        "to spread.<br><br>If you are sure it is yours, copy it to the safe location and have an "
                        "antivirus program check it first.")
            return
        try:
            os.startfile(it.path)
        except OSError as e:
            Message.ask(self, "bad", "It could not be opened", e.strerror or str(e))

    def rescan(self, quick: bool = False):
        roots = list(self.s.diag.readable_roots)
        r = self._task("Looking for hidden files and folders", "Reading the names of the files on the drive. Nothing "
                                                               "is changed.",
                       lambda cancel, progress, log: hidden.scan_files(roots, cancel, progress, budget=15 if quick else 0),
                       stop_note="You can stop at any time; what has been found so far is kept.")
        if r is not None:
            self.s.diag.hidden_files = r
            self.build()

    def copy_out(self):
        items = self.ticked()
        if not items:
            Message.ask(self, "info", "Nothing is ticked", "Tick the items you want to copy first.")
            return
        risky = [i for i in items if i.risky]
        if risky and not Message.ask(
                self, "warn", "Some ticked items are hidden programs",
                f"{len(risky)} of the ticked items are hidden programs, scripts or shortcuts, which may be part of "
                "a virus. Copying them is harmless as long as you do not open them.", ok="Copy them too",
                cancel="Go back"):
            return
        base = self._dest(sum(i.size for i in items))
        if not base:
            return
        out = os.path.join(base, "Hidden files and folders")
        r = self._task("Copying hidden items", "Copying the hidden items to the safe location, where they will be "
                                               "ordinary visible files.",
                       lambda cancel, progress, log: hidden.copy_out(items, out, cancel, progress),
                       stop_note="You can stop at any time. Files already copied are kept.")
        if r is None:
            return
        self._record(r["files"], r["bytes"], base, "from hidden files, folders and partitions")
        text = f"{r['files']:,} files ({human(r['bytes'])}) were copied to:<br>{out}"
        if r["errors"]:
            text += f"<br><br>{len(r['errors']):,} items could not be read; the recovery steps can often get those back."
        from .ui_main import open_folder
        if Message.ask(self, "ok" if not r["errors"] else "warn", "Hidden items copied", text, ok="Open the folder",
                       cancel="Close"):
            open_folder(out)

    def unhide(self):
        items = self.ticked()
        if not items:
            Message.ask(self, "info", "Nothing is ticked", "Tick the items you want to make visible first.")
            return
        risky = [i for i in items if i.risky]
        text = (f"The “hidden” marking will be switched off for {len(items):,} item{'s' if len(items) != 1 else ''} "
                "so they show up in File Explorer again. The files themselves are not altered or moved.<br><br>"
                "<b>This is a small change to the drive.</b> If you still need to get deleted or damaged files "
                "back from it, finish the recovery steps first, or use “Copy to the safe location” instead, "
                "which changes nothing.")
        if risky:
            text += (f"<br><br><b>{len(risky)} of the ticked items are hidden programs or shortcuts.</b> Untick "
                     "them unless you know what they are.")
        if not Message.ask(self, "warn", "Make these items visible on the drive?", text, ok="Make them visible",
                           cancel="Cancel"):
            return
        r = self._task("Making items visible", "Switching off the “hidden” marking.",
                       lambda cancel, progress, log: hidden.unhide_files(items, cancel, progress), can_stop=False)
        if r is None:
            return
        msg = f"{r['done']:,} item{'s' if r['done'] != 1 else ''} now show up normally in File Explorer."
        if r["failed"]:
            msg += f"<br><br>{len(r['failed']):,} could not be changed (the drive may be write-protected)."
        if (self.s.diag.hidden_files or {}).get("virus"):
            msg += ("<br><br>The fake shortcuts are still on the drive. Have an antivirus program scan the drive; "
                    "it will remove them.")
        Message.ask(self, "ok" if not r["failed"] else "warn", "Done", msg)
        self.rescan(quick=True)

    # ---- partitions ------------------------------------------------------------------------------
    def build_parts(self):
        d, disk = self.s.diag, self.s.disk
        inner = QWidget()
        inner.setObjectName("content")
        col = QVBoxLayout(inner)
        col.setContentsMargins(0, 12, 6, 0)
        col.setSpacing(10)
        if not d.hidden_parts:
            if d.limited:
                text = "Restart as administrator (left panel of the main window) for a full check of the partition map."
            elif d.has("no_partition"):
                text = ("The partition map itself is missing, which is covered by the recovery steps: Step 3 finds "
                        "the file systems, and the repair options can rebuild the map.")
            else:
                text = "Every part of this drive is visible to Windows. No hidden partitions were found."
            col.addWidget(label(text, "muted"))
        if d.limited and d.hidden_parts:
            col.addWidget(banner("info", "Limited view", "Without administrator rights these areas can be listed "
                                                         "but not opened. Use “Restart as administrator” in the "
                                                         "main window."))
        for p in d.hidden_parts:
            card = Card()
            top = QHBoxLayout()
            top.setSpacing(8)
            top.addWidget(label(p.title, "h2"), 1)
            if p.fstype:
                top.addWidget(chip(p.fstype, "skip"))
            top.addWidget(chip(hidden.KIND_LABEL[p.kind], KIND_TINT[p.kind]))
            card.body.addLayout(top)
            card.body.addWidget(label("WHERE IT IS", "label"))
            card.body.addWidget(label(p.where(disk.sector)))
            card.body.addWidget(label("WHY YOU CANNOT SEE IT", "label"))
            card.body.addWidget(label(p.why))
            row = QHBoxLayout()
            row.setSpacing(8)
            if p.browsable:
                b = QPushButton("Look inside and copy files out…")
                if p.interesting:
                    b.setObjectName("primary")
                b.clicked.connect(lambda _=False, p=p: self.browse(p))
                row.addWidget(b)
            if p.can_letter:
                needs_change = bool(p.unhide_type or p.gpt_hidden)
                b = QPushButton("Unhide it and give it a drive letter…" if needs_change else "Give it a drive letter")
                can, why = self._writable() if needs_change else (is_admin(), "Needs administrator rights.")
                b.setEnabled(can)
                b.setToolTip("" if can else why)
                b.clicked.connect(lambda _=False, p=p: self.give_letter(p))
                row.addWidget(b)
            row.addStretch()
            if row.count() > 1:
                card.body.addLayout(row)
            elif p.kind not in ("gap", "system") or p.fstype:
                card.body.addWidget(label("This area cannot be opened from here.", "small"))
            col.addWidget(card)
        col.addStretch()
        self.parts_scroll.setWidget(inner)

    def browse(self, p: hidden.HiddenPart):
        s = self.s
        base = self._dest()
        if not base or not self.rp._direct_read_ok():
            return
        path, size, sector = s.source()
        fs = fsrecover.FoundFS(p.start, p.sectors, p.fstype)

        def look(cancel, progress, log):
            phase = f"Reading the index of the hidden area ({fs.title})"
            progress({"phase": phase, "fraction": None})
            top = fsrecover.top_level(path, fs, sector, cancel)
            tell = lambda count: progress({"phase": phase, "files_found": count, "fraction": None})  # noqa: E731
            existing = fsrecover.list_files(path, fs, sector, cancel, tell, "existing", top)
            gone = fsrecover.list_files(path, fs, sector, cancel, tell, "deleted", top)
            for f in existing:
                f.update(deleted=False, fs=0)
            for f in gone:
                f.update(deleted=True, fs=0)
            return {"files": existing + gone, "cancelled": cancel.is_set()}

        found = self._task("Looking inside the hidden area", "Reading this area's own list of files directly, without "
                                                             "going through Windows. Nothing is changed.", look,
                           stop_note="Nothing is copied yet. You will choose what to copy next.")
        if found is None or found["cancelled"]:
            return
        if not found["files"]:
            Message.ask(self, "info", "No files in this area", "The file system in this area is readable, but it "
                                                               "does not list any files.")
            return
        picked = self.rp.choose_files(found["files"], free_space(s.dest),
                                      lambda f, target: fsrecover.extract(path, fs, sector, f, target), "all",
                                      "These files are inside the hidden area.")
        if picked is None:
            return
        chosen = picked[0]
        out = os.path.join(base, f"Hidden partition at {human(p.start * sector)}".replace("/", "-"))

        def work(cancel, progress, log):
            keep = [f for f in chosen if not f["deleted"]]
            gone = [f for f in chosen if f["deleted"]]
            total = {"files": 0, "bytes": 0}
            for group, folder, deleted in ((keep, out, False), (gone, os.path.join(out, "Deleted files found"), True)):
                if group and not cancel.is_set():
                    r = fsrecover.recover_files(path, fs, group, folder, sector, cancel, lambda info: progress(
                        {**info, "phase": "Copying files out of the hidden area"}), deleted=deleted)
                    total["files"] += r["files"]
                    total["bytes"] += r["bytes"]
            return total

        r = self._task("Copying files out of the hidden area", "Copying the chosen files to the safe location, keeping "
                                                               "their names and folders.", work,
                       stop_note="You can stop at any time. Files already copied are kept.")
        if r is None:
            return
        if not r["files"]:
            Message.ask(self, "warn", "Nothing could be copied", "None of the chosen files could be read from this area.")
            return
        self._record(r["files"], r["bytes"], base, "from hidden files, folders and partitions")
        from .ui_main import open_folder
        if Message.ask(self, "ok", "Files copied out of the hidden area",
                       f"{r['files']:,} files ({human(r['bytes'])}) were copied to:<br>{out}", ok="Open the folder",
                       cancel="Close"):
            open_folder(out)

    def give_letter(self, p: hidden.HiddenPart):
        disk = self.s.disk
        change = bool(p.unhide_type or p.gpt_hidden)
        if change and not Message.ask(
                self, "warn", "Unhide this partition?",
                "To make Windows show this area, the “hidden” marking in the drive's partition map has to be "
                "switched off. That changes one small entry at the start of the drive; the files inside the area "
                "are not touched.<br><br>If a manufacturer's security or backup program relies on this area being "
                "hidden, that program may stop recognising it. “Look inside and copy files out” reaches the same "
                "files without changing anything.", ok="Unhide it", cancel="Cancel"):
            return
        if change:
            fn = lambda cancel, progress, log: repair.unhide_partition(disk.number, p.number, p.unhide_type, p.gpt_hidden)  # noqa: E731
        else:
            fn = lambda cancel, progress, log: repair.assign_letters(disk.number, p.number)  # noqa: E731
        r = self._task("Giving the partition a drive letter", "Asking Windows to show this area as a drive.", fn,
                       can_stop=False)
        if r is None:
            return
        self.win.refresh_disk()
        fresh = self._task("Checking the drive again", "Re-reading the partition map.",
                           lambda cancel, progress, log: hidden.find_partitions(self.s.disk, cancel), can_stop=False)
        if fresh is not None:
            self.s.diag.hidden_parts = fresh
        self.build()
        self.tabs.setCurrentIndex(1)
        if r["ok"] and r["letters"]:
            letter = r["letters"][0]
            from .ui_main import open_folder
            if Message.ask(self, "ok", "The partition now has a drive letter",
                           f"It appears in File Explorer as <b>{letter}:</b>.", ok=f"Open {letter}:", cancel="Close"):
                open_folder(f"{letter}:\\")
        else:
            Message.ask(self, "warn", "Windows would not show this partition",
                        (r["error"] or "Windows did not accept the request.") + "<br><br>You can still reach its "
                        "files with “Look inside and copy files out”, which does not depend on Windows.")
