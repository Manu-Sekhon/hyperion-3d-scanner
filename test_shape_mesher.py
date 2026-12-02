from __future__ import annotations

import math
import os
import random
import struct
import sys
import tempfile
from collections import Counter
from pathlib import Path

sys.path.insert(0, str(Path(__file__).resolve().parent))
from shape_mesher import build_smooth_stl

random.seed(3)


def watertight(path: str):
    with open(path, "rb") as f:
        d = f.read()
    n = struct.unpack("<I", d[80:84])[0]
    edges = Counter()

    def key(p):
        return tuple(round(c, 3) for c in p)

    for t in range(n):
        v = struct.unpack("<12f", d[84 + 50 * t : 84 + 50 * t + 48])[3:]
        points = [key(v[0:3]), key(v[3:6]), key(v[6:9])]
        for a, b in ((0, 1), (1, 2), (2, 0)):
            edges[frozenset((points[a], points[b]))] += 1
    return n, sum(1 for c in edges.values() if c != 2)


def radii(path: str, z: float):
    with open(path, "rb") as f:
        d = f.read()
    n = struct.unpack("<I", d[80:84])[0]
    r = []
    for t in range(n):
        v = struct.unpack("<12f", d[84 + 50 * t : 84 + 50 * t + 48])[3:]
        for j in (0, 3, 6):
            if abs(v[j + 2] - z) < 0.01:
                r.append(math.hypot(v[j], v[j + 1]))
    return min(r), max(r)


def box_scan(half=20, height=60, spill_from=52, noise=2.0):
    pts = []
    for z in range(0, height + 1):
        for k in range(160):
            a = 2 * math.pi * k / 160
            r = half / max(abs(math.cos(a)), abs(math.sin(a)))
            if z >= spill_from:
                r *= 1 - 0.4 * (z - spill_from) / (height - spill_from)
            if random.random() < 0.03:
                continue
            rr = r + random.gauss(0, noise)
            pts.append([rr * math.cos(a), rr * math.sin(a), float(z)])
    return pts


def find_example(name: str) -> str:
    candidates = [
        os.path.join(os.path.dirname(__file__), "server", "static", "examples", name),
        os.path.join(os.path.dirname(__file__), "files", "examples", name),
        os.path.join(os.path.dirname(__file__), "examples", name),
        os.path.join("/opt/hyperion/server/static/examples", name),
    ]
    for c in candidates:
        if os.path.exists(c):
            return c
    raise FileNotFoundError(f"Cannot find example {name} in candidates: {candidates}")


def main():
    tmp = tempfile.mkdtemp()

    # 1. Box with roof spillover
    p_box = os.path.join(tmp, "box.stl")
    s_box = build_smooth_stl(box_scan(), p_box)
    _, open_e = watertight(p_box)
    lo, hi = radii(p_box, 30.0)
    print(
        f"BOX    {s_box} | watertight open edges: {open_e} | "
        f"mid-height radius min/max: {lo:.1f} / {hi:.1f} (true 20.0 / 28.3)"
    )

    # 2. Vase example (tapered)
    ex_vase = find_example("vase.xyz")
    with open(ex_vase, "r", encoding="utf-8") as f:
        pts_vase = [list(map(float, line.split())) for line in f if line.strip()]
    p_vase = os.path.join(tmp, "vase.stl")
    s_vase = build_smooth_stl(pts_vase, p_vase)
    print(f"VASE   {s_vase} | open edges: {watertight(p_vase)[1]}")

    # 3. Pawn example
    ex_pawn = find_example("pawn.xyz")
    with open(ex_pawn, "r", encoding="utf-8") as f:
        pts_pawn = [list(map(float, line.split())) for line in f if line.strip()]
    p_pawn = os.path.join(tmp, "pawn.stl")
    s_pawn = build_smooth_stl(pts_pawn, p_pawn)
    print(f"PAWN   {s_pawn} | open edges: {watertight(p_pawn)[1]}")


if __name__ == "__main__":
    main()
