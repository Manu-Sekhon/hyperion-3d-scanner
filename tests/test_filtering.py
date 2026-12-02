"""
Unit tests for sensor timing budgets, multi-sample filtering,
circular ring smoothing, Z-layer median smoothing, and calibration.
"""

from __future__ import annotations

import math
import sys
from pathlib import Path
from unittest.mock import MagicMock, patch

import pytest
from fastapi.testclient import TestClient

PROJECT_ROOT = Path(__file__).resolve().parent.parent
if str(PROJECT_ROOT) not in sys.path:
    sys.path.insert(0, str(PROJECT_ROOT))

import config
from hardware.sensor import ToFSensor
from main import ScannerController, apply_z_smoothing_to_rings, smooth_ring_distances
from server.app import create_app


# ==============================================================================
# 1. ToF Sensor Timing Budget Tests
# ==============================================================================
class TestSensorTimingBudgets:
    def test_set_preset_fast_budget(self):
        sensor = ToFSensor()
        mock_hw = MagicMock()
        sensor.sensor = mock_hw

        sensor.set_preset("FAST")
        assert mock_hw.measurement_timing_budget == 33000
        assert sensor.active_budget_us == 33000

    def test_set_preset_standard_budget(self):
        sensor = ToFSensor()
        mock_hw = MagicMock()
        sensor.sensor = mock_hw

        sensor.set_preset("STANDARD")
        assert mock_hw.measurement_timing_budget == 66000
        assert sensor.active_budget_us == 66000

    def test_set_preset_high_res_budget(self):
        sensor = ToFSensor()
        mock_hw = MagicMock()
        sensor.sensor = mock_hw

        sensor.set_preset("HIGH_RES")
        assert mock_hw.measurement_timing_budget == 100000
        assert sensor.active_budget_us == 100000

    def test_set_preset_failure_handling(self):
        sensor = ToFSensor()

        class FaultyHardware:
            @property
            def measurement_timing_budget(self):
                return 66000

            @measurement_timing_budget.setter
            def measurement_timing_budget(self, val):
                raise OSError("I2C NACK")

        sensor.sensor = FaultyHardware()
        sensor.set_preset("STANDARD")
        assert sensor.active_budget_us is None

    def test_mock_mode_set_preset(self):
        sensor = ToFSensor()
        sensor.mock_mode = True
        sensor.sensor = None

        sensor.set_preset("FAST")
        assert sensor.active_budget_us == 33000
        sensor.set_preset("HIGH_RES")
        assert sensor.active_budget_us == 100000


# ==============================================================================
# 2. ToF Sensor Reading & Noise Filtering Tests
# ==============================================================================
class TestSensorReadingNoiseFiltering:
    @pytest.fixture(autouse=True)
    def isolate_calibration(self, tmp_path, monkeypatch):
        monkeypatch.setenv("CAL_FILE", str(tmp_path / "calibration.json"))

    def test_read_mm_five_samples_trimmed_mean(self):
        sensor = ToFSensor()
        mock_hw = MagicMock()
        sensor.sensor = mock_hw

        # 5 samples: [100.0, 102.0, 104.0, 106.0, 250.0 (spike)]
        # Sorted: [100.0, 102.0, 104.0, 106.0, 250.0]
        # trim = max(1, 5 // 4) = 1 from each end
        # Trimmed: [102.0, 104.0, 106.0] -> mean = 104.00
        mock_hw.range = 100.0
        readings = [100.0, 102.0, 104.0, 106.0, 250.0]
        type(mock_hw).range = property(lambda self, r=iter(readings): next(r))

        with patch("time.sleep") as mock_sleep:
            result = sensor.read_mm(samples=5)
            assert result == 104.0
            # Should have slept 2ms between samples (4 times for 5 samples)
            assert mock_sleep.call_count == 4
            for call in mock_sleep.call_args_list:
                assert call.args[0] == 0.002

    def test_read_mm_less_than_five_samples_median(self):
        sensor = ToFSensor()
        mock_hw = MagicMock()
        sensor.sensor = mock_hw

        readings = [80.0, 95.0, 85.0]
        type(mock_hw).range = property(lambda self, r=iter(readings): next(r))

        with patch("time.sleep"):
            result = sensor.read_mm(samples=3)
            # median of [80.0, 85.0, 95.0] is 85.0
            assert result == 85.0

    def test_read_mm_out_of_bounds_rejection(self):
        sensor = ToFSensor()
        mock_hw = MagicMock()
        sensor.sensor = mock_hw

        # 10.0 is <= 15 (too close), 1500.0 is >= 1200 (out of max range)
        readings = [10.0, 1500.0, 0.0]
        type(mock_hw).range = property(lambda self, r=iter(readings): next(r))

        with patch("time.sleep"):
            result = sensor.read_mm(samples=3)
            assert result is None


# ==============================================================================
# 3. Circular Ring Smoothing & Z-Layer Smoothing Tests
# ==============================================================================
class TestRingSmoothing:
    def test_spike_removal_pass_a(self):
        # Ring with a single high spike at index 2
        ring = [50.0, 50.2, 120.0, 50.1, 49.9, 50.0]
        smoothed = smooth_ring_distances(ring, edge_threshold_mm=5.0)

        # The spike at index 2 should be completely removed by 3-point median
        assert abs(smoothed[2] - 50.1) < 1.0
        assert smoothed[2] < 60.0

    def test_circular_wrap_around_spike_at_ends(self):
        # Spike at the beginning (index 0) wrapped around index n-1
        ring = [150.0, 50.0, 50.1, 49.9, 50.2, 50.0]
        smoothed = smooth_ring_distances(ring, edge_threshold_mm=5.0)

        assert abs(smoothed[0] - 50.0) < 1.0
        assert smoothed[0] < 60.0

    def test_edge_preservation_pass_b(self):
        # A legitimate step edge (e.g. 50mm jumping to 75mm on a rectangular object)
        # Difference > EDGE_THRESHOLD_MM (5.0mm) should not be blurred by Pass B
        ring = [50.0, 50.0, 50.0, 75.0, 75.0, 75.0]
        smoothed = smooth_ring_distances(ring, edge_threshold_mm=5.0)

        # Step edge should be preserved
        assert smoothed[2] == 50.0
        assert smoothed[3] == 75.0

    def test_short_ring_handling(self):
        ring = [50.0, 52.0]
        smoothed = smooth_ring_distances(ring)
        assert smoothed == [50.0, 52.0]

    def test_z_smoothing_removes_layer_banding(self):
        # Create 3 Z-layers with 4 angular samples each
        # Layer 1 has an anomalous banding artifact at pt_idx=1
        layer0 = [{"pt_idx": i, "theta_rad": i * 1.57, "r": 30.0, "z": 0.0, "pt": [30.0, 0.0, 0.0]} for i in range(4)]
        layer1 = [{"pt_idx": i, "theta_rad": i * 1.57, "r": (45.0 if i == 1 else 30.0), "z": 1.0, "pt": [30.0, 0.0, 1.0]} for i in range(4)]
        layer2 = [{"pt_idx": i, "theta_rad": i * 1.57, "r": 30.0, "z": 2.0, "pt": [30.0, 0.0, 2.0]} for i in range(4)]

        smoothed_pts = apply_z_smoothing_to_rings([layer0, layer1, layer2])
        # Find pt_idx 1 in layer 1 (index 4 + 1 = 5)
        # Original was r=45.0; median across [30.0, 45.0, 30.0] is 30.0
        pt_layer1_idx1 = smoothed_pts[5]
        calc_r = math.hypot(pt_layer1_idx1[0], pt_layer1_idx1[1])
        assert abs(calc_r - 30.0) < 0.2


# ==============================================================================
# 4. Scanner Preset Defaults & Calibration Logic Tests
# ==============================================================================
class TestPresetsAndCalibration:
    def test_preset_definitions(self):
        assert config.PRESETS["FAST"].z_step_mm == 2.0
        assert config.PRESETS["FAST"].samples == 3

        assert config.PRESETS["STANDARD"].z_step_mm == 1.0
        assert config.PRESETS["STANDARD"].samples == 5

        assert config.PRESETS["HIGH_RES"].z_step_mm == 0.5
        assert config.PRESETS["HIGH_RES"].samples == 5

    def test_preset_settle_times(self):
        assert config.PRESET_SETTLE_TIMES_S["FAST"] == 0.01
        assert config.PRESET_SETTLE_TIMES_S["STANDARD"] == 0.03
        assert config.PRESET_SETTLE_TIMES_S["HIGH_RES"] == 0.06

    def test_calibrate_ring_calculation(self):
        controller = ScannerController()
        # Mock cylinder diameter = 50.0 mm (true radius = 25.0 mm)
        # Turntable center_distance_mm = 168.0 mm
        # Sensor should read ~ 168.0 - 25.0 = 143.0 mm
        result = controller.calibrate_ring(diameter_mm=50.0)

        assert "center_mm" in result
        assert "mean_d" in result
        assert "roundness_std_mm" in result

        # In mock mode, center_mm should be very close to controller.center_distance_mm (168.0)
        assert abs(result["center_mm"] - controller.center_distance_mm) < 1.0
        # Active controller center_distance_mm should not be altered until saved/confirmed
        assert controller.center_distance_mm == config.CENTER_DISTANCE_MM

    def test_calibrate_ring_invalid_diameter(self):
        controller = ScannerController()
        with pytest.raises(ValueError):
            controller.calibrate_ring(diameter_mm=-5.0)

        with pytest.raises(ValueError):
            controller.calibrate_ring(diameter_mm=0.0)


# ==============================================================================
# 5. API Endpoints Tests
# ==============================================================================
class TestCalibrationAndScanAPI:
    @pytest.fixture
    def client(self):
        controller = ScannerController()
        app = create_app(controller)
        return TestClient(app)

    def test_api_calibrate_endpoint(self, client):
        resp = client.post("/api/calibrate", json={"diameter_mm": 50.0})
        assert resp.status_code == 200
        data = resp.json()
        assert "center_mm" in data
        assert "mean_d" in data
        assert "roundness_std_mm" in data
        assert data["center_mm"] > 0
        assert data["mean_d"] > 0

    def test_api_calibrate_validation(self, client):
        resp = client.post("/api/calibrate", json={"diameter_mm": -10.0})
        assert resp.status_code == 422  # Pydantic gt=0.0 validation

    def test_api_start_applies_preset_default_samples(self, client):
        with patch.object(ScannerController, "start_scan", return_value=True) as mock_start:
            # FAST preset should default to 3 samples
            resp = client.post("/api/start", json={"preset": "FAST", "max_z_mm": 10.0})
            assert resp.status_code == 200
            assert resp.json()["samples"] == 3
            assert mock_start.call_args[1]["samples"] == 3

            # STANDARD preset should default to 5 samples
            resp = client.post("/api/start", json={"preset": "STANDARD", "max_z_mm": 10.0})
            assert resp.status_code == 200
            assert resp.json()["samples"] == 5
            assert mock_start.call_args[1]["samples"] == 5
