"""
VL53L0X Time-of-Flight (ToF) Laser Distance Sensor Wrapper (I2C Address 0x29).
Provides N-sample median filtering and a deterministic synthetic 3D object fallback
when running in mock/simulation mode.
"""

from __future__ import annotations

import logging
import math
import os
import random
import statistics
import time
from typing import Dict, List, Optional

import config

from .i2c_lock import I2C_LOCK

logger = logging.getLogger("scanner.sensor")


def robust_distance(
    readings: List[float],
    trim_trigger_mm: float = 4.0,
    max_spread_mm: Optional[float] = None,
    burst_stats: Optional[Dict[str, int]] = None,
) -> Optional[float]:
    """Robust distance estimator for noisy/glossy sensor bursts.

    1. Filters out-of-bounds readings (15.0 < raw < 1200.0).
    2. Optional spread gate: if enabled (max_spread_mm > 0) and (max - min) > max_spread_mm, rejects burst.
    3. Asymmetric trim trigger: if spread exceeds trim_trigger_mm (default 4.0 mm),
       filters outliers and marks burst as 'trimmed'. Otherwise marks burst as 'kept'.
    4. Tracks burst counters ('kept', 'trimmed', 'rejected') if burst_stats dict is provided.
    """
    valid = [float(v) for v in readings if 15.0 < float(v) < 1200.0]
    if not valid:
        if burst_stats is not None:
            burst_stats["rejected"] = burst_stats.get("rejected", 0) + 1
        return None

    if max_spread_mm is not None and max_spread_mm > 0:
        if len(valid) >= 3 and (max(valid) - min(valid)) > max_spread_mm:
            if burst_stats is not None:
                burst_stats["rejected"] = burst_stats.get("rejected", 0) + 1
            return None

    n = len(valid)
    if n == 1:
        if burst_stats is not None:
            burst_stats["kept"] = burst_stats.get("kept", 0) + 1
        return valid[0]

    if n == 2:
        if burst_stats is not None:
            burst_stats["kept"] = burst_stats.get("kept", 0) + 1
        return float(statistics.median(valid))

    s = sorted(valid)
    med = float(statistics.median(s))
    total_spread = s[-1] - s[0]

    if total_spread > trim_trigger_mm:
        if n >= 5:
            trim_k = max(1, n // 4)
            trimmed_base = s[trim_k:-trim_k]
            med_base = float(statistics.median(trimmed_base))
            threshold = max(
                trim_trigger_mm,
                2.0 * statistics.stdev(trimmed_base) if len(trimmed_base) > 1 else trim_trigger_mm,
            )
            inliers = [v for v in trimmed_base if abs(v - med_base) <= threshold]
            if not inliers:
                inliers = trimmed_base
            res = float(statistics.mean(inliers))
        else:
            inliers = [v for v in s if abs(v - med) <= trim_trigger_mm]
            if not inliers:
                inliers = [med]
            res = float(statistics.median(inliers))
        if burst_stats is not None:
            burst_stats["trimmed"] = burst_stats.get("trimmed", 0) + 1
        return res
    else:
        if burst_stats is not None:
            burst_stats["kept"] = burst_stats.get("kept", 0) + 1
        if n >= 5:
            trim_k = max(1, n // 4)
            trimmed = s[trim_k:-trim_k]
            return float(statistics.mean(trimmed))
        return float(statistics.median(s))


class ToFSensor:
    """Wrapper for the VL53L0X I2C distance sensor with median filtering."""

    def __init__(self) -> None:
        self.mock_mode: bool = os.environ.get("MOCK_HARDWARE", "0") == "1"
        self._sensor = None
        self._i2c = None
        self.active_budget_us: Optional[int] = None

        # Linear correction and distance table calibration parameters
        self.gain: float = 1.0
        self.offset_mm: float = 0.0
        self.enabled: bool = True
        self.use_dist_table: bool = False
        self.dist_table: List[List[float]] = []
        self.last_raw_mm: Optional[float] = None
        self.burst_stats: Dict[str, int] = {"kept": 0, "trimmed": 0, "rejected": 0}
        self.trim_trigger_mm: float = 4.0
        self.max_spread_mm: Optional[float] = None
        self.load_calibration()

        if not self.mock_mode:
            try:
                import adafruit_vl53l0x
                import board
                import busio

                with I2C_LOCK:
                    self._i2c = busio.I2C(board.SCL, board.SDA)
                    self._sensor = adafruit_vl53l0x.VL53L0X(
                        self._i2c, address=config.I2C_ADDR_VL53L0X
                    )
                    self._sensor.measurement_timing_budget = config.SENSOR_TIMING_BUDGET_US
                    self.active_budget_us = getattr(
                        self._sensor, "measurement_timing_budget", config.SENSOR_TIMING_BUDGET_US
                    )
                logger.info(
                    "VL53L0X initialized at I2C 0x%02X (Timing budget: %d us)",
                    config.I2C_ADDR_VL53L0X,
                    config.SENSOR_TIMING_BUDGET_US,
                )
            except Exception as err:
                if self._i2c is not None:
                    try:
                        with I2C_LOCK:
                            self._i2c.deinit()
                    except Exception:
                        pass
                    self._i2c = None
                logger.warning(
                    "Could not initialize VL53L0X on I2C 0x%02X (%s). Using Mock Sensor.",
                    config.I2C_ADDR_VL53L0X,
                    err,
                )
                self.mock_mode = True
                self._sensor = None

    def reset_burst_stats(self) -> None:
        """Resets burst counters when starting a new scan."""
        self.burst_stats = {"kept": 0, "trimmed": 0, "rejected": 0}

    @property
    def sensor(self):
        return self._sensor

    @sensor.setter
    def sensor(self, value):
        self._sensor = value

    def set_preset(self, preset: str) -> None:
        """Sets the sensor timing budget once per scan.

        FAST: 33000 us
        STANDARD: 66000 us
        HIGH_RES: 100000 us
        """
        preset_upper = str(preset).upper().strip()
        budgets = {
            "FAST": 33000,
            "STANDARD": 66000,
            "HIGH_RES": 100000,
        }
        target_budget = budgets.get(preset_upper, 66000)

        if self._sensor is None:
            self.active_budget_us = target_budget
            logger.info("Mock sensor timing budget set for preset %s: %d us", preset_upper, target_budget)
            return

        try:
            with I2C_LOCK:
                self._sensor.measurement_timing_budget = target_budget
                applied = getattr(self._sensor, "measurement_timing_budget", target_budget)
            self.active_budget_us = applied
            logger.info("Applied sensor timing budget for preset %s: %d us", preset_upper, applied)
        except Exception as exc:
            logger.warning("Failed to set sensor timing budget for preset %s: %s", preset_upper, exc)
            self.active_budget_us = None

    def _read_single_raw_mm(
        self, sim_theta_rad: float = 0.0, sim_z_mm: float = 0.0
    ) -> float:
        """Reads a single distance measurement in millimeters."""
        if self.mock_mode or self._sensor is None:
            # Synthetic twisted fluted vase geometry for testing when hardware is absent
            height_norm = max(0.0, min(1.0, sim_z_mm / max(1.0, config.DEFAULT_SCAN_HEIGHT_MM)))
            base_radius = 32.0 + 12.0 * math.sin(height_norm * math.pi * 1.5)
            flutes = 3.5 * math.cos(6.0 * sim_theta_rad + height_norm * 2.5)
            synthetic_r = base_radius + flutes + random.gauss(0.0, 0.25)
            return float(config.R_CENTER_MM - synthetic_r)

        try:
            with I2C_LOCK:
                dist_mm = float(self._sensor.range)
            return dist_mm
        except Exception as err:
            logger.debug("VL53L0X I2C read glitch: %s", err)
            return -1.0

    def load_calibration(self) -> None:
        """Loads calibration settings (gain, offset_mm, enabled, use_dist_table, dist_table)."""
        try:
            from server.calibration_api import load as load_cal
            cal = load_cal()
            self.gain = float(cal.get("gain", 1.0))
            self.offset_mm = float(cal.get("offset_mm", 0.0))
            self.enabled = bool(cal.get("enabled", True))
            self.use_dist_table = bool(cal.get("use_dist_table", False))
            self.dist_table = list(cal.get("dist_table", []))
        except Exception as err:
            logger.debug("Could not load calibration into sensor: %s", err)

    def _interpolate_dist_table(self, raw_val: float) -> Optional[float]:
        """Interpolates raw distance using calibration dist_table [[raw, true], ...]."""
        if not self.dist_table or len(self.dist_table) < 2:
            return None
        try:
            table = sorted([[float(x[0]), float(x[1])] for x in self.dist_table], key=lambda x: x[0])
            if raw_val <= table[0][0]:
                offset = table[0][1] - table[0][0]
                return raw_val + offset
            if raw_val >= table[-1][0]:
                offset = table[-1][1] - table[-1][0]
                return raw_val + offset
            for i in range(len(table) - 1):
                x0, y0 = table[i]
                x1, y1 = table[i + 1]
                if x0 <= raw_val <= x1:
                    if math.isclose(x1, x0):
                        return y0
                    return y0 + (raw_val - x0) * (y1 - y0) / (x1 - x0)
        except Exception as exc:
            logger.debug("Distance table interpolation error: %s", exc)
        return None

    def read_mm(
        self,
        samples: int = 5,
        sim_theta_rad: float = 0.0,
        sim_z_mm: float = 0.0,
    ) -> Optional[float]:
        """Collects samples readings from self.sensor.range and filters noise.

        Keeps values where 15 < raw < 1200, and sleeps 2 ms between readings.
        Returns trimmed mean if n >= 5, median if 1 <= n < 5, or None if n == 0.
        Applies linear correction (corrected = gain * raw + offset_mm) or table interpolation
        at the end of read_mm().
        """
        valid_readings: List[float] = []
        sample_count = max(1, int(samples))

        for i in range(sample_count):
            raw = None
            if self.sensor is not None:
                try:
                    with I2C_LOCK:
                        raw = float(self.sensor.range)
                except Exception as err:
                    logger.warning("VL53L0X I2C read glitch: %s", err)
                    raw = None

            if raw is None and (self.mock_mode or self._sensor is None):
                try:
                    raw = self._read_single_raw_mm(sim_theta_rad=sim_theta_rad, sim_z_mm=sim_z_mm)
                except Exception as err:
                    logger.warning("Mock sensor generation error: %s", err)
                    raw = None

            if raw is not None:
                valid_readings.append(raw)

            if i < sample_count - 1 and not (self.mock_mode and self._sensor is None):
                time.sleep(0.002)

        raw_val = robust_distance(
            valid_readings,
            trim_trigger_mm=getattr(self, "trim_trigger_mm", 4.0),
            max_spread_mm=getattr(self, "max_spread_mm", None),
            burst_stats=getattr(self, "burst_stats", None),
        )

        if raw_val is None:
            return None

        self.last_raw_mm = round(raw_val, 2)

        # Log warning when raw reading falls outside 65-255 mm (the fitted range)
        if raw_val < 65.0 or raw_val > 255.0:
            logger.warning("Raw sensor reading %.2f mm outside fitted range [65, 255] mm", raw_val)

        # Apply correction at the end of read_mm() only
        gain_val = getattr(self, "gain", 1.0)
        offset_val = getattr(self, "offset_mm", 0.0)

        if not getattr(self, "enabled", True):
            corrected = raw_val
        elif getattr(self, "use_dist_table", False) and getattr(self, "dist_table", None) and len(self.dist_table) >= 2:
            corrected = self._interpolate_dist_table(raw_val)
            if corrected is None:
                corrected = gain_val * raw_val + offset_val
        else:
            corrected = gain_val * raw_val + offset_val

        # Clamp corrected values to a minimum of 0
        corrected = max(0.0, corrected)
        return round(float(corrected), 2)

    def read_distance_mm(
        self,
        samples: int = config.SENSOR_MEDIAN_SAMPLES,
        sim_theta_rad: float = 0.0,
        sim_z_mm: float = 0.0,
    ) -> Optional[float]:
        """Backwards-compatible wrapper delegating to read_mm."""
        return self.read_mm(samples=samples, sim_theta_rad=sim_theta_rad, sim_z_mm=sim_z_mm)

    def close(self) -> None:
        if self._i2c is not None:
            try:
                with I2C_LOCK:
                    self._i2c.deinit()
            except Exception:
                pass


# Alias for compatibility with hardware drivers
SensorDriver = ToFSensor

__all__ = ["ToFSensor", "SensorDriver", "robust_distance"]

