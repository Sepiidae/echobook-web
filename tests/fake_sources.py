"""A fake Audiobookshelf for the import tests, served by respx inside the test process.

The test server runs in this process (see conftest.py), so respx intercepts the requests it
makes to the "other server". Requests to the test server itself (127.0.0.1) pass through.
Everything here is made up; the address uses the reserved `.example` domain.
"""

from __future__ import annotations

import io
from collections.abc import Iterator
from contextlib import contextmanager
from typing import Any

import httpx
import respx

from . import books

ABS = "http://abs.example"
TOKEN = "fake-abs-token-never-shown-7f3a9c"
NEW_TOKEN = "fake-abs-token-second-4b8e21"
MS = 1767225600000  # a fixed moment, in milliseconds


def _jpeg() -> bytes:
    from PIL import Image  # the server's own dependency

    out = io.BytesIO()
    Image.new("RGB", (60, 90), (30, 80, 140)).save(out, "JPEG")
    return out.getvalue()


def _progress(user: str) -> list[dict[str, Any]]:
    return [
        {
            "id": f"mp-{user}",
            "userId": user,
            "libraryItemId": "li-1",
            "episodeId": None,
            "mediaItemId": "b-1",
            "mediaItemType": "book",
            "duration": 200.0,
            "progress": 0.25,
            "currentTime": 50.0,
            "isFinished": False,
            "ebookLocation": None,
            "ebookProgress": None,
            "lastUpdate": MS,
            "startedAt": MS - 86_400_000,
            "finishedAt": None,
        }
    ]


def _user(user_id: str, username: str, kind: str = "user") -> dict[str, Any]:
    return {
        "id": user_id,
        "username": username,
        "email": None,
        "type": kind,
        "isActive": True,
        "isLocked": False,
        "permissions": {},
        "mediaProgress": _progress(user_id),
        "bookmarks": [],
    }


ITEM_SUMMARY = {
    "id": "li-1",
    "libraryId": "lib-books",
    "addedAt": MS - 1000,
    "updatedAt": MS,
    "mediaType": "book",
    "media": {
        "id": "b-1",
        "metadata": {"title": "The Lantern Keeper", "authorName": "Ada Example"},
        "coverPath": "/metadata/items/li-1/cover.jpg",
        "tags": [],
        "numAudioFiles": 1,
        "ebookFormat": "epub",
    },
}
EMPTY_SUMMARY = {
    "id": "li-empty",
    "libraryId": "lib-books",
    "addedAt": MS - 2000,
    "updatedAt": MS - 2000,
    "mediaType": "book",
    "media": {"id": "b-empty", "metadata": {"title": "Notes Without Files"}, "tags": []},
}
ITEM = {
    **ITEM_SUMMARY,
    "media": {
        "id": "b-1",
        "libraryItemId": "li-1",
        "metadata": {
            "title": "The Lantern Keeper",
            "authors": [{"id": "au-1", "name": "Ada Example"}],
            "narrators": ["Sam Sample"],
            "series": [],
            "genres": ["Fiction"],
            "publishedYear": "2020",
            "description": "A made-up book for tests.",
            "language": "English",
        },
        "coverPath": "/metadata/items/li-1/cover.jpg",
        "tags": [],
        "audioFiles": [
            {
                "index": 1,
                "ino": "101",
                "metadata": {"filename": "Lantern 01.mp3", "ext": ".mp3", "size": 4000},
                "duration": 200.0,
                "mimeType": "audio/mpeg",
                "exclude": False,
            }
        ],
        "chapters": [],
        "ebookFile": {
            "ino": "102",
            "metadata": {"filename": "The Lantern Keeper.epub", "ext": ".epub", "size": 9000},
            "ebookFormat": "epub",
        },
        "duration": 200.0,
    },
    "libraryFiles": [],
}


@contextmanager
def fake_abs(*, admin: bool = False, down: bool = False) -> Iterator[respx.Router]:
    """Serve the fake Audiobookshelf while the block runs. `admin`: the token is an
    administrator's there (so it lists its users); `down`: every request fails."""
    epub = books.epub("The Lantern Keeper", "978-0-306-40615-7")
    mp3 = books.mp3(40)
    with respx.mock(assert_all_called=False) as router:
        router.route(host="127.0.0.1").pass_through()
        if down:
            router.route(host="abs.example").respond(503)
            yield router
            return
        me = _user("u-reader", "reader", "admin" if admin else "user")
        router.get(f"{ABS}/status").respond(
            json={"app": "audiobookshelf", "serverVersion": "2.9.0", "isInit": True}
        )
        router.get(f"{ABS}/api/me").respond(json=me)
        router.get(f"{ABS}/api/libraries").respond(
            json={
                "libraries": [
                    {"id": "lib-books", "name": "Audiobooks", "mediaType": "book"},
                    {"id": "lib-pods", "name": "Podcasts", "mediaType": "podcast"},
                ]
            }
        )
        router.get(f"{ABS}/api/libraries/lib-books/items").respond(
            json={"results": [ITEM_SUMMARY, EMPTY_SUMMARY], "total": 2, "limit": 100, "page": 0}
        )
        router.get(url__regex=rf"{ABS}/api/libraries/lib-pods/items").respond(
            json={"results": [], "total": 0, "limit": 100, "page": 0}
        )
        router.get(f"{ABS}/api/items/li-1").respond(json=ITEM)
        router.get(f"{ABS}/api/items/li-empty").respond(json=EMPTY_SUMMARY)
        router.get(url__regex=rf"{ABS}/api/items/li-1/file/\d+/download").mock(
            side_effect=lambda request: httpx.Response(
                200,
                content=epub if "/102/" in request.url.path else mp3,
                headers={
                    "Content-Type": "application/epub+zip"
                    if "/102/" in request.url.path
                    else "audio/mpeg"
                },
            )
        )
        router.get(f"{ABS}/api/items/li-1/cover").respond(
            content=_jpeg(), headers={"Content-Type": "image/jpeg"}
        )
        if admin:
            users = [me, _user("u-guest", "guest")]
            router.get(f"{ABS}/api/users").respond(json={"users": users})
            for user in users:
                router.get(f"{ABS}/api/users/{user['id']}").respond(json=user)
        else:
            router.get(url__regex=rf"{ABS}/api/users.*").respond(403)
        router.route().respond(404)  # anything else (another address): not found
        yield router
