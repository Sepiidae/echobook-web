"""The library: each repo's books (search, filters, sort, pages), its authors and series, and a
page per book with its files, Read and Listen (see `reader.py`), the audio player, bookmarks,
editing and deleting.

Covers, downloads and audio come through this server's `/media` routes (see `media.py`), which
use the signed-in session's own token."""

from __future__ import annotations

import uuid
from typing import Any

from fastapi.responses import RedirectResponse
from nicegui import ui

from ..api import (
    CONTRIBUTOR_ROLES,
    ApiError,
    Book,
    BookDetail,
    BookSort,
    EchoBookApi,
    Repo,
)
from ..config import Settings
from ..shell import (
    Page,
    choose_repo,
    confirm,
    fetch,
    human_bytes,
    icon_button,
    modal,
    section,
    shell,
    toolbar,
)
from .cards import book_tile, cover_url, grid, zoom_control
from .reader import BookPlayer, audio_files, readable_files
from .widgets import (
    FORMATS,
    ROLE_NAMES,
    JobWatch,
    MetadataForm,
    cover,
    duration,
    guarded,
    initials,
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


def _uuid(value: str | None) -> uuid.UUID | None:
    try:
        return uuid.UUID(value) if value else None
    except ValueError:
        return None


def file_url(book_id: uuid.UUID, file_id: uuid.UUID, *, download: bool = False) -> str:
    return f"/media/books/{book_id}/files/{file_id}" + ("?download=true" if download else "")


async def _repo(api: EchoBookApi, repo_id: str) -> Repo | None:
    key = _uuid(repo_id)
    repo = await fetch(api.repo(key)) if key else None
    if repo is None:
        with ui.column().classes("q-pa-md"):
            ui.label("This library doesn't exist, or it isn't shared with you.")
            ui.link("Library", "/")
    return repo


def book_row(book: Book) -> None:
    """One book in the list view: a row of fixed height, the text cut to one line each."""
    authors = people_text(book.contributors)
    series = ""
    if book.series:
        series = book.series.name + (
            f" #{book.series.index:g}" if book.series.index is not None else ""
        )
    with (
        ui.item(on_click=lambda: ui.navigate.to(f"/books/{book.id}"))
        .props(f'clickable role="listitem" aria-label="{book.title.replace(chr(34), chr(39))}"')
        .classes("eb-list-row")
        .mark(f"book-{book.id}")
    ):
        with ui.item_section().props("avatar"):
            cover(cover_url(book), book.title, width="48px", square=True)
        with ui.item_section():
            ui.item_label(book.title).classes("eb-ellipsis text-weight-medium")
            ui.item_label(
                " · ".join(p for p in (authors, series, duration(book.duration_ms)) if p)
            ).props("caption").classes("eb-ellipsis")
        with ui.item_section().props("side").classes("gt-xs"):
            ui.label(" · ".join(f.upper() for f in book.formats)).classes("text-caption")


def _overflow_menu(repo: Repo) -> None:
    """The ⋮ at the end of the toolbar strip."""
    more = icon_button("more_vert", "More", lambda: None).mark("more")
    with more, ui.menu().props("auto-close"):
        ui.menu_item("Upload books", lambda: ui.navigate.to("/upload"))
        ui.menu_item("Authors", lambda: ui.navigate.to(f"/library/{repo.id}/authors"))
        ui.menu_item("Series", lambda: ui.navigate.to(f"/library/{repo.id}/series"))
        ui.menu_item("Library settings", lambda: ui.navigate.to(f"/repos/{repo.id}"))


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
        page = await shell(settings, "Library", repo_id=repo_id)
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
        chip = "dense outlined rounded options-dense hide-bottom-space"

        with toolbar(repo.name):
            count = ui.label("").classes("text-caption").props('aria-live="polite"')
            ui.space()
            search = (
                ui.input(placeholder="Search titles and people", value=state["q"])
                .classes("eb-filter")
                .style("width: 220px; max-width: 100%")
                .props(f'{chip} clearable type=search aria-label="Search this library"')
                .mark("search")
            )
            layout = (
                ui.toggle({True: "Grid", False: "List"}, value=state["grid"])
                .props('dense no-caps rounded aria-label="Show as"')
                .mark("layout")
            )
            zoom_control()
            _overflow_menu(repo)
        with (
            ui.row()
            .classes("w-full items-center gap-2")
            .props('role="group" aria-label="Sort and filter"')
        ):
            order = (
                ui.select(SORTS, value=state["sort"], label="Sort")
                .props(chip)
                .classes("eb-filter-select")
                .mark("sort")
            )
            by_author = (
                ui.select(author_options, value=state["author"], label="Author")
                .props(chip)
                .classes("eb-filter-select")
                .mark("filter-author")
            )
            by_series = (
                ui.select(series_options, value=state["series"], label="Series")
                .props(chip)
                .classes("eb-filter-select")
                .mark("filter-series")
            )
            by_format = (
                ui.select(format_options, value=state["format"], label="Format")
                .props(chip)
                .classes("eb-filter-select")
                .mark("filter-format")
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
            count.text = f"{found.total} book{'s' if found.total != 1 else ''}"
            if not found.items:
                filtered = any(state[k] for k in ("q", "author", "series", "format"))
                ui.label("No books match." if filtered else "No books here yet. Upload some!").mark(
                    "no-books"
                )
                if not filtered:
                    ui.link("Upload", "/upload")
                return
            if state["grid"]:
                with grid("Books"):
                    for book in found.items:
                        book_tile(book)
            else:
                with ui.list().classes("w-full").props('separator role="list" aria-label="Books"'):
                    for book in found.items:
                        book_row(book)
            pages = (found.total + PAGE_SIZE - 1) // PAGE_SIZE
            if pages > 1:
                ui.pagination(
                    1,
                    pages,
                    direction_links=True,
                    value=state["page"],
                    on_change=turn,
                ).props('max-pages=5 aria-label="Pages"').classes("self-center").mark("pages")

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
        with search.add_slot("prepend"):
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
        page = await shell(settings, "Authors", repo_id=repo_id)
        if not isinstance(page, Page):
            return page
        api = page.api
        repo = await _repo(api, repo_id)
        if repo is None:
            return None
        state: dict[str, str] = {"role": role if role in CONTRIBUTOR_ROLES else ""}
        roles = {"": "Any role"} | {r: ROLE_NAMES[r] for r in CONTRIBUTOR_ROLES}
        with toolbar(f"{repo.name}: people"):
            ui.space()
            chooser = (
                ui.select(roles, value=state["role"], label="Role")
                .props("dense outlined rounded options-dense hide-bottom-space")
                .style("width: 160px")
            )
            _overflow_menu(repo)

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
                        .classes("eb-list-row")
                        .mark(f"author-{person.id}")
                    ):
                        with ui.item_section().props("avatar"):
                            ui.avatar(
                                initials(person.name), color="primary", text_color="white"
                            ).props('aria-hidden="true"')
                        with ui.item_section():
                            ui.item_label(person.name).classes("eb-ellipsis")
                            if person.sort_name and person.sort_name != person.name:
                                ui.item_label(person.sort_name).props("caption").classes(
                                    "eb-ellipsis"
                                )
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
        page = await shell(settings, "Series", repo_id=repo_id)
        if not isinstance(page, Page):
            return page
        api = page.api
        repo = await _repo(api, repo_id)
        if repo is None:
            return None
        found = await fetch(api.series(repo.id, limit=500))
        with toolbar(f"{repo.name}: series"):
            ui.space()
            _overflow_menu(repo)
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
                    .classes("eb-list-row")
                    .mark(f"series-{one.id}")
                ):
                    with ui.item_section().props("avatar"):
                        ui.icon("collections_bookmark", size="28px").classes("text-primary").props(
                            'aria-hidden="true"'
                        )
                    with ui.item_section():
                        ui.item_label(one.name).classes("eb-ellipsis")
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
        choose_repo(book.repo_id)
        repo = await fetch(api.repo(book.repo_id))
        permission = repo.my_permission if repo else "read"
        await BookView(api, book, permission).build()
        return None


class BookView:
    def __init__(self, api: EchoBookApi, book: BookDetail, permission: str) -> None:
        self.api = api
        self.book = book
        self.can_edit = permission in ("write", "manage")
        self.can_delete = permission == "manage"
        self.editing = False

    async def build(self) -> None:
        with ui.column().classes("w-full gap-4") as self.area:
            ui.link("Back to the library", f"/library/{self.book.repo_id}").classes("text-body2")
            self.info = ui.column().classes("w-full gap-4")
            self.jobs = ui.column().classes("w-full")
            self.draw()
            # Outside `info`, so redrawing after an edit doesn't stop what is playing.
            await BookPlayer(self.api, self.book).build()

    def draw(self) -> None:
        book = self.book
        self.info.clear()
        with self.info:
            with ui.element("div").classes("eb-book"):
                cover(cover_url(book, "original"), book.title, width="100%")
                with ui.column().classes("gap-2 min-w-0"):
                    ui.label(book.title).classes("eb-book-title").props(
                        'role="heading" aria-level="1"'
                    ).mark("book-title")
                    if book.subtitle:
                        ui.label(book.subtitle).classes("text-subtitle1 eb-muted")
                    for role in CONTRIBUTOR_ROLES:
                        people = [p for p in book.contributors if p.role == role]
                        if not people:
                            continue
                        with ui.row().classes("items-center gap-x-2 gap-y-0"):
                            ui.label(f"{ROLE_NAMES[role]}{'s' if len(people) > 1 else ''}").classes(
                                "eb-muted"
                            )
                            for person in people:
                                ui.link(person.name, f"/library/{book.repo_id}?author={person.id}")
                    if book.series:
                        with ui.row().classes("items-center gap-x-2 gap-y-0"):
                            ui.label("Series").classes("eb-muted")
                            index = (
                                f" #{book.series.index:g}" if book.series.index is not None else ""
                            )
                            ui.link(
                                f"{book.series.name}{index}",
                                f"/library/{book.repo_id}?series={book.series.id}&sort=series",
                            )
                    with ui.row().classes("gap-2 q-mt-sm"):
                        if readable_files(book):
                            ui.button(
                                "Read",
                                icon="menu_book",
                                on_click=lambda: ui.navigate.to(f"/read/{book.id}"),
                            ).mark("read")
                        if audio_files(book) or any(f.media_overlays for f in book.files):
                            ui.button(
                                "Listen",
                                icon="headphones",
                                on_click=lambda: ui.navigate.to(f"/read/{book.id}?mode=listen"),
                            ).props("outline").mark("listen")
                        if self.can_edit and any(f.format in ("epub", "pdf") for f in book.files):
                            ui.button(
                                "Create audiobook",
                                icon="record_voice_over",
                                on_click=lambda: ui.navigate.to(f"/books/{book.id}/audiobook"),
                            ).props("outline").mark("create-audiobook")
                        if self.can_edit:
                            ui.button("Edit", icon="edit", on_click=self.edit).props(
                                "outline"
                            ).mark("edit-book")
                        if self.can_delete:
                            ui.button("Delete", icon="delete", on_click=self.delete).props(
                                "flat color=negative"
                            ).mark("delete-book")
                    facts = [
                        ("Published", book.published),
                        ("Publisher", book.publisher),
                        ("Language", book.language),
                        ("Length", duration(book.duration_ms)),
                        ("Formats", " · ".join(f.upper() for f in book.formats)),
                        ("Status", None if book.status == "ready" else book.status),
                    ] + [(k.upper(), v) for k, v in book.identifiers.items()]
                    with ui.element("div").classes("eb-facts q-mt-sm text-body2").mark("facts"):
                        for name, value in facts:
                            if value:
                                ui.label(name)
                                ui.label(value)
                    if book.subjects:
                        with ui.row().classes("gap-1"):
                            for subject in book.subjects:
                                ui.chip(subject, color=None).props("dense").classes("eb-chip")
            if book.description:
                with section("Description"):
                    # Shown as text, never as HTML: descriptions come from uploaded files.
                    ui.label(book.description).classes("text-body1").style("white-space: pre-wrap")
            with section("Files"), ui.list().classes("w-full").props("separator").mark("files"):
                for f in book.files:
                    name = f.name.rsplit("/", 1)[-1]
                    length = duration(f.duration_ms) or (
                        f"{f.page_count} pages" if f.page_count else ""
                    )
                    with ui.item().classes("eb-file-row q-px-none").mark(f"file-{f.id}"):
                        with ui.item_section().props("avatar"):
                            ui.icon("headphones" if f.is_audio else "description").classes(
                                "text-primary"
                            ).props('aria-hidden="true"')
                        with ui.item_section():
                            ui.item_label(name).classes("eb-ellipsis").props(
                                f'title="{name.replace(chr(34), chr(39))}"'
                            )
                            ui.item_label(
                                " · ".join(
                                    p for p in (f.format.upper(), human_bytes(f.size), length) if p
                                )
                            ).props("caption")
                        with ui.item_section().props("side"):
                            label = name.replace('"', "")
                            download = ui.button(icon="download").props(
                                f'flat round dense aria-label="Download {label}"'
                                f' href="{file_url(book.id, f.id, download=True)}"'
                            )
                            with download:
                                ui.tooltip("Download")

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
