# ── Memory ───────────────────────────────────────────────────────────────────
# 📄 docs: app/docs/memories/civitai-integration.md
# ──────────────────────────────────────────────────────────────────────────────
"""Stage harvested CivitAI feed captures into the search-lab review tables.

Reads harvested ``image.getInfinite`` responses from the CivitAI response
archive (written by the browser-bridge harvester), decodes them with the
existing flat-array deserializer, and upserts:

- ``CivitaiSearchImage`` rows (metadata for thumbnails/details), and
- standalone ``CivitaiSearchImageLink`` rows (``search_id=NULL``,
  ``rating=NULL``) marking each browsed image as *unrated*.

Unrated images then flow through the existing search-lab review machinery:
the ``/rated?rating=unrated`` view, keep/skip/discard rating, hide-filter
presets, and the import batch endpoint. Zero requests to CivitAI.

Idempotent: re-staging the same capture is a no-op (upsert by
``civitai_image_id``; links created only when missing). A small state file
records which archive files were already staged so ticks don't re-decode
old captures.
"""

from __future__ import annotations

import json
import threading
from pathlib import Path
from typing import Any

from models import CivitaiSearchImage, CivitaiSearchImageLink
from sqlalchemy import text
from sqlalchemy.orm import Session

_STAGE_LOCK = threading.Lock()

# Commit the staging batch every N files (see stage_harvested_feeds): bounds
# each SQLite write-lock hold so concurrent /rate writes interleave between
# chunks instead of waiting out the 30s busy timeout.
_COMMIT_CHUNK = 25


def _resolve_tag_names(db: Session, tag_ids: list[int]) -> list[str]:
    """Resolve civitai tag ids to names via concept_aliases (local, no network).

    Browse feeds send numeric ``tagIds`` with ``tags: -1`` (CivitAI's null
    encoding). The concept-alias table already maps thousands of civitai tag
    ids to names from past taxonomy imports; unmatched ids are skipped
    silently — names appear later when taxonomy knowledge grows.
    """
    names: list[str] = []
    for tid in tag_ids:
        if not isinstance(tid, int) or tid < 0:
            continue
        row = (
            db.execute(
                text(
                    "SELECT alias FROM concept_aliases WHERE external_tag_id = :tid LIMIT 1"
                ),
                {"tid": tid},
            )
            .fetchone()
        )
        if row and row[0]:
            names.append(row[0])
    return names


def _stager_state_path() -> Path:
    from atelierai.civitai.response_archive import CivitaiResponseArchive

    root = CivitaiResponseArchive().root
    return root / ".." / "browsed_staging_state.json"


def _norm(path: Path | str) -> str:
    """Canonical staging key for an archive file (absolute, resolved).

    Early state files stored absolute /workspace/... paths while the scan
    produced relative ones (cwd-dependent) — the mismatch made every pass
    re-decode all files. Normalizing both sides keeps the state file stable
    regardless of process cwd.
    """
    return str(Path(path).resolve())


def _load_staged_paths() -> set[str]:
    path = _stager_state_path()
    try:
        data = json.loads(path.read_text(encoding="utf-8"))
        return {_norm(p) for p in data.get("staged_files", [])}
    except (OSError, json.JSONDecodeError):
        return set()


def _save_staged_paths(paths: set[str]) -> None:
    path = _stager_state_path()
    path.parent.mkdir(parents=True, exist_ok=True)
    path.write_text(
        json.dumps({"staged_files": sorted(paths)}), encoding="utf-8"
    )


def _decode_feed_items(response: Any) -> list[dict[str, Any]]:
    """Decode an image.getInfinite tRPC response into feed item dicts.

    Uses the existing CivitaiAPI flat-array deserializer; returns [] when
    the response isn't decodable (defensive — capture format may drift).
    """
    from atelierai.civitai.civitai_api import CivitaiAPI

    try:
        # Static pure function — no instance state needed. (A previous version
        # called CivitaiAPI.__new__ directly, which registers the singleton
        # WITHOUT running __init__ and poisoned get_instance() for the whole
        # process — see the self-heal note in CivitaiAPI.get_instance.)
        parsed = CivitaiAPI._deserialize_trpc_flat_array(response)
    except Exception:  # noqa: BLE001 — malformed capture, skip it
        return []
    if not isinstance(parsed, dict):
        return []
    items = parsed.get("items")
    return [i for i in items if isinstance(i, dict)] if isinstance(items, list) else []


def _decode_posts_feed_items(response: Any) -> list[dict[str, Any]]:
    """Decode an image.getImagesAsPostsInfinite response into IMAGE dicts.

    The posts feed (video galleries, user /videos tabs, post-style feeds)
    returns POST items that each nest an ``images`` list. The upsert works
    on IMAGE-level rows, so flatten: each nested image inherits its post's
    postId/user for staging (the nested image already carries id/hash/
    height/name). Post-level fields the image rows use (post_id, artist)
    are copied down when the nested item lacks them.
    """
    posts = _decode_feed_items(response)
    images: list[dict[str, Any]] = []
    for post in posts:
        nested = post.get("images")
        if not isinstance(nested, list):
            continue
        post_user = post.get("user")
        for img in nested:
            if not isinstance(img, dict):
                continue
            if not isinstance(img.get("id"), int):
                continue
            staged = dict(img)
            # Inherit post-level context when the nested item lacks it.
            staged.setdefault("postId", post.get("postId") or post.get("id"))
            if not staged.get("user") and isinstance(post_user, dict):
                staged["user"] = post_user
            images.append(staged)
    return images


def _ensure_unrated_link(db: Session, img: CivitaiSearchImage) -> bool:
    """Create the standalone unrated marker link for one image if missing.

    Returns True when a link was created. Only creates when the image has
    no link at all — if it already has one (from search or a previous
    rating) the rating semantics win.
    """
    existing_link = (
        db.query(CivitaiSearchImageLink)
        .filter(CivitaiSearchImageLink.image_id == img.id)
        .first()
    )
    if existing_link is not None:
        return False
    db.add(
        CivitaiSearchImageLink(
            image_id=img.id,
            search_id=None,
            rating=None,
            is_excluded=False,
        )
    )
    return True


def _upsert_browsed_image(db: Session, item: dict[str, Any]) -> CivitaiSearchImage | None:
    """Insert or update a CivitaiSearchImage row from a feed item.

    Mirrors the search-lab rate endpoint's upsert, but only fills fields the
    feed carries — existing values (e.g. tags from a later rating action)
    are preserved.
    """
    civitai_image_id = item.get("id")
    if not isinstance(civitai_image_id, int):
        return None

    img = (
        db.query(CivitaiSearchImage)
        .filter(CivitaiSearchImage.civitai_image_id == civitai_image_id)
        .first()
    )
    if img is None:
        img = CivitaiSearchImage(civitai_image_id=civitai_image_id)
        db.add(img)
        db.flush()

    # Fill-if-absent fields (never clobber richer data from other sources).
    if img.post_id is None:
        img.post_id = item.get("postId")
    if img.uuid is None or not img.uuid:
        img.uuid = item.get("url")  # feed 'url' is the bare uuid/url-hash
    if img.blurhash is None or not img.blurhash:
        staged_hash = item.get("hash")
        # CivitAI serves a CONSTANT placeholder hash for every video —
        # storing it would make the "Identical" dedupe hide every video
        # after the first. Leave video rows unhashed; the poster-frame
        # hash service fills a real one when bytes are preserved.
        from services.video_poster_hash import (
            is_video_placeholder_hash,
        )

        if staged_hash and not is_video_placeholder_hash(staged_hash):
            img.blurhash = staged_hash
    if img.file_name is None or not img.file_name:
        img.file_name = item.get("name")
    # Artist identity lives in a nested user object in browse feeds
    # (item["user"]["username"]); some captures also carry a legacy
    # top-level username.
    user_obj = item.get("user")
    if img.artist_id is None or not img.artist_id:
        img.artist_id = user_obj.get("id") if isinstance(user_obj, dict) else None
    if img.artist_name is None or not img.artist_name:
        img.artist_name = (
            user_obj.get("username")
            if isinstance(user_obj, dict)
            else item.get("username")
        )
    stats = item.get("stats")
    if isinstance(stats, dict):
        if img.reactions is None:
            img.reactions = item.get("reactionCount")
        if img.likes is None:
            img.likes = stats.get("likeCountAllTime")
    # Tags: browse feeds carry tagIds (numbers), tags resolves to -1/null.
    # Resolve via local concept-aliases; store as plain name strings (the
    # same shape the search-lab rate flow stores).
    if not img.tags:
        tag_ids = item.get("tagIds")
        if isinstance(tag_ids, list) and tag_ids:
            img.tags = _resolve_tag_names(db, tag_ids)
    db.flush()
    return img


def stage_harvested_feeds(
    db: Session, *, limit_files: int = 200, re_enrich: bool = False
) -> dict[str, Any]:
    """Scan the archive for unstaged harvested feed captures and stage them.

    Returns counts: files scanned/staged, images upserted, links created,
    errors. Safe to run repeatedly; errors never abort the batch.

    ``re_enrich=True`` reprocesses ALL archive files (clearing the staged-
    files state) so improved field mappings can fill gaps on rows staged by
    an older version — the upsert is fill-if-absent, so nothing already
    populated gets clobbered.
    """
    from atelierai.civitai.response_archive import CivitaiResponseArchive

    archive = CivitaiResponseArchive()
    # Two feed surfaces, one staging pass:
    #   image.getInfinite               — image feeds (search, user images)
    #   image.getImagesAsPostsInfinite  — post feeds (videos tab, post-style
    #                                      galleries); items nest images
    feed_sources = [
        (archive.root / "latest" / "image.getInfinite", _decode_feed_items),
        (
            archive.root / "latest" / "image.getImagesAsPostsInfinite",
            _decode_posts_feed_items,
        ),
    ]
    if not any(src.is_dir() for src, _ in feed_sources):
        return {"ok": True, "files_staged": 0, "images_upserted": 0, "links_created": 0, "errors": []}

    with _STAGE_LOCK:
        staged_paths = set() if re_enrich else _load_staged_paths()
        # Stage from ALL feed captures — browser-harvested (harvested_*)
        # AND direct-lane (trpc_*) records. Both contain browsable feed
        # items; request-hash keying means identical inputs map to the
        # same archive file, and fill-if-absent upserts keep richer
        # existing data safe.
        candidates = sorted(
            {
                f
                for src, _ in feed_sources
                for f in set(src.rglob("harvested_*.json"))
                | set(src.rglob("trpc_*.json"))
            }
        )
        # NEWEST-FIRST processing: fresh browsing must stage immediately.
        # Alphabetical ordering starved new captures behind the untracked
        # backlog (old shards consumed the 200-file cap every pass — a new
        # post capture at sorted-index 354 never got its turn). Sorting by
        # mtime desc also drains the backlog from its newest end.
        untracked = [f for f in candidates if _norm(f) not in staged_paths]
        untracked.sort(key=lambda f: f.stat().st_mtime, reverse=True)
        files = untracked

        files_staged = 0
        images_upserted = 0
        links_created = 0
        images_new = 0
        images_already_reviewed = 0
        errors: list[str] = []

        # CHUNKED COMMITS: one giant transaction for a 200-file batch
        # holds SQLite's write lock for seconds (measured 5.7s / 12k
        # upserts on the 2.4GB DB). WAL readers never block, but writers
        # serialize — every concurrent /rate POST then waits the full
        # busy_timeout (30s), and the browser's ~6-connection HTTP pool
        # fills with those hanging requests (observed 2026-10-22 as the
        # /status page freezing 15-30s during rating bursts). Committing
        # every _COMMIT_CHUNK files bounds each lock hold to ~0.7s so
        # rating writes interleave between chunks. Rollback only loses
        # the current in-flight chunk, not the whole batch.
        files_since_commit = 0

        for fp in files[:limit_files]:
            # Files are pre-filtered to untracked above; skip-guard kept for
            # safety if the staged set mutated mid-scan.
            rel = _norm(fp)
            if rel in staged_paths:
                continue
            try:
                record = json.loads(fp.read_text(encoding="utf-8"))
            except (OSError, json.JSONDecodeError) as exc:
                errors.append(f"{fp.name}: {type(exc).__name__}")
                continue

            # Posts-feed captures nest images inside post items; image feeds
            # carry them flat. Pick the decoder by the file's parent dir.
            decoder = (
                _decode_posts_feed_items
                if "getImagesAsPostsInfinite" in str(fp.parent)
                else _decode_feed_items
            )
            items = decoder(record.get("response"))
            for item in items:
                img = _upsert_browsed_image(db, item)
                if img is None:
                    continue
                images_upserted += 1
                # Standalone unrated link (browse marker) — idempotent
                # helper; only creates when no link exists at all.
                if _ensure_unrated_link(db, img):
                    links_created += 1
                    images_new += 1
                else:
                    images_already_reviewed += 1

            staged_paths.add(rel)
            files_staged += 1
            files_since_commit += 1
            if files_since_commit >= _COMMIT_CHUNK:
                db.commit()
                files_since_commit = 0

        db.commit()
        _save_staged_paths(staged_paths)

    return {
        "ok": True,
        "files_staged": files_staged,
        "images_upserted": images_upserted,
        "links_created": links_created,
        "images_new": images_new,
        "images_already_reviewed": images_already_reviewed,
        "errors": errors,
    }


def backfill_unrated_links(db: Session, *, limit: int = 0) -> dict[str, Any]:
    """Create unrated marker links for staged images that have none.

    One-time repair for rows staged by an older stager (before unrated-link
    creation existed): those images are upserted into
    ``civitai_search_images`` but never got their standalone ``rating=NULL``
    link, so they are invisible in the ``/rated?rating=unrated`` view even
    though the capture was archived and "staged". The staged-files state
    marks their archive files as processed, so the normal pass skips them
    forever — this backfill closes the gap directly at the row level.

    ``limit=0`` processes everything (default); a positive value caps the
    number of images examined per call for chunked repair.
    """
    with _STAGE_LOCK:
        missing = (
            db.query(CivitaiSearchImage)
            .outerjoin(
                CivitaiSearchImageLink,
                CivitaiSearchImageLink.image_id == CivitaiSearchImage.id,
            )
            .filter(CivitaiSearchImageLink.id.is_(None))
        )
        total_missing = missing.count()
        rows = missing.limit(limit).all() if limit else missing.all()
        links_created = 0
        # Chunked commits (see stage_harvested_feeds): a full backfill can
        # create tens of thousands of links — one transaction would hold
        # the write lock long enough to stall /rate writes for seconds.
        since_commit = 0
        for img in rows:
            if _ensure_unrated_link(db, img):
                links_created += 1
            since_commit += 1
            if since_commit >= _COMMIT_CHUNK * 20:
                db.commit()
                since_commit = 0
        db.commit()
    return {
        "ok": True,
        "images_missing_links": total_missing,
        "links_created": links_created,
        "examined": len(rows),
    }
