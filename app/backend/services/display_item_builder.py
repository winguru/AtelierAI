# ── Memory ───────────────────────────────────────────────────────────────────
# 📄 docs: app/docs/memories/image-api.md
# 📄 docs: app/docs/memories/gallery-filter.md
# ──────────────────────────────────────────────────────────────────────────────
"""Display-item builders for the unified gallery framework (Phase 0).

This module is the single normalization seam that turns an ``ImageModel``
row plus its merged JSON payload into the display-item dicts consumed by:

- ``GET /api/images/`` (legacy CGI listing, via main.py loaders)
- ``POST /api/query`` (unified structured query, via GalleryQuery)
- future gallery providers (civitai materialization, disk import)

It was extracted verbatim from ``main.py`` on 2026-12-04 (plan:
``app/docs/plans/UNIFIED_GALLERY_FRAMEWORK_PLAN.md`` §15 Phase 0). Function
bodies are byte-identical to the pre-extraction versions except for the
mechanical underscore-prefix removal on module-boundary names (see
``tests/test_display_item_builder_snapshots.py`` for parity tests).

Import contract:

- No imports from ``main.py`` (that direction is forbidden — circular).
- Config paths (``IMAGE_LIBRARY_PATH`` / ``IMAGE_RESOURCES_PATH``) are read
  from ``atelierai.config`` at call time via module attributes so tests can
  monkeypatch ``app_config`` without rebinding main.py globals.
- ``VIDEO_FILE_SUFFIXES`` lives in ``utils.media_meta``; this module
  imports the four shared leaf helpers from there.
"""

from __future__ import annotations

import glob
from pathlib import Path
from typing import Any
from urllib.parse import quote

from civitai_enrichment import extract_civitai_image_id
from models import ImageModel
from utils.media_meta import (
    VIDEO_FILE_SUFFIXES,
    build_civitai_original_filename,
    detect_downloaded_media,
    extract_civitai_uuid_from_url_hash,
    guess_suffix,
    normalize_mime_type,
    sha256_file,
    url_looks_like_video,
)

import atelierai.config as app_config

# Config-path accessors (call-time reads keep test monkeypatching working).


def _image_library_path() -> str:
    return str(getattr(app_config, "IMAGE_LIBRARY_PATH", "image_library"))


def _image_resources_path() -> str:
    return str(getattr(app_config, "IMAGE_RESOURCES_PATH", "image_resources"))


# Builder cluster (extracted verbatim from main.py 2026-12-04).
def variant_group_key_for_image(
    image: ImageModel, merged_payload: dict[str, Any]
) -> str:
    explicit_key = str(
        getattr(image, "variant_group_key", None)
        or merged_payload.get("variant_group_key")
        or ""
    ).strip()
    if explicit_key:
        return explicit_key
    # Default to file_hash so that duplicate assets (same SHA256, different
    # CivitAI IDs) are grouped together as variants.
    return str(image.file_hash or image.file_path or image.id or "").strip()


def variant_sort_index_for_image(image: ImageModel, fallback: int) -> int:
    try:
        value = getattr(image, "variant_sort_index", None)
        if value is None:
            return int(fallback)
        return int(value)
    except (TypeError, ValueError):
        return int(fallback)


def encode_relative_static_path(path_value: str) -> str:
    return "/".join(quote(part, safe="") for part in str(path_value or "").split("/"))


def coerce_positive_int(value: Any) -> int | None:
    try:
        parsed = int(str(value))
    except (TypeError, ValueError):
        return None
    return parsed if parsed > 0 else None


def get_nested_value(payload: Any, path: tuple[str, ...]) -> Any:
    current = payload
    for part in path:
        if not isinstance(current, dict):
            return None
        current = current.get(part)
    return current


def first_non_empty_string(payloads: list[Any], paths: list[tuple[str, ...]]) -> str:
    for payload in payloads:
        for path in paths:
            value = get_nested_value(payload, path)
            if isinstance(value, str) and value.strip():
                return value.strip()
    return ""


def first_positive_int(
    payloads: list[Any], paths: list[tuple[str, ...]]
) -> int | None:
    for payload in payloads:
        for path in paths:
            parsed = coerce_positive_int(get_nested_value(payload, path))
            if parsed is not None:
                return parsed
    return None


def extract_civitai_variant_payloads(
    merged_payload: dict[str, Any], *, include_merged: bool = True
) -> list[Any]:
    payloads: list[Any] = [merged_payload] if include_merged else []
    json_metadata = merged_payload.get("json_metadata")
    if isinstance(json_metadata, dict):
        payloads.append(json_metadata)
        civitai_meta = json_metadata.get("civitai")
        civitai_data_meta = json_metadata.get("civitai_data")
        if isinstance(civitai_meta, dict):
            payloads.append(civitai_meta)
            if isinstance(civitai_meta.get("image"), dict):
                payloads.append(civitai_meta.get("image"))
            if isinstance(civitai_meta.get("meta"), dict):
                payloads.append(civitai_meta.get("meta"))
        if isinstance(civitai_data_meta, dict):
            payloads.append(civitai_data_meta)
            if isinstance(civitai_data_meta.get("image"), dict):
                payloads.append(civitai_data_meta.get("image"))
            if isinstance(civitai_data_meta.get("meta"), dict):
                payloads.append(civitai_data_meta.get("meta"))

    for key in ("civitai", "civitai_data"):
        candidate = merged_payload.get(key)
        if isinstance(candidate, dict):
            payloads.append(candidate)
            if isinstance(candidate.get("image"), dict):
                payloads.append(candidate.get("image"))
            if isinstance(candidate.get("meta"), dict):
                payloads.append(candidate.get("meta"))
    return payloads


def extract_civitai_media_name(
    payloads: list[Any], *, image_id: int, media_url: str, mime_type: str | None
) -> str:
    preferred_name = first_non_empty_string(
        payloads,
        [
            ("name",),
            ("file_name",),
            ("filename",),
            ("original_filename",),
            ("meta", "name"),
            ("image", "name"),
        ],
    )
    return build_civitai_original_filename(
        image_id, preferred_name, media_url, mime_type
    )


def extract_civitai_media_mime_type(payloads: list[Any]) -> str:
    return normalize_mime_type(
        first_non_empty_string(
            payloads,
            [
                ("mimeType",),
                ("mime_type",),
                ("meta", "mimeType"),
                ("image", "mimeType"),
            ],
        )
    )


def extract_civitai_media_size(payloads: list[Any]) -> int | None:
    return first_positive_int(
        payloads,
        [
            ("size",),
            ("fileSize",),
            ("meta", "size"),
            ("metadata", "size"),
            ("image", "size"),
        ],
    )


def extract_civitai_media_dimensions(
    payloads: list[Any], fallback_width: Any, fallback_height: Any
) -> tuple[int | None, int | None]:
    width = first_positive_int(
        payloads, [("width",), ("meta", "width"), ("image", "width")]
    )
    height = first_positive_int(
        payloads, [("height",), ("meta", "height"), ("image", "height")]
    )
    if width is None:
        width = coerce_positive_int(fallback_width)
    if height is None:
        height = coerce_positive_int(fallback_height)
    return width, height


def extract_civitai_media_url_from_payload(merged_payload: dict[str, Any]) -> str:
    payloads = extract_civitai_variant_payloads(merged_payload)
    return first_non_empty_string(
        payloads,
        [
            ("url",),
            ("media_url",),
            ("image_url",),
        ],
    )


def extract_civitai_playable_video_url(merged_payload: dict[str, Any]) -> str:
    media_url = extract_civitai_media_url_from_payload(merged_payload)
    if not url_looks_like_video(media_url):
        return ""

    media_uuid = extract_civitai_uuid_from_url_hash(media_url)
    if not media_uuid:
        return media_url

    return f"{getattr(app_config, 'CIVITAI_CDN_ALT_BASE_URL', 'https://image-b2.civitai.com')}/file/civitai-media-cache/{media_uuid}/original"


def get_asset_category_from_mime(mime_type: str | None) -> str:
    """Determine if asset should be 'video' or 'image' based on MIME type. Returns 'video', 'image', or 'unknown'."""
    if not mime_type:
        return "unknown"
    normalized = str(mime_type).split(";", 1)[0].strip().lower()
    if normalized.startswith("video/"):
        return "video"
    if normalized.startswith("image/"):
        return "image"
    return "unknown"


def get_asset_category_from_path(file_path: str | None) -> str:
    """Determine if asset should be 'video' or 'image' based on file extension."""
    if not file_path:
        return "unknown"
    suffix = Path(str(file_path)).suffix.lower()
    if suffix in {".mp4", ".webm", ".mov", ".mkv", ".avi", ".m4v", ".flv", ".wmv"}:
        return "video"
    if suffix in {".jpg", ".jpeg", ".png", ".webp", ".gif", ".bmp", ".tiff"}:
        return "image"
    return "unknown"


def get_local_asset_category(
    local_file_path: str | None, db_mime_type: str | None
) -> str:
    """
    Determine asset category (video/image/unknown) using MIME type first, then extension.

    Returns 'video', 'image', or 'unknown'.
    """
    category_from_mime = get_asset_category_from_mime(db_mime_type)
    if category_from_mime != "unknown":
        return category_from_mime
    return get_asset_category_from_path(local_file_path)


def get_civitai_asset_category(
    civitai_url: str | None, civitai_mime_type: str | None
) -> str:
    """
    Determine CivitAI asset category (video/image/unknown) from URL or MIME type.

    Returns 'video', 'image', or 'unknown'.
    """
    category_from_mime = get_asset_category_from_mime(civitai_mime_type)
    if category_from_mime != "unknown":
        return category_from_mime
    return get_asset_category_from_path(civitai_url)


def validate_local_file_health(file_path_obj: Path) -> tuple[bool, str | None]:
    """
    Validate local file exists and is not corrupted.

    Returns: (is_healthy, error_message)
    - is_healthy: True if file is valid and readable
    - error_message: None if healthy, otherwise description of issue
    """
    if not file_path_obj.exists():
        return False, f"File does not exist: {file_path_obj}"

    try:
        file_size = file_path_obj.stat().st_size
        if file_size == 0:
            return False, "File is empty (0 bytes)"
        if file_size < 100:  # All valid images/videos are > 100 bytes
            return False, "File too small to be valid media"
    except OSError as e:
        return False, f"Cannot stat file: {e}"

    # Check file magic bytes for known formats
    suffix = file_path_obj.suffix.lower()
    try:
        with open(file_path_obj, "rb") as f:
            header = f.read(12)

            if suffix == ".png":
                # PNG files start with specific magic bytes: 89 50 4E 47 0D 0A 1A 0A
                if header[:8] != b"\x89PNG\r\n\x1a\n":
                    return False, "PNG file has invalid magic bytes (corrupted)"

            elif suffix in {".jpg", ".jpeg"}:
                # JPEG files start with FFD8
                if header[:2] != b"\xff\xd8":
                    return False, "JPEG file has invalid magic bytes (corrupted)"

            elif suffix == ".webp":
                # WEBP files start with RIFF...WEBP
                if not header.startswith(b"RIFF") or header[8:12] != b"WEBP":
                    return False, "WEBP file has invalid structure (corrupted)"

            elif suffix == ".mp4":
                # MP4 is more complex - just check it's not empty
                if len(header) == 0:
                    return False, "MP4 file appears empty"

    except OSError as e:
        return False, f"Cannot read file: {e}"

    return True, None


def build_local_image_variant(
    image: ImageModel, merged_payload: dict[str, Any], *, group_key: str
) -> dict[str, Any]:
    variant_role = (
        str(
            getattr(image, "variant_role", None)
            or merged_payload.get("variant_role")
            or "library"
        ).strip()
        or "library"
    )

    # Build a descriptive label — for CivitAI duplicates include the image ID
    # so the user can tell variants apart in the picker.
    civitai_image_id = (
        extract_civitai_image_id(str(merged_payload.get("source_url") or ""))
        or (merged_payload.get("json_metadata") or {}).get("original_civitai_image_id")
        or None
    )
    if civitai_image_id:
        variant_label = f"CivitAI #{civitai_image_id}"
    else:
        variant_label = "Library Asset"

    variant = {
        "variant_key": f"variant:local:{group_key}:{image.file_hash}:id:{image.id}",
        "variant_label": variant_label,
        "variant_role": variant_role,
        "variant_sort_index": variant_sort_index_for_image(image, 100),
        "file_name": merged_payload.get("file_name"),
        "original_file_name": merged_payload.get("original_file_name")
        or merged_payload.get("file_name"),
        "file_hash": image.file_hash,
        "file_size": merged_payload.get("file_size"),
        "width": merged_payload.get("width"),
        "height": merged_payload.get("height"),
        "mimetype": merged_payload.get("mimetype"),
        "file_path": merged_payload.get("file_path"),
        "display_url": None,
        "poster_url": merged_payload.get("video_poster_url")
        or merged_payload.get("poster_url"),
        "video_poster_url": merged_payload.get("video_poster_url"),
        "video_thumbnail_url": merged_payload.get("video_thumbnail_url"),
        "preview_image_url": merged_payload.get("preview_image_url")
        or merged_payload.get("video_poster_url"),
        "source_url": merged_payload.get("source_url"),
        "civitai_uuid": merged_payload.get("civitai_uuid") or image.civitai_uuid,
        "civitai_hash": merged_payload.get("civitai_hash") or image.civitai_hash,
        "resource_origin": "library",
        "resource_status": "available",
        "is_remote": False,
        "is_local": True,
        "editable_file_hash": image.file_hash,
        # Per-variant tag data so the frontend can switch tags when the
        # user picks a different variant in a grouped display item.
        "civitai_tags": merged_payload.get("civitai_tags"),
        "user_tags": merged_payload.get("user_tags"),
        "user_negative_tags": merged_payload.get("user_negative_tags"),
        "prompt_tags": merged_payload.get("prompt_tags"),
        "danbooru_tags": merged_payload.get("danbooru_tags"),
    }
    return variant


def build_civitai_video_variant(
    image: ImageModel,
    merged_payload: dict[str, Any],
    *,
    group_key: str,
    poster_url: str | None,
    local_asset_category: str,
) -> dict[str, Any] | None:
    """
    Build a CivitAI remote video variant.

    Only creates a variant if:
    1. CivitAI payload points to a video URL
    2. Local asset is NOT already a video (to avoid duplicates)
       - If local is image and remote is video, we have a genuine multi-variant resource
       - If local is video and remote points to video, it's the same asset via different access path

    Args:
        image: ImageModel record
        merged_payload: Combined DB + sidecar metadata
        group_key: Variant grouping key
        poster_url: Optional poster/thumbnail URL from local asset
        local_asset_category: Category of local asset ('video', 'image', 'unknown')

    Returns: Dict representing variant, or None if variant should not be created
    """
    playable_url = extract_civitai_playable_video_url(merged_payload)
    if not playable_url:
        return None

    # Skip remote video variant if local asset is already a video
    # This prevents duplicate variants of the same asset
    if local_asset_category == "video":
        return None

    payloads = extract_civitai_variant_payloads(merged_payload, include_merged=False)
    extracted_mime_type = extract_civitai_media_mime_type(payloads)
    guessed_mime_type = "video/mp4"
    lower_url = playable_url.lower()
    if lower_url.endswith(".webm"):
        guessed_mime_type = "video/webm"
    elif lower_url.endswith(".mov"):
        guessed_mime_type = "video/quicktime"
    mime_type = (
        extracted_mime_type
        if extracted_mime_type.startswith("video/")
        else guessed_mime_type
    )
    image_id = extract_civitai_image_id(str(image.source_url or "")) or int(image.id)
    file_name = extract_civitai_media_name(
        payloads, image_id=image_id, media_url=playable_url, mime_type=mime_type
    )
    width, height = extract_civitai_media_dimensions(payloads, None, None)
    file_size = extract_civitai_media_size(payloads)
    media_uuid = extract_civitai_uuid_from_url_hash(playable_url)
    variant_suffix = media_uuid or str(image_id)

    return {
        "variant_key": f"variant:civitai-video:{group_key}:{variant_suffix}",
        "variant_label": "Source Video",
        "variant_role": "source_video",
        "variant_sort_index": 0,
        "file_name": file_name,
        "original_file_name": file_name,
        "file_hash": None,
        "file_size": file_size,
        "width": width,
        "height": height,
        "mimetype": mime_type,
        "file_path": None,
        "display_url": playable_url,
        "poster_url": poster_url,
        "video_poster_url": poster_url,
        "video_thumbnail_url": None,
        "preview_image_url": poster_url,
        "source_url": merged_payload.get("source_url"),
        "resource_origin": "civitai",
        "resource_status": "remote",
        "is_remote": True,
        "is_local": False,
        "editable_file_hash": image.file_hash,
        "civitai_uuid": merged_payload.get("civitai_uuid")
        or image.civitai_uuid
        or media_uuid,
        "civitai_hash": merged_payload.get("civitai_hash") or image.civitai_hash,
    }


def build_static_resource_variant(
    image: ImageModel,
    variant_metadata: dict[str, Any],
    *,
    group_key: str,
    variant_key_suffix: str,
    variant_label: str,
    variant_role: str,
    variant_sort_index: int,
) -> dict[str, Any] | None:
    relative_path = str(variant_metadata.get("variant_file_path") or "").strip()
    if not relative_path:
        return None

    file_name = Path(relative_path).name
    original_file_name = (
        str(variant_metadata.get("original_variant_file_name") or "").strip() or None
    )
    if not original_file_name:
        declared_filename = str(variant_metadata.get("declared_filename") or "").strip()
        if declared_filename:
            original_file_name = Path(declared_filename).name
    if not original_file_name:
        variant_file_path = str(variant_metadata.get("variant_file_path") or "").strip()
        if variant_file_path:
            original_file_name = Path(variant_file_path).name
    resource_path = Path(_image_resources_path()) / relative_path
    resources_root = Path(_image_resources_path())
    metadata_mime = normalize_mime_type(
        variant_metadata.get("actual_mimetype")
        or variant_metadata.get("declared_mimetype")
    )
    metadata_size = coerce_positive_int(variant_metadata.get("actual_file_size"))
    metadata_hash = str(variant_metadata.get("variant_file_hash") or "").strip() or None

    # Prefer hash-named files when available so stale legacy metadata paths
    # still resolve to the migrated canonical resource.
    if metadata_hash:
        normalized_hash = metadata_hash.lower()
        suffix_candidates: list[str] = []
        legacy_suffix = Path(relative_path).suffix.lower()
        if legacy_suffix:
            suffix_candidates.append(legacy_suffix)
        guessed_suffix = guess_suffix(metadata_mime)
        if guessed_suffix and guessed_suffix not in suffix_candidates:
            suffix_candidates.append(guessed_suffix)

        for suffix in suffix_candidates:
            candidate = (
                resources_root
                / "civitai_source_variants"
                / f"{normalized_hash}{suffix}"
            )
            if candidate.exists() and candidate.is_file():
                resource_path = candidate
                relative_path = str(resource_path.relative_to(resources_root))
                file_name = resource_path.name
                break
        else:
            glob_pattern = str(
                resources_root / "civitai_source_variants" / f"{normalized_hash}.*"
            )
            for candidate_path in glob.glob(glob_pattern):
                candidate = Path(candidate_path)
                if candidate.suffix.lower() == ".json":
                    continue
                if candidate.exists() and candidate.is_file():
                    resource_path = candidate
                    relative_path = str(resource_path.relative_to(resources_root))
                    file_name = resource_path.name
                    break

    # Skip variant entirely if the referenced file does not exist on disk.
    # This avoids building display_urls that will 404 (e.g. legacy ID-named
    # variant paths for resources that were never downloaded).
    if not resource_path.exists() or not resource_path.is_file():
        return None

    mimetype = metadata_mime
    file_size = metadata_size
    file_hash = metadata_hash
    if resource_path.exists() and resource_path.is_file():
        _, detected_mime = detect_downloaded_media(resource_path)
        if detected_mime:
            mimetype = detected_mime
        file_size = int(resource_path.stat().st_size)
        file_hash = sha256_file(resource_path)

    if mimetype.startswith("image/"):
        current_suffix = Path(file_name).suffix.lower()
        if current_suffix in VIDEO_FILE_SUFFIXES:
            canonical_suffix = guess_suffix(mimetype)
            canonical_path = resource_path.with_suffix(canonical_suffix)
            if canonical_path.exists() and canonical_path.is_file():
                resource_path = canonical_path
                relative_path = str(resource_path.relative_to(resources_root))
                file_size = int(resource_path.stat().st_size)
                file_hash = sha256_file(resource_path)
                file_name = resource_path.name
            else:
                file_name = f"{Path(file_name).stem}{canonical_suffix}"

    # Legacy records may preserve the primary video filename as the variant
    # original name even when this archived variant is static image media.
    # For image variants, normalize to an image-like original filename.
    if mimetype.startswith("image/"):
        original_suffix = Path(str(original_file_name or "")).suffix.lower()
        if original_suffix in VIDEO_FILE_SUFFIXES:
            source_candidates = [
                variant_metadata.get("source_url"),
                variant_metadata.get("expected_source_url"),
                image.source_url,
            ]
            civitai_image_id: int | None = None
            for source_candidate in source_candidates:
                candidate_id = extract_civitai_image_id(
                    str(source_candidate or "").strip()
                )
                if candidate_id is not None:
                    civitai_image_id = int(candidate_id)
                    break
            if civitai_image_id is not None:
                original_file_name = f"{civitai_image_id}{guess_suffix(mimetype)}"
            else:
                original_file_name = f"{Path(file_name).stem}{guess_suffix(mimetype)}"

    display_url = f"/image_resources/{encode_relative_static_path(relative_path)}"

    return {
        "variant_key": f"variant:{variant_key_suffix}:{group_key}:{file_name}",
        "variant_label": variant_label,
        "variant_role": variant_role,
        "variant_sort_index": variant_sort_index,
        "file_name": file_name,
        "original_file_name": original_file_name or file_name,
        "file_hash": file_hash,
        "file_size": file_size,
        "width": None,
        "height": None,
        "mimetype": mimetype or None,
        "file_path": relative_path,
        "display_url": display_url,
        "poster_url": display_url,
        "video_poster_url": None,
        "video_thumbnail_url": None,
        "preview_image_url": display_url,
        "source_url": str(
            variant_metadata.get("source_url") or image.source_url or ""
        ).strip()
        or None,
        "resource_origin": "image_resources",
        "resource_status": "archived",
        "is_remote": False,
        "is_local": False,
        "editable_file_hash": image.file_hash,
        "civitai_uuid": variant_metadata.get("civitai_uuid") or image.civitai_uuid,
        "civitai_hash": image.civitai_hash,
    }


def dedupe_image_variants(variants: list[dict[str, Any]]) -> list[dict[str, Any]]:
    seen_keys: set[str] = set()
    seen_display_urls: set[str] = set()
    seen_archived_hashes: set[str] = set()
    deduped: list[dict[str, Any]] = []
    for variant in sorted(
        variants,
        key=lambda item: (
            int(item.get("variant_sort_index") or 0),
            str(item.get("variant_key") or ""),
        ),
    ):
        variant_key = str(variant.get("variant_key") or "").strip()
        display_url = str(variant.get("display_url") or "").strip()
        variant_hash = str(variant.get("file_hash") or "").strip().lower()
        is_archived = str(variant.get("resource_origin") or "") == "image_resources"
        if variant_key and variant_key in seen_keys:
            continue
        if display_url and display_url in seen_display_urls:
            continue
        if is_archived and variant_hash and variant_hash in seen_archived_hashes:
            continue
        if variant_key:
            seen_keys.add(variant_key)
        if display_url:
            seen_display_urls.add(display_url)
        if is_archived and variant_hash:
            seen_archived_hashes.add(variant_hash)
        deduped.append(variant)
    return deduped


def build_image_variants(
    image: ImageModel, merged_payload: dict[str, Any]
) -> list[dict[str, Any]]:
    group_key = variant_group_key_for_image(image, merged_payload)
    local_variant = build_local_image_variant(
        image, merged_payload, group_key=group_key
    )
    variants: list[dict[str, Any]] = []

    # Determine local asset category to help decide which variants to create
    local_asset_category = get_local_asset_category(
        merged_payload.get("file_path"), merged_payload.get("mimetype")
    )

    # Validate local file health (if it should exist)
    local_file_path = Path(_image_library_path()) / str(image.file_path)
    if local_file_path.exists():
        is_healthy, health_issue = validate_local_file_health(local_file_path)
        if not is_healthy:
            # Log issue but continue - we'll use whatever metadata we have
            pass  # Health issues are tracked at display time, not variant build time

    # Only create CivitAI remote video variant if local asset is NOT already a video
    # This prevents duplicates when downloading videos directly from CivitAI
    remote_video_variant = build_civitai_video_variant(
        image,
        merged_payload,
        group_key=group_key,
        poster_url=local_variant.get("poster_url")
        or local_variant.get("preview_image_url"),
        local_asset_category=local_asset_category,
    )
    if remote_video_variant is not None:
        variants.append(remote_video_variant)

    variants.append(local_variant)

    json_metadata = merged_payload.get("json_metadata")
    static_variant_meta: dict[str, Any] | None = None
    archived_variant_meta: dict[str, Any] | None = None

    if isinstance(json_metadata, dict):
        candidate_static = json_metadata.get("civitai_source_variant_static")
        if isinstance(candidate_static, dict):
            static_variant_meta = candidate_static
        candidate_archived = json_metadata.get("civitai_source_variant")
        if isinstance(candidate_archived, dict):
            archived_variant_meta = candidate_archived

    if static_variant_meta is None and isinstance(
        merged_payload.get("civitai_source_variant_static"), dict
    ):
        static_variant_meta = merged_payload.get("civitai_source_variant_static")
    if archived_variant_meta is None and isinstance(
        merged_payload.get("civitai_source_variant"), dict
    ):
        archived_variant_meta = merged_payload.get("civitai_source_variant")

    if isinstance(static_variant_meta, dict):
        static_variant = build_static_resource_variant(
            image,
            static_variant_meta,
            group_key=group_key,
            variant_key_suffix="static-source",
            variant_label="Archived Static Source",
            variant_role="static_source",
            variant_sort_index=200,
        )
        if static_variant is not None:
            variants.append(static_variant)

    if isinstance(archived_variant_meta, dict):
        archived_variant = build_static_resource_variant(
            image,
            archived_variant_meta,
            group_key=group_key,
            variant_key_suffix="archived-source",
            variant_label="Archived Source Variant",
            variant_role="archived_source",
            variant_sort_index=210,
        )
        if archived_variant is not None:
            variants.append(archived_variant)

    return dedupe_image_variants(variants)


def merge_display_item_variant(
    base_payload: dict[str, Any], variant: dict[str, Any]
) -> dict[str, Any]:
    display_item = dict(base_payload)
    for field_name in (
        "file_name",
        "original_file_name",
        "file_hash",
        "file_size",
        "width",
        "height",
        "mimetype",
        "file_path",
        "source_url",
        "video_poster_url",
        "video_thumbnail_url",
        "preview_image_url",
        "civitai_uuid",
        "civitai_hash",
        # Per-variant tag data — overwrite base tags with the active
        # variant's tags so the frontend displays the correct set.
        "civitai_tags",
        "user_tags",
        "user_negative_tags",
        "prompt_tags",
        "danbooru_tags",
    ):
        if field_name in variant:
            display_item[field_name] = variant.get(field_name)

    display_item["display_url"] = variant.get("display_url")
    display_item["poster_url"] = variant.get("poster_url")
    display_item["variant_key"] = variant.get("variant_key")
    display_item["variant_label"] = variant.get("variant_label")
    display_item["variant_role"] = variant.get("variant_role")
    display_item["variant_sort_index"] = variant.get("variant_sort_index")
    display_item["resource_origin"] = variant.get("resource_origin")
    display_item["resource_status"] = variant.get("resource_status")
    display_item["is_remote_resource"] = bool(variant.get("is_remote"))
    display_item["is_local_resource"] = bool(variant.get("is_local"))
    display_item["editable_file_hash"] = variant.get(
        "editable_file_hash"
    ) or base_payload.get("editable_file_hash")
    return display_item


def build_grouped_display_item(
    image: ImageModel,
    merged_payload: dict[str, Any],
    variants: list[dict[str, Any]],
    variant_group_id: int | None = None,
) -> dict[str, Any]:
    group_key = variant_group_key_for_image(image, merged_payload)
    default_variant = variants[0] if variants else {}
    base_payload = dict(merged_payload)
    base_payload["editable_file_hash"] = image.file_hash
    base_payload["group_primary_file_hash"] = image.file_hash
    base_payload["base_image_id"] = image.id
    base_payload["variant_group_key"] = group_key
    base_payload["variant_count"] = len(variants)
    base_payload["variants"] = variants
    base_payload["default_variant_key"] = default_variant.get("variant_key")
    base_payload["active_variant_key"] = default_variant.get("variant_key")
    # Use variant_group.id for unique identity when available, falling back
    # to the legacy hash-based key for backward compatibility.
    if variant_group_id is not None:
        base_payload["gallery_item_key"] = f"group:{variant_group_id}"
        base_payload["variant_group_id"] = variant_group_id
    else:
        base_payload["gallery_item_key"] = f"group:{group_key}"
    base_payload["display_mode"] = "grouped"
    base_payload["variant_index"] = 0
    return merge_display_item_variant(base_payload, default_variant)


def build_flat_variant_display_items(
    image: ImageModel, merged_payload: dict[str, Any], variants: list[dict[str, Any]]
) -> list[dict[str, Any]]:
    group_key = variant_group_key_for_image(image, merged_payload)
    flat_items: list[dict[str, Any]] = []
    for variant_index, variant in enumerate(variants):
        base_payload = dict(merged_payload)
        base_payload["editable_file_hash"] = image.file_hash
        base_payload["group_primary_file_hash"] = image.file_hash
        base_payload["base_image_id"] = image.id
        base_payload["variant_group_key"] = group_key
        base_payload["variant_count"] = len(variants)
        base_payload["variants"] = [variant]
        base_payload["default_variant_key"] = variant.get("variant_key")
        base_payload["active_variant_key"] = variant.get("variant_key")
        base_payload["gallery_item_key"] = variant.get("variant_key")
        base_payload["display_mode"] = "variant"
        base_payload["variant_index"] = variant_index
        flat_items.append(merge_display_item_variant(base_payload, variant))
    return flat_items


def build_display_items_for_image(
    image: ImageModel,
    merged_payload: dict[str, Any],
    *,
    group_variants: bool,
    variant_group_id: int | None = None,
) -> list[dict[str, Any]]:
    variants = build_image_variants(image, merged_payload)
    if not variants:
        return []
    if group_variants:
        return [build_grouped_display_item(image, merged_payload, variants, variant_group_id=variant_group_id)]
    return build_flat_variant_display_items(image, merged_payload, variants)
def merge_duplicate_grouped_items(items: list[dict[str, Any]]) -> list[dict[str, Any]]:
    """Merge grouped display items that share the same gallery_item_key.

    Duplicate CivitAI assets (same SHA256, different CivitAI IDs) each
    produce their own grouped display item with the same gallery_item_key.
    This function merges them into a single item whose variant list is the
    union of all duplicates' variants, so the user sees one tile with a
    variant picker to switch between the different CivitAI entries.
    """
    merged: dict[str, dict[str, Any]] = {}
    order: list[str] = []
    for item in items:
        key = item.get("gallery_item_key", "")
        if key not in merged:
            merged[key] = dict(item)
            order.append(key)
            continue

        existing = merged[key]
        # Collect all variants from both items, deduplicating by variant_key
        existing_variants: list[dict[str, Any]] = existing.get("variants") or []
        new_variants: list[dict[str, Any]] = item.get("variants") or []
        seen_vkeys: set[str] = {
            v.get("variant_key") for v in existing_variants if v.get("variant_key")
        }
        for v in new_variants:
            vk = v.get("variant_key")
            if vk and vk not in seen_vkeys:
                existing_variants.append(v)
                seen_vkeys.add(vk)

        existing["variants"] = existing_variants
        existing["variant_count"] = len(existing_variants)
        existing["default_variant_key"] = (
            existing_variants[0].get("variant_key") if existing_variants else None
        )
        existing["active_variant_key"] = (
            existing_variants[0].get("variant_key") if existing_variants else None
        )

        # Merge collection names/ids from the duplicate
        existing_cnames = set(existing.get("collection_names") or [])
        existing_cids = set(existing.get("collection_ids") or [])
        for cname in item.get("collection_names") or []:
            existing_cnames.add(cname)
        for cid in item.get("collection_ids") or []:
            existing_cids.add(cid)
        existing["collection_names"] = list(existing_cnames)
        existing["collection_ids"] = list(existing_cids)

        # Re-merge the default variant into the top-level payload
        if existing_variants:
            merged_item = merge_display_item_variant(existing, existing_variants[0])
            # Copy the variant-merged fields back into the existing dict
            existing.update(merged_item)

    return [merged[k] for k in order]


# Multiplier applied to the requested page size when using cursor-based
# pagination.  Because grouping/merging can reduce N DB rows to fewer
# display items, we over-fetch from the DB and trim after merging so the
# caller always receives a full page.
OVERFETCH_FACTOR = 3

# Backwards-compatible alias (main.py loaders referenced the private name).
_OVERFETCH_FACTOR = OVERFETCH_FACTOR
