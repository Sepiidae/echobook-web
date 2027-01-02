"""Client for the server's audiobook-generation API (`/api/v1/tts` and
`/api/v1/books/{id}/audiobook`), kept beside `api.py` rather than in it: text-to-speech
providers (administrators), voice preferences, chapter review, estimates and starting a job.

The models mirror `echobook-server/openapi/v1.json`. API keys only ever go in: the server says
whether one is set (`has_api_key`) and never returns it.
"""

from __future__ import annotations

import uuid
from datetime import datetime
from typing import Any

from pydantic import BaseModel, TypeAdapter

from .api import ApiError, EchoBookApi

MIN_SPEED = 0.25
MAX_SPEED = 4.0
SAMPLE_MAX_BYTES = 5_000_000  # a sample is a short phrase: far smaller than this
SOURCE_FORMATS = ("epub", "pdf")  # what an audiobook can be made from


class Provider(BaseModel):
    id: uuid.UUID
    name: str
    model: str
    voices: list[str]
    default_voice: str
    has_api_key: bool
    price_per_million_chars: str | None
    max_chunk_chars: int
    max_concurrency: int
    enabled: bool
    base_url: str | None  # administrators only
    created_at: datetime
    updated_at: datetime


class ProviderCheck(BaseModel):
    ok: bool
    error: str | None
    voices: list[str] | None
    audio_bytes: int


class Preferences(BaseModel):
    provider_id: uuid.UUID | None = None
    voice: str = ""
    speed: float = 1.0
    read_titles: bool = True


class Chapter(BaseModel):
    index: int
    title: str
    href: str | None
    characters: int
    preview: str
    include: bool


class Chapters(BaseModel):
    file_id: uuid.UUID
    format: str
    method: str
    chapters: list[Chapter]


class ChapterChoice(BaseModel):
    index: int
    title: str | None = None
    include: bool | None = None


class Generation(BaseModel):
    """What to make: every field is optional (the server falls back on the user's preferences,
    then the provider's defaults)."""

    file_id: uuid.UUID | None = None
    provider_id: uuid.UUID | None = None
    voice: str | None = None
    speed: float | None = None
    read_titles: bool | None = None
    chapters: list[ChapterChoice] | None = None

    def body(self) -> dict[str, Any]:
        return self.model_dump(mode="json", exclude_none=True)


class Estimate(BaseModel):
    file_id: uuid.UUID
    provider_id: uuid.UUID
    voice: str
    speed: float
    read_titles: bool
    chapters: int
    characters: int
    requests: int
    duration_seconds: int
    m4b_bytes: int
    cost: str | None
    room_left_bytes: int | None
    fits: bool


class Started(BaseModel):
    job_id: uuid.UUID
    estimate: Estimate


JOB_KIND = "audiobook"


class Speech:
    """The audiobook-generation calls, made with an `EchoBookApi`'s session."""

    def __init__(self, api: EchoBookApi) -> None:
        self.api = api

    # -- providers -----------------------------------------------------------------------------

    async def providers(self) -> list[Provider]:
        """Administrators get every provider (with its address); others the enabled ones."""
        response = await self.api._request("GET", "/tts/providers")
        return TypeAdapter(list[Provider]).validate_python(response.json())

    async def provider(self, provider_id: uuid.UUID) -> Provider:
        return await self.api._get(f"/tts/providers/{provider_id}", Provider)

    async def create_provider(self, fields: dict[str, Any]) -> Provider:
        return await self.api._send_json("POST", "/tts/providers", fields, Provider)

    async def update_provider(self, provider_id: uuid.UUID, changes: dict[str, Any]) -> Provider:
        """Only the fields given change. `api_key` replaces the key; `clear_api_key` removes it."""
        return await self.api._send_json(
            "PATCH", f"/tts/providers/{provider_id}", changes, Provider
        )

    async def delete_provider(self, provider_id: uuid.UUID) -> None:
        await self.api._request("DELETE", f"/tts/providers/{provider_id}")

    async def check_provider(
        self, provider_id: uuid.UUID, voice: str | None = None
    ) -> ProviderCheck:
        body = {"voice": voice} if voice else {}
        return await self.api._send_json(
            "POST", f"/tts/providers/{provider_id}/check", body, ProviderCheck
        )

    async def sample(
        self, provider_id: uuid.UUID, voice: str | None = None, speed: float = 1.0
    ) -> tuple[str, bytes]:
        """A short spoken sample: (its media type, the audio). 429 (with `retry_after`) when the
        user has heard enough samples for now; 502 when the provider didn't answer."""
        body: dict[str, Any] = {"speed": speed}
        if voice:
            body["voice"] = voice
        response = await self.api._request("POST", f"/tts/providers/{provider_id}/sample", body)
        if len(response.content) > SAMPLE_MAX_BYTES:
            raise ApiError(502, "the sample was too big")
        media_type = response.headers.get("content-type", "").split(";", 1)[0].strip().lower()
        return media_type, response.content

    # -- preferences ---------------------------------------------------------------------------

    async def preferences(self) -> Preferences:
        return await self.api._get("/tts/preferences", Preferences)

    async def save_preferences(self, preferences: Preferences) -> Preferences:
        body = preferences.model_dump(mode="json")
        return await self.api._send_json("PUT", "/tts/preferences", body, Preferences)

    # -- generating ----------------------------------------------------------------------------

    async def chapters(self, book_id: uuid.UUID, file_id: uuid.UUID | None = None) -> Chapters:
        query = f"?file_id={file_id}" if file_id else ""
        return await self.api._get(f"/books/{book_id}/audiobook/chapters{query}", Chapters)

    async def estimate(self, book_id: uuid.UUID, choice: Generation) -> Estimate:
        return await self.api._send_json(
            "POST", f"/books/{book_id}/audiobook/estimate", choice.body(), Estimate
        )

    async def generate(self, book_id: uuid.UUID, choice: Generation) -> Started:
        """Start the job. 409: one is already running for the book; 413: it won't fit."""
        return await self.api._send_json(
            "POST", f"/books/{book_id}/audiobook", choice.body(), Started
        )


def generation_message(exc: ApiError) -> str:
    """What to tell the user when starting an audiobook was refused."""
    if exc.status == 409:
        return (
            "An audiobook is already being made for this book. Follow it on the Jobs page, "
            "or cancel it there to start again."
        )
    if exc.status == 413:
        return (
            "This audiobook won't fit in the space left in the library's storage. Leave out "
            "some chapters, or ask an administrator for more space."
        )
    if exc.status == 429:
        wait = f" Try again in {_wait(exc.retry_after)}." if exc.retry_after else ""
        return f"Too many requests for now.{wait}"
    return exc.message


def sample_message(status: int, detail: str = "", retry_after: int | None = None) -> str:
    """What to tell the user when a voice sample couldn't be played."""
    if status == 429:
        wait = f"in {_wait(retry_after)}" if retry_after else "later"
        return f"You've heard enough samples for now: try again {wait}."
    if status == 502:
        return "The text-to-speech provider didn't answer. Try again, or check the provider."
    if status == 401:
        return "Your session has ended: sign in again."
    if status == 404:
        return "That provider isn't available any more."
    text = detail or "The sample couldn't be played."
    return text[:1].upper() + text[1:]


def _wait(seconds: int | None) -> str:
    if not seconds or seconds < 90:
        return f"{seconds or 0} seconds"
    minutes = round(seconds / 60)
    return f"{minutes} minute{'s' if minutes != 1 else ''}"
