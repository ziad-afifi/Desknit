/* Desknit landing page client script (zero dependencies, zero unsafe DOM injection). */
(function () {
  "use strict";

  var THEME_KEY = "desknit_site_theme";

  var PREVIEW_MODES = {
    lite: {
      src: "./assets/preview-lite.png",
      fallback: "./assets/preview-lite.svg",
      alt: "Desknit Lite UI showing grouped action sections, live Backend: FastAPI logs, and inline system telemetry",
      caption: "Lite UI (Default): ~70 MB backend (~150 MB total native window, no Electron) with zero extra theme assets."
    },
    enhanced: {
      src: null,
      fallback: null,
      alt: "",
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

  function createEnhancedMotionController(stageEl, canvasEl) {
    var ctx = canvasEl && typeof canvasEl.getContext === "function"
      ? canvasEl.getContext("2d")
      : null;

    var SPACING = 8.5;
    var ROW_HEIGHT = SPACING * 0.866;
    var MIN_RADIUS = 0.55;
    var MAX_RADIUS = 2.55;
    var VISIBILITY_THRESHOLD = 0.025;
    var CYCLE_MS = 7000;
    var DISPERSION_DELTA = 0.026;
    var STATIC_FRAME_TIME_MS = 2200;
    var TAU = Math.PI * 2;

    var active = false;
    var isVisible = true;
    var rafId = null;
    var startTime = null;
    var width = 0;
    var height = 0;
    var dpr = 1;
    var resizeTimer = null;

    var reducedMotionQuery = window.matchMedia
      ? window.matchMedia("(prefers-reduced-motion: reduce)")
      : null;

    function prefersReducedMotion() {
      return Boolean(reducedMotionQuery && reducedMotionQuery.matches);
    }

    function clamp01(value) {
      return value <= 0 ? 0 : value >= 1 ? 1 : value;
    }

    // Strictly 2π-periodic dual-harmonic diagonal wave for a seamless ~7s loop.
    function sampleWave(nx, ny, phase) {
      var diag = (nx + ny) * 0.5;
      var cross = (nx - ny) * 0.5;
      var curvature = Math.sin(cross * Math.PI * 1.45 - phase) * 0.14;
      var traveling = 0.5 + 0.5 * Math.sin((diag * 1.25 + curvature) * TAU + phase);
      var primary = Math.pow(traveling, 2.2);
      var harmonic = 0.5 + 0.5 * Math.sin((diag * 2.0 - cross * 0.85) * Math.PI + phase * 2.0);
      var breath = 0.8 + 0.2 * Math.sin(phase);
      var raw = (primary * 0.82 + harmonic * 0.18) * breath;
      return Math.pow(clamp01(raw), 1.55);
    }

    function resize() {
      if (!stageEl || !canvasEl || !ctx) {
        return;
      }
      var nextWidth = stageEl.clientWidth;
      var nextHeight = stageEl.clientHeight;
      if (nextWidth <= 0 || nextHeight <= 0) {
        return;
      }
      dpr = Math.min(window.devicePixelRatio || 1, 2);
      width = nextWidth;
      height = nextHeight;
      canvasEl.width = Math.round(width * dpr);
      canvasEl.height = Math.round(height * dpr);
      ctx.setTransform(dpr, 0, 0, dpr, 0, 0);
    }

    function drawFrame(elapsedMs) {
      if (!ctx || width <= 0 || height <= 0) {
        return;
      }

      ctx.fillStyle = "#0F1115";
      ctx.fillRect(0, 0, width, height);

      var phase = ((elapsedMs % CYCLE_MS) / CYCLE_MS) * TAU;
      var cols = Math.ceil(width / SPACING) + 2;
      var rows = Math.ceil(height / ROW_HEIGHT) + 2;
      var invW = 1 / Math.max(width, 1);
      var invH = 1 / Math.max(height, 1);

      for (var row = -1; row < rows; row += 1) {
        var y = row * ROW_HEIGHT;
        var ny = y * invH;
        var xOffset = (row & 1) ? SPACING * 0.5 : 0;

        for (var col = -1; col < cols; col += 1) {
          var x = col * SPACING + xOffset;
          var nx = x * invW;

          var g = sampleWave(nx, ny, phase);
          if (g < VISIBILITY_THRESHOLD) {
            continue;
          }

          var rVal = sampleWave(nx + DISPERSION_DELTA, ny + DISPERSION_DELTA * 0.65, phase);
          var bVal = sampleWave(nx - DISPERSION_DELTA, ny - DISPERSION_DELTA * 0.65, phase);

          var edgeDiff = rVal - bVal;
          var radius = MIN_RADIUS + (MAX_RADIUS - MIN_RADIUS) * g;

          // Keep the bright core clean warm-silver/cool-white (#D6DCE8) with restrained prism tint on edges.
          var red = Math.round(Math.min(242, 34 + g * 180 + Math.max(0, edgeDiff) * 95));
          var green = Math.round(Math.min(244, 38 + g * 182 + (rVal + bVal) * 14));
          var blue = Math.round(Math.min(250, 46 + g * 186 + Math.max(0, -edgeDiff) * 105));
          var alpha = clamp01(0.14 + g * 0.84);

          ctx.fillStyle = "rgba(" + red + "," + green + "," + blue + "," + alpha.toFixed(3) + ")";
          ctx.beginPath();
          ctx.arc(x, y, radius, 0, TAU);
          ctx.fill();
        }
      }
    }

    function cancelLoop() {
      if (rafId !== null) {
        window.cancelAnimationFrame(rafId);
        rafId = null;
      }
      startTime = null;
    }

    function tick(now) {
      if (!active || !isVisible || prefersReducedMotion()) {
        cancelLoop();
        return;
      }
      if (startTime === null) {
        startTime = now;
      }
      drawFrame(now - startTime);
      rafId = window.requestAnimationFrame(tick);
    }

    function syncLoop() {
      if (!active || !ctx) {
        cancelLoop();
        return;
      }
      resize();
      if (prefersReducedMotion()) {
        cancelLoop();
        drawFrame(STATIC_FRAME_TIME_MS);
        return;
      }
      if (!isVisible) {
        cancelLoop();
        return;
      }
      if (rafId === null) {
        rafId = window.requestAnimationFrame(tick);
      }
    }

    if (typeof window.IntersectionObserver === "function" && stageEl) {
      var intersectionObserver = new window.IntersectionObserver(
        function (entries) {
          entries.forEach(function (entry) {
            isVisible = entry.isIntersecting;
          });
          syncLoop();
        },
        { threshold: 0.01 }
      );
      intersectionObserver.observe(stageEl);
    }

    if (typeof window.ResizeObserver === "function" && stageEl) {
      var resizeObserver = new window.ResizeObserver(function () {
        if (!active) {
          return;
        }
        resize();
        if (prefersReducedMotion()) {
          drawFrame(STATIC_FRAME_TIME_MS);
        }
      });
      resizeObserver.observe(stageEl);
    } else {
      window.addEventListener("resize", function () {
        if (!active) {
          return;
        }
        if (resizeTimer !== null) {
          window.clearTimeout(resizeTimer);
        }
        resizeTimer = window.setTimeout(function () {
          resize();
          if (prefersReducedMotion()) {
            drawFrame(STATIC_FRAME_TIME_MS);
          }
        }, 120);
      });
    }

    if (reducedMotionQuery && typeof reducedMotionQuery.addEventListener === "function") {
      reducedMotionQuery.addEventListener("change", function () {
        syncLoop();
      });
    }

    return {
      start: function () {
        active = true;
        syncLoop();
      },
      stop: function () {
        active = false;
        cancelLoop();
      }
    };
  }

  function initPreviewSwitcher() {
    var img = document.getElementById("preview-img");
    var enhancedStage = document.getElementById("preview-enhanced-stage");
    var enhancedCanvas = document.getElementById("enhanced-motion-canvas");
    var caption = document.getElementById("preview-caption");
    var buttons = Array.prototype.slice.call(
      document.querySelectorAll("[data-preview-mode]")
    );

    if (!img || buttons.length === 0) {
      return;
    }

    var motionController = enhancedStage && enhancedCanvas
      ? createEnhancedMotionController(enhancedStage, enhancedCanvas)
      : null;

    var activeMode = "lite";

    function loadPreview(mode) {
      activeMode = mode in PREVIEW_MODES ? mode : "lite";
      var spec = PREVIEW_MODES[activeMode];

      if (activeMode === "enhanced" && enhancedStage) {
        img.hidden = true;
        enhancedStage.hidden = false;
        if (motionController) {
          motionController.start();
        }
      } else {
        if (motionController) {
          motionController.stop();
        }
        if (enhancedStage) {
          enhancedStage.hidden = true;
        }
        img.hidden = false;
        if (spec.fallback) {
          img.setAttribute("data-fallback-src", spec.fallback);
        } else {
          img.removeAttribute("data-fallback-src");
        }
        img.setAttribute("alt", spec.alt);
        if (spec.src && img.getAttribute("src") !== spec.src) {
          img.setAttribute("src", spec.src);
        }
      }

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
