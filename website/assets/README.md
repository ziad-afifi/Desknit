# Website Assets (`website/assets/`)

Drop real screenshots and social preview artwork into this directory using the exact filenames below. No HTML or JavaScript changes are required.

| Filename | Purpose | Recommended Size | Current Fallback |
| --- | --- | --- | --- |
| `preview-lite.png` | Default **Lite UI (Low RAM)** screenshot shown in the interactive preview switcher | `1120 × 680` (or `16:10` / `16:9` PNG) | `preview-lite.svg` (auto-loaded on `error`) |
| `preview-enhanced.png` | Opt-in **Enhanced UI** screenshot shown when toggled in the preview switcher | `1120 × 680` (or `16:10` / `16:9` PNG) | `preview-enhanced.svg` (auto-loaded on `error`) |
| `og-card.png` | OpenGraph / Twitter social preview image referenced by `og:image` and `twitter:image` | `1200 × 630` PNG | Add before sharing links widely |
| `favicon.svg` | Vector site icon matching `packaging/desknit.svg` | `64 × 64` SVG | Already included |

## Notes

- When `preview-lite.png` or `preview-enhanced.png` is present, `website/index.html` and `website/app.js` render it automatically.
- While those `.png` files are absent, the page falls back cleanly to the bundled crisp vector illustrations (`preview-lite.svg` and `preview-enhanced.svg`).
- Keep images optimized (`< 500 KB` each) to preserve fast zero-build static loading on Vercel.
