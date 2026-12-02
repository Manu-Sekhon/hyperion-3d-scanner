"""
Hardware Abstraction Package for DIY Cylindrical 3D Scanner.
Exposes MotorController, ToFSensor, HyperionUIPanel, ScannerUIPanel, and UIPanelController.
"""

from __future__ import annotations

from .display import OLEDDisplay
from .i2c_lock import I2C_LOCK
from .motors import MotorController
from .sensor import SensorDriver, ToFSensor, robust_distance
from .ui_panel import HyperionUIPanel, ScannerUIPanel, UIPanelController, get_ip_address

__all__ = [
    "I2C_LOCK",
    "MotorController",
    "ToFSensor",
    "SensorDriver",
    "robust_distance",
    "OLEDDisplay",
    "HyperionUIPanel",
    "ScannerUIPanel",
    "UIPanelController",
    "get_ip_address",
]
