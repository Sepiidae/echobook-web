"""EchoBook's Material 3 theme: a near-black charcoal dark theme (the default) and a light one.

Every colour lives in `static/theme.css`, as CSS variables (`--eb-*`) set per theme on
`body.body--dark` and `body.body--light`. Quasar's brand colours (`--q-primary` and friends)
point at those variables, so `color=primary`, `bg-primary`, `text-negative` and so on follow the
theme; pages use those classes or the `eb-*` classes there, never colour values of their own.

Contrast (WCAG 2.1): body text is at least 12:1 on its surface in both themes, secondary text at
least 6:1, accent text at least 7:1, and text on filled accent buttons at least 5.5:1.
"""

from __future__ import annotations

from pathlib import Path
from typing import Literal

from nicegui import app, ui

ThemeMode = Literal["dark", "light", "auto"]
MODES: dict[ThemeMode, str] = {"dark": "Dark", "light": "Light", "auto": "Follow the system"}
DEFAULT_MODE: ThemeMode = "dark"

# Card size in the library grid and on shelves (pixels): the zoom control steps through these.
CARD_SIZES = [120, 140, 160, 180, 200, 240, 280]
DEFAULT_CARD = 160

# Quasar's brand colours, resolved per theme by the CSS below.
BRAND = {
    name: f"var(--eb-{name.replace('_', '-')})"
    for name in (
        "primary",
        "secondary",
        "accent",
        "positive",
        "negative",
        "info",
        "warning",
        "dark",
        "dark_page",
    )
}

CSS = Path(__file__).parent / "static" / "theme.css"


def setup() -> None:
    """Once, at start-up: Quasar's brand colours follow the CSS variables, on every page."""
    app.colors(**BRAND)
    ui.add_css(CSS, shared=True)


def mode() -> ThemeMode:
    """The signed-in browser's choice (kept in its per-user storage), dark by default."""
    value = app.storage.user.get("theme")
    return value if value in MODES else DEFAULT_MODE


def apply() -> ui.dark_mode:
    """Switch this page to the chosen theme. Call while a page is being built."""
    current = mode()
    return ui.dark_mode(None if current == "auto" else current == "dark")


def card_size() -> int:
    value = app.storage.user.get("card_size")
    return value if isinstance(value, int) and value in CARD_SIZES else DEFAULT_CARD
