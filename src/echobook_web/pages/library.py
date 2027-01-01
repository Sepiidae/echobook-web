"""The library: each repo's books (search, filters, sort, pages), its authors and series, and a
page per book with its files, a simple audio player, editing and deleting.

Covers, downloads and audio come through this server's `/media` routes (see `media.py`), which
use the signed-in session's own token."""

from __future__ import annotations

import json
import uuid
from typing import Any

from fastapi.responses import RedirectResponse
from nicegui import ui

from ..api import (
    CONTRIBUTOR_ROLES,
    ApiError,
    Book,
    BookDetail,
    BookFile,
    BookSort,
    EchoBookApi,
    Repo,
)
from ..config import Settings
from ..shell import Page, confirm, fetch, human_bytes, icon_button, modal, section, shell
from .widgets import (
    FORMATS,
    ROLE_NAMES,
    JobWatch,
    MetadataForm,
    clock,
    cover,
    duration,
    guarded,
    people_text,
)

PAGE_SIZE = 24
SORTS: dict[str, str] = {
    "title": "Title (A to Z)",
    "-title": "Title (Z to A)",
    "author": "Author (A to Z)",
    "-author": "Author (Z to A)",
    "series": "Series",
    "-added": "Newest first",
    "added": "Oldest first",
    "published": "Publication date",
}
SPEEDS = [0.75, 1.0, 1.25, 1.5, 1.75, 2.0]


def _uuid(value: str | None) -> uuid.UUID | None:
    try:
        return uuid.UUID(value) if value else None
    except ValueError:
        return None


def file_url(book_id: uuid.UUID, file_id: uuid.UUID, *, download: bool = False) -> str:
    return f"/media/books/{book_id}/files/{file_id}" + ("?download=true" if download else "")


def cover_url(book: Book, size: str = "thumbnail") -> str | None:
    return f"/media/books/{book.id}/cover?size={size}" if book.has_cover else None


async def repo_index(api: EchoBookApi) -> None:
    """The repos you can browse, for the Library home page."""
    repos = await fetch(api.repos())
    if repos is None:
        return
    with ui.column().classes("w-full q-pa-md gap-2"):
        ui.label("Your libraries").classes("text-h6")
        if not repos:
            ui.label("No repositories yet. Create one under Repositories.")
            ui.link("Repositories", "/repos")
            return
        with ui.row().classes("w-full gap-4"):
            for repo in repos:
                with (
                    ui.card()
                    .classes("cursor-pointer")
                    .style("min-width: 220px")
                    .on("click", lambda r=repo: ui.navigate.to(f"/library/{r.id}"))
                    .mark(f"library-{repo.id}")
                ):
                    ui.link(repo.name, f"/library/{repo.id}").classes("text-subtitle1")
                    if repo.description:
                        ui.label(repo.description).classes("text-caption")


def _tabs(repo: Repo, current: str) -> None:
    with ui.row().classes("items-center gap-2").props('role="navigation" aria-label="Library"'):
        for key, label, target in (
            ("books", "Books", f"/library/{repo.id}"),
            ("authors", "Authors", f"/library/{repo.id}/authors"),
            ("series", "Series", f"/library/{repo.id}/series"),
        ):
            button = ui.button(label, on_click=lambda t=target: ui.navigate.to(t))
            button.props("unelevated" if key == current else "flat")
            if key == current:
                button.props('aria-current="page"')


async def _repo(api: EchoBookApi, repo_id: str) -> Repo | None:
    key = _uuid(repo_id)
    repo = await fetch(api.repo(key)) if key else None
    if repo is None:
        with ui.column().classes("q-pa-md"):
            ui.label("This library doesn't exist, or it isn't shared with you.")
            ui.link("Library", "/")
    return repo


def book_card(book: Book, *, grid: bool) -> None:
    authors = people_text(book.contributors)
    series = ""
    if book.series:
        series = book.series.name + (
            f" #{book.series.index:g}" if book.series.index is not None else ""
        )
    if grid:
        with (
            ui.card()
            .classes("cursor-pointer q-pa-sm")
            .style("width: 160px")
            .on("click", lambda: ui.navigate.to(f"/books/{book.id}"))
            .props(f'role="listitem" aria-label="{book.title.replace(chr(34), chr(39))}"')
            .mark(f"book-{book.id}")
        ):
            cover(cover_url(book), book.title, width="144px")
            ui.link(book.title, f"/books/{book.id}").classes("text-subtitle2 ellipsis-2-lines")
            if authors:
                ui.label(authors).classes("text-caption ellipsis")
            ui.label(" · ".join(f.upper() for f in book.formats)).classes("text-caption")
        return
    with (
        ui.item(on_click=lambda: ui.navigate.to(f"/books/{book.id}"))
        .props('clickable role="listitem"')
        .mark(f"book-{book.id}")
    ):
        with ui.item_section().props("avatar"):
            cover(cover_url(book), book.title, width="48px")
        with ui.item_section():
            ui.item_label(book.title)
            ui.item_label(
                " · ".join(p for p in (authors, series, duration(book.duration_ms)) if p)
            ).props("caption")
        with ui.item_section().props("side"):
            ui.label(" · ".join(f.upper() for f in book.formats)).classes("text-caption")


def register(settings: Settings) -> None:
    @ui.page("/library/{repo_id}")
    async def books_page(
        repo_id: str,
        q: str = "",
        author: str = "",
        series: str = "",
        format: str = "",
        sort: str = "title",
        page_number: int = 1,
        view: str = "grid",
    ) -> RedirectResponse | None:
        page = await shell(settings, "Library")
        if not isinstance(page, Page):
            return page
        api = page.api
        repo = await _repo(api, repo_id)
        if repo is None:
            return None
        authors = await fetch(api.authors(repo.id, limit=500))
        all_series = await fetch(api.series(repo.id, limit=500))
        state: dict[str, Any] = {
            "q": q,
            "author": author if _uuid(author) else "",
            "series": series if _uuid(series) else "",
            "format": format if format in FORMATS else "",
            "sort": sort if sort in SORTS else "title",
            "page": max(1, page_number),
            "grid": view != "list",
        }
        author_options = {"": "Any author"} | {
            str(a.id): f"{a.name} ({a.books})" for a in (authors.items if authors else [])
        }
        series_options = {"": "Any series"} | {
            str(s.id): f"{s.name} ({s.books})" for s in (all_series.items if all_series else [])
        }
        format_options = {"": "Any format"} | {f: f.upper() for f in FORMATS}

        with ui.column().classes("w-full q-pa-md gap-4"):
            with ui.row().classes("w-full items-center gap-2"):
                ui.label(repo.name).classes("text-h5")
                ui.space()
                _tabs(repo, "books")
            with ui.row().classes("w-full items-end gap-2"):
                search = (
                    ui.input("Search titles and people", value=state["q"])
                    .classes("col-12 col-sm-4")
                    .props("clearable type=search")
                    .mark("search")
                )
                by_author = (
                    ui.select(author_options, value=state["author"], label="Author")
                    .classes("col")
                    .props("options-dense")
                    .mark("filter-author")
                )
                by_series = (
                    ui.select(series_options, value=state["series"], label="Series")
                    .classes("col")
                    .props("options-dense")
                    .mark("filter-series")
                )
                by_format = (
                    ui.select(format_options, value=state["format"], label="Format")
                    .classes("col")
                    .mark("filter-format")
                )
                order = (
                    ui.select(SORTS, value=state["sort"], label="Sort").classes("col").mark("sort")
                )
                layout = ui.toggle({True: "Grid", False: "List"}, value=state["grid"]).mark(
                    "layout"
                )

            @ui.refreshable
            async def results() -> None:
                sort_value: BookSort = state["sort"]
                found = await fetch(
                    api.books(
                        repo.id,
                        q=state["q"] or None,
                        author_id=_uuid(state["author"]),
                        series_id=_uuid(state["series"]),
                        format=state["format"] or None,
                        sort=sort_value,
                        limit=PAGE_SIZE,
                        offset=(state["page"] - 1) * PAGE_SIZE,
                    )
                )
                if found is None:
                    return
                if not found.items:
                    filtered = any(state[k] for k in ("q", "author", "series", "format"))
                    ui.label(
                        "No books match." if filtered else "No books here yet. Upload some!"
                    ).mark("no-books")
                    if not filtered:
                        ui.link("Upload", "/upload")
                    return
                ui.label(f"{found.total} book{'s' if found.total != 1 else ''}").classes(
                    "text-caption"
                ).props('aria-live="polite"')
                if state["grid"]:
                    with ui.row().classes("w-full gap-3").props('role="list" aria-label="Books"'):
                        for book in found.items:
                            book_card(book, grid=True)
                else:
                    with (
                        ui.list()
                        .classes("w-full")
                        .props('separator role="list" aria-label="Books"')
                    ):
                        for book in found.items:
                            book_card(book, grid=False)
                pages = (found.total + PAGE_SIZE - 1) // PAGE_SIZE
                if pages > 1:
                    ui.pagination(
                        1, pages, direction_links=True, value=state["page"], on_change=turn
                    ).props('aria-label="Pages"').mark("pages")

            def setter(name: str, reset: bool = True) -> Any:
                def change(event: Any) -> None:
                    value = event.value
                    state[name] = value if isinstance(value, bool) else str(value or "")
                    if reset:
                        state["page"] = 1
                    results.refresh()

                return change

            def turn(event: Any) -> None:
                state["page"] = int(event.value)
                results.refresh()

            def do_search() -> None:
                state["q"] = str(search.value or "").strip()
                state["page"] = 1
                results.refresh()

            search.on("keydown.enter", do_search)
            search.on("clear", do_search)
            with search.add_slot("append"):
                icon_button("search", "Search", do_search).mark("do-search")
            by_author.on_value_change(setter("author"))
            by_series.on_value_change(setter("series"))
            by_format.on_value_change(setter("format"))
            order.on_value_change(setter("sort"))
            layout.on_value_change(setter("grid", reset=False))
            await results()
        return None

    @ui.page("/library/{repo_id}/authors")
    async def authors_page(repo_id: str, role: str = "") -> RedirectResponse | None:
        page = await shell(settings, "Authors")
        if not isinstance(page, Page):
            return page
        api = page.api
        repo = await _repo(api, repo_id)
        if repo is None:
            return None
        state: dict[str, str] = {"role": role if role in CONTRIBUTOR_ROLES else ""}
        with ui.column().classes("w-full q-pa-md gap-4"):
            with ui.row().classes("w-full items-center gap-2"):
                ui.label(f"{repo.name}: people").classes("text-h5")
                ui.space()
                _tabs(repo, "authors")
            roles = {"": "Any role"} | {r: ROLE_NAMES[r] for r in CONTRIBUTOR_ROLES}
            chooser = ui.select(roles, value=state["role"], label="Role").classes("w-48")

            @ui.refreshable
            async def listing() -> None:
                chosen = next((r for r in CONTRIBUTOR_ROLES if r == state["role"]), None)
                found = await fetch(api.authors(repo.id, role=chosen, limit=500))
                if found is None:
                    return
                if not found.items:
                    ui.label("No one yet.")
                    return
                with ui.list().classes("w-full").props("separator"):
                    for person in found.items:
                        with (
                            ui.item(
                                on_click=lambda p=person: ui.navigate.to(
                                    f"/library/{repo.id}?author={p.id}"
                                )
                            )
                            .props("clickable")
                            .mark(f"author-{person.id}")
                        ):
                            with ui.item_section():
                                ui.item_label(person.name)
                                if person.sort_name and person.sort_name != person.name:
                                    ui.item_label(person.sort_name).props("caption")
                            with ui.item_section().props("side"):
                                ui.label(f"{person.books} book{'s' if person.books != 1 else ''}")

            def change(event: Any) -> None:
                state["role"] = str(event.value or "")
                listing.refresh()

            chooser.on_value_change(change)
            await listing()
        return None

    @ui.page("/library/{repo_id}/series")
    async def series_page(repo_id: str) -> RedirectResponse | None:
        page = await shell(settings, "Series")
        if not isinstance(page, Page):
            return page
        api = page.api
        repo = await _repo(api, repo_id)
        if repo is None:
            return None
        found = await fetch(api.series(repo.id, limit=500))
        with ui.column().classes("w-full q-pa-md gap-4"):
            with ui.row().classes("w-full items-center gap-2"):
                ui.label(f"{repo.name}: series").classes("text-h5")
                ui.space()
                _tabs(repo, "series")
            if found is None:
                return None
            if not found.items:
                ui.label("No series yet.")
                return None
            with ui.list().classes("w-full").props("separator"):
                for one in found.items:
                    with (
                        ui.item(
                            on_click=lambda s=one: ui.navigate.to(
                                f"/library/{repo.id}?series={s.id}&sort=series"
                            )
                        )
                        .props("clickable")
                        .mark(f"series-{one.id}")
                    ):
                        with ui.item_section():
                            ui.item_label(one.name)
                        with ui.item_section().props("side"):
                            ui.label(f"{one.books} book{'s' if one.books != 1 else ''}")
        return None

    @ui.page("/books/{book_id}")
    async def book_page(book_id: str) -> RedirectResponse | None:
        page = await shell(settings, "Book")
        if not isinstance(page, Page):
            return page
        api = page.api
        key = _uuid(book_id)
        book = await fetch(api.book(key)) if key else None
        if book is None:
            with ui.column().classes("q-pa-md"):
                ui.label("This book doesn't exist, or it isn't shared with you.")
                ui.link("Library", "/")
            return None
        repo = await fetch(api.repo(book.repo_id))
        permission = repo.my_permission if repo else "read"
        BookView(api, book, permission).build()
        return None


class BookView:
    def __init__(self, api: EchoBookApi, book: BookDetail, permission: str) -> None:
        self.api = api
        self.book = book
        self.can_edit = permission in ("write", "manage")
        self.can_delete = permission == "manage"
        self.editing = False

    def build(self) -> None:
        with ui.column().classes("w-full q-pa-md gap-4") as self.area:
            ui.link("Back to the library", f"/library/{self.book.repo_id}")
            self.info = ui.column().classes("w-full gap-4")
            self.jobs = ui.column().classes("w-full")
            self.draw()

    def draw(self) -> None:
        book = self.book
        self.info.clear()
        with self.info:
            with ui.row().classes("w-full items-start gap-6"):
                cover(cover_url(book, "original"), book.title, width="200px")
                with ui.column().classes("col gap-1"):
                    ui.label(book.title).classes("text-h4").mark("book-title")
                    if book.subtitle:
                        ui.label(book.subtitle).classes("text-subtitle1")
                    for role in CONTRIBUTOR_ROLES:
                        people = [p for p in book.contributors if p.role == role]
                        if not people:
                            continue
                        with ui.row().classes("items-center gap-1"):
                            ui.label(f"{ROLE_NAMES[role]}{'s' if len(people) > 1 else ''}:")
                            for person in people:
                                ui.link(person.name, f"/library/{book.repo_id}?author={person.id}")
                    if book.series:
                        with ui.row().classes("items-center gap-1"):
                            ui.label("Series:")
                            index = (
                                f" #{book.series.index:g}" if book.series.index is not None else ""
                            )
                            ui.link(
                                f"{book.series.name}{index}",
                                f"/library/{book.repo_id}?series={book.series.id}&sort=series",
                            )
                    facts = [
                        ("Published", book.published),
                        ("Publisher", book.publisher),
                        ("Language", book.language),
                        ("Length", duration(book.duration_ms)),
                        ("Status", None if book.status == "ready" else book.status),
                    ]
                    for name, value in facts:
                        if value:
                            ui.label(f"{name}: {value}").classes("text-body2")
                    if book.identifiers:
                        ui.label(
                            " · ".join(f"{k.upper()} {v}" for k, v in book.identifiers.items())
                        ).classes("text-caption")
                    if book.subjects:
                        with ui.row().classes("gap-1"):
                            for subject in book.subjects:
                                ui.chip(subject).props("dense outline")
                    with ui.row().classes("gap-2 q-mt-sm"):
                        readable = [f for f in book.files if not f.is_audio]
                        if readable:
                            ui.button(
                                "Open",
                                icon="menu_book",
                                on_click=lambda f=readable[0]: ui.navigate.to(
                                    file_url(book.id, f.id, download=True)
                                ),
                            ).props('aria-label="Open (downloads the book for now)"').mark("open")
                        if self.can_edit:
                            ui.button("Edit", icon="edit", on_click=self.edit).props(
                                "outline"
                            ).mark("edit-book")
                        if self.can_delete:
                            ui.button("Delete", icon="delete", on_click=self.delete).props(
                                "flat color=negative"
                            ).mark("delete-book")
            if book.description:
                with section("Description"):
                    # Shown as text, never as HTML: descriptions come from uploaded files.
                    ui.label(book.description).classes("text-body1").style("white-space: pre-wrap")
            audio = [f for f in book.files if f.is_audio]
            if audio:
                Player(book, audio)
            with section("Files"):
                ui.table(
                    columns=[
                        {"name": "name", "label": "File", "field": "name", "align": "left"},
                        {"name": "format", "label": "Format", "field": "format", "align": "left"},
                        {"name": "size", "label": "Size", "field": "size", "align": "right"},
                        {"name": "length", "label": "Length", "field": "length", "align": "right"},
                        {"name": "get", "label": "", "field": "url", "align": "right"},
                    ],
                    rows=[
                        {
                            "id": str(f.id),
                            "name": f.name.rsplit("/", 1)[-1],
                            "format": f.format.upper(),
                            "size": human_bytes(f.size),
                            "length": duration(f.duration_ms)
                            or (f"{f.page_count} pages" if f.page_count else ""),
                            "url": file_url(book.id, f.id, download=True),
                        }
                        for f in book.files
                    ],
                    row_key="id",
                ).props("flat dense wrap-cells").classes("w-full").add_slot(
                    "body-cell-get",
                    r"""
                    <q-td :props="props">
                      <q-btn flat dense round icon="download" :href="props.value"
                             :aria-label="'Download ' + props.row.name">
                        <q-tooltip>Download</q-tooltip>
                      </q-btn>
                    </q-td>
                    """,
                )

    # editing --------------------------------------------------------------------------------

    def edit(self) -> None:
        book = self.book
        with self.area, modal() as dialog, ui.card().classes("w-full").style("max-width: 760px"):
            ui.label("Edit book").classes("text-h6")
            form = MetadataForm(book.metadata())
            move = ui.switch("Move the files if the folder changes", value=True).mark("move-files")

            async def save() -> None:
                changes = form.value()
                if not changes.title:
                    ui.notify("Give the book a title", type="warning")
                    return
                with self.area:
                    result = await guarded(
                        self.api.update_book(book.id, changes, move_files=bool(move.value))
                    )
                if isinstance(result, ApiError):
                    if result.status:
                        ui.notify(result.message, type="negative", multi_line=True)
                    return
                dialog.close()
                with self.area:
                    ui.notify("Saved", type="positive")
                self.book = result
                self.draw()
                if result.move_job_id is not None:
                    self.jobs.clear()
                    with self.jobs:
                        JobWatch(self.api, result.move_job_id, "Moving files", self.moved)

            with ui.row().classes("w-full justify-end q-mt-md"):
                ui.button("Cancel", on_click=dialog.close).props("flat")
                ui.button("Save", icon="save", on_click=save).mark("save-book")
        dialog.open()

    async def moved(self, _: Any) -> None:
        fresh = await fetch(self.api.book(self.book.id))
        if fresh is not None:
            self.book = fresh
            self.draw()

    async def delete(self) -> None:
        with self.area:
            sure = await confirm(
                f"Delete {self.book.title}? Its files are removed from storage for good.",
                "Delete book",
            )
            if not sure:
                return
            result = await guarded(self.api.delete_book(self.book.id))
            if isinstance(result, ApiError):
                if result.status:
                    ui.notify(result.message, type="negative", multi_line=True)
                return
            ui.notify(f"{self.book.title} deleted", type="positive")
        ui.navigate.to(f"/library/{self.book.repo_id}")


class Player:
    """A simple audiobook player: the tracks, their chapters, speed and 30-second skips. The
    audio streams from `/media` with Range requests, so seeking works on long files."""

    def __init__(self, book: BookDetail, tracks: list[BookFile]) -> None:
        self.book = book
        self.tracks = tracks
        self.current = tracks[0]
        with section("Listen").mark("player"):
            self.title = ui.label(self._name(self.current)).classes("text-subtitle2")
            self.audio = (
                ui.audio(file_url(book.id, self.current.id))
                .props('preload=metadata aria-label="Audiobook player"')
                .classes("w-full")
            )
            with ui.row().classes("items-center gap-2"):
                icon_button("replay_30", "Back 30 seconds", lambda: self.skip(-30)).mark("back-30")
                icon_button("forward_30", "Forward 30 seconds", lambda: self.skip(30)).mark(
                    "forward-30"
                )
                ui.select(
                    {s: f"{s:g}x" for s in SPEEDS},
                    value=1.0,
                    label="Speed",
                    on_change=lambda e: self.speed(float(e.value)),
                ).classes("w-28").mark("speed")
            chapters = [(f, c) for f in tracks for c in f.chapters if isinstance(c, dict)]
            if len(tracks) > 1 or chapters:
                with ui.list().props("dense separator").classes("w-full").mark("chapters"):
                    for track in tracks:
                        own = [c for f, c in chapters if f.id == track.id]
                        if len(tracks) > 1:
                            with ui.item(on_click=lambda t=track: self.go(t, 0.0)).props(
                                "clickable"
                            ):
                                with ui.item_section():
                                    ui.item_label(self._name(track))
                                with ui.item_section().props("side"):
                                    ui.label(duration(track.duration_ms)).classes("text-caption")
                        for chapter in own:
                            start = float(chapter.get("start") or 0)
                            with ui.item(on_click=lambda t=track, s=start: self.go(t, s)).props(
                                "clickable" + (" inset-level=0.5" if len(tracks) > 1 else "")
                            ):
                                with ui.item_section():
                                    ui.item_label(str(chapter.get("title") or "Chapter"))
                                with ui.item_section().props("side"):
                                    ui.label(clock(start)).classes("text-caption")

    @staticmethod
    def _name(track: BookFile) -> str:
        return track.name.rsplit("/", 1)[-1]

    def _js(self, code: str) -> None:
        ui.run_javascript(f"(() => {{ const a = getHtmlElement({self.audio.id}); {code} }})()")

    def skip(self, seconds: int) -> None:
        self._js(
            f"a.currentTime = Math.max(0, Math.min((a.duration || Infinity) - 0.1, "
            f"a.currentTime + ({seconds})));"
        )

    def speed(self, rate: float) -> None:
        self._js(
            f"a.playbackRate = {json.dumps(rate)}; a.defaultPlaybackRate = {json.dumps(rate)};"
        )

    def go(self, track: BookFile, start: float) -> None:
        """Play `track` from `start` seconds. The source is switched in the browser only (so a
        later redraw can't reload it and lose the position)."""
        self.current = track
        self.title.text = self._name(track)
        url = json.dumps(file_url(self.book.id, track.id))
        self._js(
            "const rate = a.playbackRate; "
            f"const go = () => {{ a.currentTime = {json.dumps(start)}; a.playbackRate = rate; "
            "a.play(); }; "
            f"const url = (window.path_prefix || '') + {url}; "
            "if (a.getAttribute('src') !== url) { a.setAttribute('src', url); a.load(); "
            "a.addEventListener('loadedmetadata', go, { once: true }); } "
            "else if (a.readyState >= 1) go(); "
            "else a.addEventListener('loadedmetadata', go, { once: true });"
        )
