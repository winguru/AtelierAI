(() => {
  if (window.__atelierBackendHealthStarted) return;
  window.__atelierBackendHealthStarted = true;

  const style = document.createElement("link");
  style.rel = "stylesheet";
  style.href = "/frontend/css/backend-health.css";
  if (!document.querySelector('link[href="/frontend/css/backend-health.css"]')) {
    document.head.append(style);
  }

  const header = document.querySelector(".app-header");
  if (!header) return;

  const actions = header.querySelector(".header-actions") || header;
  if (!actions.querySelector('a[href="/status"]')) {
    const statusLink = document.createElement("a");
    statusLink.className = "btn ghost backend-health-link";
    statusLink.href = "/status";
    statusLink.textContent = "Status";
    if (location.pathname === "/status") statusLink.setAttribute("aria-current", "page");
    actions.append(statusLink);
  }

  const banner = document.createElement("aside");
  banner.className = "backend-health-banner";
  banner.hidden = true;
  banner.setAttribute("role", "status");
  banner.setAttribute("aria-live", "polite");
  banner.setAttribute("aria-atomic", "true");
  const message = document.createElement("p");
  message.className = "backend-health-banner__message";
  const actionsNode = document.createElement("div");
  actionsNode.className = "backend-health-banner__actions";
  const details = document.createElement("a");
  details.href = "/status";
  details.textContent = "Details";
  const dismiss = document.createElement("button");
  dismiss.type = "button";
  dismiss.className = "backend-health-banner__dismiss";
  dismiss.setAttribute("aria-label", "Dismiss this status notice");
  dismiss.textContent = "x";
  actionsNode.append(details, dismiss);
  banner.append(message, actionsNode);
  header.insertAdjacentElement("afterend", banner);

  let failureCount = 0;
  let dismissedReason = "";
  let activeReason = "";
  let nextTimer = 0;
  let inFlight = false;

  const labels = {
    database_locked: "Database lock contention was recently observed.",
    database_lock_observed: "Database lock contention was recently observed.",
    database_checking: "Database health has not been observed yet.",
    database_error: "The database health probe is failing.",
    database_stale: "The database health observation is stale.",
    database_unsupported: "Database readiness could not be verified.",
    work_queue_busy: "Background workers are fully occupied; new work may wait.",
    civitai_backoff: "CivitAI is in a rate-limit backoff period.",
    cdn_cooldown: "CivitAI CDN downloads are in a cooldown period.",
    possible_stalled_request: "A request has been running unusually long.",
    event_loop_lag: "The backend event loop is responding slowly.",
  };

  function setNotice(reason, text, severity = "warning") {
    activeReason = reason;
    banner.dataset.severity = severity;
    banner.setAttribute("role", severity === "critical" ? "alert" : "status");
    banner.setAttribute("aria-live", severity === "critical" ? "assertive" : "polite");
    message.textContent = text;
    banner.hidden = dismissedReason === reason;
  }

  function renderReport(report) {
    failureCount = 0;
    const reasons = Array.isArray(report.reasons) ? report.reasons : [];
    const key = reasons.slice().sort().join("|") || report.overall || "healthy";
    if (key !== activeReason) dismissedReason = "";

    if (report.overall === "starting" || report.overall === "stopping") {
      setNotice(key, `Backend is ${report.overall}; requests may be interrupted.`);
      return;
    }
    if (reasons.length) {
      const text = reasons.map((reason) => labels[reason] || "Backend health is degraded.").join(" ");
      setNotice(key, text, reasons.includes("database_locked") ? "critical" : "warning");
      return;
    }
    activeReason = "healthy";
    dismissedReason = "";
    banner.hidden = true;
  }

  // When the browser's per-origin connection pool (6 for HTTP/1.1) is
  // saturated — fullscreen video range requests, a long filters/options
  // query, import traffic — a health fetch QUEUES and then aborts
  // (AbortError). That is connection starvation, not a dead backend: the
  // server is fine (see /status: loop lag 0ms). A refused/reset connection
  // surfaces as TypeError instead — THAT is genuinely unreachable. Keep the
  // two outcomes distinct so video browsing + imports stop crying wolf.
  async function fetchJson(url, timeoutMs) {
    const controller = new AbortController();
    const timer = window.setTimeout(() => controller.abort(), timeoutMs);
    try {
      const response = await fetch(url, { cache: "no-store", signal: controller.signal });
      if (!response.ok) throw new Error(`HTTP ${response.status}`);
      return url === "/livez" ? await response.text() : await response.json();
    } catch (error) {
      error.aborted = error.name === "AbortError";
      throw error;
    } finally {
      window.clearTimeout(timer);
    }
  }

  async function poll(initial = false) {
    if (inFlight || (!initial && document.visibilityState === "hidden")) return;
    inFlight = true;
    try {
      const report = await fetchJson("/api/utilities/status", 6000);
      renderReport(report);
      return;
    } catch {
      try {
        await fetchJson("/livez", 5000);
        failureCount = 0;
        setNotice("status-unavailable", "Backend is responding; detailed status is temporarily unavailable.");
        return;
      } catch (livezError) {
        failureCount += 1;
        const threshold = livezError.aborted ? 3 : 2;
        if (failureCount >= threshold) {
          if (livezError.aborted) {
            // Timed out rather than refused: the request may still be queued
            // behind media/imports. Warning, not critical.
            setNotice("slow-or-saturated", "Backend responses are slow — connections may be saturated by media or imports.");
          } else {
            setNotice("unreachable", "Backend is not reachable.", "critical");
          }
        }
      }
    } finally {
      inFlight = false;
      if (document.visibilityState !== "hidden") {
        nextTimer = window.setTimeout(poll, 10000 + Math.random() * 1500);
      }
    }
  }

  dismiss.addEventListener("click", () => {
    dismissedReason = activeReason;
    banner.hidden = true;
  });
  document.addEventListener("visibilitychange", () => {
    window.clearTimeout(nextTimer);
    if (document.visibilityState === "visible") poll();
  });
  poll(true);
})();