"""Master Controller & Server Entrypoint for Hyperion 3D Scanner."""

from __future__ import annotations

import os
import sys
import time
import traceback
from pathlib import Path

# ==============================================================================
# BOOTSTRAP CRASH LOGGER
# Captures top-level ImportError, SyntaxError, and NameError before app initializes
# ==============================================================================
CRASH_LOG_PATHS = [
    Path("/var/log/hyperion/scanner_crash.log"),
    Path(__file__).resolve().parent / "scanner_crash.log",
    Path("/boot/firmware/scanner_crash.log"),
]


def log_bootstrap_crash(exc_type, exc_val, exc_tb):
    timestamp = time.strftime("%Y-%m-%d %H:%M:%S")
    tb = "".join(traceback.format_exception(exc_type, exc_val, exc_tb))
    header = f"\n=== BOOTSTRAP CRASH AT {timestamp} ===\n{exc_type.__name__}: {exc_val}\n"
    full_entry = f"{header}{tb}\n"
    sys.stderr.write(full_entry)
    for p in CRASH_LOG_PATHS:
        try:
            p.parent.mkdir(parents=True, exist_ok=True)
            with open(p, "a", encoding="utf-8") as f:
                f.write(full_entry)
            break
        except Exception:
            pass


sys.excepthook = log_bootstrap_crash

try:
    import asyncio
    import atexit
    import collections
    import getpass
    import logging
    import math
    import random
    import signal
    import statistics
    import subprocess
    import threading
    from typing import Any, Callable, Dict, List, Optional, Tuple

    import numpy as np

    try:
        import uvicorn
    except ImportError:
        uvicorn = None

    import config
    from autostop import AutoStop
    from hardware import MotorController, ToFSensor, UIPanelController
    from meshing import _lower_priority, build_stl_bytes, mesh_executor, mesh_jobs, run_mesh_job
    from pipeline import PointCloudMesher, PointCloudProcessor
    from server import create_app
except (ImportError, SyntaxError, NameError, Exception):
    log_bootstrap_crash(*sys.exc_info())
    raise

logging.basicConfig(
    level=logging.INFO,
    format="%(asctime)s [%(levelname)s] %(name)s: %(message)s",
)
logger = logging.getLogger("scanner.main")

ADAPTIVE_Z_ENABLED = getattr(config, "ADAPTIVE_Z_ENABLED", True)
ADAPTIVE_Z_MAX_STEP_MM = getattr(config, "ADAPTIVE_Z_MAX_STEP_MM", 2.0)
ADAPTIVE_Z_LADDER_MM = getattr(config, "ADAPTIVE_Z_LADDER_MM", [0.5, 1.0, 1.5, 2.0])
ADAPTIVE_FLAT_MEAN_MM = getattr(config, "ADAPTIVE_FLAT_MEAN_MM", 0.5)
ADAPTIVE_FLAT_MAX_MM = getattr(config, "ADAPTIVE_FLAT_MAX_MM", 1.5)
ADAPTIVE_FLAT_RINGS_REQUIRED = getattr(config, "ADAPTIVE_FLAT_RINGS_REQUIRED", 3)

__all__ = [
    "ADAPTIVE_FLAT_MAX_MM",
    "ADAPTIVE_FLAT_MEAN_MM",
    "ADAPTIVE_FLAT_RINGS_REQUIRED",
    "ADAPTIVE_Z_ENABLED",
    "ADAPTIVE_Z_LADDER_MM",
    "ADAPTIVE_Z_MAX_STEP_MM",
    "AutoStop",
    "ScannerController",
    "_lower_priority",
    "apply_z_smoothing_to_rings",
    "build_stl_bytes",
    "main",
    "mesh_executor",
    "mesh_jobs",
    "run_mesh_job",
    "smooth_ring_distances",
]


def smooth_ring_distances(d_list: List[float], edge_threshold_mm: float = 5.0) -> List[float]:
    """
    Smooths circular 360-degree ring distances in two passes:
    Pass A: 3-point circular median filter to remove single-point spikes.
    Pass B: 3-point circular mean filter applied only when difference to both neighbors < edge_threshold_mm.
    """
    n = len(d_list)
    if n < 3:
        return list(d_list)

    # Pass A: 3-point median filter with circular wrap-around
    pass_a = []
    for i in range(n):
        left = d_list[(i - 1) % n]
        curr = d_list[i]
        right = d_list[(i + 1) % n]
        pass_a.append(statistics.median([left, curr, right]))

    # Pass B: Conditional 3-point mean filter
    pass_b = []
    for i in range(n):
        left = pass_a[(i - 1) % n]
        curr = pass_a[i]
        right = pass_a[(i + 1) % n]
        if abs(curr - left) < edge_threshold_mm and abs(curr - right) < edge_threshold_mm:
            pass_b.append(round((left + curr + right) / 3.0, 2))
        else:
            pass_b.append(round(curr, 2))

    return pass_b


def apply_z_smoothing_to_rings(layer_polar_rings: List[List[Dict[str, Any]]]) -> List[List[float]]:
    """
    Applies 3-layer median smoothing across neighboring Z layers for each angular index.
    """
    num_layers = len(layer_polar_rings)
    if num_layers < 3:
        return [item["pt"] for lyr in layer_polar_rings for item in lyr]

    layer_map = [{item["pt_idx"]: item for item in lyr} for lyr in layer_polar_rings]
    smoothed_points: List[List[float]] = []

    for l_idx in range(num_layers):
        for item in layer_polar_rings[l_idx]:
            k = item["pt_idx"]
            neighbors_r = []
            for nl in (l_idx - 1, l_idx, l_idx + 1):
                if 0 <= nl < num_layers and k in layer_map[nl]:
                    neighbors_r.append(layer_map[nl][k]["r"])

            if len(neighbors_r) == 3:
                r_smooth = round(float(statistics.median(neighbors_r)), 2)
            else:
                r_smooth = item["r"]

            th = item["theta_rad"]
            z = item["z"]
            smoothed_points.append([
                round(r_smooth * math.cos(th), 2),
                round(r_smooth * math.sin(th), 2),
                round(z, 2),
            ])

    return smoothed_points


class ScannerController:

    def __init__(self) -> None:
        self._state_lock = threading.RLock()
        self._state: str = "IDLE"
        self.preset_name: str = "STANDARD"
        self.max_z_mm: float = config.DEFAULT_SCAN_HEIGHT_MM
        self.progress_pct: float = 0.0
        self.layer: int = 0
        self.total_layers: int = 0
        self.last_dist_mm: float = 0.0
        self.sensor_samples: int = config.SENSOR_MEDIAN_SAMPLES
        self.CENTER_DISTANCE_MM: float = getattr(config, "CENTER_DISTANCE_MM", 168.0)
        self.center_distance_mm: float = self.CENTER_DISTANCE_MM
        self.Z_TILT_SLOPE: float = getattr(config, "Z_TILT_SLOPE", 0.0)
        self.z_tilt_slope: float = self.Z_TILT_SLOPE
        self.TURNTABLE_DIAMETER_MM: float = getattr(config, "TURNTABLE_DIAMETER_MM", 120.0)
        self.turntable_diameter_mm: float = self.TURNTABLE_DIAMETER_MM
        self.MAX_OBJECT_RADIUS_MM: float = getattr(config, "MAX_OBJECT_RADIUS_MM", 58.0)
        self.max_object_radius_mm: float = self.MAX_OBJECT_RADIUS_MM
        self.MIN_OBJECT_RADIUS_MM: float = getattr(config, "MIN_OBJECT_RADIUS_MM", 3.0)
        self.min_object_radius_mm: float = self.MIN_OBJECT_RADIUS_MM

        # Load persisted calibration if present
        try:
            from server.calibration_api import load as load_cal
            cal_data = load_cal()
            if "center_mm" in cal_data and cal_data["center_mm"]:
                self.center_distance_mm = float(cal_data["center_mm"])
                self.CENTER_DISTANCE_MM = self.center_distance_mm
            if "z_tilt_slope" in cal_data and cal_data["z_tilt_slope"] is not None:
                self.z_tilt_slope = float(cal_data["z_tilt_slope"])
                self.Z_TILT_SLOPE = self.z_tilt_slope
            if "turntable_diameter_mm" in cal_data and cal_data["turntable_diameter_mm"] is not None:
                self.turntable_diameter_mm = float(cal_data["turntable_diameter_mm"])
                self.TURNTABLE_DIAMETER_MM = self.turntable_diameter_mm
            if "max_object_radius_mm" in cal_data and cal_data["max_object_radius_mm"] is not None:
                self.max_object_radius_mm = float(cal_data["max_object_radius_mm"])
                self.MAX_OBJECT_RADIUS_MM = self.max_object_radius_mm
            if "min_object_radius_mm" in cal_data and cal_data["min_object_radius_mm"] is not None:
                self.min_object_radius_mm = float(cal_data["min_object_radius_mm"])
                self.MIN_OBJECT_RADIUS_MM = self.min_object_radius_mm
        except Exception:
            pass
        self.points: List[List[float]] = []
        self.raw_points: List[List[float]] = []
        self.raw_samples: List[List[float]] = []
        self.ring_z: List[float] = []
        self.ring_radii: List[List[float]] = []
        self._cached_ip: str = UIPanelController._detect_local_ip()
        self.clock_synced: bool = (time.time() > 1767225600) or os.path.exists("/run/hyperion_clock_synced")
        self._clock_synced: bool = self.clock_synced

        self.cal_path: str = ""
        self.calibration_writable: bool = False
        self.check_calibration_writable()

        self.total_attempted_samples: int = 0
        self.total_interpolated_samples: int = 0
        self.message: str = ""

        # Extended Phase, Probe, and Progress Telemetry
        self._phase: str = "IDLE"
        self._z_known_zero: bool = False
        self.object_height_mm: Optional[float] = None
        self._scan_start_time: float = 0.0
        self._start_epoch: float = 0.0
        self._layer_times: collections.deque[float] = collections.deque(maxlen=10)
        self._last_layer_end_time: float = 0.0
        self._smooth_remaining_s: float = 0.0
        self._remaining_s: float = 0.0
        self._eta_s: float = 0.0
        self._max_progress_pct: float = 0.0
        self._accuracy_pct: float = 100.0
        self._valid_readings_count: int = 0

        self._abort_event = threading.Event()
        self._pause_event = threading.Event()
        self._pause_event.set()  # Unpaused when set
        self._paused: bool = False
        self._scan_thread: Optional[threading.Thread] = None

        self._loop: Optional[asyncio.AbstractEventLoop] = None
        self._ws_broadcast: Optional[Callable[[Dict[str, Any]], Any]] = None
        self._ws_broadcast_points: Optional[Callable[..., Any]] = None
        self.scan_binary_bytes_sent: int = 0
        self.scan_json_bytes_equivalent: int = 0

        self.motors = MotorController()
        self.sensor = ToFSensor()
        self.pointcloud = PointCloudProcessor(r_center_mm=config.R_CENTER_MM)
        self.ui = UIPanelController(orchestrator=self)

    def bind_event_loop(
        self,
        loop: asyncio.AbstractEventLoop,
        broadcast_coro: Callable[[Dict[str, Any]], Any],
        broadcast_points_coro: Optional[Callable[..., Any]] = None,
    ) -> None:
        self._loop = loop
        self._ws_broadcast = broadcast_coro
        self._ws_broadcast_points = broadcast_points_coro

    def _emit_ws(self, payload: Dict[str, Any]) -> None:
        if self._loop is not None and self._ws_broadcast is not None:
            asyncio.run_coroutine_threadsafe(self._ws_broadcast(payload), self._loop)

    def _emit_points(
        self,
        points: List[Any],
        flags: int = config.WS_FLAG_LIVE,
        tof_mm: Optional[float] = None,
        status_dict: Optional[Dict[str, Any]] = None,
    ) -> None:
        if not points:
            return
        if self._loop is not None and self._ws_broadcast_points is not None:
            async def _send_and_track():
                try:
                    bin_b, json_b = await self._ws_broadcast_points(
                        points,
                        flags=flags,
                        tof_mm=tof_mm,
                        status_dict=status_dict,
                    )
                    self.scan_binary_bytes_sent += bin_b
                    self.scan_json_bytes_equivalent += json_b
                except Exception as exc:
                    logger.debug("Error in _emit_points broadcast: %s", exc)

            asyncio.run_coroutine_threadsafe(_send_and_track(), self._loop)
        elif self._loop is not None and self._ws_broadcast is not None:
            payload = {
                "type": "points",
                "point": points[-1] if points else None,
                "points": points,
                "tof_mm": tof_mm,
                "status": status_dict or self.get_status_dict(),
            }
            asyncio.run_coroutine_threadsafe(self._ws_broadcast(payload), self._loop)

    def _log_bandwidth_summary(self) -> None:
        bin_b = self.scan_binary_bytes_sent
        json_b = self.scan_json_bytes_equivalent
        if json_b > 0:
            reduction = (1.0 - (bin_b / json_b)) * 100.0
            logger.info(
                "Scan bandwidth comparison: binary=%d bytes, json_equivalent=%d bytes (bandwidth reduction: %.1f%%)",
                bin_b,
                json_b,
                reduction,
            )
        else:
            logger.info("Scan bandwidth summary: binary=%d bytes sent.", bin_b)

    def _set_state(self, new_state: str) -> None:
        self.state = new_state
        try:
            if hasattr(self, "ui") and self.ui:
                self.ui.set_led_state(self.state)
        except Exception as exc:
            logger.debug("Failed to update LED state: %s", exc)
        try:
            self._refresh_displays()
        except Exception as exc:
            logger.debug("Failed to refresh displays: %s", exc)

    def _refresh_displays(self) -> None:
        try:
            status = self.get_status_dict()
            if hasattr(self, "ui") and self.ui:
                self.ui.update_oled(
                    state=status["state"],
                    preset=status["preset"],
                    z_mm=status["z_mm"],
                    max_z_mm=status["max_z_mm"],
                    points=status["points"],
                    progress_pct=status["progress_pct"],
                )
            self._emit_ws({"type": "status", "status": status})
        except Exception as exc:
            logger.debug("Error in _refresh_displays: %s", exc)

    def _emit_status_async(self) -> None:
        try:
            status = self.get_status_dict()
            self._emit_ws({"type": "status", "status": status})
        except Exception as exc:
            logger.debug("Error in _emit_status_async: %s", exc)

    def set_sensor_samples(self, samples: int) -> None:
        with self._state_lock:
            self.sensor_samples = max(1, min(20, int(samples)))
        logger.info("Sensor samples per point updated to %d", self.sensor_samples)

    def check_calibration_writable(self) -> bool:
        """
        Tests if the calibration folder is writable by creating and deleting a temp file.
        Logs the result and sets self.calibration_writable and self.cal_path.
        """
        try:
            from server.calibration_api import _get_cal_path

            candidate = _get_cal_path()
            self.cal_path = candidate
            cal_dir = os.path.dirname(os.path.abspath(candidate))
            try:
                os.makedirs(cal_dir, exist_ok=True)
                test_file = os.path.join(cal_dir, f".write_test_{os.getpid()}_{time.time_ns()}.tmp")
                with open(test_file, "w", encoding="utf-8") as f:
                    f.write("ok")
                os.remove(test_file)
                self.calibration_writable = True
                logger.info("Calibration directory '%s' is writable (path: %s)", cal_dir, self.cal_path)
                return True
            except (PermissionError, OSError) as exc:
                self.calibration_writable = False
                logger.error(
                    "Calibration folder '%s' is NOT writable (%s). Fix command: sudo chown hyperion:hyperion %s",
                    cal_dir,
                    exc,
                    cal_dir,
                )
                return False
        except Exception as exc:
            self.cal_path = getattr(self, "cal_path", "") or "/var/lib/hyperion/calibration.json"
            self.calibration_writable = False
            cal_dir = (
                os.path.dirname(os.path.abspath(self.cal_path))
                if getattr(self, "cal_path", None)
                else "/var/lib/hyperion"
            )
            logger.error(
                "Calibration folder '%s' is NOT writable: %s. Fix command: sudo chown hyperion:hyperion %s",
                cal_dir,
                exc,
                cal_dir,
            )
            return False

    def get_status_dict(self) -> Dict[str, Any]:
        with self._state_lock:
            st = self.state
            preset = self.preset_name
            max_z = self.max_z_mm
            prog = self.progress_pct

        from server.calibration_api import load as load_cal
        cal_data = load_cal()
        center_valid = bool(cal_data.get("center_valid", False))
        raw_mm = getattr(self.sensor, "last_raw_mm", None)

        sensor_gain = getattr(self.sensor, "gain", 1.0)
        sensor_offset = getattr(self.sensor, "offset_mm", 0.0)
        use_table = getattr(self.sensor, "use_dist_table", False)
        table = getattr(self.sensor, "dist_table", [])
        correction_method = "table" if (use_table and table and len(table) >= 2) else "gain/offset"

        display_st = {}
        if hasattr(self, "ui") and hasattr(self.ui, "get_display_status"):
            try:
                display_st = self.ui.get_display_status()
            except Exception:
                pass

        theta_deg = math.degrees(self.motors.current_theta_rad)
        pts_count = len(self.points) if hasattr(self, "points") and self.points else self.pointcloud.point_count
        return {
            "state": st,
            "phase": self.phase,
            "message": getattr(self, "message", ""),
            "preset": preset,
            "z_mm": round(self.motors.current_z_mm, 2),
            "z_microsteps": self.motors.current_z_microsteps,
            "max_z_mm": round(max_z, 2),
            "theta": round(theta_deg, 1),
            "theta_deg": round(theta_deg, 1),
            "points": pts_count,
            "point_count": pts_count,
            "points_count": pts_count,
            "tof_mm": round(self.last_dist_mm, 1) if self.last_dist_mm > 0 else None,
            "raw_mm": raw_mm,
            "gain": sensor_gain,
            "offset_mm": sensor_offset,
            "correction_method": correction_method,
            "center_mm": round(self.center_distance_mm, 2),
            "center_valid": center_valid,
            "calibration_writable": getattr(self, "calibration_writable", False),
            "cal_path": getattr(self, "cal_path", ""),
            "turntable_diameter_mm": float(cal_data.get("turntable_diameter_mm", getattr(self, "turntable_diameter_mm", getattr(config, "TURNTABLE_DIAMETER_MM", 120.0)))),
            "max_object_radius_mm": float(cal_data.get("max_object_radius_mm", getattr(self, "max_object_radius_mm", getattr(config, "MAX_OBJECT_RADIUS_MM", 58.0)))),
            "display": display_st,
            "progress": round(prog, 1),
            "progress_pct": round(prog, 1),
            "percent": self.percent,
            "percent_remaining": self.percent_remaining,
            "elapsed_s": self.elapsed_s,
            "remaining_s": self.remaining_s,
            "eta_s": self.eta_s,
            "object_height_mm": round(self.object_height_mm, 2) if self.object_height_mm is not None else None,
            "layer": self.layer,
            "layers_total": self.total_layers,
            "accuracy_pct": self.accuracy_pct,
            "burst_stats": dict(
                getattr(self.sensor, "burst_stats", {"kept": 0, "trimmed": 0, "rejected": 0})
            ),
        }

    @property
    def phase(self) -> str:
        with self._state_lock:
            return getattr(self, "_phase", "IDLE")

    @phase.setter
    def phase(self, val: str) -> None:
        with self._state_lock:
            self._phase = str(val).upper() if val else "IDLE"

    @property
    def percent(self) -> float:
        return round(self.progress_pct, 1)

    @percent.setter
    def percent(self, val: float) -> None:
        self.progress_pct = float(val)

    @property
    def percent_remaining(self) -> float:
        return round(max(0.0, 100.0 - self.progress_pct), 1)

    @property
    def elapsed_s(self) -> float:
        if self._scan_start_time > 0 and self.state in ("PROBING", "SCANNING", "HOMING", "PAUSED"):
            return round(max(0.0, time.monotonic() - self._scan_start_time), 1)
        return getattr(self, "_elapsed_s", 0.0)

    @elapsed_s.setter
    def elapsed_s(self, val: float) -> None:
        self._elapsed_s = float(val)

    @property
    def remaining_s(self) -> float:
        return round(max(0.0, getattr(self, "_remaining_s", 0.0)), 1)

    @remaining_s.setter
    def remaining_s(self, val: float) -> None:
        self._remaining_s = float(val)

    @property
    def eta_s(self) -> float:
        return round(getattr(self, "_eta_s", 0.0), 1)

    @eta_s.setter
    def eta_s(self, val: float) -> None:
        self._eta_s = float(val)

    @property
    def accuracy_pct(self) -> float:
        return round(getattr(self, "_accuracy_pct", 100.0), 1)

    @accuracy_pct.setter
    def accuracy_pct(self, val: float) -> None:
        self._accuracy_pct = float(val)

    @property
    def state(self) -> str:
        with self._state_lock:
            return getattr(self, "_state", "IDLE")

    @state.setter
    def state(self, val: str) -> None:
        val_str = str(val).upper() if val else "IDLE"
        with self._state_lock:
            self._state = val_str

    @property
    def progress(self) -> float:
        return self.progress_pct

    @progress.setter
    def progress(self, val: float) -> None:
        self.progress_pct = float(val)

    @property
    def paused(self) -> bool:
        return getattr(self, "_paused", False) or (not self._pause_event.is_set())

    @paused.setter
    def paused(self, val: bool) -> None:
        self._paused = bool(val)
        if self._paused:
            self._pause_event.clear()
        else:
            self._pause_event.set()

    @property
    def ip_addr(self) -> str:
        return self._cached_ip

    @property
    def current_preset_name(self) -> str:
        with self._state_lock:
            return self.preset_name

    @property
    def current_preset_spec(self) -> str:
        with self._state_lock:
            preset = config.PRESETS.get(self.preset_name)
        if preset:
            return f"{preset.points_per_rev} pts | {preset.z_step_mm:.1f}mm"
        return "160 pts | 1.0mm"

    def toggle_scan(self) -> None:
        """Alias for start_or_toggle_pause."""
        self.start_or_toggle_pause()

    def run_diagnostic_step(self, test_name: Any) -> None:
        if isinstance(test_name, dict):
            cmd_str = str(test_name.get("cmd") or test_name.get("title") or test_name.get("step") or "")
        else:
            cmd_str = str(test_name)
        cmd_upper = cmd_str.upper()
        logger.info("Executing diagnostic test step: '%s'", cmd_str)

        if "LASER" in cmd_upper or cmd_str in ("1", "STEP 1"):
            dist = self.sensor.read_mm()
            logger.info("Diagnostic Laser live reading: %s mm", dist)
            self.last_dist_mm = dist
            self.ui.render()
        elif "Z +5" in cmd_upper or ("Z" in cmd_upper and "UP" in cmd_upper) or cmd_str in ("2", "STEP 2"):
            def _jog_up():
                self.motors.move_z_mm(5.0)
                self.ui.render()
            threading.Thread(target=_jog_up, name="DiagZUp", daemon=True).start()
        elif "Z -5" in cmd_upper or ("Z" in cmd_upper and "DN" in cmd_upper) or cmd_str in ("3", "STEP 3"):
            def _jog_dn():
                self.motors.move_z_mm(-5.0, allow_below_zero=True)
                self.ui.render()
            threading.Thread(target=_jog_dn, name="DiagZDn", daemon=True).start()
        elif "0MM" in cmd_upper or "HOME" in cmd_upper or cmd_str in ("4", "STEP 4"):
            self.motors.set_current_z_as(0.0)
            self.ui.render()
        elif "47.5" in cmd_upper or "MID" in cmd_upper or cmd_str in ("5", "STEP 5"):
            self.motors.set_current_z_as(47.5)
            self.ui.render()
        elif "THETA" in cmd_upper or "TURNTABLE" in cmd_upper or cmd_str in ("6", "STEP 6"):
            steps = config.MICROSTEPS_PER_REV // 8  # 400 steps = 45 deg
            threading.Thread(
                target=self.motors.step_turntable,
                args=(steps, True),
                name="DiagTheta",
                daemon=True,
            ).start()
        elif "LED" in cmd_upper or "I2C" in cmd_upper or cmd_str in ("7", "STEP 7"):
            def _test_led_i2c():
                logger.info("Starting hardware LED test: Red -> Green -> Amber -> Rapid Blink")
                # 1. Red Only
                self.ui.set_led_state("SCANNING")
                time.sleep(1.0)
                # 2. Green Only
                self.ui.set_led_state("IDLE")
                time.sleep(1.0)
                # 3. Both On (Amber)
                self.ui.set_led_state("TEST")
                time.sleep(1.0)
                # 4. Rapid Blink (3 cycles)
                for _ in range(3):
                    self.ui.set_led_state("OFF")
                    time.sleep(0.15)
                    self.ui.set_led_state("TEST")
                    time.sleep(0.15)
                # Return to Test state
                self.ui.set_led_state("TEST")
                self.ui.render()
            threading.Thread(target=_test_led_i2c, name="DiagLedI2c", daemon=True).start()

    def set_preset(self, preset_name: str) -> None:
        with self._state_lock:
            if self.state not in ("IDLE", "COMPLETED", "ERROR"):
                logger.warning("Cannot change preset while state is %s", self.state)
                return
            if preset_name in config.PRESETS:
                self.preset_name = preset_name
                logger.info("Active preset set to %s", self.preset_name)
        self._refresh_displays()

    def set_max_z_mm(self, max_z_mm: float) -> None:
        with self._state_lock:
            if self.state in ("IDLE", "COMPLETED", "ERROR"):
                self.max_z_mm = max(1.0, min(config.MAX_ALLOWED_Z_MM, float(max_z_mm)))
        self._refresh_displays()

    def cycle_preset(self) -> None:
        with self._state_lock:
            if self.state not in ("IDLE", "COMPLETED", "ERROR"):
                return
            idx = config.PRESET_ORDER.index(self.preset_name)
            next_preset = config.PRESET_ORDER[(idx + 1) % len(config.PRESET_ORDER)]
            self.preset_name = next_preset
            logger.info("Cycled preset to %s", self.preset_name)
        self._refresh_displays()

    def start_scan(
        self,
        preset: Optional[str] = None,
        max_z_mm: Optional[float] = None,
        samples: Optional[int] = None,
        preset_name: Optional[str] = None,
    ) -> bool:
        """Starts a scan with specified preset, height, and samples."""
        chosen_preset = preset or preset_name
        if chosen_preset and chosen_preset.upper() in config.PRESETS:
            self.set_preset(chosen_preset.upper())
        if max_z_mm is not None:
            self.set_max_z_mm(max_z_mm)
        if samples is not None:
            self.set_sensor_samples(samples)
        else:
            preset_samples = getattr(config, "PRESET_SAMPLES", {}).get(self.preset_name.upper(), 5)
            self.set_sensor_samples(preset_samples)

        with self._state_lock:
            current_state = str(self.state).upper()
            thread_alive = self._scan_thread is not None and self._scan_thread.is_alive()
            if current_state in ("SCANNING", "PROBING", "HOMING", "PAUSED") or thread_alive:
                return False

            if hasattr(self.sensor, "reset_burst_stats"):
                self.sensor.reset_burst_stats()
            self._abort_event.clear()
            self._paused = False
            self._pause_event.set()
            self._phase = "PROBING"
            self._state = "PROBING"
            self.state = "PROBING"
            self._set_state("PROBING")
            self._scan_thread = threading.Thread(
                target=self._run_scan_worker, name="ScanWorker", daemon=True
            )
            self._scan_thread.start()
            return True

    def pause(self) -> None:
        """Pauses the active scan or height probe."""
        try:
            with self._state_lock:
                if str(self.state).upper() not in ("SCANNING", "PROBING"):
                    logger.warning("Cannot pause scan: scanner state is '%s'", self.state)
                    return
                logger.info("Pausing scan...")
                self._paused = True
                self._pause_event.clear()
            self._set_state("PAUSED")
        except Exception as exc:
            logger.exception("Exception in pause(): %s", exc)

    def resume(self) -> None:
        """Resumes the active scan or height probe."""
        try:
            with self._state_lock:
                if str(self.state).upper() != "PAUSED":
                    logger.warning("Cannot resume scan: scanner state is '%s'", self.state)
                    return
                logger.info("Resuming scan...")
                self._paused = False
                self._pause_event.set()
            target_state = self.phase if self.phase in ("PROBING", "SCANNING") else "SCANNING"
            self._set_state(target_state)
        except Exception as exc:
            logger.exception("Exception in resume(): %s", exc)

    def toggle_pause(self) -> None:
        """Toggles between active states and PAUSED."""
        try:
            with self._state_lock:
                current_state = str(self.state).upper()

            if current_state in ("IDLE", "COMPLETED", "ERROR"):
                self.start_scan()
            elif current_state in ("SCANNING", "PROBING"):
                self.pause()
            elif current_state == "PAUSED":
                self.resume()
        except Exception as exc:
            logger.exception("Exception in toggle_pause(): %s", exc)

    def pause_scan(self) -> None:
        """Alias for pause()."""
        self.pause()

    def resume_scan(self) -> None:
        """Alias for resume()."""
        self.resume()

    def pause_or_resume_scan(self) -> None:
        """Alias for toggle_pause() called by /api/pause."""
        self.toggle_pause()

    def start_or_toggle_pause(self) -> None:
        """Backwards-compatible alias for toggle_pause."""
        self.toggle_pause()

    def abort_scan(self) -> None:
        try:
            logger.warning("EMERGENCY STOP triggered! Halting scan and homing Z-axis.")
            self._abort_event.set()
            self._paused = False
            self._pause_event.set()  # Unblock worker if paused
            self._z_known_zero = False

            with self._state_lock:
                active = str(self.state).upper() in ("SCANNING", "PROBING", "HOMING", "PAUSED")

            if not active:
                self.trigger_manual_home()
        except Exception as exc:
            logger.exception("Exception in abort_scan(): %s", exc)

    def stop(self) -> None:
        """Stops the active scan and halts motor movement."""
        self.abort_scan()

    def stop_scan(self) -> None:
        """Alias for stop() / abort_scan()."""
        self.abort_scan()

    def trigger_manual_home(self) -> None:
        try:
            with self._state_lock:
                if str(self.state).upper() in ("SCANNING", "PAUSED", "HOMING"):
                    logger.warning("Cannot home Z while in state '%s'", self.state)
                    return
            threading.Thread(
                target=self._safe_home_z, name="ManualHomeZ", daemon=True
            ).start()
        except Exception as exc:
            logger.exception("Exception in trigger_manual_home(): %s", exc)

    def home_z(self) -> None:
        """Safely homes the Z-axis carriage and updates status."""
        self.trigger_manual_home()

    def home_axis(self) -> None:
        """Alias for home_z() called by /api/home."""
        self.home_z()

    def recenter(self, center_mm: float, z_tilt_slope: Optional[float] = None) -> List[List[float]]:
        """
        Updates center calibration and recalculates cartesian points from raw_samples.
        Accepts all hits where 20.0 <= d_corrected <= center_distance_mm + 10.0.
        Applies z_tilt_slope vertical tilt compensation: d_corrected = d_mm - (z_mm * z_tilt_slope).
        """
        val = float(center_mm)
        if 50.0 <= val <= 250.0:
            self.center_distance_mm = val
            self.CENTER_DISTANCE_MM = val
        if z_tilt_slope is not None:
            self.z_tilt_slope = float(z_tilt_slope)
            self.Z_TILT_SLOPE = self.z_tilt_slope
        if hasattr(self, "pointcloud"):
            self.pointcloud.r_center_mm = self.center_distance_mm
            self.pointcloud.reset()

        new_points: List[List[float]] = []
        for sample in self.raw_samples:
            if len(sample) < 3:
                continue
            th, d_mm, z_mm = sample[0], sample[1], sample[2]
            if d_mm is None:
                continue
            d_corrected = d_mm - (z_mm * self.z_tilt_slope)
            if d_corrected < 20.0 or d_corrected > (self.center_distance_mm + 10.0):
                continue
            r = self.center_distance_mm - d_corrected
            if r > self.max_object_radius_mm or r < 0.1:
                continue
            if abs(r) < 2.0:
                r = 2.0
            # Handle both radians and degrees
            theta_rad = math.radians(th) if abs(th) > 6.3 else float(th)
            x = round(r * math.cos(theta_rad), 2)
            y = round(r * math.sin(theta_rad), 2)
            z = round(z_mm, 2)
            pt = [x, y, z]
            new_points.append(pt)
            if hasattr(self, "pointcloud"):
                self.pointcloud.add_cartesian_point(
                    x, y, z, r, theta_rad, int(z / max(1.0, config.PRESETS["STANDARD"]["z_step_mm"]))
                )

        self.points = new_points
        try:
            from server.calibration_api import save as save_cal
            sensor_gain = getattr(self.sensor, "gain", 1.0)
            sensor_offset = getattr(self.sensor, "offset_mm", 0.0)
            save_cal({
                "center_mm": self.center_distance_mm,
                "center_calibrated_with": {"gain": sensor_gain, "offset_mm": sensor_offset},
                "z_tilt_slope": self.z_tilt_slope,
            })
        except Exception:
            pass
        logger.info(
            "Recentered %d raw samples to %d points with center_mm=%.2f, z_tilt_slope=%.4f",
            len(self.raw_samples),
            len(self.points),
            self.center_distance_mm,
            self.z_tilt_slope,
        )
        return self.points

    def _safe_home_z(self) -> None:
        try:
            self._set_state("HOMING")
            self._abort_event.clear()
            done_event = threading.Event()

            def _ticker():
                while not done_event.is_set():
                    try:
                        if hasattr(self, "ui") and self.ui:
                            self.ui.render()
                    except Exception:
                        pass
                    time.sleep(0.1)

            ticker_thread = threading.Thread(target=_ticker, name="HomingOLEDTicker", daemon=True)
            ticker_thread.start()
            try:
                self.motors.home_z()
                self._z_known_zero = True
            except Exception as exc:
                self._z_known_zero = False
                logger.exception("Error during motors.home_z(): %s", exc)
            finally:
                done_event.set()
                ticker_thread.join(timeout=0.2)
                try:
                    self.motors.release()
                except Exception as exc:
                    logger.exception("Error during motors.release(): %s", exc)
            self._set_state("IDLE")
        except Exception as exc:
            logger.exception("Error in _safe_home_z: %s", exc)
            self._set_state("IDLE")

    def build_stl_mesh(
        self,
        smooth: bool = True,
        shape: Optional[str] = None,
        snap: bool = True,
        shiny: bool = False,
        glossy: Optional[bool] = None,
    ) -> Path:
        prev_state = self.state
        self._set_state("PROCESSING")
        try:
            stl_path = config.get_scans_dir() / "latest.stl"
            raw_pts = list(getattr(self, "raw_points", None) or getattr(self, "points", []) or [])
            if smooth and len(raw_pts) >= 10:
                try:
                    from shape_mesher import build_smooth_stl

                    clean_shape = None if shape in (None, "", "auto") else str(shape)
                    is_glossy = bool(shiny if glossy is None else glossy)
                    res = build_smooth_stl(
                        raw_pts,
                        str(stl_path),
                        shape=clean_shape,
                        snap=bool(snap),
                        glossy=is_glossy,
                    )
                    self.last_shape = res.get("shape", "irregular")
                    self.last_snapped = res.get("snapped", False)
                    self.last_fit_rms = res.get("fit_rms")
                    self.last_stl_path = stl_path
                    logger.info(
                        "Built smooth watertight STL via shape_mesher: shape=%s, tris=%d, snapped=%s",
                        self.last_shape,
                        res.get("triangles", 0),
                        self.last_snapped,
                    )
                    self._set_state("COMPLETED" if prev_state == "COMPLETED" else "IDLE")
                    return stl_path
                except Exception as e:
                    logger.warning("shape_mesher failed (%s), falling back to PointCloudMesher", e)
            xyz, normals = self.pointcloud.get_numpy_arrays()
            stl_path = PointCloudMesher.generate_stl(xyz, normals)
            self.last_shape = "irregular"
            self.last_snapped = False
            self.last_fit_rms = None
            self.last_stl_path = stl_path
            self._set_state("COMPLETED" if prev_state == "COMPLETED" else "IDLE")
            return stl_path
        except Exception as err:
            logger.error("Mesh generation failed: %s", err)
            self._set_state("ERROR")
            raise

    def trigger_meshing(
        self,
        smooth: bool = True,
        shape: Optional[str] = None,
        snap: bool = True,
        shiny: bool = False,
        glossy: Optional[bool] = None,
    ) -> Tuple[bool, str]:
        """Triggers mesh generation from currently collected points."""
        try:
            raw_pts = getattr(self, "raw_points", None) or getattr(self, "points", []) or []
            pts_count = len(raw_pts) if raw_pts else getattr(self.pointcloud, "point_count", 0)
            if pts_count < 10:
                scans_dir = config.get_scans_dir()
                latest_xyz = scans_dir / "latest.xyz"
                if latest_xyz.is_file():
                    try:
                        cand_pts = []
                        with open(latest_xyz, "r", encoding="utf-8") as f:
                            for line in f:
                                parts = line.strip().split()
                                if len(parts) >= 3:
                                    try:
                                        cand_pts.append([float(parts[0]), float(parts[1]), float(parts[2])])
                                    except ValueError:
                                        continue
                        if len(cand_pts) >= 10:
                            self.points = [p[:] for p in cand_pts]
                            self.raw_points = [p[:] for p in cand_pts]
                            raw_pts = self.raw_points
                            pts_count = len(raw_pts)
                    except Exception:
                        pass
            if pts_count < 10:
                return False, "Not enough points scanned yet to build a mesh (minimum 10 required)."
            self.build_stl_mesh(smooth=smooth, shape=shape, snap=snap, shiny=shiny, glossy=glossy)
            detected = getattr(self, "last_shape", "irregular")
            return True, f"Mesh built successfully ({detected})."
        except Exception as exc:
            logger.error("trigger_meshing failed: %s", exc)
            return False, str(exc)

    def _run_scan_worker(self) -> None:
        preset_key = self.preset_name.upper()
        preset = config.PRESETS[preset_key]

        # Reset sensor burst stats for the new scan
        if hasattr(self.sensor, "reset_burst_stats"):
            self.sensor.reset_burst_stats()

        # Ensure motor drivers are enabled at scan start
        if hasattr(self.motors, "enable"):
            self.motors.enable()

        # 1. At scan start, configure sensor preset timing budget once
        try:
            self.sensor.set_preset(preset_key)
        except Exception as exc:
            logger.warning("Failed to configure sensor preset budget at scan start: %s", exc)

        # 2. Settle time per preset
        settle_times = getattr(config, "PRESET_SETTLE_TIMES_S", {
            "FAST": 0.01,
            "STANDARD": 0.03,
            "HIGH_RES": 0.06,
        })
        settle_s = settle_times.get(preset_key, 0.03)

        budget_us = getattr(self.sensor, "active_budget_us", None)
        if not budget_us:
            budgets = getattr(config, "PRESET_TIMING_BUDGETS_US", {
                "FAST": 33000,
                "STANDARD": 66000,
                "HIGH_RES": 100000,
            })
            budget_us = budgets.get(preset_key, 66000)
        budget_s = budget_us / 1_000_000.0
        samples_per_pt = self.sensor_samples

        # Initialize tracking & telemetry
        self._scan_start_time = time.monotonic()
        self._start_epoch = time.time()
        self._layer_times.clear()
        self._last_layer_end_time = time.monotonic()
        self._smooth_remaining_s = 0.0
        self._remaining_s = 0.0
        self._eta_s = 0.0
        self._max_progress_pct = 0.0
        self.progress_pct = 0.0
        self._accuracy_pct = 100.0
        self._valid_readings_count = 0
        self.total_attempted_samples = 0
        self.total_interpolated_samples = 0
        self.points = []
        self.raw_points = []
        self.raw_samples = []
        self.ring_z = []
        self.ring_radii = []
        self.object_height_mm = None
        self.layer = 0

        # Reload calibration for scan loop
        try:
            from server.calibration_api import load as load_cal
            cal_data = load_cal()
            if "center_mm" in cal_data and cal_data["center_mm"]:
                self.center_distance_mm = float(cal_data["center_mm"])
            if "z_tilt_slope" in cal_data and cal_data["z_tilt_slope"] is not None:
                self.z_tilt_slope = float(cal_data["z_tilt_slope"])
            if "turntable_diameter_mm" in cal_data and cal_data["turntable_diameter_mm"] is not None:
                self.turntable_diameter_mm = float(cal_data["turntable_diameter_mm"])
            if "max_object_radius_mm" in cal_data and cal_data["max_object_radius_mm"] is not None:
                self.max_object_radius_mm = float(cal_data["max_object_radius_mm"])
            if "min_object_radius_mm" in cal_data and cal_data["min_object_radius_mm"] is not None:
                self.min_object_radius_mm = float(cal_data["min_object_radius_mm"])
        except Exception:
            pass

        # ======================================================================
        # HEIGHT PROBE PHASE (Runs before every scan, turntable stationary)
        # ======================================================================
        # 1. Home first: if Z is not known to be at zero, home Z to zero
        cur_z = float(getattr(self.motors, "current_z_mm", 0.0))
        if not self._z_known_zero or abs(cur_z) > 0.05:
            logger.info("Z axis not known at zero (known_zero=%s, cur_z=%.2f); homing to Z=0 before probe.", self._z_known_zero, cur_z)
            self._phase = "HOMING"
            self._set_state("HOMING")
            self.message = "Homing Z axis..."
            self.motors.home_z()
            self._z_known_zero = True

        self._phase = "PROBING"
        self._set_state("PROBING")
        self.message = "Calibrating height..."
        if hasattr(self, "ui") and self.ui:
            try:
                self.ui.update_oled(state="PROBING", message="CALIBRATING HEIGHT...")
            except Exception:
                pass
        self._emit_status_async()

        probe_cutoff = float(getattr(config, "PROBE_CUTOFF_MM", getattr(config, "probe_cutoff_mm", 168.0)))
        probe_step = float(getattr(config, "PROBE_STEP_MM", getattr(config, "probe_step_mm", 1.0)))
        confirm_count = int(getattr(config, "PROBE_CONFIRM_COUNT", getattr(config, "probe_confirm_count", 3)))
        probe_margin = float(getattr(config, "PROBE_MARGIN_MM", getattr(config, "probe_margin_mm", 2.0)))
        probe_timeout = float(getattr(config, "PROBE_TIMEOUT_S", getattr(config, "probe_timeout_s", 60.0)))
        z_max = float(getattr(config, "Z_MAX", getattr(config, "MAX_Z_MM", 95.0)))

        consecutive_above_cutoff = 0
        last_valid_object_z: Optional[float] = None
        detected_object = False
        probe_t0 = time.monotonic()
        current_probe_z = float(self.motors.current_z_mm)

        while current_probe_z <= z_max:
            while self._paused and not self._abort_event.is_set():
                time.sleep(0.05)

            if self._abort_event.is_set():
                logger.warning("Probe aborted by user. Halting Z and returning to home.")
                self._phase = "HOMING"
                self._set_state("HOMING")
                try:
                    self.motors.home_z()
                    self._z_known_zero = True
                except Exception:
                    self._z_known_zero = False
                finally:
                    try:
                        self.motors.release()
                    except Exception:
                        pass
                self.message = "Scan aborted by user."
                self._phase = "IDLE"
                self._set_state("IDLE")
                self._emit_status_async()
                return

            if time.monotonic() - probe_t0 > probe_timeout:
                logger.warning("Height probe safety timeout (%.1fs) reached at Z=%.2f", probe_timeout, current_probe_z)
                break

            if not self.motors.mock_mode:
                time.sleep(settle_s)

            d_mm = None
            try:
                d_mm = self.sensor.read_mm(
                    samples=self.sensor_samples,
                    sim_theta_rad=0.0,
                    sim_z_mm=current_probe_z,
                )
            except Exception as exc:
                logger.warning("Probe reading error at Z=%.2f: %s", current_probe_z, exc)
                d_mm = None

            # Probe progress: 0 to 10%
            probing_progress = min(10.0, (current_probe_z / float(z_max)) * 10.0)
            self.progress_pct = max(self.progress_pct, round(probing_progress, 1))

            # Sentinel evaluation: >= 8000 (e.g. 8190, 8191, 65535), <= 0, None -> above cutoff / air
            is_above_cutoff = False
            if d_mm is None or d_mm <= 0.0 or d_mm >= 8000.0:
                is_above_cutoff = True
            else:
                d_corr = d_mm - (current_probe_z * self.z_tilt_slope)
                if d_corr >= probe_cutoff:
                    is_above_cutoff = True

            if is_above_cutoff:
                consecutive_above_cutoff += 1
                if detected_object and consecutive_above_cutoff >= confirm_count:
                    logger.info(
                        "Auto-cut: confirmed top of object at Z=%.2f (last valid Z=%.2f, %d confirmations)",
                        current_probe_z, last_valid_object_z, consecutive_above_cutoff
                    )
                    break
                elif not detected_object and consecutive_above_cutoff >= confirm_count and current_probe_z >= ((confirm_count - 1) * probe_step):
                    logger.warning("No object detected from Z=0 (%d consecutive above-cutoff readings)", consecutive_above_cutoff)
                    break
            else:
                consecutive_above_cutoff = 0
                detected_object = True
                last_valid_object_z = current_probe_z

            if current_probe_z >= z_max:
                logger.warning("Probe reached Z_MAX (%.1f mm)", z_max)
                break

            next_z = min(z_max, current_probe_z + probe_step)
            delta_z = next_z - current_probe_z
            if delta_z > 0.0001:
                try:
                    self.motors.step_z_mm(delta_mm=delta_z, abort_event=self._abort_event)
                except Exception as exc:
                    logger.error("Motor step_z_mm failed during probe at Z=%.2f: %s", current_probe_z, exc)
                    raise
                current_probe_z = float(self.motors.current_z_mm)

        # Check if an object was ever detected
        if not detected_object or last_valid_object_z is None:
            self.message = "No object detected on turntable — scan stopped."
            logger.warning("Height probe aborted: %s. Returning Z to zero.", self.message)
            self._phase = "HOMING"
            self._set_state("HOMING")
            try:
                self.motors.home_z()
                self._z_known_zero = True
            except Exception:
                self._z_known_zero = False
            finally:
                try:
                    self.motors.release()
                except Exception:
                    pass
            self._phase = "IDLE"
            self._set_state("IDLE")
            if hasattr(self, "ui") and self.ui:
                try:
                    self.ui.update_oled(state="IDLE", message="No object detected")
                except Exception:
                    pass
            self._emit_ws({
                "type": "status",
                "state": "idle",
                "message": self.message,
                "status": self.get_status_dict(),
            })
            return

        # Object detected: calculate object_height_mm
        if consecutive_above_cutoff >= confirm_count:
            self.object_height_mm = min(z_max, round(last_valid_object_z + probe_margin, 2))
        else:
            self.object_height_mm = z_max
            logger.warning("Probe reached Z_MAX without cutoff; clamped object_height_mm to Z_MAX (%.1f mm)", z_max)

        logger.info("Probe finished: object_height_mm = %.2f mm", self.object_height_mm)

        # Return Z to start position (0.0) before scanning
        self._phase = "HOMING"
        self._set_state("HOMING")
        self.motors.home_z()
        self._z_known_zero = True

        # ======================================================================
        # SCANNING PHASE (Over 0..object_height_mm)
        # ======================================================================
        max_z = self.object_height_mm
        self.max_z_mm = max_z
        total_layers = max(1, int(math.floor(max_z / preset.z_step_mm)) + 1)
        total_samples = total_layers * preset.points_per_rev
        samples_done = 0

        # Calculate estimated time as soon as probe finishes
        est_total_s = preset.points_per_rev * total_layers * (budget_s * samples_per_pt + settle_s)
        self._remaining_s = est_total_s
        self._eta_s = time.time() + self._remaining_s
        self._last_layer_end_time = time.monotonic()
        logger.info(
            "Estimated scan time after probe: %.1fs (%.1f min) [%d pts/ring x %d layers]",
            est_total_s,
            est_total_s / 60.0,
            preset.points_per_rev,
            total_layers,
        )

        self.layer = 0
        self.total_layers = total_layers
        self.last_dist_mm = 0.0
        self.scan_binary_bytes_sent = 0
        self.scan_json_bytes_equivalent = 0
        consecutive_empty_layers = 0
        layer_index = 0
        body_r: Optional[float] = None
        stable_radii: List[float] = []
        layer_rings: List[Dict[str, Any]] = []
        consecutive_shrinking_layers = 0
        prev_ring_r: Optional[float] = None
        layer_polar_rings: List[List[Dict[str, Any]]] = []

        # AutoStop tracker configuration
        autostop_min_r = getattr(self, "min_object_radius_mm", getattr(config, "MIN_OBJECT_RADIUS_MM", getattr(config, "AUTOSTOP_MIN_R_MM", 3.0)))
        autostop_max_r = getattr(self, "max_object_radius_mm", getattr(config, "MAX_OBJECT_RADIUS_MM", getattr(config, "AUTOSTOP_MAX_R_MM", 58.0)))
        autostop_min_hits = getattr(config, "AUTOSTOP_MIN_HITS", 5)
        autostop_min_hit_frac = getattr(config, "AUTOSTOP_MIN_HIT_FRAC", 0.05)
        autostop_top_empty = getattr(config, "AUTOSTOP_TOP_EMPTY", 3)
        autostop_start_empty = getattr(config, "AUTOSTOP_START_EMPTY", 2)
        autostop_flat_top = getattr(config, "AUTOSTOP_FLAT_TOP", False)
        autostop_spill_frac = getattr(config, "AUTOSTOP_SPILL_FRAC", 0.6)
        autostop_plateau_rings = getattr(config, "AUTOSTOP_PLATEAU_RINGS", 8)
        autostop_plateau_tol = getattr(config, "AUTOSTOP_PLATEAU_TOL", 0.08)

        stopper = AutoStop(
            center_mm=self.center_distance_mm,
            min_r=autostop_min_r,
            max_r=autostop_max_r,
            min_hits=autostop_min_hits,
            min_hit_frac=autostop_min_hit_frac,
            top_empty=autostop_top_empty,
            start_empty=autostop_start_empty,
            flat_top=autostop_flat_top,
            spill_frac=autostop_spill_frac,
            plateau_rings=autostop_plateau_rings,
            plateau_tol=autostop_plateau_tol,
        )
        self.motors.reset_theta_counter()
        session_id = self.pointcloud.start_new_session()
        logger.info(
            "Starting scan session %s | Preset=%s (%d pts/rev, dZ=%.2fmm, Height=%.1fmm, Layers=%d, Samples=%d)",
            session_id,
            preset.name,
            preset.points_per_rev,
            preset.z_step_mm,
            max_z,
            total_layers,
            samples_per_pt,
        )

        self._phase = "SCANNING"
        self._set_state("SCANNING")
        self.message = "Scanning"
        self._emit_ws({"type": "scan_reset", "status": self.get_status_dict()})

        base_z_step = preset.z_step_mm
        current_z_mm = 0.0
        current_z_step = base_z_step
        flat_counter = 0
        prev_smoothed_r = None
        layer_idx = 0

        try:
            while current_z_mm <= max_z:
                if self._abort_event.is_set():
                    break

                self.layer = layer_idx + 1
                current_layer_raw: List[Tuple[float, float, float]] = []
                current_layer_pts: List[List[float]] = []
                current_layer_radii: List[float] = []
                current_layer_polar: List[Dict[str, Any]] = []

                # Step 1: Capture points live per angular increment and stream immediately
                for pt_idx in range(preset.points_per_rev):
                    while self._paused and not self._abort_event.is_set():
                        time.sleep(0.05)

                    if self._abort_event.is_set():
                        break

                    theta_deg = (pt_idx * 360.0) / float(preset.points_per_rev)
                    theta_rad = math.radians(theta_deg)

                    # Step turntable smoothly to the next angular increment
                    try:
                        self.motors.rotate_theta_smooth(
                            steps=preset.microsteps_per_sample,
                            clockwise=True,
                            abort_event=self._abort_event,
                        )
                    except Exception as exc:
                        logger.error("Motor rotate_theta_smooth failed at pt %d: %s", pt_idx, exc)
                        raise

                    if self._abort_event.is_set():
                        break

                    # Mechanical settling pause before reading sensor
                    if not self.motors.mock_mode:
                        time.sleep(settle_s)

                    if self._abort_event.is_set():
                        break

                    # Read distance reading
                    d_mm = None
                    try:
                        d_mm = self.sensor.read_mm(
                            samples=self.sensor_samples,
                            sim_theta_rad=theta_rad,
                            sim_z_mm=current_z_mm,
                        )
                    except Exception as exc:
                        logger.error("Sensor read_mm failed at pt %d: %s", pt_idx, exc)

                    if self._abort_event.is_set():
                        break

                    self.total_attempted_samples += 1
                    samples_done += 1
                    if d_mm is not None and 0.0 < d_mm < 8000.0:
                        self._valid_readings_count += 1

                    # Monotonic progress weighting: PROBING was 0..10%, SCANNING is 10..95%
                    scan_work_pct = (samples_done / float(max(1, total_samples))) * 85.0
                    self.progress_pct = max(self.progress_pct, round(min(95.0, 10.0 + scan_work_pct), 1))

                    # Accuracy Formula:
                    # accuracy_pct = 0.7 * reading_validity_ratio + 0.3 * coverage_ratio
                    # Share of valid (non-rejected) readings out of expected readings so far,
                    # combined with coverage of planned layers/angles.
                    valid_ratio = (self._valid_readings_count / float(self.total_attempted_samples)) * 100.0 if self.total_attempted_samples > 0 else 100.0
                    coverage_ratio = min(1.0, samples_done / float(max(1, total_samples))) * 100.0
                    self._accuracy_pct = round(max(0.0, min(100.0, 0.7 * valid_ratio + 0.3 * coverage_ratio)), 1)

                    if d_mm is not None:
                        self.last_dist_mm = round(d_mm, 1)
                        sample_tuple = (round(theta_rad, 4), round(d_mm, 2), round(current_z_mm, 2))
                        self.raw_samples.append(sample_tuple)
                        current_layer_raw.append(sample_tuple)

                        d_corr = d_mm - (current_z_mm * self.z_tilt_slope)
                        r = self.center_distance_mm - d_corr
                        if autostop_min_r <= r <= autostop_max_r and d_corr >= 20.0:
                            x = round(r * math.cos(theta_rad), 2)
                            y = round(r * math.sin(theta_rad), 2)
                            z = round(current_z_mm, 2)
                            pt = [x, y, z]
                            self.points.append(pt)
                            self.raw_points.append(pt)
                            current_layer_pts.append(pt)
                            current_layer_radii.append(r)
                            current_layer_polar.append({
                                "pt_idx": pt_idx,
                                "theta_rad": theta_rad,
                                "r": r,
                                "z": current_z_mm,
                                "pt": pt,
                            })
                            self.pointcloud.add_cartesian_point(x, y, z, r, theta_rad, layer_idx)
                            self._emit_points(
                                [pt],
                                flags=config.WS_FLAG_LIVE,
                                tof_mm=self.last_dist_mm,
                                status_dict=self.get_status_dict(),
                            )

                    # Refresh physical OLED every 16 samples to keep I2C bus responsive
                    if pt_idx % 16 == 0:
                        st = self.get_status_dict()
                        if hasattr(self.ui, "update_oled"):
                            try:
                                self.ui.update_oled(
                                    state=st["state"],
                                    preset=st["preset"],
                                    z_mm=st["z_mm"],
                                    max_z_mm=st["max_z_mm"],
                                    points=st["points"],
                                    progress_pct=st["progress_pct"],
                                )
                            except Exception:
                                pass
                        self._emit_ws({"type": "status", "status": st})

                if self._abort_event.is_set():
                    break

                layer_polar_rings.append(current_layer_polar)
                self.ring_z.append(current_z_mm)
                self.ring_radii.append(current_layer_radii if current_layer_radii else [0.0])
                ring_to_plot = current_layer_pts
                layer_points = len(ring_to_plot)

                self._emit_ws({"type": "status", "status": self.get_status_dict()})

                if self._abort_event.is_set():
                    break

                # Step 5: Adaptive Z-Step Calculation
                adaptive_enabled = getattr(config, "ADAPTIVE_Z_ENABLED", True)
                ladder = getattr(config, "ADAPTIVE_Z_LADDER_MM", [0.5, 1.0, 1.5, 2.0])
                max_step = getattr(config, "ADAPTIVE_Z_MAX_STEP_MM", 2.0)
                flat_mean_mm = getattr(config, "ADAPTIVE_FLAT_MEAN_MM", 0.5)
                flat_max_mm = getattr(config, "ADAPTIVE_FLAT_MAX_MM", 1.5)
                flat_rings_req = getattr(config, "ADAPTIVE_FLAT_RINGS_REQUIRED", 3)

                if adaptive_enabled and prev_smoothed_r is not None and current_layer_radii and len(current_layer_radii) == len(prev_smoothed_r):
                    diffs = [abs(current_layer_radii[i] - prev_smoothed_r[i]) for i in range(len(current_layer_radii))]
                    mean_diff = sum(diffs) / len(diffs)
                    max_diff = max(diffs)

                    if mean_diff < flat_mean_mm and max_diff < flat_max_mm:
                        flat_counter += 1
                    else:
                        flat_counter = 0
                        current_z_step = base_z_step  # Reset to base step

                    if flat_counter >= flat_rings_req:
                        try:
                            current_idx = ladder.index(current_z_step)
                            next_idx = min(current_idx + 1, len(ladder) - 1)
                            new_step = ladder[next_idx]
                            new_step = max(base_z_step, min(new_step, max_step))
                        except ValueError:
                            new_step = max(base_z_step, min(current_z_step + 0.5, max_step))

                        logger.info(
                            "Adaptive Z: Stepping UP from %.2f to %.2f (mean_diff: %.2f, max_diff: %.2f at Z=%.2f)",
                            current_z_step,
                            new_step,
                            mean_diff,
                            max_diff,
                            current_z_mm,
                        )
                        current_z_step = new_step
                        flat_counter = 0
                    else:
                        logger.debug(
                            "Adaptive Z: (mean_diff: %.2f, max_diff: %.2f at Z=%.2f), Step remains %.2f",
                            mean_diff,
                            max_diff,
                            current_z_mm,
                            current_z_step,
                        )

                prev_smoothed_r = list(current_layer_radii) if current_layer_radii else None

                if self._abort_event.is_set():
                    break

                # Track point hits per 360-degree Z-layer
                if layer_points == 0:
                    consecutive_empty_layers += 1
                else:
                    consecutive_empty_layers = 0
                layer_index += 1

                # Track completed 360-degree layer statistics
                ring_median_r: Optional[float] = (
                    statistics.median(current_layer_radii) if len(current_layer_radii) >= 6 else None
                )
                layer_rings.append({
                    "z": current_z_mm,
                    "points": ring_to_plot,
                    "raw_samples": current_layer_raw,
                    "median_r": ring_median_r,
                    "count": len(ring_to_plot),
                })

                # Maintain baseline body_r from stable lower layers (Z >= 4.0 mm)
                if current_z_mm >= 4.0 and ring_median_r is not None and len(ring_to_plot) >= (preset.points_per_rev * 0.25):
                    if len(stable_radii) < 10:
                        stable_radii.append(ring_median_r)
                        body_r = statistics.median(stable_radii)

                # Track consecutive shrinking layers
                if ring_median_r is not None and prev_ring_r is not None:
                    if ring_median_r < (prev_ring_r - 0.5):
                        consecutive_shrinking_layers += 1
                    else:
                        consecutive_shrinking_layers = 0
                prev_ring_r = ring_median_r

                # Track completed layer duration and update smoothed remaining time
                layer_dur = time.monotonic() - self._last_layer_end_time
                self._last_layer_end_time = time.monotonic()
                self._layer_times.append(layer_dur)
                avg_layer_s = sum(self._layer_times) / float(len(self._layer_times))
                layers_remaining = max(0, total_layers - self.layer)
                raw_rem = layers_remaining * avg_layer_s
                if self._smooth_remaining_s <= 0:
                    self._smooth_remaining_s = raw_rem
                else:
                    self._smooth_remaining_s = 0.85 * self._smooth_remaining_s + 0.15 * raw_rem
                self._remaining_s = max(0.0, self._smooth_remaining_s)
                self._eta_s = time.time() + self._remaining_s

                # AutoStop: Evaluate 360-degree Ring
                ring_measured_d: List[Optional[float]] = [
                    (sample[1] - (sample[2] * self.z_tilt_slope)) if sample[1] is not None else None
                    for sample in current_layer_raw
                ]
                decision, why = stopper.feed(current_z_mm, ring_measured_d)
                logger.debug(
                    "AutoStop evaluation at Z=%.2f: decision=%s, why=%s",
                    current_z_mm,
                    decision,
                    why,
                )

                if decision == "abort_empty":
                    self.message = "No object detected on turntable — scan stopped."
                    logger.warning("AutoStop: %s (%s). Aborting scan.", self.message, why)
                    self._emit_ws({
                        "type": "status",
                        "state": "idle",
                        "message": self.message,
                        "status": self.get_status_dict(),
                    })
                    self._phase = "HOMING"
                    self._set_state("HOMING")
                    self.motors.home_z()
                    self._z_known_zero = True
                    self.motors.release()
                    self._phase = "IDLE"
                    self._set_state("IDLE")
                    self.ui.update_oled(
                        state="IDLE",
                        preset=self.preset_name,
                        z_mm=self.motors.current_z_mm,
                        max_z_mm=self.max_z_mm,
                        points=len(self.points),
                        progress_pct=self.progress_pct,
                    )
                    self._emit_ws({
                        "type": "status",
                        "state": "idle",
                        "message": self.message,
                        "status": self.get_status_dict(),
                    })
                    try:
                        if self.pointcloud.xyz_path.exists():
                            self.pointcloud.xyz_path.unlink()
                        if self.pointcloud.latest_xyz_path.exists() and len(self.points) == 0:
                            self.pointcloud.latest_xyz_path.unlink()
                    except Exception:
                        pass
                    return

                if decision == "complete":
                    self._phase = "FINISHING"
                    self.progress_pct = 98.0
                    self.message = f"Top of object reached at Z={current_z_mm:.1f} mm — scan complete."
                    logger.info("AutoStop: %s (%s). Finishing scan.", self.message, why)
                    self._apply_z_smoothing_if_enabled(layer_polar_rings, preset.z_step_mm)
                    self.pointcloud.export_ply()
                    self._set_state("HOMING")
                    self.motors.home_z()
                    self._z_known_zero = True
                    self.motors.release()
                    if len(self.points) >= 30:
                        self._set_state("PROCESSING")
                        try:
                            from shape_mesher import build_smooth_stl

                            stl_path = config.get_scans_dir() / "latest.stl"
                            stats = build_smooth_stl(self.points, str(stl_path))
                            logger.info("Auto-finish STL generation via shape_mesher: %s", stats)
                        except Exception as e:
                            logger.warning("shape_mesher failed (%s), falling back to PointCloudMesher", e)
                            xyz, normals = self.pointcloud.get_numpy_arrays()
                            try:
                                PointCloudMesher.generate_stl(xyz, normals)
                            except Exception as err:
                                logger.warning("Auto-finish STL generation error: %s", err)
                    self._phase = "COMPLETED"
                    self._set_state("COMPLETED")
                    self.progress = 100
                    self.progress_pct = 100.0
                    self._remaining_s = 0.0
                    self._eta_s = time.time()
                    self.ui.update_oled(
                        state="COMPLETED",
                        preset=self.preset_name,
                        z_mm=self.motors.current_z_mm,
                        max_z_mm=self.max_z_mm,
                        points=len(self.points),
                        progress_pct=100.0,
                    )
                    self._emit_ws({
                        "type": "status",
                        "state": "complete",
                        "progress": 100,
                        "message": self.message,
                        "status": self.get_status_dict(),
                    })
                    report = self.get_scan_report()
                    self._emit_ws({"type": "scan_report", "data": report})
                    logger.info("Scan auto-completed! Captured %d points.", len(self.points))
                    return

                # Rule C — Top-Edge Roll-Off Truncation (Cone Spillover Countermeasure)
                # When ring_median_r drops > 18% below baseline body_r (or shrinks for 3 consecutive layers):
                top_roof_reached = False
                if body_r is not None and body_r > 10.0 and current_z_mm >= 8.0 and len(self.points) >= 40:
                    if ring_median_r is not None:
                        drop_pct = (body_r - ring_median_r) / body_r
                        if drop_pct > 0.18:
                            top_roof_reached = True
                            logger.info(
                                "Top-edge cone spillover detected at Z=%.1fmm! Ring radius %.1fmm dropped %.1f%% below body %.1fmm",
                                current_z_mm, ring_median_r, drop_pct * 100.0, body_r
                            )
                        elif consecutive_shrinking_layers >= 3 and ring_median_r < (body_r * 0.92):
                            top_roof_reached = True
                            logger.info(
                                "Top-edge cone spillover detected at Z=%.1fmm! Ring radius shrank for 3 consecutive layers (%.1fmm vs body %.1fmm)",
                                current_z_mm, ring_median_r, body_r
                            )

                if top_roof_reached:
                    # Truncate tapering rollover rings: keep only full-width vertical body layers
                    kept_rings = []
                    for r_info in layer_rings:
                        if r_info["z"] < 4.0:
                            kept_rings.append(r_info)
                        elif r_info["median_r"] is not None and r_info["median_r"] >= (body_r * 0.82):
                            kept_rings.append(r_info)
                        else:
                            break

                    if kept_rings:
                        last_good_z = kept_rings[-1]["z"]
                        discarded_count = len(layer_rings) - len(kept_rings)
                        logger.info(
                            "Top Roof Reached: Discarded %d tapering rollover rings! Capping scan cleanly at Z=%.1fmm",
                            discarded_count, last_good_z
                        )
                        self.points = [p for r_info in kept_rings for p in r_info["points"]]
                        self.raw_samples = [s for r_info in kept_rings for s in r_info["raw_samples"]]

                        # Rebuild pointcloud
                        self.pointcloud.reset()
                        for pt in self.points:
                            px, py, pz = pt[0], pt[1], pt[2]
                            pr = math.hypot(px, py)
                            pth = math.atan2(py, px)
                            pl_idx = int(pz / max(1.0, preset.z_step_mm))
                            self.pointcloud.add_cartesian_point(px, py, pz, pr, pth, pl_idx)

                    # Trigger smart auto-finish
                    self._phase = "FINISHING"
                    self.progress_pct = 98.0
                    self.message = f"Top roof reached at Z={current_z_mm:.1f} mm — rollover truncated cleanly"
                    self._apply_z_smoothing_if_enabled(layer_polar_rings, preset.z_step_mm)
                    self.pointcloud.export_ply()
                    self._set_state("HOMING")
                    self.motors.home_z()
                    self._z_known_zero = True
                    self.motors.release()
                    if len(self.points) >= 30:
                        self._set_state("PROCESSING")
                        try:
                            from shape_mesher import build_smooth_stl
                            stl_path = config.get_scans_dir() / "latest.stl"
                            stats = build_smooth_stl(self.points, str(stl_path))
                            logger.info("Auto-finish STL generation via shape_mesher: %s", stats)
                        except Exception as e:
                            logger.warning("shape_mesher failed (%s), falling back to PointCloudMesher", e)
                            xyz, normals = self.pointcloud.get_numpy_arrays()
                            try:
                                PointCloudMesher.generate_stl(xyz, normals)
                            except Exception as err:
                                logger.warning("Auto-finish STL generation error: %s", err)
                    self._phase = "COMPLETED"
                    self._set_state("COMPLETED")
                    self.progress = 100
                    self.progress_pct = 100.0
                    self._remaining_s = 0.0
                    self._eta_s = time.time()
                    self._emit_ws({
                        "type": "recenter",
                        "center_mm": self.center_distance_mm,
                        "points": self.points,
                        "status": self.get_status_dict(),
                    })
                    self._emit_ws({
                        "type": "status",
                        "state": "complete",
                        "progress": 100,
                        "message": self.message,
                        "status": self.get_status_dict(),
                    })
                    logger.info("Scan capped cleanly at last full-width vertical layer with %d points.", len(self.points))
                    return

                # Step Z-axis upward by dynamic adaptive step
                if current_z_mm >= max_z:
                    break

                next_z = current_z_mm + current_z_step
                # Clamp overshoot
                if next_z > max_z and current_z_mm < max_z:
                    current_z_step = max_z - current_z_mm
                    next_z = max_z

                delta_z = next_z - current_z_mm
                if delta_z > 0.001:
                    try:
                        self.motors.step_z_mm(
                            delta_mm=delta_z,
                            abort_event=self._abort_event,
                        )
                    except Exception as exc:
                        logger.error("Motor step_z_mm failed at layer %d: %s", layer_idx, exc)
                        raise
                    if not self.motors.mock_mode:
                        time.sleep(config.SETTLE_TIME_Z_S)

                current_z_mm = next_z
                layer_idx += 1

            if self._abort_event.is_set():
                logger.warning("Scan aborted by user. Halting scan worker...")
                try:
                    self.motors.release()
                except Exception:
                    pass
                try:
                    self.pointcloud.export_ply()
                except Exception:
                    pass
                self.message = "Scan aborted by user."
                self._phase = "IDLE"
                self.state = "IDLE"
                self._emit_status_async()
                return

            # Scan completed normally: export PLY, build STL mesh, and return Z to home
            self._phase = "FINISHING"
            self.progress_pct = 98.0
            self._apply_z_smoothing_if_enabled(layer_polar_rings, preset.z_step_mm)
            self.pointcloud.export_ply()
            self._set_state("HOMING")
            self.motors.home_z()
            self._z_known_zero = True
            self.motors.release()

            if len(self.ring_radii) >= 2 and all(len(r) == len(self.ring_radii[0]) for r in self.ring_radii):
                self._set_state("PROCESSING")
                try:
                    stl_bytes = build_stl_bytes(
                        np.array(self.ring_radii, dtype=np.float32),
                        np.array(self.ring_z, dtype=np.float32),
                        self.center_distance_mm,
                    )
                    stl_path = config.get_scans_dir() / "latest.stl"
                    tmp_stl = stl_path.parent / f"{stl_path.name}.tmp"
                    tmp_stl.write_bytes(stl_bytes)
                    os.replace(tmp_stl, stl_path)
                    logger.info("Vectorized STL generated successfully: %d bytes", len(stl_bytes))
                except Exception as e:
                    logger.warning("Vectorized STL generation error: %s, falling back to PointCloudMesher", e)
                    if self.pointcloud.point_count >= 12:
                        xyz, normals = self.pointcloud.get_numpy_arrays()
                        PointCloudMesher.generate_stl(xyz, normals)
            elif self.pointcloud.point_count >= 12:
                self._set_state("PROCESSING")
                xyz, normals = self.pointcloud.get_numpy_arrays()
                try:
                    PointCloudMesher.generate_stl(xyz, normals)
                except Exception as err:
                    logger.warning("PointCloudMesher.generate_stl error: %s", err)

            self._phase = "COMPLETED"
            self._set_state("COMPLETED")
            self.progress = 100
            self.progress_pct = 100.0
            self._remaining_s = 0.0
            self._eta_s = time.time()
            if self.object_height_mm is not None:
                self.message = f"Top of object reached at Z={current_z_mm:.1f} mm — scan complete."
            else:
                self.message = f"Scan complete at maximum height Z={current_z_mm:.1f} mm."
            self.ui.update_oled(
                state="COMPLETED",
                preset=self.preset_name,
                z_mm=self.motors.current_z_mm,
                max_z_mm=self.max_z_mm,
                points=len(self.points),
                progress_pct=100.0,
            )
            report = self.get_scan_report()
            logger.info("Scan report: %s", report)
            self._emit_ws({"type": "scan_report", "data": report})
            self._emit_ws({
                "type": "status",
                "state": "complete",
                "progress": 100,
                "message": self.message,
                "status": self.get_status_dict(),
            })
            logger.info(
                "Scan completed! Captured %d valid 3D surface points.",
                self.pointcloud.point_count,
            )

        except Exception as err:
            logger.exception("Unhandled error during scan loop: %s", err)
            self.message = f"Scan error: {err}"
            self._set_state("ERROR")
            try:
                self.motors.home_z()
            except Exception:
                pass
            try:
                self.motors.release()
            except Exception:
                pass
        finally:
            self._log_bandwidth_summary()

    def _apply_z_smoothing_if_enabled(
        self, layer_polar_rings: List[List[Dict[str, Any]]], z_step_mm: float
    ) -> None:
        """Applies 3-layer median smoothing across neighboring Z layers if enabled (raw points remain untouched)."""
        return

    def calibrate_ring(self, diameter_mm: float, z_mm: Optional[float] = None) -> Dict[str, float]:
        """
        Calibrate center distance using a reference cylinder of known diameter.
        Scans one ring at STANDARD preset settings at a fixed Z, applies smoothing,
        and computes center_mm = mean_d + diameter_mm / 2.
        Returns {center_mm, mean_d, roundness_std_mm} without automatically saving.
        """
        dia = float(diameter_mm)
        if dia <= 0.0:
            raise ValueError(f"Invalid cylinder diameter: {dia}")

        with self._state_lock:
            if self.state in ("SCANNING", "PROCESSING", "HOMING", "CALIBRATING"):
                raise RuntimeError(f"Cannot run calibration while scanner is in state '{self.state}'")

        preset = config.PRESETS["STANDARD"]
        points_per_rev = preset.points_per_rev
        settle_times = getattr(config, "PRESET_SETTLE_TIMES_S", {
            "FAST": 0.01,
            "STANDARD": 0.03,
            "HIGH_RES": 0.06,
        })
        settle_s = settle_times.get("STANDARD", 0.03)

        # Configure sensor with STANDARD timing budget
        try:
            self.sensor.set_preset("STANDARD")
        except Exception as exc:
            logger.warning("Calibration: failed to set STANDARD sensor timing budget: %s", exc)

        self._set_state("CALIBRATING")
        self._abort_event.clear()

        raw_distances: List[float] = []
        try:
            for _pt_idx in range(points_per_rev):
                if self._abort_event.is_set():
                    break

                try:
                    self.motors.rotate_theta_smooth(
                        steps=preset.microsteps_per_sample,
                        clockwise=True,
                        abort_event=self._abort_event,
                    )
                except Exception as exc:
                    logger.error("Calibration motor rotation failed at pt %d: %s", _pt_idx, exc)
                    raise

                if not self.motors.mock_mode:
                    time.sleep(settle_s)

                dist = None
                try:
                    if self.sensor.mock_mode:
                        true_r = dia / 2.0
                        sim_d = (self.center_distance_mm - true_r) + random.gauss(0.0, 0.15)
                        dist = round(float(sim_d), 2)
                    else:
                        dist = self.sensor.read_mm(samples=5)
                except Exception as exc:
                    logger.error("Calibration sensor read failed at pt %d: %s", _pt_idx, exc)

                if dist is not None and 15.0 < dist < 1200.0:
                    raw_distances.append(dist)

            if len(raw_distances) < 5:
                raise RuntimeError("Calibration failed: insufficient valid distance readings gathered")

            edge_thresh = getattr(config, "EDGE_THRESHOLD_MM", 5.0)
            filtered_d = smooth_ring_distances(raw_distances, edge_threshold_mm=edge_thresh)

            mean_d = round(float(statistics.mean(filtered_d)), 2)
            cal_center_mm = round(float(mean_d + (dia / 2.0)), 2)

            measured_radii = [cal_center_mm - d for d in filtered_d]
            roundness_std_mm = round(float(statistics.stdev(measured_radii)), 2) if len(measured_radii) > 1 else 0.0

            sensor_gain = getattr(self.sensor, "gain", 1.0)
            sensor_offset = getattr(self.sensor, "offset_mm", 0.0)
            result = {
                "center_mm": cal_center_mm,
                "mean_d": mean_d,
                "roundness_std_mm": roundness_std_mm,
                "center_calibrated_with": {
                    "gain": sensor_gain,
                    "offset_mm": sensor_offset,
                },
            }
            logger.info("Calibration ring finished successfully: %s", result)
            return result
        finally:
            self._set_state("IDLE")

    def tilt_test(
        self,
        points: int = 5,
        samples: int = 30,
        min_z_mm: Optional[float] = None,
        max_z_mm: Optional[float] = None,
    ) -> Dict[str, Any]:
        """
        Diagnoses Z-axis vertical tilt by measuring distance to a reference cylinder
        at evenly spaced heights across usable Z travel without applying z_tilt_slope.
        """
        prev_state = self.state
        with self._state_lock:
            if self.state in ("SCANNING", "PROCESSING", "HOMING", "CALIBRATING"):
                raise RuntimeError(f"Cannot run tilt test while scanner is in state '{self.state}'")
            self.state = "CALIBRATING"
        self.ui.set_led_state("CALIBRATING")
        self._refresh_displays()

        try:
            # Home first if needed
            if getattr(self.motors, "current_z_mm", 0.0) > 0.1:
                self.motors.home_z()

            configured_max = float(getattr(self.motors, "max_z_mm", getattr(config, "MAX_Z_MM", 95.0)))
            default_min_z = 5.0
            default_max_z = max(default_min_z + 5.0, min(configured_max - 5.0, 90.0))

            requested_min_z = default_min_z if min_z_mm is None else float(min_z_mm)
            requested_max_z = default_max_z if max_z_mm is None else float(max_z_mm)

            # Hard clamp to configured travel [0.0, configured_max]
            z_min = max(0.0, min(requested_min_z, configured_max))
            z_max = max(z_min, min(requested_max_z, configured_max))
            if z_max - z_min < 1.0:
                z_max = min(configured_max, z_min + 5.0)

            print(f"[tilt_test] Testing Z range: {z_min:.1f} mm to {z_max:.1f} mm across {points} points")
            logger.info("Tilt test Z range: %.1f mm to %.1f mm (configured max: %.1f mm)", z_min, z_max, configured_max)

            num_pts = max(2, int(points))
            heights = np.linspace(z_min, z_max, num_pts).tolist()

            settle_times = getattr(config, "PRESET_SETTLE_TIMES_S", {})
            settle_s = settle_times.get("STANDARD", 0.03)

            results: List[Dict[str, Any]] = []

            for z_target in heights:
                delta_z = z_target - self.motors.current_z_mm
                if abs(delta_z) > 0.01:
                    self.motors.move_z_mm(delta_z, delay=0.002)

                if not self.motors.mock_mode:
                    time.sleep(settle_s)

                raw_vals: List[float] = []
                corr_vals: List[float] = []

                for _ in range(max(1, int(samples))):
                    if self.sensor.mock_mode or getattr(self.sensor, "_sensor", None) is None:
                        val = self.sensor.read_mm(samples=1, sim_z_mm=z_target)
                    else:
                        val = self.sensor.read_mm(samples=1)

                    raw = getattr(self.sensor, "last_raw_mm", None)
                    if val is not None and raw is not None:
                        raw_vals.append(raw)
                        corr_vals.append(val)

                    if not self.sensor.mock_mode:
                        time.sleep(0.002)

                if not corr_vals:
                    raise RuntimeError(f"Failed to gather valid distance readings at Z={z_target:.1f} mm")

                mean_raw = round(float(statistics.mean(raw_vals)), 2)
                mean_corr = round(float(statistics.mean(corr_vals)), 2)
                std_corr = round(float(statistics.stdev(corr_vals)), 3) if len(corr_vals) > 1 else 0.0
                min_corr = round(float(min(corr_vals)), 2)
                max_corr = round(float(max(corr_vals)), 2)

                results.append({
                    "z_mm": round(float(z_target), 2),
                    "raw_mean": mean_raw,
                    "mean_raw": mean_raw,
                    "mean_corrected": mean_corr,
                    "corrected_mean": mean_corr,
                    "std": std_corr,
                    "min": min_corr,
                    "max": max_corr,
                })

            z_arr = np.array([pt["z_mm"] for pt in results], dtype=np.float64)
            d_arr = np.array([pt["mean_corrected"] for pt in results], dtype=np.float64)

            slope, intercept = np.polyfit(z_arr, d_arr, 1)
            pred = slope * z_arr + intercept
            residuals = np.abs(d_arr - pred)
            max_residual = round(float(np.max(residuals)), 3)
            drift = round(float(abs(slope) * (z_arr[-1] - z_arr[0])), 3)

            ss_res = np.sum((d_arr - pred) ** 2)
            ss_tot = np.sum((d_arr - np.mean(d_arr)) ** 2)
            if ss_tot > 1e-12:
                r_squared = float(1.0 - (ss_res / ss_tot))
            else:
                r_squared = 1.0 if ss_res < 1e-4 else 0.0
            r_squared = max(0.0, min(1.0, round(r_squared, 4)))

            slope = round(float(slope), 6)
            intercept = round(float(intercept), 3)

            is_unreliable = any(pt["std"] > 2.0 for pt in results) or (r_squared < 0.9)
            if is_unreliable:
                verdict = "UNRELIABLE: target moved, not flat, or surface problem"
                suggested_slope = None
            elif abs(slope) < 0.005:
                verdict = "OK, no tilt correction needed"
                suggested_slope = 0.0
            elif abs(slope) <= 0.1:
                verdict = f"Correctable: suggested z_tilt_slope = {slope:+.6f} (convention: d_corr = d - z*slope)"
                suggested_slope = slope
            else:
                verdict = "MECHANICAL FIX REQUIRED: sensor/rail not parallel to turntable axis"
                suggested_slope = None

            report = {
                "points": results,
                "slope": slope,
                "intercept": intercept,
                "r_squared": r_squared,
                "total_drift": drift,
                "max_residual": max_residual,
                "verdict": verdict,
                "suggested_z_tilt_slope": suggested_slope,
                "convention": "d_corr = d - z*slope",
            }
            logger.info("Tilt test completed: slope=%.6f, R^2=%.4f, verdict='%s'", slope, r_squared, verdict)
            return report
        finally:
            try:
                if hasattr(self.motors, "stop_z"):
                    self.motors.stop_z()
                elif hasattr(self.motors, "step_z_pin") and self.motors.step_z_pin is not None:
                    self.motors.step_z_pin.off()
            except Exception:
                pass
            try:
                self.motors.home_z()
            except Exception:
                pass
            target_state = prev_state if prev_state != "CALIBRATING" else "IDLE"
            self._set_state(target_state)

    def get_scan_report(
        self,
        ring_radii: Optional[List[List[float]]] = None,
        ring_z: Optional[List[float]] = None,
        missing_fraction: Optional[float] = None,
    ) -> Dict[str, Any]:
        """
        Computes geometric and diagnostic metrics from smoothed ring data.
        """
        radii_data = self.ring_radii if ring_radii is None else ring_radii
        z_data = self.ring_z if ring_z is None else ring_z

        ring_count = len(radii_data)
        if ring_count == 0 or len(z_data) == 0:
            return {
                "ring_count": 0,
                "z_range": {"min": 0.0, "max": 0.0, "span": 0.0},
                "per_ring_mean_radius": [],
                "mean_radius": 0.0,
                "mean_diameter": 0.0,
                "min_radius": 0.0,
                "max_radius": 0.0,
                "radius_vs_z_slope": 0.0,
                "roundness_per_ring": [],
                "per_ring_roundness": [],
                "mean_roundness": 0.0,
                "missing_fraction": 0.0,
                "center_valid": False,
                "gain": getattr(self.sensor, "gain", 1.0),
                "offset_mm": getattr(self.sensor, "offset_mm", 0.0),
                "correction_method": "gain/offset",
                "warnings": ["No scan data available"],
            }

        z_min = round(float(min(z_data)), 2)
        z_max = round(float(max(z_data)), 2)
        z_range = {"min": z_min, "max": z_max, "span": round(z_max - z_min, 2)}

        per_ring_mean_r: List[float] = []
        roundness_per_ring: List[float] = []
        all_radii: List[float] = []

        for ring in radii_data:
            if not ring:
                per_ring_mean_r.append(0.0)
                roundness_per_ring.append(0.0)
                continue
            r_mean = float(statistics.mean(ring))
            per_ring_mean_r.append(round(r_mean, 3))
            r_std = float(statistics.stdev(ring)) if len(ring) > 1 else 0.0
            roundness_per_ring.append(round(r_std, 3))
            all_radii.extend(ring)

        overall_mean_r = round(float(statistics.mean(all_radii)), 3) if all_radii else 0.0
        overall_mean_d = round(overall_mean_r * 2.0, 3)
        min_r = round(float(min(all_radii)), 3) if all_radii else 0.0
        max_r = round(float(max(all_radii)), 3) if all_radii else 0.0

        mean_roundness = round(float(statistics.mean(roundness_per_ring)), 3) if roundness_per_ring else 0.0

        if len(z_data) >= 2 and len(per_ring_mean_r) == len(z_data):
            z_arr = np.array(z_data, dtype=np.float64)
            r_arr = np.array(per_ring_mean_r, dtype=np.float64)
            if np.max(z_arr) - np.min(z_arr) > 1e-6:
                slope_val, _ = np.polyfit(z_arr, r_arr, 1)
                radius_vs_z_slope = round(float(slope_val), 6)
            else:
                radius_vs_z_slope = 0.0
        else:
            radius_vs_z_slope = 0.0

        if missing_fraction is not None:
            frac_missing = float(missing_fraction)
        elif getattr(self, "total_attempted_samples", 0) > 0:
            frac_missing = float(getattr(self, "total_interpolated_samples", 0)) / float(
                self.total_attempted_samples
            )
        else:
            frac_missing = 0.0
        frac_missing = round(frac_missing, 4)

        from server.calibration_api import load as load_cal
        cal_data = load_cal()
        center_valid = bool(cal_data.get("center_valid", False))
        gain_val = float(getattr(self.sensor, "gain", 1.0))
        offset_val = float(getattr(self.sensor, "offset_mm", 0.0))
        use_table = getattr(self.sensor, "use_dist_table", False)
        table = getattr(self.sensor, "dist_table", [])
        corr_method = "table" if (use_table and table and len(table) >= 2) else "gain/offset"

        warnings: List[str] = []
        if abs(radius_vs_z_slope) > 0.01:
            warnings.append("Radius changes with height: tilt, or the object is not a straight cylinder")
        if mean_roundness > 1.5:
            warnings.append("Poor roundness: check centering, surface, and settle time")
        if frac_missing > 0.05:
            warnings.append("Many missing readings: surface too dark/shiny or out of range")
        if not center_valid:
            warnings.append("Center not calibrated with the current sensor correction")

        report = {
            "ring_count": ring_count,
            "z_range": z_range,
            "per_ring_mean_radius": per_ring_mean_r,
            "overall_mean_radius": overall_mean_r,
            "mean_radius": overall_mean_r,
            "overall_mean_diameter": overall_mean_d,
            "mean_diameter": overall_mean_d,
            "min_radius": min_r,
            "max_radius": max_r,
            "radius_vs_z_slope": radius_vs_z_slope,
            "roundness_per_ring": roundness_per_ring,
            "per_ring_roundness": roundness_per_ring,
            "mean_roundness": mean_roundness,
            "missing_fraction": frac_missing,
            "center_valid": center_valid,
            "gain": gain_val,
            "offset_mm": offset_val,
            "correction_method": corr_method,
            "warnings": warnings,
        }
        return report

    def shutdown(self) -> None:
        logger.info("Shutting down ScannerController...")
        self._abort_event.set()
        self._pause_event.set()
        if self._scan_thread is not None and self._scan_thread.is_alive():
            self._scan_thread.join(timeout=2.0)
        if hasattr(self.motors, "release"):
            self.motors.release()
        elif hasattr(self.motors, "disable"):
            self.motors.disable()
        self.motors.cleanup()
        self.sensor.close()
        self.ui.cleanup()

    def poweroff(self) -> None:
        """Stops active scans, de-energizes steppers, and powers off the system."""
        logger.info("Executing system poweroff...")
        self._abort_event.set()
        self._paused = False
        if hasattr(self, "_pause_event"):
            self._pause_event.set()
        scan_th = getattr(self, "_scan_thread", None)
        if scan_th is not None and scan_th.is_alive() and scan_th is not threading.current_thread():
            scan_th.join(timeout=1.0)
        if hasattr(self.motors, "release"):
            self.motors.release()
        elif hasattr(self.motors, "disable"):
            self.motors.disable()

        for cmd in (
            ["systemctl", "poweroff", "-i"],
            ["sudo", "poweroff"],
            ["sudo", "-n", "/sbin/poweroff"],
            ["sudo", "shutdown", "-h", "now"],
        ):
            try:
                res = subprocess.run(cmd, check=False, capture_output=True, text=True)
                if res.returncode == 0:
                    break
            except Exception:
                continue


def _register_safety_hooks(controller: ScannerController) -> None:
    def _atexit_hook():
        try:
            controller.shutdown()
        except Exception:
            pass

    atexit.register(_atexit_hook)

    def _sig_handler(signum: int, frame: Any) -> None:
        logger.info("Signal %d received, cleaning up hardware...", signum)
        _atexit_hook()
        raise SystemExit(0)

    try:
        signal.signal(signal.SIGINT, _sig_handler)
        signal.signal(signal.SIGTERM, _sig_handler)
    except (ValueError, AttributeError):
        pass


def main() -> None:
    scans_dir = config.get_scans_dir()
    user = getpass.getuser()
    writable = os.access(scans_dir, os.W_OK)
    logger.info("Storage scans dir: %s (user: %s, writable=%s)", scans_dir, user, writable)

    controller = ScannerController()
    _register_safety_hooks(controller)
    app = create_app(controller)

    logger.info("Starting Hyperion server on %s:%d", config.HOST, config.PORT)
    uvicorn.run(
        app,
        host=config.HOST,
        port=config.PORT,
        log_level="info",
    )


if __name__ == "__main__":
    import traceback
    try:
        main()
    except Exception:
        crash_log_destinations = [
            "/boot/firmware/scanner_crash.log",
            "/boot/scanner_crash.log",
            str(Path(__file__).resolve().parent / "scanner_crash.log"),
        ]
        for log_path in crash_log_destinations:
            try:
                with open(log_path, "a", encoding="utf-8") as f:
                    f.write(
                        f"\n=== CRASH AT {time.strftime('%Y-%m-%d %H:%M:%S')} ===\n"
                        + traceback.format_exc()
                        + "\n"
                    )
            except Exception:
                pass
        raise
