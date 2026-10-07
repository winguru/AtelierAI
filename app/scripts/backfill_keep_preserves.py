# ── Memory ───────────────────────────────────────────────────────────────────
# 📄 docs: app/docs/memories/civitai-integration.md
# ──────────────────────────────────────────────────────────────────────────────
"""Backfill preserved media for keep-rated search images with no local bytes.

Motivation (2026-10-07): CivitAI removes entire portfolios on moderation/
blacklist events and deleted assets are NEVER recoverable from their CDN
(observed: keep-rated 144066438/439 gone within 9 days of publishing — only
archived metadata survived; a preservation-gap bug left ~9k keep-rated
images with zero local bytes).

Usage (from app/, venv active):
    PYTHONPATH=app/src:app/backend python scripts/backfill_keep_preserves.py \
        [--limit N] [--dry-run] [--retry-failed]

- Newest keeps first (highest loss risk: recent uploads vanish fastest).
- Skips images already preserved; records failures to a state file so
  re-runs don't hammer permanently-deleted assets (--retry-failed to
  override; 404s land there automatically).
- Paced by the shared CivitAI HTTP client queue (CDN pacing applies).
"""

from __future__ import annotations

import argparse
import json
import sqlite3
import sys
import time
from pathlib import Path

sys.path.insert(0, str(Path(__file__).resolve().parent.parent / "src"))
sys.path.insert(0, str(Path(__file__).resolve().parent.parent / "backend"))

from services.civitai_search_media import (
    get_preserved_search_media,
    preserve_search_media,
)

STATE_FILE = Path("image_resources/backfill_keep_preserves_state.json")


def _load_state() -> dict:
    try:
        return json.loads(STATE_FILE.read_text())
    except (OSError, json.JSONDecodeError):
        return {"failed": {}}


def _save_state(state: dict) -> None:
    STATE_FILE.parent.mkdir(parents=True, exist_ok=True)
    tmp = STATE_FILE.with_suffix(".tmp")
    tmp.write_text(json.dumps(state, indent=1))
    tmp.replace(STATE_FILE)


def main() -> None:
    parser = argparse.ArgumentParser()
    parser.add_argument("--limit", type=int, default=None, help="Max images this run")
    parser.add_argument("--dry-run", action="store_true")
    parser.add_argument("--retry-failed", action="store_true")
    args = parser.parse_args()

    db_path = Path(__file__).resolve().parent.parent / "image_db.sqlite"
    con = sqlite3.connect(db_path)
    con.row_factory = sqlite3.Row

    rows = con.execute(
        """
        SELECT i.civitai_image_id, i.uuid, i.file_name, i.image_url, l.created_at
        FROM civitai_search_images i
        JOIN civitai_search_image_links l ON l.image_id = i.id
        WHERE l.rating = 'keep'
          AND i.uuid IS NOT NULL
          AND i.preserved_media_path IS NULL
          AND l.id IN (SELECT MAX(id) FROM civitai_search_image_links GROUP BY image_id)
        ORDER BY l.created_at DESC
        """
    ).fetchall()
    print(f"keep-rated, unpreserved, with uuid: {len(rows)}")

    state = _load_state()
    failed = state.get("failed", {})
    skipped_failed = 0
    processed = 0
    preserved = 0
    failures = 0

    for row in rows:
        if args.limit is not None and processed >= args.limit:
            break
        cid = row["civitai_image_id"]
        key = str(cid)
        if not args.retry_failed and key in failed:
            skipped_failed += 1
            continue
        processed += 1

        if args.dry_run:
            print(f"[dry-run] would preserve #{cid} ({row['file_name'] or ''})")
            continue

        # Skip when already on disk (row column can lag behind the cache).
        if get_preserved_search_media(cid) is not None:
            preserved += 1
            continue

        metadata = {
            "uuid": row["uuid"],
            "name": row["file_name"],
            "file_name": row["file_name"],
            "image_url": row["image_url"],
        }
        try:
            record = preserve_search_media(cid, metadata)
            if record is not None:
                preserved += 1
                print(f"  ✓ #{cid} ({record.size} bytes, {record.mime_type})")
            else:
                failures += 1
                failed[key] = {"at": time.time(), "reason": "no result"}
        except Exception as exc:  # noqa: BLE001 — record and continue
            failures += 1
            reason = f"{type(exc).__name__}: {str(exc)[:160]}"
            failed[key] = {"at": time.time(), "reason": reason}
            print(f"  ✗ #{cid}: {reason}")

        # Periodic state save
        if processed % 50 == 0:
            _save_state({"failed": failed})
            print(f"  … {processed} processed, {preserved} preserved, {failures} failed")

    _save_state({"failed": failed})
    print(
        f"\nDone: processed={processed} preserved={preserved} "
        f"failed={failures} skipped_previously_failed={skipped_failed}"
    )
    print(f"Failure state: {STATE_FILE} ({len(failed)} entries)")


if __name__ == "__main__":
    main()
