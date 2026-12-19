# ── Memory ───────────────────────────────────────────────────────────────────
# 📄 docs: app/docs/memories/civitai-integration.md
# 📄 docs: app/docs/memories/backend-startup.md
# ─────────────────────────────────────────────────────────────────────────────
"""CivitAI source attribution for relative ``/images/<id>`` URLs.

Regression coverage for a library-wide tagging bug: CivitAI ``source_url``
values are stored in a canonical *relative* form (``/images/<id>``), but
``is_civitai_image_url`` only accepted absolute URLs.  Every path that derived
``source_site`` from the URL therefore bailed out, so freshly imported CivitAI
rows landed with ``source_site = NULL`` (invisible to the gallery "source"
facet and to migrations scoped with ``WHERE source_site = 'civitai'``).

Three layers are covered:
  1. the predicate (accepts relative, absolute and rejects everything else),
  2. the write path (``ImageProcessor.create_database_record`` tags CivitAI),
  3. the one-time backfill migration (scope + idempotency).
"""

from __future__ import annotations

import sys
from pathlib import Path

_BACKEND = Path(__file__).resolve().parent.parent / "backend"
if str(_BACKEND) not in sys.path:
    sys.path.insert(0, str(_BACKEND))

import pytest  # noqa: E402
from PIL import Image as PILImage  # noqa: E402
from sqlalchemy import create_engine, event  # noqa: E402
from sqlalchemy.orm import sessionmaker  # noqa: E402
from sqlalchemy.pool import StaticPool  # noqa: E402

from civitai_enrichment import (  # noqa: E402
    extract_civitai_image_id,
    is_civitai_image_url,
)
from database import Base  # noqa: E402
from image_processor import ImageProcessor  # noqa: E402
from models import ImageModel  # noqa: E402
from services import db_migrations  # noqa: E402


# ── fixtures ────────────────────────────────────────────────────────────────


@pytest.fixture()
def db():
    engine = create_engine(
        "sqlite://",
        connect_args={"check_same_thread": False},
        poolclass=StaticPool,
    )

    @event.listens_for(engine, "connect")
    def _fk_on(dbapi_conn, _rec):
        dbapi_conn.execute("PRAGMA foreign_keys=ON")

    Base.metadata.create_all(bind=engine)
    TestSession = sessionmaker(bind=engine, autoflush=False)
    session = TestSession()
    yield session
    session.close()
    engine.dispose()


def _png(tmp_path: Path, name: str = "src.png") -> Path:
    path = tmp_path / name
    PILImage.new("RGB", (8, 8), color=(10, 20, 30)).save(path)
    return path


def _processor(db, tmp_path: Path, *, staged_name: str = "x.png") -> tuple[ImageProcessor, Path]:
    """Build an ImageProcessor over a PNG already staged in a fresh library.

    ``create_database_record`` stats ``library/<relative_filepath>``, so the
    file must live in the library under the name used as ``relative_filepath``.
    """
    library = tmp_path / "library"
    library.mkdir(exist_ok=True)
    staged = library / staged_name
    _png(tmp_path).replace(staged)
    return ImageProcessor(str(staged), db, str(library)), staged


def _row(db, *, source_url, source_site=None, civitai_image_id=None, **overrides):
    row = ImageModel(
        file_path=f"{source_url}-{''.join(str(overrides))}{abs(hash(source_url))}.png",
        file_name="x.png",
        file_hash=overrides.pop("file_hash", None) or f"h-{abs(hash(source_url))}",
        file_size=1,
        source_url=source_url,
        source_site=source_site,
        civitai_image_id=civitai_image_id,
        **overrides,
    )
    db.add(row)
    db.flush()
    return row


# ── 1. predicate ─────────────────────────────────────────────────────────────


@pytest.mark.parametrize(
    "url",
    [
        "/images/123",
        "/images/123/some-slug",
        "  /images/123  ",
        "https://civitai.red/images/123",
        "https://www.civitai.red/images/123",
        "https://civitai.com/images/123",
        "http://civitai.com/images/123",
    ],
)
def test_predicate_accepts_relative_and_absolute_civitai_urls(url):
    assert is_civitai_image_url(url) is True


@pytest.mark.parametrize(
    "url",
    [
        None,
        "",
        "   ",
        "/images/",
        "/images/abc",
        "/images/123abc",
        "/models/123",
        "/images",
        "images/123",
        "//civitai.red/images/123",
        "https://example.com/images/123",
        "https://civitai.red.evil.com/images/123",
        "ftp://civitai.red/images/123",
        "https://civitai.red/models/123",
    ],
)
def test_predicate_rejects_non_civitai_urls(url):
    assert is_civitai_image_url(url) is False


def test_extract_civitai_image_id_handles_relative_url():
    assert extract_civitai_image_id("/images/123") == 123


# ── 2. write path ────────────────────────────────────────────────────────────


def test_create_database_record_tags_civitai_for_relative_url(db, tmp_path):
    processor, staged = _processor(db, tmp_path, staged_name="a.png")

    record = processor.create_database_record(
        relative_filepath=staged.name,
        source_url="https://civitai.red/images/123",
    )

    assert record.source_url == "/images/123"
    assert record.source_site == "civitai"


def test_create_database_record_tags_civitai_for_already_relative_url(db, tmp_path):
    processor, staged = _processor(db, tmp_path, staged_name="b.png")

    record = processor.create_database_record(
        relative_filepath=staged.name,
        source_url="/images/456",
    )

    assert record.source_site == "civitai"


def test_create_database_record_does_not_tag_non_civitai(db, tmp_path):
    processor, staged = _processor(db, tmp_path, staged_name="c.png")

    no_url = processor.create_database_record(relative_filepath=staged.name)
    other_url = processor.create_database_record(
        relative_filepath=staged.name, source_url="https://example.com/a.png"
    )

    assert no_url.source_site is None
    assert other_url.source_site is None


def test_create_database_record_respects_explicit_source_site(db, tmp_path):
    processor, staged = _processor(db, tmp_path, staged_name="d.png")

    record = processor.create_database_record(
        relative_filepath=staged.name,
        source_url="/images/789",
        source_site="manual-override",
    )

    assert record.source_site == "manual-override"


# ── 3. backfill migration ────────────────────────────────────────────────────


def test_backfill_tags_relative_url_rows_with_civitai_id(db, monkeypatch):
    target = _row(db, source_url="/images/1", civitai_image_id=1)
    _row(db, source_url="/images/2", civitai_image_id=2)
    monkeypatch.setattr(db_migrations, "engine", db.get_bind())

    db_migrations.backfill_civitai_source_site()

    db.expire_all()
    assert {r.source_site for r in db.query(ImageModel).all()} == {"civitai"}
    assert target.id is not None


def test_backfill_leaves_non_civitai_rows_untouched(db, monkeypatch):
    # No civitai_image_id → a bare relative path is not proof of CivitAI origin.
    _row(db, source_url="/images/3")
    # Absolute CivitAI URL that is somehow still NULL — out of the proven scope.
    _row(
        db,
        source_url="https://civitai.red/images/4",
        civitai_image_id=4,
    )
    # Unrelated sources.
    _row(db, source_url=None)
    _row(db, source_url="https://example.com/images/5", civitai_image_id=5)
    monkeypatch.setattr(db_migrations, "engine", db.get_bind())

    db_migrations.backfill_civitai_source_site()

    db.expire_all()
    assert {r.source_site for r in db.query(ImageModel).all()} == {None}


def test_backfill_does_not_overwrite_existing_source_site(db, monkeypatch):
    _row(
        db,
        source_url="/images/6",
        source_site="other",
        civitai_image_id=6,
    )
    monkeypatch.setattr(db_migrations, "engine", db.get_bind())

    db_migrations.backfill_civitai_source_site()

    db.expire_all()
    assert db.query(ImageModel).one().source_site == "other"


def test_backfill_is_idempotent(db, monkeypatch, capsys):
    _row(db, source_url="/images/7", civitai_image_id=7)
    monkeypatch.setattr(db_migrations, "engine", db.get_bind())

    db_migrations.backfill_civitai_source_site()
    db_migrations.backfill_civitai_source_site()

    db.expire_all()
    assert db.query(ImageModel).one().source_site == "civitai"
    # Second run had nothing to do, so it must not log a backfill.
    assert capsys.readouterr().out.count("Backfilled source_site") == 1


def test_backfill_uses_engine_transaction_not_the_session(db, monkeypatch):
    """The migration must commit on the patched engine, not rely on ``db``.

    Guards against a future refactor that silently switches to the global
    ``SessionLocal``: the test DB lives only on the patched engine.
    """
    _row(db, source_url="/images/8", civitai_image_id=8)
    db.commit()
    engine = db.get_bind()
    monkeypatch.setattr(db_migrations, "engine", engine)

    db_migrations.backfill_civitai_source_site()

    # Read through a brand-new session to prove the write was committed.
    fresh = sessionmaker(bind=engine)()
    try:
        assert fresh.query(ImageModel).one().source_site == "civitai"
    finally:
        fresh.close()


def test_backfill_is_registered_after_civitai_image_id_column():
    """The backfill keys on ``civitai_image_id``, so it must run after the
    column migration that may populate it."""
    import main

    names = [name for name, _fn in _startup_migration_steps(main)]
    assert "migrate.backfill_civitai_source_site" in names
    assert names.index("migrate.backfill_civitai_source_site") > names.index(
        "migrate.ensure_civitai_image_id_column"
    )


def _startup_migration_steps(main_module):
    """Extract the (name, fn) migration list from the inline lifespan.

    The list is a local inside the lifespan, so re-run the source through a
    tiny AST walk instead of importing a private name.
    """
    import ast
    import inspect

    source = inspect.getsource(main_module)
    tree = ast.parse(source)
    for node in ast.walk(tree):
        # The list is declared with a type annotation, so it is an AnnAssign
        # (``_startup_migrations: list[tuple[str, Callable]] = [...]``).
        if not isinstance(node, ast.AnnAssign):
            continue
        if not (isinstance(node.target, ast.Name) and node.target.id == "_startup_migrations"):
            continue
        steps = []
        for element in node.value.elts:  # type: ignore[attr-defined]
            if isinstance(element, ast.Tuple) and len(element.elts) == 2:
                steps.append((ast.literal_eval(element.elts[0]), element.elts[1]))
        return steps
    raise AssertionError("_startup_migrations not found in main.lifespan")


# ── end-to-end: the originally-broken attribution repair now works ──────────


def test_attribution_repair_now_handles_relative_urls(db, tmp_path, monkeypatch):
    """``_ensure_civitai_source_attribution_for_existing_image`` is the helper
    that was silently skipping relative-URL dedupe matches."""
    import main

    # The helper checks the file exists under the configured library root.
    processor, staged = _processor(db, tmp_path, staged_name="dup.png")
    monkeypatch.setattr(main, "IMAGE_LIBRARY_PATH", str(staged.parent))
    record = processor.create_database_record(
        relative_filepath=staged.name,
        # Simulate a legacy row: URL normalized, but never attributed.
        source_url="/images/999",
        source_site=None,
    )
    record.source_site = None
    # Real call sites hand the helper a row already persisted in the session
    # (it refreshes the instance internally).
    db.add(record)
    db.flush()

    changed = main._ensure_civitai_source_attribution_for_existing_image(
        db,
        record,
        "https://civitai.red/images/999",
    )

    assert changed is True
    assert record.source_site == "civitai"


def test_attribution_repair_repairs_a_legacy_null_site_row(db, tmp_path, monkeypatch):
    """End-to-end for the exact production symptom: a legacy row with a
    relative URL, a civitai_image_id, and ``source_site = NULL``."""
    import main

    processor, staged = _processor(db, tmp_path, staged_name="legacy.png")
    monkeypatch.setattr(main, "IMAGE_LIBRARY_PATH", str(staged.parent))
    record = processor.create_database_record(
        relative_filepath=staged.name,
        source_url="/images/31337",
        source_site=None,
    )
    record.source_site = None
    db.add(record)
    db.flush()

    changed = main._ensure_civitai_source_attribution_for_existing_image(
        db, record, "/images/31337"
    )

    assert changed is True
    assert record.source_site == "civitai"
    assert record.civitai_image_id == 31337


# ── fail-open contract of the metadata backfill ─────────────────────────────


def test_envelope_enrichment_failure_does_not_escape_fail_open(
    db, tmp_path, monkeypatch, caplog
):
    """A failing envelope enrichment must be logged and swallowed.

    ``_ensure_civitai_metadata_for_existing_image`` wraps the envelope
    upsert in ``except Exception`` ("fail-open by design"), but the handler
    used a bare ``logger`` that is not defined in ``main`` — so the handler
    itself raised NameError and every caller (dedupe-match backfill, NSFW
    backfill job, re-download repair) crashed instead of continuing.
    """
    import logging

    import main
    from services import civitai_envelope_wiring

    processor, staged = _processor(db, tmp_path, staged_name="envelope.png")
    monkeypatch.setattr(main, "IMAGE_LIBRARY_PATH", str(staged.parent))
    record = processor.create_database_record(
        relative_filepath=staged.name,
        source_url="/images/4242",
        source_site="civitai",
    )
    # civitai_image_id gates the envelope block; json_metadata has no
    # 'civitai' yet, so the function takes the full (non-fast) path.
    record.civitai_image_id = 4242
    record.json_metadata = {}
    db.add(record)
    db.flush()

    monkeypatch.setattr(
        main, "fetch_civitai_image_data", lambda *a, **k: {"nsfwLevel": 1}
    )
    monkeypatch.setattr(main, "_upsert_civitai_authority_terms", lambda *a, **k: None)
    monkeypatch.setattr(
        main, "_hydrate_observations_from_payload", lambda *a, **k: None
    )

    def _boom(*args, **kwargs):
        raise RuntimeError("simulated envelope failure")

    monkeypatch.setattr(civitai_envelope_wiring, "enrich_image_envelopes", _boom)

    with caplog.at_level(logging.DEBUG, logger="main"):
        # Must NOT raise — this is the regression.
        result = main._ensure_civitai_metadata_for_existing_image(
            db, record, "/images/4242"
        )

    assert result is True
    assert any(
        "envelope enrichment skipped" in rec.message
        and "simulated envelope failure" in rec.message
        for rec in caplog.records
    ), [rec.message for rec in caplog.records]
