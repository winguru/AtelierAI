# Health and Performance Diagnostics

AtelierAI exposes separate liveness, readiness, and detailed diagnostics signals.
Runtime histories are bounded and process-local; they reset when the server
restarts or the development reload replaces its worker.

## Endpoints

- `GET /livez` returns plain-text `OK` when the ASGI event loop can answer. It
  does not query SQLite or call upstream services. Runtime container health
  checks use this endpoint.
- `GET /readyz` reports whether startup completed and the cached SQLite
  observer is recent and successful. It returns HTTP 503 while starting,
  stopping, or when the database observation is unavailable, stale, or failing.
- `GET /healthz` retains its legacy behavior: it executes `SELECT 1` through
  the application database session and returns the established response shape.
- `GET /api/utilities/status` returns the compact payload used by the frontend
  health banner.
- `GET /api/utilities/diagnostics` returns detailed current state and bounded
  recent measurements for `/status`.

All status payloads are read-only snapshots and set `Cache-Control: no-store`.
CivitAI and CDN cooldowns affect those capabilities but do not make application
liveness fail. If a subsystem has had no requests, it is reported as idle or
not observed rather than assumed reachable.

## Interpreting Measurements

- SQLite is checked using a separate read-only connection with a short busy
  timeout. A successful read does not prove that SQLite writes are uncontended,
  especially in WAL mode. Lock counts report observed errors, not inferred lock
  ownership.
- Slow SQL and HTTP timings identify operations to investigate; they do not
  automatically identify an unoptimized query or upstream outage.
- A long-running request or task is labelled possible stalled work, not a
  confirmed deadlock. A fully occupied task pool with queued work is reported as
  busy; this release does not reject work or disable frontend actions.
- SQL literals and bind values, raw exception messages, outbound URLs, headers,
  cookies, and task payloads are not included in diagnostics.
- `/status` shows recent and aggregate observations in memory. It is not a
  durable historical metrics store.

## Future Time-Series Storage

Persistent history and Grafana dashboards are deferred. Evaluate a Prometheus
/OpenMetrics scrape endpoint versus InfluxDB for durable time-series storage,
including label cardinality, authentication, retention, and deployment costs.
InnoDB is a MySQL storage engine, not a time-series database.
