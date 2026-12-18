// ANSI-to-HTML renderer and live WebSocket terminal log viewer.

const MAX_LOG_LINES = 500;
const RECONNECT_BASE_MS = 1000;
const RECONNECT_MAX_MS = 8000;

const ANSI_FG_COLORS = Object.freeze({
  30: "#4b5563",
  31: "#f87171",
  32: "#34d399",
  33: "#fbbf24",
  34: "#60a5fa",
  35: "#c084fc",
  36: "#22d3ee",
  37: "#e5e7eb",
  90: "#6b7280",
  91: "#fca5a5",
  92: "#6ee7b7",
  93: "#fde68a",
  94: "#93c5fd",
  95: "#d8b4fe",
  96: "#67e8f9",
  97: "#f9fafb",
});

// Matches CSI sequences (\x1b[...<letter>) and OSC sequences (\x1b]...\x07 or \x1b]...\x1b\\).
const ANSI_ESCAPE_RE = /\x1b(?:\[([0-9;]*)([A-Za-z])|\][^\x07\x1b]*(?:\x07|\x1b\\))/g;

function escapeHtml(value) {
  return String(value ?? "")
    .replace(/&/g, "&amp;")
    .replace(/</g, "&lt;")
    .replace(/>/g, "&gt;")
    .replace(/"/g, "&quot;")
    .replace(/'/g, "&#39;");
}

function buildStyleAttr(state) {
  const styles = [];
  if (state.color) styles.push(`color:${state.color}`);
  if (state.bold) styles.push("font-weight:700");
  if (state.dim) styles.push("opacity:0.65");
  return styles.join(";");
}

/**
 * Convert ANSI SGR-styled terminal text to safe HTML.
 * Input is HTML-escaped first so untrusted process output can never inject markup.
 */
export function ansiToHtml(text) {
  const escaped = escapeHtml(text);
  const state = { bold: false, dim: false, color: null };
  let openSpan = false;
  let result = "";
  let lastIndex = 0;

  ANSI_ESCAPE_RE.lastIndex = 0;
  let match;
  while ((match = ANSI_ESCAPE_RE.exec(escaped)) !== null) {
    result += escaped.slice(lastIndex, match.index);
    lastIndex = ANSI_ESCAPE_RE.lastIndex;

    const paramsRaw = match[1];
    const finalByte = match[2];
    if (finalByte !== "m") {
      // Strip non-SGR escape sequences without rendering control noise.
      continue;
    }

    const codes = paramsRaw === "" ? [0] : paramsRaw.split(";").map((part) => Number.parseInt(part || "0", 10));
    for (const code of codes) {
      if (Number.isNaN(code) || code === 0) {
        state.bold = false;
        state.dim = false;
        state.color = null;
      } else if (code === 1) {
        state.bold = true;
      } else if (code === 2) {
        state.dim = true;
      } else if (code === 39) {
        state.color = null;
      } else if (Object.prototype.hasOwnProperty.call(ANSI_FG_COLORS, code)) {
        state.color = ANSI_FG_COLORS[code];
      }
    }

    if (openSpan) {
      result += "</span>";
      openSpan = false;
    }
    const styleAttr = buildStyleAttr(state);
    if (styleAttr) {
      result += `<span style="${styleAttr}">`;
      openSpan = true;
    }
  }

  result += escaped.slice(lastIndex);
  if (openSpan) {
    result += "</span>";
  }
  return result;
}

function formatTimestamp(isoString) {
  if (!isoString) return "";
  const date = new Date(isoString);
  if (Number.isNaN(date.getTime())) return "";
  return date.toTimeString().slice(0, 8);
}

function buildWsUrl(actionId) {
  const protocol = window.location.protocol === "https:" ? "wss:" : "ws:";
  return `${protocol}//${window.location.host}/ws/logs/${actionId}`;
}

export class LogViewer {
  constructor(viewportEl, { onStatusChange } = {}) {
    this.viewportEl = viewportEl;
    this.onStatusChange = typeof onStatusChange === "function" ? onStatusChange : null;
    this.actionId = null;
    this.ws = null;
    this.connectionGen = 0;
    this.reconnectTimer = null;
    this.reconnectAttempts = 0;
    this.autoScroll = true;
    this.filterQuery = "";
    this.entries = [];
  }

  connect(actionId) {
    if (actionId === null || actionId === undefined) {
      this.disconnect();
      this.entries = [];
      this._renderEmpty("Select an action or click Run to stream live output.");
      return;
    }

    if (this.actionId === actionId && this.ws && this.ws.readyState <= WebSocket.OPEN) {
      return;
    }

    this._cleanupSocket();
    this.actionId = actionId;
    this.reconnectAttempts = 0;
    this.entries = [];
    this._renderEmpty("Connecting to log stream…");
    this._openSocket(actionId, ++this.connectionGen);
  }

  disconnect() {
    this.connectionGen += 1;
    this._cleanupSocket();
    this.actionId = null;
  }

  _cleanupSocket() {
    if (this.reconnectTimer !== null) {
      window.clearTimeout(this.reconnectTimer);
      this.reconnectTimer = null;
    }
    if (this.ws) {
      const oldWs = this.ws;
      this.ws = null;
      oldWs.onopen = null;
      oldWs.onmessage = null;
      oldWs.onerror = null;
      oldWs.onclose = null;
      try {
        oldWs.close();
      } catch {
        // Closing an already-closed socket can safely be ignored.
      }
    }
  }

  _openSocket(actionId, gen) {
    let socket;
    try {
      socket = new WebSocket(buildWsUrl(actionId));
    } catch {
      this._scheduleReconnect(actionId, gen);
      return;
    }
    this.ws = socket;

    socket.onopen = () => {
      if (gen !== this.connectionGen) return;
      this.reconnectAttempts = 0;
    };

    socket.onmessage = (event) => {
      // Ignore stale frames arriving from previously closed sockets.
      if (gen !== this.connectionGen) return;
      let payload;
      try {
        payload = JSON.parse(event.data);
      } catch {
        return;
      }

      if (payload.type === "backlog") {
        this.entries = Array.isArray(payload.logs) ? payload.logs.slice(-MAX_LOG_LINES) : [];
        if (this.onStatusChange && payload.status) {
          this.onStatusChange(actionId, payload.status);
        }
        this._renderAll();
      } else if (payload.type === "log") {
        this._appendEntry(payload);
      }
    };

    socket.onerror = () => {
      // onclose handles retry backoff.
    };

    socket.onclose = () => {
      if (gen !== this.connectionGen) return;
      this.ws = null;
      this._scheduleReconnect(actionId, gen);
    };
  }

  _scheduleReconnect(actionId, gen) {
    if (gen !== this.connectionGen || this.actionId !== actionId) return;
    const delay = Math.min(RECONNECT_BASE_MS * 2 ** this.reconnectAttempts, RECONNECT_MAX_MS);
    this.reconnectAttempts += 1;
    this.reconnectTimer = window.setTimeout(() => {
      if (gen !== this.connectionGen || this.actionId !== actionId) return;
      this._openSocket(actionId, gen);
    }, delay);
  }

  setFilter(query) {
    this.filterQuery = String(query ?? "").trim().toLowerCase();
    this._renderAll();
  }

  setAutoScroll(enabled) {
    this.autoScroll = Boolean(enabled);
    if (this.autoScroll) {
      this._scrollToBottom();
    }
  }

  clear() {
    this.entries = [];
    this._renderEmpty("No log output yet.");
  }

  _matchesFilter(entry) {
    if (!this.filterQuery) return true;
    const lineText = String(entry.line ?? "").toLowerCase();
    const streamText = String(entry.stream ?? "").toLowerCase();
    return lineText.includes(this.filterQuery) || streamText.includes(this.filterQuery);
  }

  _createLineElement(entry) {
    const row = document.createElement("div");
    row.className = "log-line";

    const ts = formatTimestamp(entry.timestamp);
    if (ts) {
      const tsEl = document.createElement("span");
      tsEl.className = "log-ts";
      tsEl.textContent = ts;
      row.appendChild(tsEl);
    }

    const stream = entry.stream || "stdout";
    if (stream === "stderr" || stream === "system") {
      const streamEl = document.createElement("span");
      streamEl.className = `log-stream log-stream-${stream}`;
      streamEl.textContent = stream;
      row.appendChild(streamEl);
    }

    const textEl = document.createElement("span");
    textEl.className = "log-text";
    textEl.innerHTML = ansiToHtml(entry.line ?? "");
    row.appendChild(textEl);

    return row;
  }

  _renderEmpty(message) {
    this.viewportEl.innerHTML = "";
    const empty = document.createElement("div");
    empty.className = "log-empty";
    empty.textContent = message;
    this.viewportEl.appendChild(empty);
  }

  _renderAll() {
    const visible = this.entries.filter((entry) => this._matchesFilter(entry));
    if (visible.length === 0) {
      const message = this.entries.length === 0 ? "No log output yet." : "No lines match the current filter.";
      this._renderEmpty(message);
      return;
    }

    const fragment = document.createDocumentFragment();
    for (const entry of visible) {
      fragment.appendChild(this._createLineElement(entry));
    }
    this.viewportEl.innerHTML = "";
    this.viewportEl.appendChild(fragment);
    if (this.autoScroll) {
      this._scrollToBottom();
    }
  }

  _appendEntry(entry) {
    this.entries.push(entry);
    if (this.entries.length > MAX_LOG_LINES) {
      this.entries.splice(0, this.entries.length - MAX_LOG_LINES);
    }

    if (!this._matchesFilter(entry)) {
      return;
    }

    const emptyPlaceholder = this.viewportEl.querySelector(".log-empty");
    if (emptyPlaceholder) {
      this.viewportEl.innerHTML = "";
    }

    this.viewportEl.appendChild(this._createLineElement(entry));
    while (this.viewportEl.childElementCount > MAX_LOG_LINES) {
      this.viewportEl.removeChild(this.viewportEl.firstElementChild);
    }

    if (this.autoScroll) {
      this._scrollToBottom();
    }
  }

  _scrollToBottom() {
    this.viewportEl.scrollTop = this.viewportEl.scrollHeight;
  }
}
