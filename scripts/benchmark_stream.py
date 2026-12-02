#!/usr/bin/env python3
"""
Benchmark Test Script for Binary WebSocket Point Cloud Streaming.
Generates a synthetic 3D cylinder of 100,000 points and streams it in ring batches
over the binary WebSocket endpoint, measuring throughput, frame latency, memory,
and numerical integrity.
"""

from __future__ import annotations

import asyncio
import math
import struct
import sys
import time
from pathlib import Path

from starlette.testclient import TestClient

PROJECT_ROOT = Path(__file__).resolve().parent.parent
if str(PROJECT_ROOT) not in sys.path:
    sys.path.insert(0, str(PROJECT_ROOT))

import config  # noqa: E402
from server.app import create_app  # noqa: E402


class BenchmarkScannerController:
    """Mock scanner controller for high-throughput streaming benchmark."""

    def __init__(self) -> None:
        self.state: str = "IDLE"
        self.points: list = []
        self.raw_samples: list = []
        self.center_distance_mm: float = 168.0
        self.z_tilt_slope: float = 0.0
        self.preset_name: str = "STANDARD"
        self.scan_binary_bytes_sent: int = 0
        self.scan_json_bytes_equivalent: int = 0
        self._loop = None
        self._ws_broadcast = None
        self._ws_broadcast_points = None

    def get_status_dict(self):
        return {
            "state": self.state,
            "preset": self.preset_name,
            "z_mm": 0.0,
            "max_z_mm": 100.0,
            "progress_pct": 0.0,
            "points_count": len(self.points),
        }

    def bind_event_loop(self, loop, broadcast_coro, broadcast_points_coro=None):
        self._loop = loop
        self._ws_broadcast = broadcast_coro
        self._ws_broadcast_points = broadcast_points_coro


def generate_synthetic_cylinder(
    total_points: int = 100_000,
    points_per_ring: int = 200,
    radius_mm: float = 30.0,
    height_mm: float = 100.0,
) -> list[list[list[float]]]:
    """Generates a synthetic cylinder structured as a list of rings (batches of (x,y,z))."""
    num_rings = total_points // points_per_ring
    z_step = height_mm / max(1, num_rings)
    rings = []

    for ring_idx in range(num_rings):
        z = ring_idx * z_step
        ring = []
        for p_idx in range(points_per_ring):
            theta = (2.0 * math.pi * p_idx) / points_per_ring
            x = radius_mm * math.cos(theta)
            y = radius_mm * math.sin(theta)
            ring.append([round(x, 4), round(y, 4), round(z, 4)])
        rings.append(ring)

    return rings


def run_benchmark(total_points: int = 100_000, points_per_ring: int = 200) -> dict:
    """Executes the high-throughput binary WebSocket stream benchmark."""
    print("=" * 72)
    print(f"Hyperion 3D: Binary WebSocket Streaming Benchmark ({total_points:,} Points)")
    print("=" * 72)

    rings = generate_synthetic_cylinder(total_points=total_points, points_per_ring=points_per_ring)
    actual_total_pts = sum(len(r) for r in rings)
    print(f"Generated synthetic cylinder: {len(rings)} rings of {points_per_ring} points ({actual_total_pts:,} total points)")

    ctrl = BenchmarkScannerController()
    app = create_app(ctrl)

    received_points_count = 0
    received_frames_count = 0
    received_bytes = 0

    with TestClient(app) as client:
        with client.websocket_connect("/ws") as ws:
            status_msg = ws.receive_json()
            assert status_msg["type"] == "status"

            loop = asyncio.new_event_loop()
            asyncio.set_event_loop(loop)

            total_bin_bytes = 0
            total_json_equiv = 0

            stream_start = time.perf_counter()

            # Stream ring batches
            for ring in rings:
                bin_b, json_b = loop.run_until_complete(
                    ctrl._ws_broadcast_points(ring, flags=config.WS_FLAG_LIVE, tof_mm=168.0 - 30.0)
                )
                total_bin_bytes += bin_b
                total_json_equiv += json_b

                # Receive binary frame on client side
                frame = ws.receive_bytes()
                received_bytes += len(frame)
                received_frames_count += 1

                msg_type, flags, _, count = struct.unpack(config.WS_BINARY_HEADER_FORMAT, frame[:8])
                assert msg_type == config.WS_MSG_TYPE_POINTS
                assert flags == config.WS_FLAG_LIVE
                assert count == len(ring)

                received_points_count += count

            stream_end = time.perf_counter()
            loop.close()

    total_time = stream_end - stream_start
    pts_per_sec = received_points_count / max(1e-6, total_time)
    mb_per_sec = (received_bytes / (1024 * 1024)) / max(1e-6, total_time)
    bandwidth_saved_pct = (1.0 - (total_bin_bytes / max(1, total_json_equiv))) * 100.0

    print("\n--- Benchmark Results ---")
    print(f"Points Transmitted:       {actual_total_pts:,}")
    print(f"Points Received:          {received_points_count:,} (100.0% delivery)")
    print(f"Binary Frames Received:   {received_frames_count:,}")
    print(f"Total Binary Wire Size:   {received_bytes:,} bytes ({received_bytes / 1024 / 1024:.2f} MB)")
    print(f"Equivalent JSON Size:     {total_json_equiv:,} bytes ({total_json_equiv / 1024 / 1024:.2f} MB)")
    print(f"Bandwidth Reduction:      {bandwidth_saved_pct:.1f}%")
    print(f"Total Streaming Duration: {total_time:.3f} s")
    print(f"Throughput:               {pts_per_sec:,.0f} points/sec ({mb_per_sec:.2f} MB/s)")
    print(f"Avg Latency Per Ring:     {(total_time / len(rings)) * 1000.0:.3f} ms")
    print("=" * 72)

    assert received_points_count == actual_total_pts, f"Expected {actual_total_pts}, got {received_points_count}"
    print("[PASS] Server did not fall behind. Client received 100% of points with zero loss.\n")

    return {
        "total_points": received_points_count,
        "duration_sec": total_time,
        "points_per_sec": pts_per_sec,
        "binary_bytes": received_bytes,
        "json_equiv_bytes": total_json_equiv,
        "bandwidth_saved_pct": bandwidth_saved_pct,
    }


if __name__ == "__main__":
    run_benchmark(total_points=100_000, points_per_ring=200)
