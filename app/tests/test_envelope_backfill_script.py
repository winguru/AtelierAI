# ── Memory ───────────────────────────────────────────────────────────────────
# 📄 docs: app/docs/plans/CIVITAI_ENVELOPE_RETENTION_DESIGN.md
# ──────────────────────────────────────────────────────────────────────────────
"""Tests for scripts/envelope_backfill.py — cancel/resume behaviour.

These pin the three things that made `resume` misleading before:

- it continues just past the last image the previous job visited, instead
  of restarting from the first image and re-reading every covered sidecar;
- it carries the previous job's fetch mode, so a cache-only run never
  silently switches to live network fetching;
- `--limit` means "this many more images", and an exhausted limit refuses
  to run rather than falling through to an unlimited whole-library job.

No server is needed: the API calls are replaced with canned responses.
"""

from __future__ import annotations

import sys
from pathlib import Path

import pytest

_APP = Path(__file__).resolve().parent.parent
for p in (_APP / "backend", _APP / "src", _APP / "scripts"):
    if str(p) not in sys.path:
        sys.path.insert(0, str(p))

import envelope_backfill as eb

BASE = "http://127.0.0.1:8000"


def _cancelled(**overrides) -> dict:
    """A cancelled task record as the server returns it."""
    task = {
        "id": "aaaa00000001",
        "kind": "civitai-envelope-backfill",
        "status": "cancelled",
        "progress_current": 6005,
        "progress_total": 20000,
        "metadata": {"fetch_live": False, "last_image_id": 6703},
        "result": None,
    }
    task.update(overrides)
    return task


@pytest.fixture()
def api(monkeypatch, tmp_path):
    """Record what the script sends to the server and answer from a stub."""
    calls: list[tuple[str, str, object]] = []
    state = {"tasks": {"aaaa00000001": _cancelled()}}

    def request(method, path, body=None):
        calls.append((method, path, body))
        if method == "POST" and path.endswith("/backfill/envelopes"):
            new_id = f"bbbb0000{len(calls):04d}"
            state["tasks"][new_id] = {
                "id": new_id,
                "status": "completed",
                "progress_current": 0,
                "progress_total": 0,
                "metadata": {},
            }
            return {"message": "queued", "task": state["tasks"][new_id]}
        if method == "POST" and path.endswith("/cancel"):
            return state["tasks"][path.rsplit("/", 2)[-2]]
        return state["tasks"][path.rsplit("/", 1)[-1]]

    monkeypatch.setattr(eb, "_request", request)
    monkeypatch.setattr(eb, "follow", lambda base_url, task_id: 0)
    state_file = tmp_path / "state.json"
    state["calls"] = calls
    state["state_file"] = state_file
    return state


class TestResume:
    def test_continues_past_the_last_visited_image(self, api):
        eb.save_state(api["state_file"], {"task_id": "aaaa00000001"})
        assert eb.main(["--state-file", str(api["state_file"]), "resume"]) == 0

        posted = [b for m, p, b in api["calls"] if m == "POST" and b]
        assert len(posted) == 1
        assert posted[0]["after_image_id"] == 6703

    def test_carries_over_cache_only_mode(self, api, capsys):
        """A bare `resume` of a cache-only job must not fetch live."""
        eb.save_state(api["state_file"], {"task_id": "aaaa00000001"})
        eb.main(["--state-file", str(api["state_file"]), "resume"])

        posted = [b for m, p, b in api["calls"] if m == "POST" and b]
        assert posted[0]["fetch_live"] is False
        assert "mode: cache-only" in capsys.readouterr().out

    def test_carries_over_mode_from_task_metadata_without_state(self, api):
        """No state file: fall back to the task record, not to a live run."""
        rc = eb.main(
            ["--state-file", str(api["state_file"]), "resume", "aaaa00000001"]
        )
        assert rc == 0
        posted = [b for m, p, b in api["calls"] if m == "POST" and b]
        assert posted[0]["fetch_live"] is False

    def test_limit_means_this_many_more_images(self, api):
        """`resume --limit 20000` on a job that stopped at 6005 visits 13995."""
        eb.main(
            [
                "--state-file", str(api["state_file"]),
                "resume", "aaaa00000001", "--limit", "20000",
            ]
        )
        posted = [b for m, p, b in api["calls"] if m == "POST" and b]
        assert posted[0]["limit"] == 13995

    def test_exhausted_limit_refuses_instead_of_running_unlimited(self, api):
        rc = eb.main(
            [
                "--state-file", str(api["state_file"]),
                "resume", "aaaa00000001", "--limit", "6000",
            ]
        )
        assert rc == 1
        # Nothing was queued — the dangerous outcome would be a POST with
        # limit=None, which covers the whole library.
        assert not [c for c in api["calls"] if c[0] == "POST" and c[2]]

    def test_refuses_while_previous_job_is_still_running(self, api):
        api["tasks"]["aaaa00000001"] = _cancelled(status="running")
        rc = eb.main(
            ["--state-file", str(api["state_file"]), "resume", "aaaa00000001"]
        )
        assert rc == 1
        assert not [c for c in api["calls"] if c[0] == "POST"]

    def test_without_recorded_position_it_starts_from_the_beginning(self, api, capsys):
        """Task records from before this change have no last_image_id."""
        api["tasks"]["aaaa00000001"] = _cancelled(
            metadata={"fetch_live": True}, progress_current=0
        )
        rc = eb.main(
            ["--state-file", str(api["state_file"]), "resume", "aaaa00000001"]
        )
        assert rc == 0
        posted = [b for m, p, b in api["calls"] if m == "POST" and b]
        assert "after_image_id" not in posted[0]
        assert "did not record its position" in capsys.readouterr().out


class TestStartJob:
    def test_omits_after_image_id_when_not_resuming(self, monkeypatch):
        sent = []
        monkeypatch.setattr(
            eb, "_request", lambda m, p, b=None: sent.append(b) or {"task": {"id": "x"}}
        )
        eb.start_job(BASE, 10, True)
        assert sent == [{"limit": 10, "fetch_live": True}]

    def test_sends_after_image_id_when_given(self, monkeypatch):
        sent = []
        monkeypatch.setattr(
            eb, "_request", lambda m, p, b=None: sent.append(b) or {"task": {"id": "x"}}
        )
        eb.start_job(BASE, None, False, after_image_id=6703)
        assert sent[0]["after_image_id"] == 6703


class TestFollow:
    def _run_with_interrupt(self, monkeypatch, interrupt_on: int) -> int:
        """Drive follow(), raising KeyboardInterrupt on the Nth call."""
        polls = {"n": 0}

        def get_task(base_url, task_id):
            polls["n"] += 1
            if polls["n"] == interrupt_on:
                raise KeyboardInterrupt
            if polls["n"] > 3:
                return {"id": "t", "status": "cancelled", "progress_current": 0,
                        "progress_total": 10, "metadata": {}}
            return {"id": "t", "status": "running", "progress_current": 1,
                    "progress_total": 10, "metadata": {}}

        cancelled = []
        monkeypatch.setattr(eb, "get_task", get_task)
        monkeypatch.setattr(eb, "cancel_task", lambda *a: cancelled.append(a))
        monkeypatch.setattr(eb.time, "sleep", lambda s: None)
        monkeypatch.setattr(eb, "print_final", lambda *a: None)
        monkeypatch.setattr(eb, "print_resume_hint", lambda *a: None)
        rc = eb.follow(BASE, "t")
        return cancelled, rc

    def test_interrupt_during_sleep_cancels_the_job(self, monkeypatch):
        cancelled, rc = self._run_with_interrupt(monkeypatch, interrupt_on=2)
        assert len(cancelled) == 1
        assert rc == 2  # settled as cancelled

    def test_interrupt_during_the_poll_also_cancels_the_job(self, monkeypatch):
        """A Ctrl+C landing inside the HTTP request must not be swallowed."""
        cancelled, rc = self._run_with_interrupt(monkeypatch, interrupt_on=1)
        assert len(cancelled) == 1
        assert rc == 2

    def test_no_interrupt_leaves_the_job_alone(self, monkeypatch):
        def get_task(base_url, task_id):
            return {"id": "t", "status": "completed", "progress_current": 10,
                    "progress_total": 10, "metadata": {}}

        cancelled = []
        monkeypatch.setattr(eb, "get_task", get_task)
        monkeypatch.setattr(eb, "cancel_task", lambda *a: cancelled.append(a))
        monkeypatch.setattr(eb, "print_final", lambda *a: None)
        monkeypatch.setattr(eb, "print_resume_hint", lambda *a: None)
        assert eb.follow(BASE, "t") == 0
        assert cancelled == []


class TestReporting:
    def test_prefers_live_totals_over_the_result(self):
        task = {
            "status": "cancelled",
            "metadata": {"summary": {"sections_created": 5}},
            "result": None,
        }
        assert eb.summary_of(task)["sections_created"] == 5

    def test_falls_back_to_counters(self):
        task = {"status": "running", "counters": {"failures": 3}}
        assert eb.summary_of(task)["failures"] == 3
