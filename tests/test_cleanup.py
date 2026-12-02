from __future__ import annotations

import sys
import time
from pathlib import Path

PROJECT_ROOT = Path(__file__).resolve().parent.parent
if str(PROJECT_ROOT) not in sys.path:
    sys.path.insert(0, str(PROJECT_ROOT))

from deploy.cleanup_scans import get_scan_groups, run_retention_cleanup


def test_fifo_count_quota(tmp_path):
    """Verifies that cleanup retains only the newest N scans regardless of timestamps."""
    scans_dir = tmp_path / "scans"
    scans_dir.mkdir()

    base_time = 1770000000.0  # Future synced time
    # Create 35 dummy scans with distinct timestamps
    for i in range(35):
        stem = f"scan_{i:03d}"
        f = scans_dir / f"{stem}.stl"
        f.write_bytes(b"STL")
        mtime = base_time + (i * 100)
        import os
        os.utime(f, (mtime, mtime))

    # Run cleanup with max_scans=30 and clock_synced=False to isolate FIFO logic
    res = run_retention_cleanup(
        scans_dir=scans_dir,
        max_scans=30,
        min_free_pct=0.0,
        retention_days=100.0,
        force_clock_synced=False,
    )

    assert len(res["deleted_scans"]) == 5
    assert res["remaining_scans"] == 30

    remaining_groups = get_scan_groups(scans_dir)
    remaining_stems = {g[0] for g in remaining_groups}

    # The 5 oldest scans (000, 001, 002, 003, 004) must be deleted
    for i in range(5):
        assert f"scan_{i:03d}" not in remaining_stems

    # The 30 newest scans (005 through 034) must be preserved
    for i in range(5, 35):
        assert f"scan_{i:03d}" in remaining_stems


def test_clock_sync_gate_prevents_false_purges(tmp_path):
    """
    Verifies that on an RTC-less boot where clock_synced is False,
    scans are NOT deleted by mtime age comparison.
    """
    scans_dir = tmp_path / "scans"
    scans_dir.mkdir()

    # Create scans with stale epoch timestamps (e.g. Raspberry Pi booting at epoch 0)
    for i in range(5):
        stem = f"rtc_scan_{i}"
        f = scans_dir / f"{stem}.xyz"
        f.write_text("0 0 0")
        import os
        os.utime(f, (1000.0, 1000.0))

    # Run cleanup with force_clock_synced=False
    res = run_retention_cleanup(
        scans_dir=scans_dir,
        max_scans=30,
        min_free_pct=0.0,
        retention_days=10.0,
        force_clock_synced=False,
    )

    # Zero scans should be purged based on age
    assert len(res["deleted_scans"]) == 0
    assert res["remaining_scans"] == 5


def test_clock_sync_gate_purges_only_when_synced(tmp_path):
    """Verifies that expired scans ARE purged once clock synchronization is confirmed."""
    scans_dir = tmp_path / "scans"
    scans_dir.mkdir()

    now = time.time()
    old_time = now - (15 * 86400)  # 15 days ago (older than 10-day retention)
    fresh_time = now - (2 * 86400)  # 2 days ago

    import os
    # Old scan
    f_old = scans_dir / "old_scan.stl"
    f_old.write_bytes(b"OLD")
    os.utime(f_old, (old_time, old_time))

    # Fresh scan
    f_fresh = scans_dir / "fresh_scan.stl"
    f_fresh.write_bytes(b"FRESH")
    os.utime(f_fresh, (fresh_time, fresh_time))

    # Run cleanup with confirmed clock sync
    res = run_retention_cleanup(
        scans_dir=scans_dir,
        max_scans=30,
        min_free_pct=0.0,
        retention_days=10.0,
        force_clock_synced=True,
    )

    assert "old_scan" in res["deleted_scans"]
    assert "fresh_scan" not in res["deleted_scans"]
    assert res["remaining_scans"] == 1
    assert (scans_dir / "fresh_scan.stl").exists()
    assert not (scans_dir / "old_scan.stl").exists()
