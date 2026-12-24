import { createActivityController } from "/js/activity.js";
import { createApprovalsController } from "/js/approvals.js";
import { createChatController } from "/js/chat.js";
import { copyText } from "/js/clipboard.js";
import { LogViewer } from "/js/logs.js";
import { createNetworkController } from "/js/network.js";
import { createSetupController } from "/js/setup_modal.js";
import { createTourController } from "/js/tour.js";
import { createYamlModalController } from "/js/yaml_modal.js";

const VALID_CATEGORIES = [
  "container",
  "frontend",
  "backend",
  "tests",
  "preview",
  "seeder",
  "custom",
];
const ACTIVE_STATES = new Set(["STARTING", "RUNNING", "EXTERNAL_RUNNING"]);
const TELEMETRY_INTERVAL_MS = 2000;
const STATUS_RECONNECT_BASE_MS = 1000;
const STATUS_RECONNECT_MAX_MS = 8000;
const TOAST_DURATION_MS = 4000;
const THEME_STORAGE_KEY = "desknit-theme";
const QUIET_STATUS_STATES = new Set(["STOPPED", "SUCCESS"]);
const SVG_NS = "http://www.w3.org/2000/svg";

const state = {
  sections: [],
  runtimes: new Map(),
  selectedActionId: null,
  statusWs: null,
  statusReconnectAttempts: 0,
  statusReconnectTimer: null,
  confirmCallback: null,
  importDraft: null,
  actionMode: "single",
  chainSteps: [],
  editingActionId: null,
  openMenuEl: null,
};

const el = {};
let logViewer = null;
let chatController = null;
let approvalsController = null;
let activityController = null;
let networkController = null;
let yamlModalController = null;
let setupController = null;
let tourController = null;

function cacheElements() {
  el.telemetryCpu = document.getElementById("telemetry-cpu");
  el.telemetryRam = document.getElementById("telemetry-ram");
  el.telemetryTemp = document.getElementById("telemetry-temp");
  el.btnNewSection = document.getElementById("btn-new-section");
  el.btnImportRepo = document.getElementById("btn-import-repo");
  el.btnThemeToggle = document.getElementById("btn-theme-toggle");
  el.btnReplayTour = document.getElementById("btn-replay-tour");
  el.sectionsTotalCount = document.getElementById("sections-total-count");
  el.sectionsContainer = document.getElementById("sections-container");

  el.logTabs = document.getElementById("log-tabs");
  el.logActionDot = document.getElementById("log-action-dot");
  el.logActionName = document.getElementById("log-action-name");
  el.logActionStatus = document.getElementById("log-action-status");
  el.logFilter = document.getElementById("log-filter");
  el.logAutoScroll = document.getElementById("log-autoscroll");
  el.btnClearLogs = document.getElementById("btn-clear-logs");
  el.logViewport = document.getElementById("log-viewport");

  el.sectionModal = document.getElementById("section-modal");
  el.sectionModalTitle = document.getElementById("section-modal-title");
  el.sectionForm = document.getElementById("section-form");
  el.sectionId = document.getElementById("section-id");
  el.sectionName = document.getElementById("section-name");
  el.sectionDescription = document.getElementById("section-description");

  el.actionModal = document.getElementById("action-modal");
  el.actionModalTitle = document.getElementById("action-modal-title");
  el.actionForm = document.getElementById("action-form");
  el.actionId = document.getElementById("action-id");
  el.actionSectionId = document.getElementById("action-section-id");
  el.actionCategory = document.getElementById("action-category");
  el.actionName = document.getElementById("action-name");
  el.actionModeSingle = document.getElementById("action-mode-single");
  el.actionModeChain = document.getElementById("action-mode-chain");
  el.actionSingleFields = document.getElementById("action-single-fields");
  el.actionChainFields = document.getElementById("action-chain-fields");
  el.actionChainStepsList = document.getElementById("action-chain-steps-list");
  el.btnAddChainStep = document.getElementById("btn-add-chain-step");
  el.actionStartCmd = document.getElementById("action-start-cmd");
  el.actionStopCmd = document.getElementById("action-stop-cmd");
  el.actionCwd = document.getElementById("action-cwd");
  el.btnActionBrowseCwd = document.getElementById("btn-action-browse-cwd");
  el.actionEnvVars = document.getElementById("action-env-vars");
  el.actionStatusCmd = document.getElementById("action-status-cmd");
  el.actionOneShot = document.getElementById("action-one-shot");

  el.importModal = document.getElementById("import-modal");
  el.importModalTitle = document.getElementById("import-modal-title");
  el.importRepoPath = document.getElementById("import-repo-path");
  el.btnImportBrowse = document.getElementById("btn-import-browse");
  el.btnImportScan = document.getElementById("btn-import-scan");
  el.importBrowserHint = document.getElementById("import-browser-hint");
  el.importPreview = document.getElementById("import-preview");
  el.importConflictBanner = document.getElementById("import-conflict-banner");
  el.importConflictMessage = document.getElementById("import-conflict-message");
  el.importConflictTargetWrap = document.getElementById("import-conflict-target-wrap");
  el.importConflictTarget = document.getElementById("import-conflict-target");
  el.importModeDiffDesc = document.getElementById("import-mode-diff-desc");
  el.importModeOverrideDesc = document.getElementById("import-mode-override-desc");
  el.importSectionName = document.getElementById("import-section-name");
  el.importStackBadges = document.getElementById("import-stack-badges");
  el.importSelectAll = document.getElementById("import-select-all");
  el.importActionsTbody = document.getElementById("import-actions-tbody");
  el.btnImportConfirm = document.getElementById("btn-import-confirm");

  el.confirmModal = document.getElementById("confirm-modal");
  el.confirmTitle = document.getElementById("confirm-modal-title");
  el.confirmMessage = document.getElementById("confirm-modal-message");
  el.btnConfirmDelete = document.getElementById("btn-confirm-delete");

  el.toastContainer = document.getElementById("toast-container");
}

function getStoredTheme() {
  try {
    return window.localStorage.getItem(THEME_STORAGE_KEY) === "light" ? "light" : "dark";
  } catch {
    return "dark";
  }
}

function buildThemeIcon(theme) {
  const svg = document.createElementNS(SVG_NS, "svg");
  svg.setAttribute("viewBox", "0 0 24 24");
  svg.setAttribute("width", "16");
  svg.setAttribute("height", "16");
  svg.setAttribute("fill", "none");
  svg.setAttribute("stroke", "currentColor");
  svg.setAttribute("stroke-width", "1.75");
  svg.setAttribute("stroke-linecap", "round");
  svg.setAttribute("stroke-linejoin", "round");
  svg.setAttribute("aria-hidden", "true");

  if (theme === "light") {
    // Moon icon when in light mode so clicking switches back to dark.
    const path = document.createElementNS(SVG_NS, "path");
    path.setAttribute("d", "M21 12.79A9 9 0 1 1 11.21 3 7 7 0 0 0 21 12.79z");
    svg.appendChild(path);
  } else {
    // Sun icon when in dark mode so clicking switches to light.
    const circle = document.createElementNS(SVG_NS, "circle");
    circle.setAttribute("cx", "12");
    circle.setAttribute("cy", "12");
    circle.setAttribute("r", "4");
    svg.appendChild(circle);
    const rays = document.createElementNS(SVG_NS, "path");
    rays.setAttribute(
      "d",
      "M12 2v2M12 20v2M4.93 4.93l1.41 1.41M17.66 17.66l1.41 1.41M2 12h2M20 12h2M4.93 19.07l1.41-1.41M17.66 6.34l1.41-1.41"
    );
    svg.appendChild(rays);
  }
  return svg;
}

function applyTheme(theme) {
  const normalized = theme === "light" ? "light" : "dark";
  document.documentElement.dataset.theme = normalized;
  if (el.btnThemeToggle) {
    el.btnThemeToggle.replaceChildren(buildThemeIcon(normalized));
    const nextLabel = normalized === "light" ? "Switch to Dark theme" : "Switch to Light theme";
    el.btnThemeToggle.title = nextLabel;
    el.btnThemeToggle.setAttribute("aria-label", nextLabel);
  }
}

function toggleTheme() {
  const next = document.documentElement.dataset.theme === "light" ? "dark" : "light";
  try {
    window.localStorage.setItem(THEME_STORAGE_KEY, next);
  } catch {
    // Ignore storage errors inside restricted contexts.
  }
  applyTheme(next);
}

function closeOpenOverflowMenu() {
  if (!state.openMenuEl) return;
  state.openMenuEl.classList.add("hidden");
  const trigger = state.openMenuEl.previousElementSibling;
  if (trigger) {
    trigger.setAttribute("aria-expanded", "false");
  }
  state.openMenuEl = null;
}

function formatMiddleTruncatedPath(rawPath, maxLen = 44) {
  const text = String(rawPath ?? "").trim();
  if (text.length <= maxLen) return text;
  const segments = text.split(/[\\/]/).filter(Boolean);
  if (segments.length <= 2) {
    const keepStart = Math.max(8, Math.floor((maxLen - 1) * 0.55));
    const keepEnd = Math.max(8, maxLen - 1 - keepStart);
    return `${text.slice(0, keepStart)}…${text.slice(-keepEnd)}`;
  }
  const sep = text.includes("\\") ? "\\" : "/";
  const rootPrefix = text.startsWith("/") ? "/" : "";
  const tail = segments[segments.length - 1];
  const firstTwo = `${rootPrefix}${segments[0]}${sep}${segments[1]}`;
  const candidate = `${firstTwo}${sep}…${sep}${tail}`;
  if (candidate.length <= maxLen) return candidate;
  const shortHead = `${rootPrefix}${segments[0]}`;
  return `${shortHead}${sep}…${sep}${tail}`;
}

function populateCommandPreview(cmdEl, displayCmd) {
  const raw = String(displayCmd ?? "").trim();
  cmdEl.replaceChildren();
  if (!raw) return;

  // Match absolute venv python boilerplate and shorten it visually while keeping raw command in tooltip.
  const absVenvMatch = raw.match(
    /^["']?[^\s"']*?(\.venv[\\/]+bin[\\/]+python(?:3)?|\.venv[\\/]+Scripts[\\/]+python\.exe)["']?(\s+-u)?(\s+-[cm])?\s*(.*)$/
  );
  if (absVenvMatch) {
    const prefix = `${absVenvMatch[1]}${absVenvMatch[2] || ""}${absVenvMatch[3] || ""} `;
    const payload = absVenvMatch[4] || "";
    const prefixSpan = document.createElement("span");
    prefixSpan.className = "cmd-prefix";
    prefixSpan.textContent = prefix;
    const payloadSpan = document.createElement("span");
    payloadSpan.className = "cmd-payload";
    payloadSpan.textContent = payload;
    cmdEl.appendChild(prefixSpan);
    cmdEl.appendChild(payloadSpan);
    return;
  }

  // Dim common runner prefixes so the meaningful target/script stands out immediately.
  const runnerMatch = raw.match(/^(npm run|pnpm run|yarn|python3? -m|docker compose|uvicorn|pytest)\s+(.*)$/);
  if (runnerMatch) {
    const prefixSpan = document.createElement("span");
    prefixSpan.className = "cmd-prefix";
    prefixSpan.textContent = `${runnerMatch[1]} `;
    const payloadSpan = document.createElement("span");
    payloadSpan.className = "cmd-payload";
    payloadSpan.textContent = runnerMatch[2];
    cmdEl.appendChild(prefixSpan);
    cmdEl.appendChild(payloadSpan);
    return;
  }

  const payloadSpan = document.createElement("span");
  payloadSpan.className = "cmd-payload";
  payloadSpan.textContent = raw;
  cmdEl.appendChild(payloadSpan);
}

function hasNativeFolderPicker() {
  return Boolean(window.pywebview?.api?.pick_folder);
}

function showToast(message, type = "info") {
  const toast = document.createElement("div");
  toast.className = `toast toast-${type}`;
  toast.textContent = message;
  el.toastContainer.appendChild(toast);
  window.setTimeout(() => {
    toast.remove();
  }, TOAST_DURATION_MS);
}

async function apiRequest(path, options = {}) {
  const init = {
    method: options.method || "GET",
    headers: { ...(options.headers || {}) },
    // Prevent WebKitGTK/PyWebView from serving stale cached GET responses for dynamic API routes.
    cache: "no-store",
  };
  if (options.signal) {
    init.signal = options.signal;
  }
  if (options.body !== undefined) {
    init.headers["Content-Type"] = "application/json";
    init.body = JSON.stringify(options.body);
  }

  const response = await fetch(path, init);
  let data = null;
  const contentType = response.headers.get("content-type") || "";
  if (contentType.includes("application/json")) {
    data = await response.json().catch(() => null);
  }

  if (!response.ok) {
    const rawDetail = data?.detail;
    let detailMessage;
    if (rawDetail && typeof rawDetail === "object") {
      detailMessage = rawDetail.message || JSON.stringify(rawDetail);
    } else {
      detailMessage = rawDetail || `${response.status} ${response.statusText}`;
    }
    const err = new Error(detailMessage);
    // Attach HTTP status and structured detail so callers can handle 403/409 flows cleanly.
    err.status = response.status;
    if (rawDetail && typeof rawDetail === "object") {
      err.detail = rawDetail;
    }
    throw err;
  }
  return data;
}

function getActionById(actionId) {
  for (const section of state.sections) {
    for (const action of section.actions || []) {
      if (action.id === actionId) return action;
    }
  }
  return null;
}

function getRuntimeState(actionId) {
  return state.runtimes.get(actionId)?.state || "STOPPED";
}

function isActionActive(actionId) {
  return ACTIVE_STATES.has(getRuntimeState(actionId));
}

function setRuntime(actionId, runtime) {
  if (!runtime) return;
  state.runtimes.set(actionId, runtime);
}

function parseEnvVarsText(text) {
  const result = {};
  const lines = String(text ?? "").split(/\r?\n/);
  for (const rawLine of lines) {
    const line = rawLine.trim();
    if (!line || line.startsWith("#")) continue;
    const eqIdx = line.indexOf("=");
    if (eqIdx <= 0) {
      throw new Error(`Invalid environment variable line: "${line}". Expected KEY=VALUE.`);
    }
    const key = line.slice(0, eqIdx).trim();
    const value = line.slice(eqIdx + 1);
    result[key] = value;
  }
  return result;
}

function formatEnvVarsText(envVars) {
  if (!envVars || typeof envVars !== "object") return "";
  return Object.entries(envVars)
    .map(([key, value]) => `${key}=${value}`)
    .join("\n");
}

function openModal(modalEl) {
  modalEl.classList.remove("hidden");
}

function closeModal(modalEl) {
  modalEl.classList.add("hidden");
}

function openConfirmModal(message, onConfirm, { title = "Confirm Delete", confirmText = "Delete" } = {}) {
  if (el.confirmTitle) el.confirmTitle.textContent = title;
  if (el.btnConfirmDelete) el.btnConfirmDelete.textContent = confirmText;
  el.confirmMessage.textContent = message;
  state.confirmCallback = onConfirm;
  openModal(el.confirmModal);
}

/* Telemetry polling */
function updateTelemetryUI(snapshot) {
  if (!snapshot) return;
  const cpu = typeof snapshot.cpu_percent === "number" ? snapshot.cpu_percent.toFixed(1) : "--";
  const ramUsedGb =
    typeof snapshot.ram_used_mb === "number" ? (snapshot.ram_used_mb / 1024).toFixed(1) : "--";
  const ramTotalGb =
    typeof snapshot.ram_total_mb === "number" ? (snapshot.ram_total_mb / 1024).toFixed(1) : "--";
  const ramPct =
    typeof snapshot.ram_percent === "number" ? Math.round(snapshot.ram_percent) : "--";
  const tempLabel = snapshot.temperature_label || "N/A";

  el.telemetryCpu.textContent = `CPU ${cpu}%`;
  el.telemetryRam.textContent = `RAM ${ramUsedGb} / ${ramTotalGb} GB (${ramPct}%)`;
  el.telemetryRam.classList.toggle("telemetry-warn", Boolean(snapshot.ram_warning));
  el.telemetryTemp.textContent = `Temp ${tempLabel}`;
}

async function pollTelemetry() {
  try {
    const data = await apiRequest("/api/telemetry");
    updateTelemetryUI(data);
  } catch {
    // Keep last known telemetry values if a single poll fails.
  }
}

/* Live status WebSocket */
function buildStatusWsUrl() {
  const protocol = window.location.protocol === "https:" ? "wss:" : "ws:";
  return `${protocol}//${window.location.host}/ws/status`;
}

function connectStatusWs() {
  if (state.statusReconnectTimer !== null) {
    window.clearTimeout(state.statusReconnectTimer);
    state.statusReconnectTimer = null;
  }

  let socket;
  try {
    socket = new WebSocket(buildStatusWsUrl());
  } catch {
    scheduleStatusReconnect();
    return;
  }
  state.statusWs = socket;

  socket.onopen = () => {
    state.statusReconnectAttempts = 0;
  };

  socket.onmessage = (event) => {
    let payload;
    try {
      payload = JSON.parse(event.data);
    } catch {
      return;
    }

    if (payload.type === "snapshot" && payload.statuses) {
      for (const [key, runtime] of Object.entries(payload.statuses)) {
        setRuntime(Number(key), runtime);
      }
      refreshAllRuntimeUI();
      if (payload.pending_approvals !== undefined && approvalsController) {
        approvalsController.setPendingCount(payload.pending_approvals);
      }
    } else if (payload.type === "status" && payload.action_id !== undefined) {
      const actionId = Number(payload.action_id);
      setRuntime(actionId, payload);
      refreshActionRuntimeUI(actionId);
      refreshSectionCounts();
      renderLogTabs();
      refreshLogHeader();
    } else if (payload.type === "approval_created") {
      if (approvalsController) approvalsController.handleEvent(payload);
      if (chatController) chatController.handleApprovalEvent(payload);
      const summary = payload.approval?.summary || `#${payload.approval?.id ?? ""}`;
      showToast(`New approval required: ${summary}`, "info");
    } else if (payload.type === "approval_updated") {
      if (approvalsController) approvalsController.handleEvent(payload);
      if (chatController) chatController.handleApprovalEvent(payload);
    } else if (payload.type === "chat_message_added") {
      if (chatController) chatController.handleChatMessageAdded(payload.message);
    } else if (payload.type === "audit_log_added") {
      if (activityController) activityController.handleAuditEvent(payload);
    } else if (payload.type === "lan_sessions_updated") {
      if (networkController) networkController.handleLanSessionsEvent(payload);
    } else if (payload.type === "tunnel_updated") {
      if (networkController) networkController.handleTunnelEvent(payload);
    }
  };

  socket.onclose = () => {
    state.statusWs = null;
    scheduleStatusReconnect();
  };
}

function scheduleStatusReconnect() {
  const delay = Math.min(
    STATUS_RECONNECT_BASE_MS * 2 ** state.statusReconnectAttempts,
    STATUS_RECONNECT_MAX_MS
  );
  state.statusReconnectAttempts += 1;
  state.statusReconnectTimer = window.setTimeout(connectStatusWs, delay);
}

/* Data loading */
async function loadSections({ preserveSelection = true } = {}) {
  const sections = await apiRequest("/api/sections");
  state.sections = sections;
  for (const section of sections) {
    for (const action of section.actions || []) {
      if (action.runtime) {
        setRuntime(action.id, action.runtime);
      }
    }
  }

  if (preserveSelection && state.selectedActionId !== null && !getActionById(state.selectedActionId)) {
    state.selectedActionId = null;
    logViewer.connect(null);
  }

  renderSections();
  renderLogTabs();
  refreshLogHeader();
}

/* Rendering: Sections & Actions */
function formatExternalStatusLabel(runtime) {
  const ext = runtime?.external;
  if (ext?.port) return `EXTERNAL :${ext.port}`;
  if (ext?.provider === "docker") return "EXTERNAL (docker)";
  return "EXTERNAL";
}

function formatExternalTooltip(runtime) {
  const ext = runtime?.external;
  if (!ext) return "Running externally";
  const parts = [ext.provider_label || "External process"];
  if (ext.pid) parts.push(`PID ${ext.pid}`);
  if (ext.port) parts.push(`port ${ext.port}`);
  if (ext.command) parts.push(ext.command);
  return parts.join(" · ");
}

function createStatusPill(statusText, runtime = null) {
  const isExternal = statusText === "EXTERNAL_RUNNING";
  const pillClass = isExternal ? "status-pill status-external_running" : `status-pill status-${statusText}`;
  const dotClass = isExternal ? "status-dot dot-external_running" : `status-dot dot-${statusText}`;
  const displayLabel = isExternal ? formatExternalStatusLabel(runtime) : statusText;

  const pill = document.createElement("span");
  pill.className = pillClass;
  pill.title = isExternal ? formatExternalTooltip(runtime) : "";

  const dot = document.createElement("span");
  dot.className = dotClass;
  pill.appendChild(dot);

  const label = document.createElement("span");
  label.textContent = displayLabel;
  pill.appendChild(label);
  return pill;
}

function updateStatusPillElement(pillEl, statusText, runtime = null) {
  const isExternal = statusText === "EXTERNAL_RUNNING";
  const hidePill = QUIET_STATUS_STATES.has(statusText);
  pillEl.className = isExternal
    ? "status-pill status-external_running"
    : `status-pill status-${statusText}`;
  if (hidePill) {
    pillEl.classList.add("hidden");
  }
  pillEl.title = isExternal ? formatExternalTooltip(runtime) : "";
  const dot = pillEl.querySelector(".status-dot");
  if (dot) dot.className = isExternal ? "status-dot dot-external_running" : `status-dot dot-${statusText}`;
  const textSpan = pillEl.querySelector("span:last-child");
  if (textSpan) textSpan.textContent = isExternal ? formatExternalStatusLabel(runtime) : statusText;
}

function statusDotClassName(statusText) {
  return statusText === "EXTERNAL_RUNNING" ? "status-dot dot-external_running" : `status-dot dot-${statusText}`;
}

const WEB_URL_CATEGORIES = new Set(["preview", "frontend", "backend"]);

function isValidPort(value) {
  const num = Number(value);
  return Number.isInteger(num) && num >= 1 && num <= 65535;
}

function resolveActionUrl(action, runtime) {
  // 1. Live URL captured from stdout/stderr takes highest priority.
  const detected = typeof runtime?.detected_url === "string" ? runtime.detected_url.trim() : "";
  if (/^https?:\/\/\S+$/i.test(detected)) {
    return detected;
  }

  // 2. Externally probed listening port.
  const extPort = runtime?.external?.port;
  if (extPort !== undefined && extPort !== null && isValidPort(extPort)) {
    return `http://127.0.0.1:${Number(extPort)}`;
  }

  const cmd = String(action?.start_cmd ?? "");
  const envVars = action?.env_vars && typeof action.env_vars === "object" ? action.env_vars : {};

  // 3. Explicit port declared in start_cmd or env_vars.PORT.
  const portPatterns = [
    /(?:\s|^)(?:--port|-p)(?:=|\s+)(\d{1,5})(?=\s|$)/i,
    /\bhttp\.server\s+(\d{1,5})(?=\s|$)/i,
    /\brunserver\s+(?:[\w.\[\]:-]+:)?(\d{1,5})(?=\s|$)/i,
    /(?:127\.0\.0\.1|localhost|0\.0\.0\.0):(\d{1,5})(?=[/\s"']|$)/i,
  ];
  for (const pattern of portPatterns) {
    const match = cmd.match(pattern);
    if (match && isValidPort(match[1])) {
      return `http://127.0.0.1:${Number(match[1])}`;
    }
  }
  const envPortRaw = String(envVars.PORT ?? "").trim();
  if (/^\d{1,5}$/.test(envPortRaw) && isValidPort(envPortRaw)) {
    return `http://127.0.0.1:${Number(envPortRaw)}`;
  }

  // 4. Known framework defaults strictly for web/preview long-running actions.
  if (action?.is_one_shot || !WEB_URL_CATEGORIES.has(action?.category)) {
    return null;
  }
  const defaultPorts = [
    [/\bhttp\.server\b/i, 8000],
    [/\buvicorn\b|\bmanage\.py\s+runserver\b/i, 8000],
    [/\bflask\b/i, 5000],
    [/\bvite\b/i, 5173],
    [/\bnext\b/i, 3000],
    [/\bastro\b/i, 4321],
    [/\bnuxt\b/i, 3000],
    [/\bparcel\b/i, 1234],
  ];
  for (const [pattern, port] of defaultPorts) {
    if (pattern.test(cmd)) {
      return `http://127.0.0.1:${port}`;
    }
  }
  return null;
}

function buildGlobeIcon() {
  const svg = document.createElementNS(SVG_NS, "svg");
  svg.setAttribute("viewBox", "0 0 24 24");
  svg.setAttribute("width", "14");
  svg.setAttribute("height", "14");
  svg.setAttribute("fill", "none");
  svg.setAttribute("stroke", "currentColor");
  svg.setAttribute("stroke-width", "1.8");
  svg.setAttribute("stroke-linecap", "round");
  svg.setAttribute("stroke-linejoin", "round");
  svg.setAttribute("aria-hidden", "true");

  const circle = document.createElementNS(SVG_NS, "circle");
  circle.setAttribute("cx", "12");
  circle.setAttribute("cy", "12");
  circle.setAttribute("r", "9");
  svg.appendChild(circle);

  const equator = document.createElementNS(SVG_NS, "line");
  equator.setAttribute("x1", "3");
  equator.setAttribute("y1", "12");
  equator.setAttribute("x2", "21");
  equator.setAttribute("y2", "12");
  svg.appendChild(equator);

  const meridian = document.createElementNS(SVG_NS, "path");
  meridian.setAttribute("d", "M12 3a14.5 14.5 0 0 0 0 18 14.5 14.5 0 0 0 0-18");
  svg.appendChild(meridian);

  return svg;
}

async function openExternalUrl(url) {
  const cleanUrl = String(url ?? "").trim();
  if (!/^https?:\/\/\S+$/i.test(cleanUrl)) {
    return;
  }
  if (window.pywebview?.api?.open_url) {
    await window.pywebview.api.open_url(cleanUrl);
    return;
  }
  window.open(cleanUrl, "_blank", "noopener,noreferrer");
}

function renderActionRow(action) {
  const runtime = state.runtimes.get(action.id) || null;
  const runtimeState = runtime?.state || "STOPPED";
  const active = ACTIVE_STATES.has(runtimeState);

  const row = document.createElement("div");
  row.className = "action-row";
  row.dataset.actionId = String(action.id);
  if (state.selectedActionId === action.id) {
    row.classList.add("is-selected");
  }

  const body = document.createElement("div");
  body.className = "action-body";
  body.addEventListener("click", () => selectAction(action.id));

  const top = document.createElement("div");
  top.className = "action-top";

  const statusDot = document.createElement("span");
  statusDot.className = statusDotClassName(runtimeState);
  statusDot.dataset.role = "status-dot";
  statusDot.setAttribute("aria-hidden", "true");
  statusDot.title = runtimeState === "EXTERNAL_RUNNING" ? formatExternalTooltip(runtime) : runtimeState;
  top.appendChild(statusDot);

  const nameEl = document.createElement("span");
  nameEl.className = "action-name";
  nameEl.textContent = action.name;
  top.appendChild(nameEl);

  const catBadge = document.createElement("span");
  catBadge.className = `badge badge-cat badge-cat-${action.category}`;
  catBadge.textContent = action.category;
  top.appendChild(catBadge);

  const hasChainSteps = Array.isArray(action.steps) && action.steps.length > 0;
  if (hasChainSteps) {
    const chainBadge = document.createElement("span");
    chainBadge.className = "badge badge-chain";
    chainBadge.textContent = `chain · ${action.steps.length} steps`;
    top.appendChild(chainBadge);
  }

  if (action.is_one_shot) {
    const oneShotBadge = document.createElement("span");
    oneShotBadge.className = "badge badge-oneshot";
    oneShotBadge.textContent = "one-shot";
    top.appendChild(oneShotBadge);
  }

  body.appendChild(top);

  const cmdEl = document.createElement("div");
  cmdEl.className = "action-cmd";
  const displayCmd = hasChainSteps ? formatChainPreview(action.steps, action.start_cmd) : action.start_cmd;
  populateCommandPreview(cmdEl, displayCmd);
  cmdEl.title = `${displayCmd}\ncwd: ${action.cwd}`;
  body.appendChild(cmdEl);

  const controls = document.createElement("div");
  controls.className = "action-controls";

  const statusPill = createStatusPill(runtimeState, runtime);
  statusPill.dataset.role = "status-pill";
  if (QUIET_STATUS_STATES.has(runtimeState)) {
    statusPill.classList.add("hidden");
  }
  controls.appendChild(statusPill);

  const actionUrl = resolveActionUrl(action, runtime);
  const urlWrap = document.createElement("div");
  urlWrap.className = actionUrl ? "url-menu-wrap" : "url-menu-wrap hidden";
  urlWrap.dataset.role = "url-wrap";

  const urlBtn = document.createElement("button");
  urlBtn.type = "button";
  urlBtn.className = active ? "btn-icon row-url-btn is-live" : "btn-icon row-url-btn row-secondary-btn";
  urlBtn.dataset.role = "url-btn";
  urlBtn.dataset.url = actionUrl || "";
  urlBtn.title = actionUrl ? `Open or copy ${actionUrl}` : "Open or copy URL";
  urlBtn.setAttribute("aria-label", `Open or copy URL for ${action.name}`);
  urlBtn.setAttribute("aria-haspopup", "menu");
  urlBtn.setAttribute("aria-expanded", "false");
  urlBtn.appendChild(buildGlobeIcon());

  const urlPopover = document.createElement("div");
  urlPopover.className = "overflow-menu-popover url-menu-popover hidden";
  urlPopover.setAttribute("role", "menu");

  const urlHeader = document.createElement("div");
  urlHeader.className = "url-menu-header mono";
  urlHeader.dataset.role = "url-menu-label";
  urlHeader.textContent = actionUrl || "";
  urlHeader.title = actionUrl || "";
  urlPopover.appendChild(urlHeader);

  const urlDivider = document.createElement("div");
  urlDivider.className = "overflow-menu-divider";
  urlPopover.appendChild(urlDivider);

  urlPopover.appendChild(
    createOverflowMenuItem("Open in Browser", () => {
      const currentUrl = urlBtn.dataset.url;
      if (currentUrl) {
        void openExternalUrl(currentUrl);
      }
    })
  );
  urlPopover.appendChild(
    createOverflowMenuItem("Copy URL", async () => {
      const currentUrl = urlBtn.dataset.url;
      if (!currentUrl) return;
      const ok = await copyText(currentUrl);
      if (ok) {
        showToast(`Copied ${currentUrl}`, "success");
      } else {
        showToast("Failed to copy URL", "error");
      }
    })
  );

  urlBtn.addEventListener("click", (event) => {
    event.stopPropagation();
    const isAlreadyOpen = state.openMenuEl === urlPopover;
    closeOpenOverflowMenu();
    if (!isAlreadyOpen) {
      urlPopover.classList.remove("hidden");
      urlBtn.setAttribute("aria-expanded", "true");
      state.openMenuEl = urlPopover;
    }
  });

  urlWrap.appendChild(urlBtn);
  urlWrap.appendChild(urlPopover);
  controls.appendChild(urlWrap);

  const editBtn = document.createElement("button");
  editBtn.type = "button";
  editBtn.className = "btn-icon row-secondary-btn";
  editBtn.title = "Edit action";
  editBtn.setAttribute("aria-label", `Edit action ${action.name}`);
  editBtn.textContent = "✎";
  editBtn.addEventListener("click", (event) => {
    event.stopPropagation();
    openActionModal(action.section_id, action);
  });
  controls.appendChild(editBtn);

  const delBtn = document.createElement("button");
  delBtn.type = "button";
  delBtn.className = "btn-icon btn-icon-danger row-secondary-btn";
  delBtn.title = "Delete action";
  delBtn.setAttribute("aria-label", `Delete action ${action.name}`);
  delBtn.textContent = "🗑";
  delBtn.addEventListener("click", (event) => {
    event.stopPropagation();
    openConfirmModal(`Delete action "${action.name}"?`, async () => {
      await apiRequest(`/api/actions/${action.id}`, { method: "DELETE" });
      showToast(`Deleted action "${action.name}"`, "success");
      await loadSections();
    });
  });
  controls.appendChild(delBtn);

  const toggleBtn = document.createElement("button");
  toggleBtn.type = "button";
  toggleBtn.dataset.role = "toggle-btn";
  toggleBtn.className = active ? "btn btn-sm btn-off btn-row-toggle" : "btn btn-sm btn-run btn-row-toggle";
  toggleBtn.textContent = active ? "Off" : "Run";
  toggleBtn.addEventListener("click", async (event) => {
    event.stopPropagation();
    await toggleActionRunState(action.id);
  });
  controls.appendChild(toggleBtn);

  row.appendChild(body);
  row.appendChild(controls);
  return row;
}

function createOverflowMenuItem(label, onClick, { disabled = false, danger = false } = {}) {
  const item = document.createElement("button");
  item.type = "button";
  item.className = danger ? "overflow-menu-item is-danger" : "overflow-menu-item";
  item.setAttribute("role", "menuitem");
  item.textContent = label;
  item.disabled = disabled;
  item.addEventListener("click", (event) => {
    event.stopPropagation();
    closeOpenOverflowMenu();
    onClick();
  });
  return item;
}

function renderSectionCard(section, index, totalCount) {
  const actions = section.actions || [];
  const runningCount = actions.filter((a) => isActionActive(a.id)).length;

  const card = document.createElement("article");
  card.className = "section-card";
  card.dataset.sectionId = String(section.id);
  if (section.is_collapsed) {
    card.classList.add("is-collapsed");
  }

  const header = document.createElement("div");
  header.className = "section-header";

  const headerMain = document.createElement("div");
  headerMain.className = "section-header-main";

  const collapseBtn = document.createElement("button");
  collapseBtn.type = "button";
  collapseBtn.className = "btn-icon section-collapse-btn";
  collapseBtn.title = section.is_collapsed ? "Expand section" : "Collapse section";
  collapseBtn.setAttribute("aria-expanded", String(!section.is_collapsed));
  collapseBtn.textContent = section.is_collapsed ? "▸" : "▾";
  collapseBtn.addEventListener("click", () => toggleSectionCollapse(section));
  headerMain.appendChild(collapseBtn);

  const meta = document.createElement("div");
  meta.className = "section-meta";

  const titleRow = document.createElement("div");
  titleRow.className = "section-title-row";

  const title = document.createElement("h2");
  title.className = "section-title";
  title.textContent = section.name;
  titleRow.appendChild(title);

  const countBadge = document.createElement("span");
  countBadge.className = runningCount > 0 ? "section-count has-running" : "section-count";
  countBadge.dataset.role = "section-count";
  countBadge.textContent = `${runningCount}/${actions.length}`;
  countBadge.title = `${runningCount} of ${actions.length} running`;
  titleRow.appendChild(countBadge);

  meta.appendChild(titleRow);

  if (section.description) {
    const desc = document.createElement("p");
    desc.className = "section-desc";
    desc.title = section.description;
    if (section.description.startsWith("Imported from ")) {
      const rawPath = section.description.slice("Imported from ".length).trim();
      desc.textContent = `Imported from ${formatMiddleTruncatedPath(rawPath)}`;
    } else {
      desc.textContent = section.description;
    }
    meta.appendChild(desc);
  }
  headerMain.appendChild(meta);

  const controls = document.createElement("div");
  controls.className = "section-controls";

  const runAllBtn = document.createElement("button");
  runAllBtn.type = "button";
  runAllBtn.className = "btn btn-sm btn-run";
  runAllBtn.textContent = "Run All";
  runAllBtn.disabled = actions.length === 0;
  runAllBtn.addEventListener("click", () => runAllInSection(section.id));
  controls.appendChild(runAllBtn);

  const stopAllBtn = document.createElement("button");
  stopAllBtn.type = "button";
  stopAllBtn.dataset.role = "stop-all-btn";
  stopAllBtn.className = "btn btn-sm btn-off";
  stopAllBtn.textContent = "Stop All";
  stopAllBtn.disabled = runningCount === 0;
  stopAllBtn.addEventListener("click", () => stopAllInSection(section.id));
  controls.appendChild(stopAllBtn);

  const addActionBtn = document.createElement("button");
  addActionBtn.type = "button";
  addActionBtn.className = "btn btn-sm btn-secondary";
  addActionBtn.textContent = "+ Action";
  addActionBtn.addEventListener("click", () => openActionModal(section.id));
  controls.appendChild(addActionBtn);

  const linkedSourcePath =
    section.source_path ||
    (section.description && section.description.startsWith("Imported from ")
      ? section.description.slice("Imported from ".length).trim()
      : "");
  if (linkedSourcePath) {
    const rescanBtn = document.createElement("button");
    rescanBtn.type = "button";
    rescanBtn.className = "btn-icon";
    rescanBtn.title = "Rescan repo for new actions";
    rescanBtn.setAttribute("aria-label", `Rescan section ${section.name}`);
    rescanBtn.textContent = "↻";
    rescanBtn.addEventListener("click", () => openRescanModal(section, linkedSourcePath));
    controls.appendChild(rescanBtn);
  }

  const menuWrap = document.createElement("div");
  menuWrap.className = "overflow-menu-wrap";

  const menuBtn = document.createElement("button");
  menuBtn.type = "button";
  menuBtn.className = "btn-icon overflow-menu-trigger";
  menuBtn.title = "Section options";
  menuBtn.setAttribute("aria-label", `More options for section ${section.name}`);
  menuBtn.setAttribute("aria-haspopup", "menu");
  menuBtn.setAttribute("aria-expanded", "false");
  menuBtn.textContent = "⋯";

  const popover = document.createElement("div");
  popover.className = "overflow-menu-popover hidden";
  popover.setAttribute("role", "menu");

  popover.appendChild(
    createOverflowMenuItem("Move Up", () => moveSection(index, -1), { disabled: index === 0 })
  );
  popover.appendChild(
    createOverflowMenuItem("Move Down", () => moveSection(index, 1), {
      disabled: index === totalCount - 1,
    })
  );
  popover.appendChild(createOverflowMenuItem("Edit Section", () => openSectionModal(section)));

  const divider = document.createElement("div");
  divider.className = "overflow-menu-divider";
  popover.appendChild(divider);

  popover.appendChild(
    createOverflowMenuItem(
      "Delete Section",
      () => {
        openConfirmModal(
          `Delete section "${section.name}" and all ${actions.length} action(s) inside it?`,
          async () => {
            await apiRequest(`/api/sections/${section.id}`, { method: "DELETE" });
            showToast(`Deleted section "${section.name}"`, "success");
            await loadSections();
          }
        );
      },
      { danger: true }
    )
  );

  menuBtn.addEventListener("click", (event) => {
    event.stopPropagation();
    const isAlreadyOpen = state.openMenuEl === popover;
    closeOpenOverflowMenu();
    if (!isAlreadyOpen) {
      popover.classList.remove("hidden");
      menuBtn.setAttribute("aria-expanded", "true");
      state.openMenuEl = popover;
    }
  });

  menuWrap.appendChild(menuBtn);
  menuWrap.appendChild(popover);
  controls.appendChild(menuWrap);

  header.appendChild(headerMain);
  header.appendChild(controls);
  card.appendChild(header);

  const actionsList = document.createElement("div");
  actionsList.className = "section-actions";
  if (actions.length === 0) {
    const empty = document.createElement("div");
    empty.className = "section-empty";
    empty.textContent = "No actions yet. Click + Action to add one.";
    actionsList.appendChild(empty);
  } else {
    for (const action of actions) {
      actionsList.appendChild(renderActionRow(action));
    }
  }
  card.appendChild(actionsList);

  return card;
}

function renderSections() {
  closeOpenOverflowMenu();
  const scrollTop = el.sectionsContainer.scrollTop;
  el.sectionsContainer.replaceChildren();

  if (el.sectionsTotalCount) {
    el.sectionsTotalCount.textContent = String(state.sections.length);
  }

  if (state.sections.length === 0) {
    const empty = document.createElement("div");
    empty.className = "empty-state";
    empty.textContent = 'No sections yet. Click "+ New Section" or "Import Repo" to get started.';
    el.sectionsContainer.appendChild(empty);
    return;
  }

  const fragment = document.createDocumentFragment();
  state.sections.forEach((section, index) => {
    fragment.appendChild(renderSectionCard(section, index, state.sections.length));
  });
  el.sectionsContainer.appendChild(fragment);
  el.sectionsContainer.scrollTop = scrollTop;
}

function refreshActionRuntimeUI(actionId) {
  const row = el.sectionsContainer.querySelector(`.action-row[data-action-id="${actionId}"]`);
  if (!row) return;
  const runtime = state.runtimes.get(actionId) || null;
  const runtimeState = runtime?.state || "STOPPED";
  const active = ACTIVE_STATES.has(runtimeState);

  const dot = row.querySelector('[data-role="status-dot"]');
  if (dot) {
    dot.className = statusDotClassName(runtimeState);
    dot.title = runtimeState === "EXTERNAL_RUNNING" ? formatExternalTooltip(runtime) : runtimeState;
  }

  const pill = row.querySelector('[data-role="status-pill"]');
  if (pill) {
    updateStatusPillElement(pill, runtimeState, runtime);
  }

  const toggleBtn = row.querySelector('[data-role="toggle-btn"]');
  if (toggleBtn) {
    toggleBtn.className = active ? "btn btn-sm btn-off btn-row-toggle" : "btn btn-sm btn-run btn-row-toggle";
    toggleBtn.textContent = active ? "Off" : "Run";
  }

  const action = getActionById(actionId);
  const urlWrap = row.querySelector('[data-role="url-wrap"]');
  if (urlWrap && action) {
    const actionUrl = resolveActionUrl(action, runtime);
    urlWrap.classList.toggle("hidden", !actionUrl);
    const urlBtn = urlWrap.querySelector('[data-role="url-btn"]');
    if (urlBtn) {
      urlBtn.dataset.url = actionUrl || "";
      urlBtn.title = actionUrl ? `Open or copy ${actionUrl}` : "Open or copy URL";
      urlBtn.className = active ? "btn-icon row-url-btn is-live" : "btn-icon row-url-btn row-secondary-btn";
    }
    const urlLabel = urlWrap.querySelector('[data-role="url-menu-label"]');
    if (urlLabel) {
      urlLabel.textContent = actionUrl || "";
      urlLabel.title = actionUrl || "";
    }
  }
}

function refreshSectionCounts() {
  for (const section of state.sections) {
    const card = el.sectionsContainer.querySelector(`.section-card[data-section-id="${section.id}"]`);
    if (!card) continue;
    const actions = section.actions || [];
    const runningCount = actions.filter((a) => isActionActive(a.id)).length;
    const badge = card.querySelector('[data-role="section-count"]');
    if (badge) {
      badge.className = runningCount > 0 ? "section-count has-running" : "section-count";
      badge.textContent = `${runningCount}/${actions.length}`;
      badge.title = `${runningCount} of ${actions.length} running`;
    }
    const stopAllBtn = card.querySelector('[data-role="stop-all-btn"]');
    if (stopAllBtn) {
      stopAllBtn.disabled = runningCount === 0;
    }
  }
}

function refreshAllRuntimeUI() {
  for (const section of state.sections) {
    for (const action of section.actions || []) {
      refreshActionRuntimeUI(action.id);
    }
  }
  refreshSectionCounts();
  renderLogTabs();
  refreshLogHeader();
}

/* Log Pane tabs & selection */
function selectAction(actionId) {
  state.selectedActionId = actionId;
  for (const row of el.sectionsContainer.querySelectorAll(".action-row")) {
    row.classList.toggle("is-selected", Number(row.dataset.actionId) === actionId);
  }
  logViewer.connect(actionId);
  renderLogTabs();
  refreshLogHeader();
}

function refreshLogHeader() {
  const action = state.selectedActionId !== null ? getActionById(state.selectedActionId) : null;
  if (!action) {
    el.logActionName.textContent = "No action selected";
    el.logActionName.title = "";
    if (el.logActionDot) el.logActionDot.classList.add("hidden");
    el.logActionStatus.classList.add("hidden");
    el.btnClearLogs.disabled = true;
    return;
  }

  const runtime = state.runtimes.get(action.id) || null;
  const runtimeState = runtime?.state || "STOPPED";
  const isExternal = runtimeState === "EXTERNAL_RUNNING";
  el.logActionName.textContent = action.name;
  el.logActionName.title = action.cwd ? `cwd: ${action.cwd}` : "";
  if (el.logActionDot) {
    el.logActionDot.className = statusDotClassName(runtimeState);
    el.logActionDot.title = isExternal ? formatExternalTooltip(runtime) : runtimeState;
  }
  if (QUIET_STATUS_STATES.has(runtimeState)) {
    el.logActionStatus.classList.add("hidden");
  } else {
    el.logActionStatus.classList.remove("hidden");
    el.logActionStatus.className = isExternal
      ? "status-pill status-external_running"
      : `status-pill status-${runtimeState}`;
    el.logActionStatus.textContent = isExternal ? formatExternalStatusLabel(runtime) : runtimeState;
    el.logActionStatus.title = isExternal ? formatExternalTooltip(runtime) : "";
  }
  el.btnClearLogs.disabled = false;
}

function renderLogTabs() {
  const tabActionIds = [];
  const seen = new Set();

  for (const section of state.sections) {
    for (const action of section.actions || []) {
      if (isActionActive(action.id) && !seen.has(action.id)) {
        seen.add(action.id);
        tabActionIds.push(action.id);
      }
    }
  }

  if (state.selectedActionId !== null && !seen.has(state.selectedActionId) && getActionById(state.selectedActionId)) {
    tabActionIds.push(state.selectedActionId);
  }

  el.logTabs.innerHTML = "";
  const fragment = document.createDocumentFragment();
  for (const actionId of tabActionIds) {
    const action = getActionById(actionId);
    if (!action) continue;
    const runtimeState = getRuntimeState(actionId);

    const tab = document.createElement("button");
    tab.type = "button";
    tab.role = "tab";
    tab.className = actionId === state.selectedActionId ? "log-tab is-active" : "log-tab";
    tab.setAttribute("aria-selected", String(actionId === state.selectedActionId));

    const dot = document.createElement("span");
    dot.className =
      runtimeState === "EXTERNAL_RUNNING"
        ? "status-dot dot-external_running"
        : `status-dot dot-${runtimeState}`;
    tab.appendChild(dot);

    const label = document.createElement("span");
    label.textContent = action.name;
    tab.appendChild(label);

    tab.addEventListener("click", () => selectAction(actionId));
    fragment.appendChild(tab);
  }
  el.logTabs.appendChild(fragment);
}

/* Section & Action API commands */
async function toggleSectionCollapse(section) {
  const nextCollapsed = !section.is_collapsed;
  try {
    await apiRequest(`/api/sections/${section.id}`, {
      method: "PATCH",
      body: { is_collapsed: nextCollapsed },
    });
    section.is_collapsed = nextCollapsed;
    const card = el.sectionsContainer.querySelector(`.section-card[data-section-id="${section.id}"]`);
    if (card) {
      card.classList.toggle("is-collapsed", nextCollapsed);
      const btn = card.querySelector(".section-collapse-btn");
      if (btn) {
        btn.textContent = nextCollapsed ? "▸" : "▾";
        btn.title = nextCollapsed ? "Expand section" : "Collapse section";
        btn.setAttribute("aria-expanded", String(!nextCollapsed));
      }
    }
  } catch (err) {
    showToast(`Failed to toggle section: ${err.message}`, "error");
  }
}

async function moveSection(index, delta) {
  const targetIndex = index + delta;
  if (targetIndex < 0 || targetIndex >= state.sections.length) return;
  const ids = state.sections.map((s) => s.id);
  const [moved] = ids.splice(index, 1);
  ids.splice(targetIndex, 0, moved);

  try {
    const reordered = await apiRequest("/api/sections/reorder", {
      method: "POST",
      body: { section_ids: ids },
    });
    state.sections = reordered;
    renderSections();
  } catch (err) {
    showToast(`Failed to reorder sections: ${err.message}`, "error");
  }
}

async function runAllInSection(sectionId) {
  try {
    await apiRequest(`/api/sections/${sectionId}/run-all`, { method: "POST" });
    showToast("Started all actions in section", "success");
  } catch (err) {
    showToast(`Run All failed: ${err.message}`, "error");
  }
}

async function stopAllInSection(sectionId) {
  try {
    const res = await apiRequest(`/api/sections/${sectionId}/stop-all`, { method: "POST" });
    const skippedCount = Array.isArray(res?.skipped_external) ? res.skipped_external.length : 0;
    if (skippedCount > 0) {
      showToast(
        `Stopped managed actions. ${skippedCount} external service(s) were skipped — click Off individually to confirm stopping them.`,
        "info"
      );
    } else {
      showToast("Stopped all actions in section", "success");
    }
  } catch (err) {
    showToast(`Stop All failed: ${err.message}`, "error");
  }
}

async function toggleActionRunState(actionId) {
  const runtime = state.runtimes.get(actionId) || null;
  const runtimeState = runtime?.state || "STOPPED";
  if (runtimeState === "EXTERNAL_RUNNING") {
    const action = getActionById(actionId);
    const ext = runtime?.external || {};
    const actionName = action?.name || `Action #${actionId}`;
    const providerLabel = ext.provider_label || "External process";
    const metaParts = [];
    if (ext.pid) metaParts.push(`PID ${ext.pid}`);
    if (ext.port) metaParts.push(`port ${ext.port}`);
    const metaSuffix = metaParts.length > 0 ? ` (${metaParts.join(", ")})` : "";
    openConfirmModal(
      `"${actionName}" is running in ${providerLabel}${metaSuffix}. This service was started in another terminal or provider. Stopping it here will terminate it there as well.`,
      async () => {
        const updated = await apiRequest(`/api/actions/${actionId}/stop`, {
          method: "POST",
          body: { confirm_external: true },
        });
        setRuntime(actionId, updated);
        refreshActionRuntimeUI(actionId);
        refreshSectionCounts();
        renderLogTabs();
        refreshLogHeader();
        showToast(`Stopped external service "${actionName}"`, "success");
      },
      { title: "Stop External Service?", confirmText: "Stop External Process" }
    );
    return;
  }

  const active = isActionActive(actionId);
  try {
    if (active) {
      const updated = await apiRequest(`/api/actions/${actionId}/stop`, { method: "POST" });
      setRuntime(actionId, updated);
    } else {
      selectAction(actionId);
      const updated = await apiRequest(`/api/actions/${actionId}/start`, { method: "POST" });
      setRuntime(actionId, updated);
    }
    refreshActionRuntimeUI(actionId);
    refreshSectionCounts();
    renderLogTabs();
    refreshLogHeader();
  } catch (err) {
    showToast(err.message, "error");
  }
}

/* Modals */
function openSectionModal(section = null) {
  el.sectionForm.reset();
  if (section) {
    el.sectionModalTitle.textContent = "Edit Section";
    el.sectionId.value = String(section.id);
    el.sectionName.value = section.name || "";
    el.sectionDescription.value = section.description || "";
  } else {
    el.sectionModalTitle.textContent = "New Section";
    el.sectionId.value = "";
  }
  openModal(el.sectionModal);
  el.sectionName.focus();
}

function populateActionSectionSelect(selectedSectionId) {
  el.actionSectionId.innerHTML = "";
  for (const section of state.sections) {
    const option = document.createElement("option");
    option.value = String(section.id);
    option.textContent = section.name;
    if (section.id === selectedSectionId) {
      option.selected = true;
    }
    el.actionSectionId.appendChild(option);
  }
}

function formatChainPreview(steps, fallbackCmd = "") {
  if (!Array.isArray(steps) || steps.length === 0) return fallbackCmd || "";
  const parts = steps.map((step) => {
    if (step?.type === "action") {
      const target = getActionById(Number(step.action_id));
      return target ? target.name : `action #${step.action_id}`;
    }
    const label = typeof step?.label === "string" ? step.label.trim() : "";
    const command = typeof step?.command === "string" ? step.command.trim() : "";
    return label || command || "command";
  });
  return parts.join(" → ") || fallbackCmd || "";
}

function createDefaultCommandStep() {
  return { type: "command", label: "", command: "", cwd: "" };
}

function setActionMode(mode) {
  const isChain = mode === "chain";
  state.actionMode = isChain ? "chain" : "single";

  el.actionModeSingle.classList.toggle("is-active", !isChain);
  el.actionModeSingle.setAttribute("aria-pressed", String(!isChain));
  el.actionModeChain.classList.toggle("is-active", isChain);
  el.actionModeChain.setAttribute("aria-pressed", String(isChain));

  el.actionSingleFields.classList.toggle("hidden", isChain);
  el.actionChainFields.classList.toggle("hidden", !isChain);

  // Disable HTML5 required constraint in Chain mode so hidden start_cmd never blocks saving.
  if (isChain) {
    el.actionStartCmd.removeAttribute("required");
  } else {
    el.actionStartCmd.setAttribute("required", "");
  }
}

function buildExistingActionSelect(selectedActionId, excludeActionId) {
  const select = document.createElement("select");
  select.className = "input input-compact";
  select.setAttribute("aria-label", "Target existing action");

  const placeholderOpt = document.createElement("option");
  placeholderOpt.value = "";
  placeholderOpt.textContent = "Select an action…";
  select.appendChild(placeholderOpt);

  let optionCount = 0;
  for (const section of state.sections) {
    const eligible = (section.actions || []).filter((a) => a.id !== excludeActionId);
    if (eligible.length === 0) continue;

    const group = document.createElement("optgroup");
    group.label = section.name;
    for (const candidate of eligible) {
      const opt = document.createElement("option");
      opt.value = String(candidate.id);
      opt.textContent = candidate.name;
      if (Number(selectedActionId) === candidate.id) {
        opt.selected = true;
      }
      group.appendChild(opt);
      optionCount += 1;
    }
    select.appendChild(group);
  }

  if (optionCount === 0) {
    placeholderOpt.textContent = "No other actions available";
  }

  return select;
}

function renderChainSteps() {
  const fragment = document.createDocumentFragment();

  if (state.chainSteps.length === 0) {
    const empty = document.createElement("div");
    empty.className = "chain-steps-empty";
    empty.textContent = 'No steps yet. Click "+ Add Step" to build a sequential chain.';
    fragment.appendChild(empty);
    el.actionChainStepsList.replaceChildren(fragment);
    return;
  }

  state.chainSteps.forEach((step, index) => {
    const card = document.createElement("div");
    card.className = "chain-step-card";

    const header = document.createElement("div");
    header.className = "chain-step-header";

    const badge = document.createElement("span");
    badge.className = "chain-step-badge mono";
    badge.textContent = `#${index + 1}`;
    header.appendChild(badge);

    const typeSelect = document.createElement("select");
    typeSelect.className = "input input-compact chain-step-type";
    typeSelect.setAttribute("aria-label", `Step ${index + 1} type`);

    const optCmd = document.createElement("option");
    optCmd.value = "command";
    optCmd.textContent = "Inline Command";
    typeSelect.appendChild(optCmd);

    const optAct = document.createElement("option");
    optAct.value = "action";
    optAct.textContent = "Existing Action";
    typeSelect.appendChild(optAct);

    typeSelect.value = step.type === "action" ? "action" : "command";
    typeSelect.addEventListener("change", () => {
      if (typeSelect.value === "action") {
        state.chainSteps[index] = { type: "action", action_id: "" };
      } else {
        state.chainSteps[index] = createDefaultCommandStep();
      }
      renderChainSteps();
    });
    header.appendChild(typeSelect);

    const actionsWrap = document.createElement("div");
    actionsWrap.className = "chain-step-actions";

    const upBtn = document.createElement("button");
    upBtn.type = "button";
    upBtn.className = "btn-icon";
    upBtn.title = "Move step up";
    upBtn.setAttribute("aria-label", `Move step ${index + 1} up`);
    upBtn.textContent = "↑";
    upBtn.disabled = index === 0;
    upBtn.addEventListener("click", () => {
      if (index === 0) return;
      const [moved] = state.chainSteps.splice(index, 1);
      state.chainSteps.splice(index - 1, 0, moved);
      renderChainSteps();
    });
    actionsWrap.appendChild(upBtn);

    const downBtn = document.createElement("button");
    downBtn.type = "button";
    downBtn.className = "btn-icon";
    downBtn.title = "Move step down";
    downBtn.setAttribute("aria-label", `Move step ${index + 1} down`);
    downBtn.textContent = "↓";
    downBtn.disabled = index === state.chainSteps.length - 1;
    downBtn.addEventListener("click", () => {
      if (index >= state.chainSteps.length - 1) return;
      const [moved] = state.chainSteps.splice(index, 1);
      state.chainSteps.splice(index + 1, 0, moved);
      renderChainSteps();
    });
    actionsWrap.appendChild(downBtn);

    const removeBtn = document.createElement("button");
    removeBtn.type = "button";
    removeBtn.className = "btn-icon btn-icon-danger";
    removeBtn.title = "Remove step";
    removeBtn.setAttribute("aria-label", `Remove step ${index + 1}`);
    removeBtn.textContent = "×";
    removeBtn.addEventListener("click", () => {
      state.chainSteps.splice(index, 1);
      renderChainSteps();
    });
    actionsWrap.appendChild(removeBtn);

    header.appendChild(actionsWrap);
    card.appendChild(header);

    const body = document.createElement("div");
    body.className = "chain-step-body";

    if (step.type === "action") {
      const actionSelect = buildExistingActionSelect(step.action_id, state.editingActionId);
      actionSelect.addEventListener("change", () => {
        step.action_id = actionSelect.value ? Number(actionSelect.value) : "";
      });
      body.appendChild(actionSelect);
    } else {
      const labelInput = document.createElement("input");
      labelInput.type = "text";
      labelInput.className = "input input-compact";
      labelInput.placeholder = "Step label (optional)";
      labelInput.value = step.label || "";
      labelInput.addEventListener("input", () => {
        step.label = labelInput.value;
      });
      body.appendChild(labelInput);

      const cmdInput = document.createElement("input");
      cmdInput.type = "text";
      cmdInput.className = "input input-compact mono";
      cmdInput.placeholder = "e.g. docker compose down -v";
      cmdInput.value = step.command || "";
      cmdInput.addEventListener("input", () => {
        step.command = cmdInput.value;
      });
      body.appendChild(cmdInput);

      const cwdInput = document.createElement("input");
      cwdInput.type = "text";
      cwdInput.className = "input input-compact mono";
      cwdInput.placeholder = "Optional cwd (defaults to action Working Directory)";
      cwdInput.value = step.cwd || "";
      cwdInput.addEventListener("input", () => {
        step.cwd = cwdInput.value;
      });
      body.appendChild(cwdInput);
    }

    card.appendChild(body);
    fragment.appendChild(card);
  });

  el.actionChainStepsList.replaceChildren(fragment);
}

function collectValidatedChainSteps() {
  if (state.chainSteps.length === 0) {
    return { error: "Add at least one step to save a Sequential Chain." };
  }

  const normalized = [];
  for (let i = 0; i < state.chainSteps.length; i += 1) {
    const raw = state.chainSteps[i];
    if (raw.type === "action") {
      const actionId = Number(raw.action_id);
      if (!Number.isInteger(actionId) || actionId <= 0) {
        return { error: `Step #${i + 1}: select an existing action.` };
      }
      if (state.editingActionId !== null && actionId === state.editingActionId) {
        return { error: `Step #${i + 1}: a chain cannot reference itself.` };
      }
      normalized.push({ type: "action", action_id: actionId });
    } else {
      const command = String(raw.command ?? "").trim();
      if (!command) {
        return { error: `Step #${i + 1}: command is required.` };
      }
      const label = String(raw.label ?? "").trim();
      const cwd = String(raw.cwd ?? "").trim();
      normalized.push({
        type: "command",
        label,
        command,
        cwd,
      });
    }
  }
  return { steps: normalized };
}

function openActionModal(sectionId, action = null) {
  if (state.sections.length === 0) {
    showToast("Create a section first before adding an action.", "error");
    return;
  }
  el.actionForm.reset();
  populateActionSectionSelect(sectionId ?? state.sections[0].id);
  el.btnActionBrowseCwd.classList.toggle("hidden", !hasNativeFolderPicker());
  state.editingActionId = action ? action.id : null;

  if (action) {
    el.actionModalTitle.textContent = "Edit Action";
    el.actionId.value = String(action.id);
    el.actionCategory.value = action.category || "custom";
    el.actionName.value = action.name || "";
    el.actionStartCmd.value = action.start_cmd || "";
    el.actionStopCmd.value = action.stop_cmd || "";
    el.actionCwd.value = action.cwd || "";
    el.actionEnvVars.value = formatEnvVarsText(action.env_vars);
    el.actionStatusCmd.value = action.status_cmd || "";
    el.actionOneShot.checked = Boolean(action.is_one_shot);

    if (Array.isArray(action.steps) && action.steps.length > 0) {
      state.chainSteps = action.steps.map((step) => {
        if (step?.type === "action") {
          return { type: "action", action_id: Number(step.action_id) };
        }
        return {
          type: "command",
          label: step?.label || "",
          command: step?.command || "",
          cwd: step?.cwd || "",
        };
      });
      setActionMode("chain");
    } else {
      state.chainSteps = [];
      setActionMode("single");
    }
  } else {
    el.actionModalTitle.textContent = "New Action";
    el.actionId.value = "";
    el.actionCategory.value = "custom";
    state.chainSteps = [];
    setActionMode("single");
  }

  renderChainSteps();
  openModal(el.actionModal);
  el.actionName.focus();
}

function openActionModalWithPreset(preset = {}) {
  if (state.sections.length === 0) {
    showToast("Create a section first before saving a Quick Action.", "error");
    return;
  }
  const targetSectionId = preset.section_id ?? state.sections[0].id;
  el.actionForm.reset();
  populateActionSectionSelect(targetSectionId);
  el.btnActionBrowseCwd.classList.toggle("hidden", !hasNativeFolderPicker());
  state.editingActionId = null;
  state.chainSteps = [];
  setActionMode("single");
  renderChainSteps();

  el.actionModalTitle.textContent = "New Action";
  el.actionId.value = "";
  el.actionCategory.value = preset.category || "custom";
  el.actionName.value = preset.name || "";
  el.actionStartCmd.value = preset.start_cmd || "";
  el.actionStopCmd.value = preset.stop_cmd || "";
  el.actionCwd.value = preset.cwd || "";
  el.actionEnvVars.value = formatEnvVarsText(preset.env_vars);
  el.actionStatusCmd.value = preset.status_cmd || "";
  el.actionOneShot.checked = Boolean(preset.is_one_shot);

  openModal(el.actionModal);
  el.actionName.focus();
}

function openImportModal() {
  el.importModalTitle.textContent = "Import Repository";
  el.importBrowserHint.classList.toggle("hidden", hasNativeFolderPicker());
  el.btnImportBrowse.disabled = !hasNativeFolderPicker();
  if (!state.importDraft || state.importDraft.is_rescan) {
    state.importDraft = null;
    el.importPreview.classList.add("hidden");
    el.importConflictBanner.classList.add("hidden");
    el.btnImportConfirm.textContent = "Add Section";
    el.btnImportConfirm.disabled = true;
  }
  openModal(el.importModal);
  el.importRepoPath.focus();
}

async function openRescanModal(section, sourcePath) {
  el.importModalTitle.textContent = `Rescan Repository — ${section.name}`;
  el.importBrowserHint.classList.toggle("hidden", hasNativeFolderPicker());
  el.btnImportBrowse.disabled = !hasNativeFolderPicker();
  el.importRepoPath.value = sourcePath || "";
  el.importPreview.classList.add("hidden");
  el.importConflictBanner.classList.add("hidden");
  el.btnImportConfirm.disabled = true;
  el.btnImportConfirm.textContent = "Scanning…";
  openModal(el.importModal);

  el.btnImportScan.disabled = true;
  el.btnImportScan.textContent = "Scanning…";
  try {
    const result = await apiRequest(`/api/sections/${section.id}/rescan`, {
      method: "POST",
    });
    renderImportPreview(
      {
        repo_path: result.repo_path,
        suggested_section_name: result.section_name || section.name,
        detected_stack: result.detected_stack || [],
        actions: result.actions || [],
        conflicts: [
          {
            section_id: result.section_id,
            section_name: result.section_name || section.name,
            source_path: result.repo_path,
            relation: "exact_path",
            diff_count: result.new_count ?? 0,
            existing_count: result.existing_count ?? 0,
            total_section_actions: (section.actions || []).length,
          },
        ],
      },
      { isRescan: true, rescanSectionId: result.section_id }
    );
  } catch (err) {
    el.btnImportConfirm.textContent = "Add Section";
    showToast(`Rescan failed: ${err.message}`, "error");
  } finally {
    el.btnImportScan.disabled = false;
    el.btnImportScan.textContent = "Scan";
  }
}

function getSelectedConflict() {
  if (!state.importDraft || !Array.isArray(state.importDraft.conflicts)) return null;
  const targetId = Number(state.importDraft.target_section_id);
  return (
    state.importDraft.conflicts.find((c) => Number(c.section_id) === targetId) ||
    state.importDraft.conflicts[0] ||
    null
  );
}

function isActionExistingInTarget(action, targetSectionId) {
  if (!targetSectionId) return false;
  if (Array.isArray(action.existing_in_section_ids)) {
    return action.existing_in_section_ids.includes(Number(targetSectionId));
  }
  return Boolean(action.already_exists);
}

function formatConflictRelationMessage(conflict, isRescan) {
  const name = conflict.section_name || "existing section";
  if (isRescan) {
    if (conflict.diff_count === 0) {
      return `Up to date — no new actions detected for "${name}"`;
    }
    return `Rescan found ${conflict.diff_count} new action(s) and ${conflict.existing_count} already in "${name}"`;
  }
  if (conflict.relation === "exact_path") {
    return `Repository path is already imported in "${name}"`;
  }
  if (conflict.relation === "parent_path") {
    return `Parent repository "${name}" is already imported`;
  }
  if (conflict.relation === "child_path") {
    return `Subfolder "${name}" is already imported`;
  }
  return `A section named "${name}" already exists`;
}

function applyImportModeSelection({ resetChecks = false } = {}) {
  const draft = state.importDraft;
  if (!draft) return;

  const hasConflicts = Array.isArray(draft.conflicts) && draft.conflicts.length > 0;
  const mode = hasConflicts ? draft.mode : "create_new";
  const conflict = hasConflicts ? getSelectedConflict() : null;
  const targetSectionId = conflict ? Number(conflict.section_id) : null;

  if (resetChecks) {
    for (const action of draft.actions) {
      if (mode === "add_diff" && targetSectionId !== null) {
        action.selected = !isActionExistingInTarget(action, targetSectionId);
      } else {
        action.selected = true;
      }
    }
  }

  // Sync section name when targeting an existing section; restore suggested name for create_new.
  if (mode === "create_new") {
    if (!el.importSectionName.value.trim() || el.importSectionName.dataset.autoSynced === "true") {
      el.importSectionName.value = draft.suggested_section_name || "";
      el.importSectionName.dataset.autoSynced = "false";
    }
  } else if (conflict) {
    el.importSectionName.value = conflict.section_name || draft.suggested_section_name || "";
    el.importSectionName.dataset.autoSynced = "true";
  }

  for (const radio of el.importConflictBanner.querySelectorAll('input[name="import-mode"]')) {
    radio.checked = radio.value === mode;
    const label = radio.closest(".import-mode-option");
    if (label) {
      label.classList.toggle("is-selected", radio.value === mode);
    }
  }

  if (hasConflicts && conflict) {
    el.importConflictBanner.classList.remove("hidden");
    el.importConflictBanner.classList.toggle("is-uptodate", draft.is_rescan && conflict.diff_count === 0);
    el.importConflictMessage.textContent = formatConflictRelationMessage(conflict, draft.is_rescan);
    el.importModeDiffDesc.textContent = `+${conflict.diff_count} new, ${conflict.existing_count} already exist`;
    el.importModeOverrideDesc.textContent = `Replaces all actions in "${conflict.section_name}".`;
  } else {
    el.importConflictBanner.classList.add("hidden");
    el.importConflictBanner.classList.remove("is-uptodate");
  }

  // Update row checkboxes and Exists badge / subtle dimming without rebuilding editable inputs.
  const rows = el.importActionsTbody.querySelectorAll("tr");
  draft.actions.forEach((action, idx) => {
    const tr = rows[idx];
    if (!tr) return;
    const exists = targetSectionId !== null && isActionExistingInTarget(action, targetSectionId);
    const shouldDim = mode === "add_diff" && exists;
    tr.classList.toggle("import-row-existing", shouldDim);

    const check = tr.querySelector('.col-check input[type="checkbox"]');
    if (check) check.checked = Boolean(action.selected);

    const existsBadge = tr.querySelector(".badge-exists");
    if (existsBadge) {
      existsBadge.classList.toggle("hidden", !exists || mode === "create_new");
    }
  });

  updateImportConfirmState();
}

function renderImportPreview(scanResult, { isRescan = false, rescanSectionId = null } = {}) {
  const conflicts = Array.isArray(scanResult.conflicts) ? scanResult.conflicts : [];
  const defaultConflict = conflicts[0] || null;
  let defaultMode = "create_new";
  if (isRescan || (defaultConflict && defaultConflict.relation !== "same_name")) {
    defaultMode = "add_diff";
  }

  state.importDraft = {
    repo_path: scanResult.repo_path,
    suggested_section_name: scanResult.suggested_section_name || "",
    section_name: scanResult.suggested_section_name || "",
    detected_stack: scanResult.detected_stack || [],
    conflicts,
    is_rescan: isRescan,
    mode: defaultMode,
    target_section_id: rescanSectionId ?? (defaultConflict ? defaultConflict.section_id : null),
    actions: (scanResult.actions || []).map((action) => ({
      ...action,
      selected: action.selected !== false,
    })),
  };

  el.importSectionName.dataset.autoSynced = "false";
  el.importSectionName.value = state.importDraft.suggested_section_name;

  // Populate target selector when multiple conflicting sections exist.
  el.importConflictTarget.replaceChildren();
  if (conflicts.length > 1) {
    for (const conflict of conflicts) {
      const opt = document.createElement("option");
      opt.value = String(conflict.section_id);
      opt.textContent = `${conflict.section_name} (${conflict.relation.replace("_", " ")})`;
      if (Number(conflict.section_id) === Number(state.importDraft.target_section_id)) {
        opt.selected = true;
      }
      el.importConflictTarget.appendChild(opt);
    }
    el.importConflictTargetWrap.classList.remove("hidden");
  } else {
    el.importConflictTargetWrap.classList.add("hidden");
  }

  el.importStackBadges.replaceChildren();
  if (state.importDraft.detected_stack.length === 0) {
    const badge = document.createElement("span");
    badge.className = "badge";
    badge.textContent = "none detected";
    el.importStackBadges.appendChild(badge);
  } else {
    for (const tag of state.importDraft.detected_stack) {
      const badge = document.createElement("span");
      badge.className = "stack-badge";
      badge.textContent = tag;
      el.importStackBadges.appendChild(badge);
    }
  }

  el.importActionsTbody.replaceChildren();
  const fragment = document.createDocumentFragment();
  state.importDraft.actions.forEach((action) => {
    const tr = document.createElement("tr");

    const tdCheck = document.createElement("td");
    tdCheck.className = "col-check";
    const checkbox = document.createElement("input");
    checkbox.type = "checkbox";
    checkbox.checked = Boolean(action.selected);
    checkbox.addEventListener("change", () => {
      action.selected = checkbox.checked;
      updateImportConfirmState();
    });
    tdCheck.appendChild(checkbox);
    tr.appendChild(tdCheck);

    const tdName = document.createElement("td");
    const nameWrap = document.createElement("div");
    nameWrap.className = "import-name-cell";
    const nameInput = document.createElement("input");
    nameInput.type = "text";
    nameInput.className = "input input-compact";
    nameInput.value = action.name || "";
    nameInput.addEventListener("input", () => {
      action.name = nameInput.value;
    });
    nameWrap.appendChild(nameInput);

    const existsBadge = document.createElement("span");
    existsBadge.className = "badge badge-exists hidden";
    existsBadge.textContent = "Exists";
    nameWrap.appendChild(existsBadge);
    tdName.appendChild(nameWrap);
    tr.appendChild(tdName);

    const tdCat = document.createElement("td");
    const catSelect = document.createElement("select");
    catSelect.className = "input input-compact";
    for (const category of VALID_CATEGORIES) {
      const opt = document.createElement("option");
      opt.value = category;
      opt.textContent = category;
      if (category === action.category) opt.selected = true;
      catSelect.appendChild(opt);
    }
    catSelect.addEventListener("change", () => {
      action.category = catSelect.value;
    });
    tdCat.appendChild(catSelect);
    tr.appendChild(tdCat);

    const tdCmd = document.createElement("td");
    const cmdInput = document.createElement("input");
    cmdInput.type = "text";
    cmdInput.className = "input input-compact mono";
    cmdInput.value = action.start_cmd || "";
    cmdInput.addEventListener("input", () => {
      action.start_cmd = cmdInput.value;
    });
    tdCmd.appendChild(cmdInput);
    tr.appendChild(tdCmd);

    const tdOneShot = document.createElement("td");
    tdOneShot.className = "col-oneshot";
    const oneShotCheck = document.createElement("input");
    oneShotCheck.type = "checkbox";
    oneShotCheck.checked = Boolean(action.is_one_shot);
    oneShotCheck.addEventListener("change", () => {
      action.is_one_shot = oneShotCheck.checked;
    });
    tdOneShot.appendChild(oneShotCheck);
    tr.appendChild(tdOneShot);

    const tdSource = document.createElement("td");
    const sourceBadge = document.createElement("span");
    sourceBadge.className = "badge";
    sourceBadge.textContent = action.source || "detected";
    tdSource.appendChild(sourceBadge);
    tr.appendChild(tdSource);

    fragment.appendChild(tr);
  });

  el.importActionsTbody.appendChild(fragment);
  el.importPreview.classList.remove("hidden");
  applyImportModeSelection({ resetChecks: true });
}

function updateImportConfirmState() {
  if (!state.importDraft) {
    el.btnImportConfirm.textContent = "Add Section";
    el.btnImportConfirm.disabled = true;
    el.importSelectAll.checked = false;
    return;
  }
  const hasConflicts =
    Array.isArray(state.importDraft.conflicts) && state.importDraft.conflicts.length > 0;
  const mode = hasConflicts ? state.importDraft.mode : "create_new";
  const conflict = hasConflicts ? getSelectedConflict() : null;
  const selectedCount = state.importDraft.actions.filter((a) => a.selected).length;

  el.importSelectAll.checked =
    state.importDraft.actions.length > 0 && selectedCount === state.importDraft.actions.length;

  if (mode === "add_diff" && conflict) {
    el.btnImportConfirm.textContent =
      selectedCount > 0 ? `Add ${selectedCount} New Action(s)` : "No New Actions";
    el.btnImportConfirm.disabled = selectedCount === 0;
  } else if (mode === "override" && conflict) {
    el.btnImportConfirm.textContent = `Override "${conflict.section_name}"`;
    el.btnImportConfirm.disabled = selectedCount === 0;
  } else {
    el.btnImportConfirm.textContent = "Add Section";
    el.btnImportConfirm.disabled = selectedCount === 0 || !el.importSectionName.value.trim();
  }
}

async function scanRepositoryPath(repoPath) {
  const trimmed = String(repoPath ?? "").trim();
  if (!trimmed) {
    showToast("Enter or browse a repository path first.", "error");
    return;
  }

  el.importModalTitle.textContent = "Import Repository";
  el.btnImportScan.disabled = true;
  el.btnImportScan.textContent = "Scanning…";
  try {
    const result = await apiRequest("/api/repo/scan", {
      method: "POST",
      body: { path: trimmed },
    });
    el.importModalTitle.textContent = "Import Repository";
    renderImportPreview(result);
    showToast(`Detected ${result.actions?.length || 0} action(s)`, "success");
  } catch (err) {
    showToast(`Scan failed: ${err.message}`, "error");
  } finally {
    el.btnImportScan.disabled = false;
    el.btnImportScan.textContent = "Scan";
  }
}

/* Event binding */
function bindEvents() {
  el.btnNewSection.addEventListener("click", () => openSectionModal());
  el.btnImportRepo.addEventListener("click", () => openImportModal());
  if (el.btnThemeToggle) {
    el.btnThemeToggle.addEventListener("click", toggleTheme);
  }

  document.addEventListener("click", (event) => {
    if (!state.openMenuEl) return;
    if (event.target.closest(".overflow-menu-wrap")) return;
    closeOpenOverflowMenu();
  });

  for (const closeBtn of document.querySelectorAll("[data-close-modal]")) {
    closeBtn.addEventListener("click", () => {
      const targetId = closeBtn.getAttribute("data-close-modal");
      const modal = document.getElementById(targetId);
      if (modal) closeModal(modal);
    });
  }

  for (const backdrop of document.querySelectorAll(".modal-backdrop")) {
    backdrop.addEventListener("click", (event) => {
      if (event.target === backdrop) closeModal(backdrop);
    });
  }

  document.addEventListener("keydown", (event) => {
    if (event.key !== "Escape") return;
    if (state.openMenuEl) {
      closeOpenOverflowMenu();
      return;
    }
    const openModals = Array.from(document.querySelectorAll(".modal-backdrop:not(.hidden)"));
    if (openModals.length === 0) return;
    // Close only the topmost visible modal (highest computed z-index; ties broken by last in DOM).
    let topModal = openModals[0];
    let topZ = Number.parseInt(window.getComputedStyle(topModal).zIndex, 10) || 0;
    for (let i = 1; i < openModals.length; i += 1) {
      const candidate = openModals[i];
      const z = Number.parseInt(window.getComputedStyle(candidate).zIndex, 10) || 0;
      if (z >= topZ) {
        topModal = candidate;
        topZ = z;
      }
    }
    closeModal(topModal);
  });

  // Section form submit
  el.sectionForm.addEventListener("submit", async (event) => {
    event.preventDefault();
    const id = el.sectionId.value.trim();
    const payload = {
      name: el.sectionName.value.trim(),
      description: el.sectionDescription.value.trim(),
    };
    try {
      if (id) {
        await apiRequest(`/api/sections/${id}`, { method: "PATCH", body: payload });
        showToast("Section updated", "success");
      } else {
        await apiRequest("/api/sections", { method: "POST", body: payload });
        showToast("Section created", "success");
      }
      closeModal(el.sectionModal);
      await loadSections();
    } catch (err) {
      showToast(err.message, "error");
    }
  });

  // Action mode toggle & chain step builder controls
  el.actionModeSingle.addEventListener("click", () => {
    setActionMode("single");
  });

  el.actionModeChain.addEventListener("click", () => {
    setActionMode("chain");
    if (state.chainSteps.length === 0) {
      state.chainSteps.push(createDefaultCommandStep());
      renderChainSteps();
    }
  });

  el.btnAddChainStep.addEventListener("click", () => {
    state.chainSteps.push(createDefaultCommandStep());
    renderChainSteps();
  });

  // Action form submit
  el.actionForm.addEventListener("submit", async (event) => {
    event.preventDefault();
    let envVars;
    try {
      envVars = parseEnvVarsText(el.actionEnvVars.value);
    } catch (err) {
      showToast(err.message, "error");
      return;
    }

    const id = el.actionId.value.trim();
    const sectionId = Number(el.actionSectionId.value);
    const payload = {
      name: el.actionName.value.trim(),
      category: el.actionCategory.value,
      start_cmd: el.actionStartCmd.value.trim(),
      stop_cmd: el.actionStopCmd.value.trim() || null,
      cwd: el.actionCwd.value.trim(),
      env_vars: envVars,
      status_cmd: el.actionStatusCmd.value.trim() || null,
      is_one_shot: el.actionOneShot.checked,
      steps: null,
    };

    if (state.actionMode === "chain") {
      const validation = collectValidatedChainSteps();
      if (validation.error) {
        showToast(validation.error, "error");
        return;
      }
      payload.steps = validation.steps;
      // Backend generates a concise summary start_cmd automatically for chains.
      payload.start_cmd = "";
    }

    try {
      if (id) {
        await apiRequest(`/api/actions/${id}`, {
          method: "PATCH",
          body: { ...payload, section_id: sectionId },
        });
        showToast("Action updated", "success");
      } else {
        const created = await apiRequest(`/api/sections/${sectionId}/actions`, {
          method: "POST",
          body: payload,
        });
        showToast("Action created", "success");
        await loadSections();
        selectAction(created.id);
        closeModal(el.actionModal);
        return;
      }
      closeModal(el.actionModal);
      await loadSections();
    } catch (err) {
      showToast(err.message, "error");
    }
  });

  el.btnActionBrowseCwd.addEventListener("click", async () => {
    if (!hasNativeFolderPicker()) return;
    try {
      const folder = await window.pywebview.api.pick_folder();
      if (folder) el.actionCwd.value = folder;
    } catch (err) {
      showToast(`Folder picker failed: ${err.message}`, "error");
    }
  });

  // Import Repo modal controls
  el.btnImportBrowse.addEventListener("click", async () => {
    if (!hasNativeFolderPicker()) return;
    try {
      const folder = await window.pywebview.api.pick_folder();
      if (folder) {
        el.importRepoPath.value = folder;
        await scanRepositoryPath(folder);
      }
    } catch (err) {
      showToast(`Folder picker failed: ${err.message}`, "error");
    }
  });

  el.btnImportScan.addEventListener("click", () => scanRepositoryPath(el.importRepoPath.value));

  el.importRepoPath.addEventListener("keydown", (event) => {
    if (event.key === "Enter") {
      event.preventDefault();
      scanRepositoryPath(el.importRepoPath.value);
    }
  });

  el.importSectionName.addEventListener("input", () => {
    el.importSectionName.dataset.autoSynced = "false";
    updateImportConfirmState();
  });

  el.importConflictTarget.addEventListener("change", () => {
    if (!state.importDraft) return;
    state.importDraft.target_section_id = Number(el.importConflictTarget.value);
    applyImportModeSelection({ resetChecks: true });
  });

  el.importConflictBanner.addEventListener("change", (event) => {
    const target = event.target;
    if (!state.importDraft || !target || target.name !== "import-mode") return;
    state.importDraft.mode = target.value;
    applyImportModeSelection({ resetChecks: true });
  });

  el.importSelectAll.addEventListener("change", () => {
    if (!state.importDraft) return;
    const checked = el.importSelectAll.checked;
    for (const action of state.importDraft.actions) {
      action.selected = checked;
    }
    for (const rowCheck of el.importActionsTbody.querySelectorAll('.col-check input[type="checkbox"]')) {
      rowCheck.checked = checked;
    }
    updateImportConfirmState();
  });

  const submitImportRequest = async (mode, conflict, sectionName, selectedActions) => {
    const repoPath = state.importDraft.repo_path;
    const body = {
      name: sectionName || (conflict ? conflict.section_name : state.importDraft.suggested_section_name),
      description: `Imported from ${repoPath}`,
      source_path: repoPath,
      mode,
      actions: selectedActions,
    };
    if (mode !== "create_new" && conflict) {
      body.target_section_id = conflict.section_id;
    }

    const resultSection = await apiRequest("/api/repo/import", {
      method: "POST",
      body,
    });
    state.importDraft = null;
    closeModal(el.importModal);

    if (mode === "add_diff" && conflict) {
      const addedCount = resultSection?.added_count ?? selectedActions.length;
      showToast(`Added ${addedCount} new action(s) to "${conflict.section_name}"`, "success");
    } else if (mode === "override" && conflict) {
      showToast(
        `Overrode "${conflict.section_name}" (${selectedActions.length} actions)`,
        "success"
      );
    } else {
      showToast(`Imported "${body.name}" (${selectedActions.length} actions)`, "success");
    }

    await loadSections();
    if (resultSection?.actions?.length > 0) {
      selectAction(resultSection.actions[0].id);
    }
  };

  el.btnImportConfirm.addEventListener("click", async () => {
    if (!state.importDraft) return;
    const hasConflicts =
      Array.isArray(state.importDraft.conflicts) && state.importDraft.conflicts.length > 0;
    const mode = hasConflicts ? state.importDraft.mode : "create_new";
    const conflict = hasConflicts ? getSelectedConflict() : null;
    const sectionName = el.importSectionName.value.trim();
    const selectedActions = state.importDraft.actions
      .filter((a) => a.selected)
      .map((a) => ({
        name: String(a.name ?? "").trim(),
        category: a.category,
        start_cmd: String(a.start_cmd ?? "").trim(),
        stop_cmd: a.stop_cmd || null,
        cwd: a.cwd || state.importDraft.repo_path,
        env_vars: a.env_vars || {},
        status_cmd: a.status_cmd || null,
        is_one_shot: Boolean(a.is_one_shot),
      }));

    if (selectedActions.length === 0) return;
    if (mode === "create_new" && !sectionName) return;

    if (mode === "override" && conflict) {
      openConfirmModal(
        `Override section "${conflict.section_name}"? Existing actions in this section will be replaced with the ${selectedActions.length} selected action(s).`,
        async () => {
          try {
            await submitImportRequest(mode, conflict, sectionName, selectedActions);
          } catch (err) {
            showToast(`Override failed: ${err.message}`, "error");
          }
        }
      );
      return;
    }

    try {
      await submitImportRequest(mode, conflict, sectionName, selectedActions);
    } catch (err) {
      showToast(`Import failed: ${err.message}`, "error");
    }
  });

  // Confirm delete modal
  el.btnConfirmDelete.addEventListener("click", async () => {
    const callback = state.confirmCallback;
    state.confirmCallback = null;
    closeModal(el.confirmModal);
    if (!callback) return;
    try {
      await callback();
    } catch (err) {
      showToast(err.message, "error");
    }
  });

  // Log toolbar controls
  el.logFilter.addEventListener("input", () => {
    logViewer.setFilter(el.logFilter.value);
  });

  el.logAutoScroll.addEventListener("change", () => {
    logViewer.setAutoScroll(el.logAutoScroll.checked);
  });

  el.btnClearLogs.addEventListener("click", async () => {
    if (state.selectedActionId === null) return;
    try {
      await apiRequest(`/api/actions/${state.selectedActionId}/logs`, { method: "DELETE" });
      logViewer.clear();
    } catch (err) {
      showToast(`Failed to clear logs: ${err.message}`, "error");
    }
  });

  if (el.btnReplayTour) {
    el.btnReplayTour.addEventListener("click", () => {
      tourController?.start();
    });
  }
}

async function init() {
  cacheElements();
  applyTheme(getStoredTheme());
  logViewer = new LogViewer(el.logViewport, {
    onStatusChange(actionId, runtime) {
      setRuntime(actionId, runtime);
      refreshActionRuntimeUI(actionId);
      refreshSectionCounts();
      renderLogTabs();
      refreshLogHeader();
    },
  });

  bindEvents();
  connectStatusWs();

  approvalsController = createApprovalsController({
    apiRequest,
    showToast,
    openModal,
    closeModal,
    openActionModalWithPreset,
  });
  await approvalsController.init();

  activityController = createActivityController({
    apiRequest,
    showToast,
    openModal,
    closeModal,
  });
  await activityController.init();

  networkController = createNetworkController({
    apiRequest,
    showToast,
    openModal,
    closeModal,
    openConfirmModal,
  });
  await networkController.init();

  yamlModalController = createYamlModalController({
    apiRequest,
    showToast,
    openModal,
    closeModal,
    openConfirmModal,
    onBoardChanged: () => loadSections(),
  });
  await yamlModalController.init();

  chatController = createChatController({
    apiRequest,
    showToast,
    openModal,
    closeModal,
    openConfirmModal,
    hasNativeFolderPicker,
    onActionsChanged: () => loadSections(),
    openActionModalWithPreset,
    openApprovalsModal: (options) => approvalsController.openApprovalsModal(options),
  });
  await chatController.init();

  tourController = createTourController({ apiRequest });

  setupController = createSetupController({
    apiRequest,
    showToast,
    openModal,
    closeModal,
    openSettingsForExternalApi: async () => {
      await chatController.openSettingsModal();
      const modeSelect = document.getElementById("settings-provider-mode");
      if (modeSelect) {
        modeSelect.value = "external";
        modeSelect.dispatchEvent(new Event("change"));
      }
    },
    onLlmStatusChanged: async () => {
      await chatController.refreshStatus({ silent: true });
    },
    onOnboardingComplete: () => {
      tourController.maybeAutoStart({ onboarding_completed: true, tour_completed: false });
    },
  });
  await setupController.init();
  tourController.maybeAutoStart(setupController.getUiSettings?.());

  try {
    await loadSections({ preserveSelection: false });
    // Non-blocking initial reconciliation so already-running external services appear immediately.
    apiRequest("/api/actions/reconcile", { method: "POST" }).catch(() => {});
  } catch (err) {
    el.sectionsContainer.innerHTML = "";
    const emptyErr = document.createElement("div");
    emptyErr.className = "empty-state";
    emptyErr.textContent = `Failed to load sections: ${err.message}`;
    el.sectionsContainer.appendChild(emptyErr);
    showToast(`Failed to load sections: ${err.message}`, "error");
  }

  await pollTelemetry();
  window.setInterval(pollTelemetry, TELEMETRY_INTERVAL_MS);
}

init();
