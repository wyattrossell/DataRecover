"""Enumerates disks, partitions and volumes (read-only; works without admin)."""
from __future__ import annotations

import json
import os
from dataclasses import dataclass, field

from .util import human, powershell

_SCRIPT = r"""
$ErrorActionPreference='SilentlyContinue'
$r=@{}
$r.disks=@(Get-Disk | % { @{Number=[int]$_.Number; Name="$($_.FriendlyName)"; Serial="$($_.SerialNumber)".Trim();
  Bus="$($_.BusType)"; Size=[int64]$_.Size; Style="$($_.PartitionStyle)"; Health="$($_.HealthStatus)";
  Status="$($_.OperationalStatus)"; IsSystem=[bool]$_.IsSystem; IsBoot=[bool]$_.IsBoot; ReadOnly=[bool]$_.IsReadOnly;
  Offline=[bool]$_.IsOffline; Sector=[int]$_.LogicalSectorSize; PhysSector=[int]$_.PhysicalSectorSize } })
$r.parts=@(Get-Partition | % { @{Disk=[int]$_.DiskNumber; Num=[int]$_.PartitionNumber;
  Letter="$($_.DriveLetter)".Trim([char]0).Trim(); Offset=[int64]$_.Offset; Size=[int64]$_.Size;
  Type="$($_.Type)"; Paths=@($_.AccessPaths)} })
$r.vols=@(Get-Volume | % { @{Letter="$($_.DriveLetter)".Trim([char]0).Trim(); Label="$($_.FileSystemLabel)";
  FS="$($_.FileSystem)"; DriveType="$($_.DriveType)"; Health="$($_.HealthStatus)"; Size=[int64]$_.Size;
  Free=[int64]$_.SizeRemaining; Path="$($_.Path)"} })
$r.wmi=@(Get-CimInstance Win32_DiskDrive | % { @{Index=[int]$_.Index; Model="$($_.Model)";
  Interface="$($_.InterfaceType)"; MediaLoaded=[bool]$_.MediaLoaded; Size=[int64]$_.Size; Status="$($_.Status)"} })
$r.pnp=@(Get-PnpDevice -PresentOnly | ? { $_.Status -ne 'OK' -and $_.Class -in 'USB','DiskDrive','WPD','Volume' } |
  % { @{Name="$($_.FriendlyName)"; Class="$($_.Class)"; Status="$($_.Status)"; Code=[int]$_.ConfigManagerErrorCode} })
$r | ConvertTo-Json -Depth 5 -Compress
"""


@dataclass
class Volume:
    disk: int
    number: int
    letter: str
    offset: int
    size: int
    ptype: str
    fs: str = ""
    label: str = ""
    health: str = ""
    free: int = 0
    has_volume: bool = False

    @property
    def root(self) -> str:
        return f"{self.letter}:\\" if self.letter else ""

    @property
    def is_raw(self) -> bool:
        return self.has_volume and self.fs in ("", "RAW", "Unknown")


@dataclass
class Disk:
    number: int
    name: str
    bus: str = ""
    size: int = 0
    style: str = ""            # MBR / GPT / RAW
    health: str = ""
    status: str = ""
    serial: str = ""
    is_system: bool = False
    read_only: bool = False
    offline: bool = False
    sector: int = 512
    phys_sector: int = 512
    no_media: bool = False
    volumes: list[Volume] = field(default_factory=list)
    image_path: str = ""       # set when the "disk" is an image file

    @property
    def is_image(self) -> bool:
        return bool(self.image_path)

    @property
    def path(self) -> str:
        return self.image_path or rf"\\.\PhysicalDrive{self.number}"

    @property
    def external(self) -> bool:
        return self.bus.upper() in ("USB", "SD", "MMC", "1394") or self.is_image

    @property
    def letters(self) -> list[str]:
        return [v.letter for v in self.volumes if v.letter]

    @property
    def title(self) -> str:
        if self.is_image:
            return os.path.basename(self.image_path)
        return self.name or f"Disk {self.number}"

    @property
    def subtitle(self) -> str:
        if self.is_image:
            return f"Disk image file · {human(self.size)}"
        bits = [human(self.size) if self.size else "no capacity reported", self.bus or "?"]
        if self.letters:
            bits.append("Drive " + ", ".join(f"{x}:" for x in self.letters))
        else:
            bits.append("no drive letter")
        return " · ".join(bits)


@dataclass
class Inventory:
    disks: list[Disk]
    problem_devices: list[dict]
    error: str = ""


def scan() -> Inventory:
    rc, out, err = powershell(_SCRIPT, timeout=120)
    try:
        data = json.loads(out[out.index("{"):])
    except (ValueError, IndexError):
        return Inventory([], [], error=(err or out or "Could not query Windows for the list of drives.").strip())

    vols_by_letter = {v["Letter"]: v for v in data.get("vols", []) if v.get("Letter")}
    vols_by_path = {v["Path"]: v for v in data.get("vols", []) if v.get("Path")}
    disks: dict[int, Disk] = {}
    for d in data.get("disks", []):
        disks[d["Number"]] = Disk(
            number=d["Number"], name=d["Name"], bus=d["Bus"], size=d["Size"], style=d["Style"],
            health=d["Health"], status=d["Status"], serial=d["Serial"],
            is_system=d["IsSystem"] or d["IsBoot"], read_only=d["ReadOnly"], offline=d["Offline"],
            sector=d["Sector"] or 512, phys_sector=d["PhysSector"] or 512, no_media=d["Size"] == 0)
    for p in data.get("parts", []):
        disk = disks.get(p["Disk"])
        if not disk:
            continue
        vol = Volume(disk=p["Disk"], number=p["Num"], letter=p["Letter"], offset=p["Offset"],
                     size=p["Size"], ptype=p["Type"])
        info = vols_by_letter.get(p["Letter"]) if p["Letter"] else None
        if not info:
            for ap in p.get("Paths") or []:
                if ap in vols_by_path:
                    info = vols_by_path[ap]
                    break
        if info:
            vol.has_volume = True
            vol.fs, vol.label, vol.health, vol.free = info["FS"], info["Label"], info["Health"], info["Free"]
        disk.volumes.append(vol)
    # Card readers and dead flash drives show up in WMI with no media but are missing from Get-Disk.
    for w in data.get("wmi", []):
        if w["Index"] not in disks and (not w["MediaLoaded"] or not w["Size"]):
            if "USB" in w["Interface"].upper():
                disks[w["Index"]] = Disk(number=w["Index"], name=w["Model"], bus="USB", size=0,
                                         status="No Media", no_media=True)
    ordered = sorted(disks.values(), key=lambda d: (not d.external, d.number))
    return Inventory(ordered, data.get("pnp", []))


def image_as_disk(path: str) -> Disk:
    return Disk(number=-1, name=os.path.basename(path), bus="Image", size=os.path.getsize(path),
                style="", health="", status="Image file", image_path=os.path.abspath(path))


def disk_of_path(path: str, inv: Inventory) -> Disk | None:
    """Which physical disk a folder lives on (None for network paths)."""
    drive = os.path.splitdrive(os.path.abspath(path))[0].rstrip(":").upper()
    if len(drive) != 1:
        return None
    for d in inv.disks:
        if drive in [x.upper() for x in d.letters]:
            return d
    return None
