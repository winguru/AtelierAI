#!/usr/bin/env python3
"""Backfill promoted metadata columns and tag observations for all images.

This script is idempotent and can be run multiple times safely.  It serves
two purposes:

1. **Existing instance** — populate new ImageModel columns
   (``generation_software``, ``civitai_nsfw_level``, A1111/ComfyUI/prompt
   flags) and create ``image_concept_observations`` for every tag across all
   four sources (CivitAI, Danbooru, prompt, user).

2. **Fresh instance migration** — given only image files + sidecar JSON files,
   rebuild the tag observations and metadata columns from scratch.

Data is read **sidecar-first**: the ``.json`` sidecar file is the primary
source; DB columns (``json_metadata``, ``exif_data``) are used as fallback
when no sidecar exists.

Usage
-----
    cd app/
    python scripts/backfill_image_columns.py --dry-run     # preview
    python scripts/backfill_image_columns.py                # run for real
    python scripts/backfill_image_columns.py --batch 500    # custom batch size
    python scripts/backfill_image_columns.py --nsfw-only --dry-run  # preview ratings only
"""

from __future__ import annotations

import argparse
import json
import sys
import time
from dataclasses import dataclass
from datetime import datetime, timezone
from pathlib import Path
from typing import Any, Optional

from path_setup import PROJECT_ROOT  # noqa: F401  (side effect: adds repo paths)

from sqlalchemy import and_, func, or_
from sqlalchemy.orm import Session

from config import IMAGE_LIBRARY_PATH
from database import SessionLocal, engine
from models import (
    AuthorityTerm,
    ImageConceptObservation,
    ImageModel,
    ObservationCertainty,
    ObservationSource,
)

# Import services using paths that match how backend/ modules import each other.
# path_setup adds app/backend/ to sys.path so flat imports work.
from services.gallery_tag_service import GalleryTagService
from services.metadata_extraction import (
    compute_promoted_columns,
    extract_civitai_nsfw_level,
)
from main import _compute_blurhash_4x4
from services.taxonomy_service import TaxonomyService

from sqlalchemy import text
from database import Base


def _ensure_schema() -> None:
    """Ensure new columns and tables exist before querying.

    This mirrors the startup migrations in main.py so the script can run
    independently of the web server.
    """
    # Create any missing tables (e.g. image_concept_observations)
    Base.metadata.create_all(bind=engine, checkfirst=True)

    with engine.begin() as connection:
        existing = {
            row[1]
            for row in connection.execute(text("PRAGMA table_info(images)")).fetchall()
        }

        new_columns = {
            "generation_software": "ALTER TABLE images ADD COLUMN generation_software VARCHAR",
            "civitai_nsfw_level": "ALTER TABLE images ADD COLUMN civitai_nsfw_level INTEGER",
            "has_a1111_metadata": "ALTER TABLE images ADD COLUMN has_a1111_metadata BOOLEAN NOT NULL DEFAULT 0",
            "a1111_hires": "ALTER TABLE images ADD COLUMN a1111_hires BOOLEAN NOT NULL DEFAULT 0",
            "a1111_regional_prompter": "ALTER TABLE images ADD COLUMN a1111_regional_prompter BOOLEAN NOT NULL DEFAULT 0",
            "a1111_adetailer": "ALTER TABLE images ADD COLUMN a1111_adetailer BOOLEAN NOT NULL DEFAULT 0",
            "has_comfyui_metadata": "ALTER TABLE images ADD COLUMN has_comfyui_metadata BOOLEAN NOT NULL DEFAULT 0",
            "has_generation_prompt": "ALTER TABLE images ADD COLUMN has_generation_prompt BOOLEAN NOT NULL DEFAULT 0",
        }

        added = []
        for col_name, ddl in new_columns.items():
            if col_name not in existing:
                connection.execute(text(ddl))
                added.append(col_name)

        if added:
            print(f"  Added missing columns: {', '.join(added)}")

        # Ensure unique constraint index on observations
        existing_indexes = {
            row[1]
            for row in connection.execute(
                text("PRAGMA index_list(image_concept_observations)")
            ).fetchall()
        }
        idx_name = "uq_obs_image_concept_authority"
        if idx_name not in existing_indexes:
            connection.execute(
                text(
                    f"CREATE UNIQUE INDEX IF NOT EXISTS {idx_name} "
                    "ON image_concept_observations (image_id, concept_id, authority_id)"
                )
            )
            print(f"  Created index: {idx_name}")


# ---------------------------------------------------------------------------


# ---------------------------------------------------------------------------
# Statistics
# ---------------------------------------------------------------------------

@dataclass
class BackfillStats:
    images_scanned: int = 0
    columns_updated: int = 0
    observations_created: int = 0
    observations_skipped: int = 0
    concepts_created: int = 0
    authority_terms_created: int = 0
    authority_terms_reused: int = 0
    blurhash_videos_skipped: int = 0
    errors: int = 0
    elapsed_seconds: float = 0.0

    def summary(self) -> str:
        lines = [
            f"  Images scanned:        {self.images_scanned}",
            f"  Column values updated: {self.columns_updated}",
            f"  Observations created:  {self.observations_created}",
            f"  Observations skipped:  {self.observations_skipped}",
            f"  Concepts created:      {self.concepts_created}",
            f"  Authority terms new:   {self.authority_terms_created}",
            f"  Authority terms reused:{self.authority_terms_reused}",
            f"  Videos skipped:        {self.blurhash_videos_skipped}",
            f"  Errors:                {self.errors}",
            f"  Elapsed:               {self.elapsed_seconds:.1f}s",
        ]
        return "\n".join(lines)


# ---------------------------------------------------------------------------
# Payload helpers
# ---------------------------------------------------------------------------

def _load_sidecar(image_library_path: str, file_path: str) -> dict[str, Any]:
    """Read sidecar JSON for an image.  Returns {} on any failure."""
    sidecar = (Path(image_library_path) / str(file_path)).with_suffix(".json")
    if not sidecar.exists():
        return {}
    try:
        with open(sidecar, "r", encoding="utf-8") as f:
            data = json.load(f)
        return data if isinstance(data, dict) else {}
    except (OSError, json.JSONDecodeError):
        return {}


def _merge_payload(image: ImageModel, sidecar: dict[str, Any]) -> dict[str, Any]:
    """Build a merged payload, sidecar-first then DB fallback."""
    db_json = image.json_metadata if isinstance(image.json_metadata, dict) else {}
    db_exif = image.exif_data if isinstance(image.exif_data, dict) else {}

    # Sidecar is primary; DB columns fill gaps.
    payload: dict[str, Any] = {**db_json, **sidecar}

    # Ensure exif_data is present (sidecar may have its own).
    sidecar_exif = sidecar.get("exif_data")
    if isinstance(sidecar_exif, dict):
        payload["exif_data"] = {**db_exif, **sidecar_exif}
    elif db_exif:
        payload.setdefault("exif_data", db_exif)

    # Ensure civitai_data is present
    if "civitai_data" not in payload and "civitai" in payload:
        payload["civitai_data"] = payload["civitai"]

    # Ensure user_tags from DB
    if image.user_tags and not payload.get("user_tags"):
        payload["user_tags"] = image.user_tags

    return payload


# ---------------------------------------------------------------------------
# Tag observation helpers
# ---------------------------------------------------------------------------

class _TermCache:
    """In-memory cache for authority IDs and authority terms."""

    def __init__(self) -> None:
        self._authorities: dict[str, int] = {}
        self._terms: dict[tuple[int, str], tuple[int, Optional[int]]] = {}

    def get_authority_id(self, db: Session, tax: TaxonomyService, name: str) -> int:
        key = name.lower().strip()
        if key not in self._authorities:
            authority = tax.get_or_create_authority(db, key)
            self._authorities[key] = authority.id
        return self._authorities[key]

    def get_or_create_term(
        self,
        db: Session,
        tax: TaxonomyService,
        *,
        authority_id: int,
        tag_name: str,
        stats: BackfillStats,
    ) -> tuple[int, Optional[int]]:
        """Return (authority_term_id, concept_id) for a tag name + authority.

        Creates an unlinked AuthorityTerm when needed; never creates concepts.
        """
        normalized = tax.normalize_text(tag_name)
        if not normalized:
            raise ValueError(f"Empty tag name after normalization: {tag_name!r}")

        cache_key = (authority_id, normalized)
        if cache_key in self._terms:
            stats.authority_terms_reused += 1
            return self._terms[cache_key]

        # Check DB for existing term
        existing = (
            db.query(AuthorityTerm)
            .filter(
                AuthorityTerm.authority_id == authority_id,
                AuthorityTerm.normalized_external_name == normalized,
            )
            .first()
        )

        if existing is not None:
            self._terms[cache_key] = (existing.id, existing.concept_id)
            stats.authority_terms_reused += 1
            return self._terms[cache_key]

        now = datetime.now(timezone.utc)
        term = AuthorityTerm(
            authority_id=authority_id,
            external_name=tag_name.strip(),
            normalized_external_name=normalized,
            concept_id=None,
            created_at=now,
            updated_at=now,
            last_seen_at=now,
        )
        db.add(term)
        db.flush()
        self._terms[cache_key] = (term.id, None)
        stats.authority_terms_created += 1
        return self._terms[cache_key]


def _create_observations(
    db: Session,
    image_id: int,
    tags_by_source: dict[str, set[str]],
    term_cache: _TermCache,
    tax: TaxonomyService,
    stats: BackfillStats,
    dry_run: bool,
) -> None:
    """Create image_concept_observations for all tags across sources."""
    now = datetime.now(timezone.utc)
    seen_terms: set[int] = set()
    seen_concepts: set[tuple[int, int]] = set()

    for source, tag_names in tags_by_source.items():
        if not tag_names:
            continue

        authority_id = term_cache.get_authority_id(db, tax, source)

        for tag_name in tag_names:
            try:
                term_id, concept_id = term_cache.get_or_create_term(
                    db, tax,
                    authority_id=authority_id,
                    tag_name=tag_name,
                    stats=stats,
                )
            except ValueError:
                continue

            concept_key = (concept_id, authority_id) if concept_id is not None else None
            if term_id in seen_terms or (concept_key is not None and concept_key in seen_concepts):
                stats.observations_skipped += 1
                continue

            conditions = [ImageConceptObservation.authority_term_id == term_id]
            if concept_id is not None:
                conditions.append(and_(
                    ImageConceptObservation.concept_id == concept_id,
                    ImageConceptObservation.authority_id == authority_id,
                ))
            existing = (
                db.query(ImageConceptObservation.id)
                .filter(
                    ImageConceptObservation.image_id == image_id,
                    or_(*conditions),
                )
                .first()
            )
            if existing is not None:
                stats.observations_skipped += 1
                seen_terms.add(term_id)
                if concept_key is not None:
                    seen_concepts.add(concept_key)
                continue

            if not dry_run:
                db.add(ImageConceptObservation(
                    image_id=image_id,
                    concept_id=concept_id,
                    authority_id=authority_id,
                    authority_term_id=term_id,
                    source_type=ObservationSource.IMPORT,
                    certainty_label=ObservationCertainty.LIKELY,
                    is_present=True,
                    is_curated=False,
                    created_at=now,
                    updated_at=now,
                ))
            seen_terms.add(term_id)
            if concept_key is not None:
                seen_concepts.add(concept_key)
            stats.observations_created += 1


# ---------------------------------------------------------------------------
# Main backfill logic
# ---------------------------------------------------------------------------

def backfill_image(
    db: Session,
    image: ImageModel,
    *,
    image_library_path: str,
    gallery_tag_svc: GalleryTagService,
    tax: TaxonomyService,
    term_cache: _TermCache,
    stats: BackfillStats,
    dry_run: bool,
    nsfw_only: bool = False,
    blurhash_only: bool = False,
) -> None:
    """Backfill one image: update columns + create tag observations."""
    stats.images_scanned += 1

    if blurhash_only:
        _backfill_blurhash(
            db,
            image,
            image_library_path=image_library_path,
            stats=stats,
            dry_run=dry_run,
        )
        return

    sidecar = _load_sidecar(image_library_path, image.file_path)
    payload = _merge_payload(image, sidecar)
    if nsfw_only:
        level = extract_civitai_nsfw_level(payload)
        if image.civitai_nsfw_level is None and level is not None:
            if not dry_run:
                db.query(ImageModel).filter(ImageModel.id == image.id).update(
                    {"civitai_nsfw_level": level}, synchronize_session="fetch"
                )
            stats.columns_updated += 1
        return
    exif = payload.get("exif_data") or {}
    if not isinstance(exif, dict):
        exif = {}

    # ---- Phase A: Promoted columns ----
    promoted = compute_promoted_columns(payload, exif=exif)
    updates: dict[str, Any] = {}

    for col_name, new_value in promoted.items():
        current = getattr(image, col_name, None)
        # Only update if the new value is truthy and the current is empty/default
        if isinstance(new_value, bool):
            if new_value and not current:
                updates[col_name] = new_value
        elif new_value is not None and not current:
            updates[col_name] = new_value

    if updates and not dry_run:
        db.query(ImageModel).filter(ImageModel.id == image.id).update(
            updates, synchronize_session="fetch"
        )
    stats.columns_updated += len(updates)

    # ---- Phase B: Tag observations ----
    tags_by_source = gallery_tag_svc.extract_image_scope_tag_names(
        payload, normalize_taxonomy_text=tax.normalize_text
    )
    _create_observations(
        db, image.id, tags_by_source, term_cache, tax, stats, dry_run
    )


# ---------------------------------------------------------------------------
# Blurhash backfill
# ---------------------------------------------------------------------------


def _backfill_blurhash(
    db: Session,
    image: ImageModel,
    *,
    image_library_path: str,
    stats: BackfillStats,
    dry_run: bool,
) -> None:
    """Promote a stored 4x4 hash to the column, or compute one from disk.

    Rows predating the 4x4 pipeline carry a 28-char 4x3 column value while the
    better 4x4 sits unused in ``json_metadata.blurhash`` — the display
    pipeline now prefers the 4x4 via ``ImageData._resolve_display_blurhash``,
    so this only aligns the column for legacy readers. Rows with no hash at
    all (e.g. CivitAI duplicate-asset imports) get one computed from the
    library file.
    """
    import json

    # json_metadata arrives as a parsed dict via the ORM (JSON column); be
    # tolerant of a raw JSON string for direct-sqlite users.
    payload = image.json_metadata
    if isinstance(payload, str):
        try:
            payload = json.loads(payload)
        except (TypeError, ValueError):
            payload = {}
    if not isinstance(payload, dict):
        payload = {}
    block = payload.get("blurhash") if isinstance(payload, dict) else None
    stored_4x4 = str(block.get("4x4") or "").strip() if isinstance(block, dict) else ""

    if stored_4x4 and image.blurhash != stored_4x4:
        if not dry_run:
            db.execute(
                ImageModel.__table__.update()
                .where(ImageModel.id == image.id)
                .values(blurhash=stored_4x4)
            )
        stats.columns_updated += 1
        return

    if image.blurhash:
        return  # already has a (4x4 or up-to-date 4x3) value

    # Nothing stored anywhere: compute from the library file.
    path = Path(image_library_path) / str(image.file_path)
    # Route by extension OR mimetype: the CivitAI pipeline stores some videos
    # with .jpg extensions (its mime declaration is wrong too — the stored
    # mimetype column is what tells the truth here).
    mimetype = (getattr(image, "mimetype", "") or "").lower()
    looks_like_video = (path.suffix.lower().lstrip(".") in _VIDEO_EXTENSIONS) or mimetype.startswith("video/")
    if looks_like_video:
        _backfill_video_poster_hash(
            db, image, payload=payload, stats=stats, dry_run=dry_run
        )
        return

    if not path.exists():
        stats.errors += 1
        return
    try:
        computed = _compute_blurhash_4x4(path)
    except Exception as exc:  # noqa: BLE001 — per-row isolation
        # Unexpected for stills: a decode failure is a genuine error.
        stats.errors += 1
        print(f"  ERROR blurhash compute for image {image.id}: {exc}")
        return
    if not dry_run:
        new_payload = dict(payload) if isinstance(payload, dict) else {}
        new_payload["blurhash"] = {"4x4": computed}
        db.execute(
            ImageModel.__table__.update()
            .where(ImageModel.id == image.id)
            .values(
                blurhash=computed,
                json_metadata=new_payload,  # ORM JSON column takes a dict
            )
        )
    stats.columns_updated += 1


_VIDEO_EXTENSIONS = {"mp4", "webm", "mov", "mkv", "m4v", "avi"}


def _backfill_video_poster_hash(
    db: Session,
    image: ImageModel,
    *,
    payload: dict,
    stats: BackfillStats,
    dry_run: bool,
) -> None:
    """Hash a video's poster frame from preserved CDN bytes, fail-open.

    PIL cannot open video containers, so the poster comes from ffmpeg over
    the preserved search-media cache (the same mechanism the Search Lab uses
    for its video_poster_hash column). Rows without preserved bytes keep
    NULL and the frontend falls back to CivitAI's real hash when it has one.
    """
    civitai_id = getattr(image, "civitai_image_id", None)
    if not civitai_id:
        stats.blurhash_videos_skipped += 1
        return
    try:
        from services.video_poster_hash import compute_video_poster_blurhash

        computed = compute_video_poster_blurhash(civitai_id)
    except Exception as exc:  # noqa: BLE001 — per-row isolation
        computed = None
        print(f"  ERROR poster hash for image {image.id}: {exc}")
    if not computed:
        stats.blurhash_videos_skipped += 1
        return
    if not dry_run:
        new_payload = dict(payload) if isinstance(payload, dict) else {}
        new_payload["blurhash"] = {"4x4": computed}
        db.execute(
            ImageModel.__table__.update()
            .where(ImageModel.id == image.id)
            .values(
                blurhash=computed,
                json_metadata=new_payload,  # ORM JSON column takes a dict
            )
        )
    stats.columns_updated += 1


def _merge_4x4_into_json(existing_json, computed: str):
    """Return json_metadata with blurhash.4x4 set, preserving other keys.

    Accepts either a parsed dict (ORM JSON column) or a raw JSON string, and
    returns the same type it was given.
    """
    import json

    was_string = isinstance(existing_json, str)
    try:
        payload = json.loads(existing_json) if was_string else existing_json
    except (TypeError, ValueError):
        payload = {}
    if not isinstance(payload, dict):
        payload = {}
    payload = dict(payload)
    payload["blurhash"] = {"4x4": computed}
    return json.dumps(payload) if was_string else payload


def run_backfill(*, batch_size: int = 200, dry_run: bool = False, nsfw_only: bool = False, blurhash_only: bool = False) -> BackfillStats:
    """Run the full backfill across all active images."""
    stats = BackfillStats()
    tax = TaxonomyService()
    gallery_tag_svc = GalleryTagService()
    term_cache = _TermCache()
    image_library_path = IMAGE_LIBRARY_PATH

    t0 = time.time()
    mode_label = "DRY RUN" if dry_run else "LIVE"
    print(f"\n{'=' * 60}")
    scope = (
        "blurhash alignment"
        if blurhash_only
        else ("CivitAI NSFW levels" if nsfw_only else "image columns + tag observations")
    )
    print(f"  Backfill {scope} ({mode_label})")
    print(f"  Image library: {image_library_path}")
    print(f"  Batch size:    {batch_size}")
    print(f"{'=' * 60}\n")

    with SessionLocal() as db:
        # Ensure columns/tables exist before querying
        if not (nsfw_only or blurhash_only):
            _ensure_schema()

        filters = [ImageModel.image_status == "active"]
        if nsfw_only:
            filters.append(ImageModel.civitai_nsfw_level.is_(None))
        total = db.query(func.count(ImageModel.id)).filter(*filters).scalar() or 0
        print(f"Total candidate images: {total}")

        last_id = 0
        processed = 0
        while True:
            images = (db.query(ImageModel)
                      .filter(*filters, ImageModel.id > last_id)
                      .order_by(ImageModel.id)
                      .limit(batch_size)
                      .all())
            if not images:
                break
            last_id = images[-1].id

            for image in images:
                image_id, image_name = image.id, image.file_name
                before_image = vars(stats).copy()
                try:
                    connection = db.connection()
                    if connection.dialect.name == "sqlite" and not connection.connection.driver_connection.in_transaction:
                        connection.exec_driver_sql("BEGIN")
                    with db.begin_nested() as savepoint:
                        backfill_image(
                            db, image,
                            image_library_path=image_library_path,
                            gallery_tag_svc=gallery_tag_svc,
                            tax=tax,
                            term_cache=term_cache,
                            stats=stats,
                            dry_run=dry_run,
                            nsfw_only=nsfw_only,
                            blurhash_only=blurhash_only,
                        )
                        db.flush()
                        if dry_run:
                            savepoint.rollback()
                    if dry_run:
                        term_cache = _TermCache()
                except Exception as exc:
                    vars(stats).update(before_image)
                    stats.images_scanned += 1
                    stats.errors += 1
                    term_cache = _TermCache()
                    print(f"  ERROR image {image_id} ({image_name}): {exc}")

            if not dry_run:
                db.commit()

            processed += len(images)
            pct = min(100, int(processed / total * 100)) if total else 100
            print(
                f"  Progress: {processed}/{total} ({pct}%) "
                f"| obs: {stats.observations_created} | cols: {stats.columns_updated}"
            )

        if not dry_run:
            db.commit()

    stats.elapsed_seconds = time.time() - t0
    print(f"\n{'=' * 60}")
    print(f"  Backfill complete ({mode_label})")
    print(stats.summary())
    print(f"{'=' * 60}\n")
    return stats


# ---------------------------------------------------------------------------
# CLI
# ---------------------------------------------------------------------------

def main() -> None:
    parser = argparse.ArgumentParser(
        description="Backfill promoted metadata columns and tag observations."
    )
    parser.add_argument(
        "--dry-run",
        action="store_true",
        help="Preview changes without writing to the database.",
    )
    parser.add_argument(
        "--batch",
        type=int,
        default=200,
        help="Number of images per batch commit (default: 200).",
    )
    parser.add_argument(
        "--nsfw-only",
        action="store_true",
        help="Backfill only missing CivitAI NSFW levels; do not process tags or other metadata.",
    )
    parser.add_argument(
        "--blurhash-only",
        action="store_true",
        help=(
            "Align blurhash columns only: promote stored 4x4 hashes to the "
            "legacy column and compute hashes for rows that have none. No "
            "tags or other metadata are touched."
        ),
    )
    args = parser.parse_args()

    stats = run_backfill(
        batch_size=args.batch,
        dry_run=args.dry_run,
        nsfw_only=args.nsfw_only,
        blurhash_only=args.blurhash_only,
    )
    if stats.errors:
        sys.exit(1)


if __name__ == "__main__":
    main()
