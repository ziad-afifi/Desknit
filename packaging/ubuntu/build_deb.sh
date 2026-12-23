#!/usr/bin/env bash
# Build the standalone Desknit Debian/Ubuntu amd64 package from a PyInstaller --onedir bundle.
# Security policy: this package MUST NOT install any autostart entry (no /etc/xdg/autostart).
set -euo pipefail

SCRIPT_DIR="$(cd "$(dirname "${BASH_SOURCE[0]}")" && pwd)"
REPO_ROOT="$(cd "${SCRIPT_DIR}/../.." && pwd)"

DIST_DIR="${REPO_ROOT}/dist/desknit"
VERSION=""
OUT_PATH="${REPO_ROOT}/dist/desknit-ubuntu-amd64.deb"

usage() {
    cat <<'EOF'
Usage: build_deb.sh [OPTIONS]

Build a standalone Ubuntu/Debian amd64 .deb package for Desknit from a
PyInstaller --onedir bundle. Does not enable autostart on boot.

Options:
  --dist-dir <dir>   Path to PyInstaller --onedir output (default: dist/desknit)
  --version <ver>    Debian package version (default: read from pyproject.toml)
  --out <path>       Output .deb file path (default: dist/desknit-ubuntu-amd64.deb)
  -h, --help         Show this help message and exit
EOF
}

read_pyproject_version() {
    local pyproject="${REPO_ROOT}/pyproject.toml"
    if [[ ! -f "${pyproject}" ]]; then
        echo "ERROR: pyproject.toml not found at ${pyproject}" >&2
        exit 1
    fi
    # Parse [project].version without requiring extra third-party CLI tools.
    sed -nE 's/^version[[:space:]]*=[[:space:]]*"([^"]+)".*/\1/p' "${pyproject}" | head -n 1
}

while [[ $# -gt 0 ]]; do
    case "$1" in
        --dist-dir)
            if [[ $# -lt 2 ]]; then
                echo "ERROR: --dist-dir requires a value" >&2
                exit 1
            fi
            DIST_DIR="$2"
            shift 2
            ;;
        --version)
            if [[ $# -lt 2 ]]; then
                echo "ERROR: --version requires a value" >&2
                exit 1
            fi
            VERSION="$2"
            shift 2
            ;;
        --out)
            if [[ $# -lt 2 ]]; then
                echo "ERROR: --out requires a value" >&2
                exit 1
            fi
            OUT_PATH="$2"
            shift 2
            ;;
        -h|--help)
            usage
            exit 0
            ;;
        *)
            echo "ERROR: Unknown option: $1" >&2
            usage >&2
            exit 1
            ;;
    esac
done

if [[ -z "${VERSION}" ]]; then
    VERSION="$(read_pyproject_version)"
fi

if [[ -z "${VERSION}" ]]; then
    echo "ERROR: Could not determine package version; pass --version <ver>" >&2
    exit 1
fi

if [[ ! -d "${DIST_DIR}" ]]; then
    echo "ERROR: PyInstaller bundle directory not found: ${DIST_DIR}" >&2
    exit 1
fi

if [[ ! -x "${DIST_DIR}/desknit" ]]; then
    echo "ERROR: Expected executable not found or not executable: ${DIST_DIR}/desknit" >&2
    exit 1
fi

if ! command -v dpkg-deb >/dev/null 2>&1; then
    echo "ERROR: dpkg-deb is required to build .deb packages" >&2
    exit 1
fi

STAGE_DIR="$(mktemp -d)"
# Always remove staging directory so failed builds leave no stray temp artifacts.
trap 'rm -rf "${STAGE_DIR}"' EXIT

mkdir -p \
    "${STAGE_DIR}/DEBIAN" \
    "${STAGE_DIR}/opt/desknit" \
    "${STAGE_DIR}/usr/local/bin" \
    "${STAGE_DIR}/usr/share/applications" \
    "${STAGE_DIR}/usr/share/icons/hicolor/scalable/apps"

# Copy the --onedir PyInstaller output preserving permissions and symlinks.
cp -a "${DIST_DIR}/." "${STAGE_DIR}/opt/desknit/"

# Expose CLI entrypoint on standard PATH.
ln -s "/opt/desknit/desknit" "${STAGE_DIR}/usr/local/bin/desknit"

# Install scalable app icon for desktop launchers.
install -m 0644 \
    "${REPO_ROOT}/packaging/desknit.svg" \
    "${STAGE_DIR}/usr/share/icons/hicolor/scalable/apps/desknit.svg"

# Render application menu entry only; keep X-GNOME-Autostart-enabled=false and never touch autostart dirs.
sed \
    -e 's|__DESKNIT_EXEC__|/usr/local/bin/desknit|g' \
    -e 's|__DESKNIT_DIR__|/opt/desknit|g' \
    -e 's|__DESKNIT_ICON__|desknit|g' \
    "${REPO_ROOT}/packaging/desknit.desktop" \
    > "${STAGE_DIR}/usr/share/applications/desknit.desktop"
chmod 0644 "${STAGE_DIR}/usr/share/applications/desknit.desktop"

cat > "${STAGE_DIR}/DEBIAN/control" <<EOF
Package: desknit
Version: ${VERSION}
Section: devel
Priority: optional
Architecture: amd64
Maintainer: Desknit Contributors <https://github.com/ziad-afifi/Desknit>
Depends: python3-gi, python3-gi-cairo, libgirepository-1.0-1, gir1.2-gtk-3.0, gir1.2-webkit2-4.1 | gir1.2-webkit2-4.0
Description: Lightweight local control center, ops worker, and agent channel
EOF

mkdir -p "$(dirname "${OUT_PATH}")"
# --root-owner-group avoids leaking the builder's local UID/GID into the archive.
dpkg-deb --build --root-owner-group "${STAGE_DIR}" "${OUT_PATH}"
echo "Built Debian package: ${OUT_PATH}"
