# Unified Gallery Framework — Feature Parity Checklist

**Date:** 2026-12-03
**Status:** Active — the prototype's definition of done (hard gate)
**Parent plan:** `UNIFIED_GALLERY_FRAMEWORK_PLAN.md`

---

## How to use this checklist

- **Hard gate (decision 2026-12-03):** integration planning for migrating existing pages starts only when every MUST item below is ✅ verified.
- **Verify via:** `test` (automated — core unit tests, pytest, normalization snapshots) or `manual` (click-through on `/frontend/gallery-lab.html`).
- MUST items are never silently dropped. If one proves wrong during prototype dev, it moves to *Intentionally dropped* or *Deferred* via an explicit decision recorded in this file.
- Status marks: ☐ pending · 🟡 partial · ✅ verified · ⏭ deferred

---

## MUST preserve (hard gate)

### Selection — `SEL`

| Status | ID | Feature | Source | Verify |
|---|---|---|---|---|
| ☐ | SEL-1 | Key-based multi-select: plain = single, ctrl/cmd = toggle, shift = range over visual order | main.js | test |
| ☐ | SEL-2 | Range anchored on last anchor key; anchor updates on plain/ctrl click | main.js | test |
| ☐ | SEL-3 | Selection persisted across reloads (all providers) + stale-key pruning | decision | test |
| ☐ | SEL-4 | Select-all-matching (provider `getKeys`) + select-all-visible | main.js | manual |
| ☐ | SEL-5 | Selection counter + clear + modifier hints | both | manual |
| ☐ | SEL-6 | Fullscreen `Space` toggles selection of current item | both | manual |
| ☐ | SEL-7 | Bulk-edit operates on the whole selection (incl. single active item) | main.js | manual |

### Query & pagination — `QRY`

| Status | ID | Feature | Source | Verify |
|---|---|---|---|---|
| ☐ | QRY-1 | Cursor pagination with offset fallback; overfetch+trim for grouped pages | main.js + backend | test |
| ☐ | QRY-2 | Next-page prefetch with AbortController; reused only when signature matches | main.js | test |
| ☐ | QRY-3 | Filter signature guards stale in-flight responses | main.js | test |
| ☐ | QRY-4 | Infinite scroll (shared `InfiniteScroll`) | both | manual |
| ☐ | QRY-5 | Auto-load-if-all-hidden (token-guarded) when client hides empty the grid | search-lab | test |
| ☐ | QRY-6 | Fullscreen page-boundary navigation auto-loads next page | both | manual |
| ☐ | QRY-7 | Auto-refresh on provider `stateSignature()` change; toggleable per page (local-library implemented; other providers pending) | decision | manual |
| ☐ | QRY-8 | Robust fetch plumbing: timeouts, stale-load watchdog, pending-fresh-search queue | search-lab | manual |

### Filters — `FLT`

| Status | ID | Feature | Source | Verify |
|---|---|---|---|---|
| ☐ | FLT-1 | Free-text search + autocomplete with counts (`/api/search/suggest`) | main.js | manual |
| ☐ | FLT-2 | Filter categories: software, source, mimetype, NSFW rating/safety, artist, tags, collections, missing, status | main.js | manual |
| ☐ | FLT-3 | Include / exclude / **absent** tri-state per term | main.js | test |
| ☐ | FLT-4 | Missing-source toggles per tag source (civitai/danbooru/prompt/user) | main.js | manual |
| ☐ | FLT-5 | Sort orders incl. provider-attribute sorts (reactions etc.) | both | test |
| ☐ | FLT-6 | NSFW control: per-provider strategy + facet pills (remote) | both | manual |
| ☐ | FLT-7 | Client-side hide-filters (seen/saved/rated/identical) with truthful facets | search-lab | test |
| ☐ | FLT-8 | URL param state + navigation-type gating (no auto re-run on reload) | search-lab | test |
| ☐ | FLT-9 | Filter→provider mapping is capability-gated (panel shows only supported controls) | plan §8 | test |
| ☐ | FLT-10 | **Server-side CivitAI attribute filters**: `base_model:` / `checkpoint:` / `lora:` (exact, case-insensitive) / `prompt:` (substring) + facet counts (`POST /api/filters/facets`) over the whole library — not sampled from loaded tiles. Backend done; lab UI pending. | new (2026-12-17) | test |

### Rendering & progressive display — `REN`

| Status | ID | Feature | Source | Verify |
|---|---|---|---|---|
| ☐ | REN-1 | Placeholder/blurhash first paint on every tile | both | manual |
| ☐ | REN-2 | Tiles load the 256px local thumb (fixes main gallery full-size tiles) | fix | manual |
| ☐ | REN-3 | Fullscreen tiered load: placeholder → thumb → preview → original, network-verified upgrades, generation-counter race safety | search-lab | manual |
| ☐ | REN-4 | Load-failure classification: transient retry w/ backoff vs permanent 4xx error state | search-lab | test |
| ☐ | REN-5 | fade-in / `.loaded` transitions on tier swap | both | manual |
| ☐ | REN-6 | Toolbar: thumb-size slider, infinite toggle, sort (shared `GalleryToolbar`) | search-lab | manual |
| ☐ | REN-7 | Scroll restoration for the grid scroller (sessionStorage) | fix | manual |
| ☐ | REN-8 | Opt-in debug panel: tier, payload JSON, key diagnostics (off by default) | decision | manual |

### Detail, sidebar & fullscreen — `DET`

| Status | ID | Feature | Source | Verify |
|---|---|---|---|---|
| ☐ | DET-1 | Sidebar detail w/ lazy blob fetch (exif/civitai/metadata on first selection) | main.js | manual |
| ☐ | DET-2 | Multi-selection summary with distinct-value merge display | main.js | manual |
| ☐ | DET-3 | Schema-driven tabs from `attributeSchema` (replaces hand-rolled 9-tab & 3-tab panes) | plan §11 | manual |
| ☐ | DET-4 | Fullscreen counter `i / N`, loop toggle, variant stepping at group boundaries | main.js | manual |
| ☐ | DET-5 | Effective-tags panel incl. negative-override suppression semantics | main.js | manual |
| ☐ | DET-6 | Editable fields + save-to-group (bulk edit) | main.js | manual |
| ☐ | DET-7 | CivitAI artist panel: avatar, stats, block badge, relative time | search-lab | manual |
| ☐ | DET-8 | **Image detail endpoint exposes `metadata_created` (and date fields).** `GET /api/images/{image_id}` is served by `main.get_image_detail` (via the lazy shim in `routers/images.py`) with `response_model=dict`. It hand-builds its payload and does **not** go through the `ImageData` DTO, so the new DTO field does not reach it; the response currently has no `*-created` keys at all. `/api/query` is unaffected (it injects `metadata_created` directly). Decide: add the field to the detail payload (minimal) or migrate the endpoint onto the DTO (larger). | image-api.md | curl |

### Grouping — `GRP`

| Status | ID | Feature | Source | Verify |
|---|---|---|---|---|
| ☐ | GRP-1 | Variant groups: `i/N` badge, arrow-key stepping, backend collapse + dedupe defense | main.js | manual |
| ☐ | GRP-2 | `identical` mode: perceptual-hash clustering (search-lab dedupe generalized) | search-lab | test |
| ☐ | GRP-3 | `post` mode: group by `civitai_post_id` | plan §10 | test |
| ☐ | GRP-4 | Grouping mode serialized in URL state | plan §10 | test |

### Video — `VID`

| Status | ID | Feature | Source | Verify |
|---|---|---|---|---|
| ☐ | VID-1 | Poster-first tiles + hover-to-play (`preload="none"`) | both | manual |
| ☐ | VID-2 | Animated thumbnails via observer with fetch-concurrency control | main.js | manual |
| ☐ | VID-3 | Remote first-frame seek trick for video tiles | search-lab | manual |
| ☐ | VID-4 | Transcode fallback (`/video_mp4`, Electron UA) | main.js | manual |
| ☐ | VID-5 | Fullscreen `<video controls>` + loop toggle; detail autoplay muted loop | both | manual |

### Actions & bulk — `ACT`

| Status | ID | Feature | Source | Verify |
|---|---|---|---|---|
| ☐ | ACT-1 | Bulk import dialog + task polling (`/api/import_civitai/batch` → `/api/tasks/{id}`) | search-lab | manual |
| ☐ | ACT-2 | Ratings: keep/skip/discard, `z`/`x`/`c` shortcuts, advance-after-rate, bulk rate | search-lab | manual |
| ☐ | ACT-3 | Provider action registry: repair, rescan, delete, collection add/remove | main.js | manual |
| ☐ | ACT-4 | Preserve-on-view as provider `preload` hook (bridge capture = one impl) + explicit preserve action | decision | manual |
| ☐ | ACT-5 | Library-status badges (✓ Saved) via batched status lookup | search-lab | manual |
| ☐ | ACT-6 | Artist block/discard actions (`b` / `v` shortcuts) | search-lab | manual |

### State & persistence — `STA`

| Status | ID | Feature | Source | Verify |
|---|---|---|---|---|
| ☐ | STA-1 | URL: full FilterState (incl. grouping) via `history.replaceState` | search-lab | test |
| ☐ | STA-2 | localStorage prefs: thumb size, infinite, sort, theme | both | test |
| ☐ | STA-3 | Shared cookies: theme + NSFW visibility | both | test |
| ☐ | STA-4 | Consistent key namespaces: `atelier.gallery.<page>.*` | plan §13 | test |

---

## Preserve function, redesign implementation

| Feature | Redesign |
|---|---|
| 10-tab detail pane (main) / 3-tab pane (search-lab) | schema-driven tabs from `attributeSchema` (DET-3) |
| tag-tree/models iframe `postMessage` linkage | framework selection events consumed at integration |
| gallery height-sync hack (`PANE_HEIGHT_CALIBRATION_PX`) | CSS layout (dies with pane redesign) |
| cache-buster `?v=` on one big file | ES-module import map versioning |
| main gallery inline toolbar | shared `GalleryToolbar` (REN-6) |
| two blurhash decoders | one `core/blurhash.js` |
| NSFW dual semantics | per-provider `nsfw-strategy` capability (FLT-6) |
| auto-refresh 2.5s poll inside main.js | `QueryEngine` + provider `stateSignature()` (QRY-7) |

## Intentionally dropped

| Dropped | Rationale |
|---|---|
| Index-based selection (search-lab) | key-based strictly better (SEL-1) |
| Dead `restoreScrollPosition` | replaced by working scroll restoration (REN-7) |
| Legacy GET `/images/` URL builders in frontend | superseded by `POST /api/query` |
| `TEST_PAGE_SIZE = 120` hardcode | config-driven page size |
| `lab-theme` localStorage keys | shared theme cookie (STA-3) |
| Fullscreen debug overlay as always-available special case | opt-in debug panel (REN-8) |

## Deferred (post-V1)

Marquee/range-rect select · virtualization/windowing · `similar-base` + `manual` grouping modes · taxonomy-duplicates panel · perceptual indexing at scale · iframe tree linkage (see plan §18)

---

## Decisions locked (2026-12-03)

1. Preserve-on-view → provider `preload` hook (ACT-4)
2. Selection persistence → persist for all providers (SEL-3)
3. Auto-refresh → framework feature via `stateSignature()` (QRY-7)
4. Debug overlay → opt-in debug flag (REN-8)
5. Parity gate → hard gate: this checklist is the prototype's definition of done

## Verification log

Record each verification as items complete:

| Date | Item(s) | Notes |
|---|---|---|
| 2026-12-04 | (Phase 0 foundation) | Display-item builders extracted to `services/display_item_builder.py` + `utils/media_meta.py`; 8 golden snapshots + 34 related tests green; live `/api/query`, `/api/images/`, summary verified on port 8001 (47,846 images) |
| 2026-12-10 | SEL-1, SEL-2, SEL-3, SEL-5, SEL-6, SEL-7 | Single/ctrl-toggle/shift-range selection + multi-select sidebar summary (distinct-value merge) verified in browser on library provider. SEL-4 (select-all) pending provider getKeys. |
| 2026-12-10 | QRY-1, QRY-2, QRY-3, QRY-4 | Cursor pagination 120→360 via infinite scroll (gridScroll mount fix); prefetch consumed (2 queries on load); filter signature guards in engine. |
| 2026-12-10 | QRY-7 partial | stateSignature() implemented in local-library provider; auto-refresh polling not yet wired in index.js. |
| 2026-12-10 | FLT-5, FLT-6, FLT-8, FLT-9 | Sort orders + NSFW server-hidden (safe → 2 items) + URL params saved/restored (q=landscape&nsfw=safe) + capability-gated provider query. |
| 2026-12-10 | REN-1, REN-2, REN-5, REN-7 partial | Blurhash placeholders painted on all 120 tiles (AC-component decode bug fixed); tiles use 256px /thumb endpoint; fade transitions; debug panel still TODO. |
| 2026-12-10 | DET-1 partial, DET-2, DET-4 | Sidebar single-item fields + multi-select summary; fullscreen tier progression to 'original' with counter `i / N ✓` + variant stepping + Space-to-select + Escape. Effective-tags panel (DET-5) pending. |
| 2026-12-10 | VID-1, VID-5 | Video tile with ▶ badge + hover-play; fullscreen `<video controls>` verified (0YJ1T93R0...mp4). VID-2/VID-3/VID-4 pending. |
| 2026-12-10 | STA-1, STA-2, STA-3, STA-4 | URL/localStorage/cookie/namespace keys per plan §13 (page-keyed storage prefixes). |
| 2026-12-16 | REN-1 | Blurhash placeholder decode FIXED: AC components are 3 base-19 quantized values (qR=floor(v/361), qG=floor(v/19)%19, qB=v%19), NOT bit-shifted RGB — bit-shift read zeros and produced the same abstract blob for every hash. Decoder rewritten spec-conformant; verified byte-identical (avgDiff 0.0) against `vendor/blurhash-decode.js` on 6 real library hashes + visual A/B with thumbs blocked (placeholders now resemble thumbnails). Malformed-length hashes now rejected. |
| 2026-12-16 | REN-8 (partial) | Debug framework landed: `core/debug.js` (opt-in master toggle via `?debug=1` URL param, Ctrl+Alt+D hotkey, or status-bar chip; sessionStorage persistence). Feature: thumbnails toggle — **Alt+T** (macOS/Windows-compatible; Ctrl+T is browser-reserved so not used) shows blurhash-only tiles (0 network requests) and restores them on toggle-back; disarming debug restores thumbnails automatically. HUD chips in the status bar; verified live (120↔0 loaded thumbs, network-verified). Future debug features (tier/payload/key diagnostics) hook into the same DebugState events. |
| 2026-12-16 | REN-1, REN-8 | Placeholder aspect fix: blurhash now decodes at the item's width/height ratio and cover-fits the tile (square 32×32 decodes squashed non-square images so placeholders didn't resemble thumbnails). Hotkeys fixed to match `ev.code` (physical key) — macOS Option+T produces '†' as ev.key, so ev.key matching never fired there. |
| 2026-12-17 | DET-8 (filed) | Commit audit finding: `ImageData.metadata_created` had been reported as added but one of the four required DTO edits had failed silently (declaration, `from_dict`, `from_db_record`, `to_dict`); the field was absent all session while tests stayed green because `/api/query` bypasses the DTO. Fixed and round-trip verified (DB → DTO → dict → DTO). Also found `GET /api/images/{image_id}` does not use the DTO at all — filed as DET-8. See `image-api.md` → "DTO four-place rule". |
| 2026-12-16 | FLT-5, QRY-1 | Sort revamp: merged First/Last added → **Date added**; added **Date created**, **Image ID (CivitAI)**, **Post (grouping)**, **Artist**. Backend fixes: real sort branches for all literals (date_created/random previously fell back to id sort), keyset cursors `<prefix>:<key>:<id>` matching each ORDER BY (cursor filter was ALWAYS id-based — broke non-id sorts' pagination), flat-mode cursor emission (group_variants=false never emitted next_cursor), keyset direction inversion fixed (desc pages advance to SMALLER values). Verified: 28-combo matrix (7 sorts × 2 orders × 2 modes), zero page overlap; monotonic ordering across pages. |
| 2026-12-17 | FLT-10 | Server-side CivitAI attribute filters (backend). Root cause of the original gallery's flaky filters: the normalized `generation_*`/`model_observations` tables existed but held **0 rows** (the old rescan read the sparse legacy `civitai` sidecar key; the real evidence is `civitai_data.normalized.generation`, ~99% coverage). Backfilled 49,011/49,941 images via `scripts/backfill_generation_metadata.py` (98% base model, 93% checkpoint, 82% lora, 89% prompt). New terms `base_model:`/`checkpoint:`/`lora:`/`prompt:` compile to SQL `IN (subquery)` (no Python ID sets); facet endpoint counts honour every other term but ignore the facet's own attribute. `missing:model/checkpoint/lora/prompt` repointed to the populated tables (were reading the empty one with mismatched type casing). New images indexed live inside the import transaction via `enrich_image_envelopes(db=, image_pk=)` with a SAVEPOINT so enrichment stays fail-open. 38 tests; live invariants verified: include+exclude==total, OR-within-type, AND-across-type. |
