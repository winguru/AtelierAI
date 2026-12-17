# Unified Gallery Framework — Architecture Plan

**Date:** 2026-12-03
**Status:** Approved for prototype development (2026-12-03)
**Scope:** Frontend gallery framework (`app/frontend/js/gallery/`), prototype page, provider/adapter layer, materialized index service, resource resolution tiers
**Prototype target:** `app/frontend/gallery-lab.html` (new lab page, zero changes to main gallery)
**Companion doc:** `UNIFIED_GALLERY_PARITY_CHECKLIST.md` — feature triage; the prototype's definition of done (hard gate)

---

## Table of Contents

1. [Vision & Guiding Principles](#1-vision--guiding-principles)
2. [What We Keep From Each Implementation](#2-what-we-keep-from-each-implementation)
3. [Layered Architecture](#3-layered-architecture)
4. [The GalleryItem Canonical Model](#4-the-galleryitem-canonical-model)
5. [Resource Tiers & Progressive Rendering](#5-resource-tiers--progressive-rendering)
6. [Collections & Providers (Adapter Layer)](#6-collections--providers-adapter-layer)
7. [Index Layer: Disk-Backed Truth + DB Speed](#7-index-layer-disk-backed-truth--db-speed)
8. [Filter System](#8-filter-system)
9. [Selection Model](#9-selection-model)
10. [Grouping](#10-grouping)
11. [Sidebar, Detail & Fullscreen Preview](#11-sidebar-detail--fullscreen-preview)
12. [Video Support](#12-video-support)
13. [State Persistence](#13-state-persistence)
14. [Prototype & Rollout Strategy](#14-prototype--rollout-strategy)
15. [Backend Changes Required (Staged)](#15-backend-changes-required-staged)
16. [File Tree](#16-file-tree)
17. [Testing & Validation](#17-testing--validation)
18. [Risks & Open Questions](#18-risks--open-questions)

---

## 1. Vision & Guiding Principles

A single, modular, **provider-agnostic** gallery framework used by every view that shows a collection of images/videos:

- internal curated library (DB-backed)
- CivitAI search results (live remote + materialized)
- future online repositories (TensorArt, DeviantArt, …)
- imported collections from disk

**Principles:**

1. **One item model.** Every collection, no matter the source, normalizes into the same `GalleryItem` shape (§4) with a **standard base property set** and a **rich per-collection attribute extension** (`attributes` namespace).
2. **Disk is durable truth; DB is speed.** All potentially relevant metadata lives in a disk-backed JSON sidecar/manifest layer (source of truth, portable, human-readable). A local SQLite (or in-memory) index materializes those facts for fast filtering/sorting. The index is a **derived cache, always rebuildable from disk** — never a source of truth.
3. **Progressive rendering is a first-class tier system.** placeholder → blurhash → thumbnail → progressive derivatives → original, with best-available-tier logic handled by one `ResourceResolver` (§5), not per-page ad-hoc code.
4. **Consistency and modularity over feature maximalism.** Consistent terminology, consistent event flow, consistent storage keys, one CSS token set. Every gallery variant is assembled from the same components.
5. **Fail-open enrichment.** Missing remote metadata (e.g. CivitAI tags) never blocks rendering; tiles degrade gracefully (aligned with AGENTS.md CivitAI integration notes).
6. **Key-stability.** Items are addressed by stable keys (`gallery_item_key` semantics), never DOM index, so selection, grouping, and fullscreen navigation survive reordering/refresh.
7. **One collection of resources, many views.** Filters, selection, grouping, and preview all operate on an abstract `CollectionHandle` (§6): a gallery is fully described by provider + query state + view configuration.

**Decisions locked at planning (user):**

- Native **ES Modules** (import/export per component, `<script type="module">`).
- **JS + JSDoc types** (no build step; editor-checked).
- Prototype is a **new lab page in the shared tree** (`gallery-lab.html`), zero changes to existing pages.
- External collections **materialize into a local index**, but providers may also declare **transient remote URLs** for progressive previews while on-disk ingestion completes. Remote URLs are never the preferred or authoritative resource — preview affordance only.
- V1 providers: internal library, CivitAI search lab, disk import. Future: DeviantArt, TensorArt, etc.

---

## 2. What We Keep From Each Implementation

| Capability | Source | Notes |
|---|---|---|
| Key-based selection (`Set<key>` + anchor) | main.js | strictly better than index-based; survives reorder/refresh |
| Filter signature guarding stale responses/prefetch | main.js | `activeServerFilterSignature` pattern |
| Next-page prefetch + AbortController | main.js | `_schedulePrefetch` |
| Variant-group model (`variants[]`, badge `i/N`) | main.js + backend | `VariantGroup` group types already exist in models.py |
| Multi-select group edit semantics | main.js | `getDetailSelectionGroup` / distinct-value merge |
| Tiered progressive loader (blurhash → verified thumb → verified original, generation counters) | search-lab.js `_setFullscreenImage` | cleanest loader in the repo; generalizes into `ResourceResolver` |
| Client-side hide-filters + auto-load-if-all-hidden | search-lab.js | keeps server facet counts truthful while filtering locally |
| URL query state + navigation-type gating | search-lab.js | `saveStateToUrl` / `_navigationType` |
| `retryImageLoad` permanent-vs-transient classification | search-lab.js | shared image loader |
| Perceptual-hash visual dedupe | search-lab.js "identical" filter | becomes the `identical` grouping mode |
| `POST /api/query` filter DSL + `GalleryQuery` service | backend | the query contract to standardize on |
| 256px WebP `/thumb` endpoint + `image_resources/` layout | backend | tiles use it; main gallery currently doesn't — a primary win |
| Blurhash decode | both (duplicated today) | ONE shared decoder module |
| `InfiniteScroll`, `GalleryToolbar`, `AtelierUi.createStackedFolderWorkspace`, `mountHoverChoiceControl` | shared modules | foundation components |

---

## 3. Layered Architecture

```text
┌───────────────────────────────────────────────────────────────┐
│  VIEW (per-page shell)                                        │
│  gallery-lab.html, later index.html / search-lab.html         │
│  page config: provider, panes, features, storagePrefix        │
├───────────────────────────────────────────────────────────────┤
│  COMPONENTS (app/frontend/js/gallery/components/)             │
│  Toolbar · FilterPanel · Grid · Tile · SelectionLayer ·       │
│  Sidebar · Fullscreen · GroupBar · StatusPills · Keymap       │
├───────────────────────────────────────────────────────────────┤
│  CORE (app/frontend/js/gallery/core/)  — DOM-free             │
│  CollectionHandle · QueryEngine · ItemStore ·                 │
│  ResourceResolver · SelectionModel · GroupingEngine ·         │
│  FilterState · Persistence · MediaLoader (retry/backoff)      │
├───────────────────────────────────────────────────────────────┤
│  ADAPTERS (app/frontend/js/gallery/providers/)                │
│  memory · local-library · civitai-search · disk-import        │
│  normalize(x) -> GalleryItem                                  │
├───────────────────────────────────────────────────────────────┤
│  BACKEND                                                       │
│  /api/query (internal) · /api/civitai-search (remote) ·       │
│  /api/gallery-collections/* (materialized index) ·            │
│  asset endpoints (/thumb, /original, /video_*)                │
└───────────────────────────────────────────────────────────────┘
```

**Dependency rule:** views → components → core → (adapters, shared). Components never import views; core never imports components; core is DOM-free and unit-testable.

**Communication:** core classes extend `EventTarget`. `QueryEngine` emits `items:updated`, `items:appended`, `page:loading`, `page:error`, `total:updated`, `facets:updated`. Components subscribe via `addEventListener` with `AbortSignal` cleanup.

**Auto-refresh (framework feature, decision 2026-12-03):** `QueryEngine` polls the provider's optional `stateSignature()` (e.g. `/api/images/state` for the internal library) and re-queries when the token changes. Toggleable per page; default off for remote pass-through browsing.

```mermaid
flowchart LR
  subgraph View
    HTML[gallery-lab.html]
  end
  subgraph Components
    TB[Toolbar] --> GR[Grid]
    FP[FilterPanel] --> GR
    GR --> TL[Tile]
    GR -.-> SB[Sidebar]
    GR -.-> FS[Fullscreen]
  end
  subgraph Core
    CH[CollectionHandle] --> QE[QueryEngine]
    QE --> IS[ItemStore]
    IS --> RR[ResourceResolver]
    SM[SelectionModel]
    GE[GroupingEngine]
    PS[Persistence]
  end
  subgraph Providers
    P1[local-library]
    P2[civitai-search]
    P3[disk-import]
  end
  P1 --> CH
  P2 --> CH
  P3 --> CH
```

---

## 4. The GalleryItem Canonical Model

Every adapter normalizes to this one shape (JSDoc):

```js
/**
 * @typedef {Object} GalleryItem
 * @property {string}  key            // stable, unique within collection:
 *                                     //   'hash:<sha>' | 'group:<id>' | 'civitai:<id>' | 'import:<uuid>'
 * @property {string}  collectionId   // owning collection
 * @property {string}  type           // 'image' | 'video'
 * @property {Object}  identity       // { fileHash, fileName, originalName, sourceSite,
 *                                     //   sourceUrl, civitaiImageId?, civitaiPostId?, uuid? }
 * @property {Object}  media          // { width, height, aspectRatio, mimetype, fileSize, duration? }
 *
 * // ——— rendering ———
 * @property {ResourceSet} resources  // tiered URLs (§5)
 * @property {string}  [blurhash]     // compact preview code
 * @property {Object}  [video]        // { posterUrl?, animatedThumbUrl?, duration?, hasAudio? }
 * @property {string}  status         // 'available'|'remote'|'archived'|'placeholder'|'deleted'|'corrupt'
 * @property {string}  [statusReason]
 *
 * @property {Object}  provenance     // { origin: 'library'|'civitai'|'import'|'disk',
 *                                     //   originDetail, importedAt?, capturedAt? }
 * @property {Object}  dates          // { created, modified, added, published? }
 * @property {Object}  nsfw           // { rating, safetyClass, userRating?, userSafetyClass? }
 * @property {Object}  tags           // { civitai: [], danbooru: [], prompt: [], user: [], negative: [] }
 *
 * // ——— standard base set ends here ———
 * @property {Object}  attributes     // RICH extension namespace; schema declared by provider
 * @property {Object}  [grouping]     // §10: { groupKey, groupId?, role, label, memberCount }
 */
```

**Standard base set** (every collection guarantees): `key, type, identity.fileHash/fileName/sourceSite/sourceUrl, media.width/height/mimetype, resources` (at least an original or transientRemote, plus blurhash-or-placeholder), `status, provenance.origin, dates.added, tags` (possibly empty), `attributes: {}`.

**Rich attributes** (`attributes`, provider-declared via `attributeSchema`):

- internal library: concepts/taxonomy refs, user collections, variant info, generation params (model/loras/sampler/seed), prompts, exif, CLIP availability, civitai enrichment
- civitai search: reactions/comments/collected counts, baseModel, publishedAt, artist profile, rating state
- future providers: whatever they expose, declared in that provider's schema

The grid, sidebar and filter panel render base fields consistently; the **sidebar renders `attributes` dynamically from the schema** (label, type, formatter) so every collection gets a rich detail pane without framework changes. Filters over attributes share a common descriptor format (§8) and are executed by the provider/index.

**One blurhash decoder** (fixing today's duplication):

```js
import { blurhashToDataURL } from './core/blurhash.js';
```

---

## 5. Resource Tiers & Progressive Rendering

A `ResourceSet` on every item:

```js
/**
 * @typedef {Object} ResourceSet
 * @property {string}  [placeholder]      // 1–4px data-URL or CSS gradient; always first paint
 * @property {string}  [blurhash]         // 32×32 decoded data-URL; second paint
 * @property {string}  [thumb]            // 256px local WebP (/api/images/{hash}/thumb) or CDN 450px tier
 * @property {string}  [preview]          // intermediate-quality render (e.g. 90% / mid-res) — optional
 * @property {string[]} originals         // one or more full-quality resources
 * @property {string}  [transientRemote]  // remote URL for progressive preview ONLY while on-disk
 *                                         // ingestion is incomplete; never authoritative (§6)
 */
```

**Loading policy (one place — `ResourceResolver`):**

1. Paint placeholder → blurhash immediately (target: first contentful paint < 100 ms per page of tiles).
2. Upgrade to `thumb` once network-verified (`MediaLoader` with permanent-vs-transient retry classification).
3. Upgrade to `preview` if present.
4. Upgrade to original only in fullscreen/detail, or when the original is small enough that two round-trips cost more than one full fetch.

**Tile rendering (`Tile` component):**

- `<button.tile data-key>` containing `[placeholder/blurhash canvas] → <img loading="lazy">` with `.fade-in/.loaded` transitions (existing CSS patterns).
- Tiles use the **256px local thumb** — a primary fix, since the main gallery currently loads full-size media in tiles.
- Video tiles: poster (local `video_poster` or transient remote poster) + hidden `<video preload="none">`; hover-to-play; animated thumbnail via `IntersectionObserver` with server-fetch concurrency control (existing patterns generalized).
- Permanent 4xx failures → grayscale error state + `.tile-image-error` (search-lab pattern).

**Fullscreen progression (generalizing search-lab's `_setFullscreenImage`):**

- generation counters prevent cross-navigation races
- rank gating: placeholder → thumb → preview → original, each upgrade **network-verified before swap**
- info line shows current tier + dimensions
- page-boundary navigation auto-loads the next page (unified into `QueryEngine`)

---

## 6. Collections & Providers (Adapter Layer)

A **provider** adapts a source into the framework. A **collection** is an instance of a provider's data at a query state. Providers declare capabilities:

```js
/**
 * @typedef {Object} GalleryProvider
 * @property {string}  id               // 'local-library' | 'civitai-search' | 'disk-import' | ...
 * @property {string}  label            // human label
 * @property {AttributeSchema} attributeSchema  // rich-attribute declarations (§4)
 * @property {string[]} capabilities    // 'server-filter' | 'server-sort' | 'facet-counts'
 *                                       // | 'grouping:variants' | 'grouping:perceptual'
 *                                       // | 'transient-remote' | 'bulk-actions'
 *                                       // | 'nsfw-strategy:server-hidden' | 'nsfw-strategy:client-hide'
 * @property {Object}  endpoints        // adapter config (base URLs, methods, auth)
 * @property {(ctx: ProviderContext) => ProviderImplementation} create
 */
```

Provider implementation contract (all async, fail-open):

```js
/**
 * @typedef {Object} ProviderImplementation
 * @property {async (q: QueryState) => QueryPage}     query      // page of GalleryItems + nextCursor/hasMore
 * @property {async () => Facets}                      facets     // counts for filter UI
 * @property {async (key: string) => GalleryItem}      get        // lazy detail fetch (blob fields)
 * @property {async (keys: string[], patch: Object) => Result} bulkEdit  // optional
 * @property {Object}                                  actions    // provider-specific: import, preserve,
 *                                                                // rate, block-artist, repair, rescan…
 * @property {async (item: GalleryItem) => void}       preload    // optional: warm resources (preserve-on-view;
 *                                                                // decision 2026-12-03: search-lab's bridge
 *                                                                // capture becomes one implementation of this)
 * @property {async () => string}                      stateSignature // optional: cheap poll token; QueryEngine
 *                                                                // auto-refreshes when it changes
 */
```

**V1 providers:**

| Provider | Source | Notes |
|---|---|---|
| `localLibraryProvider` | `POST /api/query` | canonical contract: unified filter DSL, cursor pagination, variant grouping, select-all via keys, thumbnail endpoints; NSFW as server-side hidden constraint |
| `civitaiSearchProvider` | `/api/civitai-search`, `/rated`, `/gallery` | three modes as three collection configs of one provider; ratings enrichment; `transient-remote` capability for CDN previews; bulk actions: import/rate/block |
| `diskImportProvider` | folder scan (backend) | scans a directory, materializes an index, normalizes items with on-disk resources; exercises the full manifest/index pipeline |

**Transient remote contract** (per user decision): providers may attach `transientRemote` URLs while on-disk ingestion is in flight. `ResourceResolver` uses them as an early thumb/original tier with a "remote preview" badge, but they are never persisted as preferred, and durability-sensitive features (bulk import, hash-based grouping) treat them as non-authoritative. When ingestion completes, the manifest is updated and the resolver re-resolves to on-disk resources.

---

## 7. Index Layer: Disk-Backed Truth + DB Speed

Guiding constraint (user): **prefer a disk-backed resource library with JSON sidecars for all potentially relevant data, but strongly prefer a disk- or memory-backed database for speed when filtering/sorting/accessing metadata.**

### 7.1 Manifest + sidecars on disk (source of truth)

```text
app/data/gallery_collections/<collectionId>/
  manifest.json          // collection identity: provider id, name, creation time, query snapshot,
                         // counts, index status, schema version — authoritative
  items/<shard>.json     // 500-item JSON shards: full normalized GalleryItem payloads
  sidecars/<key>.json    // per-item deep metadata beyond list view (exif, prompts, generation params);
                         // fetched lazily by provider get(key)
  index.sqlite           // derived materialized index — REBUILDABLE from shards + provider re-query
  index.sqlite-wal/-shm
```

- `manifest.json` is authoritative for collection identity, counts, provider snapshot, index status, schema version.
- Item shards hold full normalized items; per-item sidecars hold deep detail.
- The index DB stays in sync with the shards via the index service — validated on open (size/mtime/checksum heuristics), rebuilt when stale.
- JSON is portable, human-readable, durable truth; SQLite is speed. The index can be deleted at any time and rebuilt.

### 7.2 Index service (backend, new module)

`app/backend/services/collection_index_service.py` + router `app/backend/routers/gallery_collections.py`:

| Endpoint | Purpose |
|---|---|
| `POST /api/gallery-collections` | create/materialize a collection (provider + snapshot query + name): runs provider query, normalizes items, writes manifest+shards, builds index, returns collectionId |
| `GET /api/gallery-collections` | list collections |
| `GET /api/gallery-collections/{id}` | manifest |
| `POST /api/gallery-collections/{id}/query` | filter/sort/page against the materialized SQLite index (request shape aligned with `GalleryQueryRequest`) → items page + cursor |
| `POST /api/gallery-collections/{id}/refresh` | re-run provider query, refresh manifest/shards/index |
| `POST /api/gallery-collections/{id}/batches` | bulk actions targeting materialized keys |

### 7.3 Internal library: the DB is already the index

For the internal curated library, the primary `image_db.sqlite` **is** the materialized index (disk-backed, WAL, fast). JSON sidecars next to media files remain deep-truth for per-item metadata (as today). The framework maps:

- provider `query` → `GalleryQuery.execute()` (existing service — no new index DB needed)
- items → normalized `GalleryItem` from the existing display-item pipeline
- deep detail → `GET /api/images/{id}` (already returns blob fields)
- resources → `/thumb`, `/original`, `/video_*` endpoints

### 7.4 Lazy materialization + transient-remote overlay

- Live browsing (e.g. CivitAI search) can render pass-through pages (provider query hits → items with transientRemote resources) before a collection is materialized.
- A materialize action (user-triggered, or auto-threshold) snapshots query results into manifest+shards+index.
- Once materialized, filtering/sorting run against the local index (fast, offline-capable), and remote URLs are demoted to preview tier.
- Ingestion continues in background: as original media lands on disk (`image_library/`, `image_resources/civitai_search_media/`), resources update (on-disk preferred) and the resolver re-resolves.

**One normalization seam (prerequisite):** the display-item builders currently live half in `main.py` (~2k lines) and are injected into `gallery_query.py` as callables to avoid circular imports. This plan extracts them into a dedicated service module (§15, Phase 0) so every gallery path (legacy `/images/`, `/api/query`, civitai adapter, future providers) normalizes through one seam — and becomes unit-testable.

---

## 8. Filter System

```mermaid
flowchart TD
  A[FilterPanel emits FilterState] --> B{Provider capability: server-filter?}
  B -- yes --> C[local-library: FilterState → GalleryFilter DSL → POST /api/query]
  B -- no --> D[civitai: map to Meilisearch params / materialized index terms]
  B -- no --> E[disk-import: index-backed terms]
  C --> G[QueryEngine issues query]
  D --> G
  E --> G
  G --> H["items:appended → Grid"]
  F[facets:updated] --> A
```

- **Unified `FilterState`** (frontend canonical): search text; tags include/exclude/absent (tri-state); collections; artists; software; source sites; mimetypes; NSFW rating/safety; statuses; missing-data terms; sort; order; client-side hide-filters (seen/saved/rated/identical); grouping mode. Serializable to URL params and to the existing backend DSL.
- **Capability-gated mapping:** FilterState maps to server queries when the provider supports it, or to index queries / client-side hides otherwise. The panel renders only the controls the provider supports.
- **NSFW semantics** (resolving today's conflict): declared per provider via `nsfw-strategy:server-hidden | client-hide`. Internal library → server-side hidden constraint (main-gallery model). CivitAI/remote → client-side hide with truthful facet counts (search-lab model). One shared NSFW control reads the provider's strategy.
- **Sort orders** (superset, capability-gated): added/created/modified/size/civitai_image_id/random/relevance plus provider-attribute sorts declared in `attributeSchema` (e.g. reactions for CivitAI).
- **Auto-load-if-all-hidden** (search-lab pattern): when client-side hide-filters leave zero visible tiles, `QueryEngine` auto-loads next pages until at least one tile is visible or exhaustion (token-guarded). Facets reflect unfiltered counts.
- **Filter signature** (main.js pattern): every FilterState serializes to a canonical signature guarding prefetch reuse, stale in-flight responses, and select-all-keys.

---

## 9. Selection Model

- Key-based `Set<string>` + active key + anchor key (main.js model), **persisted across reloads for all providers** (decision 2026-12-03) under `atelier.gallery.<page>.selection`; stale keys are pruned when not present in loaded pages.
- Interaction: plain click = single; ctrl/cmd = toggle; shift = range over **current visual order** (visible tiles, not data order).
- Marquee/drag-select: post-V1 (API reserved: `SelectionModel.selectRangeInRect(rect)`).
- Select-all-matching (server mode) via provider `getKeys(filterState)`; select-all-visible (client mode).
- Bulk actions are **provider actions** (§6): import, rate, block-artist, repair, rescan, delete, add/remove collection — registered per provider, rendered consistently by an `ActionBar`.
- Selection counter, clear action, keyboard modifier hints.

---

## 10. Grouping

Grouping is a view mode over items, driven by `GroupingEngine`, capability-gated, part of FilterState (URL-serializable):

| Mode | Semantics | V1? | Source of data |
|---|---|---|---|
| `none` | flat | ✔ | — |
| `variants` | variant-group collapse (backend `group_variants=true`) | ✔ | `VariantGroup` rows + `gallery_item_key` |
| `identical` | perceptually-identical clustering | ✔ | perceptual-hash sets (CivitAI blurhash dupes; local phash/dhash) — search-lab dedupe generalized |
| `post` | same CivitAI post (multi-resource posts) | ✔ | `civitai_post_id` (existing `civitai_multi_resource` group type) |
| `similar-base` | shared base image (img2img / seed family) | post-V1 | `VariantGroup` types `img2img`, `seed_family` (exist in model, not surfaced) |
| `manual` | user-created groups | post-V1 | `VariantGroup` type `manual` |

The engine emits groups as "cover item + member list + counts" (the `grouping` field, §4). Tiles show an `i/N` badge; variant stepping via arrow keys is preserved; the grid can render collapsed groups (cover tile + label) expandable on demand.

**Constraint:** `identical` and `similar-base` need perceptual/variant data materialized in the index for speed. V1 ships `variants`, `identical`, `post`; `similar-base` lands once perceptual data is indexed (perceptual-lab similarity endpoints are the natural backend).

**Consistency rule:** one grouping mode at a time; grouping mode is part of FilterState so it survives share/refresh.

### 10.1 "Find similar" — dynamic, criteria-driven groupings (earmarked, not V1)

Today every grouping is computed ahead of time on a fixed criterion (variants,
identical, post). The next step is grouping that is **derived on demand from a
chosen item**, so the user decides what "similar" means:

- **Similarity criteria**, composable: same post (exists), visually identical
  (exists), **visually similar** (TBD), same artist, same model / checkpoint,
  shared tags, shared concept (enhanced tagging, CLIP properties).
- **Behaviour**: pick an item → "find similar" → the grid shows a result set
  ranked by the chosen criteria. This is a *view over the collection*, not a
  stored group, so it stays consistent with "one collection of resources,
  many views" (§3).
- **Path to user-defined groups**: a result set the user wants to keep can be
  promoted to a `manual` group. That gives arbitrary groupings without a
  separate grouping system.
- **Available signals**: sidecars already store `phash`, `dhash`, `whash`;
  `images.best_phash_distance` and `video_poster_hash` exist. The perceptual
  lab's similarity endpoints are the natural backend for "visually similar".
  Blurhash is **not** a useful similarity signal (coarse colour average).
- **Note for a later decision**: whether "visually similar" needs a richer
  embedding (e.g. CLIP) beyond perceptual hashes is an open question, and is
  the main piece of design work before this is built.

---

## 11. Sidebar, Detail & Fullscreen Preview

- **Sidebar** = single-item detail **or** multi-selection summary (distinct-value merge semantics from main.js `getDistinctGroupValues`); tabs generated from base fields + `attributeSchema` (per-provider rich tabs: e.g. CivitAI tags/stats, library generation/collections).
- **Edit semantics:** provider-declared editable fields (base + attributes); bulk edit applies to all selected (existing `saveImageMetadataForGroup` semantics).
- **Fullscreen:** tiered progressive loading (§5); variant stepping; effective-tags panel; counter `i / N ✓[rating]`; page-boundary auto-advance; one shared `Keymap` module (arrows, Home/End, Space, `f`, `z/x/c`, `b`, `v`, …).
- **Opt-in debug panel** (decision 2026-12-03): current resource tier, item payload JSON, key/index diagnostics — off by default, enabled per page config; generalizes main.js's fullscreen debug overlay.

---

## 12. Video Support

- Video tiles: poster + hidden `<video preload="none">`; hover-to-play; animated thumbs via observer with server-fetch concurrency control.
- Local ffmpeg poster/animated-thumbnail endpoints; transcoding fallback (Electron `/video_mp4`) — existing patterns unified in one `Tile` renderer.
- Remote video hits: CDN transcode URL + first-frame seek trick (search-lab pattern) while on-disk ingestion completes.
- Transcoding details: `app/docs/memories/video-transcoding.md`.

---

## 13. State Persistence

| Store | Keys | Contents |
|---|---|---|
| URL query | `mode, q, tags, inc, exc, hid, miss, sort, order, group, cursor` | full FilterState via `history.replaceState`; navigation-type gating (don't auto-run search on reload) |
| localStorage | `atelier.gallery.<page>.*` | thumb size, infinite scroll, default sort, theme, pane layout |
| sessionStorage | `atelier.gallery.<page>.scrollY` | grid scroll restoration (fixes search-lab's dead `restoreScrollPosition`) |
| cookies | `atelier_theme_mode`, `atelier_nsfw_visibility` | existing shared cookies |

---

## 14. Prototype & Rollout Strategy

**Build order (each step verifiable in the running app):**

1. ✅ **DONE 2026-12-10** — Core + memory provider + `gallery-lab.html` (verified: 300-tile memory fixture, filters, grouping, pagination).
2. ✅ **DONE 2026-12-10** — `localLibraryProvider` against `POST /api/query` (verified: 120-tile pages, cursor pagination 120→360 on scroll, NSFW server-side filtering, blurhash placeholders painted, tiered fullscreen, video tiles, URL state persistence + restore).
3. **`diskImportProvider`** + backend collection module — folder scan → manifest/shards/index → gallery.
4. **`civitaiSearchProvider`** — search/rated/gallery modes, transient-remote previews, rating/import actions.
5. **Feature-parity hard gate** (decision 2026-12-03): every MUST item in `UNIFIED_GALLERY_PARITY_CHECKLIST.md` is verified and marked ✅ — integration planning starts only when the gate is green.
6. **A/B comparison** in the running app (`./start.sh`, port 8000): `/frontend/gallery-lab.html`.
7. **Integration branch** once proven: migrate `index.html` first (hardest problems: variant groups, server filters, detail editing), then `search-lab.html`, then other labs.

**Rollout rules:**

- Prototype develops on `main` — new files only, zero risk to existing pages.
- Backend Phases 0–3 (§15) land incrementally; Phase 0 is a pure refactor with snapshot tests.
- Phase 4 (page migration) gets its own follow-up plan per page.

---

## 15. Backend Changes Required (Staged)

| Phase | Change | Files | Risk |
|---|---|---|---|
| 0 (prereq refactor) | ✅ **DONE 2026-12-04** — Extract display-item builders from `main.py` into `services/display_item_builder.py` (+ shared leaf helpers in `utils/media_meta.py`); `gallery_query.py` imports them directly | `main.py` (−~890 lines), new services, `gallery_query.py` | Completed — parity guarded by `tests/test_display_item_builder_snapshots.py` (8 golden snapshots) |
| 1 (foundation) | Additive `resources` object (ResourceSet) on `/api/query` + `/api/images/` items | `main.py`, `gallery_query.py`, `query_model.py` | Low |
| 2 (disk import) | Folder-scan collection endpoint: scan → manifest+shards → index → query | new `collection_index_service.py` + `routers/gallery_collections.py` | Low (new code only) |
| 3 (civitai materialization) | Civitai query → materialized collection with refresh; transient-remote fields | `routers/civitai/search.py`, index service | Medium |
| 4 (integration) | Migrate `index.html`, then `search-lab.html`, then other labs to the framework | frontend | High — separate plans per page |
| deferred (data, not gallery) | Generate blurhashes for assets that lack one (local/ComfyUI imports, other sources). **Not urgent** (2026-12-17): the gallery already falls back to a video poster, else a neutral base, so nothing is invisible. When hashes are generated the gallery picks them up automatically via the existing `blurhash` field — no gallery change needed. Note: CivitAI's constant video hash (`U00000fQfQ…`) is a placeholder, not a blurhash; `local-library.js::isRealBlurhash` already rejects it. | `image_processor.py` (blurhash encode), `video_poster_hash.py` | Low |

Phase 0 must land before framework work begins. Phases 1–3 are additive (new endpoints, additive response fields) and safe to develop alongside the prototype on `main`.

---

## 16. File Tree

```text
app/frontend/
  gallery-lab.html                  # prototype page (new)
  css/gallery.css                   # one tile/grid/token stylesheet (new)
  js/gallery/                       # NEW — the framework (ES modules)
    index.js                        # createGallery(config) → GalleryView
    core/                           # DOM-free
      events.js                     # event names + GalleryEventBus helpers
      collection-handle.js          # CollectionHandle (provider + state)
      query-engine.js               # pagination/cursor, prefetch, signature guard, auto-load
      item-store.js                 # key → item map, append/replace, prune
      resource-resolver.js          # tier resolution + transient-remote demotion
      selection-model.js            # key set + anchor + range
      grouping-engine.js            # grouping modes
      filter-state.js               # canonical state, serialization, signature
      persistence.js                # URL/localStorage/sessionStorage/cookies
      media-loader.js               # verified loads, retry classification
      blurhash.js                   # THE one decoder
    components/                     # DOM
      grid.js  tile.js  toolbar.js  filter-panel.js  sidebar.js
      fullscreen.js  group-bar.js  status-pills.js  keymap.js
    providers/
      memory.js                     # fake provider (test fixture + spec)
      local-library.js
      civitai-search.js
      disk-import.js

app/backend/
  services/collection_index_service.py   # manifest/shards/index lifecycle (new)
  services/display_item_builder.py       # extracted from main.py (Phase 0)
  routers/gallery_collections.py         # /api/gallery-collections/* (new)

app/tests/
  test_collection_index_service.py       # manifest/shards/index lifecycle, query, refresh, rebuild
  test_display_item_builder.py           # Phase 0 snapshot equivalence
```

---

## 17. Testing & Validation

| Layer | Focus |
|---|---|
| core (DOM-free) | `QueryEngine` pagination/cursor logic, `FilterState` serialization round-trips, `SelectionModel` range logic, `GroupingEngine` modes, `ResourceResolver` tier fallback — exercised against `MemoryProvider` in the browser |
| components | Tile progressive render order, error states, sidebar multi-selection merge |
| providers | Normalization snapshots (real API responses → GalleryItem), transient-remote demotion after ingest, index materialization + rebuild |
| backend (pytest) | `collection_index_service`: manifest/shards/index creation, query correctness, refresh, rebuild-from-shards; `display_item_builder` snapshot equivalence (Phase 0) |

**Validation gates:** `./start.sh` (port 8000, auto-reload) + manual pass on `/frontend/gallery-lab.html`; `ruff check` on all new backend files; targeted pytest runs. Run commands follow AGENTS.md (cwd `app/`, `PYTHONPATH=app/src:app/backend`).

**Performance budgets (enforced by test):**

- First tile paint (placeholder/blurhash): < 100 ms
- Thumb swap-in: < 400 ms local
- Index query p95: < 50 ms for 100k items (SQLite)
- Requests per page ≤ limit + 1 (facets)

---

## 18. Risks & Open Questions

**Risks:**

1. **Display-item builder extraction** is the riskiest backend refactor (~2k lines, circular-import constraint, legacy `/images/` path depends on it). Mitigation: Phase 0 as a pure refactor with byte-identical snapshot tests.
2. **Perceptual grouping at scale** requires indexed perceptual hashes (new columns or sidecar-derived index). Deferred post-V1; perceptual-lab endpoints are the backend.
3. **Manifest/shard/index sync drift.** Mitigation: index is rebuildable from truth and validated on open with checksums.
4. **ES-module cache busting** (no single `?v=` on one big file). Mitigation: import map with versioned paths or `Cache-Control` headers at integration time.
5. **Scope creep across three providers in V1.** Mitigation: memory provider proves the contract first; each provider is independently shippable.

**Open questions:**

1. Should materialized collections be importable into the main library as a unit (batch import)? Likely yes — ties into existing `POST /api/import_civitai/batch`.
2. Virtualization/windowing from day one? Deferred — current 165px tiles handle ~10k tiles acceptably; the tile renderer will be designed so a virtualizer can slot in later.
3. Concepts/taxonomy tree iframe linkage (tag tree postMessage contract) — post-V1; the framework emits selection events other pages can consume.
4. Where do NSFW facet counts come from for disk-import collections (no server facets)? Possibly computed at materialization time.

---

> Plan ends. Next steps: review this architecture; then Phase 0 (extract display-item builders) + Phase 1 (core + memory provider + `gallery-lab.html`) can begin. Integration of existing pages is deliberately out of scope until the prototype proves out.
