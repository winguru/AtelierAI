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
