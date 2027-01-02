"""Review: what the server found in each upload, to correct and approve (or reject).

Several people may review the same repo's items. Approving is first come, first served: the
server answers 409 to the second approver, and the page then says who won and what happened.
"""

from __future__ import annotations

import uuid
from typing import Any

from fastapi.responses import RedirectResponse
from nicegui import ui
from nicegui.events import KeyEventArguments

from ..api import (
    FINISHED_JOB,
    ApiError,
    Book,
    BookMetadata,
    BulkOutcome,
    EchoBookApi,
    IngestItem,
    IngestItemDetail,
    Job,
    JobDetail,
    Repo,
    ServerEvent,
    SignInRequired,
)
from ..config import Settings
from ..events import EventFeed
from ..shell import (
    Page,
    confirm,
    fetch,
    human_bytes,
    icon_button,
    modal,
    notify_error,
    section,
    shell,
)
from .jobs import follow
from .widgets import (
    JobWatch,
    MetadataForm,
    _attr,
    confidence_chip,
    cover,
    guarded,
    people_text,
    writable,
)

PAGE_SIZE = 50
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
        repos = await fetch(page.api.repos())
        if repos is None:
            return None
        queue = ReviewQueue(page.api, repos, repo, page_number)
        await queue.build()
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


# -- the queue: a fast list for reviewing many uploads -------------------------------------------

HIGH_CONFIDENCE = 0.85  # what confidence_chip calls "High"
SORTS: dict[str, str] = {
    "created": "Oldest first",
    "-created": "Newest first",
    "confidence": "Lowest confidence first",
    "-confidence": "Highest confidence first",
    "name": "File name",
}
KEY_HINT = "Keys: j / k move · x select · a approve · e edit · Shift+A approve selected"
OUTCOME_WORDS = {
    "conflict": "already handled",
    "not_found": "no longer there",
    "skipped": "skipped: may be a duplicate",
    "error": "failed",
}


def _title(item: IngestItem) -> str:
    proposed = item.proposed
    return proposed.title if proposed and proposed.title else item.name


def _series(item: IngestItem) -> str:
    proposed = item.proposed
    if not proposed or not proposed.series:
        return ""
    if proposed.series_index is None:
        return proposed.series
    return f"{proposed.series} #{proposed.series_index:g}"


def _quick(item: IngestItem) -> bool:
    """High confidence and no possible duplicates: safe to approve without a look."""
    return (
        item.confidence is not None
        and item.confidence >= HIGH_CONFIDENCE
        and not (item.has_duplicates or item.duplicates)
    )


class BatchProgress:
    """One line for every organise job this page started ("Organising 37 of 100"), kept up to
    date from the jobs feed instead of one notification per book."""

    def __init__(self, api: EchoBookApi) -> None:
        self.api = api
        self.states: dict[uuid.UUID, str] = {}
        self.card = ui.card().classes("w-full").mark("batch-progress")
        self.card.props('role="status" aria-live="polite" aria-label="Adding to the library"')
        self.card.set_visibility(False)
        self.feed = EventFeed(api.job_events, self._event, on_open=self._open)
        self.following = False

    def add(self, job_ids: list[uuid.UUID]) -> None:
        for job_id in job_ids:
            self.states.setdefault(job_id, "queued")
        if not self.following:
            self.following = True
            follow(ui.context.client, self.feed)
        self.draw()

    async def _open(self, _: bool) -> None:
        """Connected: catch up on what finished before the stream was open."""
        jobs = await guarded(self.api.jobs(kind="ingest.organize", limit=500))
        if isinstance(jobs, ApiError):
            return
        for job in jobs:
            if job.id in self.states:
                self.states[job.id] = job.status
        self.draw()

    def _event(self, event: ServerEvent) -> None:
        if event.event != "job":
            return
        job = Job.model_validate_json(event.data)
        if job.id in self.states:
            self.states[job.id] = job.status
            self.draw()

    def counts(self) -> tuple[int, int, int]:
        """(finished, failed, total)."""
        finished = sum(1 for s in self.states.values() if s in FINISHED_JOB)
        failed = sum(1 for s in self.states.values() if s in ("failed", "cancelled"))
        return finished, failed, len(self.states)

    def draw(self) -> None:
        finished, failed, total = self.counts()
        self.card.set_visibility(total > 0)
        self.card.clear()
        with self.card, ui.row().classes("w-full items-center no-wrap gap-2"):
            if finished < total:
                ui.spinner(size="sm").props('aria-hidden="true"')
                text = f"Organising {finished} of {total}"
            else:
                ui.icon("check_circle", color="positive").props('aria-hidden="true"')
                text = f"Added {total - failed} of {total} to the library"
            ui.label(text).classes("text-body2").mark("batch-text")
            if failed:
                ui.label(f"· {failed} failed").classes("text-negative text-body2")
            ui.space()
            ui.link("Jobs", "/jobs").props('aria-label="See the jobs"')
        if total:
            with self.card:
                bar = ui.linear_progress(finished / total, show_value=False)
            bar.props(
                f'role="progressbar" aria-label="Organising progress" aria-valuemin="0" '
                f'aria-valuemax="{total}" aria-valuenow="{finished}"'
            )


class Row:
    """One item of the queue: a checkbox, a summary, a quick approve and an inline editor."""

    def __init__(self, queue: ReviewQueue, item: IngestItem) -> None:
        self.queue = queue
        self.item = item
        self.handled = ""  # what happened to it on this page: approved, rejected, ...
        self.form: MetadataForm | None = None
        title = _title(item)
        self.card = (
            ui.card()
            .classes("w-full q-pa-sm")
            .props(f'role="listitem" aria-label="{_attr(title)}"')
            .mark(f"review-item-{item.id}")
        )
        with self.card:
            with ui.row().classes("w-full items-center no-wrap gap-3"):
                self.check = (
                    ui.checkbox(value=item.id in queue.selected)
                    .props(f'aria-label="Select {_attr(title)}"')
                    .mark(f"select-{item.id}")
                )
                self.check.on_value_change(self._checked)
                cover(
                    f"/media/ingest/{item.id}/cover" if item.has_cover else None,
                    title,
                    width="44px",
                )
                with ui.column().classes("col gap-0").style("min-width: 0"):
                    ui.link(title, f"/review/{item.id}").classes("text-subtitle1 ellipsis")
                    line = " · ".join(
                        part
                        for part in (
                            people_text(item.proposed.contributors) if item.proposed else "",
                            _series(item),
                        )
                        if part
                    )
                    if line:
                        ui.label(line).classes("text-body2 ellipsis")
                    details = [
                        ", ".join(f.upper() for f in item.formats),
                        human_bytes(item.total_size),
                        queue.names.get(item.repo_id, ""),
                    ]
                    ui.label(" · ".join(p for p in details if p)).classes("text-caption")
                with ui.row().classes("gap-1 items-center gt-xs"):
                    confidence_chip(item.confidence)
                    if item.has_duplicates or item.duplicates:
                        ui.chip(
                            "Possible duplicate",
                            icon="warning",
                            color="warning",
                            text_color="black",
                        ).props('dense square aria-label="Possible duplicate"').mark(
                            f"duplicate-{item.id}"
                        )
                self.actions = ui.row().classes("gap-0 no-wrap")
                with self.actions:
                    icon_button("check", f"Approve {title}", self.approve, color="positive").mark(
                        f"quick-approve-{item.id}"
                    )
                    icon_button("edit", f"Edit {title}", self.toggle_editor).mark(f"edit-{item.id}")
            with ui.row().classes("gap-1 items-center lt-sm"):
                confidence_chip(item.confidence)
            self.note = ui.label("").classes("text-caption").props('aria-live="polite"')
            self.note.set_visibility(False)
            self.editor = ui.column().classes("w-full")

    @property
    def open(self) -> bool:
        return not self.handled

    def _checked(self, event: Any) -> None:
        if event.value and self.open:
            self.queue.selected.add(self.item.id)
        else:
            self.queue.selected.discard(self.item.id)
        self.queue.selection_changed()

    def select(self, on: bool) -> None:
        if self.open:
            self.check.value = on  # its handler updates the selection

    def focus(self, on: bool) -> None:
        if on:
            self.card.style("outline: 2px solid var(--q-primary); outline-offset: 1px")
            self.card.props('aria-current="true"')
            ui.run_javascript(
                f'document.getElementById("c{self.card.id}")?.scrollIntoView({{block: "nearest"}})'
            )
        else:
            self.card.style(remove="outline: 2px solid var(--q-primary); outline-offset: 1px")
            self.card.props(remove="aria-current")

    def finish(self, words: str, tone: str = "positive") -> None:
        """Handled (here or elsewhere): out of the selection, with a word on what happened."""
        self.handled = words
        self.queue.selected.discard(self.item.id)
        self.check.value = False
        self.check.disable()
        self.actions.set_visibility(False)
        self.editor.clear()
        self.form = None
        self.show_note(words, tone)
        self.card.classes("review-handled").style("opacity: 0.6")

    def show_note(self, words: str, tone: str = "") -> None:
        self.note.text = words
        self.note.classes(replace=f"text-caption text-{tone}" if tone else "text-caption")
        self.note.set_visibility(bool(words))

    async def approve(self) -> None:
        """Approve with the current proposal (or the open editor's)."""
        if not self.open:
            return
        proposed = self.form.value() if self.form is not None else None
        if proposed is not None and not proposed.title:
            ui.notify("Give the book a title", type="warning")
            return
        # The editor's buttons go away with the editor: work in the page's own slot.
        with self.queue.area:
            result = await guarded(self.queue.api.approve(self.item.id, proposed=proposed))
            if isinstance(result, ApiError):
                await self.refused(result)
                return
            self.finish("Approved: adding it to the library")
            if result.job_id is not None:
                self.queue.progress.add([result.job_id])
            self.queue.selection_changed()

    async def refused(self, exc: ApiError) -> None:
        if isinstance(exc, SignInRequired):
            return
        if exc.status == 409:
            fresh = await guarded(self.queue.api.ingest_item(self.item.id))
            words = (
                STATUS_WORDS.get(fresh.status, fresh.status)
                if not isinstance(fresh, ApiError)
                else "handled"
            )
            self.finish(f"Someone else got there first: it is now {words}.", "warning")
            self.queue.selection_changed()
            return
        if exc.status == 404:
            self.finish("It is no longer there.", "warning")
            self.queue.selection_changed()
            return
        notify_error(exc)

    def toggle_editor(self) -> None:
        if not self.open:
            return
        if self.form is not None:
            self.editor.clear()
            self.form = None
            return
        with self.editor:
            self.form = MetadataForm(self.item.proposed or BookMetadata(title=self.item.name))
            with ui.row().classes("w-full justify-end gap-2"):
                ui.button("Cancel", on_click=self.toggle_editor).props("flat").mark(
                    f"edit-cancel-{self.item.id}"
                )
                ui.button("Save changes", icon="save", on_click=self.save).props("flat").mark(
                    f"edit-save-{self.item.id}"
                )
                ui.button("Approve", icon="check", on_click=self.approve).mark(
                    f"edit-approve-{self.item.id}"
                )

    async def save(self) -> None:
        if self.form is None:
            return
        with self.queue.area:
            updated = await guarded(self.queue.api.edit_proposal(self.item.id, self.form.value()))
        if isinstance(updated, ApiError):
            await self.refused(updated)
            return
        self.item = updated
        ui.notify("Changes saved", type="positive")


class ReviewQueue:
    """The review queue as a list to get through fast: select many and approve or reject them
    at once (after a confirm step in the page), or approve one with a click or a key."""

    def __init__(self, api: EchoBookApi, repos: list[Repo], repo: str, page_number: int) -> None:
        self.api = api
        targets = writable(repos)
        self.names = {r.id: r.name for r in repos}
        self.options = {"": "All repositories"} | {str(r.id): r.name for r in targets}
        self.repo = repo if repo in self.options else ""
        self.page = max(1, page_number)
        self.sort = "created"
        self.rows: list[Row] = []
        self.selected: set[uuid.UUID] = set()
        self.cursor = -1
        self.pending: str | None = None  # the bulk action waiting for its confirm
        self.include: ui.checkbox | None = None  # approve possible duplicates too

    async def build(self) -> None:
        with ui.column().classes("w-full q-pa-md gap-3") as self.area:
            with ui.row().classes("w-full items-center gap-2"):
                ui.label("Review").classes("text-h5")
                ui.space()
                ui.select(SORTS, value=self.sort, label="Order", on_change=self._sort).classes(
                    "w-56"
                ).mark("review-sort")
                ui.select(
                    self.options, value=self.repo, label="Repository", on_change=self._switch
                ).classes("w-64").mark("review-repo")
            ui.label(
                "Check what was found in each upload, correct it, and approve it into the library."
            ).classes("text-caption")
            ui.label(KEY_HINT).classes("text-caption").props(
                'aria-label="Keyboard shortcuts: j and k move, x selects, a approves, e edits, '
                'Shift and A approves the selected books"'
            ).mark("key-hint")
            self.progress = BatchProgress(self.api)
            self.results = ui.column().classes("w-full gap-1").mark("bulk-results")
            with ui.row().classes("w-full items-center gap-2"):
                ui.button("Select all", icon="select_all", on_click=self.select_all).props(
                    "flat dense"
                ).mark("select-all")
                ui.button(
                    "Select high confidence without duplicates",
                    icon="verified",
                    on_click=self.select_quick,
                ).props("flat dense").mark("select-quick")
                ui.button("Clear", icon="deselect", on_click=self.clear).props("flat dense").mark(
                    "select-none"
                )
            self.listing_area = ui.column().classes("w-full gap-2")
            self.bar = (
                ui.card()
                .classes("w-full q-pa-sm")
                .style("position: sticky; bottom: 8px; z-index: 5")
                .props('role="region" aria-label="Selected uploads"')
                .mark("bulk-bar")
            )
        ui.keyboard(on_key=self._key, ignore=["input", "select", "textarea"]).mark("review-keys")
        await self.load()

    # -- loading --------------------------------------------------------------------------------

    async def load(self) -> None:
        repo_id = uuid.UUID(self.repo) if self.repo else None
        result = await fetch(
            self.api.ingest_items(
                repo_id=repo_id,
                status="needs_review",
                limit=PAGE_SIZE,
                offset=(self.page - 1) * PAGE_SIZE,
                sort=self.sort,  # type: ignore[arg-type]
            )
        )
        self.listing_area.clear()
        self.rows = []
        if result is None:
            self.draw_bar()
            return
        if not result.items and self.page > 1 and result.total:
            self.page = 1
            await self.load()
            return
        present = {i.id for i in result.items}
        self.selected &= present
        with self.listing_area:
            if not result.items:
                ui.label("Nothing is waiting for review.")
            else:
                ui.label(f"{result.total} waiting").classes("text-caption").mark("waiting")
                with ui.column().classes("w-full gap-1").props('role="list"'):
                    self.rows = [Row(self, item) for item in result.items]
            pages = (result.total + PAGE_SIZE - 1) // PAGE_SIZE
            if pages > 1:
                ui.pagination(
                    1, pages, direction_links=True, value=self.page, on_change=self._turn
                ).props('aria-label="Pages"').mark("review-pages")
        self.cursor = min(self.cursor, len(self.rows) - 1)
        if self.cursor >= 0:
            self.rows[self.cursor].focus(True)
        self.draw_bar()

    async def _turn(self, event: Any) -> None:
        self.page = int(event.value)
        self.selected.clear()
        self.cursor = -1
        await self.load()

    async def _switch(self, event: Any) -> None:
        self.repo = str(event.value or "")
        self.page = 1
        self.selected.clear()
        self.cursor = -1
        await self.load()

    async def _sort(self, event: Any) -> None:
        self.sort = str(event.value or "created")
        self.page = 1
        self.cursor = -1
        await self.load()

    # -- selection ------------------------------------------------------------------------------

    def open_rows(self) -> list[Row]:
        return [row for row in self.rows if row.open]

    def select_all(self) -> None:
        for row in self.open_rows():
            row.select(True)

    def select_quick(self) -> None:
        for row in self.open_rows():
            row.select(_quick(row.item))

    def clear(self) -> None:
        for row in self.rows:
            row.select(False)
        self.selected.clear()
        self.selection_changed()

    def selection_changed(self) -> None:
        if self.pending and not self.selected:
            self.pending = None
        self.draw_bar()

    def chosen(self) -> list[Row]:
        return [row for row in self.rows if row.open and row.item.id in self.selected]

    # -- the action bar -------------------------------------------------------------------------

    def draw_bar(self) -> None:
        chosen = self.chosen()
        n = len(chosen)
        self.bar.clear()
        self.bar.set_visibility(bool(self.rows))
        with self.bar, ui.row().classes("w-full items-center gap-2"):
            if self.pending and n:
                self._confirm_step(chosen)
                return
            ui.label(f"{n} selected" if n else "Select uploads to review them together").classes(
                "text-body2"
            ).mark("selected-count")
            ui.space()
            ui.button(f"Reject {n}", icon="block", on_click=lambda: self.ask("reject")).props(
                f'flat color=negative aria-label="Reject {n} selected"'
            ).mark("bulk-reject").set_enabled(n > 0)
            ui.button(f"Approve {n}", icon="done_all", on_click=lambda: self.ask("approve")).props(
                f'aria-label="Approve {n} selected"'
            ).mark("bulk-approve").set_enabled(n > 0)

    def _confirm_step(self, chosen: list[Row]) -> None:
        n = len(chosen)
        books = "upload" if n == 1 else "uploads"
        if self.pending == "approve":
            ui.icon("help", color="primary").props('aria-hidden="true"')
            ui.label(f"Approve {n} {books} into the library?").classes("text-body1").mark(
                "confirm-question"
            )
            dupes = sum(1 for r in chosen if r.item.has_duplicates or r.item.duplicates)
            self.include = None
            if dupes:
                self.include = ui.checkbox(
                    f"Also approve the {dupes} that may be duplicates", value=False
                ).mark("include-duplicates")
        else:
            ui.icon("warning", color="negative").props('aria-hidden="true"')
            ui.label(f"Reject {n} {books}? Their files are deleted from the server.").classes(
                "text-body1"
            ).mark("confirm-question")
        ui.space()
        ui.button("Cancel", on_click=self.cancel).props("flat").mark("bulk-cancel")
        action = "Approve" if self.pending == "approve" else "Reject"
        ui.button(
            f"{action} {n}",
            on_click=self.run,
            color="primary" if action == "Approve" else "negative",
        ).mark("bulk-confirm")

    def ask(self, action: str) -> None:
        if not self.chosen():
            return
        self.pending = action
        with self.area:
            self.draw_bar()

    def cancel(self) -> None:
        self.pending = None
        with self.area:
            self.draw_bar()

    async def run(self) -> None:
        # The button clicked is in the bar, which is redrawn: work in the page's own slot.
        with self.area:
            await self._run()

    async def _run(self) -> None:
        action, self.pending = self.pending, None
        chosen = self.chosen()
        if not action or not chosen:
            self.draw_bar()
            return
        include = bool(self.include is not None and self.include.value)
        ids = [row.item.id for row in chosen]
        titles = {row.item.id: _title(row.item) for row in chosen}
        self.bar.clear()
        with self.bar, ui.row().classes("items-center gap-2"):
            ui.spinner(size="sm").props('aria-hidden="true"')
            ui.label(f"{'Approving' if action == 'approve' else 'Rejecting'} {len(ids)}…")
        call = (
            self.api.approve_many(ids, include_duplicates=include)
            if action == "approve"
            else self.api.reject_many(ids)
        )
        outcome = await guarded(call)
        if isinstance(outcome, ApiError):
            if not isinstance(outcome, SignInRequired):
                notify_error(outcome)
            self.draw_bar()
            return
        self.show_results(action, outcome, titles)
        self.progress.add([r.job_id for r in outcome.results if r.job_id is not None])
        # Skipped and failed items stay selected, to look at again.
        self.selected = {r.id for r in outcome.results if r.outcome in ("skipped", "error")}
        await self.load()

    def show_results(self, action: str, outcome: BulkOutcome, titles: dict[uuid.UUID, str]) -> None:
        done = "approved" if action == "approve" else "rejected"
        parts = [f"{outcome.ok} {done}"]
        for name, count in (
            ("conflict", outcome.conflict),
            ("skipped", outcome.skipped),
            ("not_found", outcome.not_found),
            ("error", outcome.error),
        ):
            if count:
                parts.append(f"{count} {OUTCOME_WORDS[name]}")
        self.results.clear()
        tone = "positive" if outcome.ok == len(outcome.results) else "warning"
        with (
            self.results,
            ui.card().classes("w-full q-pa-sm").props('role="status" aria-live="polite"'),
        ):
            with ui.row().classes("w-full items-center gap-2"):
                ui.icon("check_circle" if tone == "positive" else "info", color=tone).props(
                    'aria-hidden="true"'
                )
                ui.label(" · ".join(parts)).classes("text-body1").mark("bulk-summary")
                ui.space()
                icon_button("close", "Dismiss the results", self.results.clear)
            problems = [r for r in outcome.results if r.outcome != "ok"]
            if problems:
                with ui.list().props("dense").classes("w-full").mark("bulk-problems"):
                    for r in problems:
                        with ui.item(), ui.item_section():
                            ui.item_label(titles.get(r.id, str(r.id)))
                            words = OUTCOME_WORDS.get(r.outcome, r.outcome)
                            ui.item_label(f"{words}{': ' + r.detail if r.detail else ''}").props(
                                "caption"
                            ).mark(f"bulk-result-{r.id}")

    # -- keys -----------------------------------------------------------------------------------

    def move(self, step: int) -> None:
        if not self.rows:
            return
        if 0 <= self.cursor < len(self.rows):
            self.rows[self.cursor].focus(False)
        self.cursor = max(0, min(len(self.rows) - 1, self.cursor + step))
        self.rows[self.cursor].focus(True)

    def current(self) -> Row | None:
        if 0 <= self.cursor < len(self.rows):
            return self.rows[self.cursor]
        return None

    async def _key(self, event: KeyEventArguments) -> None:
        if not event.action.keydown or event.modifiers.ctrl or event.modifiers.meta:
            return
        if event.modifiers.alt:
            return
        name = event.key.name
        row = self.current()
        if name in ("j", "ArrowDown"):
            self.move(1)
        elif name in ("k", "ArrowUp"):
            self.move(-1)
        elif name == "x" and row is not None:
            row.select(not row.check.value)
        elif name == "a" and not event.modifiers.shift and row is not None:
            await row.approve()
            if not row.open:
                self.move(1)
        elif name == "A" or (name == "a" and event.modifiers.shift):
            self.ask("approve")
        elif name == "e" and row is not None:
            row.toggle_editor()
        elif name == "Escape":
            self.cancel()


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

    async def organised(self, _: JobDetail | None) -> None:
        """The organise job (the approver's own, followed over its event stream) has ended:
        show where the item is now."""
        item = await guarded(self.api.ingest_item(self.item.id))
        if not isinstance(item, ApiError):
            self.item = item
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
