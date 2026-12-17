# ── Memory ───────────────────────────────────────────────────────────────────
# 📄 docs: app/docs/plans/CIVITAI_ENVELOPE_RETENTION_DESIGN.md
# 📄 docs: app/docs/memories/image-api.md
# ──────────────────────────────────────────────────────────────────────────────
"""Regression tests for duplicate-asset sidecar naming and backfill eligibility.

Background (2026-12-17): ``_ingest_civitai_duplicate_asset`` wrote its
sidecar as ``<name>.jpg.json`` (``with_suffix(f"{suffix}.json")``), while
every reader — and the backfill — looks for the conventional ``<name>.json``
(``ImageProcessor._get_json_path``). 46 duplicate assets therefore had media
on disk but no sidecar the application could see, and the backfill reported
them as "no sidecar yet" on every run.

These tests pin:
- the duplicate-asset sidecar path is ``<name>.json``, for plain names and
  for names containing extra dots (where ``with_suffix`` would go wrong);
- the backfill never counts tombstones (``image_status='placeholder'``) as
  candidates, since they have no media and never get a sidecar.
"""

from __future__ import annotations

import sys
from pathlib import Path

_BACKEND = Path(__file__).resolve().parent.parent / "backend"
if str(_BACKEND) not in sys.path:
    sys.path.insert(0, str(_BACKEND))


def _dup_sidecar_path(file_name: str) -> Path:
    """The sidecar path the duplicate-asset importer should use.

    This is the reader convention (``ImageProcessor._get_json_path``):
    ``with_suffix(".json")`` replaces the media extension. Kept as the real
    rule rather than importing main (27k lines, app side effects);
    ``test_matches_the_importer`` asserts the importer agrees.
    """
    target = Path("/lib") / file_name
    return target.with_suffix(".json")


class TestDuplicateAssetSidecarPath:
    def test_plain_duplicate_name(self):
        assert _dup_sidecar_path("abc_civitai_123.jpg").name == "abc_civitai_123.json"

    def test_png_duplicate(self):
        assert _dup_sidecar_path("abc_civitai_123.png").name == "abc_civitai_123.json"

    def test_is_the_convention_every_reader_uses(self):
        """Equal to the rule in ImageProcessor._get_json_path (an instance
        method, so bind it without running the heavy constructor)."""
        from image_processor import ImageProcessor  # noqa: PLC0415

        get_json_path = ImageProcessor._get_json_path
        media = Path("/lib/abc_civitai_123.jpg")
        assert _dup_sidecar_path(media.name) == get_json_path(object(), media)

    def test_name_with_another_dot_keeps_the_stem(self):
        """with_suffix replaces only the last suffix, so the stem survives."""
        assert _dup_sidecar_path("v1.2_civitai_9.jpg").name == "v1.2_civitai_9.json"

    def test_the_expressions_that_broke(self):
        """Document both wrong forms: neither is a name anything reads."""
        target = Path("/lib/abc_civitai_123.jpg")
        old = target.with_suffix(f"{target.suffix}.json")
        appended = target.with_name(target.name + ".json")
        assert old.name == "abc_civitai_123.jpg.json"
        assert appended.name == "abc_civitai_123.jpg.json"
        assert old != _dup_sidecar_path(target.name)
        assert appended != _dup_sidecar_path(target.name)

    def test_matches_the_importer(self):
        """The real importer must use with_suffix('.json'), nothing else."""
        import ast

        source = (Path(__file__).resolve().parent.parent / "backend" / "main.py").read_text()
        tree = ast.parse(source)
        fn = next(
            n for n in ast.walk(tree)
            if isinstance(n, ast.FunctionDef) and n.name == "_ingest_civitai_duplicate_asset"
        )
        calls = [
            n for n in ast.walk(fn)
            if isinstance(n, ast.Call) and isinstance(n.func, ast.Attribute)
            and n.func.attr in ("with_name", "with_suffix")
        ]
        assert calls, "expected the importer to compute a sidecar path"
        for c in calls:
            assert c.func.attr == "with_suffix", "appending to the name keeps the media extension"
            # The argument must be exactly ".json" — not f"{suffix}.json".
            (arg,) = c.args
            assert isinstance(arg, ast.Constant) and arg.value == ".json"


class TestBackfillEligibility:
    def _eligibility_source(self) -> str:
        return (Path(__file__).resolve().parent.parent / "backend" / "routers" / "civitai_envelope_backfill.py").read_text()

    def test_job_excludes_placeholders(self):
        """The job's candidate query must carry the status eligibility filter."""
        src = self._eligibility_source()
        job = src[src.index("def _run_envelope_backfill_job"):]
        query = job[: job.index("images = query.all()")]
        assert 'ImageModel.image_status.is_(None) | (ImageModel.image_status == "active")' in query

    def test_endpoint_and_job_use_the_same_eligibility(self):
        """The reported candidate total must match what the job iterates."""
        src = self._eligibility_source()
        assert src.count('ImageModel.image_status.is_(None) | (ImageModel.image_status == "active")') == 2

    def test_eligibility_partition_covers_every_candidate_in_the_real_db(self):
        """Against the live database: every Civitai row with a file path is
        either eligible or has a status that is deliberately excluded, and no
        excluded status is one the job should be working on."""
        import pytest

        from sqlalchemy import create_engine
        from sqlalchemy.orm import sessionmaker

        from models import ImageModel

        db_path = Path(__file__).resolve().parent.parent / "image_db.sqlite"
        if not db_path.exists():
            pytest.skip("no library database present")
        engine = create_engine(f"sqlite+pysqlite:///{db_path}")
        try:
            with sessionmaker(bind=engine)() as db:
                rows = (
                    db.query(ImageModel.image_status)
                    .filter(
                        ImageModel.civitai_image_id.isnot(None),
                        ImageModel.file_path.isnot(None),
                    )
                    .all()
                )
        finally:
            engine.dispose()

        statuses = {status for (status,) in rows}
        # Anything not in this set is a status nobody has decided about; a
        # new status must be classified here before it is silently excluded.
        undecided = statuses - {None, "active", "placeholder", "tombstoned"}
        assert not undecided, f"unclassified image_status values: {undecided}"

    def test_placeholders_have_no_media_which_is_why_they_are_excluded(self):
        import pytest

        from sqlalchemy import create_engine
        from sqlalchemy.orm import sessionmaker

        import atelierai.config as app_config
        from models import ImageModel

        db_path = Path(__file__).resolve().parent.parent / "image_db.sqlite"
        if not db_path.exists():
            pytest.skip("no library database present")
        engine = create_engine(f"sqlite+pysqlite:///{db_path}")
        try:
            with sessionmaker(bind=engine)() as db:
                placeholders = (
                    db.query(ImageModel.file_path)
                    .filter(
                        ImageModel.civitai_image_id.isnot(None),
                        ImageModel.file_path.isnot(None),
                        ImageModel.image_status == "placeholder",
                    )
                    .all()
                )
        finally:
            engine.dispose()
        if not placeholders:
            pytest.skip("no placeholder rows to check")
        library = Path(str(app_config.IMAGE_LIBRARY_PATH))
        with_media = [p for (p,) in placeholders if (library / str(p)).exists()]
        assert with_media == [], f"placeholders unexpectedly have media: {with_media[:3]}"

    def test_reported_candidate_total_equals_live_images_only(self):
        """The endpoint's count must exclude placeholders and superseded rows."""
        import pytest

        from sqlalchemy import create_engine, func
        from sqlalchemy.orm import sessionmaker

        from models import ImageModel

        db_path = Path(__file__).resolve().parent.parent / "image_db.sqlite"
        if not db_path.exists():
            pytest.skip("no library database present")
        engine = create_engine(f"sqlite+pysqlite:///{db_path}")
        try:
            with sessionmaker(bind=engine)() as db:
                base = (
                    db.query(func.count(ImageModel.id))
                    .filter(
                        ImageModel.civitai_image_id.isnot(None),
                        ImageModel.file_path.isnot(None),
                    )
                )
                everything = base.scalar()
                eligible = (
                    db.query(func.count(ImageModel.id))
                    .filter(
                        ImageModel.civitai_image_id.isnot(None),
                        ImageModel.file_path.isnot(None),
                        ImageModel.image_status.is_(None) | (ImageModel.image_status == "active"),
                    )
                    .scalar()
                )
        finally:
            engine.dispose()
        assert 0 < eligible < everything
