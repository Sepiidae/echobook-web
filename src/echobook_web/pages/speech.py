"""Audiobooks spoken by a text-to-speech service: Admin → Text-to-speech providers, the voice
preferences on the account page, and Create audiobook for a book (chapter review, a live
estimate, then the job's progress).

Voice samples reach the browser through `GET /media/tts/providers/{id}/sample`, which asks the
API (with the browser's own session, like the other media routes) and passes on only audio. It
only ever asks the API's sample route for a provider id, so it is no open proxy, and it needs the
`X-EchoBook-Sample: 1` header, which a page on another site can't send: nobody can spend a
user's sample allowance from elsewhere. The page fetches the sample, then plays it in an
`<audio>` element, so a refusal (429: enough samples for now) can be told to the user.
"""

from __future__ import annotations

import json
import uuid
from collections.abc import Awaitable, Callable
from typing import Any
from urllib.parse import urlencode, urlsplit

from fastapi import Query, Request, Response
from fastapi.responses import RedirectResponse
from nicegui import app, ui

from .. import media
from ..api import ApiError, BookDetail, EchoBookApi, JobDetail, ServerEvent, SignInRequired, User
from ..config import Settings
from ..events import EventFeed
from ..shell import (
    Page,
    attempt,
    confirm,
    fetch,
    human_bytes,
    modal,
    no_access,
    notify_error,
    section,
    shell,
    to_sign_in,
    toolbar,
)
from ..tts import (
    MAX_SPEED,
    MIN_SPEED,
    SOURCE_FORMATS,
    Chapter,
    ChapterChoice,
    Estimate,
    Generation,
    Preferences,
    Provider,
    Speech,
    generation_message,
    sample_message,
)
from .jobs import follow, progress_bar, status_chip, status_text, time_left
from .widgets import duration

SAMPLE_HEADER = "x-echobook-sample"
# What a sample may be sent to the browser as: audio, and nothing else.
AUDIO_TYPES = frozenset(t for t in media.SAFE_TYPES if t.startswith("audio/")) | {"audio/wav"}
# Share of the job's progress that is speaking (the rest is assembling and storing).
SPEAKING_SHARE = 95
# The guides (the user guide in the umbrella repository): how to make an audiobook, and how
# administrators set up providers.
GUIDE = "https://github.com/Sepiidae/echobook/blob/main/docs/guide/audiobooks.md"
USER_HELP = GUIDE + "#create-an-audiobook"
ADMIN_HELP = GUIDE + "#set-up-text-to-speech-providers-administrators"


def _attr(text: str) -> str:
    return text.replace('"', "'")


def can_make_audiobook(book: BookDetail, permission: str) -> bool:
    """Whether the book page offers Create audiobook: write access and a text to read."""
    return permission in ("write", "manage") and any(f.format in SOURCE_FORMATS for f in book.files)


def sample_url(provider_id: uuid.UUID, voice: str, speed: float) -> str:
    query = urlencode({"voice": voice, "speed": f"{speed:g}"})
    return f"/media/tts/providers/{provider_id}/sample?{query}"


def speed_of(value: Any) -> float:
    try:
        speed = float(value)
    except (TypeError, ValueError):
        return 1.0
    return min(MAX_SPEED, max(MIN_SPEED, speed))


def base_url_problem(value: str) -> str | None:
    """Why a provider address won't do, or None. The API version belongs in it (…/v1)."""
    parts = urlsplit(value.strip())
    if parts.scheme not in ("http", "https") or not parts.netloc:
        return "Start the address with http:// or https://"
    if "/v1" not in parts.path:
        return "Include the API version in the address, e.g. …/v1"
    return None


def voices_from(text: str) -> list[str]:
    found: list[str] = []
    for part in text.replace("\n", ",").split(","):
        name = part.strip()
        if name and name not in found:
            found.append(name)
    return found


# -- voice samples -----------------------------------------------------------------------------

# Fetches the sample through the media route, then plays it. The marker comment lets tests
# stand in for the browser.
PLAY_SAMPLE_JS = (
    "/*eb-sample*/ return await (async (id, url) => { try {"
    "const audio = getHtmlElement(id);"
    "if (!audio) return {ok: false, status: 0, detail: 'the page changed: try again'}; let r;"
    "try { r = await fetch(url, {credentials: 'same-origin', headers: {'X-EchoBook-Sample': '1'}});"
    "} catch (e) { return {ok: false, status: 0, detail: 'the sample could not be fetched'}; }"
    "if (!r.ok) { let detail = ''; try { detail = (await r.json()).detail || ''; } catch (e) {}"
    "return {ok: false, status: r.status, detail: detail,"
    " retry: parseInt(r.headers.get('Retry-After') || '0') || null}; }"
    "const blob = await r.blob();"
    "if (!blob.type.startsWith('audio/')) return {ok: false, status: 502, detail: ''};"
    "if (audio.dataset.blob) URL.revokeObjectURL(audio.dataset.blob);"
    "audio.dataset.blob = URL.createObjectURL(blob); audio.src = audio.dataset.blob;"
    "audio.hidden = false; try { await audio.play(); } catch (e) {}"
    "return {ok: true};"
    "} catch (e) { return {ok: false, status: 0, detail: 'the sample could not be played'}; }"
    "})({id}, {url})"
)


class SamplePlayer:
    """A Play sample button and the `<audio>` element it plays into (hidden until then)."""

    def __init__(self, what: str, source: Callable[[], tuple[uuid.UUID, str, float] | None]):
        self.source = source
        with ui.column().classes("w-full gap-2"):
            self.button = (
                ui.button("Play sample", icon="play_arrow", on_click=self.play)
                .props(f'outline aria-label="Play a sample of {_attr(what)}"')
                .mark("play-sample")
            )
            self.audio = (
                ui.element("audio")
                .props(f'controls hidden preload="none" aria-label="Sample of {_attr(what)}"')
                .style("width: 100%; max-width: 360px")
                .mark("sample-audio")
            )

    async def play(self) -> None:
        chosen = self.source()
        if chosen is None:
            ui.notify("Choose a provider first", type="warning")
            return
        provider_id, voice, speed = chosen
        self.button.props("loading")
        code = PLAY_SAMPLE_JS.replace("{id}", json.dumps(self.audio.id)).replace(
            "{url}", json.dumps(sample_url(provider_id, voice, speed))
        )
        try:
            result = await ui.run_javascript(code, timeout=60)
        except TimeoutError:
            result = {"ok": False, "status": 0, "detail": "the sample took too long"}
        finally:
            self.button.props(remove="loading")
        if not isinstance(result, dict) or result.get("ok"):
            return
        retry = result.get("retry")
        ui.notify(
            sample_message(
                int(result.get("status") or 0),
                str(result.get("detail") or ""),
                int(retry) if isinstance(retry, int | float) else None,
            ),
            type="negative",
            multi_line=True,
        )


class VoiceChooser:
    """Provider, voice, speed and whether chapter titles are read, with a sample button."""

    def __init__(
        self,
        providers: list[Provider],
        preferences: Preferences,
        on_change: Callable[[], Any] | None = None,
    ) -> None:
        self.providers = {str(p.id): p for p in providers}
        self.on_change = on_change
        wanted = str(preferences.provider_id) if preferences.provider_id else ""
        chosen = wanted if wanted in self.providers else str(providers[0].id)
        with ui.element("div").classes("eb-form-grid w-full"):
            self.provider = (
                ui.select(
                    {key: p.name for key, p in self.providers.items()},
                    value=chosen,
                    label="Provider",
                )
                .classes("w-full")
                .mark("voice-provider")
            )
            self.voice = (
                ui.select(
                    [],
                    label="Voice",
                    with_input=True,
                    new_value_mode="add-unique",
                )
                .classes("w-full")
                .mark("voice")
            )
            self.speed = (
                ui.number(
                    "Speed (1 is normal)",
                    value=speed_of(preferences.speed),
                    min=MIN_SPEED,
                    max=MAX_SPEED,
                    step=0.05,
                    format="%.2f",
                )
                .classes("w-full")
                .mark("speed")
            )
        self.titles = ui.switch("Read chapter titles aloud", value=preferences.read_titles).mark(
            "read-titles"
        )
        self._voices(chosen, preferences.voice)
        self.player = SamplePlayer("this voice", self.choice)
        self.provider.on_value_change(self._provider_changed)
        for element in (self.voice, self.speed, self.titles):
            element.on_value_change(self._changed)

    def _voices(self, key: str, wanted: str = "") -> None:
        provider = self.providers[key]
        options = list(provider.voices)
        value = wanted or provider.default_voice or (options[0] if options else "")
        if value and value not in options:
            options.append(value)
        self.voice.set_options(options, value=value or None)

    def _provider_changed(self) -> None:
        self._voices(str(self.provider.value))
        self._changed()

    def _changed(self) -> None:
        if self.on_change is not None:
            self.on_change()

    @property
    def provider_id(self) -> uuid.UUID:
        return self.providers[str(self.provider.value)].id

    @property
    def voice_name(self) -> str:
        return str(self.voice.value or "").strip()

    @property
    def speed_value(self) -> float:
        return speed_of(self.speed.value)

    def choice(self) -> tuple[uuid.UUID, str, float]:
        return self.provider_id, self.voice_name, self.speed_value

    def preferences(self) -> Preferences:
        return Preferences(
            provider_id=self.provider_id,
            voice=self.voice_name,
            speed=self.speed_value,
            read_titles=bool(self.titles.value),
        )


async def then(action: Callable[[], Any]) -> None:
    """Run a callback, awaiting it if it is async (e.g. a refreshable's `refresh`)."""
    result = action()
    if isinstance(result, Awaitable):
        await result


def help_text(text: str, url: str, mark: str) -> None:
    """A short explanation and a link to the guide, opened in a new tab."""
    with ui.row().classes("w-full items-start no-wrap gap-2").mark(mark):
        ui.icon("help_outline").classes("text-primary").props('aria-hidden="true"')
        with ui.column().classes("gap-1 min-w-0"):
            ui.label(text).classes("text-body2")
            ui.link("Read the guide (opens in a new tab)", url, new_tab=True).props(
                'rel="noopener noreferrer"'
            ).classes("text-body2").mark("help-link")


def no_providers(me: User) -> None:
    with ui.row().classes("items-center no-wrap gap-2").mark("no-providers"):
        ui.icon("info").props('aria-hidden="true"')
        if me.is_admin:
            with ui.label("No text-to-speech provider is set up yet. ").classes("text-body2"):
                ui.link("Add one", "/admin/tts")
        else:
            ui.label(
                "No text-to-speech provider is set up yet: ask an administrator to add one."
            ).classes("text-body2")


# -- account: voice preferences ----------------------------------------------------------------


async def voice_preferences(api: EchoBookApi, me: User) -> None:
    """Account page section: the defaults for new audiobooks."""
    speech = Speech(api)
    providers = await fetch(speech.providers())
    preferences = await fetch(speech.preferences())
    if providers is None or preferences is None:
        return
    providers = [p for p in providers if p.enabled]
    with section("Voice for audiobooks").mark("voice-preferences"):
        help_text(
            "The voice new audiobooks are spoken in, unless you choose another when you make "
            "one. Play a sample to hear it; each person can hear a limited number of new "
            "samples an hour.",
            USER_HELP,
            "voice-help",
        )
        if not providers:
            no_providers(me)
            return
        chooser = VoiceChooser(providers, preferences)

        async def save() -> None:
            saved = await fetch(speech.save_preferences(chooser.preferences()))
            if saved is not None:
                ui.notify("Voice saved", type="positive")

        with ui.row().classes("w-full justify-end"):
            ui.button("Save voice", icon="save", on_click=save).mark("save-voice")


# -- admin: providers --------------------------------------------------------------------------


class ProviderForm:
    """Add or edit a provider. The API key is write-only: the form says whether one is set and
    offers to replace or clear it, never what it is."""

    def __init__(self, speech: Speech, provider: Provider | None, done: Callable[[], Any]):
        self.speech = speech
        self.provider = provider
        self.done = done

    def open(self) -> None:
        p = self.provider
        with modal() as dialog, ui.card().classes("w-full").style("max-width: 640px"):
            self.dialog = dialog
            ui.label("Edit provider" if p else "Add a provider").classes("text-h6")
            help_text(
                "Any OpenAI-compatible speech service works: a hosted one, or one you run "
                "yourself such as Kokoro or openedai-speech. The address includes the API "
                "version (…/v1). The API key is stored sealed and never shown again. The price "
                "is only used for estimates.",
                ADMIN_HELP,
                "provider-form-help",
            )
            with ui.element("div").classes("eb-form-grid w-full"):
                self.name = (
                    ui.input("Name", value=p.name if p else "")
                    .props("maxlength=128")
                    .mark("provider-name")
                )
                self.base_url = (
                    ui.input(
                        "Address",
                        value=(p.base_url or "") if p else "",
                        placeholder="https://speech.example/v1",
                    )
                    .props("maxlength=1024 hint='OpenAI-compatible, including /v1'")
                    .mark("provider-url")
                )
                self.model = (
                    ui.input("Model", value=p.model if p else "tts-1")
                    .props("maxlength=128")
                    .mark("provider-model")
                )
                self.default_voice = ui.input(
                    "Default voice", value=p.default_voice if p else ""
                ).mark("provider-default-voice")
            self.voices = (
                ui.textarea(
                    "Voices",
                    value=", ".join(p.voices) if p else "",
                    placeholder="alloy, nova, onyx",
                )
                .classes("w-full")
                .props("autogrow hint='Separated by commas; Check connection can fill these in'")
                .mark("provider-voices")
            )
            ui.label("API key").classes("text-subtitle2 q-mt-sm")
            state = "set" if p and p.has_api_key else "not set"
            with ui.row().classes("items-center gap-2"):
                ui.icon("key" if state == "set" else "key_off").props('aria-hidden="true"')
                ui.label(f"API key: {state}").mark("key-state")
            self.api_key = (
                ui.input(
                    "New API key" if p and p.has_api_key else "API key (if the service needs one)",
                    password=True,
                    password_toggle_button=True,
                    placeholder="Leave empty to keep it" if p and p.has_api_key else "",
                )
                .classes("w-full")
                .props("autocomplete=new-password maxlength=4096")
                .mark("provider-key")
            )
            self.clear_key = None
            if p and p.has_api_key:
                self.clear_key = ui.checkbox("Clear the saved API key").mark("clear-key")
            with ui.element("div").classes("eb-form-grid w-full q-mt-sm"):
                self.price = (
                    ui.input(
                        "Price per million characters",
                        value=(p.price_per_million_chars or "") if p else "",
                    )
                    .props("hint='For estimates; leave empty if free'")
                    .mark("provider-price")
                )
                self.chunk = ui.number(
                    "Longest request (characters)",
                    value=p.max_chunk_chars if p else 4096,
                    min=100,
                    max=100_000,
                    step=1,
                    precision=0,
                ).mark("provider-chunk")
                self.concurrency = ui.number(
                    "Requests at a time",
                    value=p.max_concurrency if p else 2,
                    min=1,
                    max=32,
                    step=1,
                    precision=0,
                ).mark("provider-concurrency")
            self.enabled = ui.switch("Enabled", value=p.enabled if p else True).mark(
                "provider-enabled-form"
            )
            with ui.row().classes("w-full justify-end q-mt-md"):
                ui.button("Cancel", on_click=dialog.close).props("flat")
                ui.button("Save", icon="save", on_click=self.save).mark("save-provider")
        dialog.open()

    def fields(self) -> dict[str, Any] | str:
        name = str(self.name.value or "").strip()
        if not name:
            return "Give the provider a name"
        url = str(self.base_url.value or "").strip()
        if problem := base_url_problem(url):
            return problem
        model = str(self.model.value or "").strip()
        if not model:
            return "Say which model speaks (e.g. tts-1)"
        fields: dict[str, Any] = {
            "name": name,
            "base_url": url,
            "model": model,
            "voices": voices_from(str(self.voices.value or "")),
            "default_voice": str(self.default_voice.value or "").strip(),
            "price_per_million_chars": str(self.price.value or "").strip() or None,
            "max_chunk_chars": int(self.chunk.value or 4096),
            "max_concurrency": int(self.concurrency.value or 2),
            "enabled": bool(self.enabled.value),
        }
        key = str(self.api_key.value or "").strip()
        if key:
            fields["api_key"] = key
        if self.clear_key is not None and self.clear_key.value and not key:
            fields["clear_api_key"] = True
        return fields

    async def save(self) -> None:
        fields = self.fields()
        if isinstance(fields, str):
            ui.notify(fields, type="warning")
            return
        if self.provider is None:
            fields = {k: v for k, v in fields.items() if v is not None}
            saved = await fetch(self.speech.create_provider(fields))
        else:
            saved = await fetch(self.speech.update_provider(self.provider.id, fields))
        if saved is None:
            return
        self.api_key.value = ""  # the key leaves the page now
        self.dialog.close()
        ui.notify(f"{saved.name} saved", type="positive")
        await then(self.done)


class ProviderCard:
    def __init__(self, speech: Speech, provider: Provider, changed: Callable[[], Any]) -> None:
        self.speech = speech
        self.provider = provider
        self.changed = changed
        p = provider
        with (
            ui.card()
            .classes("w-full")
            .props(f'role="article" aria-label="{_attr(p.name)}"')
            .mark(f"provider-{p.id}")
        ):
            with ui.row().classes("w-full items-center gap-2"):
                ui.label(p.name).classes("text-subtitle1 eb-ellipsis col")
                self.switch = (
                    ui.switch("Enabled", value=p.enabled)
                    .props(f'aria-label="Enable {_attr(p.name)}"')
                    .mark(f"enable-{p.id}")
                )
                self.switch.on_value_change(self.toggle)
            ui.label(f"{p.model} · {p.base_url or ''}").classes("text-body2 eb-muted").style(
                "word-break: break-all"
            )
            facts = [
                ("API key", "set" if p.has_api_key else "not set"),
                ("Voices", ", ".join(p.voices) or "none listed"),
                ("Default voice", p.default_voice or "the first voice"),
                (
                    "Price",
                    f"{p.price_per_million_chars} per million characters"
                    if p.price_per_million_chars
                    else "not set",
                ),
                (
                    "Limits",
                    f"{p.max_chunk_chars:,} characters per request, {p.max_concurrency} at a time",
                ),
            ]
            with ui.element("div").classes("eb-facts text-body2").mark(f"facts-{p.id}"):
                for name, value in facts:
                    ui.label(name)
                    ui.label(value)
            with ui.row().classes("w-full gap-2 items-center"):
                ui.button("Edit", icon="edit", on_click=self.edit).props("outline").mark(
                    f"edit-{p.id}"
                )
                ui.button("Check connection", icon="network_check", on_click=self.check).props(
                    "outline"
                ).mark(f"check-{p.id}")
                ui.button("Delete", icon="delete", on_click=self.delete).props(
                    "flat color=negative"
                ).mark(f"delete-{p.id}")
            self.result = ui.column().classes("w-full gap-1").props('aria-live="polite"')
            if p.enabled:
                SamplePlayer(p.name, lambda: (p.id, p.default_voice, 1.0))
            else:
                ui.label("Turn the provider on to hear a sample.").classes("text-caption")

    def edit(self) -> None:
        ProviderForm(self.speech, self.provider, self.changed).open()

    async def toggle(self, event: Any) -> None:
        wanted = bool(event.value)
        if wanted == self.provider.enabled:
            return
        saved = await fetch(self.speech.update_provider(self.provider.id, {"enabled": wanted}))
        if saved is None:
            self.switch.set_value(self.provider.enabled)
            return
        ui.notify(f"{saved.name} is {'on' if saved.enabled else 'off'}", type="positive")
        await then(self.changed)

    async def check(self) -> None:
        self.result.clear()
        with self.result:
            ui.label("Checking…").classes("text-body2")
        found = await fetch(self.speech.check_provider(self.provider.id))
        self.result.clear()
        if found is None:
            return
        with (
            self.result,
            ui.column().classes("w-full gap-1").mark(f"check-result-{self.provider.id}"),
        ):
            if found.ok:
                with ui.row().classes("items-center no-wrap gap-2"):
                    ui.icon("check_circle", color="positive").props('aria-hidden="true"')
                    ui.label(
                        f"Connected: it spoke the test phrase ({human_bytes(found.audio_bytes)} "
                        "of audio)."
                    ).classes("text-body2")
            else:
                with ui.row().classes("items-start no-wrap gap-2").props('role="alert"'):
                    ui.icon("error", color="negative").props('aria-hidden="true"')
                    ui.label(f"Couldn't connect: {found.error or 'no answer'}").classes(
                        "text-body2"
                    )
            if found.voices:
                ui.label(f"Voices found: {', '.join(found.voices)}").classes("text-body2")
                if found.voices != self.provider.voices:
                    voices = found.voices

                    async def use() -> None:
                        changes = {"voices": voices}
                        if self.provider.default_voice not in voices:
                            changes["default_voice"] = voices[0]  # type: ignore[assignment]
                        saved = await fetch(self.speech.update_provider(self.provider.id, changes))
                        if saved is not None:
                            ui.notify("Voices saved", type="positive")
                            await then(self.changed)

                    ui.button("Use these voices", icon="playlist_add_check", on_click=use).props(
                        "outline"
                    ).mark(f"use-voices-{self.provider.id}")
            elif found.ok:
                ui.label("The service doesn't list its voices: type them in with Edit.").classes(
                    "text-caption"
                )

    async def delete(self) -> None:
        sure = await confirm(
            f"Delete {self.provider.name}? Audiobooks still being made with it will fail.",
            "Delete provider",
        )
        if sure and await attempt(self.speech.delete_provider(self.provider.id), "Deleted"):
            await then(self.changed)


# -- a book: Create audiobook ------------------------------------------------------------------


class AudiobookProgress:
    """Live progress of an audiobook job: characters spoken (from the job's progress and the
    estimate), the chapter being spoken, time left, and a link to the job."""

    def __init__(self, api: EchoBookApi, job_id: uuid.UUID, estimate: Estimate, book_id: uuid.UUID):
        self.job_id = job_id
        self.estimate = estimate
        self.book_id = book_id
        self.card = (
            ui.card()
            .classes("w-full")
            .props('role="status" aria-label="Audiobook progress"')
            .mark("audiobook-progress")
        )
        with self.card:
            ui.label("Making the audiobook").classes("text-h6")
            ui.label("Waiting for the job to start…").classes("text-body2")
            self._job_link()
        self.finished = False
        self.feed = EventFeed(lambda: api.job_detail_events(job_id), self._event, on_end=self._end)
        follow(ui.context.client, self.feed)

    def _job_link(self) -> None:
        ui.link("Job details", f"/jobs/{self.job_id}").props(
            'aria-label="Details of the audiobook job"'
        ).mark("job-link")

    def spoken(self, job: JobDetail) -> int:
        total = self.estimate.characters
        if job.status == "done":
            done = (job.result or {}).get("characters")
            return int(done) if isinstance(done, int) else total
        return min(total, round(total * min(job.progress, SPEAKING_SHARE) / SPEAKING_SHARE))

    def draw(self, job: JobDetail) -> None:
        self.card.clear()
        with self.card:
            with ui.row().classes("w-full items-center gap-2"):
                ui.label("Making the audiobook").classes("text-h6")
                status_chip(job.status, status_text(job))
            progress_bar(job.progress, "Audiobook")
            parts = [f"{self.spoken(job):,} of {self.estimate.characters:,} characters spoken"]
            if job.status == "running" and (left := time_left(job.eta_at)):
                parts.append(left)
            ui.label(" · ".join(parts)).classes("text-body2").mark("characters-spoken")
            if job.message:
                ui.label(job.message).classes("text-body2").mark("job-message")
            if job.status == "done":
                self._done(job)
            elif job.status in ("failed", "cancelled"):
                ui.label(
                    "The audiobook wasn't made. Retry the job from its page, or change the "
                    "choices above and generate again."
                ).classes("text-body2")
            self._job_link()

    def _done(self, job: JobDetail) -> None:
        result = job.result or {}
        with ui.row().classes("items-center no-wrap gap-2"):
            ui.icon("check_circle", color="positive").props('aria-hidden="true"')
            ui.label(
                f"The audiobook is ready ({duration(result.get('duration_ms'))})."
                if result.get("duration_ms")
                else "The audiobook is ready."
            ).classes("text-body1").mark("audiobook-ready")
        if result.get("sync_job_id"):
            with ui.label(
                "Read-along follows once the text has been matched to the audio: "
            ).classes("text-body2"):
                ui.link("follow that job", f"/jobs/{result['sync_job_id']}")
        with ui.row().classes("gap-2"):
            ui.button(
                "Listen",
                icon="headphones",
                on_click=lambda: ui.navigate.to(f"/read/{self.book_id}?mode=listen"),
            ).mark("listen-now")
            ui.button(
                "Back to the book",
                on_click=lambda: ui.navigate.to(f"/books/{self.book_id}"),
            ).props("outline")

    async def _event(self, event: ServerEvent) -> None:
        job = JobDetail.model_validate_json(event.data)
        self.draw(job)
        if job.finished and not self.finished:
            self.finished = True
            with self.card:
                if job.status == "done":
                    ui.notify("The audiobook is ready", type="positive")
                else:
                    ui.notify(job.message or "The audiobook wasn't made", type="negative")

    async def _end(self, exc: ApiError | None) -> None:
        with self.card:
            if isinstance(exc, SignInRequired):
                to_sign_in()
            elif exc is not None and exc.status not in (403, 404):
                notify_error(exc)


class AudiobookBuilder:
    def __init__(
        self,
        api: EchoBookApi,
        book: BookDetail,
        providers: list[Provider],
        preferences: Preferences,
    ) -> None:
        self.api = api
        self.speech = Speech(api)
        self.book = book
        self.providers = providers
        self.preferences = preferences
        self.sources = [f for f in book.files if f.format in SOURCE_FORMATS]
        self.file_id = self.sources[0].id
        self.chapters: list[Chapter] = []
        self.include: dict[int, bool] = {}
        self.titles: dict[int, str] = {}
        self.estimate: Estimate | None = None
        self.timer: ui.timer | None = None
        self.started = False

    async def build(self) -> None:
        with ui.element("div").classes("eb-audiobook w-full"):
            with ui.column().classes("gap-4 min-w-0"):
                if len(self.sources) > 1:
                    with section("Read from"):
                        source = (
                            ui.select(
                                {
                                    str(f.id): f"{f.name.rsplit('/', 1)[-1]} ({f.format.upper()})"
                                    for f in self.sources
                                },
                                value=str(self.file_id),
                                label="Source file",
                            )
                            .classes("w-full")
                            .mark("source-file")
                        )
                        source.on_value_change(self._source_changed)
                with section("Voice"):
                    self.voice = VoiceChooser(self.providers, self.preferences, self.schedule)
                self.chapter_card = section("Chapters").mark("chapters")
            with ui.column().classes("gap-4 min-w-0 eb-audiobook-side"):
                with section("Estimate").props('aria-live="polite"').mark("estimate") as card:
                    self.estimate_card = card
                    self.estimate_body = ui.column().classes("w-full gap-1")
                    self.generate_button = (
                        ui.button("Generate audiobook", icon="graphic_eq", on_click=self.generate)
                        .classes("w-full")
                        .mark("generate")
                    )
                    self.generate_button.disable()
                    self.problem = ui.column().classes("w-full gap-1").props('role="alert"')
                self.progress_area = ui.column().classes("w-full")
        await self.load_chapters()

    async def _source_changed(self, event: Any) -> None:
        self.file_id = uuid.UUID(str(event.value))
        await self.load_chapters()

    async def load_chapters(self) -> None:
        card = self.chapter_card
        card.clear()
        with card:
            ui.label("Chapters").classes("text-h6")
            ui.label("Finding the chapters…").classes("text-body2")
        try:
            found = await self.speech.chapters(self.book.id, self.file_id)
        except SignInRequired:
            to_sign_in()
            return
        except ApiError as exc:
            card.clear()
            with card:
                ui.label("Chapters").classes("text-h6")
                ui.label(exc.message).classes("text-body2").props('role="alert"').mark(
                    "chapters-error"
                )
            self.chapters = []
            self._show_estimate(None, exc.message)
            return
        self.chapters = found.chapters
        self.include = {c.index: c.include for c in found.chapters}
        self.titles = {c.index: c.title for c in found.chapters}
        card.clear()
        with card:
            self._draw_chapters(found.method)
        self.schedule()

    def _draw_chapters(self, method: str) -> None:
        how = {
            "toc": "the table of contents",
            "spine": "the book's sections",
            "outline": "the PDF's outline",
            "headings": "the headings",
            "pages": "the pages",
        }.get(method, method)
        with ui.row().classes("w-full items-center gap-2"):
            ui.label("Chapters").classes("text-h6 col")
            ui.button("All", on_click=lambda: self._set_all(True)).props(
                'flat dense aria-label="Include every chapter"'
            ).mark("include-all")
            ui.button("None", on_click=lambda: self._set_all(False)).props(
                'flat dense aria-label="Leave out every chapter"'
            ).mark("include-none")
        ui.label(
            f"Found from {how}. Leave out what shouldn't be read aloud, and fix titles as they "
            "should be spoken."
        ).classes("text-caption")
        self.boxes: dict[int, Any] = {}
        with ui.list().classes("w-full").props("separator").mark("chapter-list"):
            for chapter in self.chapters:
                self._chapter_row(chapter)

    def _chapter_row(self, chapter: Chapter) -> None:
        i = chapter.index
        with ui.item().classes("q-px-none w-full").mark(f"chapter-{i}"), ui.item_section():
            with ui.row().classes("w-full items-center no-wrap gap-2"):
                box = (
                    ui.checkbox(value=self.include[i])
                    .props(f'aria-label="Include chapter {i + 1}: {_attr(chapter.title)}"')
                    .mark(f"include-{i}")
                )
                self.boxes[i] = box

                def toggled(event: Any, i: int = i) -> None:
                    self.include[i] = bool(event.value)
                    self.schedule()

                box.on_value_change(toggled)
                title = (
                    ui.input(f"Chapter {i + 1}", value=chapter.title)
                    .classes("col min-w-0")
                    .props("dense maxlength=500")
                    .mark(f"title-{i}")
                )

                def retitled(event: Any, i: int = i) -> None:
                    self.titles[i] = str(event.value or "")
                    self.schedule()

                title.on_value_change(retitled)
            ui.label(f"{chapter.characters:,} characters").classes("text-caption")
            if chapter.preview.strip():
                with ui.expansion("Preview").classes("w-full").props("dense").mark(f"preview-{i}"):
                    ui.label(chapter.preview + ("…" if chapter.characters > 200 else "")).classes(
                        "text-body2"
                    ).style("white-space: pre-wrap")

    def _set_all(self, on: bool) -> None:
        for i, box in self.boxes.items():
            self.include[i] = on
            box.set_value(on)
        self.schedule()

    def choice(self) -> Generation:
        changes: list[ChapterChoice] = []
        for c in self.chapters:
            include = self.include.get(c.index, c.include)
            title = self.titles.get(c.index, c.title).strip()
            new_title = title if title and title != c.title else None
            if include != c.include or new_title is not None:
                changes.append(
                    ChapterChoice(
                        index=c.index,
                        title=new_title,
                        include=include if include != c.include else None,
                    )
                )
        provider_id, voice, speed = self.voice.choice()
        return Generation(
            file_id=self.file_id,
            provider_id=provider_id,
            voice=voice or None,
            speed=speed,
            read_titles=bool(self.voice.titles.value),
            chapters=changes,
        )

    def schedule(self) -> None:
        """Estimate again shortly, once the user has stopped changing things."""
        if self.timer is not None:
            self.timer.cancel()
        with self.estimate_card:
            self.timer = ui.timer(0.4, self.refresh_estimate, once=True)

    async def refresh_estimate(self) -> None:
        if not self.chapters:
            return
        if not any(self.include.values()):
            self._show_estimate(None, "Include at least one chapter.")
            return
        try:
            guess = await self.speech.estimate(self.book.id, self.choice())
        except SignInRequired:
            with self.estimate_card:
                to_sign_in()
            return
        except ApiError as exc:
            self._show_estimate(None, exc.message)
            return
        self._show_estimate(guess, None)

    def _show_estimate(self, guess: Estimate | None, problem: str | None) -> None:
        self.estimate = guess
        self.estimate_body.clear()
        with self.estimate_body:
            if guess is None:
                with ui.row().classes("items-start no-wrap gap-2").mark("estimate-problem"):
                    ui.icon("error", color="negative").props('aria-hidden="true"')
                    ui.label(problem or "No estimate yet.").classes("text-body2")
            else:
                facts = [
                    ("Length", f"about {duration(guess.duration_seconds * 1000) or '1m'}"),
                    ("Size", f"about {human_bytes(guess.m4b_bytes)}"),
                    ("Chapters", str(guess.chapters)),
                    ("Characters", f"{guess.characters:,}"),
                    ("Requests", f"{guess.requests:,}"),
                    ("Cost", f"about {guess.cost}" if guess.cost is not None else "not priced"),
                    (
                        "Space left",
                        "no limit"
                        if guess.room_left_bytes is None
                        else human_bytes(guess.room_left_bytes),
                    ),
                ]
                with ui.element("div").classes("eb-facts text-body2").mark("estimate-facts"):
                    for name, value in facts:
                        ui.label(name)
                        ui.label(value)
                if guess.fits:
                    with ui.row().classes("items-center no-wrap gap-2").mark("fits"):
                        ui.icon("check_circle", color="positive").props('aria-hidden="true"')
                        ui.label("Fits in the library's storage").classes("text-body2")
                else:
                    with ui.row().classes("items-start no-wrap gap-2").mark("does-not-fit"):
                        ui.icon("block", color="negative").props('aria-hidden="true"')
                        ui.label(
                            "Won't fit in the space left: leave out some chapters, or ask an "
                            "administrator for more space."
                        ).classes("text-body2")
        ready = guess is not None and guess.fits and not self.started
        if ready:
            self.generate_button.enable()
        else:
            self.generate_button.disable()

    async def generate(self) -> None:
        if self.started:
            return
        self.problem.clear()
        self.generate_button.disable()
        try:
            started = await self.speech.generate(self.book.id, self.choice())
        except SignInRequired:
            with self.estimate_card:
                to_sign_in()
            return
        except ApiError as exc:
            message = generation_message(exc)
            with self.problem:
                ui.label(message).classes("text-body2 text-negative").mark("generate-problem")
                if exc.status == 409:
                    ui.link("Open the Jobs page", "/jobs")
            with self.estimate_card:
                ui.notify(message, type="negative", multi_line=True, close_button="Dismiss")
            if exc.status != 409:
                self.generate_button.enable()
            return
        self.started = True
        with self.estimate_card:
            ui.notify("Making the audiobook: you can leave this page", type="positive")
        with self.progress_area:
            AudiobookProgress(self.api, started.job_id, started.estimate, self.book.id)


# -- registration ------------------------------------------------------------------------------


def register(settings: Settings) -> None:
    @ui.page("/admin/tts")
    async def providers_page() -> RedirectResponse | None:
        page = await shell(settings, "Text-to-speech providers")
        if not isinstance(page, Page):
            return page
        if not page.me.is_admin:
            no_access("Only administrators can manage text-to-speech providers.")
            return None
        speech = Speech(page.api)

        @ui.refreshable
        async def listing() -> None:
            found = await fetch(speech.providers())
            if found is None:
                return
            if not found:
                ui.label(
                    "No providers yet. Add an OpenAI-compatible text-to-speech service (a hosted "
                    "one, or one running on your own machine) to make audiobooks."
                ).classes("text-body2").mark("no-providers")
                return
            for provider in found:
                ProviderCard(speech, provider, listing.refresh)

        with ui.column().classes("w-full gap-4").style("max-width: 960px"):
            with toolbar("Text-to-speech providers"):
                ui.button(
                    "Add provider",
                    icon="add",
                    on_click=lambda: ProviderForm(speech, None, listing.refresh).open(),
                ).mark("add-provider")
            help_text(
                "Audiobooks are spoken by these services. API keys are stored sealed on the "
                "server and never shown again. Everyone can use the enabled providers; samples "
                "are limited per person per hour, because they may cost money. Check connection "
                "speaks a test phrase and lists the voices the service offers.",
                ADMIN_HELP,
                "providers-help",
            )
            await listing()
        return None

    @ui.page("/books/{book_id}/audiobook")
    async def audiobook_page(book_id: str) -> RedirectResponse | None:
        page = await shell(settings, "Create audiobook")
        if not isinstance(page, Page):
            return page
        api = page.api
        try:
            key: uuid.UUID | None = uuid.UUID(book_id)
        except ValueError:
            key = None
        book = await fetch(api.book(key)) if key else None
        if book is None:
            with ui.column().classes("q-pa-md"):
                ui.label("This book doesn't exist, or it isn't shared with you.")
            return None
        repo = await fetch(api.repo(book.repo_id))
        permission = repo.my_permission if repo else "read"
        with ui.column().classes("w-full gap-4"):
            ui.link(f"Back to {book.title}", f"/books/{book.id}").classes("text-body2 eb-ellipsis")
            toolbar(f"Create audiobook: {book.title}")
            help_text(
                "EchoBook reads the book's EPUB or PDF aloud and adds the audiobook to it as an "
                "M4B file, with read-along. Choose the chapters and the voice, check the "
                "estimate, then generate. It runs in the background: you can leave this page "
                "and follow it on the Jobs page.",
                USER_HELP,
                "audiobook-help",
            )
            if permission not in ("write", "manage"):
                no_access("Only people who can add files to this library can make audiobooks.")
                return None
            if not can_make_audiobook(book, permission):
                ui.label(
                    "An audiobook is read from the book's EPUB or PDF, and this book has neither."
                ).classes("text-body2").mark("no-source")
                return None
            speech = Speech(api)
            providers = await fetch(speech.providers())
            preferences = await fetch(speech.preferences())
            if providers is None or preferences is None:
                return None
            providers = [p for p in providers if p.enabled]
            if not providers:
                no_providers(page.me)
                return None
            await AudiobookBuilder(api, book, providers, preferences).build()
        return None

    @app.get("/media/tts/providers/{provider_id}/sample", include_in_schema=False)
    async def voice_sample(
        provider_id: uuid.UUID,
        request: Request,
        voice: str = Query("", max_length=128),
        speed: float = Query(1.0, ge=MIN_SPEED, le=MAX_SPEED),
    ) -> Response:
        """A voice sample, as audio only, asked for with the browser's own session."""
        if request.headers.get(SAMPLE_HEADER) != "1":
            return media._error(403, "samples are played only by EchoBook's pages")
        api = media.session_api(settings, request)
        if api is None:
            return media._error(401, "sign in first")
        async with api:
            try:
                media_type, audio = await Speech(api).sample(provider_id, voice or None, speed)
            except SignInRequired:
                return media._error(401, "sign in first")
            except ApiError as exc:
                if exc.status == 0:
                    return media._error(503, exc.detail, {"Retry-After": "2"})
                headers = (
                    {"Retry-After": str(exc.retry_after)}
                    if exc.status == 429 and exc.retry_after
                    else None
                )
                return media._error(exc.status, exc.detail, headers)
        if media_type not in AUDIO_TYPES:
            return media._error(502, "the provider didn't send audio")
        headers = {
            **media.safety_headers(),
            "Cache-Control": "private, no-store",
            "Content-Disposition": 'inline; filename="sample"',
        }
        return Response(audio, media_type=media_type, headers=headers)
