"""

from __future__ import annotations
Global Hardware, Kinematic, and Calibration Configuration for Hyperion 3D
Target Platform: Raspberry Pi 4 / 5 (Raspberry Pi OS Lite 64-bit Bookworm / Trixie)
Pin Numbering: Broadcom (BCM)
"""

import getpass
import logging
import os
import struct
import tempfile
from pathlib import Path
from typing import Any, Dict, Optional

import numpy as np

logger = logging.getLogger("scanner.config")

# ==============================================================================
# 1. BASE PATHS & CONFIGURATION LOADING
# ==============================================================================
BASE_DIR: Path = Path(__file__).resolve().parent

# Optional config.yaml loader
CONFIG_YAML_PATH: Path = Path(os.environ.get("HYPERION_CONFIG_FILE", str(BASE_DIR / "config.yaml")))
_yaml_cfg: Dict[str, Any] = {}
if CONFIG_YAML_PATH.is_file():
    try:
        import yaml
        with open(CONFIG_YAML_PATH, "r", encoding="utf-8") as f:
            _yaml_cfg = yaml.safe_load(f) or {}
    except Exception:
        _yaml_cfg = {}

_hw = _yaml_cfg.get("hardware", {})
_kin = _yaml_cfg.get("kinematics", {})
_net = _yaml_cfg.get("network", {})
_sto = _yaml_cfg.get("storage", {})
_auth = _yaml_cfg.get("auth", {})

# Standard storage paths
def get_scans_dir() -> Path:
    """
    Returns a guaranteed writable Path for scan files (STL/XYZ/PLY).
    Resolves in fallback order:
      1. HYPERION_SCANS_DIR or SCANS_DIR or config.yaml storage.scans_dir or /var/lib/hyperion/scans
      2. <project>/scans (BASE_DIR / "scans")
      3. tempfile.gettempdir()/hyperion_scans
    Creates directory with mode 0o775 if missing, checks os.access(..., os.W_OK),
    and falls back with a WARNING log if not writable.
    """
    candidates: list[Path] = []

    # Check if a test monkeypatched or assigned a custom SCAN_OUTPUT_DIR
    current_val = globals().get("SCAN_OUTPUT_DIR")
    if current_val is not None:
        p_curr = Path(current_val)
        if (
            p_curr != (BASE_DIR / "scans")
            and p_curr != (Path(tempfile.gettempdir()) / "hyperion_scans")
            and str(p_curr) != "/var/lib/hyperion/scans"
        ):
            candidates.append(p_curr)

    configured_path = os.environ.get(
        "HYPERION_SCANS_DIR",
        os.environ.get("SCANS_DIR", _sto.get("scans_dir", "/var/lib/hyperion/scans")),
    )
    candidates.append(Path(configured_path))
    candidates.append(BASE_DIR / "scans")
    candidates.append(Path(tempfile.gettempdir()) / "hyperion_scans")

    seen = set()
    user = getpass.getuser()
    for cand in candidates:
        cand_str = str(cand)
        if cand_str in seen:
            continue
        seen.add(cand_str)
        try:
            os.makedirs(cand, mode=0o775, exist_ok=True)
            if os.access(cand, os.W_OK):
                resolved = cand.resolve()
                globals()["SCAN_OUTPUT_DIR"] = resolved
                return resolved
            logger.warning(
                "Configured scans directory %s is not writable (user=%s). Falling back.",
                cand,
                user,
            )
        except OSError as e:
            logger.warning(
                "Could not create/access scans directory %s (%s). Falling back.",
                cand,
                e,
            )

    fallback = (Path(tempfile.gettempdir()) / "hyperion_scans").resolve()
    try:
        os.makedirs(fallback, mode=0o775, exist_ok=True)
    except Exception:
        pass
    globals()["SCAN_OUTPUT_DIR"] = fallback
    return fallback


SCAN_OUTPUT_DIR: Path = get_scans_dir()
logger.info(
    "Storage scans dir: %s (user: %s, writable=%s)",
    SCAN_OUTPUT_DIR,
    getpass.getuser(),
    os.access(SCAN_OUTPUT_DIR, os.W_OK),
)

HOST: str = os.environ.get("HOST", _net.get("host", "0.0.0.0"))
PORT: int = int(os.environ.get("PORT", str(_net.get("port", 80))))
HOTSPOT_IP: str = _net.get("hotspot_ip", "10.42.0.1")
HOTSPOT_SSID: str = _net.get("hotspot_ssid", "Hyperion-3D")
HOTSPOT_SUBNET: str = _net.get("hotspot_subnet", "10.42.0.1/24")

# Retention and Storage Thresholds
RETENTION_DAYS: float = float(os.environ.get("RETENTION_DAYS", _sto.get("retention_days", 10)))
RETENTION_MAX_SCANS: int = int(os.environ.get("RETENTION_MAX_SCANS", _sto.get("retention_max_scans", 30)))
DISK_MIN_FREE_PCT: float = float(os.environ.get("DISK_MIN_FREE_PCT", _sto.get("disk_min_free_pct", 15.0)))

# API Authentication (Optional PIN or Token for Mutating Routes)
API_TOKEN: str = os.environ.get("HYPERION_API_TOKEN", _auth.get("api_token", "")).strip()
API_PIN: str = os.environ.get("HYPERION_PIN", _auth.get("pin", "")).strip()

# ==============================================================================
# 2. GPIO PINOUT SPECIFICATION (BCM NUMBERING)
# ==============================================================================
# Driver 1: Turntable Motor (Theta-Axis - Object Rotation)
PIN_STEP_THETA: int = 17  # Physical Pin 11
PIN_DIR_THETA: int = 27   # Physical Pin 13

# Driver 2: Linear Rail Motor (Z-Axis - Sensor Vertical Lift)
PIN_STEP_Z: int = 22      # Physical Pin 15
PIN_DIR_Z: int = 23       # Physical Pin 16

# Stepper Driver Enable Pins (Active-LOW: LOW=Enabled, HIGH=Disabled for A4988/DRV8825)
PIN_ENABLE_THETA: Optional[int] = (
    int(os.environ["PIN_ENABLE_THETA"])
    if "PIN_ENABLE_THETA" in os.environ
    else _hw.get("pin_enable_theta")
)
PIN_ENABLE_Z: Optional[int] = (
    int(os.environ["PIN_ENABLE_Z"])
    if "PIN_ENABLE_Z" in os.environ
    else _hw.get("pin_enable_z")
)
PIN_ENABLE: Optional[int] = (
    int(os.environ["PIN_ENABLE"])
    if "PIN_ENABLE" in os.environ
    else _hw.get("pin_enable")
)

# Shared I2C Bus 1
I2C_BUS_ID: int = 1
PIN_I2C_SDA: int = 2      # Physical Pin 3
PIN_I2C_SCL: int = 3      # Physical Pin 5
I2C_ADDR_VL53L0X: int = 0x29
I2C_ADDR_SSD1306: int = 0x3C

# Physical Control Panel Buttons (Active LOW, Internal Pull-Ups Enabled)
PIN_BTN_MENU: int = 5     # Physical Pin 29 (Cycle Presets / Menu)
PIN_BTN_START: int = 6    # Physical Pin 31 (Start / Pause Scan / Power Off)
PIN_BTN_STOP: int = 13    # Physical Pin 33 (Emergency Stop & Z-Home / Back)
BUTTON_BOUNCE_TIME_S: float = 0.05

# 3-Pin Bicolor Status LED (Red: GPIO 24 / Pin 18, Green: GPIO 25 / Pin 22)
PIN_LED_RED: int = 24     # Physical Pin 18 (Scanning / Busy / Shutdown)
PIN_LED_GREEN: int = 25   # Physical Pin 22 (Idle / Complete)
LED_ACTIVE_HIGH: bool = True
LED_USE_PWM: bool = False
LED_PWM_DUTY_RED: float = 0.50
LED_PWM_DUTY_GREEN: float = 0.50

# ==============================================================================
# 3. STEPPER DRIVER & KINEMATICS CONFIGURATION
# ==============================================================================
# Driver type: "A4988" or "DRV8825"
STEPPER_DRIVER_TYPE: str = os.environ.get("STEPPER_DRIVER_TYPE", _hw.get("stepper_driver_type", "A4988")).upper()

# Default microstepping:
# A4988: MS1=H, MS2=H, MS3=H -> 1/16 (16 microsteps)
# DRV8825: MODE0=H, MODE1=H, MODE2=H -> 1/32 (32 microsteps); MODE2=H only -> 1/16
if "microsteps" in _hw:
    MICROSTEPS: int = int(_hw["microsteps"])
elif STEPPER_DRIVER_TYPE == "DRV8825":
    MICROSTEPS = int(os.environ.get("MICROSTEPS", "32"))
else:
    MICROSTEPS = int(os.environ.get("MICROSTEPS", "16"))

STEPS_PER_REV: int = int(_hw.get("steps_per_rev", 200))
LEAD_SCREW_MM_PER_REV: float = float(_hw.get("lead_screw_pitch_mm", 2.0))
GEAR_RATIO: float = float(_hw.get("gear_ratio", 1.0))

# Dynamic kinematic calculations:
MICROSTEPS_PER_REV: int = STEPS_PER_REV * MICROSTEPS
STEPS_PER_MM_Z: int = int(round((STEPS_PER_REV * MICROSTEPS) / LEAD_SCREW_MM_PER_REV))
STEPS_PER_DEG_THETA: float = float(STEPS_PER_REV * MICROSTEPS) / (360.0 * GEAR_RATIO)

# Safe Z-Axis Travel Limits
MIN_Z_MM: float = float(_kin.get("min_z_mm", 0.0))
MAX_Z_MM: float = float(_kin.get("max_z_mm", 95.0))
Z_MAX: float = MAX_Z_MM
MAX_Z_STEPS: int = int(round(MAX_Z_MM * STEPS_PER_MM_Z))
MAX_ALLOWED_Z_MM: float = MAX_Z_MM
DEFAULT_SCAN_HEIGHT_MM: float = MAX_Z_MM

# Pre-scan height probe configuration
PROBE_CUTOFF_MM: float = float(_kin.get("probe_cutoff_mm", 168.0))
PROBE_STEP_MM: float = float(_kin.get("probe_step_mm", 1.0))
PROBE_CONFIRM_COUNT: int = int(_kin.get("probe_confirm_count", 3))
PROBE_MARGIN_MM: float = float(_kin.get("probe_margin_mm", 2.0))
PROBE_TIMEOUT_S: float = float(_kin.get("probe_timeout_s", 60.0))
probe_cutoff_mm: float = PROBE_CUTOFF_MM
probe_step_mm: float = PROBE_STEP_MM
probe_confirm_count: int = PROBE_CONFIRM_COUNT
probe_margin_mm: float = PROBE_MARGIN_MM
probe_timeout_s: float = PROBE_TIMEOUT_S

# Direction polarity flags
THETA_DIR_CW: bool = True
Z_DIR_UP: bool = True
Z_DIR_DOWN: bool = not Z_DIR_UP

# Pulse widths and mechanical settling times (in seconds)
STEP_PULSE_HIGH_S: float = 0.00045
STEP_PULSE_LOW_S: float = 0.00045
Z_STEP_PULSE_HIGH_S: float = 0.00060
Z_STEP_PULSE_LOW_S: float = 0.00060
Z_STEP_DELAY_S: float = 0.0012
SETTLE_TIME_THETA_S: float = 0.012
SETTLE_TIME_Z_S: float = 0.050

# ==============================================================================
# 4. SENSOR CALIBRATION & GEOMETRIC PIPELINE CONSTANTS
# ==============================================================================
# Calibrated horizontal distance (in mm) from VL53L0X sensor lens to turntable center axis
R_CENTER_MM: float = float(_kin.get("center_distance_mm", 168.0))
CENTER_DISTANCE_MM: float = R_CENTER_MM

# Vertical rail tilt compensation constant (mm of distance shift per mm of Z height)
Z_TILT_SLOPE: float = float(_kin.get("z_tilt_slope", 0.0))

# Valid distance filtering bounds
MIN_VALID_DIST_MM: float = float(_kin.get("min_valid_dist_mm", 20.0))
MAX_VALID_DIST_MM: float = float(_kin.get("max_valid_dist_mm", 230.0))

# Turntable and Object Radius Specifications (120 mm platter)
TURNTABLE_DIAMETER_MM: float = float(_kin.get("turntable_diameter_mm", 120.0))
TURNTABLE_RADIUS_MM: float = TURNTABLE_DIAMETER_MM / 2.0
MAX_OBJECT_RADIUS_MM: float = float(_kin.get("max_object_radius_mm", 58.0))
MIN_OBJECT_RADIUS_MM: float = float(_kin.get("min_object_radius_mm", 3.0))

# Auto-Stop Configuration Constants
AUTOSTOP_MIN_R_MM: float = float(_kin.get("autostop_min_r_mm", MIN_OBJECT_RADIUS_MM))
AUTOSTOP_MAX_R_MM: float = float(_kin.get("autostop_max_r_mm", MAX_OBJECT_RADIUS_MM))
AUTOSTOP_MIN_HITS: int = int(_kin.get("autostop_min_hits", 5))
AUTOSTOP_MIN_HIT_FRAC: float = float(_kin.get("autostop_min_hit_frac", 0.05))
AUTOSTOP_TOP_EMPTY: int = int(_kin.get("autostop_top_empty", 3))
AUTOSTOP_START_EMPTY: int = int(_kin.get("autostop_start_empty", 2))
AUTOSTOP_FLAT_TOP: bool = bool(_kin.get("autostop_flat_top", False))
AUTOSTOP_SPILL_FRAC: float = float(_kin.get("autostop_spill_frac", 0.6))
AUTOSTOP_PLATEAU_RINGS: int = int(_kin.get("autostop_plateau_rings", 8))
AUTOSTOP_PLATEAU_TOL: float = float(_kin.get("autostop_plateau_tol", 0.08))

# Default Calibration Dictionary
DEFAULT_CALIBRATION: Dict[str, Any] = {
    "center_mm": CENTER_DISTANCE_MM,
    "min_mm": MIN_VALID_DIST_MM,
    "max_mm": MAX_VALID_DIST_MM,
    "max_spread_mm": 25.0,
    "z_tilt_slope": Z_TILT_SLOPE,
    "dist_table": [],
    "gain": 0.9529,
    "offset_mm": -14.945,
    "enabled": True,
    "use_dist_table": False,
    "center_calibrated_with": {"gain": 0.9529, "offset_mm": -14.945},
    "center_valid": True,
    "turntable_diameter_mm": TURNTABLE_DIAMETER_MM,
    "max_object_radius_mm": MAX_OBJECT_RADIUS_MM,
    "min_object_radius_mm": MIN_OBJECT_RADIUS_MM,
}

# ToF Sampling and Calibration Offset (OFFSET_MM set to 0.0; linear gain/offset applied in read_mm)
OFFSET_MM: float = 0.0
SENSOR_MEDIAN_SAMPLES: int = 5
SENSOR_TIMING_BUDGET_US: int = 66000

# Point Cloud Ring & Z-Layer Smoothing
EDGE_THRESHOLD_MM: float = float(_kin.get("edge_threshold_mm", 5.0))
SMOOTHING_ENABLED: bool = bool(_kin.get("smoothing_enabled", True))
Z_SMOOTHING_ENABLED: bool = bool(_kin.get("z_smoothing_enabled", False))

# Adaptive Z-Stepping Configuration
ADAPTIVE_Z_ENABLED: bool = bool(_kin.get("adaptive_z_enabled", True))
ADAPTIVE_Z_MAX_STEP_MM: float = float(_kin.get("adaptive_z_max_step_mm", 2.0))
ADAPTIVE_Z_LADDER_MM: list[float] = [float(x) for x in _kin.get("adaptive_z_ladder_mm", [0.5, 1.0, 1.5, 2.0])]
ADAPTIVE_FLAT_MEAN_MM: float = float(_kin.get("adaptive_flat_mean_mm", 0.5))
ADAPTIVE_FLAT_MAX_MM: float = float(_kin.get("adaptive_flat_max_mm", 1.5))
ADAPTIVE_FLAT_RINGS_REQUIRED: int = int(_kin.get("adaptive_flat_rings_required", 3))

PRESET_TIMING_BUDGETS_US: Dict[str, int] = {
    "FAST": 33000,
    "STANDARD": 66000,
    "HIGH_RES": 100000,
}

PRESET_SETTLE_TIMES_S: Dict[str, float] = {
    "FAST": 0.01,
    "STANDARD": 0.03,
    "HIGH_RES": 0.06,
}

PRESET_SAMPLES: Dict[str, int] = {
    "FAST": 3,
    "STANDARD": 5,
    "HIGH_RES": 5,
}

# ==============================================================================
# 5. SCANNING PRESETS
# ==============================================================================
class ScanPreset(dict):
    """ScanPreset supporting both dict access and attribute access."""

    def __init__(
        self,
        name: str,
        points_per_rev: int,
        microsteps_per_sample: int,
        z_step_mm: float,
        z_steps: int,
        samples: int = 5,
    ):
        super().__init__(
            name=name,
            points_per_rev=points_per_rev,
            microsteps_per_sample=microsteps_per_sample,
            z_step_mm=z_step_mm,
            z_steps=z_steps,
            samples=samples,
        )
        self.name = name
        self.points_per_rev = points_per_rev
        self.microsteps_per_sample = microsteps_per_sample
        self.z_step_mm = z_step_mm
        self.z_steps = z_steps
        self.samples = samples


def calculate_presets(microsteps_rev: int, steps_per_mm: int) -> Dict[str, ScanPreset]:
    """Generates presets dynamically based on active microstep configuration."""
    return {
        "FAST": ScanPreset(
            name="FAST",
            points_per_rev=64,
            microsteps_per_sample=max(1, microsteps_rev // 64),
            z_step_mm=2.0,
            z_steps=int(round(2.0 * steps_per_mm)),
            samples=3,
        ),
        "STANDARD": ScanPreset(
            name="STANDARD",
            points_per_rev=160,
            microsteps_per_sample=max(1, microsteps_rev // 160),
            z_step_mm=1.0,
            z_steps=int(round(1.0 * steps_per_mm)),
            samples=5,
        ),
        "HIGH_RES": ScanPreset(
            name="HIGH_RES",
            points_per_rev=320,
            microsteps_per_sample=max(1, microsteps_rev // 320),
            z_step_mm=0.5,
            z_steps=int(round(0.5 * steps_per_mm)),
            samples=5,
        ),
    }


PRESETS: Dict[str, ScanPreset] = calculate_presets(MICROSTEPS_PER_REV, STEPS_PER_MM_Z)
PRESET_ORDER = ["FAST", "STANDARD", "HIGH_RES"]

# ==============================================================================
# 6. BINARY WEBSOCKET STREAMING PROTOCOL CONSTANTS
# ==============================================================================
WS_MSG_TYPE_POINTS: int = 0x01
WS_FLAG_LIVE: int = 0x00
WS_FLAG_REPLAY: int = 0x01
WS_BINARY_HEADER_FORMAT: str = "<BBHI"
WS_BINARY_HEADER_SIZE: int = 8
WS_MAX_POINTS_PER_FRAME: int = 5000


def pack_points_binary(points: Any, flags: int = WS_FLAG_LIVE) -> bytes:
    """Packs a list or array of (x, y, z) 3D points into a compact, 4-byte aligned
    binary WebSocket frame:
      - Byte 0: uint8 msg_type (0x01 = points batch)
      - Byte 1: uint8 flags (0x01 = replay, 0x00 = live)
      - Bytes 2-3: uint16 reserved (0)
      - Bytes 4-7: uint32 point count N
      - Bytes 8 onward: N points x 3 x float32 (little-endian) = 12*N bytes
    """
    if not isinstance(points, np.ndarray):
        arr = np.asarray(points, dtype="<f4")
    elif points.dtype != np.dtype("<f4"):
        arr = points.astype("<f4")
    else:
        arr = points

    if arr.ndim == 1:
        if arr.size % 3 != 0:
            raise ValueError(f"1D point array size must be a multiple of 3, got {arr.size}")
        n = arr.size // 3
    elif arr.ndim == 2:
        if arr.shape[1] != 3:
            raise ValueError(f"2D point array must have shape (N, 3), got {arr.shape}")
        n = arr.shape[0]
    elif arr.size == 0:
        n = 0
    else:
        raise ValueError(f"Invalid point array shape: {arr.shape}")

    header = struct.pack(WS_BINARY_HEADER_FORMAT, WS_MSG_TYPE_POINTS, flags, 0, n)
    return header + arr.tobytes()

