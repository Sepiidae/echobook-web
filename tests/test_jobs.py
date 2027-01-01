"""Jobs: the API client, the event feed and the Jobs pages, against a real server whose worker
runs test job kinds (see conftest.py)."""

import asyncio
import uuid
from collections.abc import AsyncGenerator, Callable

import pytest
from nicegui.testing.user import User

from echobook_web.api import ApiError, EchoBookApi, Job, JobDetail, ServerEvent, StoredTokens
from echobook_web.events import EventFeed

from .conftest import IDLE_KIND, Enqueue, Server
from .test_pages import notified, sign_in

ANN_PASSWORD = "ann password 123"


async def _ann(admin: EchoBookApi, server_url: str) -> tuple[EchoBookApi, uuid.UUID]:
    user = await admin.create_user("ann", ANN_PASSWORD, display_name="Ann")
    api = EchoBookApi(server_url, device_name="pytest")
    await api.login("ann", ANN_PASSWORD)
    return api, user.id


async def eventually(check: Callable[[], bool], what: str, seconds: float = 15) -> None:
    for _ in range(int(seconds / 0.05)):
        if check():
            return
        await asyncio.sleep(0.05)
    raise AssertionError(f"timed out waiting for {what}")


# -- API client --------------------------------------------------------------------------------


async def test_list_and_controls(admin: EchoBookApi, server_url: str, enqueue: Enqueue) -> None:
    ann, ann_id = await _ann(admin, server_url)
    job_id = await enqueue(ann_id, IDLE_KIND)

    [job] = await ann.jobs()
    assert job.id == job_id and job.status == "queued" and job.can_pause and job.can_cancel
    assert not job.can_retry and not job.can_resume
    assert await admin.jobs() == []
    assert [j.id for j in await admin.jobs(everyone=True)] == [job_id]
    with pytest.raises(ApiError) as exc:
        await ann.jobs(everyone=True)
    assert exc.value.status == 403 and "administrators" in exc.value.message
    detail = await ann.job(job_id)
    assert isinstance(detail, JobDetail) and detail.tasks == [] and detail.result is None

    paused = await ann.pause_job(job_id)
    assert paused.status == "paused" and paused.can_resume and not paused.can_pause
    assert (await ann.resume_job(job_id)).status == "queued"

    # Owners may only move their job back, within -100..0.
    assert job.priority_range(is_admin=False) == (-100, 0)
    assert job.priority_range(is_admin=True) == (-1000, 1000)
    moved = await ann.reorder_job(job_id, -10)
    assert moved.priority == -10 and moved.priority_range(is_admin=False) == (-100, -10)
    with pytest.raises(ApiError) as exc:
        await ann.reorder_job(job_id, -5)
    assert "only move this job back" in exc.value.message
    with pytest.raises(ApiError) as exc:
        await ann.reorder_job(job_id, 5)
    assert "from -100 to 0" in exc.value.message
    assert (await admin.reorder_job(job_id, 500)).priority == 500

    cancelled = await ann.cancel_job(job_id)
    assert cancelled.status == "cancelled" and cancelled.finished and cancelled.can_retry
    assert cancelled.priority_range(is_admin=True) is None
    with pytest.raises(ApiError) as exc:
        await ann.cancel_job(job_id)
    assert exc.value.status == 409 and "cancelled" in exc.value.message
    assert (await ann.retry_job(job_id)).status == "queued"
    with pytest.raises(ApiError) as exc:
        await ann.retry_job(job_id)
    assert "failed or cancelled jobs can be retried" in exc.value.message

    # Someone else's job doesn't exist, as far as you can tell.
    with pytest.raises(ApiError) as exc:
        await admin.pause_job(uuid.uuid4())
    assert exc.value.status == 404
    await ann.aclose()


async def test_live_progress_over_sse(admin: EchoBookApi, enqueue: Enqueue) -> None:
    me = await admin.me()
    # The access token has run out: the stream refreshes it like any other request.
    tokens = admin.tokens.get()
    assert tokens is not None
    admin.tokens.set(StoredTokens("not-a-token", tokens.refresh_token, tokens.expires_at))

    seen: list[Job] = []
    opened = asyncio.Event()
    feed = EventFeed(
        admin.job_events,
        lambda event: seen.append(Job.model_validate_json(event.data)),
        on_open=lambda _: opened.set(),
    )
    feed.start()
    await asyncio.wait_for(opened.wait(), 10)
    job_id = await enqueue(me.id, "test.steps", n=3, sleep=0.1)
    await eventually(lambda: bool(seen) and seen[-1].status == "done", "the job to finish")
    await feed.stop()
    assert {job.id for job in seen} == {job_id}
    assert "running" in [job.status for job in seen]
    progress = [job.progress for job in seen]
    assert progress == sorted(progress) and any(0 < p < 100 for p in progress)
    after = admin.tokens.get()
    assert after is not None and after.refresh_token != tokens.refresh_token

    # One job's stream: its current state at once, tasks included, then `gone` ends nothing here.
    details: list[JobDetail] = []
    ended: list[ApiError | None] = []
    feed = EventFeed(
        lambda: admin.job_detail_events(job_id),
        lambda event: details.append(JobDetail.model_validate_json(event.data)),
        on_end=ended.append,
    )
    feed.start()
    await eventually(lambda: bool(details), "the job's state")
    await feed.stop()
    assert details[0].status == "done" and details[0].result == {"steps": 3}
    assert [task.status for task in details[0].tasks] == ["done"] * 3
    assert [task.label for task in details[0].tasks] == ["Step 1", "Step 2", "Step 3"]

    # A job you can't see: the feed stops for good with the server's answer.
    feed = EventFeed(lambda: admin.job_detail_events(uuid.uuid4()), print, on_end=ended.append)
    feed.start()
    await eventually(lambda: bool(ended), "the feed to give up")
    assert not feed.running
    assert isinstance(ended[0], ApiError) and ended[0].status == 404


async def test_feed_reconnects_with_backoff(admin: EchoBookApi, server: Server) -> None:
    failures = 2
    errors: list[ApiError] = []
    opens: list[bool] = []

    async def flaky() -> AsyncGenerator[ServerEvent]:
        nonlocal failures
        if failures:
            failures -= 1
            raise ApiError(0, "can't reach the server")
        async for event in admin.job_events():
            yield event

    feed = EventFeed(
        flaky, print, on_open=opens.append, on_error=errors.append, initial_backoff=0.05
    )
    feed.start()
    await eventually(lambda: feed.connected, "the feed to connect")
    assert [e.message for e in errors] == ["Can't reach the server"] * 2
    assert opens == [False]
    await eventually(lambda: server.event_streams == 1, "the server to see the stream")

    # Stopping closes the connection: the server sees the stream end.
    await feed.stop()
    assert not feed.running and not feed.connected
    await eventually(lambda: server.event_streams == 0, "the stream to close", 5)


# -- pages -------------------------------------------------------------------------------------


async def test_jobs_page_shows_live_progress(
    web: User, admin: EchoBookApi, enqueue: Enqueue, server: Server
) -> None:
    me = await admin.me()
    await sign_in(web)
    await web.open("/jobs")
    await web.should_see("No jobs yet.")
    await web.should_see("Live", retries=100)

    job_id = await enqueue(me.id, "test.steps", n=2, sleep=0.3)
    await web.should_see(marker=f"job-{job_id}", retries=200)  # arrived over the stream
    await web.should_see("Test steps")
    await web.should_see("Running", retries=200)
    await web.should_see("Done", retries=300)
    await web.should_see("100%")
    await web.should_not_see("No jobs yet.")

    await web.open(f"/jobs/{job_id}")
    await web.should_see("Step 1")
    await web.should_see("Step 2")
    await web.should_see("steps: 2", retries=100)


async def test_jobs_page_controls(
    web: User, admin: EchoBookApi, enqueue: Enqueue, server_url: str
) -> None:
    ann, ann_id = await _ann(admin, server_url)
    job_id = await enqueue(ann_id, IDLE_KIND)
    await sign_in(web, "ann", ANN_PASSWORD, expect="Welcome, Ann")
    await web.open("/jobs")
    await web.should_see("Test idle")
    await web.should_see("Queued")
    await web.should_not_see(marker="all-jobs")  # not an administrator
    await web.should_not_see(marker=f"resume-{job_id}")
    await web.should_not_see(marker=f"retry-{job_id}")

    web.find(marker=f"pause-{job_id}").click()
    await web.should_see("Paused", retries=100)
    assert (await ann.job(job_id)).status == "paused"
    web.find(marker=f"resume-{job_id}").click()
    await web.should_see("Queued", retries=100)
    assert (await ann.job(job_id)).status == "queued"

    # The dialog offers only what an owner may set; the server's refusal is shown.
    web.find(marker=f"reorder-{job_id}").click()
    await web.should_see("from -100 to 0")
    await admin.reorder_job(job_id, -50)  # meanwhile, an administrator moves it back
    web.find("Priority").clear().type("-20")
    web.find(marker="submit").click()
    await notified(web, "only move this job back: its priority is -50")

    web.find(marker=f"cancel-{job_id}").click()
    await web.should_see("Cancel Test idle?")
    web.find("Cancel job").click()
    await web.should_see("Cancelled", retries=100)
    assert (await ann.job(job_id)).status == "cancelled"
    await web.should_not_see(marker=f"cancel-{job_id}")
    await web.should_not_see(marker=f"reorder-{job_id}")
    web.find(marker=f"retry-{job_id}").click()
    await web.should_see("Queued", retries=100)
    assert (await ann.job(job_id)).status == "queued"
    await ann.aclose()


async def test_admin_sees_all_users_jobs(
    web: User, admin: EchoBookApi, enqueue: Enqueue, server_url: str
) -> None:
    ann, ann_id = await _ann(admin, server_url)
    await ann.aclose()
    job_id = await enqueue(ann_id, IDLE_KIND)
    await sign_in(web)
    await web.open("/jobs")
    await web.should_see("No jobs yet.")
    web.find(marker="all-jobs").click()
    await web.should_see(marker=f"job-{job_id}", retries=100)
    await web.should_see("Owner: Ann")
    web.find(marker=f"reorder-{job_id}").click()
    await web.should_see("From -1000 to 1000")


async def test_streams_close_when_the_browser_disconnects(
    web: User, admin: EchoBookApi, enqueue: Enqueue, server: Server
) -> None:
    me = await admin.me()
    job_id = await enqueue(me.id, IDLE_KIND)
    await sign_in(web)
    for path in ("/jobs", f"/jobs/{job_id}"):
        client = await web.open(path)
        await eventually(lambda: server.event_streams == 1, f"the stream of {path}")
        for socket_id in list(client._socket_to_document_id):
            client.handle_disconnect(socket_id)
        await eventually(lambda: server.event_streams == 0, f"{path}'s stream to close", 5)


async def test_job_page_for_a_missing_job(web: User, admin: EchoBookApi) -> None:
    await sign_in(web)
    await web.open(f"/jobs/{uuid.uuid4()}")
    await web.should_see("This job doesn't exist, or it isn't yours.")
