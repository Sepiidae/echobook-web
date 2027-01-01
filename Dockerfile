FROM ghcr.io/astral-sh/uv:python3.12-bookworm-slim AS build
WORKDIR /app
ENV UV_COMPILE_BYTECODE=1 UV_LINK_MODE=copy
COPY pyproject.toml uv.lock README.md ./
RUN uv sync --frozen --no-dev --no-install-project
COPY src ./src
RUN uv sync --frozen --no-dev

FROM python:3.15-slim-bookworm
RUN useradd --system --uid 10001 echobook
COPY --from=build /app /app
ENV PATH=/app/.venv/bin:$PATH ECHOBOOK_WEB_HOST=0.0.0.0 ECHOBOOK_WEB_PORT=8081
USER echobook
EXPOSE 8081
ENTRYPOINT ["echobook-web"]
