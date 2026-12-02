"""
Real-time Cylindrical (r, theta, z) to 3D Cartesian (x, y, z) Converter
and live streaming .XYZ and .PLY file writer.
"""

from __future__ import annotations

import math
import os
import threading
import time
from dataclasses import asdict, dataclass
from pathlib import Path
from typing import List, Optional, Tuple

import numpy as np

import config


@dataclass
class ScanPoint:
    x: float
    y: float
    z: float
    nx: float
    ny: float
    nz: float
    r: float
    theta_rad: float
    layer_idx: int

    def to_dict(self) -> dict:
        return asdict(self)


class PointCloudProcessor:
    """
    Validates raw ToF distance measurements, converts cylindrical coordinates
    to 3D Cartesian coordinates with outward surface normals, and writes live
    .XYZ and .PLY point cloud files.
    """

    def __init__(self, r_center_mm: float = config.R_CENTER_MM) -> None:
        self.r_center_mm: float = r_center_mm
        self._lock = threading.Lock()
        self._points: List[ScanPoint] = []
        self._session_id: str = time.strftime("%Y%m%d_%H%M%S")
        scans_dir = config.get_scans_dir()
        self.xyz_path: Path = scans_dir / f"scan_{self._session_id}.xyz"
        self.ply_path: Path = scans_dir / f"scan_{self._session_id}.ply"
        self.latest_xyz_path: Path = scans_dir / "latest.xyz"
        self.latest_ply_path: Path = scans_dir / "latest.ply"

    def start_new_session(self) -> str:
        """Clears point buffer and initializes fresh output files for a new scan."""
        with self._lock:
            self._points.clear()
            self._session_id = time.strftime("%Y%m%d_%H%M%S")
            scans_dir = config.get_scans_dir()
            self.xyz_path = scans_dir / f"scan_{self._session_id}.xyz"
            self.ply_path = scans_dir / f"scan_{self._session_id}.ply"
            self.latest_xyz_path = scans_dir / "latest.xyz"
            self.latest_ply_path = scans_dir / "latest.ply"
            # Create empty live XYZ files
            try:
                self.xyz_path.write_text("", encoding="utf-8")
                self.latest_xyz_path.write_text("", encoding="utf-8")
            except Exception:
                pass
            return self._session_id

    @property
    def point_count(self) -> int:
        with self._lock:
            return len(self._points)

    def reset(self) -> None:
        """Clears memory buffer of points."""
        with self._lock:
            self._points.clear()

    def add_cartesian_point(
        self,
        x: float,
        y: float,
        z: float,
        r: float,
        theta_rad: float,
        layer_idx: int = 0,
    ) -> ScanPoint:
        """Appends an already-computed Cartesian point, ensuring live XYZ streaming."""
        cos_t = math.cos(theta_rad)
        sin_t = math.sin(theta_rad)
        pt = ScanPoint(
            x=round(float(x), 4),
            y=round(float(y), 4),
            z=round(float(z), 4),
            nx=round(cos_t, 4),
            ny=round(sin_t, 4),
            nz=0.0,
            r=round(float(r), 4),
            theta_rad=round(float(theta_rad), 5),
            layer_idx=layer_idx,
        )
        line = f"{pt.x:.4f} {pt.y:.4f} {pt.z:.4f} {pt.nx:.4f} {pt.ny:.4f} {pt.nz:.4f}\n"
        with self._lock:
            self._points.append(pt)
            try:
                with self.xyz_path.open("a", encoding="utf-8") as f_session:
                    f_session.write(line)
                with self.latest_xyz_path.open("a", encoding="utf-8") as f_latest:
                    f_latest.write(line)
            except Exception:
                pass
        return pt

    def process_sample(
        self,
        distance_mm: Optional[float],
        theta_rad: float,
        z_mm: float,
        layer_idx: int = 0,
    ) -> Optional[ScanPoint]:
        """
        Applies cylindrical-to-Cartesian conversion if distance `d` is within bounds:
          20.0 mm <= d <= 220.0 mm
          r = R_center - d
        """
        if distance_mm is None:
            return None

        if not (20.0 <= distance_mm <= max(230.0, self.r_center_mm + 10.0)):
            return None

        r = self.r_center_mm - distance_mm
        if abs(r) > config.MAX_OBJECT_RADIUS_MM:
            return None

        cos_t = math.cos(theta_rad)
        sin_t = math.sin(theta_rad)

        x = round(r * cos_t, 4)
        y = round(r * sin_t, 4)
        z = round(float(z_mm), 4)

        # Outward radial unit normal in the XY plane
        nx = round(cos_t, 4)
        ny = round(sin_t, 4)
        nz = 0.0

        pt = ScanPoint(
            x=x,
            y=y,
            z=z,
            nx=nx,
            ny=ny,
            nz=nz,
            r=round(r, 4),
            theta_rad=round(theta_rad, 5),
            layer_idx=layer_idx,
        )

        line = f"{pt.x:.4f} {pt.y:.4f} {pt.z:.4f} {pt.nx:.4f} {pt.ny:.4f} {pt.nz:.4f}\n"
        with self._lock:
            self._points.append(pt)
            with self.xyz_path.open("a", encoding="utf-8") as f_session:
                f_session.write(line)
            with self.latest_xyz_path.open("a", encoding="utf-8") as f_latest:
                f_latest.write(line)

        return pt

    def export_ply(self) -> Tuple[Path, Path]:
        """Writes complete ASCII PLY files (session and latest.ply) with normals."""
        with self._lock:
            pts_snapshot = list(self._points)

        header = (
            "ply\n"
            "format ascii 1.0\n"
            "comment Generated by DIY Cylindrical 3D Scanner\n"
            f"element vertex {len(pts_snapshot)}\n"
            "property float x\n"
            "property float y\n"
            "property float z\n"
            "property float nx\n"
            "property float ny\n"
            "property float nz\n"
            "end_header\n"
        )

        body_lines = [
            f"{p.x:.4f} {p.y:.4f} {p.z:.4f} {p.nx:.4f} {p.ny:.4f} {p.nz:.4f}"
            for p in pts_snapshot
        ]
        content = header + "\n".join(body_lines) + ("\n" if body_lines else "")

        self.ply_path.write_text(content, encoding="utf-8")
        try:
            tmp_ply = self.latest_ply_path.parent / f"{self.latest_ply_path.name}.tmp"
            tmp_ply.write_text(content, encoding="utf-8")
            os.replace(tmp_ply, self.latest_ply_path)
        except Exception:
            self.latest_ply_path.write_text(content, encoding="utf-8")
        return self.ply_path, self.latest_ply_path

    def get_numpy_arrays(self) -> Tuple[np.ndarray, np.ndarray]:
        """Returns (N, 3) vertices and (N, 3) normals as float64 NumPy arrays."""
        with self._lock:
            if not self._points:
                return np.empty((0, 3), dtype=np.float64), np.empty((0, 3), dtype=np.float64)
            xyz = np.array([[p.x, p.y, p.z] for p in self._points], dtype=np.float64)
            normals = np.array([[p.nx, p.ny, p.nz] for p in self._points], dtype=np.float64)
            return xyz, normals

    def get_all_points_dicts(self) -> List[dict]:
        with self._lock:
            return [
                {"x": p.x, "y": p.y, "z": p.z, "r": p.r}
                for p in self._points
            ]
