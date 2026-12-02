"""
Tests for local self-learning Shape AI (shape_ai.py) and adaptive solid smoothing.
"""

from __future__ import annotations

import json
import sys
from pathlib import Path
from unittest.mock import MagicMock

PROJECT_ROOT = Path(__file__).resolve().parent.parent
if str(PROJECT_ROOT) not in sys.path:
    sys.path.insert(0, str(PROJECT_ROOT))

import numpy as np
from fastapi.testclient import TestClient

from server.app import create_app
from shape_ai import (
    CLASSES,
    FEATURE_NAMES,
    ShapeLearner,
    extract_shape_features,
    get_shape_ai,
)


def _generate_cylinder_points(r: float = 30.0, height: float = 40.0, n_rings: int = 20, n_theta: int = 72) -> np.ndarray:
    zs = np.linspace(0, height, n_rings)
    thetas = np.linspace(0, 2.0 * np.pi, n_theta, endpoint=False)
    pts = []
    for z in zs:
        for th in thetas:
            rad = r + float(np.random.normal(0, 0.2))
            pts.append([rad * np.cos(th), rad * np.sin(th), z])
    return np.array(pts, dtype=np.float64)


def _generate_cone_points(r_base: float = 35.0, r_top: float = 15.0, height: float = 40.0, n_rings: int = 20, n_theta: int = 72) -> np.ndarray:
    zs = np.linspace(0, height, n_rings)
    thetas = np.linspace(0, 2.0 * np.pi, n_theta, endpoint=False)
    pts = []
    for z in zs:
        r_z = r_base + (r_top - r_base) * (z / height)
        for th in thetas:
            rad = r_z + float(np.random.normal(0, 0.2))
            pts.append([rad * np.cos(th), rad * np.sin(th), z])
    return np.array(pts, dtype=np.float64)


def _generate_box_points(half_w: float = 25.0, height: float = 40.0, n_rings: int = 20, n_theta: int = 72) -> np.ndarray:
    zs = np.linspace(0, height, n_rings)
    thetas = np.linspace(0, 2.0 * np.pi, n_theta, endpoint=False)
    pts = []
    for z in zs:
        for th in thetas:
            denom = max(abs(np.cos(th)), abs(np.sin(th)))
            rad = (half_w / max(0.01, denom)) + float(np.random.normal(0, 0.2))
            pts.append([rad * np.cos(th), rad * np.sin(th), z])
    return np.array(pts, dtype=np.float64)


def _generate_freeform_points(height: float = 40.0, n_rings: int = 20, n_theta: int = 72) -> np.ndarray:
    zs = np.linspace(0, height, n_rings)
    thetas = np.linspace(0, 2.0 * np.pi, n_theta, endpoint=False)
    pts = []
    for z in zs:
        for th in thetas:
            rad = 25.0 + 5.0 * np.cos(3.0 * th) + 3.0 * np.sin(2.0 * th) + (z / height) * 3.0 * np.sin(th) + float(np.random.normal(0, 0.3))
            pts.append([rad * np.cos(th), rad * np.sin(th), z])
    return np.array(pts, dtype=np.float64)


def test_feature_extractor_returns_14d_vector():
    pts = _generate_cylinder_points()
    feats = extract_shape_features(pts)
    assert isinstance(feats, np.ndarray)
    assert feats.shape == (14,)
    assert len(FEATURE_NAMES) == 14
    assert np.all(np.isfinite(feats))

    # Cylinder checks: RSD should be small, taper should be near zero
    assert feats[0] < 0.05  # rsd_mean
    assert feats[9] < 0.10  # z_taper_ratio


def test_shape_ai_distinguishes_synthetic_shapes():
    ai = get_shape_ai()

    # 1. Cylinder -> circular
    cyl = _generate_cylinder_points(r=30.0)
    pred_cyl = ai.predict(cyl)
    assert pred_cyl["shape"] == "circular"
    assert pred_cyl["confidence"] >= 0.70

    # 2. Cone -> conical
    cone = _generate_cone_points(r_base=38.0, r_top=14.0)
    pred_cone = ai.predict(cone)
    assert pred_cone["shape"] == "conical"
    assert pred_cone["confidence"] >= 0.70

    # 3. Square box -> rectangular
    box = _generate_box_points(half_w=24.0)
    pred_box = ai.predict(box)
    assert pred_box["shape"] == "rectangular"
    assert pred_box["confidence"] >= 0.75

    # 4. Asymmetric freeform -> freeform
    free = _generate_freeform_points()
    pred_free = ai.predict(free)
    assert pred_free["shape"] == "freeform"
    assert pred_free["confidence"] >= 0.70


def test_online_learning_and_disk_persistence(tmp_path: Path):
    mem_file = tmp_path / "test_memory.json"
    learner = ShapeLearner(memory_path=mem_file)

    # Initial state after bootstrap
    assert learner.total_scans_learned == 25
    assert mem_file.exists()
    assert all(learner.class_counts[c] == 5 for c in CLASSES)

    pts = _generate_cylinder_points(r=28.0)
    init_pred = learner.predict(pts)
    init_conf = init_pred["confidence"]

    # Learn 5 scans of cylinder
    for i in range(5):
        noisy_pts = _generate_cylinder_points(r=28.0 + 0.1 * i)
        res = learner.learn(noisy_pts, label="circular")
        assert res["ok"] is True
        assert res["total_scans_learned"] == 26 + i

    assert learner.total_scans_learned == 30
    assert learner.class_counts["circular"] == 10

    # Verify JSON file on disk
    with open(mem_file, "r", encoding="utf-8") as f:
        disk_data = json.load(f)
    assert disk_data["total_scans_learned"] == 30
    assert disk_data["class_counts"]["circular"] == 10
    assert len(disk_data["exemplars"]) == 30

    # Post-learning prediction confidence should be high
    post_pred = learner.predict(pts)
    assert post_pred["shape"] == "circular"
    assert post_pred["confidence"] >= min(0.85, init_conf)


def test_api_mesh_and_ai_feedback_endpoints():
    mock_controller = MagicMock()
    pts = _generate_cylinder_points(r=30.0).tolist()
    mock_controller.points = pts
    mock_controller.last_smoothed_points = pts
    mock_controller.last_shape = "circular"
    mock_controller.last_detected_shape = "cylinder_lathe"
    mock_controller.last_confidence = 0.95
    mock_controller.last_scans_learned = 27
    mock_controller.trigger_meshing.return_value = (True, "Mesh built successfully.")

    app = create_app(mock_controller)
    client = TestClient(app)

    # 1. GET /api/ai/status
    res_status = client.get("/api/ai/status")
    assert res_status.status_code == 200
    status_data = res_status.json()
    assert status_data["ok"] is True
    assert "total_scans_learned" in status_data
    assert "classes" in status_data
    assert "circular" in status_data["classes"]

    # 2. POST /api/mesh
    res_mesh = client.post("/api/mesh")
    assert res_mesh.status_code == 200
    mesh_data = res_mesh.json()
    assert mesh_data["ok"] is True
    assert mesh_data["shape"] == "circular"
    assert "confidence" in mesh_data
    assert "scans_learned" in mesh_data
    assert "smoothed_points" in mesh_data
    assert len(mesh_data["smoothed_points"]) == len(pts)
    assert mesh_data["stl_url"] == "/api/mesh/stl"

    # 3. POST /api/ai/feedback (teach rectangular)
    res_feed = client.post("/api/ai/feedback", json={"shape": "rectangular"})
    assert res_feed.status_code == 200
    feed_data = res_feed.json()
    assert feed_data["ok"] is True
    assert feed_data["shape"] == "rectangular"
    assert feed_data["confidence"] == 1.0
    assert feed_data["scans_learned"] >= 25
    assert "smoothed_points" in feed_data

    # 4. POST /api/ai/feedback with invalid shape
    res_invalid = client.post("/api/ai/feedback", json={"shape": "invalid_polygon"})
    assert res_invalid.status_code == 422


def test_html_ui_has_ai_elements_and_unlocked_buttons():
    html_path = Path(__file__).resolve().parent.parent / "server" / "static" / "index.html"
    assert html_path.exists()
    content = html_path.read_text(encoding="utf-8")

    # Local Shape AI elements in Model tab
    assert 'id="aiBox"' in content
    assert 'id="aiStats"' in content
    assert 'id="aiDetected"' in content
    assert 'id="aiShapeSelect"' in content
    assert 'id="teachAiBtn"' in content

    # Buttons permanently enabled
    assert '<button id="pause" disabled' not in content
    assert '<button id="stop" disabled' not in content
    assert '<button id="home" disabled' not in content
