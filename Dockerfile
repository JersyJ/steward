# syntax=docker/dockerfile:1

# The inbox app for the homelab: FastAPI on uvicorn, port 8000, data in /data.
# Only the inbox group is installed; the runner and the laptop worker are not used in the image.

FROM python:3.14-slim-trixie AS build
COPY --from=ghcr.io/astral-sh/uv:0.13.15 /uv /usr/local/bin/uv

ENV UV_LINK_MODE=copy \
    UV_COMPILE_BYTECODE=1 \
    UV_PYTHON_DOWNLOADS=never \
    UV_PYTHON=python3.14 \
    UV_PROJECT_ENVIRONMENT=/app

WORKDIR /src

# Dependencies first, from the lock file only, so this layer is reused until they change.
RUN --mount=type=cache,target=/root/.cache/uv \
    --mount=type=bind,source=uv.lock,target=uv.lock \
    --mount=type=bind,source=pyproject.toml,target=pyproject.toml \
    uv sync --locked --no-default-groups --group inbox --no-install-project

COPY src src

RUN --mount=type=cache,target=/root/.cache/uv \
    --mount=type=bind,source=uv.lock,target=uv.lock \
    --mount=type=bind,source=pyproject.toml,target=pyproject.toml \
    uv sync --locked --no-default-groups --group inbox --no-editable

FROM python:3.14-slim-trixie AS runtime

RUN groupadd --gid 1000 steward \
    && useradd --uid 1000 --gid 1000 --no-create-home --shell /usr/sbin/nologin --system steward

ENV PATH="/app/bin:$PATH" \
    PYTHONDONTWRITEBYTECODE=1 \
    PYTHONUNBUFFERED=1 \
    STEWARD_INBOX_STATE_DB=/data/state.db \
    STEWARD_INBOX_MIRROR_DB=/tmp/steward-mirror.db

# The app files stay owned by root, so the running user cannot change them.
COPY --from=build /app /app

USER 1000:1000

# Fail the build when the app does not import.
RUN python -Ic 'import steward.inbox.app'

EXPOSE 8000

CMD ["uvicorn", "steward.inbox.app:create_app", "--factory", "--host", "0.0.0.0", "--port", "8000", "--no-server-header", "--no-access-log", "--timeout-graceful-shutdown", "10"]
