# Image API & Data Pipeline

## Design Decisions

### Gallery hash sort
`file_hash` sorting uses `ImageModel.file_hash`, the same value as the
`duplicate_hash` status filter, with image ID as a deterministic tiebreaker.
Its `fh:` keyset cursor must retain both values across pages. Variant grouping
can collapse matching hashes; use Flat grouping to see individual images.

### Gallery change invalidation
SQLite image and related metadata changes are recorded transactionally in the
bounded `gallery_image_changes` journal by `services/image_changes.py`.
Shared metadata edits and uninstrumented external commits use a global-resync
event. `/api/images/state` exposes the database identity and revision;
`/api/images/changes` exposes bounded incremental results and signals stale
cursors. Both server cache implementations observe that revision before cache
reads and ETag generation. The original gallery and Gallery Lab requery on
revision changes when auto-refresh is enabled, preserving selection; Lab also
restores scroll and keeps fullscreen media playback intact. Direct sidecar edits
outside AtelierAI require a rescan. Non-SQLite databases do not currently have
an external-change feed.

### CivitAI NSFW level promotion
`metadata_extraction.extract_civitai_nsfw_level` reads the normalized sidecar
envelope at `civitai_data.normalized.image.nsfw_level` first, then falls back
to legacy `civitai_data` and `civitai` fields. A partial envelope must not hide
a valid legacy rating. Safety classes are derived from the CivitAI level; the
user NSFW columns are overrides, not a destination for imported ratings.

### Source facet requires `source_site` to be populated
The gallery `source` facet and the "Source Site" info card read
`images.source_site` directly (not inferred from `source_url`). Until
2026-12-19 nearly every CivitAI row had it `NULL` because the canonical
relative `source_url` form failed `is_civitai_image_url()`; the facet showed
only ~436 of ~49.7k CivitAI images. Fixed at the write path
(`ImageProcessor.create_database_record`) and backfilled by the
`migrate.backfill_civitai_source_site` startup step. `source_site` is now a
reliable filter key for CivitAI imports; rows with a non-CivitAI `source_url`
or none at all legitimately stay `NULL` and do not appear under the facet.

### ImageData DTO does not include all DB columns
`ImageData.from_db_record()` does NOT include `user_tags`, `user_nsfw_rating`, `user_nsfw_safety_class`, etc. These are injected separately in `_load_display_image_items()`. When adding new DB columns that need to appear in the image list API, both `from_db_record()` (for the DTO) and `_load_display_image_items()` (for the merge) may need updates.

### user_tags injection
The `ImageModel.user_tags` JSON column is NOT in the ImageData DTO. It is injected in `_load_display_image_items` only when sidecar JSON does not provide it. Any code that builds image display items must explicitly handle `user_tags`.

### `metadata_created` is a real DTO field (2026-12-17)
`ImageData.metadata_created` (ISO 8601 string) is the true creation/publication date from image metadata, promoted from the sidecar `civitai_data.normalized`. It is distinct from `date_created`/`date_modified`, which are file stat times (import time). `/api/query` sorts on it via the `mc:` keyset cursor and injects it into items directly; the single-image detail endpoint relies on the DTO.

**DTO four-place rule:** a field must be registered in all four places or it is silently absent from one path: the dataclass declaration, `from_dict`, `from_db_record`, `to_dict`. Use `getattr(db_record, "<name>", None)` in `from_db_record` so an older database without the column cannot raise. Gotcha (2026-12-17): a batch edit reported the field as added when one of the four edits had failed. The field was missing for a whole session while tests stayed green, because the query path bypasses the DTO. After adding a DTO field, grep all four sites; do not rely on the edit tool's success message.

### Tag counting uses DB observations, not json_metadata
Gallery tag counting queries `authority_terms` joined with `image_concept_observations` and `tag_authorities`. The old JSON-parsing functions are deprecated. Tag filtering still uses `Concept`/`ConceptAlias` + `ImageConceptObservation`. User tags not yet in `authority_terms` are supplemented by scanning `ImageModel.user_tags`.

### Frontend tag data flows through two pipelines
- **Gallery/All scope**: Backend endpoints (`/taxonomy/tree/state`, `/taxonomy/tree/tags/{source}`)
- **Selected scope**: Selected image's `user_tags` field passed via `window.postMessage` from gallery iframe (`main.js`) to tree iframe (`tree.js`)

### Gallery search and tag filters honor user negative overrides (2026-06)
Negative overrides are additive user-authority observations (`is_present=False`); the upstream civitai/danbooru observation stays `is_present=True`. Filtering by `is_present` alone is therefore NOT enough — the image also matches via its positive upstream observation. Both must be applied:

1. Observation queries require `is_present.is_(True)` (concept and authority-term branches in `ImageQueryService._search_image_ids_phased` / `_tag_branch_search` and `_image_ids_for_tag_name`).
2. Subtract user-negative overrides: `ImageQueryService._user_negative_override_map(session)` returns `{normalized_name -> set(image_ids)}` from user-authority terms joined to `is_present=False` observations; `_image_ids_negated_by_overrides(session, matched_tag_names)` unions IDs whose override name exactly matches a matched tag name (an override on "furry" does NOT suppress "furry ears" matches).

In search (`_search_image_ids_phased`) the subtraction is tag-branch-only (`matched -= negated & tag_branch_matched`), so Phase-2 column matches (file name, URL, …) keep an image discoverable even when its tag match is overridden. In `filter_image_ids_by_tag_names`, the subtraction applies to both include and exclude semantics — an overridden image "effectively lacks" the tag. Callers (`main.py` wrapper, `gallery_filter_service._apply_tag_filters`) are fixed transitively.

### Frontend effective-tag list: overrides suppress any source; single global sort (2026-06)
`buildEffectiveImageTagEntries` (main.js) builds the fullscreen-preview effective tag list. Two rules:
1. **A user negative override hides the tag regardless of which authority reported it.** The skip is NOT civitai-only — an image may carry the tag from danbooru/prompt observations only (no civitai obs at all), and the override means "this tag is wrong for this image" (matches backend `ImageQueryService` semantics).
2. **The combined list is sorted globally alphabetically** (`entries.sort` by name after the pass over `TAG_SOURCE_ORDER`). `TAG_SOURCE_ORDER` only decides attribution/dedupe priority when the same tag name arrives from multiple sources — the first source in `['civitai','danbooru','prompt','user']` containing the name wins.

Cache gotcha: `index.html` loads `main.js` with a `?v=` cache-buster — bump it when shipping frontend fixes, or browsers serve stale JS and verification falsely fails.

## Key Files
- `app/backend/services/display_item_builder.py` — display-item builders (extracted from main.py 2026-12-04, Phase 0 of unified gallery framework; shared helpers in `utils/media_meta.py`)
- `app/backend/image_data.py` — `ImageData.from_db_record()`
- `app/backend/main.py` — `_load_display_image_items()`, gallery tag counting functions (builders now imported from the service)
- `app/backend/services/gallery_query.py` — imports builders directly from `services.display_item_builder` (no more injected callables for builders)
- `app/backend/services/image_query_service.py` — `filter_image_ids_by_tag_names()`
- `app/backend/services/image_service.py` — image CRUD operations
- `app/backend/routers/images.py` — image API endpoints
- `app/frontend/js/main.js` — gallery, selected-image tag pipeline
- `app/frontend/js/tree.js` — concept hierarchy tree UI

### Phase-0 extraction invariants (2026-12-04)
- Builders live in `services/display_item_builder.py`; config paths are read at CALL TIME via `atelierai.config` attributes (`_image_library_path()` / `_image_resources_path()` accessors) — never baked at import — so monkeypatching `app_config` works.
- `main.py` keeps backward-compat aliases (`_build_display_items_for_image` etc.) imported from the service; loaders and `GalleryQuery` use the real module.
- `OVERFETCH_FACTOR` is defined once in `display_item_builder` (private alias `_OVERFETCH_FACTOR` for main.py loaders; `gallery_query.py` imports it).
- Shared leaf helpers (`guess_suffix`, `sha256_file`, `detect_downloaded_media`, `build_civitai_original_filename`, `extract_civitai_uuid_from_url_hash`, `normalize_mime_type`, `url_looks_like_video`) live in `utils/media_meta.py`. main.py keeps its own historical private copies for the import pipeline — `backend.main._detect_downloaded_media` patch targets keep working.
- Parity is guarded by `tests/test_display_item_builder_snapshots.py` (golden JSON under `tests/__snapshots__/`, regenerate with `UPDATE_SNAPSHOTS=1`).

## Gotchas
- Adding a column to `ImageModel` does NOT make it appear in `/images/` responses — must update both DTO and merge logic
- Sidecar JSON can override DB values in the display pipeline

### Blurhash display prefers the 4x4 block (2026-12-19)
The legacy `blurhash` column holds a 28-char 4x3 hash that decodes with
visible "cropped" banding (missing fourth frequency row); the finer 4x4 sits
in `json_metadata.blurhash["4x4"]`. `ImageData._resolve_display_blurhash`
prefers the 4x4 and falls back to the column, `ImageProcessor` now encodes
4x4 for new imports, and the CivitAI duplicate-asset ingest computes a local
hash instead of storing none (which made pairs fall back to CivitAI's
server-side hash and look different from their byte-identical twins).
`scripts/backfill_image_columns.py --blurhash-only` aligns legacy rows
(promote 4x4 → column; compute missing images; route videos — by extension
OR mimetype, since a few videos are stored under .jpg names — to
`compute_video_poster_blurhash`, which extracts a poster frame via ffmpeg
from the preserved `civitai_search_media/<id>/original.*` bytes. Videos
without preserved bytes keep NULL (`blurhash_videos_skipped`, NOT errors)
and the frontend falls back to CivitAI's real hash; CivitAI's constant
`U00000…` placeholder is treated as no-hash. Live run: 46,265 images
upgraded to 4x4 + 3,266 videos hashed; 504 videos keep the fallback. All
duplicate-hash groups — image and video — now render consistent
placeholders. Note: video rows keyed on `civitai_image_id`; rows without
one cannot be extracted locally.

### Fullscreen reveal: originals bypass the grace window (2026-12-19)
Fullscreen flash suppression gates only the thumb/preview tiers: a lower
tier waits out `FULLSCREEN_REVEAL_DELAY_MS` (150ms) before painting, but
the ORIGINAL paints the moment it decodes. Paired with a triple-buffer
prefetch (`fullscreen.prefetch(neighbor)` called from
`navigateFullscreen`/`openFullscreenAt`) the original is nearly always
cache-served, so navigation reveals in ~10-25ms. Tuning history: a
uniform 100ms window (hold everything) hid the thumb flash but felt
sluggish; raising it to 150ms made it worse; gating only lower tiers +
prefetch removed the wait entirely. Do not reintroduce a blanket delay
on the original tier — that was the regression users felt. Videos are
unaffected (poster + autoplay path).
