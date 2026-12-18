(() => {
  const endpoint = "/api/utilities/diagnostics";
  const refreshButton = document.getElementById("status-refresh");
  const overallNode = document.getElementById("status-overall");
  const sampledNode = document.getElementById("status-sampled");
  const errorNode = document.getElementById("status-error");
  let timer = 0;
  let startupLoaded = false;
  let requestActive = false;
  let lastSnapshot = null;
  // Render-skip signatures: rebuilding ~1000 table nodes every poll caused
  // visible jank (full table wipe + re-layout of 240-char wrapped labels on
  // every 5s tick). Each section now re-renders only when its data changed.
  let lastOpsSignature = "";
  let lastEventsSignature = "";
  let lastTasksSignature = "";
  let lastComponentsSignature = "";

  const labels = {
    ready: "Ready",
    healthy: "Healthy",
    degraded: "Degraded",
    spike: "Transient spike",
    starting: "Starting",
    stopping: "Stopping",
    checking: "Checking",
    ok: "OK",
    idle: "Idle",
    active: "Active",
    cooldown: "Cooldown",
    locked: "Lock observed",
    locked_recently: "Lock observed",
    stale: "Stale",
    error: "Error",
    unsupported: "Not verified",
    not_observed: "Not observed",
    unavailable: "Unavailable",
  };

  function node(tag, className, text) {
    const element = document.createElement(tag);
    if (className) element.className = className;
    if (text !== undefined) element.textContent = String(text);
    return element;
  }

  function stateLabel(value) {
    return labels[value] || String(value || "Unknown").replaceAll("_", " ");
  }

  function addComponent(container, name, state, detail = "") {
    const row = node("div", "component-row");
    row.append(node("span", "component-name", name));
    const stateNode = node("span", "component-state", stateLabel(state));
    stateNode.dataset.state = state || "unknown";
    row.append(stateNode);
    if (detail) row.append(node("span", "component-detail", detail));
    container.append(row);
  }

  function renderComponents(data) {
    const signature = JSON.stringify([
      data.process, data.database, data.civitai, data.reasons, data.last_civitai_request,
    ]);
    if (signature === lastComponentsSignature) return;
    lastComponentsSignature = signature;
    const container = document.getElementById("component-grid");
    container.replaceChildren();
    addComponent(container, "Application", data.process.status, `PID ${data.process.pid}`);
    addComponent(
      container,
      "Database",
      data.database.status,
      `Probe ${data.database.probe_duration_ms ?? "n/a"} ms · observed ${data.database.observation_age_s ?? "n/a"} s ago · ${data.database.lock_errors} lock errors`,
    );
    addComponent(
      container,
      "CivitAI API",
      data.civitai.backoff_active ? "cooldown" : data.civitai.status,
      `${data.civitai.total_requests ?? 0} requests · ${data.civitai.queue_depth ?? 0} queued · ${data.civitai.backoff_remaining_seconds ?? 0} s backoff remaining`,
    );
    addComponent(
      container,
      "CivitAI CDN",
      data.civitai.cdn_flag_active ? "cooldown" : data.civitai.status,
      `${data.civitai.cdn_503_consecutive ?? 0} consecutive 503s · ${data.civitai.cdn_flag_remaining_seconds ?? 0} s cooldown remaining`,
    );
    addComponent(
      container,
      "Event loop",
      data.process.event_loop_lag_ms == null
        ? "not_observed"
        : (data.reasons || []).includes("event_loop_lag")
          ? "degraded"
          : data.process.event_loop_lag_ms >= 500
            ? "spike"
          : "ok",
      `${data.process.event_loop_lag_ms ?? "n/a"} ms last sample · ${data.process.event_loop_lag_samples} consecutive high samples · uptime ${formatDuration(data.process.uptime_s)}`,
    );
    const last = data.last_civitai_request;
    if (last) {
      addComponent(
        container,
        "Last outbound request",
        last.status_code >= 500 ? "error" : "ok",
        `${last.endpoint} · HTTP ${last.status_code} · ${last.elapsed_seconds ?? "n/a"} s HTTP · ${last.queue_wait_seconds ?? "n/a"} s queued`,
      );
    }
    document.getElementById("process-uptime").textContent = `Started ${new Date(data.process.started_at).toLocaleString()} · uptime ${formatDuration(data.process.uptime_s)}`;
  }

  function renderTasks(data) {
    const signature = JSON.stringify([data.tasks, data.requests]);
    if (signature === lastTasksSignature) return;
    lastTasksSignature = signature;
    const container = document.getElementById("task-managers");
    container.replaceChildren();
    const managers = Object.entries(data.tasks.managers || {});
    if (!managers.length) {
      container.append(node("p", "status-muted", "No task-manager measurements registered."));
      return;
    }
    for (const [name, manager] of managers) {
      const row = node("div", "task-manager-row");
      row.append(node("strong", "", name));
      row.append(node("span", "", `${manager.running} running / ${manager.workers} workers · ${manager.queued} queued · ${manager.completed} completed · ${manager.failed} failed`));
      container.append(row);
      for (const task of manager.active_tasks || []) {
        const taskRow = node("div", "active-request-row");
        taskRow.append(node("span", "", `${task.kind} · ${task.status} · ${formatDuration(task.age_s)}`));
        taskRow.append(node("span", "", `Updated ${formatDuration(task.since_update_s)} ago · ${task.progress_current}/${task.progress_total || "?"}`));
        container.append(taskRow);
      }
    }
    const requests = data.requests;
    document.getElementById("request-summary").textContent = `${requests.active} active · ${requests.completed} completed · ${requests.failed} failed · oldest ${formatDuration(requests.oldest_active_age_s)}`;
    const activeContainer = document.getElementById("active-requests");
    activeContainer.replaceChildren();
    for (const request of requests.active_requests || []) {
      const row = node("div", "active-request-row");
      row.append(node("span", "", request.route));
      row.append(node("span", "", `Running ${formatDuration(request.age_s)}`));
      activeContainer.append(row);
    }
  }

  function renderOperations(data) {
    // Top 25 by max duration — enough to spot offenders without paying
    // layout for 100 wrapped-SQL-label rows on every change.
    const entries = Object.entries(data.operations || {})
      .sort((a, b) => b[1].max_s - a[1].max_s)
      .slice(0, 25);
    const signature = JSON.stringify(entries);
    if (signature === lastOpsSignature) return;
    lastOpsSignature = signature;
    const body = document.getElementById("operations-body");
    body.replaceChildren();
    if (!entries.length) {
      body.append(tableMessage(5, "No slow operation samples yet."));
      return;
    }
    for (const [name, value] of entries) {
      const row = document.createElement("tr");
      const labelCell = node("td", "", name.length > 80 ? `${name.slice(0, 80)}…` : name);
      labelCell.title = name; // full text on hover instead of tall wrapped rows
      row.append(labelCell);
      for (const text of [value.count, `${value.mean_s.toFixed(4)} s`, `${value.max_s.toFixed(4)} s`, `${value.total_s.toFixed(3)} s`]) {
        row.append(node("td", "", text));
      }
      body.append(row);
    }
  }

  function renderEvents(data) {
    const events = data.recent_events || [];
    const shown = events.slice(0, 40);
    const signature = JSON.stringify(shown);
    if (signature === lastEventsSignature) return;
    lastEventsSignature = signature;
    const body = document.getElementById("events-body");
    body.replaceChildren();
    if (!shown.length) {
      body.append(tableMessage(5, "No slow or failed events recorded."));
      return;
    }
    for (const event of shown) {
      const row = document.createElement("tr");
      const time = new Date(event.at).toLocaleTimeString();
      const name = event.name.length > 80 ? `${event.name.slice(0, 80)}…` : event.name;
      for (const text of [time, event.category, name, `${event.duration_s.toFixed(4)} s`, event.outcome]) {
        row.append(node("td", "", text));
      }
      body.append(row);
    }
  }

  async function loadStartupMetrics() {
    if (startupLoaded) return;
    startupLoaded = true;
    const body = document.getElementById("startup-body");
    // Bound the fetch: an unbounded one queued behind a saturated
    // connection pool holds its connection slot open indefinitely.
    const controller = new AbortController();
    const timeout = window.setTimeout(() => controller.abort(), 15000);
    try {
      const response = await fetch("/api/utilities/startup-metrics", {
        cache: "no-store",
        signal: controller.signal,
      });
      if (!response.ok) throw new Error("Startup metrics unavailable");
      const data = await response.json();
      body.replaceChildren();
      for (const step of data.steps || []) {
        const row = document.createElement("tr");
        row.append(node("td", "", step.name), node("td", "", `${Number(step.duration_s).toFixed(3)} s`));
        body.append(row);
      }
      if (!body.childElementCount) body.append(tableMessage(2, "No startup phases recorded."));
    } catch {
      startupLoaded = false;
      body.replaceChildren(tableMessage(2, "Startup measurements are temporarily unavailable."));
    } finally {
      window.clearTimeout(timeout);
    }
  }

  function tableMessage(columnCount, text) {
    const row = document.createElement("tr");
    const cell = node("td", "", text);
    cell.colSpan = columnCount;
    row.append(cell);
    return row;
  }

  function formatDuration(seconds) {
    const value = Number(seconds);
    if (!Number.isFinite(value)) return "n/a";
    if (value < 60) return `${value.toFixed(1)} s`;
    return `${Math.floor(value / 60)}m ${Math.floor(value % 60)}s`;
  }

  function render(data) {
    lastSnapshot = data;
    errorNode.hidden = true;
    overallNode.dataset.state = data.overall;
    overallNode.textContent = stateLabel(data.overall);
    const reasons = (data.reasons || []).map(stateLabel).join(" · ");
    sampledNode.textContent = `Sampled ${new Date(data.sampled_at).toLocaleTimeString()} · process-local history${reasons ? ` · ${reasons}` : ""}`;
    renderComponents(data);
    renderTasks(data);
    renderOperations(data);
    renderEvents(data);
  }

  async function refresh(initial = false) {
    if (requestActive || (!initial && document.visibilityState === "hidden")) return;
    loadStartupMetrics();
    requestActive = true;
    refreshButton.disabled = true;
    const controller = new AbortController();
    // 15s ceiling: with several AtelierAI tabs open (gallery auto-refresh,
    // search-lab, bridge-lab's 10s poll) the browser's ~6-connection
    // HTTP/1.1 pool can starve this fetch for several seconds. A 4s abort
    // here turned transient contention into a 4s-fail + 10s-wait cycle —
    // ~30s to first display (observed 2026-10-16). Ride it out instead.
    const timeout = window.setTimeout(() => controller.abort(), 15000);
    let failed = false;
    try {
      const response = await fetch(endpoint, { cache: "no-store", signal: controller.signal });
      if (!response.ok) throw new Error(`Diagnostics request returned ${response.status}`);
      render(await response.json());
    } catch (error) {
      failed = true;
      errorNode.hidden = false;
      errorNode.textContent = lastSnapshot
        ? `Refresh failed; showing the previous sample. ${error.name === "AbortError" ? "Request timed out." : ""}`
        : "Waiting for diagnostics — the connection pool may be busy with other AtelierAI tabs.";
    } finally {
      window.clearTimeout(timeout);
      requestActive = false;
      refreshButton.disabled = false;
      // Success: calm 10s cadence (fetch is cheap; rebuilds were the jank
      // source, now render-skipped). Failure: retry in 3s so transient
      // contention doesn't stretch to a 10s gap between attempts.
      const delay = failed ? 3000 : 10000;
      if (document.visibilityState !== "hidden") timer = window.setTimeout(refresh, delay);
    }
  }

  refreshButton.addEventListener("click", () => {
    window.clearTimeout(timer);
    refresh();
  });
  loadStartupMetrics();
  document.addEventListener("visibilitychange", () => {
    window.clearTimeout(timer);
    if (document.visibilityState === "visible") refresh();
  });
  refresh(true);
})();