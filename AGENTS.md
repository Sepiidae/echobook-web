# Instructions for AI agents (Claude Code, Codex, Copilot, Cursor and others)

This is the **EchoBook web client**: Python, [NiceGUI](https://nicegui.io) (Quasar / Material Design),
managed with `uv`. Repository: <https://github.com/Sepiidae/echobook-web>. Use the `gh` CLI.
Read the plan first: <https://github.com/Sepiidae/echobook/blob/main/docs/ARCHITECTURE.md>.
`CLAUDE.md` points here: this file is the single source of agent instructions.

## Track every change with a GitHub issue

1. Before you start, find or create the issue:
   `gh issue list -R Sepiidae/echobook-web --state open --search "<keywords>"`, else
   `gh issue create -R Sepiidae/echobook-web --title "<what will change>" --label <bug|enhancement|documentation> --body "<what, why, acceptance criteria>"`.
   If the change needs a new or changed API, open the matching issue in `Sepiidae/echobook-server`
   and link the two.
2. Comment on the issue with decisions, trade-offs and test results as you go.
3. Put `Fixes #<n>` (or `Refs #<n>`) in every commit and pull request.
4. When you stop, the issue says what shipped or what is left.

Never put secrets, tokens, personal data or anyone's library contents in issues, commits or logs.

## Commands

- Set up: `uv sync`. Run: `uv run echobook-web` (needs a server at `ECHOBOOK_WEB_API_URL`).
- Before every commit, all of these must pass:
  `uv run ruff check && uv run ruff format --check && uv run mypy && uv run pytest`, and, if you
  touched `static/*.js`, `node --test tests/js/*.test.mjs` (Node's built-in runner, no packages).

## Rules

- **Everything goes through the REST API.** No database drivers and no direct access to storage
  buckets or the filesystem where books live. If the API lacks something, it gets added to the
  server first.
- **This is the only client that writes** (uploads, metadata edits, repos, storage, shares, admin).
  Every write must surface server-side validation errors to the user. Never assume success.
- **Material Design only.** Use NiceGUI/Quasar components and the theme in `ui.py`. No other CSS
  frameworks. Pages must work in dark mode and on a phone-width screen.
- **Accessibility:** every icon-only button gets a tooltip or aria-label. Don't use colour as the
  only signal.
- **No feature gates** here. Gating lives only in the native clients.
- Uploads must be resumable (tus) and must show progress. Never load a whole file into memory.
- Only use dependencies under permissive licences (MIT, BSD, Apache-2.0, ISC, PSF). MPL-2.0 is also
  accepted for dependencies used unmodified (certifi, via httpx), decided by the maintainer on 2027-01-01.

## Git, CI and releases

- `main` is protected. Work on a branch and open a PR with `Fixes #<n>`. Merge when the
  **CI passed** check is green.
- Releases: bump `version` in `pyproject.toml`, then push `v<version>`. **Ask the user first.**
  A tag publishes images and packages.
