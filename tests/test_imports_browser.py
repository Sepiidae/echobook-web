"""The import wizard in a real browser, with the keyboard only: every step is reached and used
without a mouse, and each step (the preview with its mapping and statuses included) passes the
layout and WCAG AA contrast checks in both themes.

The fake Audiobookshelf (fake_sources.py) is served by respx in this process, where the test
server runs; the web client runs as its own process (see test_layout.py).
"""

from __future__ import annotations

import os
from pathlib import Path

import pytest

from echobook_web.api import EchoBookApi

from .fake_sources import ABS, TOKEN, fake_abs
from .test_layout import browser, low_contrast, overflow, settle, sign_in, web_process

__all__ = ["browser", "web_process"]  # fixtures, used by name


async def press(page: object, name: str, role: str = "button") -> None:
    """Focus a control and activate it with the keyboard."""
    target = page.get_by_role(role, name=name)  # type: ignore[attr-defined]
    await target.focus()
    await page.keyboard.press("Enter")  # type: ignore[attr-defined]


async def check(page: object, where: str, failures: dict[str, object], shots: str | None) -> None:
    await settle(page)
    measured = await overflow(page)
    if int(measured["scroll"]) > int(measured["client"]):  # type: ignore[call-overload]
        failures[f"{where}: scrolls sideways"] = measured
    if faint := await low_contrast(page):
        failures[f"{where}: low contrast"] = faint
    if shots:
        Path(shots).mkdir(parents=True, exist_ok=True)
        await page.screenshot(path=str(Path(shots) / f"wizard-{where}.png"), full_page=True)  # type: ignore[attr-defined]


@pytest.mark.parametrize(("theme", "width"), [("dark", 1280), ("light", 1280), ("dark", 360)])
async def test_the_wizard_with_the_keyboard(
    theme: str, width: int, web_process: str, admin: EchoBookApi, browser: object
) -> None:
    location = (await admin.storage())[0]
    repo = await admin.create_repo("Audiobooks", location.id)
    await admin.create_user("reader", "reader password 123", display_name="Reader")
    await admin.add_share(repo.id, username="reader")
    context = await browser.new_context(viewport={"width": width, "height": 900})  # type: ignore[attr-defined]
    await sign_in(context, web_process, theme)
    page = await context.new_page()
    shots = os.environ.get("ECHOBOOK_SCREENSHOTS")
    failures: dict[str, object] = {}
    tag = f"{theme}-{width}"
    with fake_abs(admin=True):
        await page.goto(web_process + "/import/new")
        await page.get_by_text("Step 1 of 7: Source").wait_for()
        assert await page.get_by_role("link", name="Import guide (opens in a new tab)").count()
        await check(page, f"{tag}-1-source", failures, shots)
        await press(page, "Audiobookshelf A server")
        await page.get_by_text("Step 2 of 7: Where").wait_for()
        await page.get_by_label("Address (URL)").focus()
        await page.keyboard.type(ABS)
        await check(page, f"{tag}-2-where", failures, shots)
        await press(page, "Next")
        await page.get_by_text("Step 3 of 7: Sign-in").wait_for()
        await page.get_by_label("API token").focus()
        await page.keyboard.type(TOKEN)
        await check(page, f"{tag}-3-sign-in", failures, shots)
        await press(page, "Next")
        await page.get_by_text("Step 4 of 7: Library").wait_for()
        await check(page, f"{tag}-4-library", failures, shots)
        await press(page, "Next")
        await page.get_by_text("Step 5 of 7: Test").wait_for()
        await press(page, "Save and test the connection")
        await page.get_by_text("Connected.").wait_for(timeout=20_000)
        # The token is gone from the page once it is saved.
        assert TOKEN not in await page.content()
        await check(page, f"{tag}-5-test", failures, shots)
        await press(page, "Next")
        await page.get_by_text("The Lantern Keeper").wait_for(timeout=20_000)
        await check(page, f"{tag}-6-preview", failures, shots)
        await press(page, "Next")
        await page.get_by_text("Step 7 of 7: Start").wait_for()
        await check(page, f"{tag}-7-start", failures, shots)
        await press(page, "Start import")
        await page.wait_for_url(f"{web_process}/import/*", timeout=20_000)
        await page.get_by_text("Last synced").wait_for(timeout=60_000)
        await check(page, f"{tag}-8-connection", failures, shots)
        await press(page, "Records", role="tab")
        await page.get_by_text("Showing 1 of 1.").wait_for(timeout=60_000)
        await check(page, f"{tag}-9-records", failures, shots)
        assert TOKEN not in await page.content()
    await context.close()
    assert not failures, failures
