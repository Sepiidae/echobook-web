"""Pieces shared by the upload, review and library pages: the metadata form, a live view of one
job, covers and small formatting helpers."""

from __future__ import annotations

import uuid
from collections.abc import Awaitable, Callable
from typing import Any

from nicegui import background_tasks, ui

from ..api import (
    CONTRIBUTOR_ROLES,
    ApiError,
    BookMetadata,
    Contributor,
    ContributorRole,
    EchoBookApi,
    JobDetail,
    Repo,
    ServerEvent,
    SignInRequired,
)
from ..events import EventFeed
from ..shell import icon_button, notify_error, to_sign_in
from .jobs import follow, job_title, progress_bar, status_chip, status_text

ROLE_NAMES: dict[str, str] = {
    "author": "Author",
    "narrator": "Narrator",
    "editor": "Editor",
    "illustrator": "Illustrator",
    "translator": "Translator",
}
FORMATS = ["epub", "pdf", "mobi", "azw3", "cbz", "cbr", "m4b", "m4a", "mp3", "flac", "ogg", "opus"]


def duration(ms: int | float | None) -> str:
    """ "3 h 05 min" or "4 min 10 s"."""
    if not ms:
        return ""
    seconds = int(ms / 1000)
    hours, rest = divmod(seconds, 3600)
    minutes, secs = divmod(rest, 60)
    if hours:
        return f"{hours} h {minutes:02d} min"
    return f"{minutes} min {secs:02d} s" if minutes else f"{secs} s"


def clock(seconds: float) -> str:
    seconds = int(seconds)
    hours, rest = divmod(seconds, 3600)
    minutes, secs = divmod(rest, 60)
    return f"{hours}:{minutes:02d}:{secs:02d}" if hours else f"{minutes}:{secs:02d}"


def people_text(contributors: list[Any], role: str = "author") -> str:
    return ", ".join(p.name for p in contributors if p.role == role)


def writable(repos: list[Repo]) -> list[Repo]:
    return [repo for repo in repos if repo.my_permission in ("write", "manage")]


def initials(title: str) -> str:
    """Up to two letters for a cover placeholder: "The Left Hand of Darkness" gives "LH"."""
    words = [w for w in title.split() if w[:1].isalnum()]
    skip = {"the", "a", "an", "le", "la", "les", "der", "die", "das", "el"}
    if len(words) > 1 and words[0].lower() in skip:
        words = words[1:]
    return "".join(w[0] for w in words[:2]).upper() or "?"


def percent(fraction: float | None) -> int | None:
    """0 to 1 as a whole percentage, or None when there is nothing to show."""
    if fraction is None or fraction <= 0:
        return None
    return max(1, min(100, round(fraction * 100)))


def progress_bars(read: float | None = None, listened: float | None = None) -> None:
    """Thin bars along the bottom of a cover, left to right: reading in the accent colour,
    listening in the second one, each only when there is progress. One label says both, so a
    screen reader hears it once and colour is never the only signal."""
    bars = [
        ("read", "eb-bar-read", percent(read)),
        ("listened", "eb-bar-listen", percent(listened)),
    ]
    shown = [(words, kind, value) for words, kind, value in bars if value is not None]
    if not shown:
        return
    label = ", ".join(f"{words.capitalize()} {value}%" for words, _, value in shown)
    with (
        ui.element("div")
        .classes("eb-progress")
        .props(f'role="img" aria-label="{label}"')
        .mark("progress-bars")
    ):
        for _, kind, value in shown:
            with ui.element("div").classes(f"eb-bar {kind}").props('aria-hidden="true"'):
                ui.element("div").style(f"width: {value}%")


def cover(
    src: str | None,
    title: str,
    *,
    width: str = "120px",
    square: bool = False,
    progress: float | None = None,
    listened: float | None = None,
) -> ui.element:
    """A cover in a box of fixed shape (2:3, or square for cards), the image fitted inside it
    (letterboxed on the theme's surface), over a placeholder with the title's initials that
    shows when there is no image or it won't load. The image comes from this server's media
    routes (the browser's session decides what it may see) and loads lazily. `progress`
    (reading) and `listened` (0 to 1) draw thin bars along the bottom."""
    box = (
        ui.element("div")
        .classes("eb-cover " + ("eb-square" if square else "eb-portrait"))
        .style(f"width: {width}")
    )
    with box:
        # The initials are always there, under the image: a cover that is missing, broken or
        # refused (a 404 from the media proxy) hides itself and leaves them showing.
        _placeholder(title, labelled=not src)
        if src:
            image = ui.element("img").props(
                f'src="{src}" alt="Cover of {_attr(title)}" loading="lazy" decoding="async"'
            )
            image.on("error", js_handler="(e) => { e.target.style.display = 'none'; }")
        progress_bars(progress, listened)
    return box


def _placeholder(title: str, *, labelled: bool = True) -> None:
    """The initials. Labelled for screen readers only when there is no image (which has its own
    alt text): otherwise they would hear the cover twice."""
    label = (
        f'role="img" aria-label="No cover for {_attr(title)}"' if labelled else 'aria-hidden="true"'
    )
    with ui.element("div").classes("eb-initials").props(label):
        ui.label(initials(title)).props('aria-hidden="true"')


def _attr(text: str) -> str:
    return text.replace('"', "'")


def confidence_chip(confidence: float | None) -> None:
    if confidence is None:
        return
    percent = round(confidence * 100)
    if confidence >= 0.85:
        words, icon, color = "High", "verified", "positive"
    elif confidence >= 0.5:
        words, icon, color = "Medium", "help", "warning"
    else:
        words, icon, color = "Low", "report", "negative"
    text = f"{words} confidence ({percent}%)"
    ui.chip(text, icon=icon, color=color, text_color="white").props(
        f'dense square aria-label="{text}"'
    )


async def guarded[T](action: Awaitable[T]) -> T | ApiError:
    """Await an API call; return the error (after going to sign-in if need be) instead of
    raising, for callers that show it in a particular way."""
    try:
        return await action
    except SignInRequired as exc:
        to_sign_in()
        return exc
    except ApiError as exc:
        return exc


# -- metadata form -----------------------------------------------------------------------------


class MetadataForm:
    """Title, subtitle, contributors (with roles, in order), series and index, language,
    publisher, date, identifiers, subjects and description. `value()` gives what is in the
    form."""

    def __init__(self, metadata: BookMetadata) -> None:
        self.contributors: list[Contributor] = [c.model_copy() for c in metadata.contributors]
        self.identifiers: list[list[str]] = [[k, v] for k, v in metadata.identifiers.items()]
        with ui.column().classes("w-full gap-2"):
            self.title = ui.input("Title", value=metadata.title).classes("w-full")
            self.title.mark("meta-title")
            self.subtitle = ui.input("Subtitle", value=metadata.subtitle or "").classes("w-full")
            ui.label("People").classes("text-subtitle2 q-mt-sm")
            self.people_area = ui.column().classes("w-full gap-1")
            with ui.row().classes("w-full items-center gap-2"):
                ui.button("Add person", icon="person_add", on_click=self.add_person).props(
                    "flat dense"
                ).mark("add-person")
            self.draw_people()
            with ui.row().classes("w-full gap-2"):
                self.series = ui.input("Series", value=metadata.series or "").classes("col")
                self.series_index = ui.number(
                    "Number in series", value=metadata.series_index, min=0, step=1
                ).classes("col-4")
            with ui.row().classes("w-full gap-2"):
                self.language = ui.input(
                    "Language", value=metadata.language or "", placeholder="en"
                ).classes("col")
                self.publisher = ui.input("Publisher", value=metadata.publisher or "").classes(
                    "col"
                )
                self.published = ui.input(
                    "Published",
                    value=metadata.published or "",
                    placeholder="YYYY, YYYY-MM or YYYY-MM-DD",
                ).classes("col")
            ui.label("Identifiers").classes("text-subtitle2 q-mt-sm")
            self.identifier_area = ui.column().classes("w-full gap-1")
            ui.button("Add identifier", icon="add", on_click=self.add_identifier).props(
                "flat dense"
            ).mark("add-identifier")
            self.draw_identifiers()
            self.subjects = ui.input(
                "Subjects", value=", ".join(metadata.subjects), placeholder="Comma-separated"
            ).classes("w-full")
            self.description = (
                ui.textarea("Description", value=metadata.description or "")
                .classes("w-full")
                .props("autogrow")
            )
        self.sort_title = metadata.sort_title

    # people ---------------------------------------------------------------------------------

    def draw_people(self) -> None:
        self.people_area.clear()
        with self.people_area:
            if not self.contributors:
                ui.label("No one yet.").classes("text-caption")
            last = len(self.contributors) - 1
            for i, person in enumerate(self.contributors):
                with ui.row().classes("w-full items-center gap-2 no-wrap").mark(f"person-{i}"):
                    name = (
                        ui.input("Name", value=person.name).classes("col").mark(f"person-name-{i}")
                    )
                    name.on_value_change(lambda e, p=person: setattr(p, "name", e.value or ""))
                    role = (
                        ui.select(
                            {r: ROLE_NAMES[r] for r in CONTRIBUTOR_ROLES},
                            value=person.role,
                            label="Role",
                        )
                        .classes("col-3")
                        .mark(f"person-role-{i}")
                    )
                    role.on_value_change(lambda e, p=person: self._set_role(p, e.value))
                    label = person.name or f"person {i + 1}"
                    up = icon_button(
                        "arrow_upward", f"Move {label} up", lambda i=i: self.move(i, -1)
                    )
                    up.set_enabled(i > 0)
                    down = icon_button(
                        "arrow_downward", f"Move {label} down", lambda i=i: self.move(i, 1)
                    )
                    down.set_enabled(i < last)
                    icon_button(
                        "close", f"Remove {label}", lambda i=i: self.remove(i), color="negative"
                    ).mark(f"remove-person-{i}")

    @staticmethod
    def _set_role(person: Contributor, role: Any) -> None:
        if role in CONTRIBUTOR_ROLES:
            person.role = role

    def add_person(self, role: ContributorRole = "author") -> None:
        self.contributors.append(Contributor.model_construct(name="", sort_name=None, role=role))
        self.draw_people()

    def move(self, index: int, step: int) -> None:
        other = index + step
        if 0 <= other < len(self.contributors):
            people = self.contributors
            people[index], people[other] = people[other], people[index]
            self.draw_people()

    def remove(self, index: int) -> None:
        del self.contributors[index]
        self.draw_people()

    # identifiers ----------------------------------------------------------------------------

    def draw_identifiers(self) -> None:
        self.identifier_area.clear()
        with self.identifier_area:
            for i, pair in enumerate(self.identifiers):
                with ui.row().classes("w-full items-center gap-2 no-wrap"):
                    scheme = ui.input("Scheme", value=pair[0], placeholder="isbn").classes("col-3")
                    scheme.on_value_change(lambda e, p=pair: p.__setitem__(0, e.value or ""))
                    value = ui.input("Identifier", value=pair[1]).classes("col")
                    value.on_value_change(lambda e, p=pair: p.__setitem__(1, e.value or ""))
                    icon_button(
                        "close",
                        f"Remove identifier {pair[0] or i + 1}",
                        lambda i=i: self.remove_identifier(i),
                        color="negative",
                    )

    def add_identifier(self) -> None:
        self.identifiers.append(["", ""])
        self.draw_identifiers()

    def remove_identifier(self, index: int) -> None:
        del self.identifiers[index]
        self.draw_identifiers()

    # value ----------------------------------------------------------------------------------

    def value(self) -> BookMetadata:
        def text(element: ui.input | ui.textarea) -> str | None:
            value = str(element.value or "").strip()
            return value or None

        index = self.series_index.value
        return BookMetadata(
            title=str(self.title.value or "").strip(),
            subtitle=text(self.subtitle),
            sort_title=self.sort_title,
            contributors=[
                Contributor(name=p.name.strip(), sort_name=p.sort_name, role=p.role)
                for p in self.contributors
                if p.name.strip()
            ],
            series=text(self.series),
            series_index=float(index) if index is not None and text(self.series) else None,
            language=text(self.language),
            publisher=text(self.publisher),
            published=text(self.published),
            description=text(self.description),
            identifiers={
                k.strip(): v.strip() for k, v in self.identifiers if k.strip() and v.strip()
            },
            subjects=[s.strip() for s in str(self.subjects.value or "").split(",") if s.strip()],
        )


# -- one job, live -----------------------------------------------------------------------------


class JobWatch:
    """A small live view of one job (its event stream, followed from this server). `on_finish`
    runs once when the job ends, with the job, or with None when it can't be followed (it was
    deleted, or isn't visible to this user)."""

    def __init__(
        self,
        api: EchoBookApi,
        job_id: uuid.UUID,
        what: str,
        on_finish: Callable[[JobDetail | None], Awaitable[None] | None] | None = None,
    ) -> None:
        self.what = what
        self.on_finish = on_finish
        self.finished = False
        self.card = ui.card().classes("w-full").mark(f"job-watch-{job_id}")
        self.card.props(f'role="status" aria-label="{_attr(what)}"')
        with self.card:
            ui.label(what).classes("text-subtitle1")
            ui.label("Waiting for the job…").classes("text-caption")
        self.feed = EventFeed(
            lambda: api.job_detail_events(job_id),
            self._event,
            on_end=self._end,
        )
        follow(ui.context.client, self.feed)

    def _draw(self, job: JobDetail) -> None:
        self.card.clear()
        with self.card:
            with ui.row().classes("w-full items-center gap-2"):
                ui.label(self.what).classes("text-subtitle1")
                status_chip(job.status, status_text(job))
                ui.space()
                ui.link("Job details", f"/jobs/{job.id}").props(
                    f'aria-label="Details of {job_title(job)}"'
                )
            progress_bar(job.progress, self.what)
            if job.message:
                ui.label(job.message).classes("text-body2").props('aria-live="polite"')

    async def _event(self, event: ServerEvent) -> None:
        job = JobDetail.model_validate_json(event.data)
        with self.card:
            self._draw(job)
        if job.finished:
            await self._finish(job)

    async def _finish(self, job: JobDetail | None) -> None:
        if self.finished:
            return
        self.finished = True
        try:
            if self.on_finish is not None:
                with self.card:
                    result = self.on_finish(job)
                    if isinstance(result, Awaitable):
                        await result
        finally:
            # Not awaited here: this runs in the feed's own task, which stopping cancels.
            background_tasks.create(self.feed.stop(), name="stop job watch")

    async def _end(self, exc: ApiError | None) -> None:
        if isinstance(exc, SignInRequired):
            with self.card:
                to_sign_in()
            return
        if exc is not None and exc.status not in (403, 404):
            with self.card:
                notify_error(exc)
        if not self.finished:
            self.card.clear()
            with self.card:
                ui.label(self.what).classes("text-subtitle1")
                ui.label("This job's progress can't be followed here.").classes("text-caption")
            await self._finish(None)
