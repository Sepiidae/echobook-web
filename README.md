# EchoBook web client

EchoBook exists to give people a great reading experience, a great listening experience, and the
two together, whatever their eyes, ears or devices. This web client is where you look after an
[EchoBook server](https://github.com/Sepiidae/echobook-server) library from any browser: upload
books and audio, review what the server found, organise repos, and share them. **It's the only
client that writes**; the [desktop and Android apps](https://github.com/Sepiidae/echobook-clients)
are for reading and listening. It is built in Python with [NiceGUI](https://nicegui.io) (Material
Design through Quasar) and talks to the server only through its REST API. Why we build it:
[the EchoBook Manifesto](https://github.com/Sepiidae/echobook/blob/main/MANIFESTO.md). User guides
are in [echobook/docs/guide](https://github.com/Sepiidae/echobook/tree/main/docs/guide).

## Features

**Available now**

- **First-run setup** that creates the administrator, sign-in with a password and optional
  two-factor codes (authenticator app or recovery codes), and an account page for your profile,
  password, two-factor sign-in and signed-in devices.
- **Uploads:** drag and drop files or whole folders. Books are grouped by the folder they sit in
  (with "CD 1" and "Disc 2" folders merged), and you can combine, split and rename them before
  uploading. Uploads are chunked and resumable, show per-file progress, and can be picked up
  again after the page is closed.
- **Fast review:** a list with checkboxes, sorting by age or confidence, "Select high confidence
  without duplicates", bulk approve and reject, and keyboard shortcuts (`j`/`k` move, `x` select,
  `a` approve, `e` edit, `Shift+A` approve selected). Each upload also has a detail page showing
  where every field came from, duplicate warnings, a full metadata editor, and "Add to an
  existing book".
- **Library:** books, authors and series per repo, with search, filters, sorting, grid or list
  view, book pages with details and file downloads, and metadata editing.
- **Reading and listening in the browser:** EPUB, PDF and comic (CBZ) readers with light, sepia
  and dark pages, text size and fonts; an audio bar with chapters, speeds, 30-second skips, a
  sleep timer and lock-screen controls; progress that follows you between devices (with a
  Continue shelf on Home), bookmarks and highlights, and **read-along** that highlights the
  passage being spoken. See [Reading in the browser](#reading-in-the-browser).
- **Reading apps (OPDS):** connect KOReader, Thorium, Panels, Moon+ Reader and other OPDS apps.
  Your account page shows the catalog addresses and setup steps, and creates and revokes app
  passwords (each shown once); administrators turn the catalog on or off.
- **Repos and sharing:** create repos, choose their folder layout, share them with people or
  groups (read, add and edit, or manage), and turn on DLNA for a repo.
- **Administration:** users, organizations and groups, storage locations with health checks, and
  grants of space with quotas.
- **Jobs:** live progress for background work, with pause, resume, retry, priority and cancel.
- **Accessible by design:** follows your system's light or dark mode, a label and tooltip on
  every icon-only button, status in words as well as colour, and live announcements for screen
  readers.

**Coming soon** (in open pull requests)

- A dark Material 3 theme with a light option, a navigation rail, home shelves and search
  ([#36](https://github.com/Sepiidae/echobook-web/pull/36)).

**Planned** (see the [plan](https://github.com/Sepiidae/echobook/blob/main/docs/ARCHITECTURE.md)):
pages for audiobook generation, imports from other servers, backups, and sign-in providers, and
a Discover page for the public-domain catalogs (Project Gutenberg, Standard Ebooks and LibriVox),
which the server already offers.

## Run it

```sh
uv sync
export ECHOBOOK_WEB_API_URL=http://127.0.0.1:8080
export ECHOBOOK_WEB_STORAGE_SECRET="$(openssl rand -base64 32)"   # keep it, see below
uv run echobook-web   # http://127.0.0.1:8081
```

The first visit to a new server shows first-run setup, which creates the administrator.

**Sessions.** The browser gets only a signed cookie holding a random id. The API's access and
refresh tokens stay on the web server, in NiceGUI's per-user storage (`NICEGUI_STORAGE_PATH`,
`.nicegui/` by default; set `NICEGUI_REDIS_URL` to share it between replicas). Protect that folder
like a password file. `ECHOBOOK_WEB_STORAGE_SECRET` signs the cookie: without it a random secret is
made at each start and everyone has to sign in again after a restart.

## Reading in the browser

`/read/{book_id}` opens the reader; the book page has Read and Listen and its own player bar. The
browser side is plain JavaScript in `src/echobook_web/static/reader/` (no build step):

- EPUBs are rendered by a small renderer of our own (`epubview.js`). Each entry comes one at a time
  through the session-checked `/media/.../entries/` route, is cleaned in an inert DOMParser
  document, and is shown in an iframe with `sandbox="allow-same-origin"` (never `allow-scripts`)
  and a CSP that forbids scripts and anything from elsewhere. A book's own code never runs.
- PDFs use [pdf.js](https://github.com/mozilla/pdf.js) (Apache-2.0), vendored unmodified in
  `static/vendor/pdfjs/` with its licence: no CDN.
- Progress is saved by the browser straight to this server's `/reading` route (debounced, and on
  pause and page hide); a newer place saved by another device is offered, not imposed.

## Tests

`uv run pytest` starts a real echobook-server (a dev dependency, from the branch in `pyproject.toml`) in-process
on a free port with a temporary data directory, and tests the API client and the pages (NiceGUI's
simulated browser) against it. `node --test tests/js/*.test.mjs` tests the browser scripts with
Node's built-in runner (no packages). `uv lock --upgrade-package echobook-server` picks up a newer server.

## Release announcements

Each release is announced on [sepiidae.com](https://www.sepiidae.com) (Software category) by the
release workflow, using `packaging/wordpress/announce.py` (the same file in echobook-server,
echobook-web and echobook-clients). It needs the Actions variables `WP_URL` and `WP_USER` and the
secret `WP_APP_PASSWORD` (an application password for that WordPress user). If they're missing or
the site is down, the release still succeeds with a warning. Preview a post with `--dry-run`.

## License

MIT. See [LICENSE](LICENSE).
