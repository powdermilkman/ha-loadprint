// Loadprint live view: a bubble per running appliance, sized by power, plus a
// timeline of recent on/off events. Plain web component, no build step.

const PALETTE = [
  "#2f7ed8", "#e4572e", "#17a398", "#f3a712", "#8e44ad",
  "#d81e5b", "#3a9d23", "#c06c84", "#1b998b", "#ef8354",
  "#5c6bc0", "#a1785a",
];
const FIXED = {
  always_on: { fill: "#7c8591", label: "Always on" },
  other: { fill: "#a3abb5", label: "Other" },
  unmonitored: { fill: "transparent", stroke: "#7c8591", label: "Unmonitored" },
};

function hashColor(id) {
  let h = 0;
  for (const ch of id) h = (h * 31 + ch.charCodeAt(0)) >>> 0;
  return PALETTE[h % PALETTE.length];
}

function colorFor(b) {
  return FIXED[b.kind] ? FIXED[b.kind].fill : hashColor(b.id);
}

function fmtW(w) {
  if (w == null) return "–";
  if (w >= 10000) return `${(w / 1000).toFixed(1)} kW`;
  if (w >= 1000) return `${(w / 1000).toFixed(2)} kW`;
  return `${Math.round(w)} W`;
}

function fmtDur(s) {
  if (s == null) return "";
  if (s < 90) return `${Math.round(s)} s`;
  if (s < 5400) return `${Math.round(s / 60)} min`;
  return `${(s / 3600).toFixed(1)} h`;
}

function esc(s) {
  return String(s).replace(/[&<>"']/g, (c) => ({ "&": "&amp;", "<": "&lt;", ">": "&gt;", '"': "&quot;", "'": "&#39;" })[c]);
}

class LoadprintPanel extends HTMLElement {
  constructor() {
    super();
    this.attachShadow({ mode: "open" });
    this._nodes = new Map();
    this._data = null;
    this._raf = null;
    this._unsub = null;
    this._size = { w: 600, h: 420 };
  }

  set hass(hass) {
    const first = !this._hass;
    this._hass = hass;
    if (this._menu) this._menu.hass = hass;
    if (first) this._start();
  }

  set narrow(narrow) {
    this._narrow = narrow;
    if (this._menu) this._menu.narrow = narrow;
  }

  set panel(_p) {}

  connectedCallback() {
    if (!this._field) this._render();
    this._ro = new ResizeObserver(() => this._measure());
    this._ro.observe(this._field);
    this._measure();
    if (this._hass && !this._unsub) this._start();
    this._loop();
  }

  disconnectedCallback() {
    if (this._unsub) {
      this._unsub.then((u) => u()).catch(() => {});
      this._unsub = null;
    }
    if (this._ro) this._ro.disconnect();
    cancelAnimationFrame(this._raf);
    this._raf = null;
  }

  _start() {
    if (!this.isConnected || this._unsub) return;
    this._unsub = this._hass.connection
      .subscribeMessage((msg) => this._update(msg), { type: "loadprint/subscribe" })
      .catch((err) => {
        this._unsub = null;
        this._status.textContent = `Loadprint isn't running (${err.message || err.code || err})`;
      });
  }

  _render() {
    this.shadowRoot.innerHTML = `
      <style>
        :host { display: block; height: 100%; background: var(--primary-background-color); color: var(--primary-text-color); font-family: var(--paper-font-body1_-_font-family, Roboto, sans-serif); }
        .toolbar { display: flex; align-items: center; gap: 8px; height: var(--header-height, 56px); padding: 0 12px; background: var(--app-header-background-color, var(--primary-color)); color: var(--app-header-text-color, white); }
        .toolbar h1 { font-size: 20px; font-weight: 400; margin: 0; flex: 1; }
        .wrap { display: grid; grid-template-columns: minmax(0, 1fr) 340px; gap: 16px; padding: 16px; height: calc(100% - var(--header-height, 56px)); box-sizing: border-box; }
        @media (max-width: 870px) { .wrap { grid-template-columns: 1fr; height: auto; } .field { height: 60vh; } }
        .card { background: var(--card-background-color, #fff); border-radius: var(--ha-card-border-radius, 12px); box-shadow: var(--ha-card-box-shadow, none); border: 1px solid var(--divider-color, #e0e0e0); overflow: hidden; display: flex; flex-direction: column; min-height: 0; }
        .head { display: flex; align-items: baseline; justify-content: space-between; padding: 14px 16px 6px; gap: 12px; }
        .total { font-size: 34px; font-weight: 500; letter-spacing: -0.5px; }
        .sub { color: var(--secondary-text-color); font-size: 13px; }
        .field { position: relative; flex: 1; min-height: 320px; }
        svg { position: absolute; inset: 0; width: 100%; height: 100%; }
        .bubble text { pointer-events: none; text-anchor: middle; font-family: inherit; }
        .bubble .name { font-size: 13px; font-weight: 500; }
        .bubble .watts { font-size: 12px; opacity: 0.9; }
        .legend { display: flex; flex-wrap: wrap; gap: 6px 14px; padding: 8px 16px 14px; font-size: 12px; color: var(--secondary-text-color); }
        .legend span::before { content: ""; display: inline-block; width: 10px; height: 10px; border-radius: 50%; margin-right: 5px; vertical-align: -1px; background: var(--c); border: 1px dashed var(--s, transparent); }
        .note { padding: 0 16px 12px; font-size: 13px; }
        .note a { color: var(--primary-color); }
        .timeline h2 { font-size: 16px; font-weight: 500; margin: 0; padding: 14px 16px 8px; }
        .events { overflow-y: auto; padding: 0 8px 12px; flex: 1; }
        .day { font-size: 12px; text-transform: uppercase; letter-spacing: 0.5px; color: var(--secondary-text-color); padding: 10px 8px 4px; }
        .ev { display: grid; grid-template-columns: 66px 14px 1fr; align-items: start; gap: 6px; padding: 6px 8px; border-radius: 8px; }
        .ev:hover { background: var(--secondary-background-color); }
        .ev time { color: var(--secondary-text-color); font-size: 13px; white-space: nowrap; font-variant-numeric: tabular-nums; }
        .dot { width: 10px; height: 10px; border-radius: 50%; margin-top: 4px; }
        .dot.off { background: transparent !important; border: 2px solid var(--c); width: 6px; height: 6px; }
        .what { font-size: 14px; }
        .what small { display: block; color: var(--secondary-text-color); font-size: 12px; }
        .empty { color: var(--secondary-text-color); padding: 24px 16px; font-size: 14px; }
      </style>
      <div class="toolbar"><ha-menu-button></ha-menu-button><h1>Loadprint</h1></div>
      <div class="wrap">
        <div class="card">
          <div class="head">
            <div><div class="total" id="total">–</div><div class="sub">whole house, now</div></div>
            <div class="sub" id="status"></div>
          </div>
          <div class="field" id="field"><svg id="svg"></svg></div>
          <div class="note" id="note"></div>
          <div class="legend">
            <span style="--c:${PALETTE[0]}">Named appliance or single-appliance circuit</span>
            <span style="--c:${FIXED.always_on.fill}">Always on</span>
            <span style="--c:${FIXED.other.fill}">Other (on circuits, not yet known)</span>
            <span style="--c:transparent;--s:${FIXED.unmonitored.stroke}">Unmonitored (not on any circuit)</span>
          </div>
        </div>
        <div class="card timeline">
          <h2>Recent activity</h2>
          <div class="events" id="events"><div class="empty">Waiting for data…</div></div>
        </div>
      </div>`;
    const $ = (id) => this.shadowRoot.getElementById(id);
    this._menu = this.shadowRoot.querySelector("ha-menu-button");
    if (this._hass) this._menu.hass = this._hass;
    this._menu.narrow = this._narrow;
    this._field = $("field");
    this._svg = $("svg");
    this._total = $("total");
    this._status = $("status");
    this._note = $("note");
    this._events = $("events");
  }

  _measure() {
    const r = this._field.getBoundingClientRect();
    if (r.width && r.height) this._size = { w: r.width, h: r.height };
  }

  _update(data) {
    this._data = data;
    this._total.textContent = fmtW(data.mains);
    this._status.textContent =
      data.status === "seeding" ? `Learning from history… ${Math.round(data.seed_progress)}%` : "";
    this._note.innerHTML =
      data.candidates > 0
        ? `${data.candidates} new appliance${data.candidates === 1 ? "" : "s"} waiting for a name in <a href="/config/repairs">Repairs</a>.`
        : "";
    this._syncNodes(data.bubbles || []);
    this._renderEvents(data.events || []);
  }

  _syncNodes(bubbles) {
    const { w, h } = this._size;
    const total = bubbles.reduce((s, b) => s + b.power, 0) || 1;
    // Fill about 45% of the field with bubble area.
    const k = Math.sqrt((0.45 * w * h) / (Math.PI * total));
    const seen = new Set();
    for (const b of bubbles) {
      seen.add(b.id);
      const target = Math.max(16, k * Math.sqrt(b.power));
      let n = this._nodes.get(b.id);
      if (!n) {
        const a = Math.random() * Math.PI * 2;
        n = { id: b.id, x: w / 2 + Math.cos(a) * w * 0.35, y: h / 2 + Math.sin(a) * h * 0.35, vx: 0, vy: 0, r: 2, el: null };
        this._nodes.set(b.id, n);
      }
      n.target = target;
      n.b = b;
      n.dying = false;
    }
    for (const n of this._nodes.values()) if (!seen.has(n.id)) n.dying = true;
  }

  _loop() {
    const step = () => {
      this._tick();
      this._raf = requestAnimationFrame(step);
    };
    if (!this._raf) this._raf = requestAnimationFrame(step);
  }

  _tick() {
    const { w, h } = this._size;
    const nodes = [...this._nodes.values()];
    for (const n of nodes) {
      const goal = n.dying ? 0 : n.target;
      n.r += (goal - n.r) * 0.12;
      n.vx += (w / 2 - n.x) * 0.004;
      n.vy += (h / 2 - n.y) * 0.004;
    }
    for (let i = 0; i < nodes.length; i++) {
      for (let j = i + 1; j < nodes.length; j++) {
        const a = nodes[i], b = nodes[j];
        const dx = b.x - a.x, dy = b.y - a.y;
        const d = Math.hypot(dx, dy) || 0.01;
        const min = a.r + b.r + 4;
        if (d < min) {
          const push = ((min - d) / d) * 0.5;
          const ox = dx * push, oy = dy * push;
          const wa = b.r / (a.r + b.r), wb = a.r / (a.r + b.r);
          a.x -= ox * wa; a.y -= oy * wa;
          b.x += ox * wb; b.y += oy * wb;
        }
      }
    }
    for (const n of nodes) {
      n.vx *= 0.8; n.vy *= 0.8;
      n.x += n.vx; n.y += n.vy;
      n.x = Math.min(Math.max(n.x, n.r + 2), w - n.r - 2);
      n.y = Math.min(Math.max(n.y, n.r + 2), h - n.r - 2);
      if (n.dying && n.r < 1) {
        if (n.el) n.el.remove();
        this._nodes.delete(n.id);
        continue;
      }
      this._draw(n);
    }
  }

  _draw(n) {
    const ns = "http://www.w3.org/2000/svg";
    const b = n.b;
    if (!n.el) {
      n.el = document.createElementNS(ns, "g");
      n.el.setAttribute("class", "bubble");
      n.el.innerHTML = `<title></title><circle></circle><text class="name"></text><text class="watts"></text>`;
      this._svg.appendChild(n.el);
    }
    const [title, circle, name, watts] = n.el.children;
    const fixed = FIXED[b.kind];
    const fill = colorFor(b);
    circle.setAttribute("r", n.r.toFixed(1));
    circle.setAttribute("fill", fill);
    circle.setAttribute("stroke", fixed && fixed.stroke ? fixed.stroke : "none");
    circle.setAttribute("stroke-width", fixed && fixed.stroke ? 2 : 0);
    circle.setAttribute("stroke-dasharray", fixed && fixed.stroke ? "5 4" : "");
    n.el.setAttribute("transform", `translate(${n.x.toFixed(1)},${n.y.toFixed(1)})`);
    const textColor = fill === "transparent" ? "var(--primary-text-color)" : "#fff";
    const big = n.r > 34;
    name.textContent = n.r > 22 ? b.name : "";
    name.setAttribute("fill", textColor);
    name.setAttribute("y", big ? -2 : 4);
    watts.textContent = big ? fmtW(b.power) : "";
    watts.setAttribute("fill", textColor);
    watts.setAttribute("y", 14);
    // Shrink long names to fit the circle.
    const maxChars = Math.max(3, Math.floor((n.r * 2 - 10) / 7));
    if (name.textContent.length > maxChars) name.textContent = name.textContent.slice(0, maxChars - 1) + "…";
    title.textContent = `${b.name}: ${fmtW(b.power)}`;
  }

  _renderEvents(events) {
    if (!events.length) {
      this._events.innerHTML = `<div class="empty">Nothing yet. Named appliances and single-appliance circuits show up here when they turn on and off.</div>`;
      return;
    }
    const lang = (this._hass && this._hass.locale && this._hass.locale.language) || undefined;
    const tf = new Intl.DateTimeFormat(lang, { hour: "numeric", minute: "2-digit" });
    const df = new Intl.DateTimeFormat(lang, { weekday: "long", month: "short", day: "numeric" });
    const today = new Date().toDateString();
    let lastDay = null;
    const rows = [];
    for (const e of events) {
      const d = new Date(e.t * 1000);
      const day = d.toDateString();
      if (day !== lastDay) {
        rows.push(`<div class="day">${day === today ? "Today" : esc(df.format(d))}</div>`);
        lastDay = day;
      }
      const id = e.appliance ? `app:${e.appliance}` : `run:${e.circuit}`;
      const c = hashColor(id);
      const on = e.kind === "on" || e.kind === "started";
      let text, detail = "";
      if (e.kind === "on") { text = `${esc(e.name)} turned on`; detail = e.power ? fmtW(e.power) : ""; }
      else if (e.kind === "off") { text = `${esc(e.name)} turned off`; detail = e.duration_s ? `ran ${fmtDur(e.duration_s)}` : ""; }
      else if (e.kind === "started") { text = `${esc(e.name)} started`; }
      else { text = `${esc(e.name)} finished`; detail = [e.duration_s ? fmtDur(e.duration_s) : "", e.energy_wh ? `${(e.energy_wh / 1000).toFixed(2)} kWh` : ""].filter(Boolean).join(", "); }
      rows.push(`<div class="ev"><time>${esc(tf.format(d))}</time><div class="dot ${on ? "" : "off"}" style="--c:${c};background:${c}"></div><div class="what">${text}${detail ? `<small>${esc(detail)}</small>` : ""}</div></div>`);
    }
    this._events.innerHTML = rows.join("");
  }
}

customElements.define("loadprint-panel", LoadprintPanel);
