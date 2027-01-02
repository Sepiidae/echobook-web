"""A real echobook-server, started in-process with uvicorn on a free port for each test, with its
data (SQLite database, keys, the default library) in a temporary directory.

There are no public job kinds yet, so the server gets test ones (see `registry`), run by its own
in-process worker. `enqueue` queues jobs straight into its database, as a feature would."""

import asyncio
import gzip
import io
import os
import socket
import threading
import time
import uuid
from collections.abc import AsyncIterator, Awaitable, Callable, Iterator
from dataclasses import dataclass
from pathlib import Path
from typing import Any

import httpx
import httpx2
import pytest
import uvicorn
from echobook_server.app import create_app
from echobook_server.catalogs import CatalogHttp, MemoryCache
from echobook_server.config import Settings as ServerSettings
from echobook_server.db import make_engine, make_sessionmaker
from echobook_server.jobs import JobContext, Registry, TaskHandle, default_registry
from echobook_server.services import jobs as job_service
from fastapi import FastAPI
from nicegui import core, ui
from nicegui.client import Client
from nicegui.testing.general import nicegui_reset_globals, prepare_simulation
from nicegui.testing.user import User

from echobook_web.api import EchoBookApi
from echobook_web.config import Settings as WebSettings
from echobook_web.ui import register

from . import books

CATALOG_FIXTURES = Path(__file__).parent / "fixtures" / "catalogs"

ADMIN = "admin"
ADMIN_PASSWORD = "correct horse battery staple"


def _free_port() -> int:
    with socket.socket() as sock:
        sock.bind(("127.0.0.1", 0))
        port: int = sock.getsockname()[1]
        return port


# Jobs of this kind stay queued: no worker knows it, so tests can control them at leisure.
IDLE_KIND = "test.idle"


async def _steps(ctx: JobContext) -> dict[str, Any]:
    """A few short tasks, with progress on the way."""
    n = int(ctx.params.get("n", 3))
    pause = float(ctx.params.get("sleep", 0.2))
    await ctx.plan([(f"t{i}", f"Step {i + 1}") for i in range(n)])
    for i in range(n):

        async def step(task: TaskHandle) -> None:
            await asyncio.sleep(pause)
            await task.progress(50, "half way")
            await asyncio.sleep(pause)

        await ctx.run_task(f"t{i}", step, label=f"Step {i + 1}")
    return {"steps": n}


async def _hold(ctx: JobContext) -> None:
    """Runs until it is cancelled or paused (or a minute passes)."""
    for tick in range(1200):
        await ctx.checkpoint()
        await ctx.progress(min(tick, 99), f"tick {tick}")
        await asyncio.sleep(0.05)


def registry() -> Registry:
    """The server's job kinds, plus the test ones."""
    kinds = Registry()
    for name in default_registry.names():
        kind = default_registry.get(name)
        assert kind is not None
        kinds.register(name, kind.handler, concurrency=kind.concurrency)
    kinds.register("test.steps", _steps, concurrency=2)
    kinds.register("test.hold", _hold, concurrency=2)
    return kinds


def _jpeg() -> bytes:
    """A tiny JPEG (the server checks covers are raster images by their bytes)."""
    from PIL import Image  # the server's own dependency

    out = io.BytesIO()
    Image.new("RGB", (20, 30), (20, 90, 160)).save(out, "JPEG")
    return out.getvalue()


class CatalogSites:
    """Stands in for the public-domain catalogs' sites, matched on paths only: nothing reaches
    the network. Project Gutenberg's offline catalog is missing until `gutenberg_ready`."""

    def __init__(self) -> None:
        self.gutenberg_ready = False
        self.requests: list[httpx.Request] = []

    def handle(self, request: httpx.Request) -> httpx.Response:
        self.requests.append(request)
        path, params = request.url.path, request.url.params
        if path.endswith("/feeds/pg_catalog.csv.gz") and self.gutenberg_ready:
            body = gzip.compress((CATALOG_FIXTURES / "pg_catalog.csv").read_bytes())
            return httpx.Response(200, content=body, headers={"Content-Type": "application/gzip"})
        if path.endswith("/1342/pg1342.rdf"):
            body = (CATALOG_FIXTURES / "gutenberg_1342.rdf").read_bytes()
            return httpx.Response(
                200, content=body, headers={"Content-Type": "application/rdf+xml"}
            )
        if path.endswith("/1342/pg1342-images-3.epub"):
            body = books.epub("Pride and Prejudice", "978-0-14-143951-8")
            return httpx.Response(
                200, content=body, headers={"Content-Type": "application/epub+zip"}
            )
        if path.endswith(".cover.medium.jpg") or path.startswith("/services/img/"):
            return httpx.Response(200, content=_jpeg(), headers={"Content-Type": "image/jpeg"})
        if path.endswith("/api/feed/audiobooks/") or path.endswith("/api/feed/audiobooks"):
            if params.get("id") == "253" or params.get("title", "").lower().startswith("^pride"):
                body = (CATALOG_FIXTURES / "librivox_253.json").read_bytes()
                return httpx.Response(200, content=body)
            return httpx.Response(404, json={"error": "Audiobooks could not be found"})
        if path.startswith("/metadata/"):
            return httpx.Response(
                200, content=(CATALOG_FIXTURES / "archive_metadata.json").read_bytes()
            )
        return httpx.Response(404, content=b"", headers={"Content-Type": "text/plain"})


@dataclass
class Server:
    url: str
    app: FastAPI
    settings: ServerSettings
    catalogs: CatalogSites

    @property
    def event_streams(self) -> int:
        """Job event streams the server has open."""
        count: int = self.app.state.event_streams
        return count


@pytest.fixture
def server(tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> Iterator[Server]:
    data_dir = tmp_path / "server"
    monkeypatch.setenv("ECHOBOOK_DATA_DIR", str(data_dir))
    settings = ServerSettings(  # type: ignore[call-arg]
        data_dir=data_dir,
        job_poll_seconds=0.05,
        job_events_poll_seconds=0.05,
        catalog_index_refresh_hours=0,
        catalog_request_interval_seconds=0,
        _env_file=None,
    )
    sites = CatalogSites()
    catalog_http = CatalogHttp(
        client=httpx.AsyncClient(transport=httpx.MockTransport(sites.handle)),
        cache=MemoryCache(),
        min_interval=0,
        max_attempts=1,
    )
    app = create_app(settings, registry(), catalog_http=catalog_http)
    port = _free_port()
    config = uvicorn.Config(app, host="127.0.0.1", port=port, log_level="warning", lifespan="on")
    server = uvicorn.Server(config)
    thread = threading.Thread(target=server.run, daemon=True)
    thread.start()
    deadline = time.monotonic() + 30
    while not server.started:
        if not thread.is_alive() or time.monotonic() > deadline:
            raise RuntimeError("echobook-server didn't start")
        time.sleep(0.02)
    yield Server(f"http://127.0.0.1:{port}", app, settings, sites)
    server.should_exit = True
    thread.join(timeout=10)


@pytest.fixture
def server_url(server: Server) -> str:
    return server.url


type Enqueue = Callable[..., Awaitable[uuid.UUID]]


@pytest.fixture
async def enqueue(server: Server) -> AsyncIterator[Enqueue]:
    """`await enqueue(owner_id, kind, **params)` queues a job and returns its id. The server has
    its own event loop, so this uses its own connection to the server's database."""
    engine = make_engine(server.settings.resolved_database_url())
    maker = make_sessionmaker(engine)

    async def add(owner: uuid.UUID, kind: str = "test.steps", **params: Any) -> uuid.UUID:
        async with maker() as session:
            job = await job_service.enqueue(session, kind, owner, params)
            await session.commit()
            return job.id

    yield add
    await engine.dispose()


@pytest.fixture
async def anon(server_url: str) -> AsyncIterator[EchoBookApi]:
    async with EchoBookApi(server_url, device_name="pytest") as api:
        yield api


@pytest.fixture
async def admin(server_url: str) -> AsyncIterator[EchoBookApi]:
    """Signed in as the first administrator, created through /setup."""
    async with EchoBookApi(server_url, device_name="pytest") as api:
        await api.setup(ADMIN, ADMIN_PASSWORD, display_name="Admin")
        result = await api.login(ADMIN, ADMIN_PASSWORD)
        assert result.tokens is not None
        yield api


pytest_plugins = ["nicegui.testing.user_plugin"]


def disconnect_all() -> None:
    """As if every browser tab went away."""
    for client in list(Client.instances.values()):
        for socket_id in list(client._socket_to_document_id):
            client.handle_disconnect(socket_id)


@pytest.fixture
async def web(server: Server) -> AsyncIterator[User]:
    """A simulated browser on the web client, which talks to the real server. Afterwards the
    browser disconnects, and every event stream its pages opened must close."""
    with nicegui_reset_globals():
        os.environ["NICEGUI_USER_SIMULATION"] = "true"
        try:
            prepare_simulation()
            register(WebSettings(api_url=server.url, _env_file=None))  # type: ignore[call-arg]
            ui.run(storage_secret="test-only secret")
            async with core.app.router.lifespan_context(core.app):
                transport = httpx2.ASGITransport(core.app)
                async with httpx2.AsyncClient(transport=transport, base_url="http://test") as http:
                    yield User(http)
                disconnect_all()
                deadline = time.monotonic() + 5
                while server.event_streams and time.monotonic() < deadline:
                    await asyncio.sleep(0.05)
                assert server.event_streams == 0, "a page left an event stream open"
        finally:
            os.environ.pop("NICEGUI_USER_SIMULATION", None)
