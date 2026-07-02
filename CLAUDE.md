# CLAUDE.md

## Debugging

For media/sync bugs (audio drift, frame timing), reproduce and measure the bug empirically before proposing a fix — do not ship theoretical fixes.

## Project Stack / Gotchas

This project uses pywebview; use `window.dom.get_element` (not `window.get_element`) and verify API method names against current pywebview docs.

## Build & Release

After building features, rebuild the EXE/installer and verify it runs before considering the task done; ship to GitHub only after a working build.

## Testing

Always test UI changes end-to-end (buttons, drag-drop) before shipping; watch for literal newlines or escaping that break generated HTML/JS.
