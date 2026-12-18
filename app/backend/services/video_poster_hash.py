# ── Memory ───────────────────────────────────────────────────────────────────
# 📄 docs: app/docs/memories/civitai-integration.md
# ──────────────────────────────────────────────────────────────────────────────
"""Video poster-frame blurhash computation for CivitAI search images.

CivitAI's API returns a CONSTANT placeholder blurhash (``U00000fQ…``, a
solid-black frame) for every video upload. The Search Lab's "Identical"
hide-filter dedupes on that hash, so with the placeholder in place the
first video in a view hides every other video — visually distinct or not.

This module computes a real blurhash from the video's poster frame:

1. ffmpeg extracts a still (``-ss 0.5``, one frame) from the preserved
   video bytes (``image_resources/civitai_search_media/<id>/original.*``).
2. The frame is encoded as a 4x3-component blurhash.
3. The result is cached on the ``civitai_search_images.video_poster_hash``
   column; ``_build_hit_from_search_image`` prefers it over the stored
   placeholder.

Videos without preserved bytes cannot be hashed locally (extracting a CDN
poster for videos requires downloading the whole mp4 — the CDN redirects
width-tier URLs straight to the video). Those rows keep NULL and the hit
builder OMITS the hash entirely so they never dedupe against anything.
"""

from __future__ import annotations

import shutil
import subprocess
import tempfile
from pathlib import Path

from PIL import Image
from sqlalchemy import or_ as sa_or

import atelierai.config as app_config

# The exact constant CivitAI serves as the hash for every video upload.
# Solid-black frame: near-zero DC, all-zero AC components.
VIDEO_PLACEHOLDER_HASH_PREFIX = "U00000"


def is_video_placeholder_hash(value: str | None) -> bool:
    """True when *value* is CivitAI's constant video placeholder blurhash."""
    if not value:
        return False
    return value.startswith(VIDEO_PLACEHOLDER_HASH_PREFIX)


def _video_candidate_paths(image_id: int) -> list[Path]:
    """Local video byte locations for a CivitAI image id (preserved cache).

    Accepts ANY ``original.*`` file in the cache dir: the preserve pipeline
    sniffs the container and stores webm/mp4 bytes under a misleading
    ``original.jpg`` name sometimes (the CivitAI API declares image mimes
    for video assets; the sidecar mime tells the truth). ffmpeg + the
    magic-byte check sort it out — non-media files simply fail extraction.
    """
    cache_root = Path(app_config.IMAGE_RESOURCES_PATH) / "civitai_search_media"
    directory = cache_root / str(image_id)
    if not directory.is_dir():
        return []
    return sorted(
        p
        for p in directory.iterdir()
        if p.is_file() and p.name.startswith("original")
    )


def compute_video_poster_blurhash(image_id: int) -> str | None:
    """Extract a poster frame and return its blurhash, or None.

    Fail-open: missing ffmpeg, missing preserved bytes, or a decode error
    all return None (caller leaves the row unhashed — never placeholder).
    """
    candidates = _video_candidate_paths(image_id)
    if not candidates:
        return None

    ffmpeg = shutil.which("ffmpeg")
    if not ffmpeg:
        return None

    for video_path in candidates:
        with tempfile.NamedTemporaryFile(suffix=".png", delete=False) as tmp:
            frame_path = Path(tmp.name)
        try:
            result = subprocess.run(
                [
                    ffmpeg,
                    "-y",
                    "-loglevel",
                    "error",
                    "-nostdin",
                    "-ss",
                    "0.5",
                    "-i",
                    str(video_path),
                    "-frames:v",
                    "1",
                    "-vf",
                    "scale=64:-2",
                    str(frame_path),
                ],
                capture_output=True,
                timeout=30,
                check=False,
            )
            if result.returncode != 0 or not frame_path.exists():
                continue
            with Image.open(frame_path) as img:
                rgb = img.convert("RGB")
                width, height = rgb.size
                flat = list(rgb.getdata())
                rows = [flat[i * width : (i + 1) * width] for i in range(height)]
            import blurhash

            return blurhash.encode(rows, 4, 3)
        except Exception:  # noqa: BLE001 — best-effort per candidate
            continue
        finally:
            try:
                frame_path.unlink(missing_ok=True)
            except OSError:
                pass
    return None


def backfill_video_poster_hashes(batch: int = 50) -> dict[str, int]:
    """Compute + persist poster hashes for preserved videos missing one.

    Idempotent; safe to re-run. Returns {updated, skipped_no_bytes, failed}.
    """
    from database import SessionLocal
    from models import CivitaiSearchImage

    updated = 0
    no_bytes = 0
    failed = 0
    db = SessionLocal()
    try:
        rows = (
            db.query(CivitaiSearchImage)
            .filter(
                CivitaiSearchImage.video_poster_hash.is_(None),
                CivitaiSearchImage.preserved_media_path.isnot(None),
                CivitaiSearchImage.file_name.isnot(None),
                # Video rows: mp4/webm/mov/mkv file names (any case). The
                # placeholder-hash blurhash column is ALSO a video marker —
                # some staged rows have no file_name but carry it.
                sa_or(
                    CivitaiSearchImage.file_name.like("%.mp4"),
                    CivitaiSearchImage.file_name.like("%.MP4"),
                    CivitaiSearchImage.file_name.like("%.webm"),
                    CivitaiSearchImage.file_name.like("%.mov"),
                    CivitaiSearchImage.file_name.like("%.mkv"),
                    CivitaiSearchImage.blurhash.like("U00000%"),
                ),
            )
            .limit(batch)
            .all()
        )
        for row in rows:
            if not _video_candidate_paths(row.civitai_image_id):
                no_bytes += 1
                continue
            try:
                computed = compute_video_poster_blurhash(row.civitai_image_id)
                if computed:
                    row.video_poster_hash = computed
                    updated += 1
                else:
                    failed += 1
            except Exception:  # noqa: BLE001 — per-row best-effort
                failed += 1
        db.commit()
    finally:
        db.close()
    return {"updated": updated, "skipped_no_bytes": no_bytes, "failed": failed}
