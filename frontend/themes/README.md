# Desknit UI Themes

Desknit supports two UI modes configured via `GET /api/ui/settings` and `PATCH /api/ui/settings`:

- **`lite`** (default): Uses the built-in Cockpit CSS directly with 0 KB of extra theme overhead.
- **`enhanced`**: Loads the drop-in stylesheet at `frontend/themes/enhanced/theme.css` (served from `/themes/enhanced/theme.css`) on top of the base UI.

Replace `frontend/themes/enhanced/theme.css` with the future `design.md` stylesheet to customize the enhanced mode without changing the default `lite` experience.
