"""Audiobook generation against the real server, with its fake speech provider and fake ffmpeg
(`echobook_server.tts.testing`): nothing reaches the network and ffmpeg isn't needed. The server
runs in this process (see conftest.py), so replacing its `client_for` and `locate_ffmpeg`, as the
server's own tests do, reaches its API and its worker.

Covers Admin → Text-to-speech providers, the voice preferences, Create audiobook (chapters, a live
estimate, generating, progress), the 409/413/429 messages, the voice-sample route's security, and
the on-screen help.
"""

from __future__ import annotations

import asyncio
import re
import time
import uuid
from collections.abc import AsyncIterator
from typing import Any

import httpx2
import pytest
from echobook_server.models import TtsProvider
from echobook_server.security.crypto import SecretBox
from echobook_server.services import tts as service
from echobook_server.tts import SpeechRequest, TTSRequestError
from echobook_server.tts.testing import FakeFFmpeg, FakeSpeechClient
from nicegui import core, ui
from nicegui.testing.user import User

from echobook_web.api import ApiError, EchoBookApi
from echobook_web.pages import speech as speech_page
from echobook_web.pages.speech import (
    ADMIN_HELP,
    AUDIO_TYPES,
    USER_HELP,
    base_url_problem,
    sample_url,
    voices_from,
)
from echobook_web.tts import Generation, Preferences, Speech, generation_message, sample_message

from . import books
from .conftest import Server
from .test_library import BOB_PASSWORD, Library, add_book, bob, library
from .test_pages import notified, sign_in

__all__ = ["bob", "library"]  # fixtures

KEY = "sk-web-test-not-a-real-key"
PROVIDER: dict[str, Any] = {
    "name": "Local speech",
    "base_url": "http://tts.test/v1",
    "model": "tts-1",
    "voices": ["alloy", "nova"],
    "default_voice": "alloy",
    "api_key": KEY,
    "price_per_million_chars": "15",
}

# A small EPUB with real chapter text (as echobook-server's tests/tts_books.py).
OPF = b"""<?xml version="1.0" encoding="UTF-8"?>
<package xmlns="http://www.idpf.org/2007/opf" version="3.0" unique-identifier="id">
  <metadata xmlns:dc="http://purl.org/dc/elements/1.1/">
    <dc:identifier id="id">urn:uuid:7b0c0f5e-0000-4000-8000-000000000001</dc:identifier>
    <dc:title>The Spoken Word</dc:title>
    <dc:creator>Ada Reader</dc:creator>
    <dc:language>en</dc:language>
  </metadata>
  <manifest>
    <item id="nav" href="nav.xhtml" media-type="application/xhtml+xml" properties="nav"/>
    <item id="toc" href="toc.xhtml" media-type="application/xhtml+xml"/>
    <item id="c1" href="text/one.xhtml" media-type="application/xhtml+xml"/>
    <item id="c2" href="text/two.xhtml" media-type="application/xhtml+xml"/>
  </manifest>
  <spine><itemref idref="toc"/><itemref idref="c1"/><itemref idref="c2"/></spine>
</package>"""
NAV = b"""<?xml version="1.0" encoding="UTF-8"?>
<html xmlns="http://www.w3.org/1999/xhtml" xmlns:epub="http://www.idpf.org/2007/ops"><body>
<nav epub:type="toc"><ol>
  <li><a href="toc.xhtml">Contents</a></li>
  <li><a href="text/one.xhtml">The Beginning</a></li>
  <li><a href="text/one.xhtml#middle">The Middle</a></li>
  <li><a href="text/two.xhtml">The End</a></li>
</ol></nav></body></html>"""
TOC_PAGE = b"""<html xmlns="http://www.w3.org/1999/xhtml"><head><title>Contents</title></head>
<body><h1>Contents</h1><p>The Beginning</p><p>The Middle</p><p>The End</p></body></html>"""
ONE = b"""<?xml version="1.0" encoding="UTF-8"?>
<html xmlns="http://www.w3.org/1999/xhtml"><head><title>One</title></head>
<body><h1>One</h1><p>It was a bright cold day in April.</p>
<p>The clocks were striking thirteen.</p>
<h2 id="middle">Two</h2><p>Halfway there &amp; still going.</p></body></html>"""
TWO = b"""<html xmlns="http://www.w3.org/1999/xhtml"><body>
<h1>Three</h1><p>And so it ended.</p><p>Quietly.</p></body></html>"""


def spoken_epub() -> bytes:
    return books._zip(
        [
            ("mimetype", b"application/epub+zip"),
            ("META-INF/container.xml", books.CONTAINER),
            ("OEBPS/content.opf", OPF),
            ("OEBPS/nav.xhtml", NAV),
            ("OEBPS/toc.xhtml", TOC_PAGE),
            ("OEBPS/text/one.xhtml", ONE),
            ("OEBPS/text/two.xhtml", TWO),
        ]
    )


class Fakes:
    """The server's speech provider and ffmpeg, faked. `delay` slows every request (to keep a
    job running); `fail` makes them fail."""

    def __init__(self) -> None:
        self.client = FakeSpeechClient(b"\xff" * 512, voices=["alloy", "nova", "onyx"])
        self.ffmpeg = FakeFFmpeg()
        self.delay = 0.0
        self.fail: str | None = None

    async def synthesize(self, request: SpeechRequest) -> bytes:
        if self.delay:
            await asyncio.sleep(self.delay)
        if self.fail is not None:
            raise TTSRequestError(self.fail, status=503)
        return await self.client.synthesize(request)


@pytest.fixture
def fakes(monkeypatch: pytest.MonkeyPatch) -> Fakes:
    found = Fakes()

    def client_for(provider: TtsProvider, box: SecretBox) -> Any:
        assert service.api_key(box, provider) in (KEY, None)
        client = FakeSpeechClient(b"")
        client.synthesize = found.synthesize  # type: ignore[method-assign]
        client.list_voices = found.client.list_voices  # type: ignore[method-assign]
        return client

    monkeypatch.setattr(service, "client_for", client_for)
    monkeypatch.setattr(service, "locate_ffmpeg", lambda settings: found.ffmpeg)
    return found


@pytest.fixture
async def anonymous_browser() -> AsyncIterator[httpx2.AsyncClient]:
    transport = httpx2.ASGITransport(core.app)
    async with httpx2.AsyncClient(transport=transport, base_url="http://test") as http:
        yield http


def element(web: User, marker: str) -> Any:
    return next(iter(web.find(marker=marker).elements))


def help_links(web: User) -> set[str]:
    return {e.props.get("href") for e in web.find(marker="help-link").elements}


async def spoken_book(library: Library) -> uuid.UUID:
    return await add_book(library.admin, library.repo.id, [("Spoken.epub", spoken_epub())])


async def wait_job(api: EchoBookApi, job_id: uuid.UUID, seconds: float = 30) -> Any:
    deadline = time.monotonic() + seconds
    while True:
        job = await api.job(job_id)
        if job.finished:
            return job
        assert time.monotonic() < deadline, f"job stuck: {job.status} {job.message}"
        await asyncio.sleep(0.05)


# -- small helpers -----------------------------------------------------------------------------


def test_helpers() -> None:
    assert base_url_problem("http://tts.test/v1") is None
    assert base_url_problem("https://tts.test/openai/v1/") is None
    assert base_url_problem("http://tts.test") is not None
    assert base_url_problem("ftp://tts.test/v1") is not None
    assert voices_from("alloy, nova,\nnova , onyx,") == ["alloy", "nova", "onyx"]
    pid = uuid.uuid4()
    assert sample_url(pid, "nova", 1.5) == f"/media/tts/providers/{pid}/sample?voice=nova&speed=1.5"
    assert AUDIO_TYPES and all(t.startswith("audio/") for t in AUDIO_TYPES)
    assert "text/html" not in AUDIO_TYPES and "image/svg+xml" not in AUDIO_TYPES


def test_messages() -> None:
    assert "already being made" in generation_message(ApiError(409, "busy"))
    assert "won't fit" in generation_message(ApiError(413, "no room"))
    assert "Try again in 2 minutes" in generation_message(ApiError(429, "slow", retry_after=120))
    assert generation_message(ApiError(422, "the voice isn't offered")).startswith("The voice")
    assert sample_message(429, retry_after=1800) == (
        "You've heard enough samples for now: try again in 30 minutes."
    )
    assert sample_message(429) == "You've heard enough samples for now: try again later."
    assert "didn't answer" in sample_message(502)
    assert sample_message(422, "speed: too fast") == "Speed: too fast"


# -- the API client ----------------------------------------------------------------------------


async def test_providers_and_preferences_through_the_api(
    admin: EchoBookApi, bob: EchoBookApi, fakes: Fakes
) -> None:
    speech = Speech(admin)
    created = await speech.create_provider(PROVIDER)
    assert created.has_api_key and created.base_url == "http://tts.test/v1"
    assert KEY not in created.model_dump_json()
    (seen,) = await Speech(bob).providers()
    assert seen.base_url is None and seen.voices == ["alloy", "nova"]
    with pytest.raises(ApiError) as refused:
        await Speech(bob).create_provider({**PROVIDER, "name": "Mine"})
    assert refused.value.status == 403

    check = await speech.check_provider(created.id)
    assert check.ok and check.voices == ["alloy", "nova", "onyx"] and check.audio_bytes == 512

    prefs = Preferences(provider_id=created.id, voice="nova", speed=1.5, read_titles=False)
    assert await Speech(bob).save_preferences(prefs) == prefs
    assert await Speech(bob).preferences() == prefs
    with pytest.raises(ApiError) as bad:
        await Speech(bob).save_preferences(prefs.model_copy(update={"speed": 9.0}))
    assert bad.value.status == 422

    media_type, audio = await Speech(bob).sample(created.id)
    assert media_type == "audio/mpeg" and audio == b"\xff" * 512
    assert fakes.client.requests[-1].voice == "nova"  # bob's preference

    changed = await speech.update_provider(created.id, {"enabled": False, "clear_api_key": True})
    assert not changed.enabled and not changed.has_api_key
    assert await Speech(bob).providers() == []
    await speech.delete_provider(created.id)
    assert await speech.providers() == []


# -- Admin → Text-to-speech providers ----------------------------------------------------------


async def test_admin_adds_checks_edits_and_deletes_a_provider(
    web: User, admin: EchoBookApi, fakes: Fakes
) -> None:
    await sign_in(web)
    await web.open("/admin/tts")
    await web.should_see(marker="no-providers")
    await web.should_see(marker="providers-help")
    assert help_links(web) == {ADMIN_HELP}
    web.find(marker="add-provider").click()
    await web.should_see(marker="provider-name", retries=20)
    await web.should_see(marker="provider-form-help")
    web.find(marker="provider-name").type("Local speech")
    web.find(marker="provider-url").type("http://tts.test")
    web.find(marker="save-provider").click()
    await notified(web, "Include the API version")
    element(web, "provider-url").value = "http://tts.test/v1"
    element(web, "provider-voices").value = "alloy, nova"
    element(web, "provider-default-voice").value = "alloy"
    web.find(marker="provider-key").type(KEY)
    web.find(marker="save-provider").click()
    await notified(web, "Local speech saved")
    (provider,) = await Speech(admin).providers()
    assert provider.has_api_key and provider.voices == ["alloy", "nova"]
    await web.should_see(marker=f"provider-{provider.id}")
    await web.should_not_see(KEY)

    web.find(marker=f"check-{provider.id}").click()
    await web.should_see(marker=f"check-result-{provider.id}", retries=40)
    await web.should_see("Voices found: alloy, nova, onyx")
    web.find(marker=f"use-voices-{provider.id}").click()
    await notified(web, "Voices saved")
    assert (await Speech(admin).provider(provider.id)).voices == ["alloy", "nova", "onyx"]

    fakes.fail = "speech request failed: HTTP 503"
    await web.open("/admin/tts")
    web.find(marker=f"check-{provider.id}").click()
    await web.should_see("Couldn't connect", retries=40)

    # The key: only whether it is set, and a way to clear it.
    web.find(marker=f"edit-{provider.id}").click()
    await web.should_see("API key: set", retries=20)
    await web.should_not_see(KEY)
    web.find(marker="clear-key").click()
    web.notify.messages.clear()
    web.find(marker="save-provider").click()
    await notified(web, "Local speech saved")
    assert not (await Speech(admin).provider(provider.id)).has_api_key

    web.find(marker=f"enable-{provider.id}").click()
    await notified(web, "Local speech is off")
    assert not (await Speech(admin).provider(provider.id)).enabled

    web.find(marker=f"delete-{provider.id}").click()
    await web.should_see("Delete Local speech?", retries=20)
    web.find(kind=ui.button, content="Delete provider").click()
    await notified(web, "Deleted")
    assert await Speech(admin).providers() == []


async def test_only_admins_manage_providers(
    web: User, admin: EchoBookApi, bob: EchoBookApi
) -> None:
    await sign_in(web, "bob", BOB_PASSWORD, expect="Welcome, Bob")
    await web.open("/admin/tts")
    await web.should_see("Only administrators can manage text-to-speech providers.")
    await web.open("/account")
    await web.should_see(marker="voice-preferences")
    await web.should_see("ask an administrator to add one")


# -- voice preferences and samples -------------------------------------------------------------


async def test_voice_preferences_on_the_account_page(
    web: User, admin: EchoBookApi, fakes: Fakes
) -> None:
    provider = await Speech(admin).create_provider(PROVIDER)
    await sign_in(web)
    await web.open("/account")
    await web.should_see(marker="voice-preferences")
    await web.should_see(marker="voice-help")
    assert USER_HELP in help_links(web)
    assert element(web, "voice").value == "alloy"  # the provider's default
    element(web, "voice").value = "nova"
    element(web, "speed").value = 1.25
    web.find(marker="read-titles").click()
    web.find(marker="save-voice").click()
    await notified(web, "Voice saved")
    assert await Speech(admin).preferences() == Preferences(
        provider_id=provider.id, voice="nova", speed=1.25, read_titles=False
    )
    await web.open("/account")
    await web.should_see(marker="voice-preferences")
    assert element(web, "voice").value == "nova"

    # Play sample: the browser fetches the route; here it answers as the route would at 429.
    asked: list[str] = []

    def refused(match: re.Match[str]) -> dict[str, Any]:
        asked.append(match.string)
        return {"ok": False, "status": 429, "detail": "enough", "retry": 1200}

    web.javascript_rules[re.compile(r"/\*eb-sample\*/")] = refused
    web.find(marker="play-sample").click()
    await notified(web, "You've heard enough samples for now: try again in 20 minutes.")
    assert f"/media/tts/providers/{provider.id}/sample?voice=nova&speed=1.25" in asked[0]


async def test_sample_route_needs_a_session_and_passes_only_audio(
    web: User,
    admin: EchoBookApi,
    fakes: Fakes,
    server: Server,
    anonymous_browser: httpx2.AsyncClient,
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    provider = await Speech(admin).create_provider(PROVIDER)
    url = sample_url(provider.id, "nova", 1.0)
    ours = {"X-EchoBook-Sample": "1"}
    # No session: nothing, and the provider isn't asked.
    assert (await anonymous_browser.get(url, headers=ours)).status_code == 401
    assert fakes.client.requests == []
    await sign_in(web)
    # Not from EchoBook's pages (a link or an <audio> on another site can't add the header).
    assert (await web.http_client.get(url)).status_code == 403
    assert fakes.client.requests == []
    ok = await web.http_client.get(url, headers=ours)
    assert ok.status_code == 200 and ok.content == b"\xff" * 512
    assert ok.headers["content-type"] == "audio/mpeg"
    assert ok.headers["x-content-type-options"] == "nosniff"
    assert "sandbox" in ok.headers["content-security-policy"]
    assert ok.headers["cache-control"] == "private, no-store"
    assert fakes.client.requests[-1].voice == "nova"
    # Only a provider id goes upstream: no addresses, and odd input is refused here.
    for bad in (
        f"/media/tts/providers/{provider.id}/sample?speed=9",
        f"/media/tts/providers/{provider.id}/sample?voice={'x' * 200}",
        "/media/tts/providers/http%3A%2F%2Fevil.test/sample",
    ):
        assert (await web.http_client.get(bad, headers=ours)).status_code in (404, 422), bad
    missing = await web.http_client.get(sample_url(uuid.uuid4(), "", 1.0), headers=ours)
    assert missing.status_code == 404

    # The provider fails: 502, said plainly.
    fakes.fail = "down"
    failed = await web.http_client.get(sample_url(provider.id, "alloy", 1.0), headers=ours)
    assert failed.status_code == 502
    fakes.fail = None

    # Enough samples: 429, with Retry-After passed on.
    server.app.state.tts_samples = service.SampleDesk(1)
    assert (
        await web.http_client.get(sample_url(provider.id, "alloy", 1.5), headers=ours)
    ).status_code == 200
    limited = await web.http_client.get(sample_url(provider.id, "alloy", 2.0), headers=ours)
    assert limited.status_code == 429 and int(limited.headers["retry-after"]) > 0
    assert "enough samples" in limited.json()["detail"]

    # Whatever comes back that isn't audio is never passed on.
    async def not_audio(self: Speech, *args: Any, **kwargs: Any) -> tuple[str, bytes]:
        return "text/html", b"<script>alert(1)</script>"

    monkeypatch.setattr(speech_page.Speech, "sample", not_audio)
    html = await web.http_client.get(url, headers=ours)
    assert html.status_code == 502 and b"<script>" not in html.content


# -- Create audiobook --------------------------------------------------------------------------


async def test_create_an_audiobook(web: User, library: Library, fakes: Fakes) -> None:
    admin = library.admin
    await Speech(admin).create_provider(PROVIDER)
    book_id = await spoken_book(library)
    await sign_in(web)
    await web.open(f"/books/{book_id}")
    await web.should_see(marker="create-audiobook")
    await web.open(f"/books/{book_id}/audiobook")
    await web.should_see(marker="audiobook-help")
    assert help_links(web) == {USER_HELP}
    await web.should_see(marker="chapter-list", retries=40)
    await web.should_see("Found from the table of contents.")
    assert element(web, "include-0").value is False  # "Contents" is left out
    assert element(web, "include-1").value is True
    await web.should_see(marker="estimate-facts", retries=40)
    await web.should_see(marker="fits")

    def chapters_estimated() -> str:
        labels = [c.text for c in element(web, "estimate-facts").default_slot.children]
        return str(labels[labels.index("Chapters") + 1])

    assert chapters_estimated() == "3"
    # Changes are estimated again.
    web.find(marker="include-2").click()
    element(web, "title-3").value = "Finale"
    for _ in range(80):
        if chapters_estimated() == "2":
            break
        await asyncio.sleep(0.05)
    else:
        raise AssertionError("the estimate didn't change")

    web.find(marker="generate").click()
    await web.should_see(marker="audiobook-progress", retries=40)
    await web.should_see(marker="job-link")
    await web.should_see(marker="audiobook-ready", retries=400)
    await web.should_see(marker="characters-spoken")
    spoken = [r.input for r in fakes.client.requests]
    assert "Finale" in spoken and "The Middle" not in spoken

    book = await admin.book(book_id)
    m4b = next(f for f in book.files if f.format == "m4b")
    assert [c["title"] for c in m4b.chapters] == ["The Beginning", "Finale"]
    await web.open(f"/books/{book_id}")
    await web.should_see(marker="listen")
    await web.should_see(marker=f"file-{m4b.id}")

    (job,) = await admin.jobs(kind="audiobook")
    await web.open(f"/jobs/{job.id}")
    await web.should_see("Audiobook")
    await web.should_see(marker="result-book")


async def test_a_second_generation_is_refused_and_the_job_can_be_cancelled(
    web: User, library: Library, fakes: Fakes
) -> None:
    admin = library.admin
    await Speech(admin).create_provider(PROVIDER)
    book_id = await spoken_book(library)
    fakes.delay = 0.5
    first = await Speech(admin).generate(book_id, Generation())
    await sign_in(web)
    await web.open(f"/books/{book_id}/audiobook")
    await web.should_see(marker="fits", retries=40)
    web.find(marker="generate").click()
    await notified(web, "An audiobook is already being made for this book.")
    await web.should_see(marker="generate-problem")
    await web.should_see("Open the Jobs page")

    await web.open("/jobs")
    await web.should_see(marker=f"job-{first.job_id}")
    await web.should_see("Audiobook")
    await web.should_see(marker=f"pause-{first.job_id}")
    await web.should_see(marker=f"cancel-{first.job_id}")
    await admin.cancel_job(first.job_id)
    done = await wait_job(admin, first.job_id)
    assert done.status == "cancelled"


async def test_an_audiobook_that_wont_fit(web: User, library: Library, fakes: Fakes) -> None:
    admin = library.admin
    await Speech(admin).create_provider(PROVIDER)
    book_id = await spoken_book(library)
    location = await admin.storage_location(library.repo.location_id)
    await admin.update_storage(location.id, quota_bytes=location.used_bytes + 10)
    guess = await Speech(admin).estimate(book_id, Generation())
    assert not guess.fits
    with pytest.raises(ApiError) as refused:
        await Speech(admin).generate(book_id, Generation())
    assert refused.value.status == 413
    assert "won't fit" in generation_message(refused.value)

    await sign_in(web)
    await web.open(f"/books/{book_id}/audiobook")
    await web.should_see(marker="does-not-fit", retries=40)
    assert not element(web, "generate").enabled


async def test_readers_can_not_make_audiobooks(
    web: User, library: Library, bob: EchoBookApi, fakes: Fakes
) -> None:
    admin = library.admin
    await Speech(admin).create_provider(PROVIDER)
    book_id = await spoken_book(library)
    await admin.add_share(library.repo.id, username="bob", permission="read")
    await sign_in(web, "bob", BOB_PASSWORD, expect="Welcome, Bob")
    await web.open(f"/books/{book_id}")
    await web.should_see("The Spoken Word")
    await web.should_not_see(marker="create-audiobook")
    await web.open(f"/books/{book_id}/audiobook")
    await web.should_see("Only people who can add files to this library can make audiobooks.")


async def test_without_a_provider_the_page_says_so(web: User, library: Library) -> None:
    book_id = await spoken_book(library)
    await sign_in(web)
    await web.open(f"/books/{book_id}/audiobook")
    await web.should_see(marker="no-providers")
    await web.should_see("Add one")
