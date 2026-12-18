# ── Memory ───────────────────────────────────────────────────────────────────
# 📄 docs: app/docs/memories/civitai-integration.md
# 🀄 docs: app/docs/memories/civitai-cache.md
# 🀄 docs: app/docs/memories/civitai-sync-tasks.md
# ──────────────────────────────────────────────────────────────────────────────
"""Tests for CivitAI UUID recovery when image.get returns ``url: null``.

As of 2026-11-16 CivitAI's ``image.get`` tRPC response no longer includes
the ``url`` field (the media UUID). ``_resolve_civitai_image_target``
previously raised ``502 CivitAI image X did not include a downloadable URL``
for every import. The pipeline now recovers the UUID from:

1. ``CivitaiSearchImage.uuid`` (Search Lab staging / rating / preserve).
2. The preserved-media sidecar ``source_url``.
3. ``image.getInfinite`` post listing items (remote fallback, only when
   the UUID is missing everywhere locally).

These tests exercise the two local recovery helpers in isolation and the
resolve-level fallback wiring with a stubbed API + DB.
"""

from types import SimpleNamespace
from unittest.mock import MagicMock

import main
import pytest


# main.py does `from services.civitai_search_media import ...` — patch THAT
# module instance ('services.*'), NOT 'backend.services.*' (with both app/
# and app/backend on PYTHONPATH they are two distinct module objects, and
# only the former is wired into main's functions).
from services import civitai_search_media as media_cache


@pytest.fixture(autouse=True)
def _isolated_media_cache(monkeypatch, tmp_path):
    """Redirect the media cache root AND the absolute-path base to a temp dir."""
    cache_root = tmp_path / "civitai_search_media"
    monkeypatch.setattr(media_cache, "_cache_root", cache_root)
    monkeypatch.setattr(media_cache, "_image_locks", {})
    monkeypatch.setattr(
        media_cache,
        "app_config",
        SimpleNamespace(IMAGE_RESOURCES_PATH=str(tmp_path)),
    )
    yield


def _stub_db_with_search_row(row_kwargs: dict | None):
    """Build a SessionLocal stub whose query returns a CivitaiSearchImage row.

    ``row_kwargs=None`` produces a session that raises on import of models
    (simulating DB unavailable) — used to exercise the fail-open path.
    """
    row = SimpleNamespace(**row_kwargs) if row_kwargs else None
    db = MagicMock()
    db.query.return_value.filter.return_value.first.return_value = row
    session = MagicMock()
    session.__enter__.return_value = db
    session.__exit__.return_value = False
    return session


class TestLookupLocalCivitaiUuid:
    def test_recovers_uuid_from_search_image_row(self, monkeypatch):
        monkeypatch.setattr(
            main,
            "SessionLocal",
            lambda: _stub_db_with_search_row(
                {"uuid": "c0d8f114-0484-4424-a4c1-9f1a446ab9f3"}
            ),
        )
        assert (
            main._lookup_local_civitai_uuid(123135285)
            == "c0d8f114-0484-4424-a4c1-9f1a446ab9f3"
        )

    def test_extracts_uuid_from_legacy_full_url_row(self, monkeypatch):
        legacy = (
            "https://image.civitai.com/xG1nkqKTMzGDvpLrqFT7WA/"
            "c0d8f114-0484-4424-a4c1-9f1a446ab9f3/original=true/foo.jpeg"
        )
        monkeypatch.setattr(
            main,
            "SessionLocal",
            lambda: _stub_db_with_search_row({"uuid": legacy}),
        )
        assert (
            main._lookup_local_civitai_uuid(123135285)
            == "c0d8f114-0484-4424-a4c1-9f1a446ab9f3"
        )

    def test_search_row_without_uuid_returns_none(self, monkeypatch):
        monkeypatch.setattr(
            main,
            "SessionLocal",
            lambda: _stub_db_with_search_row({"uuid": None}),
        )
        monkeypatch.setattr(
            media_cache, "get_preserved_search_media", lambda _id: None
        )
        # main imported the function by value — patch its reference too.
        monkeypatch.setattr(main, "get_preserved_search_media", lambda _id: None)
        assert main._lookup_local_civitai_uuid(123135285) is None

    def test_recovers_uuid_from_preserved_media_sidecar(self, monkeypatch):
        # DB row exists but has no uuid; preserved sidecar carries a full
        # CDN source_url embedding the uuid.
        monkeypatch.setattr(
            main,
            "SessionLocal",
            lambda: _stub_db_with_search_row({"uuid": None}),
        )
        preserved = SimpleNamespace(
            source_url=(
                "https://image.civitai.com/xG1nkqKTMzGDvpLrqFT7WA/"
                "c0d8f114-0484-4424-a4c1-9f1a446ab9f3/original=true/"
                "c0d8f114-0484-4424-a4c1-9f1a446ab9f3"
            )
        )
        monkeypatch.setattr(main, "get_preserved_search_media", lambda _id: preserved)
        assert (
            main._lookup_local_civitai_uuid(123135285)
            == "c0d8f114-0484-4424-a4c1-9f1a446ab9f3"
        )

    def test_db_failure_fails_open_to_none(self, monkeypatch):
        def _boom():
            raise RuntimeError("db unavailable")

        monkeypatch.setattr(main, "SessionLocal", _boom)
        monkeypatch.setattr(main, "get_preserved_search_media", lambda _id: None)
        assert main._lookup_local_civitai_uuid(1) is None


class TestFetchCivitaiUuidFromPost:
    def test_finds_matching_item_uuid(self):
        api = MagicMock()
        api.fetch_post_images.return_value = [
            {"id": 1, "url": "11111111-1111-1111-1111-111111111111"},
            {"id": 123135285, "url": "c0d8f114-0484-4424-a4c1-9f1a446ab9f3"},
        ]
        assert (
            main._fetch_civitai_uuid_from_post(api, 123135285, 27012454)
            == "c0d8f114-0484-4424-a4c1-9f1a446ab9f3"
        )

    def test_missing_post_id_returns_none_without_network(self):
        api = MagicMock()
        assert main._fetch_civitai_uuid_from_post(api, 1, None) is None
        api.fetch_post_images.assert_not_called()

    def test_image_not_in_post_returns_none(self):
        api = MagicMock()
        api.fetch_post_images.return_value = [
            {"id": 1, "url": "11111111-1111-1111-1111-111111111111"},
        ]
        assert main._fetch_civitai_uuid_from_post(api, 999, 27012454) is None

    def test_api_failure_fails_open_to_none(self):
        api = MagicMock()
        api.fetch_post_images.side_effect = RuntimeError("network down")
        assert main._fetch_civitai_uuid_from_post(api, 1, 55) is None

    def test_non_dict_items_are_skipped(self):
        api = MagicMock()
        api.fetch_post_images.return_value = [
            "not-a-dict",
            {"id": 1, "url": "11111111-1111-1111-1111-111111111111"},
        ]
        assert main._fetch_civitai_uuid_from_post(api, 1, 55) == (
            "11111111-1111-1111-1111-111111111111"
        )


class TestResolveTargetUrlFallback:
    """The resolve-level wiring: null-url basic_info gets patched from local sources."""

    def _basic_info(self):
        # Shape mirrors the archived image.get response for 123135285
        # (2026-12-03): every field present EXCEPT url, which is null.
        return {
            "id": 123135285,
            "name": "DDTWXPXETDQHCXGQ3VT19K4TK0.jpeg",
            "url": None,
            "height": 1248,
            "width": 1824,
            "postId": 27012454,
            "mimeType": "image/jpeg",
            "hash": "U7HT]g+EK*-UqG~q9Zw^Y6v|NHxuv|XT%MRi",
            "metadata": {"hash": "U7HT]g+EK*-UqG~q9Zw^Y6v|NHxuv|XT%MRi", "size": 339373},
            "user": {"id": 896771, "username": "chaosdays", "deletedAt": None},
        }

    def test_basic_info_none_still_recovers_uuid(self, monkeypatch):
        # Non-strict fetch path: image.get returns None, generation_data
        # exists, UUID comes from the local search row.
        monkeypatch.setattr(
            main,
            "SessionLocal",
            lambda: _stub_db_with_search_row(
                {"uuid": "c0d8f114-0484-4424-a4c1-9f1a446ab9f3"}
            ),
        )
        api = MagicMock()
        api.fetch_basic_info_cached.return_value = None
        api.fetch_generation_data_cached.return_value = {"type": "image"}

        target = main._resolve_civitai_image_target(api, 123135285)

        assert (
            target["civitai_uuid"] == "c0d8f114-0484-4424-a4c1-9f1a446ab9f3"
        )
        assert target["image_url"].startswith("https://image.civitai.com/")

    def test_local_uuid_recovery_patches_basic_info(self, monkeypatch):
        monkeypatch.setattr(
            main,
            "SessionLocal",
            lambda: _stub_db_with_search_row(
                {"uuid": "c0d8f114-0484-4424-a4c1-9f1a446ab9f3"}
            ),
        )
        api = MagicMock()
        # Every metadata fetch is satisfied without network for this test;
        # only the url-recovery path matters.
        api.fetch_basic_info_cached.return_value = self._basic_info()
        api.fetch_generation_data_cached.return_value = {}

        target = main._resolve_civitai_image_target(api, 123135285)

        assert (
            target["civitai_url_hash"]
            == "c0d8f114-0484-4424-a4c1-9f1a446ab9f3"
        )
        assert (
            target["civitai_uuid"]
            == "c0d8f114-0484-4424-a4c1-9f1a446ab9f3"
        )
        assert target["image_url"].startswith(
            "https://image.civitai.com/xG1nkqKTMzGDvpLrqFT7WA/"
            "c0d8f114-0484-4424-a4c1-9f1a446ab9f3/"
        )
        # The download validation path builds candidate URLs from these
        # fields — a populated hash guarantees candidates exist.
        candidates = main._build_civitai_image_candidate_urls(target)
        assert candidates, "candidate URLs must be constructible after recovery"

    def test_remote_post_fallback_used_when_local_missing(self, monkeypatch):
        # No search row, no preserved media → remote post listing provides
        # the uuid.
        monkeypatch.setattr(
            main,
            "SessionLocal",
            lambda: _stub_db_with_search_row({"uuid": None}),
        )
        monkeypatch.setattr(main, "get_preserved_search_media", lambda _id: None)
        api = MagicMock()
        api.fetch_basic_info_cached.return_value = self._basic_info()
        api.fetch_generation_data_cached.return_value = {}
        api.fetch_post_images.return_value = [
            {"id": 123135285, "url": "c0d8f114-0484-4424-a4c1-9f1a446ab9f3"},
        ]

        target = main._resolve_civitai_image_target(api, 123135285)

        assert (
            target["civitai_uuid"] == "c0d8f114-0484-4424-a4c1-9f1a446ab9f3"
        )
        api.fetch_post_images.assert_called_once_with(27012454)

    def test_still_raises_502_when_uuid_unrecoverable(self, monkeypatch):
        monkeypatch.setattr(
            main,
            "SessionLocal",
            lambda: _stub_db_with_search_row({"uuid": None}),
        )
        monkeypatch.setattr(main, "get_preserved_search_media", lambda _id: None)
        api = MagicMock()
        api.fetch_basic_info_cached.return_value = self._basic_info()
        api.fetch_generation_data_cached.return_value = {}
        api.fetch_post_images.return_value = []

        from fastapi import HTTPException

        with pytest.raises(HTTPException) as exc_info:
            main._resolve_civitai_image_target(api, 123135285)
        assert exc_info.value.status_code == 502
        assert "did not include a downloadable URL" in str(exc_info.value.detail)
