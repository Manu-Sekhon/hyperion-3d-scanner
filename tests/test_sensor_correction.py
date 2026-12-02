"""
Unit and integration tests for unified ToF sensor correction, linear fit calibration,
center validity verification, and distance offset consolidation.
"""

from __future__ import annotations

import copy
import logging
import sys
from pathlib import Path
from unittest.mock import MagicMock

PROJECT_ROOT = Path(__file__).resolve().parent.parent
if str(PROJECT_ROOT) not in sys.path:
    sys.path.insert(0, str(PROJECT_ROOT))

import pytest
from starlette.testclient import TestClient

import config
import server.calibration_api as cal_api
from hardware.sensor import ToFSensor
from main import ScannerController
from server.app import create_app
from tools.sensor_cal import fit_calibration


@pytest.fixture(autouse=True)
def reset_calibration_state(tmp_path, monkeypatch):
    """Ensures each test has an isolated calibration file and pristine configuration state."""
    cal_file = tmp_path / "calibration.json"
    monkeypatch.setenv("CAL_FILE", str(cal_file))
    monkeypatch.setattr(config, "OFFSET_MM", 0.0)

    # Reset sensor defaults
    saved_defaults = copy.deepcopy(cal_api.DEFAULTS)
    yield
    cal_api.DEFAULTS = saved_defaults
    if cal_file.exists():
        cal_file.unlink()


class TestSensorLinearCorrection:
    def test_correction_applied_at_end_of_read_mm(self):
        sensor = ToFSensor()
        mock_hw = MagicMock()
        sensor.sensor = mock_hw
        sensor.mock_mode = False

        # Raw reading = 100.0 mm
        readings = [100.0, 100.0, 100.0]
        type(mock_hw).range = property(lambda self, r=iter(readings): next(r))

        sensor.gain = 1.05
        sensor.offset_mm = -2.00
        sensor.enabled = True
        sensor.use_dist_table = False

        # Corrected = 1.05 * 100.0 - 2.0 = 103.00 mm
        val = sensor.read_mm(samples=3)
        assert val == 103.0
        assert sensor.last_raw_mm == 100.0

    def test_enabled_false_passthrough(self):
        sensor = ToFSensor()
        mock_hw = MagicMock()
        sensor.sensor = mock_hw
        sensor.mock_mode = False

        readings = [100.0, 100.0, 100.0]
        type(mock_hw).range = property(lambda self, r=iter(readings): next(r))

        sensor.gain = 1.50
        sensor.offset_mm = 20.0
        sensor.enabled = False  # Passthrough raw

        val = sensor.read_mm(samples=3)
        assert val == 100.0
        assert sensor.last_raw_mm == 100.0

    def test_raw_range_gate_and_fitted_range_warning(self, caplog):
        sensor = ToFSensor()
        mock_hw = MagicMock()
        sensor.sensor = mock_hw
        sensor.mock_mode = False

        # Raw reading outside fitted range [65, 255] mm: e.g. 50.0 mm
        readings = [50.0, 50.0, 50.0]
        type(mock_hw).range = property(lambda self, r=iter(readings): next(r))
        sensor.gain = 1.0
        sensor.offset_mm = 0.0

        with caplog.at_level(logging.WARNING):
            val = sensor.read_mm(samples=3)
            assert val == 50.0
            assert any("outside fitted range [65, 255]" in record.message for record in caplog.records)

    def test_raw_out_of_bounds_gate(self):
        sensor = ToFSensor()
        mock_hw = MagicMock()
        sensor.sensor = mock_hw
        sensor.mock_mode = False

        # Raw readings <= 15 or >= 1200 are rejected
        readings = [10.0, 15.0, 1200.0, 1300.0]
        type(mock_hw).range = property(lambda self, r=iter(readings): next(r))

        val = sensor.read_mm(samples=4)
        assert val is None

    def test_table_interpolation_and_fallback(self):
        sensor = ToFSensor()
        mock_hw = MagicMock()
        sensor.sensor = mock_hw
        sensor.mock_mode = False

        sensor.gain = 1.05
        sensor.offset_mm = 2.0
        sensor.enabled = True
        sensor.use_dist_table = True

        # Case A: Empty table falls back to gain * raw + offset_mm
        sensor.dist_table = []
        readings = [100.0, 100.0, 100.0]
        type(mock_hw).range = property(lambda self, r=iter(readings): next(r))
        val_fallback = sensor.read_mm(samples=3)
        assert val_fallback == round(1.05 * 100.0 + 2.0, 2)

        # Case B: Valid table [[raw, true]]
        # 80 -> 82, 120 -> 126
        # At raw = 100, interpolated = 82 + (100 - 80) * (126 - 82) / (120 - 80) = 82 + 20 * 44 / 40 = 104.0
        sensor.dist_table = [[80.0, 82.0], [120.0, 126.0]]
        readings2 = [100.0, 100.0, 100.0]
        type(mock_hw).range = property(lambda self, r=iter(readings2): next(r))
        val_table = sensor.read_mm(samples=3)
        assert val_table == 104.0


class TestCalibrateRingAndScanLoopCorrection:
    def test_correction_applied_in_calibrate_ring(self):
        controller = ScannerController()
        controller.motors.mock_mode = True

        mock_sensor_dev = MagicMock()
        controller.sensor.sensor = mock_sensor_dev
        controller.sensor.mock_mode = False

        # Raw distance = 100.0 mm
        readings = [100.0] * 2000
        type(mock_sensor_dev).range = property(lambda self, r=iter(readings): next(r))

        # Sensor correction: gain = 1.05, offset = -2.0
        # Corrected distance = 1.05 * 100.0 - 2.0 = 103.0 mm
        controller.sensor.gain = 1.05
        controller.sensor.offset_mm = -2.0
        controller.sensor.enabled = True

        # Calibrate with 60 mm cylinder (radius = 30 mm)
        # Expected center_mm = mean_d (103.0) + (60 / 2) = 133.0 mm
        res = controller.calibrate_ring(diameter_mm=60.0)

        assert res["mean_d"] == 103.0
        assert res["center_mm"] == 133.0
        assert res["center_calibrated_with"] == {"gain": 1.05, "offset_mm": -2.0}

    def test_calibrate_ring_does_not_write_config(self, tmp_path):
        controller = ScannerController()
        controller.motors.mock_mode = True
        mock_sensor_dev = MagicMock()
        controller.sensor.sensor = mock_sensor_dev
        controller.sensor.mock_mode = False

        readings = [100.0] * 2000
        type(mock_sensor_dev).range = property(lambda self, r=iter(readings): next(r))

        cal_file_path = cal_api._get_cal_path()
        assert not Path(cal_file_path).exists()

        controller.calibrate_ring(diameter_mm=60.0)

        # File must still NOT exist (calibrate_ring must not write to disk)
        assert not Path(cal_file_path).exists()


class TestCenterValidityAndStatusAPI:
    def test_center_valid_logic_on_load(self, tmp_path, monkeypatch):
        cal_file = tmp_path / "calibration.json"
        monkeypatch.setenv("CAL_FILE", str(cal_file))
        # 1. Fresh state with default matching correction -> center_valid is True
        initial = cal_api.load()
        assert initial["center_valid"] is True

        # 2. Save center_mm calibrated with gain=1.0, offset_mm=0.0
        cal_api.save({
            "center_mm": 168.0,
            "center_calibrated_with": {"gain": 1.0, "offset_mm": 0.0},
            "gain": 1.0,
            "offset_mm": 0.0,
        })
        loaded1 = cal_api.load()
        assert loaded1["center_valid"] is True

        # 3. Change gain or offset_mm -> center_valid becomes False
        cal_api.save({"gain": 1.05})
        loaded2 = cal_api.load()
        assert loaded2["center_valid"] is False

        # 4. Change offset_mm -> center_valid remains False
        cal_api.save({"gain": 1.0, "offset_mm": 2.5})
        loaded3 = cal_api.load()
        assert loaded3["center_valid"] is False

        # 5. Restore matching values -> center_valid becomes True again
        cal_api.save({"gain": 1.0, "offset_mm": 0.0})
        loaded4 = cal_api.load()
        assert loaded4["center_valid"] is True

    def test_status_api_exposes_center_valid_and_raw_mm(self, tmp_path, monkeypatch):
        cal_file = tmp_path / "calibration.json"
        monkeypatch.setenv("CAL_FILE", str(cal_file))
        controller = ScannerController()
        controller.sensor.last_raw_mm = 112.4
        cal_api.save({"gain": 1.0, "offset_mm": 0.0})

        app = create_app(controller)
        client = TestClient(app)

        resp = client.get("/api/status")
        assert resp.status_code == 200
        data = resp.json()

        assert "center_valid" in data
        assert data["center_valid"] is True
        assert "raw_mm" in data
        assert data["raw_mm"] == 112.4
        assert "gain" in data
        assert data["gain"] == 1.0
        assert "offset_mm" in data
        assert data["offset_mm"] == 0.0
        assert "correction_method" in data
        assert data["correction_method"] == "gain/offset"

    def test_cal_api_bounds_validation(self):
        controller = ScannerController()
        app = create_app(controller)
        client = TestClient(app)

        # 1. gain = 0 -> 422
        resp = client.post("/api/calibration", json={"gain": 0.0})
        assert resp.status_code == 422

        # 2. gain = 5 -> 422
        resp = client.post("/api/calibration", json={"gain": 5.0})
        assert resp.status_code == 422

        # 3. offset_mm = 500 -> 422
        resp = client.post("/api/calibration", json={"offset_mm": 500.0})
        assert resp.status_code == 422

        # 4. Valid values: gain = 0.9529, offset_mm = -14.945 -> 200
        resp = client.post("/api/calibration", json={"gain": 0.9529, "offset_mm": -14.945})
        assert resp.status_code == 200
        data = resp.json()
        assert data["gain"] == 0.9529
        assert data["offset_mm"] == -14.945

    def test_cal_api_save_permission_error_handling(self, monkeypatch):
        controller = ScannerController()
        app = create_app(controller)
        client = TestClient(app)

        # Mock open inside server.calibration_api to simulate PermissionError
        from unittest.mock import patch
        with patch("server.calibration_api.open", side_effect=PermissionError("Permission denied")):
            resp = client.post("/api/calibration", json={"gain": 1.0, "offset_mm": 0.0})
            assert resp.status_code == 500
            assert "cannot write calibration file at" in resp.json()["detail"]
            assert "check ownership" in resp.json()["detail"]


class TestSensorCalToolFit:
    def test_fit_outlier_flagging(self):
        # Clean line: target = 1.02 * raw + 3.0
        # raw: [80, 100, 120, 150, 180, 200]
        # target: [84.6, 105.0, 125.4, 156.0, 186.6, 207.0]
        # Outlier injected at idx 2 (120): target = 138.0 (error ~ 12.6 mm)
        test_data = [
            {"raw_median": 80.0, "target_mm": 84.6},
            {"raw_median": 100.0, "target_mm": 105.0},
            {"raw_median": 120.0, "target_mm": 138.0},  # OUTLIER
            {"raw_median": 150.0, "target_mm": 156.0},
            {"raw_median": 180.0, "target_mm": 186.6},
            {"raw_median": 200.0, "target_mm": 207.0},
        ]

        result = fit_calibration(data=test_data, outlier_threshold=3.0)

        assert len(result["outliers"]) >= 1
        outlier_targets = [o["target_mm"] for o in result["outliers"]]
        assert 138.0 in outlier_targets
        assert result["gain"] > 0

    def test_applied_calibration_193_to_169_in_scan_loop_and_calibrate_ring(self, tmp_path, monkeypatch):
        cal_path = tmp_path / "calibration.json"
        monkeypatch.setenv("CAL_FILE", str(cal_path))

        # 1. Apply calibration: gain 0.9533, offset -14.97
        from tools.sensor_cal import apply_calibration
        success = apply_calibration(
            gain=0.9533,
            offset_mm=-14.97,
            config_path=str(cal_path),
            force_yes=True,
        )
        assert success is True

        # 2. ToFSensor with mocked raw reading of 193.0
        sensor = ToFSensor()
        mock_hw = MagicMock()
        mock_hw.range = 193.0
        sensor.sensor = mock_hw
        sensor.mock_mode = False

        # Verify read_mm returns about 169.0 mm (0.9533 * 193 - 14.97 = 169.0169)
        reading = sensor.read_mm(samples=5)
        assert reading is not None
        assert abs(reading - 169.0) < 0.2
        assert round(reading, 1) == 169.0

        # 3. Verify scan loop uses identical reading
        controller = ScannerController()
        controller.sensor = sensor
        controller.motors = MagicMock()
        controller.motors.mock_mode = True
        controller.motors.current_theta_rad = 0.0
        controller.motors.current_z_mm = 10.0
        controller.motors.current_z_microsteps = 0
        controller.motors.move_z_to_mm = MagicMock()
        controller.motors.rotate_theta_smooth = MagicMock()

        scan_d_mm = controller.sensor.read_mm(samples=controller.sensor_samples)
        assert scan_d_mm == reading

        # 4. Verify calibrate_ring uses identical reading
        cal_res = controller.calibrate_ring(diameter_mm=60.0)
        assert cal_res["mean_d"] == reading

    def test_calibration_path_resolution_matches(self, tmp_path, monkeypatch):
        cal_path = str(tmp_path / "custom_cal.json")
        monkeypatch.setenv("CAL_FILE", cal_path)

        assert cal_api._get_cal_path() == cal_path
        from tools import sensor_cal
        assert sensor_cal.cal_api._get_cal_path() == cal_path


class TestCalibrationFixesAndSelfCheck:
    def test_calibration_write_error_exception_type(self):
        err = cal_api.CalibrationWriteError("/var/lib/test", "hyperion", "755")
        assert isinstance(err, OSError)
        from fastapi import HTTPException
        assert not isinstance(err, HTTPException)
        assert err.path == "/var/lib/test"
        assert err.user == "hyperion"
        assert err.mode == "755"
        assert "cannot write calibration file at" in str(err)

    def test_save_raises_calibration_write_error(self, monkeypatch):
        from unittest.mock import patch
        with patch("server.calibration_api.open", side_effect=PermissionError("Permission denied")):
            with pytest.raises(cal_api.CalibrationWriteError) as exc_info:
                cal_api.save({"gain": 1.0})
            assert "cannot write calibration file at" in str(exc_info.value)

    def test_tools_sensor_cal_apply_handles_calibration_write_error(self, tmp_path, monkeypatch):
        cal_path = tmp_path / "calibration.json"
        monkeypatch.setenv("CAL_FILE", str(cal_path))
        from unittest.mock import patch
        with patch("server.calibration_api.save", side_effect=cal_api.CalibrationWriteError(str(cal_path), "test", "755")):
            from tools.sensor_cal import apply_calibration
            success = apply_calibration(gain=1.0, offset_mm=0.0, force_yes=True)
            assert success is False

    def test_get_cal_path_fallback_logging(self, monkeypatch, caplog):
        monkeypatch.setenv("CAL_FILE", "/nonexistent_folder_xyz/cal.json")
        cal_api._logged_cal_path = False
        with caplog.at_level(logging.WARNING):
            chosen = cal_api._get_cal_path()
            assert chosen != "/nonexistent_folder_xyz/cal.json"
            assert "parent folder" in caplog.text
            assert "/nonexistent_folder_xyz" in caplog.text

    def test_center_validity_updates_only_on_center_save(self, tmp_path, monkeypatch):
        cal_file = tmp_path / "calibration.json"
        monkeypatch.setenv("CAL_FILE", str(cal_file))

        # 1. Initial save of center_mm with gain 1.0, offset 0.0 -> center_valid is True
        saved = cal_api.save({"center_mm": 168.0, "gain": 1.0, "offset_mm": 0.0})
        assert saved["center_valid"] is True
        assert saved["center_calibrated_with"] == {"gain": 1.0, "offset_mm": 0.0}

        # 2. Saving ONLY gain and offset must NOT update center_calibrated_with -> center_valid becomes False
        saved2 = cal_api.save({"gain": 0.9529, "offset_mm": -14.945})
        assert saved2["center_valid"] is False
        assert saved2["center_calibrated_with"] == {"gain": 1.0, "offset_mm": 0.0}

        # 3. Reload from disk: center_valid must remain False
        loaded = cal_api.load()
        assert loaded["center_valid"] is False

        # 4. Saving center_mm updates center_calibrated_with to active gain & offset -> center_valid becomes True
        saved3 = cal_api.save({"center_mm": 168.5})
        assert saved3["center_valid"] is True
        assert saved3["center_calibrated_with"] == {"gain": 0.9529, "offset_mm": -14.945}

        # 5. Reload from disk: center_valid is now True
        loaded2 = cal_api.load()
        assert loaded2["center_valid"] is True

    def test_startup_self_check_writable_status_exposure(self, tmp_path, monkeypatch, caplog):
        cal_file = tmp_path / "test_dir" / "cal.json"
        cal_file.parent.mkdir(parents=True, exist_ok=True)
        monkeypatch.setenv("CAL_FILE", str(cal_file))

        # Case A: Directory writable
        controller = ScannerController()
        assert controller.calibration_writable is True
        st = controller.get_status_dict()
        assert st["calibration_writable"] is True
        assert st["cal_path"] == str(cal_file)

        # Case B: Directory unwritable -> logs error with fix command
        from unittest.mock import patch
        with caplog.at_level(logging.ERROR):
            with patch("main.open", side_effect=PermissionError("Read-only file system")):
                controller_bad = ScannerController()
                assert controller_bad.calibration_writable is False
                assert "sudo chown hyperion:hyperion" in caplog.text


class TestTiltTestController:
    def test_tilt_test_state_conflict_409(self):
        controller = ScannerController()
        controller.state = "SCANNING"
        with pytest.raises(RuntimeError):
            controller.tilt_test()

        client = TestClient(create_app(controller))
        resp = client.post("/api/tilt_test", json={"points": 3, "samples": 5})
        assert resp.status_code == 409

    def test_tilt_test_vertical_wall_verdict_ok(self, monkeypatch):
        controller = ScannerController()
        controller.motors = MagicMock()
        controller.motors.mock_mode = True
        controller.motors.current_z_mm = 0.0
        controller.motors.max_z_mm = 90.0

        # Perfectly vertical wall: corrected distance is constant 120.0 mm
        controller.sensor = MagicMock()
        controller.sensor.mock_mode = False
        controller.sensor.read_mm = MagicMock(return_value=120.0)
        controller.sensor.last_raw_mm = 120.0

        res = controller.tilt_test(points=5, samples=10)
        assert abs(res["slope"]) < 0.005
        assert res["verdict"] == "OK, no tilt correction needed"
        assert res["suggested_z_tilt_slope"] == 0.0

    def test_tilt_test_mechanical_fix_slope_024(self, monkeypatch):
        controller = ScannerController()
        controller.motors = MagicMock()
        controller.motors.mock_mode = True
        controller.motors.current_z_mm = 0.0
        controller.motors.max_z_mm = 90.0

        # Slope of 0.24 mm/mm: distance = 100.0 + 0.24 * z
        def mock_read(samples=1, sim_z_mm=0.0):
            z = getattr(controller.motors, "current_z_mm", 0.0)
            d = 100.0 + 0.24 * z
            controller.sensor.last_raw_mm = d
            return d

        controller.sensor = MagicMock()
        controller.sensor.mock_mode = False
        controller.sensor.read_mm = mock_read
        controller.sensor.last_raw_mm = 100.0

        # Update controller.motors.move_z_mm to update current_z_mm
        def mock_move(delta_z, delay=0.002):
            controller.motors.current_z_mm += delta_z
            return 1

        controller.motors.move_z_mm = mock_move

        res = controller.tilt_test(points=5, samples=10)
        assert abs(res["slope"] - 0.24) < 0.01
        assert "MECHANICAL FIX REQUIRED" in res["verdict"]
        assert res["suggested_z_tilt_slope"] is None

    def test_tilt_test_correctable_slope_002(self, monkeypatch):
        controller = ScannerController()
        controller.motors = MagicMock()
        controller.motors.mock_mode = True
        controller.motors.current_z_mm = 0.0
        controller.motors.max_z_mm = 90.0

        # Slope of +0.02 mm/mm: distance = 110.0 + 0.02 * z
        def mock_read(samples=1, sim_z_mm=0.0):
            z = getattr(controller.motors, "current_z_mm", 0.0)
            d = 110.0 + 0.02 * z
            controller.sensor.last_raw_mm = d
            return d

        controller.sensor = MagicMock()
        controller.sensor.mock_mode = False
        controller.sensor.read_mm = mock_read
        controller.sensor.last_raw_mm = 110.0

        def mock_move(delta_z, delay=0.002):
            controller.motors.current_z_mm += delta_z
            return 1

        controller.motors.move_z_mm = mock_move

        res = controller.tilt_test(points=5, samples=10)
        assert abs(res["slope"] - 0.02) < 0.005
        assert "Correctable" in res["verdict"]
        assert res["suggested_z_tilt_slope"] is not None
        assert abs(res["suggested_z_tilt_slope"] - 0.02) < 0.005
        assert "convention: d_corr = d - z*slope" in res["verdict"]

    def test_tilt_test_unreliable_noisy(self, monkeypatch):
        controller = ScannerController()
        controller.motors = MagicMock()
        controller.motors.mock_mode = True
        controller.motors.current_z_mm = 0.0
        controller.motors.max_z_mm = 90.0

        # Noisy readings: std > 2.0 mm
        import random
        random.seed(42)

        def mock_read(samples=1, sim_z_mm=0.0):
            d = 120.0 + random.uniform(-10.0, 10.0)
            controller.sensor.last_raw_mm = d
            return d

        controller.sensor = MagicMock()
        controller.sensor.mock_mode = False
        controller.sensor.read_mm = mock_read
        controller.sensor.last_raw_mm = 120.0

        def mock_move(delta_z, delay=0.002):
            controller.motors.current_z_mm += delta_z
            return 1

        controller.motors.move_z_mm = mock_move

        res = controller.tilt_test(points=5, samples=20)
        assert "UNRELIABLE" in res["verdict"]

    def test_tilt_test_api_endpoint(self):
        controller = ScannerController()
        controller.tilt_test = MagicMock(return_value={
            "points": [],
            "slope": 0.001,
            "intercept": 100.0,
            "r_squared": 0.99,
            "total_drift": 0.05,
            "max_residual": 0.02,
            "verdict": "OK, no tilt correction needed",
            "suggested_z_tilt_slope": 0.0,
        })
        client = TestClient(create_app(controller))
        resp = client.post("/api/tilt_test", json={"points": 4, "samples": 15})
        assert resp.status_code == 200
        assert resp.json()["verdict"] == "OK, no tilt correction needed"

    def test_tilt_test_exception_restores_state(self):
        controller = ScannerController()
        controller.state = "IDLE"
        controller.motors = MagicMock()
        controller.motors.mock_mode = True
        controller.motors.current_z_mm = 0.0
        controller.sensor = MagicMock()
        controller.sensor.read_mm = MagicMock(
            side_effect=RuntimeError("Sensor hardware glitch mid-test")
        )

        with pytest.raises(RuntimeError) as exc_info:
            controller.tilt_test(points=3, samples=5)
        assert "Sensor hardware glitch mid-test" in str(exc_info.value)
        # Verify state is restored to IDLE and Z motor was stopped
        assert controller.state == "IDLE"
        assert controller.motors.stop_z.called

    def test_tilt_test_travel_clamping(self):
        controller = ScannerController()
        controller.motors = MagicMock()
        controller.motors.mock_mode = True
        controller.motors.current_z_mm = 0.0
        controller.motors.max_z_mm = 85.0
        controller.sensor = MagicMock()
        controller.sensor.read_mm = MagicMock(return_value=100.0)
        controller.sensor.last_raw_mm = 100.0

        # Request out-of-bounds: min_z_mm = -30.0, max_z_mm = 200.0
        res = controller.tilt_test(points=5, samples=2, min_z_mm=-30.0, max_z_mm=200.0)
        z_vals = [pt["z_mm"] for pt in res["points"]]
        assert min(z_vals) >= 0.0
        assert max(z_vals) <= 85.0

    def test_tilt_test_second_call_during_test_returns_409(self):
        controller = ScannerController()
        controller.state = "IDLE"
        controller.motors = MagicMock()
        controller.motors.mock_mode = True
        controller.motors.current_z_mm = 0.0
        controller.motors.max_z_mm = 90.0
        controller.motors.move_z_mm = lambda d, **kw: setattr(
            controller.motors, "current_z_mm", controller.motors.current_z_mm + d
        )
        controller.sensor = MagicMock()
        controller.sensor.last_raw_mm = 100.0

        client = TestClient(create_app(controller))

        # Hook sensor.read_mm to simulate a concurrent request during the test
        second_call_status = None

        def mock_read_mm(samples=1, sim_z_mm=0.0):
            nonlocal second_call_status
            if second_call_status is None:
                # Issue concurrent request via API while controller.state == "CALIBRATING"
                resp = client.post("/api/tilt_test", json={"points": 2, "samples": 2})
                second_call_status = resp.status_code
            return 100.0

        controller.sensor.read_mm = mock_read_mm
        controller.tilt_test(points=3, samples=2)

        assert second_call_status == 409


class TestScanReport:
    def test_scan_report_perfect_cylinder(self):
        controller = ScannerController()
        # 10 rings of radius 35.0 mm at 1.0 mm Z steps
        radii = [[35.0] * 160 for _ in range(10)]
        z_vals = [float(i) for i in range(10)]

        report = controller.get_scan_report(ring_radii=radii, ring_z=z_vals, missing_fraction=0.0)
        assert report["ring_count"] == 10
        assert report["mean_radius"] == 35.0
        assert report["mean_diameter"] == 70.0
        assert abs(report["radius_vs_z_slope"]) < 0.001
        assert report["mean_roundness"] < 0.001
        assert "Radius changes with height" not in " ".join(report["warnings"])
        assert "Poor roundness" not in " ".join(report["warnings"])

    def test_scan_report_cone_slope_warning(self):
        controller = ScannerController()
        # Radius grows by 0.5 mm per 1 mm Z (slope = 0.5 > 0.01)
        radii = [[30.0 + 0.5 * z] * 80 for z in range(10)]
        z_vals = [float(z) for z in range(10)]

        report = controller.get_scan_report(ring_radii=radii, ring_z=z_vals, missing_fraction=0.0)
        assert abs(report["radius_vs_z_slope"] - 0.5) < 0.01
        assert "Radius changes with height: tilt, or the object is not a straight cylinder" in report["warnings"]

    def test_scan_report_off_center_poor_roundness_warning(self):
        controller = ScannerController()
        import math
        # Off-center circle: r(theta) = 30.0 + 3.0 * cos(theta) (std ~ 2.1 mm > 1.5 mm)
        thetas = [2.0 * math.pi * i / 100 for i in range(100)]
        ring = [30.0 + 3.0 * math.cos(th) for th in thetas]
        radii = [ring for _ in range(5)]
        z_vals = [float(z) for z in range(5)]

        report = controller.get_scan_report(ring_radii=radii, ring_z=z_vals, missing_fraction=0.0)
        assert report["mean_roundness"] > 1.5
        assert "Poor roundness: check centering, surface, and settle time" in report["warnings"]

    def test_scan_report_missing_fraction_warning(self):
        controller = ScannerController()
        radii = [[30.0] * 50 for _ in range(5)]
        z_vals = [float(z) for z in range(5)]

        # 10% missing readings
        report = controller.get_scan_report(ring_radii=radii, ring_z=z_vals, missing_fraction=0.10)
        assert report["missing_fraction"] == 0.10
        assert "Many missing readings: surface too dark/shiny or out of range" in report["warnings"]

    def test_scan_report_center_invalid_warning(self, tmp_path, monkeypatch):
        cal_file = tmp_path / "calibration.json"
        monkeypatch.setenv("CAL_FILE", str(cal_file))
        # Center invalid by setting unmatched gain/offset
        cal_api.save({"gain": 1.15, "offset_mm": 5.0})

        controller = ScannerController()
        radii = [[30.0] * 50 for _ in range(5)]
        z_vals = [float(z) for z in range(5)]
        report = controller.get_scan_report(ring_radii=radii, ring_z=z_vals)
        assert report["center_valid"] is False
        assert "Center not calibrated with the current sensor correction" in report["warnings"]

    def test_scan_report_api_endpoint(self):
        controller = ScannerController()
        client = TestClient(create_app(controller))
        resp = client.get("/api/scan_report")
        assert resp.status_code == 200
        assert "ring_count" in resp.json()
        assert "warnings" in resp.json()


class TestDeployToPiScript:
    def test_deploy_script_syntax_bash_n(self):
        import subprocess
        script = PROJECT_ROOT / "deploy" / "deploy_to_pi.sh"
        assert script.exists()
        res = subprocess.run(["bash", "-n", str(script)], capture_output=True, text=True)
        assert res.returncode == 0, f"bash -n failed: {res.stderr}"

    def test_deploy_script_usage_help_without_args(self):
        import subprocess
        script = PROJECT_ROOT / "deploy" / "deploy_to_pi.sh"
        res = subprocess.run([str(script)], capture_output=True, text=True)
        assert res.returncode != 0
        assert "Usage:" in res.stdout or "Usage:" in res.stderr


class TestAutoCalEndpoint:
    def test_autocal_success(self):
        controller = ScannerController()
        client = TestClient(create_app(controller))
        resp = client.post("/api/autocal", json={"known_diameter_mm": 50.0})
        assert resp.status_code == 200
        data = resp.json()
        assert data["ok"] is True
        assert "center_old" in data
        assert "center_new" in data
        assert "center_mm" in data
        assert "roundness_mm" in data
        assert "summary" in data
        assert data["center_new"] == data["center_mm"]
        assert "Measured ring: suggested center" in data["summary"]
        assert "previous" in data["summary"]
        assert "RMS" in data["summary"]

    def test_autocal_validation_bounds_422(self):
        controller = ScannerController()
        client = TestClient(create_app(controller))

        # Under 10 mm -> 422
        resp_low = client.post("/api/autocal", json={"known_diameter_mm": 9.9})
        assert resp_low.status_code == 422

        # Over 115 mm -> 422
        resp_high = client.post("/api/autocal", json={"known_diameter_mm": 115.1})
        assert resp_high.status_code == 422

        # Calibrate endpoint bounds:
        resp_cal_low = client.post("/api/calibrate", json={"known_diameter_mm": 9.9})
        assert resp_cal_low.status_code == 422
        resp_cal_high = client.post("/api/calibrate", json={"known_diameter_mm": 115.1})
        assert resp_cal_high.status_code == 422

    def test_autocal_conflict_when_busy_409(self):
        controller = ScannerController()
        controller.state = "SCANNING"
        client = TestClient(create_app(controller))
        resp = client.post("/api/autocal", json={"known_diameter_mm": 50.0})
        assert resp.status_code == 409
        assert "Cannot run calibration" in resp.json()["detail"]

    def test_turntable_specifications_in_calibration_and_status_api(self):
        controller = ScannerController()
        client = TestClient(create_app(controller))

        # GET /api/calibration
        resp_cal = client.get("/api/calibration")
        assert resp_cal.status_code == 200
        cal_data = resp_cal.json()
        assert "turntable_diameter_mm" in cal_data
        assert cal_data["turntable_diameter_mm"] == 120.0
        assert "max_object_radius_mm" in cal_data
        assert cal_data["max_object_radius_mm"] == 58.0
        assert "min_object_radius_mm" in cal_data
        assert cal_data["min_object_radius_mm"] == 3.0

        # GET /api/status
        resp_st = client.get("/api/status")
        assert resp_st.status_code == 200
        st_data = resp_st.json()
        assert "turntable_diameter_mm" in st_data
        assert st_data["turntable_diameter_mm"] == 120.0
        assert "max_object_radius_mm" in st_data
        assert st_data["max_object_radius_mm"] == 58.0

