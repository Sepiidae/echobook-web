"""Jobs: background work (imports, speech, ingest) with live progress, and its controls.

Live updates come from the server's event streams, which this server follows on the browser's
behalf (the streams need the bearer token, which never leaves this server). A stream is closed
when the browser disconnects, and opened again if it reconnects.
"""

from __future__ import annotations

import uuid
from collections.abc import Awaitable, Callable
from dataclasses import dataclass
from datetime import UTC, datetime
from typing import Any

from fastapi.responses import RedirectResponse
from nicegui import ui
from nicegui.client import Client

from ..api import ApiError, EchoBookApi, Job, JobDetail, JobTask, ServerEvent, SignInRequired
from ..config import Settings
from ..events import EventFeed
from ..shell import Page, confirm, fetch, icon_button, modal, notify_error, shell, to_sign_in

# status: (words, icon, colour). The words and icon carry the meaning; colour only adds to it.
STATUS: dict[str, tuple[str, str, str]] = {
    "queued": ("Queued", "schedule", "grey-7"),
    "running": ("Running", "autorenew", "primary"),
    "paused": ("Paused", "pause_circle", "warning"),
    "waiting_for_user": ("Waiting for you", "front_hand", "warning"),
    "done": ("Done", "check_circle", "positive"),
    "failed": ("Failed", "error", "negative"),
    "cancelled": ("Cancelled", "cancel", "grey-7"),
    "pending": ("Pending", "radio_button_unchecked", "grey-7"),
}
REQUESTED = {"cancel": "cancelling", "pause": "pausing"}


# Friendlier names for some job kinds; others are named after their kind.
KIND_TITLES = {"audiobook": "Audiobook"}


def job_title(job: Job) -> str:
    if job.kind in KIND_TITLES:
        return KIND_TITLES[job.kind]
    return job.kind.replace("_", " ").replace(".", " ").strip().capitalize() or "Job"


def status_text(job: Job) -> str:
    words = STATUS[job.status][0]
    if job.status == "running" and job.requested:
        words += f", {REQUESTED[job.requested]}"
    return words


def status_chip(status: str, words: str | None = None) -> ui.chip:
    text, icon, color = STATUS.get(status, (status, "help", "grey-7"))
    words = words or text
    chip = ui.chip(words, icon=icon, color=color, text_color="white").props("dense square")
    chip.props(f'aria-label="Status: {words}"')
    return chip


def _utc(moment: datetime) -> datetime:
    return moment if moment.tzinfo else moment.replace(tzinfo=UTC)


def time_left(eta_at: datetime | None, now: datetime | None = None) -> str | None:
    if eta_at is None:
        return None
    seconds = (_utc(eta_at) - (now or datetime.now(UTC))).total_seconds()
    if seconds < 60:
        return "less than a minute left"
    if seconds < 5400:
        minutes = round(seconds / 60)
        return f"about {minutes} minute{'s' if minutes != 1 else ''} left"
    return f"about {round(seconds / 3600)} hours left"


def when(moment: datetime | None) -> str:
    return f"{_utc(moment):%Y-%m-%d %H:%M} UTC" if moment else ""


def progress_bar(percent: int, what: str) -> None:
    with ui.row().classes("w-full items-center no-wrap gap-2"):
        bar = ui.linear_progress(percent / 100, show_value=False).classes("col")
        bar.props(
            f'aria-label="{what} progress" aria-valuemin="0" aria-valuemax="100" '
            f'aria-valuenow="{percent}" role="progressbar"'
        )
        ui.label(f"{percent}%").classes("text-caption")


# -- controls ----------------------------------------------------------------------------------


@dataclass
class Controls:
    """What the signed-in user may do to jobs, and what to do with the job the server returns."""

    api: EchoBookApi
    is_admin: bool
    changed: Callable[[JobDetail], Any]
    # Where notifications and dialogs are made: the buttons themselves may be redrawn (and so
    # deleted) by a live update while an action is still waiting for the server.
    area: ui.element

    async def run(self, action: Awaitable[JobDetail], success: str) -> None:
        with self.area:
            try:
                job = await action
            except SignInRequired:
                to_sign_in()
                return
            except ApiError as exc:
                notify_error(exc)
                return
            ui.notify(success, type="positive")
            result = self.changed(job)
            if isinstance(result, Awaitable):
                await result

    async def cancel(self, job: Job) -> None:
        name = job_title(job)
        question = (
            f"Cancel {name}? It stops at its next checkpoint."
            if job.status == "running"
            else f"Cancel {name}?"
        )
        with self.area:
            sure = await confirm(question, "Cancel job")
        if sure:
            await self.run(self.api.cancel_job(job.id), f"{name}: cancel requested")

    async def pause(self, job: Job) -> None:
        await self.run(self.api.pause_job(job.id), f"{job_title(job)}: pause requested")

    async def resume(self, job: Job) -> None:
        await self.run(self.api.resume_job(job.id), f"{job_title(job)} resumed")

    async def retry(self, job: Job) -> None:
        await self.run(self.api.retry_job(job.id), f"{job_title(job)} queued again")

    def reorder(self, job: Job) -> None:
        allowed = job.priority_range(self.is_admin)
        if allowed is None:
            return
        low, high = allowed
        with self.area, modal() as dialog, ui.card().classes("w-full").style("max-width: 480px"):
            ui.label(f"Change the priority of {job_title(job)}").classes("text-h6")
            if self.is_admin:
                explain = f"Higher runs first, then the oldest. From {low} to {high}."
            else:
                explain = (
                    "You can move your job back in the queue, to let your other jobs go first: "
                    f"from {low} to {high}. Only an administrator can move a job forward."
                )
            ui.label(explain).classes("text-caption")
            priority = ui.number(
                "Priority", value=min(max(job.priority, low), high), min=low, max=high, step=1
            ).classes("w-full")

            async def save() -> None:
                if priority.value is None:
                    ui.notify("Enter a priority", type="warning")
                    return
                dialog.close()
                await self.run(
                    self.api.reorder_job(job.id, int(priority.value)),
                    f"{job_title(job)}: priority {int(priority.value)}",
                )

            with ui.row().classes("w-full justify-end"):
                ui.button("Cancel", on_click=dialog.close).props("flat")
                ui.button("Save", on_click=save).mark("submit")
        dialog.open()

    def buttons(self, job: Job) -> None:
        """Only the controls that make sense for this job's status and the user's role."""
        name = job_title(job)
        if job.can_pause:
            icon_button("pause", f"Pause {name}", lambda: self.pause(job)).mark(f"pause-{job.id}")
        if job.can_resume:
            icon_button("play_arrow", f"Resume {name}", lambda: self.resume(job)).mark(
                f"resume-{job.id}"
            )
        if job.can_retry:
            icon_button("replay", f"Retry {name}", lambda: self.retry(job)).mark(f"retry-{job.id}")
        if job.priority_range(self.is_admin) is not None:
            icon_button(
                "low_priority", f"Change the priority of {name}", lambda: self.reorder(job)
            ).mark(f"reorder-{job.id}")
        if job.can_cancel:
            icon_button(
                "cancel", f"Cancel {name}", lambda: self.cancel(job), color="negative"
            ).mark(f"cancel-{job.id}")


class JobCard:
    """One job, redrawn whenever it changes."""

    def __init__(
        self, job: Job, controls: Controls, owners: dict[uuid.UUID, str], *, link: bool
    ) -> None:
        self.controls = controls
        self.owners = owners
        self.link = link
        self.card = ui.card().classes("w-full")
        self.card.props(f'role="article" aria-label="{job_title(job)}"')
        self.card.mark(f"job-{job.id}")
        self.job = job
        self.draw()

    def update(self, job: Job) -> None:
        self.job = job
        self.card.clear()
        self.draw()

    def draw(self) -> None:
        job = self.job
        with self.card:
            with ui.row().classes("w-full items-center gap-2"):
                ui.label(job_title(job)).classes("text-subtitle1")
                status_chip(job.status, status_text(job))
                ui.space()
                self.controls.buttons(job)
            owner = self.owners.get(job.owner_user_id)
            if owner:
                ui.label(f"Owner: {owner}").classes("text-caption")
            if not job.finished or job.progress:
                progress_bar(job.progress, job_title(job))
            details = [
                part
                for part in (
                    time_left(job.eta_at) if job.status == "running" else None,
                    f"priority {job.priority}" if job.priority else None,
                    f"started {when(job.started_at)}" if job.started_at else None,
                    f"finished {when(job.finished_at)}" if job.finished_at else None,
                    None if job.started_at else f"queued {when(job.created_at)}",
                )
                if part
            ]
            if job.message:
                ui.label(job.message).classes("text-body2").props('aria-live="polite"')
            ui.label(" · ".join(details)).classes("text-caption")
            if self.link:
                ui.link("Details", f"/jobs/{job.id}").props(
                    f'aria-label="Details of {job_title(job)}"'
                )


# -- live updates ------------------------------------------------------------------------------


class LiveStatus:
    """Says whether updates are arriving, in words (and announced to screen readers)."""

    def __init__(self) -> None:
        with ui.row().classes("items-center gap-1").props('aria-live="polite"') as self.row:
            self.icon = ui.icon("sync").props('aria-hidden="true"')
            self.label = ui.label("Connecting…").classes("text-caption")

    def set(self, text: str, icon: str) -> None:
        self.label.text = text
        self.icon.name = icon


def follow(client: Client, feed: EventFeed) -> None:
    """Follow while the browser is connected: stop when it goes away, start again if it comes
    back before the page is dropped, and stop for good when the page is deleted."""
    feed.start()
    client.on_connect(feed.start)
    client.on_disconnect(feed.stop)
    client.on_delete(feed.stop)


def register(settings: Settings) -> None:
    @ui.page("/jobs")
    async def jobs_page() -> RedirectResponse | None:
        page = await shell(settings, "Jobs")
        if not isinstance(page, Page):
            return page
        api, me = page.api, page.me
        client = ui.context.client
        cards: dict[uuid.UUID, JobCard] = {}
        owners: dict[uuid.UUID, str] = {}
        everyone = False

        def changed(job: JobDetail) -> None:
            show(job)

        with ui.column().classes("w-full q-pa-md gap-4") as area:
            with ui.row().classes("w-full items-center"):
                ui.label("Jobs").classes("text-h5")
                ui.space()
                live = LiveStatus()
                if me.is_admin:
                    toggle = ui.switch("All users' jobs").mark("all-jobs")
            ui.label(
                "Background work such as imports and speech. Cancel, pause or reorder it here."
            ).classes("text-caption")
            empty = ui.label("No jobs yet.")
            listing = ui.column().classes("w-full gap-2").props('role="feed" aria-label="Jobs"')
        controls = Controls(api, me.is_admin, changed, area)

        def show(job: Job) -> None:
            card = cards.get(job.id)
            if card is not None:
                card.update(job)
                return
            with listing:
                cards[job.id] = JobCard(job, controls, owners if everyone else {}, link=True)
            cards[job.id].card.move(listing, target_index=0)  # newest first
            empty.set_visibility(False)

        async def load() -> None:
            jobs = await fetch(api.jobs(everyone=everyone))
            if jobs is None:
                return
            if everyone and not owners:
                owners.update({user.id: user.label for user in await fetch(api.users()) or []})
            listing.clear()
            cards.clear()
            with listing:
                for job in jobs:
                    cards[job.id] = JobCard(job, controls, owners if everyone else {}, link=True)
            empty.set_visibility(not jobs)

        async def on_event(event: ServerEvent) -> None:
            with listing:
                show(Job.model_validate_json(event.data))

        async def on_open(reconnected: bool) -> None:
            live.set("Live", "sensors")
            if reconnected:  # the stream only sends what changed after it connected
                with listing:
                    await load()

        def on_error(exc: ApiError) -> None:
            live.set(f"Reconnecting… ({exc.message})", "sync_problem")

        def on_end(exc: ApiError | None) -> None:
            live.set("Live updates stopped", "sync_disabled")
            with listing:
                if isinstance(exc, SignInRequired):
                    to_sign_in()
                elif exc is not None:
                    notify_error(exc)

        feed = EventFeed(
            lambda: api.job_events(everyone),
            on_event,
            on_open=on_open,
            on_error=on_error,
            on_end=on_end,
        )

        if me.is_admin:

            async def switch_scope() -> None:
                nonlocal everyone
                await feed.stop()
                everyone = bool(toggle.value)
                live.set("Connecting…", "sync")
                await load()
                feed.start()

            toggle.on_value_change(switch_scope)

        await load()
        follow(client, feed)
        return None

    @ui.page("/jobs/{job_id}")
    async def job_page(job_id: str) -> RedirectResponse | None:
        page = await shell(settings, "Job")
        if not isinstance(page, Page):
            return page
        api, me = page.api, page.me
        client = ui.context.client
        try:
            key = uuid.UUID(job_id)
        except ValueError:
            ui.label("There is no such job.")
            return None
        job = await fetch(api.job(key))
        if job is None:
            with ui.column().classes("q-pa-md"):
                ui.label("This job doesn't exist, or it isn't yours.")
                ui.link("All jobs", "/jobs")
            return None
        detail: JobDetail = job
        owners: dict[uuid.UUID, str] = {}
        if me.is_admin and job.owner_user_id != me.id:
            owners = {user.id: user.label for user in await fetch(api.users()) or []}

        def changed(updated: JobDetail) -> None:
            redraw(updated)

        @ui.refreshable
        def tasks_view() -> None:
            if not detail.tasks:
                ui.label("This job hasn't planned its steps yet.").classes("text-caption")
                return
            with ui.list().classes("w-full").props('aria-label="Tasks"'):
                for task in detail.tasks:
                    task_row(task)

        @ui.refreshable
        def result_view() -> None:
            if detail.result:
                with ui.card().classes("w-full"):
                    ui.label("Result").classes("text-h6")
                    if detail.kind == "audiobook" and detail.result.get("book_id"):
                        ui.link("Open the book", f"/books/{detail.result['book_id']}").mark(
                            "result-book"
                        )
                    for name, value in detail.result.items():
                        ui.label(f"{name}: {value}").classes("text-body2")

        with ui.column().classes("w-full q-pa-md gap-4") as area:
            controls = Controls(api, me.is_admin, changed, area)
            with ui.row().classes("w-full items-center"):
                ui.link("All jobs", "/jobs").props('aria-label="Back to all jobs"')
                ui.space()
                live = LiveStatus()
            card = JobCard(detail, controls, owners, link=False)
            with ui.card().classes("w-full"):
                ui.label("Steps").classes("text-h6")
                tasks_view()
            result_view()

        def redraw(updated: JobDetail) -> None:
            nonlocal detail
            detail = updated
            card.update(updated)
            tasks_view.refresh()
            result_view.refresh()

        async def on_event(event: ServerEvent) -> None:
            with card.card:
                redraw(JobDetail.model_validate_json(event.data))

        def on_error(exc: ApiError) -> None:
            live.set(f"Reconnecting… ({exc.message})", "sync_problem")

        def on_end(exc: ApiError | None) -> None:
            live.set("Live updates stopped", "sync_disabled")
            with card.card:
                if isinstance(exc, SignInRequired):
                    to_sign_in()
                elif exc is None:
                    ui.notify("This job no longer exists, or isn't yours any more.")
                else:
                    notify_error(exc)

        feed = EventFeed(
            lambda: api.job_detail_events(key),
            on_event,
            on_open=lambda _: live.set("Live", "sensors"),
            on_error=on_error,
            on_end=on_end,
        )
        follow(client, feed)
        return None


def task_row(task: JobTask) -> None:
    name = task.label or task.key
    with ui.item().classes("w-full"), ui.item_section():
        with ui.row().classes("w-full items-center gap-2"):
            ui.label(name)
            status_chip(task.status)
        if task.status == "running" or 0 < task.progress < 100:
            progress_bar(task.progress, name)
        if task.message:
            ui.label(task.message).classes("text-caption")
