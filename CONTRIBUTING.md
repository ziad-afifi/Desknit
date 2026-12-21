# Contributing to Desknit

Thanks for contributing to Desknit! Please keep changes small, safe, and aligned with our low-RAM, local-first architecture.

## Development Setup

### Ubuntu
```bash
sudo apt install python3-gi gir1.2-gtk-3.0 gir1.2-webkit2-4.1
uv venv --python /usr/bin/python3 --system-site-packages .venv
uv pip install --python .venv/bin/python -e ".[dev]"
```

### Windows
```powershell
uv venv .venv
uv pip install --python .venv\Scripts\python.exe -e ".[dev]"
```

## Required Verification Gates

Run all relevant checks before submitting a PR:

```bash
.venv/bin/pytest -q
.venv/bin/ruff check .
node --check frontend/js/*.js
bash -n scripts/install_ubuntu.sh
```

## Architecture & Safety Rules

- **Cross-platform paths:** Always use `pathlib.Path` rather than hardcoded OS separators or shell path concatenation.
- **Lightweight frontend:** Plain HTML5, CSS, and Vanilla ES modules under `frontend/`. Zero external CDN URLs and zero npm build steps.
- **DOM safety:** Zero unsafe `innerHTML` with untrusted content; use `textContent` and explicit DOM helpers. Never use `window.alert`, `window.confirm`, or `window.prompt`.
- **Command & privilege safety:** Never execute proposed shell commands directly from LLM/agent paths — route them through the Layer-2 Approval Queue. Never run `sudo` silently inside scripts.
- **No autostart:** Never write to `~/.config/autostart/`, `/etc/xdg/autostart/`, the Windows Startup folder, or registry Run keys.
- **Secret hygiene:** Never commit `.env`, `secrets.json`, API keys, or tokens, and never log or print secret values.
- **Comments:** Comment *why* on non-obvious decisions, edge cases, and security invariants.

## Pull Request Checklist

- [ ] Changes are focused on a single task and preserve existing behavior.
- [ ] New or updated behavior has focused pytest coverage in `tests/`.
- [ ] `.venv/bin/pytest -q` passes.
- [ ] `.venv/bin/ruff check .` passes with zero errors.
- [ ] `node --check frontend/js/*.js` passes (when touching JS).
- [ ] `bash -n scripts/install_ubuntu.sh` passes (when touching shell scripts).
- [ ] Documentation (`README.md`, comments) updated if user-facing behavior changed.
