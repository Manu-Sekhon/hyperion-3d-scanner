from __future__ import annotations

import struct
import sys
import tempfile
from pathlib import Path
from unittest.mock import MagicMock

PROJECT_ROOT = Path(__file__).resolve().parent.parent
if str(PROJECT_ROOT) not in sys.path:
    sys.path.insert(0, str(PROJECT_ROOT))

import pytest
from starlette.testclient import TestClient

import config
from hardware.sensor import SensorDriver, ToFSensor, robust_distance
from main import ScannerController
from meshing import build_stl_bytes
from server.app import create_app
from shape_mesher import _remove_ring_dents, build_smooth_stl


class TestRobustDistanceAndSensor:
    def test_robust_distance_clean_samples_kept(self):
        stats = {"kept": 0, "trimmed": 0, "rejected": 0}
        vals = [100.0, 100.4, 100.1, 100.2, 100.3]
        dist = robust_distance(vals, trim_trigger_mm=4.0, burst_stats=stats)
        assert dist is not None
        assert abs(dist - 100.2) < 0.2
        assert stats["kept"] == 1
        assert stats["trimmed"] == 0
        assert stats["rejected"] == 0

    def test_robust_distance_asymmetric_trim_trigger(self):
        stats = {"kept": 0, "trimmed": 0, "rejected": 0}
        # Simulated glint / specular spike on glossy surface (+15 mm spike)
        vals = [100.0, 100.1, 100.2, 100.0, 115.0]
        dist = robust_distance(vals, trim_trigger_mm=4.0, burst_stats=stats)
        assert dist is not None
        # Outlier 115.0 is trimmed
        assert abs(dist - 100.1) < 0.3
        assert stats["kept"] == 0
        assert stats["trimmed"] == 1
        assert stats["rejected"] == 0

    def test_robust_distance_asymmetric_inward_dent_trimmed(self):
        stats = {"kept": 0, "trimmed": 0, "rejected": 0}
        # Inward dent / reflection glitch (-12 mm drop)
        vals = [88.0, 100.0, 100.1, 100.2, 100.3]
        dist = robust_distance(vals, trim_trigger_mm=4.0, burst_stats=stats)
        assert dist is not None
        assert abs(dist - 100.15) < 0.3
        assert stats["trimmed"] == 1

    def test_robust_distance_all_invalid_rejected(self):
        stats = {"kept": 0, "trimmed": 0, "rejected": 0}
        vals = [5.0, 12.0, 1205.0]
        dist = robust_distance(vals, trim_trigger_mm=4.0, burst_stats=stats)
        assert dist is None
        assert stats["rejected"] == 1

    def test_robust_distance_spread_gate_off_by_default(self):
        stats = {"kept": 0, "trimmed": 0, "rejected": 0}
        # Large spread: 40 mm difference
        vals = [100.0, 101.0, 102.0, 100.5, 140.0]
        # Spread gate off by default (max_spread_mm=None)
        dist = robust_distance(vals, max_spread_mm=None, burst_stats=stats)
        assert dist is not None
        assert stats["trimmed"] == 1

    def test_robust_distance_spread_gate_enabled(self):
        stats = {"kept": 0, "trimmed": 0, "rejected": 0}
        # Large spread: 40 mm difference exceeds 25 mm spread gate
        vals = [100.0, 101.0, 140.0]
        dist = robust_distance(vals, max_spread_mm=25.0, burst_stats=stats)
        assert dist is None
        assert stats["rejected"] == 1

    def test_linear_calibration_applied_at_end_of_read_mm(self):
        sensor = SensorDriver()
        mock_hw = MagicMock()
        sensor.sensor = mock_hw
        sensor.mock_mode = False

        # Raw readings with a glint
        readings = [100.0, 100.2, 100.1, 100.0, 120.0]
        type(mock_hw).range = property(lambda self, r=iter(readings): next(r))

        sensor.gain = 1.05
        sensor.offset_mm = -2.00
        sensor.enabled = True
        sensor.use_dist_table = False

        # Filtered raw should be ~100.1; corrected = 1.05 * 100.1 - 2.0 = 103.1
        val = sensor.read_mm(samples=5)
        assert val is not None
        assert abs(val - 103.1) < 0.2
        assert sensor.burst_stats["trimmed"] == 1

    def test_burst_stats_reset_on_scan_start(self):
        sensor = ToFSensor()
        sensor.burst_stats = {"kept": 5, "trimmed": 3, "rejected": 1}
        sensor.reset_burst_stats()
        assert sensor.burst_stats == {"kept": 0, "trimmed": 0, "rejected": 0}


class TestStatusAndApiEndpoints:
    @pytest.fixture
    def test_env(self, tmp_path, monkeypatch):
        monkeypatch.setattr(config, "SCAN_OUTPUT_DIR", tmp_path / "scans")
        (tmp_path / "scans").mkdir(parents=True, exist_ok=True)
        controller = ScannerController()
        controller.motors.mock_mode = True
        controller.sensor.mock_mode = True
        app = create_app(controller)
        client = TestClient(app)
        return controller, client

    def test_burst_stats_exposed_in_api_status(self, test_env):
        controller, client = test_env
        controller.sensor.burst_stats = {"kept": 12, "trimmed": 4, "rejected": 1}

        resp = client.get("/api/status")
        assert resp.status_code == 200
        data = resp.json()
        assert "burst_stats" in data
        assert data["burst_stats"] == {"kept": 12, "trimmed": 4, "rejected": 1}

    def test_mesh_endpoint_accepts_shiny_flag(self, test_env):
        controller, client = test_env
        # Populate enough synthetic points
        pts = []
        for z in range(5):
            for i in range(10):
                pts.append([20.0, float(i), float(z)])
        controller.points = pts

        # Test POST /api/mesh with shiny=True
        resp = client.post(
            "/api/mesh",
            json={"smooth": True, "shape": "cylinder", "snap": True, "shiny": True},
        )
        assert resp.status_code == 200
        assert resp.json()["status"] == "ok"


class TestShapeMesherGlossy:
    def test_ring_dent_removal(self):
        # A circular ring of radius 30.0 mm with 1 dent (-8.0 mm) and 1 glint (+8.0 mm)
        ring = [30.0] * 72
        ring[10] = 22.0  # Inward dent
        ring[40] = 38.0  # Outward glint

        cleaned = _remove_ring_dents(ring, max_dev=1.8)
        assert abs(cleaned[10] - 30.0) < 0.1
        assert abs(cleaned[40] - 30.0) < 0.1

    def test_build_smooth_stl_with_shiny_flag(self):
        # Generate synthetic cylindrical points with dents
        points = []
        import math
        for z in range(10):
            for k in range(72):
                theta = 2.0 * math.pi * k / 72
                r = 25.0
                if k == 15 and z == 5:
                    r = 18.0  # Dent
                points.append([r * math.cos(theta), r * math.sin(theta), float(z)])

        with tempfile.NamedTemporaryFile(suffix=".stl", delete=False) as tmp:
            stl_path = tmp.name

        try:
            stats = build_smooth_stl(points, stl_path, shiny=True, snap=True)
            assert stats["shiny"] is True
            assert stats["snap"] is True
            assert stats["triangles"] > 0

            # Verify binary STL format
            with open(stl_path, "rb") as f:
                header = f.read(80)
                assert len(header) == 80
                tri_count = struct.unpack("<I", f.read(4))[0]
                assert tri_count == stats["triangles"]
        finally:
            Path(stl_path).unlink(missing_ok=True)

    def test_numpy_mesher_with_shiny_flag(self):
        import numpy as np
        layers = 6
        n_theta = 72
        radii = np.full((layers, n_theta), 25.0)
        radii[2, 10] = 15.0  # Inward dent
        z_vals = np.linspace(0, 10, layers)

        stl_bytes = build_stl_bytes(radii, z_vals, shiny=True)
        assert len(stl_bytes) > 84
        count = struct.unpack("<I", stl_bytes[80:84])[0]
        assert count > 0


class TestWebUIElements:
    def test_index_html_has_shiny_checkbox(self):
        html_path = Path(__file__).resolve().parent.parent / "server" / "static" / "index.html"
        content = html_path.read_text(encoding="utf-8")

        # 1. Checkbox exists with id="shiny"
        assert 'id="shiny"' in content
        # 2. Checkbox is unchecked by default
        assert 'id="shiny" checked' not in content
        assert '<input type="checkbox" id="shiny"' in content
        # 3. Label text contains "Shiny object: remove dents and glints"
        assert "Shiny object: remove dents and glints" in content
        # 4. JSON body includes shiny flag
        assert "shiny: $('shiny').checked" in content or "shiny:$('shiny').checked" in content
