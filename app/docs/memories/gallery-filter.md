# Gallery Filter (unified filter pipeline)

Scope: `app/backend/services/gallery_filter_service.py`,
`app/backend/services/gallery_query.py`, and the unified query sites in
`app/backend/main.py` that consume them.

## Design Decisions

### Status filters vs the active-image base filter
Every gallery query starts from a base filter restricting rows to "active"
images (`image_status IS NULL OR 'active'`) before unified filter terms are
applied. Some status terms target rows the base filter excludes — e.g.
`status:civitai_deleted` tombstones live on rows with
`image_status='placeholder'` — so the base must be conditionally relaxed.

- `_STATUS_FILTERS` maps status term → SQLAlchemy clause
  (`civitai_deleted` → `civitai_deleted_at IS NOT NULL`).
- `_INACTIVE_STATUS_VALUES` (`frozenset({"civitai_deleted"})`) lists status
  values whose rows are outside the standard active set. Extend it when a new
  status term targets placeholder/hidden rows.
- `relaxed_active_image_filter()` admits `'placeholder'` rows;
  `status_terms_include_inactive(parsed)` reports whether any **included**
  status term intersects `_INACTIVE_STATUS_VALUES`.
- Canonical pattern (parse first, then choose base):

  ```python
  parsed = parse_gallery_filter(included, excluded, hidden, missing)
  base_clause = (
      relaxed_active_image_filter()
      if status_terms_include_inactive(parsed)
      else _active_image_filter()
  )
  images_query = db.query(ImageModel).filter(base_clause)
  ```

- Only **included** terms relax the base. Excluded terms never widen it
  (excluding `civitai_deleted` from the active set must not drag placeholders
  into an unfiltered gallery).

## Gotchas

- **`GalleryQuery._resolve_filter` ordering**: the relaxed-vs-standard base
  decision (and the `_last_base_image_filter` assignment) must execute BEFORE
  the cache-check early returns, or cached pages replay the wrong base filter.
- **`GalleryQuery.__init__` initializes `_last_base_image_filter`** to
  `active_image_filter()` so direct `_fetch_image_page` callers (which never
  ran `_resolve_filter`) still have a valid base; the base query and the
  sibling backfill (`missing_ids`) query must both filter on it.
- `_search_cache` has a 30s TTL — use a `&_bust=N` dummy param when
  curl-verifying filter changes.
- Endpoint slash sensitivity: GET `/api/images/` needs the trailing slash;
  GET `/api/images/state` and `/api/images/keys` must NOT have one (else 307).
  POST `/api/query` response items live under `images`, not `items`.
- Tombstone rows have no local file — gallery tiles 404 on their
  `civitai-unavailable-*.placeholder` thumbnails by design.

## CivitAI generation-attribute filters (2026-12-17)

Scope: `services/generation_metadata_index.py` (single writer),
`services/gallery_facets.py`, the `base_model`/`checkpoint`/`lora`/`prompt`
branches in `gallery_filter_service._apply_generation_attribute_filters`,
and `scripts/backfill_generation_metadata.py` (bulk driver).

### Root cause of the old "filters don't always work"
`model_observations`, `generation_processes/resources/prompts`,
`civitai_models`, `civitai_model_versions` existed in the schema but held
**0 rows**. `routers/civitai/models._rescan_model_observations_inner` reads
the legacy sidecar `civitai` key (~1% of sidecars) and needs the (empty)
model catalog; the real evidence is `civitai_data.normalized.generation`
(envelope retention, ~99% coverage). So `model:`/`missing:lora` silently
matched nothing while base model / prompt had no filter at all.
`/api/filters/options` only covers column-backed attributes.

### Design decisions
- **Index the envelope, not the DB blob.** `json_metadata.civitai` is sparse;
  `civitai_data.normalized.generation` is the source of truth. Sidecar stem
  == `images.file_hash`.
- **One writer.** `generation_metadata_index.build_rows` is shared by the bulk
  script (`write_rows_sqlite`, raw sqlite3) and the live path
  (`sync_image_generation_rows`). Resource types mirror
  `_resource_type_from_civitai` (`checkpoint`/`lora`/`embedding`/…, lowercase).
- **Index ownership:** replace and skip only processes with source type
  `civitai` and source label `civitai:getGenerationData`. Preserve other
  processes, even for the same image. Refuse replacement when an owned process
  has source assets, field values, or provenance records, or another process
  references an owned stage; the live path fails open without discarding those
  records.
- **SQL, not Python ID sets.** The four new terms compile to
  `ImageModel.id IN (SELECT …)` on the query itself, so they work whether or
  not a caller intersects `apply_gallery_filter`'s `pre_filtered_ids`.
- **`base_model_name` keeps display casing** (`Pony`, `SDXL 1.0`); the filter
  matches `lower(base_model_name)` backed by the functional index
  `ix_gen_res_base_model_lower`. `normalized_name` is stored lower-cased.
- **Base model is matched on ANY resource row**, not just checkpoints: ~2k
  images have only a LoRA row and would otherwise have no knowable base model.
- **Facets ignore their own attribute** but honour every other term
  (`_parsed_without`), so picking `base_model:Pony` does not zero out the
  other base-model counts. Counts are `COUNT(DISTINCT image_id)` — one image
  with two LoRAs counts once. Rows with NULL/empty values are omitted.
- **Live hook runs in the caller's transaction.** Both `enrich_image_envelopes`
  call sites (`main.py`, `image_collection.py`) run *before* the image row's
  commit, so the hook must use the caller's session (`db=`, `image_pk=`) — a
  fresh `SessionLocal()` cannot see the flushed row and contends for SQLite's
  write lock. `commit=False` wraps writes in `begin_nested()` (SAVEPOINT);
  the caller commits. Fail-open: unreadable sidecars log at DEBUG and return
  False; a sidecar with no envelope returns True after clearing stale rows.

### Gotchas
- `ImageQueryService(image_library_path=...)` is keyword-only; `active_image_filter`
  is **injected** from `main.py` (not importable from the services layer —
  circular). `gallery_facets` takes it as a parameter.
- `db.execute(text(sql), tuple)` raises `List argument must consist only of
  dictionaries` — `text()` wants a dict. For `?` placeholders shared with the
  sqlite3 path use `db.connection().exec_driver_sql(sql, params)`.
- Term values may contain commas and colons (`prompt:(best quality:1.2)`);
  `_parse_term` splits on the first colon and treats `a:b:c` as
  `type:qualifier:value`. The facet endpoint therefore takes a JSON body, not
  comma-separated query params.
- `apply_gallery_filter` returns ID-set filters (tags, missing, nsfw, status)
  as a separate `pre_filtered_ids` that the **caller must intersect**. Reading
  `query.count()` alone makes `missing:*` look like it returns everything.
- Verifying missing-vs-present: `missing:lora` (9,041) + has-lora (40,900) ==
  active total (49,941). Facet sums can be 1 short of a filter count when an
  image has `mimetype IS NULL` — that is correct, not a counting bug.
- Pre-existing, unrelated test blockers in `app/tests/`: `test_stealth.py`
  (`exit(1)` at import when playwright-stealth is absent — aborts collection),
  `test_aggressive_pagination.py`, `test_image_get.py` (missing fixture), and
  the live CivitAI/Playwright probe scripts. Run the suite with those ignored.

### Follow-ups from the Advanced Filters panel (2026-12-18)
- **`/api/query` dropped the attribute terms** until `schemas._RELATIONAL_TYPES`
  included them. `GalleryQuery._resolve_filter` only materialises
  `constrained_ids` when `parsed.has_relational_filters()` is true; a term type
  compiled onto the query but missing from that predicate silently returns
  *every* image. **When adding a term type, register it in BOTH
  `INCLUDED_TERM_TYPES` and `_RELATIONAL_TYPES`**, and verify through the HTTP
  path — direct `apply_gallery_filter` calls will pass while `/api/query` is
  still broken (this bit once).
- **`hidden.nsfw` semantics were inverted** (pre-existing, affected the main
  gallery too): `_apply_nsfw_filters` intersected the *matching* IDs, so
  "hide adult content" kept only R/X/XXX. Fixed via `_ids_except`. Hidden now
  removes; unrated images (`civitai_nsfw_level IS NULL`, ~5k) are kept because
  they carry none of the hidden ratings — that is correct, not a gap.
  `nsfw` is a **hidden-only** term type (not in `INCLUDED_TERM_TYPES`).
- **Facets** now cover artist / collection / tag / software as well. Values are
  grouped lower-cased so a facet value is directly usable as a filter value
  (artist names had display casing). `resource_type:` is a real term (matched on
  the `resource_type` column) so Data Extraction "present checkpoint/lora" works.
- **Advanced Filters panel** (`components/advanced-filters.js`, catalogue in
  `core/filter-catalogue.js`): `hidden` must be a first-class bucket in **every**
  list — `BUCKETS`, `countActiveTerms`, chip lists, `removeValue`, and URL
  `serializeTerms`/`parseTerms` (`h:` mode). Missing one leaves a value active
  with no chip, or drops it on reload.
  - Suggestion popovers open **only while their input has focus** (120ms blur
    delay so a suggestion `mousedown` still lands). Rendering them on every
    facet refresh left a 260px list over the next section, intercepting clicks.
  - `renderSuggestions(s)` needs the section state; input handlers run before
    `buildSection` returns, so they build it through a `sectionState()` closure.
  - Prompt box splits on commas/whitespace into AND-ed substrings (prompts store
    tags comma-separated, so a multi-word string would never match).
  - Pill categories are two-state; only `triState` search categories
    (artist/tag/collection) cycle include → exclude → remove.
  - No JS runtime in the container: balance-check with a script and **always
    reload the lab page** after editing — a misplaced paren produces a
    `pageError` and an empty toolbar.
