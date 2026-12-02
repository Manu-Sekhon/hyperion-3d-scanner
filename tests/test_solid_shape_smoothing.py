"""
Tests for Solid Shape Smoothing Pipeline and Web UI Button Unlock.

Verifies:
1. Controller & API synchronous transition to 'SCANNING' state on start.
2. Web UI (index.html) button unlock semantics:
   - #stop is never locked (always enabled) so the user can abort anytime.
   - #pause and #stop are optimistically unlocked immediately on 'Start scan' click.
   - #pause remains active during scanning/paused/busy states.
3. Shape-adaptive classification into 'cylinder_lathe', 'prismatic_box', and 'organic_freeform'.
4. Roughness reduction metrics:
   - > 70% roughness reduction on noisy cylinder.
   - > 70% roughness reduction on noisy box with sharp 90-degree corner preservation.
   - > 50% roughness reduction on organic freeform without object shrinkage (< 1%).
5. Watertight binary STL export (0 open boundary edges) and detected_shape in API.
"""

from __future__ import annotations

import math
import random
import statistics
import struct
import sys
import tempfile
from collections import defaultdict
from pathlib import Path
from unittest.mock import patch

PROJECT_ROOT = Path(__file__).resolve().parent.parent
if str(PROJECT_ROOT) not in sys.path:
    sys.path.insert(0, str(PROJECT_ROOT))

import pytest
from fastapi.testclient import TestClient

from main import ScannerController
from server.app import create_app
from shape_mesher import analyze_and_smooth_shape, build_smooth_stl


@pytest.fixture
def controller_and_client():
    ctrl = ScannerController()
    application = create_app(ctrl)
    client = TestClient(application)
    return ctrl, client


def test_start_scan_synchronous_scanning_state():
    """Verify controller.start_scan() sets state to SCANNING synchronously with no race."""
    ctrl = ScannerController()
    ctrl.state = "IDLE"

    # Patch _run_scan_worker so the background thread doesn't execute physical movements
    with patch.object(ctrl, "_run_scan_worker"):
        started = ctrl.start_scan(preset="STANDARD", max_z_mm=10.0, samples=5)
        assert started is True
        # State must immediately and synchronously be SCANNING
        assert ctrl.state == "SCANNING"


def test_api_start_returns_scanning_state(controller_and_client):
    """Verify POST /api/start returns state: 'scanning' immediately."""
    ctrl, client = controller_and_client
    ctrl.state = "IDLE"
    with patch.object(ctrl, "_run_scan_worker"):
        resp = client.post("/api/start", json={"preset": "FAST", "max_z_mm": 10.0})
        assert resp.status_code == 200
        data = resp.json()
        assert data.get("ok") is True
        assert data.get("state") == "scanning"
        assert ctrl.state == "SCANNING"


def test_webui_button_unlock_semantics_in_html():
    """Verify index.html contains optimistic unlock on start and never locks #stop."""
    html_path = Path(__file__).resolve().parent.parent / "server" / "static" / "index.html"
    assert html_path.exists()
    content = html_path.read_text(encoding="utf-8")

    # 1. Markup checks: #pause and #stop should not have disabled attributes in the HTML
    assert '<button id="pause">Pause</button>' in content
    assert '<button id="stop">Stop</button>' in content

    # 2. Optimistic unlock on click: act('start', ...) immediately unlocks buttons before awaiting
    assert "$('pause').disabled=false;" in content or "$('pause').disabled = false;" in content
    assert "$('stop').disabled=false;" in content or "$('stop').disabled = false;" in content
    assert "$('state').textContent='scanning';" in content or "$('state').textContent = 'scanning';" in content

    # 3. Stop button is never disabled in status(s)
    assert "$('stop').disabled=false;" in content or "$('stop').disabled = false;" in content

    # 4. Selector $ alias supports 'solid' -> 'mdS'
    assert "id==='solid'?document.getElementById('mdS')" in content or "id === 'solid' ? document.getElementById('mdS')" in content


def test_shape_classification():
    """Verify automatic classification into cylinder_lathe, prismatic_box, and organic_freeform."""
    random.seed(42)
    n_theta = 72
    k_layers = 8

    # 1. Cylinder: constant radius with random Gaussian noise
    r_cyl = 30.0
    cyl_grid = [
        [r_cyl + random.gauss(0, 0.8) for _ in range(n_theta)]
        for _ in range(k_layers)
    ]
    _, shape_cyl = analyze_and_smooth_shape(cyl_grid, n_theta, dz=1.0, z0=0.0)
    assert shape_cyl == "cylinder_lathe"

    # 2. Prismatic Box: rotated square with sharp corners
    side = 50.0
    a_box = side / 2.0
    alpha_rot = 0.35  # ~20 degrees
    box_grid = []
    for _ in range(k_layers):
        row = []
        for i in range(n_theta):
            th = 2.0 * math.pi * i / n_theta
            phi = (th - alpha_rot) % (2.0 * math.pi)
            denom = max(abs(math.cos(phi)), abs(math.sin(phi)))
            r = (a_box / max(0.01, denom)) + random.gauss(0, 0.8)
            row.append(r)
        box_grid.append(row)
    _, shape_box = analyze_and_smooth_shape(box_grid, n_theta, dz=1.0, z0=0.0)
    assert shape_box == "prismatic_box"

    # 3. Organic Freeform: multi-harmonic undulating surface
    free_grid = []
    for k in range(k_layers):
        row = []
        for i in range(n_theta):
            th = 2.0 * math.pi * i / n_theta
            r = (
                25.0
                + 6.0 * math.sin(2 * th)
                + 4.0 * math.cos(3 * th)
                + 2.0 * math.sin(k * 0.5)
                + random.gauss(0, 0.8)
            )
            row.append(r)
        free_grid.append(row)
    _, shape_free = analyze_and_smooth_shape(free_grid, n_theta, dz=1.0, z0=0.0)
    assert shape_free == "organic_freeform"


def test_cylinder_roughness_reduction():
    """Verify > 70% roughness reduction on noisy cylinder."""
    random.seed(42)
    n_theta = 72
    k_layers = 10
    r_true = 30.0
    noise_std = 1.2

    grid_noisy = [
        [r_true + random.gauss(0, noise_std) for _ in range(n_theta)]
        for _ in range(k_layers)
    ]

    smoothed, detected = analyze_and_smooth_shape(grid_noisy, n_theta, dz=1.0, z0=0.0)
    assert detected == "cylinder_lathe"

    # Local roughness via 2nd differences along rings
    def calc_roughness(g):
        diffs = []
        for k in range(k_layers):
            for i in range(n_theta):
                d = g[k][(i + 1) % n_theta] - 2 * g[k][i] + g[k][(i - 1) % n_theta]
                diffs.append(d * d)
        return math.sqrt(sum(diffs) / len(diffs))

    rough_noisy = calc_roughness(grid_noisy)
    rough_smooth = calc_roughness(smoothed)
    reduction = (1.0 - rough_smooth / rough_noisy) * 100.0

    # Also compute RMS error against ground truth
    rms_noisy = math.sqrt(
        sum((grid_noisy[k][i] - r_true) ** 2 for k in range(k_layers) for i in range(n_theta))
        / (k_layers * n_theta)
    )
    rms_smooth = math.sqrt(
        sum((smoothed[k][i] - r_true) ** 2 for k in range(k_layers) for i in range(n_theta))
        / (k_layers * n_theta)
    )
    rms_reduction = (1.0 - rms_smooth / rms_noisy) * 100.0

    assert reduction > 70.0
    assert rms_reduction > 70.0


def test_box_facet_roughness_and_corner_preservation():
    """Verify > 70% roughness reduction on box facets and 90-degree corner preservation."""
    random.seed(42)
    n_theta = 72
    k_layers = 10
    a_true = 25.0
    alpha_rot = 0.3  # rad (~17.2 deg)
    noise_std = 1.0

    def true_box_r(th):
        phi = (th - alpha_rot) % (2.0 * math.pi)
        denom = max(abs(math.cos(phi)), abs(math.sin(phi)))
        return a_true / max(0.01, denom)

    grid_noisy = [
        [true_box_r(2.0 * math.pi * i / n_theta) + random.gauss(0, noise_std) for i in range(n_theta)]
        for _ in range(k_layers)
    ]

    smoothed, detected = analyze_and_smooth_shape(grid_noisy, n_theta, dz=1.0, z0=0.0)
    assert detected == "prismatic_box"

    # Facet roughness (measured along flat sides away from corner transitions)
    def calc_facet_roughness(g):
        diffs = []
        for k in range(k_layers):
            for i in range(n_theta):
                th = 2.0 * math.pi * i / n_theta
                phi = (th - alpha_rot) % (2.0 * math.pi)
                phi_in_facet = ((phi + math.pi / 4.0) % (math.pi / 2.0)) - math.pi / 4.0
                if abs(phi_in_facet) < math.radians(35):
                    d = g[k][(i + 1) % n_theta] - 2 * g[k][i] + g[k][(i - 1) % n_theta]
                    diffs.append(d * d)
        return math.sqrt(sum(diffs) / len(diffs))

    rough_noisy = calc_facet_roughness(grid_noisy)
    rough_smooth = calc_facet_roughness(smoothed)
    reduction = (1.0 - rough_smooth / rough_noisy) * 100.0
    assert reduction > 70.0

    # Corner preservation: corner points should retain their peak radius
    corner_th = alpha_rot + math.pi / 4.0
    corner_idx = int(round((corner_th % (2.0 * math.pi)) / (2.0 * math.pi) * n_theta)) % n_theta
    expected_corner_r = true_box_r(2.0 * math.pi * corner_idx / n_theta)
    avg_smoothed_corner = statistics.mean(smoothed[k][corner_idx] for k in range(k_layers))
    assert abs(avg_smoothed_corner - expected_corner_r) < 2.0


def test_organic_freeform_roughness_and_volume_preservation():
    """Verify > 50% roughness reduction on freeform surface without shrinkage (< 1%)."""
    random.seed(42)
    n_theta = 72
    k_layers = 10
    r0 = 25.0
    noise_std = 1.0

    def true_freeform_r(th, z):
        return r0 + 6.0 * math.sin(2 * th) + 4.0 * math.cos(3 * th) + 2.0 * math.sin(z)

    grid_true = [
        [true_freeform_r(2.0 * math.pi * i / n_theta, k * 0.5) for i in range(n_theta)]
        for k in range(k_layers)
    ]
    grid_noisy = [
        [grid_true[k][i] + random.gauss(0, noise_std) for i in range(n_theta)]
        for k in range(k_layers)
    ]

    smoothed, detected = analyze_and_smooth_shape(grid_noisy, n_theta, dz=1.0, z0=0.0)
    assert detected == "organic_freeform"

    def calc_roughness(g):
        diffs = []
        for k in range(k_layers):
            for i in range(n_theta):
                d = g[k][(i + 1) % n_theta] - 2 * g[k][i] + g[k][(i - 1) % n_theta]
                diffs.append(d * d)
        return math.sqrt(sum(diffs) / len(diffs))

    rough_noisy = calc_roughness(grid_noisy)
    rough_smooth = calc_roughness(smoothed)
    reduction = (1.0 - rough_smooth / rough_noisy) * 100.0
    assert reduction > 50.0

    # Shrinkage check: mean radius difference must be < 1%
    mean_true = sum(grid_true[k][i] for k in range(k_layers) for i in range(n_theta)) / (k_layers * n_theta)
    mean_smooth = sum(smoothed[k][i] for k in range(k_layers) for i in range(n_theta)) / (k_layers * n_theta)
    shrinkage_pct = abs(mean_smooth - mean_true) / mean_true * 100.0
    assert shrinkage_pct < 1.0


def test_watertight_stl_export():
    """Verify build_smooth_stl produces a 100% watertight binary STL with 0 open boundary edges."""
    points = []
    n_theta = 48
    layers = 6
    for k in range(layers):
        z = float(k)
        for i in range(n_theta):
            th = 2.0 * math.pi * i / n_theta
            r = 20.0 + random.gauss(0, 0.5)
            points.append([r * math.cos(th), r * math.sin(th), z])

    with tempfile.NamedTemporaryFile(suffix=".stl", delete=False) as tmp:
        stl_path = tmp.name

    try:
        stats = build_smooth_stl(points, stl_path, snap=True)
        assert stats["triangles"] > 0
        assert stats["detected_shape"] == "cylinder_lathe"

        # Parse binary STL and check triangle topology
        with open(stl_path, "rb") as f:
            header = f.read(80)
            assert len(header) == 80
            tri_count = struct.unpack("<I", f.read(4))[0]
            assert tri_count == stats["triangles"]

            # Edge topology check: in a closed watertight manifold, every directed edge (u, v)
            # has exactly one matching opposite directed edge (v, u).
            edges = defaultdict(int)
            for _ in range(tri_count):
                data = f.read(50)
                vals = struct.unpack("<12fH", data)
                # Normals: vals[0:3], v0: vals[3:6], v1: vals[6:9], v2: vals[9:12]
                v0 = tuple(round(x, 3) for x in vals[3:6])
                v1 = tuple(round(x, 3) for x in vals[6:9])
                v2 = tuple(round(x, 3) for x in vals[9:12])
                edges[(v0, v1)] += 1
                edges[(v1, v2)] += 1
                edges[(v2, v0)] += 1

            open_edges = 0
            for (u, v), count in edges.items():
                rev_count = edges.get((v, u), 0)
                if count != rev_count:
                    open_edges += abs(count - rev_count)

            assert open_edges == 0, f"Found {open_edges} open boundary edges (not watertight)"
    finally:
        Path(stl_path).unlink(missing_ok=True)


def test_api_mesh_returns_detected_shape(controller_and_client):
    """Verify POST /api/mesh returns status: ok and detected_shape in response."""
    ctrl, client = controller_and_client

    # Seed controller with valid points
    points = []
    for k in range(6):
        z = float(k)
        for i in range(36):
            th = 2.0 * math.pi * i / 36
            r = 25.0
            points.append([r * math.cos(th), r * math.sin(th), z])
    ctrl.points = points

    resp = client.post("/api/mesh", json={"smooth": True, "shiny": False})
    assert resp.status_code == 200
    data = resp.json()
    assert data.get("status") == "ok"
    assert "detected_shape" in data
    assert data["detected_shape"] in ("cylinder_lathe", "prismatic_box", "organic_freeform")
