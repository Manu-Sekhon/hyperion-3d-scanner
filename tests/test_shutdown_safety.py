from __future__ import annotations

import sys
import threading
import time
from pathlib import Path
from unittest.mock import MagicMock, patch

from starlette.testclient import TestClient

PROJECT_ROOT = Path(__file__).resolve().parent.parent
if str(PROJECT_ROOT) not in sys.path:
    sys.path.insert(0, str(PROJECT_ROOT))

from hardware.motors import MotorController
from hardware.ui_panel import HyperionUIPanel
from main import ScannerController
from server.app import create_app


class TestMotorReleaseAndDisable:
    """Verifies motor release, disable, and enable behaviors."""

    def test_release_sets_step_low_and_enable_high(self):
        motors = MotorController()
        # Set step and dir to True to simulate active movement
        motors.step_theta_pin.value = True
        motors.step_z_pin.value = True
        motors.dir_theta_pin.value = True
        motors.dir_z_pin.value = True
        motors.enable_pin.value = False  # Active-low enabled

        motors.release()

        assert motors.step_theta_pin.value is False, "STEP theta must be driven LOW"
        assert motors.step_z_pin.value is False, "STEP z must be driven LOW"
        assert motors.dir_theta_pin.value is False, "DIR theta must be driven LOW"
        assert motors.dir_z_pin.value is False, "DIR z must be driven LOW"
        assert motors.enable_pin.value is True, "ENABLE must be driven HIGH (disabled)"

    def test_disable_is_alias_for_release(self):
        motors = MotorController()
        motors.step_theta_pin.value = True
        motors.enable_pin.value = False

        motors.disable()

        assert motors.step_theta_pin.value is False
        assert motors.enable_pin.value is True

    def test_enable_sets_enable_pin_low(self):
        motors = MotorController()
        motors.release()
        assert motors.enable_pin.value is True

        motors.enable()
        assert motors.enable_pin.value is False, "ENABLE must be LOW when enabled"

    def test_cleanup_calls_release_without_closing_enable(self):
        motors = MotorController()
        motors.step_theta_pin.value = True
        motors.enable_pin.value = False

        # Mock close methods to inspect what gets closed
        step_close = MagicMock()
        dir_close = MagicMock()
        enable_close = MagicMock()
        motors.step_theta_pin.close = step_close
        motors.dir_theta_pin.close = dir_close
        motors.enable_pin.close = enable_close

        motors.cleanup()

        assert motors.step_theta_pin.value is False
        assert motors.enable_pin.value is True
        step_close.assert_called_once()
        dir_close.assert_called_once()
        enable_close.assert_not_called()


class TestShutdownWhileScanning:
    """Verifies that triggering shutdown during active scan stops thread, de-energizes steppers, and powers off."""

    def test_oled_shutdown_worker_stops_scan_and_deenergizes_before_poweroff(self):
        controller = ScannerController()
        panel = HyperionUIPanel(orchestrator=controller, autostart=False)

        # Simulate active scan thread
        scan_running = threading.Event()
        scan_terminated = threading.Event()

        def mock_scan_loop():
            scan_running.set()
            while not controller._abort_event.is_set():
                controller.motors.step_theta_pin.value = True
                time.sleep(0.01)
            controller.motors.step_theta_pin.value = False
            scan_terminated.set()

        t = threading.Thread(target=mock_scan_loop, daemon=True)
        controller._scan_thread = t
        controller._set_state("SCANNING")
        t.start()

        assert scan_running.wait(timeout=1.0), "Scan thread failed to start"
        assert controller.state == "SCANNING"

        events: list[str] = []

        # Hook motors.release to record when steppers are de-energized
        orig_release = controller.motors.release

        def tracked_release():
            events.append("motors_release")
            orig_release()

        controller.motors.release = tracked_release

        # Hook subprocess.run to verify poweroff invocation order
        def mock_subprocess_run(cmd, *args, **kwargs):
            events.append(f"run_{cmd[0]}_{cmd[1] if len(cmd) > 1 else ''}")
            res = MagicMock()
            res.returncode = 0
            return res

        with patch("hardware.ui_panel.SAFE_MSG_S", 0.01), \
             patch("subprocess.run", side_effect=mock_subprocess_run):
            # Run shutdown worker synchronously
            panel._shutdown_worker()

        # 1. Scan thread must be dead
        assert not t.is_alive(), "Active scan thread must be joined and terminated"
        assert scan_terminated.is_set(), "Scan thread should have seen abort_event"

        # 2. Stepper pins must be STEP=LOW, ENABLE=HIGH
        assert controller.motors.step_theta_pin.value is False, "STEP must be LOW"
        assert controller.motors.enable_pin.value is True, "ENABLE must be HIGH"

        # 3. Verify sequence: motors_release happens BEFORE poweroff execution
        assert "motors_release" in events, "motors.release must be called"
        poweroff_indices = [i for i, ev in enumerate(events) if "poweroff" in ev]
        assert len(poweroff_indices) > 0, "poweroff command must be called"
        first_poweroff = poweroff_indices[0]
        first_release = events.index("motors_release")
        assert first_release < first_poweroff, "Motor release must occur before poweroff is invoked"

    def test_controller_poweroff_stops_scan_and_releases_before_halt(self):
        controller = ScannerController()

        events: list[str] = []

        def mock_scan():
            while not controller._abort_event.is_set():
                time.sleep(0.01)
            events.append("scan_stopped")

        t = threading.Thread(target=mock_scan, daemon=True)
        controller._scan_thread = t
        controller._set_state("SCANNING")
        t.start()

        orig_release = controller.motors.release

        def tracked_release():
            events.append("motors_release")
            orig_release()

        controller.motors.release = tracked_release

        def mock_subprocess_run(cmd, *args, **kwargs):
            events.append("poweroff_invoked")
            res = MagicMock()
            res.returncode = 0
            return res

        with patch("subprocess.run", side_effect=mock_subprocess_run):
            controller.poweroff()

        assert not t.is_alive()
        assert "scan_stopped" in events
        assert "motors_release" in events
        assert "poweroff_invoked" in events
        assert events.index("scan_stopped") < events.index("poweroff_invoked")
        assert events.index("motors_release") < events.index("poweroff_invoked")
        assert controller.motors.step_theta_pin.value is False
        assert controller.motors.enable_pin.value is True


class TestLifespanAndSafetyHooks:
    """Verifies that ASGI lifespan shutdown and API shutdown de-energize hardware."""

    def test_asgi_lifespan_shutdown_triggers_controller_shutdown(self):
        controller = ScannerController()
        controller.shutdown = MagicMock()

        app = create_app(controller)
        with TestClient(app):
            # Client connects and starts server lifespan
            pass
        # On exit, lifespan shutdown must invoke controller.shutdown()
        controller.shutdown.assert_called_once()

    def test_api_shutdown_endpoint(self):
        controller = ScannerController()
        controller.poweroff = MagicMock()

        app = create_app(controller)
        client = TestClient(app)

        with patch("threading.Thread") as mock_thread:
            r = client.post("/api/shutdown")
            assert r.status_code == 200
            assert r.json()["status"] == "ok"
            mock_thread.assert_called_once()


class TestSystemdServiceHardening:
    """Verifies TimeoutStopSec and capabilities in systemd service units."""

    def test_service_files_contain_timeout_and_capabilities(self):
        for svc_name in ("hyperion.service", "scanner.service"):
            path = PROJECT_ROOT / "deploy" / svc_name
            assert path.exists(), f"{svc_name} must exist"
            content = path.read_text()
            assert "TimeoutStopSec=20" in content, f"{svc_name} must set TimeoutStopSec=20"
            assert "CAP_SYS_BOOT" in content, f"{svc_name} must include CAP_SYS_BOOT"
            assert "KillSignal=SIGTERM" in content, f"{svc_name} must set KillSignal=SIGTERM"
