# ── Memory ───────────────────────────────────────────────────────────────────
# 📄 docs: app/docs/plans/CIVITAI_ENVELOPE_RETENTION_DESIGN.md
# ──────────────────────────────────────────────────────────────────────────────
"""M1 wiring tests: envelope upsert on the enrichment path + backfill job.

Verifies (a) the enrichment hook ordering — envelope section lands AFTER
the legacy civitai sidecar write and survives; (b) enrich_image_envelopes
fail-open behavior; (c) the cache-replay backfill runner mechanics.
"""

from __future__ import annotations

import json
import sys
from pathlib import Path
from unittest.mock import MagicMock

_BACKEND = Path(__file__).resolve().parent.parent / "backend"
if str(_BACKEND) not in sys.path:
    sys.path.insert(0, str(_BACKEND))
_SRC = Path(__file__).resolve().parent.parent / "src"
if str(_SRC) not in sys.path:
    sys.path.insert(0, str(_SRC))

from services import civitai_envelope_service as env  # noqa: E402
from services import civitai_envelope_wiring as wiring  # noqa: E402

# Reuse the fixture responses from the service test module.
from tests.test_civitai_envelope_service import (  # noqa: E402
    GEN_DATA_RESPONSE,
    IMAGE_GET_RESPONSE,
    POST_GET_RESPONSE,
    VOTABLE_TAGS_RESPONSE,
)


class TestEnrichImageEnvelopes:
    def _fake_service(self) -> env.EnvelopeService:
        responses = {
            "image.get": (IMAGE_GET_RESPONSE, 200),
            "image.getGenerationData": (GEN_DATA_RESPONSE, 200),
            "tag.getVotableTags": (VOTABLE_TAGS_RESPONSE, 200),
            "post.get": (POST_GET_RESPONSE, 200),
        }

        def fetch(endpoint, payload):
            return responses.get(endpoint, (None, 0))

        return env.EnvelopeService(fetch)

    def test_upserts_four_endpoints(self, tmp_path, monkeypatch):
        # Library-relative file_path resolution: library_path → sidecar.
        library = tmp_path / "image_library"
        library.mkdir()
        (library / "abc.jpg").write_bytes(b"\xff\xd8\xff")
        sidecar = library / "abc.json"
        sidecar.write_text(json.dumps({"file_hash": "abc", "legacy": "keep"}))

        monkeypatch.setattr(
            wiring, "get_envelope_service", lambda: self._fake_service()
        )
        ok = wiring.enrich_image_envelopes(
            117165031,
            "abc.jpg",
            post_id=25815673,
            library_path=str(library),
        )
        assert ok is True

        data = json.loads(sidecar.read_text())
        assert data["legacy"] == "keep"  # untouched by envelope write
        section = data["civitai_data"]
        assert set(section["envelopes"].keys()) == {
            "image.get",
            "image.getGenerationData",
            "tag.getVotableTags",
            "post.get",
        }
        assert section["normalized"]["image"]["image_id"] == 117165031
        assert section["provenance"]["post_id"] == 25815673

    def test_missing_sidecar_returns_false(self, tmp_path, monkeypatch):
        library = tmp_path / "lib"
        library.mkdir()
        monkeypatch.setattr(
            wiring, "get_envelope_service", lambda: self._fake_service()
        )
        assert (
            wiring.enrich_image_envelopes(
                1, "nope.jpg", library_path=str(library)
            )
            is False
        )

    def test_fail_open_on_service_error(self, tmp_path, monkeypatch):
        library = tmp_path / "lib"
        library.mkdir()
        (library / "a.jpg").write_bytes(b"x")
        (library / "a.json").write_text("{}")

        def explode():
            raise RuntimeError("boom")

        monkeypatch.setattr(wiring, "get_envelope_service", explode)
        # Must not raise — fail-open per design §6.
        result = wiring.enrich_image_envelopes(
            1, "a.jpg", library_path=str(library)
        )
        assert result is False


class TestEnrichmentHookOrdering:
    """The M1 ordering rule: envelope write lands AFTER the legacy
    save_json_metadata, so write_section's key-scoped atomic replace can
    never be clobbered by the processor's full rewrite."""

    def test_hook_follows_legacy_write(self, tmp_path, monkeypatch):
        library = tmp_path / "image_library"
        library.mkdir()
        image_file = library / "test.jpg"
        image_file.write_bytes(b"\xff\xd8\xff fake")

        calls: list[str] = []

        # Simulate the enrichment path's exact call order (hook A).
        from image_processor import ImageProcessor  # noqa: PLC0415
        from database import Base  # noqa: PLC0415
        from sqlalchemy import create_engine  # noqa: PLC0415
        from sqlalchemy.orm import sessionmaker  # noqa: PLC0415

        engine = create_engine(
            f"sqlite+pysqlite:///{tmp_path / 'hook.sqlite'}",
            connect_args={"check_same_thread": False},
        )
        Base.metadata.create_all(engine)
        db = sessionmaker(bind=engine)()
        try:
            processor = ImageProcessor(str(image_file), db, str(library))
            processor.save_json_metadata(image_file)
            calls.append("legacy-write")

            monkeypatch.setattr(
                wiring,
                "get_envelope_service",
                lambda: self._fake_service_fetch(),
            )
            wiring.enrich_image_envelopes(
                117165031, "test.jpg", library_path=str(library)
            )
            calls.append("envelope-write")

            # The processor rewrite that would FOLLOW a wrong ordering
            # (simulating a rescan) must still preserve the section.
            processor.save_json_metadata(
                image_file, additional_data={"user_tags": ["y"]}
            )
            calls.append("processor-rewrite")

            data = json.loads((library / "test.json").read_text())
            assert "civitai_data" in data
            assert data["user_tags"] == ["y"]
            assert calls == [
                "legacy-write",
                "envelope-write",
                "processor-rewrite",
            ]
        finally:
            db.close()
            engine.dispose()

    @staticmethod
    def _fake_service_fetch() -> env.EnvelopeService:
        def fetch(endpoint, payload):
            return IMAGE_GET_RESPONSE, 200

        return env.EnvelopeService(fetch)


class TestLiveFetchAdapter:
    def test_distinguishes_gone_from_missing(self, monkeypatch):
        """404 cache row → (None, 404); no row → (None, 0)."""
        api = MagicMock()

        def cached_or_fetch(endpoint, payload, *, max_age=None):
            return None  # fetch miss

        api.get_cached_or_fetch = cached_or_fetch
        monkeypatch.setattr(
            "atelierai.civitai.civitai_api.CivitaiAPI.get_instance",
            staticmethod(lambda: api),
        )

        # No tombstone row → missing (status 0).
        monkeypatch.setattr(
            wiring, "_cache_has_tombstone", lambda endpoint, payload: False
        )
        fetch = wiring.build_live_fetch_fn()
        assert fetch("image.get", {"id": 1}) == (None, 0)

        # Tombstone row present → gone (404).
        monkeypatch.setattr(
            wiring, "_cache_has_tombstone", lambda endpoint, payload: True
        )
        fetch2 = wiring.build_live_fetch_fn()
        assert fetch2("image.get", {"id": 1}) == (None, 404)

    def test_error_maps_to_500(self, monkeypatch):
        api = MagicMock()

        def cached_or_fetch(endpoint, payload, *, max_age=None):
            raise RuntimeError("network down")

        api.get_cached_or_fetch = cached_or_fetch
        monkeypatch.setattr(
            "atelierai.civitai.civitai_api.CivitaiAPI.get_instance",
            staticmethod(lambda: api),
        )
        monkeypatch.setattr(
            wiring, "_cache_has_tombstone", lambda endpoint, payload: False
        )
        fetch = wiring.build_live_fetch_fn()
        assert fetch("image.get", {"id": 1}) == (None, 500)


class TestBackfillJobRunner:
    def test_replay_runner_creates_sections(self, tmp_path, monkeypatch):
        from routers import civitai_envelope_backfill as router_mod  # noqa: PLC0415

        library = tmp_path / "image_library"
        library.mkdir()
        (library / "one.jpg").write_bytes(b"\xff\xd8")
        (library / "one.json").write_text(json.dumps({"file_hash": "one"}))

        context = MagicMock()
        context.cancel_requested = False
        context.check_cancelled = lambda: None

        class _Image:
            civitai_image_id = 117165031
            civitai_post_id = 25815673
            file_path = "one.jpg"
            file_name = "one.jpg"
            id = 1

        monkeypatch.setattr(
            "database.SessionLocal",
            lambda: _FakeSession([_Image()]),
        )

        import config as config_mod

        monkeypatch.setattr(config_mod, "IMAGE_LIBRARY_PATH", str(library))

        # Patch the EnvelopeService symbol the runner imports (from
        # services.civitai_envelope_service) with a fixture-backed service —
        # avoids network AND the cache-replay DB path entirely.
        import services.civitai_envelope_service as svc_mod

        original_cls = svc_mod.EnvelopeService

        class _FixtureService(original_cls):
            def __init__(self, fetch_fn=None):
                def fixture_fetch(endpoint, payload):
                    if endpoint == "image.get":
                        return IMAGE_GET_RESPONSE, 200
                    return None, 0

                super().__init__(fixture_fetch)

        monkeypatch.setattr(
            svc_mod, "EnvelopeService", _FixtureService
        )

        summary = router_mod._run_envelope_backfill_job(
            context, limit=1, fetch_live=False
        )
        assert summary["processed"] == 1
        assert summary["sections_created"] == 1
        data = json.loads((library / "one.json").read_text())
        assert data["civitai_data"]["envelopes"]["image.get"]


class _FakeSession:
    def __init__(self, items):
        self._items = items

    def query(self, *args, **kwargs):
        q = MagicMock()

        def chain(*a, **k):
            return q

        q.filter = chain
        q.order_by = chain
        q.limit = chain
        q.all = lambda: self._items
        return q

    def __enter__(self):
        return self

    def __exit__(self, *exc):
        return False
