"""Health, status, and frontend-serving routes.

Includes:
- Static page FileResponse handlers for all frontend SPA pages.
- ``GET /api/config`` — safe read-only frontend configuration.
- ``GET /healthz`` — database liveness probe.
"""

from __future__ import annotations

from database import get_db
from fastapi import APIRouter, Depends, HTTPException, status
from fastapi.responses import FileResponse, JSONResponse, PlainTextResponse
from sqlalchemy import text
from sqlalchemy.orm import Session
from utils.perf_metrics import (
    get_slow_op_stats,
    startup_timer,
)

import atelierai.config as _app_config
from services.health_monitor import health_monitor

router = APIRouter(tags=["health"])


# ---------------------------------------------------------------------------
# Frontend SPA pages
# ---------------------------------------------------------------------------


@router.get("/")
async def read_index():
    return FileResponse("frontend/index.html")


@router.get("/tree")
async def read_tree_prototype():
    return FileResponse("frontend/tree.html")


@router.get("/generation-lab")
async def read_generation_lab():
    return FileResponse("frontend/generation-lab.html")


@router.get("/model-lab")
async def read_model_lab():
    return FileResponse("frontend/model-lab.html")


@router.get("/model-maint")
async def read_model_maint():
    return FileResponse("frontend/model-maint.html")


@router.get("/folder-lab")
async def read_folder_lab():
    return FileResponse("frontend/folder-lab.html")


@router.get("/perceptual-lab")
async def read_perceptual_lab():
    return FileResponse("frontend/perceptual-lab.html")


@router.get("/expression-lab")
async def read_expression_lab():
    return FileResponse("frontend/expression-lab.html")


@router.get("/comfyui-lab")
async def read_comfyui_lab():
    return FileResponse("frontend/comfyui-lab.html")


@router.get("/concept-search-lab")
async def read_concept_search_lab():
    return FileResponse("frontend/concept-search-lab.html")


@router.get("/concept-studio")
async def read_concept_studio():
    return FileResponse("frontend/concept-studio.html")


@router.get("/models")
async def read_models_tree():
    return FileResponse("frontend/models.html")


@router.get("/status")
async def read_status_page():
    return FileResponse("frontend/status.html")


# ---------------------------------------------------------------------------
# Frontend configuration — exposes safe, read-only settings to the UI
# ---------------------------------------------------------------------------


@router.get("/api/config")
async def get_frontend_config():
    """Return CivitAI domain configuration for frontend URL construction."""
    return {
        "civitai_web_base_url": getattr(
            _app_config, "CIVITAI_WEB_BASE_URL", "https://civitai.red"
        ),
        "civitai_base_domain": getattr(
            _app_config, "CIVITAI_BASE_DOMAIN", "civitai.red"
        ),
        "civitai_cdn_base_url": getattr(
            _app_config,
            "CIVITAI_CDN_BASE_URL",
            "https://image.civitai.com/xG1nkqKTMzGDvpLrqFT7WA",
        ),
        "civitai_cdn_alt_base_url": getattr(
            _app_config, "CIVITAI_CDN_ALT_BASE_URL", "https://image-b2.civitai.com"
        ),
    }


# ---------------------------------------------------------------------------
# Liveness probe
# ---------------------------------------------------------------------------


@router.get("/livez", response_class=PlainTextResponse)
async def read_livez():
    """Process/event-loop liveness only; intentionally independent of DB."""
    return PlainTextResponse("OK", headers={"Cache-Control": "no-store"})


@router.get("/readyz", response_model=dict)
async def read_readyz():
    ready, payload = health_monitor.readiness()
    return JSONResponse(
        payload,
        status_code=200 if ready else 503,
        headers={"Cache-Control": "no-store"},
    )


@router.get("/healthz", response_model=dict)
def read_healthz(db: Session = Depends(get_db)):
    try:
        db.execute(text("SELECT 1"))
    except Exception as exc:
        raise HTTPException(
            status_code=status.HTTP_503_SERVICE_UNAVAILABLE,
            detail=f"Database healthcheck failed: {exc}",
        )

    return {
        "status": "ok",
        "database": "ok",
        "app": "atelierai",
    }


@router.get("/api/utilities/status", response_model=dict)
async def get_compact_status():
    return JSONResponse(
        health_monitor.compact_status(),
        headers={"Cache-Control": "no-store"},
    )


@router.get("/api/utilities/diagnostics", response_model=dict)
async def get_diagnostics():
    return JSONResponse(
        health_monitor.diagnostics(),
        headers={"Cache-Control": "no-store"},
    )


# ---------------------------------------------------------------------------
# Startup + runtime performance metrics
# ---------------------------------------------------------------------------


@router.get("/api/utilities/startup-metrics", response_model=dict)
def get_startup_metrics():
    """Startup step timings, gallery/taxonomy counts, and slow-op stats.

    Read-only; safe to poll.  ``gallery_stats`` reflect the snapshot taken
    at the end of startup (not live counts).
    """
    snapshot = startup_timer.snapshot()
    snapshot["runtime_slow_ops"] = get_slow_op_stats()
    return snapshot


@router.get("/api/utilities/perf-ops", response_model=dict)
def get_perf_ops():
    """Aggregated runtime slow-op stats (count + cumulative seconds per op)."""
    return {"ops": get_slow_op_stats()}
