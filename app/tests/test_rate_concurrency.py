# ── Memory ───────────────────────────────────────────────────────────────────
# 📄 docs: app/docs/memories/civitai-integration.md
# ──────────────────────────────────────────────────────────────────────────────
"""Concurrency tests for the /rate endpoint (keep/skip/discard).

Regression coverage for the 2026-10-21 "ratings revert to unrated" bug:

1. Artist counters were Python read-modify-write — concurrent ratings
   read stale counters and overwrote each other (4 simultaneous keeps
   left keeps=1). Fixed with SQL-side atomic increments.
2. WAL snapshot conflicts (OperationalError) and first-rating UNIQUE
   races (IntegrityError) 500'd the request; the client rolled back its
   optimistic tag and the tile appeared to revert to unrated. Fixed with
   rollback-and-retry of the whole transaction.
"""

from __future__ import annotations

import concurrent.futures as cf
from pathlib import Path

import pytest
from fastapi import FastAPI
from fastapi.testclient import TestClient
from sqlalchemy import create_engine
from sqlalchemy.orm import sessionmaker

pytestmark = pytest.mark.filterwarnings(
    "ignore::pytest.PytestUnraisableExceptionWarning"
)


@pytest.fixture()
def rate_client(tmp_path: Path):
    """TestClient with an isolated file-backed WAL SQLite DB."""
    # Import the router FIRST: it imports `models`, registering every
    # table on Base.metadata. create_all before this import creates an
    # EMPTY schema (first-test-only failure — later tests ride on the
    # module-cache pollution of the earlier ones).
    from routers.civitai import search as search_router
    from database import Base, get_db

    engine = create_engine(
        f"sqlite+pysqlite:///{tmp_path / 'rate_test.sqlite'}",
        connect_args={"check_same_thread": False, "timeout": 30},
    )
    # WAL mode — matches production (snapshot conflicts only exist there).
    from sqlalchemy import event

    @event.listens_for(engine, "connect")
    def _wal(dbapi_connection, connection_record):
        cursor = dbapi_connection.cursor()
        cursor.execute("PRAGMA journal_mode=WAL")
        cursor.execute("PRAGMA busy_timeout=30000")
        cursor.close()

    Base.metadata.create_all(bind=engine)
    TestingSession = sessionmaker(autocommit=False, autoflush=False, bind=engine)

    app = FastAPI()
    app.include_router(search_router.router)

    def override_get_db():
        db = TestingSession()
        try:
            yield db
        finally:
            db.close()

    app.dependency_overrides[get_db] = override_get_db
    yield TestClient(app), TestingSession
    engine.dispose()


class TestRateConcurrency:
    def test_concurrent_distinct_images_all_land(self, rate_client) -> None:
        """Parallel ratings of DIFFERENT images: every write survives,
        counters exact, one link row per image."""
        client, TestingSession = rate_client

        def rate(args):
            idx, rating, image_id = args
            r = client.post(
                "/civitai-search/rate",
                json={
                    "civitai_image_id": image_id,
                    "rating": rating,
                    "artist_id": 555,
                    "artist_name": "race_artist",
                    "search_id": None,
                    "position": idx,
                },
            )
            return r.status_code, r.text[:200]

        jobs = [
            (i, ["keep", "skip", "discard"][i // 4], 1001 + (i % 4))
            for i in range(12)
        ]
        with cf.ThreadPoolExecutor(max_workers=12) as ex:
            results = list(ex.map(rate, jobs))

        statuses = [s for s, _ in results]
        assert all(s == 200 for s in statuses), results

        from models import (
            CivitaiArtistPreference,
            CivitaiSearchImage,
            CivitaiSearchImageLink,
        )

        with TestingSession() as db:
            imgs = db.query(CivitaiSearchImage).all()
            links = db.query(CivitaiSearchImageLink).all()
            pref = (
                db.query(CivitaiArtistPreference).filter_by(artist_id=555).one()
            )
            assert len(imgs) == 4
            assert len(links) == 4  # no duplicate link forking
            total = (
                (pref.keeps or 0) + (pref.skips or 0) + (pref.discards or 0)
            )
            assert total == 4  # counters never drift under concurrency

    def test_concurrent_same_image_no_unique_crash(self, rate_client) -> None:
        """Parallel FIRST ratings of the SAME image: the UNIQUE race on
        civitai_image_id must not 500 — the loser retries and finds the
        winner's row."""
        client, TestingSession = rate_client

        def rate(rating):
            return client.post(
                "/civitai-search/rate",
                json={
                    "civitai_image_id": 4242,
                    "rating": rating,
                    "artist_id": 556,
                    "artist_name": "same_img_artist",
                    "search_id": None,
                },
            ).status_code

        with cf.ThreadPoolExecutor(max_workers=4) as ex:
            statuses = list(ex.map(rate, ["keep", "keep", "keep", "skip"]))

        assert all(s == 200 for s in statuses), statuses

        from models import CivitaiSearchImage, CivitaiSearchImageLink

        with TestingSession() as db:
            imgs = (
                db.query(CivitaiSearchImage)
                .filter_by(civitai_image_id=4242)
                .all()
            )
            assert len(imgs) == 1
            links = (
                db.query(CivitaiSearchImageLink)
                .join(
                    CivitaiSearchImage,
                    CivitaiSearchImageLink.image_id == CivitaiSearchImage.id,
                )
                .filter(CivitaiSearchImage.civitai_image_id == 4242)
                .all()
            )
            assert len(links) == 1  # exactly one link row, not four

    def test_sequential_rerate_transitions_counters(self, rate_client) -> None:
        """Counter transitions stay exact for sequential re-ratings."""
        client, TestingSession = rate_client

        def rate(rating):
            r = client.post(
                "/civitai-search/rate",
                json={
                    "civitai_image_id": 777,
                    "rating": rating,
                    "artist_id": 557,
                    "artist_name": "transition_artist",
                    "search_id": None,
                },
            )
            assert r.status_code == 200

        from models import CivitaiArtistPreference

        for rating in ("keep", "keep", "skip", "discard", "keep"):
            rate(rating)
        with TestingSession() as db:
            pref = (
                db.query(CivitaiArtistPreference).filter_by(artist_id=557).one()
            )
            assert pref.keeps == 1  # keep → keep no-op; discard → keep +1
            assert pref.skips == 0  # left skip
            assert pref.discards == 0  # left discard
