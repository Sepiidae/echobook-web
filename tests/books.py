"""Small book files built in code, the way echobook-server's tests build them
(`tests/metadata_builders.py` there), so no binaries are committed: an EPUB 3 with full
metadata and a cover, and MP3s with ID3v2.4 tags and chapters."""

import io
import struct
import zipfile

JPEG = (
    b"\xff\xd8\xff\xe0\x00\x10JFIF\x00\x01\x01\x00\x00\x01\x00\x01\x00\x00"
    + b"\x00" * 16
    + b"\xff\xd9"
)

CONTAINER = b"""<?xml version="1.0"?>
<container version="1.0" xmlns="urn:oasis:names:tc:opendocument:xmlns:container">
  <rootfiles><rootfile full-path="OEBPS/content.opf" media-type="application/oebps-package+xml"/>
  </rootfiles>
</container>"""

OPF3 = """<?xml version="1.0" encoding="UTF-8"?>
<package xmlns="http://www.idpf.org/2007/opf" version="3.0" unique-identifier="id">
  <metadata xmlns:dc="http://purl.org/dc/elements/1.1/">
    <dc:identifier id="id">urn:isbn:{isbn}</dc:identifier>
    <dc:title id="t1">{title}</dc:title>
    <meta refines="#t1" property="title-type">main</meta>
    <dc:creator id="c1">Ursula K. Le Guin</dc:creator>
    <meta refines="#c1" property="role" scheme="marc:relators">aut</meta>
    <meta refines="#c1" property="file-as">Le Guin, Ursula K.</meta>
    <dc:creator id="c2">George Guidall</dc:creator>
    <meta refines="#c2" property="role" scheme="marc:relators">nrt</meta>
    <dc:language>en-US</dc:language>
    <dc:publisher>Ace Books</dc:publisher>
    <dc:date>1969-03-01</dc:date>
    <dc:description>A classic.</dc:description>
    <meta property="belongs-to-collection" id="s1">Hainish Cycle</meta>
    <meta refines="#s1" property="collection-type">series</meta>
    <meta refines="#s1" property="group-position">4</meta>
  </metadata>
  <manifest>
    <item id="nav" href="nav.xhtml" media-type="application/xhtml+xml" properties="nav"/>
    <item id="c1" href="text/ch1.xhtml" media-type="application/xhtml+xml"/>
    <item id="img" href="images/cover.jpg" media-type="image/jpeg" properties="cover-image"/>
  </manifest>
  <spine><itemref idref="c1"/></spine>
</package>"""

NAV = b"""<?xml version="1.0" encoding="UTF-8"?>
<!DOCTYPE html>
<html xmlns="http://www.w3.org/1999/xhtml" xmlns:epub="http://www.idpf.org/2007/ops">
<body><nav epub:type="toc"><ol><li><a href="text/ch1.xhtml">One</a></li></ol></nav></body>
</html>"""


def _zip(entries: list[tuple[str, bytes]]) -> bytes:
    buffer = io.BytesIO()
    with zipfile.ZipFile(buffer, "w", zipfile.ZIP_DEFLATED) as archive:
        for i, (name, data) in enumerate(entries):
            method = zipfile.ZIP_STORED if i == 0 else zipfile.ZIP_DEFLATED
            archive.writestr(zipfile.ZipInfo(name), data, compress_type=method)
    return buffer.getvalue()


def epub(title: str = "The Left Hand of Darkness", isbn: str = "978-0-306-40615-7") -> bytes:
    """An EPUB 3 by Le Guin in the Hainish Cycle (#4), narrated by George Guidall."""
    return _zip(
        [
            ("mimetype", b"application/epub+zip"),
            ("META-INF/container.xml", CONTAINER),
            ("OEBPS/content.opf", OPF3.format(title=title, isbn=isbn).encode()),
            ("OEBPS/nav.xhtml", NAV),
            ("OEBPS/text/ch1.xhtml", b"<html/>"),
            ("OEBPS/images/cover.jpg", JPEG),
        ]
    )


def _syncsafe(n: int) -> bytes:
    return bytes([(n >> 21) & 0x7F, (n >> 14) & 0x7F, (n >> 7) & 0x7F, n & 0x7F])


def _frame(frame_id: str, payload: bytes) -> bytes:
    return frame_id.encode() + _syncsafe(len(payload)) + b"\x00\x00" + payload


def _text(frame_id: str, value: str) -> bytes:
    return _frame(frame_id, b"\x03" + value.encode())


def _chapter(element: str, start_ms: int, end_ms: int, title: str) -> bytes:
    times = struct.pack(">IIII", start_ms, end_ms, 0xFFFFFFFF, 0xFFFFFFFF)
    return _frame("CHAP", element.encode() + b"\x00" + times + _text("TIT2", title))


MP3_FRAME = b"\xff\xfb\x90\x64" + b"\x00" * 413  # MPEG-1 Layer III, 128 kbit/s, 44.1 kHz


def mp3(frames: int = 100, track: str = "Track 1") -> bytes:
    """Part of The Hobbit, by Tolkien, read by Andy Serkis, with two chapters."""
    body = b"".join(
        [
            _text("TIT2", track),
            _text("TALB", "The Hobbit"),
            _text("TPE1", "J. R. R. Tolkien"),
            _text("TCOM", "Andy Serkis"),
            _text("TDRC", "2020-09-24"),
            _text("TLAN", "en"),
            _chapter("ch0", 0, 1000, "An Unexpected Party"),
            _chapter("ch1", 1000, 2612, "Roast Mutton"),
        ]
    )
    return b"ID3\x04\x00\x00" + _syncsafe(len(body)) + body + MP3_FRAME * frames
