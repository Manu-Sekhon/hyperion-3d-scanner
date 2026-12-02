"""
Unit and integration tests for Binary WebSocket Point Cloud Streaming,
Framing Protocol, Late Joiner Replay, and JSON Fallback.
"""

from __future__ import annotations

import struct
import sys
from pathlib import Path

import numpy as np
import pytest
from starlette.testclient import TestClient

PROJECT_ROOT = Path(__file__).resolve().parent.parent
if str(PROJECT_ROOT) not in sys.path:
    sys.path.insert(0, str(PROJECT_ROOT))

import config
from server.app import ConnectionManager, create_app


class MockScannerController:
    """Mock scanner controller for testing WebSocket streaming."""

    def __init__(self, initial_points=None) -> None:
        self.state: str = "IDLE"
        self.points = list(initial_points) if initial_points is not None else []
        self.raw_samples = []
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
            "max_z_mm": 50.0,
            "progress_pct": 0.0,
            "points_count": len(self.points),
        }

    def bind_event_loop(self, loop, broadcast_coro, broadcast_points_coro=None):
        self._loop = loop
        self._ws_broadcast = broadcast_coro
        self._ws_broadcast_points = broadcast_points_coro

    def recenter(self, center_mm, z_tilt_slope=None):
        self.center_distance_mm = center_mm
        if z_tilt_slope is not None:
            self.z_tilt_slope = z_tilt_slope
        return self.points


# ==============================================================================
# 1. Binary Framing Protocol Unit Tests
# ==============================================================================
class TestBinaryFramingProtocol:
    def test_pack_points_binary_structure(self):
        pts = [[10.5, 20.25, 30.125], [-5.0, 15.0, 45.5]]
        frame = config.pack_points_binary(pts, flags=config.WS_FLAG_LIVE)

        assert len(frame) == 8 + 2 * 12
        msg_type, flags, reserved, count = struct.unpack(config.WS_BINARY_HEADER_FORMAT, frame[:8])
        assert msg_type == config.WS_MSG_TYPE_POINTS
        assert flags == config.WS_FLAG_LIVE
        assert reserved == 0
        assert count == 2

        # Verify payload as float32
        coords = np.frombuffer(frame[8:], dtype="<f4")
        assert len(coords) == 6
        np.testing.assert_allclose(coords, [10.5, 20.25, 30.125, -5.0, 15.0, 45.5], atol=1e-4)

    def test_pack_points_replay_flag(self):
        pts = [[1.0, 2.0, 3.0]]
        frame = config.pack_points_binary(pts, flags=config.WS_FLAG_REPLAY)
        _, flags, _, count = struct.unpack(config.WS_BINARY_HEADER_FORMAT, frame[:8])
        assert flags == config.WS_FLAG_REPLAY
        assert count == 1

    def test_pack_empty_points(self):
        frame = config.pack_points_binary([])
        assert len(frame) == 8
        msg_type, flags, reserved, count = struct.unpack(config.WS_BINARY_HEADER_FORMAT, frame[:8])
        assert msg_type == config.WS_MSG_TYPE_POINTS
        assert count == 0

    def test_pack_numpy_2d_and_1d_array(self):
        arr_2d = np.array([[1.0, 2.0, 3.0], [4.0, 5.0, 6.0]], dtype=np.float32)
        frame_2d = config.pack_points_binary(arr_2d)
        assert len(frame_2d) == 8 + 2 * 12

        arr_1d = np.array([1.0, 2.0, 3.0, 4.0, 5.0, 6.0], dtype=np.float32)
        frame_1d = config.pack_points_binary(arr_1d)
        assert len(frame_1d) == 8 + 2 * 12

    def test_pack_invalid_shapes(self):
        # 1D array not multiple of 3
        with pytest.raises(ValueError, match="multiple of 3"):
            config.pack_points_binary(np.array([1.0, 2.0], dtype=np.float32))

        # 2D array not (N, 3)
        with pytest.raises(ValueError, match="shape"):
            config.pack_points_binary(np.array([[1.0, 2.0]], dtype=np.float32))


# ==============================================================================
# 2. WebSocket Real-Time Binary Streaming Tests
# ==============================================================================
class TestWebSocketStreaming:
    def test_live_binary_stream(self):
        ctrl = MockScannerController()
        app = create_app(ctrl)

        with TestClient(app) as client:
            with client.websocket_connect("/ws") as ws:
                # 1. Initial status message is JSON text
                status_msg = ws.receive_json()
                assert status_msg["type"] == "status"
                assert status_msg["data"]["state"] == "IDLE"

                # 2. Broadcast a ring of 10 points
                ring_pts = [[float(i), float(i * 2), 5.0] for i in range(10)]
                import asyncio
                loop = asyncio.new_event_loop()
                asyncio.set_event_loop(loop)
                # Broadcast via controller's bound points broadcaster
                bin_b, json_b = loop.run_until_complete(
                    ctrl._ws_broadcast_points(ring_pts, flags=config.WS_FLAG_LIVE, tof_mm=160.0)
                )
                loop.close()

                assert bin_b == 8 + 10 * 12
                assert json_b > bin_b

                # 3. Client receives binary bytes frame
                data = ws.receive_bytes()
                assert len(data) == 8 + 10 * 12
                msg_type, flags, _, count = struct.unpack(config.WS_BINARY_HEADER_FORMAT, data[:8])
                assert msg_type == config.WS_MSG_TYPE_POINTS
                assert flags == config.WS_FLAG_LIVE
                assert count == 10

                coords = np.frombuffer(data[8:], dtype="<f4")
                np.testing.assert_allclose(coords[0:3], [0.0, 0.0, 5.0], atol=1e-4)
                np.testing.assert_allclose(coords[27:30], [9.0, 18.0, 5.0], atol=1e-4)

    def test_debug_json_fallback_parameter(self):
        ctrl = MockScannerController()
        app = create_app(ctrl)

        with TestClient(app) as client:
            with client.websocket_connect("/ws?format=json") as ws:
                # 1. Initial status message
                status_msg = ws.receive_json()
                assert status_msg["type"] == "status"

                # 2. Broadcast ring
                ring_pts = [[1.5, 2.5, 3.5], [4.5, 5.5, 6.5]]
                import asyncio
                loop = asyncio.new_event_loop()
                asyncio.set_event_loop(loop)
                loop.run_until_complete(
                    ctrl._ws_broadcast_points(ring_pts, flags=config.WS_FLAG_LIVE, tof_mm=150.0)
                )
                loop.close()

                # 3. Client receives JSON frame, NOT binary
                msg = ws.receive_json()
                assert msg["type"] == "points"
                assert len(msg["points"]) == 2
                assert msg["points"][0] == [1.5, 2.5, 3.5]
                assert msg["tof_mm"] == 150.0

    def test_late_joiner_replay_binary(self):
        # Pre-populate controller with 25 points
        existing = [[float(i), float(i), float(i)] for i in range(25)]
        ctrl = MockScannerController(initial_points=existing)
        app = create_app(ctrl)

        with TestClient(app) as client:
            with client.websocket_connect("/ws") as ws:
                # 1. Status
                status_msg = ws.receive_json()
                assert status_msg["type"] == "status"

                # 2. Replay frame with WS_FLAG_REPLAY
                replay_frame = ws.receive_bytes()
                assert len(replay_frame) == 8 + 25 * 12
                msg_type, flags, _, count = struct.unpack(config.WS_BINARY_HEADER_FORMAT, replay_frame[:8])
                assert msg_type == config.WS_MSG_TYPE_POINTS
                assert flags == config.WS_FLAG_REPLAY
                assert count == 25

                # 3. Sync complete message
                sync_msg = ws.receive_json()
                assert sync_msg["type"] == "sync_complete"
                assert sync_msg["total"] == 25

    def test_late_joiner_replay_json_fallback(self):
        existing = [[1.0, 2.0, 3.0], [4.0, 5.0, 6.0]]
        ctrl = MockScannerController(initial_points=existing)
        app = create_app(ctrl)

        with TestClient(app) as client:
            with client.websocket_connect("/ws?format=json") as ws:
                status_msg = ws.receive_json()
                assert status_msg["type"] == "status"

                # Replay JSON message
                replay_msg = ws.receive_json()
                assert replay_msg["type"] == "points"
                assert replay_msg["replay"] is True
                assert len(replay_msg["points"]) == 2

                # Sync complete JSON message
                sync_msg = ws.receive_json()
                assert sync_msg["type"] == "sync_complete"
                assert sync_msg["total"] == 2

    def test_batch_chunking_over_5000_points(self):
        # Generate 12,000 points
        total_pts = 12000
        existing = [[float(i), 0.0, 0.0] for i in range(total_pts)]
        ctrl = MockScannerController(initial_points=existing)
        app = create_app(ctrl)

        with TestClient(app) as client:
            with client.websocket_connect("/ws") as ws:
                ws.receive_json()  # Status

                # Should receive 3 chunks: 5000, 5000, 2000
                chunk1 = ws.receive_bytes()
                _, flags1, _, count1 = struct.unpack(config.WS_BINARY_HEADER_FORMAT, chunk1[:8])
                assert flags1 == config.WS_FLAG_REPLAY
                assert count1 == 5000

                chunk2 = ws.receive_bytes()
                _, flags2, _, count2 = struct.unpack(config.WS_BINARY_HEADER_FORMAT, chunk2[:8])
                assert count2 == 5000

                chunk3 = ws.receive_bytes()
                _, flags3, _, count3 = struct.unpack(config.WS_BINARY_HEADER_FORMAT, chunk3[:8])
                assert count3 == 2000

                sync_msg = ws.receive_json()
                assert sync_msg["type"] == "sync_complete"
                assert sync_msg["total"] == 12000


# ==============================================================================
# 3. Connection Manager Robustness Tests
# ==============================================================================
class TestConnectionManagerRobustness:
    def test_slow_or_failing_client_dropped(self):
        mgr = ConnectionManager(send_timeout=0.05)

        class MockSlowWebSocket:
            def __init__(self):
                self.client = type("Client", (), {"host": "127.0.0.1", "port": 12345})()

            async def accept(self):
                pass

            async def send_bytes(self, _):
                import asyncio
                await asyncio.sleep(0.5)  # Exceeds 0.05s timeout

            async def send_json(self, _):
                import asyncio
                await asyncio.sleep(0.5)

        class MockFastWebSocket:
            def __init__(self):
                self.client = type("Client", (), {"host": "127.0.0.1", "port": 54321})()
                self.received_frames = []

            async def accept(self):
                pass

            async def send_bytes(self, frame):
                self.received_frames.append(frame)

            async def send_json(self, payload):
                self.received_frames.append(payload)

        import asyncio
        loop = asyncio.new_event_loop()
        asyncio.set_event_loop(loop)

        slow_ws = MockSlowWebSocket()
        fast_ws = MockFastWebSocket()

        # Connect both
        slow_conn = loop.run_until_complete(mgr.connect(slow_ws))
        fast_conn = loop.run_until_complete(mgr.connect(fast_ws))

        assert len(mgr.active_clients) == 2

        # Broadcast points: slow client should time out and be dropped; fast client succeeds
        pts = [[1.0, 2.0, 3.0]]
        loop.run_until_complete(mgr.broadcast_points(pts))

        assert slow_conn not in mgr.active_clients
        assert fast_conn in mgr.active_clients
        assert len(fast_ws.received_frames) == 1

        loop.close()


# ==============================================================================
# 4. Synthetic Cylinder Streaming Benchmark Integration
# ==============================================================================
def test_synthetic_cylinder_streaming_benchmark():
    from scripts.benchmark_stream import run_benchmark

    res = run_benchmark(total_points=10_000, points_per_ring=100)
    assert res["total_points"] == 10_000
    assert res["points_per_sec"] > 10_000
    assert res["bandwidth_saved_pct"] > 40.0

