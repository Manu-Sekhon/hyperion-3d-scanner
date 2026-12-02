import math
import os
import random
import sys
from pathlib import Path

here = os.path.dirname(__file__)
project_root = os.path.abspath(os.path.join(here, ".."))
if project_root not in sys.path:
    sys.path.insert(0, project_root)
if here not in sys.path:
    sys.path.insert(0, here)

import test_freeform as F

from shape_mesher import build_smooth_stl, reconstruct

random.seed(6)


def load(n: str):
    """Loads point coordinates from examples or server/static/examples."""
    candidates = [
        os.path.join(here, "..", "examples", n + ".xyz"),
        os.path.join(here, "..", "server", "static", "examples", n + ".xyz"),
    ]
    for path in candidates:
        if os.path.exists(path):
            return [list(map(float, line.split())) for line in open(path) if line.strip()]
    raise FileNotFoundError(f"Could not find example file {n}.xyz")


def box(half: float = 20.0, ang: float = 0.3, off: tuple[float, float] = (2.0, -1.5), H: int = 50, noise: float = 1.5):
    """Generates synthetic point cloud of a rotated, off-centre rectangular prism."""
    random.seed(6)
    pts = []
    for z in range(H):
        for k in range(160):
            t = 2.0 * math.pi * k / 160.0
            ox = off[0] * math.cos(ang) + off[1] * math.sin(ang)
            oy = -off[0] * math.sin(ang) + off[1] * math.cos(ang)
            dx, dy = math.cos(t - ang), math.sin(t - ang)
            cand = []
            for d, o in ((dx, ox), (dy, oy)):
                if d > 1e-9:
                    cand.append((o + half) / d)
                elif d < -1e-9:
                    cand.append((o - half) / d)
            r = min(cand) + random.gauss(0.0, noise)
            pts.append([r * math.cos(t), r * math.sin(t), float(z)])
    return pts


def cylinder(R: float = 25.0, H: int = 50, noise: float = 1.2):
    """Generates synthetic noisy cylinder."""
    random.seed(6)
    pts = []
    for z in range(H):
        for k in range(160):
            t = 2.0 * math.pi * k / 160.0
            r = R + random.gauss(0.0, noise)
            pts.append([r * math.cos(t), r * math.sin(t), float(z)])
    return pts


def test_noisy_cylinder_classification():
    """Verify noisy cylinder classifies as 'circle', snaps, and reduces radial error."""
    noise_std = 1.2
    pts = cylinder(R=25.0, H=50, noise=noise_std)
    r = reconstruct(pts, shape="auto", snap=True)
    assert r["shape"] == "circle"
    assert r["snapped"] is True
    assert r["fit_rms"] is not None
    # Fit RMS error against ideal circle must be lower than raw Gaussian noise spread
    assert r["fit_rms"] < noise_std


def test_rotated_offcentre_box_classification():
    """Verify rotated off-centre box classifies as 'rectangle' and snaps accurately."""
    noise_std = 1.5
    pts = box(half=20.0, ang=0.3, off=(2.0, -1.5), H=50, noise=noise_std)
    r = reconstruct(pts, shape="auto", snap=True)
    assert r["shape"] == "rectangle"
    assert r["snapped"] is True
    assert r["fit_rms"] is not None
    assert r["fit_rms"] < noise_std


def test_organic_freeform_classification():
    """Verify organic egg-shaped freeform classifies as 'irregular' and stays unsnapped."""
    pts = F.cloud(noise=2.0)
    r = reconstruct(pts, shape="auto", snap=True)
    assert r["shape"] == "irregular"
    assert r["snapped"] is False
    assert r["fit_rms"] is None


def test_builtin_examples():
    """Verify built-in scan examples classify accurately."""
    cyl = load("cylinder")
    r_cyl = reconstruct(cyl, shape="auto", snap=True)
    assert r_cyl["shape"] == "circle"
    assert r_cyl["snapped"] is True

    bx = load("box")
    r_bx = reconstruct(bx, shape="auto", snap=True)
    assert r_bx["shape"] == "rectangle"
    assert r_bx["snapped"] is True

    v = load("vase")
    r_v = reconstruct(v, shape="auto", snap=True)
    assert r_v["shape"] in ("circle", "rectangle", "irregular")


def test_watertight_stl_generation(tmp_path: Path):
    """Verify build_smooth_stl outputs a valid binary STL with correct header and triangles."""
    out_file = tmp_path / "model.stl"
    pts = cylinder(R=20.0, H=30, noise=0.8)
    meta = build_smooth_stl(pts, str(out_file), shape="auto", snap=True, glossy=False)

    assert meta["shape"] == "circle"
    assert meta["snapped"] is True
    assert meta["triangles"] > 0
    assert out_file.exists()
    assert out_file.stat().st_size >= 84 + (meta["triangles"] * 50)


if __name__ == "__main__":
    for name, pts in (
        ("cylinder example", load("cylinder")),
        ("box example", load("box")),
        ("vase example", load("vase")),
        ("pawn example", load("pawn")),
        ("noisy box, rotated, off-centre", box()),
        ("egg-shaped freeform", F.cloud(2.0)),
    ):
        r = reconstruct(pts, shape="auto")
        print(f"{name:32s} -> {r['shape']:10s} snapped={r['snapped']!s:5s} faired={r['faired']!s:5s} rms={r['fit_rms']}")
