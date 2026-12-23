# Desknit UI Themes

Desknit supports two UI modes configured via `GET /api/ui/settings` and `PATCH /api/ui/settings`:

- **`lite`** (default): Uses the built-in base Cockpit CSS implementing `design.md` directly (with Dark Mode default and Light Mode via `[data-theme="light"]`) at 0 KB of extra theme overhead.
- **`enhanced`**: Loads the drop-in stylesheet at `frontend/themes/enhanced/theme.css` (served from `/themes/enhanced/theme.css`) on top of the base UI.

`frontend/themes/enhanced/theme.css` is reserved for future Enhanced visual effects without changing the default `lite` experience.
