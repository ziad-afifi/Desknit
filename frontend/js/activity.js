/**
 * Activity & Audit Log modal controller.
 * Strictly builds dynamic DOM via createElement/textContent/replaceChildren
 * with zero unsafe HTML sinks.
 */

const MAX_AUDIT_ROWS = 200;

function formatTimestamp(isoString) {
  if (!isoString) return "";
  const date = new Date(isoString);
  if (Number.isNaN(date.getTime())) return String(isoString);
  return date.toLocaleString(undefined, {
    month: "short",
    day: "2-digit",
    hour: "2-digit",
    minute: "2-digit",
    second: "2-digit",
  });
}

function slugifyClass(value, fallback = "unknown") {
  const cleaned = String(value || "")
    .trim()
    .toLowerCase()
    .replace(/[^a-z0-9]+/g, "-")
    .replace(/^-+|-+$/g, "");
  return cleaned || fallback;
}

function formatArgsPretty(argumentsJson) {
  if (argumentsJson === null || argumentsJson === undefined || argumentsJson === "") {
    return "{}";
  }
  if (typeof argumentsJson === "object") {
    try {
      return JSON.stringify(argumentsJson, null, 2);
    } catch {
      return String(argumentsJson);
    }
  }
  try {
    return JSON.stringify(JSON.parse(String(argumentsJson)), null, 2);
  } catch {
    return String(argumentsJson);
  }
}

function hasMeaningfulArgs(argumentsJson) {
  const raw = String(argumentsJson ?? "").trim();
  return raw !== "" && raw !== "{}" && raw !== "null";
}

function createPill(text, className) {
  const pill = document.createElement("span");
  pill.className = className;
  pill.textContent = text;
  return pill;
}

export function createActivityController({
  apiRequest,
  showToast,
  openModal,
  closeModal,
}) {
  const state = {
    logs: [],
    loading: false,
    modalOpen: false,
    callerFilter: "",
    statusFilter: "",
  };

  const el = {
    btnOpen: document.getElementById("btn-activity"),
    modal: document.getElementById("activity-modal"),
    callerSelect: document.getElementById("audit-filter-caller"),
    statusSelect: document.getElementById("audit-filter-status"),
    btnRefresh: document.getElementById("btn-audit-refresh"),
    list: document.getElementById("audit-list"),
  };

  function matchesActiveFilter(entry) {
    if (!entry) return false;
    if (state.callerFilter && entry.caller_identity !== state.callerFilter) {
      return false;
    }
    if (state.statusFilter && entry.status !== state.statusFilter) {
      return false;
    }
    return true;
  }

  function renderAuditRow(entry) {
    const statusText = String(entry.status || "ok").toLowerCase();
    const callerText = String(entry.caller_identity || "Unknown");

    const card = document.createElement("article");
    card.className = `audit-row audit-status-${slugifyClass(statusText, "ok")}`;
    if (entry.id !== undefined && entry.id !== null) {
      card.dataset.auditId = String(entry.id);
    }

    const header = document.createElement("div");
    header.className = "audit-row-header";

    const badges = document.createElement("div");
    badges.className = "audit-badges";

    badges.appendChild(
      createPill(callerText, `audit-pill audit-caller-${slugifyClass(callerText, "user")}`)
    );
    badges.appendChild(
      createPill(statusText, `audit-pill audit-status-pill-${slugifyClass(statusText, "ok")}`)
    );

    const endpoint = document.createElement("code");
    endpoint.className = "audit-endpoint mono";
    endpoint.textContent = String(entry.endpoint_or_tool || "unknown");
    badges.appendChild(endpoint);

    header.appendChild(badges);

    const metaRight = document.createElement("div");
    metaRight.className = "audit-meta-right mono";
    if (entry.client_ip) {
      const ip = document.createElement("span");
      ip.className = "audit-ip";
      ip.textContent = String(entry.client_ip);
      metaRight.appendChild(ip);
    }
    const ts = document.createElement("span");
    ts.className = "audit-ts";
    ts.textContent = formatTimestamp(entry.created_at);
    metaRight.appendChild(ts);
    header.appendChild(metaRight);

    card.appendChild(header);

    if (entry.detail) {
      const detail = document.createElement("div");
      detail.className = "audit-detail";
      detail.textContent = String(entry.detail);
      card.appendChild(detail);
    }

    if (hasMeaningfulArgs(entry.arguments_json)) {
      const details = document.createElement("details");
      details.className = "audit-args-details";

      const summary = document.createElement("summary");
      summary.textContent = "Arguments JSON";
      details.appendChild(summary);

      const pre = document.createElement("pre");
      pre.className = "audit-args-pre mono";
      pre.textContent = formatArgsPretty(entry.arguments_json);
      details.appendChild(pre);

      card.appendChild(details);
    }

    return card;
  }

  function renderList() {
    if (!el.list) return;
    if (state.loading && state.logs.length === 0) {
      const loading = document.createElement("div");
      loading.className = "empty-state";
      loading.textContent = "Loading audit log…";
      el.list.replaceChildren(loading);
      return;
    }

    if (state.logs.length === 0) {
      const empty = document.createElement("div");
      empty.className = "empty-state";
      empty.textContent =
        state.callerFilter || state.statusFilter
          ? "No audit log entries match the active filters."
          : "No audit log entries yet.";
      el.list.replaceChildren(empty);
      return;
    }

    const fragment = document.createDocumentFragment();
    for (const entry of state.logs) {
      fragment.appendChild(renderAuditRow(entry));
    }
    el.list.replaceChildren(fragment);
  }

  async function loadAuditLogs() {
    state.loading = true;
    if (el.btnRefresh) el.btnRefresh.disabled = true;
    if (state.logs.length === 0) {
      renderList();
    }

    const params = new URLSearchParams();
    params.set("limit", String(MAX_AUDIT_ROWS));
    if (state.callerFilter) params.set("caller", state.callerFilter);
    if (state.statusFilter) params.set("status", state.statusFilter);

    try {
      const data = await apiRequest(`/api/audit?${params.toString()}`);
      state.logs = Array.isArray(data?.logs) ? data.logs : [];
    } catch (err) {
      showToast(`Failed to load audit log: ${err.message}`, "error");
    } finally {
      state.loading = false;
      if (el.btnRefresh) el.btnRefresh.disabled = false;
      renderList();
    }
  }

  function isModalVisible() {
    return Boolean(el.modal && !el.modal.classList.contains("hidden"));
  }

  function handleAuditEvent(payload) {
    const entry = payload?.log;
    if (!entry) return;
    // Only prepend live entries while the modal is open and the row matches current filters
    // so closed modals never accumulate stale DOM nodes or break filtered views.
    if (!isModalVisible()) return;
    if (!matchesActiveFilter(entry)) return;
    if (entry.id !== undefined && state.logs.some((item) => item.id === entry.id)) {
      return;
    }
    state.logs.unshift(entry);
    if (state.logs.length > MAX_AUDIT_ROWS) {
      state.logs.length = MAX_AUDIT_ROWS;
    }
    renderList();
  }

  async function openActivityModal() {
    if (!el.modal) return;
    state.modalOpen = true;
    openModal(el.modal);
    await loadAuditLogs();
  }

  function closeActivityModal() {
    if (!el.modal) return;
    state.modalOpen = false;
    closeModal(el.modal);
  }

  function bindEvents() {
    if (el.btnOpen) {
      el.btnOpen.addEventListener("click", () => {
        openActivityModal();
      });
    }
    if (el.callerSelect) {
      el.callerSelect.addEventListener("change", () => {
        state.callerFilter = el.callerSelect.value;
        loadAuditLogs();
      });
    }
    if (el.statusSelect) {
      el.statusSelect.addEventListener("change", () => {
        state.statusFilter = el.statusSelect.value;
        loadAuditLogs();
      });
    }
    if (el.btnRefresh) {
      el.btnRefresh.addEventListener("click", () => {
        loadAuditLogs();
      });
    }
  }

  async function init() {
    bindEvents();
  }

  return {
    init,
    openActivityModal,
    closeActivityModal,
    loadAuditLogs,
    handleAuditEvent,
  };
}
