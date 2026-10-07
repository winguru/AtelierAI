# ── Memory ───────────────────────────────────────────────────────────────────
# 📄 docs: app/docs/memories/backend-startup.md
# 📄 docs: app/docs/memories/performance-metrics.md
# ──────────────────────────────────────────────────────────────────────────────
"""Lightweight performance metrics for startup and runtime hot paths.

Two layers:

1. **Startup timing** — ``startup_timer`` records every lifespan step
   (schema check, each migration, CLIP init, …) and prints a compact
   report at the end of startup.  Timings are also kept in memory and
   exposed via ``GET /api/utilities/startup-metrics``.

2. **Runtime instrumentation** — ``perf_logged`` / ``timed_block`` /
   ``perf_print`` wrap potentially problematic functions so their
   durations land in the log (``atelierai.perf`` logger) and optionally
   the console.  Slow-call accounting (``perf_slow``) counts calls and
   cumulative time per named operation, surfaced in the startup report
   and the metrics endpoint — a cheap way to find hot paths without a
   profiler.

Everything is opt-in-by-default-cheap: instrumentation calls are a few
attribute reads and a ``perf_counter`` when disabled, so leaving them in
production code paths carries no measurable cost.

Env knobs (read once at import):

- ``ATELIER_PERF_CONSOLE`` — also ``print()`` runtime perf lines to
  stdout (default ``true``; startup keeps existing print behaviour).
- ``ATELIER_PERF_LOG`` — emit runtime perf lines to the
  ``atelierai.perf`` logger at INFO (default ``true``).
- ``ATELIER_PERF_THRESHOLD`` — float seconds; blocks slower than this
  are flagged with a ``⚠`` in output (default ``0.5``).
"""

from __future__ import annotations

import io
import logging
import os
import threading
import time
from collections.abc import Callable, Generator
from contextlib import contextmanager, redirect_stdout
from functools import wraps
from typing import Any

__all__ = [
    "get_last_startup_metrics",
    "get_slow_op_stats",
    "perf_logged",
    "perf_print",
    "perf_slow",
    "record_startup_phase",
    "reset_slow_op_stats",
    "set_gallery_stats_provider",
    "set_provider_status",
    "startup_timer",
    "timed_block",
]


logger = logging.getLogger("atelierai.perf")


def _env_flag(name: str, default: bool) -> bool:
    value = os.getenv(name)
    if value is None:
        return default
    return value.strip().lower() in {"1", "true", "yes", "on"}


def _env_float(name: str, default: float) -> float:
    value = os.getenv(name)
    if value is None:
        return default
    try:
        return float(value.strip())
    except (TypeError, ValueError):
        return default


# Runtime perf output knobs (read once; cheap to consult).
PERF_CONSOLE: bool = _env_flag("ATELIER_PERF_CONSOLE", True)
PERF_LOG: bool = _env_flag("ATELIER_PERF_LOG", True)
PERF_THRESHOLD: float = _env_float("ATELIER_PERF_THRESHOLD", 0.5)

# Console table rendering (atelierai.civitai.console_utils) — display-width
# aware auto column sizing.  Fail-open: falls back to plain formatting when
# console_utils / wcwidth are unavailable.
PERF_TABLE_WIDTH: float = _env_float("ATELIER_PERF_TABLE_WIDTH", 100.0)


# ---------------------------------------------------------------------------
# Startup timer
# ---------------------------------------------------------------------------

class StartupTimer:
    """Accumulates named startup step durations and renders a report.

    Thread-safe by simple lock; startup is effectively single-threaded
    for the steps we measure, but the CLIP warm-up thread records its
    own duration concurrently in some flows.
    """

    def __init__(self) -> None:
        self._lock = threading.Lock()
        self._steps: list[tuple[str, float]] = []
        self._t_start: float = time.perf_counter()
        self._t_end: float | None = None
        self._phase: str | None = None
        self._phase_t0: float = 0.0
        self._gallery_stats_provider: Callable[[], dict[str, Any]] | None = None
        self._provider_status: dict[str, str] = {}

    # -- step recording ------------------------------------------------------

    def step(self, name: str, duration: float) -> None:
        """Record a completed step duration (seconds)."""
        with self._lock:
            self._steps.append((name, float(duration)))

    @contextmanager
    def measure(self, name: str) -> Generator[None, None, None]:
        """Time a startup step::

            with startup_timer.measure("clip init"):
                ...
        """
        t0 = time.perf_counter()
        try:
            yield
        finally:
            self.step(name, time.perf_counter() - t0)

    # -- phase tracking ------------------------------------------------------

    def begin_phase(self, phase: str) -> None:
        with self._lock:
            self._phase = phase
            self._phase_t0 = time.perf_counter()

    def end_phase(self) -> tuple[str, float] | None:
        with self._lock:
            if self._phase is None:
                return None
            phase = self._phase
            duration = time.perf_counter() - self._phase_t0
            self._phase = None
            return phase, duration

    # -- reporting -----------------------------------------------------------

    def snapshot(self) -> dict[str, Any]:
        """Return a JSON-serialisable snapshot of startup timings."""
        with self._lock:
            steps = list(self._steps)
            t_start = self._t_start
            t_end = self._t_end
            provider_status = dict(self._provider_status)
            stats_provider = self._gallery_stats_provider
        total = (t_end - t_start) if t_end is not None else (time.perf_counter() - t_start)
        step_total = sum(d for _, d in steps)
        gallery_stats: dict[str, Any] = {}
        if stats_provider is not None:
            try:
                gallery_stats = stats_provider() or {}
            except Exception as exc:  # noqa: BLE001 — reporting must fail open
                gallery_stats = {"error": str(exc)}
        return {
            "steps": [
                {"name": name, "duration_s": round(d, 4)} for name, d in steps
            ],
            "step_total_s": round(step_total, 4),
            "total_s": round(total, 4),
            "threshold_s": PERF_THRESHOLD,
            "providers": provider_status,
            "gallery_stats": gallery_stats,
        }

    def report(self) -> str:
        """Render the human-readable startup report.

        Step timings and gallery stats are rendered as auto-width console
        tables via ``atelierai.civitai.console_utils`` (Unicode display-width
        aware), with a plain-text fallback when that import is unavailable.
        """
        snap = self.snapshot()
        lines: list[str] = ["", "AtelierAI startup metrics"]

        step_rows = [
            [
                entry["name"],
                f"{entry['duration_s']:.3f}s",
                "⚠ slow" if entry["duration_s"] >= PERF_THRESHOLD else "",
            ]
            for entry in snap["steps"]
        ]
        step_rows.append(["TOTAL", f"{snap['total_s']:.3f}s", ""])
        lines.append(
            _render_table(["startup step", "duration", "notes"], step_rows)
        )

        providers = snap.get("providers") or {}
        if providers:
            lines.append("")
            lines.append(
                _render_table(
                    ["provider", "status"],
                    [[name, value] for name, value in sorted(providers.items())],
                )
            )

        gallery_stats = snap.get("gallery_stats") or {}
        if gallery_stats.get("pending"):
            lines.append("")
            lines.append("Gallery / taxonomy stats: pending (gathering in background — see /api/utilities/startup-metrics)")
        elif gallery_stats:
            lines.append("")
            lines.append("Gallery / taxonomy stats")
            lines.append(
                _render_table(
                    ["metric", "value"],
                    _flatten_stats_rows(gallery_stats),
                )
            )
        return "\n".join(lines)

    def finish(self) -> None:
        """Mark startup complete; safe to call multiple times."""
        with self._lock:
            if self._t_end is None:
                self._t_end = time.perf_counter()

    def reset(self) -> None:
        """Clear all recorded state (used by tests and dev probes)."""
        with self._lock:
            self._steps.clear()
            self._t_start = time.perf_counter()
            self._t_end = None
            self._phase = None
            self._provider_status.clear()

    # -- gallery stats (reported alongside timings) ---------------------------

    def set_gallery_stats_provider(self, provider: Callable[[], dict[str, Any]]) -> None:
        """Register a callable returning gallery/taxonomy counts.

        Called lazily at report time so the counts reflect post-migration
        state without blocking startup.
        """
        with self._lock:
            self._gallery_stats_provider = provider

    def set_provider_status(self, name: str, status: str) -> None:
        with self._lock:
            self._provider_status[name] = status

    def _render_gallery_stats(self) -> list[str]:
        provider = self._gallery_stats_provider
        if provider is None:
            return []
        try:
            stats = provider()
        except Exception as exc:  # noqa: BLE001 — reporting must fail open
            return [f"  gallery stats unavailable: {exc}"]
        lines: list[str] = []
        for key, value in stats.items():
            if isinstance(value, dict):
                sub = ", ".join(f"{k}={v}" for k, v in sorted(value.items()))
                lines.append(f"  {key}: {sub}")
            else:
                lines.append(f"  {key}: {value}")
        return lines


def record_startup_phase(phase: str, duration: float) -> None:
    """Record an externally-measured startup phase (helper for tests/probes)."""
    startup_timer.step(phase, duration)


def set_gallery_stats_provider(provider: Callable[[], dict[str, Any]]) -> None:
    """Module-level convenience for StartupTimer.set_gallery_stats_provider."""
    startup_timer.set_gallery_stats_provider(provider)


def set_provider_status(name: str, status: str) -> None:
    """Module-level convenience for StartupTimer.set_provider_status."""
    startup_timer.set_provider_status(name, status)


def get_last_startup_metrics() -> dict[str, Any]:
    """Return the last startup snapshot (same shape as the endpoint payload)."""
    snap = startup_timer.snapshot()
    snap["runtime_slow_ops"] = get_slow_op_stats()
    return snap


# ---------------------------------------------------------------------------
# Console table rendering (atelierai console_utils)
# ---------------------------------------------------------------------------

def _render_table(headers: list, rows: list) -> str:
    """Render an auto-width table via ``atelierai.civitai.console_utils``.

    ``ConsoleFormatter.print_table`` computes column widths from content
    using Unicode display widths (CJK/emoji safe) and wraps stdout, so its
    output is captured to a string here.  ``ConsoleFormatter`` construction
    prints unconditional DEBUG lines (and queries terminal size); the
    ``redirect_stdout`` capture absorbs those too.

    Falls back to plain fixed-width formatting when the import fails so
    startup reporting never breaks the server.
    """
    try:
        from atelierai.civitai.console_utils import ConsoleFormatter

        buf = io.StringIO()
        with redirect_stdout(buf):
            formatter = ConsoleFormatter(line_length=int(PERF_TABLE_WIDTH))
            formatter.print_table(list(headers), [list(row) for row in rows])
        # ConsoleFormatter prints unconditional "DEBUG:" diagnostics — drop them.
        table_lines = [
            line
            for line in buf.getvalue().splitlines()
            if line.strip() and not line.strip().startswith("DEBUG:")
        ]
        return "\n".join(table_lines)
    except Exception:  # noqa: BLE001 — cosmetic fallback
        return _render_table_plain(headers, rows)


def _render_table_plain(headers: list, rows: list) -> str:
    """Dependency-free fixed-width table fallback."""
    all_rows = [list(headers)] + [list(row) for row in rows]
    widths = [
        max(len(str(row[idx])) if idx < len(row) else 0 for row in all_rows)
        for idx in range(len(headers))
    ]
    lines = [
        "  " + "  ".join(str(cell).ljust(widths[idx]) for idx, cell in enumerate(headers)),
        "  " + "  ".join("-" * width for width in widths),
    ]
    for row in all_rows[1:]:
        lines.append(
            "  " + "  ".join(str(cell).ljust(widths[idx]) for idx, cell in enumerate(row))
        )
    return "\n".join(lines)


def _humanize_bytes(num: float) -> str:
    """Format a byte count for the stats table (e.g. ``1.2 GB``)."""
    value = float(num)
    for unit in ("B", "KB", "MB", "GB", "TB"):
        if value < 1024.0 or unit == "TB":
            return f"{int(value)} {unit}" if unit == "B" else f"{value:,.1f} {unit}"
        value /= 1024.0
    return f"{value:,.1f} TB"


def _flatten_stats_rows(stats: dict[str, Any]) -> list[list[str]]:
    """Flatten nested stats dicts into two-column (metric, value) rows."""
    rows: list[list[str]] = []
    for key in sorted(stats):
        value = stats[key]
        if isinstance(value, dict):
            for sub_key in sorted(value):
                rows.append([f"{key}.{sub_key}", f"{value[sub_key]}"])
        elif key == "gallery_size_bytes":
            rows.append([key, f"{value} ({_humanize_bytes(value)})"])
        else:
            rows.append([key, str(value)])
    return rows


startup_timer = StartupTimer()


# ---------------------------------------------------------------------------
# Runtime instrumentation
# ---------------------------------------------------------------------------

class _SlowOpStats:
    """Per-name call counts and cumulative durations for instrumented ops."""

    def __init__(self) -> None:
        self._lock = threading.Lock()
        self._stats: dict[str, list[float]] = {}  # name -> [count, total_s]

    def record(self, name: str, duration: float) -> None:
        with self._lock:
            slot = self._stats.setdefault(name, [0, 0.0])
            slot[0] += 1
            slot[1] += duration

    def snapshot(self) -> dict[str, dict[str, float]]:
        with self._lock:
            return {
                name: {"count": int(c), "total_s": round(t, 4)}
                for name, (c, t) in self._stats.items()
            }

    def reset(self) -> None:
        with self._lock:
            self._stats.clear()


_slow_op_stats = _SlowOpStats()


def reset_slow_op_stats() -> None:
    _slow_op_stats.reset()


def get_slow_op_stats() -> dict[str, dict[str, float]]:
    return _slow_op_stats.snapshot()


def _fmt_item_count(value: Any) -> str:
    if value is None:
        return "skip"
    try:
        return str(len(value))
    except TypeError:
        return "?"


def _emit(name: str, duration: float, detail: str = "") -> None:
    """Central emit point for one perf line (console + logger)."""
    flag = "  ⚠ slow" if duration >= PERF_THRESHOLD else ""
    suffix = f"  {detail}" if detail else ""
    line = f"[PERF] {name}: {duration:.3f}s{flag}{suffix}"
    if PERF_LOG:
        logger.info("%s", line)
    if PERF_CONSOLE:
        print(line, flush=True)


def perf_print(name: str, duration: float, detail: str = "") -> None:
    """Emit a perf line for an externally-computed duration."""
    _emit(name, duration, detail)


@contextmanager
def timed_block(
    name: str,
    *,
    detail: Callable[[], str] | None = None,
    count: Callable[[], Any] | None = None,
) -> Generator[None, None, None]:
    """Time a block; emits one ``[PERF]`` line on exit.

    ``detail``/``count`` are lazy callables evaluated after the block so
    row counts etc. can be included without computing them eagerly.
    """
    t0 = time.perf_counter()
    try:
        yield
    finally:
        duration = time.perf_counter() - t0
        _slow_op_stats.record(name, duration)
        detail_str = ""
        if detail is not None:
            try:
                detail_str = detail() or ""
            except Exception:  # noqa: BLE001 — never fail the wrapped block
                detail_str = ""
        if count is not None:
            try:
                detail_str = _join_detail(detail_str, f"n={_fmt_item_count(count())}")
            except Exception:  # noqa: BLE001
                pass
        _emit(name, duration, detail_str)


def _join_detail(*parts: str) -> str:
    return "  ".join(p for p in parts if p)


def perf_logged(
    name: str | None = None,
    *,
    detail: str | None = None,
) -> Callable:
    """Decorator emitting one ``[PERF]`` line per call (with call stats).

    Usage::

        @perf_logged("images.query_display_items")
        def load(...): ...

        @perf_logged  # bare form — name defaults to module.QualName
        def load(...): ...
    """
    # Support bare @perf_logged usage (no parentheses).
    if callable(name):
        return perf_logged(detail=detail)(name)

    def decorator(fn: Callable) -> Callable:
        import inspect

        op_name = name or f"{fn.__module__}.{fn.__qualname__}"
        is_async = inspect.iscoroutinefunction(fn)

        if is_async:

            @wraps(fn)
            async def async_wrapper(*args, **kwargs):
                t0 = time.perf_counter()
                try:
                    return await fn(*args, **kwargs)
                finally:
                    duration = time.perf_counter() - t0
                    _slow_op_stats.record(op_name, duration)
                    _emit(op_name, duration, detail or "")

            return async_wrapper

        @wraps(fn)
        def wrapper(*args, **kwargs):
            t0 = time.perf_counter()
            try:
                result = fn(*args, **kwargs)
            finally:
                duration = time.perf_counter() - t0
                _slow_op_stats.record(op_name, duration)
                _emit(op_name, duration, detail or "")
            return result

        return wrapper

    return decorator


def perf_slow(name: str | None = None) -> Callable:
    """Decorator that only records stats (no per-call output).

    Use for high-frequency calls where per-call logging would be noisy;
    aggregated totals still surface via ``get_slow_op_stats()``.
    """
    if callable(name):
        return perf_slow()(name)

    def decorator(fn: Callable) -> Callable:
        op_name = name or f"{fn.__module__}.{fn.__qualname__}"

        @wraps(fn)
        def wrapper(*args, **kwargs):
            t0 = time.perf_counter()
            try:
                return fn(*args, **kwargs)
            finally:
                _slow_op_stats.record(op_name, time.perf_counter() - t0)

        return wrapper

    return decorator
