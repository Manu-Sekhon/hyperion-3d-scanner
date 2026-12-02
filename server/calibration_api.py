"""
Calibration values shared by the web UI and the scan loop.
Supports center distance, rail tilt compensation, and distance correction lookup tables.
"""

from __future__ import annotations

import copy
import json
import logging
import math
import os
from pathlib import Path
from typing import Any, Dict, List, Optional

from fastapi import APIRouter, HTTPException
from pydantic import BaseModel, Field

import config

logger = logging.getLogger("scanner.calibration")

router = APIRouter(prefix="/api/calibration")

_logged_cal_path: bool = False


class CalibrationWriteError(OSError):
    """Raised when writing the calibration file fails due to permission or OS errors."""

    def __init__(self, path: str, user: str, mode: str, message: Optional[str] = None):
        self.path = path
        self.user = user
        self.mode = mode
        msg = message or f"cannot write calibration file at {path}; check ownership"
        super().__init__(msg)


def _get_cal_path() -> str:
    global _logged_cal_path
    fallback: str
    if Path("/var/lib/hyperion").exists():
        fallback = "/var/lib/hyperion/calibration.json"
    elif Path("/opt/hyperion").exists():
        fallback = "/opt/hyperion/calibration.json"
    elif Path("/opt/scanner_project").exists():
        fallback = "/opt/scanner_project/calibration.json"
    else:
        fallback = str(Path(__file__).resolve().parent.parent / "calibration.json")

    chosen = fallback
    env_path = os.environ.get("CAL_FILE")
    if env_path:
        p = Path(env_path)
        if p.parent.exists():
            chosen = str(p)
        else:
            logger.warning(
                "CAL_FILE '%s' parent folder '%s' does not exist; falling back to '%s'",
                env_path,
                p.parent,
                fallback,
            )
            chosen = fallback

    if not _logged_cal_path:
        logger.info("Using calibration file: %s", chosen)
        _logged_cal_path = True

    return chosen


PATH = _get_cal_path()
DEFAULTS: Dict[str, Any] = {
    "center_mm": config.CENTER_DISTANCE_MM,
    "min_mm": config.MIN_VALID_DIST_MM,
    "max_mm": config.MAX_VALID_DIST_MM,
    "max_spread_mm": 25.0,
    "z_tilt_slope": config.Z_TILT_SLOPE,
    "dist_table": [],
    "gain": 1.0,
    "offset_mm": 0.0,
    "enabled": True,
    "use_dist_table": False,
    "center_calibrated_with": {"gain": 1.0, "offset_mm": 0.0},
    "center_valid": True,
    "turntable_diameter_mm": getattr(config, "TURNTABLE_DIAMETER_MM", 120.0),
    "max_object_radius_mm": getattr(config, "MAX_OBJECT_RADIUS_MM", 58.0),
    "min_object_radius_mm": getattr(config, "MIN_OBJECT_RADIUS_MM", 3.0),
}


def load() -> Dict[str, Any]:
    d = copy.deepcopy(DEFAULTS)
    cal_path = _get_cal_path()
    try:
        p = Path(cal_path)
        if p.is_file():
            with open(p, "r", encoding="utf-8") as f:
                loaded = json.load(f)
                d.update(loaded)
    except Exception as err:
        logger.warning("Error loading calibration file %s: %s", cal_path, err)

    # Center validity check:
    # Set center_valid to true only if stored center_calibrated_with matches current correction
    cal_with = d.get("center_calibrated_with")
    current_gain = float(d.get("gain", 1.0))
    current_offset = float(d.get("offset_mm", 0.0))

    if isinstance(cal_with, dict) and "gain" in cal_with and "offset_mm" in cal_with:
        try:
            stored_gain = float(cal_with["gain"])
            stored_offset = float(cal_with["offset_mm"])
            if (
                math.isclose(stored_gain, current_gain, rel_tol=1e-5, abs_tol=1e-5)
                and math.isclose(stored_offset, current_offset, rel_tol=1e-5, abs_tol=1e-5)
            ):
                d["center_valid"] = True
            else:
                d["center_valid"] = False
        except (ValueError, TypeError):
            d["center_valid"] = False
    else:
        d["center_valid"] = False

    return d


class CalIn(BaseModel):
    center_mm: Optional[float] = Field(None, ge=50, le=250)
    max_spread_mm: Optional[float] = Field(None, ge=5, le=100)
    z_tilt_slope: Optional[float] = Field(None, ge=-0.1, le=0.1)
    dist_table: Optional[List[Any]] = None
    gain: Optional[float] = Field(None, ge=0.8, le=1.2)
    offset_mm: Optional[float] = Field(None, ge=-50.0, le=50.0)
    enabled: Optional[bool] = None
    use_dist_table: Optional[bool] = None
    center_calibrated_with: Optional[Dict[str, float]] = None
    turntable_diameter_mm: Optional[float] = Field(None, ge=20.0, le=500.0)
    max_object_radius_mm: Optional[float] = Field(None, ge=10.0, le=250.0)
    min_object_radius_mm: Optional[float] = Field(None, ge=0.5, le=50.0)


def save(updates: Dict[str, Any]) -> Dict[str, Any]:
    d = load()
    # When center_mm is updated and center_calibrated_with is not explicitly provided,
    # record the current gain and offset_mm:
    if "center_mm" in updates and "center_calibrated_with" not in updates:
        gain_val = float(updates.get("gain", d.get("gain", 1.0)))
        offset_val = float(updates.get("offset_mm", d.get("offset_mm", 0.0)))
        updates["center_calibrated_with"] = {
            "gain": gain_val,
            "offset_mm": offset_val,
        }

    d.update({k: v for k, v in updates.items() if v is not None})

    # Recalculate center_valid for the updated state
    cal_with = d.get("center_calibrated_with")
    cur_gain = float(d.get("gain", 1.0))
    cur_offset = float(d.get("offset_mm", 0.0))
    if isinstance(cal_with, dict) and "gain" in cal_with and "offset_mm" in cal_with:
        try:
            st_g = float(cal_with["gain"])
            st_o = float(cal_with["offset_mm"])
            d["center_valid"] = (
                math.isclose(st_g, cur_gain, rel_tol=1e-5, abs_tol=1e-5)
                and math.isclose(st_o, cur_offset, rel_tol=1e-5, abs_tol=1e-5)
            )
        except (ValueError, TypeError):
            d["center_valid"] = False
    else:
        d["center_valid"] = False

    # Atomic save: write to temp file in same dir, flush, fsync, os.replace
    cal_file = _get_cal_path()
    parent_dir = os.path.dirname(os.path.abspath(cal_file))
    try:
        os.makedirs(parent_dir, exist_ok=True)
        tmp = os.path.join(parent_dir, f".{os.path.basename(cal_file)}.tmp")
        with open(tmp, "w", encoding="utf-8") as f:
            json.dump(d, f, indent=2)
            f.flush()
            os.fsync(f.fileno())
        os.replace(tmp, cal_file)
    except (PermissionError, OSError) as err:
        import getpass

        current_user = getpass.getuser()
        parent_mode = oct(os.stat(parent_dir).st_mode)[-3:] if os.path.exists(parent_dir) else "unknown"
        logger.error(
            "Cannot write calibration file at %s (running as user '%s', directory mode %s): %s",
            cal_file,
            current_user,
            parent_mode,
            err,
        )
        raise CalibrationWriteError(
            path=cal_file,
            user=current_user,
            mode=parent_mode,
            message=f"cannot write calibration file at {cal_file}; check ownership",
        ) from err
    return d


@router.get("")
def get_cal() -> Dict[str, Any]:
    return load()


@router.post("")
def set_cal(body: CalIn) -> Dict[str, Any]:
    try:
        return save(body.model_dump(exclude_none=True))
    except CalibrationWriteError as err:
        raise HTTPException(status_code=500, detail=str(err)) from err
