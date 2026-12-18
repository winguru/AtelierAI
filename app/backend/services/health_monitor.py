# ── Memory ───────────────────────────────────────────────────────────────────
# 📄 docs: app/docs/memories/performance-metrics.md
# 📄 docs: app/docs/memories/backend-startup.md
# ──────────────────────────────────────────────────────────────────────────────
"""Bounded, passive runtime health and performance observations."""

from __future__ import annotations

import os
import re
import sqlite3
import threading
import time
from collections import Counter, deque
from datetime import datetime, timezone
from pathlib import Path
from typing import Any
from urllib.parse import quote

from atelierai.config import DATABASE_URL
from sqlalchemy.engine import make_url
from starlette.routing import Match


_HEALTH_PATHS = {
    "/healthz",
    "/livez",
    "/readyz",
    "/api/utilities/status",
    "/api/utilities/diagnostics",
    "/api/utilities/startup-metrics",
    "/api/utilities/perf-ops",
}
_MAX_EVENTS = 500
_MAX_ACTIVE_REQUESTS = 512
_MAX_OPERATION_GROUPS = 200
_SLOW_THRESHOLD_SECONDS = 0.5
_DB_PROBE_INTERVAL_SECONDS = 5.0
_DB_PROBE_BUSY_TIMEOUT_SECONDS = 0.25
_DB_PROBE_STALE_SECONDS = 15.0
_EVENT_RETENTION_SECONDS = 15 * 60


def _utc_now() -> str:
    return datetime.now(timezone.utc).isoformat()


def _normalize_sql(statement: str) -> str:
    """Normalize SQL without retaining literal values or bound parameters."""
    normalized = re.sub(r"'(?:''|[^'])*'|\"(?:\"\"|[^\"])*\"", "?", statement)
    normalized = re.sub(r"\b\d+(?:\.\d+)?\b", "?", normalized)
    return " ".join(normalized.split())[:240]


class HealthMonitor:
    """Own a small in-memory metrics window and cached isolated DB probe."""

    def __init__(self, database_url: str) -> None:
        self._database_url = database_url
        self._started_at = time.monotonic()
        self._started_at_utc = _utc_now()
        self._lock = threading.RLock()
        self._state = "starting"
        self._events: deque[dict[str, Any]] = deque(maxlen=_MAX_EVENTS)
        self._active: dict[str, dict[str, Any]] = {}
        self._next_request_id = 0
        self._request_counts: Counter[str] = Counter()
        self._operation_counts: dict[str, dict[str, float]] = {}
        self._overflow_operations = 0
        self._db_probe: dict[str, Any] = {
            "status": "checking",
            "checked_at": None,
            "duration_ms": None,
            "error_code": None,
            "lock_errors": 0,
            "last_lock_at": None,
            "failures": 0,
        }
        self._stop_event = threading.Event()
        self._probe_thread: threading.Thread | None = None
        self._event_loop_lag_ms: float | None = None
        self._event_loop_lag_samples = 0
        self._task_managers: dict[str, Any] = {}

    def start(self) -> None:
        """Start the isolated database observer once."""
        with self._lock:
            self._state = "starting"
            if self._probe_thread is not None and self._probe_thread.is_alive():
                return
            self._stop_event.clear()
            self._probe_thread = threading.Thread(
                target=self._probe_loop,
                name="health-db-probe",
                daemon=True,
            )
            self._probe_thread.start()

    def mark_ready(self) -> None:
        with self._lock:
            self._state = "ready"

    def stop(self) -> None:
        with self._lock:
            self._state = "stopping"
            self._stop_event.set()
            probe_thread = self._probe_thread
        if probe_thread is not None:
            probe_thread.join(timeout=0.5)

    def set_event_loop_lag(self, lag_ms: float) -> None:
        with self._lock:
            self._event_loop_lag_ms = round(max(0.0, lag_ms), 1)
            self._event_loop_lag_samples = (
                self._event_loop_lag_samples + 1 if lag_ms >= 500 else 0
            )

    def set_task_managers(self, task_managers: dict[str, Any]) -> None:
        with self._lock:
            self._task_managers = dict(task_managers)

    def begin_request(self, path: str) -> str | None:
        if path in _HEALTH_PATHS:
            return None
        now = time.monotonic()
        with self._lock:
            self._next_request_id += 1
            request_id = str(self._next_request_id)
            if len(self._active) < _MAX_ACTIVE_REQUESTS:
                self._active[request_id] = {
                    "path": _safe_path(path),
                    "started": now,
                }
            return request_id

    def finish_request(
        self, request_id: str | None, *, status_code: int, duration_s: float
    ) -> None:
        if request_id is None:
            return
        with self._lock:
            request = self._active.pop(request_id, None)
            path = request["path"] if request else "unknown"
            outcome = "success" if status_code < 400 else "error"
            self._request_counts[outcome] += 1
        self.record_event(
            "request",
            path,
            duration_s,
            outcome,
            detail={"status_class": f"{status_code // 100}xx"},
        )

    def record_event(
        self,
        category: str,
        name: str,
        duration_s: float,
        outcome: str = "success",
        *,
        detail: dict[str, Any] | None = None,
    ) -> None:
        safe_category = _safe_label(category)
        safe_name = _safe_label(name)
        operation = f"{safe_category}.{safe_name}"
        duration_s = max(0.0, float(duration_s))
        with self._lock:
            stats = self._operation_counts.get(operation)
            if stats is None:
                if len(self._operation_counts) >= _MAX_OPERATION_GROUPS:
                    operation = "other.overflow"
                    self._overflow_operations += 1
                    stats = self._operation_counts.get(operation)
                    if stats is None:
                        _, stats = self._operation_counts.popitem()
                        self._operation_counts[operation] = stats
                else:
                    stats = {"count": 0, "total_s": 0.0, "max_s": 0.0}
                    self._operation_counts[operation] = stats
            stats["count"] += 1
            stats["total_s"] += duration_s
            stats["max_s"] = max(stats["max_s"], duration_s)
            if duration_s >= _SLOW_THRESHOLD_SECONDS or outcome != "success":
                self._events.append(
                    {
                        "at": _utc_now(),
                        "category": safe_category,
                        "name": safe_name,
                        "duration_s": round(duration_s, 4),
                        "outcome": _safe_label(outcome),
                        "detail": _safe_detail(detail),
                    }
                )

    def record_database_statement(
        self, statement: str, duration_s: float, error: BaseException | None = None
    ) -> None:
        normalized = _normalize_sql(statement)
        name = normalized or "statement"
        if error is None:
            self.record_event("database", name, duration_s)
            return
        code = getattr(error, "sqlite_errorcode", None)
        text = str(error).lower()
        locked = code in {sqlite3.SQLITE_BUSY, sqlite3.SQLITE_LOCKED} or any(
            token in text for token in ("database is locked", "database is busy")
        )
        with self._lock:
            if locked:
                self._db_probe["lock_errors"] += 1
                self._db_probe["last_lock_at"] = _utc_now()
        self.record_event(
            "database",
            name,
            duration_s,
            "locked" if locked else "error",
            detail={"error_code": "sqlite_locked" if locked else "statement_error"},
        )

    def readiness(self) -> tuple[bool, dict[str, Any]]:
        with self._lock:
            state = self._state
            probe = dict(self._db_probe)
        age = _age_seconds(probe["checked_at"])
        if probe["status"] == "ok" and (age is None or age > _DB_PROBE_STALE_SECONDS):
            database_status = "stale"
        else:
            database_status = probe["status"]
        ready = state == "ready" and database_status == "ok"
        return ready, {
            "status": "ready" if ready else "not_ready",
            "app": "atelierai",
            "process": state,
            "database": database_status,
            "database_probe_age_s": age,
        }

    def diagnostics(self, task_managers: dict[str, Any] | None = None) -> dict[str, Any]:
        now = time.monotonic()
        with self._lock:
            state = self._state
            events = [
                event
                for event in self._events
                if (_age_seconds(event["at"]) or 0.0) <= _EVENT_RETENTION_SECONDS
            ]
            active = [
                {"route": record["path"], "age_s": round(now - record["started"], 1)}
                for record in self._active.values()
            ]
            operations = {
                name: {
                    "count": int(stats["count"]),
                    "total_s": round(stats["total_s"], 3),
                    "mean_s": round(stats["total_s"] / stats["count"], 4),
                    "max_s": round(stats["max_s"], 4),
                }
                for name, stats in self._operation_counts.items()
            }
            request_counts = dict(self._request_counts)
            probe = dict(self._db_probe)
            loop_lag = self._event_loop_lag_ms
            loop_lag_samples = self._event_loop_lag_samples
            registered_managers = dict(self._task_managers)

        probe_age = _age_seconds(probe["checked_at"])
        lock_age = _age_seconds(probe["last_lock_at"])
        database_status = probe["status"]
        if database_status == "ok" and probe_age is not None and probe_age > _DB_PROBE_STALE_SECONDS:
            database_status = "stale"
        managers: dict[str, Any] = {}
        for name, manager in (task_managers or registered_managers).items():
            try:
                managers[_safe_label(name)] = manager.metrics_snapshot()
            except Exception:  # noqa: BLE001 — diagnostics must fail open
                managers[_safe_label(name)] = {"status": "unavailable"}

        civitai: dict[str, Any] = {"status": "not_observed"}
        last_civitai_request = None
        try:
            from atelierai.civitai.http_client import CivitaiHttpClient

            metrics = CivitaiHttpClient.get_request_metrics()
            last_request = CivitaiHttpClient.get_last_request_info()
            if last_request:
                last_civitai_request = {
                    "endpoint": _safe_label(last_request.get("endpoint", "unknown")),
                    "status_code": last_request.get("status_code"),
                    "content_length": last_request.get("content_length"),
                    "elapsed_seconds": last_request.get("elapsed_seconds"),
                    "queue_wait_seconds": last_request.get("queue_wait_seconds"),
                }
            civitai = {
                "status": "cooldown"
                if metrics.get("backoff_active") or metrics.get("cdn_flag_active")
                else "active"
                if metrics.get("total_requests", 0)
                else "idle",
                "total_requests": metrics.get("total_requests", 0),
                "rpm_window": metrics.get("rpm_window", 0),
                "queue_depth": metrics.get("queue_depth", 0),
                "consumer_alive": metrics.get("consumer_alive"),
                "backoff_active": metrics.get("backoff_active", False),
                "backoff_remaining_seconds": metrics.get("backoff_remaining_seconds", 0),
                "rate_limited_429": metrics.get("rate_limited_429", 0),
                "rate_limited_503": metrics.get("rate_limited_503", 0),
                "cdn_flag_active": metrics.get("cdn_flag_active", False),
                "cdn_flag_remaining_seconds": metrics.get("cdn_flag_remaining_seconds", 0),
                "cdn_503_consecutive": metrics.get("cdn_503_consecutive", 0),
            }
        except Exception:  # noqa: BLE001 — diagnostics must fail open
            civitai = {"status": "unavailable"}

        oldest_request = max((item["age_s"] for item in active), default=0.0)
        queued = sum(int(manager.get("queued", 0)) for manager in managers.values())
        running = sum(int(manager.get("running", 0)) for manager in managers.values())
        capacity = sum(int(manager.get("workers", 0)) for manager in managers.values())
        busy = queued > 0 and running >= capacity > 0
        reasons: list[str] = []
        if database_status in {"checking", "error", "locked", "stale", "unsupported"}:
            reasons.append(f"database_{database_status}")
        if lock_age is not None and lock_age <= 120:
            reasons.append("database_lock_observed")
        if busy:
            reasons.append("work_queue_busy")
        if civitai.get("backoff_active"):
            reasons.append("civitai_backoff")
        if civitai.get("cdn_flag_active"):
            reasons.append("cdn_cooldown")
        if oldest_request >= 120:
            reasons.append("possible_stalled_request")
        if loop_lag is not None and loop_lag_samples >= 3:
            reasons.append("event_loop_lag")
        overall = "starting" if state == "starting" else "stopping" if state == "stopping" else "degraded" if reasons else "healthy"

        return {
            "schema_version": 1,
            "sampled_at": _utc_now(),
            "process": {
                "status": state,
                "pid": os.getpid(),
                "started_at": self._started_at_utc,
                "uptime_s": round(time.monotonic() - self._started_at, 1),
                "event_loop_lag_ms": loop_lag,
                "event_loop_lag_samples": loop_lag_samples,
            },
            "overall": overall,
            "reasons": reasons,
            "database": {
                "status": database_status,
                "checked_at": probe["checked_at"],
                "observation_age_s": probe_age,
                "probe_duration_ms": probe["duration_ms"],
                "error_code": probe["error_code"],
                "lock_errors": probe["lock_errors"],
                "last_lock_at": probe["last_lock_at"],
                "last_lock_age_s": lock_age,
                "failures": probe["failures"],
            },
            "requests": {
                "active": len(active),
                "completed": request_counts.get("success", 0),
                "failed": request_counts.get("error", 0),
                "oldest_active_age_s": oldest_request,
                "active_requests": sorted(active, key=lambda item: item["age_s"], reverse=True)[:25],
            },
            "tasks": {"managers": managers, "queued": queued, "running": running, "workers": capacity, "busy": busy},
            "civitai": civitai,
            "last_civitai_request": last_civitai_request,
            "operations": operations,
            "recent_events": list(reversed(events)),
            "instrumentation": {
                "request_timing": "enabled",
                "database_statements": "enabled",
                "civitai_timing": "bounded-request-and-queue-samples",
                "history_limit": _MAX_EVENTS,
                "resets_on_restart": True,
            },
        }

    def compact_status(self, task_managers: dict[str, Any] | None = None) -> dict[str, Any]:
        diagnostics = self.diagnostics(task_managers)
        return {
            "schema_version": diagnostics["schema_version"],
            "sampled_at": diagnostics["sampled_at"],
            "overall": diagnostics["overall"],
            "reasons": diagnostics["reasons"],
            "process": diagnostics["process"],
            "database": diagnostics["database"],
            "requests": {
                key: value
                for key, value in diagnostics["requests"].items()
                if key != "active_requests"
            },
            "tasks": diagnostics["tasks"],
            "civitai": diagnostics["civitai"],
        }

    def _probe_loop(self) -> None:
        while not self._stop_event.is_set():
            started = time.monotonic()
            status, error_code = self._probe_database()
            duration_ms = round((time.monotonic() - started) * 1000, 1)
            with self._lock:
                self._db_probe.update(
                    {
                        "status": status,
                        "checked_at": _utc_now(),
                        "duration_ms": duration_ms,
                        "error_code": error_code,
                        "failures": self._db_probe["failures"] + (0 if status == "ok" else 1),
                    }
                )
            self._stop_event.wait(_DB_PROBE_INTERVAL_SECONDS)

    def _probe_database(self) -> tuple[str, str | None]:
        try:
            url = make_url(self._database_url)
            if not url.drivername.startswith("sqlite") or not url.database:
                return "unsupported", "unsupported_database"
            database_path = Path(url.database).expanduser()
            if not database_path.is_absolute():
                database_path = (Path.cwd() / database_path).resolve()
            if not database_path.is_file():
                return "error", "database_missing"
            uri = f"file:{quote(str(database_path), safe='/')}?mode=ro"
            connection = sqlite3.connect(uri, uri=True, timeout=_DB_PROBE_BUSY_TIMEOUT_SECONDS)
            try:
                connection.execute("SELECT name FROM sqlite_schema LIMIT 1").fetchone()
            finally:
                connection.close()
            return "ok", None
        except sqlite3.OperationalError as exc:
            message = str(exc).lower()
            if "locked" in message or "busy" in message:
                return "locked", "sqlite_locked"
            return "error", "database_query_failed"
        except Exception:  # noqa: BLE001 — probe returns a bounded code, not exception text
            return "error", "database_unavailable"


def _safe_path(path: str) -> str:
    parts = []
    for part in path.split("/"):
        if not part:
            continue
        if part.isdigit() or len(part) > 64 or re.fullmatch(r"[0-9a-fA-F-]{24,}", part):
            parts.append("{id}")
        else:
            parts.append(part[:64])
    return "/" + "/".join(parts)


def _safe_label(value: str) -> str:
    label = str(value).replace("/", ".")
    label = re.sub(r"[^A-Za-z0-9_.{}?-]", "_", label)
    return re.sub(r"\.{2,}", ".", label).strip("._")[:120] or "unknown"


def _safe_detail(detail: dict[str, Any] | None) -> dict[str, Any]:
    if not detail:
        return {}
    return {
        str(key)[:40]: str(value)[:80]
        for key, value in detail.items()
        if key in {"status_class", "error_code"}
    }


def _age_seconds(checked_at: str | None) -> float | None:
    if not checked_at:
        return None
    try:
        stamp = datetime.fromisoformat(checked_at)
        return round(max(0.0, (datetime.now(timezone.utc) - stamp).total_seconds()), 1)
    except (TypeError, ValueError):
        return None


health_monitor = HealthMonitor(DATABASE_URL)


class HealthMetricsMiddleware:
    """Measure request duration and active-request age without buffering bodies."""

    def __init__(self, app: Any, routes: list[Any] | None = None) -> None:
        self.app = app
        self.routes = routes if routes is not None else []

    async def __call__(self, scope: dict[str, Any], receive: Any, send: Any) -> None:
        if scope["type"] != "http":
            await self.app(scope, receive, send)
            return
        path = self._route_template(scope)
        request_id = health_monitor.begin_request(path)
        if request_id is None:
            await self.app(scope, receive, send)
            return

        started = time.monotonic()
        status_code = 500
        completed = False

        async def tracked_send(message: dict[str, Any]) -> None:
            nonlocal status_code, completed
            if message["type"] == "http.response.start":
                status_code = int(message.get("status", 500))
            await send(message)
            if message["type"] == "http.response.body" and not message.get("more_body", False) and not completed:
                completed = True
                health_monitor.finish_request(request_id, status_code=status_code, duration_s=time.monotonic() - started)

        try:
            await self.app(scope, receive, tracked_send)
        except BaseException:
            if not completed:
                completed = True
                health_monitor.finish_request(request_id, status_code=500, duration_s=time.monotonic() - started)
            raise
        finally:
            if not completed:
                health_monitor.finish_request(request_id, status_code=status_code, duration_s=time.monotonic() - started)

    def _route_template(self, scope: dict[str, Any]) -> str:
        for route in self.routes:
            try:
                match, _ = route.matches(scope.copy())
            except (AttributeError, KeyError, TypeError):
                continue
            if match == Match.FULL:
                return getattr(route, "path", "unknown")
        return "not_found"
