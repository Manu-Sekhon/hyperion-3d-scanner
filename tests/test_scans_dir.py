"""Tests for scans directory resolution, self-healing fallbacks, atomic STL writing, and point cloud immutability."""

import math
import os
import sys
from pathlib import Path

PROJECT_ROOT = Path(__file__).resolve().parent.parent
if str(PROJECT_ROOT) not in sys.path:
    sys.path.insert(0, str(PROJECT_ROOT))

import pytest
from fastapi.testclient import TestClient

import config
from main import ScannerController
from server.app import create_app
from shape_mesher import build_smooth_stl


def _generate_dummy_cylinder_points(layers: int = 10, pts_per_layer: int = 20, radius: float = 20.0):
    pts = []
    for z in range(layers):
        for k in range(pts_per_layer):
            th = 2.0 * math.pi * k / float(pts_per_layer)
            r = radius + (k % 2) * 0.5
            pts.append([round(r * math.cos(th), 2), round(r * math.sin(th), 2), float(z)])
    return pts


def test_get_scans_dir_creates_missing_directory(tmp_path, monkeypatch):
    """Verify get_scans_dir creates missing directory hierarchy and returns writable Path."""
    target = tmp_path / "custom" / "nested" / "scans"
    assert not target.exists()

    monkeypatch.setenv("HYPERION_SCANS_DIR", str(target))
    monkeypatch.setattr(config, "SCAN_OUTPUT_DIR", target)

    resolved = config.get_scans_dir()
    assert resolved == target.resolve()
    assert target.is_dir()
    assert os.access(target, os.W_OK)


def test_unwritable_scans_dir_fallback_and_api_mesh(tmp_path, monkeypatch):
    """Verify unwritable directory (0o500) triggers fallback to writable path, and /api/mesh succeeds."""
    locked = tmp_path / "locked_dir"
    locked.mkdir(parents=True, exist_ok=True)
    locked.chmod(0o500)

    app_dir = tmp_path / "app"
    app_scans = app_dir / "scans"
    app_scans.mkdir(parents=True, exist_ok=True)

    monkeypatch.setenv("HYPERION_SCANS_DIR", str(locked))
    monkeypatch.setattr(config, "BASE_DIR", app_dir)
    monkeypatch.setattr(config, "SCAN_OUTPUT_DIR", locked)

    resolved = config.get_scans_dir()
    assert resolved != locked.resolve()
    assert os.access(resolved, os.W_OK)

    # Test /api/mesh under this configuration
    controller = ScannerController()
    raw_pts = _generate_dummy_cylinder_points()
    controller.points = [p[:] for p in raw_pts]
    controller.raw_points = [p[:] for p in raw_pts]

    app = create_app(controller)
    client = TestClient(app)

    res = client.post("/api/mesh", json={"shape": "auto", "snap": True, "glossy": False})
    assert res.status_code == 200, res.text
    data = res.json()
    assert data["ok"] is True
    assert data["stl_url"] == "/api/download/stl"
    assert "triangles" in data
    assert getattr(controller, "last_stl_path", None) is not None
    assert Path(controller.last_stl_path).is_file()


def test_stale_readonly_latest_stl_replaced_atomically(tmp_path):
    """Verify stale read-only latest.stl (mode 0o444) is cleanly replaced via atomic tmpfile + os.replace."""
    scans_dir = tmp_path / "scans"
    scans_dir.mkdir(parents=True, exist_ok=True)
    stale_stl = scans_dir / "latest.stl"
    stale_stl.write_text("old stale unparseable stl contents", encoding="utf-8")
    stale_stl.chmod(0o444)

    # Confirm direct open for writing fails with PermissionError
    with pytest.raises(PermissionError):
        with open(stale_stl, "wb") as f:
            f.write(b"should fail")

    # Reconstruct via shape_mesher.build_smooth_stl
    raw_pts = _generate_dummy_cylinder_points()
    res = build_smooth_stl(raw_pts, str(stale_stl), shape="circle")
    assert res["triangles"] > 0
    assert stale_stl.is_file()

    header = stale_stl.read_bytes()[:26]
    assert header == b"Hyperion 3D smoothed solid"


def test_controller_points_and_raw_points_untouched(tmp_path, monkeypatch):
    """Verify controller.points and controller.raw_points remain identical and unmodified by meshing."""
    scans_dir = tmp_path / "scans"
    scans_dir.mkdir(parents=True, exist_ok=True)
    monkeypatch.setattr(config, "SCAN_OUTPUT_DIR", scans_dir)

    controller = ScannerController()
    raw_pts = _generate_dummy_cylinder_points()
    controller.points = [p[:] for p in raw_pts]
    controller.raw_points = [p[:] for p in raw_pts]

    orig_pts = [p[:] for p in controller.points]
    orig_raw = [p[:] for p in controller.raw_points]

    app = create_app(controller)
    client = TestClient(app)

    res = client.post("/api/mesh", json={"shape": "auto", "snap": True, "glossy": False})
    assert res.status_code == 200

    assert controller.points == orig_pts
    assert controller.raw_points == orig_raw
