"""
3D Point Cloud Outlier Removal, Normal Estimation, and Watertight STL Mesh Exporter.
Uses Open3D when available on 64-bit Bookworm, with an automatic deterministic
NumPy cylindrical surface triangulation fallback so STL export always succeeds.
"""

from __future__ import annotations

import logging
import struct
from pathlib import Path
from typing import Optional, Tuple

import numpy as np

import config

logger = logging.getLogger("scanner.mesher")

try:
    import open3d as o3d
    HAS_OPEN3D = True
except ImportError:
    HAS_OPEN3D = False
    logger.info("Open3D not installed; using NumPy cylindrical surface mesher.")


class PointCloudMesher:
    """Filters point cloud noise and reconstructs a watertight triangle mesh (.STL)."""

    @staticmethod
    def statistical_outlier_removal_numpy(
        points: np.ndarray,
        normals: np.ndarray,
        nb_neighbors: int = 16,
        std_ratio: float = 2.0,
    ) -> Tuple[np.ndarray, np.ndarray]:
        """Pure SciPy/NumPy Statistical Outlier Removal (k-NN average distance filter)."""
        if len(points) <= nb_neighbors:
            return points, normals

        from scipy.spatial import cKDTree

        tree = cKDTree(points)
        dists, _ = tree.query(points, k=min(nb_neighbors + 1, len(points)))
        # Exclude self-distance at index 0
        mean_dists = np.mean(dists[:, 1:], axis=1)
        global_mean = float(np.mean(mean_dists))
        global_std = float(np.std(mean_dists))
        threshold = global_mean + std_ratio * global_std
        mask = mean_dists <= threshold
        if np.sum(mask) < 12:
            return points, normals
        return points[mask], normals[mask]

    @classmethod
    def generate_stl(
        cls,
        points: np.ndarray,
        normals: np.ndarray,
        output_stl_path: Optional[Path] = None,
    ) -> Path:
        """
        Performs statistical outlier removal, normal estimation, and surface reconstruction,
        exporting both a session STL and `scans/latest.stl`.
        """
        if output_stl_path is None:
            output_stl_path = config.SCAN_OUTPUT_DIR / "latest.stl"
        latest_stl = config.SCAN_OUTPUT_DIR / "latest.stl"

        if len(points) < 12:
            raise ValueError(f"Insufficient points ({len(points)}) to generate a 3D mesh.")

        if HAS_OPEN3D:
            try:
                cls._reconstruct_with_open3d(points, normals, output_stl_path)
                if output_stl_path != latest_stl:
                    latest_stl.write_bytes(output_stl_path.read_bytes())
                logger.info("Open3D STL mesh exported to %s", output_stl_path)
                return output_stl_path
            except Exception as err:
                logger.warning(
                    "Open3D reconstruction encountered an issue (%s); falling back to cylindrical mesher.",
                    err,
                )

        # Deterministic Cylindrical Grid Triangulation + Watertight End-Caps
        cls._reconstruct_cylindrical_numpy(points, normals, output_stl_path)
        if output_stl_path != latest_stl:
            latest_stl.write_bytes(output_stl_path.read_bytes())
        logger.info("NumPy cylindrical STL mesh exported to %s", output_stl_path)
        return output_stl_path

    @classmethod
    def _reconstruct_with_open3d(
        cls,
        points: np.ndarray,
        normals: np.ndarray,
        output_stl_path: Path,
    ) -> None:
        pcd = o3d.geometry.PointCloud()
        pcd.points = o3d.utility.Vector3dVector(points)
        pcd.normals = o3d.utility.Vector3dVector(normals)

        # 1. Statistical Outlier Removal
        nb_neighbors = min(20, max(5, len(points) // 10))
        cl, ind = pcd.remove_statistical_outlier(
            nb_neighbors=nb_neighbors, std_ratio=2.0
        )
        pcd = pcd.select_by_index(ind)

        # 2. Normal Estimation & Radial Outward Consistency
        pcd.estimate_normals(
            search_param=o3d.geometry.KDTreeSearchParamHybrid(radius=8.0, max_nn=30)
        )
        # Ensure normals point outward from the Z axis
        pts_arr = np.asarray(pcd.points)
        nrm_arr = np.asarray(pcd.normals)
        radial_vecs = np.column_stack((pts_arr[:, 0], pts_arr[:, 1], np.zeros(len(pts_arr))))
        dot_prod = np.sum(nrm_arr * radial_vecs, axis=1)
        nrm_arr[dot_prod < 0] *= -1.0
        pcd.normals = o3d.utility.Vector3dVector(nrm_arr)

        # 3. Poisson Surface Reconstruction
        mesh, densities = o3d.geometry.TriangleMesh.create_from_point_cloud_poisson(
            pcd, depth=7
        )
        densities_np = np.asarray(densities)
        if len(densities_np) > 0:
            vertices_to_remove = densities_np < np.quantile(densities_np, 0.02)
            mesh.remove_vertices_by_mask(vertices_to_remove)

        mesh.compute_vertex_normals()
        o3d.io.write_triangle_mesh(str(output_stl_path), mesh)

    @classmethod
    def _reconstruct_cylindrical_numpy(
        cls,
        points: np.ndarray,
        normals: np.ndarray,
        output_stl_path: Path,
    ) -> None:
        """
        Filters outliers, bins points onto a regular (Z, Theta) cylindrical manifold,
        interpolates missing bins, stitches watertight side quads + top/bottom caps,
        and writes a standard binary STL file.
        """
        clean_pts, _ = cls.statistical_outlier_removal_numpy(points, normals)

        x, y, z = clean_pts[:, 0], clean_pts[:, 1], clean_pts[:, 2]
        r = np.hypot(x, y)
        theta = np.mod(np.arctan2(y, x), 2.0 * np.pi)

        unique_z = np.unique(np.round(z, 3))
        num_z = max(2, len(unique_z))
        z_min, z_max = float(np.min(z)), float(np.max(z))
        if z_max - z_min < 1e-3:
            z_max = z_min + 1.0

        z_grid = np.linspace(z_min, z_max, num_z)
        num_theta = min(180, max(36, len(clean_pts) // num_z))
        theta_grid = np.linspace(0.0, 2.0 * np.pi, num_theta, endpoint=False)

        # Build radius grid R[z_idx, theta_idx]
        r_grid = np.full((num_z, num_theta), np.nan, dtype=np.float64)
        z_indices = np.clip(
            np.searchsorted(z_grid, z), 0, num_z - 1
        )
        theta_indices = np.clip(
            np.floor((theta / (2.0 * np.pi)) * num_theta).astype(int),
            0,
            num_theta - 1,
        )

        for zi, ti, ri in zip(z_indices, theta_indices, r):
            if np.isnan(r_grid[zi, ti]):
                r_grid[zi, ti] = ri
            else:
                r_grid[zi, ti] = 0.5 * (r_grid[zi, ti] + ri)

        # Fill any missing bins with global median radius or row mean
        global_med_r = float(np.nanmedian(r_grid)) if not np.all(np.isnan(r_grid)) else 25.0
        for zi in range(num_z):
            row = r_grid[zi]
            if np.all(np.isnan(row)):
                r_grid[zi, :] = global_med_r
            elif np.any(np.isnan(row)):
                valid_idx = np.where(~np.isnan(row))[0]
                missing_idx = np.where(np.isnan(row))[0]
                r_grid[zi, missing_idx] = np.interp(
                    missing_idx, valid_idx, row[valid_idx], period=num_theta
                )

        # Convert grid back to 3D vertices V[zi, ti] -> (x, y, z)
        cos_t = np.cos(theta_grid)[None, :]
        sin_t = np.sin(theta_grid)[None, :]
        vx = r_grid * cos_t
        vy = r_grid * sin_t
        vz = np.repeat(z_grid[:, None], num_theta, axis=1)
        verts = np.stack([vx, vy, vz], axis=-1)  # shape (num_z, num_theta, 3)

        triangles = []

        # Stitch cylindrical walls
        for zi in range(num_z - 1):
            for ti in range(num_theta):
                tnext = (ti + 1) % num_theta
                p00 = verts[zi, ti]
                p10 = verts[zi, tnext]
                p01 = verts[zi + 1, ti]
                p11 = verts[zi + 1, tnext]
                triangles.append((p00, p10, p11))
                triangles.append((p00, p11, p01))

        # Bottom & Top watertight fan caps
        bottom_center = np.array([0.0, 0.0, z_grid[0]], dtype=np.float64)
        top_center = np.array([0.0, 0.0, z_grid[-1]], dtype=np.float64)
        for ti in range(num_theta):
            tnext = (ti + 1) % num_theta
            triangles.append((bottom_center, verts[0, tnext], verts[0, ti]))
            triangles.append((top_center, verts[-1, ti], verts[-1, tnext]))

        cls._write_binary_stl(output_stl_path, triangles)

    @staticmethod
    def _write_binary_stl(path: Path, triangles: list) -> None:
        """Writes a standard 80-byte header binary STL file."""
        header = b"DIY Cylindrical 3D Scanner Binary STL Export".ljust(80, b"\x00")
        with path.open("wb") as f:
            f.write(header)
            f.write(struct.pack("<I", len(triangles)))
            for v0, v1, v2 in triangles:
                edge1 = v1 - v0
                edge2 = v2 - v0
                normal = np.cross(edge1, edge2)
                norm_len = np.linalg.norm(normal)
                if norm_len > 1e-9:
                    normal = normal / norm_len
                else:
                    normal = np.array([0.0, 0.0, 1.0], dtype=np.float64)
                f.write(
                    struct.pack(
                        "<12fH",
                        float(normal[0]), float(normal[1]), float(normal[2]),
                        float(v0[0]), float(v0[1]), float(v0[2]),
                        float(v1[0]), float(v1[1]), float(v1[2]),
                        float(v2[0]), float(v2[1]), float(v2[2]),
                        0,
                    )
                )
