"""
Stepper Motor Controller for Theta (Turntable) and Z (Linear Lift) Axes.
Features persistent Z-position tracking (/var/lib/hyperion/z_state.json),
auto-parking to 0.0mm Home before poweroff, and Test Mode one-click calibration.
"""

from __future__ import annotations

import json
import logging
import math
import os
import threading
import time
from pathlib import Path
from typing import Optional

import config

logger = logging.getLogger("scanner.motors")
STATE_FILE = Path(os.environ.get("HYPERION_STATE_FILE", "/var/lib/hyperion/z_state.json"))
if not STATE_FILE.parent.exists():
    STATE_FILE = config.BASE_DIR / "z_state.json"

if os.environ.get("MOCK_HARDWARE", "0") == "1":
    os.environ["GPIOZERO_PIN_FACTORY"] = "mock"

try:
    from gpiozero import Device, DigitalOutputDevice
    from gpiozero.pins.mock import MockFactory
except ImportError:

    class DigitalOutputDevice:  # type: ignore[no-redef]
        def __init__(self, pin: int, *args, **kwargs):
            self.pin = pin
            self.value = kwargs.get("initial_value", False)

        def on(self):
            self.value = True

        def off(self):
            self.value = False

        def close(self):
            pass

    Device = MockFactory = None


class MotorController:
    def __init__(self) -> None:
        self._lock = threading.RLock()
        self.mock_mode: bool = os.environ.get("MOCK_HARDWARE", "0") == "1" or (Device is None)
        self._current_theta_microsteps: int = 0
        self.steps_per_rev: int = config.MICROSTEPS_PER_REV
        self.steps_per_mm_z: int = config.STEPS_PER_MM_Z
        self.max_z_mm: float = config.MAX_Z_MM
        self.max_z_steps: int = config.MAX_Z_STEPS

        try:
            self.step_theta_pin = DigitalOutputDevice(config.PIN_STEP_THETA, active_high=True, initial_value=False)
            self.dir_theta_pin = DigitalOutputDevice(
                config.PIN_DIR_THETA, active_high=True, initial_value=config.THETA_DIR_CW
            )
            self.step_z_pin = DigitalOutputDevice(config.PIN_STEP_Z, active_high=True, initial_value=False)
            self.dir_z_pin = DigitalOutputDevice(config.PIN_DIR_Z, active_high=True, initial_value=config.Z_DIR_UP)
        except Exception as err:
            logger.warning("GPIO init fallback: %s", err)
            if Device and MockFactory:
                Device.pin_factory = MockFactory()
            self.mock_mode = True
            self.step_theta_pin = DigitalOutputDevice(config.PIN_STEP_THETA, active_high=True, initial_value=False)
            self.dir_theta_pin = DigitalOutputDevice(
                config.PIN_DIR_THETA, active_high=True, initial_value=config.THETA_DIR_CW
            )
            self.step_z_pin = DigitalOutputDevice(config.PIN_STEP_Z, active_high=True, initial_value=False)
            self.dir_z_pin = DigitalOutputDevice(config.PIN_DIR_Z, active_high=True, initial_value=config.Z_DIR_UP)

        # Stepper Driver Enable Pins (Active-LOW: LOW=Enabled, HIGH=Disabled for A4988/DRV8825)
        en_pin = getattr(config, "PIN_ENABLE", None)
        en_theta = getattr(config, "PIN_ENABLE_THETA", None)
        en_z = getattr(config, "PIN_ENABLE_Z", None)

        self.enable_pin: Optional[DigitalOutputDevice] = None
        self.enable_theta_pin: Optional[DigitalOutputDevice] = None
        self.enable_z_pin: Optional[DigitalOutputDevice] = None

        if self.mock_mode:
            self.enable_pin = DigitalOutputDevice(
                en_pin if en_pin is not None else 8, active_high=True, initial_value=False
            )
            if en_theta is not None:
                self.enable_theta_pin = DigitalOutputDevice(en_theta, active_high=True, initial_value=False)
            if en_z is not None:
                self.enable_z_pin = DigitalOutputDevice(en_z, active_high=True, initial_value=False)
        else:
            if en_pin is not None:
                try:
                    self.enable_pin = DigitalOutputDevice(en_pin, active_high=True, initial_value=False)
                except Exception as err:
                    logger.warning("GPIO enable_pin init fallback: %s", err)
            if en_theta is not None:
                try:
                    self.enable_theta_pin = DigitalOutputDevice(en_theta, active_high=True, initial_value=False)
                except Exception as err:
                    logger.warning("GPIO enable_theta_pin init fallback: %s", err)
            if en_z is not None:
                try:
                    self.enable_z_pin = DigitalOutputDevice(en_z, active_high=True, initial_value=False)
                except Exception as err:
                    logger.warning("GPIO enable_z_pin init fallback: %s", err)

        self._current_z_microsteps: int = self._load_z_state()

    def _load_z_state(self) -> int:
        if STATE_FILE.exists():
            try:
                with open(STATE_FILE, "r", encoding="utf-8") as f:
                    return max(0, min(int(json.load(f).get("current_z_steps", 0)), self.max_z_steps))
            except Exception:
                pass
        return 0

    def _save_z_state(self) -> None:
        try:
            STATE_FILE.parent.mkdir(parents=True, exist_ok=True)
            tmp = STATE_FILE.with_suffix(".tmp")
            with open(tmp, "w", encoding="utf-8") as f:
                json.dump({"current_z_steps": self._current_z_microsteps, "current_z_mm": self.current_z_mm}, f)
                f.flush()
                os.fsync(f.fileno())
            os.replace(tmp, STATE_FILE)
        except Exception:
            pass

    def set_current_z_as(self, height_mm: float) -> None:
        with self._lock:
            clamped = max(0.0, min(height_mm, self.max_z_mm))
            self._current_z_microsteps = int(round(clamped * self.steps_per_mm_z))
            self._save_z_state()

    @property
    def current_z_microsteps(self) -> int:
        with self._lock:
            return self._current_z_microsteps

    @property
    def current_z_steps(self) -> int:
        with self._lock:
            return self._current_z_microsteps

    @current_z_steps.setter
    def current_z_steps(self, val: int) -> None:
        with self._lock:
            self._current_z_microsteps = val

    @property
    def current_z_mm(self) -> float:
        with self._lock:
            return round(self._current_z_microsteps / float(self.steps_per_mm_z), 2)

    @property
    def current_theta_rad(self) -> float:
        with self._lock:
            return ((self._current_theta_microsteps % self.steps_per_rev) / float(self.steps_per_rev)) * (
                2.0 * math.pi
            )

    def _precise_sleep(self, d: float) -> None:
        if self.mock_mode or d <= 0:
            return
        t = time.perf_counter() + d
        if d > 0.002:
            time.sleep(d - 0.001)
        while time.perf_counter() < t:
            pass

    def reset_theta_counter(self) -> None:
        with self._lock:
            self._current_theta_microsteps = 0

    def step_turntable(self, steps: int, clockwise: bool = True, delay: float = 0.0005) -> int:
        return self.step_theta(microsteps=steps, clockwise=clockwise)

    def rotate_theta_smooth(
        self, steps: int, clockwise: bool = True, abort_event: Optional[threading.Event] = None
    ) -> None:
        """
        Smooth Cosine Ease-In / Ease-Out Stepping on Turntable.
        Replaces abrupt constant-delay turntable stepping during scans with a
        smooth micro-ramped step function so the platter accelerates and
        decelerates gently on every angular increment without jerking the object.
        """
        self.dir_theta_pin.value = config.THETA_DIR_CW if clockwise else (not config.THETA_DIR_CW)
        n = abs(int(steps))
        if n == 0:
            return
        if self.mock_mode:
            if abort_event and abort_event.is_set():
                self.step_theta_pin.off()
                return
            with self._lock:
                self._current_theta_microsteps += n if clockwise else -n
            return

        start_delay = 0.0035  # Gentle start/stop (285 Hz)
        min_delay = 0.0018  # Smooth cruise (555 Hz)
        for i in range(n):
            if abort_event and abort_event.is_set():
                self.step_theta_pin.off()
                break
            if n > 4:
                envelope = 0.5 * (1.0 - math.cos(2.0 * math.pi * i / (n - 1)))
                delay = start_delay - (start_delay - min_delay) * envelope
            else:
                delay = 0.0028
            self.step_theta_pin.on()
            time.sleep(delay)
            self.step_theta_pin.off()
            time.sleep(delay)
            with self._lock:
                self._current_theta_microsteps += 1 if clockwise else -1

    def step_theta(self, microsteps: int, clockwise: bool = True, abort_event: Optional[threading.Event] = None) -> int:
        if microsteps <= 0:
            return 0
        self.dir_theta_pin.value = config.THETA_DIR_CW if clockwise else (not config.THETA_DIR_CW)
        self._precise_sleep(0.00001)
        hi = 0.00001 if self.mock_mode else config.STEP_PULSE_HIGH_S
        lo = 0.00001 if self.mock_mode else config.STEP_PULSE_LOW_S
        completed = 0
        for _ in range(microsteps):
            if abort_event and abort_event.is_set():
                break
            self.step_theta_pin.on()
            self._precise_sleep(hi)
            self.step_theta_pin.off()
            self._precise_sleep(lo)
            completed += 1
            with self._lock:
                self._current_theta_microsteps += 1 if clockwise else -1
        return completed

    def move_z_mm(self, delta_mm: float, allow_below_zero: bool = False, delay: float = 0.0012) -> int:
        delta_steps = int(round(delta_mm * self.steps_per_mm_z))
        with self._lock:
            target = self._current_z_microsteps + delta_steps
            target = max(-8000 if allow_below_zero else 0, min(target, self.max_z_steps))
            steps = target - self._current_z_microsteps
            if steps == 0:
                return 0

            up = steps > 0
            self.dir_z_pin.value = config.Z_DIR_UP if up else config.Z_DIR_DOWN
            self._precise_sleep(0.00001)
            if not self.mock_mode:
                sign = 1 if up else -1
                total_steps = abs(steps)
                ramp_steps = min(80, total_steps // 4)
                for step_i in range(total_steps):
                    if step_i < ramp_steps:
                        cur_delay = delay * (1.5 - 0.5 * (step_i / float(ramp_steps)))
                    else:
                        cur_delay = delay
                    h = cur_delay / 2.0
                    self.step_z_pin.on()
                    self._precise_sleep(h)
                    self.step_z_pin.off()
                    self._precise_sleep(h)
                    self._current_z_microsteps += sign
            else:
                self._current_z_microsteps = target
            if self._current_z_microsteps < 0:
                self._current_z_microsteps = 0
            self._save_z_state()
        return abs(steps)

    def step_z_mm(self, delta_mm: float, abort_event: Optional[threading.Event] = None) -> int:
        return self.move_z_mm(delta_mm=delta_mm, allow_below_zero=False)

    def move_z_to(self, target_z_mm: float) -> int:
        """Moves Z carriage to target height in mm."""
        delta = target_z_mm - self.current_z_mm
        return self.move_z_mm(delta_mm=delta, allow_below_zero=False)

    def step_z_microsteps(
        self,
        microsteps: int,
        upward: bool = True,
        abort_event: Optional[threading.Event] = None,
        ignore_abort: bool = False,
    ) -> int:
        return self.move_z_mm(delta_mm=(microsteps / float(self.steps_per_mm_z)) * (1.0 if upward else -1.0))

    def home_z(self) -> int:
        with self._lock:
            if self._current_z_microsteps <= 0:
                self._current_z_microsteps = 0
                self._save_z_state()
                return 0
        ret = self.move_z_mm(-self.current_z_mm, allow_below_zero=False)
        with self._lock:
            self._current_z_microsteps = 0
            self._save_z_state()
        return ret

    def release(self) -> None:
        """
        Safely disables and de-energizes all stepper motor coils.
        Drives STEP pins LOW, DIR pins LOW, and ENABLE pins HIGH (A4988/DRV8825 disabled).
        Does NOT close/cleanup ENABLE pins so they remain actively driven HIGH as the OS halts.
        """
        try:
            self._save_z_state()
        except Exception:
            pass

        # Drive STEP pins LOW
        for p_name in ("step_theta_pin", "step_z_pin"):
            pin = getattr(self, p_name, None)
            if pin is not None:
                try:
                    pin.off()
                except Exception:
                    pass

        # Drive DIR pins LOW
        for p_name in ("dir_theta_pin", "dir_z_pin"):
            pin = getattr(self, p_name, None)
            if pin is not None:
                try:
                    pin.off()
                except Exception:
                    pass

        # Drive ENABLE pins HIGH (A4988/DRV8825 active-low enable -> HIGH is disabled)
        for p_name in ("enable_pin", "enable_theta_pin", "enable_z_pin"):
            pin = getattr(self, p_name, None)
            if pin is not None:
                try:
                    pin.on()
                except Exception:
                    pass

    def disable(self) -> None:
        """Alias for release()."""
        self.release()

    def enable(self) -> None:
        """Enables stepper drivers by driving ENABLE pins LOW (active-low enable)."""
        for p_name in ("enable_pin", "enable_theta_pin", "enable_z_pin"):
            pin = getattr(self, p_name, None)
            if pin is not None:
                try:
                    pin.off()
                except Exception:
                    pass

    def stop_z(self) -> None:
        """Safely de-energizes/stops Z step and direction pins."""
        try:
            if hasattr(self, "step_z_pin") and self.step_z_pin is not None:
                self.step_z_pin.off()
            if hasattr(self, "dir_z_pin") and self.dir_z_pin is not None:
                self.dir_z_pin.off()
        except Exception:
            pass

    def cleanup(self) -> None:
        try:
            self.release()
            for p_name in ("step_theta_pin", "dir_theta_pin", "step_z_pin", "dir_z_pin"):
                pin = getattr(self, p_name, None)
                if pin is not None and hasattr(pin, "close"):
                    pin.close()
            # Note: ENABLE pins are intentionally NOT closed so they stay actively HIGH
        except Exception:
            pass


StepperMotors = MotorController
