# Both stages must use the same Python: the venv is copied across. Change PYTHON here only.
ARG PYTHON=3.12
FROM ghcr.io/astral-sh/uv:python${PYTHON}-bookworm-slim AS build
WORKDIR /app
ENV UV_COMPILE_BYTECODE=1 UV_LINK_MODE=copy
COPY pyproject.toml uv.lock README.md ./
RUN uv sync --frozen --no-dev --no-install-project
COPY src ./src
RUN uv sync --frozen --no-dev

FROM python:${PYTHON}-slim-bookworm
RUN useradd --system --uid 10001 echobook \
    && mkdir -p /var/lib/echobook-web && chown echobook /var/lib/echobook-web
COPY --from=build /app /app
# Per-user session storage (it holds API tokens): mount a volume here to keep sessions.
ENV PATH=/app/.venv/bin:$PATH ECHOBOOK_WEB_HOST=0.0.0.0 ECHOBOOK_WEB_PORT=8081 \
    NICEGUI_STORAGE_PATH=/var/lib/echobook-web
USER echobook
EXPOSE 8081
ENTRYPOINT ["echobook-web"]
