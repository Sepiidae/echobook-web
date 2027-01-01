# EchoBook web client

The web client for [EchoBook](https://github.com/Sepiidae/echobook), built in Python with
[NiceGUI](https://nicegui.io) (Material Design through Quasar). **It's the only client that writes.**
Use it to upload books and audio, review and approve metadata and covers, and manage repositories,
storage, sharing, users, groups and backups. It talks to
[echobook-server](https://github.com/Sepiidae/echobook-server) only through the REST API.

> **Status:** scaffolding (milestone M0). The plan is in
> [echobook/docs/ARCHITECTURE.md](https://github.com/Sepiidae/echobook/blob/main/docs/ARCHITECTURE.md).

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

## Tests

`uv run pytest` starts a real echobook-server (a dev dependency, from its `main` branch) in-process
on a free port with a temporary data directory, and tests the API client and the pages (NiceGUI's
simulated browser) against it. `uv lock --upgrade-package echobook-server` picks up a newer server.

## Release announcements

Each release is announced on [sepiidae.com](https://www.sepiidae.com) (Software category) by the
release workflow, using `packaging/wordpress/announce.py` (the same file in echobook-server,
echobook-web and echobook-clients). It needs the Actions variables `WP_URL` and `WP_USER` and the
secret `WP_APP_PASSWORD` (an application password for that WordPress user). If they're missing or
the site is down, the release still succeeds with a warning. Preview a post with `--dry-run`.

## License

MIT. See [LICENSE](LICENSE).
