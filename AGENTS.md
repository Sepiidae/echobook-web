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

## Documentation is part of the change

A feature, setting or behaviour change is not done until people can learn how to use it. Every PR
that changes what users, admins or app users see or do must include, in the same PR (or a linked PR
merged before release):

- **User documentation**: how to do the task, in plain language, in the user guide
  ([Sepiidae/echobook `docs/guide/`](https://github.com/Sepiidae/echobook/tree/main/docs/guide)).
  Write for readers, not developers: steps, what they will see, what to do when it goes wrong.
- **Admin documentation**: how to enable, configure, secure, back up and troubleshoot it
  (settings, environment variables, permissions, defaults, limits), in the admin pages of the guide.
- **App documentation**: help where the feature is used: clear labels, a short description or
  help text on the screen, helpful empty states and error messages, and a link to the guide page.
- **Accessibility notes** when the feature affects reading, listening, contrast, text size or
  keyboard/screen-reader use (`docs/guide/accessibility.md`).

Keep "Available now" and "Coming soon" in the README and guide accurate: move items when they
merge and release. A PR without the documentation it needs gets the `docs` follow-up done before
the next release; list any gap under **Known issues** in the release notes. Reviewers (people and
bots) check this like they check tests.

For the web app, every new page or dialog gets on-screen help text and a help link to its guide page,
and its tests check the help is present.

## Git, CI and releases

- `main` is protected. Work on a branch and open a PR with `Fixes #<n>`. Merge when the
  **CI passed** check is green.
- Releases: follow **Releases** below. Ask the maintainer before pushing any tag.

## Releases

These rules bind everyone who makes a release: people, Claude and other bots.

**Labels.** Every PR carries exactly one release-notes label: `feature`, `bug`, `security`,
`dependencies`, `docs` or `chore`. The **PR label** workflow adds one from the branch name or
title (`fix/...`, `docs: ...`, `Version x.y.z`) or from the issue the PR fixes, and fails when it
can't decide: then add it (`gh pr edit <n> --add-label bug`). `.github/release.yml` maps the labels
to the notes' sections.

**What the notes contain.** Every release has detailed notes, in these sections and this order:
Compatibility, Features, Bug fixes, Security, Other changes, Known issues, Issues closed.

- Each merged PR is one plain-language line that says what changed for the user, with its PR and
  issue links: `- Approve or reject many uploads at once (#75; fixes #74)`. Nothing is left out:
  dependency bumps, docs and chore PRs are grouped under Other changes (as `Dependencies: ...`,
  `Docs: ...`, `Chore: ...`).
- The notes are built from the PRs merged between the previous tag and the new one, then edited
  for clarity: reword lines and move misfiled ones, but don't drop or invent any.
- **Issues closed** lists every issue closed by the release.
- **Compatibility** states the API version (`/api/v1`) and the minimum server version, from
  `.github/release-notes.json` (update it in the version PR).
- **Known issues** lists the open bugs users may meet.
- No @-mentions of anyone (the script puts any `@name` in backticks), and no secrets, hostnames or
  personal data.

**How to release.**

1. Draft the notes from `main`:
   `GH_REPO=Sepiidae/echobook-web scripts/release-notes.py --tag v<version> --head main --output docs/releases/v<version>.md`
   (it only reads GitHub through `gh api`; `--previous <tag>` overrides the range).
2. Open the `Version <version>` PR (label `chore`, `Fixes #<release issue>`): bump `version` in
   `pyproject.toml`, update `.github/release-notes.json` if compatibility changed, and commit the
   edited `docs/releases/v<version>.md` (add the version PR's own line to Other changes).
3. Merge it, then check **as a separate step** that CI passed on `main` for the commit you will
   tag: `gh run list -R Sepiidae/echobook-web -w ci.yml -b main -L 1 --json headSha,conclusion`.
   Don't tag a commit whose CI is still running or failed.
4. **Ask the maintainer before pushing the tag**, then push `v<version>`. A tag publishes images and
   packages and deploys to the home cluster. The release workflow uses `docs/releases/v<version>.md`
   as the GitHub Release body (and the website post); without that file it publishes the raw draft
   from `scripts/release-notes.py`. Read the published release and fix it by hand if needed.
5. Once the versions have been tested together, record the platform release in the umbrella
   repository (`docs/releases/COMPATIBILITY.md` in
   [Sepiidae/echobook](https://github.com/Sepiidae/echobook); its AGENTS.md explains how).
