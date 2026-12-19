"""Tests for transactional gallery image change tracking."""

from __future__ import annotations

import os
import sqlite3

import pytest
from services import image_changes
from sqlalchemy import create_engine, text
from sqlalchemy.orm import Session


@pytest.fixture()
def engine(tmp_path):
    engine = create_engine(f"sqlite:///{tmp_path / 'changes.sqlite'}")
    with engine.begin() as connection:
        connection.exec_driver_sql(
            "CREATE TABLE images (id INTEGER PRIMARY KEY, rating INTEGER)"
        )
        connection.exec_driver_sql(
            "CREATE TABLE image_concept_observations (id INTEGER PRIMARY KEY, image_id INTEGER)"
        )
        connection.exec_driver_sql(
            "CREATE TABLE generation_processes (id INTEGER PRIMARY KEY, image_id INTEGER)"
        )
        connection.exec_driver_sql(
            "CREATE TABLE generation_resources (id INTEGER PRIMARY KEY, process_id INTEGER)"
        )
        connection.exec_driver_sql(
            "CREATE TABLE authority_terms (id INTEGER PRIMARY KEY, name TEXT)"
        )
    image_changes.install_image_change_tracking(engine)
    yield engine
    engine.dispose()


def test_committed_changes_are_visible_to_another_session(engine):
    with Session(engine) as reader:
        initial = image_changes.read_image_changes(reader)
        with engine.begin() as writer:
            writer.exec_driver_sql("INSERT INTO images VALUES (1, 1)")
            writer.exec_driver_sql("UPDATE images SET rating = 16 WHERE id = 1")
            writer.exec_driver_sql(
                "INSERT INTO image_concept_observations VALUES (1, 1)"
            )
        result = image_changes.read_image_changes(
            reader, instance_id=initial["instance_id"], after=0
        )
        assert [(row["image_id"], row["kind"]) for row in result["changes"]] == [(1, "upsert")]
        assert result["changes"][0]["revision"] == 3


def test_rolled_back_changes_are_not_published(engine):
    with engine.connect() as connection:
        transaction = connection.begin()
        connection.exec_driver_sql("INSERT INTO images VALUES (1, 1)")
        transaction.rollback()
    with Session(engine) as db:
        assert image_changes.read_image_changes(db)["revision"] == 0


def test_noop_update_does_not_invalidate(engine):
    with engine.begin() as writer:
        writer.exec_driver_sql("INSERT INTO images VALUES (1, 1)")
    observer = image_changes.ExternalCommitObserver()
    before = observer.current(engine)
    with engine.begin() as writer:
        writer.exec_driver_sql("UPDATE images SET rating = rating WHERE id = 1")
    assert observer.current(engine) == before
    assert image_changes.install_image_change_tracking(engine)
    assert observer.current(engine) == before
    observer.close()


def test_missing_sqlite_journal_invalidates_conservatively():
    engine = create_engine("sqlite:///:memory:")
    observer = image_changes.CacheRevisionObserver()
    invalidations = []
    assert observer.observe(engine, invalidations.append) is None
    assert observer.observe(engine, invalidations.append) is None
    assert invalidations == ["db_commit", "db_commit"]
    engine.dispose()


def test_related_metadata_and_deletes_are_recorded(engine):
    with engine.begin() as connection:
        connection.exec_driver_sql("INSERT INTO images VALUES (1, 1), (2, 1)")
        connection.exec_driver_sql("INSERT INTO generation_processes VALUES (1, 1)")
        connection.exec_driver_sql("INSERT INTO generation_resources VALUES (1, 1)")
        connection.exec_driver_sql(
            "UPDATE generation_processes SET image_id = 2 WHERE id = 1"
        )
        connection.exec_driver_sql("INSERT INTO authority_terms VALUES (1, 'tag')")
        connection.exec_driver_sql(
            "UPDATE authority_terms SET name = 'renamed' WHERE id = 1"
        )
        connection.exec_driver_sql("DELETE FROM images WHERE id = 1")
    with Session(engine) as db:
        identity = image_changes.read_image_changes(db)["instance_id"]
        result = image_changes.read_image_changes(db, instance_id=identity, after=0)
        assert result["resync_required"]
        changes = result["changes"]
        assert any(row["image_id"] == 2 and row["kind"] == "upsert" for row in changes)
        assert any(row["image_id"] == 1 and row["kind"] == "delete" for row in changes)
        assert any(
            row["image_id"] is None and row["kind"] == "global" for row in changes
        )


def test_cursor_pagination_and_identity(engine):
    with engine.begin() as connection:
        connection.exec_driver_sql("INSERT INTO images VALUES (1, 1), (2, 2), (3, 4)")
    with Session(engine) as db:
        identity = image_changes.read_image_changes(db)["instance_id"]
        first = image_changes.read_image_changes(
            db, instance_id=identity, after=0, limit=2
        )
        assert first["has_more"] and first["revision"] == 2
        second = image_changes.read_image_changes(
            db, instance_id=identity, after=2, limit=2
        )
        assert not second["has_more"] and second["revision"] == 3
        assert image_changes.read_image_changes(db, instance_id="other", after=0)[
            "resync_required"
        ]
        assert image_changes.read_image_changes(db, instance_id=identity, after=4)[
            "resync_required"
        ]


def test_changes_http_endpoint(engine):
    from database import get_db
    from fastapi import FastAPI
    from fastapi.testclient import TestClient
    from routers.images import router

    app = FastAPI()
    app.include_router(router, prefix="/api")

    def test_db():
        with Session(engine) as db:
            yield db

    app.dependency_overrides[get_db] = test_db
    with TestClient(app) as client:
        initial = client.get("/api/images/changes")
        assert initial.status_code == 200
        cursor = initial.json()
        with engine.begin() as writer:
            writer.exec_driver_sql("INSERT INTO images VALUES (1, 16)")
        response = client.get("/api/images/changes", params={
            "instance_id": cursor["instance_id"], "after": cursor["revision"],
        })
        assert response.status_code == 200
        assert response.json()["changes"][0]["image_id"] == 1
        assert not response.json()["resync_required"]
        cursor = response.json()
        with engine.begin() as writer:
            writer.exec_driver_sql("CREATE TABLE untracked_change (id INTEGER)")
            writer.exec_driver_sql("INSERT INTO untracked_change VALUES (1)")
        response = client.get("/api/images/changes", params={
            "instance_id": cursor["instance_id"], "after": cursor["revision"],
        })
        assert response.status_code == 200
        assert response.json()["resync_required"]


def test_retention_signals_stale_cursor(engine, monkeypatch):
    monkeypatch.setattr(image_changes, "JOURNAL_LIMIT", 3)
    with engine.begin() as connection:
        connection.exec_driver_sql("DROP TRIGGER gallery_changes_trim")
    image_changes.install_image_change_tracking(engine)
    with engine.begin() as connection:
        connection.execute(
            text("INSERT INTO images (id, rating) VALUES (:id, 1)"),
            [{"id": number} for number in range(1, 521)],
        )
    with Session(engine) as db:
        identity = image_changes.read_image_changes(db)["instance_id"]
        assert image_changes.read_image_changes(db, instance_id=identity, after=0)[
            "resync_required"
        ]
        assert (
            db.execute(text("SELECT count(*) FROM gallery_image_changes")).scalar_one()
            <= 514
        )


def test_install_against_application_schema(tmp_path):
    from database import Base
    from models import ImageModel

    engine = create_engine(f"sqlite:///{tmp_path / 'application.sqlite'}")
    Base.metadata.create_all(engine)
    assert image_changes.install_image_change_tracking(engine)
    assert image_changes.install_image_change_tracking(engine)
    with Session(engine) as db:
        image = ImageModel(file_path="image.png", file_name="image.png", file_hash="hash")
        db.add(image)
        db.commit()
        initial = image_changes.read_image_changes(db)
        image.user_nsfw_rating = "r"
        db.commit()
        changes = image_changes.read_image_changes(
            db, instance_id=initial["instance_id"], after=initial["revision"]
        )
        assert any(row["image_id"] == image.id for row in changes["changes"])
    engine.dispose()


def test_external_commit_invalidates_both_caches_and_etags(engine, monkeypatch):
    import database
    import main
    from utils import cache

    monkeypatch.setattr(database, "engine", engine)
    monkeypatch.setattr(main, "engine", engine)
    for module in (main, cache):
        monkeypatch.setattr(module, "_gallery_change_observer", image_changes.CacheRevisionObserver())
        module._invalidate_search_cache("db_commit")
        key = module._build_search_cache_key("test", payload={})
        module._search_cache_put(key, "old")
        assert module._search_cache_get(key) == "old"

    keys = [module._build_search_cache_key("test", payload={}) for module in (main, cache)]
    etags = [module._build_json_cache_headers(key, gallery=True)["ETag"]
             for module, key in zip((main, cache), keys)]
    for module in (main, cache):
        assert module._search_cache_get("fixed-in-flight-key") is None
    with engine.begin() as writer:
        writer.exec_driver_sql("INSERT INTO images VALUES (1, 16)")

    for module, old_key, old_etag in zip((main, cache), keys, etags):
        new_key = module._build_search_cache_key("test", payload={})
        assert new_key != old_key
        assert module._search_cache_get(old_key) is None
        assert module._build_json_cache_headers(new_key, gallery=True)["ETag"] != old_etag
        module._search_cache_put("fixed-in-flight-key", "stale in-flight result")
        assert module._search_cache_get("fixed-in-flight-key") is None
        module._search_cache_put(old_key, "stale in-flight result")
        assert module._search_cache_get(new_key) is None


def test_uninstrumented_external_commit_emits_one_global_change(engine):
    with engine.begin() as writer:
        writer.exec_driver_sql("CREATE TABLE uninstrumented_metadata (id INTEGER PRIMARY KEY)")
    observer = image_changes.ExternalCommitObserver()
    initial = observer.current(engine)
    with engine.begin() as writer:
        writer.exec_driver_sql("INSERT INTO uninstrumented_metadata VALUES (1)")
    changed = observer.current(engine)
    assert changed != initial
    assert observer.current(engine) == changed
    with Session(engine) as db:
        state = image_changes.read_image_changes(db)
        changes = image_changes.read_image_changes(db, instance_id=state["instance_id"], after=0)
        assert [(row["image_id"], row["kind"]) for row in changes["changes"]] == [(None, "global")]
    observer.close()


def test_workers_share_revision_after_uninstrumented_commit(engine):
    with engine.begin() as writer:
        writer.exec_driver_sql("CREATE TABLE uninstrumented_metadata (id INTEGER PRIMARY KEY)")
    first = image_changes.ExternalCommitObserver()
    second = image_changes.ExternalCommitObserver()
    assert first.current(engine) == second.current(engine)
    with engine.begin() as writer:
        writer.exec_driver_sql("INSERT INTO uninstrumented_metadata VALUES (1)")
    changed = first.current(engine)
    assert second.current(engine) == changed
    with Session(engine) as db:
        assert db.execute(text("SELECT count(*) FROM gallery_image_changes")).scalar_one() == 1
    first.close()
    second.close()


def test_database_file_replacement_forces_resync(engine, tmp_path):
    with engine.begin() as writer:
        writer.exec_driver_sql("INSERT INTO images VALUES (1, 1)")
    observer = image_changes.ExternalCommitObserver()
    observer.current(engine)
    original_path = engine.url.database
    replacement_path = tmp_path / "replacement.sqlite"
    with sqlite3.connect(original_path) as source, sqlite3.connect(replacement_path) as replacement:
        source.backup(replacement)
        replacement.execute("UPDATE images SET rating = 4 WHERE id = 1")
        replacement.commit()
    with engine.begin() as writer:
        writer.exec_driver_sql("UPDATE images SET rating = 2 WHERE id = 1")
    before = observer.current(engine)
    instance, revision = before.rsplit(":", 1)
    os.replace(replacement_path, original_path)
    after = observer.current(engine)
    assert after != before
    with Session(engine) as db:
        assert db.execute(text("SELECT rating FROM images WHERE id = 1")).scalar_one() == 4
        result = image_changes.read_image_changes(db, instance_id=instance, after=int(revision))
        assert result["resync_required"]
    observer.close()


def test_rebuilt_image_table_rotates_journal_identity(engine):
    with Session(engine) as db:
        before = image_changes.read_image_changes(db)
    with engine.begin() as writer:
        writer.exec_driver_sql("DROP TABLE images")
        writer.exec_driver_sql("CREATE TABLE images (id INTEGER PRIMARY KEY, rating INTEGER)")
    assert image_changes.install_image_change_tracking(engine)
    with Session(engine) as db:
        after = image_changes.read_image_changes(db)
        assert after["instance_id"] != before["instance_id"]
        assert image_changes.read_image_changes(
            db, instance_id=before["instance_id"], after=before["revision"]
        )["resync_required"]


def test_sidecar_notifications_follow_caller_transaction(engine):
    with Session(engine) as db:
        initial = image_changes.read_image_changes(db)
        assert image_changes.record_image_change(db, 42)
        db.rollback()
        assert image_changes.read_image_changes(db)["revision"] == initial["revision"]
        assert image_changes.record_image_change(db, 42)
        db.commit()
        changes = image_changes.read_image_changes(db, instance_id=initial["instance_id"], after=0)
        assert [(row["image_id"], row["kind"]) for row in changes["changes"]] == [(42, "upsert")]


def test_image_processor_sidecar_write_records_change(engine, monkeypatch, tmp_path):
    from types import SimpleNamespace

    from image_processor import ImageProcessor

    with Session(engine) as db:
        initial = image_changes.read_image_changes(db)
        processor = object.__new__(ImageProcessor)
        processor.db = db
        monkeypatch.setattr(processor, "_write_json_sidecar", lambda *args: None)
        processor.save_json_metadata(tmp_path / "image.png", SimpleNamespace(id=42))
        db.commit()
        changes = image_changes.read_image_changes(db, instance_id=initial["instance_id"], after=0)
        assert [(row["image_id"], row["kind"]) for row in changes["changes"]] == [(42, "upsert")]


def test_record_image_change_fails_open_for_duck_typed_sessions():
    """Journaling must never break the write it tracks.

    Callers in tests and scripts hand over duck-typed session doubles (e.g.
    ``SimpleNamespace``) that do not implement ``get_bind``/``connection``.
    Those must be reported as "not recorded" instead of raising.
    """
    from types import SimpleNamespace

    # No ``get_bind`` at all.
    assert image_changes.record_image_change(SimpleNamespace(), 7) is False
    # ``get_bind`` raises, and an object whose bind has no ``dialect``.
    assert (
        image_changes.record_image_change(
            SimpleNamespace(get_bind=lambda: (_ for _ in ()).throw(RuntimeError("x"))), 7
        )
        is False
    )
    assert (
        image_changes.record_image_change(
            SimpleNamespace(get_bind=lambda: object()), 7
        )
        is False
    )
    # SQLite-looking session whose ``connection`` raises: still fail-open.
    fake = SimpleNamespace(
        get_bind=lambda: SimpleNamespace(dialect=SimpleNamespace(name="sqlite")),
        connection=lambda: (_ for _ in ()).throw(RuntimeError("no connection")),
    )
    assert image_changes.record_image_change(fake, 7) is False
