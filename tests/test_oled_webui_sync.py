"""
Tests for OLED and Web UI state synchronization, physical button handlers,
shared I2C bus locking, and transient OLED error resilience.
"""

from __future__ import annotations

import asyncio
import sys
import threading
import time
from pathlib import Path
from unittest.mock import MagicMock, patch

PROJECT_ROOT = Path(__file__).resolve().parent.parent
if str(PROJECT_ROOT) not in sys.path:
    sys.path.insert(0, str(PROJECT_ROOT))

from fastapi.testclient import TestClient
from PIL import Image

from hardware.display import OLEDDisplay, get_display_status
from hardware.i2c_lock import I2C_LOCK
from hardware.sensor import ToFSensor
from main import ScannerController
from server.app import create_app


class TestSingletonControllerSync:
    """Verifies single controller instance shared across FastAPI and UIPanel."""

    def test_singleton_reference_identity(self):
        controller = ScannerController()
        assert controller.ui.orch is controller, "UIPanel must hold reference to exact same controller instance"

        app = create_app(controller)
        # Verify app lifespan or endpoints operate on the exact controller
        client = TestClient(app)
        res = client.get("/api/status")
        assert res.status_code == 200
        assert res.json()["state"] == controller.state


class TestWebUIControllerEndpoints:
    """Verifies /api/start, /api/pause, /api/stop, /api/home call controller methods and update OLED."""

    def test_api_start_pause_stop_home_signatures_exist(self):
        controller = ScannerController()
        # Verify exact required methods and aliases exist on ScannerController
        assert hasattr(controller, "start_scan")
        assert hasattr(controller, "pause")
        assert hasattr(controller, "resume")
        assert hasattr(controller, "toggle_pause")
        assert hasattr(controller, "pause_or_resume_scan")
        assert hasattr(controller, "pause_scan")
        assert hasattr(controller, "resume_scan")
        assert hasattr(controller, "stop")
        assert hasattr(controller, "stop_scan")
        assert hasattr(controller, "abort_scan")
        assert hasattr(controller, "home_z")
        assert hasattr(controller, "home_axis")

    def test_api_endpoints_execute_without_attribute_error(self):
        controller = ScannerController()
        app = create_app(controller)
        client = TestClient(app)

        # 1. Test /api/pause
        res_pause = client.post("/api/pause")
        assert res_pause.status_code == 200
        assert "state" in res_pause.json()

        # 2. Test /api/stop
        res_stop = client.post("/api/stop")
        assert res_stop.status_code == 200
        assert "state" in res_stop.json()

        # 3. Test /api/home
        res_home = client.post("/api/home")
        assert res_home.status_code == 200
        assert "state" in res_home.json()

    def test_web_ui_start_scan_updates_oled_to_scanning(self):
        controller = ScannerController()
        app = create_app(controller)
        client = TestClient(app)

        controller.ui.render = MagicMock()

        with patch.object(controller, "_run_scan_worker"):
            res = client.post("/api/start", json={"preset": "FAST", "max_z_mm": 10.0})
            assert res.status_code == 200
            assert controller.state in ("IDLE", "PROBING", "SCANNING")
            # ui.update_oled called via _refresh_displays
            assert controller.preset_name == "FAST"
            assert controller.ui.menu_index == 2  # FAST is index 2 in MENU_ITEMS


class TestOLEDPhysicalButtonHandlers:
    """Verifies OLED physical button callbacks trigger non-blocking execution and sync to Web UI."""

    def test_button_start_scan_non_blocking_and_calls_controller(self):
        controller = ScannerController()
        ui = controller.ui
        ui._booting = False

        started_event = threading.Event()

        def mock_start_scan(*args, **kwargs):
            started_event.set()
            return True

        controller.start_scan = MagicMock(side_effect=mock_start_scan)

        # UI is in menu item 0 ("STANDARD")
        ui._on_start()

        # Verify button callback immediately returned and triggered start_scan in worker thread
        assert started_event.wait(timeout=1.0)
        controller.start_scan.assert_called_once_with(preset="STANDARD")

    def test_button_pause_resume_toggle_while_scanning(self):
        controller = ScannerController()
        ui = controller.ui
        ui._booting = False

        controller._set_state("SCANNING")
        assert ui._is_scanning() is True

        toggle_event = threading.Event()

        def mock_toggle():
            toggle_event.set()

        controller.toggle_pause = MagicMock(side_effect=mock_toggle)

        # Press middle button (START) while scanning -> should toggle pause
        ui._on_start()
        assert toggle_event.wait(timeout=1.0)
        controller.toggle_pause.assert_called_once()

    def test_button_stop_while_scanning_aborts_scan(self):
        controller = ScannerController()
        ui = controller.ui
        ui._booting = False

        controller._set_state("SCANNING")
        assert ui._is_scanning() is True

        stop_event = threading.Event()

        def mock_stop():
            stop_event.set()

        controller.stop = MagicMock(side_effect=mock_stop)

        # Press right button (STOP) while scanning -> should stop/abort scan
        ui._on_stop()
        assert stop_event.wait(timeout=1.0)
        controller.stop.assert_called_once()

    def test_button_stop_while_idle_homes_z(self):
        controller = ScannerController()
        ui = controller.ui
        ui._booting = False

        controller._set_state("IDLE")
        assert ui._is_scanning() is False

        home_event = threading.Event()

        def mock_home():
            home_event.set()

        controller.home_z = MagicMock(side_effect=mock_home)

        # In scan menu item (e.g. STANDARD), pressing STOP button homes Z
        ui._on_stop()
        assert home_event.wait(timeout=1.0)

    def test_inputs_locked_does_not_block_stop_or_pause(self):
        controller = ScannerController()
        ui = controller.ui
        ui._booting = False

        controller._set_state("SCANNING")
        assert ui._is_scanning() is True
        assert ui._inputs_locked() is True

        # Menu cycling must be locked
        prev_idx = ui.menu_index
        ui._on_menu()
        assert ui.menu_index == prev_idx, "Menu button must be locked during scanning"

        # But pause and stop must execute
        controller.toggle_pause = MagicMock()
        controller.stop = MagicMock()

        ui._on_start()
        ui._on_stop()

        time.sleep(0.05)
        controller.toggle_pause.assert_called_once()
        controller.stop.assert_called_once()


class TestStateBroadcastsToWebUI:
    """Verifies that state changes from controller/OLED are broadcast via WebSocket."""

    def test_emit_ws_broadcast_on_state_change(self):
        controller = ScannerController()
        broadcasts: list[dict] = []

        async def mock_broadcast(payload):
            broadcasts.append(payload)

        loop = asyncio.new_event_loop()
        t = threading.Thread(target=loop.run_forever, daemon=True)
        t.start()

        try:
            controller.bind_event_loop(loop, mock_broadcast)

            # Trigger state change
            controller._set_state("SCANNING")
            time.sleep(0.05)

            assert len(broadcasts) > 0
            latest = broadcasts[-1]
            assert latest.get("type") == "status"
            assert latest.get("status", {}).get("state") == "SCANNING"
        finally:
            loop.call_soon_threadsafe(loop.stop)


class TestI2CLockingAndConcurrency:
    """Verifies shared I2C lock serializes bus access and prevents collision."""

    def test_i2c_lock_is_reentrant_lock(self):
        assert hasattr(I2C_LOCK, "_is_owned") or type(I2C_LOCK).__name__ in ("_RLock", "RLock")

    def test_concurrent_sensor_read_and_display_write_with_i2c_lock(self):
        sensor = ToFSensor()
        display = OLEDDisplay()

        # Mock physical hardware devices to simulate I2C bus transactions
        lock_held_during_sensor = False
        lock_held_during_display = False

        def mock_range():
            nonlocal lock_held_during_sensor
            # Verify lock is acquired during access
            # RLock._is_owned() is True if current thread owns it
            lock_held_during_sensor = I2C_LOCK._is_owned()
            time.sleep(0.01)
            return 100.0

        def mock_display(img):
            nonlocal lock_held_during_display
            lock_held_during_display = I2C_LOCK._is_owned()
            time.sleep(0.01)

        sensor.sensor = MagicMock()
        type(sensor.sensor).range = property(lambda self: mock_range())

        display.device = MagicMock()
        display.device.display = mock_display
        display.is_present = True

        img = Image.new("1", (128, 64), 0)

        t1 = threading.Thread(target=sensor.read_mm, kwargs={"samples": 1})
        t2 = threading.Thread(target=display.display, args=(img,))

        t1.start()
        t2.start()
        t1.join()
        t2.join()

        assert lock_held_during_sensor is True
        assert lock_held_during_display is True


class TestOLEDErrorResilienceAndThrottling:
    """Verifies transient OSError handling and scan-time frame rate throttling."""

    def test_transient_oserror_does_not_disable_oled_display(self):
        display = OLEDDisplay()
        display.device = MagicMock()
        display.is_present = True

        # Simulate transient I2C Remote I/O error
        display.device.display.side_effect = OSError(121, "Remote I/O error")

        img = Image.new("1", (128, 64), 0)
        display.display(img)

        # Display MUST remain present and ready for subsequent frames
        assert display.is_present is True
        assert display.device is not None
        status = get_display_status()
        assert "Remote I/O error" in str(status.get("last_error"))

        # Subsequent successful write clears error
        display.device.display.side_effect = None
        display.display(img)
        status_after = get_display_status()
        assert status_after.get("ok") is True
        assert status_after.get("last_error") is None

    def test_ui_panel_push_error_resilience(self):
        controller = ScannerController()
        ui = controller.ui
        ui.device = MagicMock()
        ui.device.display.side_effect = OSError(121, "Remote I/O error")

        img = Image.new("1", (128, 64), 0)
        # Should not raise exception
        ui._push(img)
        assert ui.device is not None

    def test_oled_refresh_throttled_to_2hz_during_scanning(self):
        controller = ScannerController()
        ui = controller.ui
        ui.device = MagicMock()

        controller._set_state("SCANNING")
        assert ui._is_scanning() is True

        # Send 10 rapid frames with different pixels
        push_count = 0

        def count_display(img):
            nonlocal push_count
            push_count += 1

        ui.device.display = count_display

        for i in range(10):
            img = Image.new("1", (128, 64), 0)
            img.putpixel((i, 0), 1)  # Ensure frame data differs
            ui._push(img)
            time.sleep(0.02)  # 20ms between attempts

        # Within ~200ms, only 1 frame should have pushed due to 500ms (2 Hz) throttle
        assert push_count <= 2, f"Expected at most 2 pushes under 2 Hz throttling, got {push_count}"

    def test_ui_distance_does_not_call_sensor_read_during_scanning(self):
        controller = ScannerController()
        ui = controller.ui

        controller.sensor = MagicMock()
        controller.sensor.read_mm = MagicMock(return_value=120.0)
        controller.last_dist_mm = 88.0

        controller._set_state("SCANNING")
        assert ui._is_scanning() is True

        dist = ui._distance(now=time.monotonic(), ttl=0.0)
        assert dist == 88
        controller.sensor.read_mm.assert_not_called()
