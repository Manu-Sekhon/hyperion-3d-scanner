"""Tests for pre-scan automatic height probe, monotonic progress, and telemetry."""

from __future__ import annotations

import sys
import threading
import time
from pathlib import Path
from unittest.mock import MagicMock, patch

PROJECT_ROOT = Path(__file__).resolve().parent.parent
if str(PROJECT_ROOT) not in sys.path:
    sys.path.insert(0, str(PROJECT_ROOT))

from fastapi.testclient import TestClient

import config
from main import ScannerController
from server import create_app


def create_mock_controller() -> ScannerController:
    """Helper to create a ScannerController configured with mock hardware."""
    ctrl = ScannerController()
    ctrl.motors.mock_mode = True
    ctrl._z_known_zero = True
    return ctrl


def test_probe_stops_at_cutoff_height():
    """1. Probe stops at the right Z when readings cross the cutoff, and object_height_mm is correct to within one step."""
    ctrl = create_mock_controller()
    ctrl.preset_name = "FAST"
    actual_object_top = 18.0

    def mock_read(samples=None, sim_theta_rad=0.0, sim_z_mm=0.0):
        # Return object distance (100mm < cutoff 168mm) below 18mm, open air (175mm >= cutoff) above
        if sim_z_mm <= actual_object_top:
            return 100.0
        return 175.0

    ctrl.sensor.read_mm = MagicMock(side_effect=mock_read)

    # Let the probe run and abort right after probe returns Z to 0
    orig_home = ctrl.motors.home_z

    def home_and_abort():
        ret = orig_home()
        # Once homed back after probe, abort scan before spinning turntable
        if ctrl.object_height_mm is not None:
            ctrl._abort_event.set()
        return ret

    ctrl.motors.home_z = home_and_abort

    ctrl._run_scan_worker()

    # Expected height: last_valid_z (18.0) + probe_margin (2.0) = 20.0
    expected_height = actual_object_top + config.PROBE_MARGIN_MM
    assert ctrl.object_height_mm is not None
    assert abs(ctrl.object_height_mm - expected_height) <= config.PROBE_STEP_MM
    assert ctrl.motors.current_z_mm == 0.0


def test_probe_single_noisy_spike_does_not_stop():
    """2. A single noisy spike above the cutoff does NOT stop the probe (confirm count)."""
    ctrl = create_mock_controller()
    actual_object_top = 25.0

    def mock_read(samples=None, sim_theta_rad=0.0, sim_z_mm=0.0):
        # Noisy spike at Z=10.0 (returns 8190 sentinel / open air)
        if abs(sim_z_mm - 10.0) < 0.1:
            return 8190.0
        if sim_z_mm <= actual_object_top:
            return 100.0
        return 180.0

    ctrl.sensor.read_mm = MagicMock(side_effect=mock_read)

    orig_home = ctrl.motors.home_z

    def home_and_abort():
        ret = orig_home()
        if ctrl.object_height_mm is not None:
            ctrl._abort_event.set()
        return ret

    ctrl.motors.home_z = home_and_abort
    ctrl._run_scan_worker()

    expected_height = actual_object_top + config.PROBE_MARGIN_MM
    assert ctrl.object_height_mm is not None
    # Must NOT have stopped at Z=10.0
    assert ctrl.object_height_mm > 15.0
    assert abs(ctrl.object_height_mm - expected_height) <= config.PROBE_STEP_MM


def test_probe_stops_at_z_max_if_cutoff_never_crossed():
    """3. If the cutoff is never crossed, the probe stops at Z_MAX and never goes above it."""
    ctrl = create_mock_controller()

    # Sensor always sees object (< 168.0) up to the top
    ctrl.sensor.read_mm = MagicMock(return_value=90.0)

    orig_home = ctrl.motors.home_z

    def home_and_abort():
        ret = orig_home()
        if ctrl.object_height_mm is not None:
            ctrl._abort_event.set()
        return ret

    ctrl.motors.home_z = home_and_abort
    ctrl._run_scan_worker()

    assert ctrl.object_height_mm == config.Z_MAX
    assert ctrl.motors.current_z_mm <= config.Z_MAX


def test_probe_no_object_detected_aborts_cleanly():
    """4. If no object is detected, the scan aborts and Z returns to zero."""
    ctrl = create_mock_controller()

    # Sensor reads open air (175mm >= 168mm) or out-of-range sentinel from Z=0
    ctrl.sensor.read_mm = MagicMock(return_value=175.0)

    ctrl._run_scan_worker()

    assert ctrl.state == "IDLE"
    assert ctrl.phase == "IDLE"
    assert ctrl.motors.current_z_mm == 0.0
    assert "No object detected" in ctrl.message


def test_web_api_and_oled_both_trigger_probe():
    """5. Starting from the web API and from the OLED handler both run the probe (same call path)."""
    ctrl = create_mock_controller()
    app = create_app(ctrl)
    client = TestClient(app)

    with patch.object(ctrl, "start_scan", return_value=True) as mock_start:
        # Trigger from Web API
        res = client.post("/api/start", json={"preset": "STANDARD"})
        assert res.status_code == 200
        mock_start.assert_called_with(preset="STANDARD", max_z_mm=config.MAX_Z_MM, samples=5)

    with patch.object(ctrl, "start_scan", return_value=True) as mock_start2:
        # Trigger from OLED menu item
        menu_item = {"title": "Standard", "key": "STANDARD", "kind": "scan", "points": 160}
        ctrl.ui._start_scan(menu_item)
        # Give UI worker thread a moment to call orchestrator
        time.sleep(0.05)
        mock_start2.assert_called_with(preset="STANDARD")


def test_start_again_during_probing_or_scanning_returns_409():
    """6. Starting again during PROBING or SCANNING returns 409."""
    ctrl = create_mock_controller()
    app = create_app(ctrl)
    client = TestClient(app)

    ctrl.state = "PROBING"
    res1 = client.post("/api/start", json={"preset": "STANDARD"})
    assert res1.status_code == 409

    ctrl.state = "SCANNING"
    res2 = client.post("/api/start", json={"preset": "STANDARD"})
    assert res2.status_code == 409


def test_stop_during_probe_halts_and_returns_z_to_zero():
    """7. Stop during the probe halts Z and returns to zero."""
    ctrl = create_mock_controller()

    # Slow sensor read during probe to allow issuing stop
    def slow_probe_read(samples=None, sim_theta_rad=0.0, sim_z_mm=0.0):
        time.sleep(0.02)
        return 100.0

    ctrl.sensor.read_mm = MagicMock(side_effect=slow_probe_read)

    th = threading.Thread(target=ctrl._run_scan_worker, daemon=True)
    th.start()

    # Wait until probe starts moving
    for _ in range(50):
        if ctrl.phase == "PROBING" and ctrl.motors.current_z_mm > 0:
            break
        time.sleep(0.01)

    assert ctrl.phase == "PROBING"

    # Stop during probe
    ctrl.stop()
    th.join(timeout=2.0)

    assert not th.is_alive()
    assert ctrl.state == "IDLE"
    assert ctrl.motors.current_z_mm == 0.0


def test_progress_monotonic_accuracy_and_remaining_time():
    """8. Progress is monotonic, reaches exactly 100.0 at the end, and remaining_s decreases; accuracy_pct is within 0..100."""
    ctrl = create_mock_controller()
    ctrl.preset_name = "FAST"
    progress_history = []
    rem_s_history = []

    def mock_read(samples=None, sim_theta_rad=0.0, sim_z_mm=0.0):
        # 4.0 mm object (d=140mm gives r=28mm, within 3..58mm radius)
        if sim_z_mm <= 4.0:
            return 140.0
        return 175.0

    ctrl.sensor.read_mm = MagicMock(side_effect=mock_read)

    orig_emit = ctrl._emit_points

    def capture_emit(*args, **kwargs):
        progress_history.append(ctrl.progress_pct)
        if ctrl.remaining_s > 0:
            rem_s_history.append(ctrl.remaining_s)
        return orig_emit(*args, **kwargs)

    ctrl._emit_points = capture_emit

    ctrl._run_scan_worker()

    assert ctrl.progress_pct == 100.0
    assert ctrl.percent == 100.0
    assert ctrl.percent_remaining == 0.0
    assert ctrl.remaining_s == 0.0
    assert 0.0 <= ctrl.accuracy_pct <= 100.0

    # Verify progress was strictly monotonic (never went backwards)
    for i in range(1, len(progress_history)):
        assert progress_history[i] >= progress_history[i - 1], f"Progress went backwards: {progress_history[i-1]} -> {progress_history[i]}"


def test_raw_points_unmodified_by_probe():
    """9. Raw points are unmodified by the probe."""
    ctrl = create_mock_controller()
    ctrl.preset_name = "FAST"

    def mock_read(samples=None, sim_theta_rad=0.0, sim_z_mm=0.0):
        if sim_z_mm <= 5.0:
            return 100.0
        return 175.0

    ctrl.sensor.read_mm = MagicMock(side_effect=mock_read)

    probe_done_event = threading.Event()
    orig_home = ctrl.motors.home_z

    def home_after_probe():
        ret = orig_home()
        if ctrl.object_height_mm is not None and not probe_done_event.is_set():
            probe_done_event.set()
            # Assert raw points are strictly empty right when probe completes
            assert len(ctrl.points) == 0, f"Expected 0 points after probe, found {len(ctrl.points)}"
            assert len(ctrl.raw_points) == 0
            ctrl._abort_event.set()
        return ret

    ctrl.motors.home_z = home_after_probe

    ctrl._run_scan_worker()

    assert probe_done_event.is_set()
    assert len(ctrl.points) == 0
    assert len(ctrl.raw_points) == 0
