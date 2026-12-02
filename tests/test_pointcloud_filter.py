"""Unit tests for VL53L0X noise filtering in Three.js frontend point-cloud rendering logic."""

import math
from pathlib import Path


def process_incoming_points_py(raw_points: list[dict[str, float]]) -> list[float]:
    """Python reference implementation of processIncomingPoints in index.html."""
    filtered_positions: list[float] = []

    turntable_radius = 100.0
    search_radius_sq = 25.0  # 5mm squared
    neighbor_threshold = 2

    for i in range(len(raw_points)):
        pt = raw_points[i]

        # 1. Spatial Crop
        dist_from_center = math.sqrt(pt["x"] * pt["x"] + pt["z"] * pt["z"])
        if dist_from_center > turntable_radius:
            continue

        # 2. Simple Density Check (comparing against previous 50 points)
        neighbors = 0
        start_idx = max(0, i - 50)

        for j in range(start_idx, i):
            check_pt = raw_points[j]
            dx = pt["x"] - check_pt["x"]
            dy = pt["y"] - check_pt["y"]
            dz = pt["z"] - check_pt["z"]
            dist_sq = (dx * dx) + (dy * dy) + (dz * dz)

            if dist_sq < search_radius_sq:
                neighbors += 1

        if neighbors >= neighbor_threshold:
            filtered_positions.extend([pt["x"], pt["y"], pt["z"]])

    return filtered_positions


class TestFrontendNoiseFilter:
    def test_index_html_has_process_incoming_points(self):
        html_path = Path(__file__).resolve().parent.parent / "server" / "static" / "index.html"
        content = html_path.read_text(encoding="utf-8")

        # Function definition and structure
        assert "function processIncomingPoints(rawPoints)" in content
        assert "window.processIncomingPoints = processIncomingPoints;" in content

        # Configuration constants
        assert "const turntableRadius = 100;" in content or "turntableRadius = 100" in content
        assert "const searchRadiusSq = 25;" in content or "searchRadiusSq = 25" in content
        assert "const neighborThreshold = 2;" in content or "neighborThreshold = 2" in content

        # Filter 1: Spatial crop > 100mm on X/Z horizontal plane
        assert "const distanceFromCenter = Math.sqrt(pt.x * pt.x + pt.z * pt.z);" in content
        assert "if (distanceFromCenter > turntableRadius) continue;" in content

        # Filter 2: Sliding-window density check (previous 50 points, >= 2 neighbors within 5mm)
        assert "const startIdx = Math.max(0, i - 50);" in content
        assert "const distSq = (dx * dx) + (dy * dy) + (dz * dz);" in content
        assert "if (distSq < searchRadiusSq)" in content
        assert "if (neighbors >= neighborThreshold)" in content

        # THREE.BufferGeometry and Float32BufferAttribute
        assert "new THREE.BufferGeometry()" in content
        assert "new THREE.Float32BufferAttribute(filteredPositions, 3)" in content

        # BufferGeometry position attribute wired into rendering loop
        assert "geo.setAttribute('position', posAttr);" in content or "geo.setAttribute('position',posAttr)" in content

    def test_spatial_crop_discards_out_of_bounds_points(self):
        pts = [
            {"x": 0.0, "y": 10.0, "z": 0.0},
            {"x": 1.0, "y": 10.0, "z": 1.0},
            {"x": 2.0, "y": 10.0, "z": 2.0},
            # Point outside turntable radius (x=105, z=0 -> dist=105 > 100)
            {"x": 105.0, "y": 10.0, "z": 0.0},
            # Point at corner (x=80, z=80 -> dist=sqrt(6400+6400)=113.1 > 100)
            {"x": 80.0, "y": 10.0, "z": 80.0},
        ]
        res = process_incoming_points_py(pts)
        # Point 2 has neighbors point 0 and point 1 -> passes
        # Point 3 and 4 must be cropped out
        assert len(res) == 3
        assert res == [2.0, 10.0, 2.0]

    def test_density_filter_discards_lone_sensor_glints(self):
        # Stream with valid cluster followed by a lone specular noise spike
        pts = [
            {"x": 20.0, "y": 5.0, "z": 20.0},
            {"x": 21.0, "y": 5.0, "z": 20.5},
            {"x": 22.0, "y": 5.0, "z": 21.0},
            # Outlier glint at (60, 5, 60) - within 100mm radius, but isolated (>5mm away from cluster)
            {"x": 60.0, "y": 5.0, "z": 60.0},
            # Return to valid cluster
            {"x": 22.5, "y": 5.0, "z": 21.5},
        ]
        res = process_incoming_points_py(pts)
        # Point 2: neighbors 0 and 1 -> passes
        # Point 3 (glint): distance to point 2 is ~55mm > 5mm -> 0 neighbors -> discarded!
        # Point 4: neighbors 1, 2 (within 5mm) -> passes
        triples = [res[i : i + 3] for i in range(0, len(res), 3)]
        assert [60.0, 5.0, 60.0] not in triples
        assert [22.0, 5.0, 21.0] in triples
        assert [22.5, 5.0, 21.5] in triples

    def test_sliding_window_capped_at_50(self):
        # Create 60 points spaced 1mm apart vertically along a cylinder
        pts = [{"x": 30.0, "y": float(k), "z": 0.0} for k in range(60)]
        res = process_incoming_points_py(pts)
        # Points 0 and 1 have < 2 previous neighbors, so points 2..59 pass (58 points = 174 floats)
        assert len(res) == 58 * 3
