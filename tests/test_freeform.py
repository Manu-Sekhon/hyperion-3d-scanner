"""
Freeform test helper generating egg-shaped and organic asymmetric point clouds.
"""
from __future__ import annotations

import math
import random


def cloud(noise: float = 2.0, H: int = 40, n_theta: int = 72) -> list[list[float]]:
    """Generates an egg-shaped/organic asymmetric freeform point cloud with noise."""
    random.seed(42)
    pts = []
    for z in range(H):
        for k in range(n_theta):
            t = 2.0 * math.pi * k / n_theta
            # Asymmetrical harmonic radius
            r = 22.0 + 5.0 * math.sin(2.0 * t) + 3.0 * math.cos(3.0 * t) + 2.0 * math.sin(z * 0.1)
            r += random.gauss(0.0, noise)
            pts.append([r * math.cos(t), r * math.sin(t), float(z)])
    return pts
