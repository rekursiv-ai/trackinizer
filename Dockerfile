FROM node:24-bookworm-slim AS web
WORKDIR /build/web
COPY trackinizer/web/package.json trackinizer/web/package-lock.json ./
RUN npm ci --no-audit --no-fund
COPY trackinizer/web/ ./
# The build context excludes Git metadata.
ARG TRACKINIZER_BUILD_COMMIT=unknown
RUN npm run build

FROM ghcr.io/astral-sh/uv:0.13.12 AS uv

FROM python:3.14-slim-trixie AS builder
COPY --from=uv /uv /usr/local/bin/uv
ENV UV_PYTHON_DOWNLOADS=never UV_LINK_MODE=copy
WORKDIR /app
COPY pyproject.toml uv.lock README.md ./
RUN uv sync --frozen --no-default-groups --extra server --no-install-project
COPY .gitignore LICENSE ./
COPY trackinizer/ ./trackinizer/
COPY --from=web /build/web/dist/ ./trackinizer/web/dist/
ARG TRACKINIZER_BUILD_VERSION=0.0.0+docker
RUN SETUPTOOLS_SCM_PRETEND_VERSION="$TRACKINIZER_BUILD_VERSION" \
    uv sync --frozen --no-default-groups --extra server --no-editable

FROM python:3.14-slim-trixie
ENV PYTHONUNBUFFERED=1 \
    XDG_DATA_HOME=/var/lib/trackinizer/data \
    PATH="/app/.venv/bin:$PATH"
RUN groupadd --gid 10001 trackinizer \
    && useradd --uid 10001 --gid trackinizer --create-home trackinizer \
    && install -d -m 0700 -o trackinizer -g trackinizer /var/lib/trackinizer/data
COPY --from=builder /app/.venv/ /app/.venv/
USER trackinizer
EXPOSE 8765
HEALTHCHECK --interval=10s --timeout=5s --start-period=30s \
    CMD ["python", "-c", "from urllib.request import urlopen; urlopen('http://127.0.0.1:8765/openapi.json', timeout=3).close()"]
ENTRYPOINT ["trackinizer", "--host", "0.0.0.0"]
CMD ["--engine", "pg"]
