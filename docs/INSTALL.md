# Installing Desknit

This guide walks through installing **Desknit** on Windows and Ubuntu, verifying your download with SHA-256 checksums, and running from source. Desknit never installs boot autostart entries on any platform.

---

## Windows (`Desknit-Setup-Windows.exe`)

### 1. Download
- Installer: [Desknit-Setup-Windows.exe](https://github.com/ziad-afifi/Desknit/releases/latest/download/Desknit-Setup-Windows.exe)
- Checksums: [SHA256SUMS.txt](https://github.com/ziad-afifi/Desknit/releases/latest/download/SHA256SUMS.txt)

### 2. Verify SHA-256 Checksum (PowerShell)
Open PowerShell in the folder containing your download and run:

```powershell
Get-FileHash .\Desknit-Setup-Windows.exe -Algorithm SHA256
```

Compare the printed `Hash` value (case-insensitive) against the `Desknit-Setup-Windows.exe` line in `SHA256SUMS.txt`. They must match identically.

### 3. Run the Installer (Windows SmartScreen Guide)
Because Desknit is an open-source community project without a paid commercial code-signing certificate, Windows Defender SmartScreen may display *"Windows protected your PC"* on first launch. This is normal for unsigned open-source installers — verify the SHA-256 hash above first, then proceed in two clicks:

1. Click **More info** in the SmartScreen dialog.
2. Click **Run anyway**.

### 4. Runtime Notes
- Desknit uses **Edge WebView2**, which is pre-installed on Windows 10/11 — zero Electron bundle is downloaded.
- Desknit never adds itself to the Windows Startup folder or registry `Run` keys. Launch it manually from the Start menu or Desktop shortcut whenever you need it.

---

## Ubuntu (`desknit-ubuntu-amd64.deb`)

### 1. Download & Verify SHA-256
```bash
curl -LO https://github.com/ziad-afifi/Desknit/releases/latest/download/desknit-ubuntu-amd64.deb
curl -LO https://github.com/ziad-afifi/Desknit/releases/latest/download/SHA256SUMS.txt
sha256sum -c SHA256SUMS.txt --ignore-missing
```

Confirm the output ends with:

```text
desknit-ubuntu-amd64.deb: OK
```

### 2. Install the `.deb` Package
```bash
sudo apt install ./desknit-ubuntu-amd64.deb
```

Using `apt install ./desknit-ubuntu-amd64.deb` (instead of `dpkg -i`) automatically resolves and installs the native GTK/WebKitGTK runtime dependencies:
- `python3-gi`
- `gir1.2-gtk-3.0`
- `gir1.2-webkit2-4.1`

### 3. Launch Manually
Open **Desknit** from the Ubuntu Applications menu, or run it from a terminal:

```bash
desknit
```

For headless API/MCP operation without a desktop window:

```bash
desknit --headless
```

### 4. Optional: Docker Without `sudo` (Tier 1)
To let Desknit start and inspect Docker containers without elevation prompts:

```bash
sudo usermod -aG docker "$USER"
```

Log out and back in for the new group membership to take effect.

### 5. Optional: Tier-2 `desknit-root-helper`
For allowlisted read-only diagnostics (`read-sensors`, `docker-status`, `apt-check-updates`) and approval-gated `restart-docker` without full `sudo` access:

```bash
sudo install -o root -g root -m 0755 scripts/desknit-root-helper /usr/local/bin/desknit-root-helper
sudo visudo -f /etc/sudoers.d/desknit
```

Copy the rule from `scripts/desknit.sudoers.example` (replacing `<YOUR_USERNAME>` with your Ubuntu username), save, and validate:

```bash
sudo visudo -cf /etc/sudoers.d/desknit
```

Never grant `NOPASSWD: ALL` — only `/usr/local/bin/desknit-root-helper` is permitted.

### 6. Wayland / NVIDIA Troubleshooting
Desknit sets `WEBKIT_DISABLE_DMABUF_RENDERER=1` on Linux by default. If your GPU driver still produces a blank or flickering WebKitGTK window, launch with software compositing:

```bash
WEBKIT_DISABLE_COMPOSITING_MODE=1 desknit
```

If native WebKitGTK cannot initialize on a system, Desknit also supports an automatic `--app` Chromium/Chrome/Edge browser window fallback so you can keep working without blocking on desktop driver bugs.

---

## Run From Source (Contributors & Advanced Users)

### Ubuntu
```bash
sudo apt install python3-gi gir1.2-gtk-3.0 gir1.2-webkit2-4.1
uv venv --python /usr/bin/python3 --system-site-packages .venv
uv pip install --python .venv/bin/python -e ".[dev]"
.venv/bin/desknit
```

### Windows
```powershell
uv venv .venv
uv pip install --python .venv\Scripts\python.exe -e ".[dev]"
.venv\Scripts\desknit.exe
```

If you prefer standard `venv` without `uv`, use `python3 -m venv --system-site-packages .venv` (Ubuntu) or `python -m venv .venv` (Windows) followed by `pip install -e ".[dev]"`.

### Verify Your Source Checkout
```bash
.venv/bin/pytest -q
.venv/bin/ruff check .
```
