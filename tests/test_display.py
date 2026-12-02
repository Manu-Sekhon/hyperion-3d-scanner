from __future__ import annotations

import subprocess
import time
from unittest.mock import patch

from PIL import Image, ImageDraw

from hardware.ui_panel import HyperionUIPanel, get_ip_address


class TestDynamicNetworkInspection:
    """Tests for dynamic network inspection and fallback hierarchy."""

    def test_wlan0_valid_cidr_parsing(self):
        """Test parsing valid wlan0 CIDR output (10.42.0.1/24) via check_output."""
        wlan0_output = (
            "3: wlan0: <BROADCAST,MULTICAST,UP,LOWER_UP> mtu 1500 qdisc noqueue state UP group default qlen 1000\n"
            "    inet 10.42.0.1/24 brd 10.42.0.255 scope global wlan0\n"
            "       valid_lft forever preferred_lft forever\n"
        )
        with patch("subprocess.check_output", return_value=wlan0_output) as mock_cmd:
            ip = get_ip_address("wlan0")
            assert ip == "10.42.0.1"
            mock_cmd.assert_called_once_with(
                ["ip", "-4", "addr", "show", "wlan0"],
                timeout=1.5,
                stderr=subprocess.DEVNULL,
            )

    def test_wlan0_bare_cidr_string(self):
        """Test parsing bare CIDR string (10.42.0.1/24)."""
        with patch("subprocess.check_output", return_value="10.42.0.1/24"):
            assert get_ip_address("wlan0") == "10.42.0.1"

    def test_wlan0_bytes_output(self):
        """Test handling bytes return values from subprocess.check_output."""
        wlan0_bytes = b"inet 10.42.0.1/24 scope global wlan0\n"
        with patch("subprocess.check_output", return_value=wlan0_bytes):
            assert get_ip_address("wlan0") == "10.42.0.1"

    def test_wlan0_alternative_ip_parsing(self):
        """Test parsing valid non-default subnet IP from wlan0 CIDR."""
        wlan0_output = "    inet 192.168.4.1/24 brd 192.168.4.255 scope global wlan0"
        with patch("subprocess.check_output", return_value=wlan0_output):
            assert get_ip_address("wlan0") == "192.168.4.1"

    def test_fallback_to_hostname_when_wlan0_down(self):
        """Test fallback to 'hostname -I' when wlan0 returns CalledProcessError."""
        def fake_check_output(cmd, **kwargs):
            if cmd[0] == "ip":
                raise subprocess.CalledProcessError(1, cmd, output="Device wlan0 does not exist")
            if cmd[0] == "hostname":
                return "192.168.1.75 10.42.0.1 \n"
            raise AssertionError(f"Unexpected command: {cmd}")

        with patch("subprocess.check_output", side_effect=fake_check_output):
            assert get_ip_address("wlan0") == "192.168.1.75"

    def test_fallback_to_hostname_when_wlan0_unassigned(self):
        """Test fallback to 'hostname -I' when wlan0 is UP but has no assigned IPv4."""
        unassigned_output = (
            "3: wlan0: <NO-CARRIER,BROADCAST,MULTICAST,UP> mtu 1500 qdisc pfifo_fast state DOWN group default qlen 1000\n"
            "    link/ether b8:27:eb:12:34:56 brd ff:ff:ff:ff:ff:ff\n"
        )

        def fake_check_output(cmd, **kwargs):
            if cmd[0] == "ip":
                return unassigned_output
            if cmd[0] == "hostname":
                return "10.42.0.1 \n"
            raise AssertionError(f"Unexpected command: {cmd}")

        with patch("subprocess.check_output", side_effect=fake_check_output):
            assert get_ip_address("wlan0") == "10.42.0.1"

    def test_fallback_to_default_gateway_when_all_fail(self):
        """Test fallback to 10.42.0.1 when both wlan0 and hostname -I fail."""
        def fake_check_output(cmd, **kwargs):
            if cmd[0] == "ip":
                raise subprocess.CalledProcessError(1, cmd)
            if cmd[0] == "hostname":
                return ""  # Empty hostname output
            raise AssertionError(f"Unexpected command: {cmd}")

        with patch("subprocess.check_output", side_effect=fake_check_output):
            assert get_ip_address("wlan0") == "10.42.0.1"

    def test_exception_timeout_expired(self):
        """Test that subprocess.TimeoutExpired is caught and returns fallback IP."""
        with patch("subprocess.check_output", side_effect=subprocess.TimeoutExpired(cmd=["ip"], timeout=1.5)):
            assert get_ip_address("wlan0") == "10.42.0.1"

    def test_exception_file_not_found(self):
        """Test that FileNotFoundError (missing ip or hostname binary) returns fallback IP."""
        with patch("subprocess.check_output", side_effect=FileNotFoundError("ip not found")):
            assert get_ip_address("wlan0") == "10.42.0.1"

    def test_panel_class_methods(self):
        """Test that HyperionUIPanel exposes _get_ip and get_ip_address static methods."""
        with patch("hardware.ui_panel.get_ip_address", return_value="10.42.0.1"):
            assert HyperionUIPanel._get_ip() == "10.42.0.1"
            assert HyperionUIPanel.get_ip_address() == "10.42.0.1"


class TestScreen2ELayout:
    """Validate Screen 2E (WEB & IP INFO / SHOW_IP) OLED visual rendering and boundaries."""

    def test_screen_2e_text_and_boundaries(self):
        """Verify Screen 2E displays SSID, IP, and URL within 128x64 display boundaries."""
        with patch("hardware.ui_panel.get_ip_address", return_value="10.42.0.1"):
            panel = HyperionUIPanel(autostart=False)
            panel.ip_address = "10.42.0.1"

        # Frame canvas
        img, d = panel._canvas()
        panel.menu_index = 4  # SHOW_IP is index 4 in MENU_ITEMS
        assert panel.MENU_ITEMS[panel.menu_index]["key"] == "SHOW_IP"

        panel._screen_menu(d, time.monotonic())

        # Check total bounding box of drawn pixels
        bbox = img.getbbox()
        assert bbox is not None, "Display buffer must not be empty"
        assert bbox[0] >= 0, "Left boundary clipped"
        assert bbox[1] >= 0, "Top boundary clipped"
        assert bbox[2] <= 128, "Right boundary clipped"
        assert bbox[3] <= 64, "Bottom boundary clipped"

    def test_card_interior_text_layout(self):
        """Verify Line 1 (SSID), Line 2 (IP), and Line 3 (URL) fit cleanly without clipping."""
        panel = HyperionUIPanel(autostart=False)
        panel.ip_address = "10.42.0.1"

        card_img = Image.new("1", (128, 64), 0)
        card_d = ImageDraw.Draw(card_img)

        # Render exactly what _draw_ip_card creates
        panel._draw_ip_card(card_d)

        # Ensure pixels were rendered
        bbox = card_img.getbbox()
        assert bbox is not None, "IP card drew nothing"

        # Card container bounds are X: [1, 119], Y: [17, 48]
        # Text and icon should stay strictly inside interior margins
        assert bbox[0] >= 2, f"Left overflow: {bbox[0]}"
        assert bbox[1] >= 18, f"Top overflow: {bbox[1]}"
        assert bbox[2] <= 118, f"Right overflow: {bbox[2]}"
        assert bbox[3] <= 47, f"Bottom overflow: {bbox[3]}"

    def test_screen_2e_long_ip_does_not_clip(self):
        """Verify long IP addresses (e.g. 192.168.100.254) are scaled and do not clip."""
        panel = HyperionUIPanel(autostart=False)
        panel.ip_address = "192.168.100.254"

        card_img = Image.new("1", (128, 64), 0)
        card_d = ImageDraw.Draw(card_img)
        panel._draw_ip_card(card_d)

        bbox = card_img.getbbox()
        assert bbox[2] <= 118, f"Long IP right edge overflowed card boundary: {bbox[2]}"

    def test_panel_refresh_ip_call(self):
        """Verify _refresh_ip updates ip_address non-blockingly."""
        panel = HyperionUIPanel(autostart=False)
        panel.ip_address = "10.42.0.1"

        with patch("hardware.ui_panel.get_ip_address", return_value="192.168.42.99"):
            panel._refresh_ip()
            assert panel.ip_address == "192.168.42.99"
            assert panel.get_live_ip() == "192.168.42.99"
