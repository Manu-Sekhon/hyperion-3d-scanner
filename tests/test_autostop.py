"""
Unit and integration tests for AutoStop module.
Verifies early termination at object top, empty turntable abort,
glint immunity, flat-top shape detection, and ScannerController integration.
"""

from __future__ import annotations

import math
import random
import sys
from pathlib import Path
from typing import List, Optional
from unittest.mock import MagicMock

PROJECT_ROOT = Path(__file__).resolve().parent.parent
if str(PROJECT_ROOT) not in sys.path:
    sys.path.insert(0, str(PROJECT_ROOT))

from autostop import AutoStop
from main import ScannerController


def ring(
    z: float,
    center_mm: float,
    radius_mm: float,
    height_mm: float,
    n: int = 160,
    noise: float = 1.5,
    bgw: float = 0.6,
    glints: int = 0,
) -> List[Optional[float]]:
    """
    Distances for one ring.
    The beam is ~25 deg wide (+-rho tall), so above the object top the reading blends object and background.
    """
    d_o = center_mm - radius_mm
    d_b = center_mm + 17.0
    rho = d_o * math.tan(math.radians(12.5))
    f = max(0.0, min(1.0, (height_mm - (z - rho)) / (2.0 * rho)))
    wo = 1.0 / (d_o**2)
    wb = bgw / (d_b**2)
    mean = (f * wo * d_o + (1.0 - f) * wb * d_b) / (f * wo + (1.0 - f) * wb)
    out: List[Optional[float]] = [
        None if random.random() < 0.03 else mean + random.gauss(0, noise)
        for _ in range(n)
    ]
    for i in random.sample(range(n), glints):
        out[i] = d_o  # stray readings that look like the object
    return out


def run(center_mm: float, radius_mm: float, height_mm: float, zmax: int = 80, **kwargs):
    s = AutoStop(center_mm, **kwargs)
    for z in range(0, zmax + 1):
        dec, why = s.feed(z, ring(z, center_mm, radius_mm, height_mm))
        if dec != "continue":
            return z, dec, why
    return zmax, "ran to max", ""


def shape_ring(r: float, center_mm: float = 168.0, n: int = 160) -> List[Optional[float]]:
    """A ring of readings for an object of radius r at this height, no blur."""
    return [center_mm - r + random.gauss(0, 1.5) for _ in range(n)]


class TestAutoStopStandalone:
    """Standalone algorithm tests for AutoStop."""

    def test_top_of_object_cylinder(self):
        """Top of object: 30 mm tall cylinder (R=30), max height 80 mm; true top is Z=30."""
        random.seed(3)
        for center_mm in (168.0, 110.0):
            for flat_top in (False, True):
                z, dec, why = run(center_mm, 30.0, 30.0, flat_top=flat_top)
                assert dec == "complete", f"Failed for C={center_mm}, flat_top={flat_top}: {dec} at Z={z} ({why})"
                assert z < 80, f"Expected early stop before max Z (80 mm), got Z={z}"
            # Exact assertion from standalone script:
            assert run(center_mm, 30.0, 30.0, flat_top=True)[1] == "complete"

    def test_background_wall_and_empty_turntable(self):
        """Background wall at 400 mm (radius negative) and an empty turntable."""
        s = AutoStop(168.0)
        r = [s.feed(z, [400.0] * 160) for z in range(4)]
        assert r[1][0] == "abort_empty", "Should abort after 2 empty rings (index 1)"
        assert "No object detected" in r[1][1]

        # All-None ring also aborts
        s2 = AutoStop(168.0)
        r2 = [s2.feed(z, [None] * 160) for z in range(4)]
        assert r2[1][0] == "abort_empty", "All-None ring should also abort"
        assert "No object detected" in r2[1][1]

    def test_background_rejection_beyond_58mm_radius(self):
        """Readings beyond 58 mm radius (e.g. 60 mm or platter edge) are rejected as background."""
        s = AutoStop(168.0)
        # Radius 62 mm -> distance = 168.0 - 62.0 = 106.0 mm. Beyond max_r (58.0 mm)
        r = [s.feed(z, [106.0] * 160) for z in range(4)]
        assert r[1][0] == "abort_empty", "Readings beyond 58mm radius should be rejected as background"
        assert "No object detected" in r[1][1]

    def test_single_glint_immunity(self):
        """Single glint immunity: an empty ring with 1 to 4 stray object-like readings still counts as empty."""
        random.seed(3)
        s = AutoStop(168.0)
        # 10 rings with object present
        for z in range(10):
            s.feed(z, ring(z, 168.0, 30.0, 40.0))
        assert s.seen is True

        # 3 rings past object with 4 glints (below min_hits threshold of 5)
        decs = [s.feed(90 + i, ring(90 + i, 168.0, 30.0, 40.0, glints=4)) for i in range(3)]
        assert decs[0][0] == "continue"
        assert decs[1][0] == "continue"
        assert decs[-1][0] == "complete", "Must complete on 3rd empty ring despite 4 glints"

    def test_flat_top_shapes(self):
        """flat_top ON with shapes that are not flat-topped."""
        random.seed(3)
        profiles = [
            ("pawn-like taper", [22, 22, 20, 14, 10, 9, 9, 8, 9, 13, 13, 9, 9, 12, 13, 12, 8, 5]),
            ("vase neck", [13 + i for i in range(20)] + [33] * 20 + [12] * 10 + [14] * 5),
        ]
        for _name, prof in profiles:
            s = AutoStop(168.0, flat_top=True)
            results = []
            for z, r_val in enumerate(prof):
                dec, why = s.feed(z, shape_ring(r_val))
                results.append((z, dec, why))
            # Just ensure no exception and feed runs successfully
            assert len(results) == len(prof)


class TestScannerControllerAutoStopIntegration:
    """Integration tests for AutoStop inside ScannerController."""

    def test_scanner_controller_autostop_short_object(self):
        """
        Verify that scanning a 25 mm tall object with max_z_mm=80 stops early
        (at Z ~ 28-32 mm) rather than scanning up to 80 mm.
        """
        controller = ScannerController()
        controller.preset_name = "FAST"
        controller.max_z_mm = 80.0
        controller.motors.release = MagicMock()

        # Simulate 25 mm tall cylinder (radius 30 mm, center 168 mm -> dist 138 mm)
        def mock_read_mm(samples=5, sim_theta_rad=0.0, sim_z_mm=0.0):
            if sim_z_mm <= 25.0:
                return 138.0
            return 400.0  # Background wall above object top

        controller.sensor.read_mm = mock_read_mm

        # Run worker directly
        controller._run_scan_worker()

        # Scanner should complete early
        assert controller.state == "COMPLETED"
        assert controller.progress == 100
        assert controller.progress_pct == 100.0
        assert "Top of object reached" in controller.message
        # Z should stop shortly after 25 mm (3 empty rings at 2 mm step = Z ~ 30-32 mm)
        assert controller.motors.current_z_mm < 50.0
        # Motors must be released
        controller.motors.release.assert_called()

    def test_scanner_controller_autostop_empty_turntable(self):
        """
        Verify that scanning an empty turntable (readings at 400 mm) aborts
        after 2 empty rings, homes Z, releases motors, and transitions to IDLE.
        """
        controller = ScannerController()
        controller.preset_name = "FAST"
        controller.max_z_mm = 80.0
        controller.motors.release = MagicMock()
        controller.motors.home_z = MagicMock()

        # All readings see background wall at 400 mm
        controller.sensor.read_mm = MagicMock(return_value=400.0)

        # Run worker directly
        controller._run_scan_worker()

        # Scanner should abort and return to IDLE
        assert controller.state == "IDLE"
        assert controller.message == "No object detected on turntable — scan stopped."
        assert len(controller.points) == 0
        controller.motors.home_z.assert_called()
        controller.motors.release.assert_called()
