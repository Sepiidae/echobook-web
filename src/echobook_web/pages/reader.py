"""Reading and listening in the browser: the reader page (`/read/{book_id}`), the audio bar it
shares with the book page, bookmarks and highlights, and the Library home's "Continue" list.

The work happens in the browser (static/reader/*.js): it renders the EPUB, PDF or comic, plays
the audio, follows the narration (read-along) and saves the user's place straight to this
server's `/reading` route. This module draws the Material controls around it, calls into it
(`EchoBookReader.call(...)`), and hears back through NiceGUI events (`eb-ready`, `eb-mark`,
`eb-conflict`, `eb-search`, `eb-error`). Everything the browser loads comes through the
session-checked routes in `media.py`; a book's own scripts never run (see epubview.js).
"""

from __future__ import annotations

import json
import uuid
from collections.abc import Callable
from typing import Any

from fastapi.responses import RedirectResponse
from nicegui import ui

from ..api import (
    ApiError,
    BookDetail,
    BookFile,
    Bookmark,
    ContinueItem,
    EchoBookApi,
    Progress,
)
from ..config import Settings
from ..shell import Page, attempt, fetch, shell
from .widgets import clock, cover, people_text

SCRIPTS = (
    "reader/core.js",
    "reader/player.js",
    "reader/epubview.js",
    "reader/pdfview.js",
    "reader/comicview.js",
    "reader/reader.js",
)
# The formats the reader shows, and which view shows them.
VIEWS = {"epub": "epub", "pdf": "pdf", "cbz": "comic"}
SPEEDS = [0.75, 1.0, 1.25, 1.5, 1.75, 2.0, 2.5, 3.0]
SLEEP: list[tuple[str, int | str]] = [
    ("Off", 0),
    ("5 minutes", 5),
    ("15 minutes", 15),
    ("30 minutes", 30),
    ("45 minutes", 45),
    ("1 hour", 60),
    ("End of chapter", "chapter"),
]
# The frame an EPUB is shown in may never run scripts: no allow-scripts, ever.
EPUB_SANDBOX = "allow-same-origin"
CSS = """
.eb-content { position: relative; overflow: auto; min-height: 240px; }
.eb-content iframe { border: 0; width: 100%; height: 100%; display: block; }
.eb-content canvas { display: block; margin: 0 auto; }
.eb-comic-row { display: flex; justify-content: center; align-items: flex-start; width: 100%; }
.eb-fit-page { height: 100%; }
.eb-fit-page img { height: 100%; max-width: 100%; object-fit: contain; }
.eb-fit-page img.eb-half { max-width: 50%; }
.eb-fit-width img { width: 100%; height: auto; }
.eb-fit-width img.eb-half { width: 50%; }
.eb-fit-original img { max-width: none; }
.eb-seek { flex: 1; min-width: 120px; accent-color: currentColor; }
[data-eb-chapter].eb-current {
  font-weight: 600; background: color-mix(in srgb, var(--q-primary) 16%, transparent);
}
"""


BARS_CSS = """
.eb-bar { height: 3px; border-radius: 2px; overflow: hidden;
  background: color-mix(in srgb, currentColor 14%, transparent); }
.eb-bar > div { height: 100%; }
.eb-bar-read > div { background: var(--q-primary); }
.eb-bar-listen > div { background: var(--q-secondary); }
"""


def assets() -> None:
    """The reader's scripts, once per page."""
    ui.add_css(CSS)
    for script in SCRIPTS:
        ui.add_head_html(f'<script src="/static/echobook/{script}"></script>')


def _attr(text: str) -> str:
    return text.replace('"', "'")


def js(code: str) -> None:
    ui.run_javascript(code)


def call(method: str, *args: Any) -> None:
    """Call a method of the browser's reader (EchoBookReader.call)."""
    arguments = ", ".join(json.dumps(a) for a in (method, *args))
    js(f"window.EchoBookReader && EchoBookReader.call({arguments})")


def player_call(method: str, *args: Any) -> None:
    arguments = ", ".join(json.dumps(a) for a in (method, *args))
    js(f"window.EchoBookReader && EchoBookReader.player({arguments})")


def js_button(icon: str, label: str, data: str | None = None, action: str | None = None) -> Any:
    """An icon button handled in the browser: by the reader's own listener (`data`, matched by
    data-eb) or by running `action`. Labelled for screen readers, with a tooltip."""
    button = ui.button(icon=icon).props(f'flat round dense aria-label="{_attr(label)}"')
    if data:
        button.props(f"data-eb={data}")
    if action:
        button.on("click", js_handler=f"() => {{ {action} }}")
    with button:
        ui.tooltip(label)
    return button


def event_args(event: Any) -> dict[str, Any]:
    args = event.args
    if isinstance(args, list) and args:
        args = args[0]
    return args if isinstance(args, dict) else {}


# -- what to show ------------------------------------------------------------------------------


def audio_files(book: BookDetail) -> list[BookFile]:
    return sorted((f for f in book.files if f.is_audio), key=lambda f: f.position)


def readable_files(book: BookDetail) -> list[BookFile]:
    order = list(VIEWS)
    found = [f for f in book.files if f.format in VIEWS]
    return sorted(found, key=lambda f: (order.index(f.format), f.position))


def tracks(files: list[BookFile]) -> list[dict[str, Any]]:
    return [
        {
            "file_id": str(f.id),
            "duration_ms": f.duration_ms or 0,
            "name": f.name.rsplit("/", 1)[-1],
            "chapters": [c for c in f.chapters if isinstance(c, dict)],
        }
        for f in files
    ]


def chapters(track_list: list[dict[str, Any]]) -> list[dict[str, Any]]:
    """Chapters on the whole-book timeline, as the browser's Timeline numbers them."""
    out: list[dict[str, Any]] = []
    offset = 0
    for index, track in enumerate(track_list):
        length = max(0, int(track["duration_ms"]))
        own = [c for c in track["chapters"] if c.get("start") is not None]
        if own:
            for chapter in own:
                start = offset + min(max(0.0, float(chapter["start"]) * 1000), length)
                out.append({"title": str(chapter.get("title") or "Chapter"), "start_ms": start})
        elif len(track_list) > 1:
            out.append({"title": track["name"] or f"Part {index + 1}", "start_ms": offset})
        offset += length
    out.sort(key=lambda c: c["start_ms"])
    return out


def locator_text(locator: dict[str, Any] | None) -> str:
    """Where a locator points, in words."""
    if not locator:
        return ""
    kind = locator.get("type")
    if kind == "audio":
        return clock(float(locator.get("ms") or 0) / 1000)
    if kind in ("pdf", "comic") and locator.get("page"):
        return f"Page {locator['page']}"
    share = locator.get("total_progression")
    return f"{round(float(share) * 100)}%" if isinstance(share, int | float) else ""


def read_link(book_id: uuid.UUID, progress: Progress | None = None) -> str:
    listening = bool(progress and progress.locator and progress.locator.get("type") == "audio")
    return f"/read/{book_id}" + ("?mode=listen" if listening else "")


# -- the audio bar -----------------------------------------------------------------------------


class AudioBar:
    """The player at the bottom of the page: chapters, ±30 s, speed, a sleep timer and a
    bookmark button. It is drawn here and run by the browser (static/reader/player.js)."""

    def __init__(self, book: BookDetail, on_bookmark: Callable[[], Any] | None = None) -> None:
        self.book = book
        with (
            ui.context.client.content,
            ui.footer(elevated=True)
            .classes("bg-primary text-white q-px-sm q-py-xs")
            .props('role="region" aria-label="Audio player" data-eb=bar')
            .mark("player"),
        ):
            ui.element("audio").props("data-eb=audio preload=metadata")
            with ui.row().classes("w-full items-center no-wrap gap-2"):
                ui.label("").classes("text-caption ellipsis").style("max-width: 40%").props(
                    'data-eb=chapter aria-live="polite"'
                )
                ui.label("0:00").classes("text-caption").props("data-eb=elapsed")
                ui.element("input").classes("eb-seek").props(
                    'type=range min=0 max=1 step=1 value=0 data-eb=seek aria-label="Position"'
                )
                ui.label("0:00").classes("text-caption").props("data-eb=total")
            with ui.row().classes("w-full items-center justify-center gap-1"):
                js_button("skip_previous", "Previous chapter", "prev-chapter").props("color=white")
                js_button("replay_30", "Back 30 seconds", "back").props("color=white").mark(
                    "back-30"
                )
                js_button("play_arrow", "Play", "play").props("size=lg color=white").mark("play")
                js_button("pause", "Pause", "pause").props("size=lg color=white").style(
                    "display: none"
                )
                js_button("forward_30", "Forward 30 seconds", "forward").props("color=white").mark(
                    "forward-30"
                )
                js_button("skip_next", "Next chapter", "next-chapter").props("color=white")
                with (
                    ui.button()
                    .props('flat dense no-caps color=white aria-label="Playback speed"')
                    .mark("speed") as speed
                ):
                    ui.label("1x").props("data-eb=speed-label")
                    ui.tooltip("Playback speed")
                with speed, ui.menu():
                    for rate in SPEEDS:
                        ui.menu_item(f"{rate:g}x", lambda r=rate: player_call("setRate", r)).mark(
                            f"speed-{rate:g}"
                        )
                with (
                    ui.button(icon="bedtime")
                    .props('flat dense no-caps color=white aria-label="Sleep timer"')
                    .mark("sleep") as sleep
                ):
                    ui.label("").classes("q-ml-xs text-caption").props("data-eb=sleep-label")
                    ui.tooltip("Sleep timer")
                with sleep, ui.menu():
                    for name, value in SLEEP:
                        ui.menu_item(name, lambda v=value: player_call("sleep", v)).mark(
                            f"sleep-{value}"
                        )
                if on_bookmark is not None:
                    button = ui.button(icon="bookmark_add", on_click=on_bookmark)
                    button.props('flat round dense color=white aria-label="Bookmark this moment"')
                    with button:
                        ui.tooltip("Bookmark this moment")
                    button.mark("bookmark-audio")


def chapter_list(track_list: list[dict[str, Any]]) -> None:
    """The chapters, each a link to its start (marked for the bar to show the current one)."""
    found = chapters(track_list)
    if not found:
        return
    with ui.list().props("dense separator").classes("w-full").mark("chapters"):
        for index, chapter in enumerate(found):
            item = ui.item().props(f"clickable data-eb-chapter={index}")
            item.on("click", js_handler=f"() => EchoBookReader.player('goToChapter', {index})")
            with item:
                with ui.item_section():
                    ui.item_label(chapter["title"])
                with ui.item_section().props("side"):
                    ui.label(clock(chapter["start_ms"] / 1000)).classes("text-caption")


# -- bookmarks and highlights ------------------------------------------------------------------


class Marks:
    """The user's bookmarks and highlights in a book: listed, jumped to, deleted, and added
    when the browser says where (`eb-mark`)."""

    def __init__(self, api: EchoBookApi, book: BookDetail) -> None:
        self.api = api
        self.book = book
        self.items: list[Bookmark] = []
        self.area = ui.column().classes("w-full gap-0").mark("bookmarks")
        ui.on("eb-mark", self.add_from_browser)

    async def load(self) -> None:
        found = await fetch(self.api.bookmarks(self.book.id))
        if found is not None:
            self.items = found
        self.draw()
        self.send_highlights()

    def send_highlights(self) -> None:
        highlights = [b.model_dump(mode="json") for b in self.items if b.kind == "highlight"]
        call("setHighlights", highlights)

    def draw(self) -> None:
        self.area.clear()
        with self.area:
            if not self.items:
                ui.label("No bookmarks yet.").classes("text-caption q-pa-sm")
                return
            with ui.list().props("dense separator").classes("w-full"):
                for mark in sorted(self.items, key=lambda b: b.created_at):
                    self.row(mark)

    def row(self, mark: Bookmark) -> None:
        icon = "format_color_fill" if mark.kind == "highlight" else "bookmark"
        where = locator_text(mark.locator)
        with ui.item().mark(f"mark-{mark.id}"):
            with ui.item_section().props("avatar"):
                ui.icon(icon).props(f'aria-label="{mark.kind.capitalize()}"')
            with (
                ui.item_section()
                .classes("cursor-pointer")
                .on("click", lambda m=mark: self.jump(m))
                .props('role="button" tabindex=0')
                .on("keydown.enter", lambda m=mark: self.jump(m))
            ):
                ui.item_label(mark.text or mark.note or mark.kind.capitalize()).classes(
                    "ellipsis-2-lines"
                )
                ui.item_label(
                    " · ".join(p for p in (where, f"{mark.created_at:%d %b %Y}") if p)
                ).props("caption")
            with ui.item_section().props("side"):
                button = ui.button(icon="delete", on_click=lambda m=mark: self.delete(m))
                button.props(f'flat round dense aria-label="Delete {mark.kind}"')
                button.mark(f"delete-mark-{mark.id}")
                with button:
                    ui.tooltip(f"Delete {mark.kind}")

    def jump(self, mark: Bookmark) -> None:
        if mark.locator:
            call("goTo", mark.locator)

    async def delete(self, mark: Bookmark) -> None:
        if await attempt(self.api.delete_bookmark(self.book.id, mark.id), "Deleted"):
            self.items = [b for b in self.items if b.id != mark.id]
            self.draw()
            self.send_highlights()

    async def add(self, body: dict[str, Any]) -> None:
        saved = await fetch(self.api.add_bookmark(self.book.id, body))
        if saved is None:
            return
        self.items = [b for b in self.items if b.id != saved.id] + [saved]
        ui.notify("Highlight saved" if saved.kind == "highlight" else "Bookmark added")
        self.draw()
        if saved.kind == "highlight":
            self.send_highlights()

    async def add_from_browser(self, event: Any) -> None:
        args = event_args(event)
        locator = args.get("locator")
        if not isinstance(locator, dict):
            return
        kind = "highlight" if args.get("kind") == "highlight" else "bookmark"
        body: dict[str, Any] = {"kind": kind, "locator": locator}
        if args.get("file_id"):
            body["file_id"] = args["file_id"]
        if isinstance(args.get("end_locator"), dict):
            body["end_locator"] = args["end_locator"]
        text = str(args.get("text") or args.get("label") or "")[:10_000]
        if text:
            body["text"] = text
        await self.add(body)


# -- starting the browser's reader ------------------------------------------------------------


def start(
    book: BookDetail,
    view: BookFile | None,
    audio: list[dict[str, Any]],
    sync: dict[str, Any] | None,
    progress: Progress | None,
    mode: str,
    pages: list[dict[str, Any]] | None = None,
) -> None:
    """Start the browser's reader (static/reader/reader.js) once the page is connected."""
    config = {
        "book_id": str(book.id),
        "title": book.title,
        "artist": people_text(book.contributors),
        "artwork": f"/media/books/{book.id}/cover?size=original" if book.has_cover else None,
        "mode": mode,
        "view": None
        if view is None
        else {
            "kind": VIEWS[view.format],
            "file_id": str(view.id),
            "url": f"/media/books/{book.id}/files/{view.id}",
            "pages": pages or [],
        },
        "tracks": audio,
        "sync": sync,
        "progress": None if progress is None else progress.model_dump(mode="json"),
    }
    code = f"EchoBookReader.start({json.dumps(config)})"
    ui.timer(0, lambda: js(code), once=True)


async def reading_state(
    api: EchoBookApi, book: BookDetail, audio: list[dict[str, Any]]
) -> tuple[Progress | None, dict[str, Any] | None]:
    """The user's place in the book and its read-along map (when it may have one). Failures
    are shown and left out: the book still opens."""
    progress: Progress | None = None
    sync: dict[str, Any] | None = None
    try:
        progress = await api.progress(book.id)
    except ApiError as exc:
        ui.notify(f"Couldn't load your place: {exc.message}", type="warning")
    if audio or any(f.media_overlays for f in book.files):
        try:
            sync = await api.sync_map(book.id)
        except ApiError:
            sync = None
    return progress, sync


class BookPlayer:
    """The book page's listening: the audio bar, chapters and bookmarks. Resumes from the
    user's place and saves it as it plays, like the reader."""

    def __init__(self, api: EchoBookApi, book: BookDetail) -> None:
        self.api = api
        self.book = book

    async def build(self) -> bool:
        book = self.book
        audio = tracks(audio_files(book))
        progress, sync = await reading_state(self.api, book, audio)
        if not audio and not (sync and sync.get("anchors")):
            return False
        assets()
        with ui.card().classes("w-full"):
            ui.label("Listen").classes("text-h6")
            chapter_list(audio)
            ui.label("Bookmarks").classes("text-subtitle2 q-mt-sm")
            marks = Marks(self.api, book)
        AudioBar(book, on_bookmark=lambda: call("mark", "bookmark"))
        start(book, None, audio, sync, progress, "read")
        await marks.load()
        return True


# -- the reader page ---------------------------------------------------------------------------


class ReaderPage:
    def __init__(
        self,
        api: EchoBookApi,
        book: BookDetail,
        view: BookFile | None,
        listen: bool,
    ) -> None:
        self.api = api
        self.book = book
        self.view = view
        self.listen = listen
        self.audio = tracks(audio_files(book))
        self.controls: dict[str, Any] = {}  # setting name -> its control
        self.drawer: Any = None
        self.results: Any = None

    async def build(self) -> None:
        book, view = self.book, self.view
        progress, sync = await reading_state(self.api, book, self.audio)
        pages: list[dict[str, Any]] = []
        if view is not None and VIEWS[view.format] == "comic":
            found = await fetch(self.api.comic_pages(book.id, view.id))
            pages = [p.model_dump(mode="json") for p in found or []]
        has_audio = bool(self.audio or (sync and sync.get("anchors")))

        with ui.row().classes("w-full items-center no-wrap gap-1 q-px-sm").mark("reader-bar"):
            back = ui.button(
                icon="arrow_back", on_click=lambda: ui.navigate.to(f"/books/{book.id}")
            )
            back.props('flat round dense aria-label="Back to the book"')
            with back:
                ui.tooltip("Back to the book")
            with ui.column().classes("col gap-0").style("min-width: 0"):
                ui.label(book.title).classes("text-subtitle1 ellipsis").mark("reader-title")
                ui.label("").classes("text-caption ellipsis").props(
                    'data-eb=location aria-live="polite"'
                )
            if view is not None:
                js_button(
                    "chevron_left", "Previous page", action="EchoBookReader.call('prev')"
                ).classes("gt-xs")
                js_button(
                    "chevron_right", "Next page", action="EchoBookReader.call('next')"
                ).classes("gt-xs")
                js_button(
                    "bookmark_add",
                    "Add a bookmark",
                    action="EchoBookReader.call('mark', 'bookmark')",
                ).mark("add-bookmark")
                if VIEWS[view.format] == "epub":
                    js_button(
                        "format_color_fill",
                        "Highlight the selected text",
                        action="EchoBookReader.call('mark', 'highlight')",
                    ).mark("add-highlight")
                self.settings_menu(VIEWS[view.format], has_audio and sync is not None)
            contents = ui.button(icon="toc", on_click=lambda: self.drawer.toggle())
            contents.props('flat round dense aria-label="Contents, bookmarks and search"')
            contents.mark("open-contents")
            with contents:
                ui.tooltip("Contents, bookmarks and search")

        with ui.context.client.content:
            self.drawer = ui.right_drawer(value=False).props("bordered overlay")
        with self.drawer.classes("q-pa-sm"):
            with ui.tabs().classes("w-full") as tabs:
                toc_tab = ui.tab("Contents")
                marks_tab = ui.tab("Bookmarks")
                search_tab = ui.tab("Search") if view is not None else None
            with ui.tab_panels(tabs, value=toc_tab).classes("w-full"):
                with ui.tab_panel(toc_tab).classes("q-pa-none"):
                    self.toc_area = ui.column().classes("w-full gap-0").mark("toc")
                    if self.audio:
                        ui.label("Chapters").classes("text-overline q-mt-md")
                        chapter_list(self.audio)
                with ui.tab_panel(marks_tab).classes("q-pa-none"):
                    self.marks = Marks(self.api, book)
                if search_tab is not None:
                    with ui.tab_panel(search_tab).classes("q-pa-none"):
                        query = ui.input("Search the book").props("clearable type=search")
                        query.mark("search-book")

                        def search() -> None:
                            self.results.clear()
                            with self.results:
                                ui.label("Searching…").classes("text-caption")
                            call("search", str(query.value or ""))

                        query.on("keydown.enter", search)
                        self.results = ui.column().classes("w-full gap-0").mark("search-results")

        content = ui.element("div").classes("eb-content w-full").props("data-eb=content")
        content.mark("reader-content")
        with content:
            if view is not None and VIEWS[view.format] == "epub":
                ui.element("iframe").props(
                    f'data-eb=frame sandbox="{EPUB_SANDBOX}" title="{_attr(book.title)}" '
                    'referrerpolicy="no-referrer"'
                ).classes("w-full h-full").mark("epub-frame")
            elif view is None:
                with ui.column().classes("w-full items-center q-pa-lg gap-2"):
                    cover(
                        f"/media/books/{book.id}/cover?size=original" if book.has_cover else None,
                        book.title,
                        width="220px",
                    )
                    ui.label(book.title).classes("text-h5 text-center")
                    authors = people_text(book.contributors)
                    if authors:
                        ui.label(authors).classes("text-subtitle1")
                    if not has_audio:
                        ui.label("There's nothing in this book the browser can show.")
        if has_audio:
            AudioBar(book, on_bookmark=lambda: call("mark", "bookmark"))

        ui.on("eb-ready", self.ready)
        ui.on("eb-search", self.show_results)
        ui.on("eb-conflict", self.conflict)
        ui.on(
            "eb-error", lambda e: ui.notify(str(event_args(e).get("message", "")), type="warning")
        )

        start(book, view, self.audio, sync, progress, "listen" if self.listen else "read", pages)
        await self.marks.load()

    def settings_menu(self, kind: str, read_along: bool) -> None:
        button = ui.button(icon="tune").props('flat round dense aria-label="Reading settings"')
        button.mark("reader-settings")
        with button:
            ui.tooltip("Reading settings")
        with (
            button,
            ui.menu().props("anchor='bottom right' self='top right'"),
            ui.column().classes("q-pa-md gap-2").style("min-width: 260px"),
        ):

            def setter(name: str) -> Callable[[Any], None]:
                return lambda e: call("set", {name: e.value})

            c = self.controls
            if kind in ("epub", "pdf"):
                ui.label("Theme").classes("text-caption")
                themes = {"light": "Light", "sepia": "Sepia", "dark": "Dark"}
                c["theme"] = ui.toggle(themes, value="light", on_change=setter("theme"))
                c["theme"].mark("theme")
            if kind == "epub":
                ui.label("Text size").classes("text-caption")
                c["size"] = ui.slider(min=70, max=200, step=10, value=100)
                c["size"].on_value_change(setter("size"))
                c["size"].props('label aria-label="Text size"').mark("font-size")
                families = {
                    "book": "Book's font",
                    "serif": "Serif",
                    "sans": "Sans serif",
                    "mono": "Monospace",
                }
                c["family"] = ui.select(families, value="book", label="Font")
                c["family"].on_value_change(setter("family"))
                c["family"].mark("font-family")
                flows = {"paginated": "Pages", "scrolled": "Scroll"}
                c["flow"] = ui.toggle(flows, value="paginated", on_change=setter("flow"))
                c["flow"].mark("flow")
            if kind in ("pdf", "comic"):
                fits = {"page": "Fit page", "width": "Fit width"}
                if kind == "comic":
                    fits["original"] = "Full size"
                c["fit"] = ui.toggle(fits, value="page", on_change=setter("fit")).mark("fit")
            if kind == "comic":
                c["spread"] = ui.switch("Two-page spreads", on_change=setter("spread"))
                c["spread"].mark("spread")
                c["rtl"] = ui.switch("Right to left (manga)", on_change=setter("rtl"))
                c["rtl"].mark("rtl")
            if read_along:
                c["follow"] = ui.switch(
                    "Turn pages with the audio", value=True, on_change=setter("follow")
                ).mark("follow")

    def ready(self, event: Any) -> None:
        args = event_args(event)
        saved = args.get("settings")
        if isinstance(saved, dict):  # what this browser chose last time
            for name, control in self.controls.items():
                if name in saved and control.value != saved[name]:
                    control.set_value(saved[name])
        toc = args.get("toc") or []
        self.toc_area.clear()
        with self.toc_area:
            if not toc:
                return
            with ui.list().props("dense").classes("w-full"):
                for entry in toc[:2000]:
                    if not isinstance(entry, dict):
                        continue
                    if entry.get("page"):
                        locator: dict[str, Any] = {"type": "page", "page": entry["page"]}
                    elif entry.get("href"):
                        locator = {"type": "epub", "href": entry["href"]}
                        if entry.get("fragment"):
                            locator["fragment"] = entry["fragment"]
                    else:
                        continue
                    level = min(int(entry.get("level") or 0), 6)
                    item = ui.item(on_click=lambda loc=locator: call("goTo", loc)).props(
                        f"clickable inset-level={level * 0.5}"
                    )
                    with item, ui.item_section():
                        ui.item_label(str(entry.get("title") or "Untitled"))
        self.marks.send_highlights()

    def show_results(self, event: Any) -> None:
        results = event.args if isinstance(event.args, list) else []
        if len(results) == 1 and isinstance(results[0], list):
            results = results[0]
        self.results.clear()
        with self.results:
            if not results:
                ui.label("Nothing found.").classes("text-caption")
                return
            ui.label(f"{len(results)} found").classes("text-caption").props('aria-live="polite"')
            with ui.list().props("dense separator").classes("w-full"):
                for result in results:
                    if not isinstance(result, dict):
                        continue
                    locator = result.get("locator")
                    with (
                        ui.item(on_click=lambda loc=locator: call("goTo", loc)).props("clickable"),
                        ui.item_section(),
                    ):
                        ui.item_label(str(result.get("label") or ""))
                        ui.item_label(str(result.get("snippet") or "")).props("caption")

    async def conflict(self, event: Any) -> None:
        args = event_args(event)
        device = str(args.get("device_name") or "another device")
        where = locator_text(args.get("locator") if isinstance(args.get("locator"), dict) else None)
        with ui.dialog() as dialog, ui.card().classes("max-w-md").mark("conflict"):
            ui.label("Your place moved on another device").classes("text-h6")
            ui.label(
                f"{device} saved a newer place in this book"
                + (f" ({where})" if where else "")
                + ". Where do you want to be?"
            )
            with ui.row().classes("w-full justify-end"):
                ui.button("Stay here", on_click=lambda: dialog.submit("mine")).props("flat").mark(
                    "stay-here"
                )
                ui.button(
                    f"Continue from {device}'s position", on_click=lambda: dialog.submit("theirs")
                ).mark("continue-there")
        choice = await dialog
        dialog.delete()
        call("resolveConflict", "theirs" if choice == "theirs" else "mine")


# -- the Library home --------------------------------------------------------------------------


async def continue_section(api: EchoBookApi) -> None:
    """Books the user is part way through, most recent first. Left out if there are none."""
    try:
        items: list[ContinueItem] = await api.continue_reading(limit=12)
    except ApiError:
        return
    if not items:
        return
    ui.add_css(BARS_CSS)
    with ui.column().classes("w-full q-pa-md gap-2").mark("continue"):
        ui.label("Continue").classes("text-h6")
        with ui.row().classes("w-full gap-3").props('role="list" aria-label="Continue"'):
            for item in items:
                book, progress = item.book, item.progress
                target = read_link(book.id, progress)
                with (
                    ui.card()
                    .classes("cursor-pointer q-pa-sm")
                    .style("width: 160px")
                    .on("click", lambda t=target: ui.navigate.to(t))
                    .props(f'role="listitem" aria-label="Continue {_attr(book.title)}"')
                    .mark(f"continue-{book.id}")
                ):
                    cover(
                        f"/media/books/{book.id}/cover?size=thumbnail" if book.has_cover else None,
                        book.title,
                        width="144px",
                    )
                    ui.link(book.title, target).classes("text-subtitle2 ellipsis-2-lines")
                    progress_bars(*progress.fractions(book.duration_ms))
                    if progress.device_name:
                        ui.label(progress.device_name).classes("text-caption ellipsis")


def progress_bars(read: float | None, listen: float | None) -> None:
    """Two thin bars, reading (accent) and listening (second colour), with one label."""
    words = []
    if read is not None:
        words.append(f"Read {round(read * 100)}%")
    if listen is not None:
        words.append(f"Listened {round(listen * 100)}%")
    label = ", ".join(words) or "Not started"
    with ui.column().classes("eb-bars w-full gap-1").props(f'role="img" aria-label="{label}"'):
        for kind, value in (("read", read), ("listen", listen)):
            if value is not None:
                with ui.element("div").classes(f"eb-bar eb-bar-{kind}"):
                    ui.element("div").style(f"width: {value * 100:.1f}%")
    ui.label(label).classes("text-caption ellipsis").props('aria-hidden="true"')


def register(settings: Settings) -> None:
    # The scripts are under /static/echobook, which the upload page registers.

    @ui.page("/read/{book_id}")
    async def read_page(book_id: str, file: str = "", mode: str = "") -> RedirectResponse | None:
        page = await shell(settings, "Reader", drawer_open=False)
        if not isinstance(page, Page):
            return page
        try:
            key = uuid.UUID(book_id)
        except ValueError:
            key = None
        book = await fetch(page.api.book(key)) if key else None
        if book is None:
            with ui.column().classes("q-pa-md"):
                ui.label("This book doesn't exist, or it isn't shared with you.")
                ui.link("Library", "/")
            return None
        ui.page_title(f"{book.title} · EchoBook")
        assets()
        readable = readable_files(book)
        view = next((f for f in readable if str(f.id) == file), readable[0] if readable else None)
        listen = mode == "listen" or view is None
        await ReaderPage(page.api, book, view, listen).build()
        return None
