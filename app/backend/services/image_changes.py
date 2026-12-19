# ── Memory ───────────────────────────────────────────────────────────────────
# 📄 docs: app/docs/memories/image-api.md
# 📄 docs: app/docs/memories/backend-startup.md
# ──────────────────────────────────────────────────────────────────────────────
"""Transactional SQLite journal for gallery-visible image changes."""

from __future__ import annotations

import atexit
import logging
import os
import sqlite3
import time
import uuid
from contextvars import ContextVar
from threading import RLock

from sqlalchemy import text
from sqlalchemy.engine import Engine
from sqlalchemy.exc import SQLAlchemyError
from sqlalchemy.orm import Session

JOURNAL_LIMIT = 10000
logger = logging.getLogger(__name__)


def _read_change_token(engine: Engine) -> str | None:
    """Return the durable database identity and latest committed revision."""
    if engine.dialect.name != "sqlite":
        return None
    try:
        with engine.connect() as connection:
            row = connection.execute(text(
                "SELECT instance_id, COALESCE((SELECT MAX(revision) FROM gallery_image_changes), 0) "
                "FROM gallery_change_meta WHERE id = 1"
            )).first()
            return f"{row[0]}:{row[1]}" if row else None
    except SQLAlchemyError:
        return None


class ExternalCommitObserver:
    """Detect SQLite commits that did not touch an instrumented image table."""

    def __init__(self) -> None:
        self._lock = RLock()
        self._connection: sqlite3.Connection | None = None
        self._database: str | None = None
        self._file_identity: tuple[int, int] | None = None
        self._pid = os.getpid()
        self._version: int | None = None
        self._token: str | None = None
        self._last_warning = 0.0

    def close(self) -> None:
        with self._lock:
            if self._connection is not None:
                self._connection.close()
            self._connection = None
            self._version = None
            self._token = None

    def current(self, engine: Engine) -> str | None:
        with self._lock:
            token = _read_change_token(engine)
            database = engine.url.database
            if token is None or engine.dialect.name != "sqlite" or not database or database == ":memory:":
                return token
            try:
                file_stat = os.stat(database)
                file_identity = (file_stat.st_dev, file_stat.st_ino)
                replaced = (
                    self._database == database
                    and self._file_identity is not None
                    and self._file_identity != file_identity
                )
                if replaced:
                    self.close()
                    engine.dispose()
                    token = _read_change_token(engine)
                    if token is None:
                        return None
                if (self._connection is None or self._database != database
                        or self._pid != os.getpid() or self._file_identity != file_identity):
                    self.close()
                    self._connection = sqlite3.connect(database, timeout=2, check_same_thread=False,
                                                       isolation_level=None)
                    self._database = database
                    self._file_identity = file_identity
                    self._pid = os.getpid()
                version = self._connection.execute("PRAGMA data_version").fetchone()[0]
                if replaced or (self._version is not None and version != self._version and token == self._token):
                    cursor = self._connection.execute(
                        "INSERT INTO gallery_image_changes (image_id, kind) VALUES (NULL, 'global')"
                    )
                    token = f"{token.rsplit(':', 1)[0]}:{cursor.lastrowid}"
                self._version = version
                self._token = token
                return token
            except (OSError, sqlite3.Error) as exc:
                now = time.monotonic()
                if now - self._last_warning >= 60:
                    self._last_warning = now
                    logger.warning("External SQLite change monitoring unavailable: %s", exc)
                return token


_external_commit_observer = ExternalCommitObserver()
atexit.register(_external_commit_observer.close)


def current_change_token(engine: Engine) -> str | None:
    """Return a durable token, conservatively recording untracked SQLite commits."""
    return _external_commit_observer.current(engine)


def close_change_tracking() -> None:
    """Release the process-local SQLite observer connection."""
    _external_commit_observer.close()


def record_image_change(db: Session, image_id: int) -> bool:
    """Record an app-managed sidecar write in the caller's transaction.

    Fail-open by contract: journaling must never break the write it tracks, so
    any failure (including a non-SQLAlchemy session, e.g. a test double) is
    logged at debug level and reported as ``False``.
    """
    # Capability probe first: duck-typed sessions (tests, scripts) may not
    # implement ``get_bind`` — never let that escape to the caller.
    get_bind = getattr(db, "get_bind", None)
    try:
        if get_bind is None or get_bind().dialect.name != "sqlite":
            return False
        connection = db.connection()
        exists = connection.exec_driver_sql(
            "SELECT 1 FROM sqlite_master WHERE type = 'table' AND name = 'gallery_image_changes'"
        ).first()
        if not exists:
            return False
        if not connection.connection.driver_connection.in_transaction:
            connection.exec_driver_sql("BEGIN")
        with connection.begin_nested():
            connection.exec_driver_sql(
                "INSERT INTO gallery_image_changes (image_id, kind) VALUES (?, 'upsert')",
                (image_id,),
            )
        return True
    except Exception:
        logger.debug(
            "Could not record sidecar change for image %s", image_id, exc_info=True
        )
        return False


def publish_sidecar_change(session_factory, image_id: int) -> bool:
    """Publish a sidecar-only change using an independent short transaction."""
    try:
        with session_factory() as db:
            if not record_image_change(db, image_id):
                return False
            db.commit()
            return True
    except Exception:
        logger.exception("Could not publish sidecar change for image %s", image_id)
        return False


class CacheRevisionObserver:
    """Independently invalidate one process-local cache when the journal changes."""

    def __init__(self) -> None:
        self._lock = RLock()
        self._token: str | None = None

    def observe(self, engine: Engine, invalidate) -> str | None:
        with self._lock:
            token = current_change_token(engine)
            if token is None:
                if engine.dialect.name == "sqlite":
                    self._token = None
                    invalidate("db_commit")
                return None
            if self._token != token:
                self._token = token
                invalidate("db_commit")
        return token


class CacheFillGuard:
    """Keep stale computations from filling a cache after its version changed."""

    def __init__(self) -> None:
        self._pending: ContextVar[dict[str, int] | None] = ContextVar(
            "gallery_cache_pending", default=None
        )

    def record_miss(self, key: str, version: int) -> None:
        pending = dict(self._pending.get() or {})
        if len(pending) >= 512:
            pending.clear()
        pending[key] = version
        self._pending.set(pending)

    def may_store(self, key: str, version: int) -> bool:
        pending = dict(self._pending.get() or {})
        expected = pending.pop(key, version)
        self._pending.set(pending)
        return expected == version


def _needs_identity_rotation(existing_objects: set[str], tables: set[str]) -> bool:
    return (
        "gallery_change_meta" in existing_objects
        and "images" in tables
        and "gallery_change_images_insert" not in existing_objects
    )


def _trigger_name_and_guard(connection, table: str, operation: str) -> tuple[str, str]:
    name = f"gallery_change_{table}_{operation.lower()}"
    if operation != "UPDATE":
        return name, ""
    connection.exec_driver_sql(f"DROP TRIGGER IF EXISTS {name}")
    columns = connection.exec_driver_sql(f"PRAGMA table_info({table})").all()
    changed = " OR ".join(f'OLD."{row[1]}" IS NOT NEW."{row[1]}"' for row in columns)
    return f"{name}_v2", f" WHEN {changed}"


def install_image_change_tracking(engine: Engine) -> bool:
    """Install idempotent change tracking; return False for non-SQLite engines."""
    if engine.dialect.name != "sqlite":
        return False
    direct_tables = {
        "images": "id",
        "image_concept_observations": "image_id",
        "image_collections": "image_id",
        "image_variant_groups": "image_id",
        "image_tags": "image_id",
        "dataset_images": "image_id",
        "analysis_data": "image_id",
        "generation_processes": "image_id",
    }
    generation_tables = (
        "generation_stages",
        "generation_prompts",
        "generation_resources",
        "generation_source_assets",
        "generation_field_values",
        "generation_provenance_records",
    )
    shared_tables = (
        "authority_terms", "tag_authorities", "concepts", "concept_aliases", "tags",
        "artists", "collections", "datasets", "variant_groups",
    )
    with engine.begin() as connection:
        existing_objects = {row[0] for row in connection.execute(text(
            "SELECT name FROM sqlite_master WHERE name IN "
            "('gallery_change_meta', 'gallery_change_images_insert')"
        ))}
        connection.execute(
            text(
                "CREATE TABLE IF NOT EXISTS gallery_change_meta "
                "(id INTEGER PRIMARY KEY CHECK (id = 1), instance_id TEXT NOT NULL)"
            )
        )
        connection.execute(
            text(
                "INSERT OR IGNORE INTO gallery_change_meta (id, instance_id) VALUES (1, :instance_id)"
            ),
            {"instance_id": uuid.uuid4().hex},
        )
        connection.execute(
            text(
                "CREATE TABLE IF NOT EXISTS gallery_image_changes "
                "(revision INTEGER PRIMARY KEY AUTOINCREMENT, image_id INTEGER, kind TEXT NOT NULL)"
            )
        )
        connection.execute(
            text(
                "CREATE TRIGGER IF NOT EXISTS gallery_changes_trim AFTER INSERT ON gallery_image_changes "
                "WHEN NEW.revision % 512 = 0 BEGIN "
                f"DELETE FROM gallery_image_changes WHERE revision <= NEW.revision - {JOURNAL_LIMIT}; END"
            )
        )
        tables = {
            row[0]
            for row in connection.execute(
                text("SELECT name FROM sqlite_master WHERE type = 'table'")
            )
        }
        if _needs_identity_rotation(existing_objects, tables):
            connection.execute(text(
                "UPDATE gallery_change_meta SET instance_id = :instance_id WHERE id = 1"
            ), {"instance_id": uuid.uuid4().hex})

        for table, image_column in direct_tables.items():
            if table not in tables:
                continue
            for operation, record in (
                ("INSERT", "NEW"),
                ("UPDATE", "NEW"),
                ("DELETE", "OLD"),
            ):
                kind = (
                    "delete"
                    if table == "images" and operation == "DELETE"
                    else "upsert"
                )
                name, guard = _trigger_name_and_guard(connection, table, operation)
                sql = (
                    f"CREATE TRIGGER IF NOT EXISTS {name} "
                    f"AFTER {operation} ON {table}{guard} BEGIN "
                    "INSERT INTO gallery_image_changes (image_id, kind) "
                    f"VALUES ({record}.{image_column}, '{kind}'); "
                )
                if operation == "UPDATE" and image_column != "id":
                    sql += (
                        "INSERT INTO gallery_image_changes (image_id, kind) "
                        f"SELECT OLD.{image_column}, 'upsert' "
                        f"WHERE OLD.{image_column} IS NOT NEW.{image_column}; "
                    )
                connection.exec_driver_sql(sql + "END")
        for table in generation_tables:
            if table not in tables or "generation_processes" not in tables:
                continue
            for operation, record in (
                ("INSERT", "NEW"),
                ("UPDATE", "NEW"),
                ("DELETE", "OLD"),
            ):
                name, guard = _trigger_name_and_guard(connection, table, operation)
                sql = (
                    f"CREATE TRIGGER IF NOT EXISTS {name} "
                    f"AFTER {operation} ON {table}{guard} BEGIN "
                    "INSERT INTO gallery_image_changes (image_id, kind) "
                    f"SELECT image_id, 'upsert' FROM generation_processes WHERE id = {record}.process_id; "
                )
                if operation == "UPDATE":
                    sql += (
                        "INSERT INTO gallery_image_changes (image_id, kind) "
                        "SELECT image_id, 'upsert' FROM generation_processes "
                        "WHERE id = OLD.process_id AND OLD.process_id IS NOT NEW.process_id; "
                    )
                connection.exec_driver_sql(sql + "END")
        for table in shared_tables:
            if table not in tables:
                continue
            for operation in ("UPDATE", "DELETE"):
                name, guard = _trigger_name_and_guard(connection, table, operation)
                connection.exec_driver_sql(
                    f"CREATE TRIGGER IF NOT EXISTS {name} "
                    f"AFTER {operation} ON {table}{guard} BEGIN "
                    "INSERT INTO gallery_image_changes (image_id, kind) VALUES (NULL, 'global'); END"
                )
    return True


def read_image_changes(
    db: Session,
    *,
    instance_id: str | None = None,
    after: int | None = None,
    limit: int = 500,
) -> dict:
    """Return a bounded page of changes and signal when a full resync is needed."""
    identity = db.execute(
        text("SELECT instance_id FROM gallery_change_meta WHERE id = 1")
    ).scalar_one()
    oldest, newest = db.execute(
        text("SELECT MIN(revision), MAX(revision) FROM gallery_image_changes")
    ).one()
    newest = newest or 0
    result = {
        "instance_id": identity,
        "revision": newest,
        "changes": [],
        "has_more": False,
        "resync_required": False,
    }
    if after is None:
        return result
    if (
        instance_id != identity
        or after < 0
        or after > newest
        or (oldest is not None and after < oldest - 1)
    ):
        result["resync_required"] = True
        return result
    rows = db.execute(
        text(
            "SELECT revision, image_id, kind FROM gallery_image_changes "
            "WHERE revision > :after ORDER BY revision LIMIT :limit"
        ),
        {"after": after, "limit": max(1, min(limit, 1000)) + 1},
    ).all()
    if len(rows) > max(1, min(limit, 1000)):
        result["has_more"] = True
        rows = rows[:-1]
    latest_by_image = {row.image_id: row for row in rows}
    result["changes"] = [
        {"revision": row.revision, "image_id": row.image_id, "kind": row.kind}
        for row in sorted(latest_by_image.values(), key=lambda row: row.revision)
    ]
    if any(row.kind == "global" for row in rows):
        result["resync_required"] = True
        result["has_more"] = False
        result["revision"] = newest
    elif rows:
        result["revision"] = rows[-1].revision
    return result
