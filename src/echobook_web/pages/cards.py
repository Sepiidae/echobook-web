"""Book cards, shelves and the card-size control: the pieces of the home page, the library grid
and search. Every card has the same size: a square cover, one line of title and one of authors,
so rows line up whatever the text."""

from __future__ import annotations

import uuid
from collections.abc import Awaitable, Callable, Iterable, Iterator
from contextlib import contextmanager
from dataclasses import dataclass
from typing import Any, Literal

from nicegui import app, ui

from .. import theme
from ..api import Book, ContinueBook
from .widgets import cover, people_text

AnyBook = Book | ContinueBook  # a card needs only the id, title, people and cover


def _attr(text: str) -> str:
    return text.replace('"', "'")


def cover_url(book: AnyBook, size: str = "thumbnail") -> str | None:
    return f"/media/books/{book.id}/cover?size={size}" if book.has_cover else None


def book_tile(
    book: AnyBook,
    *,
    href: str | None = None,
    progress: float | None = None,
    listened: float | None = None,
    subtitle: str | None = None,
    on_hide: Callable[[], Any] | None = None,
) -> ui.element:
    """One book: a link (so it works from the keyboard and opens in a new tab) to `href`, the
    book's page by default. `progress` (reading) and `listened` draw thin bars on the cover.
    `subtitle` replaces the authors line. With `on_hide`, a small X beside the link hides it
    (a sibling, not inside the link: interactive elements don't nest)."""
    target = href or f"/books/{book.id}"
    line = subtitle if subtitle is not None else people_text(book.contributors)
    wrap = (
        ui.element("div").classes("eb-card-wrap").props('role="listitem"').mark(f"book-{book.id}")
    )
    with wrap:
        with (
            ui.link(target=target)
            .classes("eb-card")
            .props(f'aria-label="{_attr(book.title)}" title="{_attr(book.title)}"')
        ):
            cover(
                cover_url(book),
                book.title,
                width="100%",
                square=True,
                progress=progress,
                listened=listened,
            )
            ui.label(book.title).classes("eb-card-title eb-ellipsis")
            # Always drawn, empty or not, so every card has the same height.
            ui.label(line or "\u00a0").classes("eb-card-sub eb-ellipsis")
        if on_hide is not None:
            hide = ui.button(icon="close", on_click=on_hide).props(
                f'flat round dense size=sm aria-label="Hide {_attr(book.title)} from Continue"'
            )
            with hide.classes("eb-card-hide").mark(f"hide-{book.id}"):
                ui.tooltip("Hide from Continue")
    return wrap


# -- Continue ------------------------------------------------------------------------------------

ProgressKind = Literal["read", "listen"]


@dataclass
class ContinueEntry:
    """One book on Continue, its reading and listening progress together (0 to 1, or None)."""

    book: AnyBook
    href: str
    read: float | None = None
    listened: float | None = None


def group_continue(
    rows: Iterable[tuple[AnyBook, str, float, ProgressKind]],
) -> list[ContinueEntry]:
    """One entry per book from (book, link, progress, kind) rows, most recent first as given:
    a book read and listened to becomes one card with both bars. The link is the most recent
    row's, so the card carries on where you were."""
    entries: dict[uuid.UUID, ContinueEntry] = {}
    for book, href, fraction, kind in rows:
        entry = entries.setdefault(book.id, ContinueEntry(book, href))
        if kind == "listen":
            entry.listened = fraction if entry.listened is None else entry.listened
        elif entry.read is None:
            entry.read = fraction
    return list(entries.values())


def continue_grid(
    entries: list[ContinueEntry],
    on_hide: Callable[[ContinueEntry], Awaitable[None] | None] | None = None,
) -> None:
    """Continue, drawn like the library: the same cards in the same grid, with a reading and a
    listening bar. `on_hide` puts an X on each card (pass it only when the server can hide)."""
    if not entries:
        return
    with ui.column().classes("w-full gap-2").mark("continue"):
        with ui.element("div").classes("eb-shelf-head w-full"):
            ui.label("Continue").classes("eb-title").props('role="heading" aria-level="2"')
            with ui.element("div").classes("eb-legend").props('aria-hidden="true"'):
                ui.label("Reading").classes("eb-legend-read")
                ui.label("Listening").classes("eb-legend-listen")
        with grid("Continue"):
            for entry in entries:
                hide = None
                if on_hide is not None:

                    async def hide(e: ContinueEntry = entry) -> None:
                        result = on_hide(e)
                        if isinstance(result, Awaitable):
                            await result

                book_tile(
                    entry.book,
                    href=entry.href,
                    progress=entry.read,
                    listened=entry.listened,
                    on_hide=hide,
                ).mark(f"continue-{entry.book.id}")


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
    """Card size, minus and plus, kept per user; sets `--card` for the whole page. Call it in a
    page's toolbar strip: docked there it never covers content. Phones don't show it (their
    grid is two columns whatever the size)."""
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

    with (
        ui.element("div")
        .classes("eb-zoom gt-xs")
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
