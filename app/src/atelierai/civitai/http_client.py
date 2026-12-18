# ── Memory ───────────────────────────────────────────────────────────────────
# 📄 docs: app/docs/memories/civitai-integration.md
# ──────────────────────────────────────────────────────────────────────────────
from __future__ import annotations

import os
import queue as _queue_module
import random
import socket
import struct
import tempfile
import threading
import time
from datetime import datetime, timezone
from concurrent.futures import Future
from enum import Enum
from pathlib import Path
from typing import Any, Callable, Mapping, Optional
from urllib.parse import urlparse
from uuid import uuid4

import requests
import urllib3.util.connection as urllib3_conn
from requests import PreparedRequest, Response
from requests.adapters import HTTPAdapter

from .transport_log import record_transport_event


# ---------------------------------------------------------------------------
# DNS fallback helpers
# ---------------------------------------------------------------------------
# On macOS the system resolver (getaddrinfo) can fail even when the network
# is healthy – see the "homenet.local" search-domain wedge bug.  We keep a
# tiny UDP-based A-record resolver so that CivitAI traffic keeps working
# when the system resolver is down.
# ---------------------------------------------------------------------------

_DNS_FALLBACK_SERVERS = ("8.8.8.8", "1.1.1.1")
_DNS_FALLBACK_TTL = 300  # seconds to cache resolved IPs


def _udp_resolve_a(hostname: str, dns_server: str, timeout: float = 3.0) -> list[str]:
    """Resolve *hostname* via a single UDP A-record query to *dns_server*."""
    txid = b"\xab\xcd"
    header = txid + b"\x01\x00\x00\x01\x00\x00\x00\x00\x00\x00"
    question = b""
    for label in hostname.split("."):
        question += struct.pack("B", len(label)) + label.encode()
    question += b"\x00\x00\x01\x00\x01"
    with socket.socket(socket.AF_INET, socket.SOCK_DGRAM) as s:
        s.settimeout(timeout)
        s.sendto(header + question, (dns_server, 53))
        data, _ = s.recvfrom(4096)
    # Parse answer section
    idx = 12
    while data[idx] != 0:
        idx += data[idx] + 1
    idx += 5  # null + qtype(2) + qclass(2)
    answers: list[str] = []
    ancount = struct.unpack(">H", data[6:8])[0]
    for _ in range(ancount):
        if data[idx] & 0xC0 == 0xC0:
            idx += 2
        else:
            while data[idx] != 0:
                idx += data[idx] + 1
            idx += 1
        rtype = struct.unpack(">H", data[idx : idx + 2])[0]
        idx += 8  # type(2) + class(2) + ttl(4)
        rdlen = struct.unpack(">H", data[idx : idx + 2])[0]
        idx += 2
        if rtype == 1 and rdlen == 4:
            answers.append(".".join(str(b) for b in data[idx : idx + 4]))
        idx += rdlen
    return answers


_dns_cache: dict[str, tuple[float, list[str]]] = {}
_dns_cache_lock = threading.Lock()


def _resolve_with_fallback(hostname: str) -> list[str] | None:
    """Return cached IPs, or resolve via UDP fallback, or *None*."""
    now = time.time()
    with _dns_cache_lock:
        entry = _dns_cache.get(hostname)
        if entry and now < entry[0]:
            return entry[1]
    for ns in _DNS_FALLBACK_SERVERS:
        try:
            ips = _udp_resolve_a(hostname, ns)
            if ips:
                with _dns_cache_lock:
                    _dns_cache[hostname] = (now + _DNS_FALLBACK_TTL, ips)
                return ips
        except Exception:
            continue
    return None


class _DnsFallbackAdapter(HTTPAdapter):
    """HTTPAdapter that retries with manual DNS resolution on getaddrinfo failure."""

    def send(
        self,
        request: PreparedRequest,
        stream: bool = False,
        timeout: float | tuple[float, float] | tuple[float, None] | None = None,
        verify: bool | str = True,
        cert: bytes | str | tuple[bytes | str, bytes | str] | None = None,
        proxies: Mapping[str, str] | None = None,
    ) -> Response:
        try:
            return super().send(
                request,
                stream=stream,
                timeout=timeout,
                verify=verify,
                cert=cert,
                proxies=proxies,
            )
        except requests.ConnectionError as exc:
            # Only intercept DNS-resolution failures
            if "Failed to resolve" not in str(
                exc
            ) and "nodename nor servname" not in str(exc):
                raise
            from urllib3.util import parse_url

            request_url = request.url
            if request_url is None:
                raise
            parsed = parse_url(request_url)
            host = parsed.host
            if not host:
                raise
            ips = _resolve_with_fallback(host)
            if not ips:
                raise
            # Patch urllib3's create_connection for this one call
            original = urllib3_conn.create_connection
            resolved_host = ips[0]

            def _patched_create_connection(address, *args, **kw):
                dest_host, dest_port = address
                if dest_host == host:
                    return original((resolved_host, dest_port), *args, **kw)
                return original(address, *args, **kw)

            urllib3_conn.create_connection = _patched_create_connection
            try:
                # Set Host header so SNI / virtual-hosting works
                request.headers.setdefault("Host", host)
                return super().send(
                    request,
                    stream=stream,
                    timeout=timeout,
                    verify=verify,
                    cert=cert,
                    proxies=proxies,
                )
            finally:
                urllib3_conn.create_connection = original


# ---------------------------------------------------------------------------
# Request classification — per-type / per-FQDN / per-endpoint tracking
# ---------------------------------------------------------------------------


class RequestType(str, Enum):
    """Broad categories of CivitAI HTTP requests."""

    TRPC = "trpc"
    CDN_DOWNLOAD = "cdn_download"
    UNKNOWN = "unknown"


def _classify_request(url: str) -> tuple[RequestType, str, str]:
    """Classify *url* into ``(request_type, fqdn, endpoint)``.

    Examples::

        _classify_request("https://civitai.red/api/trpc/image.get?input=...")
        → (TRPC, "civitai.red", "image.get")

        _classify_request("https://image.civitai.com/xyz123/original=true/123")
        → (CDN_DOWNLOAD, "image.civitai.com", "cdn_get.image.civitai.com")

        _classify_request("https://civitai.red/api/v1/images")
        → (UNKNOWN, "civitai.red", "/api/v1/images")
    """
    parsed = urlparse(url)
    fqdn = parsed.hostname or "unknown"
    path = parsed.path or "/"

    if "/api/trpc/" in path:
        # Extract the tRPC procedure name, e.g. "image.get" from
        # "/api/trpc/image.get,input=..." or "/api/trpc/image.get"
        trpc_segment = path.split("/api/trpc/", 1)[1]
        # The procedure name ends at a comma (batch separator) or query
        # string boundary.
        endpoint = trpc_segment.split(",")[0].split("?")[0]
        return RequestType.TRPC, fqdn, endpoint

    if "cdn" in fqdn.lower() or fqdn.startswith("image."):
        # CDN path like /{uuid}/width=450/12345 — collapse to a single
        # endpoint name so per-resource paths don't pollute the TPM table.
        return RequestType.CDN_DOWNLOAD, fqdn, f"cdn_get.{fqdn}"

    return RequestType.UNKNOWN, fqdn, path


class CivitaiRequestError(RuntimeError):
    def __init__(
        self,
        message: str,
        *,
        status_code: Optional[int] = None,
        retryable: bool = False,
    ):
        super().__init__(message)
        self.status_code = status_code
        self.retryable = retryable


# Singleton reference — the consumer daemon thread needs an instance to call
# instance methods (session, headers factory).  We store the most recently
# created instance here.  There should only ever be one CivitaiHttpClient.
_SINGLETON_REF: list[Optional[CivitaiHttpClient]] = [None]


class CivitaiHttpClient:
    _GLOBAL_BACKOFF_LOCK = threading.Lock()
    _GLOBAL_BACKOFF_UNTIL = 0.0
    _GLOBAL_BACKOFF_REASON = ""

    # ── Request counting & proactive rate limiting ──────────────────────────
    _REQUEST_COUNTER_LOCK = threading.Lock()
    _REQUEST_TIMESTAMPS: list[float] = []  # monotonic timestamps
    _REQUEST_TOTAL = 0  # lifetime counter
    _THROTTLE_COUNT = 0  # how many times we proactively paused
    _RATE_LIMIT_RPM = 25  # target max requests per minute (conservative)
    _RATE_LIMIT_WINDOW = 60.0  # sliding window size in seconds
    _RATE_LIMIT_HEADROOM = 3  # stop this many requests before the ceiling
    _RATE_LIMITED_429 = 0  # lifetime 429 responses received

    # ── Per-type / per-FQDN / per-endpoint counters ─────────────────────────
    _TYPE_COUNTS: dict[RequestType, int] = {}  # total by type
    _TYPE_429_COUNTS: dict[RequestType, int] = {}  # 429s by type
    _FQDN_COUNTS: dict[str, int] = {}  # total by FQDN
    _ENDPOINT_COUNTS: dict[str, int] = {}  # total by endpoint name

    # ── Per-endpoint sliding-window timestamps for per-endpoint RPM ─────────
    _ENDPOINT_TIMESTAMPS: dict[str, list[float]] = {}  # endpoint → monotonic ts
    _FIRST_REQUEST_TIME: Optional[float] = None  # wall-clock of first request

    # ── Cache hit tracking (set by CivitaiAPI on DB cache hits) ─────────────
    _CACHE_HIT_TOTAL: int = 0  # lifetime cache hits
    _CACHE_HIT_COUNTS: dict[str, int] = {}  # per-endpoint cache hit count

    # ── Periodic console status ─────────────────────────────────────────────
    _PERIODIC_STATUS_INTERVAL: float = float(
        os.environ.get("CIVITAI_STATUS_INTERVAL", "60")
    )
    _LAST_STATUS_PRINT_TIME: Optional[float] = None  # monotonic; None = never printed

    # ── 503 / rate-at-failure tracking ──────────────────────────────────────
    _TYPE_503_COUNTS: dict[RequestType, int] = {}  # 503s by type
    _ENDPOINT_503_COUNTS: dict[str, int] = {}  # 503s by endpoint name
    _RATE_LIMITED_503: int = 0  # lifetime 503 responses received
    _LAST_RPM_AT_429: Optional[int] = None  # observed RPM when last 429 hit
    _LAST_RPM_AT_503: Optional[int] = None  # observed RPM when last 503 hit
    _LAST_429_TIME: Optional[float] = None  # wall-clock of last 429
    _LAST_503_TIME: Optional[float] = None  # wall-clock of last 503

    # ── CDN 503 flag detection (Cloudflare edge flagging) ──────────────────
    # Transport-log analysis (2026-09-05/06) showed two 503 modes:
    #   1. Morning bursts at high CDN rates (22-37+/min CDN-local) —
    #      rate-cap territory, addressed by CIVITAI_CDN_MIN_INTERVAL.
    #   2. Evening "sticky flag" mode: instant (p50 ~0.2s) 503 edge
    #      rejections at near-zero request rates that persist 20-40 min
    #      while retry probes keep the flag alive. Global rate never
    #      mattered here, and tRPC kept working while the CDN was flagged.
    # Mode 2 is handled by a CDN-scoped cooldown: N consecutive failing CDN
    # requests pause CDN downloads only (tRPC continues), with escalating
    # durations matching the observed 20-40 min flag lifetime. Only the
    # FIRST 503 of each request counts toward the streak — inner retries
    # hit the same URL, so a single dead asset must not look like N
    # distinct rejections (observed 2026-09-17: one culled filename-keyed
    # route 503ing on 3 attempts tripped the flag and paused ALL CDN
    # downloads for 300s during a 10-item sync).
    _CDN_503_CONSECUTIVE: int = 0  # failing CDN requests in a row (reset on success)
    _CDN_FLAG_STRIKE_COUNT: int = 0  # cooldown activations this session
    _CDN_FLAG_COOLDOWN_UNTIL: float = 0.0  # wall-clock epoch; past/0 = inactive
    _CDN_FLAG_REASON: str = ""
    _CDN_503_FLAG_THRESHOLD: int = int(
        os.environ.get("CIVITAI_CDN_FLAG_THRESHOLD", "3")
    )
    # Escalating cooldown schedule (seconds), indexed by strike count.
    _CDN_FLAG_COOLDOWN_SCHEDULE: tuple[float, ...] = (300.0, 600.0, 1200.0)
    # 503s slower than this are per-asset origin failures (on-demand
    # transcode timeouts), not edge rejections — excluded from flag streaks.
    _CDN_SLOW_503_ELAPSED_SECONDS: float = float(
        os.environ.get("CIVITAI_CDN_SLOW_503_SECONDS", "10.0")
    )
    # Cap on Retry-After honoring for slow 503s (seconds). The origin's
    # Retry-After: 120 targets rate-limited clients, not transcode-in-progress
    # waits — re-probing sooner lets us catch the moment the cache warms.
    _CDN_SLOW_503_RETRY_CAP_SECONDS: float = float(
        os.environ.get("CIVITAI_CDN_SLOW_503_RETRY_CAP", "15.0")
    )

    # ── 403 Cloudflare tracking ─────────────────────────────────────────────
    # CivitAI rate-limits via Cloudflare challenges (HTTP 403 with
    # "Just a moment..." body).  These are the real rate-limit signal.
    _TYPE_403_CLOUDFLARE_COUNTS: dict[RequestType, int] = {}
    _RATE_LIMITED_403_CLOUDFLARE: int = 0
    _LAST_RPM_AT_403_CF: Optional[int] = None
    _LAST_403_CF_TIME: Optional[float] = None

    # ── FIFO request queue ──────────────────────────────────────────────────
    _REQUEST_QUEUE: _queue_module.Queue = _queue_module.Queue()
    _CONSUMER_THREAD: Optional[threading.Thread] = None
    _CONSUMER_LOCK = threading.Lock()
    _TARGET_TPM: int = int(
        os.environ.get("CIVITAI_TARGET_TPM", "225")
    )
    # Maximum seconds of pacing credit the token bucket may accumulate.
    # A single anomalous stall (e.g. 5-minute timeout) would otherwise bank
    # huge burst capacity and let a future flood of fast calls overshoot the
    # target by orders of magnitude. Capping at N seconds bounds the burst
    # to N / min_interval requests. At 200 TPM (300 ms interval), a 30 s cap
    # → max 100 back-to-back requests; 60 s → max 200.
    _MAX_BURST_SECONDS: float = float(
        os.environ.get("CIVITAI_MAX_BURST_SECONDS", "30")
    )
    _QUEUE_STARTED = False

    # ── CDN download pacing ─────────────────────────────────────────────────
    # CDN (image.civitai.com) triggers 503s at high concurrency.
    # A per-download minimum interval keeps the CDN rate manageable.
    # Default 2.0s (30/min sustained): 2026-09-06 transport logs showed
    # morning 503 bursts starting at 22-37 CDN requests/min; the previous
    # 1.0s default (60/min sustained) sat well inside that zone.
    _CDN_DOWNLOAD_MIN_INTERVAL: float = float(
        os.environ.get("CIVITAI_CDN_MIN_INTERVAL", "2.0")
    )
    _NEXT_CDN_ALLOWED_TIME: Optional[float] = None  # monotonic; CDN token bucket
    # ── Last-request debug info ──────────────────────────────────────────────
    # Updated by the consumer thread after each completed request.
    # Single-threaded callers (scripts) can read this immediately after a
    # blocking API call returns — the consumer has already written it by then.
    _LAST_REQUEST_INFO: Optional[dict] = None

    def __init__(
        self,
        headers_factory: Callable[[], dict[str, str]],
        *,
        default_timeout: tuple[float, float] = (10.0, 30.0),
        download_timeout: tuple[float, float] = (10.0, 120.0),
        max_attempts: int = 4,
        backoff_base_seconds: float = 0.75,
        rate_limit_rpm: int = 25,
    ):
        self._headers_factory = headers_factory
        self._default_timeout = default_timeout
        self._download_timeout = download_timeout
        self._max_attempts = max(1, int(max_attempts))
        self._backoff_base_seconds = max(0.1, float(backoff_base_seconds))
        self._thread_local = threading.local()
        # Allow per-instance override of the class-level RPM target
        if rate_limit_rpm != self._RATE_LIMIT_RPM:
            self._RATE_LIMIT_RPM = max(1, int(rate_limit_rpm))
        # Register as the singleton so the consumer daemon can call
        # instance methods.
        _SINGLETON_REF[0] = self

    # ── FIFO request queue internals ───────────────────────────────────────

    class _RequestEnvelope:
        """Internal envelope for requests placed on the FIFO queue."""

        __slots__ = (
            "method",
            "url",
            "kwargs",
            "future",
            "request_type",
            "fqdn",
            "endpoint",
            "enqueued_at",
            "log_label",
            "best_effort",
        )

        def __init__(
            self,
            method: str,
            url: str,
            kwargs: dict[str, Any],
            future: Future,
            request_type: RequestType,
            fqdn: str,
            endpoint: str,
            log_label: str = "",
            best_effort: bool = False,
        ):
            self.method = method
            self.url = url
            self.kwargs = kwargs
            self.future = future
            self.request_type = request_type
            self.fqdn = fqdn
            self.endpoint = endpoint
            self.log_label = log_label
            self.best_effort = best_effort
            self.enqueued_at = time.monotonic()

    @classmethod
    def _ensure_consumer_started(cls) -> None:
        """Start the FIFO consumer daemon thread exactly once."""
        if cls._QUEUE_STARTED:
            return
        with cls._CONSUMER_LOCK:
            if cls._QUEUE_STARTED:
                return
            thread = threading.Thread(
                target=cls._request_consumer_loop,
                name="civitai-request-consumer",
                daemon=True,
            )
            cls._CONSUMER_THREAD = thread
            cls._QUEUE_STARTED = True
            thread.start()

    @classmethod
    def _increment_type_counter(
        cls, counter: dict, key: Any
    ) -> None:
        with cls._REQUEST_COUNTER_LOCK:
            counter[key] = counter.get(key, 0) + 1

    _NEXT_ALLOWED_TIME: Optional[float] = None  # monotonic; token-bucket pacing

    @classmethod
    def _request_consumer_loop(cls) -> None:
        """Main loop for the FIFO request consumer daemon thread.

        Dequeues one request at a time, records per-type / per-FQDN /
        per-endpoint counters, and dispatches to the singleton for execution.

        Proactive pacing enforces ``60 / _TARGET_TPM`` seconds between each
        dispatched request, keeping the combined tRPC RPM near the target.
        CDN downloads have their own separate pacing.
        """
        while True:
            try:
                envelope: CivitaiHttpClient._RequestEnvelope = (
                    cls._REQUEST_QUEUE.get()
                )
            except Exception:
                # Should never happen with stdlib Queue, but guard anyway.
                time.sleep(0.5)
                continue

            dequeued_at = time.monotonic()
            timing: dict[str, Any] = {
                "queue_wait_seconds": round(dequeued_at - envelope.enqueued_at, 4)
            }

            try:
                # Snapshot backoff state as it was when this request was
                # dequeued (the consumer waits backoff out before dispatch,
                # so post-wait state would always read inactive).
                timing["backoff_active_at_dequeue"] = cls.is_global_backoff_active()
                if timing["backoff_active_at_dequeue"]:
                    with cls._GLOBAL_BACKOFF_LOCK:
                        timing["backoff_reason"] = (
                            str(cls._GLOBAL_BACKOFF_REASON or "rate-limit") or None
                        )
                elif envelope.request_type == RequestType.CDN_DOWNLOAD:
                    # Surface the CDN flag cooldown in the transport log's
                    # backoff fields (CDN envelopes only; tRPC unaffected).
                    with cls._REQUEST_COUNTER_LOCK:
                        if time.time() < cls._CDN_FLAG_COOLDOWN_UNTIL:
                            timing["backoff_active_at_dequeue"] = True
                            timing["backoff_reason"] = (
                                str(cls._CDN_FLAG_REASON or "") or "cdn_503_flag"
                            )

                # Wait out any active global backoff (reactive — only
                # triggered after an actual 429 response).
                backoff_wait_started = time.monotonic()
                instance = cls._get_any_instance()
                if instance is not None:
                    instance._wait_for_global_backoff()
                timing["backoff_wait_seconds"] = round(
                    time.monotonic() - backoff_wait_started, 4
                )

                # Wait out any active CDN flag cooldown (CDN-scoped). Only
                # CDN downloads pause; tRPC requests dispatch normally —
                # the observed flagging targets the CDN edge, not the API host.
                cdn_flag_wait_started = time.monotonic()
                if (
                    envelope.request_type == RequestType.CDN_DOWNLOAD
                    and instance is not None
                ):
                    instance._wait_for_cdn_flag_cooldown()
                timing["cdn_flag_wait_seconds"] = round(
                    time.monotonic() - cdn_flag_wait_started, 4
                )

                # Per-type / per-FQDN / per-endpoint counters
                cls._increment_type_counter(cls._TYPE_COUNTS, envelope.request_type)
                cls._increment_type_counter(cls._FQDN_COUNTS, envelope.fqdn)
                cls._increment_type_counter(cls._ENDPOINT_COUNTS, envelope.endpoint)

                # ── Proactive API pacing (token bucket) ──────────────────
                # Maintain `_NEXT_ALLOWED_TIME` as the earliest monotonic
                # time at which the next request may dispatch. Each dispatch
                # advances it by exactly `min_interval` — never clamped to
                # `now`. This means slow calls (RTT > interval) leave
                # `_NEXT_ALLOWED_TIME` in the past, banking credit that fast
                # calls then consume by firing back-to-back with no sleep.
                # steady state regardless of per-call RTT variation.
                pacing_started = time.monotonic()
                min_interval = 60.0 / cls._TARGET_TPM
                if envelope.request_type != RequestType.CDN_DOWNLOAD:
                    with cls._REQUEST_COUNTER_LOCK:
                        now_mono = time.monotonic()
                        if cls._NEXT_ALLOWED_TIME is None:
                            # First dispatch: bucket starts with 1 credit
                            # available now — fires immediately.
                            cls._NEXT_ALLOWED_TIME = now_mono
                        else:
                            # Cap accumulated credit so a single stalled
                            # request can't bank an unbounded burst.
                            burst_floor = now_mono - cls._MAX_BURST_SECONDS
                            if cls._NEXT_ALLOWED_TIME < burst_floor:
                                cls._NEXT_ALLOWED_TIME = burst_floor
                        wait_needed = cls._NEXT_ALLOWED_TIME - now_mono
                    if wait_needed > 0:
                        cls._THROTTLE_COUNT += 1
                        time.sleep(wait_needed)
                    with cls._REQUEST_COUNTER_LOCK:
                        cls._NEXT_ALLOWED_TIME += min_interval

                # ── CDN download pacing (token bucket) ─────────────────────
                # Same token-bucket pattern as tRPC pacing above: advance
                # by `cdn_interval` per dispatch with no clamp, so slow
                # CDN downloads bank credit for subsequent faster ones.
                if envelope.request_type == RequestType.CDN_DOWNLOAD:
                    cdn_interval = cls._CDN_DOWNLOAD_MIN_INTERVAL
                    with cls._REQUEST_COUNTER_LOCK:
                        now_mono = time.monotonic()
                        if cls._NEXT_CDN_ALLOWED_TIME is None:
                            cls._NEXT_CDN_ALLOWED_TIME = now_mono
                        else:
                            burst_floor = now_mono - cls._MAX_BURST_SECONDS
                            if cls._NEXT_CDN_ALLOWED_TIME < burst_floor:
                                cls._NEXT_CDN_ALLOWED_TIME = burst_floor
                        wait_needed = cls._NEXT_CDN_ALLOWED_TIME - now_mono
                    if wait_needed > 0:
                        time.sleep(wait_needed)
                    with cls._REQUEST_COUNTER_LOCK:
                        cls._NEXT_CDN_ALLOWED_TIME += cdn_interval
                timing["pacing_wait_seconds"] = round(
                    time.monotonic() - pacing_started, 4
                )

                # Snapshot dispatch context (rate observed entering this
                # request; recorded before _record_request adds it to the
                # sliding window).
                timing["rpm_at_dispatch"] = cls._current_rpm()
                timing["queue_depth"] = cls._REQUEST_QUEUE.qsize()

                # Record in the sliding window (used for observed-rate metrics)
                cls._record_request(endpoint=envelope.endpoint)

                # Execute the actual HTTP request with retries.
                # _execute_envelope_request is an instance method (needs
                # session / headers factory), so call via the singleton.
                instance = cls._get_any_instance()
                if instance is None:
                    raise RuntimeError(
                        "CivitaiHttpClient singleton not available; "
                        "cannot execute queued request"
                    )
                response = instance._execute_envelope_request(envelope, timing=timing)
                envelope.future.set_result(response)
            except Exception as exc:
                timing["error"] = str(exc) or type(exc).__name__
                error_status = getattr(exc, "status_code", None)
                if error_status is not None:
                    timing.setdefault("final_status_code", error_status)
                if not envelope.future.done():
                    envelope.future.set_exception(exc)
            finally:
                cls._emit_transport_log(envelope, timing, dequeued_at)
                cls._REQUEST_QUEUE.task_done()

    @classmethod
    def _get_any_instance(cls) -> Optional[CivitaiHttpClient]:
        """Return the singleton instance if one exists.

        Used by the consumer thread to call instance methods like
        ``_wait_for_global_backoff()``.
        """
        return _SINGLETON_REF[0] if _SINGLETON_REF else None

    @classmethod
    def _emit_transport_log(
        cls,
        envelope: _RequestEnvelope,
        timing: dict[str, Any],
        dequeued_at: float,
    ) -> None:
        """Emit one transport-log record for a completed request.

        Called from the consumer loop's ``finally`` for every dispatched
        request (tRPC and CDN alike). Must never raise — logging failures
        are swallowed by the transport-log module itself, but we guard
        here too so a broken log sink can't take down request handling.
        """
        try:
            instance = cls._get_any_instance()
            total_duration = max(0.0, time.monotonic() - envelope.enqueued_at)
            try:
                from services.health_monitor import health_monitor

                attempts = timing.get("attempts") or []
                last_attempt = attempts[-1] if attempts else {}
                health_monitor.record_event(
                    "civitai_http",
                    f"{envelope.request_type.value}.{envelope.endpoint}",
                    float(timing.get("http_elapsed_seconds") or total_duration),
                    str(last_attempt.get("outcome") or "completed"),
                )
                health_monitor.record_event(
                    "civitai_queue",
                    envelope.request_type.value,
                    float(timing.get("queue_wait_seconds") or 0.0),
                    "completed",
                )
            except Exception:
                pass
            record_transport_event(
                {
                    "request_id": uuid4().hex[:12],
                    "timestamp": datetime.now(timezone.utc).isoformat(),
                    "request_type": envelope.request_type.value,
                    "fqdn": envelope.fqdn,
                    "endpoint": envelope.endpoint,
                    "url": envelope.url,  # sanitized by transport_log
                    "method": envelope.method,
                    "queue_wait_seconds": timing.get("queue_wait_seconds"),
                    "total_duration_seconds": round(total_duration, 4),
                    "max_attempts": instance._max_attempts if instance else None,
                    **timing,
                }
            )
        except Exception:
            pass

    def _record_cdn_503_for_flag_streak(
        self,
        *,
        envelope: "_RequestEnvelope",
        attempt_started: float,
        already_counted: bool,
        label_suffix: str,
        timing: Optional[dict[str, Any]],
    ) -> bool:
        """Feed one CDN 503 into the flag-cooldown streak; return counted-yet.

        Only the FIRST qualifying 503 of each request (envelope) counts
        toward the streak: inner retries hit the same URL, so a single
        permanently-dead asset (edge-cached fast 503 on a culled
        filename-keyed route) must not be mistaken for N distinct edge
        rejections and trip the flag alone (observed 2026-09-17: one dead
        asset tripped the flag and paused ALL CDN downloads for 300s
        during a 10-item sync — at 35 RPM, well below any rate cap).

        Slow 503s (>10s elapsed) are per-asset ORIGIN failures — CivitAI's
        on-demand transcoder timing out on raw webm assets — NOT edge
        rejections of our traffic pattern. They must not feed the "sticky
        flag" streak (observed 2026-09-08: 44% webm failure rate at
        near-zero rpm vs ~0% for mp4/images; browser traffic to the same
        assets succeeds via pre-warmed quality=90 variants).

        Best-effort envelopes (enrichment previews) never feed the streak.
        """
        if already_counted or envelope.best_effort:
            return already_counted
        elapsed = time.monotonic() - attempt_started
        if elapsed > self.__class__._CDN_SLOW_503_ELAPSED_SECONDS:
            return False
        with self.__class__._REQUEST_COUNTER_LOCK:
            self.__class__._CDN_503_CONSECUTIVE += 1
            consecutive = self.__class__._CDN_503_CONSECUTIVE
            trip = (
                consecutive >= self.__class__._CDN_503_FLAG_THRESHOLD
                and time.time() >= self.__class__._CDN_FLAG_COOLDOWN_UNTIL
            )
        if trip:
            cooldown_s = self.__class__.activate_cdn_flag_cooldown()
            if timing is not None:
                timing["cdn_flag_tripped"] = True
            print(
                f"🚩 CivitAI CDN flag suspected after "
                f"{consecutive} consecutive failing CDN requests on "
                f"{envelope.endpoint}{label_suffix}; pausing CDN downloads "
                f"for {cooldown_s:.0f}s (strike "
                f"{self.__class__._CDN_FLAG_STRIKE_COUNT}) — tRPC requests "
                f"continue\n{self.__class__._format_tpm_table()}"
            )
        return True

    def _execute_envelope_request(
        self, envelope: _RequestEnvelope, *, timing: Optional[dict[str, Any]] = None
    ) -> requests.Response:
        """Send the HTTP request described by *envelope*, with full retry logic.

        This is the core of the consumer thread — it handles retries, 429
        backoff, and server-error retries identically to the old inline
        ``request()`` method. When *timing* is provided (by the consumer
        loop), per-attempt outcomes and retry delays are recorded into it
        for the transport log.
        """
        merged_headers = {
            **self._headers_factory(),
            **(envelope.kwargs.get("headers") or {}),
        }
        request_timeout = envelope.kwargs.get("timeout") or self._default_timeout
        last_error: Optional[Exception] = None
        attempts_log: list[dict[str, Any]] = []
        http_started = time.monotonic()
        # Whether this request already contributed to the CDN 503 streak.
        # Only the first 503 per request counts: inner retries hit the same
        # URL, so one dead asset must not inflate the streak N-fold.
        counted_503_for_streak = False

        def _note_attempt(
            attempt: int,
            outcome: str,
            *,
            started: float,
            status_code: Optional[int] = None,
            rpm_at_response: Optional[int] = None,
            error: Optional[str] = None,
        ) -> None:
            if timing is None:
                return
            attempts_log.append(
                {
                    "attempt": attempt,
                    "outcome": outcome,
                    "status_code": status_code,
                    "elapsed_seconds": round(time.monotonic() - started, 4),
                    "rpm_at_response": rpm_at_response,
                    "error": error,
                }
            )

        try:
            for attempt in range(1, self._max_attempts + 1):
                attempt_started = time.monotonic()
                session = self._get_session()
                try:
                    response = session.request(
                        method=envelope.method,
                        url=envelope.url,
                        params=envelope.kwargs.get("params"),
                        headers=merged_headers,
                        timeout=request_timeout,
                        stream=envelope.kwargs.get("stream", False),
                    )
                except (requests.Timeout, requests.ConnectionError) as exc:
                    last_error = exc
                    _note_attempt(
                        attempt,
                        "transport_error",
                        started=attempt_started,
                        error=str(exc) or type(exc).__name__,
                    )
                    if attempt >= self._max_attempts:
                        raise CivitaiRequestError(
                            f"Request failed after {attempt} attempts: {exc}",
                            retryable=True,
                        ) from exc
                    time.sleep(self._retry_delay(attempt))
                    continue
                except requests.RequestException as exc:
                    raise CivitaiRequestError(str(exc), retryable=False) from exc

                if response.status_code == 429:
                    # Snapshot the observed request rate at time of 429
                    rpm_now = self.__class__._current_rpm()
                    self._increment_type_counter(
                        self.__class__._TYPE_429_COUNTS, envelope.request_type
                    )
                    with self.__class__._REQUEST_COUNTER_LOCK:
                        self.__class__._RATE_LIMITED_429 += 1
                        self.__class__._LAST_RPM_AT_429 = rpm_now
                        self.__class__._LAST_429_TIME = time.time()
                    _note_attempt(
                        attempt,
                        "http_429",
                        started=attempt_started,
                        status_code=429,
                        rpm_at_response=rpm_now,
                    )
                    retry_after_seconds = self._retry_delay(attempt, response=response)
                    enforced_wait = self.activate_global_backoff(
                        retry_after_seconds, reason="HTTP 429"
                    )
                    print(
                        f"⏳ CivitAI rate limit reached ({envelope.request_type.value} "
                        f"{envelope.endpoint}) at {rpm_now} RPM; "
                        f"enforcing global backoff for {enforced_wait:.1f}s\n"
                        f"{self.__class__._format_tpm_table()}"
                    )
                    last_error = CivitaiRequestError(
                        "CivitAI rate limit reached (HTTP 429)",
                        status_code=429,
                        retryable=True,
                    )
                    if attempt >= self._max_attempts:
                        raise last_error
                    continue

                if 500 <= response.status_code < 600:
                    last_error = CivitaiRequestError(
                        f"CivitAI server error (HTTP {response.status_code})",
                        status_code=response.status_code,
                        retryable=True,
                    )
                    _note_attempt(
                        attempt,
                        f"http_{response.status_code}",
                        started=attempt_started,
                        status_code=response.status_code,
                        rpm_at_response=(
                            self.__class__._current_rpm()
                            if response.status_code == 503
                            else None
                        ),
                    )
                    # Track 503 separately — it usually signals rate-limiting
                    # at the CDN / reverse-proxy layer rather than app-level 429.
                    if response.status_code == 503:
                        rpm_now = self.__class__._current_rpm()
                        self._increment_type_counter(
                            self.__class__._TYPE_503_COUNTS, envelope.request_type
                        )
                        self._increment_type_counter(
                            self.__class__._ENDPOINT_503_COUNTS, envelope.endpoint
                        )
                        with self.__class__._REQUEST_COUNTER_LOCK:
                            self.__class__._RATE_LIMITED_503 += 1
                            self.__class__._LAST_RPM_AT_503 = rpm_now
                            self.__class__._LAST_503_TIME = time.time()
                        _label_suffix = (
                            f" — {envelope.log_label}"
                            if envelope.log_label
                            else ""
                        )
                        print(
                            f"🚫 CivitAI 503 ({envelope.request_type.value} "
                            f"{envelope.endpoint}) at {rpm_now} RPM"
                            f"{_label_suffix}\n"
                            f"{self.__class__._format_tpm_table()}"
                        )
                        # ── CDN flag detection ─────────────────────────
                        # Count consecutive FAILING CDN requests. Once the
                        # threshold is reached (and no cooldown is already
                        # running), trip a CDN-scoped cooldown. Only the
                        # first 503 of each request counts — inner retries
                        # hit the same URL, so a single permanently-dead
                        # asset (edge-cached fast 503 on a culled
                        # filename-keyed route) must not be mistaken for N
                        # distinct edge rejections and trip the flag alone.
                        #
                        # Slow 503s (>10s elapsed) are per-asset ORIGIN
                        # failures — CivitAI's on-demand transcoder timing
                        # out on raw webm assets — NOT edge rejections of
                        # our traffic pattern. They must not feed the
                        # "sticky flag" streak (observed 2026-09-08: 44%
                        # webm failure rate at near-zero rpm vs ~0% for
                        # mp4/images; browser traffic to the same assets
                        # succeeds via pre-warmed quality=90 variants).
                        if (
                            envelope.request_type == RequestType.CDN_DOWNLOAD
                            and not counted_503_for_streak
                            and not envelope.best_effort
                        ):
                            _slow_503 = (
                                attempt_started is not None
                                and (
                                    time.monotonic() - attempt_started
                                    > self.__class__._CDN_SLOW_503_ELAPSED_SECONDS
                                )
                            )
                            if not _slow_503:
                                counted_503_for_streak = True
                                trip = False
                                consecutive = 0
                                with self.__class__._REQUEST_COUNTER_LOCK:
                                    self.__class__._CDN_503_CONSECUTIVE += 1
                                    consecutive = self.__class__._CDN_503_CONSECUTIVE
                                    trip = (
                                        consecutive
                                        >= self.__class__._CDN_503_FLAG_THRESHOLD
                                        and time.time()
                                        >= self.__class__._CDN_FLAG_COOLDOWN_UNTIL
                                    )
                                if trip:
                                    cooldown_s = (
                                        self.__class__.activate_cdn_flag_cooldown()
                                    )
                                    if timing is not None:
                                        timing["cdn_flag_tripped"] = True
                                    print(
                                        f"🚩 CivitAI CDN flag suspected after "
                                        f"{consecutive} consecutive failing CDN "
                                        f"requests on {envelope.endpoint}"
                                        f"{_label_suffix}; pausing CDN "
                                        f"downloads for {cooldown_s:.0f}s "
                                        f"(strike {self.__class__._CDN_FLAG_STRIKE_COUNT}) "
                                        f"— tRPC requests continue\n"
                                        f"{self.__class__._format_tpm_table()}"
                                    )
                    if attempt >= self._max_attempts:
                        raise last_error
                    # While the CDN flag cooldown is active, stop probing —
                    # retry hammering a flagged host keeps the flag alive
                    # (observed 20+ min 503 streaks at near-zero rates).
                    if (
                        response.status_code == 503
                        and envelope.request_type == RequestType.CDN_DOWNLOAD
                        and self.__class__.is_cdn_flag_active()
                    ):
                        if timing is not None:
                            timing["cdn_flag_abort"] = True
                        raise last_error
                    time.sleep(self._retry_delay(attempt, response=response))
                    continue

                if response.status_code >= 400:
                    body_excerpt = ""
                    try:
                        body_excerpt = response.text[:240].strip()
                    except Exception:
                        body_excerpt = ""

                    # ── Detect Cloudflare challenge (403) ────────────────────
                    # CivitAI rate-limits via Cloudflare "Just a moment..." pages.
                    # Track these as rate-limit events so they appear in metrics.
                    if response.status_code == 403 and "Just a moment" in body_excerpt:
                        rpm_now = self.__class__._current_rpm()
                        _note_attempt(
                            attempt,
                            "http_403_cloudflare",
                            started=attempt_started,
                            status_code=403,
                            rpm_at_response=rpm_now,
                        )
                        self._increment_type_counter(
                            self.__class__._TYPE_403_CLOUDFLARE_COUNTS,
                            envelope.request_type,
                        )
                        with self.__class__._REQUEST_COUNTER_LOCK:
                            self.__class__._RATE_LIMITED_403_CLOUDFLARE += 1
                            self.__class__._LAST_RPM_AT_403_CF = rpm_now
                            self.__class__._LAST_403_CF_TIME = time.time()
                        backoff = self.activate_global_backoff(
                            90.0, reason="HTTP 403 (Cloudflare)"
                        )
                        print(
                            f"🚫 CivitAI 403 Cloudflare "
                            f"({envelope.request_type.value} {envelope.endpoint}) "
                            f"at {rpm_now} RPM; "
                            f"pausing all requests for {backoff:.0f}s\n"
                            f"{self.__class__._format_tpm_table()}"
                        )

                    detail = f"CivitAI request failed with HTTP {response.status_code}"
                    if body_excerpt:
                        detail = f"{detail}: {body_excerpt}"
                    _note_attempt(
                        attempt,
                        "http_error",
                        started=attempt_started,
                        status_code=response.status_code,
                    )
                    raise CivitaiRequestError(
                        detail,
                        status_code=response.status_code,
                        retryable=False,
                    )

                # Record metadata for debug consumers (e.g. verbose script flags).
                _note_attempt(
                    attempt,
                    "success",
                    started=attempt_started,
                    status_code=response.status_code,
                )
                # Successful CDN request: reset the consecutive-503 streak.
                # If the flag cooldown has expired and this probe succeeded,
                # escalation resets too (next trip starts at the base cooldown).
                if envelope.request_type == RequestType.CDN_DOWNLOAD:
                    with self.__class__._REQUEST_COUNTER_LOCK:
                        if (
                            self.__class__._CDN_FLAG_STRIKE_COUNT > 0
                            and time.time()
                            >= self.__class__._CDN_FLAG_COOLDOWN_UNTIL
                        ):
                            self.__class__._CDN_FLAG_STRIKE_COUNT = 0
                            self.__class__._CDN_FLAG_REASON = ""
                        self.__class__._CDN_503_CONSECUTIVE = 0
                try:
                    base_url = (response.url or envelope.url).split("?")[0]
                    self.__class__._LAST_REQUEST_INFO = {
                        "url": base_url,
                        "status_code": response.status_code,
                        "content_length": len(response.content),
                        "elapsed_seconds": (
                            response.elapsed.total_seconds()
                            if response.elapsed is not None
                            else None
                        ),
                        "queue_wait_seconds": (
                            timing.get("queue_wait_seconds") if timing else None
                        ),
                        "endpoint": envelope.endpoint,
                    }
                except Exception:
                    pass

                return response

            if isinstance(last_error, CivitaiRequestError):
                raise last_error
            raise CivitaiRequestError("CivitAI request failed", retryable=False)
        finally:
            if timing is not None:
                timing["attempts"] = attempts_log
                timing["attempts_used"] = len(attempts_log)
                timing["http_elapsed_seconds"] = round(
                    time.monotonic() - http_started, 4
                )

    # ── Request metrics ────────────────────────────────────────────────────

    @classmethod
    def get_last_request_info(cls) -> Optional[dict]:
        """Return metadata for the most recently completed HTTP request.

        Keys: url (base, no query string), status_code, content_length (bytes),
        elapsed_seconds (HTTP round-trip), queue_wait_seconds (time spent in
        the FIFO queue before dispatch), endpoint (tRPC/REST name).
        Returns None if no request has completed yet.
        """
        return cls._LAST_REQUEST_INFO

    @classmethod
    def get_request_metrics(cls) -> dict[str, Any]:
        """Return a snapshot of request-counting metrics.

        Keys:
            rpm_window: requests in the last 60 s sliding window
            observed_rps: observed requests-per-second (rpm_window / window)
            rpm_limit: configured RPM ceiling (informational — not enforced)
            total_requests: lifetime request count
            throttle_count: number of proactive pacing pauses applied
            rate_limited_429: number of HTTP 429 responses received
            rate_limited_503: number of HTTP 503 responses received
            rate_limited_403_cloudflare: number of Cloudflare 403 challenges received
            last_rpm_at_429: RPM in sliding window when last 429 hit (or None)
            last_rpm_at_503: RPM in sliding window when last 503 hit (or None)
            last_rpm_at_403_cf: RPM when last Cloudflare 403 hit (or None)
            last_429_time: wall-clock time of last 429 (or None)
            last_503_time: wall-clock time of last 503 (or None)
            last_403_cf_time: wall-clock time of last Cloudflare 403 (or None)
            backoff_active: whether a global backoff is currently active
            backoff_remaining_seconds: seconds remaining in current backoff
            queue_depth: number of requests waiting in the FIFO queue
            target_tpm: configured target transactions-per-minute for tRPC requests
            consumer_alive: whether the FIFO consumer thread is running
            type_counts: lifetime requests broken down by RequestType
            type_429_counts: 429 responses broken down by RequestType
            type_503_counts: 503 responses broken down by RequestType
            type_403_cloudflare_counts: Cloudflare 403 challenges by RequestType
            fqdn_counts: lifetime requests broken down by FQDN
            endpoint_counts: lifetime requests broken down by endpoint name
            endpoint_503_counts: 503 responses broken down by endpoint name
            cdn_503_consecutive: current consecutive-CDN-503 streak length
            cdn_flag_active: whether a CDN flag cooldown is currently active
            cdn_flag_remaining_seconds: seconds remaining in the CDN flag cooldown
            cdn_flag_strikes: number of CDN flag cooldowns activated this session
        """
        now = time.time()
        with cls._REQUEST_COUNTER_LOCK:
            window_start = now - cls._RATE_LIMIT_WINDOW
            rpm_window = sum(
                1 for ts in cls._REQUEST_TIMESTAMPS if ts >= window_start
            )
            total = cls._REQUEST_TOTAL
            throttles = cls._THROTTLE_COUNT
            limited = cls._RATE_LIMITED_429
            rpm_limit = cls._RATE_LIMIT_RPM
            type_counts = dict(cls._TYPE_COUNTS)
            type_429_counts = dict(cls._TYPE_429_COUNTS)
            fqdn_counts = dict(cls._FQDN_COUNTS)
            endpoint_counts = dict(cls._ENDPOINT_COUNTS)

        consumer_thread = cls._CONSUMER_THREAD
        consumer_alive = (
            consumer_thread is not None and consumer_thread.is_alive()
        )

        with cls._REQUEST_COUNTER_LOCK:
            rate_limited_503 = cls._RATE_LIMITED_503
            last_rpm_429 = cls._LAST_RPM_AT_429
            last_rpm_503 = cls._LAST_RPM_AT_503
            last_429_time = cls._LAST_429_TIME
            last_503_time = cls._LAST_503_TIME
            type_503_counts = dict(cls._TYPE_503_COUNTS)
            rate_limited_403_cf = cls._RATE_LIMITED_403_CLOUDFLARE
            last_rpm_403_cf = cls._LAST_RPM_AT_403_CF
            last_403_cf_time = cls._LAST_403_CF_TIME
            type_403_cf_counts = dict(cls._TYPE_403_CLOUDFLARE_COUNTS)
            cdn_min_interval = cls._CDN_DOWNLOAD_MIN_INTERVAL
            endpoint_503_counts = dict(cls._ENDPOINT_503_COUNTS)
            cdn_503_consecutive = cls._CDN_503_CONSECUTIVE
            cdn_flag_strikes = cls._CDN_FLAG_STRIKE_COUNT
            cdn_flag_until = float(cls._CDN_FLAG_COOLDOWN_UNTIL or 0.0)

        # CDN flag cooldown state — derived from the raw snapshot above
        # (the is_* classmethods take the counter lock, so they must not
        # be called while it is held).
        now_wall = time.time()
        cdn_flag_active = cdn_flag_until > now_wall
        cdn_flag_remaining = round(max(0.0, cdn_flag_until - now_wall), 1)

        # Observed requests-per-second (across the sliding window)
        observed_rps = round(rpm_window / cls._RATE_LIMIT_WINDOW, 2) if rpm_window else 0.0

        # Per-endpoint RPM and session stats
        tpm_breakdown = cls._build_tpm_breakdown()

        return {
            "rpm_window": rpm_window,
            "observed_rps": observed_rps,
            "rpm_limit": rpm_limit,
            "total_requests": total,
            "throttle_count": throttles,
            "rate_limited_429": limited,
            "rate_limited_503": rate_limited_503,
            "rate_limited_403_cloudflare": rate_limited_403_cf,
            "last_rpm_at_429": last_rpm_429,
            "last_rpm_at_503": last_rpm_503,
            "last_rpm_at_403_cf": last_rpm_403_cf,
            "last_429_time": last_429_time,
            "last_503_time": last_503_time,
            "last_403_cf_time": last_403_cf_time,
            "backoff_active": cls.is_global_backoff_active(),
            "backoff_remaining_seconds": round(
                cls.get_global_backoff_remaining_seconds(), 1
            ),
            "queue_depth": cls._REQUEST_QUEUE.qsize(),
            "target_tpm": cls._TARGET_TPM,
            "min_interval": round(60.0 / cls._TARGET_TPM, 3),
            "consumer_alive": consumer_alive,
            "type_counts": {
                rt.value: type_counts.get(rt, 0) for rt in RequestType
            },
            "type_429_counts": {
                rt.value: type_429_counts.get(rt, 0) for rt in RequestType
            },
            "type_503_counts": {
                rt.value: type_503_counts.get(rt, 0) for rt in RequestType
            },
            "type_403_cloudflare_counts": {
                rt.value: type_403_cf_counts.get(rt, 0) for rt in RequestType
            },
            "cdn_min_interval": cdn_min_interval,
            "endpoint_503_counts": endpoint_503_counts,
            "cdn_503_consecutive": cdn_503_consecutive,
            "cdn_flag_active": cdn_flag_active,
            "cdn_flag_remaining_seconds": cdn_flag_remaining,
            "cdn_flag_strikes": cdn_flag_strikes,
            "fqdn_counts": fqdn_counts,
            "endpoint_counts": endpoint_counts,
            "tpm_breakdown": tpm_breakdown,
        }

    @classmethod
    def _record_request(cls, endpoint: Optional[str] = None) -> None:
        """Record an outgoing request in the sliding window."""
        now = time.time()
        now_mono = time.monotonic()
        should_print_status = False
        with cls._REQUEST_COUNTER_LOCK:
            if cls._FIRST_REQUEST_TIME is None:
                cls._FIRST_REQUEST_TIME = now
            cls._REQUEST_TIMESTAMPS.append(now)
            cls._REQUEST_TOTAL += 1
            # Prune timestamps older than the window to keep the list bounded
            window_start = now - cls._RATE_LIMIT_WINDOW
            cls._REQUEST_TIMESTAMPS = [
                ts for ts in cls._REQUEST_TIMESTAMPS if ts >= window_start
            ]
            # Per-endpoint sliding window for per-endpoint RPM
            if endpoint:
                ep_ts = cls._ENDPOINT_TIMESTAMPS.setdefault(endpoint, [])
                ep_ts.append(now)
                cls._ENDPOINT_TIMESTAMPS[endpoint] = [
                    ts for ts in ep_ts if ts >= window_start
                ]
            # ── Periodic status table ────────────────────────────────────
            # Print a status table every N seconds while requests are active.
            # _LAST_STATUS_PRINT_TIME is None until the first print, so the
            # first table appears at exactly N seconds from session start.
            if cls._PERIODIC_STATUS_INTERVAL > 0:
                last_print = cls._LAST_STATUS_PRINT_TIME
                elapsed = now_mono - last_print if last_print is not None else 0.0
                # For the very first check, anchor to session age instead
                # of the uninitialized sentinel.
                if last_print is None and cls._FIRST_REQUEST_TIME:
                    session_age = now - cls._FIRST_REQUEST_TIME
                    if session_age >= cls._PERIODIC_STATUS_INTERVAL:
                        cls._LAST_STATUS_PRINT_TIME = now_mono
                        should_print_status = True
                elif last_print is not None and elapsed >= cls._PERIODIC_STATUS_INTERVAL:
                    cls._LAST_STATUS_PRINT_TIME = now_mono
                    should_print_status = True
        if should_print_status:
            print(f"\n{cls._format_tpm_table()}")

    @classmethod
    def _current_rpm(cls) -> int:
        """Return the number of requests in the current sliding window."""
        now = time.time()
        with cls._REQUEST_COUNTER_LOCK:
            window_start = now - cls._RATE_LIMIT_WINDOW
            return sum(1 for ts in cls._REQUEST_TIMESTAMPS if ts >= window_start)

    @classmethod
    def record_cache_hit(cls, endpoint: str) -> None:
        """Record a cache hit for an endpoint (called by CivitaiAPI on DB cache hits).

        These are NOT counted in TPM / RPM calculations — they represent
        responses served from the local DB cache without making any HTTP request.
        """
        with cls._REQUEST_COUNTER_LOCK:
            cls._CACHE_HIT_TOTAL += 1
            cls._CACHE_HIT_COUNTS[endpoint] = (
                cls._CACHE_HIT_COUNTS.get(endpoint, 0) + 1
            )

    @classmethod
    def _build_tpm_breakdown(cls) -> dict[str, Any]:
        """Build a dict with per-endpoint RPM, aggregate RPM, and session stats.

        Returns::
            {
                "aggregate_rpm": int,       # 60s sliding-window RPM across all endpoints
                "endpoints": {name: {"60s_rpm": int, "total": int,
                                     "cached": int, "503s": int}},
                                            # per-endpoint detail (top 10 by RPM)
                "session_total": int,        # lifetime request count
                "session_duration_s": float, # seconds since first request
                "session_avg_tpm": float,    # lifetime average TPM
                "session_cached": int,       # total cache hits
                "session_503s": int,         # total 503 responses received
            }
        """
        now = time.time()
        with cls._REQUEST_COUNTER_LOCK:
            window_start = now - cls._RATE_LIMIT_WINDOW
            aggregate = sum(
                1 for ts in cls._REQUEST_TIMESTAMPS if ts >= window_start
            )
            total = cls._REQUEST_TOTAL
            first_time = cls._FIRST_REQUEST_TIME
            endpoint_totals = dict(cls._ENDPOINT_COUNTS)
            endpoint_503_counts = dict(cls._ENDPOINT_503_COUNTS)
            endpoint_503s_total = sum(endpoint_503_counts.values())
            cache_counts = dict(cls._CACHE_HIT_COUNTS)
            cache_total = cls._CACHE_HIT_TOTAL
            # Per-endpoint 60s window RPM from per-endpoint sliding windows.
            # Include endpoints with active requests, cache hits, or 503s.
            ep_detail: dict[str, dict[str, int]] = {}
            for ep_name, ep_ts in cls._ENDPOINT_TIMESTAMPS.items():
                rpm_60s = sum(1 for ts in ep_ts if ts >= window_start)
                ep_cached = cache_counts.get(ep_name, 0)
                ep_503s = endpoint_503_counts.get(ep_name, 0)
                if rpm_60s > 0 or ep_cached > 0 or ep_503s > 0:
                    ep_detail[ep_name] = {
                        "60s_rpm": rpm_60s,
                        "total": endpoint_totals.get(ep_name, 0),
                        "cached": ep_cached,
                        "503s": ep_503s,
                    }
            # Also include endpoints that were purely cache-served (no HTTP
            # requests).  These won't appear in _ENDPOINT_TIMESTAMPS at all.
            for ep_name, ep_cached in cache_counts.items():
                if ep_name not in ep_detail and ep_cached > 0:
                    ep_detail[ep_name] = {
                        "60s_rpm": 0,
                        "total": 0,
                        "cached": ep_cached,
                        "503s": endpoint_503_counts.get(ep_name, 0),
                    }
            # Endpoints with 503s but no recent activity or cache hits still
            # surface — a recently flagged CDN endpoint matters even at 0 RPM.
            for ep_name, ep_503s in endpoint_503_counts.items():
                if ep_name not in ep_detail and ep_503s > 0:
                    ep_detail[ep_name] = {
                        "60s_rpm": 0,
                        "total": endpoint_totals.get(ep_name, 0),
                        "cached": cache_counts.get(ep_name, 0),
                        "503s": ep_503s,
                    }

        duration_s = 0.0
        avg_tpm = 0.0
        if first_time is not None:
            duration_s = now - first_time
            if duration_s > 0:
                avg_tpm = round(total / (duration_s / 60.0), 1)

        # Top 10 endpoints by 60s RPM (descending), then by cached count
        top_eps = dict(
            sorted(
                ep_detail.items(),
                key=lambda item: (
                    item[1]["60s_rpm"],
                    item[1]["cached"],
                    item[1].get("503s", 0),
                ),
                reverse=True,
            )[:10]
        )

        return {
            "aggregate_rpm": aggregate,
            "endpoints": top_eps,
            "session_total": total,
            "session_duration_s": round(duration_s, 1),
            "session_avg_tpm": avg_tpm,
            "session_cached": cache_total,
            "session_503s": endpoint_503s_total,
        }

    @classmethod
    def _format_tpm_summary(cls) -> str:
        """Format a human-readable TPM summary for log messages."""
        breakdown = cls._build_tpm_breakdown()
        parts = [f"aggregate {breakdown['aggregate_rpm']} RPM"]
        if breakdown["session_total"] > 0:
            parts.append(
                f"session: {breakdown['session_total']} req "
                f"in {breakdown['session_duration_s']:.0f}s "
                f"(avg {breakdown['session_avg_tpm']:.1f} TPM)"
            )
        ep_items = breakdown.get("endpoints")
        if ep_items:
            ep_str = ", ".join(
                f"{name}={detail['60s_rpm']}" for name, detail in ep_items.items()
            )
            parts.append(f"per-endpoint: [{ep_str}]")
        return " | ".join(parts)

    @classmethod
    def _format_tpm_table(cls) -> str:
        """Format endpoint stats as a readable table for backoff log messages.

        Columns: API Endpoint | Cached | 503s | Total Reqs | Total Time | RPM | 60s RPM
        Rows: one per active endpoint (top 10 by 60s RPM) + Total Aggregate.

        Uses console_utils helpers for Unicode-aware display width.
        """
        from atelierai.civitai.console_utils import (
            pad_to_width,
            rpad_to_width,
            truncate_to_width,
        )

        breakdown = cls._build_tpm_breakdown()
        session_total = breakdown["session_total"]
        session_cached = breakdown["session_cached"]
        session_503s = breakdown.get("session_503s", 0)
        session_s = breakdown["session_duration_s"]
        aggregate_rpm = breakdown["aggregate_rpm"]
        ep_items = breakdown.get("endpoints", {})

        # Calculate aggregate RPM as total / (session_duration / 60)
        aggregate_lifetime_rpm = 0.0
        if session_s > 0:
            aggregate_lifetime_rpm = round(session_total / (session_s / 60.0), 1)

        # Column widths
        col_ep = 25
        col_cached = 8
        col_503 = 6
        col_n = 11
        col_t = 11
        col_rpm = 8
        col_60rpm = 9

        headers = [
            pad_to_width("API Endpoint", col_ep),
            rpad_to_width("Cached", col_cached),
            rpad_to_width("503s", col_503),
            rpad_to_width("Total Reqs", col_n),
            rpad_to_width("Total Time", col_t),
            rpad_to_width("RPM", col_rpm),
            rpad_to_width("60s RPM", col_60rpm),
        ]
        header_line = " ".join(headers)
        sep = "─" * len(header_line)

        lines = [sep, header_line, sep]

        for ep_name, detail in ep_items.items():
            ep_total = detail["total"]
            ep_cached = detail.get("cached", 0)
            ep_503s = detail.get("503s", 0)
            rpm_60s = detail["60s_rpm"]
            # Per-endpoint session time is the global session time
            ep_session_rpm = 0.0
            if session_s > 0:
                ep_session_rpm = round(ep_total / (session_s / 60.0), 1)
            # Truncate long endpoint names (CDN paths)
            display_name = truncate_to_width(ep_name, col_ep)
            lines.append(
                " ".join([
                    pad_to_width(display_name, col_ep),
                    rpad_to_width(str(ep_cached), col_cached),
                    rpad_to_width(str(ep_503s), col_503),
                    rpad_to_width(str(ep_total), col_n),
                    rpad_to_width(f"{session_s:.0f}s", col_t),
                    rpad_to_width(str(ep_session_rpm), col_rpm),
                    rpad_to_width(str(rpm_60s), col_60rpm),
                ])
            )

        # Aggregate row
        lines.append(sep)
        lines.append(
            " ".join([
                pad_to_width("Total Aggregate", col_ep),
                rpad_to_width(str(session_cached), col_cached),
                rpad_to_width(str(session_503s), col_503),
                rpad_to_width(str(session_total), col_n),
                rpad_to_width(f"{session_s:.0f}s", col_t),
                rpad_to_width(str(aggregate_lifetime_rpm), col_rpm),
                rpad_to_width(str(aggregate_rpm), col_60rpm),
            ])
        )
        lines.append(sep)

        return "\n".join(lines)

    @classmethod
    def activate_global_backoff(
        cls, cooldown_seconds: float, *, reason: str = "rate-limit"
    ) -> float:
        cooldown = max(30.0, float(cooldown_seconds or 0.0))
        now = time.time()
        target_until = now + cooldown
        with cls._GLOBAL_BACKOFF_LOCK:
            cls._GLOBAL_BACKOFF_UNTIL = max(
                float(cls._GLOBAL_BACKOFF_UNTIL or 0.0), target_until
            )
            if reason:
                cls._GLOBAL_BACKOFF_REASON = str(reason)
            return max(0.0, cls._GLOBAL_BACKOFF_UNTIL - now)

    @classmethod
    def get_global_backoff_remaining_seconds(cls) -> float:
        with cls._GLOBAL_BACKOFF_LOCK:
            return max(0.0, float(cls._GLOBAL_BACKOFF_UNTIL or 0.0) - time.time())

    @classmethod
    def is_global_backoff_active(cls) -> bool:
        return cls.get_global_backoff_remaining_seconds() > 0.0

    def _wait_for_global_backoff(self) -> None:
        remaining = self.get_global_backoff_remaining_seconds()
        if remaining <= 0.0:
            return
        reason = ""
        with self._GLOBAL_BACKOFF_LOCK:
            reason = str(self._GLOBAL_BACKOFF_REASON or "rate-limit")
        print(
            f"⏸️  CivitAI backoff active ({reason}); waiting {remaining:.1f}s before next request..."
        )
        while remaining > 0.0:
            time.sleep(min(1.0, remaining))
            remaining = self.get_global_backoff_remaining_seconds()

    # ── CDN flag cooldown (CDN-scoped; tRPC unaffected) ────────────────

    @classmethod
    def activate_cdn_flag_cooldown(cls, *, reason: str = "cdn_503_flag") -> float:
        """Pause CDN downloads after repeated consecutive 503s.

        Escalates with each activation (300 s → 600 s → 1200 s, then capped)
        to match the observed 20-40 minute Cloudflare flag lifetime. Unlike
        ``activate_global_backoff`` this never pauses tRPC traffic and does
        not touch global backoff state.

        Returns the enforced cooldown duration in seconds.
        """
        idx = min(
            cls._CDN_FLAG_STRIKE_COUNT, len(cls._CDN_FLAG_COOLDOWN_SCHEDULE) - 1
        )
        cooldown = cls._CDN_FLAG_COOLDOWN_SCHEDULE[idx]
        now = time.time()
        with cls._REQUEST_COUNTER_LOCK:
            cls._CDN_FLAG_STRIKE_COUNT += 1
            cls._CDN_FLAG_COOLDOWN_UNTIL = now + cooldown
            cls._CDN_FLAG_REASON = str(reason or "cdn_503_flag")
        return cooldown

    @classmethod
    def get_cdn_flag_remaining_seconds(cls) -> float:
        with cls._REQUEST_COUNTER_LOCK:
            return max(
                0.0, float(cls._CDN_FLAG_COOLDOWN_UNTIL or 0.0) - time.time()
            )

    @classmethod
    def is_cdn_flag_active(cls) -> bool:
        return cls.get_cdn_flag_remaining_seconds() > 0.0

    def _wait_for_cdn_flag_cooldown(self) -> None:
        """Sleep until the CDN flag cooldown expires (CDN requests only)."""
        remaining = self.get_cdn_flag_remaining_seconds()
        if remaining <= 0.0:
            return
        with self._REQUEST_COUNTER_LOCK:
            reason = str(self._CDN_FLAG_REASON or "cdn_503_flag")
        print(
            f"🚩 CivitAI CDN flag cooldown ({reason}); holding CDN downloads "
            f"{remaining:.1f}s (tRPC requests continue)"
        )
        while remaining > 0.0:
            time.sleep(min(1.0, remaining))
            remaining = self.get_cdn_flag_remaining_seconds()

    def request(
        self,
        method: str,
        url: str,
        *,
        params: Optional[dict[str, Any]] = None,
        headers: Optional[dict[str, str]] = None,
        timeout: Optional[tuple[float, float]] = None,
        stream: bool = False,
        log_label: str = "",
        best_effort: bool = False,
    ) -> requests.Response:
        """Enqueue an HTTP request through the FIFO queue and block until done.

        The actual HTTP send happens on the consumer daemon thread, which
        enforces minimum interval pacing and sliding-window ceiling checks.
        Retries are handled entirely within the consumer thread.

        ``log_label`` is an optional human-readable context string (e.g.
        ``civitai.red/images/123 (image/jpeg, ~2.1MB)``) surfaced in 503 /
        flag console diagnostics.

        ``best_effort`` marks enrichment requests whose failure is
        non-critical (e.g. preview variant fetches). Their 503s still log
        and count toward per-endpoint stats, but do NOT feed the CDN flag
        streak — best-effort traffic must never trip a cooldown that
        pauses primary downloads.
        """
        # Early exit: if global backoff is very long, fail fast so callers
        # don't sit in the queue for ages.
        self._wait_for_global_backoff()

        # Classify the request for per-type / per-FQDN / per-endpoint tracking
        request_type, fqdn, endpoint = _classify_request(url)

        # Build the envelope
        future: Future[requests.Response] = Future()
        envelope = self._RequestEnvelope(
            method=method,
            url=url,
            kwargs={
                "params": params,
                "headers": headers,
                "timeout": timeout,
                "stream": stream,
            },
            future=future,
            request_type=request_type,
            fqdn=fqdn,
            endpoint=endpoint,
            log_label=log_label,
            best_effort=best_effort,
        )

        # Ensure the consumer daemon is running, then enqueue
        self._ensure_consumer_started()
        self._REQUEST_QUEUE.put(envelope)

        # Block until the consumer fills the future (or raises)
        return future.result()

    def request_json(
        self,
        method: str,
        url: str,
        *,
        params: Optional[dict[str, Any]] = None,
        headers: Optional[dict[str, str]] = None,
        timeout: Optional[tuple[float, float]] = None,
    ) -> Any:
        response = self.request(
            method,
            url,
            params=params,
            headers=headers,
            timeout=timeout,
            stream=False,
        )
        try:
            return response.json()
        except ValueError as exc:
            raise CivitaiRequestError(
                "CivitAI returned invalid JSON", retryable=False
            ) from exc

    def download_to_temp(
        self,
        url: str,
        *,
        output_dir: str | Path,
        prefix: str,
        suffix: str,
        headers: Optional[dict[str, str]] = None,
        timeout: Optional[tuple[float, float]] = None,
        chunk_size: int = 1024 * 1024,
        expected_size_bytes: Optional[int] = None,
        max_attempts: Optional[int] = None,
        log_label: str = "",
    ) -> Path:
        """Download ``url`` to a temp file under ``output_dir``.

        ``max_attempts`` optionally overrides ``self._max_attempts`` for the
        outer retry loop (the inner ``_send_with_retries`` loop still applies
        its own per-request retries). Upstream 5xx failures (e.g. CDN 503)
        are never retried by the outer loop: the inner loop already retried
        them with backoff and Retry-After, so re-running the whole download
        here would multiply attempts per URL and stall sync jobs behind
        dead endpoints.
        """
        output_root = Path(output_dir)
        output_root.mkdir(parents=True, exist_ok=True)
        effective_max_attempts = (
            self._max_attempts if max_attempts is None else max(1, int(max_attempts))
        )

        normalized_expected_size: Optional[int] = None
        if expected_size_bytes is not None:
            try:
                parsed_expected = int(expected_size_bytes)
            except (TypeError, ValueError):
                parsed_expected = 0
            if parsed_expected > 0:
                normalized_expected_size = parsed_expected

        for attempt in range(1, effective_max_attempts + 1):
            response: Optional[requests.Response] = None
            temp_path: Optional[Path] = None
            try:
                response = self.request(
                    "GET",
                    url,
                    headers=headers,
                    timeout=timeout or self._download_timeout,
                    stream=True,
                    log_label=log_label,
                )

                content_length_header = response.headers.get("Content-Length")
                expected_content_length: Optional[int] = None
                if content_length_header:
                    try:
                        parsed_content_length = int(content_length_header)
                    except ValueError:
                        parsed_content_length = 0
                    if parsed_content_length > 0:
                        expected_content_length = parsed_content_length

                bytes_written = 0
                with tempfile.NamedTemporaryFile(
                    mode="wb",
                    prefix=prefix,
                    suffix=suffix,
                    dir=str(output_root),
                    delete=False,
                ) as temp_file:
                    temp_path = Path(temp_file.name)
                    for chunk in response.iter_content(chunk_size=chunk_size):
                        if chunk:
                            temp_file.write(chunk)
                            bytes_written += len(chunk)

                if (
                    expected_content_length is not None
                    and bytes_written != expected_content_length
                ):
                    raise CivitaiRequestError(
                        (
                            "Downloaded byte count did not match Content-Length "
                            f"({bytes_written} != {expected_content_length})"
                        ),
                        retryable=True,
                    )

                if (
                    normalized_expected_size is not None
                    and bytes_written != normalized_expected_size
                ):
                    if (
                        expected_content_length is not None
                        and bytes_written == expected_content_length
                    ):
                        # Some CivitAI metadata payloads report stale/variant sizes.
                        # If transport-level length matches the full response, trust the
                        # completed download and allow ingest to continue.
                        print(
                            "⚠️  Declared CivitAI size differed from downloaded bytes "
                            f"({bytes_written} != {normalized_expected_size}); "
                            "using completed response size based on Content-Length."
                        )
                    else:
                        raise CivitaiRequestError(
                            (
                                "Downloaded byte count did not match declared size "
                                f"({bytes_written} != {normalized_expected_size})"
                            ),
                            retryable=True,
                        )

                return temp_path
            except CivitaiRequestError as exc:
                if temp_path is not None and temp_path.exists():
                    try:
                        temp_path.unlink()
                    except OSError:
                        pass

                status = exc.status_code
                if status is not None and 500 <= status <= 599:
                    # Inner request loop already exhausted retries for upstream
                    # 5xx (with backoff + Retry-After); do not multiply attempts.
                    raise

                if attempt >= effective_max_attempts or not exc.retryable:
                    raise

                time.sleep(self._retry_delay(attempt, response=response))
            finally:
                if response is not None:
                    response.close()

        raise CivitaiRequestError("CivitAI download failed", retryable=False)

    def _get_session(self) -> requests.Session:
        session = getattr(self._thread_local, "session", None)
        if session is None:
            session = requests.Session()
            # Mount a DNS-aware adapter that falls back to direct UDP resolution
            # when the system resolver (getaddrinfo) fails.
            session.mount("https://", _DnsFallbackAdapter())
            self._thread_local.session = session
        return session

    def _retry_delay(
        self, attempt: int, response: Optional[requests.Response] = None
    ) -> float:
        if response is not None:
            retry_after = response.headers.get("Retry-After")
            if retry_after:
                try:
                    delay = max(0.0, float(retry_after))
                    # Slow 503s (>10s elapsed) are per-asset origin transcode
                    # timeouts, not client rate-limiting. CivitAI sends
                    # Retry-After: 120 on them, but the origin keeps
                    # transcoding server-side regardless of when we re-probe
                    # — honoring it just triples wall-clock time (observed
                    # 490s downloads that were ~130s of real work). Cap the
                    # wait; instant edge 503s still honor the full header.
                    if (
                        response.status_code == 503
                        and getattr(response, "elapsed", None) is not None
                        and response.elapsed.total_seconds()
                        > self.__class__._CDN_SLOW_503_ELAPSED_SECONDS
                    ):
                        delay = min(
                            delay,
                            self.__class__._CDN_SLOW_503_RETRY_CAP_SECONDS,
                        )
                    return delay
                except ValueError:
                    pass
        jitter = random.uniform(0.0, 0.35)
        return self._backoff_base_seconds * (2 ** max(0, attempt - 1)) + jitter
