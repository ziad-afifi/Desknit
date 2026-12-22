/* Decoupled spotlight tour controller. */
const KEY = "desknit_tour_completed";
const STEPS = [
  ["sections", "Your Control Cockpit", "Group containers, backend, frontend, and seed scripts into collapsible sections with Run/Off controls."],
  ["import-repo", "Auto-Detect Any Project", "Pick a local folder and Desknit scans Docker, npm, Python, and seed scripts automatically."],
  ["logs", "Live Terminal Logs", "Inspect real-time stdout/stderr for any running task without juggling 6 terminal tabs."],
  ["llm-controls", "Resource-Safe AI Worker", "Use a tiny local 3B model (auto-sleeps to save RAM) or plug in your own API key. Destructive commands always require your click."],
  ["settings", "Connect Agents & Devices", "Enable MCP for coding agents, scan a QR code for LAN phone control, or toggle an optional Remote Tunnel."],
];
const mk = (t, c, x) => { const n = document.createElement(t); if (c) n.className = c; if (x) n.textContent = x; return n; };
const btn = (c, x, f) => { const b = mk("button", c, x); b.type = "button"; b.onclick = f; return b; };
const clamp = (v, lo, hi) => Math.max(lo, Math.min(v, hi));
const doneLocal = () => { try { return localStorage.getItem(KEY) === "1"; } catch { return false; } };

export function createTourController({ apiRequest }) {
  let active = false, i = 0, ring, card, countEl, titleEl, bodyEl, backBtn, nextBtn;

  const persist = () => {
    try { localStorage.setItem(KEY, "1"); } catch {}
    apiRequest?.("/api/ui/settings", { method: "PATCH", body: { tour_completed: true } }).catch(() => {});
  };

  function place() {
    if (!active || !ring || !card) return;
    const t = document.querySelector(`[data-tour="${STEPS[i][0]}"]`);
    const vw = innerWidth, vh = innerHeight, p = 6, m = 12;
    const cw = card.offsetWidth || 300, ch = card.offsetHeight || 150;
    const cs = card.style;
    if (!t) {
      ring.style.display = "none";
      cs.left = `${Math.max(m, (vw - cw) / 2)}px`;
      cs.top = `${Math.max(m, (vh - ch) / 2)}px`;
      return;
    }
    const r = t.getBoundingClientRect();
    const rx = Math.max(2, r.left - p), ry = Math.max(2, r.top - p);
    const rw = Math.max(24, Math.min(vw - rx - 2, r.width + p * 2));
    const rh = Math.max(24, Math.min(vh - ry - 2, r.height + p * 2));
    Object.assign(ring.style, { display: "block", left: `${rx}px`, top: `${ry}px`, width: `${rw}px`, height: `${rh}px` });
    let x = rx, y = ry + rh + m;
    if (y + ch > vh - m) y = ry - ch - m;
    if (y < m) { y = clamp(ry + 8, m, Math.max(m, vh - ch - m)); x = r.right + m + cw > vw - m ? r.left - cw - m : r.right + m; }
    cs.left = `${clamp(x, m, Math.max(m, vw - cw - m))}px`;
    cs.top = `${clamp(y, m, Math.max(m, vh - ch - m))}px`;
  }

  function render() {
    const [, title, body] = STEPS[i];
    countEl.textContent = `${i + 1} / ${STEPS.length}`;
    titleEl.textContent = title;
    bodyEl.textContent = body;
    backBtn.disabled = !i;
    nextBtn.textContent = i === STEPS.length - 1 ? "Done" : "Next";
    place();
  }

  function stop(done) {
    if (!active) return;
    active = false;
    removeEventListener("keydown", onKey, true);
    removeEventListener("resize", place);
    removeEventListener("scroll", place, true);
    ring?.remove(); card?.remove(); ring = card = null;
    if (done) persist();
  }

  const go = (d) => { const n = i + d; n >= STEPS.length ? stop(true) : n >= 0 && ((i = n), render()); };
  const onKey = (e) => {
    if (e.key === "Escape") { e.preventDefault(); stop(true); }
    else if (e.key === "ArrowRight") go(1);
    else if (e.key === "ArrowLeft") go(-1);
  };

  function start() {
    if (active) stop(false);
    active = true; i = 0;
    ring = mk("div", "dk-tour-ring");
    card = mk("div", "dk-tour-card");
    card.setAttribute("role", "dialog");
    card.setAttribute("aria-label", "Quick tour");
    const head = mk("div", "dk-tour-head");
    head.append(titleEl = mk("h3", "dk-tour-title"), countEl = mk("span", "dk-tour-count"));
    bodyEl = mk("p", "dk-tour-body");
    const acts = mk("div", "dk-tour-actions"), nav = mk("div", "dk-tour-nav");
    nav.append(backBtn = btn("dk-tour-btn", "Back", () => go(-1)), nextBtn = btn("dk-tour-btn dk-tour-primary", "Next", () => go(1)));
    acts.append(btn("dk-tour-btn dk-tour-skip", "Skip", () => stop(true)), nav);
    card.append(head, bodyEl, acts);
    document.body.append(ring, card);
    addEventListener("keydown", onKey, true);
    addEventListener("resize", place);
    addEventListener("scroll", place, true);
    render();
  }

  return { start, maybeAutoStart: (ui) => { if (ui?.onboarding_completed && !ui?.tour_completed && !doneLocal()) start(); } };
}
