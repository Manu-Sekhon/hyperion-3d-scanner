"""
Thread-safe shared I2C lock for Hyperion 3D Scanner.
Serializes bus transactions between VL53L0X ToF sensor (0x29) and SSD1306 OLED (0x3C)
on Raspberry Pi /dev/i2c-1.
"""

from __future__ import annotations

import threading

# Global re-entrant lock for all I2C bus 1 hardware access
I2C_LOCK = threading.RLock()

__all__ = ["I2C_LOCK"]
