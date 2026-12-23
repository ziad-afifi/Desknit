/**
 * Decoupled First-Run Setup modal controller & dynamic UI Mode theme loader.
 * Injects /themes/enhanced/theme.css ONLY when ui_mode === "enhanced" so lite mode stays 0 KB overhead.
 * Zero unsafe HTML sinks, zero browser dialogs, zero external CDN requests.
 */

import { copyText } from "/js/clipboard.js";

const ENHANCED_THEME_LINK_ID = "desknit-enhanced-theme";
const ENHANCED_THEME_HREF = "/themes/enhanced/theme.css";
const OLLAMA_CREATE_CMD = "ollama create desknit-worker -f ollama/Modelfile.desknit-worker";

function applyUiMode(uiMode) {
  const mode = uiMode === "enhanced" ? "enhanced" : "lite";
  const existing = document.getElementById(ENHANCED_THEME_LINK_ID);

  if (mode === "enhanced") {
    if (!existing) {
      const link = document.createElement("link");
      link.id = ENHANCED_THEME_LINK_ID;
      link.rel = "stylesheet";
      link.href = ENHANCED_THEME_HREF;
      document.head.appendChild(link);
    }
  } else if (existing) {
    existing.remove();
  }

  document.documentElement.dataset.uiMode = mode;
}

export function createSetupController({
  apiRequest,
  showToast,
  openModal,
  closeModal,
  openSettingsForExternalApi,
  onLlmStatusChanged,
  onOnboardingComplete,
}) {
  let uiSettings = null;
  let openedOnFirstRun = false;

  const el = {
    modal: document.getElementById("setup-modal"),
    ollamaStatusPill: document.getElementById("setup-ollama-status"),
    ollamaModelWrap: document.getElementById("setup-ollama-model-wrap"),
    ollamaModelSelect: document.getElementById("setup-ollama-model-select"),
    ollamaCmdText: document.getElementById("setup-ollama-cmd"),
    btnCopyOllamaCmd: document.getElementById("btn-setup-copy-ollama-cmd"),
    btnUseOllama: document.getElementById("btn-setup-use-ollama"),
    extKeyPill: document.getElementById("setup-extkey-status"),
    btnConfigureExtKey: document.getElementById("btn-setup-configure-ext"),
    btnSkipLlm: document.getElementById("btn-setup-skip-llm"),
    uiModeSelect: document.getElementById("ui-mode-select"),
    btnOpenWizard: document.getElementById("btn-open-setup-wizard"),
  };

  function setStatusPill(pillEl, text, variant) {
    if (!pillEl) return;
    pillEl.textContent = text;
    pillEl.className = variant ? `setup-status-pill ${variant}` : "setup-status-pill";
  }

  function pickDefaultOllamaModel(models, currentModel) {
    const workerMatch = models.find((name) => {
      const lower = name.toLowerCase();
      return lower === "desknit-worker" || lower.startsWith("desknit-worker:");
    });
    if (workerMatch) return workerMatch;
    if (currentModel && models.includes(currentModel)) return currentModel;
    return models[0] || "";
  }

  function renderSetupStatus(status) {
    if (!status) return;
    const models = Array.isArray(status.ollama_models)
      ? status.ollama_models.filter((item) => typeof item === "string" && item.trim())
      : [];

    if (status.ollama_reachable && models.length > 0) {
      setStatusPill(el.ollamaStatusPill, `Ollama ready (${models.length} model(s))`, "is-ready");
      if (el.ollamaModelSelect && el.ollamaModelWrap) {
        const options = models.map((modelName) => {
          const opt = document.createElement("option");
          opt.value = modelName;
          opt.textContent = modelName;
          return opt;
        });
        el.ollamaModelSelect.replaceChildren(...options);
        el.ollamaModelSelect.value = pickDefaultOllamaModel(
          models,
          status.current_ollama_model || ""
        );
        el.ollamaModelWrap.classList.remove("hidden");
      }
    } else if (status.ollama_reachable && status.desknit_worker_ready) {
      setStatusPill(el.ollamaStatusPill, "Ollama & worker ready", "is-ready");
      el.ollamaModelWrap?.classList.add("hidden");
    } else if (status.ollama_reachable) {
      setStatusPill(el.ollamaStatusPill, "Ollama running (no models installed)", "is-warn");
      el.ollamaModelWrap?.classList.add("hidden");
    } else {
      setStatusPill(el.ollamaStatusPill, "Ollama not running", "");
      el.ollamaModelWrap?.classList.add("hidden");
    }

    if (status.has_external_api_key) {
      setStatusPill(el.extKeyPill, "API key saved", "is-ready");
    } else {
      setStatusPill(el.extKeyPill, "Local or cloud", "");
    }
  }

  async function refreshSetupStatus() {
    try {
      const status = await apiRequest("/api/setup/status");
      renderSetupStatus(status);
      return status;
    } catch (err) {
      if (err?.status === 403) {
        // First-run setup wizard is restricted to the local loopback desktop window.
        return null;
      }
      setStatusPill(el.ollamaStatusPill, "Status unavailable", "");
      return null;
    }
  }

  async function openSetupModal() {
    if (!el.modal) return;
    // Ensure Settings modal never stays open underneath the Setup Wizard.
    const llmModal = document.getElementById("llm-settings-modal");
    if (llmModal) closeModal(llmModal);
    const status = await refreshSetupStatus();
    if (status === null) return;
    openModal(el.modal);
  }

  async function handleUiModeChange() {
    if (!el.uiModeSelect) return;
    const nextMode = el.uiModeSelect.value === "enhanced" ? "enhanced" : "lite";
    try {
      const updated = await apiRequest("/api/ui/settings", {
        method: "PATCH",
        body: { ui_mode: nextMode },
      });
      const resolvedMode = updated?.ui_mode || nextMode;
      applyUiMode(resolvedMode);
      el.uiModeSelect.value = resolvedMode;
      showToast(`Interface mode set to ${resolvedMode}`, "success");
    } catch (err) {
      showToast(`Failed to update interface mode: ${err.message}`, "error");
    }
  }

  async function handleUseOllama() {
    if (el.btnUseOllama) el.btnUseOllama.disabled = true;
    try {
      const payload = { provider_mode: "ollama", llm_enabled: true };
      const isPickerVisible =
        el.ollamaModelWrap && !el.ollamaModelWrap.classList.contains("hidden");
      const selectedModel = el.ollamaModelSelect ? el.ollamaModelSelect.value.trim() : "";
      if (isPickerVisible && selectedModel) {
        payload.ollama_model = selectedModel;
      }
      await apiRequest("/api/llm/settings", {
        method: "PATCH",
        body: payload,
      });
      await apiRequest("/api/ui/settings", {
        method: "PATCH",
        body: { onboarding_completed: true },
      });
      if (uiSettings) uiSettings.onboarding_completed = true;
      if (el.modal) closeModal(el.modal);
      if (onLlmStatusChanged) await onLlmStatusChanged();
      showToast("Configured Local Ollama mode", "success");
      if (openedOnFirstRun) {
        openedOnFirstRun = false;
        onOnboardingComplete?.();
      }
    } catch (err) {
      showToast(`Setup failed: ${err.message}`, "error");
    } finally {
      if (el.btnUseOllama) el.btnUseOllama.disabled = false;
    }
  }

  async function handleConfigureExternal() {
    if (el.btnConfigureExtKey) el.btnConfigureExtKey.disabled = true;
    try {
      await apiRequest("/api/ui/settings", {
        method: "PATCH",
        body: { onboarding_completed: true },
      });
      if (uiSettings) uiSettings.onboarding_completed = true;
      openedOnFirstRun = false;
      if (el.modal) closeModal(el.modal);
      if (openSettingsForExternalApi) await openSettingsForExternalApi();
    } catch (err) {
      showToast(`Setup failed: ${err.message}`, "error");
    } finally {
      if (el.btnConfigureExtKey) el.btnConfigureExtKey.disabled = false;
    }
  }

  async function handleSkipLlm() {
    if (el.btnSkipLlm) el.btnSkipLlm.disabled = true;
    try {
      const res = await apiRequest("/api/setup/skip-llm", { method: "POST" });
      if (uiSettings) uiSettings.onboarding_completed = true;
      if (el.modal) closeModal(el.modal);
      if (onLlmStatusChanged) await onLlmStatusChanged(res?.llm_status);
      showToast("Cockpit-only mode enabled (LLM off)", "info");
      if (openedOnFirstRun) {
        openedOnFirstRun = false;
        onOnboardingComplete?.();
      }
    } catch (err) {
      showToast(`Setup failed: ${err.message}`, "error");
    } finally {
      if (el.btnSkipLlm) el.btnSkipLlm.disabled = false;
    }
  }

  function bindEvents() {
    if (el.ollamaCmdText) {
      el.ollamaCmdText.textContent = OLLAMA_CREATE_CMD;
    }
    if (el.btnCopyOllamaCmd) {
      el.btnCopyOllamaCmd.addEventListener("click", async () => {
        const ok = await copyText(OLLAMA_CREATE_CMD);
        showToast(ok ? "Ollama command copied" : "Copy failed", ok ? "success" : "error");
      });
    }
    if (el.btnUseOllama) {
      el.btnUseOllama.addEventListener("click", handleUseOllama);
    }
    if (el.btnConfigureExtKey) {
      el.btnConfigureExtKey.addEventListener("click", handleConfigureExternal);
    }
    if (el.btnSkipLlm) {
      el.btnSkipLlm.addEventListener("click", handleSkipLlm);
    }
    if (el.uiModeSelect) {
      el.uiModeSelect.addEventListener("change", handleUiModeChange);
    }
    if (el.btnOpenWizard) {
      el.btnOpenWizard.addEventListener("click", () => {
        void openSetupModal();
      });
    }
  }

  async function init() {
    bindEvents();
    try {
      const ui = await apiRequest("/api/ui/settings");
      uiSettings = ui || null;
      const mode = ui?.ui_mode === "enhanced" ? "enhanced" : "lite";
      applyUiMode(mode);
      if (el.uiModeSelect) {
        el.uiModeSelect.value = mode;
      }
      if (!ui?.onboarding_completed) {
        openedOnFirstRun = true;
        await openSetupModal();
      }
    } catch {
      // Keep default lite mode if UI settings cannot be fetched during startup.
      applyUiMode("lite");
    }
  }

  return {
    init,
    openSetupModal,
    applyUiMode,
    getUiSettings: () => uiSettings,
  };
}
