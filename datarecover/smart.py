"""Reads the drive's built-in health record (S.M.A.R.T.) through smartmontools."""
from __future__ import annotations

import json

from .util import SMARTCTL, run

# attribute id -> plain-language name; a non-zero raw value on any of these means physical damage
CRITICAL_ATTRS = {
    5: "areas the drive has already had to replace",
    187: "errors the drive could not correct",
    196: "replacement events",
    197: "areas waiting to be replaced",
    198: "areas that cannot be read at all",
}


def read(disk_number: int) -> dict:
    """Returns {'available', 'passed', 'problems': [str], 'temperature', 'hours', 'wear'}."""
    result = {"available": False, "passed": None, "problems": [], "temperature": None,
              "hours": None, "wear": None, "model": ""}
    data = None
    for extra in ([], ["-d", "sat"], ["-d", "sntjmicron"], ["-d", "sntrealtek"]):
        rc, out, _ = run([SMARTCTL(), "-j", "-a", *extra, f"/dev/pd{disk_number}"], timeout=60)
        try:
            data = json.loads(out)
        except ValueError:
            continue
        if "smart_status" in data or "ata_smart_attributes" in data or "nvme_smart_health_information_log" in data:
            break
    if not data:
        return result
    result["model"] = data.get("model_name", "")
    status = data.get("smart_status")
    if status is None and "ata_smart_attributes" not in data and "nvme_smart_health_information_log" not in data:
        return result
    result["available"] = True
    if status is not None:
        result["passed"] = bool(status.get("passed"))
        if not result["passed"]:
            result["problems"].append("The drive's own self-check reports that it is failing.")
    for row in data.get("ata_smart_attributes", {}).get("table", []):
        raw = row.get("raw", {}).get("value", 0)
        if row.get("id") in CRITICAL_ATTRS and raw:
            count = raw & 0xFFFF
            if count:
                result["problems"].append(f"{count:,} {CRITICAL_ATTRS[row['id']]}.")
        if row.get("id") == 199 and raw:
            result["problems"].append(f"{raw & 0xFFFF:,} data-cable errors (often a bad cable or port).")
    nv = data.get("nvme_smart_health_information_log")
    if nv:
        if nv.get("critical_warning"):
            result["problems"].append("The drive reports a critical warning.")
        if nv.get("media_errors"):
            result["problems"].append(f"{nv['media_errors']:,} data errors recorded.")
        result["wear"] = nv.get("percentage_used")
        if (nv.get("percentage_used") or 0) >= 100:
            result["problems"].append("The drive has used up its rated lifespan.")
    result["temperature"] = (data.get("temperature") or {}).get("current")
    result["hours"] = (data.get("power_on_time") or {}).get("hours")
    return result
