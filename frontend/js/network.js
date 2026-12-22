/**
 * Agent Channel & Network modal controller (Tokens & MCP, LAN Access + Offline QR, Remote Tunnel).
 * Strictly builds dynamic DOM via createElement/textContent/replaceChildren
 * with zero unsafe HTML sinks and zero external network requests.
 */

import { copyText } from "/js/clipboard.js";

const DEFAULT_MCP_HTTP_URL = "http://127.0.0.1:7740/mcp";
const VALID_TABS = new Set(["tokens", "lan", "tunnel"]);

function formatTimestamp(isoString) {
  if (!isoString) return "—";
  const date = new Date(isoString);
  if (Number.isNaN(date.getTime())) return String(isoString);
  return date.toLocaleString(undefined, {
    month: "short",
    day: "2-digit",
    hour: "2-digit",
    minute: "2-digit",
  });
}

function buildMcpConfigJson(mcpHttpUrl) {
  return JSON.stringify(
    {
      mcpServers: {
        desknit: {
          url: mcpHttpUrl || DEFAULT_MCP_HTTP_URL,
          headers: {
            "X-Desknit-Token": "<LOCAL_OR_REMOTE_DESKNIT_TOKEN>",
          },
        },
      },
    },
    null,
    2
  );
}

function svgToDataUri(svgText) {
  // Encode inline SVG into a data URI so the QR renders safely via <img>.
  return `data:image/svg+xml;charset=utf-8,${encodeURIComponent(String(svgText || ""))}`;
}

export function createNetworkController({
  apiRequest,
  showToast,
  openModal,
  closeModal,
  openConfirmModal,
}) {
  const state = {
    activeTab: "tokens",
    desktopOnlyBlocked: false,
    tokens: {
      local_token_masked: "••••••••",
      remote_token_masked: "••••••••",
      mcp_http_url: DEFAULT_MCP_HTTP_URL,
    },
    lan: {
      enabled: false,
      lan_ip: null,
      lan_url: null,
      username: "desknit-admin",
      active_sessions: 0,
      error: null,
    },
    tunnel: {
      enabled: false,
      provider: "cloudflared",
      public_url: null,
      recent_output: "",
      remote_port: 7741,
      cloudflared_installed: false,
      cloudflared_path: null,
      has_named_token: false,
      named_token_masked: null,
      tailscale_installed: false,
      error: null,
    },
    tailscaleStatus: null,
    sessions: [],
    pairing: null,
    oneTimeLanPassword: null,
    oneTimeLocalToken: null,
    oneTimeRemoteToken: null,
  };

  const el = {
    btnOpen: document.getElementById("btn-network"),
    statusDot: document.getElementById("network-status-dot"),
    modal: document.getElementById("network-modal"),
    desktopOnlyNotice: document.getElementById("net-desktop-only-notice"),

    tabTokens: document.getElementById("net-tab-tokens"),
    tabLan: document.getElementById("net-tab-lan"),
    tabTunnel: document.getElementById("net-tab-tunnel"),
    panelTokens: document.getElementById("net-panel-tokens"),
    panelLan: document.getElementById("net-panel-lan"),
    panelTunnel: document.getElementById("net-panel-tunnel"),

    // Tokens & MCP
    tokenLocalVal: document.getElementById("token-local-val"),
    btnTokenLocalCopy: document.getElementById("btn-token-local-copy"),
    btnTokenLocalRegen: document.getElementById("btn-token-local-regen"),
    tokenLocalOnce: document.getElementById("token-local-once"),
    tokenLocalOnceVal: document.getElementById("token-local-once-val"),
    btnTokenLocalOnceCopy: document.getElementById("btn-token-local-once-copy"),
    btnTokenLocalOnceDismiss: document.getElementById("btn-token-local-once-dismiss"),

    tokenRemoteVal: document.getElementById("token-remote-val"),
    btnTokenRemoteCopy: document.getElementById("btn-token-remote-copy"),
    btnTokenRemoteRegen: document.getElementById("btn-token-remote-regen"),
    tokenRemoteOnce: document.getElementById("token-remote-once"),
    tokenRemoteOnceVal: document.getElementById("token-remote-once-val"),
    btnTokenRemoteOnceCopy: document.getElementById("btn-token-remote-once-copy"),
    btnTokenRemoteOnceDismiss: document.getElementById("btn-token-remote-once-dismiss"),

    mcpHttpUrl: document.getElementById("mcp-http-url"),
    mcpConfigSnippet: document.getElementById("mcp-config-snippet"),
    btnMcpCopyConfig: document.getElementById("btn-mcp-copy-config"),

    // LAN Access
    lanStatusPill: document.getElementById("lan-status-pill"),
    btnLanToggle: document.getElementById("btn-lan-toggle"),
    lanErrorBox: document.getElementById("lan-error-box"),
    lanActiveDetails: document.getElementById("lan-active-details"),
    lanUrlVal: document.getElementById("lan-url-val"),
    btnLanCopyUrl: document.getElementById("btn-lan-copy-url"),
    lanQrImg: document.getElementById("lan-qr-img"),
    lanQrEmpty: document.getElementById("lan-qr-empty"),
    btnLanRefreshQr: document.getElementById("btn-lan-refresh-qr"),
    btnLanCopyPair: document.getElementById("btn-lan-copy-pair"),
    lanUsernameVal: document.getElementById("lan-username-val"),
    btnLanRegenCreds: document.getElementById("btn-lan-regen-creds"),
    lanPasswordOnce: document.getElementById("lan-password-once"),
    lanPasswordOnceVal: document.getElementById("lan-password-once-val"),
    btnLanCopyPassword: document.getElementById("btn-lan-copy-password"),
    btnLanDismissPassword: document.getElementById("btn-lan-dismiss-password"),
    lanSessionsCount: document.getElementById("lan-sessions-count"),
    btnLanSessionsRefresh: document.getElementById("btn-lan-sessions-refresh"),
    btnLanRevokeAll: document.getElementById("btn-lan-revoke-all"),
    lanSessionsList: document.getElementById("lan-sessions-list"),

    // Remote Tunnel
    tunnelStatusPill: document.getElementById("tunnel-status-pill"),
    btnTunnelToggle: document.getElementById("btn-tunnel-toggle"),
    tunnelProviderSelect: document.getElementById("tunnel-provider-select"),
    cliCloudflaredStatus: document.getElementById("cli-cloudflared-status"),
    cliTailscaleStatus: document.getElementById("cli-tailscale-status"),
    tunnelPublicWrap: document.getElementById("tunnel-public-wrap"),
    tunnelPublicUrl: document.getElementById("tunnel-public-url"),
    btnTunnelCopyUrl: document.getElementById("btn-tunnel-copy-url"),
    tunnelOutputBox: document.getElementById("tunnel-output-box"),
    tunnelOutputPre: document.getElementById("tunnel-output-pre"),
    tunnelErrorBox: document.getElementById("tunnel-error-box"),
    tunnelInstallCfRow: document.getElementById("tunnel-install-cf-row"),
    btnTunnelInstallCf: document.getElementById("btn-tunnel-install-cf"),
    tunnelNamedTokenDetails: document.getElementById("tunnel-named-token-details"),
    tunnelNamedTokenStatus: document.getElementById("tunnel-named-token-status"),
    tunnelNamedTokenInput: document.getElementById("tunnel-named-token-input"),
    btnTunnelSaveToken: document.getElementById("btn-tunnel-save-token"),
    btnTunnelClearToken: document.getElementById("btn-tunnel-clear-token"),
    tunnelUseNamedToken: document.getElementById("tunnel-use-named-token"),
    tunnelTailscaleBox: document.getElementById("tunnel-tailscale-box"),
    tunnelTsState: document.getElementById("tunnel-ts-state"),
    btnTunnelTsConnect: document.getElementById("btn-tunnel-ts-connect"),
    tunnelTsLoginWrap: document.getElementById("tunnel-ts-login-wrap"),
    tunnelTsLoginUrl: document.getElementById("tunnel-ts-login-url"),
    btnTunnelTsCopyUrl: document.getElementById("btn-tunnel-ts-copy-url"),
    tunnelTsMessage: document.getElementById("tunnel-ts-message"),
  };

  function updateStatusDot() {
    if (!el.statusDot) return;
    const isAnyOn = Boolean(state.lan.enabled || state.tunnel.enabled);
    el.statusDot.className = isAnyOn ? "status-dot net-dot-ON" : "status-dot net-dot-OFF";
    if (el.btnOpen) {
      if (state.lan.enabled && state.tunnel.enabled) {
        el.btnOpen.title = "Agent Channel & Network (LAN & Remote Tunnel ON)";
      } else if (state.lan.enabled) {
        el.btnOpen.title = "Agent Channel & Network (LAN ON)";
      } else if (state.tunnel.enabled) {
        el.btnOpen.title = "Agent Channel & Network (Remote Tunnel ON)";
      } else {
        el.btnOpen.title = "Agent Channel & Network";
      }
    }
  }

  function setActiveTab(tab) {
    const nextTab = VALID_TABS.has(tab) ? tab : "tokens";
    state.activeTab = nextTab;

    const tabMap = [
      ["tokens", el.tabTokens, el.panelTokens],
      ["lan", el.tabLan, el.panelLan],
      ["tunnel", el.tabTunnel, el.panelTunnel],
    ];
    for (const [name, tabBtn, panelEl] of tabMap) {
      const active = name === nextTab;
      if (tabBtn) {
        tabBtn.classList.toggle("is-active", active);
        tabBtn.setAttribute("aria-selected", String(active));
      }
      if (panelEl) {
        panelEl.classList.toggle("hidden", !active || state.desktopOnlyBlocked);
      }
    }
  }

  function renderDesktopOnlyState() {
    if (el.desktopOnlyNotice) {
      el.desktopOnlyNotice.classList.toggle("hidden", !state.desktopOnlyBlocked);
    }
    const tabsDisabled = state.desktopOnlyBlocked;
    for (const btn of [el.tabTokens, el.tabLan, el.tabTunnel]) {
      if (btn) btn.disabled = tabsDisabled;
    }
    setActiveTab(state.activeTab);
  }

  function renderTokens() {
    if (el.tokenLocalVal) {
      el.tokenLocalVal.textContent = state.tokens.local_token_masked || "••••••••";
    }
    if (el.tokenRemoteVal) {
      el.tokenRemoteVal.textContent = state.tokens.remote_token_masked || "••••••••";
    }

    if (el.tokenLocalOnce && el.tokenLocalOnceVal) {
      const showLocal = Boolean(state.oneTimeLocalToken);
      el.tokenLocalOnce.classList.toggle("hidden", !showLocal);
      el.tokenLocalOnceVal.textContent = showLocal ? state.oneTimeLocalToken : "";
    }
    if (el.tokenRemoteOnce && el.tokenRemoteOnceVal) {
      const showRemote = Boolean(state.oneTimeRemoteToken);
      el.tokenRemoteOnce.classList.toggle("hidden", !showRemote);
      el.tokenRemoteOnceVal.textContent = showRemote ? state.oneTimeRemoteToken : "";
    }

    const mcpUrl = state.tokens.mcp_http_url || DEFAULT_MCP_HTTP_URL;
    if (el.mcpHttpUrl) el.mcpHttpUrl.textContent = mcpUrl;
    if (el.mcpConfigSnippet) el.mcpConfigSnippet.textContent = buildMcpConfigJson(mcpUrl);
  }

  function setInlineError(targetEl, message) {
    if (!targetEl) return;
    if (message) {
      targetEl.textContent = message;
      targetEl.classList.remove("hidden");
    } else {
      targetEl.textContent = "";
      targetEl.classList.add("hidden");
    }
  }

  function renderLanSessions() {
    if (el.lanSessionsCount) {
      const count = state.sessions.length;
      el.lanSessionsCount.textContent = `${count} active session${count === 1 ? "" : "s"}`;
    }
    if (el.btnLanRevokeAll) {
      el.btnLanRevokeAll.disabled = state.sessions.length === 0;
    }
    if (!el.lanSessionsList) return;

    if (state.sessions.length === 0) {
      const empty = document.createElement("div");
      empty.className = "empty-state";
      empty.textContent = "No active LAN sessions.";
      el.lanSessionsList.replaceChildren(empty);
      return;
    }

    const fragment = document.createDocumentFragment();
    for (const session of state.sessions) {
      const row = document.createElement("div");
      row.className = "net-session-row";

      const info = document.createElement("div");
      info.className = "net-session-info";

      const top = document.createElement("div");
      top.className = "net-session-top";

      const ip = document.createElement("code");
      ip.className = "mono net-session-ip";
      ip.textContent = String(session.client_ip || "unknown IP");
      top.appendChild(ip);

      const user = document.createElement("span");
      user.className = "net-session-user";
      user.textContent = String(session.username || "");
      top.appendChild(user);

      info.appendChild(top);

      if (session.user_agent) {
        const ua = document.createElement("div");
        ua.className = "net-session-ua";
        ua.textContent = String(session.user_agent);
        ua.title = String(session.user_agent);
        info.appendChild(ua);
      }

      const times = document.createElement("div");
      times.className = "net-session-times mono";
      times.textContent = `Created ${formatTimestamp(session.created_at)} · Last seen ${formatTimestamp(session.last_seen_at)}`;
      info.appendChild(times);

      const revokeBtn = document.createElement("button");
      revokeBtn.type = "button";
      revokeBtn.className = "btn btn-sm btn-danger";
      revokeBtn.textContent = "Revoke";
      revokeBtn.addEventListener("click", () => revokeSession(session.id));

      row.appendChild(info);
      row.appendChild(revokeBtn);
      fragment.appendChild(row);
    }

    el.lanSessionsList.replaceChildren(fragment);
  }

  function renderLan() {
    const enabled = Boolean(state.lan.enabled);
    if (el.lanStatusPill) {
      el.lanStatusPill.className = enabled
        ? "status-pill status-RUNNING"
        : "status-pill status-STOPPED";
      el.lanStatusPill.textContent = enabled ? "ON" : "OFF";
    }
    if (el.btnLanToggle) {
      el.btnLanToggle.className = enabled ? "btn btn-sm btn-off" : "btn btn-sm btn-run";
      el.btnLanToggle.textContent = enabled ? "Disable LAN Access" : "Enable LAN Access";
    }
    if (el.lanActiveDetails) {
      el.lanActiveDetails.classList.toggle("hidden", !enabled);
    }
    if (el.lanUrlVal) {
      el.lanUrlVal.textContent = state.lan.lan_url || "";
    }
    if (el.lanUsernameVal) {
      el.lanUsernameVal.textContent = state.lan.username || "desknit-admin";
    }

    const hasQr = Boolean(enabled && state.pairing?.qr_svg);
    if (el.lanQrImg) {
      if (hasQr) {
        el.lanQrImg.src = svgToDataUri(state.pairing.qr_svg);
        el.lanQrImg.classList.remove("hidden");
      } else {
        el.lanQrImg.removeAttribute("src");
        el.lanQrImg.classList.add("hidden");
      }
    }
    if (el.lanQrEmpty) {
      el.lanQrEmpty.classList.toggle("hidden", hasQr);
    }
    if (el.btnLanCopyPair) {
      el.btnLanCopyPair.disabled = !state.pairing?.pair_url;
    }

    if (el.lanPasswordOnce && el.lanPasswordOnceVal) {
      const showPassword = Boolean(state.oneTimeLanPassword);
      el.lanPasswordOnce.classList.toggle("hidden", !showPassword);
      el.lanPasswordOnceVal.textContent = showPassword ? state.oneTimeLanPassword : "";
    }

    setInlineError(el.lanErrorBox, state.lan.error);
    renderLanSessions();
    updateStatusDot();
  }

  function renderCliPill(pillEl, installed) {
    if (!pillEl) return;
    pillEl.textContent = installed ? "Installed" : "Not installed";
    pillEl.className = installed ? "net-cli-pill is-ok" : "net-cli-pill is-missing";
  }

  function renderTunnel() {
    const enabled = Boolean(state.tunnel.enabled);
    if (el.tunnelStatusPill) {
      el.tunnelStatusPill.className = enabled
        ? "status-pill status-RUNNING"
        : "status-pill status-STOPPED";
      el.tunnelStatusPill.textContent = enabled ? "ON" : "OFF";
    }
    if (el.btnTunnelToggle) {
      el.btnTunnelToggle.className = enabled ? "btn btn-sm btn-off" : "btn btn-sm btn-run";
      el.btnTunnelToggle.textContent = enabled ? "Stop Remote Tunnel" : "Start Remote Tunnel";
    }
    if (el.tunnelProviderSelect) {
      el.tunnelProviderSelect.value = state.tunnel.provider || "cloudflared";
      el.tunnelProviderSelect.disabled = enabled;
    }
    renderCliPill(el.cliCloudflaredStatus, Boolean(state.tunnel.cloudflared_installed));
    renderCliPill(el.cliTailscaleStatus, Boolean(state.tunnel.tailscale_installed));

    const provider = el.tunnelProviderSelect
      ? el.tunnelProviderSelect.value
      : state.tunnel.provider || "cloudflared";

    if (el.tunnelInstallCfRow) {
      el.tunnelInstallCfRow.classList.toggle("hidden", Boolean(state.tunnel.cloudflared_installed));
    }

    const hasToken = Boolean(state.tunnel.has_named_token);
    if (el.tunnelNamedTokenStatus) {
      el.tunnelNamedTokenStatus.textContent = hasToken
        ? `Saved token: ${state.tunnel.named_token_masked || "••••••••"}`
        : "No named token saved (Quick Tunnel default).";
    }
    if (el.btnTunnelClearToken) {
      el.btnTunnelClearToken.disabled = !hasToken;
    }
    if (el.tunnelUseNamedToken) {
      el.tunnelUseNamedToken.disabled = !hasToken || enabled;
      if (!hasToken) {
        el.tunnelUseNamedToken.checked = false;
      }
    }
    if (el.tunnelNamedTokenDetails) {
      el.tunnelNamedTokenDetails.classList.toggle("hidden", provider !== "cloudflared");
    }
    if (el.tunnelTailscaleBox) {
      el.tunnelTailscaleBox.classList.toggle("hidden", provider !== "tailscale");
    }
    renderTailscaleState();

    const hasUrl = Boolean(enabled && state.tunnel.public_url);
    if (el.tunnelPublicWrap) {
      el.tunnelPublicWrap.classList.toggle("hidden", !hasUrl);
    }
    if (el.tunnelPublicUrl) {
      el.tunnelPublicUrl.textContent = hasUrl ? state.tunnel.public_url : "";
    }

    // Show live CLI output while waiting for a public URL (e.g. Tailscale Funnel setup prompts).
    const showOutput = Boolean(enabled && !hasUrl && state.tunnel.recent_output);
    if (el.tunnelOutputBox) {
      el.tunnelOutputBox.classList.toggle("hidden", !showOutput);
    }
    if (el.tunnelOutputPre) {
      el.tunnelOutputPre.textContent = showOutput ? state.tunnel.recent_output : "";
    }

    setInlineError(el.tunnelErrorBox, state.tunnel.error);
    updateStatusDot();
  }

  function renderAll() {
    renderDesktopOnlyState();
    renderTokens();
    renderLan();
    renderTunnel();
  }

  async function fetchNetworkStatus({ silent = false } = {}) {
    try {
      const data = await apiRequest("/api/network/status");
      state.desktopOnlyBlocked = false;
      if (data?.lan) state.lan = { ...state.lan, ...data.lan };
      if (data?.tunnel) state.tunnel = { ...state.tunnel, ...data.tunnel };
      renderDesktopOnlyState();
      renderLan();
      renderTunnel();
      return true;
    } catch (err) {
      if (err?.status === 403) {
        // Opened from a LAN browser where loopback-only admin endpoints are blocked by design.
        state.desktopOnlyBlocked = true;
        renderDesktopOnlyState();
        return false;
      }
      if (!silent) {
        showToast(`Failed to load network status: ${err.message}`, "error");
      }
      return false;
    }
  }

  async function fetchTokens() {
    try {
      const data = await apiRequest("/api/tokens");
      if (data) {
        state.tokens = { ...state.tokens, ...data };
      }
      renderTokens();
    } catch (err) {
      if (err?.status === 403) {
        state.desktopOnlyBlocked = true;
        renderDesktopOnlyState();
        return;
      }
      showToast(`Failed to load tokens: ${err.message}`, "error");
    }
  }

  async function fetchLanSessions() {
    try {
      const data = await apiRequest("/api/network/lan/sessions");
      state.sessions = Array.isArray(data?.sessions) ? data.sessions : [];
      renderLanSessions();
    } catch (err) {
      if (err?.status !== 403) {
        showToast(`Failed to load LAN sessions: ${err.message}`, "error");
      }
    }
  }

  async function loadLanSessions() {
    if (el.btnLanSessionsRefresh) {
      el.btnLanSessionsRefresh.disabled = true;
      el.btnLanSessionsRefresh.textContent = "Refreshing…";
    }
    try {
      await fetchLanSessions();
    } finally {
      if (el.btnLanSessionsRefresh) {
        el.btnLanSessionsRefresh.disabled = false;
        el.btnLanSessionsRefresh.textContent = "Refresh";
      }
    }
  }

  function handleLanSessionsEvent(payload) {
    if (typeof payload?.active_sessions === "number") {
      const count = payload.active_sessions;
      state.lan.active_sessions = count;
      if (el.lanSessionsCount) {
        el.lanSessionsCount.textContent = `${count} active session${count === 1 ? "" : "s"}`;
      }
    }
    // Immediately refresh the session list when the modal is open on desktop.
    const isOpen = Boolean(el.modal && !el.modal.classList.contains("hidden"));
    if (isOpen && !state.desktopOnlyBlocked) {
      void fetchLanSessions();
    }
  }

  function handleTunnelEvent(payload) {
    if (!payload?.tunnel) return;
    state.tunnel = payload.tunnel;
    renderTunnel();
    updateStatusDot();
  }

  async function copyToken(scope) {
    try {
      const data = await apiRequest("/api/tokens/reveal", {
        method: "POST",
        body: { scope },
      });
      const copied = await copyText(data?.token || "");
      const label = scope === "local" ? "Local token" : "Remote token";
      if (copied) {
        showToast(`${label} copied`, "success");
      } else {
        showToast(`Could not copy ${label.toLowerCase()}`, "error");
      }
    } catch (err) {
      showToast(`Failed to copy token: ${err.message}`, "error");
    }
  }

  function confirmRegenerateToken(scope) {
    const label = scope === "local" ? "Local Agent Token" : "Remote Agent Token";
    openConfirmModal(
      `Regenerate ${label}? Existing agents using the old token will immediately lose access.`,
      async () => {
        const data = await apiRequest("/api/tokens/regenerate", {
          method: "POST",
          body: { scope },
        });
        state.tokens = {
          ...state.tokens,
          local_token_masked: data.local_token_masked ?? state.tokens.local_token_masked,
          remote_token_masked: data.remote_token_masked ?? state.tokens.remote_token_masked,
        };
        if (scope === "local") {
          state.oneTimeLocalToken = data.token || null;
        } else {
          state.oneTimeRemoteToken = data.token || null;
        }
        renderTokens();
        const copied = await copyText(data.token || "");
        showToast(
          copied ? `${label} regenerated and copied` : `${label} regenerated`,
          "success"
        );
      }
    );
  }

  async function toggleLan() {
    const nextEnabled = !state.lan.enabled;
    if (el.btnLanToggle) el.btnLanToggle.disabled = true;
    try {
      const data = await apiRequest("/api/network/lan/toggle", {
        method: "POST",
        body: { enabled: nextEnabled },
      });
      if (data?.lan) state.lan = { ...state.lan, ...data.lan, error: null };
      state.pairing = data?.pairing || null;
      if (data?.initial_password) {
        state.oneTimeLanPassword = data.initial_password;
      }
      renderLan();
      if (nextEnabled) {
        await fetchLanSessions();
        showToast("LAN access enabled", "success");
      } else {
        state.sessions = [];
        renderLanSessions();
        showToast("LAN access disabled", "info");
      }
    } catch (err) {
      state.lan.error = err.message;
      renderLan();
      showToast(`LAN toggle failed: ${err.message}`, "error");
    } finally {
      if (el.btnLanToggle) el.btnLanToggle.disabled = false;
    }
  }

  async function refreshPairingQr() {
    if (el.btnLanRefreshQr) el.btnLanRefreshQr.disabled = true;
    try {
      const data = await apiRequest("/api/network/lan/qr", { method: "POST" });
      state.pairing = data || null;
      renderLan();
      showToast("Generated new 5-minute pairing QR code", "success");
    } catch (err) {
      showToast(`Failed to generate QR: ${err.message}`, "error");
    } finally {
      if (el.btnLanRefreshQr) el.btnLanRefreshQr.disabled = false;
    }
  }

  function confirmRegenerateLanCredentials() {
    openConfirmModal(
      "Regenerate LAN credentials? All active LAN sessions and pairing links will be invalidated immediately.",
      async () => {
        const data = await apiRequest("/api/network/lan/credentials/regenerate", {
          method: "POST",
        });
        if (data?.lan) state.lan = { ...state.lan, ...data.lan };
        state.oneTimeLanPassword = data?.password || null;
        state.pairing = null;
        state.sessions = [];
        renderLan();
        const copied = await copyText(data?.password || "");
        showToast(
          copied ? "LAN credentials regenerated and copied" : "LAN credentials regenerated",
          "success"
        );
      }
    );
  }

  async function revokeSession(sessionId) {
    try {
      const data = await apiRequest(`/api/network/lan/sessions/${sessionId}/revoke`, {
        method: "POST",
      });
      state.sessions = Array.isArray(data?.sessions) ? data.sessions : [];
      state.lan.active_sessions = state.sessions.length;
      renderLanSessions();
      showToast("LAN session revoked", "success");
    } catch (err) {
      showToast(`Failed to revoke session: ${err.message}`, "error");
    }
  }

  async function revokeAllSessions() {
    if (el.btnLanRevokeAll) el.btnLanRevokeAll.disabled = true;
    try {
      const data = await apiRequest("/api/network/lan/sessions/revoke-all", {
        method: "POST",
      });
      state.sessions = Array.isArray(data?.sessions) ? data.sessions : [];
      state.lan.active_sessions = 0;
      renderLanSessions();
      showToast(`Revoked ${data?.revoked_count ?? 0} LAN session(s)`, "success");
    } catch (err) {
      showToast(`Failed to revoke sessions: ${err.message}`, "error");
    } finally {
      if (el.btnLanRevokeAll) el.btnLanRevokeAll.disabled = state.sessions.length === 0;
    }
  }

  function renderTailscaleState() {
    if (!el.tunnelTsState) return;
    const ts = state.tailscaleStatus;
    if (!ts) {
      el.tunnelTsState.textContent = state.tunnel.tailscale_installed ? "Unknown" : "Not installed";
      if (el.btnTunnelTsConnect) {
        el.btnTunnelTsConnect.disabled = !state.tunnel.tailscale_installed;
      }
      return;
    }
    if (!ts.installed) {
      el.tunnelTsState.textContent = "Not installed";
      if (el.btnTunnelTsConnect) el.btnTunnelTsConnect.disabled = true;
    } else if (ts.logged_in) {
      const dns = ts.dns_name ? ` (${ts.dns_name})` : "";
      el.tunnelTsState.textContent = `Logged in${dns}`;
      if (el.btnTunnelTsConnect) el.btnTunnelTsConnect.disabled = false;
    } else {
      el.tunnelTsState.textContent = "Not logged in";
      if (el.btnTunnelTsConnect) el.btnTunnelTsConnect.disabled = false;
    }
  }

  async function fetchTailscaleStatus() {
    try {
      const data = await apiRequest("/api/network/tunnel/tailscale-status");
      state.tailscaleStatus = data || null;
      renderTailscaleState();
    } catch {
      state.tailscaleStatus = null;
      renderTailscaleState();
    }
  }

  function confirmInstallCloudflared() {
    openConfirmModal(
      "Download the official cloudflared binary (~35 MB) from GitHub Releases into Desknit's local bin directory?",
      async () => {
        if (el.btnTunnelInstallCf) {
          el.btnTunnelInstallCf.disabled = true;
          el.btnTunnelInstallCf.textContent = "Downloading…";
        }
        try {
          const data = await apiRequest("/api/network/tunnel/install-cloudflared", {
            method: "POST",
          });
          if (data?.tunnel) state.tunnel = { ...state.tunnel, ...data.tunnel, error: null };
          renderTunnel();
          showToast("cloudflared installed successfully", "success");
        } finally {
          if (el.btnTunnelInstallCf) {
            el.btnTunnelInstallCf.disabled = false;
            el.btnTunnelInstallCf.textContent = "Download Official cloudflared (~35 MB)";
          }
        }
      }
    );
  }

  async function saveNamedTunnelToken() {
    const rawToken = el.tunnelNamedTokenInput ? el.tunnelNamedTokenInput.value.trim() : "";
    if (!rawToken) {
      showToast("Paste a Cloudflare tunnel token first", "error");
      return;
    }
    if (el.btnTunnelSaveToken) el.btnTunnelSaveToken.disabled = true;
    try {
      const data = await apiRequest("/api/network/tunnel/token", {
        method: "PUT",
        body: { token: rawToken },
      });
      if (el.tunnelNamedTokenInput) el.tunnelNamedTokenInput.value = "";
      if (data?.tunnel) state.tunnel = { ...state.tunnel, ...data.tunnel };
      renderTunnel();
      showToast("Named Cloudflare tunnel token saved", "success");
    } catch (err) {
      showToast(`Failed to save token: ${err.message}`, "error");
    } finally {
      if (el.btnTunnelSaveToken) el.btnTunnelSaveToken.disabled = false;
    }
  }

  async function clearNamedTunnelToken() {
    if (el.btnTunnelClearToken) el.btnTunnelClearToken.disabled = true;
    try {
      const data = await apiRequest("/api/network/tunnel/token", {
        method: "PUT",
        body: { clear: true },
      });
      if (data?.tunnel) state.tunnel = { ...state.tunnel, ...data.tunnel };
      renderTunnel();
      showToast("Named Cloudflare tunnel token cleared", "info");
    } catch (err) {
      showToast(`Failed to clear token: ${err.message}`, "error");
    } finally {
      if (el.btnTunnelClearToken) {
        el.btnTunnelClearToken.disabled = !state.tunnel.has_named_token;
      }
    }
  }

  async function connectTailscale() {
    if (el.btnTunnelTsConnect) {
      el.btnTunnelTsConnect.disabled = true;
      el.btnTunnelTsConnect.textContent = "Connecting…";
    }
    if (el.tunnelTsLoginWrap) el.tunnelTsLoginWrap.classList.add("hidden");
    if (el.tunnelTsMessage) {
      el.tunnelTsMessage.textContent = "";
      el.tunnelTsMessage.classList.add("hidden");
    }
    try {
      const res = await apiRequest("/api/network/tunnel/tailscale-up", {
        method: "POST",
      });
      if (res?.login_url && el.tunnelTsLoginWrap && el.tunnelTsLoginUrl) {
        el.tunnelTsLoginUrl.value = res.login_url;
        el.tunnelTsLoginWrap.classList.remove("hidden");
      }
      if (res?.message && el.tunnelTsMessage) {
        el.tunnelTsMessage.textContent = res.message;
        el.tunnelTsMessage.classList.remove("hidden");
      }
      await fetchTailscaleStatus();
    } catch (err) {
      showToast(`Tailscale connect failed: ${err.message}`, "error");
    } finally {
      if (el.btnTunnelTsConnect) {
        el.btnTunnelTsConnect.disabled = false;
        el.btnTunnelTsConnect.textContent = "Connect Tailscale (tailscale up)";
      }
    }
  }

  async function updateTunnelProvider() {
    if (!el.tunnelProviderSelect) return;
    const provider = el.tunnelProviderSelect.value;
    try {
      const data = await apiRequest("/api/network/tunnel/config", {
        method: "PUT",
        body: { provider },
      });
      if (data?.tunnel) state.tunnel = { ...state.tunnel, ...data.tunnel, error: null };
      renderTunnel();
      if (provider === "tailscale") {
        void fetchTailscaleStatus();
      }
      showToast(`Tunnel provider saved: ${provider}`, "success");
    } catch (err) {
      showToast(`Failed to save tunnel provider: ${err.message}`, "error");
      renderTunnel();
    }
  }

  async function toggleTunnel() {
    const nextEnabled = !state.tunnel.enabled;
    const provider = el.tunnelProviderSelect ? el.tunnelProviderSelect.value : state.tunnel.provider;
    const useNamedToken = Boolean(
      provider === "cloudflared" && el.tunnelUseNamedToken && el.tunnelUseNamedToken.checked
    );
    if (el.btnTunnelToggle) el.btnTunnelToggle.disabled = true;
    setInlineError(el.tunnelErrorBox, "");
    try {
      const data = await apiRequest("/api/network/tunnel/toggle", {
        method: "POST",
        body: { enabled: nextEnabled, provider, use_named_token: useNamedToken },
      });
      if (data?.tunnel) state.tunnel = { ...state.tunnel, ...data.tunnel };
      renderTunnel();
      showToast(
        nextEnabled ? "Remote tunnel started" : "Remote tunnel stopped",
        nextEnabled ? "success" : "info"
      );
    } catch (err) {
      state.tunnel.error = err.message;
      renderTunnel();
      showToast(`Remote tunnel error: ${err.message}`, "error");
    } finally {
      if (el.btnTunnelToggle) el.btnTunnelToggle.disabled = false;
    }
  }

  async function openNetworkModal(initialTab = "tokens") {
    if (!el.modal) return;
    setActiveTab(initialTab);
    openModal(el.modal);
    const allowed = await fetchNetworkStatus({ silent: true });
    if (!allowed) return;
    const tasks = [fetchTokens(), fetchLanSessions()];
    if (state.tunnel.provider === "tailscale") {
      tasks.push(fetchTailscaleStatus());
    }
    await Promise.all(tasks);
  }

  function closeNetworkModal() {
    if (!el.modal) return;
    closeModal(el.modal);
  }

  function bindEvents() {
    if (el.btnOpen) {
      el.btnOpen.addEventListener("click", () => openNetworkModal(state.activeTab));
    }

    if (el.tabTokens) el.tabTokens.addEventListener("click", () => setActiveTab("tokens"));
    if (el.tabLan) el.tabLan.addEventListener("click", () => setActiveTab("lan"));
    if (el.tabTunnel) el.tabTunnel.addEventListener("click", () => setActiveTab("tunnel"));

    // Token actions
    if (el.btnTokenLocalCopy) {
      el.btnTokenLocalCopy.addEventListener("click", () => copyToken("local"));
    }
    if (el.btnTokenLocalRegen) {
      el.btnTokenLocalRegen.addEventListener("click", () => confirmRegenerateToken("local"));
    }
    if (el.btnTokenLocalOnceCopy) {
      el.btnTokenLocalOnceCopy.addEventListener("click", async () => {
        const ok = await copyText(state.oneTimeLocalToken || "");
        showToast(ok ? "Local token copied" : "Copy failed", ok ? "success" : "error");
      });
    }
    if (el.btnTokenLocalOnceDismiss) {
      el.btnTokenLocalOnceDismiss.addEventListener("click", () => {
        state.oneTimeLocalToken = null;
        renderTokens();
      });
    }

    if (el.btnTokenRemoteCopy) {
      el.btnTokenRemoteCopy.addEventListener("click", () => copyToken("remote"));
    }
    if (el.btnTokenRemoteRegen) {
      el.btnTokenRemoteRegen.addEventListener("click", () => confirmRegenerateToken("remote"));
    }
    if (el.btnTokenRemoteOnceCopy) {
      el.btnTokenRemoteOnceCopy.addEventListener("click", async () => {
        const ok = await copyText(state.oneTimeRemoteToken || "");
        showToast(ok ? "Remote token copied" : "Copy failed", ok ? "success" : "error");
      });
    }
    if (el.btnTokenRemoteOnceDismiss) {
      el.btnTokenRemoteOnceDismiss.addEventListener("click", () => {
        state.oneTimeRemoteToken = null;
        renderTokens();
      });
    }

    if (el.btnMcpCopyConfig) {
      el.btnMcpCopyConfig.addEventListener("click", async () => {
        const snippet = buildMcpConfigJson(state.tokens.mcp_http_url);
        const ok = await copyText(snippet);
        showToast(ok ? "MCP config copied" : "Copy failed", ok ? "success" : "error");
      });
    }

    // LAN actions
    if (el.btnLanToggle) el.btnLanToggle.addEventListener("click", toggleLan);
    if (el.btnLanRefreshQr) el.btnLanRefreshQr.addEventListener("click", refreshPairingQr);
    if (el.btnLanCopyUrl) {
      el.btnLanCopyUrl.addEventListener("click", async () => {
        const ok = await copyText(state.lan.lan_url || "");
        showToast(ok ? "LAN URL copied" : "Copy failed", ok ? "success" : "error");
      });
    }
    if (el.btnLanCopyPair) {
      el.btnLanCopyPair.addEventListener("click", async () => {
        const ok = await copyText(state.pairing?.pair_url || "");
        showToast(ok ? "Pair link copied" : "Copy failed", ok ? "success" : "error");
      });
    }
    if (el.btnLanRegenCreds) {
      el.btnLanRegenCreds.addEventListener("click", confirmRegenerateLanCredentials);
    }
    if (el.btnLanCopyPassword) {
      el.btnLanCopyPassword.addEventListener("click", async () => {
        const ok = await copyText(state.oneTimeLanPassword || "");
        showToast(ok ? "LAN password copied" : "Copy failed", ok ? "success" : "error");
      });
    }
    if (el.btnLanDismissPassword) {
      el.btnLanDismissPassword.addEventListener("click", () => {
        state.oneTimeLanPassword = null;
        renderLan();
      });
    }
    if (el.btnLanSessionsRefresh) {
      el.btnLanSessionsRefresh.addEventListener("click", loadLanSessions);
    }
    if (el.btnLanRevokeAll) {
      el.btnLanRevokeAll.addEventListener("click", revokeAllSessions);
    }

    // Tunnel actions
    if (el.tunnelProviderSelect) {
      el.tunnelProviderSelect.addEventListener("change", updateTunnelProvider);
    }
    if (el.btnTunnelToggle) {
      el.btnTunnelToggle.addEventListener("click", toggleTunnel);
    }
    if (el.btnTunnelCopyUrl) {
      el.btnTunnelCopyUrl.addEventListener("click", async () => {
        const ok = await copyText(state.tunnel.public_url || "");
        showToast(ok ? "Public tunnel URL copied" : "Copy failed", ok ? "success" : "error");
      });
    }
    if (el.btnTunnelInstallCf) {
      el.btnTunnelInstallCf.addEventListener("click", confirmInstallCloudflared);
    }
    if (el.btnTunnelSaveToken) {
      el.btnTunnelSaveToken.addEventListener("click", saveNamedTunnelToken);
    }
    if (el.btnTunnelClearToken) {
      el.btnTunnelClearToken.addEventListener("click", clearNamedTunnelToken);
    }
    if (el.btnTunnelTsConnect) {
      el.btnTunnelTsConnect.addEventListener("click", connectTailscale);
    }
    if (el.btnTunnelTsCopyUrl) {
      el.btnTunnelTsCopyUrl.addEventListener("click", async () => {
        const url = el.tunnelTsLoginUrl ? el.tunnelTsLoginUrl.value : "";
        const ok = await copyText(url);
        showToast(ok ? "Tailscale login URL copied" : "Copy failed", ok ? "success" : "error");
      });
    }
  }

  async function init() {
    bindEvents();
    renderAll();
    // Silent probe: updates top-bar dot without showing a toast when accessed from a LAN browser.
    await fetchNetworkStatus({ silent: true });
  }

  return {
    init,
    openNetworkModal,
    closeNetworkModal,
    handleLanSessionsEvent,
    handleTunnelEvent,
  };
}
