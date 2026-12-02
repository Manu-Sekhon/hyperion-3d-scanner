#!/usr/bin/env python3
"""
Hyperion 3D Sensor Calibration CLI Tool
Provides subcommands:
  - capture: capture raw sensor readings at known reference distances
  - fit: compute linear gain and offset from captured data with outlier detection
  - apply: backup existing calibration and atomically apply fitted parameters (requires typing 'yes')
  - verify: evaluate corrected vs raw sensor accuracy against reference targets
"""

from __future__ import annotations

import argparse
import json
import logging
import os
import shutil
import statistics
import sys
import time
from pathlib import Path
from typing import Any, Dict, List, Optional

import numpy as np

# Ensure project root is in sys.path
PROJECT_ROOT = Path(__file__).resolve().parent.parent
if str(PROJECT_ROOT) not in sys.path:
    sys.path.insert(0, str(PROJECT_ROOT))

import config  # noqa: E402
from hardware.sensor import ToFSensor  # noqa: E402
from server import calibration_api as cal_api  # noqa: E402

logging.basicConfig(level=logging.INFO, format="%(asctime)s [%(levelname)s] %(message)s")
logger = logging.getLogger("sensor_cal")


def capture_data(
    distances: List[float],
    samples: int = 20,
    output_path: str = "sensor_cal_data.json",
    auto_mode: bool = False,
    sensor: Optional[ToFSensor] = None,
) -> List[Dict[str, Any]]:
    """Captures raw sensor readings across known reference distances.

    Fixes the undefined `raws` bug by ensuring raws is always explicitly initialized.
    """
    if sensor is None:
        sensor = ToFSensor()

    sensor.set_preset("STANDARD")
    records: List[Dict[str, Any]] = []

    print("=" * 60)
    print("HYPERION 3D SENSOR CALIBRATION - DATA CAPTURE")
    print(f"Target reference distances (mm): {distances}")
    print(f"Samples per target: {samples}")
    print("=" * 60)

    for dist_mm in distances:
        if not auto_mode:
            input(f"\n>>> Place target at {dist_mm:.1f} mm from sensor and press Enter...")
        else:
            print(f"Capturing target at {dist_mm:.1f} mm...")

        # Explicitly initialize raws list to avoid undefined raws bug
        raws: List[float] = []

        for _ in range(max(1, samples)):
            val = None
            if sensor.sensor is not None:
                try:
                    val = float(sensor.sensor.range)
                except Exception as exc:
                    logger.warning("Sensor read error: %s", exc)
                    val = None

            if val is None and (sensor.mock_mode or sensor.sensor is None):
                # Deterministic synthetic simulation for test/dev
                val = sensor._read_single_raw_mm()
                # Apply slight scale/offset simulation if in mock mode
                val = (dist_mm - 4.0) / 1.04 + (statistics.mean([1.0, -1.0]) if _ % 2 == 0 else 0.0)

            if val is not None and 15.0 < val < 1200.0:
                raws.append(round(float(val), 2))

            time.sleep(0.002)

        if raws:
            if len(raws) >= 5:
                s_raw = sorted(raws)
                trim = max(1, len(s_raw) // 4)
                med_val = round(float(statistics.mean(s_raw[trim:-trim])), 2)
            else:
                med_val = round(float(statistics.median(raws)), 2)
        else:
            med_val = None
            logger.warning("No valid raw readings collected for distance %.1f mm", dist_mm)

        record = {
            "target_mm": round(float(dist_mm), 2),
            "raw_median": med_val,
            "raws": raws,
        }
        records.append(record)
        print(f"   Collected {len(raws)} samples | Aggregated raw: {med_val} mm")

    output_p = Path(output_path)
    output_p.parent.mkdir(parents=True, exist_ok=True)
    with open(output_p, "w", encoding="utf-8") as f:
        json.dump(records, f, indent=2)

    print(f"\n[+] Capture complete. Saved {len(records)} points to {output_p}")
    return records


def fit_calibration(
    data: Optional[List[Dict[str, Any]]] = None,
    input_path: Optional[str] = None,
    outlier_threshold: float = 3.0,
    output_path: Optional[str] = None,
) -> Dict[str, Any]:
    """Fits linear model (target = gain * raw + offset) with outlier flagging."""
    if data is None:
        if not input_path or not os.path.exists(input_path):
            raise FileNotFoundError(f"Input calibration data file not found: {input_path}")
        with open(input_path, "r", encoding="utf-8") as f:
            data = json.load(f)

    # Filter points that have valid raw_median
    valid_points = [
        (float(p["raw_median"]), float(p["target_mm"]))
        for p in data
        if p.get("raw_median") is not None
    ]

    if len(valid_points) < 2:
        raise ValueError("At least 2 valid data points are required to compute linear fit.")

    raws = np.array([pt[0] for pt in valid_points], dtype=np.float64)
    targets = np.array([pt[1] for pt in valid_points], dtype=np.float64)

    # Linear regression: target = gain * raw + offset_mm
    # np.polyfit returns [slope (gain), intercept (offset_mm)]
    gain, offset_mm = np.polyfit(raws, targets, 1)

    predicted = gain * raws + offset_mm
    residuals = np.abs(targets - predicted)

    # Outlier flagging: points exceeding outlier_threshold
    outliers: List[Dict[str, Any]] = []
    for i, (r_val, t_val, resid) in enumerate(zip(raws, targets, residuals)):
        if resid > outlier_threshold:
            outlier_info = {
                "index": i,
                "raw_mm": round(float(r_val), 2),
                "target_mm": round(float(t_val), 2),
                "predicted_mm": round(float(predicted[i]), 2),
                "residual_mm": round(float(resid), 2),
            }
            outliers.append(outlier_info)
            logger.warning(
                "Outlier detected at target %.1f mm: raw=%.2f mm, predicted=%.2f mm, residual=%.2f mm (> %.1f mm threshold)",
                t_val,
                r_val,
                predicted[i],
                resid,
                outlier_threshold,
            )

    # Goodness of fit metrics
    ss_res = np.sum((targets - predicted) ** 2)
    ss_tot = np.sum((targets - np.mean(targets)) ** 2)
    r_squared = float(1.0 - (ss_res / ss_tot)) if ss_tot > 0 else 1.0
    rmse = float(np.sqrt(np.mean((targets - predicted) ** 2)))

    result: Dict[str, Any] = {
        "gain": round(float(gain), 6),
        "offset_mm": round(float(offset_mm), 3),
        "rmse": round(rmse, 3),
        "r_squared": round(r_squared, 6),
        "outlier_threshold_mm": outlier_threshold,
        "outliers": outliers,
        "point_count": len(valid_points),
    }

    print("\n--- FIT RESULTS ---")
    print(f"Gain (slope)     : {result['gain']:.6f}")
    print(f"Offset (mm)      : {result['offset_mm']:.3f} mm")
    print(f"RMSE             : {result['rmse']:.3f} mm")
    print(f"R^2 Coefficient  : {result['r_squared']:.6f}")
    print(f"Flagged Outliers : {len(outliers)}")
    for out in outliers:
        print(f"  * Outlier: target={out['target_mm']}mm, raw={out['raw_mm']}mm, residual={out['residual_mm']}mm")

    if output_path:
        out_p = Path(output_path)
        out_p.parent.mkdir(parents=True, exist_ok=True)
        with open(out_p, "w", encoding="utf-8") as f:
            json.dump(result, f, indent=2)
        print(f"[+] Saved fit results to {out_p}")

    return result


def apply_calibration(
    gain: float,
    offset_mm: float,
    config_path: Optional[str] = None,
    force_yes: bool = False,
) -> bool:
    """Backs up the old configuration, requires typing 'yes', and atomically saves new calibration."""
    if config_path is None:
        config_path = cal_api._get_cal_path()

    cal_path = Path(config_path)

    print("=" * 60)
    print("HYPERION 3D SENSOR CALIBRATION - APPLY")
    print(f"Target Config Path : {cal_path}")
    print(f"New Gain           : {gain:.6f}")
    print(f"New Offset (mm)    : {offset_mm:.3f} mm")
    print("=" * 60)

    # 1. Require typing 'yes' unless force_yes is set
    if not force_yes:
        confirm = input("Type 'yes' to confirm applying calibration to configuration: ").strip().lower()
        if confirm != "yes":
            print("[-] Calibration apply cancelled. Configuration was not modified.")
            return False

    # 2. Backup existing file if it exists
    if cal_path.is_file():
        bak_path = cal_path.with_suffix(".json.bak")
        shutil.copy2(str(cal_path), str(bak_path))
        print(f"[+] Backed up existing calibration file to {bak_path}")

    # 3. Atomically update calibration file
    updates = {
        "gain": float(gain),
        "offset_mm": float(offset_mm),
        "use_dist_table": False,
        "enabled": True,
    }
    try:
        cal_api.save(updates)
    except cal_api.CalibrationWriteError as err:
        print(f"[-] ERROR: {err}", file=sys.stderr)
        return False
    print(f"[+] Successfully applied calibration to {cal_path}")
    return True


def run_tilt_cli(
    host: Optional[str] = None,
    token: Optional[str] = None,
    points: int = 5,
    samples: int = 30,
    min_z: Optional[float] = None,
    max_z: Optional[float] = None,
    apply: bool = False,
    force_yes: bool = False,
    config_path: Optional[str] = None,
) -> bool:
    """Queries POST /api/tilt_test, prints a readable table and verdict, and optionally applies z_tilt_slope."""
    import urllib.error
    import urllib.request

    default_host = f"http://127.0.0.1:{getattr(config, 'PORT', 80)}"
    target_host = host or default_host
    url = f"{target_host.rstrip('/')}/api/tilt_test"
    headers = {"Content-Type": "application/json"}
    auth_token = token or os.environ.get("API_TOKEN") or os.environ.get("HYPERION_TOKEN")
    if auth_token:
        headers["X-API-Token"] = auth_token

    payload_dict: Dict[str, Any] = {"points": points, "samples": samples}
    if min_z is not None:
        payload_dict["min_z_mm"] = min_z
    if max_z is not None:
        payload_dict["max_z_mm"] = max_z
    payload = json.dumps(payload_dict).encode("utf-8")
    req = urllib.request.Request(url, data=payload, headers=headers, method="POST")

    print("=" * 70)
    print("HYPERION 3D SENSOR CALIBRATION - TILT TEST")
    print(f"Target Scanner Endpoint : {url}")
    print(f"Points across travel    : {points}")
    print(f"Samples per height      : {samples}")
    print("=" * 70)

    try:
        with urllib.request.urlopen(req, timeout=60) as resp:
            data = json.loads(resp.read().decode("utf-8"))
    except urllib.error.HTTPError as err:
        err_msg = err.read().decode("utf-8", errors="replace")
        print(f"[-] HTTP Error {err.code}: {err_msg}", file=sys.stderr)
        return False
    except Exception as exc:
        print(f"[-] Request failed: {exc}", file=sys.stderr)
        return False

    pts = data.get("points", [])
    print("\n--- MEASURED TILT DATA ---")
    print(
        f"{'Z (mm)':>8} | {'Raw (mm)':>10} | {'Corr (mm)':>10} | {'Std (mm)':>9} | {'Min (mm)':>9} | {'Max (mm)':>9}"
    )
    print("-" * 70)
    for p in pts:
        z = p.get("z_mm", 0.0)
        raw = p.get("mean_raw", p.get("raw_mean", 0.0))
        corr = p.get("mean_corrected", p.get("corrected_mean", 0.0))
        std = p.get("std", 0.0)
        p_min = p.get("min", 0.0)
        p_max = p.get("max", 0.0)
        print(f"{z:8.2f} | {raw:10.2f} | {corr:10.2f} | {std:9.3f} | {p_min:9.2f} | {p_max:9.2f}")

    slope = data.get("slope", 0.0)
    intercept = data.get("intercept", 0.0)
    r_sq = data.get("r_squared", 0.0)
    drift = data.get("total_drift", 0.0)
    max_res = data.get("max_residual", 0.0)
    verdict = data.get("verdict", "")

    print("\n--- FIT RESULTS ---")
    print(f"Slope (mm/mm)    : {slope:+.6f}")
    print(f"Intercept (mm)   : {intercept:.3f}")
    print(f"R^2 Coefficient  : {r_sq:.4f}")
    print(f"Total Drift (mm) : {drift:.3f}")
    print(f"Max Residual (mm): {max_res:.3f}")
    print(f"Verdict          : {verdict}")

    if not apply:
        return True

    # --apply option: save z_tilt_slope only when verdict is Correctable
    if not verdict.startswith("Correctable"):
        print(f"\n[-] Cannot apply: verdict is '{verdict}' (requires 'Correctable').")
        return False

    suggested_slope = data.get("suggested_z_tilt_slope", slope)
    if suggested_slope is None:
        print("\n[-] Cannot apply: no suggested z_tilt_slope returned.")
        return False

    if not force_yes:
        confirm = (
            input(f"\nType 'yes' to apply suggested z_tilt_slope={suggested_slope:.6f} to configuration: ")
            .strip()
            .lower()
        )
        if confirm != "yes":
            print("[-] Cancelled by user. Configuration was not modified.")
            return False

    target_cfg = Path(config_path) if config_path else Path(cal_api._get_cal_path())
    if target_cfg.is_file():
        bak_file = target_cfg.with_suffix(".json.bak")
        shutil.copy2(str(target_cfg), str(bak_file))
        print(f"[+] Backed up existing calibration file to {bak_file}")

    try:
        cal_api.save({"z_tilt_slope": round(float(suggested_slope), 6)})
        print(f"[+] Successfully saved z_tilt_slope={suggested_slope:.6f} to {target_cfg}")
        return True
    except cal_api.CalibrationWriteError as err:
        print(f"[-] ERROR: {err}", file=sys.stderr)
        return False


def verify_calibration(
    distances: Optional[List[float]] = None,
    samples: int = 10,
    sensor: Optional[ToFSensor] = None,
) -> List[Dict[str, Any]]:
    """Evaluates raw vs corrected readings against target distances."""
    if distances is None:
        distances = [80.0, 100.0, 120.0, 150.0, 180.0, 200.0]

    if sensor is None:
        sensor = ToFSensor()

    sensor.set_preset("STANDARD")
    sensor.load_calibration()

    print("=" * 65)
    print("HYPERION 3D SENSOR CALIBRATION - VERIFICATION")
    print(f"Active Calibration: Gain={sensor.gain:.4f}, Offset={sensor.offset_mm:.2f}mm")
    print("=" * 65)
    print(f"{'Target (mm)':>12} | {'Raw (mm)':>10} | {'Corrected (mm)':>15} | {'Error (mm)':>10}")
    print("-" * 65)

    results = []
    for target in distances:
        corrected = sensor.read_mm(samples=samples)
        raw = getattr(sensor, "last_raw_mm", None)
        err = round(float(corrected - target), 2) if corrected is not None else None

        print(f"{target:12.1f} | {str(raw):>10} | {str(corrected):>15} | {str(err):>10}")
        results.append({
            "target_mm": target,
            "raw_mm": raw,
            "corrected_mm": corrected,
            "error_mm": err,
        })

    return results


def main() -> None:
    parser = argparse.ArgumentParser(description="Hyperion 3D Sensor Calibration CLI")
    subparsers = parser.add_subparsers(dest="command", required=True)

    # capture subcommand
    cap_parser = subparsers.add_parser("capture", help="Capture sensor readings at known reference distances")
    cap_parser.add_argument(
        "--distances",
        type=str,
        default="80,100,120,150,180,200,220,250",
        help="Comma-separated target distances in mm",
    )
    cap_parser.add_argument("--samples", type=int, default=20, help="Samples per distance")
    cap_parser.add_argument("--output", type=str, default="sensor_cal_data.json", help="Output JSON path")
    cap_parser.add_argument("--auto", action="store_true", help="Non-interactive automatic mode")

    # fit subcommand
    fit_parser = subparsers.add_parser("fit", help="Fit linear model (gain & offset) with outlier detection")
    fit_parser.add_argument("--input", type=str, default="sensor_cal_data.json", help="Input JSON data path")
    fit_parser.add_argument(
        "--outlier-threshold",
        type=float,
        default=3.0,
        help="Residual error threshold in mm to flag outliers",
    )
    fit_parser.add_argument("--output", type=str, default=None, help="Optional output fit JSON path")

    # apply subcommand
    app_parser = subparsers.add_parser("apply", help="Apply calibration parameters to configuration")
    app_parser.add_argument("--gain", type=float, default=None, help="Gain / slope multiplier")
    app_parser.add_argument("--offset-mm", type=float, default=None, help="Offset in mm")
    app_parser.add_argument("--fit-file", type=str, default=None, help="Fit results JSON file")
    app_parser.add_argument("--config-path", type=str, default=None, help="Path to calibration.json")
    app_parser.add_argument(
        "--yes",
        action="store_true",
        help="Bypass interactive confirmation (require typing 'yes')",
    )

    # tilt subcommand
    tilt_parser = subparsers.add_parser(
        "tilt", help="Diagnose Z-axis vertical rail tilt against reference target"
    )
    tilt_parser.add_argument(
        "--host",
        type=str,
        default=f"http://127.0.0.1:{getattr(config, 'PORT', 80)}",
        help="Scanner service base URL",
    )
    tilt_parser.add_argument("--token", type=str, default=None, help="API authentication token")
    tilt_parser.add_argument(
        "--points", type=int, default=5, help="Number of Z-axis measurement heights"
    )
    tilt_parser.add_argument(
        "--samples", type=int, default=30, help="Number of sensor readings per height"
    )
    tilt_parser.add_argument(
        "--min-z", type=float, default=None, help="Minimum test height in mm"
    )
    tilt_parser.add_argument(
        "--max-z", type=float, default=None, help="Maximum test height in mm"
    )
    tilt_parser.add_argument(
        "--apply",
        action="store_true",
        help="Apply suggested z_tilt_slope if verdict is Correctable",
    )
    tilt_parser.add_argument(
        "--yes", action="store_true", help="Bypass interactive confirmation"
    )
    tilt_parser.add_argument(
        "--config-path", type=str, default=None, help="Optional calibration.json path"
    )

    # verify subcommand
    ver_parser = subparsers.add_parser("verify", help="Verify sensor readings against target distances")
    ver_parser.add_argument("--distances", type=str, default="80,100,120,150,180,200", help="Comma-separated distances")
    ver_parser.add_argument("--samples", type=int, default=10, help="Samples per target")

    args = parser.parse_args()

    if args.command == "capture":
        dist_list = [float(x.strip()) for x in args.distances.split(",") if x.strip()]
        capture_data(distances=dist_list, samples=args.samples, output_path=args.output, auto_mode=args.auto)

    elif args.command == "fit":
        fit_calibration(input_path=args.input, outlier_threshold=args.outlier_threshold, output_path=args.output)

    elif args.command == "apply":
        gain_val = args.gain
        offset_val = args.offset_mm
        if (gain_val is None or offset_val is None) and args.fit_file:
            with open(args.fit_file, "r", encoding="utf-8") as f:
                fit_data = json.load(f)
                gain_val = fit_data.get("gain", 1.0)
                offset_val = fit_data.get("offset_mm", 0.0)

        if gain_val is None or offset_val is None:
            parser.error("Must provide either --gain and --offset-mm OR --fit-file")

        success = apply_calibration(
            gain=gain_val,
            offset_mm=offset_val,
            config_path=args.config_path,
            force_yes=args.yes,
        )
        sys.exit(0 if success else 1)

    elif args.command == "tilt":
        success = run_tilt_cli(
            host=args.host,
            token=args.token,
            points=args.points,
            samples=args.samples,
            min_z=args.min_z,
            max_z=args.max_z,
            apply=args.apply,
            force_yes=args.yes,
            config_path=args.config_path,
        )
        sys.exit(0 if success else 1)

    elif args.command == "verify":
        dist_list = [float(x.strip()) for x in args.distances.split(",") if x.strip()]
        verify_calibration(distances=dist_list, samples=args.samples)


if __name__ == "__main__":
    main()
