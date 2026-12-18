# ── Memory ───────────────────────────────────────────────────────────────────
# 📄 docs: app/docs/plans/CIVITAI_ENVELOPE_RETENTION_DESIGN.md
# 📄 docs: app/docs/memories/civitai-cache.md
# ──────────────────────────────────────────────────────────────────────────────
"""Production wiring for the CivitAI envelope retention service (M1).

Two integration layers:

1. ``enrich_image_envelopes`` — called from the enrichment/import paths
   immediately AFTER the legacy ``civitai`` sidecar write and BEFORE the
   DB commit (see the M1 integration notes below). Upserts the four
   evidence endpoints into the image's sidecar.

2. ``envelope_backfill_job`` — a BackgroundTaskManager runner that
   backfills envelope sections for images missing them, self-paced by
   the CivitaiHttpClient token bucket (no extra throttle layer).

M1 integration notes (integration map, 2026-12-16):

- Hook point A: ``ImageCollection._enrich_from_civitai_if_needed`` —
  insert ``enrich_image_envelopes`` between the legacy sidecar write
  (``save_json_metadata(..., additional_data={"civitai": ...})``) and
  ``self.db.commit()``.
- Hook point B: ``main._ensure_civitai_metadata_for_existing_image`` —
  same insertion after its ``save_json_metadata`` call.
- Ordering rule: envelope upsert must run AFTER ``save_json_metadata``
  in the same synchronous path — ``write_section`` replaces only the
  ``civitai_data`` key atomically (temp+rename), so landing last means
  it can never be clobbered by the processor's full rewrite.
- The live fetch adapter wraps ``CivitaiAPI.get_cached_or_fetch`` which
  manages its own short-lived sessions internally (thread-safe, no
  caller session coupling) and records into the DB cache on every live
  fetch — shared sha256 semantics per design §5.
- Rate limiting: inherited from CivitaiHttpClient's global token bucket
  (CIVITAI_TARGET_TPM default 225). Never add a second throttle layer.
- Import cycles: CivitaiAPI is imported lazily inside functions only
  (established pattern; services/ must not import main at module level).
"""

from __future__ import annotations

import logging
from collections.abc import Callable
from pathlib import Path
from typing import Any

from services.civitai_envelope_service import (
    EnvelopeService,
)

logger = logging.getLogger(__name__)


# ── Live fetch adapter ──────────────────────────────────────────────────────


def build_live_fetch_fn(
    *,
    max_age: Any | None = None,
) -> Callable[[str, dict], tuple[Any, int]]:
    """Build a fetch_fn over CivitaiAPI.get_cached_or_fetch.

    Every live fetch flows through the DB cache (append-on-change) and the
    client's global token-bucket pacing. Distinguishes:

    - result present → (response, 200)
    - result None with a cached 404 row → (None, 404) → ``gone`` envelope
    - result None without tombstone evidence → (None, 0) → ``missing``

    CivitaiAPI is imported lazily (module-cycle safety; the cache-backed
    fetch manages its own sessions, so this is thread-safe).
    """
    from atelierai.civitai.civitai_api import CivitaiAPI

    api = CivitaiAPI.get_instance()

    def fetch(endpoint: str, payload: dict) -> tuple[Any, int]:
        try:
            result = api.get_cached_or_fetch(
                endpoint, payload, max_age=max_age
            )
        except Exception as exc:  # noqa: BLE001 — fail-open per design §6
            logger.debug("envelope fetch error (%s): %s", endpoint, exc)
            return None, 500
        if result is not None:
            return result, 200
        # None result: check whether the cache holds a 404 tombstone row
        # for this request — that's a 'gone', not a 'missing'.
        if _cache_has_tombstone(endpoint, payload):
            return None, 404
        return None, 0

    return fetch


def _cache_has_tombstone(endpoint: str, payload: dict) -> bool:
    """True when the DB cache's latest row for this request is a 404."""
    try:
        from database import SessionLocal
        from models import CivitaiApiCacheEntry
        from services import civitai_cache_service as cache_svc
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
            return bool(row and row.http_status == 404)
    except Exception:  # noqa: BLE001 — diagnostics only, fail-open
        return False


# ── Shared service instance ─────────────────────────────────────────────────

# Module-level singleton: single-flight locks are per (image_id, endpoint)
# and process-wide, so ONE EnvelopeService instance guards concurrent
# scan-vs-backfill overlap within this process.
_shared_service: EnvelopeService | None = None


def get_envelope_service() -> EnvelopeService:
    """Process-wide EnvelopeService with the live fetch adapter."""
    global _shared_service
    if _shared_service is None:
        _shared_service = EnvelopeService(build_live_fetch_fn())
    return _shared_service


# ── Hook-point A/B entry: enrichment-time envelope upsert ──────────────────


def enrich_image_envelopes(
    image_id: int,
    file_path: str,
    *,
    post_id: int | None = None,
    library_path: str = "image_library",
    service: EnvelopeService | None = None,
    db: Any = None,
    image_pk: int | None = None,
) -> bool:
    """Upsert the four evidence endpoints into an image's sidecar.

    Call AFTER the legacy ``civitai`` sidecar write (ordering rule in the
    module docstring). Fail-open: any error is logged and swallowed so
    enrichment/import never blocks (AGENTS.md CivitAI rule).

    ``file_path`` is the ImageModel.file_path (library-relative). Returns
    True when the section was written or verified.

    When ``db`` and ``image_pk`` (the ImageModel primary key) are given, the
    normalized ``generation_*`` rows are refreshed in the caller's session so
    the image is immediately filterable by base model / checkpoint / lora /
    prompt. The caller owns the transaction — nothing is committed here.
    """
    try:
        sidecar = Path(library_path) / str(file_path)
        sidecar = sidecar.with_suffix(".json")
        if not sidecar.exists():
            logger.debug("no sidecar for %s — skipping envelopes", file_path)
            return False

        svc = service or get_envelope_service()
        payloads = {
            "image.get": {"id": int(image_id), "authed": True},
            "image.getGenerationData": {"id": int(image_id), "authed": True},
            "tag.getVotableTags": {
                "id": int(image_id),
                "type": "image",
                "authed": True,
            },
        }
        if post_id:
            payloads["post.get"] = {"id": int(post_id), "authed": True}

        for endpoint, payload in payloads.items():
            svc.upsert_envelope(
                sidecar, int(image_id), endpoint, payload, post_id=post_id
            )

        # Keep the server-side attribute index in step with the envelope.
        # Runs in the caller's transaction (import path commits later).
        if db is not None and image_pk is not None:
            from services.generation_metadata_index import (
                sync_image_generation_rows,
            )

            sync_image_generation_rows(db, int(image_pk), sidecar, commit=False)
        return True
    except Exception as exc:  # noqa: BLE001 — fail-open (design §6)
        logger.warning(
            "envelope enrichment failed for image %s: %s", image_id, exc
        )
        return False
