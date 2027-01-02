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


def epub(
    title: str = "The Left Hand of Darkness",
    isbn: str = "978-0-306-40615-7",
    subjects: tuple[str, ...] = (),
) -> bytes:
    """An EPUB 3 by Le Guin in the Hainish Cycle (#4), narrated by George Guidall."""
    opf = OPF3.format(title=title, isbn=isbn)
    if subjects:
        tags = "".join(f"<dc:subject>{s}</dc:subject>" for s in subjects)
        opf = opf.replace("<dc:language>", tags + "<dc:language>", 1)
    return _zip(
        [
            ("mimetype", b"application/epub+zip"),
            ("META-INF/container.xml", CONTAINER),
            ("OEBPS/content.opf", opf.encode()),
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


# -- for the reader: an EPUB 3 with Media Overlays (and things that must never run), a CBZ, a PDF

OVERLAY_OPF = """<?xml version="1.0" encoding="UTF-8"?>
<package xmlns="http://www.idpf.org/2007/opf" version="3.0" unique-identifier="id">
  <metadata xmlns:dc="http://purl.org/dc/elements/1.1/">
    <dc:identifier id="id">urn:isbn:{isbn}</dc:identifier>
    <dc:title>{title}</dc:title>
    <dc:creator>Mary Shelley</dc:creator>
    <dc:language>en</dc:language>
    <meta property="media:duration">0:00:05.000</meta>
  </metadata>
  <manifest>
    <item id="nav" href="nav.xhtml" media-type="application/xhtml+xml" properties="nav"/>
    <item id="c1" href="text/ch1.xhtml" media-type="application/xhtml+xml" media-overlay="mo1"/>
    <item id="c2" href="text/ch2.xhtml" media-type="application/xhtml+xml" media-overlay="mo2"/>
    <item id="mo1" href="smil/ch1.smil" media-type="application/smil+xml"/>
    <item id="mo2" href="smil/ch2.smil" media-type="application/smil+xml"/>
    <item id="a1" href="audio/ch1.mp3" media-type="audio/mpeg"/>
    <item id="a2" href="audio/ch2.mp3" media-type="audio/mpeg"/>
    <item id="css" href="styles/book.css" media-type="text/css"/>
    <item id="js" href="scripts/evil.js" media-type="application/javascript"/>
    <item id="img" href="images/plate.png" media-type="image/png"/>
  </manifest>
  <spine><itemref idref="c1"/><itemref idref="c2"/></spine>
</package>"""

OVERLAY_NAV = b"""<?xml version="1.0" encoding="UTF-8"?>
<html xmlns="http://www.w3.org/1999/xhtml" xmlns:epub="http://www.idpf.org/2007/ops">
<body><nav epub:type="toc"><ol>
<li><a href="text/ch1.xhtml">Letter One</a></li>
<li><a href="text/ch2.xhtml#s1">Letter Two</a></li>
</ol></nav></body></html>"""

# Everything a hostile book might try: a script, an inline handler, a javascript: link, a frame,
# a form, a refresh. The reader must show the words and run none of it.
HOSTILE_CHAPTER = """<?xml version="1.0" encoding="UTF-8"?>
<html xmlns="http://www.w3.org/1999/xhtml">
<head><title>{title}</title><link rel="stylesheet" href="../styles/book.css"/>
<meta http-equiv="refresh" content="0; url=https://example.com/"/>
<script src="../scripts/evil.js"></script></head>
<body onload="parent.pwned = true">
<h1 id="h">{title}</h1>
<p id="s1">{first}</p>
<p id="s2" onclick="parent.pwned = true">{second}</p>
<p><img src="../images/plate.png" alt="A plate"/>
<a href="javascript:parent.pwned=true">a trap</a></p>
<iframe src="https://example.com/"></iframe>
<form action="https://example.com/"><input name="q"/></form>
<script>parent.pwned = true; window.top.pwned = true;</script>
</body></html>"""


def smil(chapter: str, audio: str, clips: list[tuple[str, float, float]]) -> bytes:
    pars = "".join(
        f'<par id="p-{frag}"><text src="../text/{chapter}#{frag}"/>'
        f'<audio src="../audio/{audio}" clipBegin="{begin}s" clipEnd="{end}s"/></par>'
        for frag, begin, end in clips
    )
    return (
        '<?xml version="1.0" encoding="UTF-8"?>'
        '<smil xmlns="http://www.w3.org/ns/SMIL" version="3.0"><body><seq>'
        f"{pars}</seq></body></smil>"
    ).encode()


def _png_chunk(kind: bytes, data: bytes) -> bytes:
    import zlib

    return struct.pack(">I", len(data)) + kind + data + struct.pack(">I", zlib.crc32(kind + data))


def png(width: int = 60, height: int = 90, shade: int = 128) -> bytes:
    """A real (grey) PNG, so browsers can show it."""
    import zlib

    row = b"\x00" + bytes([shade]) * width
    header = struct.pack(">IIBBBBB", width, height, 8, 0, 0, 0, 0)
    return (
        b"\x89PNG\r\n\x1a\n"
        + _png_chunk(b"IHDR", header)
        + _png_chunk(b"IDAT", zlib.compress(row * height))
        + _png_chunk(b"IEND", b"")
    )


def overlay_epub(title: str = "Frankenstein", isbn: str = "978-1-86197-876-9") -> bytes:
    """Two chapters narrated with Media Overlays (the audio is inside the EPUB: MP3s of about
    2.6 s each), with hostile markup in both chapters."""
    chapter = HOSTILE_CHAPTER.format
    return _zip(
        [
            ("mimetype", b"application/epub+zip"),
            ("META-INF/container.xml", CONTAINER),
            ("OEBPS/content.opf", OVERLAY_OPF.format(title=title, isbn=isbn).encode()),
            ("OEBPS/nav.xhtml", OVERLAY_NAV),
            (
                "OEBPS/text/ch1.xhtml",
                chapter(
                    title="Letter One",
                    first="You will rejoice to hear that no disaster has accompanied me.",
                    second="I arrived here yesterday, and my first task is to assure you.",
                ).encode(),
            ),
            (
                "OEBPS/text/ch2.xhtml",
                chapter(
                    title="Letter Two",
                    first="How slowly the time passes here, encompassed as I am by frost.",
                    second="I have no friend, Margaret: when I am glowing with enthusiasm.",
                ).encode(),
            ),
            (
                "OEBPS/smil/ch1.smil",
                smil("ch1.xhtml", "ch1.mp3", [("s1", 0, 1.2), ("s2", 1.2, 2.5)]),
            ),
            (
                "OEBPS/smil/ch2.smil",
                smil("ch2.xhtml", "ch2.mp3", [("s1", 0, 1.3), ("s2", 1.3, 2.5)]),
            ),
            ("OEBPS/audio/ch1.mp3", MP3_FRAME * 100),
            ("OEBPS/audio/ch2.mp3", MP3_FRAME * 100),
            (
                "OEBPS/styles/book.css",
                b"p { line-height: 1.5 } h1 { background: url(../images/plate.png) }",
            ),
            ("OEBPS/scripts/evil.js", b"parent.pwned = true;"),
            ("OEBPS/images/plate.png", png()),
        ]
    )


def cbz(pages: int = 5, title: str = "Little Nemo") -> bytes:
    """A comic of grey PNG pages (named out of order, as scanners do) and a ComicInfo.xml."""
    info = (
        f'<?xml version="1.0"?><ComicInfo><Title>{title}</Title><Series>Nemo</Series>'
        "<Number>1</Number><Writer>Winsor McCay</Writer><Manga>No</Manga></ComicInfo>"
    ).encode()
    entries = [(f"page{n}.png", png(shade=40 + n * 30)) for n in range(pages, 0, -1)]
    return _zip([*entries, ("ComicInfo.xml", info)])


def pdf(pages: int = 3, title: str = "On Growth and Form") -> bytes:
    """A PDF with a line of text on each page (Helvetica), a title and no scripts."""
    objects: list[bytes] = []
    kids = " ".join(f"{4 + 2 * i} 0 R" for i in range(pages))
    objects.append(b"<< /Type /Catalog /Pages 2 0 R >>")
    objects.append(f"<< /Type /Pages /Kids [{kids}] /Count {pages} >>".encode())
    objects.append(b"<< /Type /Font /Subtype /Type1 /BaseFont /Helvetica >>")
    for i in range(pages):
        text = f"BT /F1 18 Tf 30 250 Td (Page {i + 1}: cells and crystals) Tj ET".encode()
        objects.append(
            f"<< /Type /Page /Parent 2 0 R /MediaBox [0 0 300 400] /Contents {5 + 2 * i} 0 R "
            "/Resources << /Font << /F1 3 0 R >> >> >>".encode()
        )
        objects.append(b"<< /Length %d >>\nstream\n" % len(text) + text + b"\nendstream")
    out = io.BytesIO()
    out.write(b"%PDF-1.4\n")
    offsets = []
    for number, body in enumerate(objects, start=1):
        offsets.append(out.tell())
        out.write(b"%d 0 obj\n" % number + body + b"\nendobj\n")
    info_number = len(objects) + 1
    offsets.append(out.tell())
    out.write(
        b"%d 0 obj\n<< /Title (%s) /Author (D'Arcy Thompson) >>\nendobj\n"
        % (info_number, title.encode())
    )
    xref = out.tell()
    out.write(b"xref\n0 %d\n0000000000 65535 f \n" % (len(offsets) + 1))
    for offset in offsets:
        out.write(b"%010d 00000 n \n" % offset)
    out.write(
        b"trailer\n<< /Size %d /Root 1 0 R /Info %d 0 R >>\nstartxref\n%d\n%%%%EOF\n"
        % (len(offsets) + 1, info_number, xref)
    )
    return out.getvalue()


GUTENBERG_COVER = "6498411018514790167_cover.jpg"
# Project Gutenberg's cover page (ebookmaker), exactly as its EPUBs have it.
GUTENBERG_WRAPPER = (
    '<div class="x-ebookmaker-cover"><svg xmlns="http://www.w3.org/2000/svg" '
    'xmlns:xlink="http://www.w3.org/1999/xlink" viewBox="0 0 677 1000" width="100%" '
    'height="100%" preserveAspectRatio="xMidYMid meet"><image width="677" height="1000" '
    f'xlink:href="{GUTENBERG_COVER}"/></svg></div>'
)
GUTENBERG_OPF = """<?xml version="1.0" encoding="UTF-8"?>
<package xmlns="http://www.idpf.org/2007/opf" version="3.0" unique-identifier="id">
  <metadata xmlns:dc="http://purl.org/dc/elements/1.1/">
    <dc:identifier id="id">http://www.gutenberg.org/1342</dc:identifier>
    <dc:title>Pride and Prejudice</dc:title>
    <dc:creator>Jane Austen</dc:creator>
    <dc:language>en</dc:language>
  </metadata>
  <manifest>
    <item id="nav" href="nav.xhtml" media-type="application/xhtml+xml" properties="nav"/>
    <item id="coverpage-wrapper" href="wrap0000.xhtml" media-type="application/xhtml+xml"/>
    <item id="ch1" href="ch1.xhtml" media-type="application/xhtml+xml"/>
    <item id="cover" href="{cover}" media-type="image/jpeg" properties="cover-image"/>
  </manifest>
  <spine><itemref idref="coverpage-wrapper"/><itemref idref="ch1"/></spine>
</package>"""


def gutenberg_epub() -> bytes:
    """Laid out like Project Gutenberg's EPUBs: an SVG cover page first (xlink:href image)."""
    page = (
        '<?xml version="1.0" encoding="utf-8"?><html xmlns="http://www.w3.org/1999/xhtml">'
        "<head><title>Cover</title></head><body>{}</body></html>"
    )
    paragraphs = "".join(
        f"<p>It is a truth universally acknowledged ({n}), that a single man in possession of a "
        "good fortune, must be in want of a wife.</p>"
        for n in range(8)
    )
    nav = (
        '<?xml version="1.0" encoding="utf-8"?><html xmlns="http://www.w3.org/1999/xhtml" '
        'xmlns:epub="http://www.idpf.org/2007/ops"><body><nav epub:type="toc"><ol>'
        '<li><a href="wrap0000.xhtml">Cover</a></li><li><a href="ch1.xhtml">Chapter I</a></li>'
        "</ol></nav></body></html>"
    )
    return _zip(
        [
            ("mimetype", b"application/epub+zip"),
            ("META-INF/container.xml", CONTAINER),
            ("OEBPS/content.opf", GUTENBERG_OPF.format(cover=GUTENBERG_COVER).encode()),
            ("OEBPS/nav.xhtml", nav.encode()),
            ("OEBPS/wrap0000.xhtml", page.format(GUTENBERG_WRAPPER).encode()),
            ("OEBPS/ch1.xhtml", page.format(f"<h1>Chapter I</h1>{paragraphs}").encode()),
            (f"OEBPS/{GUTENBERG_COVER}", png(677, 1000)),
        ]
    )
