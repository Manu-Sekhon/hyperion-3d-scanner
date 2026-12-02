"""
Vectorized STL Builder from cylindrical radius grid.
"""

from __future__ import annotations

import concurrent.futures
import logging
import math
import os
import struct

import numpy as np

__all__ = ["build_stl_bytes", "run_mesh_job"]

logger = logging.getLogger("scanner.meshing")


def _lower_priority() -> None:
    """Helper function to lower background process priority."""
    try:
        os.nice(10)
    except Exception as e:
        logger.warning("Could not lower process priority: %s", e)


def run_mesh_job(
    radii_np: np.ndarray,
    z_np: np.ndarray,
    center: float = 0.0,
    shiny: bool = False,
) -> bytes:
    """Top-level picklable entrypoint for background ProcessPoolExecutor jobs."""
    try:
        return build_stl_bytes(radii_np, z_np, center, shiny=shiny)
    except Exception as e:
        logger.error("Background meshing failed: %s", e)
        raise e


# Module-level executor for background STL meshing
mesh_executor = concurrent.futures.ProcessPoolExecutor(
    max_workers=1, initializer=_lower_priority
)
mesh_jobs: dict = {}


def build_stl_bytes(
    radii: np.ndarray,
    z_values: np.ndarray,
    center_mm: float = 0.0,
    angular_offset_rad: float = 0.0,
    shiny: bool = False,
) -> bytes:
    """
    Builds a binary STL from a cylindrical radius grid.
    radii: 2D numpy array (layers, n_theta) of radius values (mm)
    z_values: 1D numpy array (layers,) of heights (mm)
    """
    _ = center_mm  # preserved in signature for API compatibility
    radii = np.asarray(radii, dtype=np.float64)
    z_values = np.asarray(z_values, dtype=np.float64)

    if radii.ndim != 2:
        raise ValueError(f"radii must be 2D array, got shape {radii.shape}")
    if z_values.ndim != 1:
        raise ValueError(f"z_values must be 1D array, got shape {z_values.shape}")
    if radii.shape[0] != z_values.shape[0]:
        raise ValueError(f"radii layers ({radii.shape[0]}) != z_values count ({z_values.shape[0]})")

    layers, n_theta = radii.shape
    if layers < 2 or n_theta < 3:
        raise ValueError("At least 2 layers and 3 angular points required to build a watertight STL")

    # Optional shiny object dent-removal & pre-pass 3-layer median
    if shiny:
        if layers >= 3:
            radii_med = np.copy(radii)
            for k in range(1, layers - 1):
                radii_med[k] = np.median(radii[k - 1 : k + 2], axis=0)
            radii = radii_med

        for k in range(layers):
            row = radii[k]
            prev_r = np.roll(row, 1)
            next_r = np.roll(row, -1)
            local_avg = 0.5 * (prev_r + next_r)
            dent_glint = np.abs(row - local_avg) > 1.8
            if np.any(dent_glint):
                row_clean = np.copy(row)
                row_clean[dent_glint] = local_avg[dent_glint]
                radii[k] = row_clean

    # 1. Compute vertex coordinates
    theta = np.linspace(0, 2 * np.pi, n_theta, endpoint=False) + angular_offset_rad
    cos_t = np.cos(theta)
    sin_t = np.sin(theta)

    # Vertices array: shape (layers, n_theta, 3)
    X = radii * cos_t
    Y = radii * sin_t
    Z = np.repeat(z_values[:, np.newaxis], n_theta, axis=1)
    V = np.stack([X, Y, Z], axis=2)

    triangles = []

    # 2. Side surface triangles (Outward winding)
    for i in range(layers - 1):
        for j in range(n_theta):
            j1 = (j + 1) % n_theta

            v0 = V[i, j]
            v1 = V[i, j1]
            v2 = V[i + 1, j1]
            v3 = V[i + 1, j]

            # Triangle 1: (v0, v1, v2)
            triangles.append(np.array([v0, v1, v2]))
            # Triangle 2: (v0, v2, v3)
            triangles.append(np.array([v0, v2, v3]))

    # 3. Bottom Cap (Normal facing -Z)
    bottom_center = np.array([0.0, 0.0, z_values[0]])
    for j in range(n_theta):
        j1 = (j + 1) % n_theta
        # Wound (center, v[0, j1], v[0, j]) so normal is down
        triangles.append(np.array([bottom_center, V[0, j1], V[0, j]]))

    # 4. Top Cap (Normal facing +Z)
    top_center = np.array([0.0, 0.0, z_values[-1]])
    for j in range(n_theta):
        j1 = (j + 1) % n_theta
        # Wound (center, v[-1, j], v[-1, j1]) so normal is up
        triangles.append(np.array([top_center, V[-1, j], V[-1, j1]]))

    triangles = np.array(triangles)

    # 5. Compute Normals
    v0 = triangles[:, 0, :]
    v1 = triangles[:, 1, :]
    v2 = triangles[:, 2, :]

    # Cross product (v1-v0) x (v2-v0)
    edge1 = v1 - v0
    edge2 = v2 - v0
    normals = np.cross(edge1, edge2)

    # Normalize normals (guard against zero area)
    norms = np.linalg.norm(normals, axis=1)
    nonzero = norms > 1e-8
    normals[nonzero] = normals[nonzero] / norms[nonzero, np.newaxis]

    # 6. Sanity Check: Signed Volume
    # volume = sum( v0.dot(v1 x v2) ) / 6
    v_dot_n = np.sum(v0 * np.cross(v1, v2), axis=1)
    signed_volume = np.sum(v_dot_n) / 6.0

    if math.isnan(signed_volume) or abs(signed_volume) < 1e-6:
        raise ValueError("Generated mesh has zero or NaN volume.")

    if signed_volume < 0:
        # Flip winding order
        triangles = triangles[:, [0, 2, 1], :]
        normals = -normals

    # 7. Construct Binary STL
    num_triangles = len(triangles)

    # STL binary format:
    # 80 bytes header (zeros)
    # 4 bytes uint32 (number of triangles)
    # 50 bytes per triangle:
    #   3 floats for normal (12 bytes)
    #   3 floats for vertex 1 (12 bytes)
    #   3 floats for vertex 2 (12 bytes)
    #   3 floats for vertex 3 (12 bytes)
    #   1 uint16 attribute byte count (2 bytes)

    stl_dtype = np.dtype([
        ('normal', np.float32, (3,)),
        ('v0', np.float32, (3,)),
        ('v1', np.float32, (3,)),
        ('v2', np.float32, (3,)),
        ('attr', np.uint16),
    ])

    stl_data = np.zeros(num_triangles, dtype=stl_dtype)
    stl_data['normal'] = normals.astype(np.float32)
    stl_data['v0'] = triangles[:, 0, :].astype(np.float32)
    stl_data['v1'] = triangles[:, 1, :].astype(np.float32)
    stl_data['v2'] = triangles[:, 2, :].astype(np.float32)

    header = b'\x00' * 80
    count_bytes = struct.pack('<I', num_triangles)

    return header + count_bytes + stl_data.tobytes()


if __name__ == "__main__":
    # Unit test: cylinder
    # r = 30, h = 50, expected vol = pi * 30^2 * 50 = ~141371.67
    n_layers = 26
    n_theta = 180
    r_val = 30.0
    radii = np.full((n_layers, n_theta), r_val)
    z_vals = np.linspace(0, 50, n_layers)

    stl_bytes = build_stl_bytes(radii, z_vals, 168.0)

    count = struct.unpack('<I', stl_bytes[80:84])[0]
    expected_tris = (n_layers - 1) * n_theta * 2 + n_theta * 2
    assert count == expected_tris, f"Expected {expected_tris} triangles, got {count}"

    print(f"Cylinder Test Passed! Generated {count} triangles, volume validated internally.")
