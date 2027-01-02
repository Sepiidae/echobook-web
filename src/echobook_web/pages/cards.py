"""Book cards, shelves and the card-size control: the pieces of the home page, the library grid
and search. Every card has the same size: a square cover, one line of title and one of authors,
so rows line up whatever the text."""

from __future__ import annotations

from collections.abc import Iterator
from contextlib import contextmanager

from nicegui import app, ui

from .. import theme
from ..api import Book
from .widgets import cover, people_text


def _attr(text: str) -> str:
    return text.replace('"', "'")


def cover_url(book: Book, size: str = "thumbnail") -> str | None:
    return f"/media/books/{book.id}/cover?size={size}" if book.has_cover else None


def book_tile(
    book: Book,
    *,
    href: str | None = None,
    progress: float | None = None,
    subtitle: str | None = None,
) -> ui.link:
    """One book: a link (so it works from the keyboard and opens in a new tab) to `href`, the
    book's page by default. `subtitle` replaces the authors line."""
    target = href or f"/books/{book.id}"
    line = subtitle if subtitle is not None else people_text(book.contributors)
    tile = (
        ui.link(target=target)
        .classes("eb-card")
        .props(f'role="listitem" aria-label="{_attr(book.title)}" title="{_attr(book.title)}"')
        .mark(f"book-{book.id}")
    )
    with tile:
        cover(cover_url(book), book.title, width="100%", square=True, progress=progress)
        ui.label(book.title).classes("eb-card-title eb-ellipsis")
        # Always drawn, empty or not, so every card has the same height.
        ui.label(line or "\u00a0").classes("eb-card-sub eb-ellipsis")
    return tile


def grid(label: str) -> ui.element:
    """Cards that fill the width: as many columns of at least the card size as fit."""
    return ui.element("div").classes("eb-grid").props(f'role="list" aria-label="{_attr(label)}"')


@contextmanager
def shelf(title: str, key: str) -> Iterator[ui.element]:
    """A titled row of cards that scrolls sideways inside itself (never the page), with back and
    forward buttons. Draw the cards inside `with`."""
    with (
        ui.element("section")
        .classes("eb-shelf")
        .props(f'aria-label="{_attr(title)}"')
        .mark(f"shelf-{key}")
    ):
        with ui.element("div").classes("eb-shelf-head"):
            ui.label(title).classes("eb-title eb-ellipsis").props('role="heading" aria-level="2"')
            back = ui.button(icon="chevron_left").props(
                f'flat round dense aria-label="Scroll {_attr(title)} back"'
            )
            forward = ui.button(icon="chevron_right").props(
                f'flat round dense aria-label="Scroll {_attr(title)} on"'
            )
        row = (
            ui.element("div")
            .classes("eb-shelf-row")
            .props(f'role="list" tabindex="0" aria-label="{_attr(title)}"')
        )
        for button, step, words in ((back, -1, "Back"), (forward, 1, "More")):
            with button:
                ui.tooltip(words)
            # In the browser only: no round trip to scroll.
            button.on(
                "click",
                js_handler=f"() => {{ const el = getHtmlElement({row.id}); "
                f"el.scrollBy({{left: {step} * Math.max(el.clientWidth * 0.9, 160)}}); }}",
            )
        with row:
            yield row


def zoom_control() -> None:
    """Card size, minus and plus, bottom right; kept per user. Sets `--card` for the whole page."""
    sizes = theme.CARD_SIZES
    state = {"size": theme.card_size()}
    body = ui.query("body")
    body.style(f"--card: {state['size']}px")

    def step(delta: int) -> None:
        index = sizes.index(state["size"]) + delta
        index = max(0, min(len(sizes) - 1, index))
        state["size"] = sizes[index]
        app.storage.user["card_size"] = state["size"]
        body.style(f"--card: {state['size']}px")
        shown.text = str(state["size"])
        smaller.set_enabled(index > 0)
        bigger.set_enabled(index < len(sizes) - 1)

    # Room at the end of the page, so the control never covers the last row.
    ui.element("div").style("height: 56px").props('aria-hidden="true"')
    with (
        ui.page_sticky("bottom-right", 16, 16),
        ui.element("div")
        .classes("eb-zoom")
        .props('role="group" aria-label="Card size"')
        .mark("zoom"),
    ):
        smaller = ui.button(icon="remove", on_click=lambda: step(-1))
        smaller.props('flat round dense aria-label="Smaller cards"').mark("zoom-out")
        with smaller:
            ui.tooltip("Smaller cards")
        shown = (
            ui.label(str(state["size"]))
            .classes("text-caption")
            .props('aria-live="polite"')
            .mark("zoom-size")
        )
        bigger = ui.button(icon="add", on_click=lambda: step(1))
        bigger.props('flat round dense aria-label="Bigger cards"').mark("zoom-in")
        with bigger:
            ui.tooltip("Bigger cards")
        smaller.set_enabled(state["size"] > sizes[0])
        bigger.set_enabled(state["size"] < sizes[-1])
