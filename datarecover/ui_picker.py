"""Lets the user see what was found and choose which files to recover, with picture previews."""
from __future__ import annotations

import os
import tempfile

from PySide6.QtCore import QAbstractItemModel, QModelIndex, QSortFilterProxyModel, Qt
from PySide6.QtGui import QColor, QPixmap
from PySide6.QtWidgets import (QCheckBox, QDialog, QHBoxLayout, QHeaderView, QLabel, QLineEdit, QPushButton,
                               QSplitter, QTreeView, QVBoxLayout, QWidget)

from .carve import CATEGORIES
from .ui_widgets import BAD, MUTED, Card, Worker, label
from .util import human

PREVIEWABLE = {"jpg", "jpeg", "png", "gif", "bmp"}
PREVIEW_LIMIT = 40 * 1024 * 1024
UNCHECKED, PARTIAL, CHECKED = 0, 1, 2


class Node:
    __slots__ = ("name", "parent", "children", "index", "size", "file", "state", "count")

    def __init__(self, name, parent=None, file=None):
        self.name, self.parent, self.file = name, parent, file
        self.children: list[Node] = []
        self.index: dict[str, Node] = {}
        self.size = file["size"] if file else 0
        self.state = CHECKED
        self.count = 1 if file else 0

    def row(self) -> int:
        return self.parent.children.index(self) if self.parent else 0


def build_tree(files: list[dict]) -> Node:
    root = Node("")
    for f in files:
        node = root
        parts = [p for p in f["path"].split("/") if p]
        for part in parts[:-1]:
            child = node.index.get(part)
            if child is None:
                child = Node(part, node)
                node.index[part] = child
                node.children.append(child)
            node = child
        node.children.append(Node(parts[-1] if parts else "?", node, f))

    def finish(n: Node):
        if n.file:
            return
        for c in n.children:
            finish(c)
        n.children.sort(key=lambda c: (c.file is not None, c.name.lower()))
        n.size = sum(c.size for c in n.children)
        n.count = sum(c.count for c in n.children)
        n.index = {}

    finish(root)
    return root


class FileModel(QAbstractItemModel):
    HEADERS = ["Name", "Size", ""]

    def __init__(self, root: Node):
        super().__init__()
        self.root = root

    # ---- structure ----
    def node(self, index: QModelIndex) -> Node:
        return index.internalPointer() if index.isValid() else self.root

    def index(self, row, column, parent=QModelIndex()):
        p = self.node(parent)
        if 0 <= row < len(p.children):
            return self.createIndex(row, column, p.children[row])
        return QModelIndex()

    def parent(self, index):
        n = self.node(index)
        if n is self.root or n.parent is None or n.parent is self.root:
            return QModelIndex()
        return self.createIndex(n.parent.row(), 0, n.parent)

    def rowCount(self, parent=QModelIndex()):
        return 0 if parent.column() > 0 else len(self.node(parent).children)

    def columnCount(self, parent=QModelIndex()):
        return 3

    def headerData(self, section, orientation, role=Qt.DisplayRole):
        return self.HEADERS[section] if orientation == Qt.Horizontal and role == Qt.DisplayRole else None

    # ---- contents ----
    def data(self, index, role=Qt.DisplayRole):
        n = self.node(index)
        col = index.column()
        if role == Qt.DisplayRole:
            if col == 0:
                return n.name if n.file else f"{n.name}   ({n.count:,})"
            if col == 1:
                return human(n.size)
            return "Deleted" if n.file and n.file.get("deleted") else ""
        if role == Qt.CheckStateRole and col == 0:
            return (Qt.Unchecked, Qt.PartiallyChecked, Qt.Checked)[n.state]
        if role == Qt.ForegroundRole:
            if col == 2:
                return QColor(BAD)
            if col == 1:
                return QColor(MUTED)
        if role == Qt.TextAlignmentRole and col == 1:
            return int(Qt.AlignRight | Qt.AlignVCenter)
        if role == Qt.FontRole and col == 0 and not n.file:
            from PySide6.QtGui import QFont
            f = QFont()
            f.setBold(True)
            return f
        return None

    def flags(self, index):
        base = Qt.ItemIsEnabled | Qt.ItemIsSelectable
        return base | Qt.ItemIsUserCheckable if index.column() == 0 else base

    def setData(self, index, value, role=Qt.EditRole):
        if role != Qt.CheckStateRole or index.column() != 0:
            return False
        state = value.value if hasattr(value, "value") else int(value)
        self.set_subtree(self.node(index), CHECKED if state == CHECKED else UNCHECKED)
        self.refresh()
        return True

    def set_subtree(self, n: Node, state: int):
        stack = [n]
        while stack:
            cur = stack.pop()
            cur.state = state
            stack.extend(cur.children)
        p = n.parent
        while p is not None:
            states = {c.state for c in p.children}
            p.state = states.pop() if len(states) == 1 else PARTIAL
            p = p.parent

    def select_where(self, predicate):
        def walk(n: Node) -> int:
            if n.file:
                n.state = CHECKED if predicate(n.file) else UNCHECKED
                return n.state
            states = {walk(c) for c in n.children}
            n.state = states.pop() if len(states) == 1 else (PARTIAL if states else UNCHECKED)
            return n.state

        walk(self.root)
        self.refresh()

    def refresh(self):
        self.layoutChanged.emit()

    def selected(self) -> list[dict]:
        out, stack = [], [self.root]
        while stack:
            n = stack.pop()
            if n.state == UNCHECKED:
                continue
            if n.file:
                out.append(n.file)
            else:
                stack.extend(n.children)
        return out


def _ext(f: dict) -> str:
    return os.path.splitext(f["path"])[1].lstrip(".").lower()


class FilePicker(QDialog):
    """extractor(file, target_path) -> bytes written; used to fetch a picture for preview."""

    def __init__(self, parent, files: list[dict], free: int, extractor, preset: str = "all", source_note: str = ""):
        super().__init__(parent)
        self.setWindowTitle("Choose what to recover")
        self.setModal(True)
        self.resize(1040, 700)
        self.files, self.free, self.extractor = files, free, extractor
        self.tmp = tempfile.mkdtemp(prefix="datarecover_preview_")
        self._workers: list[Worker] = []
        self._want = None
        n_deleted = sum(1 for f in files if f.get("deleted"))

        lay = QVBoxLayout(self)
        lay.setContentsMargins(24, 22, 24, 18)
        lay.setSpacing(10)
        lay.addWidget(label("Choose what to recover", "h1"))
        lay.addWidget(label(
            f"Found {len(files) - n_deleted:,} files" + (f" and {n_deleted:,} deleted files" if n_deleted else "") +
            ". Tick the files and folders you want. Nothing has been copied yet." +
            (" " + source_note if source_note else ""), "lead"))

        bar = QHBoxLayout()
        bar.setSpacing(8)
        self.search = QLineEdit()
        self.search.setPlaceholderText("Search by name…")
        self.search.setClearButtonEnabled(True)
        bar.addWidget(self.search, 1)
        pics, vids, docs = (set(CATEGORIES[k]) for k in ("Pictures", "Videos", "Documents"))
        for text, pred in (("Everything", lambda f: True), ("Nothing", lambda f: False),
                           ("Pictures", lambda f: _ext(f) in pics), ("Videos", lambda f: _ext(f) in vids),
                           ("Documents", lambda f: _ext(f) in docs),
                           ("Deleted only", lambda f: bool(f.get("deleted")))):
            if text == "Deleted only" and not n_deleted:
                continue
            b = QPushButton(text)
            b.clicked.connect(lambda _=False, p=pred: (self.model.select_where(p), self.update_total()))
            bar.addWidget(b)
        lay.addLayout(bar)

        split = QSplitter(Qt.Horizontal)
        self.model = FileModel(build_tree(files))
        self.proxy = QSortFilterProxyModel(self)
        self.proxy.setSourceModel(self.model)
        self.proxy.setRecursiveFilteringEnabled(True)
        self.proxy.setFilterCaseSensitivity(Qt.CaseInsensitive)
        self.proxy.setFilterKeyColumn(0)
        self.tree = QTreeView()
        self.tree.setModel(self.proxy)
        self.tree.setUniformRowHeights(True)
        self.tree.setAlternatingRowColors(False)
        self.tree.setStyleSheet("QTreeView { background:white; border:1px solid #E1E5EC; border-radius:8px; } "
                                "QTreeView::item { padding:3px 0; }")
        head = self.tree.header()
        head.setStretchLastSection(False)
        head.setSectionResizeMode(0, QHeaderView.Stretch)
        head.setSectionResizeMode(1, QHeaderView.ResizeToContents)
        head.setSectionResizeMode(2, QHeaderView.ResizeToContents)
        self.tree.expandToDepth(0)
        split.addWidget(self.tree)

        side = Card(margins=(16, 14, 16, 14))
        side.setMinimumWidth(280)
        side.body.addWidget(label("PREVIEW", "label"))
        self.picture = QLabel()
        self.picture.setAlignment(Qt.AlignCenter)
        self.picture.setMinimumSize(250, 220)
        self.picture.setStyleSheet("background:#F4F6F9; border-radius:8px; color:#5E6B7D;")
        self.picture.setWordWrap(True)
        self.picture.setText("Click a picture to preview it")
        side.body.addWidget(self.picture, 1)
        self.detail = label("", "small")
        side.body.addWidget(self.detail)
        split.addWidget(side)
        split.setStretchFactor(0, 3)
        split.setStretchFactor(1, 1)
        lay.addWidget(split, 1)

        self.total = label("")
        self.total.setStyleSheet("font-weight:600;")
        lay.addWidget(self.total)
        self.lost = QCheckBox("Afterwards, also search the whole drive for lost folders (thorough; can take as long as "
                              "reading the entire drive)")
        lay.addWidget(self.lost)
        row = QHBoxLayout()
        row.addStretch()
        cancel = QPushButton("Cancel")
        cancel.clicked.connect(self.reject)
        self.go = QPushButton("Recover selected files")
        self.go.setObjectName("primary")
        self.go.clicked.connect(self.accept)
        row.addWidget(cancel)
        row.addWidget(self.go)
        lay.addLayout(row)

        self.search.textChanged.connect(self._filter)
        self.tree.selectionModel().currentChanged.connect(self._current)
        self.model.dataChanged.connect(lambda *a: self.update_total())
        self.model.layoutChanged.connect(self.update_total)
        if preset == "deleted" and n_deleted:
            self.model.select_where(lambda f: bool(f.get("deleted")))
        self.update_total()

    def _filter(self, text: str):
        self.proxy.setFilterFixedString(text.strip())
        if text.strip():
            self.tree.expandAll()
        else:
            self.tree.expandToDepth(0)

    def selected(self) -> list[dict]:
        return self.model.selected()

    def update_total(self):
        chosen = self.selected()
        size = sum(f["size"] for f in chosen)
        text = f"{len(chosen):,} files selected · {human(size)}"
        fits = self.free < 0 or size <= self.free
        if self.free >= 0:
            text += f"   ·   {human(self.free)} free at the destination"
        if not fits:
            text += " — not enough room; choose fewer files"
        self.total.setText(text)
        self.total.setStyleSheet("font-weight:600;" + ("" if fits else f"color:{BAD};"))
        self.go.setEnabled(fits and (bool(chosen) or self.lost.isChecked()))

    # ---- preview ----
    def _current(self, current, _previous):
        n = self.model.node(self.proxy.mapToSource(current))
        f = n.file
        if not f:
            self.picture.setPixmap(QPixmap())
            self.picture.setText(f"Folder\n{n.count:,} files · {human(n.size)}" if n is not self.model.root else "")
            self.detail.setText("")
            self._want = None
            return
        self.detail.setText(f"{f['path']}\n{human(f['size'])}" +
                            ("\nDeleted file: may be incomplete if its space was reused." if f.get("deleted") else ""))
        self.picture.setPixmap(QPixmap())
        if _ext(f) not in PREVIEWABLE or not (0 < f["size"] <= PREVIEW_LIMIT):
            self.picture.setText("No preview for this type of file" if _ext(f) not in PREVIEWABLE
                                 else "Too large to preview")
            self._want = None
            return
        key = f"{f.get('fs', 0)}_{f['inode']}"
        target = os.path.join(self.tmp, key.replace("/", "_") + "." + _ext(f))
        self._want = target
        if os.path.exists(target):
            self._show(target)
            return
        self.picture.setText("Loading preview…")
        w = Worker(lambda cancel, progress, log, f=f, t=target: (self.extractor(f, t), t)[1])
        w.finished_ok.connect(self._show)
        w.failed.connect(lambda msg: self.picture.setText("Preview not available"))
        self._workers.append(w)
        w.start()

    def _show(self, target: str):
        if target != self._want:
            return
        pix = QPixmap(target)
        if pix.isNull():
            self.picture.setText("This picture could not be displayed.\nIt may be damaged.")
            return
        self.picture.setPixmap(pix.scaled(self.picture.size(), Qt.KeepAspectRatio, Qt.SmoothTransformation))

    def done(self, code):
        for w in self._workers:
            w.wait(3000)
        try:
            import shutil
            shutil.rmtree(self.tmp, ignore_errors=True)
        except OSError:
            pass
        super().done(code)
