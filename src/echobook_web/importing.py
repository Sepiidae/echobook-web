"""Client for the server's import connections (`/api/v1/imports`): bringing books, and reading
progress, in from another library server (Audiobookshelf, Calibre, Kavita, Komga and others).

Kept apart from `api.py` so the pages can be driven entirely by `GET /imports/kinds`: a kind the
server adds appears here without a code change.

Credentials are write-only. They are passed in as `SecretStr` (so they never show in a repr, a
log line or a traceback), revealed only while the request body is built, and the server never
sends them back: a connection lists only the *names* of the credentials it has saved.
"""

from __future__ import annotations

import uuid
from datetime import datetime
from typing import Any, Literal
from urllib.parse import urlencode

from pydantic import BaseModel, SecretStr

from .api import EchoBookApi, Job

RecordStatus = Literal["queued", "imported", "duplicate", "rejected", "failed"]
RECORD_STATUSES: tuple[RecordStatus, ...] = (
    "queued",
    "imported",
    "duplicate",
    "rejected",
    "failed",
)
PREVIEW_LIMIT = 100  # the server's maximum


class ImportKind(BaseModel):
    """What can be imported from, and what a connection to it needs."""

    kind: str
    label: str
    url: bool  # reached at a URL; False: a folder on the EchoBook server
    username: bool
    credentials: list[str]
    # Each entry: one of these must be given ("username" counts as a field).
    required: list[list[str]]
    admin_only: bool


class ImportConfig(BaseModel):
    url: str | None = None
    path: str | None = None
    username: str | None = None
    library_ids: list[str] | None = None  # None: every library
    auto_approve: bool | None = None  # None: follow the repo's rule
    import_progress: bool = True


class Connection(BaseModel):
    id: uuid.UUID
    name: str
    kind: str
    repo_id: uuid.UUID
    config: ImportConfig
    credentials: list[str]  # the names of the saved ones, never their values
    user_map: dict[str, uuid.UUID]
    cursor: datetime | None
    last_synced_at: datetime | None
    last_checked_at: datetime | None
    last_error: str
    last_job_id: uuid.UUID | None
    created_at: datetime
    updated_at: datetime


class SourceServer(BaseModel):
    name: str
    version: str | None
    user: str | None
    is_admin: bool
    capabilities: list[str] = []


class TestResult(BaseModel):
    ok: bool
    error: str
    server: SourceServer | None


class SourceLibrary(BaseModel):
    id: str
    name: str
    kind: str
    selected: bool


class SourceUser(BaseModel):
    id: str
    username: str
    email: str | None = None
    display_name: str | None = None
    is_admin: bool = False
    disabled: bool = False
    mapped_to: uuid.UUID | None
    suggested: uuid.UUID | None

    @property
    def label(self) -> str:
        if self.display_name and self.display_name != self.username:
            return f"{self.display_name} ({self.username})"
        return self.username


class PreviewBook(BaseModel):
    source_id: str
    title: str
    authors: list[str]
    kind: str
    formats: list[str]
    files: int
    size: int | None
    updated_at: datetime | None = None
    status: str  # new, changed, unchanged, pending, duplicate, rejected, removed, no_files
    book_id: uuid.UUID | None


class Preview(BaseModel):
    server: SourceServer
    libraries: list[SourceLibrary]
    users: list[SourceUser]
    books: list[PreviewBook]
    more: bool
    counts: dict[str, int]


class ImportRecord(BaseModel):
    id: uuid.UUID
    source_id: str
    title: str
    status: str
    book_id: uuid.UUID | None
    item_id: uuid.UUID | None
    error: str
    source_updated_at: datetime | None
    updated_at: datetime


class RecordPage(BaseModel):
    items: list[ImportRecord]
    total: int


class Started(BaseModel):
    connection: Connection
    job: Job


class RepoRule(BaseModel):
    """A repo as far as importing cares: whether you manage it, and whether it approves new
    books by itself."""

    id: uuid.UUID
    name: str
    my_permission: str
    auto_approve: bool = False


def reveal(credentials: dict[str, SecretStr | None]) -> dict[str, str | None]:
    """The request's credentials, revealed here and nowhere else. None removes one."""
    return {
        name: (value.get_secret_value() if value is not None else None)
        for name, value in credentials.items()
    }


class ImportsApi:
    """`/api/v1/imports`, over a signed-in `EchoBookApi` (its tokens and error handling)."""

    def __init__(self, api: EchoBookApi) -> None:
        self.api = api

    async def kinds(self) -> list[ImportKind]:
        return await self.api._list("/imports/kinds", ImportKind)

    async def connections(self) -> list[Connection]:
        return await self.api._list("/imports", Connection)

    async def connection(self, connection_id: uuid.UUID) -> Connection:
        return await self.api._get(f"/imports/{connection_id}", Connection)

    async def create(
        self,
        name: str,
        kind: str,
        repo_id: uuid.UUID,
        config: dict[str, Any],
        credentials: dict[str, SecretStr | None],
    ) -> Connection:
        body = {
            "name": name,
            "kind": kind,
            "repo_id": str(repo_id),
            "config": {k: v for k, v in config.items() if v is not None},
            "credentials": {k: v for k, v in reveal(credentials).items() if v},
        }
        return await self.api._send_json("POST", "/imports", body, Connection)

    async def update(
        self,
        connection_id: uuid.UUID,
        *,
        name: str | None = None,
        repo_id: uuid.UUID | None = None,
        config: dict[str, Any] | None = None,
        credentials: dict[str, SecretStr | None] | None = None,
        user_map: dict[str, uuid.UUID | None] | None = None,
    ) -> Connection:
        """Change a connection. Only what is given changes. Changing the URL or folder drops
        every credential that isn't given again; moving it to another repo starts its import
        records afresh."""
        body: dict[str, Any] = {}
        if name is not None:
            body["name"] = name
        if repo_id is not None:
            body["repo_id"] = str(repo_id)
        if config is not None:
            body["config"] = config
        if credentials:
            body["credentials"] = reveal(credentials)
        if user_map is not None:
            body["user_map"] = {k: str(v) if v else None for k, v in user_map.items()}
        return await self.api._send_json("PATCH", f"/imports/{connection_id}", body, Connection)

    async def delete(self, connection_id: uuid.UUID) -> None:
        """Forget a connection (the books it brought in stay). 409 while it is importing."""
        await self.api._request("DELETE", f"/imports/{connection_id}")

    async def test(self, connection_id: uuid.UUID) -> TestResult:
        """Connect and sign in. A failure is an answer (`ok` False, with the reason)."""
        return await self.api._send_json("POST", f"/imports/{connection_id}/test", None, TestResult)

    async def preview(self, connection_id: uuid.UUID, limit: int = 25) -> Preview:
        """What an import would do, changing nothing. 502 when the source can't be reached."""
        path = f"/imports/{connection_id}/preview?limit={min(max(limit, 1), PREVIEW_LIMIT)}"
        return await self.api._send_json("POST", path, None, Preview)

    async def sync(self, connection_id: uuid.UUID, full: bool = False) -> Started:
        """Queue an import (or a re-sync; `full` looks at every book again). 409 while one from
        this connection is running."""
        path = f"/imports/{connection_id}/sync"
        return await self.api._send_json("POST", path, {"full": full}, Started)

    async def records(
        self,
        connection_id: uuid.UUID,
        status: RecordStatus | None = None,
        limit: int = 50,
        offset: int = 0,
    ) -> RecordPage:
        query: dict[str, Any] = {"limit": limit, "offset": offset}
        if status:
            query["status"] = status
        return await self.api._get(
            f"/imports/{connection_id}/records?{urlencode(query)}", RecordPage
        )

    async def repos(self) -> list[RepoRule]:
        return await self.api._list("/repos", RepoRule)
