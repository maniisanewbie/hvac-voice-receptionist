# Production image for the HVAC voice receptionist.
# Deps are resolved from pyproject.toml/uv.lock by uv; the dev group
# (pytest/ruff/httpx) is never installed. See RUNBOOK.md for build/run steps.

FROM python:3.12-slim

COPY --from=ghcr.io/astral-sh/uv:latest /uv /uvx /usr/local/bin/

# Texting is off in the image unless the deployment switches it on, so a
# missing or mistyped variable can never let a real message out.
ENV SMS_OUTBOUND_ENABLED=false
ENV UV_COMPILE_BYTECODE=1 \
    UV_LINK_MODE=copy \
    UV_PROJECT_ENVIRONMENT=/app/.venv \
    PATH="/app/.venv/bin:$PATH" \
    PYTHONUNBUFFERED=1

# The commit this image was built from. The build workflow passes it; a local
# build leaves it "unknown", which the app reports as no build rather than a
# guessed one.
ARG BUILD_COMMIT=unknown
ENV BUILD_COMMIT=$BUILD_COMMIT

WORKDIR /app

# Resolve dependencies before copying the app so this layer caches on the
# lockfile, not on source edits. The project itself is not packaged.
COPY pyproject.toml uv.lock ./
RUN uv sync --frozen --no-dev --no-install-project

COPY app ./app
# Prepared greeting assets are inert until an approved fixture path selects one.
COPY assets/greetings ./assets/greetings

# Fail the build, not the deploy, if this image cannot import something app/
# imports. Lazy imports inside functions count: that is how a missing asyncpg
# once took the live line down at startup while every test stayed green.
COPY scripts ./scripts
RUN python scripts/check_runtime_imports.py app

# The app writes JSONL state (call log, reports, appointment queue) under
# reports/ by default; mount a volume there to survive container restarts.
RUN useradd --system --uid 10001 --home /app appuser \
    && mkdir -p /app/reports \
    && chown -R appuser:appuser /app/reports
USER appuser

EXPOSE 8000

# Optional preflight instead of serving:
#   docker run --env-file .env IMAGE python -m app.preflight --env
CMD ["python", "-m", "app.entrypoint"]

