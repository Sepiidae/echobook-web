"""Review: what the server found in each upload, to correct and approve (or reject).

Several people may review the same repo's items. Approving is first come, first served: the
server answers 409 to the second approver, and the page then says who won and what happened.
"""

from __future__ import annotations

import uuid
from typing import Any

from fastapi.responses import RedirectResponse
from nicegui import ui

from ..api import (
    ApiError,
    Book,
    BookMetadata,
    EchoBookApi,
    IngestItemDetail,
    JobDetail,
    SignInRequired,
)
from ..config import Settings
from ..shell import (
    Page,
    confirm,
    fetch,
    human_bytes,
    modal,
    notify_error,
    section,
    shell,
)
from .widgets import (
    JobWatch,
    MetadataForm,
    confidence_chip,
    cover,
    guarded,
    people_text,
    poll_until,
    writable,
)

PAGE_SIZE = 20
REASONS = {
    "same_file": "the same file",
    "same_isbn": "the same ISBN",
    "same_title_and_author": "the same title and author",
}
STATUS_WORDS = {
    "uploading": "still uploading",
    "identifying": "being read",
    "needs_review": "waiting for review",
    "approved": "approved",
    "organizing": "being added to the library",
    "done": "in the library",
    "failed": "failed",
    "rejected": "rejected",
}


def _names(people: Any) -> str:
    if not isinstance(people, list):
        return ""
    return ", ".join(str(p.get("name", "")) for p in people if isinstance(p, dict))


def detected_rows(detected: dict[str, Any] | None) -> list[tuple[str, str, str]]:
    """(field, value, source) for what identify found."""
    if not detected:
        return []
    sources = detected.get("sources") or {}

    def source(*names: str) -> str:
        for name in names:
            info = sources.get(name)
            if isinstance(info, dict) and info.get("source"):
                confidence = info.get("confidence")
                tail = (
                    f" ({round(confidence * 100)}%)" if isinstance(confidence, int | float) else ""
                )
                return f"{info['source']}{tail}"
        return ""

    series = detected.get("series") or ""
    if series and detected.get("series_index") is not None:
        series = f"{series} #{detected['series_index']:g}"
    identifiers = detected.get("identifiers") or {}
    rows = [
        ("Title", detected.get("title") or "", source("title")),
        ("Subtitle", detected.get("subtitle") or "", source("subtitle")),
        ("Authors", _names(detected.get("authors")), source("authors")),
        ("Narrators", _names(detected.get("narrators")), source("narrators")),
        ("Series", series, source("series")),
        ("Language", detected.get("language") or "", source("language")),
        ("Publisher", detected.get("publisher") or "", source("publisher")),
        ("Published", detected.get("date") or "", source("date")),
        (
            "Identifiers",
            ", ".join(f"{k}: {v}" for k, v in identifiers.items())
            if isinstance(identifiers, dict)
            else "",
            source("identifiers"),
        ),
        ("Format", str(detected.get("format") or ""), ""),
    ]
    return [row for row in rows if row[1]]


def register(settings: Settings) -> None:
    @ui.page("/review")
    async def queue_page(repo: str = "", page_number: int = 1) -> RedirectResponse | None:
        page = await shell(settings, "Review")
        if not isinstance(page, Page):
            return page
        api = page.api
        repos = await fetch(api.repos())
        if repos is None:
            return None
        targets = writable(repos)
        names = {r.id: r.name for r in repos}
        options = {"": "All repositories"} | {str(r.id): r.name for r in targets}
        state: dict[str, Any] = {
            "repo": repo if repo in options else "",
            "page": max(1, page_number),
        }

        with ui.column().classes("w-full q-pa-md gap-4"):
            with ui.row().classes("w-full items-center"):
                ui.label("Review").classes("text-h5")
                ui.space()
                choose = (
                    ui.select(options, value=state["repo"], label="Repository")
                    .classes("w-64")
                    .mark("review-repo")
                )
            ui.label(
                "Check what was found in each upload, correct it, and approve it into the library."
            ).classes("text-caption")

            @ui.refreshable
            async def listing() -> None:
                repo_id = uuid.UUID(state["repo"]) if state["repo"] else None
                offset = (state["page"] - 1) * PAGE_SIZE
                result = await fetch(
                    api.ingest_items(
                        repo_id=repo_id, status="needs_review", limit=PAGE_SIZE, offset=offset
                    )
                )
                if result is None:
                    return
                if not result.items:
                    ui.label("Nothing is waiting for review.")
                    return
                ui.label(f"{result.total} waiting").classes("text-caption")
                with ui.column().classes("w-full gap-2").props('role="list"'):
                    for item in result.items:
                        proposed = item.proposed
                        title = proposed.title if proposed and proposed.title else item.name
                        with (
                            ui.card()
                            .classes("w-full")
                            .props('role="listitem"')
                            .mark(f"review-item-{item.id}"),
                            ui.row().classes("w-full items-start no-wrap gap-4"),
                        ):
                            cover(
                                f"/media/ingest/{item.id}/cover" if item.has_cover else None,
                                title,
                                width="72px",
                            )
                            with ui.column().classes("col gap-1"):
                                ui.link(title, f"/review/{item.id}").classes("text-subtitle1")
                                if proposed:
                                    authors = people_text(proposed.contributors)
                                    if authors:
                                        ui.label(authors).classes("text-body2")
                                ui.label(
                                    f"{item.name} · {human_bytes(item.total_size)} · "
                                    f"{names.get(item.repo_id, '')}"
                                ).classes("text-caption")
                                with ui.row().classes("gap-1"):
                                    confidence_chip(item.confidence)
                                    if item.duplicates:
                                        ui.chip(
                                            "Possible duplicate",
                                            icon="warning",
                                            color="warning",
                                            text_color="black",
                                        ).props("dense square")
                pages = (result.total + PAGE_SIZE - 1) // PAGE_SIZE
                if pages > 1:
                    ui.pagination(
                        1, pages, direction_links=True, value=state["page"], on_change=turn
                    ).props('aria-label="Pages"')

            async def turn(event: Any) -> None:
                state["page"] = int(event.value)
                listing.refresh()

            async def switch(event: Any) -> None:
                state["repo"] = str(event.value or "")
                state["page"] = 1
                listing.refresh()

            choose.on_value_change(switch)
            await listing()
        return None

    @ui.page("/review/{item_id}")
    async def item_page(item_id: str) -> RedirectResponse | None:
        page = await shell(settings, "Review")
        if not isinstance(page, Page):
            return page
        api = page.api
        try:
            key = uuid.UUID(item_id)
        except ValueError:
            ui.label("There is no such upload.")
            return None
        item = await fetch(api.ingest_item(key))
        if item is None:
            with ui.column().classes("q-pa-md"):
                ui.label("This upload doesn't exist, or you can't review it.")
                ui.link("Review queue", "/review")
            return None
        ReviewView(api, item).build()
        return None


class ReviewView:
    def __init__(self, api: EchoBookApi, item: IngestItemDetail) -> None:
        self.api = api
        self.item = item
        self.form: MetadataForm | None = None

    def build(self) -> None:
        item = self.item
        proposed = item.proposed
        title = proposed.title if proposed and proposed.title else item.name
        with ui.column().classes("w-full q-pa-md gap-4") as self.area:
            ui.link("Review queue", "/review").props('aria-label="Back to the review queue"')
            with ui.row().classes("w-full items-start gap-4"):
                cover(
                    f"/media/ingest/{item.id}/cover" if item.has_cover else None,
                    title,
                    width="160px",
                )
                with ui.column().classes("col gap-1"):
                    ui.label(title).classes("text-h5")
                    ui.label(item.name).classes("text-caption")
                    with ui.row().classes("gap-1"):
                        confidence_chip(item.confidence)
                    self.status = (
                        ui.label(f"This upload is {STATUS_WORDS.get(item.status, item.status)}.")
                        .props('aria-live="polite"')
                        .mark("item-status")
                    )
            if item.duplicates:
                with (
                    ui.card().classes("w-full bg-warning text-black").mark("duplicates"),
                    ui.column().classes("gap-1"),
                ):
                    with ui.row().classes("items-center gap-2"):
                        ui.icon("warning").props('aria-hidden="true"')
                        ui.label("This may already be in the library").classes("text-subtitle1")
                    for dup in item.duplicates:
                        reasons = ", ".join(REASONS.get(r, r) for r in dup.reasons)
                        with ui.row().classes("items-center gap-2"):
                            ui.link(dup.title, f"/books/{dup.book_id}")
                            ui.label(f"({reasons})").classes("text-caption")
            with section("Files"), ui.list().props("dense separator").classes("w-full"):
                for f in item.files:
                    with ui.item(), ui.item_section():
                        ui.item_label(f.path)
                        extra = " · ".join(
                            part
                            for part in (f.format or "", f.role or "", human_bytes(f.size))
                            if part
                        )
                        ui.item_label(extra).props("caption")
            rows = detected_rows(item.detected)
            warnings = (item.detected or {}).get("warnings") or []
            if rows or warnings:
                with section("What the server found"):
                    if rows:
                        ui.table(
                            columns=[
                                {
                                    "name": "field",
                                    "label": "Field",
                                    "field": "field",
                                    "align": "left",
                                },
                                {
                                    "name": "value",
                                    "label": "Found",
                                    "field": "value",
                                    "align": "left",
                                },
                                {
                                    "name": "source",
                                    "label": "From",
                                    "field": "source",
                                    "align": "left",
                                },
                            ],
                            rows=[{"field": f, "value": v, "source": s} for f, v, s in rows],
                            row_key="field",
                        ).props("flat dense wrap-cells").classes("w-full")
                    for warning in warnings:
                        ui.label(str(warning)).classes("text-caption")
            self.body = ui.column().classes("w-full gap-4")
        self.draw_body()

    def draw_body(self) -> None:
        self.body.clear()
        item = self.item
        with self.body:
            if item.status != "needs_review":
                self.finished_view()
                return
            with section("Proposed metadata"):
                self.form = MetadataForm(item.proposed or BookMetadata(title=item.name))
                with ui.row().classes("w-full justify-end gap-2 q-mt-md"):
                    ui.button("Reject", icon="block", on_click=self.reject).props(
                        "flat color=negative"
                    ).mark("reject")
                    ui.button("Save changes", icon="save", on_click=self.save).props("flat").mark(
                        "save-proposal"
                    )
                    ui.button(
                        "Add to an existing book", icon="library_add", on_click=self.pick_book
                    ).props("outline").mark("approve-into")
                    ui.button("Approve", icon="check", on_click=lambda: self.approve()).mark(
                        "approve"
                    )

    def finished_view(self) -> None:
        item = self.item
        self.status.text = f"This upload is {STATUS_WORDS.get(item.status, item.status)}."
        if item.status == "failed" and item.error:
            ui.label(item.error).classes("text-negative")
        if item.book_id and item.status == "done":
            ui.link("Open the book", f"/books/{item.book_id}").mark("open-book")

    # actions --------------------------------------------------------------------------------

    async def save(self) -> None:
        if self.form is None:
            return
        with self.area:
            updated = await guarded(self.api.edit_proposal(self.item.id, self.form.value()))
            if isinstance(updated, ApiError):
                await self.refused(updated)
                return
            self.item = updated
            ui.notify("Changes saved", type="positive")

    async def approve(self, book: Book | None = None) -> None:
        if self.form is None:
            return
        proposed = self.form.value()
        with self.area:
            if not proposed.title and book is None:
                ui.notify("Give the book a title", type="warning")
                return
            result = await guarded(
                self.api.approve(
                    self.item.id,
                    proposed=proposed,
                    book_id=book.id if book is not None else None,
                )
            )
            if isinstance(result, ApiError):
                await self.refused(result)
                return
            ui.notify(f"Approved into {book.title}" if book else "Approved", type="positive")
        self.item = result
        self.form = None
        self.body.clear()
        self.status.text = "Approved. Adding it to the library…"
        with self.body:
            if result.job_id is not None:
                JobWatch(self.api, result.job_id, "Adding to the library", self.organised)
            else:
                await self.organised(None)

    async def organised(self, job: JobDetail | None) -> None:
        async def check() -> bool:
            item = await guarded(self.api.ingest_item(self.item.id))
            if isinstance(item, ApiError):
                return True
            self.item = item
            return item.status not in ("approved", "organizing")

        if job is None:  # the job is the uploader's: watch the item instead
            await poll_until(check)
        else:
            await check()
        with self.body:
            self.finished_view()

    async def refused(self, exc: ApiError) -> None:
        """Show why the server refused. A 409 means the item moved on (someone else reviewed
        it): say so and show where it is now."""
        if isinstance(exc, SignInRequired):
            return
        if exc.status != 409:
            notify_error(exc)
            return
        fresh = await guarded(self.api.ingest_item(self.item.id))
        if isinstance(fresh, ApiError):
            notify_error(exc)
            return
        self.item = fresh
        words = STATUS_WORDS.get(fresh.status, fresh.status)
        ui.notify(
            f"Someone else got there first: this upload is now {words}.",
            type="warning",
            multi_line=True,
            close_button="OK",
        )
        self.draw_body()

    async def reject(self) -> None:
        with self.area:
            sure = await confirm(
                "Reject this upload? Its files are deleted from the server.", "Reject upload"
            )
            if not sure:
                return
            result = await guarded(self.api.reject(self.item.id))
            if isinstance(result, ApiError):
                await self.refused(result)
                return
            ui.notify("Rejected", type="positive")
        self.item = result
        self.form = None
        self.draw_body()

    def pick_book(self) -> None:
        """Search this repo's books and approve the upload's files into the one picked (an
        audiobook for an ebook already in the library, say)."""
        with self.area, modal() as dialog, ui.card().classes("w-full").style("max-width: 560px"):
            ui.label("Add these files to a book").classes("text-h6")
            query = (
                ui.input(
                    "Search the library",
                    value=self.form.value().title if self.form else "",
                )
                .classes("w-full")
                .mark("book-search")
            )
            results = ui.column().classes("w-full gap-1")

            async def search() -> None:
                found = await fetch(
                    self.api.books(self.item.repo_id, q=str(query.value or "") or None, limit=20)
                )
                results.clear()
                with results:
                    if found is None:
                        return
                    if not found.items:
                        ui.label("No books match.").classes("text-caption")
                    for book in found.items:
                        with ui.row().classes("w-full items-center no-wrap gap-2"):
                            with ui.column().classes("col gap-0"):
                                ui.label(book.title)
                                ui.label(
                                    " · ".join(
                                        p
                                        for p in (
                                            people_text(book.contributors),
                                            ", ".join(book.formats),
                                        )
                                        if p
                                    )
                                ).classes("text-caption")
                            ui.button("Choose", on_click=lambda b=book: choose(b)).props(
                                "flat dense"
                            ).mark(f"choose-{book.id}")

            async def choose(book: Book) -> None:
                dialog.close()
                await self.approve(book)

            query.on("keydown.enter", search)
            with ui.row().classes("w-full justify-end"):
                ui.button("Cancel", on_click=dialog.close).props("flat")
                ui.button("Search", icon="search", on_click=search).mark("search-books")
        dialog.open()
