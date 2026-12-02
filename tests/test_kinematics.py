from __future__ import annotations

import sys
from pathlib import Path

import pytest

# Ensure project root is in sys.path
PROJECT_ROOT = Path(__file__).resolve().parent.parent
if str(PROJECT_ROOT) not in sys.path:
    sys.path.insert(0, str(PROJECT_ROOT))

import config


def test_a4988_kinematic_calculations():
    """Validates step and angle calculations for A4988 driver at 1/16 microstepping."""
    microsteps = 16
    steps_per_rev = 200
    lead_screw_pitch = 2.0
    gear_ratio = 1.0

    microsteps_per_rev = steps_per_rev * microsteps
    steps_per_mm_z = int(round((steps_per_rev * microsteps) / lead_screw_pitch))
    steps_per_deg_theta = float(steps_per_rev * microsteps) / (360.0 * gear_ratio)

    assert microsteps_per_rev == 3200
    assert steps_per_mm_z == 1600
    assert pytest.approx(steps_per_deg_theta, rel=1e-4) == (3200.0 / 360.0)

    presets = config.calculate_presets(microsteps_per_rev, steps_per_mm_z)

    # FAST preset
    assert presets["FAST"].points_per_rev == 64
    assert presets["FAST"].microsteps_per_sample == 50
    assert presets["FAST"].z_step_mm == 2.0
    assert presets["FAST"].z_steps == 3200

    # STANDARD preset
    assert presets["STANDARD"].points_per_rev == 160
    assert presets["STANDARD"].microsteps_per_sample == 20
    assert presets["STANDARD"].z_step_mm == 1.0
    assert presets["STANDARD"].z_steps == 1600

    # HIGH_RES preset
    assert presets["HIGH_RES"].points_per_rev == 320
    assert presets["HIGH_RES"].microsteps_per_sample == 10
    assert presets["HIGH_RES"].z_step_mm == 0.5
    assert presets["HIGH_RES"].z_steps == 800


def test_drv8825_32_microstepping_calculations():
    """Validates step and angle calculations for DRV8825 driver at 1/32 microstepping."""
    microsteps = 32
    steps_per_rev = 200
    lead_screw_pitch = 2.0
    gear_ratio = 1.0

    microsteps_per_rev = steps_per_rev * microsteps
    steps_per_mm_z = int(round((steps_per_rev * microsteps) / lead_screw_pitch))
    steps_per_deg_theta = float(steps_per_rev * microsteps) / (360.0 * gear_ratio)

    assert microsteps_per_rev == 6400
    assert steps_per_mm_z == 3200
    assert pytest.approx(steps_per_deg_theta, rel=1e-4) == (6400.0 / 360.0)

    presets = config.calculate_presets(microsteps_per_rev, steps_per_mm_z)

    # FAST preset
    assert presets["FAST"].points_per_rev == 64
    assert presets["FAST"].microsteps_per_sample == 100
    assert presets["FAST"].z_step_mm == 2.0
    assert presets["FAST"].z_steps == 6400

    # STANDARD preset
    assert presets["STANDARD"].points_per_rev == 160
    assert presets["STANDARD"].microsteps_per_sample == 40
    assert presets["STANDARD"].z_step_mm == 1.0
    assert presets["STANDARD"].z_steps == 3200

    # HIGH_RES preset
    assert presets["HIGH_RES"].points_per_rev == 320
    assert presets["HIGH_RES"].microsteps_per_sample == 20
    assert presets["HIGH_RES"].z_step_mm == 0.5
    assert presets["HIGH_RES"].z_steps == 1600


def test_drv8825_16_microstepping_jumper_mode():
    """
    Validates DRV8825 when jumpered for 1/16 microstepping (MODE0=L, MODE1=L, MODE2=H).
    Resolves hardware jumper conflict where all-HIGH on DRV8825 gives 1/32 instead of 1/16.
    """
    microsteps = 16
    steps_per_rev = 200
    lead_screw_pitch = 2.0

    microsteps_per_rev = steps_per_rev * microsteps
    steps_per_mm_z = int(round((steps_per_rev * microsteps) / lead_screw_pitch))

    assert microsteps_per_rev == 3200
    assert steps_per_mm_z == 1600

    presets = config.calculate_presets(microsteps_per_rev, steps_per_mm_z)
    assert presets["STANDARD"].microsteps_per_sample == 20
    assert presets["STANDARD"].z_steps == 1600
