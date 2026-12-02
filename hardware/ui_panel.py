#!/usr/bin/env python3
"""

from __future__ import annotations
/opt/hyperion/hardware/ui_panel.py

Hyperion 3D laser scanner - Refined Cyber-Industrial 128x64 OLED Front Panel.

Hardware:
    SSD1306 0.96" I2C OLED  : port 1, address 0x3C (Y 0-15 yellow, Y 16-63 blue)
    Buttons (active LOW)    : MENU = BCM 5, START = BCM 6, STOP = BCM 13
    PWM status LEDs         : RED = BCM 24, GREEN = BCM 25
"""

import inspect
import logging
import math
import os
import re
import subprocess
import threading
import time

from PIL import Image, ImageDraw, ImageFont

from hardware.i2c_lock import I2C_LOCK

try:
    from luma.core.interface.serial import i2c
    from luma.oled.device import ssd1306
except ImportError:
    i2c = None
    ssd1306 = None

try:
    from gpiozero import LED, PWMLED, Button
except ImportError:
    class Button:  # type: ignore
        def __init__(self, pin, **kwargs):
            self.pin = pin
            self.is_pressed = False
            self.when_pressed = None
        def close(self):
            pass

    class PWMLED:  # type: ignore
        def __init__(self, pin, **kwargs):
            self.pin = pin
            self.value = 0.0
        def close(self):
            pass

    class LED(PWMLED):  # type: ignore
        def on(self):
            self.value = 1.0
        def off(self):
            self.value = 0.0

DEFAULT_HOTSPOT_IP = "10.42.0.1"

try:
    import config
    PIN_MENU = getattr(config, "PIN_BTN_MENU", 5)
    PIN_START = getattr(config, "PIN_BTN_START", 6)
    PIN_STOP = getattr(config, "PIN_BTN_STOP", 13)
    PIN_RED = getattr(config, "PIN_LED_RED", 24)
    PIN_GREEN = getattr(config, "PIN_LED_GREEN", 25)
    LED_ACTIVE_HIGH = getattr(config, "LED_ACTIVE_HIGH", True)
    I2C_PORT = getattr(config, "I2C_BUS_ID", 1)
    I2C_ADDR = getattr(config, "I2C_ADDR_SSD1306", 0x3C)
    MAX_Z_MM = getattr(config, "MAX_Z_MM", 95.0)
    HOTSPOT_SSID = getattr(config, "HOTSPOT_SSID", "Hyperion-3D")
    HOTSPOT_IP = getattr(config, "HOTSPOT_IP", DEFAULT_HOTSPOT_IP)
except ImportError:
    PIN_MENU, PIN_START, PIN_STOP = 5, 6, 13
    PIN_RED, PIN_GREEN = 24, 25
    LED_ACTIVE_HIGH = True
    I2C_PORT = 1
    I2C_ADDR = 0x3C
    MAX_Z_MM = 95.0
    HOTSPOT_SSID = "Hyperion-3D"
    HOTSPOT_IP = DEFAULT_HOTSPOT_IP


def get_ip_address(interface: str = "wlan0", default_ip: str = DEFAULT_HOTSPOT_IP) -> str:
    """Dynamically resolve IPv4 address with robust fallback hierarchy.

    1. Query IPv4 address directly from the specified interface using 'ip -4 addr show <interface>'.
    2. Fallback to 'hostname -I' if interface parsing fails or interface has no IP.
    3. Fallback to default AP gateway (10.42.0.1) if no address is currently assigned.

    Catches all exceptions (TimeoutExpired, CalledProcessError, FileNotFoundError, etc.)
    and never raises or blocks the caller.
    """
    # 1. Direct interface lookup
    try:
        raw = subprocess.check_output(
            ["ip", "-4", "addr", "show", interface],
            timeout=1.5,
            stderr=subprocess.DEVNULL,
        )
        out = raw if isinstance(raw, str) else raw.decode("utf-8", errors="ignore")
        m = re.search(r"\binet\s+([0-9]+\.[0-9]+\.[0-9]+\.[0-9]+)", out)
        if m and not m.group(1).startswith("127."):
            return m.group(1)
        m = re.search(r"\b([0-9]+\.[0-9]+\.[0-9]+\.[0-9]+)(?:/\d+)?\b", out)
        if m and not m.group(1).startswith("127."):
            return m.group(1)
    except (subprocess.TimeoutExpired, subprocess.CalledProcessError, FileNotFoundError, OSError, Exception):
        pass

    # 2. Fallback to hostname -I
    try:
        raw = subprocess.check_output(
            ["hostname", "-I"],
            timeout=1.5,
            stderr=subprocess.DEVNULL,
        )
        out = raw if isinstance(raw, str) else raw.decode("utf-8", errors="ignore")
        for candidate in out.split():
            m = re.search(r"\b([0-9]+\.[0-9]+\.[0-9]+\.[0-9]+)\b", candidate)
            if m:
                ip = m.group(1)
                if not ip.startswith("127."):
                    return ip
    except (subprocess.TimeoutExpired, subprocess.CalledProcessError, FileNotFoundError, OSError, Exception):
        pass

    # 3. Default fallback gateway
    return default_ip

log = logging.getLogger("hyperion.ui")

# --------------------------------------------------------------------------- #
# Hardware constants
# --------------------------------------------------------------------------- #
W, H = 128, 64

# Boosted from 0.05 to 0.85 so 3-pin bicolor LEDs glow clearly.
# Flip LED_ACTIVE_HIGH to False if using a Common-Anode LED wired to 3.3V.
LED_MAX_DUTY = 0.85
BTN_BOUNCE = 0.06

# --------------------------------------------------------------------------- #
# UI tuning
# --------------------------------------------------------------------------- #
BOOT_TOTAL_S = 3.0
BOOT_BAR_S = 2.4
SAFE_MSG_S = 5.0
FRAME_DT = 1.0 / 12.0
METER_MAX_MM = 400.0
FONT_CANDIDATES = (
    "/usr/share/fonts/truetype/dejavu/DejaVuSans-Bold.ttf",
    "DejaVuSans-Bold.ttf",
)


# --------------------------------------------------------------------------- #
# Mini pixel icons (10x10 cell, top-left at x, y)
# --------------------------------------------------------------------------- #
def _icon_bolt(d, x, y):
    d.polygon([(x + 6, y), (x + 1, y + 5), (x + 4, y + 5),
               (x + 3, y + 9), (x + 8, y + 4), (x + 5, y + 4)], fill="white")


def _icon_cube(d, x, y):
    d.polygon([(x + 5, y), (x + 9, y + 2), (x + 9, y + 7),
               (x + 5, y + 9), (x + 1, y + 7), (x + 1, y + 2)], outline="white")
    d.line([(x + 1, y + 2), (x + 5, y + 4), (x + 9, y + 2)], fill="white")
    d.line([(x + 5, y + 4), (x + 5, y + 9)], fill="white")


def _icon_diamond(d, x, y):
    d.polygon([(x + 5, y), (x + 9, y + 5), (x + 5, y + 9), (x + 1, y + 5)], outline="white")
    d.rectangle((x + 4, y + 4, x + 5, y + 5), fill="white")


def _icon_wrench(d, x, y):
    d.line([(x + 1, y + 9), (x + 6, y + 4)], fill="white", width=2)
    d.ellipse((x + 5, y, x + 9, y + 4), fill="white")
    d.line([(x + 7, y + 2), (x + 9, y)], fill="black", width=1)


def _icon_wifi(d, x, y):
    for r in (7, 5, 3):
        d.arc((x + 5 - r, y + 9 - r, x + 5 + r, y + 9 + r), 225, 315, fill="white")
    d.rectangle((x + 4, y + 8, x + 5, y + 9), fill="white")


def _icon_power(d, x, y):
    d.arc((x + 1, y + 1, x + 9, y + 9), 300, 360, fill="white")
    d.arc((x + 1, y + 1, x + 9, y + 9), 0, 240, fill="white")
    d.line([(x + 5, y), (x + 5, y + 5)], fill="white", width=2)


def _icon_up(d, x, y):
    d.polygon([(x + 5, y), (x + 9, y + 4), (x + 6, y + 4), (x + 6, y + 9),
               (x + 4, y + 9), (x + 4, y + 4), (x + 1, y + 4)], fill="white")


def _icon_down(d, x, y):
    d.polygon([(x + 5, y + 9), (x + 9, y + 5), (x + 6, y + 5), (x + 6, y),
               (x + 4, y), (x + 4, y + 5), (x + 1, y + 5)], fill="white")


def _icon_home(d, x, y):
    d.polygon([(x + 5, y), (x + 9, y + 4), (x + 1, y + 4)], fill="white")
    d.rectangle((x + 2, y + 5, x + 8, y + 9), outline="white")


def _icon_mid(d, x, y):
    d.line([(x + 5, y), (x + 5, y + 9)], fill="white")
    d.line([(x + 2, y), (x + 8, y)], fill="white")
    d.line([(x + 2, y + 9), (x + 8, y + 9)], fill="white")
    d.rectangle((x + 3, y + 4, x + 7, y + 5), fill="white")


def _icon_rot(d, x, y):
    d.arc((x + 1, y + 1, x + 9, y + 9), 40, 330, fill="white")
    d.polygon([(x + 9, y), (x + 9, y + 4), (x + 6, y + 3)], fill="white")


def _icon_laser(d, x, y):
    d.ellipse((x + 1, y + 1, x + 8, y + 8), outline="white")
    d.rectangle((x + 4, y + 4, x + 5, y + 5), fill="white")


ICONS = {
    "bolt": _icon_bolt, "cube": _icon_cube, "diamond": _icon_diamond,
    "wrench": _icon_wrench, "wifi": _icon_wifi, "power": _icon_power,
    "up": _icon_up, "down": _icon_down, "home": _icon_home,
    "mid": _icon_mid, "rot": _icon_rot, "laser": _icon_laser,
}


def draw_icon(d, name, x, y):
    fn = ICONS.get(name)
    if fn:
        fn(d, int(x), int(y))


# --------------------------------------------------------------------------- #
# Fallback Hardware Stubs
# --------------------------------------------------------------------------- #
class MockLED:
    """Fallback stub for status LED when hardware PWM is unsupported or simulated."""
    def __init__(self, pin: int = 0, **kwargs):
        self.pin = pin
        self._val = 0.0

    @property
    def value(self) -> float:
        return self._val

    @value.setter
    def value(self, v: float) -> None:
        self._val = float(v)

    def close(self) -> None:
        pass


class MockButton:
    """Fallback stub for physical push-buttons when hardware GPIO is unavailable."""
    def __init__(self, pin: int = 0, **kwargs):
        self.pin = pin
        self.when_pressed = None

    def close(self) -> None:
        pass


# --------------------------------------------------------------------------- #
# UI Panel Class
# --------------------------------------------------------------------------- #
class HyperionUIPanel:
    MENU_ITEMS = (
        {"key": "STANDARD",  "title": "STANDARD",  "detail": "160pt · 1.0mm · 95L",  "icon": "cube",    "kind": "scan",  "points": 160},
        {"key": "HIGH_RES",  "title": "HIGH_RES",  "detail": "320pt · 0.5mm · 190L", "icon": "diamond", "kind": "scan",  "points": 320},
        {"key": "FAST",      "title": "FAST",      "detail": "64pt · 2.0mm · 47L",   "icon": "bolt",    "kind": "scan",  "points": 64},
        {"key": "TEST_MODE", "title": "TEST MODE", "detail": "7 DIAGNOSTIC TOOLS",   "icon": "wrench",  "kind": "test"},
        {"key": "SHOW_IP",   "title": "SHOW_IP",   "detail": "",                     "icon": "wifi",    "kind": "ip"},
        {"key": "POWER_OFF", "title": "POWER OFF", "detail": "PARK Z & HALT OS",     "icon": "power",   "kind": "power"},
    )

    TEST_TOOLS = (
        {"step": 1, "cmd": "1. LASER LIVE",        "title": "1. LASER LIVE",  "sub": "TOF SENSOR",     "icon": "laser", "label": "HOLD", "z_bar": False},
        {"step": 2, "cmd": "2. JOG Z +5mm (UP)",   "title": "2. JOG Z +5mm",  "sub": "+8000 STEPS UP", "icon": "up",    "label": "RUN",  "z_bar": True},
        {"step": 3, "cmd": "3. JOG Z -5mm (DN)",   "title": "3. JOG Z -5mm",  "sub": "-8000 STEPS DN", "icon": "down",  "label": "RUN",  "z_bar": True},
        {"step": 4, "cmd": "4. SET Z = 0mm (HOME)","title": "4. SET Z = 0mm", "sub": "CALIBRATE HOME", "icon": "home",  "label": "SAVE", "z_bar": True},
        {"step": 5, "cmd": "5. SET Z = 47.5 (MID)","title": "5. SET Z = 47.5","sub": "CALIBRATE MID",  "icon": "mid",   "label": "SAVE", "z_bar": True},
        {"step": 6, "cmd": "6. JOG THETA 45 DEG",  "title": "6. TURNTABLE",   "sub": "ROTATE 45 DEG",  "icon": "rot",   "label": "RUN",  "z_bar": False},
        {"step": 7, "cmd": "7. TEST STATUS LED",   "title": "7. STATUS LED",  "sub": "CYCLE RED/GRN",  "icon": "bolt",  "label": "TEST", "z_bar": False},
    )

    def __init__(self, orchestrator=None, autostart=True, **kwargs):
        self.orch = orchestrator

        self.menu_index = 0
        self.test_index = 0
        self.in_test_mode = False
        self.laser_hold = False
        self.ip_address = self._get_ip()
        self._last_ip_check = time.monotonic()
        self._ip_refreshing = False

        self._held_mm = None
        self._booting = (
            os.environ.get("SKIP_SPLASH", "0") != "1"
            and os.environ.get("MOCK_HARDWARE", "0") != "1"
        )
        self._shutdown_phase = None
        self._shutdown_t0 = 0.0
        self._busy_text = None
        self._flash_text = None
        self._flash_until = 0.0
        self._scan_launching = False
        self._active_points = self.MENU_ITEMS[0]["points"]
        self._dist_cache = (0.0, None)
        self._manual_led_state = None
        self._last_push_time = 0.0

        self._busy_lock = threading.Lock()
        self._launch_lock = threading.Lock()
        self._frame_lock = threading.Lock()
        self._last_frame = None
        self._running = False
        self._thread = None

        self._fonts = {}
        self._scratch = ImageDraw.Draw(Image.new("1", (1, 1)))

        # Display init
        self.device = None
        self._oled_wrapper = None
        if os.environ.get("MOCK_HARDWARE", "0") != "1":
            try:
                from hardware.display import OLEDDisplay

                self._oled_wrapper = OLEDDisplay(port=I2C_PORT, address=I2C_ADDR, width=W, height=H)
                self.device = self._oled_wrapper.device
            except Exception as e:
                log.warning("OLED init failed (%s)", e)
                self.device = None

        # Buttons (active LOW)
        try:
            self.btn_menu = Button(PIN_MENU, pull_up=True, bounce_time=BTN_BOUNCE)
            self.btn_start = Button(PIN_START, pull_up=True, bounce_time=BTN_BOUNCE)
            self.btn_stop = Button(PIN_STOP, pull_up=True, bounce_time=BTN_BOUNCE)

            self.btn_menu.when_pressed = self._on_menu
            self.btn_start.when_pressed = self._on_start
            self.btn_stop.when_pressed = self._on_stop
        except Exception as e:
            log.warning("Button hardware init failed (%s), using mock buttons", e)
            try:
                self.btn_menu = Button(PIN_MENU)
                self.btn_start = Button(PIN_START)
                self.btn_stop = Button(PIN_STOP)
            except Exception:
                self.btn_menu = MockButton(PIN_MENU)
                self.btn_start = MockButton(PIN_START)
                self.btn_stop = MockButton(PIN_STOP)

        # Status LEDs
        try:
            self.led_red = PWMLED(PIN_RED, active_high=LED_ACTIVE_HIGH)
            self.led_green = PWMLED(PIN_GREEN, active_high=LED_ACTIVE_HIGH)
            self.led_red.value = 0.0
            self.led_green.value = 0.0
        except Exception as e:
            log.warning("LED hardware init failed (%s), using mock LEDs", e)
            try:
                self.led_red = PWMLED(PIN_RED)
                self.led_green = PWMLED(PIN_GREEN)
            except Exception:
                self.led_red = MockLED(PIN_RED)
                self.led_green = MockLED(PIN_GREEN)

        if autostart:
            self.start()
        else:
            self._booting = False

    # ------------------------------------------------------------------ #
    # Lifecycle
    # ------------------------------------------------------------------ #
    def start(self):
        if self._thread and self._thread.is_alive():
            return
        self._running = True
        self._thread = threading.Thread(target=self._ui_loop, name="HyperionUI", daemon=True)
        self._thread.start()

    def run_forever(self):
        self.start()
        try:
            while self._running:
                time.sleep(0.5)
        except KeyboardInterrupt:
            pass
        finally:
            self.stop()

    def stop(self):
        self._running = False
        if self._thread and self._thread.is_alive() and self._thread is not threading.current_thread():
            self._thread.join(timeout=1.5)
        self._blank_display()
        for led in (self.led_red, self.led_green):
            try:
                led.value = 0.0
            except Exception:
                pass
        for dev in (self.btn_menu, self.btn_start, self.btn_stop, self.led_red, self.led_green):
            try:
                dev.close()
            except Exception:
                pass

    cleanup = stop
    close = stop

    def _blank_display(self):
        if not self.device:
            return
        with I2C_LOCK:
            with self._frame_lock:
                try:
                    self.device.clear()
                    self.device.hide()
                except Exception:
                    log.exception("Could not blank OLED")

    # ------------------------------------------------------------------ #
    # Backward Compatibility Methods for main.py & orchestrator
    # ------------------------------------------------------------------ #
    def set_led_state(self, state: str) -> None:
        """Compatibility method called by ScannerController._set_state."""
        self._manual_led_state = str(state).upper() if state else "IDLE"
        try:
            self._update_leds(time.monotonic())
        except Exception:
            pass

    def sync_preset(self, preset_name: str) -> None:
        """Synchronizes active OLED menu selection with orchestrator preset."""
        key = str(preset_name).upper().strip()
        for idx, item in enumerate(self.MENU_ITEMS):
            if item.get("key") == key:
                self.menu_index = idx
                self._active_points = item.get("points", self._active_points)
                break

    def update_oled(self, **kwargs) -> None:
        """Compatibility wrapper for main.py telemetry refresh."""
        if "preset" in kwargs and kwargs["preset"]:
            self.sync_preset(kwargs["preset"])
        self.render()

    def render(self) -> None:
        """Forces immediate OLED frame push."""
        if self.device and self._running:
            try:
                self._push(self._render(time.monotonic()))
            except Exception:
                pass

    @staticmethod
    def _detect_local_ip() -> str:
        """Compatibility static method for main.py."""
        return HyperionUIPanel._get_ip()

    def get_live_ip(self) -> str:
        """Compatibility instance method for main.py."""
        return self.ip_address

    # ------------------------------------------------------------------ #
    # Render loop
    # ------------------------------------------------------------------ #
    def _ui_loop(self):
        if os.environ.get("SKIP_SPLASH", "0") != "1":
            try:
                self._play_boot()
            except Exception:
                log.exception("Boot splash failed")
        self._booting = False

        while self._running:
            t0 = time.monotonic()
            try:
                self._push(self._render(t0))
                self._update_leds(t0)
            except Exception:
                log.exception("UI render error")
                time.sleep(0.25)
            # Throttle OLED rendering to <= 2 Hz (500 ms) while active scanning; 12 Hz otherwise
            target_dt = 0.50 if self._is_scanning() else FRAME_DT
            time.sleep(max(0.0, target_dt - (time.monotonic() - t0)))

    def _push(self, img):
        if not self.device:
            return
        now = time.monotonic()
        if self._is_scanning() and (now - self._last_push_time < 0.48):
            return
        data = img.tobytes()
        if data == self._last_frame:
            return
        with I2C_LOCK:
            with self._frame_lock:
                if not self._running and self._shutdown_phase is None:
                    return
                try:
                    self.device.display(img)
                    self._last_frame = data
                    self._last_push_time = now
                except (OSError, Exception) as e:
                    log.warning("OLED I2C display error (%s); skipping frame", e)

    def _canvas(self):
        img = Image.new("1", (W, H), 0)
        return img, ImageDraw.Draw(img)

    def _render(self, now):
        img, d = self._canvas()
        if self._shutdown_phase:
            self._screen_shutdown(d, now)
        elif self._is_scanning():
            self.in_test_mode = False
            self._screen_scanning(d, now)
        elif self.in_test_mode:
            self._screen_test(d, now)
        else:
            self._screen_menu(d, now)
        return img

    # ------------------------------------------------------------------ #
    # Boot Splash (3.0s)
    # ------------------------------------------------------------------ #
    def _play_boot(self):
        t_start = time.monotonic()
        while self._running:
            now = time.monotonic()
            el = now - t_start
            if el >= BOOT_TOTAL_S:
                break
            try:
                self._push(self._draw_boot(min(el / BOOT_BAR_S, 1.0), el))
            except Exception as e:
                log.warning("Boot splash draw glitch: %s", e)
            self._update_leds(now)
            time.sleep(0.04)

    def _draw_boot(self, p, el):
        img, d = self._canvas()

        # Corner HUD brackets
        arm = 8
        for x0, y0, sx, sy in ((0, 0, 1, 1), (W - 1, 0, -1, 1),
                               (0, H - 1, 1, -1), (W - 1, H - 1, -1, -1)):
            d.line([(x0, y0), (x0 + sx * arm, y0)], fill="white", width=2)
            d.line([(x0, y0), (x0, y0 + sy * arm)], fill="white", width=2)

        # Yellow Zone (Y: 0-14): Top Tagline
        d.rounded_rectangle((22, 1, 105, 13), radius=3, fill="white")
        self._text(d, "LASER STUDIO OS", self._font(8), 64, 7, fill="black", align="m")

        # Blue Zone (Y: 16-63): Main Brand & Sweeping Laser Bar
        tf = self._fit("HYPERION 3D", 112, (15, 14, 13, 12))
        self._text(d, "HYPERION 3D", tf, 64, 26, align="m")

        d.rounded_rectangle((12, 37, 115, 45), radius=2, outline="white")
        fw = int(p * 100)
        if fw > 0:
            d.rectangle((14, 39, 14 + fw - 1, 43), fill="white")

        pct = int(round(p * 100))
        stage = "READY" if p >= 1.0 else ("I2C BUS" if p < 0.3 else ("OPTICS" if p < 0.65 else "KINEMATICS"))
        self._text(d, "%s · %d%%" % (stage, pct), self._font(8), 64, 55, align="m")
        return img

    # ------------------------------------------------------------------ #
    # Screen 1: Main Menu Carousel
    # ------------------------------------------------------------------ #
    def _screen_menu(self, d, now):
        item = self.MENU_ITEMS[self.menu_index]
        overlay = self._overlay(now)

        state_nm = self._state_name()
        badge = "BUSY" if self._busy_text else ("NET" if item["kind"] == "ip" else ("HOME" if state_nm in ("HOMING", "ABORTING") else "READY"))
        self._draw_header(d, badge, self._z_text())
        self._draw_card(d, has_scrollbar=True)
        self._draw_vscroll(d, self.menu_index, len(self.MENU_ITEMS))

        if overlay:
            self._draw_overlay(d, overlay[0], overlay[1], now, max_x=119)
        elif item["kind"] == "ip":
            self._draw_ip_card(d)
        else:
            # Left & Right Carousel Chevrons
            d.polygon([(5, 32), (9, 28), (9, 36)], fill="white")
            d.polygon([(115, 32), (111, 28), (111, 36)], fill="white")
            self._draw_preset_card(d, item["icon"], item["title"], item["detail"])

        kind = item["kind"]
        if kind == "scan":
            keys = ("MENU", "START", "HOME")
        elif kind == "test":
            keys = ("MENU", "OPEN", "BACK")
        elif kind == "ip":
            keys = ("MENU", "PING", "BACK")
        else:
            keys = ("MENU", "OFF", "BACK")
        self._draw_softkeys(d, *keys)

    def _draw_preset_card(self, d, icon, title, detail):
        # Top Row of Card: Icon + Bold Title centered between X=12..108
        tf = self._fit(title, 82, (12, 11, 10, 9))
        tw = self._width(title, tf)
        sx = 12 + (96 - (14 + tw)) / 2.0
        draw_icon(d, icon, sx, 20)
        self._text(d, title, tf, sx + 14, 25)

        # Bottom Row of Card: Inverted Spec Pill for high contrast
        if detail:
            df = self._fit(detail, 94, (8, 7))
            dw = int(self._width(detail, df)) + 10
            px0 = int(60 - dw / 2)
            d.rounded_rectangle((px0, 34, px0 + dw, 45), radius=2, fill="white")
            self._text(d, detail, df, 60, 39.5, fill="black", align="m")

    def _draw_ip_card(self, d):
        now = time.monotonic()
        if now - self._last_ip_check > 5.0 and not self._ip_refreshing:
            self._last_ip_check = now
            self._ip_refreshing = True

            def _bg_worker():
                try:
                    resolved = self._get_ip()
                    if resolved:
                        self.ip_address = resolved
                finally:
                    self._ip_refreshing = False

            threading.Thread(target=_bg_worker, name="UIIpRefresh", daemon=True).start()

        draw_icon(d, "wifi", 7, 21)
        ssid = getattr(config, "HOTSPOT_SSID", HOTSPOT_SSID) if "config" in globals() else HOTSPOT_SSID
        line1 = f"SSID: {ssid}"
        f1 = self._fit(line1, 96, (8, 7, 6))
        self._text(d, line1, f1, 21, 23)

        line2 = f"IP: {self.ip_address}"
        f2 = self._fit(line2, 96, (8, 7, 6))
        self._text(d, line2, f2, 21, 32.5)

        line3 = "URL: hyperion.local"
        f3 = self._fit(line3, 96, (8, 7, 6))
        self._text(d, line3, f3, 21, 42)

    # ------------------------------------------------------------------ #
    # Screen 2: Diagnostic Test & Calibration Sub-Menu
    # ------------------------------------------------------------------ #
    def _screen_test(self, d, now):
        tool = self.TEST_TOOLS[self.test_index]
        overlay = self._overlay(now)

        self._draw_header(d, "BUSY" if self._busy_text else "TEST", self._z_text())
        self._draw_card(d, has_scrollbar=True)
        self._draw_vscroll(d, self.test_index, len(self.TEST_TOOLS))

        if overlay:
            self._draw_overlay(d, overlay[0], overlay[1], now, max_x=119)
        elif tool["icon"] == "laser":
            self._draw_laser_live(d, now)
        elif tool.get("z_bar"):
            self._draw_z_tool_card(d, tool)
        else:
            self._draw_preset_card(d, tool["icon"], tool["title"], tool["sub"])

        mid = ("LIVE" if self.laser_hold else "HOLD") if tool["icon"] == "laser" else tool["label"]
        self._draw_softkeys(d, "NEXT", mid, "EXIT")

    def _draw_laser_live(self, d, now):
        mm = self._distance(now)
        self._text(d, "1. TOF LASER", self._font(8), 7, 23)

        if self.laser_hold:
            d.rounded_rectangle((84, 19, 114, 27), radius=2, fill="white")
            self._text(d, "HOLD", self._font(7), 99, 23, fill="black", align="m")

        txt = "%d" % mm if mm is not None else "---"
        nf = self._fit(txt, 42, (14, 12, 10))
        self._text_base(d, txt, nf, 7, 43)
        self._text_base(d, "mm", self._font(8), 7 + self._width(txt, nf) + 2, 43)

        # Rangefinder bar with ticks
        frac = 0.0 if mm is None else max(0.0, min(1.0, mm / METER_MAX_MM))
        d.rectangle((64, 32, 114, 39), outline="white")
        fw = int(frac * 48)
        if fw > 0:
            d.rectangle((65, 33, 65 + fw - 1, 38), fill="white")
        for i in range(5):
            x = 64 + int(i * 50 / 4)
            d.line([(x, 40), (x, 43)], fill="white")

    def _draw_z_tool_card(self, d, tool):
        draw_icon(d, tool["icon"], 7, 20)
        tf = self._fit(tool["title"], 92, (10, 9, 8))
        self._text(d, tool["title"], tf, 21, 25)

        # Live Z-Rail Position Bar (0mm to 95mm)
        z_now = self._z_val()
        frac = max(0.0, min(1.0, z_now / MAX_Z_MM))
        self._text(d, "0", self._font(7), 8, 39.5)
        d.rounded_rectangle((16, 35, 92, 43), radius=2, outline="white")
        fw = int(frac * 74)
        if fw > 0:
            d.rectangle((17, 36, 17 + fw, 42), fill="white")
        self._text(d, "95", self._font(7), 95, 39.5)

    # ------------------------------------------------------------------ #
    # Screen 3: Active Scanning Dashboard
    # ------------------------------------------------------------------ #
    def _screen_scanning(self, d, now):
        try:
            layer, total, pct = self._scan_info()
            st_name = self._state_name()
            phase = getattr(self.orch, "phase", getattr(self.orch, "state", st_name))
            is_probing = (str(phase).upper() == "PROBING" or st_name == "PROBING")

            if is_probing:
                header_badge = "CALIBRATING HEIGHT..."
                right_text = ""
            elif st_name == "PAUSED":
                header_badge = "PAUSED"
                right_text = "L:%d/%d" % (layer, total)
            else:
                header_badge = "SCANNING"
                right_text = "L:%d/%d" % (layer, total)

            if right_text:
                self._draw_header(d, header_badge, right_text)
            else:
                bf = self._font(7) if self._width(header_badge, self._font(8)) > 115 else self._font(8)
                d.rounded_rectangle((0, 1, 127, 13), radius=3, fill="white")
                self._text(d, header_badge, bf, 64, 7, fill="black", align="m")

            self._draw_card(d, has_scrollbar=False)

            # Left Column: Giant Percentage
            self._text_base(d, "%d%%" % pct, self._fit("100%", 48, (14, 13, 12)), 8, 33)

            # Vertical Divider & Right Telemetry Column
            d.line([(58, 20), (58, 34)], fill="white")

            # Telemetry: Remaining time & Accuracy %
            rem_s = getattr(self.orch, "remaining_s", None)
            if rem_s is not None and rem_s > 0:
                if rem_s >= 60:
                    rem_str = "%dm%02ds" % (int(rem_s // 60), int(rem_s % 60))
                else:
                    rem_str = "%ds" % int(rem_s)
            else:
                rem_str = "---"

            acc_val = getattr(self.orch, "accuracy_pct", 100.0)
            acc_str = "%.0f%%" % float(acc_val)

            # Top telemetry line: Remaining time
            self._text(d, "R: %s" % rem_str, self._font(7), 62, 23)
            # Bottom telemetry line: Z height & Accuracy %
            self._text(d, "%s A:%s" % (self._z_text(), acc_str), self._font(7), 62, 31.5)

            # Bottom 22-Segment Progress Bar
            segs = 22
            exact = pct / 100.0 * segs
            full = int(exact)
            blink = int(now * 4) % 2 == 0
            for i in range(segs):
                x = 8 + i * 5
                box = (x, 38, x + 3, 44)
                if i < full:
                    d.rectangle(box, fill="white")
                elif i == full and pct < 100 and blink:
                    d.rectangle((x, 41, x + 3, 44), fill="white")
                    d.rectangle(box, outline="white")
                else:
                    d.rectangle(box, outline="white")

            mid_label = "RESUME" if st_name == "PAUSED" else "PAUSE"
            self._draw_softkeys(d, None, mid_label, "ABORT")
        except Exception as exc:
            log.warning("OLED _screen_scanning exception: %s", exc)

    # ------------------------------------------------------------------ #
    # Screen 4: Two-Stage Safe Shutdown
    # ------------------------------------------------------------------ #
    def _screen_shutdown(self, d, now):
        self._draw_header(d, "SHUTDOWN", self._z_text())
        self._draw_card(d, has_scrollbar=False)

        if self._shutdown_phase == "PARK":
            self._draw_overlay(d, "PARKING Z-AXIS", True, now, max_x=125)
        else:
            rem = max(0.0, SAFE_MSG_S - (now - self._shutdown_t0))
            secs = int(math.ceil(rem))
            self._text(d, "UNPLUG IN %ds" % secs, self._font(10), 64, 26, align="m")
            d.rounded_rectangle((14, 36, 113, 43), radius=2, outline="white")
            fw = int((rem / SAFE_MSG_S) * 96)
            if fw > 0:
                d.rectangle((16, 38, 16 + fw - 1, 41), fill="white")

        d.rounded_rectangle((14, 51, 113, 63), radius=3, fill="white")
        self._text(d, "HALTING SYSTEM", self._font(8), 64, 57, fill="black", align="m")

    # ------------------------------------------------------------------ #
    # Shared UI Components
    # ------------------------------------------------------------------ #
    def _draw_header(self, d, badge, right_text):
        """Clean 2-element header in the Y 0-14 yellow zone (no cramping)."""
        bf = self._font(8)
        bw = int(self._width(badge, bf)) + 8
        d.rounded_rectangle((0, 1, bw, 13), radius=3, fill="white")
        self._text(d, badge, bf, bw / 2.0, 7, fill="black", align="m")

        rf = self._font(8)
        rw = int(self._width(right_text, rf)) + 8
        rx0 = 127 - rw
        d.rounded_rectangle((rx0, 1, 127, 13), radius=3, outline="white")
        self._text(d, right_text, rf, (rx0 + 127) / 2.0, 7, align="m")

    def _draw_card(self, d, has_scrollbar=False):
        right_x = 119 if has_scrollbar else 126
        d.rounded_rectangle((1, 17, right_x, 48), radius=4, outline="white")

    def _draw_vscroll(self, d, idx, count):
        """Draws a vertical elevator position track on X=123..126."""
        for i in range(count):
            y = 18 + i * 5
            if i == idx:
                d.rectangle((122, y, 126, y + 3), fill="white")
            else:
                d.point((124, y + 1), fill="white")

    def _draw_overlay(self, d, text, animated, now, max_x=119):
        cx = (1 + max_x) / 2.0
        if animated:
            f = self._fit(text + "...", max_x - 12, (11, 10, 9, 8))
            self._text(d, text, f, cx, 26, align="m")
            d.rounded_rectangle((12, 36, max_x - 10, 42), radius=2, outline="white")
            track_w = (max_x - 10) - 12 - 24
            ph = (now / 1.1) % 1.0
            pos = ph * 2 if ph < 0.5 else 2 - ph * 2
            bx = 14 + int(pos * max(1, track_w))
            d.rectangle((bx, 38, bx + 20, 40), fill="white")
        else:
            f = self._fit(text, max_x - 12, (13, 12, 10))
            self._text(d, text, f, cx, 32, align="m")

    def _draw_softkeys(self, d, left, mid, right):
        specs = (
            (left, (0, 51, 38, 63), False, self.btn_menu),
            (mid, (43, 51, 84, 63), True, self.btn_start),
            (right, (89, 51, 127, 63), False, self.btn_stop),
        )
        for label, box, filled, btn in specs:
            if label is None:
                continue
            try:
                pressed = bool(btn.is_pressed)
            except Exception:
                pressed = False
            inverted = filled != pressed
            if inverted:
                d.rounded_rectangle(box, radius=3, fill="white")
            else:
                d.rounded_rectangle(box, radius=3, outline="white")
            f = self._fit(label, (box[2] - box[0]) - 6, (8, 7, 6))
            self._text(d, label, f, (box[0] + box[2]) / 2.0, 57,
                       fill="black" if inverted else "white", align="m")

    # ------------------------------------------------------------------ #
    # Font & Text Helpers
    # ------------------------------------------------------------------ #
    def _font(self, size):
        f = self._fonts.get(size)
        if f is None:
            for name in FONT_CANDIDATES:
                try:
                    f = ImageFont.truetype(name, size)
                    break
                except (OSError, IOError):
                    continue
            if f is None:
                try:
                    f = ImageFont.load_default(size=size)
                except TypeError:
                    f = ImageFont.load_default()
            self._fonts[size] = f
        return f

    def _bbox(self, text, font):
        try:
            return self._scratch.textbbox((0, 0), text, font=font)
        except Exception:
            w, h = font.getsize(text)
            return (0, 0, w, h)

    def _width(self, text, font):
        bb = self._bbox(text, font)
        return bb[2] - bb[0]

    def _fit(self, text, max_w, sizes):
        for s in sizes:
            f = self._font(s)
            if self._width(text, f) <= max_w:
                return f
        return self._font(sizes[-1])

    def _text(self, d, text, font, x, cy, fill="white", align="l"):
        bb = self._bbox(text, font)
        hb = self._bbox("H", font)
        w = bb[2] - bb[0]
        x0 = x - w / 2.0 if align == "m" else (x - w if align == "r" else x)
        y = cy - (hb[1] + hb[3]) / 2.0
        d.text((int(round(x0 - bb[0])), int(round(y))), text, font=font, fill=fill)

    def _text_base(self, d, text, font, x, base_y, fill="white"):
        bb = self._bbox(text, font)
        hb = self._bbox("H", font)
        d.text((int(round(x - bb[0])), int(round(base_y - hb[3]))), text, font=font, fill=fill)

    # ------------------------------------------------------------------ #
    # Orchestrator Helpers
    # ------------------------------------------------------------------ #
    @staticmethod
    def _first_attr(obj, names, default=None):
        for n in names:
            try:
                v = getattr(obj, n)
            except Exception:
                continue
            if v is not None and not callable(v):
                return v
        return default

    def _state_name(self):
        st = getattr(self.orch, "state", None)
        name = getattr(st, "name", None) or str(st)
        return name.upper().split(".")[-1]

    def _is_scanning(self):
        name = self._state_name()
        return name in ("SCANNING", "PROBING", "HOMING", "SCAN", "RUNNING", "PAUSED") or name.startswith("SCANNING")

    def _z_val(self):
        try:
            return float(self.orch.motors.current_z_mm)
        except Exception:
            return 0.0

    def _z_text(self):
        try:
            return "Z:%.1fmm" % float(self.orch.motors.current_z_mm)
        except Exception:
            return "Z:--.-mm"

    def _distance(self, now, ttl=0.15):
        if self.laser_hold and self.in_test_mode:
            return self._held_mm
        t, val = self._dist_cache
        if now - t < ttl:
            return val
        val = None
        try:
            raw = None
            if self._is_scanning():
                raw = self._first_attr(self.orch, ("last_dist_mm", "last_distance_mm", "current_distance_mm", "distance_mm"))
            elif self.orch and hasattr(self.orch, "sensor") and hasattr(self.orch.sensor, "read_mm"):
                raw = self.orch.sensor.read_mm()
            if raw is not None:
                v = int(round(float(raw)))
                val = v if v >= 0 else None
        except Exception:
            val = None
        self._dist_cache = (now, val)
        return val

    def _scan_info(self):
        o = self.orch

        def as_int(v, default=0):
            try:
                return int(float(v))
            except Exception:
                return default

        layer = as_int(self._first_attr(o, ("current_layer", "layer", "layer_index", "current_step"), 0))
        total = as_int(self._first_attr(o, ("total_layers", "num_layers", "total_steps"), 0))
        if total <= 0:
            total = self._active_points
        layer = max(0, min(layer, total))

        raw = self._first_attr(o, ("progress_pct", "progress", "percent"), None)
        pct = None
        if raw is not None:
            try:
                v = float(raw)
                pct = v * 100.0 if (isinstance(raw, float) and v <= 1.0) else v
            except Exception:
                pct = None
        if pct is None:
            pct = (layer * 100.0 / total) if total else 0.0
        return layer, total, int(max(0, min(100, round(pct))))

    @staticmethod
    def _get_ip(interface: str = "wlan0") -> str:
        return get_ip_address(interface=interface)

    @staticmethod
    def get_ip_address(interface: str = "wlan0", default_ip: str = DEFAULT_HOTSPOT_IP) -> str:
        return get_ip_address(interface=interface, default_ip=default_ip)

    # ------------------------------------------------------------------ #
    # Async Overlays & LEDs
    # ------------------------------------------------------------------ #
    def _flash(self, text, dur=0.8):
        self._flash_text = text
        self._flash_until = time.monotonic() + dur

    def _overlay(self, now):
        if self._busy_text:
            return self._busy_text, True
        if self._flash_text and now < self._flash_until:
            return self._flash_text, False
        return None

    def _run_async(self, label, fn, *args):
        if not self._busy_lock.acquire(blocking=False):
            return
        self._busy_text = label

        def worker():
            ok = True
            try:
                fn(*args)
            except Exception:
                log.exception("Action '%s' failed", label)
                ok = False
            finally:
                self._busy_text = None
                self._busy_lock.release()
            self._flash("DONE" if ok else "ERROR")

        threading.Thread(target=worker, name="UIAction", daemon=True).start()

    def _update_leds(self, now):
        red = green = 0.0
        if self._manual_led_state == "OFF":
            red = 0.0
            green = 0.0
        elif self._manual_led_state == "ERROR":
            red = 1.0
            green = 0.0
        elif self._manual_led_state == "PAUSED":
            red = 0.7
            green = 0.7
        elif self._booting:
            green = 0.5 + 0.5 * math.sin(now * 8)
        elif self._shutdown_phase:
            red = 1.0
        elif self._is_scanning():
            red = 0.4 + 0.6 * (0.5 + 0.5 * math.sin(now * 4))
        elif self.in_test_mode:
            red = 0.6
            green = 0.6
        else:
            green = 1.0
        try:
            self.led_red.value = LED_MAX_DUTY * max(0.0, min(1.0, red))
            self.led_green.value = LED_MAX_DUTY * max(0.0, min(1.0, green))
        except Exception:
            pass

    # ------------------------------------------------------------------ #
    # Button Handlers
    # ------------------------------------------------------------------ #
    def _inputs_locked(self):
        return self._booting or self._shutdown_phase is not None or self._is_scanning()

    def _on_menu(self):
        if self._inputs_locked():
            return
        if self.in_test_mode:
            self.test_index = (self.test_index + 1) % len(self.TEST_TOOLS)
            self.laser_hold = False
            return
        self.menu_index = (self.menu_index + 1) % len(self.MENU_ITEMS)
        item = self.MENU_ITEMS[self.menu_index]
        if item["kind"] == "scan":
            self._apply_preset(item)
        elif item["kind"] == "ip":
            threading.Thread(target=self._refresh_ip, daemon=True).start()

    def _on_start(self):
        if self._booting or self._shutdown_phase is not None:
            return
        if self._is_scanning():
            # Allow pausing/resuming active scan with middle button
            pause_fn = getattr(self.orch, "toggle_pause", getattr(self.orch, "toggle_scan", None))
            if pause_fn:
                threading.Thread(target=pause_fn, name="UITogglePause", daemon=True).start()
            return

        if self.in_test_mode:
            self._test_start()
            return

        item = self.MENU_ITEMS[self.menu_index]
        kind = item["kind"]
        if kind == "scan":
            self._start_scan(item)
        elif kind == "test":
            self.in_test_mode = True
            self.test_index = 0
            self.laser_hold = False
        elif kind == "ip":
            self._run_async("PINGING IP", self._refresh_ip)
        elif kind == "power":
            self._begin_shutdown()

    def _on_stop(self):
        if self._booting or self._shutdown_phase is not None:
            return

        if self._is_scanning():
            threading.Thread(target=self._abort_scan, name="UIAbort", daemon=True).start()
            return

        if self.in_test_mode:
            self.in_test_mode = False
            self.laser_hold = False
            self._goto_standard()
            return

        item = self.MENU_ITEMS[self.menu_index]
        if item["kind"] == "scan":
            home_fn = getattr(self.orch, "home_z", getattr(getattr(self.orch, "motors", None), "home_z", None))
            if home_fn:
                self._run_async("HOMING Z", home_fn)
        else:
            self._goto_standard()

    # ------------------------------------------------------------------ #
    # Actions
    # ------------------------------------------------------------------ #
    def _goto_standard(self):
        self.menu_index = 0
        self._apply_preset(self.MENU_ITEMS[0])

    def _apply_preset(self, item):
        try:
            self.orch.set_preset(item["key"])
            self._active_points = item["points"]
        except Exception:
            log.exception("set_preset(%s) failed", item["key"])

    def _refresh_ip(self):
        self.ip_address = self._get_ip()
        self._last_ip_check = time.monotonic()

    def _start_scan(self, item):
        with self._launch_lock:
            if self._scan_launching:
                return
            self._scan_launching = True
        self._active_points = item["points"]

        def worker():
            try:
                preset_key = item["key"]
                if hasattr(self.orch, "start_scan"):
                    started = self.orch.start_scan(preset=preset_key)
                    if not started:
                        self._flash("BUSY")
                else:
                    self.orch.set_preset(preset_key)
                    self.orch.toggle_scan()
            except Exception:
                log.exception("Could not start scan")
                self._flash("ERROR")
            finally:
                self._scan_launching = False

        threading.Thread(target=worker, name="UIScanStart", daemon=True).start()

    def _abort_scan(self):
        try:
            if hasattr(self.orch, "stop"):
                self.orch.stop()
            elif hasattr(self.orch, "abort_scan"):
                self.orch.abort_scan()
        except Exception:
            log.exception("abort_scan failed")
            self._flash("ERROR")

    def _test_start(self):
        tool = self.TEST_TOOLS[self.test_index]
        if tool["icon"] == "laser":
            if self.laser_hold:
                self.laser_hold = False
            else:
                self._held_mm = self._dist_cache[1]
                self.laser_hold = True
            return
        self._run_async(tool["label"], self._exec_test_tool, tool)

    def _exec_test_tool(self, tool):
        fn = self.orch.run_diagnostic_step
        try:
            takes_arg = len(inspect.signature(fn).parameters) > 0
        except (TypeError, ValueError):
            takes_arg = True
        if takes_arg:
            # Send full string command ("2. JOG Z +5mm (UP)") for string-based orchestrators
            fn(tool["cmd"])
        else:
            fn()

    # ------------------------------------------------------------------ #
    # Safe Shutdown
    # ------------------------------------------------------------------ #
    def _begin_shutdown(self):
        self._shutdown_phase = "PARK"
        threading.Thread(target=self._shutdown_worker, name="UIShutdown", daemon=True).start()

    def _shutdown_worker(self):
        # 1. Immediately abort active scan if running and wait at most 1.0s for worker thread to exit
        try:
            if hasattr(self.orch, "_abort_event"):
                self.orch._abort_event.set()
            if hasattr(self.orch, "_paused"):
                self.orch._paused = False
            if hasattr(self.orch, "_pause_event"):
                self.orch._pause_event.set()
            if hasattr(self.orch, "stop"):
                self.orch.stop()
        except Exception:
            log.exception("Scan stop failed during shutdown")

        scan_thread = getattr(self.orch, "_scan_thread", None)
        if scan_thread and scan_thread.is_alive() and scan_thread is not threading.current_thread():
            scan_thread.join(timeout=1.0)

        # 2. Immediately de-energize steppers (STEP LOW, DIR LOW, ENABLE HIGH) - do NOT block on slow home_z
        try:
            if hasattr(self.orch, "motors"):
                if hasattr(self.orch.motors, "release"):
                    self.orch.motors.release()
                elif hasattr(self.orch.motors, "disable"):
                    self.orch.motors.disable()
        except Exception:
            log.exception("Motor release failed during shutdown")

        self._shutdown_t0 = time.monotonic()
        self._shutdown_phase = "SAFE"
        try:
            self.render()
        except Exception:
            pass
        time.sleep(SAFE_MSG_S)

        self._running = False
        if self._thread and self._thread.is_alive() and self._thread is not threading.current_thread():
            self._thread.join(timeout=0.5)
        self._blank_display()
        for led in (self.led_red, self.led_green):
            try:
                led.value = 0.0
            except Exception:
                pass

        # Final stepper release verification right before poweroff
        try:
            if hasattr(self.orch, "motors") and hasattr(self.orch.motors, "release"):
                self.orch.motors.release()
        except Exception:
            pass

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
                pass

    def get_display_status(self) -> dict:
        """Returns OLED display hardware status and driver details."""
        try:
            from hardware.display import get_display_status
            return get_display_status()
        except Exception:
            return {
                "driver": "luma.oled",
                "addr": f"0x{I2C_ADDR:02x}",
                "ok": self.device is not None,
                "last_error": None if self.device is not None else "device not initialized",
            }


# Backward compatibility aliases for hardware/__init__.py and main.py
ScannerUIPanel = HyperionUIPanel
UIPanelController = HyperionUIPanel


if __name__ == "__main__":
    raise SystemExit("HyperionUIPanel is a library module - instantiate it from the orchestrator.")
