#!/usr/bin/env python3
"""
Hyperion 3D Laser Scanner - Raw Hardware Stepper Pulse Diagnostic
=================================================================
Bypasses the entire software stack (scanner.service, orchestrator, state locks)
and fires raw step pulses directly to the A4988 / DRV8825 stepper driver pins.

Pins Tested:
  - Z-Axis Motor   : STEP = BCM 22 (Pin 15), DIR = BCM 23 (Pin 16)
  - Turntable Motor: STEP = BCM 17 (Pin 11), DIR = BCM 27 (Pin 13)

Usage:
  Direct Run (Full 3-Speed Sequence):
    sudo /opt/hyperion/venv/bin/python test_stepper_raw.py

  Specific Tests:
    python3 test_stepper_raw.py --z-up
    python3 test_stepper_raw.py --z-down
    python3 test_stepper_raw.py --turntable
    python3 test_stepper_raw.py --steps 3200 --delay 0.002
"""

import argparse
import sys
import time

try:
    from gpiozero import DigitalOutputDevice
except ImportError:
    DigitalOutputDevice = None

# Hardware GPIO Pin Constants
PIN_Z_STEP = 22
PIN_Z_DIR = 23
PIN_THETA_STEP = 17
PIN_THETA_DIR = 27


def parse_args():
    parser = argparse.ArgumentParser(description="Raw Hardware Stepper Pulse Diagnostic Tool")
    parser.add_argument("--z-up", action="store_true", help="Run raw Z-axis UP pulses only")
    parser.add_argument("--z-down", action="store_true", help="Run raw Z-axis DOWN pulses only")
    parser.add_argument("--turntable", action="store_true", help="Run raw Turntable rotation pulses only")
    parser.add_argument("--steps", type=int, default=1600, help="Number of microsteps to pulse (default: 1600 = 1.0mm Z)")
    parser.add_argument("--delay", type=float, default=0.002, help="Pulse half-period delay in seconds (default: 0.002 = 250 Hz)")
    return parser.parse_args()


class RawPulseTester:
    def __init__(self):
        self.mock = DigitalOutputDevice is None
        if self.mock:
            print("[WARN] gpiozero not available. Running in simulation mode.")
            self.z_step = None
            self.z_dir = None
            self.th_step = None
            self.th_dir = None
        else:
            try:
                self.z_step = DigitalOutputDevice(PIN_Z_STEP)
                self.z_dir = DigitalOutputDevice(PIN_Z_DIR)
                self.th_step = DigitalOutputDevice(PIN_THETA_STEP)
                self.th_dir = DigitalOutputDevice(PIN_THETA_DIR)
                print(f"[OK] GPIO initialized: Z(STEP={PIN_Z_STEP}, DIR={PIN_Z_DIR}), Theta(STEP={PIN_THETA_STEP}, DIR={PIN_THETA_DIR})")
            except Exception as e:
                print(f"[ERROR] GPIO initialization failed ({e}). Run with sudo or stop scanner.service.")
                sys.exit(1)

    def pulse_z(self, steps=1600, upward=True, delay=0.002):
        direction_name = "UP (+)" if upward else "DOWN (-)"
        freq = 1.0 / (delay * 2.0)
        dist_mm = steps / 1600.0
        print(f"\n>>> [Z-AXIS] Pulsing {steps} steps {direction_name} | {dist_mm:.2f}mm | {freq:.0f} Hz (delay={delay*1000:.1f}ms) ...")

        if not self.mock:
            self.z_dir.value = True if upward else False
            time.sleep(0.0001)
            for i in range(steps):
                self.z_step.on()
                time.sleep(delay)
                self.z_step.off()
                time.sleep(delay)
        else:
            time.sleep(0.5)

        print(f"    Completed {steps} steps {direction_name}.")

    def pulse_turntable(self, steps=800, clockwise=True, delay=0.001):
        direction_name = "CW (Clockwise)" if clockwise else "CCW (Counter-Clockwise)"
        freq = 1.0 / (delay * 2.0)
        degrees = (steps / 3200.0) * 360.0
        print(f"\n>>> [TURNTABLE] Pulsing {steps} steps {direction_name} | {degrees:.1f} deg | {freq:.0f} Hz ...")

        if not self.mock:
            self.th_dir.value = True if clockwise else False
            time.sleep(0.0001)
            for i in range(steps):
                self.th_step.on()
                time.sleep(delay)
                self.th_step.off()
                time.sleep(delay)
        else:
            time.sleep(0.5)

        print(f"    Completed {steps} steps {direction_name}.")

    def run_full_diagnostic(self):
        print("=" * 68)
        print("     HYPERION 3D - RAW STEPPER PULSE HARDWARE DIAGNOSTIC")
        print("=" * 68)
        print("This test fires raw pulses directly to the A4988 driver pins.")
        print("Watch the bottom silver coupler and threaded rod:\n")

        print("--- PHASE 1: Z-Axis Ultra-Slow High-Torque Test (250 Hz / 4ms period) ---")
        self.pulse_z(steps=1600, upward=True, delay=0.002)   # 1.0mm UP
        time.sleep(0.8)
        self.pulse_z(steps=1600, upward=False, delay=0.002)  # 1.0mm DOWN
        time.sleep(1.0)

        print("\n--- PHASE 2: Z-Axis Normal-Speed Test (500 Hz / 2ms period) ---")
        self.pulse_z(steps=3200, upward=True, delay=0.001)   # 2.0mm UP
        time.sleep(0.8)
        self.pulse_z(steps=3200, upward=False, delay=0.001)  # 2.0mm DOWN
        time.sleep(1.0)

        print("\n--- PHASE 3: Turntable Motor Test (500 Hz / 2ms period) ---")
        self.pulse_turntable(steps=800, clockwise=True, delay=0.001)   # 90 deg CW
        time.sleep(0.8)
        self.pulse_turntable(steps=800, clockwise=False, delay=0.001)  # 90 deg CCW

        print("\n" + "=" * 68)
        print("DIAGNOSTIC INTERPRETATION GUIDE:")
        print("  1. Coupler spins, but carriage doesn't move:")
        print("     -> Tighten black Allen set screws on silver coupler.")
        print("     -> Check for mechanical binding on the smooth steel rod.")
        print("  2. Motor buzzes/vibrates in place without turning:")
        print("     -> Vref too low: turn Driver 2 potentiometer clockwise ~30-45 deg.")
        print("     -> Crossed coil wires: swap the two middle wires on 4-pin plug.")
        print("     -> SLEEP & RESET not connected: ensure SLP and RST are bridged.")
        print("  3. Moves here, but fails in UI:")
        print("     -> Orchestrator command string or Z-height software limit (Z: 95.0mm).")
        print("=" * 68)

    def close(self):
        if not self.mock:
            for dev in (self.z_step, self.z_dir, self.th_step, self.th_dir):
                try:
                    if dev:
                        dev.close()
                except Exception:
                    pass


def main():
    args = parse_args()
    tester = RawPulseTester()
    try:
        if args.z_up:
            tester.pulse_z(steps=args.steps, upward=True, delay=args.delay)
        elif args.z_down:
            tester.pulse_z(steps=args.steps, upward=False, delay=args.delay)
        elif args.turntable:
            tester.pulse_turntable(steps=args.steps, clockwise=True, delay=args.delay)
        else:
            tester.run_full_diagnostic()
    except KeyboardInterrupt:
        print("\nAborted by user.")
    finally:
        tester.close()


if __name__ == "__main__":
    main()
