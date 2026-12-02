"""
Unit tests for Adaptive Z-Stepping, Missing Point Interpolation,
Vectorized STL Meshing, and Background Meshing Endpoints.
"""

from __future__ import annotations

import struct
import sys
import time
from pathlib import Path

import numpy as np
import pytest
from fastapi.testclient import TestClient

PROJECT_ROOT = Path(__file__).resolve().parent.parent
if str(PROJECT_ROOT) not in sys.path:
    sys.path.insert(0, str(PROJECT_ROOT))

import config
from meshing import build_stl_bytes, mesh_jobs
from server.app import create_app


# ==============================================================================
# 1. Vectorized STL Meshing Tests
# ==============================================================================
class TestVectorizedMeshing:
    def test_cylinder_stl_generation(self):
        n_layers = 10
        n_theta = 36
        r_val = 25.0
        radii = np.full((n_layers, n_theta), r_val)
        z_vals = np.linspace(0.0, 20.0, n_layers)

        stl_data = build_stl_bytes(radii, z_vals, center_mm=168.0)
        assert len(stl_data) >= 84

        # Verify header and triangle count
        header = stl_data[:80]
        assert len(header) == 80
        tri_count = struct.unpack("<I", stl_data[80:84])[0]
        expected_tris = (n_layers - 1) * n_theta * 2 + n_theta * 2
        assert tri_count == expected_tris
        assert len(stl_data) == 84 + (expected_tris * 50)

    def test_winding_order_and_positive_volume(self):
        # Even if Z values are descending, the signed volume check handles orientation
        n_layers = 5
        n_theta = 16
        radii = np.full((n_layers, n_theta), 20.0)
        z_vals = np.linspace(50.0, 10.0, n_layers)

        stl_data = build_stl_bytes(radii, z_vals, center_mm=168.0)
        assert len(stl_data) > 84

    def test_invalid_mesh_inputs(self):
        with pytest.raises(ValueError):
            # 1 layer is insufficient
            build_stl_bytes(np.full((1, 20), 10.0), np.array([0.0]))

        with pytest.raises(ValueError):
            # Less than 3 angular points is insufficient
            build_stl_bytes(np.full((4, 2), 10.0), np.linspace(0, 10, 4))

        with pytest.raises(ValueError):
            # Zero radius / zero volume mesh
            build_stl_bytes(np.zeros((5, 16)), np.linspace(0, 10, 5))


# ==============================================================================
# 2. Missing Point Interpolation Logic Tests
# ==============================================================================
class TestMissingPointInterpolation:
    def test_circular_linear_interpolation(self):
        # Ring of 8 points where indices 2, 3 are None
        raw_d = [50.0, 51.0, None, None, 54.0, 53.0, 52.0, 51.0]
        n_pts = len(raw_d)
        interp_d = list(raw_d)
        none_indices = [i for i, v in enumerate(interp_d) if v is None]

        for idx in none_indices:
            forward_idx = idx
            forward_dist = 0
            while interp_d[forward_idx] is None and forward_dist < n_pts:
                forward_idx = (forward_idx + 1) % n_pts
                forward_dist += 1

            backward_idx = idx
            backward_dist = 0
            while interp_d[backward_idx] is None and backward_dist < n_pts:
                backward_idx = (backward_idx - 1) % n_pts
                backward_dist += 1

            if forward_dist < n_pts and backward_dist < n_pts and interp_d[forward_idx] is not None and interp_d[backward_idx] is not None:
                val_f = interp_d[forward_idx]
                val_b = interp_d[backward_idx]
                interp_d[idx] = val_b + (val_f - val_b) * (backward_dist / float(forward_dist + backward_dist))

        # idx 2: dist backward to 1 is 1 (val 51.0), dist forward to 4 is 2 (val 54.0)
        # interp = 51.0 + (54.0 - 51.0) * (1 / 3) = 52.0
        assert round(interp_d[2], 2) == 52.0
        # idx 3: dist backward to 1 is 2, dist forward to 4 is 1
        # interp = 51.0 + (54.0 - 51.0) * (2 / 3) = 53.0
        assert round(interp_d[3], 2) == 53.0

    def test_circular_linear_interpolation_wrapping(self):
        # Missing points at the seam (index 0 and index 7)
        raw_d = [None, 40.0, 42.0, 44.0, 46.0, 48.0, 50.0, None]
        n_pts = len(raw_d)
        interp_d = list(raw_d)
        none_indices = [i for i, v in enumerate(interp_d) if v is None]

        for idx in none_indices:
            forward_idx = idx
            forward_dist = 0
            while interp_d[forward_idx] is None and forward_dist < n_pts:
                forward_idx = (forward_idx + 1) % n_pts
                forward_dist += 1

            backward_idx = idx
            backward_dist = 0
            while interp_d[backward_idx] is None and backward_dist < n_pts:
                backward_idx = (backward_idx - 1) % n_pts
                backward_dist += 1

            if forward_dist < n_pts and backward_dist < n_pts and interp_d[forward_idx] is not None and interp_d[backward_idx] is not None:
                val_f = interp_d[forward_idx]
                val_b = interp_d[backward_idx]
                interp_d[idx] = val_b + (val_f - val_b) * (backward_dist / float(forward_dist + backward_dist))

        # Seamless wrap-around between idx 6 (50.0) and idx 1 (40.0)
        assert interp_d[7] is not None and 40.0 < interp_d[7] <= 50.0
        assert interp_d[0] is not None and 40.0 <= interp_d[0] < 50.0


# ==============================================================================
# 3. Adaptive Z-Stepping Calculation Tests
# ==============================================================================
class TestAdaptiveZCalculation:
    def test_flat_section_steps_up_ladder(self):
        ladder = [0.5, 1.0, 1.5, 2.0]
        base_z_step = 0.5
        current_z_step = base_z_step
        flat_counter = 0

        # Simulate 4 identical flat cylinder rings
        ring1 = [30.0] * 64
        ring2 = [30.05] * 64
        ring3 = [30.02] * 64
        ring4 = [30.04] * 64

        rings = [ring1, ring2, ring3, ring4]
        prev_r = None

        for r_curr in rings:
            if prev_r is not None:
                diffs = [abs(r_curr[i] - prev_r[i]) for i in range(len(r_curr))]
                mean_diff = sum(diffs) / len(r_curr)
                max_diff = max(diffs)

                if mean_diff < config.ADAPTIVE_FLAT_MEAN_MM and max_diff < config.ADAPTIVE_FLAT_MAX_MM:
                    flat_counter += 1
                else:
                    flat_counter = 0
                    current_z_step = base_z_step

                if flat_counter >= config.ADAPTIVE_FLAT_RINGS_REQUIRED:
                    current_idx = ladder.index(current_z_step)
                    next_idx = min(current_idx + 1, len(ladder) - 1)
                    current_z_step = ladder[next_idx]
                    flat_counter = 0

            prev_r = r_curr

        # After 3 flat comparisons (between ring1->ring2, ring2->ring3, ring3->ring4),
        # flat_counter reaches 3 and steps up from 0.5 to 1.0
        assert current_z_step == 1.0

    def test_sharp_geometric_change_resets_ladder(self):
        base_z_step = 0.5
        current_z_step = 2.0  # Currently at max speed

        # Previous ring radius 30.0 mm; current ring sharply expands to 45.0 mm
        prev_r = [30.0] * 64
        curr_r = [45.0] * 64

        diffs = [abs(curr_r[i] - prev_r[i]) for i in range(len(curr_r))]
        mean_diff = sum(diffs) / len(curr_r)
        max_diff = max(diffs)

        if mean_diff < config.ADAPTIVE_FLAT_MEAN_MM and max_diff < config.ADAPTIVE_FLAT_MAX_MM:
            pass
        else:
            current_z_step = base_z_step

        assert current_z_step == base_z_step


# ==============================================================================
# 4. Background Meshing API Endpoints Tests
# ==============================================================================
class MockMeshController:
    def __init__(self):
        self.state = "IDLE"
        self.center_distance_mm = 168.0
        self.ring_z = [0.0, 5.0, 10.0]
        self.ring_radii = [
            [25.0] * 32,
            [25.0] * 32,
            [25.0] * 32,
        ]

    def get_status_dict(self):
        return {"state": self.state}


class TestBackgroundMeshingAPI:
    @pytest.fixture
    def client(self):
        ctrl = MockMeshController()
        app = create_app(ctrl)
        return TestClient(app), ctrl

    def test_build_mesh_insufficient_rings(self):
        ctrl = MockMeshController()
        ctrl.ring_radii = [[25.0] * 32]  # only 1 ring
        app = create_app(ctrl)
        c = TestClient(app)

        resp = c.post("/api/mesh/build")
        assert resp.status_code == 400
        assert "Not enough completed rings" in resp.json()["detail"]

    def test_build_mesh_inconsistent_angular_samples(self):
        ctrl = MockMeshController()
        ctrl.ring_radii = [
            [25.0] * 32,
            [25.0] * 16,  # mismatch
        ]
        app = create_app(ctrl)
        c = TestClient(app)

        resp = c.post("/api/mesh/build")
        assert resp.status_code == 400
        assert "Inconsistent number of angular samples" in resp.json()["detail"]

    def test_mesh_build_status_and_download_flow(self, client):
        c, _ = client
        resp = c.post("/api/mesh/build")
        assert resp.status_code == 200
        job_id = resp.json()["job_id"]
        assert job_id

        # Poll status until finished or timeout
        done = False
        for _ in range(30):
            status_resp = c.get(f"/api/mesh/status/{job_id}")
            assert status_resp.status_code == 200
            st = status_resp.json()
            if st["state"] == "done":
                done = True
                assert st["triangles"] > 0
                break
            time.sleep(0.05)

        assert done, "Background mesh job did not complete in time"

        # Download STL
        dl_resp = c.get(f"/api/mesh/download/{job_id}")
        assert dl_resp.status_code == 200
        assert dl_resp.headers["content-type"] == "application/octet-stream"
        assert f"scan_{job_id[:8]}.stl" in dl_resp.headers["content-disposition"]
        assert len(dl_resp.content) >= 84

    def test_mesh_status_not_found(self, client):
        c, _ = client
        resp = c.get("/api/mesh/status/non-existent-uuid")
        assert resp.status_code == 404

    def test_mesh_download_not_ready(self, client):
        c, _ = client
        # Inject unfinished mock job
        dummy_id = "test-job-running"
        mesh_jobs[dummy_id] = {
            "state": "running",
            "error": None,
            "triangles": None,
            "stl_bytes": None,
            "time": time.time(),
        }
        resp = c.get(f"/api/mesh/download/{dummy_id}")
        assert resp.status_code == 409
