"""Voice samples in a real browser: Play sample fetches the audio and hands it to the page's
`<audio>` element. The tests in test_speech.py stand in for the browser, so they can't catch a
script that fails in one (the element lookup once broke when NiceGUI changed its element ids).
"""

from __future__ import annotations

from echobook_web.api import EchoBookApi
from echobook_web.tts import Speech

from .test_layout import browser, sign_in, web_process
from .test_speech import Fakes, fakes

__all__ = ["browser", "fakes", "web_process"]  # fixtures, used by name


async def test_play_sample_reaches_the_audio_element(
    web_process: str, admin: EchoBookApi, browser: object, fakes: Fakes
) -> None:
    speech = Speech(admin)
    await speech.create_provider(
        {
            "name": "Speech",
            "base_url": "http://speech.example/v1",
            "model": "tts-1",
            "voices": ["alloy", "nova"],
            "default_voice": "alloy",
        }
    )
    context = await browser.new_context(viewport={"width": 1280, "height": 900})  # type: ignore[attr-defined]
    await sign_in(context, web_process, "dark")
    page = await context.new_page()
    errors: list[str] = []
    page.on("pageerror", lambda error: errors.append(str(error)))
    await page.goto(web_process + "/account")
    button = page.get_by_role("button", name="Play a sample of this voice")
    await button.click()
    # The audio reaches the element: it is shown, with the sample as its source.
    audio = page.locator("audio[aria-label='Sample of this voice']")
    await audio.and_(page.locator("audio:not([hidden])")).wait_for(timeout=15_000)
    assert (await audio.get_attribute("src") or "").startswith("blob:")
    # And the button stops spinning: the script answered instead of timing out.
    await page.locator(".q-btn--loading").wait_for(state="detached", timeout=5_000)
    assert not errors
    assert [request.voice for request in fakes.client.requests] == ["alloy"]
    await context.close()
