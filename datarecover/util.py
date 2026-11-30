"""Small shared helpers: paths to bundled tools, subprocess wrappers, elevation."""
from __future__ import annotations

import base64
import ctypes
import os
import subprocess
import sys

APP_NAME = "DataRecover"
APP_VERSION = "1.1"
CREATE_NO_WINDOW = 0x08000000
CREATE_NEW_CONSOLE = 0x00000010


def base_dir() -> str:
    """Folder holding bundled resources (PyInstaller temp dir when frozen)."""
    if getattr(sys, "frozen", False):
        return getattr(sys, "_MEIPASS", os.path.dirname(sys.executable))
    return os.path.dirname(os.path.dirname(os.path.abspath(__file__)))


def tool(group: str, exe: str) -> str:
    return os.path.join(base_dir(), "tools", group, exe)


SMARTCTL = lambda: tool("smartmontools", "smartctl.exe")  # noqa: E731
PHOTOREC = lambda: tool("testdisk", "photorec_win.exe")  # noqa: E731
TESTDISK = lambda: tool("testdisk", "testdisk_win.exe")  # noqa: E731
TSK = lambda name: tool("sleuthkit", name + ".exe")  # noqa: E731


def run(cmd, timeout=None, cwd=None, encoding="utf-8"):
    """Run a console program hidden. Returns (returncode, stdout, stderr)."""
    try:
        p = subprocess.run(cmd, capture_output=True, timeout=timeout, cwd=cwd,
                           creationflags=CREATE_NO_WINDOW, stdin=subprocess.DEVNULL)
    except subprocess.TimeoutExpired:
        return -999, "", "timed out"
    except OSError as e:
        return -998, "", str(e)
    return (p.returncode, p.stdout.decode(encoding, "replace"), p.stderr.decode(encoding, "replace"))


def popen(cmd, cwd=None, **kw):
    return subprocess.Popen(cmd, cwd=cwd, stdin=subprocess.DEVNULL, stdout=subprocess.PIPE,
                            stderr=subprocess.STDOUT, creationflags=CREATE_NO_WINDOW, **kw)


def powershell_cmd(script: str) -> list[str]:
    script = ("$ProgressPreference='SilentlyContinue';"
              "[Console]::OutputEncoding=[Text.Encoding]::UTF8;" + script)
    enc = base64.b64encode(script.encode("utf-16-le")).decode()
    return ["powershell.exe", "-NoProfile", "-NonInteractive", "-ExecutionPolicy", "Bypass",
            "-EncodedCommand", enc]


def powershell(script: str, timeout=90):
    return run(powershell_cmd(script), timeout=timeout)


def is_admin() -> bool:
    try:
        return bool(ctypes.windll.shell32.IsUserAnAdmin())
    except Exception:
        return False


def relaunch_as_admin() -> bool:
    """Start a new elevated copy of this program. True if the UAC prompt was accepted."""
    if getattr(sys, "frozen", False):
        exe, params = sys.executable, subprocess.list2cmdline(sys.argv[1:])
    else:
        exe = sys.executable
        if exe.lower().endswith("python.exe"):
            pyw = exe[:-10] + "pythonw.exe"
            exe = pyw if os.path.exists(pyw) else exe
        params = subprocess.list2cmdline([os.path.abspath(sys.argv[0])] + sys.argv[1:])
    rc = ctypes.windll.shell32.ShellExecuteW(None, "runas", exe, params, os.getcwd(), 1)
    return rc > 32


def human(n: float) -> str:
    n = float(n or 0)
    for unit in ("bytes", "KB", "MB", "GB", "TB"):
        if abs(n) < 1024 or unit == "TB":
            return f"{n:.0f} {unit}" if unit == "bytes" else f"{n:.1f} {unit}"
        n /= 1024
    return ""


def duration(seconds: float) -> str:
    seconds = int(max(0, seconds))
    h, rem = divmod(seconds, 3600)
    m, s = divmod(rem, 60)
    if h:
        return f"{h} h {m:02d} min"
    if m:
        return f"{m} min {s:02d} s"
    return f"{s} s"


def free_space(path: str) -> int:
    free = ctypes.c_ulonglong(0)
    probe = path
    while probe and not os.path.exists(probe):
        parent = os.path.dirname(probe)
        if parent == probe:
            break
        probe = parent
    if ctypes.windll.kernel32.GetDiskFreeSpaceExW(ctypes.c_wchar_p(probe), ctypes.byref(free), None, None):
        return free.value
    return -1


def volume_filesystem(path: str) -> str:
    """File system name (NTFS, FAT32, exFAT...) of the volume holding path, or ''."""
    root = os.path.splitdrive(os.path.abspath(path))[0] + "\\"
    buf = ctypes.create_unicode_buffer(64)
    ok = ctypes.windll.kernel32.GetVolumeInformationW(ctypes.c_wchar_p(root), None, 0, None, None, None, buf, 64)
    return buf.value if ok else ""


def volume_features(path: str) -> dict:
    """What the volume holding `path` supports: {'sparse': bool, 'compression': bool}."""
    root = os.path.splitdrive(os.path.abspath(path))[0] + "\\"
    flags = ctypes.c_ulong(0)
    ok = ctypes.windll.kernel32.GetVolumeInformationW(ctypes.c_wchar_p(root), None, 0, None, None,
                                                      ctypes.byref(flags), None, 0)
    value = flags.value if ok else 0
    return {"sparse": bool(value & 0x40), "compression": bool(value & 0x10)}


def size_on_disk(path: str) -> int:
    """Room a file really occupies (smaller than its length when sparse or compressed)."""
    high = ctypes.c_ulong(0)
    ctypes.windll.kernel32.GetCompressedFileSizeW.restype = ctypes.c_ulong
    low = ctypes.windll.kernel32.GetCompressedFileSizeW(ctypes.c_wchar_p(path), ctypes.byref(high))
    if low == 0xFFFFFFFF and ctypes.get_last_error():
        return os.path.getsize(path)
    return (high.value << 32) | low


def data_dir() -> str:
    d = os.path.join(os.environ.get("LOCALAPPDATA") or os.path.expanduser("~"), APP_NAME)
    os.makedirs(d, exist_ok=True)
    return d


def long_path(p: str) -> str:
    p = os.path.abspath(p)
    if p.startswith("\\\\?\\"):
        return p
    if p.startswith("\\\\"):
        return "\\\\?\\UNC\\" + p[2:]
    return "\\\\?\\" + p
