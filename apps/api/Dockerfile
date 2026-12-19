FROM python:3.12-slim

WORKDIR /app

# Install uv
COPY --from=ghcr.io/astral-sh/uv:latest /uv /usr/local/bin/uv

# Copy project metadata & workspace sources (hatchling wheel requires README.md and all packages)
COPY pyproject.toml uv.lock README.md alembic.ini ./
COPY packages/repoforge_core ./packages/repoforge_core
COPY apps/api ./apps/api
COPY apps/worker ./apps/worker
COPY apps/repository_mcp ./apps/repository_mcp
COPY migrations ./migrations

# Install runtime dependencies
RUN uv sync --frozen --no-dev

# Run API server
EXPOSE 8000
CMD ["uv", "run", "uvicorn", "repoforge_api.main:app", "--host", "0.0.0.0", "--port", "8000"]
