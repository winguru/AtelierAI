# ── Memory ───────────────────────────────────────────────────────────────────
# 📄 docs: app/docs/memories/image-api.md
# 📄 docs: app/docs/memories/civitai-integration.md
# ──────────────────────────────────────────────────────────────────────────────
"""Shared media metadata helpers (Phase 0 extraction, unified gallery framework).

These helpers were extracted from ``main.py`` because they are needed by both
the display-item builders (``services/display_item_builder.py``) and main.py's
import/preservation pipelines. They are intentionally dependency-free (stdlib
only + ``image_processor.sanitize_display_filename``) so both modules can
import them without circular-import risk.

Historical note: until 2026-12-04 these lived as ``main.py`` module-local
functions. Existing tests that monkeypatched
``backend.main._detect_downloaded_media`` (etc.) were updated to patch
``backend.utils.media_meta`` targets instead — see
``tests/test_civitai_cdn_503_softskip.py``.
"""

from __future__ import annotations

import hashlib
from pathlib import Path
from urllib.parse import urlparse

from image_processor import sanitize_display_filename

# Video file suffixes used for URL/extension-based category checks.
VIDEO_FILE_SUFFIXES = {".mp4", ".webm", ".mov", ".mkv"}

# Backwards-compatible private alias (main.py referenced the private name).
_VIDEO_FILE_SUFFIXES = VIDEO_FILE_SUFFIXES


def guess_suffix(mime_type: str | None) -> str:
    mime = (mime_type or "").lower()
    if "mp4" in mime:
        return ".mp4"
    if "webm" in mime:
        return ".webm"
    if "quicktime" in mime:
        return ".mov"
    if "m4v" in mime:
        return ".m4v"
    if "matroska" in mime or "mkv" in mime:
        return ".mkv"
    if "png" in mime:
        return ".png"
    if "webp" in mime:
        return ".webp"
    if "gif" in mime:
        return ".gif"
    if "jpeg" in mime or "jpg" in mime:
        return ".jpg"
    return ".jpg"


def sha256_file(file_path: Path) -> str:
    digest = hashlib.sha256()
    with open(file_path, "rb") as handle:
        while True:
            chunk = handle.read(1024 * 1024)
            if not chunk:
                break
            digest.update(chunk)
    return digest.hexdigest()


def detect_downloaded_media(file_path: Path) -> tuple[str, str | None]:
    """Return (category, mime_type) inferred from file bytes and extension."""
    try:
        with open(file_path, "rb") as handle:
            header = handle.read(64)
    except OSError:
        return "unknown", None

    if header.startswith(b"\xff\xd8"):
        return "image", "image/jpeg"
    if header.startswith(b"\x89PNG\r\n\x1a\n"):
        return "image", "image/png"
    if header.startswith(b"GIF8"):
        return "image", "image/gif"
    if len(header) >= 12 and header.startswith(b"RIFF") and header[8:12] == b"WEBP":
        return "image", "image/webp"
    if len(header) >= 12 and header[4:8] == b"ftyp":
        brand = header[8:12]
        if brand == b"qt  ":
            return "video", "video/quicktime"
        return "video", "video/mp4"
    if header.startswith(b"\x1a\x45\xdf\xa3"):
        return "video", "video/webm"

    suffix = file_path.suffix.lower()
    if suffix in {".mp4", ".m4v", ".mov", ".mkv", ".webm"}:
        return "video", None
    if suffix in {".jpg", ".jpeg", ".png", ".webp", ".gif"}:
        return "image", None
    return "unknown", None


def build_civitai_original_filename(
    image_id: int,
    preferred_name: str | None,
    image_url: str,
    mime_type: str | None,
) -> str:
    suffix = guess_suffix(mime_type)

    candidates: list[str] = []
    if isinstance(preferred_name, str) and preferred_name.strip():
        candidates.append(preferred_name.strip())

    url_path_name = Path(urlparse(image_url).path).name
    if url_path_name:
        candidates.append(url_path_name)

    for candidate in candidates:
        safe_name = sanitize_display_filename(candidate, fallback_ext=suffix)
        if not safe_name:
            continue
        return safe_name

    return f"civitai_{image_id}{suffix}"


def extract_civitai_uuid_from_url_hash(url_hash: str | None) -> str | None:
    """Extract UUID from CivitAI CDN URL hash (typically: <uuid>/<params>/<filename>)."""
    if not url_hash:
        return None
    text_hash = str(url_hash).strip()
    if not text_hash:
        return None
    # Civitai URL hash format: https://image.civitai.com/xG1nkqKTMzGDvpLrqFT7WA/{uuid}/{params}/{filename}
    # We want just the uuid portion
    parts = text_hash.split("/")
    if parts:
        candidate = parts[0].strip()
        if candidate and len(candidate) > 8:  # UUID-like length
            return candidate
    return text_hash if len(text_hash) > 8 else None


def normalize_mime_type(mime_type: str | None) -> str:
    return str(mime_type or "").split(";", 1)[0].strip().lower()


def url_looks_like_video(url: str | None) -> bool:
    text = str(url or "").strip()
    if not text:
        return False
    try:
        suffix = Path(urlparse(text).path).suffix.lower()
    except Exception:
        return False
    return suffix in _VIDEO_FILE_SUFFIXES
