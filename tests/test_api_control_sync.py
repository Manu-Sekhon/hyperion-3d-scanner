"""
Unit tests for HTTP control endpoints, empty body handling, and Web UI controller sync.
"""

from __future__ import annotations

import sys
import time
from pathlib import Path
from unittest.mock import MagicMock, patch

PROJECT_ROOT = Path(__file__).resolve().parent.parent
if str(PROJECT_ROOT) not in sys.path:
    sys.path.insert(0, str(PROJECT_ROOT))

from fastapi.testclient import TestClient

from main import ScannerController
from server.app import create_app


def test_api_empty_post_bodies():
    """Verify POST /api/pause, /api/stop, /api/home, and /api/start accept Content-Type: application/json with empty body."""
    controller = ScannerController()
    app = create_app(controller)
    client = TestClient(app)

    # 1. /api/pause with empty body
    res_pause = client.post("/api/pause", headers={"Content-Type": "application/json"}, content=b"")
    assert res_pause.status_code == 200
    assert res_pause.json().get("ok") is True
    assert "state" in res_pause.json()

    # 2. /api/stop with empty body
    res_stop = client.post("/api/stop", headers={"Content-Type": "application/json"}, content=b"")
    assert res_stop.status_code == 200
    assert res_stop.json().get("ok") is True
    assert res_stop.json().get("state") == "idle"

    # 3. /api/home with empty body
    res_home = client.post("/api/home", headers={"Content-Type": "application/json"}, content=b"")
    assert res_home.status_code == 200
    assert res_home.json().get("ok") is True
    assert res_home.json().get("state") == "homing"

    # 4. /api/start with empty body (defaults to standard preset)
    controller.state = "IDLE"
    with patch.object(controller, "_run_scan_worker"):
        res_start = client.post("/api/start", headers={"Content-Type": "application/json"}, content=b"")
        assert res_start.status_code == 200
        assert res_start.json().get("ok") is True
        assert res_start.json().get("preset") == "STANDARD"


def test_api_status_consistent_fields():
    """Verify GET /api/status returns all required fields consistently."""
    controller = ScannerController()
    app = create_app(controller)
    client = TestClient(app)

    res = client.get("/api/status")
    assert res.status_code == 200
    data = res.json()

    for required_key in ["state", "progress", "z_mm", "theta_deg", "points_count", "message"]:
        assert required_key in data, f"Missing required status key: {required_key}"

    assert isinstance(data["progress"], (int, float))
    assert isinstance(data["z_mm"], (int, float))
    assert isinstance(data["theta_deg"], (int, float))
    assert isinstance(data["points_count"], int)
    assert isinstance(data["message"], str)


def test_pause_toggle_state_sync():
    """Verify /api/pause toggles between scanning and paused states."""
    controller = ScannerController()
    app = create_app(controller)
    client = TestClient(app)

    controller.state = "SCANNING"
    t0 = time.perf_counter()
    res1 = client.post("/api/pause")
    dt1 = (time.perf_counter() - t0) * 1000
    assert res1.status_code == 200
    assert dt1 < 50.0  # Must return immediately < 50 ms
    assert str(controller.state).upper() == "PAUSED"
    assert res1.json()["state"] == controller.state

    # Second toggle: should resume
    t0 = time.perf_counter()
    res2 = client.post("/api/pause")
    dt2 = (time.perf_counter() - t0) * 1000
    assert res2.status_code == 200
    assert dt2 < 50.0
    assert str(controller.state).upper() == "SCANNING"
    assert res2.json()["state"] == controller.state


def test_stop_abort_and_background_homing():
    """Verify /api/stop sets abort event, clears pause, sets state idle, and homes in background."""
    controller = ScannerController()
    controller.state = "SCANNING"
    controller._paused = True
    controller._pause_event.clear()

    homed = False

    def mock_safe_home():
        nonlocal homed
        homed = True

    controller._safe_home_z = MagicMock(side_effect=mock_safe_home)

    app = create_app(controller)
    client = TestClient(app)

    t0 = time.perf_counter()
    res = client.post("/api/stop")
    dt = (time.perf_counter() - t0) * 1000
    assert res.status_code == 200
    assert dt < 50.0  # Non-blocking immediate return
    assert res.json()["state"] == "idle"
    assert controller._paused is False
    assert controller._pause_event.is_set()

    # Wait briefly for background thread to invoke safe_home_z
    time.sleep(0.1)
    controller._safe_home_z.assert_called_once()


def test_home_aborts_active_scan():
    """Verify /api/home aborts active scan and homing runs in background."""
    controller = ScannerController()
    controller.state = "SCANNING"

    controller._safe_home_z = MagicMock()

    app = create_app(controller)
    client = TestClient(app)

    t0 = time.perf_counter()
    res = client.post("/api/home")
    dt = (time.perf_counter() - t0) * 1000
    assert res.status_code == 200
    assert dt < 50.0
    assert res.json()["state"] == "homing"

    time.sleep(0.1)
    controller._safe_home_z.assert_called_once()


def test_hardware_ui_glitch_does_not_cause_500():
    """Verify UI/OLED exceptions do not cause HTTP 500 on pause/stop/home."""
    controller = ScannerController()
    controller.ui.set_led_state = MagicMock(side_effect=RuntimeError("I2C Bus Glitch"))
    controller.ui.update_oled = MagicMock(side_effect=OSError("Remote I/O Error"))

    app = create_app(controller)
    client = TestClient(app)

    # Pause call should not raise 500
    res_pause = client.post("/api/pause")
    assert res_pause.status_code == 200

    # Stop call should not raise 500
    res_stop = client.post("/api/stop")
    assert res_stop.status_code == 200

    # Home call should not raise 500
    res_home = client.post("/api/home")
    assert res_home.status_code == 200


def test_home_returns_409_if_scan_thread_active_and_refuses_to_exit():
    """Verify /api/home returns 409 if active scan thread does not exit within bounded wait."""
    controller = ScannerController()
    controller.state = "SCANNING"

    mock_scan_thread = MagicMock()
    mock_scan_thread.is_alive.return_value = True
    controller._scan_thread = mock_scan_thread
    controller._safe_home_z = MagicMock()

    app = create_app(controller)
    client = TestClient(app)

    res = client.post("/api/home")
    assert res.status_code == 409
    assert "Scan thread still active" in res.json().get("detail", "")
    # Must NOT move Z if scan thread is still active
    controller._safe_home_z.assert_not_called()


def test_home_waits_for_scan_thread_to_exit_before_moving_z():
    """Verify /api/home signals abort, waits for scan thread to exit, and then moves Z."""
    controller = ScannerController()
    controller.state = "SCANNING"

    mock_scan_thread = MagicMock()
    # is_alive returns True initially, then False once join is called
    alive_states = [True, False]
    mock_scan_thread.is_alive.side_effect = lambda: alive_states.pop(0) if alive_states else False

    controller._scan_thread = mock_scan_thread
    controller._safe_home_z = MagicMock()

    app = create_app(controller)
    client = TestClient(app)

    res = client.post("/api/home")
    assert res.status_code == 200
    assert res.json().get("state") == "homing"
    assert controller._abort_event.is_set() is False  # cleared before homing

    time.sleep(0.05)
    controller._safe_home_z.assert_called_once()


def test_realtime_point_streaming_live_per_step():
    """Verify scan loop streams points live per step rather than buffering full rings."""
    controller = ScannerController()
    emitted_batches: list[list] = []

    def mock_emit_points(pts, **kwargs):
        emitted_batches.append(pts)

    controller._emit_points = mock_emit_points
    # Set mock sensor to return a cylinder radius reading within bed bounds (50mm from axis)
    controller.sensor.read_mm = MagicMock(return_value=controller.center_distance_mm - 50.0)

    # Abort scan after 3 steps
    step_counter = 0
    orig_rotate = controller.motors.rotate_theta_smooth

    def step_and_abort(*args, **kwargs):
        nonlocal step_counter
        step_counter += 1
        if step_counter >= 3:
            controller._abort_event.set()
        return orig_rotate(*args, **kwargs)

    controller.motors.rotate_theta_smooth = step_and_abort

    # Run the worker directly
    controller.preset_name = "FAST"
    controller.max_z_mm = 1.0
    controller._run_scan_worker()

    # Must have streamed each point live per step (at least 2 batches of 1 point)
    assert len(emitted_batches) >= 2, f"Expected per-step emissions, got {len(emitted_batches)} batches"
    for batch in emitted_batches:
        assert len(batch) == 1, f"Expected 1 point per live emission, got {len(batch)}"


def test_start_scan_synchronous_scanning_state_and_409_conflict():
    """Verify POST /api/start sets state to PROBING before returning and returns 409 if called again while probing/scanning."""
    controller = ScannerController()
    controller.state = "IDLE"
    app = create_app(controller)
    client = TestClient(app)

    with patch.object(controller, "_run_scan_worker"):
        res1 = client.post("/api/start", json={"preset": "STANDARD"})
        assert res1.status_code == 200
        assert str(controller.state).upper() in ("PROBING", "SCANNING")

        # Calling /api/start again while in PROBING must return 409 Conflict
        res2 = client.post("/api/start", json={"preset": "STANDARD"})
        assert res2.status_code == 409
        assert "Cannot start scan" in res2.json().get("detail", "")


def test_mesh_runs_in_worker_preserves_raw_points_and_returns_metadata_only():
    """Verify POST /api/mesh accepts {shape: 'auto', snap: true, glossy: false}, runs without modifying controller.points, and returns {shape, snapped, fit_rms, stl_url} with no point arrays."""
    import math

    controller = ScannerController()
    app = create_app(controller)
    client = TestClient(app)

    # Set up raw cylinder points
    raw_pts = []
    for z in range(15):
        for k in range(30):
            th = 2.0 * math.pi * k / 30.0
            r = 25.0
            raw_pts.append([round(r * math.cos(th), 2), round(r * math.sin(th), 2), float(z)])

    controller.points = [p[:] for p in raw_pts]
    controller.raw_points = [p[:] for p in raw_pts]

    res = client.post("/api/mesh", json={"shape": "auto", "snap": True, "glossy": False})
    assert res.status_code == 200
    data = res.json()

    assert data.get("ok") is True
    assert data.get("status") == "ok"
    assert "shape" in data
    assert "snapped" in data
    assert "fit_rms" in data
    assert "triangles" in data
    assert "layers" in data
    assert "glossy" in data
    assert data.get("stl_url") == "/api/download/stl"

    # Strictly verify NO point arrays in response
    assert "smoothed_points" not in data
    assert "points" not in data

    # Strictly verify controller.points and controller.raw_points were NOT modified
    assert controller.points == raw_pts
    assert controller.raw_points == raw_pts


def test_mesh_with_keyword_arguments_fallback_points_and_download():
    """Verify POST /api/mesh accepts smooth and shiny kwargs, recovers points from scan/example if memory empty, sets last_stl_path, and allows STL download."""
    import math

    controller = ScannerController()
    app = create_app(controller)
    client = TestClient(app)

    raw_pts = []
    for z in range(15):
        for k in range(30):
            th = 2.0 * math.pi * k / 30.0
            r = 25.0
            raw_pts.append([round(r * math.cos(th), 2), round(r * math.sin(th), 2), float(z)])

    controller.points = [p[:] for p in raw_pts]
    controller.raw_points = [p[:] for p in raw_pts]

    # 1. Accepts smooth=True and shiny=True without crashing
    res_shiny = client.post("/api/mesh", json={"smooth": True, "shape": "auto", "snap": True, "shiny": True})
    assert res_shiny.status_code == 200
    assert res_shiny.json().get("glossy") is True
    assert controller.last_stl_path is not None

    # 2. Downloads work right after /api/mesh
    res_dl = client.get("/api/download/stl")
    assert res_dl.status_code == 200
    assert len(res_dl.content) > 100

    res_mesh_stl = client.get("/api/mesh/stl")
    assert res_mesh_stl.status_code == 200
    assert len(res_mesh_stl.content) > 100

    # 3. If controller.points is empty, falls back to existing scan/example on disk
    controller.points = []
    controller.raw_points = []
    res_empty_fallback = client.post("/api/mesh", json={"smooth": True, "shape": "auto", "snap": True, "glossy": False})
    assert res_empty_fallback.status_code == 200
    assert res_empty_fallback.json().get("ok") is True



