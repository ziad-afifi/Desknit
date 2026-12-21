/**
 * Import / Export actions.yaml modal controller.
 * Uses safe DOM builders (createElement/textContent/replaceChildren) exclusively
 * and operates 100% offline with Blob downloads and PyWebView-safe clipboard copies.
 */

import { copyText } from "/js/clipboard.js";

const VALID_TABS = new Set(["export", "import"]);
const DEFAULT_EXPORT_FILENAME = "actions.yaml";

export function createYamlModalController({
  apiRequest,
  showToast,
  openModal,
  closeModal,
  openConfirmModal,
  onBoardChanged,
}) {
  const state = {
    activeTab: "export",
    exportYamlText: "",
    exportFilename: DEFAULT_EXPORT_FILENAME,
    isExportLoading: false,
    isPreviewLoading: false,
    isImporting: false,
  };

  const el = {};

  function cacheElements() {
    el.btnOpen = document.getElementById("btn-yaml-io");
    el.modal = document.getElementById("yaml-modal");

    el.tabExport = document.getElementById("yaml-tab-export");
    el.tabImport = document.getElementById("yaml-tab-import");
    el.panelExport = document.getElementById("yaml-panel-export");
    el.panelImport = document.getElementById("yaml-panel-import");

    el.btnRefresh = document.getElementById("btn-yaml-refresh");
    el.btnCopy = document.getElementById("btn-yaml-copy");
    el.btnDownload = document.getElementById("btn-yaml-download");
    el.exportPreview = document.getElementById("yaml-export-preview");

    el.fileInput = document.getElementById("yaml-file-input");
    el.btnLoadFile = document.getElementById("btn-yaml-load-file");
    el.importInput = document.getElementById("yaml-import-input");
    el.importMode = document.getElementById("yaml-import-mode");
    el.btnPreview = document.getElementById("btn-yaml-preview");
    el.btnImport = document.getElementById("btn-yaml-import");
    el.previewBox = document.getElementById("yaml-preview-box");
    el.errorBox = document.getElementById("yaml-error-box");
  }

  function showInlineError(message) {
    if (!el.errorBox) return;
    if (!message) {
      el.errorBox.textContent = "";
      el.errorBox.classList.add("hidden");
      return;
    }
    el.errorBox.textContent = message;
    el.errorBox.classList.remove("hidden");
  }

  function clearPreview() {
    if (!el.previewBox) return;
    el.previewBox.replaceChildren();
    el.previewBox.classList.add("hidden");
  }

  function setActiveTab(tab) {
    const nextTab = VALID_TABS.has(tab) ? tab : "export";
    state.activeTab = nextTab;

    const isExport = nextTab === "export";
    if (el.tabExport) {
      el.tabExport.classList.toggle("is-active", isExport);
      el.tabExport.setAttribute("aria-selected", String(isExport));
    }
    if (el.tabImport) {
      el.tabImport.classList.toggle("is-active", !isExport);
      el.tabImport.setAttribute("aria-selected", String(!isExport));
    }
    if (el.panelExport) el.panelExport.classList.toggle("hidden", !isExport);
    if (el.panelImport) el.panelImport.classList.toggle("hidden", isExport);
  }

  function setExportButtonsDisabled(disabled) {
    if (el.btnRefresh) el.btnRefresh.disabled = disabled;
    if (el.btnCopy) el.btnCopy.disabled = disabled || !state.exportYamlText;
    if (el.btnDownload) el.btnDownload.disabled = disabled || !state.exportYamlText;
  }

  async function refreshExport() {
    if (state.isExportLoading || !el.exportPreview) return;
    state.isExportLoading = true;
    setExportButtonsDisabled(true);
    el.exportPreview.textContent = "Generating actions.yaml…";

    try {
      const data = await apiRequest("/api/actions/export.yaml?format=json");
      state.exportYamlText = typeof data?.yaml === "string" ? data.yaml : "";
      state.exportFilename =
        typeof data?.filename === "string" && data.filename.trim()
          ? data.filename.trim()
          : DEFAULT_EXPORT_FILENAME;
      el.exportPreview.textContent = state.exportYamlText || "# No sections or actions configured yet.\n";
    } catch (err) {
      state.exportYamlText = "";
      el.exportPreview.textContent = `Failed to export YAML: ${err.message}`;
      showToast(`Failed to export YAML: ${err.message}`, "error");
    } finally {
      state.isExportLoading = false;
      setExportButtonsDisabled(false);
    }
  }

  async function handleCopyExport() {
    if (!state.exportYamlText) return;
    const ok = await copyText(state.exportYamlText);
    if (ok) {
      showToast("YAML copied to clipboard", "success");
    } else {
      showToast("Copy failed — select and copy from the preview box.", "error");
    }
  }

  function handleDownloadExport() {
    if (!state.exportYamlText) return;
    // Generate a client-side Blob download so saving works offline in both PyWebView and browsers.
    const blob = new Blob([state.exportYamlText], { type: "application/x-yaml;charset=utf-8" });
    const objectUrl = URL.createObjectURL(blob);
    const link = document.createElement("a");
    link.href = objectUrl;
    link.download = state.exportFilename || DEFAULT_EXPORT_FILENAME;
    document.body.appendChild(link);
    link.click();
    link.remove();
    // Defer revoking so the browser/WebKitGTK finishes reading the blob stream.
    window.setTimeout(() => URL.revokeObjectURL(objectUrl), 1000);
    showToast(`Downloaded ${link.download}`, "success");
  }

  function readYamlFile(file) {
    if (!file) return;
    const reader = new FileReader();
    reader.onload = () => {
      if (el.importInput) {
        el.importInput.value = typeof reader.result === "string" ? reader.result : "";
      }
      showInlineError("");
      clearPreview();
      showToast(`Loaded "${file.name}"`, "info");
    };
    reader.onerror = () => {
      showInlineError(`Could not read file "${file.name}".`);
    };
    reader.readAsText(file);
  }

  function renderPreview(previewData) {
    if (!el.previewBox) return;
    const fragment = document.createDocumentFragment();

    const sectionCount = Number(previewData?.section_count ?? 0);
    const actionCount = Number(previewData?.action_count ?? 0);
    const chainCount = Number(previewData?.chain_count ?? 0);

    const statsRow = document.createElement("div");
    statsRow.className = "yaml-preview-stats";

    const addStatPill = (label, extraClass = "") => {
      const pill = document.createElement("span");
      pill.className = extraClass ? `yaml-stat-pill ${extraClass}` : "yaml-stat-pill";
      pill.textContent = label;
      statsRow.appendChild(pill);
    };

    addStatPill(`${sectionCount} section${sectionCount === 1 ? "" : "s"}`);
    addStatPill(`${actionCount} action${actionCount === 1 ? "" : "s"}`);
    addStatPill(
      `${chainCount} chain${chainCount === 1 ? "" : "s"}`,
      chainCount > 0 ? "is-chain" : ""
    );
    fragment.appendChild(statsRow);

    const warnings = Array.isArray(previewData?.warnings) ? previewData.warnings : [];
    if (warnings.length > 0) {
      const warnBox = document.createElement("div");
      warnBox.className = "net-callout net-callout-warn yaml-warnings-box";
      const warnTitle = document.createElement("strong");
      warnTitle.textContent = `Unresolved reference warning${warnings.length === 1 ? "" : "s"}:`;
      warnBox.appendChild(warnTitle);

      const warnList = document.createElement("ul");
      warnList.className = "yaml-warnings-list";
      for (const warning of warnings) {
        const li = document.createElement("li");
        li.textContent = String(warning);
        warnList.appendChild(li);
      }
      warnBox.appendChild(warnList);
      fragment.appendChild(warnBox);
    }

    const sections = Array.isArray(previewData?.sections) ? previewData.sections : [];
    if (sections.length > 0) {
      const listWrap = document.createElement("div");
      listWrap.className = "yaml-preview-sections";
      for (const section of sections) {
        const secEl = document.createElement("div");
        secEl.className = "yaml-preview-section";

        const secTitle = document.createElement("div");
        secTitle.className = "yaml-preview-section-title";
        const actions = Array.isArray(section?.actions) ? section.actions : [];
        secTitle.textContent = `${section?.name || "Untitled"} (${actions.length})`;
        secEl.appendChild(secTitle);

        if (actions.length > 0) {
          const actList = document.createElement("ul");
          actList.className = "yaml-preview-actions";
          for (const action of actions) {
            const li = document.createElement("li");
            const nameSpan = document.createElement("span");
            nameSpan.className = "yaml-preview-action-name";
            nameSpan.textContent = action?.name || "Unnamed action";
            li.appendChild(nameSpan);

            if (Array.isArray(action?.steps) && action.steps.length > 0) {
              const chainBadge = document.createElement("span");
              chainBadge.className = "badge badge-chain";
              chainBadge.textContent = `chain · ${action.steps.length} steps`;
              li.appendChild(chainBadge);
            } else if (action?.category) {
              const catBadge = document.createElement("span");
              catBadge.className = `badge badge-cat-${action.category}`;
              catBadge.textContent = action.category;
              li.appendChild(catBadge);
            }
            actList.appendChild(li);
          }
          secEl.appendChild(actList);
        }
        listWrap.appendChild(secEl);
      }
      fragment.appendChild(listWrap);
    }

    el.previewBox.replaceChildren(fragment);
    el.previewBox.classList.remove("hidden");
  }

  function getImportPayload() {
    const yamlText = el.importInput ? el.importInput.value : "";
    const mode = el.importMode && el.importMode.value === "replace" ? "replace" : "merge";
    return { yamlText, mode };
  }

  async function handlePreview() {
    if (state.isPreviewLoading) return;
    const { yamlText } = getImportPayload();
    if (!yamlText.trim()) {
      showInlineError("Paste actions.yaml content or load a .yaml file first.");
      clearPreview();
      return;
    }

    state.isPreviewLoading = true;
    showInlineError("");
    if (el.btnPreview) el.btnPreview.disabled = true;

    try {
      const result = await apiRequest("/api/actions/import-yaml/preview", {
        method: "POST",
        body: { yaml_text: yamlText },
      });
      renderPreview(result);
    } catch (err) {
      clearPreview();
      showInlineError(err.message);
    } finally {
      state.isPreviewLoading = false;
      if (el.btnPreview) el.btnPreview.disabled = false;
    }
  }

  async function executeImport(yamlText, mode) {
    if (state.isImporting) return;
    state.isImporting = true;
    showInlineError("");
    if (el.btnImport) el.btnImport.disabled = true;
    if (el.btnPreview) el.btnPreview.disabled = true;

    try {
      const result = await apiRequest("/api/actions/import-yaml", {
        method: "POST",
        body: { yaml_text: yamlText, mode },
      });
      const sectionsImported = Number(result?.sections_imported ?? 0);
      const actionsImported = Number(result?.actions_imported ?? 0);
      const summary = `Imported ${sectionsImported} section(s), ${actionsImported} action(s)`;
      showToast(summary, "success");

      clearPreview();
      if (el.importInput) el.importInput.value = "";
      if (el.fileInput) el.fileInput.value = "";

      if (typeof onBoardChanged === "function") {
        await onBoardChanged();
      }
      closeModal(el.modal);
    } catch (err) {
      showInlineError(err.message);
      showToast(`YAML import failed: ${err.message}`, "error");
    } finally {
      state.isImporting = false;
      if (el.btnImport) el.btnImport.disabled = false;
      if (el.btnPreview) el.btnPreview.disabled = false;
    }
  }

  function handleImportClick() {
    const { yamlText, mode } = getImportPayload();
    if (!yamlText.trim()) {
      showInlineError("Paste actions.yaml content or load a .yaml file first.");
      clearPreview();
      return;
    }

    if (mode === "replace") {
      openConfirmModal(
        "Replace all existing sections and actions with this YAML? Running actions will be stopped.",
        async () => {
          await executeImport(yamlText, mode);
        }
      );
      return;
    }

    executeImport(yamlText, mode);
  }

  async function openYamlModal(tab = "export") {
    setActiveTab(tab);
    showInlineError("");
    openModal(el.modal);
    if (state.activeTab === "export") {
      await refreshExport();
    } else if (el.importInput) {
      el.importInput.focus();
    }
  }

  function bindEvents() {
    if (el.btnOpen) {
      el.btnOpen.addEventListener("click", () => {
        openYamlModal("export");
      });
    }

    if (el.tabExport) {
      el.tabExport.addEventListener("click", async () => {
        setActiveTab("export");
        await refreshExport();
      });
    }

    if (el.tabImport) {
      el.tabImport.addEventListener("click", () => {
        setActiveTab("import");
        if (el.importInput) el.importInput.focus();
      });
    }

    if (el.btnRefresh) {
      el.btnRefresh.addEventListener("click", refreshExport);
    }
    if (el.btnCopy) {
      el.btnCopy.addEventListener("click", handleCopyExport);
    }
    if (el.btnDownload) {
      el.btnDownload.addEventListener("click", handleDownloadExport);
    }

    if (el.btnLoadFile && el.fileInput) {
      el.btnLoadFile.addEventListener("click", () => {
        el.fileInput.click();
      });
      el.fileInput.addEventListener("change", () => {
        const file = el.fileInput.files && el.fileInput.files[0];
        readYamlFile(file);
        // Reset value so re-selecting the same file still fires change.
        el.fileInput.value = "";
      });
    }

    if (el.importInput) {
      el.importInput.addEventListener("input", () => {
        if (el.errorBox && !el.errorBox.classList.contains("hidden")) {
          showInlineError("");
        }
      });
    }

    if (el.btnPreview) {
      el.btnPreview.addEventListener("click", handlePreview);
    }
    if (el.btnImport) {
      el.btnImport.addEventListener("click", handleImportClick);
    }
  }

  async function init() {
    cacheElements();
    if (!el.modal) return;
    bindEvents();
  }

  return {
    init,
    openYamlModal,
  };
}
