"""The shell (rail, library picker, search, theme) and the home shelves and library grid, in a
simulated browser against the real server."""

from nicegui import ui
from nicegui.testing.user import User

from echobook_web.api import EchoBookApi
from echobook_web.shell import rail_key, switch_target

from . import books
from .test_library import BOB_PASSWORD, Library, add_book, bob, library
from .test_pages import sign_in

__all__ = ["bob", "library"]  # fixtures

RAIL = ["home", "library", "series", "authors", "upload", "review", "jobs"]


def test_rail_paths() -> None:
    assert rail_key("/") == "home"
    assert rail_key("/library/x") == "library"
    assert rail_key("/library/x/series") == "series"
    assert rail_key("/library/x/authors") == "authors"
    assert rail_key("/books/x") == "library"
    assert rail_key("/admin/storage") == "admin"
    assert rail_key("/repos") is None
    assert switch_target("/library/a/series", "b") == "/library/b/series"
    assert switch_target("/books/x", "b") == "/library/b"
    assert switch_target("/jobs", "b") == "/jobs"


async def test_no_library_yet(web: User, admin: EchoBookApi) -> None:
    await sign_in(web)
    await web.should_see(marker="no-libraries")
    await web.should_see(marker="rail")
    web.find(marker="repo-picker")  # goes to Repositories


async def test_rail_shelves_grid_and_zoom(web: User, library: Library) -> None:
    api, repo = library.admin, library.repo
    left = await add_book(api, repo.id, [("left.epub", books.epub())])
    hobbit = await add_book(api, repo.id, [("The Hobbit/01.mp3", books.mp3())], "The Hobbit")
    await sign_in(web)
    for key in [*RAIL, "admin"]:
        await web.should_see(marker=f"rail-{key}")
    await web.should_see(marker="version")
    await web.should_see(marker="shelf-recent")
    await web.should_see(marker=f"book-{left}")
    await web.should_see(marker=f"book-{hobbit}")
    await web.should_see(marker=f"library-{repo.id}")
    await web.should_not_see(marker="shelf-discover")  # not with so few books

    await web.open(f"/library/{repo.id}")
    await web.should_see(marker=f"book-{left}")
    await web.should_see("2 books")
    size = next(iter(web.find(marker="zoom-size").elements))
    assert size.text == "160"  # type: ignore[attr-defined]
    web.find(marker="zoom-in").click()
    assert size.text == "180"  # type: ignore[attr-defined]
    await web.open(f"/library/{repo.id}/series")  # the size is kept for this user
    await web.open(f"/library/{repo.id}")
    size = next(iter(web.find(marker="zoom-size").elements))
    assert size.text == "180"  # type: ignore[attr-defined]


async def test_search_and_library_picker(web: User, library: Library) -> None:
    api, repo = library.admin, library.repo
    left = await add_book(api, repo.id, [("left.epub", books.epub())])
    other = await api.create_repo("Poetry", repo.location_id)
    await sign_in(web)
    await web.open("/search?q=darkness")
    await web.should_see("1 book")
    await web.should_see(marker=f"book-{left}")
    await web.open("/search?q=Le Guin")
    await web.should_see(marker="found-author")

    await web.open(f"/library/{repo.id}/authors")
    web.find(marker=f"pick-repo-{other.id}").click()
    await web.should_see("Poetry: people", retries=50)  # the same view, of the other library
    await web.open("/")
    await web.should_see(marker="empty-library")  # Poetry stays selected
    await web.should_see(marker=f"library-{repo.id}")


async def test_theme_choice_is_kept(web: User, admin: EchoBookApi) -> None:
    await sign_in(web)
    dark = next(iter(web.find(kind=ui.dark_mode).elements))
    assert dark.value is True  # type: ignore[attr-defined]
    web.find(marker="theme-light").click()
    assert dark.value is False  # type: ignore[attr-defined]
    await web.open("/jobs")
    assert next(iter(web.find(kind=ui.dark_mode).elements)).value is False  # type: ignore[attr-defined]
    web.find(marker="theme-auto").click()
    await web.open("/")
    assert next(iter(web.find(kind=ui.dark_mode).elements)).value is None  # type: ignore[attr-defined]


async def test_readers_see_no_admin_rail_entry(
    web: User, library: Library, bob: EchoBookApi
) -> None:
    await library.admin.add_share(library.repo.id, username="bob", permission="read")
    await sign_in(web, "bob", BOB_PASSWORD, expect="Welcome, Bob")
    for key in RAIL:
        await web.should_see(marker=f"rail-{key}")
    await web.should_not_see(marker="rail-admin")
    await web.should_not_see("Storage locations")
