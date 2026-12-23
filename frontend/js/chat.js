/**
 * Top-bar LLM controls, collapsible Desknit Worker chat drawer, and LLM settings modal.
 * Strictly builds dynamic DOM via createElement/textContent with zero external dependencies.
 */

import { copyText } from "/js/clipboard.js";

const LLM_STATUS_POLL_MS = 10000;
const DEFAULT_MAX_PINNED = 5;
const NEAR_BOTTOM_THRESHOLD_PX = 80;
const ACTION_MUTATING_TOOLS = new Set(["run_action", "stop_action"]);
const LOCAL_HOSTNAMES = new Set(["127.0.0.1", "localhost", "::1", "0.0.0.0"]);
const EXTERNAL_PROVIDER_PRESETS = Object.freeze({
  lmstudio: { label: "LM Studio", url: "http://127.0.0.1:1234/v1" },
  llamacpp: { label: "llama.cpp", url: "http://127.0.0.1:8080/v1" },
  jan: { label: "Jan", url: "http://127.0.0.1:1337/v1" },
  localai: { label: "LocalAI", url: "http://127.0.0.1:8080/v1" },
  vllm: { label: "vLLM", url: "http://127.0.0.1:8000/v1" },
  openrouter: { label: "OpenRouter", url: "https://openrouter.ai/api/v1" },
  openai: { label: "OpenAI", url: "https://api.openai.com/v1" },
  groq: { label: "Groq", url: "https://api.groq.com/openai/v1" },
  nvidia: { label: "NVIDIA Build", url: "https://integrate.api.nvidia.com/v1" },
});

function isLocalHostUrl(rawUrl) {
  const cleaned = String(rawUrl || "").trim();
  if (!cleaned) return false;
  // Prefix http:// when scheme is missing so the URL parser reads host/IPv6 accurately.
  const parseTarget = /^[a-zA-Z][a-zA-Z0-9+.-]*:\/\//.test(cleaned)
    ? cleaned
    : `http://${cleaned}`;
  try {
    const parsed = new URL(parseTarget);
    const host = parsed.hostname.replace(/^\[|\]$/g, "").replace(/\.$/, "").toLowerCase();
    return LOCAL_HOSTNAMES.has(host) || host.endsWith(".local");
  } catch {
    return false;
  }
}

function findPresetByUrl(rawUrl) {
  const target = String(rawUrl || "").trim().replace(/\/+$/, "").toLowerCase();
  if (!target) return "";
  for (const [key, preset] of Object.entries(EXTERNAL_PROVIDER_PRESETS)) {
    if (preset.url.toLowerCase() === target) return key;
  }
  return "";
}

function formatTimestamp(isoString) {
  if (!isoString) return "";
  const date = new Date(isoString);
  if (Number.isNaN(date.getTime())) return "";
  const hh = String(date.getHours()).padStart(2, "0");
  const mm = String(date.getMinutes()).padStart(2, "0");
  const ss = String(date.getSeconds()).padStart(2, "0");
  return `${hh}:${mm}:${ss}`;
}

function formatJsonValue(value) {
  if (value === undefined) return "";
  if (typeof value === "string") return value;
  try {
    return JSON.stringify(value, null, 2);
  } catch {
    return String(value);
  }
}

function stateCssSlug(stateValue) {
  if (stateValue === "API: READY") return "API-READY";
  if (stateValue === "ACTIVE" || stateValue === "IDLE" || stateValue === "OFF") {
    return stateValue;
  }
  return "OFF";
}

function isExternalConfigIncomplete(status) {
  if (!status || status.provider_mode !== "external") return false;
  const baseUrl = String(status.external_base_url || "").trim();
  const modelName = String(status.external_model_name || "").trim();
  if (!baseUrl || !modelName) return true;
  // Local OpenAI-compatible servers (LM Studio, llama.cpp, Jan, LocalAI, vLLM) are keyless.
  const isLocal = Boolean(status.external_is_local) || isLocalHostUrl(baseUrl);
  return !isLocal && !status.has_api_key;
}

function parseRootsTextarea(text) {
  return String(text ?? "")
    .split(/\r?\n/)
    .map((line) => line.trim())
    .filter(Boolean);
}

function hasActionMutatingTool(toolCalls) {
  if (!Array.isArray(toolCalls)) return false;
  return toolCalls.some((tc) => tc && ACTION_MUTATING_TOOLS.has(tc.name));
}

function deriveShortName(command) {
  const cleaned = String(command || "").trim().replace(/\s+/g, " ");
  if (!cleaned) return "Promoted Command";
  if (cleaned.length <= 40) return cleaned;
  return `${cleaned.slice(0, 39)}…`;
}

function normalizeApprovalId(id) {
  if (id === undefined || id === null || id === "") return null;
  return String(id);
}

function getPendingApprovalEntries(toolCalls) {
  if (!Array.isArray(toolCalls)) return [];
  const byId = new Map();
  for (const tc of toolCalls) {
    if (tc?.result && typeof tc.result === "object" && tc.result.status === "pending_approval") {
      const rawId = tc.result.approval_id ?? tc.result.approval?.id;
      const key = normalizeApprovalId(rawId);
      if (key === null) continue;
      const isFallback = Boolean(tc.fallback);
      const existing = byId.get(key);
      if (existing) {
        existing.fallback = existing.fallback || isFallback;
      } else {
        byId.set(key, { id: key, fallback: isFallback });
      }
    }
  }
  return Array.from(byId.values());
}

function formatApprovalButtonState(approvalId, info) {
  const status = String(info?.status || "PENDING").toUpperCase();
  const hasRc = info?.returncode !== null && info?.returncode !== undefined;
  if (status === "EXECUTED") {
    const rc = hasRc ? info.returncode : 0;
    return {
      text: `Approval #${approvalId} — EXECUTED (exit ${rc}) · View result`,
      modifier: "is-executed",
    };
  }
  if (status === "FAILED") {
    const rc = hasRc ? info.returncode : "?";
    return {
      text: `Approval #${approvalId} — FAILED (exit ${rc}) · View result`,
      modifier: "is-failed",
    };
  }
  if (status === "REJECTED") {
    return {
      text: `Approval #${approvalId} — Rejected`,
      modifier: "is-rejected",
    };
  }
  if (status === "APPROVED") {
    return {
      text: `Approval #${approvalId} — Running…`,
      modifier: "is-running",
    };
  }
  return {
    text: `Pending approval #${approvalId} — Review in Approvals`,
    modifier: "",
  };
}

function applyApprovalButtonState(btn, approvalId, info) {
  const { text, modifier } = formatApprovalButtonState(approvalId, info);
  btn.classList.remove("is-executed", "is-failed", "is-rejected", "is-running");
  if (modifier) btn.classList.add(modifier);
  btn.textContent = text;
}

function getApprovalResultStatus(msg) {
  const tc = Array.isArray(msg?.tool_calls) ? msg.tool_calls[0] : null;
  const raw = tc?.result?.status;
  if (!raw) return "";
  return String(raw).toUpperCase();
}

function getPromotablePreset(toolCalls, defaultCwd) {
  if (!Array.isArray(toolCalls)) return null;
  for (const tc of toolCalls) {
    if (!tc) continue;
    const args = tc.arguments || {};
    if (
      tc.name === "docker_start" &&
      args.name &&
      tc.ok !== false &&
      !tc.error &&
      tc.result?.ok !== false
    ) {
      const containerName = String(args.name).trim();
      if (containerName) {
        return {
          name: `Docker: ${containerName}`,
          category: "container",
          start_cmd: `docker start ${containerName}`,
          stop_cmd: `docker stop ${containerName}`,
          cwd: defaultCwd || "",
          is_one_shot: false,
        };
      }
    }
    if (tc.name === "propose_shell_command" && args.command && args.cwd) {
      const command = String(args.command).trim();
      const cwd = String(args.cwd).trim();
      if (command && cwd) {
        return {
          name: deriveShortName(command),
          category: "custom",
          start_cmd: command,
          stop_cmd: "",
          cwd,
          is_one_shot: true,
        };
      }
    }
  }
  return null;
}

export function createChatController({
  apiRequest,
  showToast,
  openModal,
  closeModal,
  openConfirmModal,
  hasNativeFolderPicker,
  onActionsChanged,
  openActionModalWithPreset,
  openApprovalsModal,
}) {
  const state = {
    llmStatus: null,
    messages: [],
    approvalStatus: new Map(),
    pinnedCount: 0,
    maxPinned: DEFAULT_MAX_PINNED,
    pinnedOnly: false,
    drawerOpen: false,
    sending: false,
    sendAbortController: null,
    stopRequested: false,
    waking: false,
    messagesLoaded: false,
    clearKeyPending: false,
    pollTimer: null,
  };

  const el = {
    statePill: document.getElementById("llm-state-pill"),
    stateDot: document.getElementById("llm-state-dot"),
    stateText: document.getElementById("llm-state-text"),
    btnToggle: document.getElementById("btn-llm-toggle"),
    btnWake: document.getElementById("btn-llm-wake"),
    autoWakeWrap: document.getElementById("llm-autowake-wrap"),
    autoWakeToggle: document.getElementById("llm-autowake-toggle"),
    btnSettings: document.getElementById("btn-llm-settings"),
    btnToggleChat: document.getElementById("btn-toggle-chat"),

    drawer: document.getElementById("chat-drawer"),
    btnCloseChat: document.getElementById("btn-close-chat"),
    modelSubtitle: document.getElementById("chat-model-subtitle"),
    pinnedCounter: document.getElementById("chat-pinned-counter"),
    pinnedOnly: document.getElementById("chat-pinned-only"),
    btnClear: document.getElementById("btn-chat-clear"),
    statusBanner: document.getElementById("chat-status-banner"),
    statusBannerText: document.getElementById("chat-status-banner-text"),
    btnBannerSettings: document.getElementById("btn-banner-open-settings"),
    messagesList: document.getElementById("chat-messages"),
    thinking: document.getElementById("chat-thinking"),
    form: document.getElementById("chat-form"),
    input: document.getElementById("chat-input"),
    btnSend: document.getElementById("btn-chat-send"),

    settingsModal: document.getElementById("llm-settings-modal"),
    settingsForm: document.getElementById("llm-settings-form"),
    providerMode: document.getElementById("settings-provider-mode"),
    ollamaFields: document.getElementById("settings-ollama-fields"),
    externalFields: document.getElementById("settings-external-fields"),
    ollamaUrl: document.getElementById("settings-ollama-url"),
    ollamaModel: document.getElementById("settings-ollama-model"),
    ollamaModelsDatalist: document.getElementById("ollama-models-datalist"),
    btnOllamaFetchModels: document.getElementById("btn-ollama-fetch-models"),
    ollamaKeepAlive: document.getElementById("settings-ollama-keepalive"),
    ollamaNumCtx: document.getElementById("settings-ollama-numctx"),
    ollamaTemp: document.getElementById("settings-ollama-temp"),
    settingsAutoWake: document.getElementById("settings-autowake"),
    extPreset: document.getElementById("settings-ext-preset"),
    extLabel: document.getElementById("settings-ext-label"),
    extUrl: document.getElementById("settings-ext-url"),
    extModel: document.getElementById("settings-ext-model"),
    extModelsDatalist: document.getElementById("ext-models-datalist"),
    btnExtFetchModels: document.getElementById("btn-ext-fetch-models"),
    extKey: document.getElementById("settings-ext-key"),
    extKeyStatus: document.getElementById("settings-ext-key-status"),
    btnClearApiKey: document.getElementById("btn-clear-api-key"),
    allowedRoots: document.getElementById("settings-allowed-roots"),
    btnAddRoot: document.getElementById("btn-settings-add-root"),
    btnSaveSettings: document.getElementById("btn-llm-settings-save"),
  };

  function updatePinnedCounter() {
    el.pinnedCounter.textContent = `Pinned: ${state.pinnedCount}/${state.maxPinned}`;
    el.pinnedCounter.classList.toggle("is-full", state.pinnedCount >= state.maxPinned);
  }

  function renderStatus() {
    const status = state.llmStatus;
    const stateValue = status?.state || "OFF";
    const slug = stateCssSlug(stateValue);
    const isEnabled = Boolean(status?.llm_enabled);
    const isOllama = status?.provider_mode !== "external";
    const providerLabel = status?.provider_label || (isOllama ? "Ollama" : "External API");
    const modelName = status?.model || "unconfigured";

    el.statePill.className = `llm-state-pill llm-state-${slug}`;
    el.stateDot.className = `status-dot llm-dot-${slug}`;
    el.stateText.textContent = stateValue;
    el.statePill.title = `${providerLabel} — ${modelName} (${stateValue})`;

    el.btnToggle.textContent = isEnabled ? "Off" : "Start";
    el.btnToggle.title = isEnabled ? "Disable LLM" : "Enable LLM";

    const showWake = isOllama && stateValue === "IDLE";
    el.btnWake.classList.toggle("hidden", !showWake);
    el.btnWake.disabled = !showWake || state.waking;
    el.btnWake.textContent = state.waking ? "Waking…" : "Wake";

    el.autoWakeWrap.classList.toggle("hidden", !isOllama);
    el.autoWakeToggle.checked = Boolean(status?.auto_wake_for_agents);

    el.modelSubtitle.textContent = modelName ? `${providerLabel} · ${modelName}` : providerLabel;

    renderStatusBanner();
  }

  function renderStatusBanner() {
    const status = state.llmStatus;
    if (!status) {
      el.statusBanner.classList.add("hidden");
      return;
    }

    if (status.state === "OFF") {
      el.statusBannerText.textContent =
        "LLM is OFF — click Start in the top bar to enable chat.";
      el.btnBannerSettings.classList.add("hidden");
      el.statusBanner.classList.remove("hidden");
      return;
    }

    if (isExternalConfigIncomplete(status)) {
      el.statusBannerText.textContent =
        "Configure OpenAI-compatible Base URL, model, and API key (cloud only) in Settings.";
      el.btnBannerSettings.classList.remove("hidden");
      el.statusBanner.classList.remove("hidden");
      return;
    }

    el.statusBanner.classList.add("hidden");
  }

  function buildToolCallsDetails(toolCalls) {
    const details = document.createElement("details");
    details.className = "chat-tools";

    const summary = document.createElement("summary");
    summary.textContent = `Tool calls (${toolCalls.length})`;
    details.appendChild(summary);

    const list = document.createElement("div");
    list.className = "chat-tools-list";

    for (const tc of toolCalls) {
      const item = document.createElement("div");
      item.className = "chat-tool-item";

      const head = document.createElement("div");
      head.className = "chat-tool-head";

      const nameEl = document.createElement("span");
      nameEl.className = "chat-tool-name";
      nameEl.textContent = tc?.name || "unknown_tool";
      head.appendChild(nameEl);

      const badge = document.createElement("span");
      const ok = tc?.ok !== false && !tc?.error;
      badge.className = ok ? "chat-tool-badge chat-tool-ok" : "chat-tool-badge chat-tool-err";
      badge.textContent = ok ? "OK" : "ERR";
      head.appendChild(badge);
      item.appendChild(head);

      const argsLabel = document.createElement("span");
      argsLabel.className = "chat-tool-label";
      argsLabel.textContent = "Arguments";
      item.appendChild(argsLabel);

      const argsPre = document.createElement("pre");
      argsPre.className = "chat-tool-pre";
      argsPre.textContent = formatJsonValue(tc?.arguments ?? {});
      item.appendChild(argsPre);

      const outputValue = tc?.error ? tc.error : tc?.result;
      if (outputValue !== undefined && outputValue !== null && outputValue !== "") {
        const resLabel = document.createElement("span");
        resLabel.className = "chat-tool-label";
        resLabel.textContent = tc?.error ? "Error" : "Result";
        item.appendChild(resLabel);

        const resPre = document.createElement("pre");
        resPre.className = "chat-tool-pre";
        resPre.textContent = formatJsonValue(outputValue);
        item.appendChild(resPre);
      }

      list.appendChild(item);
    }

    details.appendChild(list);
    return details;
  }

  function buildMessageCard(msg) {
    const isUser = msg.role === "user";
    const isApprovalResult = msg.tool_name === "approval_result";
    const isPinned = Boolean(msg.is_pinned);
    const pinCapped = !isPinned && state.pinnedCount >= state.maxPinned;

    const card = document.createElement("article");
    card.className = "chat-msg";
    card.classList.add(isUser ? "chat-msg-user" : "chat-msg-assistant");
    if (isPinned) card.classList.add("chat-msg-pinned");
    if (isApprovalResult) {
      card.classList.add("chat-msg-approval-result");
      const resultStatus = getApprovalResultStatus(msg);
      if (resultStatus === "EXECUTED") card.classList.add("is-executed");
      else if (resultStatus === "FAILED") card.classList.add("is-failed");
      else if (resultStatus === "REJECTED") card.classList.add("is-rejected");
    }
    card.dataset.messageId = String(msg.id);

    const header = document.createElement("div");
    header.className = "chat-msg-header";

    const meta = document.createElement("div");
    meta.className = "chat-msg-meta";

    const roleEl = document.createElement("span");
    roleEl.className = "chat-msg-role";
    roleEl.textContent = isUser
      ? "You"
      : isApprovalResult
        ? "Approval result"
        : "Desknit Worker";
    meta.appendChild(roleEl);

    const tsText = formatTimestamp(msg.created_at);
    if (tsText) {
      const tsEl = document.createElement("span");
      tsEl.className = "chat-msg-ts";
      tsEl.textContent = tsText;
      meta.appendChild(tsEl);
    }

    if (isPinned) {
      const pinBadge = document.createElement("span");
      pinBadge.className = "chat-pin-badge";
      pinBadge.textContent = "Pinned";
      meta.appendChild(pinBadge);
    }

    header.appendChild(meta);

    const pinBtn = document.createElement("button");
    pinBtn.type = "button";
    pinBtn.className = "chat-pin-btn";
    if (isPinned) pinBtn.classList.add("is-pinned");
    if (pinCapped) {
      pinBtn.classList.add("is-capped");
      pinBtn.setAttribute("aria-disabled", "true");
    }
    pinBtn.textContent = isPinned ? "Pinned" : "Pin";
    pinBtn.title = isPinned
      ? "Unpin message"
      : pinCapped
        ? `Maximum ${state.maxPinned} pinned messages reached`
        : "Pin message to LLM context";
    pinBtn.addEventListener("click", () => togglePin(msg));
    header.appendChild(pinBtn);

    card.appendChild(header);

    if (isApprovalResult) {
      const resultPre = document.createElement("pre");
      resultPre.className = "chat-result-pre mono";
      resultPre.textContent = msg.content || "";
      card.appendChild(resultPre);

      const footerActions = document.createElement("div");
      footerActions.className = "chat-msg-actions";

      if (typeof openApprovalsModal === "function") {
        const viewBtn = document.createElement("button");
        viewBtn.type = "button";
        viewBtn.className = "btn btn-sm btn-secondary";
        viewBtn.textContent = "View in Approvals";
        viewBtn.addEventListener("click", () => openApprovalsModal({ filter: "ALL" }));
        footerActions.appendChild(viewBtn);
      }

      const copyBtn = document.createElement("button");
      copyBtn.type = "button";
      copyBtn.className = "btn btn-sm btn-secondary";
      copyBtn.textContent = "Copy";
      copyBtn.addEventListener("click", async () => {
        const ok = await copyText(msg.content || "");
        if (ok) {
          showToast("Output copied", "success");
        } else {
          showToast("Copy failed — select the text manually", "error");
        }
      });
      footerActions.appendChild(copyBtn);

      card.appendChild(footerActions);
      return card;
    }

    const body = document.createElement("div");
    body.className = "chat-msg-body";
    body.textContent = msg.content || "";
    card.appendChild(body);

    if (Array.isArray(msg.tool_calls) && msg.tool_calls.length > 0) {
      card.appendChild(buildToolCallsDetails(msg.tool_calls));

      if (!isUser) {
        const defaultCwd =
          Array.isArray(state.llmStatus?.allowed_roots) && state.llmStatus.allowed_roots.length > 0
            ? String(state.llmStatus.allowed_roots[0])
            : "";
        const pendingEntries = getPendingApprovalEntries(msg.tool_calls);
        const preset = getPromotablePreset(msg.tool_calls, defaultCwd);

        if (
          (pendingEntries.length > 0 && typeof openApprovalsModal === "function") ||
          (preset && typeof openActionModalWithPreset === "function")
        ) {
          const footerActions = document.createElement("div");
          footerActions.className = "chat-msg-actions";

          for (const entry of pendingEntries) {
            if (typeof openApprovalsModal !== "function") break;
            const approvalWrap = document.createElement("div");
            approvalWrap.className = "chat-approval-wrap";

            const reviewBtn = document.createElement("button");
            reviewBtn.type = "button";
            reviewBtn.className = "btn btn-sm btn-secondary chat-approval-btn";
            reviewBtn.dataset.approvalId = entry.id;
            applyApprovalButtonState(
              reviewBtn,
              entry.id,
              state.approvalStatus.get(entry.id)
            );
            reviewBtn.addEventListener("click", () => {
              const currentStatus = String(
                state.approvalStatus.get(entry.id)?.status || ""
              ).toUpperCase();
              const isFinished =
                currentStatus === "EXECUTED" ||
                currentStatus === "FAILED" ||
                currentStatus === "REJECTED";
              openApprovalsModal({ filter: isFinished ? "ALL" : "PENDING" });
            });
            approvalWrap.appendChild(reviewBtn);

            if (entry.fallback) {
              const note = document.createElement("span");
              note.className = "chat-approval-fallback-note";
              note.textContent = "Auto-queued by Desknit (model did not call the tool)";
              approvalWrap.appendChild(note);
            }

            footerActions.appendChild(approvalWrap);
          }

          if (preset && typeof openActionModalWithPreset === "function") {
            const promoteBtn = document.createElement("button");
            promoteBtn.type = "button";
            promoteBtn.className = "btn btn-sm btn-secondary";
            promoteBtn.textContent = "+ Save to Quick Actions";
            promoteBtn.addEventListener("click", () => openActionModalWithPreset(preset));
            footerActions.appendChild(promoteBtn);
          }

          card.appendChild(footerActions);
        }
      }
    }

    return card;
  }

  function renderMessages({ scrollToBottom = false } = {}) {
    updatePinnedCounter();
    el.messagesList.replaceChildren();

    const visible = state.pinnedOnly
      ? state.messages.filter((msg) => Boolean(msg.is_pinned))
      : state.messages;

    if (visible.length === 0) {
      const empty = document.createElement("div");
      empty.className = "chat-empty";
      empty.textContent = state.pinnedOnly
        ? "No pinned messages yet. Click Pin on any message to keep it in context."
        : "No messages yet. Ask Desknit Worker to check system health, manage actions, or inspect workspace files.";
      el.messagesList.appendChild(empty);
      return;
    }

    const fragment = document.createDocumentFragment();
    for (const msg of visible) {
      fragment.appendChild(buildMessageCard(msg));
    }
    el.messagesList.appendChild(fragment);

    if (scrollToBottom) {
      el.messagesList.scrollTop = el.messagesList.scrollHeight;
    }
  }

  async function refreshStatus({ silent = true } = {}) {
    try {
      const status = await apiRequest("/api/llm/status");
      state.llmStatus = status;
      renderStatus();
    } catch (err) {
      if (!silent) {
        showToast(`Failed to refresh LLM status: ${err.message}`, "error");
      }
    }
  }

  function updateApprovalButtons(approvalId) {
    const key = normalizeApprovalId(approvalId);
    if (key === null || !el.messagesList) return;
    const info = state.approvalStatus.get(key);
    const buttons = el.messagesList.querySelectorAll(".chat-approval-btn");
    for (const btn of buttons) {
      if (btn.dataset.approvalId === key) {
        applyApprovalButtonState(btn, key, info);
      }
    }
  }

  function hasAnyPendingApprovalMessages() {
    return state.messages.some(
      (msg) => getPendingApprovalEntries(msg?.tool_calls).length > 0
    );
  }

  async function seedApprovalStatuses() {
    if (!hasAnyPendingApprovalMessages()) return;
    try {
      const data = await apiRequest("/api/approvals?limit=200");
      const list = Array.isArray(data?.approvals) ? data.approvals : [];
      for (const approval of list) {
        const key = normalizeApprovalId(approval?.id);
        if (key === null) continue;
        state.approvalStatus.set(key, {
          status: approval.status,
          returncode: approval.returncode,
        });
        updateApprovalButtons(key);
      }
    } catch {
      // Silently ignore errors; live WS events will still update buttons.
    }
  }

  function handleApprovalEvent(payload) {
    const approval = payload?.approval;
    const key = normalizeApprovalId(approval?.id);
    if (key === null) return;
    state.approvalStatus.set(key, {
      status: approval.status,
      returncode: approval.returncode,
    });
    updateApprovalButtons(key);
  }

  function isNearBottom(container) {
    if (!container) return false;
    const distance = container.scrollHeight - container.scrollTop - container.clientHeight;
    return distance <= NEAR_BOTTOM_THRESHOLD_PX;
  }

  function upsertMessage(msg) {
    if (!msg || typeof msg !== "object") return;
    if (msg.id !== undefined && msg.id !== null) {
      const idStr = String(msg.id);
      const idx = state.messages.findIndex((existing) => String(existing?.id) === idStr);
      if (idx >= 0) {
        state.messages[idx] = msg;
        return;
      }
    }
    state.messages.push(msg);
  }

  function handleChatMessageAdded(message) {
    if (!message || typeof message !== "object" || message.id === undefined || message.id === null) {
      return;
    }
    // Wait until initial history is loaded so a single live event doesn't mask older messages.
    if (!state.messagesLoaded) {
      return;
    }
    const idStr = String(message.id);
    if (state.messages.some((existing) => String(existing?.id) === idStr)) {
      return;
    }
    const shouldScroll = isNearBottom(el.messagesList);
    state.messages.push(message);

    // Avoid wiping out the empty state banner if this is the first message.
    if (state.pinnedOnly && !message.is_pinned) {
      return;
    }
    if (state.messages.length === 1 || el.messagesList.querySelector(".chat-empty")) {
      renderMessages({ scrollToBottom: true });
      return;
    }
    el.messagesList.appendChild(buildMessageCard(message));
    if (shouldScroll) {
      el.messagesList.scrollTop = el.messagesList.scrollHeight;
    }
  }

  async function loadMessages({ scrollToBottom = true } = {}) {
    try {
      const data = await apiRequest("/api/chat/messages");
      state.messages = Array.isArray(data?.messages) ? data.messages : [];
      state.pinnedCount = Number(data?.pinned_count ?? 0);
      state.maxPinned = Number(data?.max_pinned ?? DEFAULT_MAX_PINNED);
      state.messagesLoaded = true;
      renderMessages({ scrollToBottom });
      await seedApprovalStatuses();
    } catch (err) {
      showToast(`Failed to load chat history: ${err.message}`, "error");
    }
  }

  async function togglePin(msg) {
    const isPinned = Boolean(msg.is_pinned);
    if (!isPinned && state.pinnedCount >= state.maxPinned) {
      showToast(
        `Maximum ${state.maxPinned} pinned messages reached — unpin one first`,
        "error"
      );
      return;
    }

    try {
      const method = isPinned ? "DELETE" : "POST";
      const result = await apiRequest(`/api/chat/messages/${msg.id}/pin`, { method });
      const updated = result?.message;
      if (updated) {
        const idx = state.messages.findIndex((item) => item.id === msg.id);
        if (idx >= 0) {
          state.messages[idx] = updated;
        }
      }
      state.pinnedCount = Number(result?.pinned_count ?? state.pinnedCount);
      state.maxPinned = Number(result?.max_pinned ?? state.maxPinned);
      renderMessages();
    } catch (err) {
      showToast(err.message, "error");
    }
  }

  async function handleToggleEnabled() {
    const nextEnabled = !Boolean(state.llmStatus?.llm_enabled);
    el.btnToggle.disabled = true;
    try {
      const status = await apiRequest("/api/llm/toggle", {
        method: "POST",
        body: { enabled: nextEnabled },
      });
      state.llmStatus = status;
      renderStatus();
      showToast(nextEnabled ? "LLM enabled" : "LLM turned OFF", "success");
    } catch (err) {
      showToast(`Failed to toggle LLM: ${err.message}`, "error");
    } finally {
      el.btnToggle.disabled = false;
    }
  }

  async function handleWake() {
    if (state.waking) return;
    state.waking = true;
    renderStatus();
    try {
      const status = await apiRequest("/api/llm/wake", { method: "POST" });
      state.llmStatus = status;
      showToast("Model is ACTIVE and ready", "success");
    } catch (err) {
      showToast(`Wake failed: ${err.message}`, "error");
      await refreshStatus({ silent: true });
    } finally {
      state.waking = false;
      renderStatus();
    }
  }

  async function handleAutoWakeChange() {
    const nextValue = el.autoWakeToggle.checked;
    el.autoWakeToggle.disabled = true;
    try {
      const status = await apiRequest("/api/llm/settings", {
        method: "PATCH",
        body: { auto_wake_for_agents: nextValue },
      });
      state.llmStatus = status;
      renderStatus();
      showToast(
        nextValue ? "Auto-Wake for Agents enabled" : "Auto-Wake for Agents disabled",
        "success"
      );
    } catch (err) {
      el.autoWakeToggle.checked = !nextValue;
      showToast(`Failed to update Auto-Wake: ${err.message}`, "error");
    } finally {
      el.autoWakeToggle.disabled = false;
    }
  }

  function setSendButtonMode(sending) {
    if (!el.btnSend) return;
    if (sending) {
      el.btnSend.disabled = false;
      el.btnSend.type = "button";
      el.btnSend.className = "btn btn-danger-subtle";
      el.btnSend.textContent = "Stop";
      el.btnSend.setAttribute("aria-label", "Stop generation");
      return;
    }
    el.btnSend.disabled = false;
    el.btnSend.type = "submit";
    el.btnSend.className = "btn btn-primary";
    el.btnSend.textContent = "Send";
    el.btnSend.setAttribute("aria-label", "Send message");
  }

  function handleStopGeneration() {
    if (!state.sending) return;
    state.stopRequested = true;
    // Disable briefly so rapid double-clicks do not stack cancel requests.
    el.btnSend.disabled = true;
    el.btnSend.textContent = "Stopping…";
    state.sendAbortController?.abort();
    apiRequest("/api/chat/cancel", { method: "POST" }).catch(() => {});
  }

  async function handleSendMessage(event) {
    event.preventDefault();
    if (state.sending) return;

    const text = el.input.value.trim();
    if (!text) return;

    const abortController = new AbortController();
    state.sendAbortController = abortController;
    state.stopRequested = false;
    state.sending = true;
    el.input.disabled = true;
    setSendButtonMode(true);
    el.thinking.classList.remove("hidden");

    try {
      const result = await apiRequest("/api/chat/send", {
        method: "POST",
        body: { message: text },
        signal: abortController.signal,
      });
      el.input.value = "";

      // Upsert because /api/chat/send broadcasts chat_message_added over WS before returning JSON.
      upsertMessage(result?.user_message);
      upsertMessage(result?.assistant_message);
      if (result?.pinned_count !== undefined) {
        state.pinnedCount = Number(result.pinned_count);
      }
      if (result?.max_pinned !== undefined) {
        state.maxPinned = Number(result.max_pinned);
      }
      if (result?.llm_status) {
        state.llmStatus = result.llm_status;
      }

      renderStatus();
      renderMessages({ scrollToBottom: true });

      const traces = result?.tool_traces || result?.assistant_message?.tool_calls;
      if (hasActionMutatingTool(traces) && typeof onActionsChanged === "function") {
        await onActionsChanged();
      }
    } catch (err) {
      if (state.stopRequested || err?.name === "AbortError" || err?.status === 499) {
        showToast("Generation stopped", "info");
      } else {
        showToast(err.message, "error");
        await refreshStatus({ silent: true });
      }
    } finally {
      state.sending = false;
      state.sendAbortController = null;
      state.stopRequested = false;
      el.input.disabled = false;
      setSendButtonMode(false);
      el.thinking.classList.add("hidden");
      if (state.drawerOpen) el.input.focus();
    }
  }

  function setDrawerOpen(open) {
    state.drawerOpen = Boolean(open);
    el.drawer.classList.toggle("hidden", !state.drawerOpen);
    el.drawer.setAttribute("aria-hidden", String(!state.drawerOpen));
    el.btnToggleChat.setAttribute("aria-expanded", String(state.drawerOpen));

    if (state.drawerOpen) {
      if (!state.messagesLoaded) {
        loadMessages({ scrollToBottom: true });
      }
      el.input.focus();
    }
  }

  function toggleDrawer() {
    setDrawerOpen(!state.drawerOpen);
  }

  function syncSettingsModePanels() {
    const isExternal = el.providerMode.value === "external";
    el.ollamaFields.classList.toggle("hidden", isExternal);
    el.externalFields.classList.toggle("hidden", !isExternal);
  }

  function updateApiKeyHint() {
    if (state.clearKeyPending) {
      el.extKeyStatus.textContent = "API key will be cleared when you click Save.";
      return;
    }
    const status = state.llmStatus;
    if (status?.has_api_key) {
      const masked = status.masked_api_key || "saved";
      el.extKeyStatus.textContent = `Saved: ${masked} (leave blank to keep)`;
    } else if (isLocalHostUrl(el.extUrl.value)) {
      el.extKeyStatus.textContent =
        "Optional for local OpenAI-compatible servers (LM Studio, llama.cpp, Jan, LocalAI, vLLM).";
    } else {
      el.extKeyStatus.textContent = "No API key saved";
    }
  }

  function populateDatalist(datalistEl, models) {
    if (!datalistEl) return;
    const options = models.map((modelId) => {
      const opt = document.createElement("option");
      opt.value = modelId;
      return opt;
    });
    datalistEl.replaceChildren(...options);
  }

  async function handleFetchModels(mode) {
    const isOllama = mode === "ollama";
    const btn = isOllama ? el.btnOllamaFetchModels : el.btnExtFetchModels;
    const urlInput = isOllama ? el.ollamaUrl : el.extUrl;
    const modelInput = isOllama ? el.ollamaModel : el.extModel;
    const datalistEl = isOllama ? el.ollamaModelsDatalist : el.extModelsDatalist;
    const baseUrl = urlInput ? urlInput.value.trim() : "";

    const body = { provider_mode: mode };
    if (baseUrl) body.base_url = baseUrl;
    if (!isOllama && el.extKey && el.extKey.value.trim()) {
      body.external_api_key = el.extKey.value.trim();
    }

    if (btn) {
      btn.disabled = true;
      btn.textContent = "…";
    }
    try {
      const data = await apiRequest("/api/llm/models", { method: "POST", body });
      const models = Array.isArray(data?.models) ? data.models : [];
      populateDatalist(datalistEl, models);
      if (models.length === 0) {
        showToast("No models reported by server", "info");
        return;
      }
      if (modelInput && !modelInput.value.trim()) {
        modelInput.value = models[0];
      }
      showToast(`Found ${models.length} model(s)`, "success");
    } catch (err) {
      showToast(`Failed to fetch models: ${err.message}`, "error");
    } finally {
      if (btn) {
        btn.disabled = false;
        btn.textContent = "Fetch";
      }
    }
  }

  async function openSettingsModal() {
    if (!state.llmStatus) {
      await refreshStatus({ silent: true });
    }
    const status = state.llmStatus || {};
    state.clearKeyPending = false;

    el.providerMode.value = status.provider_mode === "external" ? "external" : "ollama";
    el.ollamaUrl.value = status.ollama_base_url || "";
    el.ollamaModel.value = status.ollama_model || "";
    el.ollamaKeepAlive.value = status.ollama_keep_alive || "3m";
    el.ollamaNumCtx.value = status.ollama_num_ctx ?? 3072;
    el.ollamaTemp.value = status.ollama_temperature ?? 0.15;
    el.settingsAutoWake.checked = Boolean(status.auto_wake_for_agents);

    el.extLabel.value = status.external_provider_label || "";
    el.extUrl.value = status.external_base_url || "";
    el.extModel.value = status.external_model_name || "";
    if (el.extPreset) {
      el.extPreset.value = findPresetByUrl(status.external_base_url);
    }
    // Never pre-populate raw secrets into the DOM.
    el.extKey.value = "";
    updateApiKeyHint();

    const roots = Array.isArray(status.allowed_roots) ? status.allowed_roots : [];
    el.allowedRoots.value = roots.join("\n");
    el.btnAddRoot.classList.toggle("hidden", !hasNativeFolderPicker());

    syncSettingsModePanels();
    openModal(el.settingsModal);
  }

  async function handleSaveSettings(event) {
    event.preventDefault();
    const numCtx = Number.parseInt(el.ollamaNumCtx.value, 10);
    const temp = Number.parseFloat(el.ollamaTemp.value);

    const payload = {
      provider_mode: el.providerMode.value,
      ollama_base_url: el.ollamaUrl.value.trim(),
      ollama_model: el.ollamaModel.value.trim(),
      ollama_keep_alive: el.ollamaKeepAlive.value.trim(),
      ollama_num_ctx: Number.isFinite(numCtx) ? numCtx : 3072,
      ollama_temperature: Number.isFinite(temp) ? temp : 0.15,
      auto_wake_for_agents: el.settingsAutoWake.checked,
      external_provider_label: el.extLabel.value.trim(),
      external_base_url: el.extUrl.value.trim(),
      external_model_name: el.extModel.value.trim(),
      allowed_roots: parseRootsTextarea(el.allowedRoots.value),
    };

    const newKey = el.extKey.value.trim();
    if (state.clearKeyPending) {
      payload.clear_api_key = true;
    } else if (newKey) {
      payload.external_api_key = newKey;
    }

    el.btnSaveSettings.disabled = true;
    try {
      const updated = await apiRequest("/api/llm/settings", {
        method: "PATCH",
        body: payload,
      });
      state.llmStatus = updated;
      state.clearKeyPending = false;
      el.extKey.value = "";
      renderStatus();
      closeModal(el.settingsModal);
      showToast("LLM settings saved", "success");
    } catch (err) {
      showToast(`Failed to save settings: ${err.message}`, "error");
    } finally {
      el.btnSaveSettings.disabled = false;
    }
  }

  function handleClearChat() {
    openConfirmModal(
      "Clear unpinned chat messages? Pinned messages stay safe.",
      async () => {
        const result = await apiRequest("/api/chat/messages?include_pinned=false", {
          method: "DELETE",
        });
        state.messages = state.messages.filter((msg) => Boolean(msg.is_pinned));
        state.pinnedCount = Number(result?.pinned_count ?? state.messages.length);
        state.maxPinned = Number(result?.max_pinned ?? state.maxPinned);
        renderMessages();
        showToast("Cleared unpinned chat messages", "success");
      }
    );
  }

  function bindEvents() {
    el.btnToggle.addEventListener("click", handleToggleEnabled);
    el.btnWake.addEventListener("click", handleWake);
    el.autoWakeToggle.addEventListener("change", handleAutoWakeChange);
    el.btnSettings.addEventListener("click", openSettingsModal);
    el.btnToggleChat.addEventListener("click", toggleDrawer);
    el.btnCloseChat.addEventListener("click", () => setDrawerOpen(false));
    el.btnBannerSettings.addEventListener("click", openSettingsModal);

    el.pinnedOnly.addEventListener("change", () => {
      state.pinnedOnly = el.pinnedOnly.checked;
      renderMessages();
    });
    el.btnClear.addEventListener("click", handleClearChat);

    el.form.addEventListener("submit", handleSendMessage);
    el.btnSend.addEventListener("click", (event) => {
      if (state.sending) {
        event.preventDefault();
        handleStopGeneration();
      }
    });
    el.input.addEventListener("keydown", (event) => {
      if (event.key === "Enter" && !event.shiftKey) {
        event.preventDefault();
        el.form.requestSubmit();
      }
    });

    el.providerMode.addEventListener("change", syncSettingsModePanels);
    if (el.extPreset) {
      el.extPreset.addEventListener("change", () => {
        const preset = EXTERNAL_PROVIDER_PRESETS[el.extPreset.value];
        if (!preset) return;
        el.extLabel.value = preset.label;
        el.extUrl.value = preset.url;
        updateApiKeyHint();
      });
    }
    el.extUrl.addEventListener("input", () => {
      if (el.extPreset) {
        el.extPreset.value = findPresetByUrl(el.extUrl.value);
      }
      updateApiKeyHint();
    });
    if (el.btnOllamaFetchModels) {
      el.btnOllamaFetchModels.addEventListener("click", () => {
        void handleFetchModels("ollama");
      });
    }
    if (el.btnExtFetchModels) {
      el.btnExtFetchModels.addEventListener("click", () => {
        void handleFetchModels("external");
      });
    }
    el.btnClearApiKey.addEventListener("click", () => {
      state.clearKeyPending = true;
      el.extKey.value = "";
      updateApiKeyHint();
    });
    el.extKey.addEventListener("input", () => {
      if (el.extKey.value.trim()) {
        state.clearKeyPending = false;
        updateApiKeyHint();
      }
    });
    el.btnAddRoot.addEventListener("click", async () => {
      if (!hasNativeFolderPicker()) return;
      try {
        const folder = await window.pywebview.api.pick_folder();
        if (!folder) return;
        const roots = parseRootsTextarea(el.allowedRoots.value);
        if (!roots.includes(folder)) {
          roots.push(folder);
          el.allowedRoots.value = roots.join("\n");
        }
      } catch (err) {
        showToast(`Folder picker failed: ${err.message}`, "error");
      }
    });
    el.settingsForm.addEventListener("submit", handleSaveSettings);
  }

  async function init() {
    bindEvents();
    await refreshStatus({ silent: true });
    await seedApprovalStatuses();
    // Poll quietly without probe=true so Ollama is never spammed in the background.
    state.pollTimer = window.setInterval(() => refreshStatus({ silent: true }), LLM_STATUS_POLL_MS);
  }

  function destroy() {
    if (state.pollTimer !== null) {
      window.clearInterval(state.pollTimer);
      state.pollTimer = null;
    }
  }

  return {
    init,
    refreshStatus,
    loadMessages,
    handleApprovalEvent,
    handleChatMessageAdded,
    openDrawer: () => setDrawerOpen(true),
    closeDrawer: () => setDrawerOpen(false),
    toggleDrawer,
    openSettingsModal,
    destroy,
  };
}
