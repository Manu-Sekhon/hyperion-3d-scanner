"""
FastAPI Server + WebSockets (/ws) for Hyperion 3D Scanner.
Provides real-time point streaming, kinematic control, calibration management,
and scan library APIs with defensive input sanitization and authentication guards.
"""

from __future__ import annotations

import asyncio
import contextlib
import ctypes
import ctypes.util
import getpass
import io
import json
import logging
import os
import secrets
import shutil
import struct
import subprocess
import threading
import time
import urllib.parse
import uuid
import zipfile
from pathlib import Path
from typing import Any, Dict, List, Optional, Set

import numpy as np
from fastapi import Depends, FastAPI, HTTPException, Request, Response, WebSocket, WebSocketDisconnect
from fastapi.responses import FileResponse, HTMLResponse, JSONResponse, StreamingResponse
from fastapi.staticfiles import StaticFiles
from pydantic import BaseModel, Field, ValidationError, model_validator
from starlette.concurrency import run_in_threadpool

import config
from meshing import build_stl_bytes, mesh_executor, mesh_jobs
from server.calibration_api import CalibrationWriteError, CalIn

logger = logging.getLogger("scanner.server")

ALLOWED_EXT = ("xyz", "ply", "stl")
EPOCH_2026_BOUND: float = 1767225600.0  # 2026-01-01 00:00:00 UTC
EPOCH_MAX_BOUND: float = 2524608000.0   # 2050-01-01 00:00:00 UTC


class TimeSpec(ctypes.Structure):
    _fields_ = [
        ("tv_sec", ctypes.c_long),
        ("tv_nsec", ctypes.c_long),
    ]


def _set_posix_system_time(epoch_sec: float) -> bool:
    """Sets system time using clock_settime without spawning shell processes."""
    CLOCK_REALTIME = 0
    try:
        libc_name = ctypes.util.find_library("c") or "libc.so.6"
        libc = ctypes.CDLL(libc_name, use_errno=True)
        sec = int(epoch_sec)
        nsec = int((epoch_sec - sec) * 1e9)
        ts = TimeSpec(sec, nsec)
        res = libc.clock_settime(ctypes.c_int(CLOCK_REALTIME), ctypes.byref(ts))
        if res == 0:
            return True
    except Exception:
        pass

    try:
        res = subprocess.run(
            ["timedatectl", "set-time", f"@{epoch_sec:.3f}"],
            check=False,
            capture_output=True,
            timeout=2.0,
        )
        if res.returncode == 0:
            return True
    except Exception:
        pass

    try:
        res = subprocess.run(
            ["date", "-u", "-s", f"@{epoch_sec:.3f}"],
            check=False,
            capture_output=True,
            timeout=2.0,
        )
        if res.returncode == 0:
            return True
    except Exception:
        pass

    return False


async def verify_mutating_auth(request: Request) -> None:
    """Enforces token or PIN authentication if configured."""
    expected_token = config.API_TOKEN
    expected_pin = config.API_PIN
    if not expected_token and not expected_pin:
        return

    req_token = request.headers.get("X-API-Token") or request.query_params.get("token")
    req_pin = request.headers.get("X-Hyperion-PIN") or request.query_params.get("pin")

    authenticated = False
    if expected_token and req_token and secrets.compare_digest(req_token, expected_token):
        authenticated = True
    if expected_pin and req_pin and secrets.compare_digest(req_pin, expected_pin):
        authenticated = True

    if not authenticated:
        raise HTTPException(
            status_code=401,
            detail="Authentication required for mutating operation. Provide valid X-API-Token or X-Hyperion-PIN.",
        )


class StartScanRequest(BaseModel):
    preset: str = Field(default="STANDARD", description="FAST, STANDARD, or HIGH_RES")
    max_z_mm: float = Field(
        default=config.DEFAULT_SCAN_HEIGHT_MM,
        ge=1.0,
        le=config.MAX_ALLOWED_Z_MM,
    )
    samples: Optional[int] = Field(
        default=None,
        ge=1,
        le=20,
        description="Readings per point for median filter",
    )


class CalibrateRequest(BaseModel):
    diameter_mm: Optional[float] = Field(default=None, ge=10.0, le=115.0, description="Known diameter of calibration cylinder in mm")
    known_diameter_mm: Optional[float] = Field(default=None, ge=10.0, le=115.0, description="Known reference cylinder diameter in mm")


class AutoCalRequest(BaseModel):
    known_diameter_mm: float = Field(
        ...,
        ge=10.0,
        le=115.0,
        description="Known reference cylinder diameter in mm (10.0 to 115.0 mm)",
    )


class PresetRequest(BaseModel):
    preset: str = Field(..., description="FAST, STANDARD, or HIGH_RES")


class TimePayload(BaseModel):
    epoch_ms: float = Field(..., description="Epoch in milliseconds")
    force: bool = False


class RecenterRequest(BaseModel):
    center_mm: Optional[float] = Field(default=None, ge=50.0, le=250.0, description="Calibrated center distance in mm")
    z_tilt_slope: Optional[float] = Field(default=None, description="Vertical rail tilt compensation in mm/mm")
    dist_table: Optional[List[Any]] = Field(default=None, description="Distance calibration lookup table")


class MeshRequest(BaseModel):
    shape: Optional[str] = "auto"
    snap: bool = True
    glossy: bool = False
    smooth: bool = True
    shiny: Optional[bool] = None
    points: Optional[List[List[float]]] = None

    @model_validator(mode="after")
    def _sync_glossy_shiny(self) -> "MeshRequest":
        if self.shiny is not None and not self.glossy:
            self.glossy = bool(self.shiny)
        return self

    def resolved_glossy(self) -> bool:
        if self.shiny is not None:
            return bool(self.shiny)
        return bool(self.glossy)


class AIFeedbackRequest(BaseModel):
    shape: str
    quality: Optional[float] = 1.0


class TiltTestRequest(BaseModel):
    points: int = Field(default=5, ge=2, le=50, description="Number of Z-axis measurement heights")
    samples: int = Field(default=30, ge=1, le=100, description="Number of sensor readings per height")
    min_z_mm: Optional[float] = Field(default=None, description="Minimum test height in mm")
    max_z_mm: Optional[float] = Field(default=None, description="Maximum test height in mm")


class ClientConnection:
    """Represents an active WebSocket client and its protocol mode."""

    def __init__(self, websocket: WebSocket, is_json: bool = False) -> None:
        self.websocket = websocket
        self.is_json = is_json
        client = getattr(websocket, "client", None)
        self.client_id = f"{getattr(client, 'host', 'client')}:{getattr(client, 'port', '0')}" if client else "ws_client"


class ConnectionManager:
    """Manages active WebSocket clients for real-time 3D point cloud streaming,
    supporting compact binary frames, late-joiner replay, and JSON debug fallback.
    """

    def __init__(self, send_timeout: float = 1.5) -> None:
        self.active_clients: Set[ClientConnection] = set()
        self.send_timeout: float = send_timeout

    @property
    def active_connections(self) -> Set[WebSocket]:
        return {c.websocket for c in self.active_clients}

    async def connect(self, websocket: WebSocket, is_json: bool = False) -> ClientConnection:
        if hasattr(websocket, "accept"):
            await websocket.accept()
        conn = ClientConnection(websocket, is_json=is_json)
        self.active_clients.add(conn)
        return conn

    def disconnect(self, conn: ClientConnection) -> None:
        self.active_clients.discard(conn)

    def disconnect_ws(self, websocket: WebSocket) -> None:
        for c in list(self.active_clients):
            if c.websocket == websocket:
                self.active_clients.discard(c)

    async def _safe_send_json(self, conn: ClientConnection, payload: Dict[str, Any]) -> bool:
        try:
            await asyncio.wait_for(conn.websocket.send_json(payload), timeout=self.send_timeout)
            return True
        except Exception as exc:
            logger.warning("Dropping slow or disconnected client %s during send_json: %s", conn.client_id, exc)
            return False

    async def _safe_send_bytes(self, conn: ClientConnection, frame: bytes) -> bool:
        try:
            await asyncio.wait_for(conn.websocket.send_bytes(frame), timeout=self.send_timeout)
            return True
        except Exception as exc:
            logger.warning("Dropping slow or disconnected client %s during send_bytes: %s", conn.client_id, exc)
            return False

    async def broadcast(self, payload: Dict[str, Any]) -> None:
        """Broadcasts a JSON control or status frame to all connected clients."""
        if not self.active_clients:
            return
        stale: List[ClientConnection] = []
        for conn in list(self.active_clients):
            ok = await self._safe_send_json(conn, payload)
            if not ok:
                stale.append(conn)
        for conn in stale:
            self.disconnect(conn)

    async def broadcast_points(
        self,
        points: List[Any],
        flags: int = config.WS_FLAG_LIVE,
        status_dict: Optional[Dict[str, Any]] = None,
        tof_mm: Optional[float] = None,
    ) -> tuple[int, int]:
        """Broadcasts a batch of points to all connected clients.
        Binary clients receive binary frames capped at 5000 points.
        JSON clients (?format=json) receive JSON text frames.
        Returns (binary_bytes_sent, json_bytes_equivalent).
        """
        if not points:
            return 0, 0

        n_total = len(points)
        max_batch = config.WS_MAX_POINTS_PER_FRAME
        chunks = [points[i : i + max_batch] for i in range(0, n_total, max_batch)]

        # Pre-pack binary frames
        binary_frames = [config.pack_points_binary(chk, flags=flags) for chk in chunks]
        bin_bytes = sum(len(f) for f in binary_frames)

        # Pre-create JSON payloads for JSON clients
        json_payloads: List[Dict[str, Any]] = []
        for chk in chunks:
            jp: Dict[str, Any] = {
                "type": "points",
                "point": chk[-1] if chk else None,
                "points": chk,
                "tof_mm": tof_mm,
            }
            if status_dict is not None:
                jp["status"] = status_dict
            json_payloads.append(jp)

        import json

        json_bytes_equivalent = sum(len(json.dumps(jp).encode("utf-8")) for jp in json_payloads)

        stale: List[ClientConnection] = []
        binary_clients = [c for c in self.active_clients if not c.is_json]
        json_clients = [c for c in self.active_clients if c.is_json]

        for conn in binary_clients:
            for frame in binary_frames:
                ok = await self._safe_send_bytes(conn, frame)
                if not ok:
                    stale.append(conn)
                    break

        for conn in json_clients:
            for jp in json_payloads:
                ok = await self._safe_send_json(conn, jp)
                if not ok:
                    stale.append(conn)
                    break

        for conn in stale:
            self.disconnect(conn)

        return bin_bytes, json_bytes_equivalent


def _sanitize_scan_name(name: str, scans_dir: Path) -> str:
    """
    Prevents path traversal attacks by validating filename structure
    and verifying the resolved path resides inside scans_dir.
    """
    unquoted = urllib.parse.unquote(name)
    if not name or ".." in name or "/" in name or "\\" in name or ".." in unquoted or "/" in unquoted or "\\" in unquoted:
        raise HTTPException(status_code=400, detail="Invalid scan filename: Path traversal sequence detected.")

    base = os.path.basename(name.strip())
    if not base or base != name.strip() or ".." in base:
        raise HTTPException(status_code=400, detail="Invalid scan filename: Path traversal sequence detected.")

    target = (scans_dir / base).resolve()
    try:
        target.relative_to(scans_dir.resolve())
    except ValueError:
        raise HTTPException(status_code=400, detail="Invalid scan filename: Path escapes scan repository.")

    return base


def create_app(controller: Any) -> FastAPI:
    ws_manager = ConnectionManager()

    @contextlib.asynccontextmanager
    async def lifespan(app: FastAPI):
        try:
            loop = asyncio.get_running_loop()
            try:
                controller.bind_event_loop(loop, ws_manager.broadcast, ws_manager.broadcast_points)
            except TypeError:
                controller.bind_event_loop(loop, ws_manager.broadcast)
        except Exception:
            pass
        yield
        try:
            logger.info("ASGI Lifespan shutdown: stopping active scan and releasing stepper motors...")
            if hasattr(controller, "shutdown"):
                controller.shutdown()
            elif hasattr(controller, "motors"):
                if hasattr(controller.motors, "release"):
                    controller.motors.release()
                elif hasattr(controller.motors, "disable"):
                    controller.motors.disable()
        except Exception as exc:
            logger.warning("Error during lifespan hardware shutdown: %s", exc)

    app = FastAPI(
        title="Hyperion 3D Cylindrical Scanner Service",
        version="2.0.0",
        lifespan=lifespan,
    )

    @app.exception_handler(CalibrationWriteError)
    async def calibration_write_error_handler(request: Request, exc: CalibrationWriteError):
        return JSONResponse(status_code=500, content={"detail": str(exc)})
    static_dir = Path(__file__).resolve().parent / "static"
    if static_dir.exists():
        app.mount("/static", StaticFiles(directory=str(static_dir)), name="static")

    # -------------------------------------------------------------------------
    # Auxiliary Routers
    # -------------------------------------------------------------------------
    try:
        from server.log_api import router as log_router
        app.include_router(log_router)
    except Exception as err:
        logger.warning("Could not load log_router: %s", err)

    try:
        from server.sensor_api import create_sensor_router
        app.include_router(create_sensor_router(controller))
    except Exception as err:
        logger.warning("Could not load sensor_router: %s", err)

    scans_dir_path = config.get_scans_dir()
    logger.info(
        "Storage scans dir: %s (user: %s, writable=%s)",
        scans_dir_path,
        getpass.getuser(),
        os.access(scans_dir_path, os.W_OK),
    )

    def _get_scan_groups() -> Dict[str, Dict[str, str]]:
        g: Dict[str, Dict[str, str]] = {}
        if not scans_dir_path.exists():
            return g
        try:
            for f in os.listdir(scans_dir_path):
                if "." in f:
                    stem, _, ext = f.rpartition(".")
                    if ext.lower() in ALLOWED_EXT:
                        g.setdefault(stem, {})[ext.lower()] = f
        except Exception:
            pass
        return g

    # -------------------------------------------------------------------------
    # Scan Library API
    # -------------------------------------------------------------------------
    @app.get("/api/scans")
    def list_saved_scans() -> Dict[str, Any]:
        groups = _get_scan_groups()
        now = time.time()
        scans_list: List[Dict[str, Any]] = []

        for stem, formats_dict in groups.items():
            paths = [scans_dir_path / f for f in formats_dict.values() if (scans_dir_path / f).exists()]
            if not paths:
                continue
            mtime = max(p.stat().st_mtime for p in paths)
            total_size = sum(p.stat().st_size for p in paths)
            days_left = max(0.0, round(config.RETENTION_DAYS - (now - mtime) / 86400.0, 1))
            scans_list.append({
                "name": stem,
                "formats": sorted(formats_dict.keys()),
                "created": mtime,
                "size": total_size,
                "days_left": days_left,
            })

        scans_list.sort(key=lambda s: s["created"], reverse=True)
        try:
            usage = shutil.disk_usage(scans_dir_path)
            free_bytes = usage.free
        except Exception:
            free_bytes = 0

        return {
            "retention_days": config.RETENTION_DAYS,
            "free_bytes": free_bytes,
            "scans": scans_list,
        }

    @app.get("/api/scans/zip")
    def download_all_scans_zip():
        groups = _get_scan_groups()
        buf = io.BytesIO()
        with zipfile.ZipFile(buf, "w", zipfile.ZIP_DEFLATED) as z:
            for formats_dict in groups.values():
                for f in formats_dict.values():
                    p = scans_dir_path / f
                    if p.is_file():
                        z.write(p, arcname=f)
        buf.seek(0)
        return StreamingResponse(
            buf,
            media_type="application/zip",
            headers={"Content-Disposition": "attachment; filename=hyperion_scans.zip"},
        )

    @app.get("/api/scans/{name}/{fmt}")
    def download_saved_scan(name: str, fmt: str):
        safe_name = _sanitize_scan_name(name, scans_dir_path)
        fmt_clean = fmt.lower().strip()
        if fmt_clean not in ALLOWED_EXT:
            raise HTTPException(400, "Unsupported file format requested.")
        p = (scans_dir_path / f"{safe_name}.{fmt_clean}").resolve()
        if not p.is_file():
            raise HTTPException(404, "Scan file not found.")
        return FileResponse(path=str(p), filename=p.name)

    @app.delete("/api/scans/{name:path}", dependencies=[Depends(verify_mutating_auth)])
    def delete_saved_scan(name: str):
        safe_name = _sanitize_scan_name(name, scans_dir_path)
        groups = _get_scan_groups()
        files = groups.get(safe_name, {})
        n = 0
        for f in files.values():
            p = (scans_dir_path / f).resolve()
            try:
                p.unlink(missing_ok=True)
                n += 1
            except OSError:
                pass
        if not n:
            raise HTTPException(404, "Scan not found.")
        return {"deleted": n, "scan": safe_name}

    # -------------------------------------------------------------------------
    # Core Controller Endpoints
    # -------------------------------------------------------------------------
    # Event loop binding managed via lifespan

    @app.get("/", response_class=HTMLResponse)
    async def index() -> HTMLResponse:
        index_file = static_dir / "index.html"
        if not index_file.is_file():
            return HTMLResponse("<h3>Hyperion 3D: Web dashboard not found</h3>", status_code=404)
        return HTMLResponse(content=index_file.read_text(encoding="utf-8"))

    @app.get("/api/status")
    async def get_status() -> Dict[str, Any]:
        st = controller.get_status_dict()
        if "burst_stats" not in st:
            st["burst_stats"] = getattr(
                getattr(controller, "sensor", None),
                "burst_stats",
                {"kept": 0, "trimmed": 0, "rejected": 0},
            )
        if "turntable_diameter_mm" not in st:
            st["turntable_diameter_mm"] = getattr(config, "TURNTABLE_DIAMETER_MM", 120.0)
        if "max_object_radius_mm" not in st:
            st["max_object_radius_mm"] = getattr(config, "MAX_OBJECT_RADIUS_MM", 58.0)
        if "points_count" not in st:
            st["points_count"] = st.get("point_count", st.get("points", 0))
        if "message" not in st:
            st["message"] = getattr(controller, "message", "")
        if "phase" not in st:
            st["phase"] = getattr(controller, "phase", getattr(controller, "state", "IDLE"))
        if "percent" not in st:
            st["percent"] = round(float(getattr(controller, "progress_pct", 0.0)), 1)
        if "percent_remaining" not in st:
            st["percent_remaining"] = round(max(0.0, 100.0 - st["percent"]), 1)
        if "elapsed_s" not in st:
            st["elapsed_s"] = getattr(controller, "elapsed_s", 0.0)
        if "remaining_s" not in st:
            st["remaining_s"] = getattr(controller, "remaining_s", 0.0)
        if "eta_s" not in st:
            st["eta_s"] = getattr(controller, "eta_s", 0.0)
        if "object_height_mm" not in st:
            st["object_height_mm"] = getattr(controller, "object_height_mm", None)
        if "layer" not in st:
            st["layer"] = getattr(controller, "layer", 0)
        if "layers_total" not in st:
            st["layers_total"] = getattr(controller, "total_layers", 0)
        if "accuracy_pct" not in st:
            st["accuracy_pct"] = getattr(controller, "accuracy_pct", 100.0)
        return st

    @app.get("/api/time")
    def get_scanner_time() -> Dict[str, Any]:
        now = time.time()
        synced = (
            getattr(controller, "clock_synced", False)
            or getattr(controller, "_clock_synced", False)
            or (now >= EPOCH_2026_BOUND)
            or os.path.exists("/run/hyperion_clock_synced")
        )
        return {
            "epoch": now,
            "synced": synced,
        }

    @app.post("/api/time", dependencies=[Depends(verify_mutating_auth)])
    def set_scanner_time(payload: TimePayload) -> Dict[str, Any]:
        target_sec = payload.epoch_ms / 1000.0
        if target_sec < EPOCH_2026_BOUND or target_sec > EPOCH_MAX_BOUND:
            raise HTTPException(
                status_code=400,
                detail=f"Timestamp out of sane range ({EPOCH_2026_BOUND} - {EPOCH_MAX_BOUND}).",
            )

        now = time.time()
        changed = False
        synced = (
            getattr(controller, "clock_synced", False)
            or getattr(controller, "_clock_synced", False)
            or os.path.exists("/run/hyperion_clock_synced")
        )

        if payload.force or not synced or abs(target_sec - now) > 30:
            ok = _set_posix_system_time(target_sec)
            if ok:
                changed = True
                controller.clock_synced = True
                controller._clock_synced = True
                try:
                    Path("/run/hyperion_clock_synced").touch(exist_ok=True)
                except Exception:
                    pass

        return {
            "changed": changed,
            "epoch": time.time(),
            "synced": True,
        }

    @app.get("/api/points")
    async def get_points() -> Dict[str, Any]:
        pts = getattr(controller, "points", [])
        return {
            "points": pts,
            "raw_samples": getattr(controller, "raw_samples", []),
            "center_mm": getattr(controller, "center_distance_mm", config.CENTER_DISTANCE_MM),
            "status": controller.get_status_dict(),
        }

    @app.post("/api/recenter")
    async def recenter_points(req: RecenterRequest) -> Dict[str, Any]:
        c_mm = req.center_mm if req.center_mm is not None else controller.center_distance_mm
        new_pts = controller.recenter(c_mm, z_tilt_slope=req.z_tilt_slope)
        await ws_manager.broadcast({
            "type": "recenter",
            "center_mm": controller.center_distance_mm,
            "z_tilt_slope": controller.z_tilt_slope,
            "points": new_pts,
            "status": controller.get_status_dict(),
        })
        return {
            "status": "ok",
            "center_mm": controller.center_distance_mm,
            "z_tilt_slope": controller.z_tilt_slope,
            "points": new_pts,
            "count": len(new_pts),
        }

    @app.post("/api/center")
    async def set_center_calibration(req: RecenterRequest) -> Dict[str, Any]:
        return await recenter_points(req)

    @app.get("/api/center")
    async def get_center_calibration() -> Dict[str, Any]:
        c = getattr(controller, "center_distance_mm", config.CENTER_DISTANCE_MM)
        zt = getattr(controller, "z_tilt_slope", 0.0)
        return {
            "center_mm": c,
            "z_tilt_slope": zt,
            "raw_count": len(getattr(controller, "raw_samples", [])),
            "point_count": len(getattr(controller, "points", [])),
        }

    @app.get("/api/calibration")
    async def get_calibration() -> Dict[str, Any]:
        data = await get_center_calibration()
        try:
            from server.calibration_api import load as load_cal
            c_data = load_cal()
            for k, v in c_data.items():
                if k not in data:
                    data[k] = v
        except Exception:
            pass
        return data

    @app.post("/api/calibration")
    async def set_calibration(req: CalIn) -> Dict[str, Any]:
        from server.calibration_api import save as save_cal
        updates = req.model_dump(exclude_none=True)
        try:
            res = save_cal(updates)
            if req.center_mm is not None:
                return await recenter_points(RecenterRequest(center_mm=req.center_mm, z_tilt_slope=req.z_tilt_slope))
            return res
        except CalibrationWriteError as err:
            raise HTTPException(status_code=500, detail=str(err)) from err

    @app.post("/api/preset")
    async def set_preset(req: PresetRequest) -> Dict[str, Any]:
        preset_key = req.preset.upper()
        if preset_key not in config.PRESETS:
            raise HTTPException(status_code=400, detail=f"Invalid preset: {req.preset}")
        controller.set_preset(preset_key)
        return {"status": "ok", "preset": preset_key}

    @app.post("/api/start", dependencies=[Depends(verify_mutating_auth)])
    async def start_scan(request: Request) -> Dict[str, Any]:
        preset_key = "STANDARD"
        max_z_mm = config.DEFAULT_SCAN_HEIGHT_MM
        samples = None

        raw = await request.body()
        if raw.strip():
            try:
                data = json.loads(raw)
            except Exception as err:
                raise HTTPException(status_code=400, detail=f"Invalid JSON: {err}")
            try:
                parsed = StartScanRequest.model_validate(data)
                preset_key = parsed.preset.upper()
                max_z_mm = parsed.max_z_mm
                samples = parsed.samples
            except ValidationError as err:
                raise HTTPException(status_code=422, detail=err.errors())

        if preset_key not in config.PRESETS:
            raise HTTPException(status_code=400, detail=f"Invalid preset: {preset_key}")

        preset_def = config.PRESETS[preset_key]
        default_samples = getattr(preset_def, "samples", getattr(config, "PRESET_SAMPLES", {}).get(preset_key, 5))
        if samples is None:
            samples = default_samples
        if hasattr(controller, "set_sensor_samples"):
            controller.set_sensor_samples(samples)

        st = str(getattr(controller, "state", "IDLE")).upper()
        scan_th = getattr(controller, "_scan_thread", None)
        if st in ("SCANNING", "PROBING", "HOMING", "PAUSED") or (scan_th is not None and scan_th.is_alive()):
            raise HTTPException(status_code=409, detail=f"Cannot start scan while scanner is in state '{controller.state}'")

        success = controller.start_scan(preset=preset_key, max_z_mm=max_z_mm, samples=samples)
        if not success:
            raise HTTPException(status_code=409, detail=f"Cannot start scan from state: {controller.state}")
        return {"ok": True, "status": "ok", "state": controller.state.lower() if hasattr(controller.state, "lower") else "probing", "preset": preset_key, "samples": samples}

    @app.post("/api/calibrate", dependencies=[Depends(verify_mutating_auth)])
    async def calibrate_cylinder(req: CalibrateRequest) -> Dict[str, Any]:
        dia = req.known_diameter_mm if req.known_diameter_mm is not None else req.diameter_mm
        if dia is None:
            raise HTTPException(status_code=422, detail="Missing diameter_mm or known_diameter_mm")
        if dia < 10.0 or dia > 115.0:
            raise HTTPException(status_code=422, detail="known_diameter_mm must be between 10.0 and 115.0 mm")
        try:
            result = await run_in_threadpool(controller.calibrate_ring, diameter_mm=dia)
            return result
        except RuntimeError as err:
            raise HTTPException(status_code=409, detail=str(err))
        except ValueError as err:
            raise HTTPException(status_code=400, detail=str(err))
        except Exception as err:
            logger.exception("Calibration endpoint error: %s", err)
            raise HTTPException(status_code=500, detail=str(err))

    @app.post("/api/autocal", dependencies=[Depends(verify_mutating_auth)])
    async def autocal_ring(req: AutoCalRequest) -> Dict[str, Any]:
        if controller.state in ("SCANNING", "PROCESSING", "HOMING", "CALIBRATING"):
            raise HTTPException(
                status_code=409,
                detail=f"Cannot run calibration while scanner is in state '{controller.state}'",
            )

        center_old = round(float(getattr(controller, "center_distance_mm", 168.0)), 2)

        try:
            result = await run_in_threadpool(
                controller.calibrate_ring,
                diameter_mm=req.known_diameter_mm,
            )
            center_new = round(float(result["center_mm"]), 2)
            roundness_mm = round(float(result.get("roundness_std_mm", 0.0)), 2)
            summary = (
                f"Measured ring: suggested center {center_new:.1f} mm "
                f"(previous {center_old:.1f} mm, RMS {roundness_mm:.2f} mm)."
            )
            return {
                "ok": True,
                "center_old": center_old,
                "center_new": center_new,
                "center_mm": center_new,
                "roundness_mm": roundness_mm,
                "summary": summary,
            }
        except RuntimeError as err:
            raise HTTPException(status_code=409, detail=str(err))
        except ValueError as err:
            raise HTTPException(status_code=422, detail=str(err))
        except Exception as err:
            logger.exception("Autocal endpoint error: %s", err)
            raise HTTPException(status_code=500, detail=str(err))

    @app.post("/api/tilt_test", dependencies=[Depends(verify_mutating_auth)])
    async def run_tilt_test(req: TiltTestRequest = TiltTestRequest()) -> Dict[str, Any]:
        if controller.state in ("SCANNING", "PROCESSING", "HOMING", "CALIBRATING"):
            raise HTTPException(
                status_code=409,
                detail=f"Cannot run tilt test while scanner is in state '{controller.state}'",
            )
        try:
            return await run_in_threadpool(
                controller.tilt_test,
                points=req.points,
                samples=req.samples,
                min_z_mm=req.min_z_mm,
                max_z_mm=req.max_z_mm,
            )
        except RuntimeError as err:
            raise HTTPException(status_code=409, detail=str(err))
        except ValueError as err:
            raise HTTPException(status_code=400, detail=str(err))
        except Exception as err:
            logger.exception("Tilt test failed: %s", err)
            raise HTTPException(status_code=500, detail=str(err))

    @app.get("/api/scan_report")
    async def get_scan_report_route() -> Dict[str, Any]:
        return controller.get_scan_report()

    @app.post("/api/pause", dependencies=[Depends(verify_mutating_auth)])
    async def pause_scan(request: Request) -> Dict[str, Any]:
        try:
            st = str(getattr(controller, "state", "idle")).upper()
            if "PAUSED" in st:
                controller.resume()
            elif "SCAN" in st:
                controller.pause()
            if hasattr(controller, "_refresh_displays"):
                try:
                    controller._refresh_displays()
                except Exception:
                    pass
            if hasattr(controller, "_emit_status_async"):
                controller._emit_status_async()
            else:
                await ws_manager.broadcast({"type": "status", "status": controller.get_status_dict()})
        except Exception as exc:
            logger.exception("Error handling /api/pause: %s", exc)
        return {"ok": True, "status": "ok", "state": controller.state}

    @app.post("/api/stop", dependencies=[Depends(verify_mutating_auth)])
    async def stop_scan(request: Request) -> Dict[str, Any]:
        try:
            if hasattr(controller, "_abort_event"):
                controller._abort_event.set()
            if hasattr(controller, "_paused"):
                controller._paused = False
            if hasattr(controller, "_pause_event"):
                controller._pause_event.set()
            controller.state = "idle"

            def _bg_stop_worker():
                try:
                    scan_th = getattr(controller, "_scan_thread", None)
                    if scan_th is not None and scan_th.is_alive() and scan_th is not threading.current_thread():
                        scan_th.join(timeout=3.0)
                    if hasattr(controller, "motors") and hasattr(controller.motors, "release"):
                        controller.motors.release()
                    if hasattr(controller, "_abort_event"):
                        controller._abort_event.clear()
                    if hasattr(controller, "_safe_home_z"):
                        controller._safe_home_z()
                    elif hasattr(controller, "motors") and hasattr(controller.motors, "home_z"):
                        controller.motors.home_z()
                        controller.motors.release()
                    controller.state = "idle"
                    if hasattr(controller, "_refresh_displays"):
                        controller._refresh_displays()
                except Exception as exc:
                    logger.exception("Background stop worker error: %s", exc)

            threading.Thread(target=_bg_stop_worker, name="StopWorker", daemon=True).start()
            if hasattr(controller, "_refresh_displays"):
                try:
                    controller._refresh_displays()
                except Exception:
                    pass
            if hasattr(controller, "_emit_status_async"):
                controller._emit_status_async()
            else:
                await ws_manager.broadcast({"type": "status", "status": controller.get_status_dict()})
        except Exception as exc:
            logger.exception("Error handling /api/stop: %s", exc)
        return {"ok": True, "status": "ok", "state": "idle"}

    @app.post("/api/home", dependencies=[Depends(verify_mutating_auth)])
    async def home_axis(request: Request) -> Dict[str, Any]:
        try:
            scan_th = getattr(controller, "_scan_thread", None)
            if scan_th is not None and scan_th.is_alive() and scan_th is not threading.current_thread():
                if hasattr(controller, "_abort_event"):
                    controller._abort_event.set()
                if hasattr(controller, "_paused"):
                    controller._paused = False
                if hasattr(controller, "_pause_event"):
                    controller._pause_event.set()
                loop = asyncio.get_running_loop()
                await loop.run_in_executor(None, scan_th.join, 3.0)
                if scan_th.is_alive():
                    raise HTTPException(status_code=409, detail="Scan thread still active, cannot home Z")

            if hasattr(controller, "_abort_event"):
                controller._abort_event.clear()
            controller.state = "homing"

            def _bg_home_worker():
                try:
                    if hasattr(controller, "_safe_home_z"):
                        controller._safe_home_z()
                    elif hasattr(controller, "motors") and hasattr(controller.motors, "home_z"):
                        controller.motors.home_z()
                        controller.motors.release()
                    controller.state = "idle"
                    if hasattr(controller, "_refresh_displays"):
                        controller._refresh_displays()
                except Exception as exc:
                    logger.exception("Background home worker error: %s", exc)

            threading.Thread(target=_bg_home_worker, name="HomeWorker", daemon=True).start()
            if hasattr(controller, "_refresh_displays"):
                try:
                    controller._refresh_displays()
                except Exception:
                    pass
            if hasattr(controller, "_emit_status_async"):
                controller._emit_status_async()
            else:
                await ws_manager.broadcast({"type": "status", "status": controller.get_status_dict()})
            return {"ok": True, "status": "ok", "state": "homing"}
        except HTTPException:
            raise
        except Exception as exc:
            logger.exception("Error handling /api/home: %s", exc)
            raise HTTPException(status_code=500, detail=str(exc))

    @app.post("/api/shutdown", dependencies=[Depends(verify_mutating_auth)])
    async def api_shutdown() -> Dict[str, Any]:
        """Trigger graceful system shutdown and motor de-energize."""
        def _do_shutdown():
            if hasattr(controller, "ui") and hasattr(controller.ui, "_begin_shutdown"):
                controller.ui._begin_shutdown()
            elif hasattr(controller, "poweroff"):
                controller.poweroff()
            else:
                controller.shutdown()

        threading.Thread(target=_do_shutdown, name="APIShutdown", daemon=True).start()
        return {"status": "ok", "message": "System shutdown initiated"}

    @app.post("/api/mesh")
    async def mesh_points(req: MeshRequest = MeshRequest()) -> Dict[str, Any]:
        raw_pts = list(getattr(controller, "raw_points", None) or getattr(controller, "points", []) or [])
        if len(raw_pts) < 10 and req.points and len(req.points) >= 10:
            raw_pts = [p for p in req.points if len(p) >= 3]

        if len(raw_pts) < 10:
            scans_dir = config.get_scans_dir()
            candidates = []
            latest_xyz = scans_dir / "latest.xyz"
            if latest_xyz.is_file():
                candidates.append(latest_xyz)
            candidates.extend(sorted(scans_dir.glob("scan_*.xyz"), key=lambda p: p.stat().st_mtime, reverse=True))
            for ex_dir in [config.BASE_DIR / "examples", config.BASE_DIR / "server" / "static" / "examples"]:
                for ex_name in ["cylinder.xyz", "box.xyz", "vase.xyz", "pawn.xyz"]:
                    ep = ex_dir / ex_name
                    if ep.is_file():
                        candidates.append(ep)

            for cand in candidates:
                try:
                    cand_pts = []
                    with open(cand, "r", encoding="utf-8") as f:
                        for line in f:
                            parts = line.strip().split()
                            if len(parts) >= 3:
                                try:
                                    cand_pts.append([float(parts[0]), float(parts[1]), float(parts[2])])
                                except ValueError:
                                    continue
                    if len(cand_pts) >= 10:
                        raw_pts = cand_pts
                        controller.points = [p[:] for p in raw_pts]
                        controller.raw_points = [p[:] for p in raw_pts]
                        break
                except Exception as err:
                    logger.warning("Error reading candidate points from %s: %s", cand, err)

        if len(raw_pts) < 10:
            raise HTTPException(
                status_code=400,
                detail="Not enough points scanned yet to build a mesh (minimum 10 required).",
            )

        out_dir = config.get_scans_dir()
        stl_path = out_dir / "latest.stl"

        clean_shape = None if req.shape in (None, "", "auto") else str(req.shape)
        is_glossy = bool(req.glossy or getattr(req, "shiny", False))

        from shape_mesher import build_smooth_stl

        def _run_mesher() -> Dict[str, Any]:
            return build_smooth_stl(
                raw_pts,
                str(stl_path),
                shape=clean_shape,
                snap=bool(req.snap),
                glossy=is_glossy,
            )

        loop = asyncio.get_running_loop()
        try:
            res = await loop.run_in_executor(None, _run_mesher)
        except ValueError as val_err:
            logger.warning("Shape mesher ValueError: %s", val_err)
            raise HTTPException(status_code=400, detail=str(val_err))
        except (PermissionError, OSError) as perm_err:
            if isinstance(perm_err, PermissionError) or "permission denied" in str(perm_err).lower():
                user = getpass.getuser()
                mode_str = oct(out_dir.stat().st_mode & 0o777) if out_dir.exists() else "missing"
                msg = (
                    f"Permission denied writing {stl_path}: "
                    f"user '{user}', directory mode {mode_str}. "
                    f"Check directory permissions or set HYPERION_SCANS_DIR."
                )
                logger.error(msg)
                raise HTTPException(status_code=500, detail=msg)
            logger.exception("OS error in /api/mesh worker thread: %s", perm_err)
            raise HTTPException(status_code=500, detail=str(perm_err))
        except Exception as exc:
            if isinstance(exc, PermissionError) or "permission denied" in str(exc).lower():
                user = getpass.getuser()
                mode_str = oct(out_dir.stat().st_mode & 0o777) if out_dir.exists() else "missing"
                msg = (
                    f"Permission denied writing {stl_path}: "
                    f"user '{user}', directory mode {mode_str}. "
                    f"Check directory permissions or set HYPERION_SCANS_DIR."
                )
                logger.error(msg)
                raise HTTPException(status_code=500, detail=msg)
            logger.exception("Error in /api/mesh worker thread: %s", exc)
            raise HTTPException(status_code=500, detail=str(exc))

        # Store metadata and stl path on controller without mutating raw points
        controller.last_shape = res.get("shape")
        controller.last_snapped = res.get("snapped")
        controller.last_fit_rms = res.get("fit_rms")
        controller.last_stl_path = stl_path

        return {
            "ok": True,
            "status": "ok",
            "shape": res["shape"],
            "snapped": res["snapped"],
            "fit_rms": res["fit_rms"],
            "triangles": res["triangles"],
            "layers": res["layers"],
            "glossy": res["glossy"],
            "stl_url": "/api/download/stl",
        }

    @app.get("/api/ai/status")
    def get_ai_status() -> Dict[str, Any]:
        from shape_ai import get_shape_ai

        ai = get_shape_ai()
        return {
            "ok": True,
            "status": "ok",
            "total_scans_learned": ai.total_scans_learned,
            "scans_learned": ai.total_scans_learned,
            "class_counts": ai.class_counts,
            "memory_path": str(ai.memory_path),
            "classes": ["circular", "conical", "vase", "rectangular", "freeform"],
        }

    @app.post("/api/ai/feedback")
    async def ai_feedback(req: AIFeedbackRequest) -> Dict[str, Any]:
        from shape_ai import get_shape_ai

        ai = get_shape_ai()
        shape = req.shape.lower().strip()
        valid_shapes = ("circular", "conical", "vase", "rectangular", "freeform")
        if shape not in valid_shapes:
            raise HTTPException(
                status_code=422,
                detail=f"Invalid shape '{req.shape}'. Must be one of {valid_shapes}",
            )

        pts = getattr(controller, "points", [])
        if len(pts) < 10:
            raise HTTPException(
                status_code=400,
                detail="Not enough points scanned yet (minimum 10 required).",
            )

        # 1. Update online AI memory with user feedback
        ai.learn(pts, label=shape, quality_score=req.quality)

        # 2. Re-mesh and re-smooth with the corrected shape profile
        success, info = controller.trigger_meshing(smooth=True, shape=shape)
        if not success:
            raise HTTPException(status_code=500, detail=f"Failed to re-smooth solid: {info}")

        smoothed_points = getattr(controller, "last_smoothed_points", getattr(controller, "points", []))
        return {
            "ok": True,
            "status": "ok",
            "shape": shape,
            "confidence": 1.0,
            "scans_learned": ai.total_scans_learned,
            "points_count": len(smoothed_points),
            "smoothed_points": smoothed_points,
            "stl_url": "/api/mesh/stl",
            "info": info,
        }

    @app.get("/api/mesh/stl")
    def get_mesh_stl():
        stl_path = getattr(controller, "last_stl_path", None)
        scans_dir = config.get_scans_dir()
        if not stl_path or not Path(stl_path).is_file():
            stl_path = scans_dir / "latest.stl"
        stl_path = Path(stl_path)
        if not stl_path.is_file():
            raise HTTPException(status_code=404, detail="No STL available yet")
        try:
            return FileResponse(stl_path, media_type="model/stl", filename="hyperion-scan.stl")
        except PermissionError:
            user = getpass.getuser()
            mode_str = oct(scans_dir.stat().st_mode & 0o777) if scans_dir.exists() else "missing"
            msg = f"Permission denied reading {stl_path}: user '{user}', directory mode {mode_str}."
            logger.error(msg)
            raise HTTPException(status_code=500, detail=msg)

    @app.post("/api/mesh/build")
    async def build_mesh_job(
        req: Optional[MeshRequest] = None, shiny: bool = False
    ) -> Dict[str, Any]:
        if not hasattr(controller, "ring_radii") or len(controller.ring_radii) < 2:
            raise HTTPException(
                status_code=400,
                detail="Not enough completed rings to build a mesh (minimum 2 required).",
            )

        n_theta = len(controller.ring_radii[0])
        if any(len(r) != n_theta for r in controller.ring_radii):
            raise HTTPException(
                status_code=400,
                detail="Inconsistent number of angular samples across rings.",
            )

        job_id = str(uuid.uuid4())
        is_shiny = (req.shiny if req else False) or shiny

        # Snapshot data to prevent mutation from a running scan
        radii_np = np.array(controller.ring_radii, dtype=np.float32)
        z_np = np.array(controller.ring_z, dtype=np.float32)
        center = controller.center_distance_mm

        shape_type = getattr(controller, "last_shape", "circular")
        detected_shape = getattr(controller, "last_detected_shape", "cylinder_lathe")
        mesh_jobs[job_id] = {
            "state": "running",
            "error": None,
            "triangles": None,
            "stl_bytes": None,
            "time": time.time(),
            "shape": shape_type,
            "detected_shape": detected_shape,
        }

        # Cleanup old jobs (> 30 mins) and enforce max 3 results
        now = time.time()
        for jid in list(mesh_jobs.keys()):
            if now - mesh_jobs[jid]["time"] > 1800:
                del mesh_jobs[jid]

        if len(mesh_jobs) > 3:
            oldest = min(mesh_jobs.keys(), key=lambda j: mesh_jobs[j]["time"])
            if oldest != job_id:
                del mesh_jobs[oldest]

        # Run in background ProcessPoolExecutor via loop.run_in_executor / submit
        loop = asyncio.get_running_loop()

        def on_done(fut):
            try:
                res = fut.result()
                count = struct.unpack('<I', res[80:84])[0]
                mesh_jobs[job_id].update({"state": "done", "triangles": count, "stl_bytes": res})
            except Exception as e:
                mesh_jobs[job_id].update({"state": "error", "error": str(e)})

        cfut = mesh_executor.submit(build_stl_bytes, radii_np, z_np, center, 0.0, is_shiny)
        cfut.add_done_callback(on_done)
        future = asyncio.wrap_future(cfut, loop=loop)
        future.add_done_callback(on_done)

        pts = getattr(controller, "last_smoothed_points", None)
        if pts is None:
            pts = getattr(controller, "points", [])

        return {
            "ok": True,
            "status": "ok",
            "job_id": job_id,
            "shape": shape_type,
            "detected_shape": detected_shape,
            "confidence": float(getattr(controller, "last_confidence", 1.0)),
            "scans_learned": int(getattr(controller, "last_scans_learned", 0)),
            "points_count": len(pts),
            "smoothed_points": pts,
            "stl_url": f"/api/mesh/download/{job_id}",
        }

    @app.get("/api/mesh/status/{job_id}")
    def get_mesh_status(job_id: str) -> Dict[str, Any]:
        job = mesh_jobs.get(job_id)
        if not job:
            raise HTTPException(status_code=404, detail="Job ID not found")
        return {
            "ok": True,
            "state": job["state"],
            "error": job["error"],
            "triangles": job["triangles"],
            "shape": job.get("shape", "circular"),
            "detected_shape": job.get("detected_shape", "cylinder_lathe"),
        }

    @app.get("/api/mesh/download/{job_id}")
    def download_mesh(job_id: str):
        job = mesh_jobs.get(job_id)
        if not job:
            raise HTTPException(status_code=404, detail="Job ID not found")
        if job["state"] != "done" or not job["stl_bytes"]:
            raise HTTPException(status_code=409, detail="Mesh is not ready yet")

        return Response(
            content=job["stl_bytes"],
            media_type="application/octet-stream",
            headers={"Content-Disposition": f"attachment; filename=scan_{job_id[:8]}.stl"},
        )

    @app.get("/api/download/{fmt}")
    async def download_latest(fmt: str):
        fmt_clean = fmt.lower().strip()
        if fmt_clean not in ALLOWED_EXT:
            raise HTTPException(status_code=400, detail=f"Unsupported format: {fmt}")
        scans_dir = config.get_scans_dir()
        if fmt_clean == "stl" and getattr(controller, "last_stl_path", None):
            path = Path(controller.last_stl_path)
            if not path.is_file():
                path = scans_dir / "latest.stl"
        else:
            path = scans_dir / f"latest.{fmt_clean}"

        if not path.is_file():
            fallback = scans_dir / f"latest.{fmt_clean}"
            if fallback.is_file():
                path = fallback
            else:
                raise HTTPException(status_code=404, detail=f"No {fmt_clean} file available yet.")
        try:
            return FileResponse(path=str(path), filename=f"latest.{fmt_clean}")
        except PermissionError:
            user = getpass.getuser()
            mode_str = oct(scans_dir.stat().st_mode & 0o777) if scans_dir.exists() else "missing"
            msg = f"Permission denied reading {path}: user '{user}', directory mode {mode_str}."
            logger.error(msg)
            raise HTTPException(status_code=500, detail=msg)

    @app.websocket("/ws")
    async def websocket_endpoint(websocket: WebSocket) -> None:
        is_json = websocket.query_params.get("format", "").lower() == "json"
        conn = await ws_manager.connect(websocket, is_json=is_json)
        try:
            await websocket.send_json({
                "type": "status",
                "data": controller.get_status_dict(),
            })

            # Late joiners: replay existing self.points as binary frames of up to 5,000 points
            existing_points = getattr(controller, "points", [])
            if existing_points:
                n_total = len(existing_points)
                max_batch = config.WS_MAX_POINTS_PER_FRAME
                chunks = [existing_points[i : i + max_batch] for i in range(0, n_total, max_batch)]

                if conn.is_json:
                    for chk in chunks:
                        await websocket.send_json({
                            "type": "points",
                            "points": chk,
                            "replay": True,
                        })
                else:
                    for chk in chunks:
                        frame = config.pack_points_binary(chk, flags=config.WS_FLAG_REPLAY)
                        await websocket.send_bytes(frame)

                await websocket.send_json({
                    "type": "sync_complete",
                    "total": n_total,
                })

            while True:
                await websocket.receive_text()
        except WebSocketDisconnect:
            ws_manager.disconnect(conn)
        except Exception:
            ws_manager.disconnect(conn)

    return app


class ApplicationLauncher:
    """Wrapper for ASGI deployment."""

    def __init__(self) -> None:
        self.app: Optional[FastAPI] = None

    def initialize(self, controller: Any) -> FastAPI:
        self.app = create_app(controller)
        return self.app

    async def __call__(self, scope: Any, receive: Any, send: Any) -> None:
        if self.app is None:
            raise RuntimeError("FastAPI application instance not initialized.")
        await self.app(scope, receive, send)


application = ApplicationLauncher()
