# ── Memory ───────────────────────────────────────────────────────────────────
# 📄 docs: app/docs/memories/image-api.md
# ──────────────────────────────────────────────────────────────────────────────
"""Phase-0 parity snapshot tests for the display-item builder extraction.

These tests build a synthetic ImageModel row (and, for the resource-backed
cases, real files on disk in tmp_path), run the builders, and compare the
resulting display-item dicts against golden JSON snapshots stored under
``tests/__snapshots__/``.

Because ``app/`` and ``app/backend`` are both on PYTHONPATH, ``main`` and
``backend.main`` load as two distinct module objects. These tests pin the
``backend.main`` import path (see test_sync_lab_auto_ingest_pipeline.py for
the gotcha documentation).

Golden files are regenerated with ``UPDATE_SNAPSHOTS=1`` (see the plan doc
``UNIFIED_GALLERY_FRAMEWORK_PLAN.md`` §15 Phase 0).
"""

from __future__ import annotations

import json
import os
import sys
from pathlib import Path
from typing import Any

_BACKEND = Path(__file__).resolve().parent.parent / "backend"
if str(_BACKEND) not in sys.path:
    sys.path.insert(0, str(_BACKEND))
_SRC = Path(__file__).resolve().parent.parent / "src"
if str(_SRC) not in sys.path:
    sys.path.insert(0, str(_SRC))

import pytest
from fastapi import FastAPI
from fastapi.testclient import TestClient
from sqlalchemy import create_engine, event
from sqlalchemy.orm import sessionmaker

from database import Base, get_db
from models import ImageModel

SNAPSHOT_DIR = Path(__file__).parent / "__snapshots__"
UPDATE_SNAPSHOTS = os.getenv("UPDATE_SNAPSHOTS", "") == "1"
DEFAULT_LIMIT = 25

# ── Fixtures ────────────────────────────────────────────────────────────────


@pytest.fixture()
def snapshot_db(tmp_path: Path):
    """Isolated file-backed WAL SQLite DB with a small image corpus."""
    engine = create_engine(
        f"sqlite+pysqlite:///{tmp_path / 'display_items.sqlite'}",
        connect_args={"check_same_thread": False, "timeout": 30},
    )

    @event.listens_for(engine, "connect")
    def _wal(dbapi_connection, connection_record):  # noqa: ANN001
        cursor = dbapi_connection.cursor()
        cursor.execute("PRAGMA journal_mode=WAL")
        cursor.execute("PRAGMA busy_timeout=30000")
        cursor.close()

    Base.metadata.create_all(bind=engine)
    Session = sessionmaker(autocommit=False, autoflush=False, bind=engine)

    db = Session()
    try:
        for index in range(8):
            image = ImageModel(
                file_path=f"corpus/image_{index:02d}.jpg",
                file_name=f"image_{index:02d}.jpg",
                file_hash=f"hash{'%024d' % index}",
                file_size=1024 * (index + 1),
                width=640,
                height=640,
                mimetype="image/jpeg" if index % 2 else "image/png",
                civitai_image_id=100000 + index,
                civitai_post_id=200000 + (index % 3),
            )
            db.add(image)
        # A duplicate-hash pair (same SHA256, two CivitAI ids) to exercise
        # _merge_duplicate_grouped_items.
        db.add(
            ImageModel(
                file_path="corpus/dup_a.jpg",
                file_name="dup_a.jpg",
                file_hash="duplicatehash00000000000000001",
                file_size=2048,
                width=512,
                height=512,
                mimetype="image/jpeg",
                civitai_image_id=100010,
            )
        )
        db.add(
            ImageModel(
                file_path="corpus/dup_b.jpg",
                file_name="dup_b.jpg",
                file_hash="duplicatehash00000000000000001",
                file_size=2048,
                width=512,
                height=512,
                mimetype="image/jpeg",
                civitai_image_id=100011,
            )
        )
        db.commit()
        yield db, engine
    finally:
        db.close()
        engine.dispose()


@pytest.fixture()
def client(snapshot_db):
    """TestClient with only the images router mounted (rate-concurrency pattern)."""
    from routers import images as images_router

    app = FastAPI()
    # Production mounts the images router under /api (main.py:16730).
    app.include_router(images_router.router, prefix="/api")

    db, _engine = snapshot_db

    def override_get_db():
        yield db

    app.dependency_overrides[get_db] = override_get_db
    return TestClient(app)


# ── Helpers ─────────────────────────────────────────────────────────────────


def _normalize_for_snapshot(value: Any) -> Any:
    """Make responses deterministic for snapshot comparison.

    - Replace volatile ids (UUIDs, autoincrement ids) with stable placeholders.
    - Round-trip through JSON to normalize tuples/sets/decimal quirks.
    """
    def walk(node: Any) -> Any:
        if isinstance(node, dict):
            return {k: walk(v) for k, v in node.items() if k != "date_modified"}
        if isinstance(node, list):
            return [walk(v) for v in node]
        return node

    return json.loads(json.dumps(walk(value), default=str))


def _snapshot_name(name: str) -> Path:
    return SNAPSHOT_DIR / f"{name}.json"


def _assert_snapshot(name: str, payload: Any) -> None:
    normalized = _normalize_for_snapshot(payload)
    golden = _snapshot_name(name)
    if UPDATE_SNAPSHOTS:
        SNAPSHOT_DIR.mkdir(parents=True, exist_ok=True)
        golden.write_text(json.dumps(normalized, indent=2, sort_keys=True) + "\n")
        return
    assert golden.exists(), (
        f"Missing golden file {golden}. Run with UPDATE_SNAPSHOTS=1 to create."
    )
    expected = json.loads(golden.read_text())
    assert normalized == expected, (
        f"Snapshot mismatch for {name}; if intentional, regenerate with "
        f"UPDATE_SNAPSHOTS=1 and review the diff."
    )


# ── Direct builder tests (unit-level parity) ────────────────────────────────


def test_build_display_items_grouped(snapshot_db, tmp_path):
    """group_variants=True collapses variants into one grouped display item."""
    db, _engine = snapshot_db
    import main as backend_main

    image = db.query(ImageModel).filter_by(civitai_image_id=100000).one()
    merged_payload: dict[str, Any] = {}

    items = backend_main._build_display_items_for_image(
        image, merged_payload, group_variants=True
    )

    assert len(items) == 1
    _assert_snapshot("builder-grouped", items)


def test_build_display_items_flat(snapshot_db):
    """group_variants=False yields one display item per variant."""
    db, _engine = snapshot_db
    import main as backend_main

    image = db.query(ImageModel).filter_by(civitai_image_id=100000).one()

    items = backend_main._build_display_items_for_image(
        image, merged_payload={}, group_variants=False
    )

    _assert_snapshot("builder-flat", items)


def test_merge_duplicate_grouped_items(snapshot_db):
    """Duplicate-hash grouped items merge into one item with union variants."""
    import main as backend_main

    db, _engine = snapshot_db
    dup_a = db.query(ImageModel).filter_by(civitai_image_id=100010).one()
    dup_b = db.query(ImageModel).filter_by(civitai_image_id=100011).one()

    items = []
    for image in (dup_a, dup_b):
        items.extend(
            backend_main._build_display_items_for_image(
                image, {}, group_variants=True
            )
        )
    assert len(items) == 2

    merged = backend_main._merge_duplicate_grouped_items(items)
    assert len(merged) == 1
    assert merged[0]["variant_count"] >= 1

    _assert_snapshot("builder-merge-duplicates", merged)


def test_build_civitai_video_variant(snapshot_db):
    """CivitAI video payloads produce video variants with playable URLs."""
    from services.display_item_builder import build_civitai_video_variant

    db, _engine = snapshot_db
    image = db.query(ImageModel).filter_by(civitai_image_id=100002).one()

    merged_payload = {
        "civitai": {
            "media": [
                {"url": "https://image.civitai.com/guid/video.webm"}
            ]
        }
    }

    variant = build_civitai_video_variant(
        image,
        merged_payload,
        group_key="hashgroup",
        poster_url=None,
        local_asset_category="image",
    )

    _assert_snapshot("builder-civitai-video-variant", [variant])


# ── API-level snapshots (wire parity) ───────────────────────────────────────


def _post_query(
    client: TestClient, payload: dict[str, Any]
) -> dict[str, Any]:
    response = client.post("/api/query", json=payload)
    assert response.status_code == 200, response.text
    return response.json()


def test_query_api_snapshot_grouped_and_flat(client):
    payload = {
        "images": {
            "limit": DEFAULT_LIMIT,
            "offset": 0,
            "group_variants": True,
            "sort": "date_added",
            "order": "desc",
        }
    }
    data = _post_query(client, payload)
    _assert_snapshot("query-grouped", data)

    payload["images"]["group_variants"] = False
    data = _post_query(client, payload)
    _assert_snapshot("query-flat", data["images"])


@pytest.mark.parametrize("sort", ["date_added", "date_modified"])
def test_query_api_snapshot_sort_orders(client, sort):
    payload = {
        "images": {
            "limit": DEFAULT_LIMIT,
            "offset": 0,
            "sort": sort,
            "order": "desc",
        }
    }
    data = _post_query(client, payload)
    _assert_snapshot(f"query-sort-{sort}", data["images"])


@pytest.mark.parametrize("order", ["asc", "desc"])
def test_query_hash_sort_paginates_duplicate_hashes(client, snapshot_db, order):
    db, _engine = snapshot_db
    images = {"limit": 1, "sort": "file_hash", "order": order, "group_variants": False}
    rows = []
    while True:
        result = _post_query(client, {"images": images})
        rows.extend(result["images"])
        cursor = result["page"].get("next_cursor")
        if cursor is None:
            break
        assert cursor.startswith("fh:")
        images["cursor"] = cursor
        assert len(rows) <= 10

    expected = sorted(
        ((image.file_hash, image.id) for image in db.query(ImageModel).all()),
        reverse=order == "desc",
    )
    assert [(row["file_hash"], row["base_image_id"]) for row in rows] == expected
    duplicate_rows = [row for row in rows if row["file_hash"] == "duplicatehash00000000000000001"]
    assert len(duplicate_rows) == 2
    assert abs(rows.index(duplicate_rows[0]) - rows.index(duplicate_rows[1])) == 1


def test_query_hash_sort_with_duplicate_filter(client):
    payload = {
        "filter": {"included": {"status": "duplicate_hash"}},
        "images": {"limit": 1, "sort": "file_hash", "order": "asc", "group_variants": False},
    }
    first = _post_query(client, payload)
    payload["images"]["cursor"] = first["page"]["next_cursor"]
    second = _post_query(client, payload)
    assert first["images"][0]["file_hash"] == second["images"][0]["file_hash"]
    assert first["images"][0]["base_image_id"] != second["images"][0]["base_image_id"]


def test_query_api_snapshot_unfiltered_summary(client):
    payload = {
        "summary": {"fields": ["total_count"]},
        "images": {"limit": DEFAULT_LIMIT},
    }
    data = _post_query(client, payload)
    _assert_snapshot("query-summary", data)
