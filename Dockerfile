FROM python:3.12-slim

RUN apt-get update && apt-get install -y --no-install-recommends ffmpeg \
    && rm -rf /var/lib/apt/lists/* \
    && useradd --system --create-home --shell /usr/sbin/nologin andaaz

COPY --from=ghcr.io/astral-sh/uv:0.12.10 /uv /usr/local/bin/uv

WORKDIR /app
COPY pyproject.toml uv.lock ./
RUN uv sync --locked --no-dev --no-install-project

COPY backend ./backend
COPY evaluation ./evaluation
COPY prompts ./prompts

RUN mkdir -p /tmp/andaaz-jobs && chown -R andaaz:andaaz /app /tmp/andaaz-jobs
USER andaaz

ENV PATH="/app/.venv/bin:$PATH" PYTHONUNBUFFERED=1
EXPOSE 8000
CMD ["uvicorn", "backend.cloud_api:app", "--host", "0.0.0.0", "--port", "8000"]
