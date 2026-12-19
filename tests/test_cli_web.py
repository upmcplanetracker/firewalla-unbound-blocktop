"""Web UI page tweaks."""

from __future__ import annotations

from pathlib import Path

import textual_serve

from blocktop.cli import _with_focus_script


def test_focus_script_added_to_textual_serve_page() -> None:
    template = Path(textual_serve.__file__).parent / "templates" / "app_index.html"
    html = _with_focus_script(template.read_text())
    assert html.count("xterm-helper-textarea") == 1
    assert html.index("xterm-helper-textarea") < html.index("</body>")


def test_terminal_height_uses_dynamic_viewport() -> None:
    html = _with_focus_script("<html><body></body></html>")
    assert "100dvh" in html
    assert html.index("100dvh") < html.index("</body>")
