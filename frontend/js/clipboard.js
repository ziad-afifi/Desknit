/**
 * Offline-safe clipboard helper for PyWebView and standard browsers.
 * WebKitGTK/PyWebView may lack async clipboard permissions, so execCommand('copy')
 * via a temporary selectable textarea is kept as a fallback.
 */

export async function copyText(text) {
  const value = String(text ?? "");

  if (typeof navigator !== "undefined" && navigator.clipboard && typeof navigator.clipboard.writeText === "function") {
    try {
      await navigator.clipboard.writeText(value);
      return true;
    } catch {
      // Fall through to execCommand fallback below.
    }
  }

  if (typeof document === "undefined" || !document.body) {
    return false;
  }

  const textarea = document.createElement("textarea");
  textarea.value = value;
  textarea.setAttribute("readonly", "");
  textarea.style.position = "fixed";
  textarea.style.left = "-9999px";
  textarea.style.top = "0";
  textarea.style.opacity = "0";
  // Override PyWebView's global user-select: none so selection succeeds for copy.
  textarea.style.webkitUserSelect = "text";
  textarea.style.userSelect = "text";

  document.body.appendChild(textarea);
  try {
    textarea.focus({ preventScroll: true });
    textarea.select();
    textarea.setSelectionRange(0, value.length);
    return Boolean(document.execCommand("copy"));
  } catch {
    return false;
  } finally {
    textarea.remove();
  }
}
