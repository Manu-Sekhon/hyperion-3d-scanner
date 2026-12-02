#!/usr/bin/env python3
"""
Hyperion 3D Laser Scanner - Status LED Diagnostic & Polarity Verifier
=====================================================================
Diagnoses and tests the 3-pin bicolor status LED:
  - Red Pin:   BCM GPIO 24 (Physical Pin 18)
  - Green Pin: BCM GPIO 25 (Physical Pin 22)
  - Common:    GND (Pin 14/20) for Common Cathode (Default)
               OR +3.3V (Pin 1/17) for Common Anode

Usage:
  Interactive Menu:
    python3 test_led.py

  Automated Self-Test:
    python3 test_led.py --cycle

  Direct Color Tests:
    python3 test_led.py --red
    python3 test_led.py --green
    python3 test_led.py --both
    python3 test_led.py --off

  Polarity Overrides:
    python3 test_led.py --common-anode
    python3 test_led.py --common-cathode
"""

import argparse
import time

try:
    from gpiozero import LED, PWMLED
except ImportError:
    LED = None
    PWMLED = None

# Hardware GPIO Pin Constants
PIN_RED = 24
PIN_GREEN = 25


def parse_args():
    parser = argparse.ArgumentParser(description="Hyperion 3D Bicolor Status LED Diagnostic Tool")
    parser.add_argument("--cycle", action="store_true", help="Run automatic 5-second test sequence")
    parser.add_argument("--red", action="store_true", help="Turn RED LED ON")
    parser.add_argument("--green", action="store_true", help="Turn GREEN LED ON")
    parser.add_argument("--both", action="store_true", help="Turn BOTH RED & GREEN ON (Amber)")
    parser.add_argument("--off", action="store_true", help="Turn BOTH LEDs OFF")
    parser.add_argument("--common-anode", action="store_true", help="Test as Common Anode (active_high=False)")
    parser.add_argument("--common-cathode", action="store_true", help="Test as Common Cathode (active_high=True, default)")
    parser.add_argument("--pwm", action="store_true", help="Use PWM at 50%% duty cycle instead of digital output")
    return parser.parse_args()


class LEDTester:
    def __init__(self, active_high=True, use_pwm=False):
        self.active_high = active_high
        self.use_pwm = use_pwm
        self.led_red = None
        self.led_green = None
        self._init_hardware()

    def _init_hardware(self):
        self.close()
        if LED is None:
            print("[WARN] gpiozero not installed; running in simulation mode.")
            return

        try:
            if self.use_pwm:
                self.led_red = PWMLED(PIN_RED, active_high=self.active_high)
                self.led_green = PWMLED(PIN_GREEN, active_high=self.active_high)
            else:
                self.led_red = LED(PIN_RED, active_high=self.active_high, initial_value=False)
                self.led_green = LED(PIN_GREEN, active_high=self.active_high, initial_value=False)
        except Exception as e:
            print(f"[ERROR] Failed to initialize GPIO {PIN_RED}/{PIN_GREEN}: {e}")

    def red_on(self):
        print(f"-> [RED ON] (GPIO {PIN_RED} Active, GPIO {PIN_GREEN} Inactive)")
        if self.led_red and self.led_green:
            if self.use_pwm:
                self.led_green.value = 0.0
                self.led_red.value = 0.50
            else:
                self.led_green.off()
                self.led_red.on()

    def green_on(self):
        print(f"-> [GREEN ON] (GPIO {PIN_GREEN} Active, GPIO {PIN_RED} Inactive)")
        if self.led_red and self.led_green:
            if self.use_pwm:
                self.led_red.value = 0.0
                self.led_green.value = 0.50
            else:
                self.led_red.off()
                self.led_green.on()

    def both_on(self):
        print(f"-> [BOTH ON / AMBER] (GPIO {PIN_RED} & GPIO {PIN_GREEN} Active)")
        if self.led_red and self.led_green:
            if self.use_pwm:
                self.led_red.value = 0.50
                self.led_green.value = 0.50
            else:
                self.led_red.on()
                self.led_green.on()

    def both_off(self):
        print("-> [ALL OFF] (Both LEDs Inactive)")
        if self.led_red and self.led_green:
            if self.use_pwm:
                self.led_red.value = 0.0
                self.led_green.value = 0.0
            else:
                self.led_red.off()
                self.led_green.off()

    def run_cycle_test(self):
        print("\n=== STARTING AUTOMATED LED CYCLE TEST ===")
        print("1/4: Lighting RED only for 1.5 seconds...")
        self.red_on()
        time.sleep(1.5)

        print("2/4: Lighting GREEN only for 1.5 seconds...")
        self.green_on()
        time.sleep(1.5)

        print("3/4: Lighting BOTH (Amber) for 1.5 seconds...")
        self.both_on()
        time.sleep(1.5)

        print("4/4: Rapid 4x blink test...")
        for _ in range(4):
            self.both_off()
            time.sleep(0.15)
            self.both_on()
            time.sleep(0.15)

        self.both_off()
        print("=== CYCLE TEST COMPLETE ===\n")

    def toggle_polarity(self):
        self.active_high = not self.active_high
        pol_str = "Common Cathode (GND common, Active HIGH)" if self.active_high else "Common Anode (+3.3V common, Active LOW)"
        print(f"\n[CONFIG SWITCH] Polarity changed to: {pol_str}")
        self._init_hardware()

    def close(self):
        try:
            if self.led_red:
                self.led_red.close()
            if self.led_green:
                self.led_green.close()
        except Exception:
            pass


def print_banner(active_high, use_pwm):
    pol_name = "Common Cathode (active_high=True)" if active_high else "Common Anode (active_high=False)"
    mode_name = "PWM (50% Duty)" if use_pwm else "Digital (Full Output)"
    print("=" * 64)
    print("         HYPERION 3D - HARDWARE LED DIAGNOSTIC TOOL")
    print("=" * 64)
    print("  Wiring Reference:")
    print("    - Red Pin   : GPIO 24 (Physical Pin 18)")
    print("    - Green Pin : GPIO 25 (Physical Pin 22)")
    print("    - Common Pin: Pin 14 or 20 (GND) for Common Cathode")
    print("                  Pin 1 or 17 (+3.3V) for Common Anode")
    print(f"  Active Mode   : {mode_name}")
    print(f"  LED Polarity  : {pol_name}")
    print("=" * 64)


def interactive_loop(tester):
    while True:
        print_banner(tester.active_high, tester.use_pwm)
        print("  [1] Turn RED ON")
        print("  [2] Turn GREEN ON")
        print("  [3] Turn BOTH ON (Amber)")
        print("  [4] Turn BOTH OFF")
        print("  [5] Run Full Cycle Test (Red -> Green -> Amber -> Blink)")
        print("  [6] Toggle Polarity (Cathode <-> Anode)")
        print("  [Q] Exit")
        print("-" * 64)
        choice = input("Select an option [1-6, Q]: ").strip().upper()

        if choice == "1":
            tester.red_on()
        elif choice == "2":
            tester.green_on()
        elif choice == "3":
            tester.both_on()
        elif choice == "4":
            tester.both_off()
        elif choice == "5":
            tester.run_cycle_test()
        elif choice == "6":
            tester.toggle_polarity()
        elif choice in ("Q", "QUIT", "EXIT"):
            print("Exiting LED diagnostic. Turning off LEDs...")
            tester.both_off()
            tester.close()
            break
        else:
            print("Invalid selection. Please choose 1 to 6 or Q.")
        time.sleep(0.5)


def main():
    args = parse_args()
    active_high = not args.common_anode
    use_pwm = args.pwm

    tester = LEDTester(active_high=active_high, use_pwm=use_pwm)

    try:
        if args.cycle:
            tester.run_cycle_test()
        elif args.red:
            tester.red_on()
        elif args.green:
            tester.green_on()
        elif args.both:
            tester.both_on()
        elif args.off:
            tester.both_off()
        else:
            interactive_loop(tester)
    except KeyboardInterrupt:
        print("\nInterrupted by user. Shutting down LEDs.")
        tester.both_off()
        tester.close()


if __name__ == "__main__":
    main()
