"""Unit tests for utils/perf_metrics.py — startup timing + runtime perf tools.

Run with:
    cd app && PYTHONPATH=src:backend python -m pytest tests/test_perf_metrics.py -v
"""
from __future__ import annotations

import sys
import time
from pathlib import Path

# Ensure app/backend is on sys.path so relative imports work without install.
_BACKEND = Path(__file__).resolve().parent.parent / "backend"
if str(_BACKEND) not in sys.path:
    sys.path.insert(0, str(_BACKEND))

import pytest
import utils.perf_metrics as pm
from utils.perf_metrics import StartupTimer


@pytest.fixture()
def timer():
    """Fresh StartupTimer per test (does not touch the global singleton)."""
    return StartupTimer()


@pytest.fixture(autouse=True)
def _reset_global_stats():
    pm.reset_slow_op_stats()
    yield
    pm.reset_slow_op_stats()


# ---------------------------------------------------------------------------
# StartupTimer
# ---------------------------------------------------------------------------


class TestStartupTimer:
    def test_measure_records_step(self, timer):
        with timer.measure("db.create_all"):
            time.sleep(0.001)
        snap = timer.snapshot()
        names = [s["name"] for s in snap["steps"]]
        assert names == ["db.create_all"]
        assert snap["steps"][0]["duration_s"] >= 0.001

    def test_snapshot_includes_gallery_stats_from_provider(self, timer):
        timer.set_gallery_stats_provider(lambda: {"images_total": 5})
        snap = timer.snapshot()
        assert snap["gallery_stats"] == {"images_total": 5}

    def test_gallery_stats_provider_failure_fails_open(self, timer):
        def _boom():
            raise RuntimeError("db unavailable")

        timer.set_gallery_stats_provider(_boom)
        snap = timer.snapshot()
        assert "error" in snap["gallery_stats"]

    def test_total_uses_finish_time(self, timer):
        timer.step("a", 0.01)
        timer.finish()
        snap = timer.snapshot()
        # total_s is wall-clock since construction (>= 0), while step_total_s
        # sums the recorded step durations.
        assert snap["total_s"] >= 0
        assert snap["step_total_s"] == pytest.approx(0.01)

    def test_report_renders_tables_with_steps(self, timer):
        timer.step("migrate.ensure_user_tags_column", 0.05)
        timer.step("clip.provider_init", 2.0)
        timer.set_gallery_stats_provider(
            lambda: {
                "images_total": 1234,
                "gallery_size_bytes": 5_368_709_120,
                "authority_term_counts": {"civitai": 100, "user": 3},
            }
        )
        timer.finish()
        report = timer.report()
        assert "migrate.ensure_user_tags_column" in report
        assert "TOTAL" in report
        # Slow flag appears for steps over threshold
        assert "⚠" in report
        # Nested stats flatten to dotted rows, bytes humanized
        assert "authority_term_counts.civitai" in report
        assert "5.0 GB" in report

    def test_report_renders_without_console_utils(self, monkeypatch, timer):
        timer.step("db.create_all", 0.01)
        timer.finish()
        # Setting the sys.modules entry to None makes "from ... import" fail.
        monkeypatch.setitem(sys.modules, "atelierai.civitai.console_utils", None)
        report = timer.report()
        assert "db.create_all" in report  # plain fallback still renders

    def test_provider_status_roundtrip(self, timer):
        timer.set_provider_status("clip", "local-ready")
        assert timer.snapshot()["providers"] == {"clip": "local-ready"}

    def test_reset_clears_steps(self, timer):
        timer.step("a", 0.01)
        timer.reset()
        assert timer.snapshot()["steps"] == []


# ---------------------------------------------------------------------------
# Runtime instrumentation
# ---------------------------------------------------------------------------


class TestRuntimeInstrumentation:
    def test_timed_block_records_slow_op_stats(self):
        with pm.timed_block("op.test"):
            time.sleep(0.001)
        stats = pm.get_slow_op_stats()
        assert stats["op.test"]["count"] == 1
        assert stats["op.test"]["total_s"] >= 0.001

    def test_timed_block_count_detail(self, capsys):
        items = [1, 2, 3]
        with pm.timed_block("op.with_count", count=lambda: items):
            pass
        out = capsys.readouterr().out
        assert "op.with_count" in out
        assert "n=3" in out

    def test_perf_print_emits_line(self, capsys):
        pm.perf_print("op.external", 0.123, detail="rows=42")
        out = capsys.readouterr().out
        assert "[PERF] op.external: 0.123s" in out
        assert "rows=42" in out

    def test_perf_logged_decorator_sync(self, capsys):
        @pm.perf_logged("op.decorated")
        def work(n):
            return list(range(n))

        result = work(5)
        assert result == [0, 1, 2, 3, 4]
        out = capsys.readouterr().out
        assert "[PERF] op.decorated:" in out
        assert pm.get_slow_op_stats()["op.decorated"]["count"] == 1

    def test_perf_logged_bare_form(self, capsys):
        @pm.perf_logged
        def work():
            return "done"

        assert work() == "done"
        assert "[PERF]" in capsys.readouterr().out

    def test_perf_logged_async(self, capsys):
        import asyncio

        @pm.perf_logged("op.async")
        async def work():
            await asyncio.sleep(0)
            return "ok"

        assert asyncio.run(work()) == "ok"
        out = capsys.readouterr().out
        assert "[PERF] op.async:" in out

    def test_perf_slow_only_records_stats(self, capsys):
        @pm.perf_slow("op.quiet")
        def work():
            return 1

        assert work() == 1
        assert capsys.readouterr().out == ""  # no per-call output
        assert pm.get_slow_op_stats()["op.quiet"]["count"] == 1

    def test_perf_logged_emits_on_exception(self, capsys):
        @pm.perf_logged("op.fails")
        def work():
            raise ValueError("boom")

        with pytest.raises(ValueError):
            work()
        out = capsys.readouterr().out
        assert "[PERF] op.fails:" in out  # duration still recorded

    def test_reset_slow_op_stats(self):
        with pm.timed_block("op.temporary"):
            pass
        pm.reset_slow_op_stats()
        assert pm.get_slow_op_stats() == {}


# ---------------------------------------------------------------------------
# Table rendering helpers
# ---------------------------------------------------------------------------


class TestTableRendering:
    def test_render_table_auto_widths(self):
        table = pm._render_table(
            ["metric", "value"], [["images_total", "1234"], ["x", "1"]]
        )
        lines = table.splitlines()
        # Header + separator + 2 rows, no DEBUG diagnostics
        assert len(lines) == 4
        assert "metric" in lines[0] and "value" in lines[0]
        assert "images_total" in lines[2]
        assert "DEBUG" not in table

    def test_render_table_plain_fallback(self):
        table = pm._render_table_plain(["a", "b"], [["1", "2"]])
        assert "a" in table and "1" in table

    def test_flatten_nested_dicts(self):
        rows = pm._flatten_stats_rows(
            {"authority_term_counts": {"civitai": 10}, "images_total": 5}
        )
        assert ["authority_term_counts.civitai", "10"] in rows
        assert ["images_total", "5"] in rows

    def test_humanize_bytes(self):
        assert pm._humanize_bytes(1024) == "1.0 KB"
        assert pm._humanize_bytes(5_368_709_120) == "5.0 GB"
        assert pm._humanize_bytes(500) == "500 B"

    def test_unicode_rows_render_without_error(self):
        table = pm._render_table(
            ["名前", "値"], [["ギャラリー画像", "123"], ["コンセプト", "45"]]
        )
        assert "ギャラリー画像" in table
