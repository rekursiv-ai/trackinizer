# Contributing to trackinizer

Thanks for helping improve trackinizer.

## Why this file exists

trackinizer accepts public changes through a generated public repository while the source tree stays canonical. Contributors need to know how to validate changes locally and which branches are safe to edit.

## Development setup

Requires Python 3.12 and uv.

```bash
uv sync --all-groups
uv run pytest
```

Before opening a pull request, run:

```bash
uv sync --all-groups
uv run ruff check --no-fix --no-cache .
uv run ruff format --check --no-cache .
uv run codespell .
uv run ty check
uv run basedpyright trackinizer
uv run pytest
uv run python -c "import trackinizer"
uv build
```

### Docker Compose smoke test

Run this when changing the Docker build, Compose configuration, or how the
server and web app are packaged. See the [Docker Compose setup](README.md#docker-compose)
for prerequisites. Use the `trackinizer-smoke` project so the test has its own
containers and volumes.

```bash
TRACKINIZER_PORT=18765 docker compose -p trackinizer-smoke up --build --wait --wait-timeout 90
for path in /openapi.json /trax/; do
  curl --fail --silent --show-error --max-time 10 --output /dev/null \
    --write-out "%{http_code} $path\n" "http://127.0.0.1:18765$path"
done
```

Each URL should return HTTP 200. If the stack fails, check
`docker compose -p trackinizer-smoke logs`. Remove the test stack and its
volumes when finished.

```bash
docker compose -p trackinizer-smoke down --volumes
```

## Public contribution flow

The public repository is synchronized with the canonical source tree. Public
changes should be made on normal contributor branches. After validation, the
sync workflow imports accepted changes back to the source repository for review.

Do not edit generated `trackinizer/export/*` branches directly.

## Pull request expectations

- Keep changes focused.
- Include tests for behavior changes.
- Update README or docs when public behavior changes.
- Do not include secrets, private credentials, generated caches, or local environment files.
