"""
Scan library API router for Hyperion 3D.
"""

from __future__ import annotations

import io
import os
import time
import zipfile
from pathlib import Path
from typing import Any, Dict, List

from fastapi import APIRouter, Depends, HTTPException
from fastapi.responses import FileResponse, StreamingResponse

import config
from server.app import _sanitize_scan_name, verify_mutating_auth

SCANS = Path(config.SCAN_OUTPUT_DIR).resolve()
EXT = ("xyz", "ply", "stl")
router = APIRouter(prefix="/api/scans")


def _groups() -> Dict[str, Dict[str, str]]:
    g: Dict[str, Dict[str, str]] = {}
    if not SCANS.exists():
        return g
    try:
        for f in os.listdir(SCANS):
            if "." in f:
                stem, _, ext = f.rpartition(".")
                if ext.lower() in EXT:
                    g.setdefault(stem, {})[ext.lower()] = f
    except Exception:
        pass
    return g


@router.get("")
def list_scans() -> Dict[str, Any]:
    out: List[Dict[str, Any]] = []
    groups = _groups()
    now = time.time()
    for stem, files in groups.items():
        paths = [SCANS / f for f in files.values() if (SCANS / f).exists()]
        if not paths:
            continue
        t = max(p.stat().st_mtime for p in paths)
        out.append({
            "name": stem,
            "formats": sorted(files.keys()),
            "created": t,
            "size": sum(p.stat().st_size for p in paths),
            "days_left": max(0.0, round(config.RETENTION_DAYS - (now - t) / 86400.0, 1)),
        })
    try:
        st = os.statvfs(SCANS)
        free_bytes = st.f_bavail * st.f_frsize
    except Exception:
        free_bytes = 0
    return {
        "retention_days": config.RETENTION_DAYS,
        "free_bytes": free_bytes,
        "scans": sorted(out, key=lambda s: -s["created"]),
    }


@router.get("/zip")
def zip_all():
    buf = io.BytesIO()
    with zipfile.ZipFile(buf, "w", zipfile.ZIP_DEFLATED) as z:
        for files in _groups().values():
            for f in files.values():
                p = SCANS / f
                if p.is_file():
                    z.write(p, arcname=f)
    buf.seek(0)
    return StreamingResponse(
        buf,
        media_type="application/zip",
        headers={"Content-Disposition": "attachment; filename=hyperion_scans.zip"},
    )


@router.get("/{name}/{fmt}")
def download(name: str, fmt: str):
    clean_name = _sanitize_scan_name(name, SCANS)
    clean_fmt = fmt.lower().strip()
    if clean_fmt not in EXT:
        raise HTTPException(400, "Invalid format requested.")
    p = SCANS / f"{clean_name}.{clean_fmt}"
    if not p.is_file():
        raise HTTPException(404, "Scan file not found.")
    return FileResponse(path=str(p), filename=p.name)


@router.delete("/{name}", dependencies=[Depends(verify_mutating_auth)])
def delete(name: str):
    clean_name = _sanitize_scan_name(name, SCANS)
    n = 0
    for f in _groups().get(clean_name, {}).values():
        p = SCANS / f
        try:
            p.unlink(missing_ok=True)
            n += 1
        except OSError:
            pass
    if not n:
        raise HTTPException(404, "Scan not found.")
    return {"deleted": n, "scan": clean_name}
