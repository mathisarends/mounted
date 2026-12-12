FROM ghcr.io/astral-sh/uv:python3.13-bookworm-slim@sha256:531f855bda2c73cd6ef67d56b733b357cea384185b3022bd09f05e002cd144ca AS dependencies
WORKDIR /app
COPY pyproject.toml uv.lock ./
ENV UV_LINK_MODE=copy UV_PYTHON_DOWNLOADS=never
RUN uv sync --locked --no-dev --no-install-project --extra auth --extra postgres
COPY src ./src
RUN uv sync --locked --no-dev --no-editable --extra auth --extra postgres

FROM python:3.13-slim@sha256:168d3a5d10f2152f8e8d77b6843ac82c22a846cfefeef7afdf9aa630404e82a7
WORKDIR /app
COPY --from=dependencies /app/.venv ./.venv
COPY examples ./examples
COPY deploy/migrate.py ./deploy/migrate.py
COPY deploy/logging.json ./logging.json
ENV PATH="/app/.venv/bin:$PATH" PYTHONDONTWRITEBYTECODE=1 PYTHONUNBUFFERED=1 MOUNTED_DOCS=false
USER 10001:10001
EXPOSE 8000
CMD ["uvicorn", "examples.notes.main:app", "--host", "0.0.0.0", "--port", "8000", "--no-server-header", "--no-proxy-headers", "--no-access-log", "--log-config", "logging.json", "--limit-concurrency", "128", "--ws-max-size", "65536", "--timeout-graceful-shutdown", "15"]
