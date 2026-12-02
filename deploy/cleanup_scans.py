#!/usr/bin/env python3
"""
Hyperion 3D — Automated Scan Retention & Storage Cleanup Daemon
Eliminates RTC-less false-positive deletion bombs via multi-tier retention policy:
1. FIFO Count Quota: Strict limit on maximum stored scans (default N=30).
2. Disk Space Threshold: Triggers pruning only when free capacity drops below 15%.
3. Clock-Sync Gate: Bypasses timestamp-based expiration unless system clock synchronization is verified.
"""

from __future__ import annotations

import os
import shutil
import subprocess
import time
from pathlib import Path
from typing import Any, Dict, List, Optional, Tuple

ALLOWED_EXTENSIONS = {".xyz", ".ply", ".stl"}


def is_clock_synchronized() -> bool:
    """
    Checks if the system clock has been verified via browser sync, NTP, or systemd-timesyncd.
    Returns False on un-synced RTC-less boots to prevent premature deletion.
    """
    if os.path.exists("/run/hyperion_clock_synced"):
        return True

    # Check systemd-timesyncd status if available
    try:
        res = subprocess.run(
            ["timedatectl", "show", "--property=NTPSynchronized"],
            capture_output=True,
            text=True,
            timeout=1.5,
            check=False,
        )
        if "NTPSynchronized=yes" in res.stdout:
            return True
    except Exception:
        pass

    # Check sane epoch boundary (2026-01-01 00:00:00 UTC = 1767225600)
    return time.time() >= 1767225600


def get_scan_groups(scans_dir: Path) -> List[Tuple[str, float, int, List[Path]]]:
    """
    Groups scan files by common base stem.
    Returns a list of tuples: (stem, newest_mtime, total_bytes, [file_paths])
    sorted from NEWEST to OLDEST.
    """
    if not scans_dir.exists():
        return []

    groups: Dict[str, List[Path]] = {}
    for entry in scans_dir.iterdir():
        if entry.is_file() and entry.suffix.lower() in ALLOWED_EXTENSIONS:
            groups.setdefault(entry.stem, []).append(entry)

    scan_list = []
    for stem, files in groups.items():
        newest_mtime = max(f.stat().st_mtime for f in files)
        total_size = sum(f.stat().st_size for f in files)
        scan_list.append((stem, newest_mtime, total_size, files))

    # Sort descending by mtime (newest first)
    scan_list.sort(key=lambda x: x[1], reverse=True)
    return scan_list


def run_retention_cleanup(
    scans_dir: Path | str,
    max_scans: int = 30,
    min_free_pct: float = 15.0,
    retention_days: float = 10.0,
    force_clock_synced: Optional[bool] = None,
) -> Dict[str, Any]:
    """
    Executes defensive scan retention policy.
    """
    scans_path = Path(scans_dir).resolve()
    scans_path.mkdir(parents=True, exist_ok=True)

    clock_synced = is_clock_synchronized() if force_clock_synced is None else force_clock_synced
    deleted_files: List[str] = []
    deleted_scans: List[str] = []

    def delete_group(stem: str, files: List[Path]) -> None:
        for f in files:
            try:
                if f.exists():
                    f.unlink()
                    deleted_files.append(f.name)
            except OSError:
                pass
        deleted_scans.append(stem)

    scan_groups = get_scan_groups(scans_path)

    # 1. FIFO Count Quota (keep newest max_scans)
    if len(scan_groups) > max_scans:
        excess = scan_groups[max_scans:]
        scan_groups = scan_groups[:max_scans]
        for stem, _, _, files in excess:
            delete_group(stem, files)

    # 2. Disk Space Threshold (< min_free_pct triggers pruning of oldest scans)
    try:
        usage = shutil.disk_usage(scans_path)
        free_pct = (usage.free / usage.total) * 100.0 if usage.total > 0 else 100.0
    except Exception:
        free_pct = 100.0

    while free_pct < min_free_pct and scan_groups:
        oldest_stem, _, _, files = scan_groups.pop()  # remove oldest from end
        delete_group(oldest_stem, files)
        try:
            usage = shutil.disk_usage(scans_path)
            free_pct = (usage.free / usage.total) * 100.0 if usage.total > 0 else 100.0
        except Exception:
            break

    # 3. Clock-Sync Gate (only age-purge if clock sync is confirmed)
    if clock_synced and retention_days > 0:
        cutoff_epoch = time.time() - (retention_days * 86400.0)
        remaining = []
        for stem, mtime, size, files in scan_groups:
            if mtime < cutoff_epoch:
                delete_group(stem, files)
            else:
                remaining.append((stem, mtime, size, files))
        scan_groups = remaining

    return {
        "deleted_files": deleted_files,
        "deleted_scans": deleted_scans,
        "clock_synced": clock_synced,
        "remaining_scans": len(scan_groups),
        "free_pct": free_pct,
    }


def main() -> None:
    # Standard POSIX default paths
    default_dir = Path("/opt/hyperion/scans")
    if not default_dir.parent.exists():
        default_dir = Path(__file__).resolve().parent.parent / "scans"

    scans_dir = os.environ.get("SCANS_DIR", str(default_dir))
    max_scans = int(os.environ.get("RETENTION_MAX_SCANS", "30"))
    min_free_pct = float(os.environ.get("DISK_MIN_FREE_PCT", "15.0"))
    retention_days = float(os.environ.get("RETENTION_DAYS", "10.0"))

    result = run_retention_cleanup(
        scans_dir=scans_dir,
        max_scans=max_scans,
        min_free_pct=min_free_pct,
        retention_days=retention_days,
    )

    print(
        f"[Hyperion Cleanup] Removed {len(result['deleted_scans'])} scan(s) "
        f"({len(result['deleted_files'])} files). "
        f"Remaining: {result['remaining_scans']}. "
        f"Clock synced: {result['clock_synced']}. "
        f"Free space: {result['free_pct']:.1f}%."
    )


if __name__ == "__main__":
    main()
