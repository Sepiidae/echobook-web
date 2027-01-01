"""What becomes one book when files or folders are chosen (`group`), and matching files picked
again to an unfinished upload (`match_files`). The layouts are synthetic copies of real
Audiobookshelf-style libraries: names and sizes only."""

import inspect
import uuid
from datetime import UTC, datetime
from typing import Any

import pytest
from nicegui import ui

from echobook_web import cli
from echobook_web.api import IngestFile, IngestItemDetail
from echobook_web.pages.upload import Group, Picked, group, hidden, left_out, match_files


def books(files: list[tuple[str, int]]) -> dict[str, list[str]]:
    picked = Picked("1", files)
    return {g.name: [files[i][0] for i in g.indexes] for g in group(picked)}


def sized(*paths: str) -> list[tuple[str, int]]:
    return [(p, 100 + n) for n, p in enumerate(paths)]


# A copy of the layout that became one 12-file upload: an author's "The Martian" folder with an
# ebook folder and an audiobook folder, the same extras in both, and macOS litter.
MARTIAN = [
    ("The Martian/Book 1 - The Martian/The_Martian_-_Andy_Weir.epub", 5_912_815),
    ("The Martian/Book 1 - The Martian/cover.jpg", 149_027),
    ("The Martian/Book 1 - The Martian/desc.txt", 911),
    ("The Martian/Book 1 - The Martian/book.opf", 1_612),
    ("The Martian/Book 1 - The Martian/metadata.json", 1_240),
    ("The Martian/The Martian/The Martian.m4b", 376_321_488),
    ("The Martian/The Martian/cover.jpg", 149_027),
    ("The Martian/The Martian/desc.txt", 911),
    ("The Martian/The Martian/book.opf", 1_700),
    ("The Martian/The Martian/reader.txt", 14),
    ("The Martian/The Martian/The Martian.cue", 2_000),
    ("The Martian/The Martian/metadata.json", 1_285),
    ("The Martian/The Martian/._metadata.json", 4_096),
    ("The Martian/.DS_Store", 6_148),
    ("The Martian/The Martian/Icon\r", 0),
]


def test_the_martian_is_an_ebook_and_an_audiobook() -> None:
    assert books(MARTIAN) == {
        "Book 1 - The Martian": [p for p, _ in MARTIAN[0:5]],
        "The Martian": [p for p, _ in MARTIAN[5:12]],
    }
    reasons = dict(left_out(Picked("1", MARTIAN)))
    assert reasons == {12: "hidden or system file", 13: "hidden or system file", 14: "empty"}


def test_indexes_are_the_browsers_own_whatever_is_left_out() -> None:
    # The browser sends position i from its i-th file: leaving files out must not shift them.
    groups = group(Picked("1", MARTIAN))
    audiobook = next(g for g in groups if g.name == "The Martian")
    assert audiobook.indexes == list(range(5, 12))
    assert all(MARTIAN[i][1] > 0 for g in groups for i in g.indexes)


def test_disc_and_part_folders_merge_into_their_parent() -> None:
    files = sized(
        "Dune/CD 1/01.mp3",
        "Dune/CD 1/02.mp3",
        "Dune/Disc 2/01.mp3",
        "Dune/Disk3/01.mp3",
        "Dune/Part 4/01.mp3",
        "Dune/cd.05/01.mp3",
        "Dune/CD 6 of 6/01.mp3",
        "Dune/cover.jpg",
    )
    assert books(files) == {"Dune": [p for p, _ in files]}


def test_a_folder_named_part_of_a_title_is_a_book_of_its_own() -> None:
    files = sized("Tolkien/Part 1 - Fellowship/a.mp3", "Tolkien/Part 2 - Towers/b.mp3")
    assert list(books(files)) == ["Part 1 - Fellowship", "Part 2 - Towers"]


def test_chosen_disc_folders_alone_are_one_audiobook() -> None:
    files = sized("CD 1/01.mp3", "CD 2/01.mp3")
    assert books(files) == {"01": ["CD 1/01.mp3", "CD 2/01.mp3"]}


def test_one_ebook_takes_the_folders_audio_and_extras() -> None:
    files = sized(
        "Artemis - No Series/Artemis.epub",
        "Artemis - No Series/Artemis.m4b",
        "Artemis - No Series/cover.png",
        "Artemis - No Series/desc.txt",
        "Artemis - No Series/reader.txt",
        "Artemis - No Series/book.opf",
        "Artemis - No Series/metadata.json",
        "Artemis - No Series/Artemis.nfo",
    )
    assert books(files) == {"Artemis - No Series": [p for p, _ in files]}


def test_several_ebooks_and_no_audio_are_a_book_each() -> None:
    folder = "Bookishness - Loving Books in a Digital Age (Literature Now)"
    files = sized(
        f"{folder}/Bookishness_-_Jessica_Pressman.pdf",
        f"{folder}/The_Egg_-_Andy_Weir.epub",
        f"{folder}/desc.txt",
        f"{folder}/cover.jpg",
        f"{folder}/book.opf",
        f"{folder}/The_Egg_-_Andy_Weir.opf",
    )
    assert books(files) == {
        # The folder's extras go with the ebook whose name shares words with the folder's.
        "Bookishness_-_Jessica_Pressman": [
            f"{folder}/Bookishness_-_Jessica_Pressman.pdf",
            f"{folder}/desc.txt",
            f"{folder}/cover.jpg",
            f"{folder}/book.opf",
        ],
        # An extra of the same name goes with its ebook.
        "The_Egg_-_Andy_Weir": [
            f"{folder}/The_Egg_-_Andy_Weir.epub",
            f"{folder}/The_Egg_-_Andy_Weir.opf",
        ],
    }


def test_several_ebooks_whose_extras_fit_none_leave_them_out() -> None:
    files = sized("Mixed/one.epub", "Mixed/two.mobi", "Mixed/cover.jpg")
    assert books(files) == {"one": ["Mixed/one.epub"], "two": ["Mixed/two.mobi"]}
    picked = Picked("1", files)
    used = {i for g in group(picked) for i in g.indexes}
    assert 2 not in used and left_out(picked) == []


def test_audio_and_several_ebooks_split_into_an_audiobook_and_ebooks() -> None:
    files = sized(
        "Saga/01.mp3",
        "Saga/02.mp3",
        "Saga/Saga.epub",
        "Saga/Saga - Art Book.pdf",
        "Saga/cover.jpg",
        "Saga/Saga - Art Book.opf",
    )
    # The audio is one audiobook, with the extras that belong to no ebook; each ebook is a
    # book, with the extras of its own name.
    groups = group(Picked("1", files))
    assert [(g.name, g.indexes) for g in groups] == [
        ("Saga", [0, 1, 4]),
        ("Saga", [2]),
        ("Saga - Art Book", [3, 5]),
    ]


def test_loose_files_are_a_book_each_but_loose_audio_is_one() -> None:
    files = sized("a.epub", "01.mp3", "02.mp3", "b.pdf")
    groups = group(Picked("1", files))
    assert [(g.name, g.indexes) for g in groups] == [
        ("a.epub", [0]),
        ("01", [1, 2]),
        ("b.pdf", [3]),
    ]


def test_each_book_folder_of_an_author_is_a_book() -> None:
    files = sized(
        "Andy Weir/Artemis - No Series/Artemis.epub",
        "Andy Weir/Artemis - No Series/cover.jpg",
        "Andy Weir/Forward Collection/Book 6 - Randomize/Randomize.epub",
        "Andy Weir/Forward Collection/Book 6 - Randomize/desc.txt",
        "Andy Weir/Project Hail Mary - No Series/Project Hail Mary.epub",
    )
    assert list(books(files)) == [
        "Artemis - No Series",
        "Book 6 - Randomize",
        "Project Hail Mary - No Series",
    ]


def test_a_folder_of_only_extras_is_no_book() -> None:
    files = sized("Author/cover.jpg", "Author/Book/b.epub")
    assert books(files) == {"Book": ["Author/Book/b.epub"]}


def test_hidden_and_system_files_are_skipped() -> None:
    for path in (
        ".DS_Store",
        "Book/._01.mp3",
        "Book/.hidden.epub",
        "Book/Thumbs.db",
        "Book/DESKTOP.INI",
        "__MACOSX/Book/01.mp3",
        "Book/.git/config",
    ):
        assert hidden(path), path
    assert not hidden("Book/01.mp3")
    files = [("Book/01.mp3", 10), ("Book/._01.mp3", 4096), ("Thumbs.db", 5), ("desktop.ini", 5)]
    assert books(files) == {"Book": ["Book/01.mp3"]}


def test_nothing_chosen_is_no_book() -> None:
    assert group(Picked("1", [])) == []
    assert group(Picked("1", [(".DS_Store", 10)])) == []
    assert Group("x", []) == Group("x", [])


# -- matching files picked again ----------------------------------------------------------------


def item(paths: list[tuple[str, int]]) -> IngestItemDetail:
    now = datetime.now(UTC)
    return IngestItemDetail(
        id=uuid.uuid4(),
        repo_id=uuid.uuid4(),
        uploader_id=uuid.uuid4(),
        source="web",
        name="x",
        status="uploading",
        error="",
        proposed=None,
        confidence=None,
        duplicates=[],
        has_cover=False,
        total_size=sum(s for _, s in paths),
        received=0,
        expires_at=None,
        job_id=None,
        book_id=None,
        created_at=now,
        updated_at=now,
        chunk_bytes=1000,
        files=[
            IngestFile(position=n, path=p, size=s, received=0, format=None, role=None)
            for n, (p, s) in enumerate(paths)
        ],
        detected=None,
    )


def test_resuming_matches_same_named_files_by_their_folder() -> None:
    # desc.txt and cover.jpg are in both folders, cover.jpg with the same size.
    uploaded = item(
        [
            ("The Martian/Book 1 - The Martian/cover.jpg", 149_027),
            ("The Martian/The Martian/cover.jpg", 149_027),
            ("The Martian/The Martian/desc.txt", 911),
        ]
    )
    again = Picked(
        "2",
        [
            ("The Martian/The Martian/desc.txt", 911),
            ("The Martian/The Martian/cover.jpg", 149_027),
            ("The Martian/Book 1 - The Martian/cover.jpg", 149_027),
        ],
    )
    assert match_files(uploaded, again) == [2, 1, 0]


def test_resuming_by_a_shortened_path_or_a_unique_name() -> None:
    uploaded = item([("Book/a.mp3", 10), ("b.mp3", 20)])
    again = Picked("2", [("Library/Book/a.mp3", 10), ("Elsewhere/b.mp3", 20)])
    assert match_files(uploaded, again) == [0, 1]


def test_resuming_refuses_a_guess_between_same_named_files() -> None:
    uploaded = item([("cover.jpg", 10)])
    again = Picked("2", [("A/cover.jpg", 10), ("B/cover.jpg", 10)])
    assert match_files(uploaded, again) == "cover.jpg is ambiguous"
    assert match_files(uploaded, Picked("2", [("cover.jpg", 11)])) == "cover.jpg is missing"


# -- settings ----------------------------------------------------------------------------------


def test_pages_outlive_a_short_loss_of_connection(monkeypatch: pytest.MonkeyPatch) -> None:
    """A long upload's page keeps its state through a dropped connection (NiceGUI's own default
    is 3 s)."""
    assert "reconnect_timeout" in inspect.signature(ui.run).parameters  # this NiceGUI's name
    seen: dict[str, Any] = {}
    monkeypatch.setattr(cli, "register", lambda settings: None)
    monkeypatch.setattr(cli.ui, "run", lambda **kwargs: seen.update(kwargs))
    monkeypatch.setenv("ECHOBOOK_WEB_STORAGE_SECRET", "test")
    cli.main()
    assert seen["reconnect_timeout"] == cli.RECONNECT_TIMEOUT >= 60
