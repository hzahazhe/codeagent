FROM python:3.12-slim

WORKDIR /app

# Worker 需要 git 执行隔离克隆（git clone --no-hardlinks）与 git diff / apply
RUN apt-get update \
    && apt-get install -y --no-install-recommends git \
    && rm -rf /var/lib/apt/lists/*

# Install uv
COPY --from=ghcr.io/astral-sh/uv:latest /uv /usr/local/bin/uv

# Copy project metadata & workspace sources
COPY pyproject.toml uv.lock README.md alembic.ini ./
COPY packages/repoforge_core ./packages/repoforge_core
COPY apps/api ./apps/api
COPY apps/worker ./apps/worker
COPY apps/repository_mcp ./apps/repository_mcp
COPY migrations ./migrations

# Install runtime dependencies
RUN uv sync --frozen --no-dev

# Run Celery worker (explicitly consume all 4 routed queues)
CMD ["uv", "run", "celery", "-A", "repoforge_worker.celery_app", "worker", "--loglevel=INFO", "--queues=agent_runs,indexing,evaluations,maintenance"]
