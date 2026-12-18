FROM python:3.12-slim

WORKDIR /app

# Repository MCP 暴露 get_diff 等工具，容器需安装 git
RUN apt-get update \
    && apt-get install -y --no-install-recommends git \
    && rm -rf /var/lib/apt/lists/*

# Install uv
COPY --from=ghcr.io/astral-sh/uv:latest /uv /usr/local/bin/uv

# Copy project metadata & workspace sources (repoforge_repository_mcp reuses repoforge_core)
COPY pyproject.toml uv.lock README.md ./
COPY packages/repoforge_core ./packages/repoforge_core
COPY apps/api ./apps/api
COPY apps/worker ./apps/worker
COPY apps/repository_mcp ./apps/repository_mcp

# Install runtime dependencies
RUN uv sync --frozen --no-dev

# 暴露 Streamable HTTP MCP 端口（当 REPOFORGE_MCP_TRANSPORT=http 时监听 5100）
EXPOSE 5100

# Run Repository MCP server（支持 REPOFORGE_MCP_TRANSPORT=stdio | http）
CMD ["uv", "run", "python", "-m", "repoforge_repository_mcp.server"]
