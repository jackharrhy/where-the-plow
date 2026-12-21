FROM python:3.13-slim

RUN apt-get update \
    && apt-get install -y --no-install-recommends ca-certificates \
    && rm -rf /var/lib/apt/lists/* \
    && python -m pip install --no-cache-dir --upgrade pip

COPY --from=ghcr.io/astral-sh/uv:0.14 /uv /bin/uv

WORKDIR /app

COPY pyproject.toml uv.lock ./
RUN uv sync --frozen --no-dev

COPY src/ src/
COPY CHANGELOG.md cli.py ./
# Install the project itself now that src/ exists (runtime uses --no-sync).
RUN uv sync --frozen --no-dev
RUN uv run --no-sync python cli.py changelog

EXPOSE 8000

CMD ["uv", "run", "--no-sync", "uvicorn", "where_the_plow.main:app", "--host", "0.0.0.0", "--port", "8000"]
