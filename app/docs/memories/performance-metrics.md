# Performance Metrics & Instrumentation

## Design Decisions

### Runtime health diagnostics (2026-10)
`/livez` is process/event-loop liveness only and must not touch the database.
`/readyz` consumes the cached result of the isolated read-only DB observer;
`/healthz` retains its legacy database-dependent response. `/api/utilities/status`
and `/api/utilities/diagnostics` read in-memory snapshots only. Slow operations,
active requests, and recent SQLite lock observations are bounded and reset on
restart. Lock/error detail excludes bind values and raw exception text. A
successful SQLite read does not prove writes are uncontended (especially under
WAL); report observed contention, not inferred lock ownership. CivitAI/CDN
backoffs degrade those capabilities but do not make the app globally unready.
Use `/livez` for Docker liveness and reserve durable time-series/Grafana storage
for a future Prometheus/OpenMetrics or InfluxDB phase.

### Shared perf module: `backend/utils/perf_metrics.py`
One module serves both startup reporting and runtime instrumentation:
- `StartupTimer` (`startup_timer` singleton): named steps via `measure()` context manager / `step()`; `snapshot()` returns JSON-safe payload (also served by `GET /api/utilities/startup-metrics`); `report()` renders console tables.
- Runtime tools: `perf_print(name, dur, detail=)`, `timed_block(name, count=)`, `@perf_logged(name)`, `@perf_slow(name)` — all emit `[PERF] name: X.XXXs  ⚠ slow` lines (console + `atelierai.perf` logger) and aggregate count/total into slow-op stats (`GET /api/utilities/perf-ops`).
- Env knobs: `ATELIER_PERF_CONSOLE` / `ATELIER_PERF_LOG` (default on), `ATELIER_PERF_THRESHOLD` (slow flag, default 0.5s), `ATELIER_PERF_TABLE_WIDTH`, `ATELIER_STARTUP_STATS_JOIN_S` (default 1.5).

### Report rendering uses atelierai console_utils tables
`report()` renders via `atelierai.civitai.console_utils.ConsoleFormatter.print_table` (content-based auto column widths, Unicode display-width aware). Output is captured with `redirect_stdout` into a string; the formatter's unconditional `DEBUG:` lines are filtered out; import failure falls back to `_render_table_plain`. Never call `ConsoleFormatter` directly in server code without capture — it prints.

### Startup timing lives in the inline lifespan in main.py
Timed phases: `db.schema_version_check`, `db.init_and_seed`, `db.create_all`, per-migration `migrate.<fn_name>` (ordered `_startup_migrations` list — keep in sync with `services/db_migrations.py` exports), `clip.provider_init`, `clip.warmup_background` (daemon thread), `metrics.gallery_stats` (background thread).

### Gallery stats gather in a background thread
The single images-table scan (count+sum grouped by status) takes 1.5–4.5s on the 2.3GB/46k-image DB (cold page cache). `startup-stats` daemon thread gathers stats; lifespan joins ≤ `ATELIER_STARTUP_STATS_JOIN_S` (1.5s default) then reports readiness. Report/endpoint show `{"pending": true}` until gathered. Stats served post-hoc via `/api/utilities/startup-metrics`.

### Stats query shape (2026-10)
ONE `GROUP BY image_status` scan with `count(id)` + `sum(file_size)` yields totals, per-status counts AND gallery size. Separate COUNT/SUM queries each rescan the wide table (~2.5s apiece). NO per-source observation breakdown at startup — a filtered count over the 2.2M-row observations table is a full scan (~2.2s); the indexed total count (~0.4s) is fine. Per-source counts belong in `/api/taxonomy/review/summary`.

### ensure_image_variant_columns probe must be covering-index-servable (2026-10)
The misfill check (`variant_group_key = file_path`) is a column-vs-column comparison: a B-tree index cannot seek it, and ANY extra table column in the probe WHERE (e.g. the `file_hash` guard) defeats covering → full scan of the wide images table (~3s on 46k rows). Fix: covering index `ix_images_variant_key_path (variant_group_key, file_path)` + a BARE probe (`WHERE variant_group_key = file_path LIMIT 1`) answered purely from the index (~0.004s); the guarded UPDATE only runs when the probe finds rows. Startup cost 2.7s → 0.009s. Same family as the user_tags UNION/partial-index precedent.

### Dev restarts stall in-flight browser requests
`start.sh`/`backend/main.py --reload` restart on every code save; in-flight API calls hang for import (~0.9s) + lifespan startup. Client `fetchWithTimeout` aborts at 30s — which coincides with SQLite `busy_timeout` (30s in `database.py` engine connect args) when old/new processes contend on migration writes. Symptom: intermittent `signal is aborted without reason` in search-lab. Startup time reduction (8.6s → 2.3s in this pass) shrinks the stall window; the /rated endpoint itself is fast (30–350ms warm).

## Key Files
- `app/backend/utils/perf_metrics.py` — timer, instrumentation, table rendering
- `app/backend/main.py` — lifespan wiring, `_startup_gallery_stats`, `_startup_migrations` list
- `app/backend/routers/health.py` — `/api/utilities/startup-metrics`, `/api/utilities/perf-ops`
- `app/backend/services/db_migrations.py` — guarded variant-column probes + covering index
- `app/tests/test_perf_metrics.py` — 22 tests (timer, decorators, tables, fallback)

## Gotchas
- Keep `_startup_migrations` list in main.py aligned with `services/db_migrations.py` exports; dev/startup_timing.py monkey-patches the same names.
- `perf_logged` supports bare, named, sync and async forms; `perf_slow` records stats only (no output).
- Baseline lint: main.py carries ~891 pre-existing ruff findings (BLE001 fail-open catches, UP045, B008 Depends/Query defaults are intentional/codebase style). Compare counts, not absolutes, after edits.
- One-time costs after deploying the covering index: first boot builds it (~3.6s), subsequent boots ~0.01s.
