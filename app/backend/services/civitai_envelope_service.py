# ── Memory ───────────────────────────────────────────────────────────────────
# 📄 docs: app/docs/plans/CIVITAI_ENVELOPE_RETENTION_DESIGN.md
# 📄 docs: app/docs/memories/civitai-cache.md
# 📄 docs: app/docs/memories/image-api.md
# ──────────────────────────────────────────────────────────────────────────────
"""CivitAI envelope retention service (prototype per design §5–§6).

Owns the ``civitai_data`` sidecar section: append-on-change raw API
envelopes, the re-derivable ``normalized`` view, and the ``last_verified``
staleness ledger.

Design invariants (see CIVITAI_ENVELOPE_RETENTION_DESIGN.md):

- The sidecar is durable evidence; the DB cache
  (``civitai_api_cache``) stays the hot cache. Both share the same
  canonical sha256 semantics so they cross-reference.
- ``envelopes`` are append-only, newest first, capped per endpoint.
- Identical re-fetches bump ``last_verified`` only — NO envelope write
  (the "verify 50k unchanged images writes nothing" property).
- 404/410 responses are recorded as ``status: "gone"`` tombstone
  envelopes; prior last-good envelopes remain in the list.
- ``derive_normalized`` is a pure function (no I/O) and versioned; a
  derivation failure leaves the previous ``normalized`` in place
  (fail-open).
"""

from __future__ import annotations

import hashlib
import json
import logging
import re
import threading
from datetime import UTC, datetime, timedelta
from pathlib import Path
from typing import Any, Callable, Optional

logger = logging.getLogger(__name__)

# Section keys (top-level sidecar keys owned by this module).
SIDECAR_SECTION = "civitai_data"

SCHEMA_VERSION = 1
DERIVATION_VERSION = 1

# Endpoints that make up an image's evidence set (design §5 trigger table).
IMAGE_EVIDENCE_ENDPOINTS = (
    "image.get",
    "image.getGenerationData",
    "tag.getVotableTags",
    "post.get",
)

# Max envelopes kept per endpoint, newest first (design §4 rule 3).
ENVELOPE_HISTORY_CAP = 3

# Verification freshness window for verify triggers (design §5 step 1).
DEFAULT_REFRESH_AFTER = timedelta(days=30)


# ── Canonical hashing (shared with civitai_cache_service) ──────────────────


def canonical_hash(obj: Any) -> str:
    """SHA-256 over the sorted-keys compact JSON serialization.

    Must stay byte-identical to ``civitai_cache_service.canonical_hash`` so
    sidecar envelope ids and DB-cache response hashes cross-reference.
    """
    payload = json.dumps(
        obj, sort_keys=True, separators=(",", ":"), ensure_ascii=True
    )
    return hashlib.sha256(payload.encode("utf-8")).hexdigest()


def envelope_id_for(response: Any) -> str:
    """Content-address an envelope's response payload."""
    return f"sha256:{canonical_hash(response)}"


# ── Sidecar section I/O ─────────────────────────────────────────────────────


def read_section(sidecar_path: Path) -> dict[str, Any]:
    """Read the civitai_data section from a sidecar ({} when absent/broken)."""
    try:
        with open(sidecar_path, "r", encoding="utf-8") as f:
            data = json.load(f)
    except (json.JSONDecodeError, OSError):
        return {}
    if not isinstance(data, dict):
        return {}
    section = data.get(SIDECAR_SECTION)
    return section if isinstance(section, dict) else {}


def write_section(sidecar_path: Path, section: dict[str, Any]) -> bool:
    """Merge the section into a sidecar file atomically (temp + rename).

    Only the ``civitai_data`` key is replaced; every other sidecar key is
    preserved verbatim — this is a narrower guarantee than
    ``ImageProcessor._write_json_sidecar`` and safe to call without a
    processor instance or DB session.
    """
    try:
        existing: dict[str, Any] = {}
        if sidecar_path.exists():
            with open(sidecar_path, "r", encoding="utf-8") as f:
                existing = json.load(f)
            if not isinstance(existing, dict):
                existing = {}
        existing[SIDECAR_SECTION] = section
        tmp_path = sidecar_path.with_suffix(sidecar_path.suffix + ".tmp")
        with open(tmp_path, "w", encoding="utf-8") as f:
            json.dump(existing, f, indent=2, ensure_ascii=False)
        tmp_path.replace(sidecar_path)
        return True
    except (json.JSONDecodeError, OSError) as exc:
        logger.warning("envelope write failed for %s: %s", sidecar_path, exc)
        return False


# ── Envelope construction ───────────────────────────────────────────────────


def build_envelope(
    endpoint: str,
    payload: dict[str, Any],
    response: Any,
    *,
    http_status: int,
    fetched_at: Optional[datetime] = None,
) -> dict[str, Any]:
    """Build one envelope record from a fetch.

    ``response`` is the PARSED (deserialized) tRPC payload — flat-array
    responses must already be resolved (design §6).
    ``status``: "ok" for 2xx, "gone" for 404/410, "error" otherwise.
    """
    fetched = fetched_at or datetime.now(UTC)
    if 200 <= http_status < 300:
        status = "ok"
    elif http_status in (404, 410):
        status = "gone"
    elif http_status == 0:
        # 0 = cache/coverage miss — we have not fetched this endpoint yet.
        # Recorded as evidence-of-absence, distinct from upstream errors.
        status = "missing"
    else:
        status = "error"
    return {
        "fetched_at": fetched.isoformat(),
        "envelope_id": envelope_id_for(response),
        "status": status,
        "http_status": http_status,
        "endpoint": endpoint,
        "request": {"payload": payload},
        "response": response,
    }


def newest_envelope(section: dict[str, Any], endpoint: str) -> Optional[dict[str, Any]]:
    """Newest envelope for an endpoint, or None."""
    envelopes = section.get("envelopes", {}).get(endpoint)
    if isinstance(envelopes, list) and envelopes:
        first = envelopes[0]
        return first if isinstance(first, dict) else None
    return None


def _is_gone(envelope: Optional[dict[str, Any]]) -> bool:
    return bool(envelope) and envelope.get("status") == "gone"


# ── Normalized derivation (pure, versioned) ─────────────────────────────────

_ISO_TS = re.compile(r"^\d{4}-\d{2}-\d{2}T\d{2}:\d{2}:\d{2}")


def _ts(value: Any) -> Optional[str]:
    """Pass through ISO-looking timestamps; None otherwise."""
    if isinstance(value, str) and _ISO_TS.match(value):
        return value
    return None


def _num(value: Any) -> Optional[int]:
    try:
        n = int(value)
    except (TypeError, ValueError):
        return None
    return n


def _unwrap_trpc(payload: Any) -> Any:
    """Unwrap result.data.json — the standard tRPC envelope."""
    if not isinstance(payload, dict):
        return payload
    result = payload.get("result")
    if not isinstance(result, dict):
        return payload
    data = result.get("data")
    if not isinstance(data, dict):
        return payload
    return data.get("json", payload)


def derive_normalized(envelopes: dict[str, Any]) -> dict[str, Any]:
    """Derive the normalized view from the newest envelopes (pure function).

    Defensive throughout: missing endpoints degrade gracefully, never raise
    (AGENTS.md rule). Sources in priority order per design §6.
    """
    normalized: dict[str, Any] = {}

    def latest_parsed(endpoint: str) -> Any:
        entry = envelopes.get(endpoint)
        if isinstance(entry, list) and entry and isinstance(entry[0], dict):
            return _unwrap_trpc(entry[0].get("response"))
        return None

    image = latest_parsed("image.get")
    if isinstance(image, dict):
        user = image.get("user") if isinstance(image.get("user"), dict) else {}
        stats = image.get("stats") if isinstance(image.get("stats"), dict) else {}
        normalized["image"] = {
            "image_id": _num(image.get("id")),
            "uuid": image.get("url"),
            "file_name": image.get("name"),
            "created_at": _ts(image.get("createdAt")),
            "published_at": _ts(image.get("publishedAt")),
            "nsfw_level": _num(image.get("nsfwLevel")),
            "mime_type": image.get("mimeType"),
            "type": image.get("type"),
            "width": _num(image.get("width")),
            "height": _num(image.get("height")),
            "post_id": _num(image.get("postId")),
            "user_id": _num(user.get("id")),
            "username": user.get("username"),
            "user_profile_image": user.get("image"),
            "stats": {
                "like_count": _num(stats.get("likeCountAllTime")),
                "collected_count": _num(stats.get("collectedCountAllTime")),
                "comment_count": _num(stats.get("commentCountAllTime")),
                "view_count": _num(stats.get("viewCountAllTime")),
            },
        }

    gen = latest_parsed("image.getGenerationData")
    if isinstance(gen, dict):
        meta = gen.get("meta") if isinstance(gen.get("meta"), dict) else {}
        resources = gen.get("resources") if isinstance(gen.get("resources"), list) else []
        normalized["generation"] = {
            "process": gen.get("process"),
            "engine": gen.get("engine"),
            "base_model": meta.get("baseModel"),
            "prompt": meta.get("prompt"),
            "negative_prompt": meta.get("negativePrompt"),
            "cfg_scale": meta.get("cfgScale"),
            "steps": _num(meta.get("steps")),
            "sampler": meta.get("sampler"),
            "seed": _num(meta.get("seed")),
            "clip_skip": _num(meta.get("clipSkip")),
            "resources": resources,
        }

    tags_raw = latest_parsed("tag.getVotableTags")
    if isinstance(tags_raw, list):
        tags = []
        for entry in tags_raw:
            if not isinstance(entry, dict):
                continue
            tags.append(
                {
                    "id": _num(entry.get("id")),
                    "name": entry.get("name"),
                    "score": _num(entry.get("score")),
                    "type": entry.get("type"),
                    "nsfw_level": _num(entry.get("nsfwLevel")),
                    "automated": entry.get("automated"),
                }
            )
        normalized["tags"] = tags

    post = latest_parsed("post.get")
    if isinstance(post, dict):
        user = post.get("user") if isinstance(post.get("user"), dict) else {}
        normalized["post"] = {
            "post_id": _num(post.get("id")),
            "title": post.get("title"),
            "published_at": _ts(post.get("publishedAt")),
            "availability": post.get("availability"),
            "nsfw_level": _num(post.get("nsfwLevel")),
            "collection_id": _num(post.get("collectionId")),
            "user_id": _num(user.get("id")),
            "username": user.get("username"),
        }

    normalized["derived_at"] = datetime.now(UTC).isoformat()
    normalized["derivation_version"] = DERIVATION_VERSION
    return normalized


def build_provenance(image_id: int, post_id: Optional[int]) -> dict[str, Any]:
    """Provenance block for the section."""
    return {
        "domain": "civitai.red",
        "image_id": int(image_id),
        "post_id": int(post_id) if post_id is not None else None,
    }


# ── Upsert engine ───────────────────────────────────────────────────────────


class EnvelopeService:
    """Upserts envelopes into sidecar sections (design §5).

    Fetch function is injected for testability: ``fetch(endpoint, payload)``
    must return ``(response, http_status)``. Production wiring passes a
    thin adapter over ``CivitaiAPI.get_cached_or_fetch`` — every live fetch
    then flows through the existing DB cache (shared hash semantics).
    """

    def __init__(
        self,
        fetch_fn: Callable[[str, dict[str, Any]], tuple[Any, int]],
        *,
        history_cap: int = ENVELOPE_HISTORY_CAP,
    ):
        self._fetch = fetch_fn
        self._history_cap = history_cap
        # Single-flight per (image_id, endpoint) — the bridge-lane pattern.
        self._locks: dict[tuple[int, str], threading.Lock] = {}
        self._locks_guard = threading.Lock()

    def _lock_for(self, image_id: int, endpoint: str) -> threading.Lock:
        with self._locks_guard:
            key = (image_id, endpoint)
            if key not in self._locks:
                self._locks[key] = threading.Lock()
            return self._locks[key]

    def upsert_envelope(
        self,
        sidecar_path: Path,
        image_id: int,
        endpoint: str,
        payload: dict[str, Any],
        *,
        post_id: Optional[int] = None,
        fetch_now: bool = True,
    ) -> dict[str, Any]:
        """Upsert one endpoint's envelope into the sidecar section.

        Returns the (possibly updated) section. Idempotent: when the fetched
        response hashes identical to the newest envelope, only
        ``last_verified`` is bumped and no envelope is appended.
        """
        section = read_section(sidecar_path)
        section.setdefault("schema_version", SCHEMA_VERSION)
        if not isinstance(section.get("envelopes"), dict):
            section["envelopes"] = {}
        if not isinstance(section.get("last_verified"), dict):
            section["last_verified"] = {}
        if not section.get("provenance"):
            section["provenance"] = build_provenance(image_id, post_id)

        if not fetch_now:
            return section

        with self._lock_for(image_id, endpoint):
            response, http_status = self._fetch(endpoint, payload)
            envelope = build_envelope(
                endpoint, payload, response, http_status=http_status
            )

            entries = section["envelopes"].get(endpoint) or []
            # Idempotency: identical content already in history (any
            # position — a recovery from a tombstone back to ok must not
            # duplicate an older envelope). Bump verification, no append.
            same_id = [
                e for e in entries
                if isinstance(e, dict)
                and e.get("envelope_id") == envelope["envelope_id"]
                and e.get("status") == envelope["status"]
            ]
            is_newest_same = bool(
                entries
                and isinstance(entries[0], dict)
                and entries[0].get("envelope_id") == envelope["envelope_id"]
                and entries[0].get("status") == envelope["status"]
            )

            if same_id:
                # Identical content: bump verification only — no envelope write.
                # Re-front the matching entry so the newest-first invariant
                # holds after a tombstone→ok recovery (reorder, not append).
                if not is_newest_same:
                    entries = [same_id[0], *[e for e in entries if e is not same_id[0]]]
                    section["envelopes"][endpoint] = entries
                section["last_verified"][endpoint] = envelope["fetched_at"]
                write_section(sidecar_path, section)
                return section

            entries = [envelope, *entries][: self._history_cap]
            section["envelopes"][endpoint] = entries
            section["last_verified"][endpoint] = envelope["fetched_at"]

            # Re-derive normalized only when evidence changed; a "gone"
            # tombstone does NOT clear the previous normalized view
            # (preserve-what-we-curated guarantee).
            if not _is_gone(envelope):
                try:
                    section["normalized"] = derive_normalized(
                        section["envelopes"]
                    )
                except Exception as exc:  # fail-open (design §6)
                    logger.warning(
                        "derive_normalized failed for %s: %s",
                        sidecar_path,
                        exc,
                    )
            write_section(sidecar_path, section)
            return section

        return section


# ── Extracted-value helpers (for promotion / backfill consumers) ────────────


def normalized_created_at(section: dict[str, Any]) -> Optional[datetime]:
    """``metadata_created`` source: image.created_at from normalized."""
    image = section.get("normalized", {}).get("image")
    if not isinstance(image, dict):
        return None
    raw = image.get("created_at")
    if not isinstance(raw, str):
        return None
    try:
        return datetime.fromisoformat(raw.replace("Z", "+00:00"))
    except ValueError:
        return None
