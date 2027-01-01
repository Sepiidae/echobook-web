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
ECHOBOOK_WEB_API_URL=http://127.0.0.1:8080 uv run echobook-web   # http://127.0.0.1:8081
uv run pytest
```

## Release announcements

Each release is announced on [sepiidae.com](https://www.sepiidae.com) (Software category) by the
release workflow, using `packaging/wordpress/announce.py` (the same file in echobook-server,
echobook-web and echobook-clients). It needs the Actions variables `WP_URL` and `WP_USER` and the
secret `WP_APP_PASSWORD` (an application password for that WordPress user). If they're missing or
the site is down, the release still succeeds with a warning. Preview a post with `--dry-run`.

## License

MIT. See [LICENSE](LICENSE).
