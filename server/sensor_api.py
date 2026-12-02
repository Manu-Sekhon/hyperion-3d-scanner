"""
Sensor API for real-time sensor distance reading during calibration wizard.
"""

from __future__ import annotations

import logging
import statistics
import time
from typing import Any, Dict, List

from fastapi import APIRouter, HTTPException

logger = logging.getLogger("scanner.sensor_api")

def create_sensor_router(controller: Any) -> APIRouter:
    router = APIRouter(prefix="/api/sensor")

    @router.get("/read")
    async def read_sensor() -> Dict[str, Any]:
        state = str(getattr(controller, "state", "idle")).lower()
        if "scan" in state or "homing" in state:
            raise HTTPException(status_code=409, detail="Stop the scan first.")

        sensor = getattr(controller, "sensor", None)
        if sensor is None:
            raise HTTPException(status_code=503, detail="No sensor attached.")

        readings: List[float] = []
        for _ in range(8):
            val = sensor._read_single_raw_mm()
            if 20.0 <= val <= 350.0 or (getattr(sensor, "mock_mode", False) and 0.0 < val < 8000.0):
                readings.append(val)
            time.sleep(0.015)

        if not readings:
            raise HTTPException(
                status_code=503,
                detail="No valid reading. Check the card is 30 to 250 mm away and facing the sensor.",
            )

        med = float(statistics.median(readings))
        min_v = float(min(readings))
        max_v = float(max(readings))
        return {
            "mm": round(med, 1),
            "min": round(min_v, 1),
            "max": round(max_v, 1),
            "samples": len(readings),
        }

    return router
