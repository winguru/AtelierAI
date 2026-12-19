# ── Memory ───────────────────────────────────────────────────────────────────
# 📄 docs: app/docs/plans/CIVITAI_ENVELOPE_RETENTION_DESIGN.md
# ──────────────────────────────────────────────────────────────────────────────
"""Envelope backfill job + router endpoints (M1 stage 4).

Backfills civitai_data sidecar sections for images that have a CivitAI id
but no envelope coverage. Runs as a BackgroundTaskManager task with
cooperative cancellation; fetch pacing is inherited from the
CivitaiHttpClient token bucket (no extra throttle).

Endpoint pattern follows routers/civitai/api.py (202 + create_task +
lazy main import is NOT needed — the job lives here, import-cycle-free).
"""

from __future__ import annotations

import logging

from core.lifespan import task_manager
from database import get_db
from fastapi import APIRouter, Depends, HTTPException, status
from models import ImageModel
from pydantic import BaseModel, Field
from services.civitai_envelope_service import read_section
from sqlalchemy import func
from sqlalchemy.orm import Session

logger = logging.getLogger(__name__)

router = APIRouter(tags=["civitai"])


class EnvelopeBackfillRequest(BaseModel):
    limit: int | None = Field(
        default=None, ge=1, description="Max images to process (oldest first)."
    )
    fetch_live: bool = Field(
        default=True,
        description="Fetch missing endpoints live (rate-limited by the global "
        "token bucket). False = cache-replay only (no network).",
    )
    after_image_id: int | None = Field(
        default=None,
        ge=1,
        description="Skip to images with an id greater than this — used to "
        "resume after a cancelled run without re-visiting completed images.",
    )


@router.post("/civitai/backfill/envelopes", response_model=dict,
             status_code=status.HTTP_202_ACCEPTED)
def backfill_envelope_sections(
    payload: EnvelopeBackfillRequest, db: Session = Depends(get_db)
):
    """Queue the envelope-section backfill task (M1 stage 4)."""
    # Same eligibility as the job: live CivitAI images with a file path.
    # 'placeholder' (deletion tombstone, no media) and 'tombstoned'
    # (superseded by a replacement row) are excluded.
    eligible = (
        ImageModel.civitai_image_id.isnot(None),
        ImageModel.file_path.isnot(None),
        ImageModel.image_status.is_(None) | (ImageModel.image_status == "active"),
    )
    query = (
        db.query(ImageModel.id)
        .filter(*eligible)
        .order_by(ImageModel.id.asc())
    )
    if payload.limit is not None:
        query = query.limit(1)  # existence probe only; real query runs in the job
    total_candidates = db.query(func.count(ImageModel.id)).filter(*eligible).scalar()
    if not total_candidates:
        raise HTTPException(
            status_code=404, detail="No civitai images eligible for backfill."
        )

    task = task_manager.create_task(
        kind="civitai-envelope-backfill",
        title="Backfill CivitAI Evidence Envelopes",
        metadata={
            "limit": payload.limit,
            "fetch_live": payload.fetch_live,
            "after_image_id": payload.after_image_id,
            "candidates": int(total_candidates),
        },
        runner=lambda context: _run_envelope_backfill_job(
            context,
            limit=payload.limit,
            fetch_live=payload.fetch_live,
            after_image_id=payload.after_image_id,
        ),
    )
    return {
        "message": f"Envelope backfill queued for up to "
        f"{payload.limit or total_candidates} images.",
        "task": task,
    }


def _run_envelope_backfill_job(
    task_context,
    *,
    limit: int | None,
    fetch_live: bool,
    after_image_id: int | None = None,
) -> dict:
    """BackgroundTaskManager runner: backfill envelope sidecar sections.

    Per-item flow: read sidecar → if civitai_data section exists with
    normalized, skip (freshness gate); else upsert the four evidence
    endpoints (live or cache-replay). Self-paced by the client token
    bucket; cancellable at every image boundary.
    """
    from pathlib import Path

    from config import IMAGE_LIBRARY_PATH
    from database import SessionLocal
    from services.civitai_envelope_service import EnvelopeService
    from services.civitai_envelope_wiring import build_live_fetch_fn
    from services.image_changes import publish_sidecar_change

    summary = {
        "processed": 0,
        "sections_created": 0,
        "sections_skipped_existing": 0,
        "endpoints_upserted": 0,
        "no_sidecar": 0,
        "failures": 0,
    }

    with SessionLocal() as db:
        query = (
            db.query(ImageModel)
            .filter(ImageModel.civitai_image_id.isnot(None))
            .filter(ImageModel.file_path.isnot(None))
            # Only live images are candidates. Two kinds of row are excluded:
            #  - 'placeholder'  — CivitAI deletion tombstones: no media file,
            #    so no sidecar to write (they showed up as a "no sidecar"
            #    leftover that could never reach zero).
            #  - 'tombstoned'   — superseded by a repaired/replacement row
            #    (replaced_by_image_id); the live replacement holds evidence.
            .filter(ImageModel.image_status.is_(None) | (ImageModel.image_status == "active"))
            .order_by(ImageModel.id.asc())
        )
        if after_image_id is not None:
            # Resume: start just past the last image a cancelled run visited,
            # instead of re-reading every already-covered sidecar from id 1.
            query = query.filter(ImageModel.id > int(after_image_id))
        if limit is not None:
            query = query.limit(limit)
        images = query.all()

    task_context.set_total(len(images))
    task_context.set_message("Backfilling CivitAI evidence envelopes")

    if fetch_live:
        fetch_fn = build_live_fetch_fn()
        service = EnvelopeService(fetch_fn)
    else:
        # Cache-replay mode: no network; misses recorded as 'missing'.
        from models import CivitaiApiCacheEntry
        from services import civitai_cache_service as cache_svc

        def replay_fetch(endpoint: str, payload: dict):
            request_key = cache_svc.build_request_key(endpoint, payload)
            with SessionLocal() as db:
                row = (
                    db.query(CivitaiApiCacheEntry)
                    .filter(
                        CivitaiApiCacheEntry.endpoint == endpoint,
                        CivitaiApiCacheEntry.request_key == request_key,
                        CivitaiApiCacheEntry.is_latest.is_(True),
                    )
                    .first()
                )
            if row is None:
                return None, 0
            return row.response_json, row.http_status or 200

        service = EnvelopeService(replay_fetch)

    library = Path(IMAGE_LIBRARY_PATH)
    for image in images:
        task_context.check_cancelled()
        try:
            sidecar = (library / str(image.file_path)).with_suffix(".json")
            if not sidecar.exists():
                # No sidecar yet (image never scanned/enriched) — a skip,
                # not a failure; the section will appear on its first touch.
                summary["no_sidecar"] += 1
                task_context.increment_counter("no_sidecar")
                continue

            section = read_section(sidecar)
            if section.get("normalized"):
                # Freshness gate: already covered — skip to next image.
                summary["sections_skipped_existing"] += 1
                task_context.increment_counter("skipped_existing")
                continue

            image_id = int(image.civitai_image_id)
            payloads = {
                "image.get": {"id": image_id, "authed": True},
                "image.getGenerationData": {"id": image_id, "authed": True},
                "tag.getVotableTags": {
                    "id": image_id,
                    "type": "image",
                    "authed": True,
                },
            }
            post_id = (
                int(image.civitai_post_id) if image.civitai_post_id else None
            )
            if post_id:
                payloads["post.get"] = {"id": post_id, "authed": True}

            for endpoint, payload in payloads.items():
                service.upsert_envelope(
                    sidecar, image_id, endpoint, payload, post_id=post_id
                )
                summary["endpoints_upserted"] += 1

            publish_sidecar_change(SessionLocal, int(image.id))
            summary["sections_created"] += 1
            # TaskContext.mark_item requires a status; omitting it raised
            # TypeError here, which the handler below miscounted as a failure.
            task_context.mark_item(
                image.file_name or str(image.id), "completed"
            )
        except Exception as exc:  # noqa: BLE001 — per-image fail-open
            logger.warning(
                "envelope backfill failed for %s: %s", image.file_path, exc
            )
            summary["failures"] += 1
            task_context.increment_counter("failures")
        finally:
            summary["processed"] += 1
            task_context.advance()
            # Publish running totals: a cancelled runner raises out before
            # returning `summary`, so the record would otherwise carry none.
            task_context.set_metadata("summary", dict(summary))
            # And the high-water mark, so `resume` continues from here rather
            # than restarting at the first image.
            task_context.set_metadata("last_image_id", int(image.id))
        task_context.heartbeat()

    if task_context.cancel_requested:
        task_context.cancel(summary, "Cancelled")
    return summary
