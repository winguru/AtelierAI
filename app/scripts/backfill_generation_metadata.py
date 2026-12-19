# ── Memory ───────────────────────────────────────────────────────────────────
# 📄 docs: app/docs/memories/gallery-filter.md
# 📄 docs: app/docs/memories/image-api.md
# ──────────────────────────────────────────────────────────────────────────────
"""Backfill the normalized generation tables from CivitAI evidence envelopes.

The ``generation_processes`` / ``generation_stages`` / ``generation_prompts``
/ ``generation_resources`` tables are the server-side index that attribute
filters (``base_model:``, ``checkpoint:``, ``lora:``, ``prompt:``) and facet
counts query. They were defined but never populated: the older rescan path
reads the sparse sidecar ``civitai`` key, which almost no sidecar has, while
the well-populated evidence lives under ``civitai_data.normalized.generation``
(the envelope-retention layer, ~99% coverage).

This script reads that envelope block and writes, per image:

- one ``generation_processes`` row (``source_type='civitai'``, preferred)
- one ``generation_stages`` row carrying sampler / steps / seed / cfg etc.
- one ``generation_prompts`` row per non-empty prompt (positive / negative)
- one ``generation_resources`` row per checkpoint / lora / embedding / …

Sidecars are joined to ``images`` by ``file_hash`` (the sidecar file stem).

Idempotent: this index's rows for an image are replaced, without modifying
other processes. Run with ``--dry-run`` to report coverage without writing.

Usage (from repo root, venv active)::

    python app/scripts/backfill_generation_metadata.py --dry-run
    python app/scripts/backfill_generation_metadata.py --commit-every 500

Do not delete all generation rows to reverse a backfill: other metadata
sources can share these tables.
"""

from __future__ import annotations

import argparse
import json
import sqlite3
import sys
import time
from datetime import UTC, datetime
from pathlib import Path
from typing import Any

_SCRIPT_DIR = Path(__file__).parent
sys.path.insert(0, str(_SCRIPT_DIR))
from path_setup import PROJECT_ROOT  # noqa: F401  adds backend/ + src/ to sys.path
from services.generation_metadata_index import (
    SOURCE_LABEL,
    SOURCE_TYPE,
    build_rows,
    load_generation,
    write_rows_sqlite,
)


def _load_hash_index(conn: sqlite3.Connection) -> dict[str, int]:
    return {h: i for h, i in conn.execute("SELECT file_hash, id FROM images WHERE file_hash IS NOT NULL")}


def _load_existing_processes(conn: sqlite3.Connection) -> set[int]:
    """Image IDs already indexed from CivitAI generation envelopes."""
    return {r[0] for r in conn.execute(
        "SELECT DISTINCT image_id FROM generation_processes WHERE source_type = ? AND source_label = ?",
        (SOURCE_TYPE, SOURCE_LABEL),
    )}


# ---------------------------------------------------------------------------
# Main
# ---------------------------------------------------------------------------

def run_backfill(conn: sqlite3.Connection, library_path: Path, *, dry_run: bool, commit_every: int, limit: int | None, rescan: bool) -> dict[str, Any]:
    hash_index = _load_hash_index(conn)
    existing = _load_existing_processes(conn)
    sidecars = sorted(library_path.glob("*.json"))
    if limit:
        sidecars = sidecars[:limit]

    stats = {
        "sidecars": len(sidecars), "unresolved": 0, "no_envelope": 0, "no_generation": 0,
        "empty": 0, "skipped_existing": 0, "images_indexed": 0,
        "processes": 0, "stages": 0, "prompts": 0, "resources": 0, "errors": 0,
        "with_base_model": 0, "with_checkpoint": 0, "with_lora": 0, "with_prompt": 0,
    }
    pending = 0
    t0 = time.time()
    now_iso = datetime.now(UTC).isoformat()

    for idx, path in enumerate(sidecars, start=1):
        image_id = hash_index.get(path.stem)
        if image_id is None:
            stats["unresolved"] += 1
            continue
        if not rescan and image_id in existing:
            stats["skipped_existing"] += 1
            continue
        try:
            with open(path, "r", encoding="utf-8") as f:
                sidecar = json.load(f)
        except (OSError, UnicodeDecodeError, json.JSONDecodeError) as exc:
            stats["errors"] += 1
            print(f"  ! {path.name}: {type(exc).__name__}: {exc}", file=sys.stderr)
            continue

        gen = load_generation(sidecar)
        if gen is None:
            stats["no_envelope"] += 1
            continue

        rows = build_rows(image_id, gen, now_iso)
        if not rows:
            stats["no_generation"] += 1
            continue

        stats["with_prompt"] += 1 if rows["prompts"] else 0
        stats["with_base_model"] += 1 if any(r["base_model_name"] for r in rows["resources"]) else 0
        stats["with_checkpoint"] += 1 if any(r["resource_type"] == "checkpoint" for r in rows["resources"]) else 0
        stats["with_lora"] += 1 if any(r["resource_type"] == "lora" for r in rows["resources"]) else 0

        if dry_run:
            stats["images_indexed"] += 1
            stats["processes"] += 1
            stats["stages"] += 1
            stats["prompts"] += len(rows["prompts"])
            stats["resources"] += len(rows["resources"])
            continue

        written = write_rows_sqlite(conn, image_id, rows)
        stats["images_indexed"] += 1
        for k in ("processes", "stages", "prompts", "resources"):
            stats[k] += written[k]
        pending += 1
        existing.add(image_id)

        if pending >= commit_every:
            conn.commit()
            pending = 0
            print(f"  … committed at {idx:,}/{len(sidecars):,} sidecars "
                  f"(indexed {stats['images_indexed']:,} images)", flush=True)

    if not dry_run and pending:
        conn.commit()
    stats["seconds"] = round(time.time() - t0, 2)
    return stats


def _print_summary(stats: dict[str, Any], dry_run: bool) -> None:
    mode = "DRY RUN — nothing written" if dry_run else "written"
    print("\n" + "=" * 64)
    print(f"CivitAI generation-metadata backfill ({mode})")
    print("=" * 64)
    print(f"  sidecars visited        {stats['sidecars']:>8,}")
    print(f"  unresolved (no image)   {stats['unresolved']:>8,}")
    print(f"  skipped (already done)  {stats['skipped_existing']:>8,}")
    print(f"  no civitai_data         {stats['no_envelope']:>8,}")
    print(f"  no usable generation    {stats['no_generation']:>8,}")
    print(f"  read errors             {stats['errors']:>8,}")
    print(f"  images indexed          {stats['images_indexed']:>8,}")
    print(f"    ├─ with prompt        {stats['with_prompt']:>8,}")
    print(f"    ├─ with base model    {stats['with_base_model']:>8,}")
    print(f"    ├─ with checkpoint    {stats['with_checkpoint']:>8,}")
    print(f"    └─ with lora          {stats['with_lora']:>8,}")
    print(f"  rows: {stats['processes']:,} processes, {stats['stages']:,} stages, "
          f"{stats['prompts']:,} prompts, {stats['resources']:,} resources")
    print(f"  elapsed                 {stats['seconds']:>8.1f}s")


def main(argv: list[str] | None = None) -> int:
    parser = argparse.ArgumentParser(description=__doc__.split("\n\n")[0])
    parser.add_argument("--db", type=Path, default=Path("app/image_db.sqlite"),
                        help="Path to the SQLite database (default: app/image_db.sqlite)")
    parser.add_argument("--library", type=Path, default=None,
                        help="Image library dir (default: atelierai.config.IMAGE_LIBRARY_PATH)")
    parser.add_argument("--dry-run", action="store_true", help="Report coverage without writing")
    parser.add_argument("--commit-every", type=int, default=500, help="Commit after N images")
    parser.add_argument("--limit", type=int, default=None, help="Process at most N sidecars")
    parser.add_argument("--rescan", action="store_true",
                        help="Re-index images that already have a CivitAI envelope process")
    args = parser.parse_args(argv)

    if args.library is None:
        from atelierai.config import IMAGE_LIBRARY_PATH
        args.library = Path(IMAGE_LIBRARY_PATH)

    if not args.db.exists():
        print(f"Database not found: {args.db}", file=sys.stderr)
        return 2
    if not args.library.is_dir():
        print(f"Image library not found: {args.library}", file=sys.stderr)
        return 2

    conn = sqlite3.connect(str(args.db))
    try:
        conn.execute("PRAGMA foreign_keys = ON")
        conn.execute("PRAGMA journal_mode = WAL")
        stats = run_backfill(conn, args.library, dry_run=args.dry_run,
                             commit_every=max(1, args.commit_every), limit=args.limit,
                             rescan=args.rescan)
        _print_summary(stats, args.dry_run)
    finally:
        conn.close()
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
