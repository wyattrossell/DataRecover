"""The risky operations: these WRITE to the drive. Only reachable after explicit warnings."""
from __future__ import annotations

import subprocess
import threading

from .devices import Disk
from .util import CREATE_NEW_CONSOLE, TESTDISK, popen, powershell_cmd


def _stream(cmd, cancel: threading.Event, log, encoding="oem") -> int:
    p = popen(cmd)
    buf = b""
    while True:
        ch = p.stdout.read(1)
        if not ch:
            break
        if cancel.is_set():
            p.kill()
            break
        if ch in (b"\n", b"\r"):
            line = buf.decode(encoding, "replace").strip()
            if line:
                log(line)
            buf = b""
        else:
            buf += ch
    p.wait()
    return p.returncode


def chkdsk(letter: str, fix: bool, cancel: threading.Event, log) -> dict:
    """Windows' own file system checker. fix=False only looks; fix=True rewrites the index."""
    cmd = ["chkdsk.exe", f"{letter}:"] + (["/f", "/x"] if fix else [])
    rc = _stream(cmd, cancel, log)
    meaning = {0: "No errors were found.", 1: "Errors were found and fixed.",
               2: "Clean-up was done, or skipped because /f was not given.",
               3: "Errors were found that could not be fixed (or the check could not run)."}
    return {"returncode": rc, "summary": meaning.get(rc, f"chkdsk ended with code {rc}."),
            "cancelled": cancel.is_set(), "ok": rc in (0, 1, 2)}


def launch_testdisk(disk: Disk) -> bool:
    """Open TestDisk (partition repair, expert tool) in its own window."""
    from .carve import photorec_device
    try:
        subprocess.Popen([TESTDISK(), "/log", photorec_device(disk.path)], creationflags=CREATE_NEW_CONSOLE)
        return True
    except OSError:
        return False


def assert_safe_to_erase(disk: Disk):
    """Last line of defence: refuse anything that could be the computer's own drive."""
    if disk.is_image:
        raise PermissionError("This is an image file, not a drive.")
    if disk.is_system:
        raise PermissionError("This is the drive Windows runs from. It will not be erased.")
    if disk.number == 0 and not disk.external:
        raise PermissionError("Refusing to erase disk 0.")
    if "C" in [x.upper() for x in disk.letters]:
        raise PermissionError("Refusing to erase the drive that holds C:.")


def format_disk(disk: Disk, filesystem: str, label: str, full: bool, cancel: threading.Event, log) -> dict:
    """Erase the whole drive and create one fresh partition. DESTROYS EVERYTHING ON IT."""
    assert_safe_to_erase(disk)
    label = "".join(c for c in label if c.isalnum() or c in " _-")[:11] or "USB DRIVE"
    full_flag = "-Full" if full else ""
    script = rf"""
$ErrorActionPreference='Stop'
try {{
  $n = {disk.number}
  $d = Get-Disk -Number $n
  if ($d.IsSystem -or $d.IsBoot) {{ throw 'Refusing to erase a system disk.' }}
  if ($d.Size -ne {disk.size}) {{ throw 'The drive at this position has changed since it was checked. Nothing was erased.' }}
  Write-Output 'Removing old partitions...'
  if ($d.IsOffline) {{ Set-Disk -Number $n -IsOffline $false }}
  if ($d.PartitionStyle -ne 'RAW') {{ Clear-Disk -Number $n -RemoveData -RemoveOEM -Confirm:$false }}
  # Removable drives stay "initialized" after being cleared; only blank (RAW) disks need this.
  $d = Get-Disk -Number $n
  if ($d.PartitionStyle -eq 'RAW') {{
    $style = if ($d.Size -gt 2TB) {{ 'GPT' }} else {{ 'MBR' }}
    Initialize-Disk -Number $n -PartitionStyle $style
  }}
  Get-Partition -DiskNumber $n -ErrorAction SilentlyContinue | Remove-Partition -Confirm:$false -ErrorAction SilentlyContinue
  Write-Output 'Creating a new partition...'
  $p = New-Partition -DiskNumber $n -UseMaximumSize -AssignDriveLetter
  Write-Output "Formatting as {filesystem} (this can take a while)..."
  $v = Format-Volume -Partition $p -FileSystem {filesystem} -NewFileSystemLabel '{label}' {full_flag} -Confirm:$false
  Write-Output "DONE:$($p.DriveLetter)"
}} catch {{ Write-Output "FAILED:$($_.Exception.Message)"; exit 1 }}
"""
    lines: list[str] = []

    def capture(line):
        lines.append(line)
        if not line.startswith(("DONE:", "FAILED:")):
            log(line)

    rc = _stream(powershell_cmd(script), cancel, capture, encoding="utf-8")
    done = next((ln[5:] for ln in lines if ln.startswith("DONE:")), "")
    failed = next((ln[7:] for ln in lines if ln.startswith("FAILED:")), "")
    return {"ok": rc == 0 and bool(done), "letter": done.strip(), "error": failed or ("" if done else "Format did not complete."),
            "cancelled": cancel.is_set()}


def unhide_partition(disk_number: int, partition: int, mbr_type: int = 0, gpt_hidden: bool = False) -> dict:
    """CHANGES THE DRIVE (one flag in the partition map): clear the "hidden" marking on a partition
    so Windows will show it, then give it a letter. The partition's contents are not touched."""
    from .util import powershell
    where = f"-DiskNumber {disk_number} -PartitionNumber {partition}"
    steps = []
    if mbr_type:
        steps.append(f"Set-Partition {where} -MbrType {mbr_type}")
    if gpt_hidden:
        steps.append(f"Set-Partition {where} -IsHidden $false")
        steps.append(f"try {{ Set-Partition {where} -NoDefaultDriveLetter $false }} catch {{}}")
    script = "$ErrorActionPreference='Stop'\ntry {\n  " + "\n  ".join(steps) + \
             "\n  Write-Output 'CHANGED'\n} catch { Write-Output \"FAILED:$($_.Exception.Message)\" }\n"
    rc, out, err = powershell(script, timeout=90)
    failed = next((ln[7:].strip() for ln in out.splitlines() if ln.startswith("FAILED:")), "")
    if "CHANGED" not in out:
        return {"ok": False, "letters": [], "error": failed or err.strip() or "Windows did not accept the change."}
    powershell(f"Update-Disk -Number {disk_number} -ErrorAction SilentlyContinue; "
               "Update-HostStorageCache -ErrorAction SilentlyContinue", timeout=90)
    r = assign_letters(disk_number, partition)
    if not r["ok"]:
        # Windows often gives the newly visible partition a letter by itself.
        rc, out, _ = powershell(f"(Get-Partition {where}).DriveLetter", timeout=60)
        got = [c for c in out.strip().strip("\x00") if c.isalpha()][:1]
        if got:
            return {"ok": True, "letters": got, "error": ""}
    return r


def assign_letters(disk_number: int, partition: int = 0) -> dict:
    """Give a drive letter to partitions that have none (or to one named partition). Changes a
    Windows setting only; nothing on the drive itself is modified."""
    from .util import powershell
    only = f"$_.PartitionNumber -eq {partition}" if partition else \
        "$_.Size -gt 64MB -and \"$($_.Type)\" -notin 'Reserved','System','Recovery'"
    script = rf"""
$ErrorActionPreference='Stop'
try {{
  $got = @()
  Get-Partition -DiskNumber {disk_number} | ? {{ [int][char]$_.DriveLetter -eq 0 -and {only} }} | % {{
    Add-PartitionAccessPath -DiskNumber {disk_number} -PartitionNumber $_.PartitionNumber -AssignDriveLetter
    $got += (Get-Partition -DiskNumber {disk_number} -PartitionNumber $_.PartitionNumber).DriveLetter
  }}
  Write-Output ("LETTERS:" + ($got -join ''))
}} catch {{ Write-Output "FAILED:$($_.Exception.Message)" }}
"""
    rc, out, err = powershell(script, timeout=90)
    letters = next((ln[8:].strip().strip("\x00") for ln in out.splitlines() if ln.startswith("LETTERS:")), "")
    failed = next((ln[7:].strip() for ln in out.splitlines() if ln.startswith("FAILED:")), "")
    return {"ok": bool(letters), "letters": [c for c in letters if c.isalpha()], "error": failed or err.strip()}


def _hold_volumes(letters: list[str]) -> list:
    """Take the drive's volumes offline so Windows permits direct writes underneath them."""
    import ctypes
    k32 = ctypes.windll.kernel32
    k32.CreateFileW.restype = ctypes.c_void_p
    invalid = ctypes.c_void_p(-1).value
    held = []
    for letter in letters:
        h = k32.CreateFileW(rf"\\.\{letter}:", 0xC0000000, 3, None, 3, 0, None)
        if not h or h == invalid:
            continue
        n = ctypes.c_ulong(0)
        k32.DeviceIoControl(ctypes.c_void_p(h), 0x00090018, None, 0, None, 0, ctypes.byref(n), None)   # lock
        k32.DeviceIoControl(ctypes.c_void_p(h), 0x00090020, None, 0, None, 0, ctypes.byref(n), None)   # dismount
        held.append(h)
    return held


def capacity_test(disk: Disk, cancel: threading.Event, progress) -> dict:
    """Write-and-read-back test for counterfeit drives. Overwrites small spots all over the drive,
    so it is only ever run immediately before the drive is erased."""
    import ctypes
    from . import capacity
    from .rawio import RawTarget
    assert_safe_to_erase(disk)
    held = _hold_volumes(disk.letters)
    try:
        with RawTarget(disk.path, disk.size, disk.sector) as dev:
            return capacity.marker_test(dev, cancel, progress)
    except OSError as e:
        return {"ok": None, "cancelled": False, "error": e.strerror or str(e)}
    finally:
        for h in held:
            ctypes.windll.kernel32.CloseHandle(ctypes.c_void_p(h))
