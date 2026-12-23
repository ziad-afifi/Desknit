/* Desknit landing page client script (zero dependencies, zero unsafe DOM injection). */
(function () {
  "use strict";

  var THEME_KEY = "desknit_site_theme";

  var PREVIEW_MODES = {
    lite: {
      src: "./assets/preview-lite.png",
      fallback: "./assets/preview-lite.svg",
      alt: "Desknit Lite UI showing grouped action sections, live logs, and approval gate",
      caption: "Lite UI (Default): ~70 MB backend (~150 MB total native window, no Electron) with zero extra theme assets."
    },
    enhanced: {
      src: "./assets/preview-enhanced.svg",
      fallback: null,
      alt: "Desknit Enhanced UI (Coming Soon) preview with refined hairline layout and coming-soon overlay",
      caption: "Enhanced UI (Coming Soon): Optional high-craft visual theme currently in design — Lite UI delivers the complete Cockpit today."
    }
  };

  function detectOS() {
    var params = new URLSearchParams(window.location.search);
    var override = (params.get("os") || "").trim().toLowerCase();

    if (override === "windows" || override === "win") {
      return "windows";
    }
    if (override === "linux" || override === "ubuntu") {
      return "linux";
    }
    if (override === "other" || override === "mac" || override === "mobile") {
      return "other";
    }

    var uaDataPlatform = "";
    if (navigator.userAgentData && typeof navigator.userAgentData.platform === "string") {
      uaDataPlatform = navigator.userAgentData.platform.toLowerCase();
    }
    var platform = String(navigator.platform || "").toLowerCase();
    var userAgent = String(navigator.userAgent || "").toLowerCase();

    var isAndroid = userAgent.indexOf("android") !== -1;
    var combined = uaDataPlatform + " " + platform + " " + userAgent;

    if (combined.indexOf("win") !== -1) {
      return "windows";
    }
    if (
      !isAndroid &&
      (combined.indexOf("linux") !== -1 ||
        combined.indexOf("ubuntu") !== -1 ||
        combined.indexOf("x11") !== -1)
    ) {
      return "linux";
    }
    return "other";
  }

  function applyDetectedOS(os) {
    var pill = document.getElementById("detected-os-pill");
    var ctaRow = document.getElementById("cta-row");
    var ctaWindows = document.getElementById("cta-windows");
    var ctaLinux = document.getElementById("cta-linux");

    if (!ctaRow || !ctaWindows || !ctaLinux) {
      return;
    }

    if (os === "windows") {
      if (pill) {
        pill.textContent = "Detected: Windows";
      }
      ctaWindows.classList.add("btn-primary");
      ctaWindows.classList.remove("btn-secondary");
      ctaLinux.classList.add("btn-secondary");
      ctaLinux.classList.remove("btn-primary");
      ctaRow.insertBefore(ctaWindows, ctaLinux);
    } else if (os === "linux") {
      if (pill) {
        pill.textContent = "Detected: Ubuntu / Linux";
      }
      ctaLinux.classList.add("btn-primary");
      ctaLinux.classList.remove("btn-secondary");
      ctaWindows.classList.add("btn-secondary");
      ctaWindows.classList.remove("btn-primary");
      ctaRow.insertBefore(ctaLinux, ctaWindows);
    } else {
      if (pill) {
        pill.textContent = "Choose your platform";
      }
      ctaWindows.classList.add("btn-primary");
      ctaWindows.classList.remove("btn-secondary");
      ctaLinux.classList.add("btn-primary");
      ctaLinux.classList.remove("btn-secondary");
      ctaRow.insertBefore(ctaWindows, ctaLinux);
    }
  }

  function initThemeToggle() {
    var btn = document.getElementById("theme-toggle");
    var label = document.getElementById("theme-toggle-label");
    var root = document.documentElement;

    function getStoredTheme() {
      try {
        var value = window.localStorage.getItem(THEME_KEY);
        return value === "light" || value === "dark" ? value : null;
      } catch (_err) {
        return null;
      }
    }

    function setTheme(theme, persist) {
      var resolved = theme === "light" ? "light" : "dark";
      root.setAttribute("data-theme", resolved);
      if (label) {
        label.textContent = resolved === "dark" ? "Light" : "Dark";
      }
      if (btn) {
        btn.setAttribute(
          "aria-label",
          resolved === "dark" ? "Switch to light mode" : "Switch to dark mode"
        );
        btn.setAttribute("aria-pressed", resolved === "light" ? "true" : "false");
      }
      if (persist) {
        try {
          window.localStorage.setItem(THEME_KEY, resolved);
        } catch (_err) {
          // Ignore storage quota or privacy-mode failures.
        }
      }
    }

    var initial = getStoredTheme() || "dark";
    setTheme(initial, false);

    if (btn) {
      btn.addEventListener("click", function () {
        var current = root.getAttribute("data-theme") === "light" ? "light" : "dark";
        setTheme(current === "dark" ? "light" : "dark", true);
      });
    }
  }

  function initPreviewSwitcher() {
    var img = document.getElementById("preview-img");
    var caption = document.getElementById("preview-caption");
    var buttons = Array.prototype.slice.call(
      document.querySelectorAll("[data-preview-mode]")
    );

    if (!img || buttons.length === 0) {
      return;
    }

    var activeMode = "lite";

    function loadPreview(mode) {
      var spec = PREVIEW_MODES[mode] || PREVIEW_MODES.lite;
      activeMode = mode in PREVIEW_MODES ? mode : "lite";

      if (spec.fallback) {
        img.setAttribute("data-fallback-src", spec.fallback);
      } else {
        img.removeAttribute("data-fallback-src");
      }
      img.setAttribute("alt", spec.alt);
      img.setAttribute("src", spec.src);

      if (caption) {
        caption.textContent = spec.caption;
      }

      buttons.forEach(function (button) {
        var isSelected = button.getAttribute("data-preview-mode") === activeMode;
        button.setAttribute("aria-selected", isSelected ? "true" : "false");
        button.setAttribute("aria-pressed", isSelected ? "true" : "false");
      });
    }

    img.addEventListener("error", function () {
      var fallback = img.getAttribute("data-fallback-src");
      if (fallback && img.getAttribute("src") !== fallback) {
        img.setAttribute("src", fallback);
      }
    });

    buttons.forEach(function (button) {
      button.addEventListener("click", function () {
        loadPreview(button.getAttribute("data-preview-mode") || "lite");
      });
    });

    // If the default PNG failed before JS attached the error listener, swap immediately.
    if (img.complete && img.naturalWidth === 0 && PREVIEW_MODES.lite.fallback) {
      img.setAttribute("src", PREVIEW_MODES.lite.fallback);
    } else {
      loadPreview("lite");
    }
  }

  function initQuickStartTabs(detectedOS) {
    var tabs = Array.prototype.slice.call(document.querySelectorAll("[data-tab-target]"));
    var panels = Array.prototype.slice.call(document.querySelectorAll("[data-tab-panel]"));

    if (tabs.length === 0 || panels.length === 0) {
      return;
    }

    function activateTab(tabId, shouldFocus) {
      tabs.forEach(function (tab) {
        var selected = tab.getAttribute("data-tab-target") === tabId;
        tab.setAttribute("aria-selected", selected ? "true" : "false");
        tab.setAttribute("tabindex", selected ? "0" : "-1");
        if (selected && shouldFocus) {
          tab.focus();
        }
      });

      panels.forEach(function (panel) {
        var matches = panel.getAttribute("data-tab-panel") === tabId;
        panel.hidden = !matches;
      });
    }

    tabs.forEach(function (tab, index) {
      tab.addEventListener("click", function () {
        activateTab(tab.getAttribute("data-tab-target"), false);
      });

      tab.addEventListener("keydown", function (event) {
        var nextIndex = index;
        if (event.key === "ArrowRight") {
          nextIndex = (index + 1) % tabs.length;
        } else if (event.key === "ArrowLeft") {
          nextIndex = (index - 1 + tabs.length) % tabs.length;
        } else if (event.key === "Home") {
          nextIndex = 0;
        } else if (event.key === "End") {
          nextIndex = tabs.length - 1;
        } else {
          return;
        }
        event.preventDefault();
        var nextTab = tabs[nextIndex];
        activateTab(nextTab.getAttribute("data-tab-target"), true);
      });
    });

    var defaultTab = detectedOS === "linux" ? "ubuntu" : "windows";
    activateTab(defaultTab, false);
  }

  function copyTextFallback(text) {
    var area = document.createElement("textarea");
    area.value = text;
    area.setAttribute("readonly", "readonly");
    area.style.position = "fixed";
    area.style.top = "-9999px";
    area.style.left = "-9999px";
    document.body.appendChild(area);
    area.select();
    var ok = false;
    try {
      ok = document.execCommand("copy");
    } catch (_err) {
      ok = false;
    }
    document.body.removeChild(area);
    return ok;
  }

  function initCopyButtons() {
    var buttons = Array.prototype.slice.call(document.querySelectorAll("[data-copy-target]"));

    buttons.forEach(function (button) {
      var originalLabel = button.textContent || "Copy";
      var timerId = null;

      function markCopied() {
        button.textContent = "Copied";
        button.setAttribute("data-copied", "true");
        if (timerId !== null) {
          window.clearTimeout(timerId);
        }
        timerId = window.setTimeout(function () {
          button.textContent = originalLabel;
          button.removeAttribute("data-copied");
        }, 1600);
      }

      button.addEventListener("click", function () {
        var targetId = button.getAttribute("data-copy-target");
        var codeEl = targetId ? document.getElementById(targetId) : null;
        if (!codeEl) {
          return;
        }
        var text = codeEl.textContent || "";

        if (navigator.clipboard && typeof navigator.clipboard.writeText === "function") {
          navigator.clipboard.writeText(text).then(
            function () {
              markCopied();
            },
            function () {
              if (copyTextFallback(text)) {
                markCopied();
              }
            }
          );
        } else if (copyTextFallback(text)) {
          markCopied();
        }
      });
    });
  }

  document.addEventListener("DOMContentLoaded", function () {
    var os = detectOS();
    initThemeToggle();
    applyDetectedOS(os);
    initPreviewSwitcher();
    initQuickStartTabs(os);
    initCopyButtons();
  });
})();
