# ── Memory ───────────────────────────────────────────────────────────────────
# 📄 docs: app/docs/plans/CIVITAI_ENVELOPE_RETENTION_DESIGN.md
# ──────────────────────────────────────────────────────────────────────────────
"""Drive and monitor the CivitAI evidence-envelope backfill.

A thin client for ``POST /api/civitai/backfill/envelopes`` and the task
API under ``/api/tasks``. Uses only the standard library.

    python scripts/envelope_backfill.py start [--limit N] [--cache-only]
    python scripts/envelope_backfill.py status [TASK_ID]
    python scripts/envelope_backfill.py cancel [TASK_ID]
    python scripts/envelope_backfill.py resume [TASK_ID]

``start`` queues a job and follows it until it finishes. Press Ctrl+C to
request cancellation through the API and wait for the job to stop; the
job only halts at its next image boundary, so already-written envelopes
are kept. To detach and leave the job running, see its id on the first
line of output and check on it later with ``status``.

Resume is safe because the job skips images whose sidecar already has a
``normalized`` section, so a new job only visits work still outstanding.

State lives in a small JSON file (``--state-file``) so ``resume`` works in
a later terminal session. Backfill tasks are held in server memory, so a
server restart forgets them: ``resume`` then starts a fresh job, which is
still correct for the reason above.
"""

from __future__ import annotations

import argparse
import json
import sys
import time
import urllib.error
import urllib.request
from pathlib import Path

DEFAULT_BASE_URL = "http://127.0.0.1:8000"
DEFAULT_STATE_FILE = Path(__file__).resolve().parent.parent / "data" / "envelope_backfill_state.json"
POLL_SECONDS = 2.0
TERMINAL_STATUSES = {"completed", "failed", "cancelled"}
SUMMARY_KEYS = (
    "processed",
    "sections_created",
    "sections_skipped_existing",
    "endpoints_upserted",
    "no_sidecar",
    "failures",
)


class ApiError(RuntimeError):
    """The server rejected a request."""


def _request(method: str, url: str, body: dict | None = None, timeout: float = 30.0):
    data = json.dumps(body).encode() if body is not None else None
    req = urllib.request.Request(
        url, data=data, method=method, headers={"Content-Type": "application/json"}
    )
    try:
        with urllib.request.urlopen(req, timeout=timeout) as resp:
            return json.loads(resp.read().decode() or "null")
    except urllib.error.HTTPError as exc:
        detail = exc.read().decode(errors="replace")[:300]
        raise ApiError(f"HTTP {exc.code} from {method} {url}: {detail}") from None
    except urllib.error.URLError as exc:
        raise ApiError(
            f"could not reach {url} ({exc.reason}); is the server running?"
        ) from None


def start_job(
    base_url: str,
    limit: int | None,
    fetch_live: bool,
    after_image_id: int | None = None,
) -> dict:
    body: dict = {"limit": limit, "fetch_live": fetch_live}
    if after_image_id is not None:
        body["after_image_id"] = after_image_id
    return _request(
        "POST", f"{base_url}/api/civitai/backfill/envelopes", body
    )["task"]


def get_task(base_url: str, task_id: str) -> dict:
    return _request("GET", f"{base_url}/api/tasks/{task_id}")


def cancel_task(base_url: str, task_id: str) -> dict:
    return _request("POST", f"{base_url}/api/tasks/{task_id}/cancel")


def find_latest_task(base_url: str) -> dict | None:
    """Newest envelope-backfill task the server still remembers, if any."""
    tasks = _request("GET", f"{base_url}/api/tasks/?limit=100")
    if not isinstance(tasks, list):
        return None
    matching = [t for t in tasks if t.get("kind") == "civitai-envelope-backfill"]
    return max(matching, key=lambda t: t.get("created_at", "")) if matching else None


# ── State file ──────────────────────────────────────────────────────────────


def load_state(path: Path) -> dict:
    try:
        return json.loads(path.read_text())
    except (OSError, json.JSONDecodeError):
        return {}


def save_state(path: Path, state: dict) -> None:
    path.parent.mkdir(parents=True, exist_ok=True)
    tmp = path.with_suffix(path.suffix + ".tmp")
    tmp.write_text(json.dumps(state, indent=2) + "\n")
    tmp.replace(path)


def resolve_task_id(base_url: str, state_path: Path, explicit: str | None) -> str:
    if explicit:
        return explicit
    task_id = load_state(state_path).get("task_id")
    if task_id:
        try:
            get_task(base_url, task_id)
            return task_id
        except ApiError:
            print("Remembered task is no longer known to the server; looking for a newer one.")
    latest = find_latest_task(base_url)
    if latest:
        return latest["id"]
    raise ApiError("no envelope-backfill task found; pass a task id or run `start`.")


# ── Reporting ───────────────────────────────────────────────────────────────


def summary_of(task: dict) -> dict:
    """Running totals, falling back to the final result then to counters."""
    summary = (task.get("metadata") or {}).get("summary")
    if not summary:
        summary = task.get("result") or {}
    counters = task.get("counters") or {}
    return {key: summary.get(key, counters.get(key, 0)) or 0 for key in SUMMARY_KEYS}


def print_report(task: dict, base_url: str) -> None:
    current = task.get("progress_current") or 0
    total = task.get("progress_total") or 0
    pct = f"{100 * current / total:5.1f}%" if total else "   n/a"
    line = (
        f"\r{task.get('status', '?'):<10} {pct}  {current:>7}/{total:<7} "
        f"created={summary_of(task)['sections_created']:<6}"
        f"skipped={summary_of(task)['sections_skipped_existing']:<6}"
        f"failures={summary_of(task)['failures']:<4}"
    )
    sys.stdout.write(line.ljust(100))
    sys.stdout.flush()
    if task.get("status") in TERMINAL_STATUSES:
        sys.stdout.write("\n")


def print_final(task: dict, base_url: str) -> None:
    summary = summary_of(task)
    print()
    print(f"Task {task['id']}: {task.get('status')}  ({task.get('message') or ''})")
    if task.get("error"):
        print(f"  error: {task['error']}")
    print("  created:            ", summary["sections_created"])
    print("  skipped (covered):  ", summary["sections_skipped_existing"])
    print("  no sidecar yet:     ", summary["no_sidecar"])
    print("  endpoints upserted: ", summary["endpoints_upserted"])
    print("  failures:           ", summary["failures"])
    print(f"  details: GET {base_url}/api/tasks/{task['id']}")
    if summary["failures"] and task.get("recent_errors"):
        print("  recent errors:")
        for err in task["recent_errors"][:5]:
            print(f"    - {err}")


def print_resume_hint(task: dict) -> None:
    """After a cancel, say how much was left unvisited."""
    if task.get("status") != "cancelled":
        return
    remaining = (task.get("progress_total") or 0) - (task.get("progress_current") or 0)
    if remaining <= 0:
        return
    print(f"\nAbout {remaining} images were not visited. To continue: python scripts/envelope_backfill.py resume")


# ── Commands ────────────────────────────────────────────────────────────────


def cmd_start(args) -> int:
    state_path = Path(args.state_file)
    existing = load_state(state_path)
    if existing.get("task_id"):
        try:
            prior = get_task(args.base_url, existing["task_id"])
            if prior.get("status") not in TERMINAL_STATUSES:
                print(
                    f"A backfill is already running ({prior['id']}, "
                    f"{prior.get('status')}). Use `status` or `cancel`."
                )
                return 1
        except ApiError:
            pass

    task = start_job(args.base_url, args.limit, not args.cache_only)
    save_state(
        state_path,
        {
            "task_id": task["id"],
            "fetch_live": not args.cache_only,
            "limit": args.limit,
            "base_url": args.base_url,
        },
    )
    print(f"Queued backfill task {task['id']}  ({task.get('message') or ''})")
    return follow(args.base_url, task["id"])


def follow(base_url: str, task_id: str) -> int:
    """Poll until the task finishes. Ctrl+C cancels the job via the API."""
    stopping = False
    while True:
        # Ctrl+C can land during the request as well as during the sleep, so
        # both are intercepted; otherwise a stray interrupt would leave the
        # job running on the server with nothing watching it.
        interrupted = False
        task = None
        try:
            task = get_task(base_url, task_id)
        except ApiError as exc:
            print(f"\nLost contact with the task: {exc}")
            return 1
        except KeyboardInterrupt:
            interrupted = True

        if task is not None:
            print_report(task, base_url)
            if task.get("status") in TERMINAL_STATUSES:
                print_final(task, base_url)
                print_resume_hint(task)
                return 0 if task.get("status") == "completed" else 2

        if not interrupted:
            try:
                time.sleep(POLL_SECONDS)
            except KeyboardInterrupt:
                interrupted = True

        if interrupted:
            if stopping:
                # Already stopping; a second press just ends this client.
                print("\nLeaving the client; the job will stop at its next image.")
                return 130
            # Request cancellation and keep polling until the job settles.
            print("\nCancelling; waiting for the current image to finish...")
            print("(Ctrl+C again to stop waiting and exit.)")
            try:
                cancel_task(base_url, task_id)
            except ApiError as exc:
                print(f"Cancellation request failed: {exc}", file=sys.stderr)
                return 1
            stopping = True


def cmd_status(args) -> int:
    task_id = resolve_task_id(args.base_url, Path(args.state_file), args.task_id)
    task = get_task(args.base_url, task_id)
    print_report(task, args.base_url)
    if task.get("status") not in TERMINAL_STATUSES:
        print()
    print_final(task, args.base_url)
    return 0


def cmd_cancel(args) -> int:
    task_id = resolve_task_id(args.base_url, Path(args.state_file), args.task_id)
    before = get_task(args.base_url, task_id)
    if before.get("status") in TERMINAL_STATUSES:
        print(f"Task {task_id} already finished ({before.get('status')}).")
        print_final(before, args.base_url)
        return 0
    cancel_task(args.base_url, task_id)
    print("Cancellation requested; waiting for the current image to finish...")
    # Cancellation is cooperative: the job stops at its next image boundary.
    for _ in range(int(60 / POLL_SECONDS) + 1):
        task = get_task(args.base_url, task_id)
        if task.get("status") in TERMINAL_STATUSES:
            break
        time.sleep(POLL_SECONDS)
    print_final(task, args.base_url)
    return 0


def cmd_resume(args) -> int:
    state_path = Path(args.state_file)
    state = load_state(state_path) or {}
    task_id = resolve_task_id(args.base_url, state_path, args.task_id)
    task = get_task(args.base_url, task_id)
    if task.get("status") not in TERMINAL_STATUSES:
        print(f"Task {task_id} is still {task.get('status')}; nothing to resume.")
        return 1

    # Fetch mode carries over from the job being resumed, so a cache-only run
    # does not silently switch to live network fetching. --cache-only can be
    # passed to force it; there is deliberately no flag to force live.
    if args.cache_only:
        fetch_live = False
    elif state.get("task_id") == task_id and "fetch_live" in state:
        fetch_live = bool(state["fetch_live"])
    else:
        fetch_live = bool((task.get("metadata") or {}).get("fetch_live", True))

    # Continue just past the last image the previous job visited, so finished
    # work is not re-read. Without a recorded position (older task record),
    # fall back to starting from the beginning.
    metadata = task.get("metadata") or {}
    after_image_id = metadata.get("last_image_id")
    if not after_image_id:
        after_image_id = None
        print(
            "Note: the previous task did not record its position; "
            "resuming from the first image (covered ones are skipped quickly)."
        )

    # --limit means "this many more images" on resume, so the whole original
    # range is not replayed when the user gives the same number again.
    limit = args.limit
    if after_image_id is not None and args.limit is not None:
        visited = task.get("progress_current") or 0
        remaining = args.limit - visited
        if remaining <= 0:
            # Never fall through to an unlimited run: with no limit the job
            # would cover the entire library.
            print(
                f"Task {task_id} already visited all {visited} images in its "
                f"range. Pass a larger --limit to continue further."
            )
            return 1
        limit = remaining

    task = start_job(args.base_url, limit, fetch_live, after_image_id)
    save_state(
        state_path,
        {
            "task_id": task["id"],
            "fetch_live": fetch_live,
            "limit": args.limit,
            "base_url": args.base_url,
            "previous_task_id": task_id,
        },
    )
    print(
        f"Queued continuation task {task['id']} (previous: {task_id}, "
        f"mode: {'live' if fetch_live else 'cache-only'})"
    )
    return follow(args.base_url, task["id"])


def main(argv: list[str] | None = None) -> int:
    parser = argparse.ArgumentParser(description=__doc__.split("\n\n")[0])
    parser.add_argument(
        "--base-url", default=DEFAULT_BASE_URL, help="AtelierAI server base URL"
    )
    parser.add_argument(
        "--state-file",
        default=str(DEFAULT_STATE_FILE),
        help="Where the current task id is remembered",
    )
    sub = parser.add_subparsers(dest="command", required=True)

    p_start = sub.add_parser("start", help="Queue a backfill and follow it")
    p_start.add_argument("--limit", type=int, help="Process at most N images")
    p_start.add_argument(
        "--cache-only",
        action="store_true",
        help="Only use already-cached API responses; no network requests",
    )
    p_start.set_defaults(func=cmd_start)

    for name, func in (
        ("status", cmd_status),
        ("cancel", cmd_cancel),
        ("resume", cmd_resume),
    ):
        p = sub.add_parser(name)
        p.add_argument("task_id", nargs="?", help="Defaults to the remembered task")
        if name == "resume":
            p.add_argument("--limit", type=int, help="Process at most N more images")
            p.add_argument(
                "--cache-only",
                action="store_true",
                help="Force cache-only for this continuation",
            )
        p.set_defaults(func=func)

    args = parser.parse_args(argv)
    try:
        if args.command == "start" and args.limit is not None and args.limit <= 0:
            parser.error("--limit must be greater than 0")
        return args.func(args)
    except ApiError as exc:
        print(f"error: {exc}", file=sys.stderr)
        return 1
    except KeyboardInterrupt:
        return 130


if __name__ == "__main__":
    raise SystemExit(main())
