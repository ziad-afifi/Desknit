#!/usr/bin/env bash
set -euo pipefail

# Tether Ubuntu installer (manual-launch only; never configures autostart or runs sudo).

SCRIPT_DIR="$(cd "$(dirname "${BASH_SOURCE[0]}")" && pwd)"
REPO_ROOT="$(cd "${SCRIPT_DIR}/.." && pwd)"
VENV_DIR="${REPO_ROOT}/.venv"
DESKTOP_TEMPLATE="${REPO_ROOT}/packaging/tether.desktop"
DESKTOP_DEST_DIR="${HOME}/.local/share/applications"
DESKTOP_DEST="${DESKTOP_DEST_DIR}/tether.desktop"
ICON_PATH="${REPO_ROOT}/packaging/tether.svg"
TLDR_CACHE_DIR="${HOME}/.local/share/tether/tldr"
# Prefer system Python so conda/miniforge environments do not shadow system python3-gi/WebKit2.
if [[ -x "/usr/bin/python3" ]]; then
  SYS_PYTHON="/usr/bin/python3"
else
  SYS_PYTHON="$(command -v python3 || true)"
fi

CHECK_ONLY=0

usage() {
  cat <<'EOF'
Usage: ./scripts/install_ubuntu.sh [--check | --dry-run] [--help]

Set up Tether on Ubuntu for manual launching only.
This script never runs sudo and never enables boot autostart.

Options:
  --check, --dry-run  Inspect environment prerequisites without modifying files.
  --help              Show this help message and exit.
EOF
}

while [[ $# -gt 0 ]]; do
  case "$1" in
    --check|--dry-run)
      CHECK_ONLY=1
      shift
      ;;
    --help|-h)
      usage
      exit 0
      ;;
    *)
      echo "Error: Unknown option '$1'" >&2
      usage >&2
      exit 1
      ;;
  esac
done

python_version_ok() {
  [[ -n "${SYS_PYTHON}" && -x "${SYS_PYTHON}" ]] || return 1
  "${SYS_PYTHON}" -c "import sys; raise SystemExit(0 if sys.version_info >= (3, 11) else 1)"
}

webkit_gi_ok() {
  [[ -n "${SYS_PYTHON}" && -x "${SYS_PYTHON}" ]] || return 1
  "${SYS_PYTHON}" -c "import gi; gi.require_version('WebKit2', '4.1')" >/dev/null 2>&1
}

check_optional_integrations() {
  echo ""
  echo "Optional integrations:"

  if command -v docker >/dev/null 2>&1; then
    if id -nG | grep -qw docker; then
      echo "  [ok] Docker CLI found and user '${USER:-$(id -un)}' is in the docker group."
    else
      echo "  [info] Docker CLI found, but user is not in the 'docker' group."
      echo "         To manage Docker without sudo, run manually:"
      echo "           sudo usermod -aG docker \$USER"
      echo "         Then log out and back in."
    fi
  else
    echo "  [skip] Docker CLI not installed (optional)."
  fi

  if command -v ollama >/dev/null 2>&1; then
    if ollama list 2>/dev/null | awk '{print $1}' | grep -Eq '^tether-worker(:|$)'; then
      echo "  [ok] Ollama found and 'tether-worker' model is available."
    else
      echo "  [info] Ollama found, but 'tether-worker' model is not created yet."
      echo "         Create it manually with:"
      echo "           ollama create tether-worker -f ${REPO_ROOT}/ollama/Modelfile.tether-worker"
    fi
  else
    echo "  [skip] Ollama not installed (optional; Mode A local micro-LLM)."
  fi

  if command -v tldr >/dev/null 2>&1; then
    echo "  [ok] tldr CLI found."
  else
    echo "  [skip] tldr CLI not installed (optional; offline command lookup)."
  fi

  if [[ -d "${TLDR_CACHE_DIR}" ]]; then
    echo "  [ok] Offline tldr cache directory exists: ${TLDR_CACHE_DIR}"
  else
    echo "  [info] Offline tldr cache not found at ${TLDR_CACHE_DIR} (optional)."
  fi

  if [[ -x "${REPO_ROOT}/scripts/tether-root-helper" ]]; then
    echo "  [info] Optional Tier-2 root helper template available:"
    echo "         ${REPO_ROOT}/scripts/tether-root-helper"
    echo "         ${REPO_ROOT}/scripts/tether.sudoers.example"
  fi

  if command -v cloudflared >/dev/null 2>&1; then
    echo "  [ok] cloudflared found (default optional remote tunnel)."
  else
    echo "  [skip] cloudflared not installed (optional; default remote tunnel provider)."
  fi

  if command -v tailscale >/dev/null 2>&1; then
    echo "  [ok] tailscale found (optional remote tunnel provider)."
  else
    echo "  [skip] tailscale not installed (optional remote tunnel provider)."
  fi
}

print_launch_notes() {
  echo ""
  echo "Launch Tether manually:"
  echo "  ${VENV_DIR}/bin/tether"
  echo "  # or:"
  echo "  ${VENV_DIR}/bin/python -m backend.main"
  echo ""
  echo "Troubleshooting (Wayland / NVIDIA):"
  echo "  If the WebKitGTK window appears blank, run:"
  echo "    WEBKIT_DISABLE_COMPOSITING_MODE=1 ${VENV_DIR}/bin/tether"
}

run_checks() {
  local status=0
  echo "Tether Ubuntu environment check (${REPO_ROOT}):"

  if python_version_ok; then
    echo "  [ok] $("${SYS_PYTHON}" --version) (${SYS_PYTHON})"
  else
    echo "  [missing] Python 3.11+ is required."
    status=1
  fi

  if webkit_gi_ok; then
    echo "  [ok] python3-gi + WebKit2 4.1 GI typelib available."
  else
    echo "  [missing] python3-gi / WebKit2 4.1 GI typelib not found."
    echo "            Install manually with:"
    echo "              sudo apt install python3-gi gir1.2-gtk-3.0 gir1.2-webkit2-4.1"
    status=1
  fi

  if command -v uv >/dev/null 2>&1; then
    echo "  [ok] uv found: $(command -v uv)"
  else
    echo "  [info] uv not found (will fall back to /usr/bin/python3 -m venv)."
  fi

  if [[ -d "${VENV_DIR}" ]]; then
    echo "  [ok] Existing virtualenv found: ${VENV_DIR}"
  else
    echo "  [info] Virtualenv not created yet: ${VENV_DIR}"
  fi

  check_optional_integrations
  return "${status}"
}

if [[ "${CHECK_ONLY}" -eq 1 ]]; then
  # Dry-run always exits 0 after reporting status so callers can inspect prerequisites safely.
  run_checks || true
  echo ""
  echo "Check complete. No files were modified."
  print_launch_notes
  exit 0
fi

echo "Installing Tether from ${REPO_ROOT} (manual launch only)..."

if ! python_version_ok; then
  echo "Error: Python 3.11+ is required." >&2
  exit 1
fi

if ! webkit_gi_ok; then
  echo "Error: Missing system WebKitGTK GI bindings required by pywebview." >&2
  echo "Run this command manually, then re-run ./scripts/install_ubuntu.sh:" >&2
  echo "  sudo apt install python3-gi gir1.2-gtk-3.0 gir1.2-webkit2-4.1" >&2
  exit 1
fi

# --system-site-packages is required so the venv can import system python3-gi / WebKit2.
if command -v uv >/dev/null 2>&1; then
  echo "Creating/updating virtualenv with uv (--system-site-packages)..."
  if [[ ! -x "${VENV_DIR}/bin/python" ]]; then
    uv venv --python "${SYS_PYTHON}" --system-site-packages "${VENV_DIR}"
  fi
  uv pip install --python "${VENV_DIR}/bin/python" -e "${REPO_ROOT}"
else
  echo "Creating/updating virtualenv with ${SYS_PYTHON} -m venv (--system-site-packages)..."
  if [[ ! -x "${VENV_DIR}/bin/python" ]]; then
    "${SYS_PYTHON}" -m venv --system-site-packages "${VENV_DIR}"
  fi
  "${VENV_DIR}/bin/python" -m pip install -e "${REPO_ROOT}"
fi

# Install manual-launch desktop entry only into the user's application menu.
mkdir -p "${DESKTOP_DEST_DIR}"
TETHER_EXEC_CMD="${VENV_DIR}/bin/tether"
"${SYS_PYTHON}" - "${DESKTOP_TEMPLATE}" "${DESKTOP_DEST}" "${TETHER_EXEC_CMD}" "${REPO_ROOT}" "${ICON_PATH}" <<'PY'
import sys
from pathlib import Path

template_path, dest_path, exec_cmd, repo_dir, icon_path = sys.argv[1:6]
content = Path(template_path).read_text(encoding="utf-8")
# Quote Exec path if it contains spaces, per FreeDesktop Desktop Entry spec.
exec_value = f'"{exec_cmd}"' if " " in exec_cmd else exec_cmd
rendered = (
    content.replace("__TETHER_EXEC__", exec_value)
    .replace("__TETHER_DIR__", repo_dir)
    .replace("__TETHER_ICON__", icon_path)
)
Path(dest_path).write_text(rendered, encoding="utf-8")
PY
chmod 644 "${DESKTOP_DEST}"
echo "Installed manual desktop launcher: ${DESKTOP_DEST}"

check_optional_integrations
print_launch_notes
