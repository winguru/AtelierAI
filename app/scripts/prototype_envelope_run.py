# ── Memory ───────────────────────────────────────────────────────────────────
# 📄 docs: app/docs/plans/CIVITAI_ENVELOPE_RETENTION_DESIGN.md
# ──────────────────────────────────────────────────────────────────────────────
"""Prototype: populate civitai_data sidecar sections for N real images.

Replay mode (default): builds envelopes from the EXISTING civitai_api_cache
DB rows (image.get / image.getGenerationData / tag.getVotableTags / post.get)
— no network. Live mode (--live): fetches through CivitaiAPI (rate-limited,
authed) for images lacking cache rows.

Usage (from app/):
    PYTHONPATH=app/src:app/backend python scripts/prototype_envelope_run.py \
        [--limit 20] [--live] [--tombstone-test]
"""

from __future__ import annotations

import argparse
import sys
from pathlib import Path

_BACKEND = Path(__file__).resolve().parent.parent / "backend"
if str(_BACKEND) not in sys.path:
    sys.path.insert(0, str(_BACKEND))
_SRC = Path(__file__).resolve().parent.parent / "src"
if str(_SRC) not in sys.path:
    sys.path.insert(0, str(_SRC))

from database import SessionLocal  # noqa: E402
from models import CivitaiApiCacheEntry, ImageModel  # noqa: E402
from services import civitai_cache_service as cache_svc  # noqa: E402
from services import civitai_envelope_service as env  # noqa: E402


def build_fetch_from_cache(db):
    """fetch_fn replaying from civitai_api_cache; (None, 0) on miss.

    Status 0 = cache miss (never fetched) — recorded as 'missing',
    distinct from upstream errors.
    """

    def fetch(endpoint: str, payload: dict):
        request_key = cache_svc.build_request_key(endpoint, payload)
        row = (
            db.query(CivitaiApiCacheEntry)
            .filter(
                CivitaiApiCacheEntry.endpoint == endpoint,
                CivitaiApiCacheEntry.request_key == request_key,
                CivitaiApiCacheEntry.is_latest.is_(True),
            )
            .first()
        )
        if row is None:
            return None, 0
        return row.response_json, row.http_status or 200

    return fetch


def build_fetch_live():
    """fetch_fn through CivitaiAPI (each fetch also feeds the DB cache)."""
    from atelierai.civitai.civitai_api import CivitaiAPI

    api = CivitaiAPI.get_instance()

    def fetch(endpoint: str, payload: dict):
        try:
            result = api._make_request(endpoint, payload)
        except Exception as exc:  # noqa: BLE001 — prototype diagnostics
            print(f"    live fetch error ({endpoint}): {exc}")
            return None, 500
        if result is None:
            return None, 404
        return result, 200

    return fetch


def _images_with_full_cache(db, limit: int):
    """Images whose 4 evidence endpoints ALL have latest cache rows."""
    covered = (
        db.query(CivitaiApiCacheEntry.request_key)
        .filter(
            CivitaiApiCacheEntry.endpoint == "image.get",
            CivitaiApiCacheEntry.is_latest.is_(True),
            CivitaiApiCacheEntry.http_status == 200,
        )
        .all()
    )
    image_ids = [int(rk.split("=", 1)[1]) for (rk,) in covered if "=" in rk]
    if not image_ids:
        return []
    rows = (
        db.query(ImageModel)
        .filter(
            ImageModel.civitai_image_id.in_(image_ids),
            ImageModel.file_path.isnot(None),
        )
        .order_by(ImageModel.id.desc())
        .all()
    )
    result = []
    for image in rows:
        sidecar = (Path("image_library") / image.file_path).with_suffix(".json")
        if not sidecar.exists():
            continue
        ok = all(
            db.query(CivitaiApiCacheEntry.id)
            .filter(
                CivitaiApiCacheEntry.endpoint == ep,
                CivitaiApiCacheEntry.request_key == key,
                CivitaiApiCacheEntry.is_latest.is_(True),
                CivitaiApiCacheEntry.http_status == 200,
            )
            .first()
            is not None
            for ep, key in _evidence_keys(image.civitai_image_id, image.civitai_post_id)
        )
        if ok:
            result.append(image)
            if len(result) >= limit:
                break
    return result


def _evidence_keys(image_id, post_id):
    keys = [
        ("image.get", f"id={image_id}"),
        ("image.getGenerationData", f"id={image_id}"),
        ("tag.getVotableTags", f"id={image_id}&type=image"),
    ]
    if post_id:
        keys.append(("post.get", f"id={post_id}"))
    return keys


def run(limit: int, live: bool, tombstone_test: bool) -> None:
    db = SessionLocal()
    try:
        # Candidates: images with COMPLETE cache coverage (all evidence
        # endpoints cached 200) so the replay populates real envelopes.
        candidates = _images_with_full_cache(db, limit)
        if not candidates:
            # Fallback: newest civitai images with sidecars (partial coverage).
            rows = (
                db.query(ImageModel)
                .filter(ImageModel.civitai_image_id.isnot(None))
                .order_by(ImageModel.id.desc())
                .limit(limit * 4)
                .all()
            )
            candidates = [
                r for r in rows
                if r.file_path
                and (Path("image_library") / r.file_path).with_suffix(".json").exists()
            ][:limit]
        print(f"candidates with on-disk files: {len(candidates)}")

        fetch = build_fetch_live() if live else build_fetch_from_cache(db)
        svc = env.EnvelopeService(fetch)

        populated = 0
        for image in candidates:
            sidecar = (Path("image_library") / image.file_path).with_suffix(".json")
            if not sidecar.exists():
                # The prototype only enriches existing sidecars (import wrote them).
                continue

            image_id = image.civitai_image_id
            print(f"image {image_id} ({image.file_name})")

            payloads = {
                "image.get": {"id": image_id, "authed": True},
                "image.getGenerationData": {"id": image_id, "authed": True},
                "tag.getVotableTags": {"id": image_id, "type": "image", "authed": True},
            }
            if image.civitai_post_id:
                payloads["post.get"] = {"id": image.civitai_post_id, "authed": True}

            hits = 0
            for endpoint, payload in payloads.items():
                svc.upsert_envelope(
                    sidecar, image_id, endpoint, payload, post_id=image.civitai_post_id
                )
                after = env.read_section(sidecar)
                if after.get("envelopes", {}).get(endpoint):
                    hits += 1
            if hits:
                populated += 1

            section = env.read_section(sidecar)
            if section:
                size = sidecar.stat().st_size
                endpoints = list(section.get("envelopes", {}).keys())
                created = section.get("normalized", {}).get("image", {}).get("created_at")
                print(
                    f"    endpoints={endpoints} | normalized created_at={created} "
                    f"| sidecar size={size}B"
                )

        print(f"\npopulated sections: {populated}/{len(candidates)}")

        if tombstone_test:
            _tombstone_demo(candidates[0] if candidates else None, db)

        _no_write_demo(candidates[0] if candidates else None)
    finally:
        db.close()


def _tombstone_demo(image, db) -> None:
    """Simulate a 404 on the first candidate: gone envelope + last-good."""
    if image is None:
        return
    sidecar = (Path("image_library") / image.file_path).with_suffix(".json")

    def fetch_404(endpoint, payload):
        return None, 404

    svc = env.EnvelopeService(fetch_404)
    before = env.read_section(sidecar)
    svc.upsert_envelope(sidecar, image.civitai_image_id, "image.get", {"id": image.civitai_image_id})
    after = env.read_section(sidecar)
    entries = after.get("envelopes", {}).get("image.get", [])
    print("\ntombstone demo:")
    print(f"    entries now: {len(entries)} (was {len(before.get('envelopes', {}).get('image.get', []))})")
    if entries:
        print(f"    newest status: {entries[0]['status']} (http {entries[0]['http_status']})")
        if len(entries) > 1:
            print(f"    last-good retained: {entries[1]['status']}")
    normalized = after.get("normalized", {}).get("image", {}).get("image_id")
    print(f"    normalized preserved: image_id={normalized}")


def _no_write_demo(image) -> None:
    """Re-run upsert with identical replay: envelope list must not grow."""
    if image is None:
        return
    sidecar = (Path("image_library") / image.file_path).with_suffix(".json")
    db = SessionLocal()
    try:
        fetch = build_fetch_from_cache(db)
        svc = env.EnvelopeService(fetch)
        before = env.read_section(sidecar)
        svc.upsert_envelope(sidecar, image.civitai_image_id, "image.get", {"id": image.civitai_image_id})
        after = env.read_section(sidecar)
        b = len(before.get("envelopes", {}).get("image.get", []))
        a = len(after.get("envelopes", {}).get("image.get", []))
        print("\nno-write demo (identical replay):")
        print(f"    envelopes before={b} after={a} {'OK — no append' if b == a else 'APPENDED (unexpected)'}")
    finally:
        db.close()


if __name__ == "__main__":
    parser = argparse.ArgumentParser()
    parser.add_argument("--limit", type=int, default=20)
    parser.add_argument("--live", action="store_true")
    parser.add_argument("--tombstone-test", action="store_true")
    args = parser.parse_args()
    run(args.limit, args.live, args.tombstone_test)
