"""
Diagnostics and hardware health logging API for Hyperion 3D.
"""

from __future__ import annotations

import getpass
import os
import shutil
import subprocess
from pathlib import Path
from typing import Any, Dict

from fastapi import APIRouter

import config

router = APIRouter(prefix="/api/log")


def _run(cmd: list[str], t: float = 5.0) -> str:
    try:
        return subprocess.run(cmd, capture_output=True, text=True, timeout=t).stdout.strip()
    except Exception as e:
        return f"unavailable: {e}"


def _tail(path: str, n: int = 40) -> str:
    try:
        with open(path, "r", errors="replace") as f:
            return "".join(f.readlines()[-n:]).strip() or "(empty)"
    except Exception:
        return "(no file)"


def _health() -> str:
    out = []
    try:
        temp_raw = open("/sys/class/thermal/thermal_zone0/temp").read()
        out.append("cpu temp %.1f C" % (int(temp_raw) / 1000.0))
    except Exception:
        pass

    th = _run(["vcgencmd", "get_throttled"])
    if "0x" in th:
        try:
            v = int(th.split("0x")[1].strip(), 16)
            reasons = []
            if v & 0x1:
                reasons.append("UNDERVOLTAGE now")
            if v & 0x10000:
                reasons.append("had undervoltage")
            if v & 0x8:
                reasons.append("overheated")
            out.append(f"throttled {hex(v)}: {', '.join(reasons) if reasons else 'ok'}")
        except Exception:
            pass

    try:
        du = shutil.disk_usage("/")
        out.append("disk free %.1f GB (%.1f%%)" % (du.free / 1e9, (du.free / du.total) * 100.0))
        lines = open("/proc/meminfo").readlines()[:3:2]
        out.append("memory " + " ".join(line.split()[1] + "kB" for line in lines) + " (total, available)")
        out.append("uptime %.0f min" % (float(open("/proc/uptime").read().split()[0]) / 60.0))
    except Exception:
        pass

    try:
        scans_dir = config.get_scans_dir()
        user = getpass.getuser()
        writable = os.access(scans_dir, os.W_OK)
        out.append(f"scans dir {scans_dir} (user: {user}, writable={writable})")
    except Exception:
        pass

    out.append("i2c devices: " + (_run(["i2cdetect", "-y", "1"]).replace("\n", " | ")[:200] or "n/a"))
    return "\n".join(out)


@router.get("")
def get_log(lines: int = 60) -> Dict[str, Any]:
    clamped_lines = str(min(max(lines, 10), 200))

    # Try hyperion.service first, fallback to scanner.service
    service_log = _run(["journalctl", "-u", "hyperion.service", "-n", clamped_lines, "--no-pager", "-o", "short-iso"])
    if "(no file)" in service_log or not service_log:
        service_log = _run(["journalctl", "-u", "scanner.service", "-n", clamped_lines, "--no-pager", "-o", "short-iso"])

    crash_log = _tail("/var/log/hyperion/scanner_crash.log")
    if crash_log == "(no file)":
        crash_log = _tail(str(Path(__file__).resolve().parent.parent / "scanner_crash.log"))
    if crash_log == "(no file)":
        crash_log = _tail("/boot/firmware/scanner_crash.log")

    return {
        "pi_health": _health(),
        "service_log": service_log,
        "crash_log": crash_log,
    }
