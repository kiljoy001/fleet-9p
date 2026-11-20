"use strict";

const VIEWS = {
  overview: {
    title: "Overview",
    sub: "fleetd, services and pending approvals.",
  },
  services: {
    title: "Services",
    sub: "Managed pods, replicas, ports, restart counts, and replica logs.",
  },
  grid: {
    title: "Grid",
    sub: "Grid VMs, mount assignments, and per-mount state.",
  },
  approvals: {
    title: "Approvals",
    sub: "One gate shared by the admin panel, MCP agents, and Watch.",
  },
  apps: {
    title: "Install",
    sub: "Server apps run in the 9vm fleet; client apps run on Wada tablets.",
  },
};

const state = {
  view: "overview",
  data: null,
  loading: false,
  details: {},
  expanded: new Set(),
  log: null,
  confirm: null,
  confirmText: null,
  scaleService: null,
};

const $ = (selector, root = document) => root.querySelector(selector);

function esc(value) {
  return String(value ?? "").replace(/[&<>"']/g, (char) => ({
    "&": "&amp;", "<": "&lt;", ">": "&gt;", '"': "&quot;", "'": "&#39;",
  }[char]));
}

function fmtTime(epoch) {
  if (!epoch) return "—";
  return new Date(epoch * 1000).toLocaleString();
}

function fmtAgo(epoch) {
  if (!epoch) return "—";
  const seconds = Math.max(0, Math.round(Date.now() / 1000 - epoch));
  if (seconds < 60) return `${seconds}s ago`;
  const minutes = Math.round(seconds / 60);
  if (minutes < 60) return `${minutes}m ago`;
  const hours = Math.round(minutes / 60);
  if (hours < 48) return `${hours}h ago`;
  return `${Math.round(hours / 24)}d ago`;
}

function fmtBytes(bytes) {
  if (bytes == null) return "—";
  const units = ["B", "KiB", "MiB", "GiB", "TiB"];
  let value = Number(bytes);
  let index = 0;
  while (value >= 1024 && index < units.length - 1) {
    value /= 1024;
    index += 1;
  }
  return `${value.toFixed(value >= 10 || index === 0 ? 0 : 1)} ${units[index]}`;
}

function badge(text, kind = "plain") {
  return `<span class="badge ${kind}">${esc(text)}</span>`;
}

async function api(path, options = {}) {
  const init = {
    method: options.method || "GET",
    credentials: "same-origin",
    headers: { Accept: "application/json" },
  };
  if (options.body !== undefined) {
    init.headers["Content-Type"] = "application/json";
    init.headers["X-Fleet-Request"] = "1";
    init.body = JSON.stringify(options.body);
  }
  const response = await fetch(path, init);
  if (response.status === 401) {
    window.location.href = "/login";
    throw new Error("signed out");
  }
  let payload;
  try {
    payload = await response.json();
  } catch (err) {
    throw new Error(`HTTP ${response.status}`);
  }
  if (!response.ok || payload.ok === false) {
    throw new Error(payload.error || `HTTP ${response.status}`);
  }
  return payload;
}

function toast(message, kind = "") {
  const node = document.createElement("div");
  node.className = `toast ${kind}`.trim();
  node.textContent = message;
  $("#toasts").append(node);
  window.setTimeout(() => node.remove(), 6500);
}

function setRefreshing(active) {
  const label = $("#refreshed");
  if (active) {
    label.innerHTML = '<span class="spinner"></span>refreshing';
    return;
  }
  if (!state.data) {
    label.textContent = "";
    return;
  }
  label.textContent = `updated ${fmtAgo(state.data.time)}`;
}

async function load(options = {}) {
  if (state.loading) return;
  state.loading = true;
  setRefreshing(true);
  try {
    state.data = await api("/api/overview");
    render();
  } catch (err) {
    if (!options.silent) toast(`Cannot load fleet state: ${err.message}`, "bad");
  } finally {
    state.loading = false;
    setRefreshing(false);
  }
}

function setView(view, updateHash = true) {
  if (!VIEWS[view]) view = "overview";
  state.view = view;
  document.querySelectorAll("#nav button").forEach((button) => {
    button.classList.toggle("active", button.dataset.view === view);
  });
  if (updateHash && window.location.hash !== `#${view}`) {
    window.location.hash = view;
  }
  render();
}

function render() {
  const data = state.data;
  if (!data) return;
  const meta = VIEWS[state.view] || VIEWS.overview;
  $("#view-title").textContent = meta.title;
  $("#view-sub").textContent = meta.sub;

  const pill = $("#side-status");
  if (data.fleetd.running) {
    pill.className = "status-pill ok";
    pill.textContent = `fleetd up · ${data.summary.healthy}/${data.summary.replicas}`;
  } else {
    pill.className = "status-pill bad";
    pill.textContent = "fleetd down";
  }

  renderBanner();
  const renderers = {
    overview: renderOverview,
    services: renderServices,
    grid: renderGrid,
    approvals: renderApprovals,
    apps: renderApps,
  };
  $("#view").innerHTML = (renderers[state.view] || renderOverview)(data);
  setRefreshing(false);
}

function renderBanner() {
  const data = state.data;
  const parts = [];
  if (!data.fleetd.running) {
    parts.push(`
      <div class="alert bad">
        <h2>fleetd is unreachable</h2>
        <p>${esc(data.fleetd.error || "No control socket.")} Restart the control plane; the panel has no standalone mode.</p>
        <div class="row mt-10">
          <button type="button" class="btn small ghost" data-refresh="1">Retry</button>
        </div>
      </div>`);
  }
  if (data.config.read_only) {
    parts.push(`<div class="notice mb-16">Read-only mode: every mutating action is disabled by the server.</div>`);
  }
  if (data.errors && data.errors.length) {
    parts.push(`
      <div class="alert mb-16">
        <h2>Partial data</h2>
        <ul class="muted small list-compact">
          ${data.errors.map((error) => `<li>${esc(error)}</li>`).join("")}
        </ul>
      </div>`);
  }
  $("#banner").innerHTML = parts.join("");
}

function serviceState(service) {
  const replicas = service.replicas || [];
  const healthy = replicas.filter((replica) => replica.healthy).length;
  const desired = Number(service.desired || 0);
  if (desired === 0 && replicas.length === 0) return { healthy, desired, kind: "plain", text: "no replicas" };
  if (healthy >= desired && desired > 0) return { healthy, desired, kind: "ok", text: "healthy" };
  if (healthy === 0) return { healthy, desired, kind: "bad", text: "down" };
  return { healthy, desired, kind: "warn", text: "degraded" };
}

function serviceRows(data) {
  const services = data.fleetd.services || {};
  const names = Object.keys(services).sort();
  if (!names.length) {
    return `<tr><td colspan="7"><div class="notice">No services are registered. Apply a pod or start fleetd with a manifest.</div></td></tr>`;
  }
  return names.map((name) => {
    const service = services[name];
    const status = serviceState(service);
    const app = service.app || {};
    const replicas = service.replicas || [];
    const ports = [...new Set(replicas.map((replica) => replica.port).filter(Boolean))];
    const restarts = replicas.reduce((sum, replica) => sum + (replica.restarts || 0), 0);
    const expanded = state.expanded.has(name);
    const main = `
      <tr class="expandable" data-svc-toggle="${esc(name)}" aria-expanded="${expanded}">
        <td>
          <div class="name">${esc(name)}</div>
          <div class="sub">${esc(app.title || "no tile")}${app.managed ? " · managed tile" : ""}</div>
        </td>
        <td>${badge(service.runtime || "process", "plain")}</td>
        <td>${badge(`${status.healthy}/${status.desired}`, status.kind)}</td>
        <td><span class="mono">${esc(service.listen || "—")}</span><div class="sub">${ports.map((port) => esc(port)).join(" · ") || "no replicas"}</div></td>
        <td class="num">${restarts}</td>
        <td>${esc(app.mode || "service")}</td>
        <td class="actions">
          <button type="button" class="btn small ghost" data-action="scale" data-service="${esc(name)}" ${data.config.read_only ? "disabled" : ""}>Scale</button>
          <button type="button" class="btn small ghost" data-action="restart" data-service="${esc(name)}" ${data.config.read_only ? "disabled" : ""}>Restart</button>
          <button type="button" class="btn small ghost" data-action="delete" data-service="${esc(name)}" ${data.config.read_only ? "disabled" : ""}>Delete</button>
        </td>
      </tr>`;
    return main + (expanded ? renderServiceDetail(name) : "");
  }).join("");
}

function renderServiceDetail(name) {
  const detail = state.details[name];
  if (!detail) {
    return `<tr class="detail-row"><td colspan="7"><div class="muted small pad-y">Loading ${esc(name)}…</div></td></tr>`;
  }
  const service = detail.service || {};
  const replicas = service.replicas || [];
  const logs = detail.logs || [];
  const replicaRows = replicas.length ? `
    <table class="data">
      <thead><tr><th>Index</th><th>Health</th><th>Port</th><th>PID</th><th>Failures</th><th>Restarts</th></tr></thead>
      <tbody>
        ${replicas.map((replica) => `
          <tr>
            <td class="mono">${esc(replica.index)}</td>
            <td>${badge(replica.healthy ? "healthy" : "unhealthy", replica.healthy ? "ok" : "bad")}</td>
            <td class="mono">${esc(replica.port)}</td>
            <td class="mono">${esc(replica.pid ?? "—")}</td>
            <td class="num">${esc(replica.failures ?? 0)}</td>
            <td class="num">${esc(replica.restarts ?? 0)}</td>
          </tr>`).join("")}
      </tbody>
    </table>` : `<div class="notice">No replicas.</div>`;
  const logButtons = logs.length ? logs.map((log) => `
    <button type="button" class="btn small ghost" data-log-service="${esc(log.service)}" data-log-index="${esc(log.index)}">
      ${esc(log.service)}[${esc(log.index)}] · ${fmtBytes(log.size)}
    </button>`).join(" ") : `<span class="muted small">No log files yet.</span>`;
  return `
    <tr class="detail-row"><td colspan="7">
      <div class="detail-grid">
        <div>
          <h3>Pod spec</h3>
          <pre class="panel">${esc(detail.pod || "(pod text unavailable)")}</pre>
        </div>
        <div>
          <h3>Replicas</h3>
          ${replicaRows}
          <h3 class="section-title mt-14">Replica logs</h3>
          <div class="card-actions">${logButtons}</div>
        </div>
      </div>
    </td></tr>`;
}

function renderServices(data) {
  const readOnly = data.config.read_only;
  const offline = !data.fleetd.running;
  return `
    <div class="card">
      <div class="card-head">
        <div>
          <h2>Managed services</h2>
          <p>${data.fleetd.running ? `${data.summary.services} services · ${data.summary.healthy}/${data.summary.replicas} replicas healthy` : "fleetd is down"}</p>
        </div>
        <div class="card-actions">
          <button type="button" class="btn ghost small" data-refresh="1">Refresh</button>
          <button type="button" class="btn ghost small" data-action="reload" ${readOnly || offline ? "disabled" : ""}>Reload pods</button>
          <button type="button" class="btn small" data-action="apply" ${readOnly || offline ? "disabled" : ""}>Apply pod</button>
        </div>
      </div>
      <div class="table-wrap">
        <table class="data">
          <thead>
            <tr><th>Service</th><th>Runtime</th><th>Replicas</th><th>Endpoint</th><th>Restarts</th><th>Mode</th><th class="actions">Actions</th></tr>
          </thead>
          <tbody>${serviceRows(data)}</tbody>
        </table>
      </div>
    </div>
    ${data.logs && data.logs.length ? `
      <div class="card">
        <div class="card-head"><div><h2>Replica logs</h2><p>Written by fleetd under the state directory.</p></div></div>
        <div class="card-actions">
          ${data.logs.map((log) => `<button type="button" class="btn small ghost" data-log-service="${esc(log.service)}" data-log-index="${esc(log.index)}">${esc(log.name)} · ${fmtBytes(log.size)}</button>`).join(" ")}
        </div>
      </div>` : ""}`;
}

function renderOverview(data) {
  const fleet = data.fleetd;
  const summary = data.summary;
  const pending = fleet.pending || [];
  const readOnly = data.config.read_only;
  const locked = readOnly || !fleet.running;
  const names = Object.keys(fleet.services || {}).sort();
  const rows = names.length ? names.map((name) => {
    const service = fleet.services[name];
    const status = serviceState(service);
    return `<tr>
      <td><div class="name">${esc(name)}</div><div class="sub">${esc((service.app || {}).title || "no tile")}</div></td>
      <td>${badge(`${status.healthy}/${status.desired}`, status.kind)}</td>
      <td class="mono small">${esc(service.listen || "—")}</td>
      <td class="actions">
        <button type="button" class="btn small ghost" data-action="scale" data-service="${esc(name)}" ${locked ? "disabled" : ""}>Scale</button>
      </td>
    </tr>`;
  }).join("") : `<tr><td colspan="4"><div class="notice">No services registered.</div></td></tr>`;
  const first = pending[0];
  return `
    <div class="grid cols-3">
      <div class="stat ${fleet.running ? "ok" : "bad"}">
        <span class="label">fleetd</span>
        <span class="value">${fleet.running ? "up" : "down"}</span>
        <span class="detail">${fleet.running ? `${summary.healthy}/${summary.replicas} replicas · ${esc(fleet.autonomy || "?")}` : "control socket unavailable"}</span>
      </div>
      <div class="stat">
        <span class="label">Services</span>
        <span class="value">${summary.services}</span>
        <span class="detail">${summary.replicas} replicas · ${summary.tiles} tiles</span>
      </div>
      <div class="stat ${pending.length ? "warn" : ""}">
        <span class="label">Pending</span>
        <span class="value">${pending.length}</span>
        <span class="detail">autonomy ${esc(fleet.autonomy || "unknown")}</span>
      </div>
    </div>

    <div class="card">
      <div class="card-head">
        <div><h2>Services</h2><p>Desired replicas are reconciled by fleetd.</p></div>
        <button type="button" class="btn small ghost" data-nav="services">All services</button>
      </div>
      <div class="table-wrap">
        <table class="data">
          <thead><tr><th>Service</th><th>Replicas</th><th>Endpoint</th><th class="actions">Actions</th></tr></thead>
          <tbody>${rows}</tbody>
        </table>
      </div>
    </div>

    <div class="card">
      <div class="card-head">
        <div><h2>Pending changes</h2><p>${pending.length ? `${pending.length} waiting for a decision.` : "Nothing waiting."}</p></div>
        <button type="button" class="btn small ghost" data-nav="approvals">Approvals</button>
      </div>
      ${first ? `
        <div class="card bg-soft">
          <div class="card-head">
            <div><h2>${esc(first.summary || first.kind)}</h2><p>id ${esc(first.id)} · ${fmtAgo(first.created)} · ${esc(first.kind)}</p></div>
            ${badge("pending", "warn")}
          </div>
          <div class="card-actions">
            <button type="button" class="btn small" data-approve="${esc(first.id)}" ${locked ? "disabled" : ""}>Approve</button>
            <button type="button" class="btn small ghost" data-abort="${esc(first.id)}" ${locked ? "disabled" : ""}>Abort</button>
          </div>
        </div>` : `<div class="notice">Agents in <code>suggest</code> mode will appear here.</div>`}
    </div>`;
}

function renderGrid(data) {
  const grid = data.grid || { available: false, vms: [], mounts: [], errors: [] };
  const readOnly = data.config.read_only;
  if (!grid.available) {
    return `<div class="card"><div class="card-head"><div><h2>Grid</h2>
      <p>No grid management directory.</p></div></div>
      <div class="notice">Expected <code>${esc(grid.path || "")}</code>. Mount assignments, VM state, and per-mount status live there; the VM agents read and write the same files over 9P.</div>
    </div>`;
  }
  const vms = grid.vms || [];
  const mounts = grid.mounts || [];
  const up = mounts.filter((m) => m.state === "running").length;
  const workers = vms.reduce((sum, vm) => sum + Number(vm.workers || 0), 0);
  const vmRows = vms.length ? vms.map((vm) => {
    const state = vm.state || "unknown";
    const kind = state === "running" ? "ok" : state === "stopped" ? "plain" : "warn";
    const desired = vm.desired || "";
    const stop = desired !== "stopped";
    const start = desired !== "running";
    return `<tr>
      <td><div class="name">${esc(vm.id)}</div><div class="sub">${esc(vm.host || "no host")}</div></td>
      <td>${badge(state, kind)}${desired ? `<div class="sub">desired ${esc(desired)}</div>` : ""}</td>
      <td class="num">${esc(vm.workers ?? 0)}${vm.capacity ? `<span class="muted small"> / ${esc(vm.capacity)}</span>` : ""}</td>
      <td class="num">${esc(vm.mounts ?? 0)}</td>
      <td class="actions">
        ${start ? `<button type="button" class="btn small ghost" data-action="grid-vm" data-vm="${esc(vm.id)}" data-desired="running" ${readOnly ? "disabled" : ""}>Start</button>` : ""}
        ${stop ? `<button type="button" class="btn small ghost" data-action="grid-vm" data-vm="${esc(vm.id)}" data-desired="stopped" ${readOnly ? "disabled" : ""}>Stop</button>` : ""}
      </td>
    </tr>`;
  }).join("") : `<tr><td colspan="5"><div class="notice">No VMs in the management tree.</div></td></tr>`;
  const mountRows = mounts.length ? mounts.map((mount) => {
    const state = mount.state || "unknown";
    const kind = state === "running" ? "ok" : state === "starting" ? "warn" : "bad";
    const detail = mount.error ? `<div class="sub">${esc(mount.error)}</div>` : "";
    return `<tr>
      <td><div class="name">${esc(mount.name)}</div>${detail}</td>
      <td class="mono small">${esc(mount.vm)}</td>
      <td>${badge(state, kind)}</td>
      <td class="mono small">${esc(mount.addr || mount.desired_addr || "—")}<div class="sub">port ${esc(mount.port || mount.desired_port || "—")}${mount.pid ? ` · pid ${esc(mount.pid)}` : ""}</div></td>
      <td class="actions">
        <button type="button" class="btn small ghost" data-action="grid-move" data-mount="${esc(mount.name)}" data-vm="${esc(mount.vm)}" ${readOnly ? "disabled" : ""}>Move</button>
        <button type="button" class="btn small danger" data-action="grid-remove" data-mount="${esc(mount.name)}" data-vm="${esc(mount.vm)}" ${readOnly ? "disabled" : ""}>Remove</button>
      </td>
    </tr>`;
  }).join("") : `<tr><td colspan="5"><div class="notice">No mounts assigned.</div></td></tr>`;
  const errors = (grid.errors || []).length ? `
    <div class="card"><div class="card-head"><div><h2>Management notes</h2><p>${grid.errors.length} item(s) from <code>${esc(grid.path)}</code>.</p></div></div>
      <ul class="muted small list-compact">${grid.errors.map((error) => `<li>${esc(error)}</li>`).join("")}</ul>
    </div>` : "";
  return `
    <div class="grid cols-4">
      <div class="stat"><span class="label">VMs</span><span class="value">${vms.length}</span><span class="detail">${vms.filter((vm) => vm.state === "running").length} running</span></div>
      <div class="stat ${up === mounts.length && mounts.length ? "ok" : "warn"}"><span class="label">Mounts</span><span class="value">${up}/${mounts.length}</span><span class="detail">running / assigned</span></div>
      <div class="stat"><span class="label">Workers</span><span class="value">${workers}</span><span class="detail">mount workers across VMs</span></div>
      <div class="stat"><span class="label">Control</span><span class="value fs-14 mono">9P files</span><span class="detail">assign / status per VM</span></div>
    </div>

    <div class="card">
      <div class="card-head">
        <div><h2>VMs</h2><p>VM agents follow <code>assign/&lt;vmid&gt;</code> and publish <code>status/&lt;vmid&gt;</code>.</p></div>
        <div class="card-actions"><button type="button" class="btn small ghost" data-action="grid-add" ${readOnly ? "disabled" : ""}>Add mount</button></div>
      </div>
      <div class="table-wrap">
        <table class="data">
          <thead><tr><th>VM</th><th>State</th><th>Workers</th><th>Assigned</th><th class="actions">Actions</th></tr></thead>
          <tbody>${vmRows}</tbody>
        </table>
      </div>
    </div>

    <div class="card">
      <div class="card-head"><div><h2>Mounts</h2><p>A mount moves between VMs by rewriting the two assignments.</p></div></div>
      <div class="table-wrap">
        <table class="data">
          <thead><tr><th>Mount</th><th>VM</th><th>State</th><th>Endpoint</th><th class="actions">Actions</th></tr></thead>
          <tbody>${mountRows}</tbody>
        </table>
      </div>
    </div>
    ${errors}`;
}

function renderApprovals(data) {
  const fleet = data.fleetd;
  const autonomy = fleet.autonomy || "unknown";
  const pending = fleet.pending || [];
  const readOnly = data.config.read_only;
  const locked = readOnly || !fleet.running;
  const modes = ["observe", "suggest", "execute"];
  return `
    <div class="card">
      <div class="card-head">
        <div><h2>Autonomy</h2><p>Shared by MCP agents, Watch, and this panel.</p></div>
        ${badge(autonomy, autonomy === "execute" ? "ok" : autonomy === "suggest" ? "warn" : "plain")}
      </div>
      <div class="card-actions">
        ${modes.map((mode) => `<button type="button" class="btn small ${mode === autonomy ? "" : "ghost"}" data-autonomy="${mode}" ${locked ? "disabled" : ""}>${mode}</button>`).join("")}
      </div>
      <div class="grid cols-3 mt-14">
        <div class="notice"><strong>observe</strong><br>Record the request in the audit log. Change nothing.</div>
        <div class="notice"><strong>suggest</strong><br>Queue the change. Approve it here, in Watch, or over MCP.</div>
        <div class="notice"><strong>execute</strong><br>Apply immediately. Destructive agent actions need a narrow scope.</div>
      </div>
    </div>

    <div class="card">
      <div class="card-head"><div><h2>Pending changes</h2><p>${pending.length} waiting for a decision.</p></div><button type="button" class="btn small ghost" data-refresh="1">Refresh</button></div>
      ${pending.length ? pending.map((record) => `
        <div class="card bg-soft mb-12">
          <div class="card-head">
            <div><h2>${esc(record.summary || record.kind)}</h2><p>id ${esc(record.id)} · ${fmtAgo(record.created)} · ${esc(record.kind)}</p></div>
            ${badge("pending", "warn")}
          </div>
          <div class="card-actions">
            <button type="button" class="btn small" data-approve="${esc(record.id)}" ${locked ? "disabled" : ""}>Approve</button>
            <button type="button" class="btn small ghost" data-abort="${esc(record.id)}" ${locked ? "disabled" : ""}>Abort</button>
          </div>
          <pre class="panel mt-12">${esc(JSON.stringify(record.request || {}, null, 2))}</pre>
        </div>`).join("") : `<div class="notice">No pending changes. Agents in <code>suggest</code> mode will appear here.</div>`}
    </div>

    <div class="card">
      <div class="card-head"><div><h2>How the gate works</h2></div></div>
      <pre class="panel">agent proposes ──> fleetd autonomy ──> observe: audit only
                                  ├─ suggest: pending  ──> approve / abort
                                  └─ execute: apply now
                                              │
                                              └─ audit row + updated tiles</pre>
    </div>`;
}

function renderApps(data) {
  const services = data.fleetd.services || {};
  const serverNames = Object.keys(services).sort();
  const staticApps = data.content?.apps || [];
  const tiles = data.fleetd.tiles || [];
  const readOnly = data.config.read_only;
  const serverRows = serverNames.length ? serverNames.map((name) => {
    const service = services[name];
    const status = serviceState(service);
    const app = service.app || {};
    const replicas = service.replicas || [];
    const restarts = replicas.reduce((sum, replica) => sum + (replica.restarts || 0), 0);
    const logs = (data.logs || []).filter((log) => log.service === name);
    return `<tr>
      <td><div class="name">${esc(name)}</div><div class="sub">${esc(app.title || "no client tile")}</div></td>
      <td>${badge(service.runtime || "process", service.runtime === "9vm" ? "accent" : "plain")}</td>
      <td>${badge(`${status.healthy}/${status.desired}`, status.kind)}</td>
      <td class="mono small">${esc(service.listen || "—")}</td>
      <td class="num">${restarts}</td>
      <td class="actions">
        ${logs.length ? `<button type="button" class="btn small ghost" data-log-service="${esc(name)}" data-log-index="${esc(logs[0].index)}">Logs</button>` : ""}
        <button type="button" class="btn small ghost" data-action="restart" data-service="${esc(name)}" ${readOnly ? "disabled" : ""}>Restart</button>
        <button type="button" class="btn small ghost" data-action="scale" data-service="${esc(name)}" ${readOnly ? "disabled" : ""}>Scale</button>
        <button type="button" class="btn small ghost" data-action="delete" data-service="${esc(name)}" ${readOnly ? "disabled" : ""}>Delete</button>
      </td>
    </tr>`;
  }).join("") : `<tr><td colspan="6"><div class="notice">No server apps. Install one, or start fleetd with a manifest.</div></td></tr>`;

  return `
    <div class="card">
      <div class="card-head">
        <div>
          <h2>Install surface</h2>
          <p><strong>Server apps</strong> run inside the 9vm fleet and serve 9P. <strong>Client apps</strong> run on Wada clients and appear as tablet tiles.</p>
        </div>
        <div class="card-actions">
          <button type="button" class="btn ghost" data-action="new-tile" ${readOnly ? "disabled" : ""}>New fleet tile</button>
          <button type="button" class="btn ghost" data-action="install-server" ${readOnly ? "disabled" : ""}>Install server app</button>
          <button type="button" class="btn" data-action="install-app" ${readOnly ? "disabled" : ""}>Install client app</button>
        </div>
      </div>
      <div class="grid cols-2">
        <div class="notice"><strong>Server · 9vm</strong><br>VM Dis program, fleetd pod, replica count, 9P endpoint, logs and restart. No tablet tile unless you add a client app for it.</div>
        <div class="notice"><strong>Client · Wada</strong><br>Tablet Dis program, pushed over adb, registered in the fleet app registry, launcher mode <code>once</code> or background mode <code>service</code>.</div>
      </div>
    </div>

    <div class="card">
      <div class="card-head">
        <div><h2>Server apps · 9vm</h2><p>Run inside the VM. These are services, not Wada tiles.</p></div>
        <button type="button" class="btn small ghost" data-nav="services">Operational view</button>
      </div>
      <div class="table-wrap">
        <table class="data">
          <thead><tr><th>Service</th><th>Runtime</th><th>Replicas</th><th>Endpoint</th><th>Restarts</th><th class="actions">Actions</th></tr></thead>
          <tbody>${serverRows}</tbody>
        </table>
      </div>
    </div>

    <div class="card">
      <div class="card-head">
        <div><h2>Client apps · Wada</h2><p>Registry <code>${esc(data.config.registry)}</code> · pushed to the selected client</p></div>
        ${badge("tablet / Wada", "accent")}
      </div>
      ${staticApps.length ? `
        <div class="table-wrap">
          <table class="data">
            <thead><tr><th>Name</th><th>Title</th><th>Dis</th><th>Mode</th><th>Snapshot</th><th class="actions">Actions</th></tr></thead>
            <tbody>${staticApps.map((app) => `<tr>
              <td class="mono">${esc(app.name)}</td>
              <td>${esc(app.title || "")}</td>
              <td class="mono small">${esc(app.dis || "")}</td>
              <td>${badge(app.mode || "service", "plain")}</td>
              <td class="mono small">${esc(app.snap || "")}</td>
              <td class="actions">
                <button type="button" class="btn small ghost" data-action="remove-app" data-app="${esc(app.name)}" ${readOnly ? "disabled" : ""}>Remove</button>
              </td>
            </tr>`).join("")}</tbody>
          </table>
        </div>` : `<div class="notice">No client apps in the content registry.</div>`}
    </div>

    <div class="card">
      <div class="card-head"><div><h2>Client tiles from fleetd</h2><p>Pods with <code>app.*</code> metadata; these are still client-side tiles.</p></div><button type="button" class="btn small ghost" data-nav="services">Services</button></div>
      ${tiles.length ? `
        <div class="table-wrap">
          <table class="data">
            <thead><tr><th>Name</th><th>Title</th><th>Mode</th><th>Replicas</th><th>Managed</th><th>Expires</th></tr></thead>
            <tbody>${tiles.map((tile) => `<tr>
              <td class="mono">${esc(tile.name)}</td>
              <td>${esc(tile.title || "")}</td>
              <td>${badge(tile.mode || "service", "plain")}</td>
              <td>${badge(`${tile.healthy}/${tile.desired}`, tile.healthy >= tile.desired ? "ok" : "warn")}</td>
              <td class="mono small">${esc(tile.managed || "—")}</td>
              <td class="small">${tile.expires ? fmtTime(Number(tile.expires)) : "—"}</td>
            </tr>`).join("")}</tbody>
          </table>
        </div>` : `<div class="notice">No fleetd-managed client tiles.</div>`}
    </div>

    <div class="notice">The panel is the install surface. The tablet remains the user surface: Media Player, Calendar, Files, Chat, and Watch are client apps.</div>`;
}

/* ---- dialogs and actions --------------------------------------------- */

function closeDialog(name) {
  const dialog = document.getElementById(`${name}-dialog`);
  if (dialog && dialog.open) dialog.close();
  if (name === "confirm") {
    state.confirm = null;
    state.confirmText = null;
  }
  if (name === "log") {
    if (state.log && state.log.timer) window.clearInterval(state.log.timer);
    state.log = null;
  }
}

function askConfirm({ title, message, confirmLabel = "Confirm", danger = false, requireText = null, onConfirm }) {
  $("#confirm-title").textContent = title;
  $("#confirm-message").textContent = message;
  const wrap = $("#confirm-type-wrap");
  const input = $("#confirm-type");
  const ok = $("#confirm-ok");
  if (requireText) {
    wrap.hidden = false;
    $("#confirm-type-label").textContent = requireText;
    input.value = "";
  } else {
    wrap.hidden = true;
    input.value = "";
  }
  ok.textContent = confirmLabel;
  ok.className = `btn ${danger ? "danger" : ""}`.trim();
  state.confirm = onConfirm;
  state.confirmText = requireText;
  const dialog = $("#confirm-dialog");
  if (!dialog.open) dialog.showModal();
  window.setTimeout(() => (requireText ? input : ok).focus(), 40);
}

async function runAction(label, path, body) {
  try {
    const response = await api(path, { method: "POST", body });
    toast(`${label}: ok`);
    await load({ silent: true });
    return response;
  } catch (err) {
    toast(`${label}: ${err.message}`, "bad");
    return null;
  }
}

function openTileDialog() {
  $("#tile-name").value = "";
  $("#tile-title").value = "";
  $("#tile-content").value = "";
  $("#tile-context").value = "";
  $("#tile-mode").value = "service";
  $("#tile-dis").value = "";
  $("#tile-ttl").value = "0";
  const dialog = $("#tile-dialog");
  if (!dialog.open) dialog.showModal();
  window.setTimeout(() => $("#tile-name").focus(), 40);
}

function openGridMove(name, from) {
  const grid = state.data?.grid || { vms: [] };
  const targets = (grid.vms || []).map((vm) => vm.id).filter((id) => id !== from);
  if (!targets.length) {
    toast("No other VM to move the mount to", "warn");
    return;
  }
  $("#grid-move-name").value = name;
  $("#grid-move-from").value = from;
  $("#grid-move-to").innerHTML = targets.map(
    (id) => `<option value="${esc(id)}">${esc(id)}</option>`).join("");
  const dialog = $("#grid-move-dialog");
  if (!dialog.open) dialog.showModal();
}

function openGridAdd() {
  const grid = state.data?.grid || { vms: [], mounts: [] };
  const vms = (grid.vms || []).map((vm) => vm.id);
  if (!vms.length) {
    toast("No VMs in the grid", "warn");
    return;
  }
  $("#grid-add-vm").innerHTML = vms.map(
    (id) => `<option value="${esc(id)}">${esc(id)}</option>`).join("");
  $("#grid-add-name").value = "";
  $("#grid-add-addr").value = "";
  $("#grid-add-spec").value = "-";
  const used = new Set((grid.mounts || []).map(
    (mount) => Number(mount.desired_port || mount.port || 0)));
  let port = 5900;
  while (used.has(port)) port += 1;
  $("#grid-add-port").value = String(port);
  const dialog = $("#grid-add-dialog");
  if (!dialog.open) dialog.showModal();
}

function openScale(service) {
  const current = state.data?.fleetd?.services?.[service] || {};
  state.scaleService = service;
  $("#scale-service").value = service;
  $("#scale-replicas").value = current.desired ?? 1;
  const dialog = $("#scale-dialog");
  if (!dialog.open) dialog.showModal();
  window.setTimeout(() => $("#scale-replicas").focus(), 40);
}

function fileToBase64(file) {
  return new Promise((resolve, reject) => {
    const reader = new FileReader();
    reader.onload = () => {
      const result = String(reader.result || "");
      resolve(result.includes(",") ? result.split(",")[1] : "");
    };
    reader.onerror = () => reject(new Error("cannot read file"));
    reader.readAsDataURL(file);
  });
}

async function loadClients() {
  const select = $("#app-device");
  select.innerHTML = '<option value="">adb default</option>';
  try {
    const data = await api("/api/clients");
    const devices = (data.devices || []).filter((device) => device.state === "device");
    for (const device of devices) {
      const label = [device.serial, device.model].filter(Boolean).join(" · ");
      select.append(new Option(label, device.serial));
    }
    if (devices.length > 1) {
      select.append(new Option("all connected clients", "all"));
    }
    if (!devices.length) {
      select.append(new Option("no connected clients", "", true, true));
    } else {
      select.value = devices.length > 1 ? "all" : devices[0].serial;
    }
  } catch (err) {
    toast(`Cannot list clients: ${err.message}`, "warn");
  }
}

function openServerDialog() {
  $("#server-name").value = "";
  $("#server-file").value = "";
  $("#server-source").value = "";
  $("#server-replicas").value = "1";
  $("#server-ram").value = "512";
  $("#server-health").value = "";
  $("#server-persistent").checked = false;
  $("#server-force").checked = false;
  const dialog = $("#server-dialog");
  if (!dialog.open) dialog.showModal();
  window.setTimeout(() => $("#server-name").focus(), 40);
}

async function installServerApp() {
  const name = $("#server-name").value.trim();
  if (!name) {
    toast("Name is required", "warn");
    return;
  }
  const file = $("#server-file").files[0];
  let data = "";
  let filename = "";
  try {
    if (file) {
      data = await fileToBase64(file);
      filename = file.name;
    }
  } catch (err) {
    toast(err.message, "bad");
    return;
  }
  const source = data ? "" : $("#server-source").value.trim();
  if (!data && !source) {
    toast("Choose a .dis file or give a host path", "warn");
    return;
  }
  try {
    const result = await api("/api/server/add", {
      method: "POST",
      body: {
        name,
        data,
        filename,
        source,
        replicas: Number($("#server-replicas").value),
        ram: Number($("#server-ram").value),
        health_path: $("#server-health").value.trim(),
        persistent: $("#server-persistent").checked,
        force: $("#server-force").checked,
        confirm: name,
      },
    });
    closeDialog("server");
    toast(`Installed server app ${result.name}`);
    await load({ silent: true });
  } catch (err) {
    toast(`Server install failed: ${err.message}`, "bad");
  }
}

function openAppDialog() {
  $("#app-name").value = "";
  $("#app-file").value = "";
  $("#app-source").value = "";
  $("#app-title").value = "";
  $("#app-snap").value = "";
  $("#app-mode").value = "once";
  $("#app-push").checked = true;
  $("#app-force").checked = false;
  $("#app-device").innerHTML = '<option value="">adb default</option>';
  loadClients();
  const dialog = $("#app-dialog");
  if (!dialog.open) dialog.showModal();
  window.setTimeout(() => $("#app-name").focus(), 40);
}

async function installApp() {
  const name = $("#app-name").value.trim();
  const file = $("#app-file").files[0];
  let data = "";
  let filename = "";
  try {
    if (file) {
      data = await fileToBase64(file);
      filename = file.name;
    }
  } catch (err) {
    toast(err.message, "bad");
    return;
  }
  const source = data ? "" : $("#app-source").value.trim();
  if (!name || (!data && !source)) {
    toast("Name and a .dis upload or path are required", "warn");
    return;
  }
  const push = $("#app-push").checked;
  if (data && !push) {
    toast("An uploaded .dis needs the push option enabled", "warn");
    return;
  }
  try {
    const result = await api("/api/apps/add", {
      method: "POST",
      body: {
        name,
        data,
        filename,
        source,
        title: $("#app-title").value.trim(),
        mode: $("#app-mode").value,
        snap: $("#app-snap").value.trim(),
        device: $("#app-device").value,
        push,
        force: $("#app-force").checked,
        confirm: name,
      },
    });
    closeDialog("app");
    const targets = (result.pushed || []).length
      ? ` → ${result.pushed.join(", ")}`
      : "";
    toast(`Installed client app ${result.name}${targets}`);
    await load({ silent: true });
  } catch (err) {
    toast(`Client install failed: ${err.message}`, "bad");
  }
}

function openApply() {
  $("#apply-name").value = "";
  $("#apply-text").value = "";
  const dialog = $("#apply-dialog");
  if (!dialog.open) dialog.showModal();
  window.setTimeout(() => $("#apply-name").focus(), 40);
}

async function loadDetail(name) {
  try {
    state.details[name] = await api(`/api/services/${encodeURIComponent(name)}`);
    if (state.view === "services") render();
  } catch (err) {
    toast(`Cannot load ${name}: ${err.message}`, "bad");
  }
}

function toggleService(name) {
  if (state.expanded.has(name)) {
    state.expanded.delete(name);
    render();
    return;
  }
  state.expanded.add(name);
  render();
  if (!state.details[name]) loadDetail(name);
}

async function setAutonomy(mode) {
  const apply = async () => {
    await runAction(`autonomy ${mode}`, "/api/autonomy", { mode });
  };
  if (mode === "execute") {
    askConfirm({
      title: "Enable execute autonomy?",
      message: "Agents will be able to apply changes immediately. Keep this mode narrow and watch the audit log.",
      confirmLabel: "Enable execute",
      danger: true,
      onConfirm: apply,
    });
    return;
  }
  await apply();
}

async function refreshLog() {
  if (!state.log) return;
  const { service, index } = state.log;
  try {
    const data = await api(`/api/logs/${encodeURIComponent(service)}/${index}`);
    $("#log-title").textContent = `Logs · ${service}[${index}]`;
    $("#log-sub").textContent = `${data.name} · ${fmtBytes(data.size)} · ${fmtAgo(data.mtime)}`;
    const body = $("#log-body");
    const atBottom = body.scrollTop + body.clientHeight >= body.scrollHeight - 40;
    body.textContent = data.text || "(empty log)";
    if (atBottom) body.scrollTop = body.scrollHeight;
  } catch (err) {
    $("#log-body").textContent = `Cannot read log: ${err.message}`;
  }
}

function openLog(service, index) {
  if (state.log && state.log.timer) window.clearInterval(state.log.timer);
  state.log = { service, index: Number(index), timer: null };
  const logs = (state.data?.logs || []).filter((log) => log.service === service);
  $("#log-tabs").innerHTML = logs.map((log) => `
    <button type="button" class="${log.index === Number(index) ? "active" : ""}"
            data-log-service="${esc(log.service)}" data-log-index="${esc(log.index)}">
      ${esc(log.index)} · ${fmtBytes(log.size)}
    </button>`).join("");
  $("#log-body").textContent = "Loading…";
  const dialog = $("#log-dialog");
  if (!dialog.open) dialog.showModal();
  refreshLog();
  state.log.timer = window.setInterval(refreshLog, 2000);
}

function onViewClick(event) {
  const button = event.target.closest("button, a");
  if (button) {
    if (button.dataset.nav) {
      setView(button.dataset.nav);
      return;
    }
    if (button.dataset.refresh) {
      load();
      return;
    }
    if (button.dataset.copy) {
      copyText(button.dataset.copy);
      return;
    }
    if (button.dataset.autonomy) {
      setAutonomy(button.dataset.autonomy);
      return;
    }
    if (button.dataset.approve) {
      const id = button.dataset.approve;
      askConfirm({
        title: "Approve this change?",
        message: "fleetd will apply the pending change and record the decision in the audit log.",
        confirmLabel: "Approve",
        onConfirm: () => runAction("approve", "/api/approve", { id }),
      });
      return;
    }
    if (button.dataset.abort) {
      const id = button.dataset.abort;
      askConfirm({
        title: "Abort this change?",
        message: "The pending change is discarded. Nothing is applied.",
        confirmLabel: "Abort",
        danger: true,
        onConfirm: () => runAction("abort", "/api/abort", { id }),
      });
      return;
    }
    if (button.dataset.logService) {
      openLog(button.dataset.logService, button.dataset.logIndex);
      return;
    }
    const action = button.dataset.action;
    const service = button.dataset.service;
    const appName = button.dataset.app;
    const mount = button.dataset.mount;
    const vm = button.dataset.vm;
    if (action === "grid-move" && mount && vm) {
      openGridMove(mount, vm);
      return;
    }
    if (action === "grid-remove" && mount && vm) {
      askConfirm({
        title: `Remove ${mount} from ${vm}?`,
        message: "The mount is removed from that VM's assignment; the agent kills its worker and the export stops.",
        confirmLabel: "Remove mount",
        danger: true,
        requireText: mount,
        onConfirm: () => runAction("remove mount", "/api/grid/remove",
          { name: mount, vm, confirm: mount }),
      });
      return;
    }
    if (action === "grid-vm" && vm) {
      const desired = button.dataset.desired || "";
      askConfirm({
        title: `${desired === "stopped" ? "Stop" : "Start"} ${vm}?`,
        message: "The host agent writes the desired VM state; running mounts on a stopped VM will go down.",
        confirmLabel: desired === "stopped" ? "Stop VM" : "Start VM",
        danger: desired === "stopped",
        requireText: vm,
        onConfirm: () => runAction(`VM ${desired}`, "/api/grid/vm",
          { vm, desired, confirm: vm }),
      });
      return;
    }
    if (action === "grid-add") {
      openGridAdd();
      return;
    }
    if (action === "new-tile") {
      openTileDialog();
      return;
    }
    if (action === "remove-app" && appName) {
      askConfirm({
        title: `Remove ${appName}?`,
        message: "The tile entry is deleted from the fleet registry. The .dis file stays on the tablet.",
        confirmLabel: "Remove app",
        danger: true,
        requireText: appName,
        onConfirm: () => runAction("remove app", "/api/apps/remove",
          { name: appName, confirm: appName }),
      });
      return;
    }
    if (action === "scale" && service) {
      openScale(service);
      return;
    }
    if (action === "apply") {
      openApply();
      return;
    }
    if (action === "install-app") {
      openAppDialog();
      return;
    }
    if (action === "install-server") {
      openServerDialog();
      return;
    }
    if (action === "reload") {
      askConfirm({
        title: "Reload pod files?",
        message: "fleetd re-reads the manifest and reconciles every service. Running replicas may restart.",
        confirmLabel: "Reload",
        requireText: "reload",
        onConfirm: () => runAction("reload", "/api/reload", { confirm: "reload" }),
      });
      return;
    }
    if (action === "restart" && service) {
      askConfirm({
        title: `Restart ${service}?`,
        message: "Every replica of this service is restarted. Clients reconnect through the router.",
        confirmLabel: "Restart",
        danger: true,
        requireText: service,
        onConfirm: () => runAction("restart", "/api/restart", { service, confirm: service }),
      });
      return;
    }
    if (action === "delete" && service) {
      askConfirm({
        title: `Delete ${service}?`,
        message: "The service is removed and its replicas stopped. Declared manifest pods should be removed from the manifest instead.",
        confirmLabel: "Delete service",
        danger: true,
        requireText: service,
        onConfirm: () => runAction("delete", "/api/delete", { service, confirm: service }),
      });
      return;
    }
  }
  const row = event.target.closest("[data-svc-toggle]");
  if (row) toggleService(row.dataset.svcToggle);
}

function copyText(text) {
  if (navigator.clipboard && window.isSecureContext) {
    navigator.clipboard.writeText(text).then(
      () => toast("Copied"),
      () => toast("Clipboard unavailable", "warn"));
    return;
  }
  const area = document.createElement("textarea");
  area.value = text;
  area.style.position = "fixed";
  area.style.opacity = "0";
  document.body.append(area);
  area.select();
  try {
    document.execCommand("copy");
    toast("Copied");
  } catch (err) {
    toast("Clipboard unavailable", "warn");
  }
  area.remove();
}

/* ---- wiring ----------------------------------------------------------- */

function wire() {
  document.querySelectorAll("#nav button").forEach((button) => {
    button.addEventListener("click", () => setView(button.dataset.view));
  });
  $("#refresh").addEventListener("click", () => load());
  $("#view").addEventListener("click", onViewClick);
  $("#banner").addEventListener("click", onViewClick);

  document.querySelectorAll("[data-close]").forEach((button) => {
    button.addEventListener("click", () => closeDialog(button.dataset.close));
  });
  document.querySelectorAll("dialog").forEach((dialog) => {
    dialog.addEventListener("click", (event) => {
      if (event.target === dialog) {
        const name = dialog.id.replace(/-dialog$/, "");
        closeDialog(name);
      }
    });
    dialog.addEventListener("close", () => {
      const name = dialog.id.replace(/-dialog$/, "");
      if (name === "confirm") {
        state.confirm = null;
        state.confirmText = null;
      }
      if (name === "log") {
        if (state.log && state.log.timer) window.clearInterval(state.log.timer);
        state.log = null;
      }
    });
  });

  $("#confirm-form").addEventListener("submit", async (event) => {
    event.preventDefault();
    if (state.confirmText) {
      const supplied = $("#confirm-type").value.trim();
      if (supplied !== state.confirmText) {
        toast(`Type ${state.confirmText} to confirm`, "warn");
        return;
      }
    }
    const callback = state.confirm;
    closeDialog("confirm");
    if (callback) await callback();
  });

  $("#scale-form").addEventListener("submit", async (event) => {
    event.preventDefault();
    const service = state.scaleService;
    const replicas = Number($("#scale-replicas").value);
    if (!service || !Number.isInteger(replicas) || replicas < 0 || replicas > 64) {
      toast("Replicas must be an integer from 0 to 64", "warn");
      return;
    }
    closeDialog("scale");
    await runAction(`scale ${service}`, "/api/scale", {
      service, replicas, confirm: service,
    });
  });

  $("#apply-form").addEventListener("submit", async (event) => {
    event.preventDefault();
    const name = $("#apply-name").value.trim();
    const text = $("#apply-text").value;
    if (!text.trim()) {
      toast("Pod text is required", "warn");
      return;
    }
    closeDialog("apply");
    await runAction("apply pod", "/api/apply", {
      name, text, confirm: name || "apply",
    });
  });

  $("#tile-form").addEventListener("submit", async (event) => {
    event.preventDefault();
    const name = $("#tile-name").value.trim();
    const content = $("#tile-content").value;
    const ttl = Number($("#tile-ttl").value || 0);
    if (!name) {
      toast("Tile name is required", "warn");
      return;
    }
    if (!Number.isInteger(ttl) || ttl < 0) {
      toast("TTL must be a non-negative integer", "warn");
      return;
    }
    closeDialog("tile");
    await runAction("create tile", "/api/tiles", {
      name,
      title: $("#tile-title").value.trim(),
      content,
      context: $("#tile-context").value.trim(),
      mode: $("#tile-mode").value,
      dis: $("#tile-dis").value.trim(),
      ttl_seconds: ttl,
      confirm: name,
    });
  });

  $("#grid-move-form").addEventListener("submit", async (event) => {
    event.preventDefault();
    const name = $("#grid-move-name").value;
    const from = $("#grid-move-from").value;
    const to = $("#grid-move-to").value;
    if (!name || !from || !to) {
      toast("Choose a target VM", "warn");
      return;
    }
    closeDialog("grid-move");
    await runAction("move mount", "/api/grid/move",
      { name, from, to, confirm: name });
  });

  $("#grid-add-form").addEventListener("submit", async (event) => {
    event.preventDefault();
    const vm = $("#grid-add-vm").value;
    const name = $("#grid-add-name").value.trim();
    const addr = $("#grid-add-addr").value.trim();
    const spec = $("#grid-add-spec").value.trim() || "-";
    const port = Number($("#grid-add-port").value);
    if (!vm || !name || !addr || !Number.isInteger(port) ||
        port < 1 || port > 65535) {
      toast("VM, name, address, and a valid port are required", "warn");
      return;
    }
    closeDialog("grid-add");
    await runAction("add mount", "/api/grid/add",
      { vm, name, addr, spec, port, confirm: name });
  });

  $("#app-form").addEventListener("submit", async (event) => {
    event.preventDefault();
    await installApp();
  });

  $("#server-form").addEventListener("submit", async (event) => {
    event.preventDefault();
    await installServerApp();
  });

  window.addEventListener("hashchange", () => {
    const view = window.location.hash.replace(/^#/, "");
    if (view && view !== state.view) setView(view, false);
  });

  document.addEventListener("visibilitychange", () => {
    if (!document.hidden && Date.now() - (state.data?.time || 0) * 1000 > 5000) {
      load({ silent: true });
    }
  });

  window.setInterval(() => {
    if (document.hidden) return;
    if (document.querySelector("dialog[open]")) return;
    load({ silent: true });
  }, 5000);
}

wire();
const initial = window.location.hash.replace(/^#/, "");
state.view = VIEWS[initial] ? initial : "overview";
document.querySelectorAll("#nav button").forEach((button) => {
  button.classList.toggle("active", button.dataset.view === state.view);
});
load();
