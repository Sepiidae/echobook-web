"""Discover: search and browse the public-domain catalogs the server offers (Project Gutenberg,
Standard Ebooks, LibriVox), read about a book, and add it to a library. The server downloads it,
and it then waits in Review like an upload. Administrators turn catalogs on and off under
Admin → Catalogs.

Covers come through this server's `/media/catalogs/.../cover` route (see `media.py`), which uses
the signed-in session's own token.

The cards use the library grid's classes from the theme (`eb-grid`, `eb-card`, `eb-cover`, see
`static/theme.css`), so they look and size like every other book card.
"""

from __future__ import annotations

import uuid
from dataclasses import dataclass, field
from typing import Any

from fastapi.responses import RedirectResponse
from nicegui import background_tasks, ui

from ..api import (
    ApiError,
    Catalog,
    CatalogAdded,
    CatalogEntry,
    CatalogFormat,
    EchoBookApi,
    Repo,
    SignInRequired,
)
from ..config import Settings
from ..events import EventFeed
from ..media import catalog_cover_url
from ..shell import (
    Page,
    fetch,
    human_bytes,
    icon_button,
    modal,
    no_access,
    notify_error,
    refresh_badges,
    section,
    shell,
    to_sign_in,
)
from .jobs import follow, when
from .widgets import duration, guarded, writable

KIND_WORDS = {"ebook": ("Ebook", "menu_book"), "audiobook": ("Audiobook", "headphones")}
# Errors from "add to library", and what they mean to the person adding.
ADD_ERRORS = {
    403: "You can't add books to that repository",
    404: "That repository or book can't be found",
    413: "There isn't enough space left",
    422: "That format can't be added",
}
SHOWN_SUBJECTS = 12


def _attr(text: str) -> str:
    return text.replace('"', "'")


def is_web_link(url: str | None) -> bool:
    return bool(url) and str(url).lower().startswith(("https://", "http://"))


def initials(title: str) -> str:
    words = [w for w in title.split() if w[:1].isalnum()]
    return "".join(w[0] for w in words[:2]).upper() or "?"


def format_label(item: CatalogFormat) -> str:
    """ "EPUB3 (with images) · EPUB · 1.2 MB"."""
    kind = item.extension.lstrip(".").upper() or item.media_type
    parts = [item.title] if item.title else []
    if not item.title or kind.lower() not in item.title.lower():
        parts.append(kind)
    if item.size:
        parts.append(human_bytes(item.size))
    return " · ".join(parts)


def listening_time(seconds: int | None) -> str:
    return duration(seconds * 1000) if seconds else ""


def byline(entry: CatalogEntry) -> str:
    return ", ".join(entry.authors)


def cover_box(entry: CatalogEntry, *, kind_badge: bool = False) -> None:
    """The cover, over a placeholder of the same shape (shown if there is none, or it fails)."""
    with ui.element("div").classes("eb-cover eb-square").props('aria-hidden="true"'):
        ui.label(initials(entry.title)).classes("eb-initials")
        src = catalog_cover_url(entry.cover)
        if src:
            image = ui.element("img").props(f'src="{src}" alt="" loading="lazy" decoding="async"')
            image.on("error", js_handler="(e) => { e.target.style.display = 'none'; }")
        if kind_badge and entry.kind == "audiobook":
            words, icon = KIND_WORDS["audiobook"]
            with ui.element("span").classes("eb-kind"):
                ui.icon(icon, size="14px")
                ui.label(words)


def card(entry: CatalogEntry, on_open: Any) -> ui.element:
    """One book: a button (keyboard and screen reader friendly) that opens its details. Every
    card has the same size: cover, one line of title and one of authors."""
    words = KIND_WORDS.get(entry.kind, ("", ""))[0]
    label = f"{entry.title}, {byline(entry) or 'unknown author'}, {words.lower()}"
    tile = (
        ui.element("div")
        .classes("eb-card")
        .props(
            f'role="button" tabindex="0" aria-label="{_attr(label)}" title="{_attr(entry.title)}"'
        )
        .mark(f"entry-{entry.catalog}-{entry.id}")
    )
    tile.on("click", on_open)
    tile.on("keydown.enter", on_open)
    tile.on("keydown.space.prevent", on_open)
    with tile:
        cover_box(entry, kind_badge=True)
        ui.label(entry.title).classes("eb-card-title eb-ellipsis")
        ui.label(byline(entry) or "\u00a0").classes("eb-card-sub eb-ellipsis")
    return tile


# -- the entry dialog ----------------------------------------------------------------------------


def _fact(name: str, value: str) -> None:
    with ui.row().classes("items-baseline gap-2 no-wrap"):
        ui.label(name).classes("text-caption").style("min-width: 88px")
        ui.label(value).classes("col")


def add_error_text(exc: ApiError) -> str:
    lead = ADD_ERRORS.get(exc.status)
    return f"{lead}: {exc.message}" if lead else exc.message


async def open_entry(
    api: EchoBookApi, catalog: Catalog | None, found: CatalogEntry, repos: list[Repo]
) -> None:
    """The book's details (fetched afresh: search results may lack formats), and "Add to
    library"."""
    with (
        modal() as dialog,
        ui.card()
        .classes("w-full eb-catalog-entry")
        .style("max-width: 720px")
        .props(f'role="dialog" aria-label="{_attr(found.title)}"')
        .mark("entry-dialog"),
    ):
        with ui.row().classes("w-full items-center no-wrap"):
            ui.label(found.title).classes("text-h6 col").props('role="heading" aria-level="2"')
            icon_button("close", "Close", dialog.close)
        body = ui.column().classes("w-full gap-3")
        with body:
            ui.spinner(size="lg").props('aria-label="Loading"')
    dialog.open()

    entry = await guarded(api.catalog_entry(found.catalog, found.id))
    body.clear()
    with body:
        if isinstance(entry, ApiError):
            if not isinstance(entry, SignInRequired):
                with ui.row().classes("items-center no-wrap"):
                    ui.icon("error").props('aria-hidden="true"')
                    ui.label(entry.message).mark("entry-error")
            entry = found  # still show what the search had
        _details(entry, catalog)
        _add_form(api, entry, repos)


def _details(entry: CatalogEntry, catalog: Catalog | None) -> None:
    words, icon = KIND_WORDS.get(entry.kind, ("Book", "menu_book"))
    with ui.element("div").classes("eb-entry-head w-full"):
        cover_box(entry)
        with ui.column().classes("gap-1"):
            with ui.row().classes("items-center gap-1"):
                ui.icon(icon).props('aria-hidden="true"')
                ui.label(words).classes("text-caption")
            if entry.authors:
                _fact("By", ", ".join(entry.authors))
            if entry.narrators:
                _fact("Read by", ", ".join(entry.narrators))
            if entry.duration_seconds:
                _fact("Length", listening_time(entry.duration_seconds))
            if entry.language:
                _fact("Language", entry.language)
            if catalog is not None:
                _fact("From", catalog.name)
    if entry.description:
        ui.label(entry.description).classes("eb-description").mark("entry-description")
    if entry.subjects:
        with ui.row().classes("gap-1"):
            for subject in entry.subjects[:SHOWN_SUBJECTS]:
                ui.chip(subject).props("dense outline")
    related = [u for u in entry.related_urls if is_web_link(u)]
    if related:
        ui.label("Read the text" if entry.kind == "audiobook" else "Related").classes(
            "text-subtitle2"
        )
        for url in related:
            ui.link(url, url, new_tab=True).props('rel="noopener noreferrer"').classes("text-body2")
    with ui.column().classes("gap-0"):
        if entry.rights:
            _fact("Rights", entry.rights)
        if is_web_link(entry.source_url):
            name = catalog.name if catalog else "the catalog's site"
            with ui.row().classes("items-center gap-1"):
                ui.icon("open_in_new", size="18px").props('aria-hidden="true"')
                ui.link(f"View on {name}", entry.source_url or "", new_tab=True).props(
                    'rel="noopener noreferrer"'
                ).mark("entry-source")


def _add_form(api: EchoBookApi, entry: CatalogEntry, repos: list[Repo]) -> None:
    ui.separator()
    targets = writable(repos)
    if not targets:
        with ui.row().classes("items-center no-wrap"):
            ui.icon("lock").props('aria-hidden="true"')
            ui.label("You can't add books to any repository yet.")
            ui.link("Repositories", "/repos")
        return
    options = {f.url: format_label(f) for f in entry.formats}
    with ui.column().classes("w-full gap-2"):
        if options:
            chosen = (
                ui.select(options, value=next(iter(options)), label="Format")
                .classes("w-full")
                .mark("entry-format")
            )
        else:
            chosen = None
            ui.label("The catalog lists no format to download for this book.").mark(
                "entry-no-format"
            )
        repo = (
            ui.select(
                {str(r.id): r.name for r in targets}, value=str(targets[0].id), label="Repository"
            )
            .classes("w-full")
            .mark("entry-repo")
        )
        problem = ui.label("").classes("text-negative").props('role="alert"').mark("add-error")
        problem.set_visibility(False)
        outcome = ui.column().classes("w-full gap-1")

        async def add() -> None:
            button.disable()
            problem.set_visibility(False)
            url = str(chosen.value) if chosen is not None and chosen.value else None
            result = await guarded(
                api.catalog_add(entry.catalog, entry.id, uuid.UUID(str(repo.value)), url)
            )
            if isinstance(result, SignInRequired):
                return
            if isinstance(result, ApiError):
                text = add_error_text(result)
                problem.text = f"Not added. {text}"
                problem.set_visibility(True)
                ui.notify(text, type="negative", multi_line=True, close_button="Dismiss")
                button.enable()
                return
            chosen_repo = next((r for r in targets if str(r.id) == str(repo.value)), None)
            Arrival(api, outcome, result, auto=bool(chosen_repo and chosen_repo.auto_approve))
            button.set_text("Add again")
            button.enable()

        with ui.row().classes("w-full justify-end"):
            button = (
                ui.button("Add to library", icon="library_add", on_click=add)
                .props("color=primary unelevated")
                .mark("entry-add")
            )
            if chosen is None:
                button.disable()


# What happens after "Add to library": said plainly, then followed until the book is waiting in
# Review (with a button to it) or in the library. A user once took a book waiting in Review for
# one that had vanished.
SETTLED = ("needs_review", "done", "failed", "rejected")


def next_steps(auto: bool) -> str:
    if auto:
        return (
            "Downloading… then it will appear in the library shortly (unless it needs a look: "
            "then it waits in Review)."
        )
    return "Downloading… then it will wait in Review before it appears in the library."


class Arrival:
    """Follows one added book (its ingest item) over the jobs event stream: every change to the
    user's jobs (the download, then identify, then organise) reads the item again."""

    def __init__(
        self, api: EchoBookApi, outcome: ui.column, added: CatalogAdded, *, auto: bool
    ) -> None:
        self.api = api
        self.added = added
        self.auto = auto
        self.status = ""
        self.book_id: uuid.UUID | None = None
        self.error = ""
        self.settled = False
        self.client = ui.context.client
        ui.notify(next_steps(auto), type="positive", multi_line=True)
        outcome.clear()
        with outcome:
            self.box = (
                ui.column()
                .classes("w-full gap-1")
                .props('role="status" aria-live="polite"')
                .mark("added")
            )
        self.draw()
        self.feed = EventFeed(api.job_events, self._changed, on_open=self._changed)
        follow(self.client, self.feed)

    async def _changed(self, _: object = None) -> None:
        if self.settled:
            return
        try:
            item = await self.api.ingest_item(self.added.item_id)
        except ApiError:
            return
        if item.status == self.status:
            return
        self.status = item.status
        self.book_id = item.book_id
        self.error = item.error
        self.settled = item.status in SETTLED
        with self.client:
            self.draw()
            if item.status in ("needs_review", "done"):
                await refresh_badges(self.api, self.client)
            if item.status == "needs_review":
                ui.notify("It's waiting in Review", type="info")
            elif item.status == "done":
                ui.notify("It's in the library", type="positive")
        if self.settled:
            # Last, with nothing left to await here: stopping cancels the feed's task, which is
            # the one running this handler.
            background_tasks.create(self.feed.stop(), name="stop following an added book")

    def draw(self) -> None:
        added, status = self.added, self.status
        self.box.clear()
        with self.box:
            with ui.row().classes("items-center no-wrap gap-2"):
                if status in ("", "uploading", "identifying", "approved", "organizing"):
                    ui.spinner(size="sm").props('aria-hidden="true"')
                    if status in ("approved", "organizing"):
                        text = "Approved: adding it to the library…"
                    else:
                        text = next_steps(self.auto)
                        text = f"{format_label(added.format)}: {text[0].lower()}{text[1:]}"
                elif status == "needs_review":
                    ui.icon("fact_check", color="primary").props('aria-hidden="true"')
                    text = (
                        "Downloaded. It is waiting in Review: approve it to add it to the library."
                    )
                elif status == "done":
                    ui.icon("check_circle", color="positive").props('aria-hidden="true"')
                    text = "It is in the library."
                elif status == "rejected":
                    ui.icon("block").props('aria-hidden="true"')
                    text = "It was rejected in Review."
                else:
                    ui.icon("error", color="negative").props('aria-hidden="true"')
                    text = f"It couldn't be added: {self.error or 'the download failed'}."
                ui.label(text).classes("text-body2").mark("added-text")
            with ui.row().classes("items-center gap-3"):
                if status == "needs_review":
                    ui.button(
                        "Review it now",
                        icon="fact_check",
                        on_click=lambda: ui.navigate.to(f"/review/{added.item_id}"),
                    ).props("unelevated color=primary").mark("review-now")
                elif status == "done" and self.book_id:
                    ui.link("Open the book", f"/books/{self.book_id}").mark("added-book")
                ui.link("Follow it in Jobs", f"/jobs/{added.job_id}").mark("added-job")


# -- the page ------------------------------------------------------------------------------------


@dataclass
class Results:
    """What the grid is showing, so "Load more" carries on and stale answers are dropped."""

    slug: str = ""
    q: str = ""
    page: int = 1
    generation: int = 0
    shown: set[tuple[str, str]] = field(default_factory=set)


def retry_seconds(exc: ApiError) -> int:
    return max(5, min(exc.retry_after or 30, 60))


def register(settings: Settings) -> None:
    @ui.page("/discover")
    async def discover_page(catalog: str = "", q: str = "") -> RedirectResponse | None:
        page = await shell(settings, "Discover")
        if not isinstance(page, Page):
            return page
        api, me = page.api, page.me
        listed = await fetch(api.catalogs())
        repos = await fetch(api.repos()) or []
        catalogs = [c for c in listed or [] if c.enabled]
        by_slug = {c.slug: c for c in catalogs}

        with ui.column().classes("w-full q-pa-md gap-4 eb-discover"):
            with ui.row().classes("w-full items-center gap-2 no-wrap"):
                ui.label("Discover").classes("text-h5 col").props('role="heading" aria-level="1"')
                if me.is_admin:
                    icon_button(
                        "settings", "Catalog settings", lambda: ui.navigate.to("/admin/catalogs")
                    ).mark("catalog-settings")
            ui.label(
                "Free and public-domain books and audiobooks. Add one to a library and EchoBook "
                "downloads it for you; it then waits in Review like an upload."
            ).classes("text-body2")
            if not catalogs:
                with ui.card().classes("w-full").mark("no-catalogs"):
                    ui.label("No catalogs are turned on.")
                    if me.is_admin:
                        ui.link("Turn some on in Admin → Catalogs", "/admin/catalogs")
                    else:
                        ui.label("An administrator can turn them on.").classes("text-caption")
                return None

            state = Results(slug=catalog if catalog in by_slug else catalogs[0].slug, q=q)
            with ui.row().classes("w-full items-end gap-2"):
                picker = (
                    ui.select({c.slug: c.name for c in catalogs}, value=state.slug, label="Catalog")
                    .classes("col-12 col-sm-4")
                    .mark("catalog")
                )
                search = (
                    ui.input("Search titles, authors and subjects", value=q)
                    .classes("col")
                    .props("clearable type=search")
                    .mark("search")
                )
                icon_button("search", "Search", lambda: run()).mark("search-button")
            about = ui.label("").classes("text-caption").mark("catalog-note")
            status = ui.column().classes("w-full").props('aria-live="polite"')
            grid = (
                ui.element("div").classes("eb-grid").props('role="list" aria-label="Books"')
            ).mark("results")
            more_row = ui.row().classes("w-full justify-center")

            def describe() -> None:
                chosen = by_slug[state.slug]
                kinds = " and ".join(KIND_WORDS[k][0].lower() + "s" for k in chosen.kinds)
                text = f"{chosen.name}: {kinds}."
                if chosen.note:
                    text += f" {chosen.note}"
                about.text = text

            async def load(reset: bool) -> None:
                if reset:
                    state.generation += 1
                    state.page = 1
                    state.shown.clear()
                    grid.clear()
                generation = state.generation
                more_row.clear()
                status.clear()
                chosen = by_slug[state.slug]
                if not state.q and not chosen.browsable:
                    with status:
                        ui.label(f"Search {chosen.name} for a title, author or subject.")
                    return
                with status:
                    ui.spinner(size="md").props('aria-label="Loading"')
                try:
                    found = await api.catalog_search(state.slug, state.q, state.page)
                except SignInRequired:
                    to_sign_in()
                    return
                except ApiError as exc:
                    if generation == state.generation:
                        failed(exc)
                    return
                if generation != state.generation:
                    return  # another search has started since
                status.clear()
                with grid:
                    for entry in found.entries:
                        key = (entry.catalog, entry.id)
                        if key in state.shown:
                            continue
                        state.shown.add(key)
                        with ui.element("div").props('role="listitem"'):
                            card(entry, lambda e=entry: open_entry(api, chosen, e, repos))
                with status:
                    if not state.shown:
                        ui.label("No books found.").mark("no-results")
                    elif found.total is not None:
                        ui.label(f"{found.total} books").classes("text-caption")
                if found.has_more:
                    with more_row:
                        ui.button("Load more", on_click=next_page).props("outline").mark(
                            "load-more"
                        )

            def failed(exc: ApiError) -> None:
                status.clear()
                with status, ui.card().classes("w-full"):
                    if exc.status == 503:
                        wait = retry_seconds(exc)
                        with ui.row().classes("items-center no-wrap").mark("preparing"):
                            ui.spinner(size="md").props('aria-hidden="true"')
                            with ui.column().classes("gap-0"):
                                ui.label("Preparing the catalog").classes("text-subtitle1")
                                ui.label(
                                    f"{exc.message}. This page tries again in {wait} seconds."
                                ).classes("text-body2")
                        ui.timer(wait, lambda: load(False), once=True)
                    else:
                        with ui.row().classes("items-center no-wrap").mark("search-error"):
                            ui.icon("error").props('aria-hidden="true"')
                            ui.label(exc.message)
                    ui.button("Try again now", on_click=lambda: load(False)).props("flat")

            async def next_page() -> None:
                state.page += 1
                await load(False)

            async def run() -> None:
                state.slug = str(picker.value)
                state.q = (search.value or "").strip()
                describe()
                await load(True)

            picker.on_value_change(run)
            search.on("keydown.enter", run)
            search.on("clear", run)
            describe()
            await load(True)
        return None

    @ui.page("/admin/catalogs")
    async def catalog_settings_page() -> RedirectResponse | None:
        page = await shell(settings, "Catalogs")
        if not isinstance(page, Page):
            return page
        if not page.me.is_admin:
            no_access("Only administrators can manage catalogs.")
            return None
        await _settings_view(page.api)
        return None


async def _settings_view(api: EchoBookApi) -> None:
    current = await fetch(api.catalog_settings())
    listed = await fetch(api.catalogs()) or []
    if current is None:
        return
    names = {c.slug: c for c in listed}

    with ui.column().classes("w-full q-pa-md gap-4"):
        with section("Catalogs"):
            ui.label("Turned-on catalogs appear on Discover for everyone signed in.").classes(
                "text-body2"
            )
            for slug, on in current.enabled.items():
                known = names.get(slug)
                with ui.row().classes("w-full items-center no-wrap"):
                    switch = ui.switch(known.name if known else slug, value=on).mark(
                        f"enable-{slug}"
                    )
                    switch.props(f'aria-label="{_attr(known.name if known else slug)}"')
                    if known and is_web_link(known.homepage):
                        ui.link("Website", known.homepage, new_tab=True).props(
                            'rel="noopener noreferrer"'
                        ).classes("text-caption")

                    async def toggle(
                        event: Any, slug: str = slug, switch: ui.switch = switch
                    ) -> None:
                        changed = await fetch(
                            api.update_catalog_settings(enabled={slug: bool(event.value)})
                        )
                        if changed is None:
                            switch.set_value(not event.value)  # put it back: nothing changed
                            return
                        words = "on" if changed.enabled.get(slug) else "off"
                        ui.notify(f"{switch.text} is {words}", type="positive")

                    switch.on_value_change(toggle)

        with section("Standard Ebooks Patrons Circle"):
            ui.label(
                "Without it, only Standard Ebooks' newest releases can be found. The address is "
                "kept sealed on the server and never shown again."
            ).classes("text-body2")
            state = ui.label("").mark("patron-state")
            email = (
                ui.input("Patrons Circle email address")
                .props("type=email autocomplete=off")
                .classes("w-full")
                .mark("patron-email")
            )
            with ui.row().classes("justify-end w-full"):
                remove = ui.button("Remove", on_click=lambda: save_patron(clear=True)).props(
                    "flat color=negative"
                )
                ui.button("Save", on_click=lambda: save_patron(clear=False)).props(
                    "color=primary unelevated"
                ).mark("patron-save")

            def show_patron(is_set: bool) -> None:
                state.text = "An address is set." if is_set else "No address is set."
                remove.set_visibility(is_set)

            async def save_patron(clear: bool) -> None:
                value = (email.value or "").strip()
                if not clear and not value:
                    ui.notify("Enter the address first", type="warning")
                    return
                changed = await fetch(
                    api.update_catalog_settings(patron_email=value or None, clear_patron=clear)
                )
                if changed is None:
                    return
                email.value = ""
                show_patron(changed.standard_ebooks_patron)
                ui.notify("Removed" if clear else "Saved", type="positive")

            show_patron(current.standard_ebooks_patron)

        with section("Project Gutenberg catalog"):
            index = current.gutenberg_index
            hours = current.gutenberg_refresh_hours
            ui.label(
                "EchoBook searches a copy of Project Gutenberg's catalog kept on the server. "
                + (
                    f"It is downloaded again every {hours:g} hours."
                    if hours
                    else "It is downloaded again only when you ask."
                )
            ).classes("text-body2")
            with ui.column().classes("gap-0").mark("gutenberg-index"):
                _fact("Updated", when(index.refreshed_at) or "Not downloaded yet")
                if index.books is not None:
                    _fact("Books", f"{index.books:,}")
                if index.error:
                    with ui.row().classes("items-center no-wrap"):
                        ui.icon("error").props('aria-hidden="true"')
                        ui.label(f"The last refresh failed: {index.error}")
            links = ui.row()

            async def refresh() -> None:
                job = await guarded(api.refresh_gutenberg())
                if isinstance(job, SignInRequired):
                    return
                if isinstance(job, ApiError):
                    if job.status == 409:
                        ui.notify(job.message, type="info")
                    else:
                        notify_error(job)
                    return
                ui.notify("The refresh has started", type="positive")
                links.clear()
                with links:
                    ui.link("Follow it in Jobs", f"/jobs/{job.id}").mark("refresh-job")

            with ui.row().classes("justify-end w-full"):
                ui.button("Refresh now", icon="refresh", on_click=refresh).props("outline").mark(
                    "gutenberg-refresh"
                )
