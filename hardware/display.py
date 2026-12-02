"""
Hardware Abstraction Module for OLED Display (I2C 0x3C).
Standardized on luma.oled with SSD1306 (0.96") and SH1106 (1.3") support.
Probes I2C via smbus2, logs tracebacks once with exponential backoff on retries,
and exposes display state for /api/status.
"""

from __future__ import annotations

import logging
import os
import time
from typing import Any, Dict, Optional

from PIL import Image, ImageDraw

import config

from .i2c_lock import I2C_LOCK

logger = logging.getLogger("scanner.display")

I2C_BUS_ID: int = getattr(config, "I2C_BUS_ID", 1)
I2C_ADDR_SSD1306: int = getattr(config, "I2C_ADDR_SSD1306", 0x3C)
SCREEN_WIDTH: int = 128
SCREEN_HEIGHT: int = 64
OLED_MODEL: str = getattr(config, "OLED_MODEL", "ssd1306").lower()

_logged_error_once: bool = False

_display_status: Dict[str, Any] = {
    "driver": "luma.oled",
    "model": OLED_MODEL,
    "addr": f"0x{I2C_ADDR_SSD1306:02x}",
    "ok": False,
    "last_error": None,
}


def get_display_status() -> Dict[str, Any]:
    """Returns the current OLED display health and driver metadata."""
    return dict(_display_status)


def probe_i2c_device(bus: int = I2C_BUS_ID, address: int = I2C_ADDR_SSD1306) -> bool:
    """Safely probes the I2C bus using smbus2 write_quick without spawning subprocesses."""
    try:
        import smbus2

        with I2C_LOCK:
            with smbus2.SMBus(bus) as i2c_bus:
                i2c_bus.write_quick(address)
        return True
    except ImportError:
        # If smbus2 is not present (e.g. host development environment), check device node
        return os.path.exists(f"/dev/i2c-{bus}")
    except Exception as exc:
        logger.debug("smbus2 probe error on I2C bus %d address 0x%02X: %s", bus, address, exc)
        return False


class OLEDDisplay:
    """Robust, non-fatal driver wrapper for I2C OLED display (SSD1306 / SH1106)."""

    def __init__(
        self,
        port: int = I2C_BUS_ID,
        address: int = I2C_ADDR_SSD1306,
        width: int = SCREEN_WIDTH,
        height: int = SCREEN_HEIGHT,
        model: Optional[str] = None,
    ) -> None:
        self.port = port
        self.address = address
        self.width = width
        self.height = height
        self.model = (model or OLED_MODEL).lower()
        self.device: Optional[Any] = None
        self.is_present: bool = False
        self._retry_delay_s: float = 1.0

        self.init_hardware()

    def init_hardware(self) -> None:
        """Initializes the physical display hardware via luma.oled.

        Catches all I2C and import exceptions, logs the full traceback only once,
        and leaves the system in a clean headless mode if hardware is disconnected.
        """
        global _logged_error_once, _display_status

        _display_status["model"] = self.model
        _display_status["addr"] = f"0x{self.address:02x}"

        if os.environ.get("MOCK_HARDWARE", "0") == "1":
            logger.info("OLED initialization skipped (MOCK_HARDWARE=1). Running in headless mode.")
            self.device = None
            self.is_present = False
            _display_status["ok"] = False
            _display_status["last_error"] = "MOCK_HARDWARE=1 (headless)"
            return

        try:
            from luma.core.interface.serial import i2c
            from luma.oled.device import sh1106, ssd1306

            with I2C_LOCK:
                serial = i2c(port=self.port, address=self.address)
                if self.model == "sh1106":
                    self.device = sh1106(serial, width=self.width, height=self.height)
                else:
                    self.device = ssd1306(serial, width=self.width, height=self.height)

            self.is_present = True
            _display_status["ok"] = True
            _display_status["last_error"] = None
            logger.info(
                "OLED display (%s) initialized via luma.oled at I2C bus %d, address 0x%02X",
                self.model.upper(),
                self.port,
                self.address,
            )
            return
        except Exception as exc:
            self.device = None
            self.is_present = False
            _display_status["ok"] = False
            _display_status["last_error"] = str(exc)

            if not _logged_error_once:
                logger.error(
                    "Could not initialize OLED on I2C bus %d address 0x%02X (%s). Continuing in headless mode.",
                    self.port,
                    self.address,
                    exc,
                    exc_info=True,
                )
                _logged_error_once = True
            else:
                logger.warning(
                    "OLED initialization retry failed on I2C bus %d address 0x%02X: %s",
                    self.port,
                    self.address,
                    exc,
                )

    def retry_init_with_backoff(self) -> bool:
        """Attempts reconnection with exponential backoff up to 30 seconds."""
        if self.is_present and self.device is not None:
            return True
        time.sleep(self._retry_delay_s)
        self._retry_delay_s = min(30.0, self._retry_delay_s * 2.0)
        self.init_hardware()
        return self.is_present

    def display(self, image: Image.Image) -> None:
        """Pushes a PIL Image frame to the display. Non-fatal."""
        global _display_status
        if not self.device or not self.is_present:
            return
        try:
            with I2C_LOCK:
                self.device.display(image)
            _display_status["ok"] = True
            _display_status["last_error"] = None
        except OSError as exc:
            # Transient I2C bus contention or NACK: keep display marked present and retry on next frame
            _display_status["ok"] = False
            _display_status["last_error"] = str(exc)
            logger.warning("OLED display update glitch (transient OSError: %s); skipping frame", exc)
        except Exception as exc:
            _display_status["ok"] = False
            _display_status["last_error"] = str(exc)
            logger.debug("OLED display update glitch: %s", exc)

    def show(self) -> None:
        """Refreshes the display if driver requires explicit show. Non-fatal."""
        if not self.device or not self.is_present:
            return
        try:
            with I2C_LOCK:
                if hasattr(self.device, "show"):
                    self.device.show()
        except Exception as exc:
            logger.debug("OLED show glitch: %s", exc)

    def clear(self) -> None:
        """Clears the display screen. Non-fatal."""
        if not self.device or not self.is_present:
            return
        try:
            with I2C_LOCK:
                self.device.clear()
        except Exception as exc:
            logger.debug("OLED clear glitch: %s", exc)

    def draw_text_screen(self, title: str, lines: list[str]) -> None:
        """Helper to render a simple status/diagnostic text screen."""
        if not self.device or not self.is_present:
            return
        try:
            img = Image.new("1", (self.width, self.height), 0)
            draw = ImageDraw.Draw(img)
            draw.text((2, 0), title[:20], fill=1)
            draw.line([(0, 12), (self.width, 12)], fill=1)
            y = 16
            for line in lines[:4]:
                draw.text((2, y), line[:21], fill=1)
                y += 11
            self.display(img)
        except Exception as exc:
            logger.debug("OLED draw_text_screen glitch: %s", exc)
