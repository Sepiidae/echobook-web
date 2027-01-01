"""A real echobook-server, started in-process with uvicorn on a free port for each test, with its
data (SQLite database, keys, the default library) in a temporary directory."""

import os
import socket
import threading
import time
from collections.abc import AsyncIterator, Iterator
from pathlib import Path

import httpx2
import pytest
import uvicorn
from echobook_server.app import create_app
from echobook_server.config import Settings as ServerSettings
from nicegui import core, ui
from nicegui.testing.general import nicegui_reset_globals, prepare_simulation
from nicegui.testing.user import User

from echobook_web.api import EchoBookApi
from echobook_web.config import Settings as WebSettings
from echobook_web.ui import register

ADMIN = "admin"
ADMIN_PASSWORD = "correct horse battery staple"


def _free_port() -> int:
    with socket.socket() as sock:
        sock.bind(("127.0.0.1", 0))
        port: int = sock.getsockname()[1]
        return port


@pytest.fixture
def server_url(tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> Iterator[str]:
    data_dir = tmp_path / "server"
    monkeypatch.setenv("ECHOBOOK_DATA_DIR", str(data_dir))
    settings = ServerSettings(data_dir=data_dir, _env_file=None)  # type: ignore[call-arg]
    port = _free_port()
    config = uvicorn.Config(
        create_app(settings), host="127.0.0.1", port=port, log_level="warning", lifespan="on"
    )
    server = uvicorn.Server(config)
    thread = threading.Thread(target=server.run, daemon=True)
    thread.start()
    deadline = time.monotonic() + 30
    while not server.started:
        if not thread.is_alive() or time.monotonic() > deadline:
            raise RuntimeError("echobook-server didn't start")
        time.sleep(0.02)
    yield f"http://127.0.0.1:{port}"
    server.should_exit = True
    thread.join(timeout=10)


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


@pytest.fixture
async def web(server_url: str) -> AsyncIterator[User]:
    """A simulated browser on the web client, which talks to the real server."""
    with nicegui_reset_globals():
        os.environ["NICEGUI_USER_SIMULATION"] = "true"
        try:
            prepare_simulation()
            register(WebSettings(api_url=server_url, _env_file=None))  # type: ignore[call-arg]
            ui.run(storage_secret="test-only secret")
            async with core.app.router.lifespan_context(core.app):
                transport = httpx2.ASGITransport(core.app)
                async with httpx2.AsyncClient(transport=transport, base_url="http://test") as http:
                    yield User(http)
        finally:
            os.environ.pop("NICEGUI_USER_SIMULATION", None)
