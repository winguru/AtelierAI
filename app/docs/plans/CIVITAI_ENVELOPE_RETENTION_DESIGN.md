# CivitAI Envelope Retention — Sidecar Evidence Schema & Upsert Design

**Date:** 2026-12-16
**Status:** M1 COMPLETE (2026-12-16) — prototype + M1 integration shipped: enrichment-path hooks, live fetch adapter, backfill endpoint + task. M2 (metadata_created) shipped during prototype. M3 (reader switch) and M4 (verify job + tombstone tie-in) remain.
**Scope:** JSON sidecar schema extension, envelope upsert service, normalized derivation, DB column promotion
**Parent plan:** `UNIFIED_GALLERY_FRAMEWORK_PLAN.md` (§7 disk-truth principle; Phase 3 enrichment backbone)
**Related:** `app/docs/memories/image-api.md`, `app/docs/memories/civitai-cache.md`, `app/docs/api/CIVITAI_API_REFERENCE.md`
**M1 artifacts:** `backend/services/civitai_envelope_wiring.py` (live adapter + enrich_image_envelopes hook), hooks in `image_collection.py` (_enrich_from_civitai_if_needed) + `main.py` (_ensure_civitai_metadata_for_existing_image), `backend/routers/civitai_envelope_backfill.py` (POST /api/civitai/backfill/envelopes), `tests/test_civetiai_envelope_wiring.py` (7 tests)

---

## Table of Contents

1. [Problem Statement](#1-problem-statement)
2. [Goals & Non-Goals](#2-goals--non-goals)
3. [Current State (verified)](#3-current-state-verified)
4. [Design: The civitai_data Sidecar Section](#4-design-the-civitai_data-sidecar-section)
5. [Envelope Upsert Algorithm](#5-envelope-upsert-algorithm)
6. [Normalized Derivation](#6-normalized-derivation)
7. [DB Column Promotion](#7-db-column-promotion)
8. [Compatibility & Migration](#8-compatibility--migration)
9. [Prototype Plan](#9-prototype-plan)
10. [Alternatives Considered](#10-alternatives-considered)
11. [Risks & Open Questions](#11-risks--open-questions)

---

## 1. Problem Statement

The original vision — JSON sidecars holding *all* useful information about an image (hosting-service metadata, image data, application-computed data) — eroded under query-performance pressure. Data that lived only in JSON required per-file reads for every query, so frequently-queried fields were promoted to DB columns, and **the rest was discarded** at write time. Two concrete losses resulted:

1. **The 2026-12-16 date audit**: `date_created`/`date_modified` DB columns are populated from filesystem `st_ctime`/`st_mtime` (import time), while CivitAI's `image.get` response — which carries the true `createdAt` — was never retained in queryable form (coverage: 354/50,052 rows have `json_metadata.civitai.created_at` via a legacy path).
2. **Redaction/tombstone evidence is transient**: when a user, collection, or image disappears from CivitAI, we discover it once (HTTP 404), tombstone the row, and lose whatever the last-good API response contained. Re-derivation is impossible because the raw evidence was never kept.

We need a reliable, backwards-compatible, extensible way to retain as much *evidence* as practical — without mirroring the site — and an efficient upsert path that feeds both the sidecar and the DB.

## 2. Goals & Non-Goals

**Goals**

1. **Evidence retention**: keep the raw API responses for every CivitAI object we touch (image, post, tags, artist, collection), content-addressed and timestamped.
2. **Change detection**: know *when* something actually changed (hash-diff), not just when we looked.
3. **Re-derivability**: extraction needs change → re-run derivation over retained raw data, no network required.
4. **Durability against disappearance**: deleted/redacted upstream objects remain fully described locally (last-good envelope + tombstone envelope).
5. **Backwards compatibility**: old readers ignore new keys; existing sidecar fields untouched; existing import/enrichment paths keep working.
6. **Extensibility**: adding a new endpoint or a new normalized field must not require a schema migration of existing sidecars.
7. **Efficient upsert**: no write when nothing changed; single-flight per (object, endpoint); rate-limit aware.

**Non-Goals**

- Mirroring CivitAI wholesale (triggered fetches on touch/verify only, never crawling).
- Storing search-page results (Meilisearch hits) as envelopes — those are query views, not object evidence; search-lab staging already handles them (`CivitaiSearchImage`).
- Replacing the `civitai_api_cache` DB table (it stays the *hot cache*; see §3).
- Video/image bytes (handled by the existing library + preserved-media paths).

## 3. Current State (verified)

Three retention mechanisms exist today, each partial:

| Mechanism | Location | Semantics | Gap |
|---|---|---|---|
| `CivitaiApiCacheEntry` (DB) | `civitai_api_cache` table | **Append-on-change**: new row only when `response_hash` (SHA-256 over sorted-keys JSON) differs; `is_latest` flag; `prev_id` history chain; 404s tombstoned into cache. Well-designed. | DB-only → violates "DB is rebuildable cache"; cache eviction = evidence loss; no sidecar visibility. |
| Sidecar `civitai` section | `<hash>.json` → `json_metadata.civitai` (merged at import via `image_collection.py:2352`, written via `additional_data={"civitai": ...}` at `:2415`) | Holds the *currently extracted* normalized fields (tags, prompt, models, artist…), i.e. a lossy derivative. | No raw evidence, no history, no fetch timestamps — cannot re-derive. |
| `image_resources/civitai_api_responses/<endpoint>/…` | File archive | Raw responses dumped by dev/debug tooling. | Not integrated, not content-addressed, not read by any pipeline. |

Key code facts this design builds on:

- **Sidecar writer preservation**: `_write_json_sidecar` (`image_processor.py:1457`) merges any existing-JSON key not in its overwrite set into the new sidecar (`json_only_fields` at `:1524`). **Any new top-level key we add survives rewrites automatically** — this is the backwards-compatibility mechanism, verified.
- **Merge semantics**: `ImageData.__add__` (right operand wins, dict-merge for `civitai_data`) — nested structures survive merges.
- **Promoted columns**: `compute_promoted_columns` (`metadata_extraction.py:95`) is the established extraction-from-payload pattern (`generation_software`, `civitai_nsfw_level`, a1111 flags…).
- **Cache service**: `civitai_cache_service.record_response()` already implements hash-diff append + request-key canonicalization + endpoint exclusions; `CivitaiAPI._record_to_db_cache` calls it on every fetch.

## 4. Design: The civitai_data Sidecar Section

The sidecar's existing top-level `civitai` key (inside `json_metadata`) stays untouched for legacy compatibility. We add a **new top-level sidecar section** (sibling of `civitai`, not nested inside it — keeps the legacy section lossless and the new section self-contained):

```json
{
  "file_hash": "…", "file_size": …, "width": …, "height": …,
  "exif_data": { … },

  "civitai": { …existing lossy derivative, untouched… },

  "civitai_data": {
    "schema_version": 1,
    "provenance": {
      "domain": "civitai.red",
      "image_id": 117165031,
      "uuid": "95f49958-6194-495d-a49c-6344453df726",
      "post_id": 25815673
    },
    "normalized": {
      "image": { "created_at": "2026-01-11T23:49:44.272Z", "nsfw_level": 16, "mime_type": "image/jpeg", "width": 1536, "height": 1536, "stats": { … } },
      "post":  { "post_id": 25815673, "published_at": "…", "title": null, "availability": "Public" },
      "tags":  [ { "id": 1465, "name": "…", "score": 9, "type": "UserGenerated" } ],
      "generation": { "base_model": "Illustrious", "prompt": "…", "negative_prompt": "…", "sampler": "…", "seed": …, "resources": [ … ] },
      "artist": { "user_id": 3319660, "username": "Buzzington", "profile_image": "…" },
      "derived_at": "2026-12-16T…",
      "derivation_version": 1
    },
    "envelopes": {
      "image.get": [
        {
          "fetched_at": "2026-12-16T10:00:00Z",
          "envelope_id": "sha256:ab12cd…",
          "status": "ok",
          "request": { "url": "https://civitai.red/api/trpc/image.get", "payload": { "json": { "id": 117165031, "authed": true } } },
          "response": { "result": { "data": { "json": { … raw tRPC payload … } } } }
        }
      ],
      "image.getGenerationData": [ … ],
      "tag.getVotableTags": [ … ],
      "post.get": [ … ]
    },
    "last_verified": { "image.get": "2026-12-16T10:00:00Z", "tag.getVotableTags": "2026-12-16T10:00:01Z" }
  }
}
```

### Section rules

1. **Raw vs normalized separation** (the core idea): `envelopes` are immutable, append-only evidence; `normalized` is the re-derivable view the app reads. Extraction needs change → re-run derivation over `envelopes` → rewrite `normalized` (+ promoted columns) with zero network calls.
2. **Envelope content-addressing**: `envelope_id = "sha256:" + sha256(json.dumps(response, sort_keys=True, separators=(",", ":")))` — identical to the DB cache's `response_hash` computation, so the two stores can cross-reference and share change-detection logic.
3. **History cap**: at most `envelope_history_cap` (default 3) entries per endpoint, newest first; oldest dropped. Rationale: change *history* beyond "recent drift" belongs in the DB cache's `prev_id` chain (which is unbounded); the sidecar needs enough to detect multi-step changes and to survive a DB loss.
4. **Tombstones as data**: a 404/410 fetch is recorded as `{"status": "gone", "http_status": 404, "response": null, …}`. The *previous* last-good envelope remains in the list — that pair (last-good + gone) is exactly the "preserve what we curated even after upstream deletion" guarantee, made inspectable.
5. **Universal vs hosting-specific**: the schema is CivitAI-shaped but structurally provider-generic. A future provider gets its own top-level section (`deviantart_data`, etc.) with the same `provenance`/`normalized`/`envelopes` triad; the gallery framework's `GalleryItem.attributes` derivation (plan §4) reads any provider's `normalized`.
6. **`last_verified` map**: endpoint → timestamp of last successful fetch-or-verify (bumped on no-change fetches too). This is the staleness ledger that drives §5's freshness gate without writing envelope copies.
7. **Size budget**: ~5–15KB per image with the four core endpoints at cap 3 (dominated by generation data and tag lists). At 50k images: ~0.3–0.75GB. Acceptable for a curated library; the cap is the control knob.
8. **Do not store in `normalized`**: anything derivable from the file itself (hash, dimensions from decode) — the sidecar's file-derivable core fields remain authoritative for those.

### Why the section lives at sidecar top level (not inside `json_metadata.civitai`)

- `json_metadata` is written into the DB as a column — inflating it with raw evidence bloats every row and every query that touches it.
- The legacy `civitai` derivative continues to serve old readers unchanged.
- Top-level keys survive `_write_json_sidecar` rewrites via `json_only_fields` preservation (verified §3).

## 5. Envelope Upsert Algorithm

One service owns the flow: `app/backend/services/civitai_envelope_service.py`.

```mermaid
flowchart TD
    A[Trigger: import / preserve / detail-view / scheduled verify] --> B{Sidecar has envelope for<br/>endpoint & fresh enough?}
    B -- fresh --> C[Bump last_verified only<br/>no envelope write]
    B -- stale / missing --> D[Fetch via CivitaiAPI<br/>single-flight per image_id+endpoint]
    D --> E[Compute envelope_id<br/>sha256 canonical response]
    E --> F{Matches newest envelope<br/>or DB-cache latest hash?}
    F -- same --> C
    F -- changed or gone --> G[Append envelope to sidecar list<br/>cap at N, newest first]
    G --> H[Re-derive normalized<br/>from newest envelopes]
    H --> I[Write sidecar section +<br/>update promoted DB columns]
    I --> J[If status=gone: set civitai_deleted_at<br/>tombstone view]
    D -- 404/410 --> K[Record gone envelope<br/>keep prior last-good]
    K --> J
```

### Steps in detail

1. **Freshness gate** — `now - last_verified[endpoint] < refresh_after` (default 30 days for verify triggers; bypassed by import). Fresh → bump timestamp only, single small write (or batched, §5.4).
2. **Single-flight fetch** — per `(image_id, endpoint)` in-process lock (the `civitai_search_media` bridge-lane pattern, generalized). Prevents concurrent scans double-fetching.
3. **Hash compare, then write** — compute `envelope_id`; if it equals the newest sidecar envelope OR the DB cache's `is_latest` row hash, nothing changed: bump `last_verified`, **no envelope append** (this is the "verify 50k images where nothing changed writes ~nothing" property).
4. **Batched write-back** — derivation + sidecar writes run through `BackgroundTaskManager` with pacing; per-batch file writes are atomic (write-temp + rename, same as existing sidecar writes).
5. **DB cache coupling** — every fetch already flows through `CivitaiAPI._record_to_db_cache` → the DB cache row and the sidecar envelope share the same hash. The DB remains the hot query path; the sidecar is the durable copy. On DB loss, sidecar envelopes rebuild the cache (backfill job, §8).

### Triggers (deliberately touch-based, not crawling)

| Trigger | Endpoints fetched | Notes |
|---|---|---|
| Import/preserve (`import_civitai`, preserve flows) | image.get, image.getGenerationData, tag.getVotableTags, post.get | Full evidence set at first touch |
| Detail view (gallery `preload` hook, plan §6) | image.get (verify) | Hash-compare; cheap |
| Scheduled verification job | all present endpoints | Staggered by `last_verified` age; rate-limited |
| Re-derivation (needs change) | **none** | Reads sidecars only |

## 6. Normalized Derivation

`derive_normalized(envelopes) -> normalized` — a **pure function** (no I/O), versioned (`derivation_version`):

- Sources, in priority order: `image.get` → identity/dimensions/nsfw/stats/artist; `image.getGenerationData` → generation params + resources; `tag.getVotableTags` → tags; `post.get` → post/published info.
- Defensive parsing throughout (`None` checks before nested `.get` — AGENTS.md rule): missing endpoints degrade gracefully, never raise.
- **Fail-open**: derivation failure leaves the previous `normalized` in place and logs.
- Versioned: bumping `derivation_version` is the migration signal — a backfill job re-derives all sidecars whose version is older, offline.
- Defensive re-parse of flat-array responses (`_deserialize_trpc_flat_array`) happens at fetch time, so envelopes always store the *deserialized* object form (the raw wire form is preserved in the DB cache row if ever needed).

The existing legacy `civitai` section becomes a **view** of `normalized` during a transition period: `image_collection.py`'s merge site (`:2352`) reads `normalized` when present, falls back to legacy. After the migration window (§8), the legacy section is frozen read-only.

## 7. DB Column Promotion

Promoted columns remain the *query* layer; the sidecar is truth.

- New column **`metadata_created`** (DateTime, nullable, indexed): derived from `normalized.image.created_at` — immediately fixes the "Date created (metadata)" sort from the 2026-12-16 audit (option 3 of that discussion).
- The promotion pipeline: envelope → `normalized` → `compute_promoted_columns(payload)` → column update. New rules added to `compute_promoted_columns` (e.g. `metadata_created`, future: `stats_reactions`, `post_published`) flow through the same backfill.
- **The image-api.md invariant holds**: each new column needs `ImageData.from_db_record` + display-merge updates; the audit trail (`envelopes`) makes mistakes recoverable (re-promote from sidecars).
- Existing `civitai_nsfw_level`, `generation_software`, etc. continue unchanged — they already extract from the payload that `normalized` now feeds.

## 8. Compatibility & Migration

| Concern | Mechanism |
|---|---|
| Old sidecar readers | New `civitai_data` key is top-level additive; existing readers ignore unknown keys (verified: writer's `json_only_fields` preserves it, `ImageData.from_dict` passes it through) |
| Sidecar rewrites during PATCH | Preservation list keeps the section; **must add `civitai_data` to the overwrite-protection test** (the one place a careless field list could drop it) |
| Old sidecars (no section) | Envelope service treats them as "missing envelopes" — first verify/import populates; no format migration needed |
| DB cache coexistence | Shared hash semantics; DB stays hot cache; backfill job can rebuild DB rows from sidecar envelopes after DB loss |
| Legacy `civitai` section | Read-only frozen view during transition; removal is a separate post-migration decision |
| Schema evolution | `schema_version` on the section; `derivation_version` on `normalized`; additive-only evolution rule (new keys OK, never rename/remove without a version bump + backfill) |

**Migration sequence (staged, each step independently shippable):**

1. **M1 — Section writer + upsert service** (new code only): envelope service + sidecar section writes; wire into import/preserve paths. No reader changes.
2. **M2 — `metadata_created` promotion** + gallery "Date created (metadata)" sort. Backfill: derive from existing `json_metadata.civitai.created_at` (354 rows seed) + sidecars populated by M1.
3. **M3 — Legacy readers switch** to `normalized` with legacy fallback.
4. **M4 — Verification job + tombstone integration** (ties into `civitai_deleted_at` semantics from gallery-filter.md).

## 9. Prototype Plan

Prototype in a branch, against real data, **before** integrating into import paths:

1. **`civitai_envelope_service.py`** — envelope build, hash, upsert-into-sidecar, single-flight lock, history cap. Unit tests with fixture envelopes (no network).
2. **`derive_normalized`** + versioning. Unit tests: full set, partial set (missing endpoints), gone-tombstone pair, flat-array-responses already deserialized.
3. **Sidecar round-trip test** (the critical compat check): sidecar with `civitai_data` → `_write_json_sidecar` (PATCH path) → re-read → section intact, byte-comparable. Plus `ImageData` merge round-trip.
4. **Live prototype on ~20 images**: pick images with civitai source URLs; run the upsert (live fetch via existing cached API client); inspect sidecars; verify hash-diff no-write on immediate re-run; simulate a 404 (invalid image id) → tombstone envelope + last-good preserved.
5. **`metadata_created` promotion + sort**: prototype the column backfill from the 20 sidecars + the 354 seed rows; verify the gallery-lab sort reflects real dates.
6. **Go/no-go review** against this doc, then M1 integration.

## 10. Alternatives Considered

| Approach | Verdict | Reasoning |
|---|---|---|
| **A. Envelopes inline in sidecar** (chosen) | ✅ | Portable, atomic, human-diffable, single truth-per-image; matches plan §7; size bounded by cap |
| B. Envelope archive directory (extend `civitai_api_responses/`) | ❌ rejected as primary | Splits truth across homes (drift risk), not portable with library, orphan management, sidecar references break on move. Retained as optional never-pruned debug archive only |
| C. SQLite sidecar DB | ❌ | Not human-readable/diffable; corruption risk is lived experience (`image_db.sqlite.bak-corrupt-*`); violates "JSON is truth" |
| D. DB-only (extend `civitai_api_cache`) | ❌ | Violates "DB is rebuildable cache"; eviction = evidence loss (the exact failure this design fixes) |
| E. Append-only JSONL event log | ❌ at this scale | Random-access cost, index machinery, still needs derived store |

Hybrid note: A + the **existing** DB cache (D's table, already built) is effectively what this design specifies — sidecar for durable evidence, DB for hot queries — so D is partially present by design, just demoted to cache role.

## 11. Risks & Open Questions

**Risks**

1. **Sidecar size growth** — capped at 3 envelopes/endpoint; monitor with a size-report tool during prototype; cap is configurable.
2. **Fetch amplification on first rollout** — M1 populates on import/preserve touch only; bulk backfill is opt-in and rate-limited; "don't mirror the site" is a structural property (touch-triggered), not a promise.
3. **tRPC format drift** (flat-array serialization, field renames) — envelopes store deserialized object form; derivation is defensive + versioned; raw wire bytes remain in the DB cache row if forensic re-parse is ever needed.
4. **Rate limits / auth expiry** — upsert rides the existing rate-limit-aware client; verification job paces itself.
5. **Write contention on sidecars** — single-flight per image; atomic temp+rename writes (existing pattern).

**Open questions (for prototype evaluation)**

1. Should `envelope_history_cap` differ per endpoint (generation data is big; image.get is small)?
2. Should the verification job also *refresh stats* (likes/collected) on a cadence, or only verify hash-stability of immutable fields? (Stats churn would generate envelope writes — maybe stats belong in `normalized` with a separate, non-envelope update path.)
3. Multi-resource posts: `post.get` evidence is shared by N images — store per-image copies (simple, some duplication) or a post-level sidecar referenced by image sidecars? **Prototype starts with per-image copies** (simplicity + locality); dedup is a later optimization if size demands.
4. Should `last_verified` bumps write the sidecar immediately or batch? (Prototype: batch with the task manager.)

---

## 12. Prototype Results (2026-12-16)

All §9 steps executed and verified:

| Step | Result |
|---|---|
| §9.1 Service + upsert | `civitai_envelope_service.py` — envelope build, canonical hash, single-flight, cap, idempotency (any-position match + re-front on recovery) |
| §9.2 Derivation | `derive_normalized` — pure, versioned, defensive; full/partial/gone/flat tests green; accepts both wrapped tRPC and unwrapped cache-row shapes |
| §9.3 Compat round-trip | **CRITICAL TEST GREEN** — `civitai_data` (envelopes + normalized + provenance + last_verified) survives `ImageProcessor.save_json_metadata` PATCH rewrites verbatim |
| §9.4 Live trial | 20 real images populated (cache-replay mode) with all 4 endpoints; real `createdAt` values in normalized (e.g. `2025-05-27T00:04:45Z`); sidecar sizes 33–193KB (raw generation data dominates) |
| §9.4 Tombstones | Simulated 404: gone envelope appended, last-good retained, normalized NOT cleared |
| §9.4 No-write | Identical replay: **zero envelope appends** (hash-diff idempotency verified live) |
| §9.5 Promotion | `metadata_created` column added + registered migration; 354 json_metadata seed rows + 20 sidecar backfills; gallery-lab sort "Date created (metadata)" live with mc: keyset cursor pagination, zero page overlap |

**Prototype findings (design refinements captured):**

1. **Cache-row convention**: `civitai_api_cache` rows store UNWRAPPED payloads (past `result.data.json`) — derivation accepts both shapes; `_unwrap_trpc` passes non-matching dicts through.
2. **Status vocabulary extended**: `http_status=0` → `status: "missing"` for cache/coverage misses — evidence-of-absence distinct from upstream errors.
3. **Recovery idempotency**: a gone→ok recovery re-fronts the existing ok envelope instead of appending a duplicate (any-position hash match, not just newest).
4. **Row linkage**: backfill should look up images by `provenance.image_id` (civitai_image_id), not file_path — paths can diverge and session staleness can mask matches.
5. **Coverage reality**: many library images (esp. videos) only have `image.getGenerationData` cached — full evidence requires the live touch-based triggers (M1), which is exactly the design's intent.

**Go/no-go: awaiting user review.** M1 integration = wiring `EnvelopeService` into import/preserve paths with the live fetch adapter (`prototype_envelope_run.py --live` pattern) + BackgroundTaskManager batching.

## 13. M1 Integration Results (2026-12-16)

M1 shipped the same day, following the integration map:

| Piece | Artifact | Verified |
|---|---|---|
| Live fetch adapter | `services/civitai_envelope_wiring.build_live_fetch_fn` — wraps `CivitaiAPI.get_cached_or_fetch` (self-managing sessions, thread-safe; DB-cache recording on every live fetch; token-bucket pacing inherited — NO extra throttle). Distinguishes gone (cached 404) vs missing (no row) vs error (500) | unit tests (adapter mapping) |
| Hook point A | `ImageCollection._enrich_from_civitai_if_needed` — envelope upsert AFTER the legacy `civitai` sidecar write, BEFORE `db.commit()` (ordering rule: `write_section`'s key-scoped atomic replace lands last) | ordering round-trip test |
| Hook point B | `main._ensure_civitai_metadata_for_existing_image` — same insertion after its `save_json_metadata` | wiring tests |
| Backfill endpoint | `POST /api/civitai/backfill/envelopes` (202 + `create_task`, routers' task_manager from `core.lifespan`), `fetch_live` true/false, `limit` | live: 10-image run (7 created / 3 skipped → re-run: 10 skipped, 0 upserts — image-level idempotency) |
| Backfill job | `_run_envelope_backfill_job` — freshness gate skips covered sidecars, per-image fail-open, cooperative cancellation, coherent counters (no_sidecar split from failures) | unit + live |

**Coverage semantics after M1**: fresh imports, library scans, rescans, and NSFW/backfill paths all accumulate evidence automatically (hooks A+B cover every path that reaches `_enrich_from_civetiai_if_needed` or `_ensure_civitai_metadata_for_existing_image`); the backfill endpoint retro-covers the rest. Tombstoned images (`civitai_deleted_at` set) are skipped by hook A per the pre-existing guard — tombstone-evidence for already-deleted images arrives via the backfill job's `gone` envelopes (M4 will tie these together).

**Remaining stages**: M3 (readers read `normalized` with legacy fallback) and M4 (scheduled verification job + tombstone integration).
