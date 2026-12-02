"""
Unit tests for solid shape classification, adaptive smoothing, and button states.

Verifies:
1. Noisy synthetic cylinder points are classified as 'circular' and smoothed to < 0.3 mm radial RMS error.
2. Noisy synthetic square/box points are classified as 'rectangular', flattening the 4 walls while keeping the 4 corners sharp.
3. POST /api/mesh returns shape, smoothed_points, stl_url, and writes a valid STL.
4. server/static/index.html never sets disabled = true on #pause, #stop, or #home.
"""

from __future__ import annotations

import math
import random
import statistics
import struct
import sys
from pathlib import Path

PROJECT_ROOT = Path(__file__).resolve().parent.parent
if str(PROJECT_ROOT) not in sys.path:
    sys.path.insert(0, str(PROJECT_ROOT))

import pytest
from fastapi.testclient import TestClient

from main import ScannerController
from server.app import create_app
from shape_mesher import analyze_and_smooth_cloud


@pytest.fixture
def controller_and_client():
    ctrl = ScannerController()
    application = create_app(ctrl)
    client = TestClient(application)
    return ctrl, client


def test_cylinder_classified_circular_and_smoothed_rms():
    """Verify noisy cylinder points are classified as 'circular' and smoothed to < 0.3 mm radial RMS error."""
    random.seed(42)
    n_theta = 72
    k_layers = 10
    r_true = 30.0
    noise_std = 1.0

    points = []
    for k in range(k_layers):
        z = float(k)
        for i in range(n_theta):
            th = 2.0 * math.pi * i / n_theta
            r = r_true + random.gauss(0, noise_std)
            points.append([r * math.cos(th), r * math.sin(th), z])

    res = analyze_and_smooth_cloud(points, shiny=True)
    assert res.get("ok") is True
    assert res.get("shape") == "circular"

    smoothed = res.get("smoothed_points", [])
    assert len(smoothed) > 0

    # Calculate radial RMS error against true cylinder radius
    errs = [(math.hypot(p[0], p[1]) - r_true) ** 2 for p in smoothed]
    rms = math.sqrt(sum(errs) / len(errs))
    assert rms < 0.3, f"Radial RMS error {rms:.4f} mm is not < 0.3 mm"


def test_square_box_classified_rectangular_and_walls_flattened():
    """Verify noisy square/box points are classified as 'rectangular', flattening walls while keeping corners sharp."""
    random.seed(42)
    n_theta = 72
    k_layers = 8
    side = 50.0
    a_true = side / 2.0
    alpha_true = 0.3  # rad (~17.2 deg)
    noise_std = 1.0

    def true_box_r(th):
        phi = (th - alpha_true) % (2.0 * math.pi)
        denom = max(abs(math.cos(phi)), abs(math.sin(phi)))
        return a_true / max(0.01, denom)

    points = []
    for k in range(k_layers):
        z = float(k)
        for i in range(n_theta):
            th = 2.0 * math.pi * i / n_theta
            r = true_box_r(th) + random.gauss(0, noise_std)
            points.append([r * math.cos(th), r * math.sin(th), z])

    res = analyze_and_smooth_cloud(points, shiny=True)
    assert res.get("ok") is True
    assert res.get("shape") == "rectangular"

    smoothed = res.get("smoothed_points", [])
    assert len(smoothed) > 0

    # 1. Verify wall flatness along facet 0 (away from corners)
    mid_k = k_layers // 2
    pts_mid = [p for p in smoothed if abs(p[2] - mid_k) < 0.1]
    facet_0_pts = []
    for p in pts_mid:
        th = math.atan2(p[1], p[0]) % (2.0 * math.pi)
        phi = (th - alpha_true + math.pi) % (2.0 * math.pi) - math.pi
        # Point is on flat facet 0 when |phi| < 35 degrees
        if abs(phi) < math.radians(35):
            facet_0_pts.append((p[0], p[1]))

    assert len(facet_0_pts) >= 10
    # Measure collinearity / flatness along the wall: perpendicular distance from best-fit line
    xm = sum(p[0] for p in facet_0_pts) / len(facet_0_pts)
    ym = sum(p[1] for p in facet_0_pts) / len(facet_0_pts)
    sxx = sum((p[0] - xm) ** 2 for p in facet_0_pts)
    syy = sum((p[1] - ym) ** 2 for p in facet_0_pts)
    sxy = sum((p[0] - xm) * (p[1] - ym) for p in facet_0_pts)
    wall_ang = 0.5 * math.atan2(2 * sxy, sxx - syy)
    nx, ny = -math.sin(wall_ang), math.cos(wall_ang)
    dists = [(p[0] - xm) * nx + (p[1] - ym) * ny for p in facet_0_pts]
    wall_std = statistics.stdev(dists)
    assert wall_std < 0.1, f"Facet wall standard deviation {wall_std:.4f} mm is not < 0.1 mm"

    # 2. Verify sharp 90-degree corner preservation: corner radius must be near a * sqrt(2)
    corner_th = alpha_true + math.pi / 4.0
    expected_corner_r = a_true * math.sqrt(2.0)
    corner_pt = min(pts_mid, key=lambda p: abs((math.atan2(p[1], p[0]) % (2.0 * math.pi)) - corner_th))
    corner_r = math.hypot(corner_pt[0], corner_pt[1])
    assert corner_r > 0.90 * expected_corner_r, f"Corner radius {corner_r:.2f} mm is eroded (expected ~{expected_corner_r:.2f} mm)"


def test_api_mesh_returns_shape_smoothed_points_and_stl(controller_and_client):
    """Verify POST /api/mesh returns shape, smoothed_points, stl_url, and writes a valid STL."""
    ctrl, client = controller_and_client

    # Populate controller with synthetic cylinder points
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

    assert data.get("ok") is True
    assert data.get("status") == "ok"
    assert data.get("shape") in ("circular", "rectangular", "freeform")
    assert "points_count" in data and data["points_count"] > 0
    assert "smoothed_points" in data and isinstance(data["smoothed_points"], list)
    assert len(data["smoothed_points"]) == data["points_count"]
    assert data.get("stl_url") == "/api/mesh/stl"

    # Verify /api/mesh/stl serves valid binary STL
    stl_resp = client.get("/api/mesh/stl")
    assert stl_resp.status_code == 200
    stl_bytes = stl_resp.content
    assert len(stl_bytes) >= 84
    tri_count = struct.unpack("<I", stl_bytes[80:84])[0]
    assert tri_count > 0
    assert len(stl_bytes) == 84 + tri_count * 50


def test_index_html_never_disables_pause_stop_home():
    """Verify server/static/index.html never disables #pause, #stop, or #home."""
    html_path = Path(__file__).resolve().parent.parent / "server" / "static" / "index.html"
    assert html_path.exists()
    content = html_path.read_text(encoding="utf-8")

    # 1. Markup must NOT have disabled attributes
    assert '<button id="pause">Pause</button>' in content
    assert '<button id="stop">Stop</button>' in content
    assert '<button id="home">Home Z</button>' in content

    # 2. status(s) explicitly enforces disabled = false
    assert "$('pause').disabled=false;" in content or "$('pause').disabled = false;" in content
    assert "$('stop').disabled=false;" in content or "$('stop').disabled = false;" in content
    assert "$('home').disabled=false;" in content or "$('home').disabled = false;" in content

    # 3. Assert no occurrence of setting them to true
    assert "$('pause').disabled=true" not in content and "$('pause').disabled = true" not in content
    assert "$('stop').disabled=true" not in content and "$('stop').disabled = true" not in content
    assert "$('home').disabled=true" not in content and "$('home').disabled = true" not in content
