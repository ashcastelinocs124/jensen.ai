/* jensen.ai dashboard. Polls the API once a second and updates the page in place. */
(() => {
  "use strict";
  const $ = (id) => document.getElementById(id);
  const page = document.body.dataset.page;
  const GLYPH = { ok: "✓", late: "⚠", waiting: "…", info: "•", done: "✓" };
  const COLOR = { ok: "#7ddc7a", late: "#ff9b91", waiting: "#f5c451", info: "#8cc8ff", done: "#7ddc7a" };
  const ACTOR = { planning: "Planning Agent", tracking: "Tracking Agent", human: "You" };
  const esc = (s) => String(s ?? "").replace(/[&<>"']/g,
    (c) => ({ "&": "&amp;", "<": "&lt;", ">": "&gt;", '"': "&quot;", "'": "&#39;" }[c]));
  const fmt = (n) => Number(n).toLocaleString("en-US");
  const plural = (n, word) => `${fmt(n)} ${word}${n === 1 ? "" : word.endsWith("ch") ? "es" : "s"}`;
  const tag = (state, text) => `<span class="tag ${esc(state)}"><span aria-hidden="true">${GLYPH[state] || "•"}</span> ${esc(text)}</span>`;
  const WORD = { ok: "on time", late: "late", waiting: "waiting", info: "idle", done: "done" };

  let state = null;          // last JSON from the API
  let lastDecision = null;   // highest decision id already announced
  let lastNotice = "";
  let actionError = "";      // error from a header control; stays until the next successful action
  let lastBusy = null;
  let lastSpoken = 0;

  /* Replace a region's HTML only when it changed, and keep keyboard focus where it was. */
  function setHTML(el, html) {
    if (!el || el.dataset.html === html) return;
    const active = document.activeElement;
    const key = active && el.contains(active) ? active.dataset.key : null;
    el.innerHTML = html;
    el.dataset.html = html;
    if (key) {
      const again = el.querySelector(`[data-key="${CSS.escape(key)}"]`);
      const fallback = el.hasAttribute("tabindex") ? el : el.closest(".card")?.querySelector("h2");
      if (again) again.focus({ preventScroll: true });
      else if (fallback) { fallback.setAttribute("tabindex", fallback.getAttribute("tabindex") ?? "-1"); fallback.focus({ preventScroll: true }); }
    }
    syncScroll();
  }

  /* A scroll region is a tab stop only while its content overflows. */
  function syncScroll() {
    for (const el of document.querySelectorAll("[data-scroll]")) {
      if (el === document.activeElement) continue;
      if (el.scrollWidth > el.clientWidth + 1) el.setAttribute("tabindex", "0");
      else el.removeAttribute("tabindex");
    }
  }

  async function api(path, body) {
    const res = await fetch(path, body === undefined ? {} : {
      method: "POST", headers: { "Content-Type": "application/json" }, body: JSON.stringify(body),
    });
    let data = null;
    try { data = await res.json(); } catch { /* no body */ }
    if (!res.ok) {
      const detail = data && data.detail;
      const text = typeof detail === "string" ? detail
        : Array.isArray(detail) ? detail.map((d) => d.msg).join(". ") : `Request failed (${res.status}).`;
      throw Object.assign(new Error(text), { status: res.status });
    }
    return data;
  }

  function announce(text) { $("live").textContent = text; }

  /* ---------- header ---------- */
  function renderHeader(s) {
    $("day").textContent = s.day;
    $("clock-state").textContent = s.paused ? "· paused" : "· running";
    $("btn-sim").textContent = s.paused ? "Resume simulation" : "Pause simulation";
    for (const name of ["planning", "tracking"]) {
      $(`btn-${name}`).textContent = `${s.agents[name].paused ? "Resume" : "Pause"} ${ACTOR[name]}`;
    }
    const speed = $("speed");
    if (document.activeElement !== speed) speed.value = String(s.speed);
    const failed = ["planning", "tracking"].filter((n) => s.agents[n].error);
    const same = failed.length === 2 && s.agents.planning.error === s.agents.tracking.error;
    const agentNotice = same ? `Both agents are paused: ${s.agents.planning.error}`
      : failed.map((n) => `${ACTOR[n]} is paused: ${s.agents[n].error}`).join(" ");
    const notice = [actionError, s.error, agentNotice].filter(Boolean).join(" ");
    if (notice !== lastNotice) { $("notice").textContent = notice; lastNotice = notice; }
    $("busy").textContent = s.busy ? `${ACTOR[s.busy]} is thinking. The clock waits until it decides.` : "";
    if (s.busy && s.busy !== lastBusy) announce(`${ACTOR[s.busy]} is thinking.`);
    lastBusy = s.busy;
  }

  function wireHeader() {
    const act = async (fn, done) => {
      try { await fn(); actionError = ""; await refresh(); if (done) announce(done()); }
      catch (e) { actionError = e.message; if (state) renderHeader(state); else $("notice").textContent = e.message; }
    };
    $("btn-sim").addEventListener("click", () => act(() => api("/api/sim", { paused: !state.paused }),
      () => (state.paused ? "Simulation paused." : "Simulation running.")));
    for (const name of ["planning", "tracking"]) {
      $(`btn-${name}`).addEventListener("click",
        () => act(() => api(`/api/agents/${name}`, { paused: !state.agents[name].paused }),
          () => `${ACTOR[name]} ${state.agents[name].paused ? "paused" : "resumed"}.`));
    }
    $("speed").addEventListener("change", (e) => act(() => api("/api/sim", { speed: Number(e.target.value) }),
      () => `Speed set to ${state.speed} days per second.`));
    $("btn-reset").addEventListener("click", () => {
      if (window.confirm("Start a new run? This erases the current simulation.")) {
        act(async () => { await api("/api/reset", {}); lastDecision = null; if (page === "order") location.href = "/"; },
          () => "New run started. The simulation is paused.");
      }
    });
  }

  /* ---------- decision log ---------- */
  function renderLog(decisions) {
    if (!decisions.length) {
      setHTML($("log"), '<p class="empty">No decisions yet.</p>');
      return;
    }
    const items = decisions.map((d) => {
      const who = ACTOR[d.actor] || d.actor;
      const button = d.can_override
        ? `<button type="button" class="btn small" data-key="ov-${d.id}" data-ov="${d.id}">Override<span class="sr"> the day ${d.day} ${esc(who)} decision${d.customer ? ` for ${esc(d.customer)}` : ""}</span></button>`
        : "";
      const why = d.why ? `<div class="why">${d.kind === "rejected" ? "Rejected because" : "Why"}: ${esc(d.why)}</div>` : "";
      return `<li><div><span class="who">${esc(who)}</span> <span class="when">Day ${d.day}</span></div>
        <div>${esc(d.text)}</div>${why}${button}</li>`;
    });
    setHTML($("log"), `<ul class="log" role="list">${items.join("")}</ul>`);
  }

  function announceNew(decisions) {
    const top = decisions.length ? decisions[0].id : 0;
    if (lastDecision !== null && top > lastDecision) {
      if (Date.now() - lastSpoken < 5000) return;      // hold them and summarise on a later poll
      const fresh = decisions.filter((d) => d.id > lastDecision);
      const latest = `${ACTOR[fresh[0].actor] || fresh[0].actor}: ${fresh[0].text}`;
      announce(fresh.length === 1 ? latest : `${top - lastDecision} new agent decisions. Latest: ${latest}`);
      lastSpoken = Date.now();
    }
    lastDecision = Math.max(top, lastDecision ?? 0);
  }

  /* ---------- world map ---------- */
  const proj = (lat, lon) => [(lon + 180) / 360 * 1000, (90 - lat) / 180 * 500];
  const CLUSTERS = {
    KR: { name: "South Korea", ids: ["hynix", "samsung"] },
    TW: { name: "Taiwan", ids: ["tsmc", "cowos", "assembly_tw"] },
  };
  const clusterOf = (id) => Object.keys(CLUSTERS).find((k) => CLUSTERS[k].ids.includes(id)) || null;
  const RANK = { late: 3, waiting: 2, info: 1, ok: 0, done: 0 };
  const worst = (states) => states.reduce((a, b) => (RANK[b] > RANK[a] ? b : a), "ok");
  // [text-anchor, dx, dy] for each label on the world view, placed away from its neighbours
  const LABEL = {
    KR: ["end", -12, 5], TW: ["middle", 0, 28], assembly_mx: ["end", -12, 20],
    "customer-1": ["start", 12, 5], "customer-2": ["end", -12, -4], "customer-3": ["end", -12, 5],
    "customer-4": ["end", -12, 18], "customer-5": ["end", -12, 5], "customer-6": ["end", -12, 5],
  };
  const HALO = 'paint-order="stroke" stroke="#04101e" stroke-linejoin="round"';

  /* Shared look for both maps: NASA Blue Marble photo (public domain), dimmed a little so labels
     stay readable. The drawn ocean and land sit underneath and show if the photo fails to load. */
  const earth = (p, x, y, w, h, coast) => {
    let grid = "";
    for (let lon = -150; lon <= 150; lon += 30) grid += `M${(lon + 180) / 0.36},0V500`;
    for (let lat = -60; lat <= 60; lat += 30) grid += `M0,${(90 - lat) / 0.36}H1000`;
    return `<defs>
        <radialGradient id="${p}-sea" gradientUnits="userSpaceOnUse" cx="500" cy="210" r="560">
          <stop offset="0" stop-color="#14406b"/><stop offset="0.6" stop-color="#0c2a4b"/><stop offset="1" stop-color="#061729"/>
        </radialGradient>
        <linearGradient id="${p}-land" gradientUnits="userSpaceOnUse" x1="0" y1="40" x2="0" y2="420">
          <stop offset="0" stop-color="#8f9c98"/><stop offset="0.16" stop-color="#4c6a52"/>
          <stop offset="0.36" stop-color="#6e6844"/><stop offset="0.55" stop-color="#35603f"/>
          <stop offset="0.74" stop-color="#6b6443"/><stop offset="0.9" stop-color="#48664d"/>
          <stop offset="1" stop-color="#8f9c98"/>
        </linearGradient>
        <filter id="${p}-relief" x="-5%" y="-5%" width="110%" height="110%">
          <feDropShadow dx="0" dy="${coast * 1.5}" stdDeviation="${coast * 1.5}" flood-color="#020a14" flood-opacity="0.9"/>
        </filter>
      </defs>
      <rect class="sea" x="${x}" y="${y}" width="${w}" height="${h}" fill="url(#${p}-sea)"/>
      <path class="land" d="${window.WORLD_PATH || ""}" fill="url(#${p}-land)" stroke="#c9d6c4" stroke-opacity="0.55" stroke-width="${coast * 0.5}" filter="url(#${p}-relief)"/>
      <image class="photo" href="/static/earth.jpg" x="0" y="0" width="1000" height="500" preserveAspectRatio="none"/>
      <rect class="photo" x="${x}" y="${y}" width="${w}" height="${h}" fill="#04101e" fill-opacity="0.28"/>
      <path d="${grid}" fill="none" stroke="#ffffff" stroke-opacity="0.07" stroke-width="${coast * 0.6}"/>`;
  };

  function worldPins(places) {
    const pins = [];
    for (const [key, c] of Object.entries(CLUSTERS)) {
      const members = places.filter((p) => c.ids.includes(p.id));
      if (!members.length) continue;
      const pts = members.map((p) => proj(p.lat, p.lon));
      pins.push({
        id: key, kind: "site", state: worst(members.map((p) => p.state)),
        label: `${c.name}: ${members.length} sites`,
        x: pts.reduce((a, p) => a + p[0], 0) / pts.length, y: pts.reduce((a, p) => a + p[1], 0) / pts.length,
      });
    }
    for (const p of places) {
      if (clusterOf(p.id)) continue;
      const [x, y] = proj(p.lat, p.lon);
      pins.push({ id: p.id, kind: p.kind, state: p.state, label: p.name, x, y });
    }
    return pins;
  }

  function mapSVG(s) {
    const pins = worldPins(s.places);
    const at = Object.fromEntries(pins.map((p) => [p.id, p]));
    const point = (id) => at[clusterOf(id) || id];
    let lines = "", labels = "", moving = 0, late = 0;
    const routes = [];
    for (const sh of s.shipments) {
      if (clusterOf(sh.from) && clusterOf(sh.to)) continue;     // drawn in the close-up
      const a = point(sh.from), b = point(sh.to);
      if (!a || !b) continue;
      moving += 1; late += sh.late ? 1 : 0;
      routes.push(`${plural(sh.batches, "batch")} from ${placeName(s, sh.from)} to ${placeName(s, sh.to)}${sh.late ? ", late" : ""}`);
      const style = sh.late
        ? 'stroke="#ff9b91" stroke-width="3" stroke-dasharray="9 6" marker-end="url(#m-late)"'
        : 'stroke="#e8eef2" stroke-width="2.5" marker-end="url(#m-ok)"';
      const text = `${sh.late ? "⚠ late, " : ""}${plural(sh.batches, "batch")}`;
      let lx, ly;
      if (Math.abs(b.x - a.x) > 500) {      // the short way round crosses the map edge
        const east = a.x > b.x;
        const ym = (a.y + b.y) / 2 - 40;
        const [e1, e2] = east ? [1000, 0] : [0, 1000];
        lines += `<path d="M${a.x.toFixed(1)},${a.y.toFixed(1)} Q ${(a.x + e1) / 2},${ym - 25} ${e1},${ym}" fill="none" stroke="${sh.late ? "#ff9b91" : "#e8eef2"}" stroke-width="2.5" ${sh.late ? 'stroke-dasharray="9 6"' : ""}/>`;
        lines += `<path d="M${e2},${ym} Q ${(b.x + e2) / 2},${ym - 25} ${b.x.toFixed(1)},${(b.y - 9).toFixed(1)}" fill="none" ${style}/>`;
        lx = east ? 990 : 10; ly = ym - 12;
        labels += `<text x="${lx}" y="${ly}" text-anchor="${east ? "end" : "start"}" font-size="13" fill="${sh.late ? "#ff9b91" : "#e8eef2"}">${esc(text)} → ${esc(placeName(s, sh.to))}</text>`;
      } else {
        const cx = (a.x + b.x) / 2, cy = Math.min(a.y, b.y) - Math.max(18, 0.2 * Math.abs(b.x - a.x));
        lines += `<path d="M${a.x.toFixed(1)},${a.y.toFixed(1)} Q ${cx.toFixed(1)},${cy.toFixed(1)} ${b.x.toFixed(1)},${(b.y - 9).toFixed(1)}" fill="none" ${style}/>`;
        lx = 0.25 * a.x + 0.5 * cx + 0.25 * b.x; ly = 0.25 * a.y + 0.5 * cy + 0.25 * b.y - 7;
        labels += `<text x="${lx.toFixed(1)}" y="${ly.toFixed(1)}" text-anchor="middle" font-size="13" fill="${sh.late ? "#ff9b91" : "#e8eef2"}">${esc(text)}</text>`;
      }
    }
    let shapes = "";
    for (const p of pins) {
      const col = COLOR[p.state] || COLOR.info;
      const [anchor, dx, dy] = LABEL[p.id] || ["start", 12, 5];
      shapes += p.kind === "customer"
        ? `<rect x="${(p.x - 6).toFixed(1)}" y="${(p.y - 6).toFixed(1)}" width="12" height="12" fill="${col}" stroke="#0f1419" stroke-width="2"/>`
        : `<circle cx="${p.x.toFixed(1)}" cy="${p.y.toFixed(1)}" r="7" fill="${col}" stroke="#0f1419" stroke-width="2"/>`;
      labels += `<text x="${(p.x + dx).toFixed(1)}" y="${(p.y + dy).toFixed(1)}" text-anchor="${anchor}" font-weight="700" fill="${col}">${GLYPH[p.state] || "•"} <tspan fill="#e8eef2">${esc(p.label)}</tspan></text>`;
    }
    const sites = s.places.filter((p) => p.kind === "site").length;
    const customers = s.places.length - sites;
    const desc = `${sites} sites and ${customers} customers. ${plural(moving, "route")} with batches on the move`
      + `${late ? `, ${late} of them late` : ""}. ${routes.join(". ")}${routes.length ? ". " : ""}The table of sites and customers below lists every place and its status.`;
    return `<svg viewBox="0 55 1000 340" role="img" aria-labelledby="map-title" aria-describedby="map-desc">
      <title id="map-title">World map of sites, customers and shipments</title>
      <desc id="map-desc">${esc(desc)}</desc>
      <defs>
        <marker id="m-ok" markerWidth="8" markerHeight="8" refX="7" refY="4" orient="auto"><path d="M0,0 L8,4 L0,8 z" fill="#e8eef2"/></marker>
        <marker id="m-late" markerUnits="userSpaceOnUse" markerWidth="20" markerHeight="20" viewBox="0 0 8 8" refX="7" refY="4" orient="auto"><path d="M0,0 L8,4 L0,8 z" fill="#ff9b91"/></marker>
      </defs>
      ${earth("w", 0, 55, 1000, 340, 1)}
      ${lines}${shapes}
      <g font-family="system-ui, sans-serif" font-size="13" stroke-width="4" ${HALO}>${labels}</g>
    </svg>`;
  }

  const placeName = (s, id) => (s.places.find((p) => p.id === id) || { name: id }).name;

  // close-up label positions: [text-anchor, dx, dy, pin nudge x, pin nudge y]
  const INSET = {
    hynix: ["start", 2.2, -0.6, 0.6, -0.5], samsung: ["end", -2.2, 2.6, -0.9, 0.9],
    tsmc: ["end", -2.2, 3.4, 0, 0], cowos: ["end", -2.2, -2.4, 0, 0], assembly_tw: ["start", 2.2, -0.6, 0, 0],
  };

  function insetSVG(s) {
    const pts = {};
    let shapes = "", labels = "", lines = "";
    const notes = [];
    for (const p of s.places) {
      const hint = INSET[p.id];
      if (!hint) continue;
      const [x0, y0] = proj(p.lat, p.lon);
      const x = x0 + hint[3], y = y0 + hint[4];
      pts[p.id] = [x, y];
      const col = COLOR[p.state] || COLOR.info;
      shapes += `<circle cx="${x.toFixed(2)}" cy="${y.toFixed(2)}" r="1.1" fill="${col}" stroke="#0f1419" stroke-width="0.3"/>`;
      labels += `<text x="${(x + hint[1]).toFixed(2)}" y="${(y + hint[2]).toFixed(2)}" text-anchor="${hint[0]}" font-weight="700">${esc(p.name)}</text>`
        + `<text x="${(x + hint[1]).toFixed(2)}" y="${(y + hint[2] + 2.8).toFixed(2)}" text-anchor="${hint[0]}" fill="${col}">${GLYPH[p.state] || "•"} ${esc(p.text)}</text>`;
      notes.push(`${p.name}: ${WORD[p.state] || p.state}, ${p.text}`);
    }
    for (const sh of s.shipments) {
      const a = pts[sh.from], b = pts[sh.to];
      if (!a || !b) continue;
      if (sh.late) notes.push(`Deliveries from ${placeName(s, sh.from)} to ${placeName(s, sh.to)} are late`);
      const mx = (a[0] + b[0]) / 2 - 4, my = (a[1] + b[1]) / 2;
      lines += sh.late
        ? `<path d="M${a[0].toFixed(2)},${a[1].toFixed(2)} Q ${mx.toFixed(2)},${my.toFixed(2)} ${b[0].toFixed(2)},${b[1].toFixed(2)}" fill="none" stroke="#ff9b91" stroke-width="0.7" stroke-dasharray="1.8 1.1"/>`
        : `<path d="M${a[0].toFixed(2)},${a[1].toFixed(2)} L${b[0].toFixed(2)},${b[1].toFixed(2)}" fill="none" stroke="#e8eef2" stroke-width="0.4"/>`;
      if (sh.late) labels += `<text x="${(mx - 2).toFixed(2)}" y="${my.toFixed(2)}" text-anchor="end" fill="#ff9b91">⚠ late</text>`;
    }
    return `<svg viewBox="798 134 90 60" role="img" aria-labelledby="inset-title" aria-describedby="inset-desc">
      <title id="inset-title">Close-up of South Korea and Taiwan</title>
      <desc id="inset-desc">${esc(notes.join(". "))}.</desc>
      ${earth("i", 798, 134, 90, 60, 0.3)}
      ${lines}${shapes}
      <g font-family="system-ui, sans-serif" font-size="2.3" fill="#e8eef2" stroke-width="0.7" ${HALO}>${labels}</g>
    </svg>`;
  }

  /* ---------- graph view ---------- */
  const NODES = [
    ["planning", "Planning Agent", 20, 143], ["hynix", "SK hynix", 190, 30], ["samsung", "Samsung", 190, 143],
    ["tsmc", "TSMC fab", 190, 256], ["cowos", "CoWoS packaging", 360, 143], ["assembly", "Assembly", 530, 143],
    ["shipping", "Shipping", 700, 143], ["distributor", "Distributor", 860, 30], ["oem_odm", "OEM / ODM", 860, 143],
    ["direct", "Direct buyer", 860, 256],
  ];
  const RECIPIENTS = ["distributor", "oem_odm", "direct"];

  function graphSVG(s) {
    let boxes = "";
    const notes = [];
    for (const [id, name, x, y] of NODES) {
      const n = s.nodes[id] || { state: "info", text: "" };
      const recipient = RECIPIENTS.includes(id);
      const col = recipient ? COLOR.info : (COLOR[n.state] || COLOR.info);
      const fill = recipient ? "#12303f" : n.state === "late" ? "#3a1614" : n.state === "waiting" ? "#3b2a10" : "#1e262f";
      const dash = n.state === "late" ? 'stroke-width="3" stroke-dasharray="8 4"' : 'stroke-width="2"';
      boxes += `<g data-node="${id}" data-key="node-${id}" tabindex="0" role="button" style="cursor:pointer" aria-label="${esc(name)}: ${esc(n.text)}. Show details.">`
        + `<rect x="${x}" y="${y}" width="140" height="54" rx="8" fill="${fill}" stroke="${col}" ${id === selectedNode ? 'stroke-width="4"' : dash}/>`
        + `<text x="${x + 70}" y="${y + 23}" text-anchor="middle" font-weight="700">${esc(name)}</text>`
        + `<text x="${x + 70}" y="${y + 43}" text-anchor="middle" fill="${col}" font-size="13">${recipient ? "" : (GLYPH[n.state] || "•") + " "}${esc(n.text)}</text></g>`;
      notes.push(recipient ? `${name}: ${n.text}` : `${name}: ${WORD[n.state] || n.state}, ${n.text}`);
    }
    const lateEdge = (id) => (s.nodes[id] && s.nodes[id].state === "late");
    const edge = (d, id) => (lateEdge(id)
      ? `<path d="${d}" fill="none" stroke="#ff9b91" stroke-width="3" stroke-dasharray="8 5" marker-end="url(#g-late)"/>`
      : `<path d="${d}" fill="none" stroke="#b4bfc9" stroke-width="2" marker-end="url(#g-ok)"/>`);
    const edges = [
      edge("M160,160 L186,62", ""), edge("M160,170 L186,170", ""), edge("M160,180 L186,278", ""),
      edge("M330,57 L356,160", "hynix"), edge("M330,170 L356,170", "samsung"), edge("M330,283 L356,180", "tsmc"),
      edge("M500,170 L526,170", ""), edge("M670,170 L696,170", ""),
      edge("M840,160 L856,62", "shipping"), edge("M840,170 L856,170", "shipping"), edge("M840,180 L856,278", "shipping"),
      '<path d="M430,143 C 430,96 770,96 770,139" fill="none" stroke="#b4bfc9" stroke-width="2" stroke-dasharray="3 5" marker-end="url(#g-ok)"/>',
    ].join("");
    return `<svg viewBox="0 0 1010 330" role="group" aria-labelledby="graph-title" aria-describedby="graph-desc">
      <title id="graph-title">Supply chain graph</title>
      <desc id="graph-desc">Orders flow from the Planning Agent to SK hynix, Samsung and the TSMC fab, then to CoWoS packaging, assembly, shipping, and one of three recipient types. OEM and ODM orders skip assembly. ${esc(notes.join(". "))}.</desc>
      <defs>
        <marker id="g-ok" markerWidth="8" markerHeight="8" refX="7" refY="4" orient="auto"><path d="M0,0 L8,4 L0,8 z" fill="#b4bfc9"/></marker>
        <marker id="g-late" markerUnits="userSpaceOnUse" markerWidth="16" markerHeight="16" viewBox="0 0 8 8" refX="7" refY="4" orient="auto"><path d="M0,0 L8,4 L0,8 z" fill="#ff9b91"/></marker>
      </defs>
      ${edges}
      <g font-family="system-ui, sans-serif" font-size="14" fill="#e8eef2">${boxes}
        <text x="600" y="92" text-anchor="middle" fill="#b4bfc9" font-size="13">OEM / ODM skips assembly</text>
      </g>
    </svg>`;
  }

  /* Details for the node the pointer or keyboard focus is on. They stay until another node is chosen. */
  let selectedNode = null;
  const HERE = {
    planning: (o) => o.status === "queued", tsmc: (o) => o.at === "tsmc",
    hynix: (o) => o.at === "hbm", samsung: (o) => o.at === "hbm",
    cowos: (o) => o.at === "cowos", assembly: (o) => o.at === "assembly", shipping: (o) => o.at === "shipping",
  };

  function renderNodeInfo(s) {
    const node = NODES.find((n) => n[0] === selectedNode);
    if (!node) {
      setHTML($("graph-info"), "Hover over a step, or move to it with the Tab key, to see its details.");
      return;
    }
    const [id, name] = node;
    const n = s.nodes[id] || { state: "info", text: "" };
    const recipient = RECIPIENTS.includes(id);
    const here = s.orders.filter(recipient ? (o) => o.type === id : HERE[id]);
    const what = recipient ? "Ongoing orders for this recipient type" : id === "planning" ? "Orders waiting for a plan" : "Orders at this step now";
    const list = here.length
      ? `<ul>${here.map((o) => `<li><a href="/orders/${o.id}" data-key="info-${o.id}">Order ${o.id}: ${esc(o.customer)}</a>, ${fmt(o.planned ?? o.expected)} GPUs, ${o.progress}% done</li>`).join("")}</ul>`
      : " none.";
    setHTML($("graph-info"), `<strong>${esc(name)}</strong> ${recipient ? "" : tag(n.state, n.text)}<br>${what}:${list}`);
  }

  function wireGraph() {
    const pick = (e) => {
      const g = e.target.closest?.("[data-node]");
      if (!g || g.dataset.node === selectedNode) return;
      selectedNode = g.dataset.node;
      if (state) { setHTML($("graph"), graphSVG(state)); renderNodeInfo(state); }
    };
    for (const type of ["mouseover", "focusin", "click"]) $("graph").addEventListener(type, pick);
  }

  /* ---------- tables ---------- */
  function orderStatus(o) {
    if (o.status === "queued") return tag("info", "Waiting for a plan");
    if (o.weeks_late) return tag("late", `At risk, ${plural(o.weeks_late, "week")} late`);
    if (o.shortfall) return tag("waiting", `${fmt(o.shortfall)} GPUs short`);
    if (o.extra) return tag("waiting", `${fmt(o.extra)} GPUs extra stock`);
    return tag("ok", "On track");
  }

  function renderPlaces(s) {
    const rows = s.places.map((p) => {
      const name = p.order_id ? `<a href="/orders/${p.order_id}" data-key="place-${esc(p.id)}">${esc(p.name)}</a>` : esc(p.name);
      return `<tr><th scope="row">${name}</th><td>${esc(p.role)}</td><td>${esc(p.location)}</td><td>${tag(p.state, p.text)}</td></tr>`;
    });
    setHTML($("places"), `<table><caption>Every place on the map and its status. A customer's name opens its newest order.</caption>
      <thead><tr><th scope="col">Place</th><th scope="col">Role</th><th scope="col">Location</th><th scope="col">Status</th></tr></thead>
      <tbody>${rows.join("")}</tbody></table>`);
  }

  function renderOrders(s) {
    if (!s.orders.length) { setHTML($("orders"), '<p class="empty">No ongoing orders yet.</p>'); return; }
    const rows = s.orders.map((o) => `<tr>
      <th scope="row"><a href="/orders/${o.id}" data-key="order-${o.id}">Order ${o.id}: ${esc(o.customer)}</a></th>
      <td>${esc(o.type_name)}</td>
      <td>${fmt(o.expected)}</td><td>${o.confirmed == null ? "not yet" : fmt(o.confirmed)}</td><td>${o.planned == null ? "not yet" : fmt(o.planned)}</td>
      <td>${esc(o.at_name)}</td><td>${o.progress}%</td><td>${orderStatus(o)}</td></tr>`);
    setHTML($("orders"), `<table><caption>${plural(s.orders.length, "order")} in progress. Select an order to open it.</caption>
      <thead><tr><th scope="col">Order</th><th scope="col">Recipient type</th><th scope="col">GPUs expected</th><th scope="col">GPUs confirmed</th><th scope="col">GPUs planned</th>
      <th scope="col">Now at</th><th scope="col">Progress</th><th scope="col">Status</th></tr></thead>
      <tbody>${rows.join("")}</tbody></table>`);
  }

  /* ---------- view switch ---------- */
  function setView(view) {
    const map = view !== "graph";
    $("map-card").hidden = !map;
    $("graph-card").hidden = map;
    $("view-map").setAttribute("aria-pressed", String(map));
    $("view-graph").setAttribute("aria-pressed", String(!map));
    $("tick-map").hidden = !map;
    $("tick-graph").hidden = map;
    syncScroll();
    try { localStorage.setItem("jensen.view", map ? "map" : "graph"); } catch { /* private mode */ }
  }

  /* ---------- order page ---------- */
  const orderId = page === "order" ? Number(location.pathname.split("/").pop()) : null;

  function renderOrderPage(o) {
    document.title = `jensen.ai: order ${o.id}, ${o.customer}`;
    $("order-h").textContent = `Order ${o.id}: ${o.customer}`;
    const list = o.orders.map((x) => `<li class="${x.id === o.id ? "sel" : ""}">
      <a href="/orders/${x.id}" data-key="order-${x.id}" ${x.id === o.id ? 'aria-current="page"' : ""}>Order ${x.id}: ${esc(x.customer)}</a>${x.id === o.id ? " (selected)" : ""}<br>
      ${esc(x.type_name)} · ${fmt(x.expected)} GPUs<br>${orderStatus(x)}</li>`);
    setHTML($("order-list"), list.length ? `<ul class="orders" role="list">${list.join("")}</ul>` : '<p class="empty">No ongoing orders.</p>');
    const fact = (k, v) => `<div><dt>${k}</dt><dd>${v}</dd></div>`;
    setHTML($("order-facts"), `<dl class="facts">
      ${fact("Recipient", esc(o.type_name))}${fact("Expected", `${fmt(o.expected)} GPUs`)}
      ${fact("Confirmed", o.confirmed == null ? "not yet" : `${fmt(o.confirmed)} GPUs`)}
      ${fact("Planned", o.planned == null ? "not yet" : `${fmt(o.planned)} GPUs`)}
      ${fact("Due", `day ${o.due_day}`)}${fact("Status", o.status === "finished" ? tag("done", "Finished") : orderStatus(o))}</dl>`);
    if (o.lines.length) {
      const text = { done: "Done", late: "Late", ok: "On time" };
      const rows = o.lines.map((l) => `<tr><th scope="row">${esc(l.part)}, ${esc(l.name)}</th>
        <td>${fmt(l.needed)}</td><td>${fmt(l.delivered)}</td><td>${tag(l.state, text[l.state])}</td></tr>`);
      setHTML($("order-lines"), `<table><caption>What NVIDIA needs to finish this order, and how far each supplier is.</caption>
        <thead><tr><th scope="col">Part and supplier</th><th scope="col">Needed</th><th scope="col">Delivered</th><th scope="col">Status</th></tr></thead>
        <tbody>${rows.join("")}</tbody></table>`);
    } else {
      setHTML($("order-lines"), '<p class="empty">No plan yet. The Planning Agent has not planned this order.</p>');
    }
    const steps = o.path.map((p) => `<li class="${p.current ? "now" : ""}" ${p.current ? 'aria-current="step"' : ""}>${esc(p.name)}
      <small>${p.current ? "Now: " : p.done ? '<span aria-hidden="true">✓ </span>Done: ' : ""}${esc(p.text)}</small></li>`);
    setHTML($("order-path"), `<ol class="steps" role="list" aria-labelledby="path-h">${steps.join("")}</ol>`);
  }

  /* ---------- override dialog ---------- */
  let current = null;       // decision being overridden
  const dlg = $("ov");
  const mode = () => dlg.querySelector('input[name="ov-mode"]:checked').value;

  function openOverride(d) {
    current = d;
    const p = d.payload;
    const order = (state.orders || []).find((o) => o.id === d.order_id) || state;
    $("ov-title").textContent = `Override a ${ACTOR[d.actor] || d.actor} decision`;
    $("ov-what").textContent = `Day ${d.day}: ${d.text}`;
    clearError();
    $("ov-why").value = "";
    const plan = d.kind === "plan";
    $("ov-choice").hidden = plan;
    $("ov-split").hidden = !plan;
    dlg.querySelector('input[value="undo"]').checked = true;
    const amount = $("ov-amount");
    amount.disabled = !plan;
    if (plan) {
      const lo = Math.ceil(order.expected * 0.5 / 500) * 500, hi = order.expected * 2;
      $("ov-amount-label").textContent = `GPUs to build (${fmt(lo)} to ${fmt(hi)}, in steps of 500)`;
      // Start from the order as it is now, so applying does not silently undo later top-ups or moves.
      Object.assign(amount, { min: lo, max: hi, step: 500, value: order.planned ?? p.gpus });
      $("ov-hynix-label").textContent = "SK hynix stacks (0 to 8 for each GPU; Samsung gets the rest)";
      Object.assign($("ov-hynix"), { min: 0, step: 1, value: order.hynix_needed ?? p.hynix_stacks });
    } else if (d.kind === "shift_hbm") {
      const names = { hynix: "SK hynix", samsung: "Samsung" };
      $("ov-undo-text").textContent = `Undo it. ${names[p.from]} keeps the stacks that are not yet delivered.`;
      $("ov-amount-label").textContent = `Stacks to move from ${names[p.from]} to ${names[p.to]} (0 to ${fmt(p.stacks)}). Available when "Change the amount" is chosen.`;
      Object.assign(amount, { min: 0, max: p.stacks, step: 1, value: p.stacks });
    } else {
      $("ov-undo-text").textContent = "Undo it. Cancel the part of the top-up that is not yet in production.";
      $("ov-amount-label").textContent = `Top-up GPUs (0 to ${fmt(p.gpus)}, in steps of 500). Available when "Change the amount" is chosen.`;
      Object.assign(amount, { min: 0, max: p.gpus, step: 500, value: p.gpus });
    }
    dlg.showModal();
  }

  const FIELDS = ["ov-amount", "ov-hynix", "ov-why"];
  function clearError() {
    $("ov-error").textContent = "";
    for (const id of FIELDS) { $(id).removeAttribute("aria-invalid"); $(id).removeAttribute("aria-describedby"); }
  }

  /* One channel for errors: the failing field is marked invalid, described by the message, and focused. */
  function fail(text, field) {
    clearError();
    $("ov-error").textContent = text;
    field.setAttribute("aria-invalid", "true");
    field.setAttribute("aria-describedby", "ov-error");
    field.blur();          // so a repeat error on the same field is read again
    field.focus();
  }

  function wireDialog() {
    $("log").addEventListener("click", (e) => {
      const b = e.target.closest("[data-ov]");
      if (!b) return;
      const d = state.decisions.find((x) => x.id === Number(b.dataset.ov));
      if (d) openOverride(d);
    });
    dlg.addEventListener("change", (e) => {
      if (e.target.name === "ov-mode") $("ov-amount").disabled = mode() !== "change";
    });
    $("ov-cancel").addEventListener("click", () => dlg.close());
    dlg.addEventListener("close", () => {
      const key = current ? `ov-${current.id}` : null;
      const applied = dlg.returnValue === "applied";
      current = null;
      dlg.returnValue = "";
      document.querySelector(`[data-key="${key}"]`)?.focus();
      refresh().then(() => {
        const opener = key && document.querySelector(`[data-key="${key}"]`);
        (opener || $("log-h")).focus();
        if (applied) { announce("Override applied."); lastSpoken = Date.now(); }
      });
    });
    $("ov-form").addEventListener("submit", async (e) => {
      e.preventDefault();
      const why = $("ov-why").value.trim();
      const plan = current.kind === "plan";
      const body = { why };
      const whole = (el) => (/^\d+$/.test(el.value.trim()) ? Number(el.value) : null);
      if (plan || mode() === "change") {
        body.amount = whole($("ov-amount"));
        if (body.amount === null) return fail("Amount: enter a whole number, 0 or more.", $("ov-amount"));
      } else {
        body.amount = null;
      }
      if (plan) {
        body.hynix_stacks = whole($("ov-hynix"));
        if (body.hynix_stacks === null) return fail("SK hynix stacks: enter a whole number, 0 or more.", $("ov-hynix"));
      }
      if (!why) return fail("Reason: enter why you are overriding this decision.", $("ov-why"));
      try {
        await api(`/api/decisions/${current.id}/override`, body);
        dlg.close("applied");
      } catch (err) {
        const field = /^Reason/.test(err.message) ? $("ov-why")
          : /hynix|Samsung|share/i.test(err.message) && plan ? $("ov-hynix")
            : $("ov-amount").disabled ? $("ov-why") : $("ov-amount");
        fail(err.message, field);
      }
    });
  }

  /* ---------- polling ---------- */
  async function refresh() {
    try {
      if (page === "order") {
        state = await api(`/api/orders/${orderId}`);
        renderHeader(state);
        renderOrderPage(state);
      } else {
        state = await api("/api/state");
        renderHeader(state);
        setHTML($("map"), mapSVG(state));
        setHTML($("inset"), insetSVG(state));
        setHTML($("graph"), graphSVG(state));
        renderNodeInfo(state);
        renderPlaces(state);
        renderOrders(state);
      }
      renderLog(state.decisions);
      announceNew(state.decisions);
    } catch (e) {
      if (page === "order" && e.status === 404) {
        $("order-h").textContent = "Order not found";
        setHTML($("order-facts"), `<p>${esc(e.message)} <a href="/">Back to the main screen</a>.</p>`);
        clearInterval(timer);
      } else {
        const text = "Cannot reach the simulation. Check that the app is still running.";
        if (lastNotice !== text) { $("notice").textContent = text; lastNotice = text; }
      }
    }
  }

  if (page === "index") {
    let saved = "map";
    try { saved = localStorage.getItem("jensen.view") || "map"; } catch { /* private mode */ }
    if (location.hash === "#graph" || location.hash === "#map") saved = location.hash.slice(1);
    setView(saved);
    $("view-map").addEventListener("click", () => setView("map"));
    $("view-graph").addEventListener("click", () => setView("graph"));
    wireGraph();
  }
  wireHeader();
  wireDialog();
  window.addEventListener("resize", syncScroll);
  const timer = setInterval(refresh, 1000);
  refresh();
})();
