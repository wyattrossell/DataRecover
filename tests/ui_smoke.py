"""Drives the whole interface on damaged test images and saves screenshots.

Usage: python tests/ui_smoke.py <work_dir> [image_kind]
Windows are rendered with real fonts but kept off the screen.
"""
import os
import sys
import time

sys.path.insert(0, os.path.dirname(os.path.dirname(os.path.abspath(__file__))))
sys.path.insert(0, os.path.dirname(os.path.abspath(__file__)))

from PySide6.QtCore import Qt  # noqa: E402
from PySide6.QtWidgets import QApplication  # noqa: E402

FAILS = []


def check(name, cond, detail=""):
    print(("PASS  " if cond else "FAIL  ") + name + (f"   [{detail}]" if detail != "" else ""))
    if not cond:
        FAILS.append(name)


def main():
    work = sys.argv[1]
    kind = sys.argv[2] if len(sys.argv) > 2 else "bootsector"
    os.environ["LOCALAPPDATA"] = os.path.join(work, "appdata")      # keep saved sessions out of the real profile
    from datarecover import devices, store, ui_main, ui_picker, ui_widgets
    import make_test_image

    shots = os.path.join(work, "shots")
    os.makedirs(shots, exist_ok=True)
    app = QApplication(sys.argv[:1])
    images = make_test_image.build(os.path.join(work, "img"))["images"]
    app.setStyleSheet(ui_widgets.STYLE)
    asked = []
    ui_widgets.Message.ask = staticmethod(lambda parent, kind, title, text, **kw: (asked.append(title), True)[1])
    ui_main.Message = ui_widgets.Message

    from datarecover import hidden, ui_hidden
    opened = []
    ui_main.open_folder = opened.append          # do not really open Explorer windows during the test
    ui_main.MainWindow.auto_update = False       # and never touch the network

    for cls in (ui_main.MainWindow, ui_widgets.EraseStepOne, ui_widgets.EraseStepTwo, ui_widgets.TaskDialog,
                ui_picker.FilePicker, ui_hidden.HiddenDialog):
        original = cls.__init__

        def patched(self, *a, _original=original, **kw):
            _original(self, *a, **kw)
            self.setAttribute(Qt.WA_DontShowOnScreen)

        cls.__init__ = patched

    def pump(cond, timeout=120):
        end = time.time() + timeout
        while not cond() and time.time() < end:
            app.processEvents()
            time.sleep(0.02)
        app.processEvents()
        assert cond(), "timed out"

    def shot(widget, name):
        for _ in range(15):             # let Qt finish laying the page out before photographing it
            app.processEvents()
            time.sleep(0.01)
        widget.grab().save(os.path.join(shots, name + ".png"))

    picks = []

    def choose(self, files, free, extractor, preset, note):
        """Stand-in for the modal picker: open it, preview a picture, screenshot, accept."""
        dlg = ui_picker.FilePicker(self, files, free, extractor, preset, note)
        dlg.show()
        dlg.tree.expandAll()
        stack = [dlg.model.root]
        while stack:
            n = stack.pop()
            if n.file and n.file["path"].endswith(".jpg"):
                idx = dlg.proxy.mapFromSource(dlg.model.createIndex(n.row(), 0, n))
                dlg.tree.setCurrentIndex(idx)
                break
            stack.extend(n.children)
        try:
            pump(lambda: not dlg.picture.pixmap().isNull(), 30)
        except AssertionError:
            pass
        picks.append({"preset": preset, "total": len(files), "selected": len(dlg.selected()),
                      "deleted_selected": sum(1 for f in dlg.selected() if f["deleted"]),
                      "preview": not dlg.picture.pixmap().isNull(), "text": dlg.total.text()})
        shot(dlg, f"9_picker_{preset}")
        chosen = dlg.selected()
        dlg.done(0)
        return chosen, True

    ui_main.RecoverPage.choose_files = choose
    ui_main.RecoverPage.image_options = lambda self, disk, feats, free, resume: {"compress": False}

    # ================= run 1: damaged drive, full flow =================
    win = ui_main.MainWindow()
    win.show()
    sel = win.pages[0]
    pump(lambda: sel.loaded)
    print("real drives listed:", [(d.title, d.subtitle) for d in win.session.inv.disks if not d.is_system])
    sel.extra = [devices.image_as_disk(images[kind])]
    sel.populate()
    sel.select(sel.cards[-1][1])
    shot(win, "1_select")

    win.go(1)
    pump(lambda: not win.pages[1].running)
    d = win.session.diag
    print("diagnosis:", d.headline, "|", [f.key for f in d.findings], "| recommended:", d.recommended)
    shot(win, "2_diagnose")

    win.go(2)
    rec = win.pages[2]
    win.session.dest = os.path.join(work, "out")
    os.makedirs(win.session.dest, exist_ok=True)
    rec.rebuild()
    print("recommended step:", rec.recommended(), "| availability:",
          {k[0]: rec.availability(k[0])[0] for k in ui_main.STEP_DEFS})
    shot(win, "3_recover_before")
    rec.run_scan()
    scan = win.session.results.get("scan", {})
    print("scan:", scan.get("summary"), "|", scan.get("quality"))
    check("picker opened with everything ticked and a working preview",
          bool(picks) and picks[0]["selected"] == picks[0]["total"] == 9 and picks[0]["preview"], str(picks[:1]))
    check("step 3 rebuilt 7 files + 2 deleted and checked their quality",
          scan.get("files") == 9 and "Quality check" in (scan.get("quality") or ""), scan.get("summary"))
    rec.run_deep()
    deep = win.session.results.get("deep", {})
    print("deep:", deep.get("summary"), "|", deep.get("quality"))
    check("step 4 found files and checked their quality", bool(deep.get("files")) and "Quality check" in (deep.get("quality") or ""))
    shot(win, "4_recover_after")

    win.go(3)
    shot(win, "5_finish")
    win.pages[3].save_report()
    rpt = os.path.join(win.session.dest, "DataRecover report.html")
    check("report saved from the Finish page", os.path.exists(rpt) and "What was done" in open(rpt, encoding="utf-8").read())

    one = ui_widgets.EraseStepOne(win, "Generic Flash Disk", "14.9 GB · USB · Drive D:",
                                  "In this session: Rebuilt 9 files (175.3 KB).", True, 64 * 1024 ** 3)
    one.show()
    one.c1.setChecked(True)
    one.c2.setChecked(True)
    shot(one, "6_erase_warning_1")
    check("erase dialog offers the true-capacity test (on by default for large drives)", one.cap.isChecked())
    one.close()
    two = ui_widgets.EraseStepTwo(win, "Generic Flash Disk", "14.9 GB · USB · Drive D:", "FAT32")
    two.show()
    two.edit.setText("ERASE")
    shot(two, "7_erase_warning_2")
    check("erase button stays locked during the countdown", not two.go.isEnabled())
    two.close()
    win.close()

    # ================= run 2: reopen the program -> offer to continue =================
    last = store.load_last()
    check("session was saved automatically", last is not None and set(last["results"]) >= {"scan", "deep"})
    win2 = ui_main.MainWindow()
    win2.show()
    sel2 = win2.pages[0]
    pump(lambda: sel2.loaded)
    shot(win2, "10_resume_offer")
    sel2.resume(last)
    pump(lambda: not win2.pages[1].running)
    s2 = win2.session
    check("continue: drive, destination and earlier results restored, back at the checks",
          s2.disk is not None and s2.disk.image_path == images[kind] and s2.dest == win.session.dest
          and "scan" in s2.results and win2.stack.currentIndex() == 1)
    win2.go(2)
    shot(win2, "11_resumed_recover")
    win2.close()
    store.forget()

    # ================= run 3: "I just need deleted files back" =================
    win3 = ui_main.MainWindow()
    win3.show()
    sel3 = win3.pages[0]
    pump(lambda: sel3.loaded)
    sel3.set_intent("deleted")
    sel3.extra = [devices.image_as_disk(images["healthy"])]
    sel3.populate()
    sel3.select(sel3.cards[-1][1])
    shot(win3, "12_deleted_intent")
    win3.go(1)
    pump(lambda: not win3.pages[1].running)
    win3.go(2)
    win3.session.dest = os.path.join(work, "out_deleted")
    os.makedirs(win3.session.dest, exist_ok=True)
    rec3 = win3.pages[2]
    rec3.rebuild()
    check("deleted-files shortcut recommends step 3", rec3.recommended() == "scan", rec3.recommended())
    rec3.run_scan()
    r3 = win3.session.results.get("scan", {})
    print("deleted-only scan:", r3.get("summary"))
    check("deleted-files shortcut pre-selects only the deleted files and recovers just those",
          picks[-1]["preset"] == "deleted" and picks[-1]["selected"] == picks[-1]["deleted_selected"] == 2
          and r3.get("deleted") == 2 and r3.get("files") == 2, str(picks[-1]))
    win3.close()
    store.forget()

    # ================= run 4: hidden partitions, hidden files and folders =================
    import ctypes
    from PySide6.QtWidgets import QScrollArea
    win4 = ui_main.MainWindow()
    win4.show()
    sel4 = win4.pages[0]
    pump(lambda: sel4.loaded)
    sel4.set_intent("broken")
    sel4.extra = [devices.image_as_disk(images["hidden"])]
    sel4.populate()
    sel4.select(sel4.cards[-1][1])
    win4.go(1)
    pump(lambda: not win4.pages[1].running)
    d4 = win4.session.diag
    print("hidden-drive diagnosis:", d4.headline, "|", [f.key for f in d4.findings])
    check("diagnosis lists the hidden partitions and still calls the drive undamaged",
          d4.has("hidden_parts") and d4.has("healthy") and len(d4.hidden_parts) == 3)
    shot(win4, "13_hidden_checklist")
    bar = win4.pages[1].findChild(QScrollArea).verticalScrollBar()
    for _ in range(10):
        app.processEvents()
    bar.setValue(bar.maximum())
    shot(win4, "14_hidden_finding")
    # hidden files cannot be listed inside an image, so borrow a folder that has some
    stick = os.path.join(work, "stick")
    for rel, data in {"Photos/a.jpg": b"a" * 3000, "Photos/Trip/b.jpg": b"b" * 5000, "Homework/essay.docx": b"e" * 900,
                      "Photos.lnk": b"fake", "Homework.lnk": b"fake", "autorun.inf": b"x", "budget.xlsx": b"s" * 700,
                      "notes.txt": b"ordinary"}.items():
        path = os.path.join(stick, *rel.split("/"))
        os.makedirs(os.path.dirname(path), exist_ok=True)
        with open(path, "wb") as f:
            f.write(data)
    for rel, flags in (("Photos", 6), ("Homework", 6), ("autorun.inf", 2), ("budget.xlsx", 2)):
        ctypes.windll.kernel32.SetFileAttributesW(os.path.join(stick, rel), flags)
    d4.hidden_files = hidden.scan_files([stick])
    d4.readable_roots = [stick]
    win4.session.dest = os.path.join(work, "out_hidden")
    os.makedirs(win4.session.dest, exist_ok=True)
    dlg = ui_hidden.HiddenDialog(win4)
    dlg.show()
    shot(dlg, "15_hidden_files")
    check("hidden items window lists the files, with hidden programs left unticked",
          dlg.tree.topLevelItemCount() == 4 and sorted(i.name for i in dlg.ticked()) == ["Homework", "Photos", "budget.xlsx"],
          str([i.name for i in dlg.ticked()]))
    dlg.tabs.setCurrentIndex(1)
    shot(dlg, "16_hidden_partitions")
    dlg.copy_out()
    copied = win4.session.results.get("hidden", {})
    check("ticked hidden items copied to the safe location", copied.get("files") == 4, str(copied.get("summary")))
    dlg.browse(d4.hidden_parts[0])
    dlg.browse(d4.hidden_parts[1])
    copied = win4.session.results.get("hidden", {})
    base = os.path.join(win4.session.dest, ui_hidden.HIDDEN_DIR)
    names = sorted(n for _r, _d, fs in os.walk(base) for n in fs)
    check("files inside the hidden and the lost partition copied out through the picker",
          copied.get("files") == 8 and {"secret_plan.txt", "hidden_photo.jpg", "forgotten.txt", "old_photo.png"} <= set(names),
          f"{copied.get('files')} files: {names}")
    dlg.unhide()
    check("hidden items made visible on request, hidden program left alone",
          [i.name for i in d4.hidden_files["items"]] == ["autorun.inf"], str([i.name for i in d4.hidden_files["items"]]))
    dlg.close()
    win4.go(2)
    shot(win4, "17_recover_with_hidden")
    win4.go(3)
    shot(win4, "18_finish_with_hidden")
    win4.close()
    store.forget()

    # ================= run 5: update notice =================
    from datarecover import ui_update
    win5 = ui_main.MainWindow()
    win5.show()
    pump(lambda: win5.pages[0].loaded)
    found = {"ok": True, "newer": True, "current": "1.3", "version": "9.9", "page": "https://example.invalid/",
             "notes": "• Faster scanning of large drives\n• Fixes a problem reading exFAT cards from cameras",
             "asset_url": "https://example.invalid/DataRecover-Setup-9.9.exe", "asset_name": "DataRecover-Setup-9.9.exe",
             "asset_size": 61_000_000, "sha256": "ab" * 32, "error": ""}
    check("no update button until an update has been found", win5.update_btn.isHidden())
    win5._update_result(found, manual=False)
    check("an available update is announced in the side panel",
          not win5.update_btn.isHidden() and "9.9" in win5.update_btn.text())
    shot(win5, "19_update_available")
    for name, info in (("20_update_dialog", found),
                       ("21_update_none", {**found, "newer": False, "version": "1.3", "asset_url": ""}),
                       ("22_update_offline", {**found, "ok": False, "newer": False, "error": "getaddrinfo failed"})):
        dlg = ui_update.UpdateDialog(win5, info)
        dlg.setAttribute(Qt.WA_DontShowOnScreen)
        dlg.show()
        shot(dlg, name)
        dlg.close()
    win5.close()

    print("dialogs raised:", sorted(set(asked)))
    print("ALL PASSED" if not FAILS else f"{len(FAILS)} FAILED: {FAILS}")


if __name__ == "__main__":
    main()
