from __future__ import annotations

import sys
from pathlib import Path

import pytest
from starlette.testclient import TestClient

PROJECT_ROOT = Path(__file__).resolve().parent.parent
if str(PROJECT_ROOT) not in sys.path:
    sys.path.insert(0, str(PROJECT_ROOT))

import config
from server.app import create_app


class MockScannerController:
    def __init__(self):
        self.state = "IDLE"
        self.points = []
        self.raw_samples = []
        self.center_distance_mm = config.CENTER_DISTANCE_MM
        self.z_tilt_slope = 0.0

    def bind_event_loop(self, loop, broadcast):
        pass

    def get_status_dict(self):
        return {"state": self.state}

    def stop_scan(self):
        self.state = "STOPPED"


@pytest.fixture
def client(tmp_path, monkeypatch):
    monkeypatch.setattr(config, "SCAN_OUTPUT_DIR", tmp_path / "scans")
    (tmp_path / "scans").mkdir(parents=True, exist_ok=True)
    monkeypatch.setattr(config, "API_TOKEN", "")
    monkeypatch.setattr(config, "API_PIN", "")

    controller = MockScannerController()
    app = create_app(controller)
    return TestClient(app)


def test_path_traversal_blocked_in_delete(client):
    """Verifies that directory traversal payloads in DELETE /api/scans/{name} are rejected."""
    bad_payloads = [
        "../etc/passwd",
        "..\\windows\\win.ini",
        "../../shadow",
        "sub/dir",
        "/etc/passwd",
        "valid..name",
    ]

    for payload in bad_payloads:
        resp = client.delete(f"/api/scans/{payload}")
        assert resp.status_code in (400, 404), f"Payload {payload} was not blocked, got {resp.status_code}"
        if resp.status_code == 400:
            assert "Invalid scan filename" in resp.json()["detail"]


def test_valid_scan_deletion(client, monkeypatch):
    """Verifies that legitimate scan files are safely deleted."""
    scans_dir = config.SCAN_OUTPUT_DIR
    scan_name = "test_object_scan"

    # Create dummy files
    (scans_dir / f"{scan_name}.xyz").write_text("0 0 0")
    (scans_dir / f"{scan_name}.ply").write_text("ply")
    (scans_dir / f"{scan_name}.stl").write_bytes(b"\x00" * 84)

    resp = client.delete(f"/api/scans/{scan_name}")
    assert resp.status_code == 200
    data = resp.json()
    assert data["deleted"] == 3
    assert data["scan"] == scan_name
    assert not (scans_dir / f"{scan_name}.xyz").exists()


def test_time_validation_bounds(client):
    """Verifies that pre-2026 or distant-future timestamps are rejected with HTTP 400."""
    # Stale/RTC-less boot timestamp (e.g., year 1970 or 2020)
    resp = client.post("/api/time", json={"epoch_ms": 1000.0, "force": True})
    assert resp.status_code == 400
    assert "Timestamp out of sane range" in resp.json()["detail"]

    # Year 2024
    resp = client.post("/api/time", json={"epoch_ms": 1704067200000.0, "force": True})
    assert resp.status_code == 400

    # Distant future (Year 2099)
    resp = client.post("/api/time", json={"epoch_ms": 4070908800000.0, "force": True})
    assert resp.status_code == 400


def test_auth_token_middleware_enforcement(monkeypatch, tmp_path):
    """Verifies that mutating routes reject unauthorized requests when API_TOKEN is configured."""
    monkeypatch.setattr(config, "SCAN_OUTPUT_DIR", tmp_path / "scans")
    (tmp_path / "scans").mkdir(parents=True, exist_ok=True)
    monkeypatch.setattr(config, "API_TOKEN", "hyperion_secret_token_123")

    controller = MockScannerController()
    app = create_app(controller)
    client = TestClient(app)

    # Attempt to call mutating endpoint without token
    resp = client.post("/api/stop")
    assert resp.status_code == 401
    assert "Authentication required" in resp.json()["detail"]

    # Attempt to call with invalid token
    resp = client.post("/api/stop", headers={"X-API-Token": "wrong_token"})
    assert resp.status_code == 401

    # Call with correct token
    resp = client.post("/api/stop", headers={"X-API-Token": "hyperion_secret_token_123"})
    assert resp.status_code == 200
    assert resp.json()["status"] == "ok"
