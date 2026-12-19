# ── Memory ───────────────────────────────────────────────────────────────────
# 📄 docs: app/docs/plans/CIVITAI_ENVELOPE_RETENTION_DESIGN.md
# 📄 docs: app/docs/memories/image-api.md
# ──────────────────────────────────────────────────────────────────────────────
"""Unit tests for the CivitAI envelope retention prototype (design §9.1–§9.3).

Covers: envelope construction + canonical hashing, normalized derivation
(full/partial/gone), sidecar section I/O, upsert idempotency (hash-diff
no-write), history capping, tombstone semantics (last-good preserved), and
the critical compat round-trip — a sidecar containing ``civitai_data`` must
survive ``ImageProcessor.save_json_metadata`` rewrites intact.
"""

from __future__ import annotations

import copy
import json
import sys
from pathlib import Path
from typing import Any

_BACKEND = Path(__file__).resolve().parent.parent / "backend"
if str(_BACKEND) not in sys.path:
    sys.path.insert(0, str(_BACKEND))
_SRC = Path(__file__).resolve().parent.parent / "src"
if str(_SRC) not in sys.path:
    sys.path.insert(0, str(_SRC))

from services import civitai_envelope_service as env  # noqa: E402


# ── Fixture data (shaped after real API responses in the API reference) ─────

IMAGE_GET_RESPONSE = {
    "id": 117165031,
    "name": "SSG1WJ9110B8W7X7T3G69VSK00.jpg",
    "url": "95f49958-6194-495d-a49c-6344453df726",
    "height": 1536,
    "width": 1536,
    "hash": "U9G[4%0e0KoeKjE2wJNa00$*~CnhI=NukC^k",
    "createdAt": "2026-01-11T23:49:44.272Z",
    "mimeType": "image/jpeg",
    "nsfwLevel": 16,
    "postId": 25815673,
    "user": {"id": 3319660, "username": "Buzzington", "image": None},
    "stats": {"likeCountAllTime": 5, "collectedCountAllTime": 3},
    "type": "image",
    "onSite": True,
}

GEN_DATA_RESPONSE = {
    "type": "image",
    "process": "txt2img",
    "engine": "comfyui",
    "meta": {
        "baseModel": "Illustrious",
        "prompt": "dutch angle, masterpiece",
        "negativePrompt": "worst quality",
        "cfgScale": 3,
        "steps": 34,
        "sampler": "Euler a",
        "seed": 1339988861,
        "clipSkip": 2,
    },
    "resources": [
        {
            "modelType": "lora",
            "modelName": "concept-lora",
            "strength": 0.7,
            "modelVersionId": 1725302,
        }
    ],
}

VOTABLE_TAGS_RESPONSE = [
    {"id": 1465, "name": "butt", "score": 9, "type": "UserGenerated", "nsfwLevel": 1, "automated": True},
    {"id": 5228, "name": "long hair", "score": 8, "type": "UserGenerated", "nsfwLevel": 1, "automated": True},
]

POST_GET_RESPONSE = {
    "id": 25815673,
    "title": None,
    "publishedAt": "2026-01-11T23:50:24.059Z",
    "availability": "Public",
    "nsfwLevel": 16,
    "user": {"id": 3319660, "username": "Buzzington"},
    "collectionId": None,
}

TRPC_ENVELOPE = {"result": {"data": {"json": IMAGE_GET_RESPONSE}}}


def _image_envelope(response=IMAGE_GET_RESPONSE, status=200):
    return env.build_envelope(
        "image.get", {"id": 117165031, "authed": True}, response, http_status=status
    )


def _fake_fetch_factory(responses: dict[str, tuple[Any, int]], calls: list | None = None):
    """Build a fetch_fn returning canned (response, status) per endpoint."""

    def fetch(endpoint, payload):
        if calls is not None:
            calls.append(endpoint)
        return responses.get(endpoint, (None, 500))

    return fetch


# ── Envelope construction + hashing ─────────────────────────────────────────


class TestEnvelopeConstruction:
    def test_ok_envelope_fields(self):
        e = _image_envelope()
        assert e["status"] == "ok"
        assert e["http_status"] == 200
        assert e["endpoint"] == "image.get"
        assert e["envelope_id"].startswith("sha256:")
        assert e["request"]["payload"] == {"id": 117165031, "authed": True}
        assert e["response"] == IMAGE_GET_RESPONSE

    def test_gone_envelope_404(self):
        e = _image_envelope(response=None, status=404)
        assert e["status"] == "gone"
        assert e["response"] is None
        # content hash of None is still computed (tombstones are data)
        assert e["envelope_id"].startswith("sha256:")

    def test_error_envelope_500(self):
        e = _image_envelope(response=None, status=500)
        assert e["status"] == "error"

    def test_canonical_hash_stable_regardless_of_key_order(self):
        a = env.canonical_hash({"x": 1, "y": 2})
        b = env.canonical_hash({"y": 2, "x": 1})
        assert a == b

    def test_canonical_hash_matches_cache_service_semantics(self):
        # The DB cache service computes the same hash — cross-reference rule.
        import hashlib

        payload = json.dumps(
            IMAGE_GET_RESPONSE, sort_keys=True, separators=(",", ":"), ensure_ascii=True
        )
        expected = hashlib.sha256(payload.encode("utf-8")).hexdigest()
        assert env.canonical_hash(IMAGE_GET_RESPONSE) == expected

    def test_envelope_id_differs_on_changed_response(self):
        changed = dict(IMAGE_GET_RESPONSE)
        changed["stats"] = {"likeCountAllTime": 6, "collectedCountAllTime": 3}
        assert env.envelope_id_for(IMAGE_GET_RESPONSE) != env.envelope_id_for(changed)


# ── Normalized derivation ───────────────────────────────────────────────────


class TestDeriveNormalized:
    def test_full_evidence_set(self):
        envelopes = {
            "image.get": [_image_envelope()],
            "image.getGenerationData": [
                env.build_envelope(
                    "image.getGenerationData",
                    {"id": 117165031, "authed": True},
                    GEN_DATA_RESPONSE,
                    http_status=200,
                )
            ],
            "tag.getVotableTags": [
                env.build_envelope(
                    "tag.getVotableTags",
                    {"id": 117165031, "type": "image", "authed": True},
                    VOTABLE_TAGS_RESPONSE,
                    http_status=200,
                )
            ],
            "post.get": [
                env.build_envelope(
                    "post.get", {"id": 25815673, "authed": True}, POST_GET_RESPONSE, http_status=200
                )
            ],
        }
        n = env.derive_normalized(envelopes)

        assert n["image"]["image_id"] == 117165031
        assert n["image"]["created_at"] == "2026-01-11T23:49:44.272Z"
        assert n["image"]["nsfw_level"] == 16
        assert n["image"]["post_id"] == 25815673
        assert n["image"]["username"] == "Buzzington"
        assert n["generation"]["base_model"] == "Illustrious"
        assert n["generation"]["seed"] == 1339988861
        assert n["generation"]["resources"][0]["modelType"] == "lora"
        assert [t["name"] for t in n["tags"]] == ["butt", "long hair"]
        assert n["post"]["published_at"] == "2026-01-11T23:50:24.059Z"
        assert n["derivation_version"] == env.DERIVATION_VERSION

    def test_partial_evidence_degrades_gracefully(self):
        n = env.derive_normalized({"image.get": [_image_envelope()]})
        assert n["image"]["image_id"] == 117165031
        assert "generation" not in n
        assert "tags" not in n
        assert "post" not in n

    def test_promoted_nsfw_level_uses_normalized_image(self):
        from services.metadata_extraction import compute_promoted_columns

        normalized = env.derive_normalized({"image.get": [_image_envelope()]})
        payload = {"civitai_data": {"normalized": normalized}}
        assert compute_promoted_columns(payload)["civitai_nsfw_level"] == 16

    def test_promoted_nsfw_level_falls_back_to_legacy_metadata(self):
        from services.metadata_extraction import extract_civitai_nsfw_level

        cases = [
            ({"civitai": {"nsfwLevel": 1}}, 1),
            ({"civitai": {"image": {"nsfwLevel": " 2 "}}}, 2),
            ({"civitai_data": {"image": {"nsfwLevel": 4}}}, 4),
            ({"civitai_data": {"normalized": {}}, "civitai": {"nsfwLevel": 8}}, 8),
            ({"civitai_data": {"normalized": {"image": {"nsfw_level": None}}},
              "civitai": {"nsfwLevel": 16}}, 16),
            ({"civitai_data": {"normalized": {"image": {"nsfw_level": 0}}}}, 0),
            ({"civitai_data": {"normalized": "invalid"}, "civitai": {"nsfwLevel": True}}, None),
        ]
        for payload, expected in cases:
            assert extract_civitai_nsfw_level(payload) == expected

    def test_sidecar_backfill_fills_only_missing_rating(self, tmp_path, monkeypatch):
        from types import SimpleNamespace

        from database import Base
        from models import ImageModel
        from sqlalchemy import create_engine
        from sqlalchemy.orm import Session

        monkeypatch.syspath_prepend(str(Path(__file__).resolve().parent.parent / "scripts"))
        from backfill_image_columns import (
            BackfillStats,
            _load_sidecar,
            _merge_payload,
            backfill_image,
        )
        from services.metadata_extraction import compute_promoted_columns

        engine = create_engine("sqlite:///:memory:")
        Base.metadata.create_all(engine)
        sidecar = {"civitai_data": {"normalized": {"image": {"nsfw_level": 16}}}}
        (tmp_path / "missing.json").write_text(json.dumps(sidecar), encoding="utf-8")
        (tmp_path / "existing.json").write_text(json.dumps(sidecar), encoding="utf-8")
        with Session(engine) as db:
            missing = ImageModel(file_path="missing.png", file_name="missing.png", file_hash="missing",
                                 user_nsfw_rating="pg", user_nsfw_safety_class="safe")
            existing = ImageModel(file_path="existing.png", file_name="existing.png", file_hash="existing",
                                  civitai_nsfw_level=2)
            db.add_all([missing, existing])
            db.flush()
            loaded = _load_sidecar(str(tmp_path), missing.file_path)
            assert compute_promoted_columns(_merge_payload(missing, loaded))["civitai_nsfw_level"] == 16
            tag_service = SimpleNamespace(extract_image_scope_tag_names=lambda *args, **kwargs: {})
            taxonomy = SimpleNamespace(normalize_text=lambda value: value)
            for image in (missing, existing):
                backfill_image(db, image, image_library_path=str(tmp_path), gallery_tag_svc=tag_service,
                               tax=taxonomy, term_cache=None, stats=BackfillStats(), dry_run=False)
            db.refresh(missing)
            db.refresh(existing)
            assert missing.civitai_nsfw_level == 16
            assert existing.civitai_nsfw_level == 2
            assert (missing.user_nsfw_rating, missing.user_nsfw_safety_class) == ("pg", "safe")

            missing.civitai_nsfw_level = None
            db.flush()

            def unexpected_tags(*args, **kwargs):
                raise AssertionError("NSFW-only mode must not process tags")

            tag_service.extract_image_scope_tag_names = unexpected_tags
            for dry_run in (True, False):
                stats = BackfillStats()
                backfill_image(db, missing, image_library_path=str(tmp_path), gallery_tag_svc=tag_service,
                               tax=taxonomy, term_cache=None, stats=stats, dry_run=dry_run, nsfw_only=True)
                db.refresh(missing)
                assert missing.civitai_nsfw_level == (None if dry_run else 16)
                assert stats.columns_updated == 1
        engine.dispose()

    def test_tag_backfill_reuses_existing_authority_term_without_creating_concepts(self, monkeypatch):
        from database import Base
        from models import AuthorityTerm, Concept, ImageConceptObservation, ImageModel, TagAuthority
        from services.taxonomy_service import TaxonomyService
        from sqlalchemy import create_engine
        from sqlalchemy.orm import Session

        monkeypatch.syspath_prepend(str(Path(__file__).resolve().parent.parent / "scripts"))
        from backfill_image_columns import BackfillStats, _TermCache, _create_observations

        engine = create_engine("sqlite:///:memory:")
        Base.metadata.create_all(engine)
        with Session(engine) as db:
            image = ImageModel(file_path="tag.png", file_name="tag.png", file_hash="tag")
            authority = TagAuthority(name="danbooru")
            db.add_all([image, authority])
            db.flush()
            term = AuthorityTerm(authority_id=authority.id, external_name="existing",
                                 normalized_external_name="existing")
            db.add(term)
            db.flush()
            db.add(ImageConceptObservation(image_id=image.id, authority_id=authority.id,
                                           authority_term_id=term.id, is_present=False))
            db.flush()

            stats = BackfillStats()
            _create_observations(db, image.id, {"danbooru": {"existing", "new one", "another"}},
                                 _TermCache(), TaxonomyService(), stats, False)
            db.flush()
            observations = db.query(ImageConceptObservation).filter_by(image_id=image.id).all()
            assert len(observations) == 3
            assert db.query(Concept).count() == 0
            assert all(observation.concept_id is None for observation in observations)
            assert db.query(ImageConceptObservation).filter_by(authority_term_id=term.id).one().is_present is False
            assert stats.observations_skipped == 1
        engine.dispose()

    def test_backfill_recovers_after_failed_image(self, tmp_path, monkeypatch):
        from database import Base
        from models import ImageModel
        from sqlalchemy import create_engine
        from sqlalchemy.orm import sessionmaker

        monkeypatch.syspath_prepend(str(Path(__file__).resolve().parent.parent / "scripts"))
        import backfill_image_columns as backfill

        engine = create_engine("sqlite:///:memory:")
        Base.metadata.create_all(engine)
        sessions = sessionmaker(bind=engine)
        with sessions() as db:
            db.add_all([
                ImageModel(file_path=f"{name}.png", file_name=f"{name}.png", file_hash=name,
                           image_status="active")
                for name in ("first", "failure", "last")
            ])
            db.commit()

        def fake_backfill(db, image, *, stats, **kwargs):
            stats.images_scanned += 1
            if image.file_name == "failure.png":
                db.add(ImageModel(file_path="first.png", file_name="duplicate.png", file_hash="duplicate"))
                db.flush()
            image.civitai_nsfw_level = 16
            stats.columns_updated += 1

        monkeypatch.setattr(backfill, "SessionLocal", sessions)
        monkeypatch.setattr(backfill, "_ensure_schema", lambda: None)
        monkeypatch.setattr(backfill, "backfill_image", fake_backfill)
        monkeypatch.setattr(backfill, "IMAGE_LIBRARY_PATH", str(tmp_path))
        stats = backfill.run_backfill(batch_size=10, nsfw_only=True)
        with sessions() as db:
            values = {row.file_name: row.civitai_nsfw_level for row in db.query(ImageModel)}
        assert values == {"first.png": 16, "failure.png": None, "last.png": 16}
        assert (stats.images_scanned, stats.columns_updated, stats.errors) == (3, 2, 1)
        engine.dispose()

    def test_nsfw_preview_does_not_change_schema_or_rows(self, tmp_path, monkeypatch):
        from database import Base
        from models import ImageModel
        from sqlalchemy import create_engine
        from sqlalchemy.orm import sessionmaker

        monkeypatch.syspath_prepend(str(Path(__file__).resolve().parent.parent / "scripts"))
        import backfill_image_columns as backfill

        engine = create_engine("sqlite:///:memory:")
        Base.metadata.create_all(engine)
        sessions = sessionmaker(bind=engine)
        with sessions() as db:
            db.add_all([
                ImageModel(file_path=f"preview{number}.png", file_name=f"preview{number}.png",
                           file_hash=f"preview{number}", image_status="active")
                for number in range(3)
            ])
            db.commit()
        for number in range(3):
            (tmp_path / f"preview{number}.json").write_text(json.dumps({
                "civitai_data": {"normalized": {"image": {"nsfw_level": 16}}},
            }), encoding="utf-8")

        def unexpected_schema_change():
            raise AssertionError("NSFW-only dry run must not change the schema")

        monkeypatch.setattr(backfill, "SessionLocal", sessions)
        monkeypatch.setattr(backfill, "_ensure_schema", unexpected_schema_change)
        monkeypatch.setattr(backfill, "IMAGE_LIBRARY_PATH", str(tmp_path))
        stats = backfill.run_backfill(batch_size=1, dry_run=True, nsfw_only=True)
        with sessions() as db:
            assert all(image.civitai_nsfw_level is None for image in db.query(ImageModel))
        assert (stats.columns_updated, stats.errors) == (3, 0)
        stats = backfill.run_backfill(batch_size=1, nsfw_only=True)
        with sessions() as db:
            assert all(image.civitai_nsfw_level == 16 for image in db.query(ImageModel))
        assert (stats.columns_updated, stats.errors) == (3, 0)
        engine.dispose()

    def test_trpc_envelope_unwrapping(self):
        # Envelopes may store the full tRPC wire shape; derivation unwraps.
        n = env.derive_normalized(
            {"image.get": [_image_envelope(response=TRPC_ENVELOPE)]}
        )
        assert n["image"]["image_id"] == 117165031

    def test_empty_envelopes(self):
        n = env.derive_normalized({})
        assert n == {
            "derived_at": n["derived_at"],
            "derivation_version": env.DERIVATION_VERSION,
        }

    def test_non_dict_entries_ignored(self):
        n = env.derive_normalized({"tag.getVotableTags": ["not-a-dict", None]})
        assert "tags" not in n

    def test_bad_timestamp_rejected(self):
        bad = dict(IMAGE_GET_RESPONSE)
        bad["createdAt"] = "not-a-date"
        n = env.derive_normalized({"image.get": [_image_envelope(response=bad)]})
        assert n["image"]["created_at"] is None


# ── Section I/O ─────────────────────────────────────────────────────────────


class TestSectionIO:
    def test_read_missing_file(self, tmp_path):
        assert env.read_section(tmp_path / "nope.json") == {}

    def test_round_trip_preserves_other_keys(self, tmp_path):
        sidecar = tmp_path / "abc.jpg.json"
        sidecar.write_text(
            json.dumps({"file_hash": "abc", "width": 100, "existing": "keep-me"})
        )
        section = {"schema_version": 1, "envelopes": {}}
        assert env.write_section(sidecar, section)
        data = json.loads(sidecar.read_text())
        assert data["file_hash"] == "abc"
        assert data["existing"] == "keep-me"
        assert data["civitai_data"] == section
        assert env.read_section(sidecar) == section

    def test_write_creates_file(self, tmp_path):
        sidecar = tmp_path / "new.json"
        assert env.write_section(sidecar, {"schema_version": 1})
        assert sidecar.exists()

    def test_corrupt_file_read(self, tmp_path):
        sidecar = tmp_path / "bad.json"
        sidecar.write_text("{not json")
        assert env.read_section(sidecar) == {}


# ── Upsert engine ───────────────────────────────────────────────────────────


class TestUpsert:
    def _service(self, responses, calls=None):
        return env.EnvelopeService(_fake_fetch_factory(responses, calls))

    def test_first_upsert_writes_envelope_and_normalized(self, tmp_path):
        sidecar = tmp_path / "img.json"
        svc = self._service({"image.get": (IMAGE_GET_RESPONSE, 200)})
        svc.upsert_envelope(
            sidecar, 117165031, "image.get", {"id": 117165031, "authed": True}, post_id=25815673
        )
        stored = env.read_section(sidecar)
        assert stored["envelopes"]["image.get"][0]["status"] == "ok"
        assert stored["normalized"]["image"]["image_id"] == 117165031
        assert stored["provenance"]["image_id"] == 117165031
        assert stored["last_verified"]["image.get"]

    def test_identical_refetch_no_envelope_write(self, tmp_path):
        sidecar = tmp_path / "img.json"
        calls = []
        svc = self._service({"image.get": (IMAGE_GET_RESPONSE, 200)}, calls)
        svc.upsert_envelope(sidecar, 1, "image.get", {"id": 1})
        first = env.read_section(sidecar)
        first_envelopes = first["envelopes"]["image.get"]

        # Second identical fetch: envelope list must NOT grow.
        svc.upsert_envelope(sidecar, 1, "image.get", {"id": 1})
        second = env.read_section(sidecar)
        assert second["envelopes"]["image.get"] == first_envelopes
        assert len(second["envelopes"]["image.get"]) == 1
        assert calls == ["image.get", "image.get"]

    def test_changed_response_appends(self, tmp_path):
        sidecar = tmp_path / "img.json"
        changed = copy.deepcopy(IMAGE_GET_RESPONSE)
        changed["stats"]["likeCountAllTime"] = 99
        svc = self._service({"image.get": (IMAGE_GET_RESPONSE, 200)})
        svc.upsert_envelope(sidecar, 1, "image.get", {"id": 1})

        svc2 = self._service({"image.get": (changed, 200)})
        svc2.upsert_envelope(sidecar, 1, "image.get", {"id": 1})
        stored = env.read_section(sidecar)
        entries = stored["envelopes"]["image.get"]
        assert len(entries) == 2
        assert entries[0]["response"]["stats"]["likeCountAllTime"] == 99
        assert entries[1]["response"]["stats"]["likeCountAllTime"] == 5
        # normalized re-derived from the NEWEST
        assert stored["normalized"]["image"]["stats"]["like_count"] == 99

    def test_history_cap(self, tmp_path):
        sidecar = tmp_path / "img.json"
        svc = self._service({"image.get": (IMAGE_GET_RESPONSE, 200)})
        svc.upsert_envelope(sidecar, 1, "image.get", {"id": 1})
        for i in range(5):
            variant = copy.deepcopy(IMAGE_GET_RESPONSE)
            variant["name"] = f"v{i}.jpg"
            svc2 = self._service({"image.get": (variant, 200)})
            svc2.upsert_envelope(sidecar, 1, "image.get", {"id": 1})
        stored = env.read_section(sidecar)
        assert len(stored["envelopes"]["image.get"]) == env.ENVELOPE_HISTORY_CAP

    def test_gone_tombstone_preserves_last_good_and_normalized(self, tmp_path):
        sidecar = tmp_path / "img.json"
        svc = self._service({"image.get": (IMAGE_GET_RESPONSE, 200)})
        svc.upsert_envelope(sidecar, 1, "image.get", {"id": 1})

        # Image disappears upstream → 404.
        svc2 = self._service({"image.get": (None, 404)})
        svc2.upsert_envelope(sidecar, 1, "image.get", {"id": 1})
        stored = env.read_section(sidecar)
        entries = stored["envelopes"]["image.get"]

        assert entries[0]["status"] == "gone"
        assert entries[0]["http_status"] == 404
        # Last-good envelope remains as the following entry.
        assert entries[1]["status"] == "ok"
        assert entries[1]["response"]["id"] == 117165031
        # normalized NOT cleared by the tombstone.
        assert stored["normalized"]["image"]["image_id"] == 117165031

    def test_recovery_from_gone_does_not_duplicate(self, tmp_path):
        """tombstone → ok recovery re-fronts the existing ok envelope
        instead of appending a duplicate (2026-12-16 prototype finding)."""
        sidecar = tmp_path / "img.json"
        svc = self._service({"image.get": (IMAGE_GET_RESPONSE, 200)})
        svc.upsert_envelope(sidecar, 1, "image.get", {"id": 1})
        svc2 = self._service({"image.get": (None, 404)})
        svc2.upsert_envelope(sidecar, 1, "image.get", {"id": 1})

        # Image comes back (or cache replay returns the good row again).
        svc3 = self._service({"image.get": (IMAGE_GET_RESPONSE, 200)})
        svc3.upsert_envelope(sidecar, 1, "image.get", {"id": 1})
        stored = env.read_section(sidecar)
        entries = stored["envelopes"]["image.get"]

        assert len(entries) == 2, "recovery must not append a duplicate"
        assert entries[0]["status"] == "ok"  # re-fronted
        assert entries[1]["status"] == "gone"  # tombstone kept as history
        ids = [e["envelope_id"] for e in entries]
        assert len(set(ids)) == len(ids), "envelope ids must stay unique"


# ── CRITICAL: compat round-trip through ImageProcessor.save_json_metadata ────


class TestSidecarCompatRoundTrip:
    def test_civitai_data_survives_processor_rewrite(self, tmp_path, monkeypatch):
        """The one place the section could be silently dropped: a metadata
        PATCH triggering _write_json_sidecar must preserve civitai_data
        (via json_only_fields preservation). Verifies design §8.
        """
        from image_processor import ImageProcessor  # noqa: PLC0415
        from database import Base  # noqa: PLC0415
        from sqlalchemy import create_engine  # noqa: PLC0415
        from sqlalchemy.orm import sessionmaker  # noqa: PLC0415

        engine = create_engine(
            f"sqlite+pysqlite:///{tmp_path / 'compat.sqlite'}",
            connect_args={"check_same_thread": False},
        )
        Base.metadata.create_all(engine)
        Session = sessionmaker(bind=engine)
        db = Session()

        library = tmp_path / "library"
        library.mkdir()
        image_file = library / "test.jpg"
        image_file.write_bytes(b"\xff\xd8\xff\xe0 fake jpeg")

        try:
            processor = ImageProcessor(str(image_file), db, str(library))
            # First write: establish the sidecar with civitai_data.
            processor.save_json_metadata(image_file)
            section = env.read_section(library / "test.json")
            assert section == {}
            assert (library / "test.json").exists()

            # Inject the envelope section (simulating the prototype run).
            env.write_section(
                library / "test.json",
                {
                    "schema_version": 1,
                    "provenance": {"domain": "civitai.red", "image_id": 1, "post_id": None},
                    "normalized": {"image": {"image_id": 1, "created_at": "2026-01-01T00:00:00Z"}},
                    "envelopes": {"image.get": [env.build_envelope("image.get", {"id": 1}, IMAGE_GET_RESPONSE, http_status=200)]},
                    "last_verified": {"image.get": "2026-12-16T00:00:00+00:00"},
                },
            )
            before = env.read_section(library / "test.json")
            assert before["envelopes"]

            # Rewrite via the processor (the PATCH path).
            processor.save_json_metadata(image_file, additional_data={"user_tags": ["x"]})

            after = env.read_section(library / "test.json")
            assert after["envelopes"] == before["envelopes"], (
                "civitai_data.envelopes was dropped by save_json_metadata!"
            )
            assert after["normalized"] == before["normalized"]
            assert after["provenance"] == before["provenance"]
            assert after["last_verified"] == before["last_verified"]
            # The PATCH's additional data also landed.
            data = json.loads((library / "test.json").read_text())
            assert data["user_tags"] == ["x"]
        finally:
            db.close()
            engine.dispose()


# ── Promotion helper ────────────────────────────────────────────────────────


class TestNormalizedCreatedAt:
    def test_extract(self):
        section = {"normalized": {"image": {"created_at": "2026-01-11T23:49:44.272Z"}}}
        dt = env.normalized_created_at(section)
        assert dt is not None and dt.year == 2026 and dt.month == 1

    def test_missing(self):
        assert env.normalized_created_at({}) is None
        assert env.normalized_created_at({"normalized": {}}) is None

    def test_bad_value(self):
        assert env.normalized_created_at({"normalized": {"image": {"created_at": "junk"}}}) is None
