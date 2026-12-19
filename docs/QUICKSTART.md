# RepoForge 快速入门指南

> 5 分钟启动 RepoForge 开发环境。

---

## 前置要求

| 工具 | 最低版本 | 验证命令 |
|------|----------|---------|
| Git | 2.45+ | `git --version` |
| Python | 3.12 | `python --version` |
| uv | latest | `uv --version` |
| Node.js | 22.12+ | `node --version` |
| pnpm | 10.x | `corepack enable && pnpm --version` |
| Docker | latest | `docker --version` |

> **多版本管理建议**：Python 使用 `pyenv`，Node.js 使用 `nvm-windows` 或 `fnm`。

---

## 第一步：克隆项目

```powershell
cd D:\dnw\agent\dsh
```

---

## 第二步：启动基础设施（PostgreSQL + Redis）

```powershell
docker compose up -d postgres redis
```

等待几秒，确认服务健康：

```powershell
docker compose ps
```

应该看到 postgres 和 redis 都显示 `healthy`。

---

## 第三步：安装 Python 依赖

```powershell
# 创建虚拟环境并安装所有依赖
uv sync --all-groups
```

---

## 第四步：初始化数据库

```powershell
# 运行数据库迁移（创建所有表）
uv run alembic upgrade head
```

---

## 第五步：启动后端 API

```powershell
# 终端 1：启动 FastAPI 服务器
uv run uvicorn repoforge_api.main:app --reload --port 8000
```

验证：打开浏览器访问 http://127.0.0.1:8000/api/health

---

## 第六步：启动 Celery Worker

```powershell
# 终端 2：启动后台任务 Worker
uv run celery -A repoforge_worker.celery_app worker --loglevel=INFO --queues=agent_runs,indexing,evaluations,maintenance
```

---

## 第七步：启动前端

```powershell
# 终端 3：安装前端依赖并启动开发服务器
pnpm install --frozen-lockfile
pnpm --filter web dev
```

前端会自动在 http://localhost:5173 打开。

Vite 开发代理默认将 `/api` 请求转发到 `http://127.0.0.1:8000`（Docker Compose 下自动读取 `VITE_API_URL=http://api:8000`）。

---

## 完整启动（可选）

如果安装了 Docker Desktop，也可以一键启动所有服务：

```powershell
docker compose up -d
```

这会启动 8 个服务：
- PostgreSQL（数据库）
- Redis（缓存和消息队列）
- FastAPI（API 服务器）
- Celery Worker（后台任务执行器）
- Celery Beat（定时任务调度）
- Flower（Celery 监控面板）
- Repository MCP（MCP 工具服务器）
- Web（React 前端）

访问：
- 前端界面：http://localhost:5173
- API 文档：http://localhost:8000/docs
- Flower 监控：http://localhost:5555

---

## 运行测试

```powershell
# 后端单元测试
uv run pytest tests/unit -v

# 后端全部测试
uv run pytest tests/ -v

# 前端测试
pnpm --filter web test --run

# 前端类型检查
pnpm --filter web typecheck
```

---

## 常见问题

### Q: `uv sync` 报错找不到 Python 3.12

确保系统安装了 Python 3.12，并设置了正确的 PATH。使用 `pyenv` 管理 Python 版本更简单。

### Q: PostgreSQL 连接失败

检查 `compose.yaml` 中的端口映射。确认 Docker Desktop 正在运行。

### Q: 前端代理请求失败

确认 Vite 配置中的 proxy 目标地址（本地默认 `http://127.0.0.1:8000`，Docker Compose 下由环境变量 `VITE_API_URL` 指定为 `http://api:8000`）。

### Q: Celery Worker 不接收任务

检查 Redis 是否健康运行，确认 Celery queue routing 配置正确。

---

## 项目目录速查

| 目录 | 说明 |
|------|------|
| `apps/api/` | FastAPI 后端入口 |
| `apps/worker/` | Celery Worker 入口 |
| `apps/repository_mcp/` | MCP 工具服务器 |
| `apps/web/` | React 前端 |
| `packages/repoforge_core/` | 核心业务逻辑 |
| `tests/unit/` | 单元测试 |
| `docs/` | 设计文档 |
| `migrations/` | 数据库迁移 |

---

## 下一步

- 阅读 [ARCHITECTURE.md](./ARCHITECTURE.md) 了解系统架构
- 查看 `tests/unit/` 中的测试了解各模块用法
- 查看 [设计文档目录](./docs/) 了解详细设计